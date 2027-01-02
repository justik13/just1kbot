"""Minimal /start entrypoint opening the Telegram Mini App via single Connect button."""

from __future__ import annotations

import asyncio
import contextlib
import logging
import re
import time

from urllib.parse import quote

from aiogram import F, Router
from aiogram.filters import CommandStart
from aiogram.types import CallbackQuery, Message
from cachetools import TTLCache

from bot import texts
from bot.keyboards.notifications import (
    build_miniapp_url,
    get_action_notification_keyboard,
    get_referral_onboarding_keyboard,
)
from bot.keyboards.rich_ui import (
    build_fallback_rich_blocks,
    build_servers_status_rich_blocks,
    build_start_rich_blocks,
    edit_rich_or_html,
    rich_datetime,
    send_rich_or_html,
)
from bot.keyboards.start import (
    build_servers_status_inline_keyboard,
    build_start_inline_keyboard,
)
from config.constants import (
    DEFAULT_FALLBACK_BOT_USERNAME,
    REFERRAL_WELCOME_DISCOUNT_PERCENT,
    VPN_ACCESS_GRACE_HOURS,
)
from config.enums import WhiteInternetStatus
from database.connection import session_scope
from database.repositories.account_ledger_repo import get_account_balance
from database.repositories.system_settings_repo import get_system_setting
from database.repositories.users_repo import (
    get_user_active_referrals_count,
    get_user_by_telegram_id,
    is_eligible_for_referral_first_discount,
)
from database.repositories.vless_subscription_repo import (
    get_subscription_by_user_id as get_vless_subscription_by_user_id,
)
from database.repositories.white_internet_repo import get_subscription_by_user_id
from services.ny_event_service import (
    FriendGiftClaimResult,
    claim_friend_gift_pass,
    parse_ny_gift_token,
)
from services.referral_bonus import get_referral_tier
from services.server_status_service import (
    format_servers_status_tg_html,
    get_user_servers_status,
)
from services.subscription import SubscriptionService
from utils.admin import is_admin
from utils.datetime_helpers import is_permanent_subscription, is_vpn_access_expired, now_utc
from utils.formatters import format_plural, format_tg_time
from utils.links import build_sub_url, get_support_url
from utils.telegram import (
    EFFECT_LIKE,
    resolve_bot_username,
    safe,
    safe_send_message,
    strip_html_tags,
)

router = Router()
logger = logging.getLogger(__name__)
_background_tasks: set[asyncio.Task] = set()


async def cancel_start_background_tasks() -> None:
    """Cancel and drain in-flight start onboarding tasks."""
    tasks = list(_background_tasks)
    for task in tasks:
        task.cancel()
    if tasks:
        await asyncio.gather(*tasks, return_exceptions=True)
_LAST_START_MESSAGES: TTLCache[int, int] = TTLCache(maxsize=10000, ttl=172800)
_STATUS_CB_COOLDOWN: TTLCache[tuple[int, str], float] = TTLCache(maxsize=10000, ttl=60)
_STATUS_REFRESH_COOLDOWN_SEC = 2.0
_STATUS_NAV_COOLDOWN_SEC = 1.0
_FALLBACK_COOLDOWN: TTLCache[int, float] = TTLCache(maxsize=10000, ttl=60)
_FALLBACK_COOLDOWN_SEC = 2.0
_START_CMD_COOLDOWN: TTLCache[int, float] = TTLCache(maxsize=10000, ttl=60)
_START_CMD_COOLDOWN_SEC = 2.0
_FALLBACK_INFLIGHT_CHATS: set[int] = set()
_MSG_EDIT_FAILED_ALERT = "Не удалось обновить, попробуйте позже."


def _check_cb_cooldown(uid: int, bucket: str, window_sec: float) -> bool:
    """Return True if action is allowed, False if throttled."""
    if not uid:
        return True
    now_m = time.monotonic()
    key = (uid, bucket)
    last_ts = _STATUS_CB_COOLDOWN.get(key)
    if last_ts is not None and (now_m - last_ts) < window_sec:
        return False
    _STATUS_CB_COOLDOWN[key] = now_m
    return True


async def _safe_delete_message(bot, chat_id: int, message_id: int) -> None:
    if bot is None:
        return
    with contextlib.suppress(Exception):
        await bot.delete_message(chat_id, message_id)


