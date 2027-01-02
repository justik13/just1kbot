"""Pydantic schemas for Mini App Admin API requests, synced with just1knode v2 contract."""

from __future__ import annotations

import math
import re
from typing import Literal
from urllib.parse import urlparse

from pydantic import BaseModel, Field, field_validator, model_validator

from config import constants
from services.subscription_ui_config import SUBSCRIPTION_ROUTE_KEY_RE

_TG_FILE_ID_RE = re.compile(r"^[A-Za-z0-9_-]{16,256}$")
_SUBSCRIPTION_ROUTE_KEY_RE = SUBSCRIPTION_ROUTE_KEY_RE


class TopupPayload(BaseModel):
    amount_rub: int = Field(..., ge=39, le=50000)
    idempotency_key: str | None = Field(default=None, max_length=64)


class StandardQuotePayload(BaseModel):
    device_limit: int = Field(..., ge=2, le=10)
    duration_days: int = Field(..., ge=7, le=90)
    operation: Literal["purchase", "renew", "upgrade"] | None = None

    @field_validator("duration_days")
    @classmethod
    def check_duration(cls, value: int) -> int:
        if value not in {7, 30, 90}:
            raise ValueError("duration_days must be 7, 30, or 90")
        return value


class StandardCheckoutPayload(StandardQuotePayload):
    use_balance: bool = True
    idempotency_key: str | None = Field(default=None, max_length=64)


class StandardDowngradePayload(BaseModel):
    target_device_limit: int = Field(..., ge=2, le=10)


class WiCheckoutPayload(BaseModel):
    action: str = Field(..., pattern=r"^(buy|renew|add_slot|topup)$")
    device_limit: int | None = Field(default=None, ge=1, le=3)
    gb: int | None = Field(default=None, ge=10, le=50)
    use_balance: bool = True
    idempotency_key: str | None = Field(default=None, max_length=64)


class WiDowngradePayload(BaseModel):
    target_device_limit: int = Field(..., ge=1, le=2)


class AutoRenewPayload(BaseModel):
    scope: str = Field(..., pattern=r"^(standard|wi)$")
    enabled: bool


class DevicePriorityPayload(BaseModel):
    priority: int = Field(..., ge=-1, le=100)
    replace_hwid: str | None = Field(default=None, max_length=128)


class AddNodePayload(BaseModel):
    api_url: str = Field(..., min_length=8, max_length=500)
    api_key: str = Field(..., min_length=8, max_length=512)
    name: str = Field(default="", max_length=255)
    country_flag: str | None = Field(default=None, max_length=10)


class BiPresetCardPatch(BaseModel):
    enabled: bool | None = None
    title: str | None = Field(default=None, max_length=60)
    badge: str | None = Field(default=None, max_length=30)
    address: str | None = Field(default=None, max_length=253)
    profile: Literal["prod", "fast"] | None = None
    exit_ids: list[int] | None = Field(default=None, max_length=100)

    @field_validator("exit_ids")
    @classmethod
    def check_exit_ids(cls, value: list[int] | None) -> list[int] | None:
        if value is None:
            return None
        cleaned: set[int] = set()
        for item in value:
            if isinstance(item, bool) or item <= 0:
                raise ValueError("Некорректный ID выходной ноды")
            cleaned.add(int(item))
        return sorted(cleaned)

    @field_validator("address")
    @classmethod
    def check_address(cls, value: str | None) -> str | None:
        if value is None:
            return None
        clean = value.strip()
        if not clean:
            return ""
        from services.subscription_ui_config import is_valid_bi_preset_address

        if not is_valid_bi_preset_address(clean):
            raise ValueError("Некорректный адрес: допустимо пусто, IPv4 или домен")
        return clean


class BiPresetsConfigPatch(BaseModel):
    enabled: bool | None = None
    cards: dict[Literal["primary", "backup", "backup2", "turboflare"], BiPresetCardPatch] | None = None


class StubItemPatch(BaseModel):
    title: str | None = Field(default=None, max_length=100)
    desc: str | None = Field(default=None, max_length=30)
    announce: str | None = Field(default=None, max_length=200)


