"""Telegram Bot API 10.5 RichMessage builders and safe delivery helpers.

Sends RichMessage cards only (reusing cached banner file_ids with auto-reset
on stale file_id). On rare Telegram Bot API rejection (non-terminal error),
delivers a single minimal stub with a Mini App button.
"""

from __future__ import annotations

import asyncio
import contextlib
from datetime import datetime, timezone
import logging
from pathlib import Path
from typing import Any

from aiogram.exceptions import (
    TelegramBadRequest,
    TelegramForbiddenError,
    TelegramNetworkError,
    TelegramRetryAfter,
    TelegramServerError,
)
from aiogram.types import (
    CallbackQuery,
    CopyTextButton,
    FSInputFile,
    InputMediaPhoto,
    InputRichBlockBlockQuotation,
    InputRichBlockButtons,
    InputRichBlockDetails,
    InputRichBlockFooter,
    InputRichBlockList,
    InputRichBlockListItem,
    InputRichBlockParagraph,
    InputRichBlockPhoto,
    InputRichBlockSectionHeading,
    InputRichBlockTable,
    InputRichMessage,
    LinkPreviewOptions,
    Message,
    RichBlockPhoto,
    RichBlockTableCell,
    RichMessageButton,
    RichTextBold,
    RichTextDateTime,
    RichTextUrl,
    WebAppInfo,
)

from bot import texts
from bot.keyboards.notifications import get_action_notification_keyboard
from bot.keyboards.start import (
    ButtonSpec,
    build_servers_status_button_rows,
    build_start_button_rows,
)
from utils.datetime_helpers import format_datetime_msk, parse_iso_datetime, to_msk
from utils.telegram import (
    _is_message_effect_error,
    is_terminal_telegram_error,
    safe_send_message,
    send_with_resilience,
)

logger = logging.getLogger(__name__)

_RICH_API_STUB_TEXT = "Откройте личный кабинет по кнопке ниже."


def _build_miniapp_stub_markup():
    """Minimal single-button Mini App fallback used only on rare Telegram API rejection."""
    return get_action_notification_keyboard(texts.BTN_OPEN_CABINET, tab="")

_BANNER_DIR = Path(__file__).resolve().parents[1] / "assets" / "banners"
_BANNER_FILES: dict[str, str] = {
    "start": "start.jpg",
    "referral": "referral.jpg",
    "status": "status.jpg",
    "cabinet": "cabinet.jpg",
}
_BANNER_FILE_IDS: dict[tuple[int, str], str] = {}

_NON_EDITABLE_TG_MARKERS = (
    "message can't be edited",
    "message to edit not found",
    "message_id_invalid",
    "there is no text in the message",
)
_BAD_FILE_ID_MARKERS = (
    "wrong file identifier",
    "wrong remote file",
    "file_id",
)
_BANNER_LEVEL_ICONS = {
    "down": "⚠️",
    "warn": "🛠",
    "info": "ℹ️",
}


def format_balance_summary(real_rub: int, bonus_rub: int, debt_rub: int = 0) -> str:
    """Format compact single-line wallet balance matching the /start profile table."""
    real_val = max(0, int(real_rub or 0))
    bonus_val = max(0, int(bonus_rub or 0))
    debt_val = max(0, int(debt_rub or 0))
    total_val = real_val + bonus_val
    if debt_val > 0:
        return f"{total_val}\u00a0₽ (долг {debt_val}\u00a0₽)"
    if real_val > 0 and bonus_val > 0:
        return f"{total_val}\u00a0₽ ({real_val}\u00a0₽ осн. · {bonus_val}\u00a0₽ бон.)"
    if bonus_val > 0:
        return f"{total_val}\u00a0₽ (бонусы)"
    return f"{total_val}\u00a0₽"


def _cell(value: Any, *, header: bool = False, align: str = "left") -> RichBlockTableCell:
    content = RichTextBold(text=value) if (isinstance(value, str) and header) else value
    return RichBlockTableCell(align=align, valign="middle", text=content, is_header=header)


def _numbered_list(steps: list[str]) -> InputRichBlockList:
    return InputRichBlockList(
        items=[
            InputRichBlockListItem(
                type="1",
                value=idx,
                blocks=[InputRichBlockParagraph(text=step)],
            )
            for idx, step in enumerate(steps, start=1)
        ]
    )