def parse_referral_id(command_args: str) -> int | None:
    if not command_args:
        return None
    match = re.match(r"^(?:ref_)?(\d{1,19})$", command_args.strip())
    if not match:
        return None
    try:
        val = int(match.group(1))
        if 0 < val <= 9_223_372_036_854_775_807:
            return val
    except (ValueError, OverflowError):
        pass
    return None


async def _build_start_profile_context(session, db_user) -> dict:
    """Build concise user profile summary and real referral tier values for /start."""
    now = now_utc()
    bal = await get_account_balance(session, user_id=db_user.id)
    vless_sub = await get_vless_subscription_by_user_id(session, db_user.id)
    wi_sub = await get_subscription_by_user_id(session, db_user.id)

    is_hold = bool(getattr(db_user, "financial_hold", False))
    std_active = SubscriptionService.check_vpn_access(db_user, vless_sub=vless_sub)
    std_in_grace = False
    std_has_period = bool(
        vless_sub
        and vless_sub.expires_at
        and not is_vpn_access_expired(vless_sub.expires_at, grace_hours=VPN_ACCESS_GRACE_HOURS)
    )
    if is_hold and std_has_period:
        std_line = "Стандарт: <b>приостановлен</b>"
        std_kpi: object = "Пауза"
        std_detail: object = None
    elif std_active and vless_sub and vless_sub.expires_at:
        if is_permanent_subscription(vless_sub.expires_at):
            std_line = f"Стандарт: <b>без срока</b> ({vless_sub.device_limit or 2} устр.)"
            std_kpi = "Без срока"
            std_detail = f"Стандарт: {vless_sub.device_limit or 2} устр."
        elif vless_sub.expires_at <= now:
            std_in_grace = True
            std_exp = format_tg_time(vless_sub.expires_at)
            std_line = (
                f"Стандарт: <b>льготный период</b> "
                f"(истёк {std_exp} — продлите)"
            )
            std_kpi = "Льготный"
            std_detail = [
                "Стандарт: истёк ",
                rich_datetime(vless_sub.expires_at, fmt="dt", fallback_format="%d.%m.%Y %H:%M МСК"),
                " — продлите",
            ]
        else:
            std_exp = format_tg_time(vless_sub.expires_at, format_spec="d", fallback_format="%d.%m.%Y")
            std_line = f"Стандарт: до <b>{std_exp}</b> ({vless_sub.device_limit or 2} устр.)"
            std_kpi = [
                "до ",
                rich_datetime(vless_sub.expires_at, fmt="d", fallback_format="%d.%m.%Y"),
            ]
            std_detail = f"Стандарт: {vless_sub.device_limit or 2} устр."
    else:
        std_line = "Стандарт: <b>не подключён</b>"
        std_kpi = "—"
        std_detail = None

    wi_raw_period = bool(
        wi_sub
        and wi_sub.status in (WhiteInternetStatus.ACTIVE, WhiteInternetStatus.EXHAUSTED)
        and wi_sub.expires_at
        and wi_sub.expires_at > now
    )
    wi_has_period = bool(wi_raw_period and not is_hold)
    wi_active = bool(
        wi_has_period
        and wi_sub is not None
        and wi_sub.status == WhiteInternetStatus.ACTIVE
    )
    wi_exhausted = bool(
        wi_has_period
        and wi_sub is not None
        and wi_sub.status == WhiteInternetStatus.EXHAUSTED
    )
    if is_hold and wi_raw_period:
        wi_line = "Белый интернет: <b>приостановлен</b>"
        wi_kpi = "Пауза"
        wi_detail: object = None
    elif wi_exhausted and wi_sub and wi_sub.expires_at:
        wi_exp = format_tg_time(wi_sub.expires_at, format_spec="d", fallback_format="%d.%m.%Y")
        wi_line = f"Белый интернет: <b>трафик исчерпан</b> (до {wi_exp})"
        wi_kpi = "0 ГБ"
        wi_detail = [
            "Белый интернет: до ",
            rich_datetime(wi_sub.expires_at, fmt="d", fallback_format="%d.%m.%Y"),
        ]
    elif wi_has_period and wi_sub and wi_sub.expires_at:
        total_bytes = int(wi_sub.base_traffic_bytes or 0) + int(wi_sub.extra_traffic_bytes or 0)
        used_bytes = max(
            0,
            int(wi_sub.traffic_used_bytes or 0) - int(getattr(wi_sub, "traffic_overage_bytes", 0) or 0),
        )
        rem_gb = max(0.0, (total_bytes - used_bytes) / (1024 ** 3))
        wi_exp = format_tg_time(wi_sub.expires_at, format_spec="d", fallback_format="%d.%m.%Y")
        wi_line = f"Белый интернет: до <b>{wi_exp}</b> (ост. <b>{rem_gb:.1f} ГБ</b>)"
        wi_kpi = f"{rem_gb:.1f} ГБ"
        wi_detail = [
            "Белый интернет: до ",
            rich_datetime(wi_sub.expires_at, fmt="d", fallback_format="%d.%m.%Y"),
        ]
    else:
        wi_line = "Белый интернет: <b>не подключён</b>"
        wi_kpi = "—"
        wi_detail = None

    total_rub = int(bal.available)
    real_rub = int(bal.real_available)
    bonus_rub = int(bal.bonus_available)
    debt_rub = int(bal.debt)
    if debt_rub > 0:
        balance_line = f"• Баланс: <b>{total_rub} ₽</b> (долг: <b>{debt_rub} ₽</b>)"
        balance_detail = f"Долг: {debt_rub} ₽"
    else:
        balance_line = f"• Баланс: <b>{total_rub} ₽</b> (осн. {real_rub} ₽ · бонусы {bonus_rub} ₽)"
        balance_detail = f"Основной: {real_rub} ₽ · Бонусы: {bonus_rub} ₽"
    profile_block = (
        "<b>Ваш профиль:</b>\n"
        f"{balance_line}\n"
        f"• {std_line}\n"
        f"• {wi_line}"
    )

    active_count = await get_user_active_referrals_count(session, db_user.telegram_id)
    tier = get_referral_tier(active_count)
    ref_rate_pct = int(tier.rate * 100)
    welcome_pct = int(REFERRAL_WELCOME_DISCOUNT_PERCENT * 100)
    has_active_sub = bool(std_active or wi_active)

    if has_active_sub or wi_exhausted or active_count > 0 or total_rub > 0:
        ref_next_line = ""
        ref_rich_next = ""
        if tier.needed_for_next and tier.next_rate is not None:
            next_pct = int(tier.next_rate * 100)
            n = int(tier.needed_for_next)
            friends_lbl = format_plural(n, ("активный друг", "активных друга", "активных друзей"))
            ref_next_line = f" До ставки <b>{next_pct}%</b> — ещё <b>{friends_lbl}</b>."
            ref_rich_next = f" (до {next_pct}%: ещё {friends_lbl})"
        referral_block = (
            f"<b>Партнёрская программа:</b> ваша ставка <b>{ref_rate_pct}%</b> ({safe(tier.name)}). "
            f"Друг получает скидку <b>{welcome_pct}%</b> на первый заказ, "
            f"а вы получаете бонусы с каждой его оплаты.{ref_next_line}"
        )
        ref_summary = f"Рефералы: {tier.name} · {ref_rate_pct}%{ref_rich_next}"
    else:
        referral_block = (
            f"<b>Пригласите друзей:</b> друг получит скидку <b>{welcome_pct}%</b> на первый заказ, "
            f"а вы — <b>{ref_rate_pct}%</b> бонусами на баланс."
        )
        ref_summary = f"Рефералы: другу −{welcome_pct}%, вам {ref_rate_pct}% бонусами"

    is_std_grace_only = bool(std_in_grace and not wi_active)
    if is_hold:
        action_hint = (
            "Доступ временно приостановлен из-за ограничения по оплате. "
            "Нажмите <b>«Открыть кабинет»</b> или напишите в поддержку."
        )
    elif is_std_grace_only:
        action_hint = "Срок «Стандарта» истёк — идёт льготный период. Нажмите <b>«Открыть кабинет»</b>, чтобы продлить подписку."
    elif debt_rub > 0 and std_active and wi_exhausted:
        action_hint = (
            "«Стандарт» активен, но трафик «Белого интернета» исчерпан и на счёте есть задолженность. "
            "Нажмите <b>«Открыть кабинет»</b>, чтобы погасить долг и докупить пакет ГБ."
        )
    elif debt_rub > 0 and has_active_sub:
        action_hint = (
            "На счёте есть задолженность. Нажмите <b>«Открыть кабинет»</b>, "
            "чтобы открыть профиль, погасить долг и управлять подключением."
        )
    elif debt_rub > 0 and wi_exhausted and not std_active:
        action_hint = (
            "Трафик «Белого интернета» исчерпан и на счёте есть задолженность. "
            "Нажмите <b>«Открыть кабинет»</b>, чтобы погасить долг и докупить пакет ГБ."
        )
    elif std_active and wi_exhausted:
        action_hint = (
            "«Стандарт» активен, но трафик «Белого интернета» исчерпан. "
            "Докупите пакет ГБ в разделе «Тарифы» или нажмите <b>«Подключить»</b> для «Стандарта»."
        )
    elif has_active_sub:
        action_hint = "Нажмите <b>«Подключить»</b>, чтобы открыть ссылку подключения, устройства и инструкции."
    elif wi_exhausted:
        action_hint = "Трафик «Белого интернета» исчерпан. Нажмите <b>«Открыть кабинет»</b>, чтобы докупить пакет ГБ или выбрать тариф."
    else:
        action_hint = "Нажмите <b>«Открыть кабинет»</b>, чтобы выбрать тариф, пополнить баланс и подключиться."

    effective_sub_url: str | None = None
    if has_active_sub and not is_hold:
        if std_active and vless_sub and getattr(vless_sub, "token", None):
            effective_sub_url = build_sub_url(vless_sub.token)
        elif wi_active and wi_sub and getattr(wi_sub, "token", None):
            effective_sub_url = build_sub_url(wi_sub.token)

    if is_hold or debt_rub > 0:
        start_app_tab: str | None = "profile"
    elif is_std_grace_only or (wi_exhausted and not has_active_sub):
        start_app_tab = "tariffs"
    else:
        start_app_tab = None

    return {
        "profile_block": profile_block,
        "referral_block": referral_block,
        "action_hint": action_hint,
        "has_active_sub": has_active_sub,
        "is_std_grace_only": is_std_grace_only,
        "effective_sub_url": effective_sub_url,
        "start_app_tab": start_app_tab,
        "welcome_discount_pct": welcome_pct,
        "rich": {
            "balance_value": f"{total_rub} ₽",
            "balance_detail": balance_detail,
            "std_kpi": std_kpi,
            "std_detail": std_detail,
            "wi_kpi": wi_kpi,
            "wi_detail": wi_detail,
            "ref_summary": ref_summary,
            "action_hint_plain": (
                ""
                if (has_active_sub and not is_hold and not is_std_grace_only and debt_rub <= 0 and not wi_exhausted)
                else strip_html_tags(action_hint)
            ),
        },
    }