class IncyGlobalSettingsPayload(BaseModel):
    profile_title: str | None = Field(default=None, max_length=120)
    announce: str | None = Field(default=None, max_length=200)
    announce_mode: Literal["append", "replace"] | None = None
    announce_url: str | None = Field(default=None, max_length=500)
    profile_show_devices: bool | None = None
    profile_update_interval: int | None = Field(default=None, ge=1, le=24)
    support_url: str | None = Field(default=None, max_length=500)
    web_page_url: str | None = Field(default=None, max_length=500)
    mtproto_proxy_url: str | None = Field(default=None, max_length=500)
    bi_presets: BiPresetsConfigPatch | None = None
    stub_texts: dict[str, StubItemPatch] | None = None
    hidden_cdns: list[Literal["cdn_yandex", "cdn_turboflare"]] | None = None

    @field_validator("hidden_cdns")
    @classmethod
    def check_hidden_cdns(
        cls, value: list[Literal["cdn_yandex", "cdn_turboflare"]] | None
    ) -> list[str] | None:
        if value is None:
            return None
        from services.subscription_ui_config import normalize_hidden_cdns

        return normalize_hidden_cdns(value)

    @field_validator("stub_texts")
    @classmethod
    def check_stub_keys(cls, value: dict[str, StubItemPatch] | None) -> dict[str, StubItemPatch] | None:
        if value is None:
            return None
        from services.subscription_ui_config import STUB_SPECS_BY_KEY

        unknown = [k for k in value if k not in STUB_SPECS_BY_KEY]
        if unknown:
            raise ValueError(f"Неизвестные ключи заглушек: {', '.join(unknown[:5])}")
        return value

    @field_validator("announce_url", "support_url", "web_page_url")
    @classmethod
    def check_safe_incy_urls(cls, value: str | None) -> str | None:
        if value is None:
            return None
        cleaned = value.strip()
        if not cleaned:
            return ""
        if any(ord(ch) < 33 or ord(ch) == 127 for ch in cleaned):
            raise ValueError("URL не должен содержать пробелы или управляющие символы")
        lower = cleaned.lower()
        if not lower.startswith(("https://", "http://", "tg://")):
            raise ValueError("URL должен начинаться с https://, http:// или tg://")
        return cleaned

    @field_validator("mtproto_proxy_url")
    @classmethod
    def check_mtproto_proxy_url(cls, value: str | None) -> str | None:
        if value is None:
            return None
        clean = value.strip()
        if not clean:
            return ""
        lowered = clean.lower()
        if not lowered.startswith(("https://t.me/proxy?", "tg://proxy?")):
            raise ValueError(
                "Ссылка должна начинаться с https://t.me/proxy? или tg://proxy?"
            )
        return clean



class SubscriptionOrderPayload(BaseModel):
    profile: Literal["combo", "standard", "bi"] = "combo"
    order: list[str] = Field(..., max_length=256)

    @field_validator("order")
    @classmethod
    def check_order_keys(cls, value: list[str]) -> list[str]:
        cleaned: list[str] = []
        seen: set[str] = set()
        for item in value:
            key = str(item or "").strip()
            if not _SUBSCRIPTION_ROUTE_KEY_RE.match(key):
                raise ValueError(f"Некорректный ключ маршрута: {key!r}")
            if key not in seen:
                seen.add(key)
                cleaned.append(key)
        return cleaned


