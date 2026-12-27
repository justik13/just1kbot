"""Unit tests for subscription URL generation, header sanitization, and network contracts."""

import base64
import ipaddress
import urllib.parse

from bot.handlers.vless_web import (
    _make_inline_stub,
    _sanitize_ascii_header,
    _sanitize_header_url,
)
from services.xray_node_client import TrafficSnapshot
from utils.security import is_ip_allowed
from utils.text_limits import split_text_by_lines


def test_sanitize_header_url():
    # Only valid http/https URLs allowed, rejects dangerous schemes or non-ASCII
    assert _sanitize_header_url("https://example.com/sub") == "https://example.com/sub"
    assert _sanitize_header_url("http://example.com/sub") == "http://example.com/sub"
    assert _sanitize_header_url("javascript:alert(1)") == ""
    assert _sanitize_header_url("data:text/html;base64,abc") == ""
    assert _sanitize_header_url("https://example.com/тест") == ""
    assert _sanitize_header_url("https://example.com/\r\nHeader-Injection: 1") == ""


def test_sanitize_ascii_header():
    assert _sanitize_ascii_header("tlshello") == "tlshello"
    assert _sanitize_ascii_header("hello\r\nworld") == "hello  world"
    assert _sanitize_ascii_header(None, fallback="default") == "default"


def test_make_inline_stub_structure():
    stub = _make_inline_stub("Ваша подписка истекла", "Подробнее в боте")
    assert stub.startswith("vless://00000000-0000-0000-0000-000000000000@127.0.0.1:443?")
    # serverDescription appears after the # fragment so URI parsers read remarks and badge cleanly
    q_part, fragment = stub.split("#", 1)
    assert "serverDescription=" not in q_part
    assert "?serverDescription=" in fragment
    remarks_part, frag_qs = fragment.split("?", 1)
    assert urllib.parse.unquote(remarks_part) == "Ваша подписка истекла"

    frag_params = dict(
        p.partition("=")[::2] for p in frag_qs.split("&") if "=" in p
    )
    assert "serverDescription" in frag_params
    desc_decoded = base64.b64decode(urllib.parse.unquote(frag_params["serverDescription"])).decode("utf-8")
    assert desc_decoded == "Подробнее в боте"


def test_traffic_snapshot_structure():
    users_by_svc = {
        "vless": {"u1": {"uplink": 100, "downlink": 200}},
        "white_internet": {"u2": {"uplink": 300, "downlink": 400}},
    }
    snap = TrafficSnapshot("epoch1", "boot1", 1000, {"u1": {"uplink": 100}}, 5000, 6000, users_by_svc)
    assert snap[0] == "epoch1"
    assert snap[1] == "boot1"
    assert snap[2] == 1000
    assert snap.host_tx_bytes == 5000
    assert snap.host_rx_bytes == 6000
    assert snap.users_by_service["vless"]["u1"]["uplink"] == 100
    assert snap.users_by_service["white_internet"]["u2"]["downlink"] == 400


def test_split_text_by_lines_html_integrity():
    text = "Line 1\nLine 2\nLine 3"
    parts = split_text_by_lines(text, limit=15)
    assert len(parts) >= 2
    for p in parts:
        assert len(p) <= 15

    # Blockquote tag integrity check
    bq_text = "<blockquote>\nLong content line that must be split across multiple chunks\n</blockquote>"
    parts_bq = split_text_by_lines(bq_text, limit=40)
    for p in parts_bq:
        assert len(p) <= 40
        # Check no dangling unclosed open blockquote tag at end
        if "<blockquote" in p:
            assert "</blockquote>" in p


def test_security_is_ip_allowed():
    # CGNAT / Shared address space (100.64.0.0/10) is not global
    cgnat_ip = ipaddress.ip_address("100.64.0.1")
    assert not is_ip_allowed(cgnat_ip)

    # Private RFC 1918
    priv_ip = ipaddress.ip_address("192.168.1.1")
    assert not is_ip_allowed(priv_ip)
    assert is_ip_allowed(priv_ip, allow_local=True)

    # Public IP
    pub_ip = ipaddress.ip_address("1.1.1.1")
    assert is_ip_allowed(pub_ip)