def _spec_to_rich_button(spec: ButtonSpec) -> RichMessageButton:
    label = (spec.text or "").strip() or "—"
    style = spec.style.value if spec.style is not None else None
    if spec.copy_text is not None:
        cp = str(spec.copy_text)
        if not (1 <= len(cp) <= 256):
            logger.error(
                "RICH_BUTTON_COPY_TEXT_OVERFLOW: button '%s' len=%s (must be 1..256)",
                label,
                len(cp),
            )
            return RichMessageButton(text=label, callback_data="alert:copy_too_long", style=style)
        return RichMessageButton(text=label, copy_text=CopyTextButton(text=cp), style=style)
    if spec.web_app_url is not None:
        return RichMessageButton(text=label, web_app=WebAppInfo(url=spec.web_app_url), style=style)
    if spec.url is not None:
        return RichMessageButton(text=label, url=spec.url, style=style)
    cb = str(spec.callback_data or "ignore")
    if len(cb.encode("utf-8")) > 64:
        logger.critical("RICH_BUTTON_CALLBACK_OVERFLOW: button '%s' exceeds 64 bytes", label)
        cb = "ignore"
    return RichMessageButton(text=label, callback_data=cb, style=style)


def _rich_button_blocks(rows: list[list[ButtonSpec]]) -> list[InputRichBlockButtons]:
    return [InputRichBlockButtons(buttons=[_spec_to_rich_button(s) for s in row]) for row in rows]


def _banner_photo_block(
    bot_id: int | None,
    banner_name: str | None,
) -> tuple[InputRichBlockPhoto | None, bool]:
    if not banner_name or banner_name not in _BANNER_FILES:
        return None, False
    if bot_id is not None:
        cached = _BANNER_FILE_IDS.get((bot_id, banner_name))
        if cached:
            return InputRichBlockPhoto(photo=InputMediaPhoto(media=cached)), True
    path = _BANNER_DIR / _BANNER_FILES[banner_name]
    if not path.is_file():
        return None, False
    return InputRichBlockPhoto(photo=InputMediaPhoto(media=FSInputFile(path))), False


def _cache_banner_file_id(bot_id: int | None, banner_name: str | None, msg: Any) -> None:
    if bot_id is None or not banner_name or not isinstance(msg, Message):
        return
    rm = getattr(msg, "rich_message", None)
    blocks = getattr(rm, "blocks", None) if rm is not None else None
    if not blocks:
        return
    first = blocks[0]
    if isinstance(first, RichBlockPhoto) and first.photo:
        fid = getattr(first.photo[-1], "file_id", None)
        if fid:
            _BANNER_FILE_IDS[(bot_id, banner_name)] = fid


def _with_banner(
    bot_id: int | None,
    banner_name: str | None,
    blocks: list[Any],
) -> tuple[InputRichMessage, bool]:
    photo_blk, used_cached = _banner_photo_block(bot_id, banner_name)
    full_blocks = [photo_blk, *blocks] if photo_blk is not None else blocks
    return InputRichMessage(blocks=full_blocks), used_cached


def rich_datetime(
    dt: datetime | None,
    *,
    fmt: str = "d",
    fallback_format: str = "%d.%m.%Y",
    fallback: str = "",
) -> RichTextDateTime | str:
    """Render a datetime as localized RichTextDateTime with an MSK fallback string."""
    if dt is None:
        return fallback
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    unix_ts = int(dt.timestamp())
    text_val = fallback or format_datetime_msk(dt, fallback_format)
    if unix_ts <= 0:
        return text_val
    return RichTextDateTime(text=text_val, unix_time=unix_ts, date_time_format=fmt)


def _short_last_incident(inc: dict[str, Any] | None) -> str:
    if not isinstance(inc, dict) or not inc.get("text"):
        return "не было"
    txt = str(inc["text"]).strip()
    if inc.get("active"):
        return txt
    # Format in server_status_service is "<relative>, <duration>"; keep concise column text.
    return txt.split(",", 1)[0].strip() or txt