class UpdateNodePayload(BaseModel):
    name: str | None = Field(default=None, min_length=1, max_length=255)
    country_flag: str | None = Field(default=None, max_length=10)
    api_url: str | None = Field(default=None, min_length=1, max_length=500)
    api_key: str | None = Field(default=None, min_length=1, max_length=512)
    in_standard: bool | None = None
    in_white_internet: bool | None = None
    vless_name: str | None = Field(default=None, max_length=120)
    server_description: str | None = Field(default=None, max_length=30)
    # Client-side per-node anti-TSPU controls (just1kbot only)
    std_fp: str | None = Field(default=None, max_length=32)
    fragment_enabled: bool | None = None
    fragment_packets: str | None = Field(default=None, max_length=16)
    fragment_length: str | None = Field(default=None, max_length=32)
    fragment_interval: str | None = Field(default=None, max_length=32)
    wi_fp: str | None = Field(default=None, max_length=32)
    manual_blocked_eu_ids: list[int] | None = Field(default=None, max_length=128)
    reverse_eu_ids: list[int] | None = Field(default=None, max_length=128)
    hosting_limit_gb: int | None = Field(default=None, ge=0, le=1_000_000)
    hosting_reset_day: int | None = Field(default=None, ge=1, le=31)
    host_used_gb: float | None = Field(default=None, ge=0.0, le=1_000_000.0)
    hosting_traffic_mode: Literal["rx_tx", "tx", "rx"] | None = None
    hosting_traffic_unit: Literal["gib", "gb"] | None = None

    @field_validator("hosting_limit_gb", "hosting_reset_day", "host_used_gb", mode="before")
    @classmethod
    def check_not_bool_numeric(cls, value: object) -> object:
        if isinstance(value, bool):
            raise ValueError("Ожидается числовое значение")
        return value

    @field_validator("host_used_gb")
    @classmethod
    def check_host_used_gb_finite(cls, value: float | None) -> float | None:
        if value is not None and not math.isfinite(value):
            raise ValueError("host_used_gb должен быть конечным числом")
        return value

    @field_validator("manual_blocked_eu_ids", "reverse_eu_ids")
    @classmethod
    def check_eu_id_list(cls, value: list[int] | None) -> list[int] | None:
        if value is None:
            return None
        cleaned: list[int] = []
        seen: set[int] = set()
        for item in value:
            if isinstance(item, bool) or not isinstance(item, int) or item <= 0:
                raise ValueError("Список ID должен содержать только положительные ID серверов")
            if item not in seen:
                seen.add(item)
                cleaned.append(item)
        return sorted(cleaned)

    @field_validator("std_fp", "wi_fp")
    @classmethod
    def check_fp(cls, value: str | None) -> str | None:
        if value is None:
            return None
        clean = value.strip().lower()
        if not clean:
            return ""
        if clean not in constants.VALID_VLESS_TLS_FINGERPRINTS:
            allowed = ", ".join(sorted(constants.VALID_VLESS_TLS_FINGERPRINTS))
            raise ValueError(f"uTLS fingerprint '{clean}' не поддерживается (допустимо: {allowed})")
        return clean

    @field_validator("fragment_packets")
    @classmethod
    def check_fragment_packets(cls, value: str | None) -> str | None:
        if value is None:
            return None
        clean = value.strip().lower()
        if not clean:
            return ""
        if clean not in constants.VALID_FRAGMENT_PACKETS:
            raise ValueError("fragment_packets: допустимо tlshello, 1-3, 1, all")
        return clean

    @field_validator("fragment_length")
    @classmethod
    def check_fragment_length(cls, value: str | None) -> str | None:
        return constants.normalize_int_or_range(
            value, min_val=1, max_val=1500, field_label="fragment_length"
        )

    @field_validator("fragment_interval")
    @classmethod
    def check_fragment_interval(cls, value: str | None) -> str | None:
        return constants.normalize_int_or_range(
            value, min_val=1, max_val=500, field_label="fragment_interval"
        )


class ToggleNodePayload(BaseModel):
    is_active: bool | None = None


_ALLOWED_BROADCAST_AUDIENCES = frozenset({
    "all",
    "active",
    "active_standard",
    "active_wi",
    "expiring_3d",
    "expired",
    "no_sub",
    "never",
    "test",
})


def _validate_audience(value: str) -> str:
    clean = value.strip()
    if clean in _ALLOWED_BROADCAST_AUDIENCES:
        return clean
    raise ValueError("Недопустимая аудитория")


