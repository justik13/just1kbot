"""Unit tests for subscription URL generation, header sanitization, and network contracts."""

import base64
import ipaddress
import urllib.parse

from bot.handlers.vless_web import (
    _make_inline_stub,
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
    assert "alpn=h2,http/1.1" in link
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
    assert by_slot["turboflare"]["key"] == "bi:preset:turboflare"
    assert by_slot["turboflare"]["cdn"] == "cdn_turboflare"
    assert by_slot["turboflare"]["profile"] == "prod"
    assert by_slot["turboflare"]["exit_ids"] == []

    # Strict Auto-mode: enabled is always True even if legacy DB stored enabled=False
    legacy_off = normalize_bi_presets_dict({"enabled": False})
    assert legacy_off["enabled"] is True

    import urllib.parse

    from services.vless_subscription_service import VlessSubscriptionService

    assert VlessSubscriptionService._build_vless_fragment("🌐", "Node") == "Node"
    assert VlessSubscriptionService._build_vless_fragment(None, "Node") == "Node"
    assert urllib.parse.unquote(
        VlessSubscriptionService._build_vless_fragment("🇪🇪", "Эстония")
    ) == "🇪🇪 Эстония"


def test_generate_bi_preset_link():
    import json
    import urllib.parse

    from database.models import WhiteInternetSubscription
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

    # Turboflare-only hub emits bi:preset:turboflare (never hijacks Yandex slots)
    tf_entries = VlessSubscriptionService.generate_bi_xhttp_link_entries(
        wi, tf_only_hub, exit_nodes=exits, bi_presets_cfg=presets_on
    )
    assert [k for k, _ in tf_entries] == ["bi:preset:turboflare"]

    # Yandex hub emits 3 bi:preset:* entries (primary, backup, backup2)
    ya_entries = VlessSubscriptionService.generate_bi_xhttp_link_entries(
        wi, yandex_hub, exit_nodes=exits, bi_presets_cfg=presets_on
    )
    assert [k for k, _ in ya_entries] == [
        "bi:preset:primary",
        "bi:preset:backup",
        "bi:preset:backup2",
    ]

    # Strict Auto-mode: 0 enabled cards yields empty list (no legacy per-country fallback)
    all_disabled_cfg = normalize_bi_presets_dict(
        {
            "enabled": True,
            "cards": {
                "primary": {"enabled": False},
                "backup": {"enabled": False},
                "backup2": {"enabled": False},
                "turboflare": {"enabled": False},
            },
        }
    )
    fb_entries = VlessSubscriptionService.generate_bi_xhttp_link_entries(
        wi, yandex_hub, exit_nodes=exits, bi_presets_cfg=all_disabled_cfg
    )
    assert fb_entries == []

    # Hidden cdn_yandex disables presets cleanly
    hidden_entries = VlessSubscriptionService.generate_bi_xhttp_link_entries(
        wi, yandex_hub, exit_nodes=exits, hidden_cdns=["cdn_yandex"], bi_presets_cfg=presets_on
    )
    assert hidden_entries == []

    # sort_subscription_entries preserves custom order and appends unranked items
    sorted_items = VlessSubscriptionService.sort_subscription_entries(
        [
            ("exit:26:standard", "std"),
            ("bi:preset:primary", "bp1"),
            ("bi:preset:backup", "bp2"),
        ],
        ["bi:preset:primary", "exit:26:standard"],
    )
    assert sorted_items == ["bp1", "std", "bp2"]
