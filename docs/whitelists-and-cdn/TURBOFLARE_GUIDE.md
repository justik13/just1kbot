# Исследовательский отчет: Тестирование связки TurboFlare Anycast CDN (AS57363) и тестовой VPS в Санкт-Петербурге

> [!NOTE]
> **Актуальный статус интеграции в продакшен (Multi-CDN):** Поддержка TurboFlare CDN уже внедрена в боевую кодовую базу поверх Yandex Cloud CDN — см. `CANONICAL_XHTTP_TURBOFLARE_PROFILE` в `config/constants.py` (`uplinkHTTPMethod: "POST"`, `uplinkDataPlacement: "body"`, `scMaxEachPostBytes: 65536`, `scMaxConcurrentPosts: 2`, `scMinPostsIntervalMs: 10`, `xPaddingPlacement: "header"`), `extra_data["cdn_domains"]["cdn_turboflare"]` и скрипт `cdn_turboflare.sh` в `just1knode`. Ниже сохранён исторический отчёт исследовательского стенда.

> [!IMPORTANT]
> **СТАТУС ИСХОДНОГО ОТЧЁТА: ЛАБОРАТОРНЫЙ ОТЧЕТ ИССЛЕДОВАТЕЛЬСКОГО СТЕНДА**
> Настоящий документ фиксирует результаты практических замеров, стресс-тестов и отладки, проведенных **исключительно на тестовой VPS в Санкт-Петербурге (`<TEST_VPS_IP>`)** в связке с Anycast CDN TurboFlare (ООО «СДН-видео», AS57363).
> * **Это НЕ рабочий эталон продакшена** и **НЕ утвержденная конфигурация боевых серверов**.
> * Действующий продакшен `just1k` стабильно работает на проверенной кодовой базе в связке с **Yandex Cloud CDN**, где действуют принципиально иные сетевые и аппаратные ограничения (блокировка тел запросов, жесткие лимиты на заголовки Envoy и другие правила фильтрации).
> * Документ служит исследовательской базой знаний об аппаратных и сетевых границах TurboFlare Edge, поведении клиентов (Happ, INCY) и вариантах оптимизации, если в будущем возникнет задача перевода прода на TurboFlare.
>
> Все персональные данные (IP-адреса, рабочие домены, идентификаторы UUID и токены) заменены безопасными плейсхолдерами: `<TEST_VPS_IP>`, `<DOMAIN>`, `<CLIENT_UUID>`.

---

## 1. Общие сведения и сетевая топология тестового стенда

* **CDN-провайдер:** TurboFlare (ООО «СДН-видео», AS57363).
* **Тестовый Origin-сервер:** Тестовая VPS в дата-центре Санкт-Петербурга (`<TEST_VPS_IP>`).
* **Пограничные Anycast IP (Edge):**
  * `62.152.61.236`
  * `151.236.109.225`
* **Авторитетные NS-серверы зоны:**
  * `ns1-c.trbcdn.net.`
  * `ns2-c.trbcdn.net.`
  * `ns3-c.trbcdn.net.`
* **Rname (SOA):** `noc@cdnvideo.ru`
* **Цель стенда:** Практическое исследование пропускной способности, стабильности, предельных лимитов и поведения клиентских приложений при прохождении через сеть TurboFlare Anycast CDN.

---

## 2. Разделение контуров: Data Plane и Control Plane

При подключении ноды через TurboFlare Anycast CDN критически важно понимать архитектурное разделение портов:

| Контур | Назначение | Адресация | Проксируется через TurboFlare? |
| :--- | :--- | :--- | :--- |
| **Data Plane** | Клиентский трафик абонентов (VLESS XHTTP) | Публичный домен (например, `<DOMAIN>:443`) | **ДА** (Edge Anycast IP $\to$ Origin порт 443) |
| **Control Plane** | Управление нодой ботом (`xray-api:8444`) | Прямой IP Origin (`<ORIGIN_IP>:8444`) или прямой DNS (`origin.<DOMAIN>:8444`) | **НЕТ** (Edge отбрасывает трафик не на порты 80/443 по таймауту) |

> [!IMPORTANT]
> В базе данных бота в таблице `servers`:
> * Поле `api_url` настраивается на **прямой адрес ноды** (например: `https://<ORIGIN_IP>:8444`), минуя CDN.
> * Поле `extra_data["cdn_domain"]` настраивается на **CDN-домен** (например: `<DOMAIN>`), через который идут клиенты.