def build_start_rich_blocks(
    *,
    greeting_name: str | None,
    discount_pct: int | None,
    balance_row: Any,
    std_row: Any,
    wi_row: Any,
    ref_row: str,
    action_hint_plain: str,
    miniapp_url: str,
    connect_btn_text: str,
    sub_url: str | None = None,
    admin_url: str | None = None,
    referral_share_url: str | None = None,
    support_url: str | None = None,
    mtproto_url: str | None = None,
    gift_notice: tuple[str, str] | None = None,
) -> list[Any]:
    """Build /start hub RichMessage content blocks matching Mini App terms."""
    blocks: list[Any] = []
    if gift_notice is not None:
        g_title, g_body = gift_notice
        g_parts: list[Any] = [RichTextBold(text=g_title)] if g_title else []
        if g_body:
            if g_parts:
                g_parts.append("\n")
            g_parts.append(g_body)
        if g_parts:
            blocks.append(
                InputRichBlockBlockQuotation(blocks=[InputRichBlockParagraph(text=g_parts)])
            )

    greeting = f"Профиль · {greeting_name}" if greeting_name else "Профиль"
    blocks.append(InputRichBlockSectionHeading(size=3, text=greeting))

    if discount_pct:
        blocks.append(
            InputRichBlockBlockQuotation(
                blocks=[
                    InputRichBlockParagraph(
                        text=[
                            "Скидка ",
                            RichTextBold(text=f"{discount_pct}%"),
                            " на первый заказ по приглашению.",
                        ]
                    )
                ]
            )
        )

    blocks.append(
        InputRichBlockTable(
            is_bordered=True,
            is_striped=True,
            is_compact=True,
            cells=[
                [_cell(RichTextBold(text="Баланс")), _cell(balance_row)],
                [_cell(RichTextBold(text="Стандарт")), _cell(std_row)],
                [_cell(RichTextBold(text="Белый интернет")), _cell(wi_row)],
                [_cell(RichTextBold(text="Рефералы")), _cell(ref_row)],
            ],
        )
    )
    if action_hint_plain:
        blocks.append(InputRichBlockParagraph(text=action_hint_plain))

    clean_sub = str(sub_url).strip() if sub_url else ""
    connect_steps = (
        [
            f"Нажмите «{connect_btn_text}» ниже.",
            "Выберите INCY или Happ и добавьте профиль.",
            "Если приложение не открылось, скопируйте ссылку вручную.",
        ]
        if clean_sub
        else [
            f"Нажмите «{connect_btn_text}» ниже.",
            "Выберите тариф в личном кабинете.",
            "После оплаты откройте раздел «Подключить» и добавьте профиль в INCY или Happ.",
        ]
    )
    blocks.append(
        InputRichBlockDetails(
            summary="Как подключить",
            is_open=False,
            blocks=[_numbered_list(connect_steps)],
        )
    )

    blocks.extend(
        _rich_button_blocks(
            build_start_button_rows(
                miniapp_url,
                mtproto_url=mtproto_url,
                referral_share_url=referral_share_url,
                connect_btn_text=connect_btn_text,
                admin_url=admin_url,
                sub_url=clean_sub or None,
                support_url=support_url,
            )
        )
    )

    blocks.append(
        InputRichBlockFooter(
            text=[
                RichTextUrl(text="Условия использования", url=texts.TOS_AGREEMENT_URL),
                " · ",
                RichTextUrl(text="Политика конфиденциальности", url=texts.PRIVACY_POLICY_URL),
            ]
        )
    )
    return blocks


