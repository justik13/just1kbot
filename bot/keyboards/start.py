"""Keyboards for Mini App entry point."""

from __future__ import annotations

from aiogram.enums.button_style import ButtonStyle
from aiogram.types import (
    CopyTextButton,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    WebAppInfo,
)

from bot import texts


def build_start_inline_keyboard(
    miniapp_url: str,
    mtproto_url: str | None = None,
    referral_share_url: str | None = None,
    connect_btn_text: str = texts.BTN_MINIAPP_CONNECT,
    admin_url: str | None = None,
    sub_url: str | None = None,
    support_url: str | None = None,
    *,
    is_fallback: bool = False,
) -> InlineKeyboardMarkup:
    """Inline keyboard for /start hub and fallback view (Bot API 9.4 styles, no Premium icons)."""
    primary_label = f"{connect_btn_text} ↗" if not connect_btn_text.endswith("↗") else connect_btn_text
    rows: list[list[InlineKeyboardButton]] = [
        [
            InlineKeyboardButton(
                text=primary_label,
                web_app=WebAppInfo(url=miniapp_url),
                style=ButtonStyle.PRIMARY,
            )
        ]
    ]
    clean_sub_url = str(sub_url).strip() if sub_url else ""
    clean_ref_url = str(referral_share_url).strip() if referral_share_url else ""
    clean_support_url = str(support_url).strip() if support_url else ""
    clean_admin_url = str(admin_url).strip() if admin_url else ""
    clean_mtproto_url = str(mtproto_url).strip() if mtproto_url else ""

    status_btn = InlineKeyboardButton(
        text="◉ Статус серверов",
        callback_data="servers_status",
    )

    if is_fallback:
        if clean_support_url:
            rows.append(
                [
                    status_btn,
                    InlineKeyboardButton(text=f"✉ {texts.BTN_SUPPORT}", url=clean_support_url),
                ]
            )
        else:
            rows.append([status_btn])
        if clean_admin_url:
            rows.append(
                [
                    InlineKeyboardButton(
                        text="Админ-панель ↗",
                        web_app=WebAppInfo(url=clean_admin_url),
                    )
                ]
            )
        if clean_mtproto_url:
            rows.append(
                [
                    InlineKeyboardButton(
                        text="↗ Доступ к Telegram",
                        url=clean_mtproto_url,
                    )
                ]
            )
        rows.append(
            [
                InlineKeyboardButton(
                    text="← Главное меню",
                    callback_data="servers_status_back",
                )
            ]
        )
        return InlineKeyboardMarkup(inline_keyboard=rows)

    if clean_sub_url:
        rows.append(
            [
                InlineKeyboardButton(
                    text=f"⧉ {texts.BTN_COPY_SUB_URL}",
                    copy_text=CopyTextButton(text=clean_sub_url),
                ),
                status_btn,
            ]
        )
    else:
        rows.append([status_btn])

    if clean_admin_url:
        rows.append(
            [
                InlineKeyboardButton(
                    text="Админ-панель ↗",
                    web_app=WebAppInfo(url=clean_admin_url),
                )
            ]
        )

    if clean_ref_url and clean_support_url:
        rows.append(
            [
                InlineKeyboardButton(text="+ Пригласить друга", url=clean_ref_url),
                InlineKeyboardButton(text=f"✉ {texts.BTN_SUPPORT}", url=clean_support_url),
            ]
        )
    elif clean_ref_url:
        rows.append([InlineKeyboardButton(text="+ Пригласить друга", url=clean_ref_url)])
    elif clean_support_url:
        rows.append([InlineKeyboardButton(text=f"✉ {texts.BTN_WRITE_SUPPORT}", url=clean_support_url)])

    if clean_mtproto_url:
        rows.append(
            [
                InlineKeyboardButton(
                    text="↗ Доступ к Telegram",
                    url=clean_mtproto_url,
                )
            ]
        )
    return InlineKeyboardMarkup(inline_keyboard=rows)


def build_servers_status_inline_keyboard(miniapp_status_url: str) -> InlineKeyboardMarkup:
    """Inline keyboard for editing the status summary message in place."""
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(
                    text="↻ Обновить",
                    callback_data="servers_status_refresh",
                    style=ButtonStyle.PRIMARY,
                ),
                InlineKeyboardButton(text="← Назад", callback_data="servers_status_back"),
            ],
            [
                InlineKeyboardButton(
                    text="Открыть историю в кабинете ↗",
                    web_app=WebAppInfo(url=miniapp_status_url),
                )
            ],
        ]
    )
