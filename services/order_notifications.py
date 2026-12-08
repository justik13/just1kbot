"""Notification-debt flags for credited orders (pure metadata helpers).

Money arrival (fresh settlement or hold release) creates a notification debt
(``Order.metadata_['late_notify_pending']``). Three deliverers share the
contract: the YooKassa webhook (proactive push), the ``order_check`` button
(immediate render) and the credit-notify worker (backstop for users who
already left the payment screen). Whoever delivers first clears the flag.

This module is intentionally free of ``bot.*`` imports (architectural
firewall: ``services/*.py`` may import only ``bot.texts``): the actual
sending lives in ``services/workers/credit_notifications.py`` and
``bot/handlers/webhook.py``.
"""

from __future__ import annotations

from database.models import Order

LATE_NOTIFY_PENDING_KEY = "late_notify_pending"
LATE_NOTIFY_ATTEMPTS_KEY = "late_notify_attempts"
REFERRER_PENDING_KEY = "referrer_notify_pending"
REFERRER_ATTEMPTS_KEY = "referrer_notify_attempts"


def is_notify_pending(order: Order) -> bool:
    """Return True if the order still has an undelivered credit notification flag."""
    meta = getattr(order, "metadata_", None)
    return bool(isinstance(meta, dict) and meta.get(LATE_NOTIFY_PENDING_KEY))


def mark_notify_pending(order: Order) -> None:
    """Record an undelivered notification debt on the order (no DB IO).

    Also drops any stale attempt counter: a new settlement (fresh or hold
    release) re-arms the full retry budget.
    """
    meta = dict(order.metadata_ or {})
    meta[LATE_NOTIFY_PENDING_KEY] = True
    meta.pop(LATE_NOTIFY_ATTEMPTS_KEY, None)
    order.metadata_ = meta


def mark_notified(order: Order) -> None:
    """Clear the notification debt after a confirmed delivery (no DB IO)."""
    meta = dict(order.metadata_ or {})
    meta.pop(LATE_NOTIFY_PENDING_KEY, None)
    meta.pop(LATE_NOTIFY_ATTEMPTS_KEY, None)
    order.metadata_ = meta


def mark_referrer_notified(order: Order) -> None:
    """Clear the referrer-push debt after a confirmed delivery (no DB IO)."""
    meta = dict(order.metadata_ or {})
    meta.pop(REFERRER_PENDING_KEY, None)
    meta.pop(REFERRER_ATTEMPTS_KEY, None)
    order.metadata_ = meta


def build_refund_alert_info_from_order(
    order: Order,
    *,
    fallback_refund_id: str | None = None,
    fallback_payment_id: str | None = None,
) -> dict:
    """Build normalized admin alert payload from a refunded/quarantined Order."""
    order_meta = order.metadata_ or {}
    ap = order_meta.get("auto_purchase") if isinstance(order_meta.get("auto_purchase"), dict) else None
    notes: list[str] = []
    if order_meta.get("refund_payment_id_mismatch"):
        notes.append(f"payment_id_mismatch={order_meta['refund_payment_id_mismatch']}")
    if order_meta.get("refund_amount_mismatch"):
        notes.append(str(order_meta["refund_amount_mismatch"]))
    if order_meta.get("late_payment_after_api_refund"):
        notes.append("late_payment_after_api_refund")
    return {
        "order_id": str(order.id),
        "user_id": order.user_id,
        "service_type": order.service_type,
        "auto_purchase_target": ap.get("service_type") if ap else None,
        "status": order.status,
        "order_amount_rub": order.amount_rub,
        "refunded_amount_rub": order_meta.get("refunded_amount_rub")
        or order_meta.get("partial_refund_amount_rub")
        or order.amount_rub,
        "payment_id": order.external_id or fallback_payment_id or "",
        "refund_id": order_meta.get("refund_external_id") or fallback_refund_id or "",
        "refund_received_on_canceled": bool(order_meta.get("refund_received_on_canceled")),
        "refunded_during_pending": bool(order_meta.get("refunded_during_pending")),
        "note": "; ".join(notes),
    }
