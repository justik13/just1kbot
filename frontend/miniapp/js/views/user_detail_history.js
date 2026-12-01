import { api } from "../api.js?v=2.8.0";
import {
    ORDER_KIND_MAP,
    ORDER_STATUS_MAP,
    formatAuditAction,
    formatLedgerEntryType,
    formatMetadataFlag,
    formatOrderAmountLabel,
    formatOrderPaymentBreakdown,
} from "../admin_labels.js?v=2.8.0";
import { escapeHtml, formatDate, openModal, showToast, withButtonLoading } from "../ui.js?v=2.8.0";

function _newRefundIdemKey() {
    if (typeof crypto !== "undefined" && typeof crypto.randomUUID === "function") {
        return crypto.randomUUID();
    }
    return `rd-${Date.now()}-${Math.random().toString(36).slice(2, 10)}`;
}

export function openRefundDebitModal({ userId, orderId, defaultAmount, maxAmount, userLabel = "", onSuccess = null }) {
    const safeMax = Math.max(1, Math.floor(Number(maxAmount || 0)));
    const safeDefault = Math.min(safeMax, Math.max(1, Math.floor(Number(defaultAmount || safeMax))));
    const shortId = String(orderId || "").slice(0, 8);
    let idemKey = _newRefundIdemKey();

    const form = document.createElement("form");
    form.className = "field";
    form.style.gap = "12px";
    form.innerHTML = `
        <div class="muted" style="font-size:12px; line-height:1.45;">
            Заказ <span class="mono">#${escapeHtml(shortId)}</span>${userLabel ? ` · ${escapeHtml(userLabel)}` : ""}.<br>
            Доступно к списанию с основного баланса (real): <strong style="color:var(--text-primary);">${safeMax} ₽</strong>.
            Если на счёте меньше средств, разница уйдёт в долг.
        </div>
        <div class="field">
            <label for="refundDebitAmountInput">Сумма списания (от 1 до ${safeMax} ₽)</label>
            <input id="refundDebitAmountInput" name="amount_rub" class="input tabular" type="number" min="1" max="${safeMax}" step="1" value="${safeDefault}" required>
        </div>
        <div class="field">
            <label for="refundDebitNoteInput">Комментарий (необязательно)</label>
            <input id="refundDebitNoteInput" name="note" class="input" type="text" maxlength="120" placeholder="Например: ручной возврат ЮKassa">
        </div>
        <button id="refundDebitSubmitBtn" type="submit" class="btn btn-danger-filled btn-lg">Списать ${safeDefault} ₽</button>
    `;

    const close = openModal("Списать возврат", form);
    const amtInput = form.querySelector("#refundDebitAmountInput");
    const noteInput = form.querySelector("#refundDebitNoteInput");
    const submitBtn = form.querySelector("#refundDebitSubmitBtn");

    amtInput.addEventListener("input", () => {
        idemKey = _newRefundIdemKey();
        amtInput.removeAttribute("aria-invalid");
        const val = Number(amtInput.value);
        if (Number.isInteger(val) && val >= 1 && val <= safeMax) {
            submitBtn.textContent = `Списать ${val} ₽`;
        }
    });

    form.addEventListener("submit", async (e) => {
        e.preventDefault();
        const raw = amtInput.value.trim();
        const amount = /^\d+$/.test(raw) ? Number(raw) : NaN;
        if (!Number.isInteger(amount) || amount < 1 || amount > safeMax) {
            amtInput.setAttribute("aria-invalid", "true");
            amtInput.focus();
            showToast(`Укажите целое число от 1 до ${safeMax} ₽`, "error");
            return;
        }
        const note = noteInput.value.trim() || null;
        try {
            await withButtonLoading(submitBtn, "Списание…", async () => {
                const payload = {
                    action: "refund_debit",
                    order_id: orderId,
                    amount_rub: amount,
                    idempotency_key: idemKey,
                };
                if (note) payload.note = note;
                const res = await api.adjustUser(userId, payload);
                showToast(res.message || `Списано ${amount} ₽ (real)`);
                close();
                if (typeof onSuccess === "function") {
                    await onSuccess();
                }
            });
        } catch (err) {
            showToast(err.message || "Не удалось списать возврат", "error");
        }
    });
}

