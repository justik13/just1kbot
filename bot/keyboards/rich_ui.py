"""Telegram Bot API 10.5 RichMessage builders and safe delivery helpers.

Keeps HTML fallback intact so older Telegram clients or transient API errors
never break /start, server status, or the fallback menu.
"""

from __future__ import annotations

import contextlib
from datetime import datetime, timedelta, timezone
import logging
from pathlib import Path
from typing import Any

from aiogram.enums.button_style import ButtonStyle
from aiogram.exceptions import TelegramBadRequest
from aiogram.types import (
    CallbackQuery,
    CopyTextButton,
    FSInputFile,
    InlineKeyboardMarkup,
    InputMediaPhoto,
    InputRichBlockBlockQuotation,
    InputRichBlockButtons,
    InputRichBlockDetails,
    InputRichBlockFooter,
    InputRichBlockList,
    InputRichBlockListItem,
    InputRichBlockParagraph,
    InputRichBlockPhoto,
    InputRichBlockTable,
    InputRichMessage,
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
from utils.telegram import safe_send_message, sanitize_reply_markup

logger = logging.getLogger(__name__)

_BANNER_DIR = Path(__file__).resolve().parents[1] / "assets" / "banners"
_BANNER_FILES: dict[str, str] = {
    "start": "start.jpg",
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


def _cell(
    value: Any,
    *,
    header: bool = False,
    align: str = "left",
    bold: bool = False,
) -> RichBlockTableCell:
    content = RichTextBold(text=value) if (isinstance(value, str) and (bold or header)) else value
    return RichBlockTableCell(align=align, valign="middle", text=content, is_header=header)


def _numbered_list(steps: list[str]) -> InputRichBlockList:
    return InputRichBlockList(
        items=[
            InputRichBlockListItem(
                value=idx,
                blocks=[InputRichBlockParagraph(text=step)],
            )
            for idx, step in enumerate(steps, start=1)
        ]
    )


def _safe_rich_button(
    text: str,
    *,
    style: str | None = None,
    url: str | None = None,
    callback_data: str | None = None,
    web_app_url: str | None = None,
    copy_text: str | None = None,
) -> RichMessageButton:
    label = (text or "").strip() or "—"
    if copy_text is not None:
        cp = str(copy_text)
        if not (1 <= len(cp) <= 256):
            logger.error(
                "RICH_BUTTON_COPY_TEXT_OVERFLOW: button '%s' len=%s (must be 1..256)",
                label,
                len(cp),
            )
            return RichMessageButton(text=label, callback_data="alert:copy_too_long", style=style)
        return RichMessageButton(text=label, copy_text=CopyTextButton(text=cp), style=style)
    if web_app_url is not None:
        return RichMessageButton(text=label, web_app=WebAppInfo(url=web_app_url), style=style)
    if url is not None:
        return RichMessageButton(text=label, url=url, style=style)
    if callback_data is not None:
        cb = str(callback_data)
        if len(cb.encode("utf-8")) > 64:
            logger.critical("RICH_BUTTON_CALLBACK_OVERFLOW: button '%s' exceeds 64 bytes", label)
            cb = "ignore"
        return RichMessageButton(text=label, callback_data=cb, style=style)
    return RichMessageButton(text=label, callback_data="ignore", style=style)


def _banner_photo_block(bot_id: int | None, banner_name: str | None) -> InputRichBlockPhoto | None:
    if not banner_name or banner_name not in _BANNER_FILES:
        return None
    if bot_id is not None:
        cached = _BANNER_FILE_IDS.get((bot_id, banner_name))
        if cached:
            return InputRichBlockPhoto(photo=InputMediaPhoto(media=cached))
    path = _BANNER_DIR / _BANNER_FILES[banner_name]
    if not path.is_file():
        return None
    return InputRichBlockPhoto(photo=InputMediaPhoto(media=FSInputFile(path)))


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
) -> InputRichMessage:
    photo_blk = _banner_photo_block(bot_id, banner_name)
    full_blocks = [photo_blk, *blocks] if photo_blk is not None else blocks
    return InputRichMessage(blocks=full_blocks)


def _parse_iso_dt(raw: object) -> datetime | None:
    text = str(raw or "").strip()
    if not text:
        return None
    try:
        dt = datetime.fromisoformat(text[:-1] + "+00:00" if text.endswith("Z") else text)
        return dt if dt.tzinfo is not None else dt.replace(tzinfo=timezone.utc)
    except ValueError:
        return None


def _rich_time(dt: datetime | None, *, fmt: str = "d", fallback: str = "") -> RichTextDateTime | str:
    if dt is None:
        return fallback
    return RichTextDateTime(
        text=fallback or dt.strftime("%d.%m"),
        unix_time=int(dt.timestamp()),
        date_time_format=fmt,
    )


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
    balance_value: str,
    balance_detail: str,
    std_kpi: Any,
    std_detail: Any = None,
    wi_kpi: Any,
    wi_detail: Any = None,
    ref_summary: str,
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
                InputRichBlockBlockQuotation(
                    blocks=[InputRichBlockParagraph(text=g_parts)]
                )
            )

    greeting = f"Профиль · {greeting_name}" if greeting_name else "Профиль"
    blocks.append(InputRichBlockParagraph(text=greeting))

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
            is_striped=False,
            is_compact=True,
            cells=[
                [
                    _cell("Баланс", header=True, align="center"),
                    _cell("Стандарт", header=True, align="center"),
                    _cell("Белый интернет", header=True, align="center"),
                ],
                [
                    _cell(balance_value, align="center"),
                    _cell(std_kpi, align="center"),
                    _cell(wi_kpi, align="center"),
                ],
            ],
        )
    )

    detail_parts: list[Any] = [RichTextBold(text="Детали"), "\n", balance_detail]
    if std_detail or wi_detail:
        detail_parts.append("\n")
        if std_detail:
            detail_parts.extend(std_detail if isinstance(std_detail, list) else [std_detail])
        if std_detail and wi_detail:
            detail_parts.append(" · ")
        if wi_detail:
            detail_parts.extend(wi_detail if isinstance(wi_detail, list) else [wi_detail])
    detail_parts.extend(["\n", ref_summary])
    if action_hint_plain:
        detail_parts.extend(["\n", action_hint_plain])
    blocks.append(InputRichBlockParagraph(text=detail_parts))

    blocks.append(
        InputRichBlockDetails(
            summary="Как подключить",
            is_open=False,
            blocks=[
                _numbered_list([
                    "Нажмите «Подключить» ниже.",
                    "Выберите INCY или Happ и добавьте профиль.",
                    "Если приложение не открылось, скопируйте ссылку вручную.",
                ])
            ],
        )
    )

    blocks.append(
        InputRichBlockButtons(
            buttons=[
                _safe_rich_button(
                    connect_btn_text,
                    web_app_url=miniapp_url,
                    style=ButtonStyle.PRIMARY.value,
                )
            ]
        )
    )

    clean_sub = str(sub_url).strip() if sub_url else ""
    status_btn = _safe_rich_button("Статус серверов", callback_data="servers_status")
    if clean_sub:
        blocks.append(
            InputRichBlockButtons(
                buttons=[
                    _safe_rich_button(texts.BTN_COPY_SUB_URL, copy_text=clean_sub),
                    status_btn,
                ]
            )
        )
    else:
        blocks.append(InputRichBlockButtons(buttons=[status_btn]))

    if admin_url and str(admin_url).strip():
        blocks.append(
            InputRichBlockButtons(
                buttons=[
                    _safe_rich_button("Админ-панель", web_app_url=str(admin_url).strip())
                ]
            )
        )

    clean_ref = str(referral_share_url).strip() if referral_share_url else ""
    clean_sup = str(support_url).strip() if support_url else ""
    if clean_ref and clean_sup:
        blocks.append(
            InputRichBlockButtons(
                buttons=[
                    _safe_rich_button("Пригласить друга", url=clean_ref),
                    _safe_rich_button(texts.BTN_SUPPORT, url=clean_sup),
                ]
            )
        )
    elif clean_ref:
        blocks.append(
            InputRichBlockButtons(buttons=[_safe_rich_button("Пригласить друга", url=clean_ref)])
        )
    elif clean_sup:
        blocks.append(
            InputRichBlockButtons(buttons=[_safe_rich_button(texts.BTN_WRITE_SUPPORT, url=clean_sup)])
        )

    if mtproto_url and str(mtproto_url).strip():
        blocks.append(
            InputRichBlockButtons(
                buttons=[
                    _safe_rich_button("Доступ к Telegram", url=str(mtproto_url).strip())
                ]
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

    ref_now = _parse_iso_dt(payload.get("updated_at"))
    blocks: list[Any] = []
    head_text = f"{summary}. {subtitle}" if subtitle else summary
    blocks.append(InputRichBlockParagraph(text=head_text))

    banner = payload.get("banner")
    if isinstance(banner, dict) and banner.get("text"):
        b_parts: list[Any] = [RichTextBold(text=str(banner["text"]).strip())]
        ends_dt = _parse_iso_dt(banner.get("ends_at"))
        if ends_dt is not None:
            fmt = "dt" if (ref_now is not None and (ends_dt - ref_now) >= timedelta(hours=24)) else "t"
            b_parts.extend([
                " до ",
                _rich_time(ends_dt, fmt=fmt, fallback=str(banner.get("ends_label") or "")),
            ])
        elif banner.get("ends_label"):
            b_parts.append(f" (до {banner['ends_label']})")
        blocks.append(
            InputRichBlockBlockQuotation(blocks=[InputRichBlockParagraph(text=b_parts)])
        )

    if not items:
        blocks.append(InputRichBlockParagraph(text="Список локаций пока пуст."))
    elif not display_items:
        blocks.append(InputRichBlockParagraph(text="🟢 Все локации работают штатно."))
        last_inc = payload.get("last_incident")
        if isinstance(last_inc, dict) and last_inc.get("text"):
            inc_label = "Текущий сбой" if last_inc.get("active") else "Последний сбой"
            blocks.append(InputRichBlockParagraph(text=f"{inc_label}: {last_inc['text']}"))
    else:
        rows = [
            [
                _cell("Локация", header=True),
                _cell("Статус", header=True),
                _cell("Посл. сбой", header=True, align="right"),
            ]
        ]
        for item in display_items:
            emoji = str(item.get("emoji") or "•")
            name = str(item.get("name") or "Локация")
            label = str(item.get("label") or "")
            last_text = _short_last_incident(item.get("last_incident"))
            rows.append([
                _cell(name),
                _cell(f"{emoji} {label}"),
                _cell(last_text, align="right"),
            ])
        blocks.append(
            InputRichBlockTable(
                is_bordered=True,
                is_striped=True,
                is_compact=True,
                cells=rows,
            )
        )
        blocks.append(
            InputRichBlockDetails(
                summary="Что значат статусы",
                is_open=False,
                blocks=[
                    InputRichBlockParagraph(
                        text=(
                            "Инфраструктура подключения — общий маршрут, через который работают все локации.\n"
                            "🟢 Работает · 🟡 Перебои · 🔴 Сбой · ⚪ Техработы\n"
                            "История за 30 дней доступна в кабинете."
                        )
                    )
                ],
            )
        )

    blocks.append(
        InputRichBlockButtons(
            buttons=[
                _safe_rich_button(
                    "Обновить",
                    callback_data="servers_status_refresh",
                    style=ButtonStyle.PRIMARY.value,
                ),
                _safe_rich_button("← Назад", callback_data="servers_status_back"),
            ]
        )
    )
    blocks.append(
        InputRichBlockButtons(
            buttons=[
                _safe_rich_button("Открыть историю в кабинете", web_app_url=miniapp_status_url)
            ]
        )
    )

    if ref_now is not None:
        blocks.append(
            InputRichBlockFooter(
                text=[
                    "Обновлено ",
                    _rich_time(ref_now, fmt="t", fallback=ref_now.strftime("%H:%M")),
                ]
            )
        )
    return blocks


def build_fallback_rich_blocks(
    *,
    miniapp_url: str,
    admin_url: str | None = None,
    mtproto_url: str | None = None,
    support_url: str | None = None,
) -> list[Any]:
    """Build fallback menu RichMessage blocks guiding users to the Mini App."""
    blocks: list[Any] = [
        InputRichBlockParagraph(
            text="Управление подпиской, устройствами и оплатой перенесено в кабинет внутри Telegram."
        ),
        InputRichBlockDetails(
            summary="Как открыть кабинет (3 шага)",
            is_open=True,
            blocks=[
                _numbered_list([
                    "Нажмите «Открыть кабинет» ниже или кнопку «Подключить» слева от поля ввода.",
                    "Подтвердите открытие, если Telegram спросит.",
                    "Если кабинет не загружается, проверьте «Статус серверов» или напишите в поддержку.",
                ])
            ],
        ),
        InputRichBlockButtons(
            buttons=[
                _safe_rich_button(
                    texts.BTN_OPEN_CABINET,
                    web_app_url=miniapp_url,
                    style=ButtonStyle.PRIMARY.value,
                )
            ]
        ),
    ]

    status_btn = _safe_rich_button("Статус серверов", callback_data="servers_status")
    clean_sup = str(support_url).strip() if support_url else ""
    if clean_sup:
        blocks.append(
            InputRichBlockButtons(
                buttons=[status_btn, _safe_rich_button(texts.BTN_SUPPORT, url=clean_sup)]
            )
        )
    else:
        blocks.append(InputRichBlockButtons(buttons=[status_btn]))

    if admin_url and str(admin_url).strip():
        blocks.append(
            InputRichBlockButtons(
                buttons=[_safe_rich_button("Админ-панель", web_app_url=str(admin_url).strip())]
            )
        )
    if mtproto_url and str(mtproto_url).strip():
        blocks.append(
            InputRichBlockButtons(
                buttons=[_safe_rich_button("Доступ к Telegram", url=str(mtproto_url).strip())]
            )
        )
    blocks.append(
        InputRichBlockButtons(
            buttons=[_safe_rich_button("← Главное меню", callback_data="servers_status_back")]
        )
    )
    return blocks


def _is_bad_file_id_error(exc: Exception) -> bool:
    low = str(exc).lower()
    return any(marker in low for marker in _BAD_FILE_ID_MARKERS)


async def send_rich_or_html(
    bot,
    chat_id: int,
    *,
    banner_name: str | None,
    blocks: list[Any],
    fallback_html: str,
    fallback_markup: InlineKeyboardMarkup | None,
) -> int | None:
    """Send a RichMessage (reusing cached banner file_id), falling back to HTML on error."""
    bot_id = getattr(bot, "id", None)
    if bot is not None:
        for attempt in range(2):
            rich_msg = _with_banner(bot_id, banner_name, blocks)
            try:
                sent = await bot.send_rich_message(chat_id=chat_id, rich_message=rich_msg)
                _cache_banner_file_id(bot_id, banner_name, sent)
                return sent if isinstance(sent, int) else getattr(sent, "message_id", None)
            except TelegramBadRequest as exc:
                if attempt == 0 and bot_id is not None and banner_name and _is_bad_file_id_error(exc):
                    _BANNER_FILE_IDS.pop((bot_id, banner_name), None)
                    continue
                logger.warning("send_rich_message rejected; falling back to HTML: %s", exc)
                break
            except Exception as exc:
                logger.warning("send_rich_message failed; falling back to HTML: %s", exc)
                break

    sent = await safe_send_message(bot, chat_id, fallback_html, reply_markup=fallback_markup)
    return sent if isinstance(sent, int) else getattr(sent, "message_id", None)


async def edit_rich_or_html(
    callback: CallbackQuery,
    *,
    banner_name: str | None,
    blocks: list[Any],
    fallback_html: str,
    fallback_markup: InlineKeyboardMarkup | None,
    last_menu_cache: Any = None,
) -> str:
    """Edit message in place with RichMessage; fall back to HTML or send+delete only when required.

    Returns: "edited", "not_modified", "sent", or "failed".
    """
    msg = callback.message
    bot = callback.bot
    bot_id = getattr(bot, "id", None)
    chat_id = getattr(getattr(msg, "chat", None), "id", None)
    if chat_id is None and callback.from_user is not None:
        chat_id = callback.from_user.id

    should_fallback_send = not isinstance(msg, Message)
    should_fallback_html = False

    if isinstance(msg, Message) and bot is not None:
        for attempt in range(2):
            rich_msg = _with_banner(bot_id, banner_name, blocks)
            try:
                edited = await bot.edit_message_text(
                    chat_id=msg.chat.id,
                    message_id=msg.message_id,
                    rich_message=rich_msg,
                )
                _cache_banner_file_id(bot_id, banner_name, edited)
                return "edited"
            except TelegramBadRequest as exc:
                err_low = str(exc).lower()
                if "message is not modified" in err_low:
                    return "not_modified"
                if attempt == 0 and bot_id is not None and banner_name and _is_bad_file_id_error(exc):
                    _BANNER_FILE_IDS.pop((bot_id, banner_name), None)
                    continue
                if any(marker in err_low for marker in _NON_EDITABLE_TG_MARKERS):
                    should_fallback_send = True
                    logger.debug("edit_rich non-editable message; replacing: %s", exc)
                    break
                logger.warning("edit_rich TelegramBadRequest; falling back to HTML: %s", exc)
                should_fallback_html = True
                break
            except Exception as exc:
                logger.warning("edit_rich unexpected error; falling back to HTML: %s", exc)
                should_fallback_html = True
                break

    if should_fallback_html and isinstance(msg, Message):
        clean_markup = sanitize_reply_markup(fallback_markup)
        try:
            await msg.edit_text(fallback_html, reply_markup=clean_markup, parse_mode="HTML")
            return "edited"
        except TelegramBadRequest as exc:
            err_low = str(exc).lower()
            if "message is not modified" in err_low:
                return "not_modified"
            if any(marker in err_low for marker in _NON_EDITABLE_TG_MARKERS):
                should_fallback_send = True
            else:
                logger.warning("HTML edit_text fallback failed: %s", exc)
                return "failed"
        except Exception as exc:
            logger.warning("HTML edit_text fallback unexpected error: %s", exc)
            return "failed"

    if not should_fallback_send or chat_id is None or bot is None:
        return "failed"

    old_msg_id = getattr(msg, "message_id", None) if isinstance(msg, Message) else None
    new_msg_id = await send_rich_or_html(
        bot,
        chat_id,
        banner_name=banner_name,
        blocks=blocks,
        fallback_html=fallback_html,
        fallback_markup=fallback_markup,
    )
    if new_msg_id:
        if last_menu_cache is not None:
            last_menu_cache[chat_id] = new_msg_id
        if old_msg_id and old_msg_id != new_msg_id:
            with contextlib.suppress(Exception):
                await bot.delete_message(chat_id, old_msg_id)
        return "sent"
    return "failed"
