# Форматы подписок и HTTP-заголовки (Happ / INCY)

> Спецификация HTTP-заголовков ответа, кодирования метаданных и форматов тела подписки (Base64 URI, inline stub URI и Xray JSON array) для клиентов **INCY** и **Happ**.

---

## 1. Общие правила доставки `[Подтверждено]`

1. **Приоритет HTTP-заголовков (Header Precedence):** параметры могут передаваться в HTTP-заголовках ответа либо в теле ответа в виде `#`-комментариев (актуально для статики). HTTP-заголовки имеют **абсолютный приоритет** над комментариями в теле ответа: если заголовок выставлен (в том числе промежуточным прокси), аналогичный `#`-маркер в теле игнорируется (подтверждено на iOS/Windows, в т.ч. `3X-UI #6273`).
2. **Кодирование не-ASCII текста:** все заголовки регистронезависимы. Любые строки с кириллицей, emoji или пробелами должны передаваться с префиксом `base64:` (например, `Profile-Title: base64:<utf8-b64>`). Сырые UTF-8 байты в заголовках отбрасываются сетевым стеком Android (OkHttp) из-за ограничения Latin-1.
3. **Запрет `base64:gzip:` для iOS:** хотя Android и Desktop поддерживают `base64:gzip:`, клиент iOS падает при разборе gzip-цепочек — используйте только `base64:`.
4. **Заголовки кэширования:** для динамических подписок рекомендуется отдавать `Cache-Control: no-store, no-cache, must-revalidate, max-age=0` и `Pragma: no-cache`.

---

## 2. Справочник HTTP-заголовков подписки `[Подтверждено]`

### Профиль, UI и ссылки

| Заголовок | Маркер `#` в теле | Формат значения | Назначение и особенности |
| :--- | :---: | :--- | :--- |
| `Subscription-Userinfo` | ❌ | `upload=B; download=B; total=B; expire=TS` | Счётчик трафика (в байтах) и дата окончания (`expire` — Unix timestamp в секундах). При `total=0` отображается `∞`. При `expire < now` — статус «Истекла». Значение `0` скрывает блок трафика. |
| `Profile-Title` | ✅ | ASCII или `base64:...` | Название профиля в шапке карточки (до ~25 символов в UI). **Важно:** INCY игнорирует всё после `\n` (подзаголовка нет), поэтому текст передаётся строго в одну строку. Алиасы: `subscription-name`, `content-disposition`. |
| `Profile-Description` | ❌ | `base64:...` | Формально есть в спецификации INCY, но фактически не отображается в UI ни на одной платформе `[Опыт сообщества / Неофициально]`. |
| `Profile-Update-Interval` | ✅ | целое число часов (`1`, `3`, `6`, `12`, `24`) | Интервал фонового автообновления подписки клиентом (по умолчанию 6 часов). |
| `Support-Url` | ✅ | URL (`https://t.me/...`) | Кнопка «Поддержка» в карточке. Для `t.me/...` INCY автоматически подставляет иконку Telegram. |
| `Profile-Web-Page-Url` | ✅ | URL | Ссылка «Сайт» (алиас `homepage`). На Desktop INCY часто игнорируется в пользу `Announce-Url`. |
| `Channel-Url` | ✅ | URL | Ссылка на канал сервиса. |
| `Announce` | ✅ | ASCII или `base64:...` (до 200 симв.) | Текстовый баннер в карточке над кнопками (до 5 строк). Основной способ вывести произвольный текст без покупки Premium. |
| `Announce-Url` | ✅ | URL | Делает баннер `Announce` кликабельным и в INCY генерирует кнопку «Канал / Бот» в карточке. |
| `expiry-banner-*` | ✅ | текст / URL / hex-цвета | Баннер скорого истечения срока (`expiry-banner-text`, `expiry-banner-button-text`, `expiry-banner-button-url` и цвета). Включается автоматически за 3 дня до `expire` при непустом `expiry-banner-text`. |

### Поведение, безопасность и сортировка