function _formatShortHwid(hwid) {
    const raw = String(hwid || "");
    if (raw.length <= 20) return raw;
    return `${raw.slice(0, 10)}…${raw.slice(-8)}`;
}

export function renderHistoryTabContent(tab, details) {
    if (tab === "orders") {
        const orders = details.recent_orders || [];
        const ordersHtml = !orders.length
            ? `<div class="muted" style="text-align:center; padding:16px;">Заказов нет</div>`
            : orders
                  .map((o) => {
                      const stInfo = ORDER_STATUS_MAP[o.status] || {
                          text: o.status || "—",
                          cls: "chip-muted",
                      };
                      const kindLabel = ORDER_KIND_MAP[o.kind] || o.kind || "";
                      const paymentBreakdown = formatOrderPaymentBreakdown(o);
                      const amountLabel = formatOrderAmountLabel(o);
                      const flags = Array.isArray(o.metadata_flags) ? o.metadata_flags : [];
                      const flagsHtml = flags
                          .map((flag) => {
                              const info = formatMetadataFlag(flag);
                              return `<span class="chip ${info.cls}">${escapeHtml(info.text)}</span>`;
                          })
                          .join("");
                      const needsReview = flags.includes("requires_manual_review");
                      const remCredit = Math.max(0, Number(o.remaining_credit_rub || 0));
                      const refundDebited = Math.max(0, Number(o.refund_debited_rub || 0));
                      const uncollected =
                          o.uncollected_refund_rub != null
                              ? Math.max(0, Number(o.uncollected_refund_rub))
                              : remCredit;
                      const isRefundStatus = o.status === "refunded" || o.status === "partially_refunded";
                      const canRefundDebit = isRefundStatus && uncollected > 0 && remCredit > 0;
                      const showRefundDebitedBadge = isRefundStatus && refundDebited > 0;
                      const defaultRefundDebit = canRefundDebit
                          ? Math.min(remCredit, Math.max(1, uncollected))
                          : 0;
                      return `
                    <div class="item-row">
                        <div class="row">
                            <span style="font-weight:600; font-size:13px;">${escapeHtml(kindLabel)}${o.description ? ` · ${escapeHtml(o.description)}` : ""}</span>
                            <span class="tabular" style="font-weight:600; flex-shrink:0; white-space:nowrap;">${escapeHtml(amountLabel)}</span>
                        </div>
                        ${
                            paymentBreakdown
                                ? `<div class="meta-text">Оплата: ${escapeHtml(paymentBreakdown)}</div>`
                                : ""
                        }
                        <div class="history-row-meta">
                            <span>${formatDate(o.created_at)}</span>
                            <span class="chip ${stInfo.cls}">${escapeHtml(stInfo.text)}</span>
                        </div>
                        <div class="filter-pills" style="margin-top:4px;">
                            <button type="button" class="mono-copy" data-copy-val="${escapeHtml(o.id)}" data-copy-msg="ID заказа скопирован">ID: ${escapeHtml(String(o.id).slice(0, 8))}…</button>
                            ${
                                o.external_id
                                    ? `<button type="button" class="mono-copy" data-copy-val="${escapeHtml(o.external_id)}" data-copy-msg="ID ЮKassa скопирован">ЮKassa: ${escapeHtml(String(o.external_id).slice(0, 12))}…</button>`
                                    : ""
                            }
                            ${flagsHtml}
                            ${
                                showRefundDebitedBadge
                                    ? `<span class="chip chip-muted">Списано ${refundDebited} ₽</span>`
                                    : ""
                            }
                        </div>
                        ${
                            needsReview || canRefundDebit
                                ? `<div class="actions-row" style="margin-top:6px;">
                                    ${
                                        needsReview
                                            ? `<button type="button" class="btn btn-sm btn-secondary" data-ack-review="${escapeHtml(o.id)}">Проверено</button>`
                                            : ""
                                    }
                                    ${
                                        canRefundDebit
                                            ? `<button type="button" class="btn btn-sm btn-danger" data-refund-debit="${escapeHtml(o.id)}" data-refund-max="${remCredit}" data-refund-default="${defaultRefundDebit}">Списать возврат</button>`
                                            : ""
                                    }
                                </div>`
                                : ""
                        }
                    </div>
                `;
                  })
                  .join("");
        return `
            ${ordersHtml}
            <button id="detOpenFinancesBtn" type="button" class="btn btn-sm" style="align-self:flex-start; margin-top:4px;">Все заказы в Финансах →</button>
        `;
    }

    if (tab === "ledger") {
        const entries = details.recent_ledger || [];
        if (!entries.length) {
            return `<div class="muted" style="text-align:center; padding:16px;">Операций по балансу нет</div>`;
        }
        return entries
            .map((entry) => {
                const amt = Number(entry.amount || 0);
                const signStr = amt > 0 ? `+${amt} ₽` : `${amt} ₽`;
                const amtCls = amt > 0 ? "amount-pos" : amt < 0 ? "amount-err" : "tabular";
                const bucketLabel = entry.bucket === "bonus" ? "бонус" : "основной";
                const typeLabel = formatLedgerEntryType(entry.entry_type);
                return `
                    <div class="item-row">
                        <div class="row">
                            <span style="font-weight:600; font-size:13px;">${escapeHtml(typeLabel)} <span class="chip chip-muted">${bucketLabel}</span></span>
                            <span class="${amtCls}" style="font-weight:600;">${escapeHtml(signStr)}</span>
                        </div>
                        ${
                            entry.description
                                ? `<div class="meta-text">${escapeHtml(entry.description)}</div>`
                                : ""
                        }
                        <div class="history-row-meta">
                            <span>${formatDate(entry.created_at)}</span>
                        </div>
                    </div>
                `;
            })
            .join("");
    }

    if (tab === "devices") {
        const events = details.recent_device_events || [];
        if (!events.length) {
            return `<div class="muted" style="text-align:center; padding:16px;">Событий устройств нет</div>`;
        }
        return events
            .map((ev) => {
                const title = [ev.device_model, ev.platform].filter(Boolean).join(" · ") || "Устройство";
                return `
                    <div class="item-row">
                        <div class="row">
                            <span style="font-weight:600; font-size:13px;">${escapeHtml(title)}</span>
                            <span class="meta-text">${formatDate(ev.created_at)}</span>
                        </div>
                        ${
                            ev.hwid
                                ? `<div style="margin-top:4px;"><button type="button" class="mono-copy" data-copy-val="${escapeHtml(ev.hwid)}" data-copy-msg="HWID скопирован">${escapeHtml(_formatShortHwid(ev.hwid))}</button></div>`
                                : ""
                        }
                    </div>
                `;
            })
            .join("");
    }

    const audits = details.recent_audit || [];
    const auditsHtml = !audits.length
        ? `<div class="muted" style="text-align:center; padding:16px;">Записей аудита нет</div>`
        : audits
              .map((a) => {
                  const actionLabel = formatAuditAction(a.action);
                  const detailsStr =
                      typeof a.details === "string"
                          ? a.details
                          : a.details
                            ? JSON.stringify(a.details)
                            : "";
                  const adminMeta = a.admin_telegram_id
                      ? `Админ ${escapeHtml(String(a.admin_telegram_id))} · `
                      : "";
                  return `
                <div class="item-row">
                    <div class="row">
                        <span class="chip chip-muted">${escapeHtml(actionLabel)}</span>
                        <span class="meta-text">${adminMeta}${formatDate(a.created_at)}</span>
                    </div>
                    ${
                        detailsStr
                            ? `<div class="mono meta-text" style="white-space:pre-wrap; word-break:break-word;">${escapeHtml(detailsStr)}</div>`
                            : ""
                    }
                </div>
            `;
              })
              .join("");
    return `
        ${auditsHtml}
        <button id="detOpenAuditBtn" type="button" class="btn btn-sm" style="align-self:flex-start; margin-top:4px;">Весь аудит пользователя →</button>
    `;
}