---

## 3. Настройка личного кабинета TurboFlare (по экранам панели)

### Экран 1. Раздел «Сайты»
* Нажать **«Подключить новый сайт»** и ввести доменное имя (например, `<DOMAIN>`).
* В панели регистратора домена сменить NS-серверы на `ns1-c.trbcdn.net`, `ns2-c.trbcdn.net`, `ns3-c.trbcdn.net`.
* Дождаться изменения статуса на **«Переведен»** (зеленый индикатор).

### Экран 2. «Редактирование ресурса» (Настройки CDN)
В меню домена перейти в **«Настройки CDN-ресурса»** $\to$ **«Редактирование»**:
1. **Адрес источника:** Указать публичный IP и HTTPS-порт Origin-сервера в формате:
   `<ORIGIN_IP>:443`.
2. **Использовать HTTPS при запросе к источникам:** `Включено` (переключатель активен).
   *Edge устанавливает защищенную TLS-сессию к Origin Nginx по порту 443.*
3. **Обслуживать устаревший кэшированный контент в случае недоступности источника:** `Выключено`.
   *Критично для потокового протокола: отдача старого кэша разрывает туннель.*
4. **Кэшировать с учетом query string:** `Выключено`.
   *При выключенной опции CDN не учитывает `?query` параметры при кэшировании.*
5. **Кэшировать с учетом cookies:** `Выключено`.
6. Нажать **«Сохранить»**.

