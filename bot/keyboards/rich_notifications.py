"""Telegram Bot API 10.5 RichMessage builders for proactive user notifications.

Matches the /start hub design system (heading + compact key-value table +
single primary action button, zero emojis, consistent tariff vocabulary,
explicit MSK timestamps, and bannerless cards to keep the chat calm).
"""

from __future__ import annotations

from datetime import datetime
from typing import Any

from aiogram.enums.button_style import ButtonStyle
from aiogram.types import (
    InputRichBlockBlockQuotation,
    InputRichBlockFooter,
    InputRichBlockParagraph,
    InputRichBlockSectionHeading,
    InputRichBlockTable,
)

from bot import texts
from bot.keyboards.notifications import build_miniapp_url
from bot.keyboards.rich_ui import _cell, _rich_button_blocks, format_balance_summary
from bot.keyboards.start import ButtonSpec
from utils.datetime_helpers import format_datetime_msk


def _kv_table(rows: list[tuple[str, Any]]) -> InputRichBlockTable:
    return InputRichBlockTable(
        is_bordered=True,
        is_striped=True,
        is_compact=True,
        cells=[[_cell(label, header=True), _cell(value)] for label, value in rows],
    )


def _quote(text: str) -> InputRichBlockBlockQuotation:
    return InputRichBlockBlockQuotation(blocks=[InputRichBlockParagraph(text=text)])


def _primary_webapp_button(
    label: str,
    *,
    tab: str,
    extra_params: dict[str, str | int] | None = None,
) -> list[Any]:
    params: dict[str, str | int] = {"tab": tab}
    if extra_params:
        params.update(extra_params)
    return _rich_button_blocks([
        [ButtonSpec(text=label, web_app_url=build_miniapp_url(params), style=ButtonStyle.PRIMARY)]
    ])


def _expiry_cell(expires_at: datetime | None) -> str:
    return format_datetime_msk(expires_at, "%d.%m.%Y %H:%M МСК") if expires_at is not None else "—"


def build_pre_expiry_rich_blocks(
    *,
    service_name: str,
    remaining_title: str,
    expires_at: datetime | None,
    countdown: str,
    autorenew_label: str,
    cta_text: str,
    cta_topup_amount: int | None = None,
    balance_line: str | None = None,
    note_text: str | None = None,
) -> list[Any]:
    """Build compact reminder card for 3d / 1d / 2h before subscription expiry."""
    rows: list[tuple[str, Any]] = [
        ("Действует до", _expiry_cell(expires_at)),
        ("Осталось", countdown),
        ("Автопродление", autorenew_label),
    ]
    if balance_line:
        rows.append(("Баланс", balance_line))

    blocks: list[Any] = [
        InputRichBlockSectionHeading(size=3, text=f"{service_name}: {remaining_title}"),
        _kv_table(rows),
    ]
    if note_text:
        blocks.append(_quote(note_text))
    blocks.extend(
        _primary_webapp_button(
            cta_text,
            tab="tariffs",
            extra_params={"topup": int(cta_topup_amount)} if cta_topup_amount else None,
        )
    )
    return blocks


def build_expired_rich_blocks(*, service_name: str) -> list[Any]:
    """Build card shown when Standard or White Internet expires."""
    return [
        InputRichBlockSectionHeading(size=3, text=f"{service_name}: подписка закончилась"),
        _kv_table([
            ("Статус", "Доступ приостановлен"),
        ]),
        InputRichBlockParagraph(text="Продлите подписку, чтобы возобновить доступ."),
        *_primary_webapp_button(texts.BTN_RESUME_ACCESS, tab="tariffs"),
    ]