def build_servers_status_rich_blocks(
    payload: dict[str, Any],
    miniapp_status_url: str,
) -> list[Any]:
    """Build sanitized user-facing server status RichMessage blocks."""
    summary = str(payload.get("summary") or "Статус серверов")
    subtitle = str(payload.get("subtitle") or "").strip()
    items = payload.get("items") or []
    show_all = bool(payload.get("tg_show_all", False))
    problem_items = [it for it in items if it.get("state") != "ok"]
    display_items = items if show_all else problem_items

    ref_now = parse_iso_datetime(payload.get("updated_at"))
    blocks: list[Any] = []
    head_text = f"{summary}. {subtitle}" if subtitle else summary

    banner_block: InputRichBlockBlockQuotation | None = None
    banner = payload.get("banner")
    if isinstance(banner, dict) and banner.get("text"):
        b_level = str(banner.get("level") or "warn")
        b_icon = _BANNER_LEVEL_ICONS.get(b_level, _BANNER_LEVEL_ICONS["warn"])
        b_parts: list[Any] = [f"{b_icon} ", RichTextBold(text=str(banner["text"]).strip())]
        ends_dt = parse_iso_datetime(banner.get("ends_at"))
        if ends_dt is not None:
            ref_msk = to_msk(ref_now) if ref_now is not None else None
            end_msk = to_msk(ends_dt)
            same_day = bool(ref_msk and end_msk and ref_msk.date() == end_msk.date())
            b_parts.extend([
                " до ",
                rich_datetime(
                    ends_dt,
                    fmt="t",
                    fallback_format="%H:%M МСК",
                    fallback=str(banner.get("ends_label") or ""),
                )
                if same_day
                else str(banner.get("ends_label") or format_datetime_msk(ends_dt, "%d.%m %H:%M МСК")),
            ])
        elif banner.get("ends_label"):
            b_parts.append(f" (до {banner['ends_label']})")
        banner_block = InputRichBlockBlockQuotation(blocks=[InputRichBlockParagraph(text=b_parts)])

    if not items:
        blocks.append(InputRichBlockParagraph(text=head_text))
        if banner_block is not None:
            blocks.append(banner_block)
        blocks.append(InputRichBlockParagraph(text="Список локаций пока пуст."))
    elif not display_items:
        blocks.append(InputRichBlockParagraph(text=f"🟢 {head_text}"))
        if banner_block is not None:
            blocks.append(banner_block)
        last_inc = payload.get("last_incident")
        if isinstance(last_inc, dict) and last_inc.get("text"):
            inc_label = "Текущий сбой" if last_inc.get("active") else "Последний сбой"
            blocks.append(InputRichBlockParagraph(text=f"{inc_label}: {last_inc['text']}"))
    else:
        blocks.append(InputRichBlockParagraph(text=head_text))
        if banner_block is not None:
            blocks.append(banner_block)
        rows = [
            [
                _cell("Локация", header=True),
                _cell("Статус", header=True),
                _cell("Посл. сбой", header=True, align="right"),
            ]
        ]
        for item in display_items:
            emoji = str(item.get("emoji") or "•")
            flag = str(item.get("flag") or "").strip()
            name = str(item.get("name") or "Локация")
            loc_name = f"{flag}\u00a0{name}" if flag else name
            label = str(item.get("label") or "")
            rows.append([
                _cell(loc_name),
                _cell(f"{emoji}\u00a0{label}"),
                _cell(_short_last_incident(item.get("last_incident")), align="right"),
            ])
        blocks.append(
            InputRichBlockTable(
                is_bordered=True,
                is_striped=True,
                is_compact=True,
                cells=rows,
            )
        )
        infra_item = next(
            (it for it in items if it.get("kind") == "infra" or it.get("key") == "infra"),
            None,
        )
        legend_lines: list[str] = []
        if infra_item is not None and infra_item.get("name"):
            legend_lines.append(
                f"{infra_item['name']} — общий маршрут, через который работают все локации."
            )
        legend_lines.append("🟢\u00a0Работает · 🟡\u00a0Перебои / Проверяется · 🔴\u00a0Сбой · ⚪\u00a0Техработы")
        legend_lines.append("История за 30 дней доступна в кабинете.")
        blocks.append(
            InputRichBlockDetails(
                summary="Что значат статусы",
                is_open=False,
                blocks=[InputRichBlockParagraph(text="\n".join(legend_lines))],
            )
        )

    blocks.extend(_rich_button_blocks(build_servers_status_button_rows(miniapp_status_url)))

    if ref_now is not None:
        blocks.append(
            InputRichBlockFooter(
                text=["Обновлено ", rich_datetime(ref_now, fmt="t", fallback_format="%H:%M МСК")]
            )
        )
    return blocks