class AdminUserAdjustPayload(BaseModel):
    action: Literal[
        "balance",
        "forgive_debt",
        "grant_standard",
        "grant_wi",
        "disable_standard",
        "disable_wi",
        "wi_traffic",
        "restrictions",
        "refund_debit",
    ]
    amount_rub: int | None = Field(default=None, ge=-100000, le=100000)
    days: int | None = Field(default=None, ge=-3650, le=3650)
    device_limit: int | None = Field(default=None, ge=1, le=20)
    traffic_action: Literal["add_gb", "deduct_extra_gb", "reset_used", "set_base_gb"] | None = None
    gb: int | None = Field(default=None, ge=1, le=5000)
    order_id: str | None = Field(default=None, max_length=64)
    idempotency_key: str | None = Field(default=None, max_length=64)
    financial_hold: bool | None = None
    topup_blocked: bool | None = None
    notify_user: bool | None = None
    send_note_to_user: bool = False
    note: str | None = Field(default=None, max_length=120)

    @model_validator(mode="after")
    def check_action_fields(self) -> "AdminUserAdjustPayload":
        if self.action == "balance":
            if self.amount_rub is None or self.amount_rub == 0:
                raise ValueError("amount_rub must be non-zero for balance adjustment")
        elif self.action == "forgive_debt":
            if self.amount_rub is not None and self.amount_rub <= 0:
                raise ValueError("amount_rub must be positive for forgive_debt")
        elif self.action == "refund_debit":
            if not (self.order_id or "").strip():
                raise ValueError("order_id is required for refund_debit")
            if self.amount_rub is None or self.amount_rub < 1:
                raise ValueError("amount_rub (>= 1) is required for refund_debit")
        elif self.action == "grant_standard":
            if self.days is None:
                raise ValueError("days is required for grant_standard")
            if self.days == 0 and self.device_limit is None:
                raise ValueError("Укажите дни или лимит устройств")
            if self.device_limit is not None and not (
                constants.STANDARD_MIN_DEVICES <= self.device_limit <= constants.STANDARD_MAX_DEVICES
            ):
                raise ValueError(
                    f"Лимит устройств должен быть от {constants.STANDARD_MIN_DEVICES} до {constants.STANDARD_MAX_DEVICES}"
                )
        elif self.action == "grant_wi":
            if self.days is None:
                raise ValueError("days is required for grant_wi")
            if self.days == 0 and self.device_limit is None:
                raise ValueError("Укажите дни или лимит устройств")
            if self.device_limit is not None and not (
                1 <= self.device_limit <= constants.WHITE_INTERNET_MAX_DEVICE_LIMIT
            ):
                raise ValueError(
                    f"Лимит устройств должен быть от 1 до {constants.WHITE_INTERNET_MAX_DEVICE_LIMIT}"
                )
        elif self.action == "wi_traffic":
            if self.traffic_action is None:
                raise ValueError("traffic_action is required for wi_traffic")
            if self.traffic_action in ("add_gb", "deduct_extra_gb", "set_base_gb") and (
                self.gb is None or self.gb < 1
            ):
                raise ValueError("gb (>= 1) is required for add_gb/deduct_extra_gb/set_base_gb")
        elif self.action == "restrictions" and (
            self.financial_hold is None and self.topup_blocked is None
        ):
            raise ValueError("financial_hold or topup_blocked is required for restrictions")
        return self


class NodeLifecyclePayload(BaseModel):
    lifecycle_status: Literal["active", "decommissioning"]


class AdminUserOptionalNotifyPayload(BaseModel):
    notify_user: bool = False


class AdminDirectMessagePayload(BaseModel):
    text: str = Field(..., min_length=1, max_length=4096)


class BroadcastPreviewPayload(BaseModel):
    target_audience: str = Field(..., min_length=1, max_length=64)
    service_scope: Literal["standard", "white_internet"] | None = None

    @field_validator("target_audience")
    @classmethod
    def check_audience(cls, value: str) -> str:
        return _validate_audience(value)