def test_generate_vless_link_entries_standard_tcp_vision():
    from database.models import Server, VlessSubscription
    from config.enums import ServerHealthState, ServerLifecycleStatus
    from services.vless_subscription_service import VlessSubscriptionService

    sub = VlessSubscription(uuid="11111111-2222-3333-4444-555555555555")
    ru_hub = Server(
        id=23,
        name="Россия Hub",
        is_active=True,
        health_state=ServerHealthState.ONLINE,
        lifecycle_status=ServerLifecycleStatus.ACTIVE,
        role="ru_hub",
        capabilities=["ru_hub", "vless"],
        extra_data={"domain": "ruhub.just1k.pro", "vless_port": 443},
    )
    ee_exit = Server(
        id=26,
        name="Эстония Exit",
        country_flag="🇪🇪",
        is_active=True,
        health_state=ServerHealthState.ONLINE,
        lifecycle_status=ServerLifecycleStatus.ACTIVE,
        role="exit_node",
        capabilities=["exit_node"],
        extra_data={"location_code": "ee", "vless_name": "Эстония Exit"},
    )

    links = [lk for _, lk in VlessSubscriptionService.generate_vless_link_entries(sub, [ru_hub], [ee_exit])]
    assert len(links) == 1
    link = links[0]
    assert "type=tcp" in link
    assert "flow=xtls-rprx-vision" in link
    assert "security=tls" in link
    assert "alpn=http/1.1" in link
    assert "sni=ruhub.just1k.pro" in link
    assert "#%F0%9F%87%AA%F0%9F%87%AA%20%D0%AD%D1%81%D1%82%D0%BE%D0%BD%D0%B8%D1%8F" in link


def test_get_server_load_score_and_dynamic_bypass():
    from config.enums import ServerHealthState, ServerLifecycleStatus
    from database.models import Server, VlessSubscription
    from database.repositories.servers_repo import get_server_load_score
    from services.vless_subscription_service import VlessSubscriptionService

    s_empty = Server(id=1, name="Hub Empty", extra_data={})
    assert get_server_load_score(s_empty) == 0.0

    s_loaded = Server(
        id=2,
        name="Hub Loaded",
        extra_data={"system_load": {"cpu_percent": 60.0, "ram_percent": 40.0}},
    )
    # 60 * 0.7 + 40 * 0.3 = 42.0 + 12.0 = 54.0
    assert get_server_load_score(s_loaded) == 54.0

    # Overload bypass test
    s_overloaded = Server(
        id=10,
        name="Overloaded Hub",
        is_active=True,
        health_state=ServerHealthState.ONLINE,
        lifecycle_status=ServerLifecycleStatus.ACTIVE,
        role="ru_hub",
        capabilities=["ru_hub", "vless"],
        extra_data={
            "domain": "badhub.just1k.pro",
            "vless_port": 443,
            "system_load": {"cpu_percent": 95.0, "ram_percent": 90.0},
        },
    )
    s_healthy = Server(
        id=20,
        name="Healthy Hub",
        is_active=True,
        health_state=ServerHealthState.ONLINE,
        lifecycle_status=ServerLifecycleStatus.ACTIVE,
        role="ru_hub",
        capabilities=["ru_hub", "vless"],
        extra_data={
            "domain": "goodhub.just1k.pro",
            "vless_port": 443,
            "system_load": {"cpu_percent": 15.0, "ram_percent": 25.0},
        },
    )
    ee_exit = Server(
        id=30,
        name="Exit Node",
        country_flag="🇩🇪",
        is_active=True,
        health_state=ServerHealthState.ONLINE,
        lifecycle_status=ServerLifecycleStatus.ACTIVE,
        role="exit_node",
        capabilities=["exit_node"],
        extra_data={"location_code": "de", "vless_name": "Germany Exit"},
    )

    sub = VlessSubscription(uuid="aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee")
    links = [lk for _, lk in VlessSubscriptionService.generate_vless_link_entries(sub, [s_overloaded, s_healthy], [ee_exit])]
    assert len(links) == 1
    # Must choose healthy hub instead of overloaded hub
    assert "goodhub.just1k.pro" in links[0]
    assert "badhub.just1k.pro" not in links[0]