@router.message(CommandStart())
async def cmd_start(message: Message) -> None:
    """Handle /start: onboard user, bind WebApp menu button, and show single Connect card."""
    if not message.from_user or not message.chat:
        return

    tg_user = message.from_user
    command_args = ""
    if message.text:
        parts = message.text.split(maxsplit=1)
        if len(parts) > 1:
            command_args = parts[1]
    ref_id = parse_referral_id(command_args)
    gift_token = parse_ny_gift_token(command_args)

    if not gift_token:
        now_m = time.monotonic()
        last_start_ts = _START_CMD_COOLDOWN.get(message.chat.id)
        if last_start_ts is not None and (now_m - last_start_ts) < _START_CMD_COOLDOWN_SEC:
            return
        _START_CMD_COOLDOWN[message.chat.id] = now_m

    has_discount = False
    mtproto_url = None
    profile_ctx: dict | None = None
    referrer_rate_pct: int | None = None
    gift_result: FriendGiftClaimResult | None = None
    try:
        async with session_scope() as session:
            db_user = await SubscriptionService.process_onboarding(
                session,
                tg_user.id,
                tg_user.username,
                tg_user.first_name,
                ref_id=ref_id,
            )
            if db_user is not None:
                if gift_token:
                    gift_result = await claim_friend_gift_pass(session, gift_token, db_user)
                has_discount = await is_eligible_for_referral_first_discount(session, db_user.id)
                raw_proxy = await get_system_setting(session, "mtproto_proxy_url", "")
                if raw_proxy and str(raw_proxy).strip():
                    mtproto_url = str(raw_proxy).strip()
                profile_ctx = await _build_start_profile_context(session, db_user)
                if getattr(db_user, "is_newly_referred", False) and db_user.referred_by:
                    ref_active = await get_user_active_referrals_count(session, db_user.referred_by)
                    referrer_rate_pct = int(get_referral_tier(ref_active).rate * 100)
    except Exception as exc:
        logger.error("Failed onboarding in /start for user %s: %s", tg_user.id, exc)
        await safe_send_message(message.bot, message.chat.id, texts.START_TECHNICAL_ERROR)
        return

    if db_user is None or profile_ctx is None:
        await safe_send_message(message.bot, message.chat.id, texts.START_TECHNICAL_ERROR)
        return

    await _safe_delete_message(message.bot, message.chat.id, message.message_id)
    prev_msg_id = _LAST_START_MESSAGES.pop(message.chat.id, None)
    if prev_msg_id:
        await _safe_delete_message(message.bot, message.chat.id, prev_msg_id)

    sender_notified_by_gift = bool(
        gift_result is not None
        and gift_result.status == "claimed"
        and gift_result.referrer_attached
    )
    if (
        gift_result is not None
        and gift_result.status == "claimed"
        and gift_result.sender_telegram_id
    ):
        bot_inst = message.bot
        sender_tg_id = gift_result.sender_telegram_id
        friend_label = (
            f"@{safe(db_user.username)}"
            if db_user.username
            else safe(db_user.first_name or f"ID {db_user.telegram_id}")
        )
        ref_extra = (
            f"\nС его оплат вам придёт {referrer_rate_pct or 15}% бонусами."
            if gift_result.referrer_attached
            else ""
        )
        gift_push_text = (
            "<b>Новогодний пропуск активирован</b>\n"
            f"Ваш друг ({friend_label}) активировал подарочный доступ на <b>{gift_result.days} дней</b>.{ref_extra}"
        )

        async def _send_gift_claimed_push() -> None:
            try:
                await safe_send_message(
                    bot_inst,
                    sender_tg_id,
                    gift_push_text,
                    reply_markup=get_action_notification_keyboard(
                        texts.BTN_OPEN_CABINET, tab="profile"
                    ),
                    message_effect_id=EFFECT_LIKE,
                )
            except Exception as exc:
                logger.warning(
                    "Failed to send NY gift claimed push to %s: %s",
                    sender_tg_id,
                    exc,
                )

        gift_task = asyncio.create_task(_send_gift_claimed_push())
        _background_tasks.add(gift_task)
        gift_task.add_done_callback(_background_tasks.discard)

    if (
        not sender_notified_by_gift
        and getattr(db_user, "is_newly_referred", False)
        and db_user.referred_by
    ):
        bot_inst = message.bot
        ref_tg_id = db_user.referred_by
        referred_label = (
            f"@{safe(db_user.username)}"
            if db_user.username
            else safe(db_user.first_name or f"ID {db_user.telegram_id}")
        )
        notify_text = texts.REFERRAL_ONBOARDING_NOTIFICATION.format(
            referred_user=referred_label,
            rate_pct=referrer_rate_pct if referrer_rate_pct is not None else 15,
        )

        async def _send_onboarding_push() -> None:
            try:
                await safe_send_message(
                    bot_inst,
                    ref_tg_id,
                    notify_text,
                    reply_markup=get_referral_onboarding_keyboard(),
                    message_effect_id=EFFECT_LIKE,
                )
            except Exception as exc:
                logger.warning(
                    "Failed to send referral onboarding push to %s: %s",
                    ref_tg_id,
                    exc,
                )

        task = asyncio.create_task(_send_onboarding_push())
        _background_tasks.add(task)
        task.add_done_callback(_background_tasks.discard)

    gift_notice: tuple[str, str] | None = None
    if gift_result is not None:
        if gift_result.status == "claimed":
            gift_notice = (
                "Новогодний подарок активирован",
                f"Вам подарили {gift_result.days} дней тарифа «Стандарт» "
                f"на {gift_result.device_limit} устройства. Ссылка подключения уже готова в кабинете.",
            )
        elif gift_result.status == "already_claimed_by_self":
            gift_notice = ("", "Вы уже активировали этот новогодний пропуск — доступ готов в кабинете.")
        elif gift_result.status == "already_claimed":
            gift_notice = ("", "Этот пропуск уже активировали.")
        elif gift_result.status == "self_claim":
            gift_notice = ("", "Это ваша подарочная ссылка. Отправьте её другу.")
        elif gift_result.status == "not_eligible":
            gift_notice = ("", "Гостевой пропуск доступен только новым участникам.")
        elif gift_result.status == "event_disabled":
            gift_notice = ("", "Срок действия этого новогоднего пропуска истёк.")
        elif gift_result.status == "not_found":
            gift_notice = ("", "Подарочная ссылка не найдена или устарела.")

    msg_text, kb, rich_blocks = await _build_start_bundle(
        message.bot,
        tg_user,
        db_user,
        profile_ctx,
        has_discount=has_discount,
        mtproto_url=mtproto_url,
        gift_notice=gift_notice,
    )
    if gift_notice is not None:
        g_title, g_body = gift_notice
        if g_title:
            msg_text = f"<b>{g_title}</b>\n{g_body}\n\n" + msg_text
        else:
            msg_text = f"<i>{g_body}</i>\n\n" + msg_text

    new_msg_id = await send_rich_or_html(
        message.bot,
        message.chat.id,
        banner_name="start",
        blocks=rich_blocks,
        fallback_html=msg_text,
        fallback_markup=kb,
    )
    if new_msg_id:
        _LAST_START_MESSAGES[message.chat.id] = new_msg_id