def build_autorenewed_rich_blocks(
    *,
    service_name: str,
    devices: int,
    amount_rub: int,
    expires_at: datetime | None,
) -> list[Any]:
    """Build confirmation card for automatic subscription renewal."""
    rows: list[tuple[str, Any]] = [
        ("Тариф", f"{service_name} ({devices}\u00a0устр.)"),
        ("Списано", f"{amount_rub}\u00a0₽"),
        ("Срок", "30\u00a0дн."),
    ]
    if expires_at is not None:
        rows.append(("Действует до", _expiry_cell(expires_at)))
    return [
        InputRichBlockSectionHeading(size=3, text=f"{service_name}: подписка продлена"),
        _kv_table(rows),
        *_primary_webapp_button(texts.BTN_OPEN_CABINET, tab="connect"),
        InputRichBlockFooter(text="Продлено автоматически с баланса."),
    ]


def build_autorenew_failed_rich_blocks(
    *,
    service_name: str,
    due_rub: int,
    available_rub: int,
    shortfall_rub: int,
    topup_amount: int,
    debt_part: str = "",
) -> list[Any]:
    """Build actionable insufficient-funds card when auto-renewal cannot run."""
    avail_text = f"{available_rub}\u00a0₽{debt_part}"
    cta = f"Пополнить {int(topup_amount)}\u00a0₽" if topup_amount > 0 else texts.BTN_TOPUP_BALANCE
    return [
        InputRichBlockSectionHeading(size=3, text="Автопродление не удалось"),
        _kv_table([
            ("Тариф", service_name),
            ("Нужно", f"{due_rub}\u00a0₽"),
            ("Доступно", avail_text),
            ("Не хватает", f"{shortfall_rub}\u00a0₽"),
        ]),
        _quote("Пополните баланс, чтобы доступ не отключился."),
        *_primary_webapp_button(
            cta,
            tab="tariffs",
            extra_params={"topup": int(topup_amount)} if topup_amount > 0 else None,
        ),
    ]


def build_topup_rich_blocks(
    *,
    amount_rub: int,
    real_available: int,
    bonus_available: int,
    debt_rub: int = 0,
    auto_purchase_error: str | None = None,
    auto_purchase_failed: bool = False,
) -> list[Any]:
    """Build balance top-up card (plain success or failed auto-purchase notice)."""
    title = f"Баланс пополнен на {amount_rub}\u00a0₽" if auto_purchase_failed else "Баланс пополнен"
    blocks: list[Any] = [
        InputRichBlockSectionHeading(size=3, text=title),
        _kv_table([
            ("Баланс", format_balance_summary(real_available, bonus_available, debt_rub)),
        ]),
    ]
    if auto_purchase_failed:
        detail = (
            f"Тариф не подключился сам. Причина: {auto_purchase_error}"
            if auto_purchase_error
            else "Деньги на счёте, тариф не подключился сам."
        )
        blocks.append(_quote(detail))
    blocks.extend(_primary_webapp_button(texts.BTN_OPEN_TARIFFS, tab="tariffs"))
    return blocks


def build_purchase_rich_blocks(
    *,
    operation_title: str,
    tariff_name: str,
    duration_text: str,
    expires_at: datetime | None,
    charged_rub: int,
    real_available: int,
    bonus_available: int,
    debt_rub: int = 0,
) -> list[Any]:
    """Build receipt card for purchases, renewals, upgrades, and traffic packs."""
    rows: list[tuple[str, Any]] = [
        ("Тариф", tariff_name),
        ("Срок", duration_text),
    ]
    if expires_at is not None:
        rows.append(("Действует до", _expiry_cell(expires_at)))
    rows.extend([
        ("Списано", f"{charged_rub}\u00a0₽"),
        ("Баланс", format_balance_summary(real_available, bonus_available, debt_rub)),
    ])
    return [
        InputRichBlockSectionHeading(size=3, text=operation_title),
        _kv_table(rows),
        *_primary_webapp_button(texts.BTN_MINIAPP_CONNECT, tab="connect"),
    ]