def test_resolve_client_fingerprint_variants():
    from config.constants import (
        DEFAULT_VLESS_TLS_FINGERPRINT,
        WHITE_INTERNET_TLS_FINGERPRINT,
        resolve_client_fingerprint,
    )

    assert resolve_client_fingerprint("firefox", client_type="incy") == "firefox"
    assert resolve_client_fingerprint("firefox", client_type="happ") == "firefox"
    assert resolve_client_fingerprint("hellochrome_155", client_type="incy") == "hellochrome_155"
    assert (
        resolve_client_fingerprint("hellochrome_155", client_type="happ")
        == DEFAULT_VLESS_TLS_FINGERPRINT
    )
    assert resolve_client_fingerprint("chrome", client_type="incy") == DEFAULT_VLESS_TLS_FINGERPRINT
    assert (
        resolve_client_fingerprint(
            "chrome_155", client_type="incy", default=WHITE_INTERNET_TLS_FINGERPRINT
        )
        == WHITE_INTERNET_TLS_FINGERPRINT
    )
    assert resolve_client_fingerprint(None, client_type="incy", default="hellochrome_155") == "hellochrome_155"
    assert (
        resolve_client_fingerprint(None, client_type="happ", default="hellochrome_155")
        == DEFAULT_VLESS_TLS_FINGERPRINT
    )
    assert resolve_client_fingerprint(None, default="safari") == DEFAULT_VLESS_TLS_FINGERPRINT


def test_normalize_auto_cards_dict():
    from config.constants import DEFAULT_SUB_AUTO_MODE
    from services.subscription_ui_config import AUTO_CARD_DEFAULTS, normalize_auto_cards_dict

    cfg = normalize_auto_cards_dict(
        {
            "standard": {
                "mode": "admins",
                "title": "X" * 150,
                "badge": "",
                "ping_url": "https://example.com/" + ("a" * 320),
            },
            "bi": {
                "mode": "all",
                "title": "",
                "badge": None,
                "ping_url": "",
            },
        }
    )

    assert cfg["standard"]["mode"] == DEFAULT_SUB_AUTO_MODE
    assert len(cfg["standard"]["title"]) == 120
    assert cfg["standard"]["badge"] == ""
    assert len(cfg["standard"]["ping_url"]) == 300

    assert cfg["bi"]["mode"] == "all"
    assert cfg["bi"]["title"] == AUTO_CARD_DEFAULTS["bi"]["default_title"]
    assert cfg["bi"]["badge"] == AUTO_CARD_DEFAULTS["bi"]["default_badge"]
    assert cfg["bi"]["ping_url"] == AUTO_CARD_DEFAULTS["bi"]["default_ping_url"]


