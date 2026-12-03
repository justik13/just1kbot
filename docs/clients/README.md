# Клиенты и формат подписок (Happ / INCY)

Справочная база знаний по клиентским приложениям **Happ** и **INCY**, контрактам доставки подписок, HTTP-заголовкам, маршрутизации и известным особенностям платформ.

## Навигация

- [Happ и INCY: архитектура, заголовки и особенности клиентов](happ-and-incy.md) — сравнение экосистем, HWID и метаданные устройств, определение `User-Agent`, маршрутизация и фрагментация (`tlshello`), настройки DNS (`Server-Address-Resolve-*`, `UseIPv4`), поведение Auto JSON-карточек, размещение `serverDescription` и подтверждённые баги.
- [Форматы подписок и HTTP-заголовки](subscription-format.md) — приоритет заголовков над телом ответа, спецификация `Subscription-Userinfo`, `Profile-Title`, `Profile-Update-Interval`, `Support-Url`, `Profile-Web-Page-Url`, `Channel-Url`, `Announce`, `Sort-Order`, `Hide-Url`, `No-Limit-Enabled`, inline VLESS `127.0.0.1` stub URI и формат массива Xray JSON.

## Легенда уровней достоверности

Каждый ключевой тезис и параметр в документах этого раздела помечен бейджем источника:

- **`[Подтверждено]`** — поведение зафиксировано в официальной документации разработчиков ([`docs.incy.cc`](https://docs.incy.cc), [`INCY-DEV/incy-docs`](https://github.com/INCY-DEV/incy-docs), [`happ.su`](https://www.happ.su/main/dev-docs/app-management.md)), исходном коде Xray-core / бэкенда подписок или подтверждено прямым тестированием.
- **`[Опыт сообщества / Неофициально]`** — эмпирические наблюдения операторов, баг-репорты трекеров (`feedback.incy.cc`, GitHub issues `3X-UI` / `Remnawave`) и практика эксплуатации в сообществах (включая сводки сообщества Bedolaga); информация из неофициального источника.