async def _get_mtproto_proxy_url() -> str | None:
    try:
        async with session_scope() as session:
            raw_proxy = await get_system_setting(session, "mtproto_proxy_url", "")
            if raw_proxy and str(raw_proxy).strip():
                return str(raw_proxy).strip()
    except Exception as exc:
        logger.debug("Failed to load mtproto_proxy_url in fallback: %s", exc)
    return None


async def _build_fallback_bundle(
    user_id: int | None,
    *,
    show_back_btn: bool = True,
    mtproto_url: str | None = None,
    load_mtproto: bool = True,
):
    app_url = build_miniapp_url()
    admin_url = build_miniapp_url({"mode": "admin"}) if (user_id and is_admin(user_id)) else None
    resolved_mtproto = await _get_mtproto_proxy_url() if load_mtproto else mtproto_url
    support_url = get_support_url()
    kb = build_start_inline_keyboard(
        app_url,
        admin_url=admin_url,
        mtproto_url=resolved_mtproto,
        connect_btn_text=texts.BTN_OPEN_CABINET,
        support_url=support_url,
        is_fallback=True,
        show_back_btn=show_back_btn,
    )
    rich_blocks = build_fallback_rich_blocks(
        miniapp_url=app_url,
        admin_url=admin_url,
        mtproto_url=resolved_mtproto,
        support_url=support_url,
        show_back_btn=show_back_btn,
    )
    return kb, rich_blocks