def test_build_standard_auto_card_limits_and_multi_tier():
    from config.constants import AUTO_MAX_OUTBOUNDS
    from config.enums import ServerHealthState, ServerLifecycleStatus
    from database.models import Server, VlessSubscription
    from services.subscription_auto_builder import build_standard_auto_card

    sub = VlessSubscription(uuid="11111111-2222-3333-4444-555555555555")
    hubs = [
        Server(
            id=i,
            name=f"RU-{i}",
            role="ru_hub",
            is_active=True,
            health_state=ServerHealthState.ONLINE,
            lifecycle_status=ServerLifecycleStatus.ACTIVE,
            extra_data={
                "role": "ru_hub",
                "domain": f"ru{i}.example.com",
                "vless_port": 443,
                "fp": "hellochrome_155",
            },
        )
        for i in range(1, 4)
    ]
    exits = [
        Server(
            id=10 + i,
            name=f"Exit-{i}",
            role="exit_node",
            is_active=True,
            health_state=ServerHealthState.ONLINE,
            lifecycle_status=ServerLifecycleStatus.ACTIVE,
            extra_data={"role": "exit_node", "location_code": f"e{i}"},
        )
        for i in range(1, 5)
    ]

    assert build_standard_auto_card(sub, [hubs[0]], exits) is None

    card_incy = build_standard_auto_card(
        sub,
        hubs,
        exits,
        client_type="incy",
        server_description="Тест + канал",
    )
    assert card_incy is not None
    assert card_incy["meta"] == {"serverDescription": "Тест + канал"}
    proxy_obs = [ob for ob in card_incy["outbounds"] if ob["tag"].startswith("proxy-")]
    assert 2 <= len(proxy_obs) <= AUTO_MAX_OUTBOUNDS
    assert all(ob["streamSettings"]["tlsSettings"]["fingerprint"] == "hellochrome_155" for ob in proxy_obs)
    assert card_incy["routing"]["balancers"][0]["strategy"]["type"] == "leastLoad"

    card_happ = build_standard_auto_card(sub, hubs, exits, client_type="happ")
    assert card_happ is not None
    happ_proxy_obs = [ob for ob in card_happ["outbounds"] if ob["tag"].startswith("proxy-")]
    assert all(ob["streamSettings"]["tlsSettings"]["fingerprint"] == "firefox" for ob in happ_proxy_obs)