def build_fallback_rich_blocks(
    *,
    miniapp_url: str,
    admin_url: str | None = None,
    mtproto_url: str | None = None,
    support_url: str | None = None,
    show_back_btn: bool = True,
) -> list[Any]:
    """Build fallback menu RichMessage blocks guiding users to the Mini App."""
    blocks: list[Any] = [
        InputRichBlockParagraph(
            text="Управление подпиской, устройствами и оплатой — в личном кабинете."
        ),
        InputRichBlockDetails(
            summary="Как открыть кабинет",
            is_open=False,
            blocks=[
                _numbered_list([
                    "Нажмите «Открыть кабинет» ниже или кнопку «Подключить» слева от поля ввода.",
                    "Подтвердите открытие, если Telegram спросит.",
                    "Если кабинет не загружается, обновите Telegram, проверьте «Статус серверов» или напишите в поддержку.",
                ])
            ],
        ),
    ]
    blocks.extend(
        _rich_button_blocks(
            build_start_button_rows(
                miniapp_url,
                admin_url=admin_url,
                mtproto_url=mtproto_url,
                connect_btn_text=texts.BTN_OPEN_CABINET,
                support_url=support_url,
                is_fallback=True,
                show_back_btn=show_back_btn,
            )
        )
    )
    return blocks


def _is_bad_file_id_error(exc: Exception) -> bool:
    low = str(exc).lower()
    return any(marker in low for marker in _BAD_FILE_ID_MARKERS)


async def _run_edit_attempt(op, *, chat_id: int | None, context: str) -> tuple[str, Any]:
    """Run an edit call with a single RetryAfter retry and uniform error classification.

    Returns: ("ok", result), ("not_modified", None), ("non_editable", exc),
             ("bad_request", exc), or ("fatal", None).
    """
    for retry in range(2):
        try:
            return "ok", await op()
        except TelegramRetryAfter as exc:
            if retry == 0:
                await asyncio.sleep(min(float(exc.retry_after), 30.0) + 0.5)
                continue
            logger.warning("%s rate-limited twice for chat %s: %s", context, chat_id, exc)
            return "fatal", None
        except TelegramForbiddenError:
            logger.info("%s blocked by chat %s", context, chat_id)
            return "fatal", None
        except (TelegramNetworkError, asyncio.TimeoutError, TelegramServerError) as net_exc:
            logger.warning("%s network/server error for chat %s: %s", context, chat_id, net_exc)
            return "fatal", None
        except TelegramBadRequest as exc:
            if is_terminal_telegram_error(exc):
                logger.info("%s terminal error for chat %s: %s", context, chat_id, exc)
                return "fatal", None
            err_low = str(exc).lower()
            if "message is not modified" in err_low:
                return "not_modified", None
            if any(marker in err_low for marker in _NON_EDITABLE_TG_MARKERS):
                return "non_editable", exc
            return "bad_request", exc
        except Exception as exc:
            logger.warning("%s unexpected error for chat %s: %s", context, chat_id, exc)
            return "bad_request", exc
    return "fatal", None


async def send_rich_message(
    bot,
    chat_id: int,
    *,
    banner_name: str | None,
    blocks: list[Any],
    message_effect_id: str | None = None,
    raise_forbidden: bool = False,
) -> int | None:
    """Send a RichMessage (reusing cached banner file_id); on API rejection send a Mini App button stub."""
    bot_id = getattr(bot, "id", None)
    effect_to_send = message_effect_id
    if bot is not None and blocks:
        for attempt in range(2):
            rich_msg, used_cached = _with_banner(bot_id, banner_name, blocks)
            try:
                send_kwargs: dict[str, Any] = {
                    "chat_id": chat_id,
                    "rich_message": rich_msg,
                }
                if effect_to_send:
                    send_kwargs["message_effect_id"] = effect_to_send
                sent = await send_with_resilience(
                    lambda kw=send_kwargs: bot.send_rich_message(**kw),
                    chat_id=chat_id,
                    context="send_rich_message",
                )
                _cache_banner_file_id(bot_id, banner_name, sent)
                return getattr(sent, "message_id", None)
            except TelegramForbiddenError:
                logger.info("Cannot send rich message: bot was blocked by chat %s", chat_id)
                if raise_forbidden:
                    raise
                return None
            except (TelegramRetryAfter, TelegramNetworkError, asyncio.TimeoutError, TelegramServerError) as net_exc:
                logger.warning(
                    "send_rich_message uncertain/transient failure for chat %s (no stub resend): %s",
                    chat_id,
                    net_exc,
                )
                if raise_forbidden:
                    raise
                return None
            except TelegramBadRequest as exc:
                if is_terminal_telegram_error(exc):
                    logger.info("Cannot send rich message: terminal error for chat %s: %s", chat_id, exc)
                    if raise_forbidden:
                        raise
                    return None
                if attempt == 0 and effect_to_send and _is_message_effect_error(exc):
                    effect_to_send = None
                    continue
                if attempt == 0 and used_cached and bot_id is not None and banner_name and _is_bad_file_id_error(exc):
                    _BANNER_FILE_IDS.pop((bot_id, banner_name), None)
                    continue
                logger.warning("send_rich_message rejected; sending Mini App stub: %s", exc)
                break
            except Exception as exc:
                logger.warning("send_rich_message failed; sending Mini App stub: %s", exc)
                break

    return await safe_send_message(
        bot,
        chat_id,
        _RICH_API_STUB_TEXT,
        reply_markup=_build_miniapp_stub_markup(),
        raise_forbidden=raise_forbidden,
    )