@router.message()
async def cmd_fallback(message: Message) -> None:
    """Fallback handler for unhandled messages; keeps user message and one active bot menu."""
    if not message.from_user or not message.chat:
        return

    chat_id = message.chat.id
    now_m = time.monotonic()
    last_ts = _FALLBACK_COOLDOWN.get(chat_id)
    if last_ts is not None and (now_m - last_ts) < _FALLBACK_COOLDOWN_SEC:
        return
    if chat_id in _FALLBACK_INFLIGHT_CHATS:
        return
    _FALLBACK_COOLDOWN[chat_id] = now_m
    _FALLBACK_INFLIGHT_CHATS.add(chat_id)
    try:
        prev_msg_id = _LAST_START_MESSAGES.get(chat_id)
        kb, rich_blocks = await _build_fallback_bundle(message.from_user.id)
        new_msg_id = await send_rich_or_html(
            message.bot,
            chat_id,
            banner_name="cabinet",
            blocks=rich_blocks,
            fallback_html=texts.START_FALLBACK_MESSAGE,
            fallback_markup=kb,
        )
        if new_msg_id:
            _LAST_START_MESSAGES[chat_id] = new_msg_id
            if prev_msg_id and prev_msg_id != new_msg_id:
                await _safe_delete_message(message.bot, chat_id, prev_msg_id)
    finally:
        _FALLBACK_INFLIGHT_CHATS.discard(chat_id)