def test_build_bi_auto_card_and_subscription_json_array_plus_b64():
    import base64
    import json

    from config.constants import AUTO_MAX_OUTBOUNDS
    from config.enums import ServerHealthState, ServerLifecycleStatus
    from database.models import Server, WhiteInternetSubscription
    from services.subscription_auto_builder import (
        build_bi_auto_card,
        build_subscription_json_array,
    )
    from services.white_internet_service import WhiteInternetService

    wi = WhiteInternetSubscription(uuid="22222222-3333-4444-5555-666666666666")
    hubs = [
        Server(
            id=i,
            name=f"BI-RU-{i}",
            role="ru_hub",
            is_active=True,
            health_state=ServerHealthState.ONLINE,
            lifecycle_status=ServerLifecycleStatus.ACTIVE,
            extra_data={
                "role": "ru_hub",
                "cdn_domains": {
                    "cdn_yandex": f"ya{i}.example.com",
                    "cdn_turboflare": f"tf{i}.example.com",
                },
                "secret_base_path": "/assets/v1",
                "wi_fp": "hellochrome_155",
                "xhttp_locations": [
                    {"cdn": "cdn_yandex", "location_code": "nl", "path": f"/assets/v1/ya-{i}"},
                    {"cdn": "cdn_turboflare", "location_code": "nl", "path": f"/assets/v1/tf-{i}"},
                ],
            },
        )
        for i in range(1, 3)
    ]
    exits = [
        Server(
            id=20,
            name="NL",
            role="exit_node",
            is_active=True,
            health_state=ServerHealthState.ONLINE,
            lifecycle_status=ServerLifecycleStatus.ACTIVE,
            extra_data={"role": "exit_node", "location_code": "nl"},
        )
    ]

    auto_card = build_bi_auto_card(wi, hubs, exits, client_type="incy")
    assert auto_card is not None
    bi_proxy_obs = [ob for ob in auto_card["outbounds"] if ob["tag"].startswith("proxy-bi-")]
    assert 2 <= len(bi_proxy_obs) <= AUTO_MAX_OUTBOUNDS
    ya_extra, _, _ = WhiteInternetService.resolve_xhttp_client_params(
        cdn_type="cdn_yandex", node_extra=hubs[0].extra_data, client_type="incy"
    )
    assert any(ob["streamSettings"]["xhttpSettings"]["extra"] == ya_extra for ob in bi_proxy_obs)
    assert all("vnext" not in ob["settings"] for ob in bi_proxy_obs)
    assert all("scMaxConcurrentPosts" not in ob["streamSettings"]["xhttpSettings"]["extra"] for ob in bi_proxy_obs)

    desc_text = "ab>"
    desc_b64 = base64.b64encode(desc_text.encode("utf-8")).decode("ascii")
    assert "+" in desc_b64
    manual_link = (
        "vless://33333333-4444-5555-6666-777777777777@edge.example.com:443"
        f"?security=tls&type=tcp&sni=edge.example.com&fp=hellochrome_155#Edge?serverDescription={desc_b64}"
    )

    incy_payload = json.loads(
        build_subscription_json_array(ordered_items=[auto_card, manual_link], is_happ=False)
    )
    assert len(incy_payload) == 2
    assert incy_payload[1]["remarks"] == "Edge"
    assert incy_payload[1]["meta"] == {"serverDescription": desc_text}
    assert incy_payload[1]["outbounds"][0]["streamSettings"]["tlsSettings"]["fingerprint"] == "hellochrome_155"

    happ_payload = json.loads(
        build_subscription_json_array(ordered_items=[auto_card, manual_link], is_happ=True)
    )
    assert happ_payload[1]["outbounds"][0]["streamSettings"]["tlsSettings"]["fingerprint"] == "firefox"

    stub_link = _make_inline_stub("Белый интернет: лимит исчерпан", "Продлите пакет")
    stub_payload = json.loads(
        build_subscription_json_array(ordered_items=[stub_link, auto_card], is_happ=True)
    )
    stub_ob = stub_payload[0]["outbounds"][0]
    assert stub_ob["streamSettings"]["security"] == "none"
    assert "tlsSettings" not in stub_ob["streamSettings"]
    assert "vnext" not in stub_ob["settings"]
    assert "flow" not in stub_ob["settings"]
    assert stub_ob["settings"]["encryption"] == "none"
    assert stub_ob["settings"]["address"]
    assert stub_ob["settings"]["port"]
    assert stub_ob["settings"]["id"]
    assert stub_payload[0]["meta"] == {"serverDescription": "Продлите пакет"}


def test_bi_presets_normalize_and_address_validation():
    from services.subscription_ui_config import (
        is_valid_bi_preset_address,
        normalize_bi_presets_dict,
    )

    assert is_valid_bi_preset_address("188.72.112.2") is True
    assert is_valid_bi_preset_address("cdn.just1k.pro") is True
    assert is_valid_bi_preset_address("edge.xn--p1ai") is True
    assert is_valid_bi_preset_address("127.0.0.1") is False
    assert is_valid_bi_preset_address("0.0.0.0") is False
    assert is_valid_bi_preset_address("10.0.0.1") is False
    assert is_valid_bi_preset_address("192.168.1.1") is False
    assert is_valid_bi_preset_address("a.b") is False
    assert is_valid_bi_preset_address("188.72.112.2?x=1") is False

    cfg = normalize_bi_presets_dict(
        {
            "enabled": True,
            "cards": {
                "primary": {"icon": "🛡️", "title": "Авто БС", "badge": "Автовыбор", "address": ""},
                "backup": {"icon": "nl", "title": "Резерв", "badge": "", "address": "127.0.0.1"},
                "backup2": {"profile": "fast"},
            },
        }
    )
    assert cfg["enabled"] is True
    by_slot = {c["slot"]: c for c in cfg["cards"]}
    assert "icon" not in by_slot["primary"]
    assert "default_icon" not in by_slot["primary"]
    assert by_slot["primary"]["title"] == "Авто БС"
    assert "icon" not in by_slot["backup"]
    assert by_slot["backup"]["address"] == "188.72.112.2"
    assert "icon" not in by_slot["backup2"]
    assert by_slot["backup2"]["title"] == "Резерв 2"
    assert by_slot["backup2"]["profile"] == "fast"

    import urllib.parse

    from services.vless_subscription_service import VlessSubscriptionService

    assert VlessSubscriptionService._build_vless_fragment("🌐", "Node") == "Node"
    assert VlessSubscriptionService._build_vless_fragment(None, "Node") == "Node"
    assert urllib.parse.unquote(
        VlessSubscriptionService._build_vless_fragment("🇪🇪", "Эстония")
    ) == "🇪🇪 Эстония"


