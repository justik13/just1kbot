"""Keyboards for Mini App entry point."""

from __future__ import annotations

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
) -> InlineKeyboardMarkup:
    """Inline keyboard with Mini App entry, optional copyable sub URL, referral share, support, MTProto, and admin."""
    rows: list[list[InlineKeyboardButton]] = [
        [
            InlineKeyboardButton(
                text=connect_btn_text,
                web_app=WebAppInfo(url=miniapp_url),
            )
        ]
    ]
    clean_sub_url = str(sub_url).strip() if sub_url else ""
    if clean_sub_url:
        rows.append(
            [
                InlineKeyboardButton(
                    text=texts.BTN_COPY_SUB_URL,
                    copy_text=CopyTextButton(text=clean_sub_url),
                )
            ]
        )
    if admin_url and str(admin_url).strip():
        rows.append(
            [
                InlineKeyboardButton(
                    text="Админ-панель",
                    web_app=WebAppInfo(url=str(admin_url).strip()),
                )
            ]
        )
    clean_ref_url = str(referral_share_url).strip() if referral_share_url else ""
    clean_support_url = str(support_url).strip() if support_url else ""
    if clean_ref_url and clean_support_url:
        rows.append(
            [
                InlineKeyboardButton(text="Пригласить друга", url=clean_ref_url),
                InlineKeyboardButton(text=texts.BTN_SUPPORT, url=clean_support_url),
            ]
        )
    elif clean_ref_url:
        rows.append([InlineKeyboardButton(text="Пригласить друга", url=clean_ref_url)])
    elif clean_support_url:
        rows.append([InlineKeyboardButton(text=texts.BTN_WRITE_SUPPORT, url=clean_support_url)])

    if mtproto_url and str(mtproto_url).strip():
        rows.append(
            [
                InlineKeyboardButton(
                    text="Доступ к Telegram",
                    url=str(mtproto_url).strip(),
                )
            ]
        )
    rows.append(
        [
            InlineKeyboardButton(
                text="Статус серверов",
                callback_data="servers_status",
            )
        ]
    )
    return InlineKeyboardMarkup(inline_keyboard=rows)


def build_servers_status_inline_keyboard(miniapp_status_url: str) -> InlineKeyboardMarkup:
    """Inline keyboard for editing the status summary message in place."""
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(text="Обновить", callback_data="servers_status_refresh"),
                InlineKeyboardButton(text="Назад", callback_data="servers_status_back"),
            ],
            [
                InlineKeyboardButton(
                    text="Открыть историю в кабинете",
                    web_app=WebAppInfo(url=miniapp_status_url),
                )
            ],
        ]
    )