async def _build_start_bundle(
    bot,
    tg_user,
    db_user,
    profile_ctx: dict,
    *,
    has_discount: bool,
    mtproto_url: str | None,
    gift_notice: tuple[str, str] | None = None,
):
    start_app_tab = profile_ctx.get("start_app_tab")
    app_url = build_miniapp_url({"tab": start_app_tab} if start_app_tab else None)
    admin_url = build_miniapp_url({"mode": "admin"}) if is_admin(tg_user.id) else None
    support_url = get_support_url()
    bot_username = (await resolve_bot_username(bot) or DEFAULT_FALLBACK_BOT_USERNAME).lstrip("@")
    ref_link = f"https://t.me/{bot_username}?start=ref_{db_user.telegram_id}"
    share_text = f"Держи приглашение: скидка {profile_ctx['welcome_discount_pct']}% на первый заказ"
    referral_share_url = (
        f"https://t.me/share/url?url={quote(ref_link, safe='')}"
        f"&text={quote(share_text, safe='')}"
    )

    raw_name = db_user.first_name or tg_user.first_name
    greeting_line = f"Привет, <b>{safe(raw_name)}</b>." if raw_name else "Привет."
    discount_line = (
        texts.START_REFERRAL_DISCOUNT_LINE.format(
            discount_pct=profile_ctx["welcome_discount_pct"]
        )
        if has_discount
        else ""
    )
    connect_btn_text = (
        texts.BTN_MINIAPP_CONNECT
        if (
            profile_ctx["has_active_sub"]
            and not profile_ctx.get("is_std_grace_only")
            and not start_app_tab
        )
        else texts.BTN_OPEN_CABINET
    )
    kb = build_start_inline_keyboard(
        app_url,
        mtproto_url=mtproto_url,
        referral_share_url=referral_share_url,
        connect_btn_text=connect_btn_text,
        admin_url=admin_url,
        sub_url=profile_ctx.get("effective_sub_url"),
        support_url=support_url,
    )
    msg_text = texts.START_HUB_MESSAGE.format(
        greeting_line=greeting_line,
        discount_line=discount_line,
        **profile_ctx,
    )
    rich_data = profile_ctx["rich"]
    rich_blocks = build_start_rich_blocks(
        greeting_name=raw_name,
        discount_pct=profile_ctx["welcome_discount_pct"] if has_discount else None,
        balance_value=rich_data["balance_value"],
        balance_detail=rich_data["balance_detail"],
        std_kpi=rich_data["std_kpi"],
        std_detail=rich_data["std_detail"],
        wi_kpi=rich_data["wi_kpi"],
        wi_detail=rich_data["wi_detail"],
        ref_summary=rich_data["ref_summary"],
        action_hint_plain=rich_data["action_hint_plain"],
        miniapp_url=app_url,
        connect_btn_text=connect_btn_text,
        sub_url=profile_ctx.get("effective_sub_url"),
        admin_url=admin_url,
        referral_share_url=referral_share_url,
        support_url=support_url,
        mtproto_url=mtproto_url,
        gift_notice=gift_notice,
    )
    return msg_text, kb, rich_blocks