class BroadcastStartPayload(BaseModel):
    target_audience: str = Field(..., min_length=1, max_length=64)
    text: str = Field(..., min_length=1, max_length=4096)
    media_url: str | None = Field(default=None, max_length=500)

    @field_validator("target_audience")
    @classmethod
    def check_audience(cls, value: str) -> str:
        return _validate_audience(value)

    @field_validator("media_url")
    @classmethod
    def check_media_url(cls, value: str | None) -> str | None:
        if value is None:
            return None
        clean = value.strip()
        if not clean:
            return None
        lowered = clean.lower()
        if lowered.startswith("http://"):
            raise ValueError("URL изображения должен использовать HTTPS")
        if lowered.startswith("https://"):
            if any(ch.isspace() for ch in clean):
                raise ValueError("Некорректный HTTPS URL изображения")
            parsed = urlparse(clean)
            if parsed.scheme != "https" or not parsed.netloc:
                raise ValueError("Некорректный HTTPS URL изображения")
            return clean
        if _TG_FILE_ID_RE.fullmatch(clean):
            return clean
        raise ValueError("Укажите корректный HTTPS URL или Telegram file_id изображения")


class MassBonusPayload(BaseModel):
    target_audience: str = Field(..., min_length=1, max_length=64)
    amount_rub: int = Field(..., ge=1, le=50000)
    reason: str = Field(default="", max_length=200)
    notify_users: bool = True

    @field_validator("target_audience")
    @classmethod
    def check_audience(cls, value: str) -> str:
        return _validate_audience(value)


class MassExtendPayload(BaseModel):
    service_scope: Literal["standard", "white_internet"]
    target_audience: str = Field(..., min_length=1, max_length=64)
    days: int = Field(..., ge=1, le=365)
    reason: str = Field(default="", max_length=200)
    notify_users: bool = True

    @field_validator("target_audience")
    @classmethod
    def check_audience(cls, value: str) -> str:
        return _validate_audience(value)


class PaymentsMaintenancePayload(BaseModel):
    enabled: bool


class NyEventTogglePayload(BaseModel):
    enabled: bool | None = None
    theme_enabled: bool | None = None

    @model_validator(mode="after")
    def validate_any_field(self) -> "NyEventTogglePayload":
        if self.enabled is None and self.theme_enabled is None:
            raise ValueError("Необходимо передать enabled или theme_enabled")
        return self


class PromoDiscountSettingsPayload(BaseModel):
    enabled: bool | None = None
    percent: int | None = Field(default=None, ge=0, le=50)
    label: str | None = Field(default=None, max_length=60)
    ends_at: str | None = Field(default=None, max_length=64)

    @model_validator(mode="after")
    def validate_any_field(self) -> "PromoDiscountSettingsPayload":
        if (
            self.enabled is None
            and self.percent is None
            and self.label is None
            and "ends_at" not in self.model_fields_set
        ):
            raise ValueError("Необходимо передать хотя бы один параметр скидки")
        return self


class StatusBannerPayload(BaseModel):
    enabled: bool = False
    level: Literal["info", "warn", "down"] = "warn"
    text: str = Field(default="", max_length=240)
    ends_at: str | None = Field(default=None, max_length=64)


class ServersStatusConfigPayload(BaseModel):
    visible_keys: list[str] | None = Field(default=None, max_length=200)
    hidden_keys: list[str] = Field(default_factory=list, max_length=200)
    row_order: list[str] = Field(default_factory=list, max_length=200)
    maintenance_keys: list[str] = Field(default_factory=list, max_length=200)
    custom_names: dict[str, str] = Field(default_factory=dict)
    tg_show_all: bool = False
    banner: StatusBannerPayload = Field(default_factory=StatusBannerPayload)

    @model_validator(mode="after")
    def _validate_custom_names(self) -> "ServersStatusConfigPayload":
        if len(self.custom_names) > 200:
            raise ValueError("Слишком много пользовательских названий (максимум 200)")
        for k, v in self.custom_names.items():
            if len(str(k)) > 64 or len(str(v)) > 120:
                raise ValueError("Слишком длинный ключ или название локации")
        return self