def build_referral_bonus_rich_blocks(
    *,
    bonus_rub: int,
    rate_pct: int | None = None,
    bonus_balance: int | None = None,
    tier_name: str | None = None,
    new_rate_pct: int | None = None,
) -> list[Any]:
    """Build referral reward card preserving canonical English tier names."""
    is_detailed = rate_pct is not None and bonus_balance is not None
    is_upgrade = bool(is_detailed and tier_name and new_rate_pct is not None)
    title = "Друг оплатил заказ" if is_detailed else "Бонус за друга"

    credited = f"+{bonus_rub}\u00a0₽ ({rate_pct}%)" if rate_pct is not None else f"+{bonus_rub}\u00a0₽"
    rows: list[tuple[str, Any]] = [("Начислено", credited)]
    if bonus_balance is not None:
        rows.append(("Бонусный баланс", f"{bonus_balance}\u00a0₽"))
    if is_upgrade:
        rows.append(("Новый уровень", f"{tier_name} ({new_rate_pct}%)"))

    blocks: list[Any] = [
        InputRichBlockSectionHeading(size=3, text=title),
        _kv_table(rows),
        *_primary_webapp_button(texts.BTN_OPEN_PROFILE, tab="profile"),
    ]
    if is_detailed:
        blocks.append(InputRichBlockFooter(text="Бонусами можно оплатить до 100% любого заказа."))
    return blocks


def build_referral_onboarding_rich_blocks(
    *,
    referred_user: str,
    rate_pct: int,
) -> list[Any]:
    """Build card shown to inviter when a friend joins by referral link."""
    return [
        InputRichBlockSectionHeading(size=3, text="По вашей ссылке пришёл друг"),
        _kv_table([
            ("Пользователь", referred_user),
            ("Ваша ставка", f"{rate_pct}%"),
        ]),
        *_primary_webapp_button(texts.BTN_OPEN_REFERRALS, tab="more"),
        InputRichBlockFooter(text="Бонус начислится после оплаты заказа."),
    ]


def build_wi_traffic_alert_rich_blocks(*, exhausted: bool) -> list[Any]:
    """Build card for White Internet 90% warning or quota exhaustion."""
    if exhausted:
        title = "Белый интернет: трафик закончился"
        status_label = "Закончился"
        hint = "Докупите пакет (+10, +25 или +50 ГБ) в разделе «Тарифы»."
    else:
        title = "Белый интернет: осталось 10% трафика"
        status_label = "Осталось 10%"
        hint = "Докупите пакет (+10, +25 или +50 ГБ) в разделе «Тарифы», чтобы доступ не прервался."
    return [
        InputRichBlockSectionHeading(size=3, text=title),
        _kv_table([
            ("Трафик", status_label),
        ]),
        InputRichBlockParagraph(text=hint),
        *_primary_webapp_button(texts.BTN_OPEN_TARIFFS, tab="tariffs"),
    ]


def build_mass_bonus_rich_blocks(*, amount_rub: int, reason: str) -> list[Any]:
    """Build card for admin mass bonus grant."""
    return [
        InputRichBlockSectionHeading(size=3, text=f"Начислен бонус +{amount_rub}\u00a0₽"),
        _kv_table([
            ("Начислено", f"+{amount_rub}\u00a0₽"),
            ("Комментарий", reason or "Начисление от администратора"),
        ]),
        *_primary_webapp_button(texts.BTN_OPEN_PROFILE, tab="profile"),
    ]


def build_mass_extend_rich_blocks(*, scope_label: str, days: int, reason: str) -> list[Any]:
    """Build card for admin mass subscription extension."""
    return [
        InputRichBlockSectionHeading(size=3, text=f"{scope_label}: подписка продлена"),
        _kv_table([
            ("Добавлено", f"+{days}\u00a0дн."),
            ("Комментарий", reason or "Продление от администратора"),
        ]),
        *_primary_webapp_button(texts.BTN_OPEN_CABINET, tab="connect"),
    ]
