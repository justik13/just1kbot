"""Domain texts for runtime/notifications.py."""
from __future__ import annotations

NOTIFY_1D = """⏳ <b>Стандартная подписка: остался 1 день</b>

Продлите доступ, чтобы ваши устройства не отключились."""

NOTIFY_2H = """⚠️ <b>Стандартная подписка: осталось 2 часа</b>

Продлите доступ прямо сейчас, чтобы связь не прервалась."""

NOTIFY_3D = """⏳ <b>Стандартная подписка: осталось 3 дня</b>

Продлите доступ заранее, чтобы не потерять подключение."""

NOTIFY_EXPIRED = """🔴 <b>Стандартная подписка закончилась</b>

Доступ временно приостановлен. Чтобы возобновить подключение, продлите подписку."""

NOTIFY_STANDARD_AUTORENEWED = """✅ <b>Стандартная подписка автоматически продлена</b>

С вашего баланса списано <b>{amount} ₽</b> за 30 дней ({devices} устр.).
Подписка действует до: <b>{date}</b>."""

REFERRAL_ONBOARDING_NOTIFICATION = """<b>По вашей ссылке пришёл друг</b>

Пользователь: <b>{referred_user}</b>
Когда он оплатит заказ, вам придёт <b>{rate_pct}%</b> бонусами на баланс."""

REFERRAL_BONUS_ACCREDITED = "<b>Бонус за друга</b>\n\nДруг пополнил баланс — вам зачислено <b>+{bonus} ₽</b> бонусами."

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

TIME_MINUTES_FORMAT = "{minutes} мин."

TIME_SOON_LABEL = "в ближайшее время"

NOTIFY_WI_3D = "⏳ <b>Белый интернет: осталось 3 дня</b>\n\nПодписка действует до {date}. Вы можете продлить её в любой момент."
NOTIFY_WI_1D = "⏳ <b>Белый интернет: остался 1 день</b>\n\nПодписка истекает через {countdown}. Рекомендуем продлить её заранее."
NOTIFY_WI_2H = "⏳ <b>Белый интернет: осталось менее 2 часов</b>\n\nПодписка истекает через {countdown}. Продлите её заранее, чтобы оставаться на связи."
NOTIFY_WI_EXPIRED = "🔴 <b>Подписка «Белый интернет» истекла</b>\n\nДоступ временно приостановлен. Чтобы возобновить подключение, продлите подписку."
NOTIFY_WI_AUTORENEWED = "✅ <b>Подписка «Белый интернет» автоматически продлена</b>\n\nС вашего баланса списано <b>{amount} ₽</b> за 30 дней ({devices} устр.).\nПодписка действует до: <b>{date}</b>."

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