def test_generate_bi_preset_link_and_json_conversion():
    import json
    import urllib.parse

    from database.models import WhiteInternetSubscription
    from services.subscription_auto_builder import build_subscription_json_array
    from services.white_internet_service import WhiteInternetService

    wi = WhiteInternetSubscription(uuid="44444444-5555-6666-7777-888888888888")

    fast_link = WhiteInternetService.generate_bi_preset_link(
        wi,
        cdn_domain="cdn.just1k.pro",
        path="/assets_test",
        default_path="/assets_custom/default",
        title="Резерв 2",
        badge="Ускоренный",
        address_override="188.72.112.2",
        profile="fast",
        client_type="incy",
    )
    parsed = urllib.parse.urlsplit(fast_link)
    qs = urllib.parse.parse_qs(parsed.query)
    assert parsed.hostname == "188.72.112.2"
    assert qs["sni"] == ["cdn.just1k.pro"]
    assert qs["host"] == ["cdn.just1k.pro"]
    assert urllib.parse.unquote(qs["path"][0]) == "/assets_custom/default"
    extra_obj = json.loads(urllib.parse.unquote(qs["extra"][0]))
    assert extra_obj["scMaxEachPostBytes"] == 32768
    assert extra_obj["scMinPostsIntervalMs"] == 20
    assert extra_obj["xmux"]["maxConnections"] == 8

    # Invalid / private address override must fall back to cdn_domain without &host
    safe_link = WhiteInternetService.generate_bi_preset_link(
        wi,
        cdn_domain="cdn.just1k.pro",
        path="/assets_test",
        title="Основная",
        badge="none",
        address_override="127.0.0.1",
        profile="prod",
    )
    safe_parsed = urllib.parse.urlsplit(safe_link)
    safe_qs = urllib.parse.parse_qs(safe_parsed.query)
    assert safe_parsed.hostname == "cdn.just1k.pro"
    assert "host" not in safe_qs
    assert "serverDescription=" not in safe_parsed.fragment

    # JSON array conversion preserves address override and xhttpSettings.host
    json_items = json.loads(build_subscription_json_array(ordered_items=[fast_link], is_happ=False))
    assert len(json_items) == 1
    ob = json_items[0]["outbounds"][0]
    assert ob["settings"]["address"] == "188.72.112.2"
    assert ob["streamSettings"]["tlsSettings"]["serverName"] == "cdn.just1k.pro"
    assert ob["streamSettings"]["xhttpSettings"]["host"] == "cdn.just1k.pro"
    assert ob["streamSettings"]["xhttpSettings"]["path"] == "/assets_custom/default"