@router.callback_query(F.data == "servers_status_back")
async def cb_servers_status_back(callback: CallbackQuery) -> None:
    """Return to the /start hub view by editing the current message in place."""
    if not callback.from_user:
        with contextlib.suppress(Exception):
            await callback.answer()
        return

    if not _check_cb_cooldown(callback.from_user.id, "nav", _STATUS_NAV_COOLDOWN_SEC):
        with contextlib.suppress(Exception):
            await callback.answer("Слишком часто — попробуйте через секунду.", show_alert=False)
        return

    try:
        async with session_scope() as session:
            db_user = await get_user_by_telegram_id(session, callback.from_user.id)
            raw_proxy = await get_system_setting(session, "mtproto_proxy_url", "")
            mtproto_url = str(raw_proxy).strip() if raw_proxy and str(raw_proxy).strip() else None
            if db_user is None:
                kb, rich_blocks = await _build_fallback_bundle(
                    callback.from_user.id,
                    show_back_btn=False,
                    mtproto_url=mtproto_url,
                    load_mtproto=False,
                )
                msg_text = texts.START_FALLBACK_MESSAGE
                banner_name = "cabinet"
                is_unregistered = True
            else:
                has_discount = await is_eligible_for_referral_first_discount(session, db_user.id)
                profile_ctx = await _build_start_profile_context(session, db_user)
                msg_text, kb, rich_blocks = await _build_start_bundle(
                    callback.bot,
                    callback.from_user,
                    db_user,
                    profile_ctx,
                    has_discount=has_discount,
                    mtproto_url=mtproto_url,
                )
                banner_name = "start"
                is_unregistered = False
    except Exception as exc:
        logger.warning("Failed to restore /start view from status: %s", exc)
        with contextlib.suppress(Exception):
            await callback.answer("Не удалось вернуться в меню. Нажмите /start.", show_alert=False)
        return

    outcome = await edit_rich_or_html(
        callback,
        banner_name=banner_name,
        blocks=rich_blocks,
        fallback_html=msg_text,
        fallback_markup=kb,
        last_menu_cache=_LAST_START_MESSAGES,
    )
    with contextlib.suppress(Exception):
        if outcome == "failed":
            await callback.answer(_MSG_EDIT_FAILED_ALERT, show_alert=False)
        elif is_unregistered and outcome == "not_modified":
            await callback.answer("Нажмите /start, чтобы открыть главное меню.", show_alert=False)
        else:
            await callback.answer()