### Экран 3. «Настройки DNS-зоны»
В меню домена перейти в **«Настройки DNS-зоны»**:
* Убедиться в наличии системных защищенных записей:
  * `A <DOMAIN>` с TTL `1ч.` $\to$ `151.236.109.225`, `62.152.61.236` (управляются системой).
  * `CNAME _acme-challenge.<DOMAIN>` $\to$ `_acme-challenge.cd...` (автоматический выпуск и продление бесплатного сертификата Let's Encrypt на пограничных узлах Edge).
* Статус зоны должен отображаться как **«Делегирована»** (зеленый бейдж).

---

## 4. Глубокий анализ протокольных нюансов и ограничений Edge

### Нюанс 1. Истинная причина ошибки `403 Forbidden` (`X-Reason-Code: 7`)
* **Механизм в исходном коде Xray-core (`splithttp/xpadding.go`, строки 219–223):**
  ```go
  case PlacementQueryInHeader:
      u, err := url.Parse(p.RawURL)
      u.RawQuery = p.Key + "=" + paddingValue
      h.Set(p.Header, u.String())
  ```
  В режиме `queryInHeader` клиент генерирует заголовок с полным URL ресурса:
  `X-Cache: https://<DOMAIN>/vl/default/?dc=<TOKEN>`
* **Реакция Edge WAF:**
  Сигнатурный анализатор TurboFlare/CDNvideo детектирует схему `https://` и абсолютный путь внутри служебного заголовка `X-Cache`. Такой запрос классифицируется как попытка SSRF-атаки или внедрения петли кэширования (Cache Loop) и блокируется:
  ```http
  HTTP/1.1 403 Forbidden
  X-Reason-Code: 7
  X-CDN-Edge-Cache: HIT
  ```
* **Решение:**
  Строго указывать `"xPaddingPlacement": "header"`. Клиент отправляет чистый Base62-токен `X-Cache: <TOKEN>` (без `https://` и пути). Запрос легитимен для WAF и проходит без задержек.

### Нюанс 2. Универсальная совместимость с Yandex Cloud CDN
* Тестирование показало: пограничные прокси Yandex Cloud CDN прозрачно пропускают заголовок `X-Cache: <TOKEN>`.
* Перевод профиля на `"xPaddingPlacement": "header"` **универсален** и полностью совместим с обоими CDN-провайдерами без ветвления логики.

### Нюанс 3. Аппаратный лимит буфера заголовков Edge (ровно 32 768 байт / `400 Bad Request`)
Серия live-замеров на пограничном маршрутизаторе:
* Размер заголовков `32 740` байт (суммарно `32 766` байт) $\to$ `HTTP 200 OK`.
* Размер заголовков `32 760` байт (суммарно `32 786` байт $> 32 768$) $\to$ `HTTP 400 Bad Request`.
* **Правило безопасного размера чанка (`scMaxEachPostBytes`):**
  При Base64-упаковке полезной нагрузки в заголовки `data-{i}` коэффициент расширения составляет $\approx 1.33$.
  * Чанк `16384` байт (16 КБ) формирует строку данных 21.8 КБ + служебные заголовки 1.7 КБ = **~23.5 КБ**, оставляя безопасный буфер более **9.2 КБ** под cookie и прочие заголовки.
  * Чанк `24576` байт (24 КБ) разворачивается в 32.7 КБ и приводит к моментальной ошибке `HTTP 400`.
  * **Рекомендация:** Значение `scMaxEachPostBytes` на клиенте обязано составлять строго **`16384` (16 КБ)**.

### Нюанс 4. Запрет на серверное ограничение `xPaddingBytes` (Пинг «раз из 10»)
* Если на сервере в `xhttpSettings` задан жесткий диапазон (например, `xPaddingBytes: "100-300"`), сервер валидирует длину заголовка абонента. Клиенты INCY генерируют шум до 1000 байт. В 80–90% случаев длина заголовка превышает 300 байт, сервер логирует `invalid padding length` и возвращает `HTTP 400 Bad Request`.
* **Решение:** На стороне сервера в инбаунде Xray параметр `xPaddingBytes` **не задавать вовсе**, чтобы сервер принимал маскировочный шум любой длины.

### Нюанс 5. Параллелизм потоков (`scMaxConcurrentPosts`)
* При `scMaxConcurrentPosts: 1` (профиль Yandex Cloud CDN / консервативный режим): последовательная передача (stop-and-wait) ограничивает аплоад при высоком RTT.
* В режиме `GET + header` на стенде: при `scMaxConcurrentPosts >= 6` Edge-узлы TurboFlare начинали троттлить сессию, а `scMaxConcurrentPosts: 4` с `scMinPostsIntervalMs: 5` давал пиковую скорость на чистом канале (до 119 Мбит/с).
* В **боевом профиле продакшена (`POST + body`, `CANONICAL_XHTTP_TURBOFLARE_PROFILE`)** используется консервативный баланс **`scMaxConcurrentPosts: 2`**, **`scMaxEachPostBytes: 65536`** и **`scMinPostsIntervalMs: 10`**, исключающий троттлинг мобильных операторов при сохранении высокой скорости.

---

## 5. Архитектура тестового Origin в Санкт-Петербурге: Dual-Inbound (Поддержка Body и Header режимов)

На тестовой VPS в Санкт-Петербурге (`<TEST_VPS_IP>`) была развернута исследовательская архитектура с двумя пулами соединений, позволившая параллельно протестировать и сравнить передачу данных в теле (`POST`) и в заголовках (`GET`):

* **Порт 8003 (`/vl/default/`):** Режим `GET` + `header` (Stable).
* **Порт 8004 (`/vl/post/`):** Режим `POST` + `body` (Optimal, до 100+ МБ без 413 ошибок).
* **Порт 53 (DNS Hijacking):** Локальный перехват и ускорение DNS через Яндекс DNS (`77.88.8.8`).

### 5.1. Конфигурация Nginx на тестовом Origin-сервере в Санкт-Петербурге

Файл виртуального хоста `/etc/nginx/sites-available/default`:

```nginx
# 1. Пул постоянных соединений для режима Stable (Header)
upstream xray_xhttp_default {
    server 127.0.0.1:8003;
    keepalive 256;
    keepalive_requests 1000000;
    keepalive_timeout 300s;
}

# 2. Пул постоянных соединений для режима Optimal (Body)
upstream xray_xhttp_post {
    server 127.0.0.1:8004;
    keepalive 256;
    keepalive_requests 1000000;
    keepalive_timeout 300s;
}

server {
    listen 80 default_server;
    listen 443 ssl http2 default_server;
    server_name <DOMAIN> _;

    # Сертификат источника (Let's Encrypt или самоподписанный)
    ssl_certificate /etc/nginx/ssl/<DOMAIN>.crt;
    ssl_certificate_key /etc/nginx/ssl/<DOMAIN>.key;
    ssl_protocols TLSv1.2 TLSv1.3;
    ssl_ciphers HIGH:!aNULL:!MD5;

    # Доверенный периметр подсетей CDNvideo / TurboFlare (AS57363)
    set_real_ip_from 127.0.0.1/32;
    set_real_ip_from ::1/128;
    set_real_ip_from 151.236.64.0/18;
    set_real_ip_from 62.152.61.0/24;
    set_real_ip_from 185.31.112.0/22;
    set_real_ip_from 185.141.225.0/24;
    set_real_ip_from 91.231.232.0/21;
    set_real_ip_from 91.238.108.0/22;
    set_real_ip_from 91.240.168.0/22;
    set_real_ip_from 78.159.248.0/21;
    set_real_ip_from 81.222.126.0/23;
    set_real_ip_from 46.42.184.0/21;
    set_real_ip_from 128.75.231.0/24;
    set_real_ip_from 195.211.0.0/16;
    set_real_ip_from 2a02:aec0::/32;
    real_ip_header X-Real-IP;
    real_ip_recursive on;

    # Буферы
    client_max_body_size 0;
    large_client_header_buffers 16 64k;
    client_header_buffer_size 16k;

    # Низкоуровневые оптимизации TCP
    tcp_nodelay on;
    tcp_nopush on;

    location / {
        add_header Content-Type text/plain;
        return 200 "JUST1K_TURBOFLARE_OK\n";
    }

    # Эндпоинты выдачи подписок (с заголовками маршрутизации и отечественным DoH)
    location ~ ^/sub/(test|optimal|stable|max)$ {
        add_header Content-Type "text/plain; charset=utf-8";
        add_header Profile-Title "base64:<BASE64_PROFILE_TITLE>";
        add_header Profile-Update-Interval "6";
        add_header Subscription-Userinfo "upload=0; download=0; total=53687091200; expire=1893456000";
        add_header Routing "<ROUTING_DEEP_LINK_HAPP>";
        add_header Routing-Enable "true";
        add_header routing-geo-update-interval "168";
        add_header Hide-Url "1";
        add_header Hide-Check "1";
        add_header Sort-Order "none";
        alias /var/www/html/sub/$1;
    }

    # Шлюз режима Stable (Header-based)
    location ^~ /vl/default {
        rewrite ^/vl/default/?$ /vl/default/ break;
        proxy_pass http://xray_xhttp_default;
        proxy_http_version 1.1;
        proxy_set_header Connection "";
        proxy_pass_request_headers on;
        proxy_set_header Host $host;
        proxy_set_header X-Real-IP $remote_addr;
        proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;
        proxy_buffering off;
        proxy_request_buffering off;
        proxy_max_temp_file_size 0;
        proxy_read_timeout 86400s;
        proxy_send_timeout 86400s;
        proxy_next_upstream off;
        add_header Cache-Control "no-store, no-cache" always;
        add_header CDN-Cache-Control "no-store" always;
        add_header Pragma "no-cache" always;
        add_header Expires "0" always;
        add_header X-Accel-Buffering no always;
        add_header Accept-Ranges none always;
    }

    # Шлюз режима Optimal (Body-based)
    location ^~ /vl/post {
        rewrite ^/vl/post/?$ /vl/post/ break;
        proxy_pass http://xray_xhttp_post;
        proxy_http_version 1.1;
        proxy_set_header Connection "";
        proxy_pass_request_headers on;
        proxy_set_header Host $host;
        proxy_set_header X-Real-IP $remote_addr;
        proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;
        proxy_buffering off;
        proxy_request_buffering off;
        proxy_max_temp_file_size 0;
        proxy_read_timeout 86400s;
        proxy_send_timeout 86400s;
        proxy_next_upstream off;
        add_header Cache-Control "no-store, no-cache" always;
        add_header CDN-Cache-Control "no-store" always;
        add_header Pragma "no-cache" always;
        add_header Expires "0" always;
        add_header X-Accel-Buffering no always;
        add_header Accept-Ranges none always;
    }
}
```

---

## 6. Конфигурация серверного ядра сетевой службы на тестовом стенде в Санкт-Петербурге

Файл `/usr/local/etc/xray/config.json` на тестовой VPS (`<TEST_VPS_IP>`):

```json
{
  "log": {
    "access": "/var/log/xray/access.log",
    "error": "/var/log/xray/error.log",
    "loglevel": "warning"
  },
  "dns": {
    "servers": [
      {
        "address": "77.88.8.8",
        "port": 53,
        "domains": [
          "geosite:category-ru",
          "geosite:tld-ru",
          "domain:ru",
          "domain:su",
          "domain:xn--p1ai",
          "domain:2ip.ru"
        ],
        "skipFallback": true
      },
      "77.88.8.1",
      "195.208.4.1"
    ],
    "queryStrategy": "UseIPv4"
  },
  "routing": {
    "domainStrategy": "IPIfNonMatch",
    "rules": [
      {
        "type": "field",
        "port": "53",
        "outboundTag": "dns-out"
      },
      {
        "type": "field",
        "protocol": ["bittorrent"],
        "outboundTag": "blocked"
      }
    ]
  },
  "inbounds": [
    {
      "tag": "vless-xhttp",
      "listen": "127.0.0.1",
      "port": 8003,
      "protocol": "vless",
      "settings": {
        "clients": [{"id": "<CLIENT_UUID>"}],
        "decryption": "none"
      },
      "streamSettings": {
        "network": "xhttp",
        "sockopt": {"trustedXForwardedFor": ["X-Forwarded-For"]},
        "xhttpSettings": {
          "mode": "packet-up",
          "path": "/vl/default/",
          "uplinkHTTPMethod": "GET",
          "uplinkDataPlacement": "header",
          "uplinkDataKey": "data",
          "scMaxEachPostBytes": 1000000,
          "scMaxConcurrentPosts": 16,
          "scMinPostsIntervalMs": 0,
          "serverMaxHeaderBytes": 65536,
          "xPaddingObfsMode": true,
          "xPaddingKey": "dc",
          "xPaddingHeader": "X-Cache",
          "xPaddingMethod": "tokenish",
          "xPaddingPlacement": "header"
        }
      },
      "sniffing": {
        "enabled": true,
        "destOverride": ["tls", "http", "quic"],
        "routeOnly": false
      }
    },
    {
      "tag": "vless-xhttp-post",
      "listen": "127.0.0.1",
      "port": 8004,
      "protocol": "vless",
      "settings": {
        "clients": [{"id": "<CLIENT_UUID>"}],
        "decryption": "none"
      },
      "streamSettings": {
        "network": "xhttp",
        "sockopt": {"trustedXForwardedFor": ["X-Forwarded-For"]},
        "xhttpSettings": {
          "mode": "packet-up",
          "path": "/vl/post/",
          "uplinkHTTPMethod": "POST",
          "uplinkDataPlacement": "body",
          "scMaxEachPostBytes": 1000000,
          "scMaxConcurrentPosts": 16,
          "scMinPostsIntervalMs": 0,
          "serverMaxHeaderBytes": 65536,
          "xPaddingObfsMode": true,
          "xPaddingKey": "dc",
          "xPaddingHeader": "X-Cache",
          "xPaddingMethod": "tokenish",
          "xPaddingPlacement": "header"
        }
      },
      "sniffing": {
        "enabled": true,
        "destOverride": ["tls", "http", "quic"],
        "routeOnly": false
      }
    }
  ],
  "outbounds": [
    {
      "tag": "direct",
      "protocol": "freedom",
      "streamSettings": {
        "sockopt": {"domainStrategy": "UseIPv4"}
      }
    },
    {
      "tag": "dns-out",
      "protocol": "dns"
    },
    {
      "tag": "blocked",
      "protocol": "blackhole"
    }
  ]
}
```

---

## 7. Результаты тестирования профилей на стенде в Санкт-Петербурге

> [!NOTE]
> Приведенные ниже профили были получены и проверены экспериментальным путем на тестовой VPS в Санкт-Петербурге (`<TEST_VPS_IP>`) для сравнения характеристик и определения предельных возможностей TurboFlare Edge. Это **НЕ утвержденные профили продакшена** (на проде используется Yandex Cloud CDN с параметрами из `CANONICAL_XHTTP_PROFILE`).
> В соответствии с правилами проекта все профили выдаются **строго через subscription URL**.

В отличие от Yandex Cloud CDN (где edge-прокси аварийно отдавал `413 Request Entity Too Large` на любой запрос с телом, вынуждая паковать данные в заголовки GET), **тестовый TurboFlare CDN прозрачно пропускает запросы с телом `POST` вплоть до 100+ МБ**.

### 7.1. Профиль 1: Лучшие настройки по скорости (Optimal: `POST` body)
*Протестирован на стенде для достижения максимальной скорости (до 186+ Мбит/с), моментального открытия страниц и 4K-стриминга.*

* **Почему это работает:** Передача аплоада в теле запроса устраняет накладные расходы на кодирование данных в HTTP-заголовки, снижает нагрузку на CPU клиентского устройства и позволяет передавать данные крупными блоками до 1 МБ без задержек.

```json
{
  "mode": "packet-up",
  "uplinkHTTPMethod": "POST",
  "uplinkDataPlacement": "body",
  "scMaxEachPostBytes": 1048576,
  "scMaxConcurrentPosts": 2,
  "scMinPostsIntervalMs": 0,
  "xPaddingObfsMode": true,
  "xPaddingKey": "dc",
  "xPaddingHeader": "X-Cache",
  "xPaddingMethod": "tokenish",
  "xPaddingPlacement": "header",
  "xPaddingBytes": "100-500"
}
```
* **Формат выдачи:**
  `https://<DOMAIN>/sub/optimal` (название в приложении: `⚡ TurboFlare Быстрый`)

---

### 7.2. Профиль 2: Стабильные настройки (Stable: `GET` header)
*Протестирован на стенде для максимальной устойчивости при нестабильном сигнале сотовой сети, скачках покрытия и жестких экранах.*

* **Почему это работает:** Строгая сериализация пакетов (`scMaxConcurrentPosts: 1`) полностью исключает состояние гонки (race conditions) при потере пакетов в сотовой сети. Размер чанка 16 КБ строго укладывается в безопасный буфер заголовков Anycast Edge (лимит 32 768 байт).

```json
{
  "mode": "packet-up",
  "uplinkHTTPMethod": "GET",
  "uplinkDataPlacement": "header",
  "uplinkDataKey": "data",
  "scMaxEachPostBytes": 16384,
  "scMaxConcurrentPosts": 1,
  "scMinPostsIntervalMs": 10,
  "xPaddingObfsMode": true,
  "xPaddingKey": "dc",
  "xPaddingHeader": "X-Cache",
  "xPaddingMethod": "tokenish",
  "xPaddingPlacement": "header",
  "xPaddingBytes": "100-300"
}
```
* **Формат выдачи:**
  `https://<DOMAIN>/sub/stable` (название в приложении: `🛡️ TurboFlare Стабильный`)

---

### 7.3. Профиль 3: Максимально допустимые границы TurboFlare (Стресс-лимиты)
*Стресс-профиль с предельными значениями, подтвержденными живым тестированием пограничных узлов CDNvideo (AS57363).*

| Параметр | Максимальный лимит TurboFlare | Поведение при превышении |
| :--- | :--- | :--- |
| **Максимальный размер тела POST** | **100+ МБ** (проверено: 10 МБ, 50 МБ, 100 МБ) | Проходит прозрачно (`HTTP 200 OK`) |
| **Максимальный размер заголовков** | **32 000 байт (~31.25 КБ)** | При $\ge 32768$ байт Edge отбивает `HTTP 400 Bad Request` |
| **Параллелизм (`scMaxConcurrentPosts`)** | До **8–16** | При $\ge 16$ сессий начинается троттлинг на сотовых операторах |
| **Интервал постов (`scMinPostsIntervalMs`)** | **0 мс** | Ограничения по минимальному интервалу отсутствуют |
| **Поддерживаемые методы HTTP** | `GET`, `POST`, `PATCH`, `DELETE`, `OPTIONS`, `HEAD` | `HTTP 200 OK` |
| **Запрещенные методы HTTP** | `PUT` | Отбивается Edge с кодом `HTTP 405 Method Not Allowed` |
| **Потоковая передача тела** | Поддерживается `Transfer-Encoding: chunked` | Тело стримится без буферных таймаутов |
| **Размещение обфускации (`xPadding`)** | Строго `"header"` | `"queryInHeader"` блокируется Edge WAF с кодом `HTTP 403 Forbidden` |

* **Параметры `extra` для стресс-режима:**
```json
{
  "mode": "packet-up",
  "uplinkHTTPMethod": "POST",
  "uplinkDataPlacement": "body",
  "scMaxEachPostBytes": 5242880,
  "scMaxConcurrentPosts": 8,
  "scMinPostsIntervalMs": 0,
  "xPaddingObfsMode": true,
  "xPaddingKey": "dc",
  "xPaddingHeader": "X-Cache",
  "xPaddingMethod": "tokenish",
  "xPaddingPlacement": "header",
  "xPaddingBytes": "100-1000"
}
```
* **Формат выдачи:**
  `https://<DOMAIN>/sub/max` (название в приложении: `🚀 TurboFlare Турбо`)
  *(Либо общая ссылка со всеми вариантами: `https://<DOMAIN>/sub/test`)*

---

### 7.4. Профиль маршрутизации и устранение проблемы подвисания Happ (DNS Hijacking)

#### Первопричина медленной загрузки сайтов в Happ:
В приложении Happ по умолчанию для внешних доменов (`GlobalProxy: true`) используется резолвинг через Cloudflare DoH (`https://cloudflare-dns.com/dns-query` по IP `1.1.1.1`). Запросы к `1.1.1.1` уходили через туннель на сервер в РФ, где адрес `1.1.1.1` замедляется или блокируется ТСПУ. Из-за ожидания резолвинга сайты «замирали» на 5–10 секунд.

#### Комплексное решение проблемы:
1. **Полное отключение гео-файлов на клиенте:** При единственном Origin-сервере в РФ клиенту категорически **не нужны** правила маршрутизации и тяжелые базы `geosite.dat` / `geoip.dat`. Из заголовка `Routing` полностью удалены параметры `Geositeurl` и `Geoipurl`. Клиент больше не пытается скачивать 30 МБ файлов с GitHub при первом импорте, что исключает любые задержки и зависания.
2. **Серверный DNS-перехват (DNS Hijacking) на Origin:** В ядре сетевой службы настроено правило перехвата всего трафика на порт 53 (`port: 53 -> dns-out`). Любой запрос клиента к `1.1.1.1:53` мгновенно перехватывается и разрешается сервером через локальный **Яндекс DNS (`77.88.8.8`)** за 1–2 мс.
3. **Отечественный DoH в заголовке `Routing`:** В профиле маршрутизации эндпоинта подписки адреса `RemoteDNSDomain` и `DomesticDNSDomain` переведены на отечественный защищенный DoH Яндекса (`https://common.dot.dns.yandex.net/dns-query` по IP `77.88.8.8`).
   ```json
   {
     "Name": "✦ TurboFlare WL",
     "GlobalProxy": "true",
     "DomainStrategy": "IPIfNonMatch",
     "LastUpdated": "1793500000",
     "useChunkFiles": true,
     "RemoteDNSType": "DoH",
     "RemoteDNSDomain": "https://common.dot.dns.yandex.net/dns-query",
     "RemoteDNSIP": "77.88.8.8",
     "DomesticDNSType": "DoH",
     "DomesticDNSDomain": "https://common.dot.dns.yandex.net/dns-query",
     "DomesticDNSIP": "77.88.8.8",
     "DnsHosts": {
       "common.dot.dns.yandex.net": "77.88.8.8"
     },
     "DirectSites": [],
     "DirectIp": [
       "10.0.0.0/8", "100.64.0.0/10", "172.16.0.0/12", "192.168.0.0/16",
       "169.254.0.0/16", "224.0.0.0/4", "255.255.255.255", "::1/128", "fc00::/7", "fe80::/10", "ff00::/8"
     ],
     "FakeDNS": "false"
   }
   ```

---

### 7.5. Фундаментальные различия: Yandex Cloud CDN vs TurboFlare CDN

| Критерий | Yandex Cloud CDN (Прод) | TurboFlare CDN (CDNvideo) |
| :--- | :--- | :--- |
| **Поддержка Request Body** | **Запрещена** (Edge возвращает `413 Payload Too Large` на любой body) | **Разрешена** (проверено до 100+ МБ без ошибок) |
| **Метод Uplink** | Вынужденный `GET` с упаковкой данных в заголовки | Нативный высокоскоростной `POST` |
| **Размещение данных (`uplinkDataPlacement`)** | Строго `"header"` (`data-{i}`) | `"body"` (Optimal) либо `"header"` (Stable) |
| **Размер пакета (`scMaxEachPostBytes`)** | Ограничен 16 КБ (из-за лимита заголовков) | `65536` (64 КБ, боевой профиль; историч. лаб. до 1–5 МБ) при `body`, 16 КБ при `header` |
| **Параллелизм (`scMaxConcurrentPosts`)** | `1` (последовательно) | `2` (Optimal) или `1` (Stable) |
| **Интервал между постами** | `10` мс | `10` мс (боевой профиль; историч. лаб. `0` мс) |
| **WAF к заголовку `X-Cache`** | Пропускает `queryInHeader` и `header` | Блокирует `queryInHeader` (`403 Forbidden`), требует чистый `"header"` |
| **Сетевая география Anycast** | Узлы во всех макрорегионах РФ (включая Урал/Сибирь, RTT ~50 мс) | Центральные узлы (Москва/СПб, RTT ~100 мс из регионов) |

---

## 8. Чек-лист диагностики и устранения неисправностей

| Симптом | Первопричина | Способ устранения |
| :--- | :--- | :--- |
| **`HTTP 403 Forbidden` (`X-Reason-Code: 7`)** | В профиле указан `xPaddingPlacement: "queryInHeader"`. WAF отбивает наличие `https://...` в заголовке `X-Cache`. | Перевести профиль на `"xPaddingPlacement": "header"`. |
| **`HTTP 400 Bad Request` при передаче трафика** | Суммарный размер заголовков превысил 32 768 байт на Edge. | Ограничить `scMaxEachPostBytes: 16384` (16 КБ). |
| **Пинг проходит раз в 10 попыток** | В серверном инбаунде задан узкий диапазон `xPaddingBytes` (например, `100-300`). Сервер отбрасывает запросы с паддингом >300 байт. | Удалить строку `xPaddingBytes` из серверного конфига Xray. |
| **Низкая скорость (<5 Мбит/с)** | Отсутствует upstream keepalive пул в Nginx или на клиенте задан `scMaxConcurrentPosts: 1` в `GET`-режиме. | Настроить в Nginx `keepalive 256;`, использовать боевой `POST + body` профиль (`scMaxConcurrentPosts: 2`, `scMaxEachPostBytes: 65536`, `scMinPostsIntervalMs: 10`). |
| **Зависание сессии при высокой нагрузке** | Клиентский параллелизм превышает порог троттлинга Edge/оператора (`scMaxConcurrentPosts >= 6` в `GET`-режиме или `>= 16` в `POST`-режиме). | Использовать боевой профиль `CANONICAL_XHTTP_TURBOFLARE_PROFILE` (`scMaxConcurrentPosts: 2`). |
| **Бот не может подключиться к `api_url` ноды** | В боте для `api_url` указан CDN-домен, но TurboFlare не проксирует порт 8444. | В `api_url` указать прямой IP Origin-ноды (`https://<ORIGIN_IP>:8444`) или прямой DNS (`origin.<DOMAIN>:8444`). |
| **Ошибка выпуска Let's Encrypt на Origin** | Edge TurboFlare выполняет 301 редирект HTTP $\to$ HTTPS, ломая ACME HTTP-01 challenge Certbot. | Выпускать сертификат на прямой поддомен ноды, либо использовать самоподписанный сертификат на Origin (TurboFlare доверяет самоподписанным сертификатам Origin). |

---

## 9. Однострочные команды экспресс-проверки

### Pre-flight (Проверка DNS и доступности Edge):
```bash
Resolve-DnsName -Name <DOMAIN> -Type A; curl.exe -sI https://<DOMAIN>/
```

### Проверка пропускной способности и эндпоинта подписки:
```bash
python -c "import urllib.request, ssl, time; ctx=ssl.create_default_context(); t0=time.time(); r=urllib.request.urlopen(urllib.request.Request('https://<DOMAIN>/sub/test', headers={'User-Agent':'INCY/3.9.7'}), context=ctx, timeout=5); print(f'Status: {r.status} in {time.time()-t0:.3f}s, size: {len(r.read())} bytes')"
```

### Проверка восстановления Real-IP в логах сервера (по SSH на Origin):
```bash
tail -n 5 /var/log/xray/access.log | grep -v '127.0.0.1'
```
*(В логе должны отображаться реальные IP клиентов абонентов, а не Anycast IP `62.152.61.236` / `151.236.109.225`).*