def test_bi_xhttp_link_entries_presets_multihub_and_failsafe(monkeypatch):
    from config.enums import ServerHealthState, ServerLifecycleStatus
    from database.models import Server, WhiteInternetSubscription
    from services.subscription_ui_config import normalize_bi_presets_dict
    from services.vless_subscription_service import VlessSubscriptionService

    monkeypatch.setenv("WHITE_INTERNET_CDN_DOMAIN", "cdn.just1k.pro")
    wi = WhiteInternetSubscription(uuid="55555555-6666-7777-8888-999999999999")
    exits = [
        Server(
            id=26,
            name="NL",
            role="exit_node",
            is_active=True,
            health_state=ServerHealthState.ONLINE,
            lifecycle_status=ServerLifecycleStatus.ACTIVE,
            extra_data={"role": "exit_node", "location_code": "exit26", "in_white_internet": True},
        )
    ]
    tf_only_hub = Server(
        id=1,
        name="TF-Hub",
        role="ru_hub",
        is_active=True,
        health_state=ServerHealthState.ONLINE,
        lifecycle_status=ServerLifecycleStatus.ACTIVE,
        extra_data={
            "role": "ru_hub",
            "cdn_domains": {"cdn_turboflare": "tf.just1k.pro"},
            "secret_base_path": "/assets_tf",
            "xhttp_locations": [
                {"cdn": "cdn_turboflare", "location_code": "exit26", "path": "/assets_tf/turboflare/exit26"}
            ],
        },
    )
    yandex_hub = Server(
        id=2,
        name="YA-Hub",
        role="ru_hub",
        is_active=True,
        health_state=ServerHealthState.ONLINE,
        lifecycle_status=ServerLifecycleStatus.ACTIVE,
        extra_data={
            "role": "ru_hub",
            "cdn_domains": {"cdn_yandex": "cdn.just1k.pro"},
            "secret_base_path": "/assets_ya",
            "xhttp_locations": [
                {"inbound_tag": "just1k-wl-default", "cdn": "cdn_yandex", "path": "/assets_ya/default"},
                {"cdn": "cdn_yandex", "location_code": "exit26", "path": "/assets_ya/default/exit26"},
            ],
        },
    )

    presets_on = normalize_bi_presets_dict({"enabled": True})

    # Turboflare-only hub must NOT hijack bi:preset:* even when WHITE_INTERNET_CDN_DOMAIN is set
    tf_entries = VlessSubscriptionService.generate_bi_xhttp_link_entries(
        wi, tf_only_hub, exit_nodes=exits, bi_presets_cfg=presets_on
    )
    assert [k for k, _ in tf_entries] == ["exit:26:cdn_turboflare"]

    # Yandex hub emits 3 bi:preset:* entries instead of exit:26:cdn_yandex
    ya_entries = VlessSubscriptionService.generate_bi_xhttp_link_entries(
        wi, yandex_hub, exit_nodes=exits, bi_presets_cfg=presets_on
    )
    assert [k for k, _ in ya_entries] == [
        "bi:preset:primary",
        "bi:preset:backup",
        "bi:preset:backup2",
    ]

    # Fail-safe: corrupted config with enabled=True and 0 enabled cards must fall back to regular locations
    all_disabled_cfg = normalize_bi_presets_dict(
        {
            "enabled": True,
            "cards": {
                "primary": {"enabled": False},
                "backup": {"enabled": False},
                "backup2": {"enabled": False},
            },
        }
    )
    fb_entries = VlessSubscriptionService.generate_bi_xhttp_link_entries(
        wi, yandex_hub, exit_nodes=exits, bi_presets_cfg=all_disabled_cfg
    )
    assert [k for k, _ in fb_entries] == ["exit:26:cdn_yandex"]

    # Hidden cdn_yandex disables presets cleanly
    hidden_entries = VlessSubscriptionService.generate_bi_xhttp_link_entries(
        wi, yandex_hub, exit_nodes=exits, hidden_cdns=["cdn_yandex"], bi_presets_cfg=presets_on
    )
    assert hidden_entries == []

    # sort_subscription_entries places unranked auto:bi before bi:preset:* when BI is above Standard
    sorted_items = VlessSubscriptionService.sort_subscription_entries(
        [
            ("exit:26:standard", "std"),
            ("bi:preset:primary", "bp1"),
            ("auto:bi", "autobi"),
        ],
        ["bi:preset:primary", "exit:26:standard"],
        fallback_first_keys={"auto:standard", "auto:bi"},
    )
    assert sorted_items == ["autobi", "bp1", "std"]