@router.callback_query(F.data.in_({"servers_status", "servers_status_refresh"}))
async def cb_servers_status(callback: CallbackQuery) -> None:
    """Show or refresh sanitized server status by editing the current message in place."""
    is_refresh = (callback.data or "") == "servers_status_refresh"
    uid = callback.from_user.id if callback.from_user else 0
    bucket = "refresh" if is_refresh else "nav"
    window = _STATUS_REFRESH_COOLDOWN_SEC if is_refresh else _STATUS_NAV_COOLDOWN_SEC
    if not _check_cb_cooldown(uid, bucket, window):
        with contextlib.suppress(Exception):
            await callback.answer("Слишком часто — попробуйте через пару секунд.", show_alert=False)
        return

    try:
        async with session_scope() as session:
            payload = await get_user_servers_status(session)
        text_html = format_servers_status_tg_html(payload)
    except Exception as exc:
        logger.warning("Failed to build servers status for bot user: %s", exc)
        with contextlib.suppress(Exception):
            await callback.answer(_MSG_EDIT_FAILED_ALERT, show_alert=False)
        return

    status_url = build_miniapp_url({"tab": "status"})
    kb = build_servers_status_inline_keyboard(status_url)
    rich_blocks = build_servers_status_rich_blocks(payload, status_url)
    outcome = await edit_rich_or_html(
        callback,
        banner_name="status",
        blocks=rich_blocks,
        fallback_html=text_html,
        fallback_markup=kb,
        last_menu_cache=_LAST_START_MESSAGES,
    )
    with contextlib.suppress(Exception):
        if outcome == "failed":
            await callback.answer(_MSG_EDIT_FAILED_ALERT, show_alert=False)
        elif is_refresh and outcome == "not_modified":
        elif is_refresh and outcome == "not_modified":
            await callback.answer("Данные актуальны")
        elif is_refresh:
            await callback.answer("Статус обновлён")
        else:
            await callback.answer()


@router.callback_query()
async def cb_legacy_fallback(callback: CallbackQuery) -> None:
    """Handle legacy inline buttons from older bot versions gracefully."""
    data = (callback.data or "").strip()
    if data == "ignore":
        try:
            await callback.answer()
        except Exception as exc:
            logger.debug("Ignored legacy callback.answer error: %s", exc)
        return
    uid = callback.from_user.id if callback.from_user else 0
    if not _check_cb_cooldown(uid, "legacy", _FALLBACK_COOLDOWN_SEC):
        with contextlib.suppress(Exception):
            await callback.answer("Слишком часто — попробуйте через пару секунд.", show_alert=False)
        return
    kb, rich_blocks = await _build_fallback_bundle(callback.from_user.id if callback.from_user else None)
    msg = callback.message
    chat_id = getattr(getattr(msg, "chat", None), "id", None)
    if chat_id is None and callback.from_user is not None:
        chat_id = callback.from_user.id
    is_current_menu = (
        isinstance(msg, Message)
        and chat_id is not None
        and _LAST_START_MESSAGES.get(chat_id) == msg.message_id
    )
    if is_current_menu:
        outcome = await edit_rich_or_html(
            callback,
            banner_name="cabinet",
            blocks=rich_blocks,
            fallback_html=texts.START_FALLBACK_MESSAGE,
            fallback_markup=kb,
            last_menu_cache=_LAST_START_MESSAGES,
        )
    elif chat_id is not None and callback.bot is not None:
        # Preserve older receipts/notifications intact; send a fresh menu beside them.
        prev_menu_id = _LAST_START_MESSAGES.get(chat_id)
        new_msg_id = await send_rich_or_html(
            callback.bot,
            chat_id,
            banner_name="cabinet",
            blocks=rich_blocks,
            fallback_html=texts.START_FALLBACK_MESSAGE,
            fallback_markup=kb,
        )
        if new_msg_id:
            _LAST_START_MESSAGES[chat_id] = new_msg_id
            if prev_menu_id and prev_menu_id != new_msg_id:
                await _safe_delete_message(callback.bot, chat_id, prev_menu_id)
            outcome = "sent"
        else:
            outcome = "failed"
    else:
        outcome = "failed"
    try:
        if outcome == "failed":
            await callback.answer(_MSG_EDIT_FAILED_ALERT, show_alert=False)
        else:
            await callback.answer("Меню обновлено. Откройте кабинет.", show_alert=False)
    except Exception as exc:
        logger.debug("Legacy fallback callback.answer error: %s", exc)