async def edit_rich_message(
    callback: CallbackQuery,
    *,
    banner_name: str | None,
    blocks: list[Any],
    last_menu_cache: Any = None,
) -> str:
    """Edit message in place with RichMessage; on API rejection show a Mini App button stub.

    Returns: "edited", "not_modified", "sent", or "failed".
    """
    msg = callback.message
    bot = callback.bot
    bot_id = getattr(bot, "id", None)
    chat_id = getattr(getattr(msg, "chat", None), "id", None)
    if chat_id is None and callback.from_user is not None:
        chat_id = callback.from_user.id

    should_fallback_send = not isinstance(msg, Message)
    should_fallback_stub = False
    rich_rejected = False

    if isinstance(msg, Message) and bot is not None and blocks:
        for attempt in range(2):
            rich_msg, used_cached = _with_banner(bot_id, banner_name, blocks)
            status, res = await _run_edit_attempt(
                lambda rm=rich_msg: bot.edit_message_text(
                    chat_id=msg.chat.id,
                    message_id=msg.message_id,
                    rich_message=rm,
                ),
                chat_id=chat_id,
                context="edit_rich",
            )
            if status == "ok":
                _cache_banner_file_id(bot_id, banner_name, res)
                return "edited"
            if status in ("not_modified", "fatal"):
                return "not_modified" if status == "not_modified" else "failed"
            if status == "non_editable":
                should_fallback_send = True
                logger.debug("edit_rich non-editable message; replacing: %s", res)
                break
            if attempt == 0 and used_cached and bot_id is not None and banner_name and _is_bad_file_id_error(res):
                _BANNER_FILE_IDS.pop((bot_id, banner_name), None)
                continue
            logger.warning("edit_rich rejected; falling back to Mini App stub: %s", res)
            should_fallback_stub = True
            rich_rejected = True
            break

    if should_fallback_stub and isinstance(msg, Message):
        stub_markup = _build_miniapp_stub_markup()
        link_preview_opts = LinkPreviewOptions(is_disabled=True)
        status, res = await _run_edit_attempt(
            lambda: msg.edit_text(
                _RICH_API_STUB_TEXT,
                reply_markup=stub_markup,
                link_preview_options=link_preview_opts,
            ),
            chat_id=chat_id,
            context="edit_stub_fallback",
        )
        if status == "ok":
            return "edited"
        if status == "not_modified":
            return "not_modified"
        if status == "non_editable":
            should_fallback_send = True
        elif status == "bad_request" and rich_rejected:
            logger.warning("Mini App stub edit_text fallback failed; replacing message: %s", res)
            should_fallback_send = True
        else:
            if status == "bad_request":
                logger.warning("Mini App stub edit_text fallback failed: %s", res)
            return "failed"

    if not should_fallback_send or chat_id is None or bot is None:
        return "failed"

    old_msg_id = getattr(msg, "message_id", None) if isinstance(msg, Message) else None
    if rich_rejected:
        new_msg_id = await safe_send_message(
            bot,
            chat_id,
            _RICH_API_STUB_TEXT,
            reply_markup=_build_miniapp_stub_markup(),
        )
    else:
        new_msg_id = await send_rich_message(
            bot,
            chat_id,
            banner_name=banner_name,
            blocks=blocks,
        )
    if new_msg_id:
        if last_menu_cache is not None:
            last_menu_cache[chat_id] = new_msg_id
        if old_msg_id and old_msg_id != new_msg_id:
            with contextlib.suppress(Exception):
                await bot.delete_message(chat_id, old_msg_id)
        return "sent"
    return "failed"
