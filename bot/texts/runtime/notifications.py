"""Domain texts for runtime/notifications.py."""
from __future__ import annotations

NOTIFY_1D = """<b>Стандарт: осталось менее суток</b>

Действует до: <b>{date}</b>
Осталось: {countdown}"""

NOTIFY_2H = """<b>Стандарт: осталось менее 2 часов</b>

Действует до: <b>{date}</b>
Осталось: {countdown}"""

NOTIFY_3D = """<b>Стандарт: осталось менее 3 дней</b>

Действует до: <b>{date}</b>
Осталось: {countdown}"""

NOTIFY_EXPIRED = """<b>Стандарт: подписка закончилась</b>

Доступ приостановлен. Продлите подписку, чтобы возобновить доступ."""

NOTIFY_STANDARD_AUTORENEWED = """<b>Стандарт: подписка продлена</b>

Тариф: <b>Стандарт ({devices} устр.)</b>
Списано: <b>{amount} ₽</b>
Срок: 30 дн.
Действует до: <b>{date}</b>

<i>Продлено автоматически с баланса.</i>"""

REFERRAL_ONBOARDING_NOTIFICATION = """<b>По вашей ссылке пришёл друг</b>

Пользователь: <b>{referred_user}</b>
Когда он оплатит заказ, вам придёт <b>{rate_pct}%</b> бонусами на баланс."""

REFERRAL_BONUS_ACCREDITED = "<b>Бонус за друга</b>\n\nДруг пополнил баланс. Вам зачислено <b>+{bonus} ₽</b> бонусами."

REFERRAL_BONUS_ACCREDITED_DETAILED = """<b>Друг оплатил заказ</b>

Вам начислено: <b>+{bonus} ₽</b> ({rate_pct}%)
Бонусный баланс: <b>{bonus_balance} ₽</b>

<i>Бонусами можно оплатить до 100% любого заказа.</i>"""

REFERRAL_BONUS_WITH_UPGRADE_NOTIFICATION = """<b>Друг оплатил заказ</b>

Вам начислено: <b>+{bonus} ₽</b> ({rate_pct}%)
Бонусный баланс: <b>{bonus_balance} ₽</b>

<b>Новый уровень: {tier_name}</b>
Теперь вы получаете <b>{new_rate_pct}%</b> бонусами с оплат друзей.

<i>Бонусами можно оплатить до 100% любого заказа.</i>"""

TIME_DAYS_HOURS_FORMAT = "{days} дн. {hours} ч."

TIME_HOURS_MINUTES_FORMAT = "{hours} ч. {minutes} мин."

TIME_SOON_LABEL = "в ближайшее время"

NOTIFY_WI_3D = """<b>Белый интернет: осталось менее 3 дней</b>

Действует до: <b>{date}</b>
Осталось: {countdown}"""
NOTIFY_WI_1D = """<b>Белый интернет: осталось менее суток</b>

Действует до: <b>{date}</b>
Осталось: {countdown}"""
NOTIFY_WI_2H = """<b>Белый интернет: осталось менее 2 часов</b>

Действует до: <b>{date}</b>
Осталось: {countdown}"""
NOTIFY_WI_EXPIRED = """<b>Белый интернет: подписка закончилась</b>

Доступ приостановлен. Продлите подписку, чтобы возобновить доступ."""
NOTIFY_WI_AUTORENEWED = """<b>Белый интернет: подписка продлена</b>

Тариф: <b>Белый интернет ({devices} устр.)</b>
Списано: <b>{amount} ₽</b>
Срок: 30 дн.
Действует до: <b>{date}</b>

<i>Продлено автоматически с баланса.</i>"""

NOTIFY_AUTORENEW_STATUS_OFF = "\n\nАвтопродление: <b>выключено</b>."
NOTIFY_AUTORENEW_STATUS_PAUSED = "\n\nАвтопродление: <b>приостановлено</b>."
NOTIFY_AUTORENEW_STATUS_ON_OK = (
    "\n\nАвтопродление: <b>включено</b>, продлится само "
    "(<b>{due_rub} ₽</b> с баланса{combined_note}, доступно <b>{available_rub} ₽</b>)."
)
NOTIFY_AUTORENEW_STATUS_ON_SHORTFALL = (
    "\n\nАвтопродление: <b>включено</b>, но не хватает <b>{shortfall_rub} ₽</b> "
    "(нужно <b>{due_rub} ₽</b>{combined_note}, на балансе <b>{available_rub} ₽</b>{debt_part})."
)
NOTIFY_AUTORENEW_STATUS_ON_GENERIC = "\n\nАвтопродление: <b>включено</b>."
