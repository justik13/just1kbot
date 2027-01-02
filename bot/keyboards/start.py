"""Shared button specs for RichMessage entry points."""

from __future__ import annotations

from dataclasses import dataclass

from aiogram.enums.button_style import ButtonStyle

from bot import texts


@dataclass(frozen=True, slots=True)
class ButtonSpec:
    """Button description for RichMessage button blocks."""

    text: str
    style: ButtonStyle | None = None
    url: str | None = None
    callback_data: str | None = None
    web_app_url: str | None = None
    copy_text: str | None = None


def _utility_button_row(
    admin_url: str | None,
    mtproto_url: str | None,
) -> list[ButtonSpec] | None:
    clean_admin = str(admin_url).strip() if admin_url else ""
    clean_mtproto = str(mtproto_url).strip() if mtproto_url else ""
    buttons: list[ButtonSpec] = []
    if clean_admin:
        buttons.append(ButtonSpec(text="Админ-панель", web_app_url=clean_admin))
    if clean_mtproto:
        buttons.append(ButtonSpec(text="Доступ к Telegram", url=clean_mtproto))
    return buttons or None


def build_start_button_rows(
    miniapp_url: str,
    mtproto_url: str | None = None,
    referral_share_url: str | None = None,
    connect_btn_text: str = texts.BTN_MINIAPP_CONNECT,
    admin_url: str | None = None,
    sub_url: str | None = None,
    support_url: str | None = None,
    *,
    is_fallback: bool = False,
    show_back_btn: bool = True,
) -> list[list[ButtonSpec]]:
    """Single source of truth for /start and fallback RichMessage button rows."""
    rows: list[list[ButtonSpec]] = [
        [ButtonSpec(text=connect_btn_text, web_app_url=miniapp_url, style=ButtonStyle.PRIMARY)]
    ]
    clean_sub_url = str(sub_url).strip() if sub_url else ""
    clean_ref_url = str(referral_share_url).strip() if referral_share_url else ""
    clean_support_url = str(support_url).strip() if support_url else ""
    status_btn = ButtonSpec(text="Статус серверов", callback_data="servers_status")

    if is_fallback:
        if clean_support_url:
            rows.append([status_btn, ButtonSpec(text=texts.BTN_SUPPORT, url=clean_support_url)])
        else:
            rows.append([status_btn])
        util_row = _utility_button_row(admin_url, mtproto_url)
        if util_row is not None:
            rows.append(util_row)
        if show_back_btn:
            rows.append([ButtonSpec(text="← Главное меню", callback_data="servers_status_back")])
        return rows

    if clean_sub_url:
        rows.append([
            ButtonSpec(text=texts.BTN_COPY_SUB_URL, copy_text=clean_sub_url),
            status_btn,
        ])
    else:
        rows.append([status_btn])

    if clean_ref_url and clean_support_url:
        rows.append([
            ButtonSpec(text="Пригласить друга", url=clean_ref_url),
            ButtonSpec(text=texts.BTN_SUPPORT, url=clean_support_url),
        ])
    elif clean_ref_url:
        rows.append([ButtonSpec(text="Пригласить друга", url=clean_ref_url)])
    elif clean_support_url:
        rows.append([ButtonSpec(text=texts.BTN_WRITE_SUPPORT, url=clean_support_url)])

    util_row = _utility_button_row(admin_url, mtproto_url)
    if util_row is not None:
        rows.append(util_row)
    return rows


def build_servers_status_button_rows(miniapp_status_url: str) -> list[list[ButtonSpec]]:
    """Single source of truth for server status RichMessage button rows."""
    return [
        [
            ButtonSpec(
                text="Обновить",
                callback_data="servers_status_refresh",
                style=ButtonStyle.PRIMARY,
            ),
            ButtonSpec(text="← Назад", callback_data="servers_status_back"),
        ],
        [
            ButtonSpec(
                text="Открыть историю в кабинете",
                web_app_url=miniapp_status_url,
            )
        ],
    ]