| Заголовок | Маркер `#` в теле | Формат значения | Назначение и особенности |
| :--- | :---: | :--- | :--- |
| `Sort-Order` | ❌ | `none` / `ping` / `name` | Порядок серверов (`none` — порядок, заданный сервером). |
| `subscriptions-sort-type` | ❌ | `without` (и др.) | Happ-специфичный заголовок отключения клиентской пересортировки (требует `Provider ID`). |
| `Hide-Url` | ✅ | `1`, `true`, `yes` / `0` | Скрывает URL подписки под точками (`••••`), блокирует копирование, шаринг, QR-код и экспорт в бэкап. |
| `Hide-Check` | ✅ (Mobile) | `1`, `true`, `yes` / `0` | Скрывает кнопку проверки задержки на главном экране. На Desktop INCY читается **строго из HTTP-заголовка**. |
| `No-Limit-Enabled` | ❌ | `1` / `0` | Включает экономную буферизацию в iOS Network Extension для удержания процесса в лимите 50 МБ RAM. |
| `Content-Disposition` | ❌ | `inline; filename="profile.txt"` | Имя файла при сохранении/экспорте профиля. |

> Заголовки маршрутизации, DNS и фрагментации (`Routing`, `Routing-Enable`, `Autorouting`, `routing-geo-update-interval`, `Server-Address-Resolve-*`, `Fragmentation-*`), а также HWID-заголовки (`x-hwid-*`, `Device-Limit*`) подробно разобраны в [happ-and-incy.md](happ-and-incy.md).

---

## 3. Форматы тела ответа

### 3.1. Список URI в Base64 (`text/plain; charset=utf-8`) `[Подтверждено]`

Классический формат: одна строка — один URI (`vless://...`), весь список закодирован в стандартный Base64 (UTF-8):

```text
vless://<uuid>@example.com:443?type=xhttp&security=tls&sni=cdn.example.com&alpn=http/1.1&mux=false#🇷🇺%20Москва?serverDescription=0JHRgNGP0LzQvtC5INCy0YvRhdC+0LQ=
```

Правила совместимости:
- **ALPN:** передавать `alpn=http/1.1` без экранирования слэша (`/` вместо `%2F`) для совместимости с ранними версиями INCY Desktop.
- **Флаги стран:** эмодзи флага первым символом после `#` преобразуется в векторную иконку в UI.
- **Бейдж `serverDescription`:** имя узла до `?` кодируется через percent-encoding (`urllib.parse.quote`), а сам разделитель `?` перед `serverDescription=<base64>` остаётся **неэкранированным**.

### 3.2. Inline VLESS `127.0.0.1` stub URI `[Подтверждено]`

Когда подписка активна (или временно ограничена), но рабочие локации выдать нельзя — например, при **превышении лимита устройств**, **истечении срока**, **ожидании настройки** или **временной недоступности узлов** — бэкенд может отдать немаршрутизируемую ссылку-заглушку на `127.0.0.1` (кодируется в Base64 как обычный список URI):

```text
vless://00000000-0000-0000-0000-000000000000@127.0.0.1:443?encryption=none&security=none&type=tcp#%D0%9B%D0%B8%D0%BC%D0%B8%D1%82%20%D1%83%D1%81%D1%82%D1%80%D0%BE%D0%B9%D1%81%D1%82%D0%B2?serverDescription=0J7RgtC60YDQvtC50YLQtSDQsdC+0YLQsA==
```

Зачем это нужно:
- Клиент успешно обновляет подписку (HTTP `200 OK`), отображает `Profile-Title`, `Subscription-Userinfo`, `Announce` и кнопки поддержки, а в списке локаций пользователь видит понятное текстовое уведомление вместо ошибки парсинга пустого тела.
- Нулевой UUID `00000000-0000-0000-0000-000000000000` и адрес `127.0.0.1:443` гарантируют, что случайное нажатие «Подключить» не создаст внешнего трафика.

### 3.3. Формат массива Xray JSON (`application/json; charset=utf-8`) `[Подтверждено]`

Используется, когда в выдаче присутствует хотя бы одна **Auto-карточка** (балансировщик между несколькими узлами). Весь ответ представляет собой JSON-массив, где каждый элемент — полноценная конфигурация Xray-core:

```json
[
  {
    "remarks": "Автовыбор",
    "meta": {
      "serverDescription": "Оптимальный маршрут"
    },
    "log": { "loglevel": "warning" },
    "stats": {},
    "dns": {
      "tag": "dns-proxy",
      "queryStrategy": "UseIPv4",
      "servers": [
        {
          "address": "https://77.88.8.8/dns-query",
          "domains": ["example.com"],
          "tag": "dns-bootstrap",
          "skipFallback": true
        },
        "https://1.1.1.1/dns-query",
        "https://8.8.8.8/dns-query"
      ]
    },
    "inbounds": [
      {
        "tag": "socks-in",
        "listen": "127.0.0.1",
        "port": 10808,
        "protocol": "socks",
        "settings": { "udp": true },
        "sniffing": { "enabled": true, "destOverride": ["http", "tls", "quic"], "routeOnly": true }
      },
      {
        "tag": "http-in",
        "listen": "127.0.0.1",
        "port": 10809,
        "protocol": "http",
        "sniffing": { "enabled": true, "destOverride": ["http", "tls", "quic"], "routeOnly": true }
      }
    ],
    "outbounds": [
      { "tag": "proxy-1", "protocol": "vless", "...": "..." },
      { "tag": "direct", "protocol": "freedom", "streamSettings": { "sockopt": { "domainStrategy": "UseIPv4" } } },
      { "tag": "block", "protocol": "blackhole" }
    ],
    "routing": {
      "domainStrategy": "AsIs",
      "rules": [
        { "type": "field", "inboundTag": ["dns-bootstrap"], "outboundTag": "direct" },
        { "type": "field", "inboundTag": ["dns-proxy"], "balancerTag": "auto-balancer" },
        { "type": "field", "network": "tcp,udp", "balancerTag": "auto-balancer" }
      ],
      "balancers": [
        {
          "tag": "auto-balancer",
          "selector": ["proxy-"],
          "strategy": {
            "type": "leastLoad",
            "settings": {
              "expected": 1,
              "maxRTT": "3s",
              "tolerance": 0.2,
              "costs": [{ "match": "proxy-1", "value": 10000, "regexp": false }]
            }
          },
          "fallbackTag": "proxy-1"
        }
      ]
    },
    "burstObservatory": {
      "subjectSelector": ["proxy-"],
      "pingConfig": {
        "destination": "https://www.gstatic.com/generate_204",
        "connectivity": "",
        "interval": "45s",
        "sampling": 1,
        "timeout": "5s"
      }
    }
  }
]
```

Ключевые особенности формата:
- В `meta.serverDescription` передаётся обычный текст (без Base64).
- Если в одном массиве сочетаются Auto-карточка и обычные серверы, последние также преобразуются в отдельные элементы JSON-массива (без `balancers` и `burstObservatory`, с прямым `outboundTag`).
- Не используйте устаревшие поля `proxySettings` и легаси-параметры `sockopt`, так как **Happ 6.0.0+** (Xray `26.9.9+`) отклоняет такие шаблоны `[Опыт сообщества / Неофициально]`.

---

## 4. Схемы диплинков импорта `[Подтверждено]`

- **Открытый импорт:** `incy://import/<url>` (или с автороутингом `?autorouting=incy://autorouting/onadd/...`).
- **Обфусцированный импорт INCY (`crypt1`):** `incy://crypt1/<base64url(IV[12] || Ciphertext || AuthTag[16])>` — шифрование `AES-256-GCM` компактного JSON `{"n":"Provider","url":"https://example.com/sub","v":1}` публичным ключом K1 (встроен в клиент). Предназначено для защиты от автоматических парсеров мессенджеров и не является криптографическим секретом. Подробная спецификация: [`INCY-DEV/incy-link-encoder`](https://github.com/INCY-DEV/incy-link-encoder).

---

## Источники

- Официальная документация INCY: [`docs.incy.cc`](https://docs.incy.cc), [`INCY-DEV/incy-docs`](https://github.com/INCY-DEV/incy-docs), [`INCY-DEV/incy-link-encoder`](https://github.com/INCY-DEV/incy-link-encoder).
- Официальная документация Happ: [`happ.su/main/dev-docs/app-management.md`](https://www.happ.su/main/dev-docs/app-management.md).
- Внутренний справочник `INCY_MASTER_GUIDE.md` и реализация в `vless_web.py`, `subscription_auto_builder.py`.
- Опыт сообщества Bedolaga (`docs/02-транспорты/клиенты.md`) — `[Опыт сообщества / Неофициально]`.
