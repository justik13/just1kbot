import { api } from "../api.js?v=2.8.0";
import {
    escapeHtml,
    formatBytesGb,
    formatRelativeTime,
    isPermanentIso,
    newIdempotencyKey,
    openExternalLink,
    openModal,
    safeFormatDate as _uiSafeFormatDate,
    showConfirmModal,
    showToast,
} from "../ui.js?v=2.8.0";

const _CHEVRON_DOWN_SVG = `<svg class="icon-svg" aria-hidden="true" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.5" stroke-linecap="round" stroke-linejoin="round"><polyline points="6 9 12 15 18 9"/></svg>`;

function _resolveEffectiveDiscount(d, { allowWelcome = false } = {}) {
    const ref = (d && d.referrals) || {};
    const promo = (d && d.promo_discount) || {};
    const promoPct = promo.active ? Math.max(0, Number(promo.percent || 0)) : 0;
    const welcomePct = (allowWelcome && ref.welcome_discount_eligible)
        ? Math.max(0, Number(ref.welcome_discount_pct || 25))
        : 0;
    if (promoPct <= 0 && welcomePct <= 0) {
        return { pct: 0, source: null, label: "" };
    }
    if (promoPct >= welcomePct) {
        const lbl = String(promo.label || "Праздничная скидка").trim() || "Праздничная скидка";
        return { pct: promoPct, source: "promo", label: `${lbl} −${promoPct}%` };
    }
    return { pct: welcomePct, source: "welcome", label: `Приветственная скидка −${welcomePct}%` };
}

function _formatTilePriceHtml(basePrice, discountPct) {
    if (basePrice == null) return "—";
    if (!discountPct || discountPct <= 0) return `${basePrice} ₽`;
    const disc = Math.floor((basePrice * discountPct) / 100);
    const total = Math.max(1, basePrice - disc);
    if (total >= basePrice) return `${basePrice} ₽`;
    return `<s style="opacity:0.55; font-weight:400; font-size:0.85em;">${basePrice}</s> ${total} ₽`;
}

export function calcStdPrice(source, devices, days, atIso = null) {
    const pricing = source && source.pricing;
    let plans = pricing && pricing.standard_plans;
    const next = pricing && pricing.standard_next_pricing;
    if (
        atIso
        && next
        && next.effective_at
        && next.plans
        && typeof next.plans === "object"
    ) {
        const atMs = new Date(atIso).getTime();
        const effMs = new Date(next.effective_at).getTime();
        if (Number.isFinite(atMs) && Number.isFinite(effMs) && atMs >= effMs) {
            plans = next.plans;
        }
    }
    const entry = plans && plans[String(days)];
    if (entry && typeof entry === "object" && entry.base_rub != null && entry.step_rub != null) {
        return Number(entry.base_rub) + Math.max(0, devices - 2) * Number(entry.step_rub);
    }
    return null;
}

export function calcBalanceSplit(priceRub, bal, useBalance, minTopupRub = 39) {
    const price = Math.max(0, Number(priceRub || 0));
    const minCard = Math.max(1, Number(minTopupRub || 39));
    if (price === 0) {
        return { balUsed: 0, cardDue: 0, changeLeft: 0 };
    }
    const avail = Math.max(0, Number((bal && bal.total) || 0));
    if (!useBalance || avail <= 0) {
        const cardDue = Math.max(minCard, price);
        return { balUsed: 0, cardDue, changeLeft: Math.max(0, cardDue - price) };
    }
    if (avail >= price) {
        return { balUsed: price, cardDue: 0, changeLeft: 0 };
    }
    const missing = price - avail;
    const cardDue = Math.max(minCard, missing);
    const changeLeft = Math.max(0, cardDue - missing);
    return { balUsed: avail, cardDue, changeLeft };
}

function _renderSplitQuoteLines(split, minTopup, availBal) {
    const lines = [];
    if (split.changeLeft > 0) {
        if (split.balUsed > 0) {
            lines.push(`<div class="quote-line"><span>На балансе</span><strong>${availBal} ₽</strong></div>`);
        }
        lines.push(`<div class="quote-line"><span>Пополнение картой / СБП (мин. ${minTopup} ₽)</span><strong>${split.cardDue} ₽</strong></div>`);
        if (split.balUsed === 0 && availBal > 0) {
            lines.push(`<div class="quote-line"><span>Добавится на баланс после оплаты</span><strong style="color:var(--accent-emerald);">+${split.changeLeft} ₽</strong></div>`);
        } else {
            lines.push(`<div class="quote-line"><span>Останется на балансе после оплаты</span><strong style="color:var(--accent-emerald);">${split.changeLeft} ₽</strong></div>`);
        }
        return lines;
    }
    if (split.balUsed > 0) {
        lines.push(`<div class="quote-line"><span>С баланса</span><strong>-${split.balUsed} ₽</strong></div>`);
    }
    lines.push(
        split.cardDue > 0
            ? `<div class="quote-line"><span>К оплате картой / СБП</span><strong>${split.cardDue} ₽</strong></div>`
            : `<div class="quote-line"><span>К оплате картой / СБП</span><strong style="color:var(--accent-emerald);">0 ₽</strong></div>`
    );
    return lines;
}

function _calcProjectedExpiryIso(currentExpiresAt, addDays, nowMs) {
    const curMs = currentExpiresAt ? new Date(currentExpiresAt).getTime() : 0;
    const baseMs = Number.isFinite(curMs) && curMs > nowMs ? curMs : nowMs;
    return new Date(baseMs + Number(addDays || 0) * 86400 * 1000).toISOString();
}

const _PENDING_ORDER_KEY_PREFIX = "j1k_pending_order_v1";
const _ACKED_PAID_ORDER_KEY_PREFIX = "j1k_acked_paid_order_v1";
const _PENDING_ORDER_TTL_MS = 2 * 3600 * 1000;
let _cachedStorageUserId = "";

export function syncPendingOrderUserId(rawId) {
    if (rawId != null && String(rawId).trim()) {
        _cachedStorageUserId = String(rawId).trim();
    }
}

function _resolveStorageUserId(d = null) {
    const profileId = d && d.user_profile && d.user_profile.telegram_id;
    if (profileId != null && String(profileId).trim()) {
        _cachedStorageUserId = String(profileId).trim();
        return _cachedStorageUserId;
    }
    if (_cachedStorageUserId) {
        return _cachedStorageUserId;
    }
    const tgId = window.Telegram?.WebApp?.initDataUnsafe?.user?.id;
    if (tgId != null && String(tgId).trim()) {
        return String(tgId).trim();
    }
    return "";
}

function _pendingOrderStorageKey(userId = "") {
    return userId ? `${_PENDING_ORDER_KEY_PREFIX}_${userId}` : _PENDING_ORDER_KEY_PREFIX;
}

function _ackedPaidOrderStorageKey(userId = "") {
    return userId ? `${_ACKED_PAID_ORDER_KEY_PREFIX}_${userId}` : _ACKED_PAID_ORDER_KEY_PREFIX;
}

function _savePendingOrder(record, userId = "") {
    try {
        if (!record || !record.order_id) return;
        const scopedId = userId || _resolveStorageUserId();
        localStorage.setItem(
            _pendingOrderStorageKey(scopedId),
            JSON.stringify({ ...record, user_id: scopedId || null, saved_at: Date.now() })
        );
    } catch {
        /* ignore storage failures */
    }
}

function _loadPendingOrder(userId = "") {
    try {
        const scopedId = userId || _resolveStorageUserId();
        const key = _pendingOrderStorageKey(scopedId);
        const raw = localStorage.getItem(key);
        if (!raw) return null;
        const parsed = JSON.parse(raw);
        if (!parsed || !parsed.order_id) return null;
        if (scopedId && parsed.user_id && String(parsed.user_id) !== String(scopedId)) {
            localStorage.removeItem(key);
            return null;
        }
        if (parsed.saved_at && (Date.now() - Number(parsed.saved_at)) > _PENDING_ORDER_TTL_MS) {
            localStorage.removeItem(key);
            return null;
        }
        return parsed;
    } catch {
        return null;
    }
}

function _clearPendingOrder(orderId = null, userId = "") {
    try {
        const scopedId = userId || _resolveStorageUserId();
        const key = _pendingOrderStorageKey(scopedId);
        if (!orderId) {
            localStorage.removeItem(key);
            return;
        }
        const cur = _loadPendingOrder(scopedId);
        if (cur && String(cur.order_id) === String(orderId)) {
            localStorage.removeItem(key);
        }
    } catch {
        /* ignore storage failures */
    }
}

function _markPaidOrderAcked(orderId, userId = "") {
    try {
        if (!orderId) return;
        const scopedId = userId || _resolveStorageUserId();
        localStorage.setItem(
            _ackedPaidOrderStorageKey(scopedId),
            JSON.stringify({ order_id: String(orderId), acked_at: Date.now() })
        );
    } catch {
        /* ignore storage failures */
    }
}

function _isPaidOrderAcked(orderId, userId = "") {
    try {
        if (!orderId) return false;
        const scopedId = userId || _resolveStorageUserId();
        const key = _ackedPaidOrderStorageKey(scopedId);
        const raw = localStorage.getItem(key);
        if (!raw) return false;
        const parsed = JSON.parse(raw);
        if (!parsed || !parsed.order_id) return false;
        if (parsed.acked_at && (Date.now() - Number(parsed.acked_at)) > _PENDING_ORDER_TTL_MS) {
            localStorage.removeItem(key);
            return false;
        }
        return String(parsed.order_id) === String(orderId);
    } catch {
        return false;
    }
}

function _applyPaidOrderResult({
    st,
    orderId,
    userId = "",
    targetServiceType,
    toPayRub,
    successMsg,
    onReload,
    onTabSwitch,
    alreadyFresh = false,
}) {
    _clearPendingOrder(orderId, userId);
    _markPaidOrderAcked(orderId, userId);
    const autoStatus = String(st.auto_purchase_status || "").toLowerCase();
    if (autoStatus === "insufficient_balance" || autoStatus === "failed") {
        const creditedRub = Number(st.amount_rub || toPayRub || 0);
        const honestMsg = creditedRub > 0
            ? `Зачислено ${creditedRub} ₽. Деньги на счёте — оформите тариф с баланса.`
            : "Деньги зачислены на счёт. Оформите тариф с баланса.";
        const warnWrap = document.createElement("div");
        warnWrap.className = "field";
        warnWrap.style.gap = "12px";
        warnWrap.innerHTML = `
            <div class="notice-box notice-warn">
                <span>${escapeHtml(honestMsg)}</span>
            </div>
            <button id="modalPayGoTariffsBtn" type="button" class="btn btn-primary btn-lg">Перейти к тарифам</button>
        `;
        const closeWarn = openModal("Оплата зачислена", warnWrap);
        warnWrap.querySelector("#modalPayGoTariffsBtn")?.addEventListener("click", () => {
            closeWarn();
            onTabSwitch("tariffs");
            onReload({ tab: "tariffs" });
        });
        if (!alreadyFresh) {
            onReload({ forceFetch: true });
        }
        return;
    }
    const targetSvc = targetServiceType || st.service_type;
    const switchToConnect = Boolean(targetSvc && targetSvc !== "topup");
    if (switchToConnect) {
        onTabSwitch("connect");
    }
    showToast(successMsg || "Оплата подтверждена");
    if (alreadyFresh) {
        if (switchToConnect) {
            onReload({ localOnly: true, tab: "connect" });
        }
    } else {
        onReload({ forceFetch: true });
    }
}

function _openPaymentWaitModal({
    orderId,
    userId = "",
    confirmationUrl = null,
    targetServiceType = null,
    toPayRub = 0,
    successMsg = "Оплата подтверждена",
    onReload,
    onTabSwitch,
}) {
    const wrap = document.createElement("div");
    wrap.className = "field";
    wrap.style.gap = "12px";
    wrap.innerHTML = `
        <div class="hint" id="modalPayHint">
            Страница оплаты открыта. После оплаты статус обновится сам — или нажмите «Проверить оплату».
        </div>
        <button id="modalPayCheckBtn" type="button" class="btn btn-primary btn-lg">Проверить оплату</button>
        ${confirmationUrl ? `<button id="modalPayReopenBtn" type="button" class="btn btn-secondary">Открыть оплату снова</button>` : ""}
    `;

    const hintEl = wrap.querySelector("#modalPayHint");
    const checkBtn = wrap.querySelector("#modalPayCheckBtn");
    const reopenBtn = wrap.querySelector("#modalPayReopenBtn");

    let terminal = false;
    let pollTimedOut = false;
    let inFlight = false;
    let pollCount = 0;
    let timerId = null;

    const stopAutoPoll = () => {
        if (timerId !== null) {
            clearInterval(timerId);
            timerId = null;
        }
        document.removeEventListener("visibilitychange", onVisible);
        window.removeEventListener("focus", onFocus);
    };

    const cleanup = () => {
        if (terminal) return;
        terminal = true;
        stopAutoPoll();
    };

    const close = openModal("Ожидание оплаты", wrap, { onClose: cleanup });

    const checkNow = async (manual = false) => {
        if (terminal) return;
        if (!wrap.isConnected) {
            cleanup();
            return;
        }
        if (inFlight) return;
        inFlight = true;
        checkBtn.disabled = true;
        if (manual) checkBtn.textContent = "Проверяем...";
        try {
            const st = await api.checkOrderStatus(orderId);
            if (!wrap.isConnected || terminal) {
                cleanup();
                return;
            }
            if (st.status === "paid") {
                cleanup();
                close();
                _applyPaidOrderResult({
                    st,
                    orderId,
                    userId,
                    targetServiceType,
                    toPayRub,
                    successMsg,
                    onReload,
                    onTabSwitch,
                });
                return;
            }
            if (st.status === "canceled") {
                cleanup();
                _clearPendingOrder(orderId, userId);
                hintEl.textContent = "Платёж отменён или истёк. Попробуйте оформить заказ заново.";
                if (reopenBtn) reopenBtn.hidden = true;
                checkBtn.hidden = true;
                return;
            }
            if (st.status === "refunded" || st.status === "partially_refunded") {
                cleanup();
                _clearPendingOrder(orderId, userId);
                hintEl.textContent = "Платёж возвращён. Если нужно, оформите заказ заново.";
                if (reopenBtn) reopenBtn.hidden = true;
                checkBtn.hidden = true;
                onReload();
                return;
            }
            if (manual) {
                hintEl.textContent = "Платёж ещё обрабатывается банком. Попробуйте через пару секунд.";
            }
        } catch (err) {
            if (!wrap.isConnected || terminal) {
                cleanup();
                return;
            }
            hintEl.textContent = err.message || "Не удалось проверить оплату";
        } finally {
            inFlight = false;
            if (!terminal) {
                checkBtn.disabled = false;
                checkBtn.textContent = "Проверить оплату";
            }
        }
    };

    const onVisible = () => {
        if (!wrap.isConnected || terminal) {
            cleanup();
            return;
        }
        if (document.visibilityState === "visible") {
            checkNow(false);
        }
    };
    const onFocus = () => {
        if (!wrap.isConnected || terminal) {
            cleanup();
            return;
        }
        checkNow(false);
    };

    timerId = setInterval(() => {
        pollCount += 1;
        if (!wrap.isConnected) {
            cleanup();
            return;
        }
        if (pollCount > 60) {
            pollTimedOut = true;
            stopAutoPoll();
            if (!terminal) {
                hintEl.textContent = "Автопроверка остановлена. Нажмите «Проверить оплату», если вы уже оплатили.";
            }
            return;
        }
        if (!pollTimedOut) {
            checkNow(false);
        }
    }, 5000);

    document.addEventListener("visibilitychange", onVisible);
    window.addEventListener("focus", onFocus);

    checkBtn.addEventListener("click", () => {
        if (terminal) {
            close();
            return;
        }
        checkNow(true);
    });
    if (reopenBtn && confirmationUrl) {
        reopenBtn.addEventListener("click", () => openExternalLink(confirmationUrl));
    }
}

export async function resumePendingPaymentOrder(d, onReload, onTabSwitch) {
    const userId = _resolveStorageUserId(d);
    const stored = _loadPendingOrder(userId);
    const serverOrder = d && d.latest_pending_order && d.latest_pending_order.order_id
        ? d.latest_pending_order
        : null;
    const candidates = [];
    if (stored && serverOrder && String(stored.order_id) === String(serverOrder.order_id)) {
        candidates.push({
            ...stored,
            ...serverOrder,
            confirmation_url: stored.confirmation_url || null,
            success_msg: stored.success_msg || null,
        });
    } else {
        if (serverOrder) candidates.push(serverOrder);
        if (stored && stored.order_id) candidates.push(stored);
    }
    if (!candidates.length) return false;

    let pendingFallback = null;
    for (const candidate of candidates) {
        if (_isPaidOrderAcked(candidate.order_id, userId)) {
            _clearPendingOrder(candidate.order_id, userId);
            continue;
        }
        if (String(candidate.status || "").toLowerCase() === "paid") {
            _applyPaidOrderResult({
                st: candidate,
                orderId: candidate.order_id,
                userId,
                targetServiceType: candidate.target_service_type,
                toPayRub: candidate.to_pay_rub ?? candidate.amount_rub,
                successMsg: candidate.success_msg || "Оплата подтверждена",
                onReload,
                onTabSwitch,
                alreadyFresh: true,
            });
            return true;
        }
        try {
            const st = await api.checkOrderStatus(candidate.order_id);
            if (st.status === "paid") {
                _applyPaidOrderResult({
                    st,
                    orderId: candidate.order_id,
                    userId,
                    targetServiceType: candidate.target_service_type,
                    toPayRub: candidate.to_pay_rub ?? candidate.amount_rub,
                    successMsg: candidate.success_msg || "Оплата подтверждена",
                    onReload,
                    onTabSwitch,
                });
                return true;
            }
            if (st.status === "pending") {
                if (!pendingFallback || (serverOrder && String(candidate.order_id) === String(serverOrder.order_id))) {
                    pendingFallback = candidate;
                }
                continue;
            }
            _clearPendingOrder(candidate.order_id, userId);
        } catch (err) {
            if (err && (err.status === 400 || err.status === 404)) {
                _clearPendingOrder(candidate.order_id, userId);
            }
        }
    }

    if (pendingFallback) {
        _openPaymentWaitModal({
            orderId: pendingFallback.order_id,
            userId,
            confirmationUrl: pendingFallback.confirmation_url || null,
            targetServiceType: pendingFallback.target_service_type,
            toPayRub: pendingFallback.to_pay_rub ?? pendingFallback.amount_rub ?? 0,
            successMsg: pendingFallback.success_msg || "Оплата подтверждена",
            onReload,
            onTabSwitch,
        });
        return true;
    }
    return false;
}

function _handlePaymentResponse(res, successMsg, onReload, onTabSwitch) {
    if (!res) {
        showToast("Не удалось оформить платёж. Попробуйте ещё раз.", "error");
        return;
    }
    if (res.fulfillment_error || res.fulfillment_failed) {
        showToast(res.fulfillment_error || "Не удалось активировать подписку. Средства сохранены на балансе.", "error");
        onReload();
        return;
    }
    if (!res.confirmation_url) {
        const st = String(res.status || "").toLowerCase();
        if (st === "canceled" || st === "pending") {
            showToast("Платёж не был завершён. Попробуйте оформить заново.", "error");
            return;
        }
        if (res.service_type && res.service_type !== "topup") {
            onTabSwitch("connect");
        }
        showToast(successMsg);
        onReload();
        return;
    }

    if (res.order_id) {
        _savePendingOrder({
            order_id: res.order_id,
            target_service_type: res.target_service_type || res.service_type || null,
            to_pay_rub: Number(res.to_pay_rub || 0),
            success_msg: successMsg,
            confirmation_url: res.confirmation_url,
        });
    }
    openExternalLink(res.confirmation_url);
    if (!res.order_id) {
        showToast("Открываем страницу оплаты...");
        return;
    }

    _openPaymentWaitModal({
        orderId: res.order_id,
        confirmationUrl: res.confirmation_url,
        targetServiceType: res.target_service_type || res.service_type || null,
        toPayRub: Number(res.to_pay_rub || 0),
        successMsg,
        onReload,
        onTabSwitch,
    });
}

export function openTopupModal(minTopup, onReload, onTabSwitch, initialAmount = null) {
    const parsedInitial = Number(initialAmount);
    const defaultVal = Number.isInteger(parsedInitial) && parsedInitial >= minTopup && parsedInitial <= 50000
        ? parsedInitial
        : 250;
    const form = document.createElement("form");
    form.className = "field";
    form.style.gap = "12px";
    form.autocomplete = "off";
    form.innerHTML = `
        <div class="field">
            <label for="topupAmountInput">Сумма пополнения (от ${minTopup} до 50000 ₽)</label>
            <input id="topupAmountInput" name="amount" class="input tabular" type="number" inputmode="numeric" autofocus min="${minTopup}" max="50000" step="1" value="${defaultVal}" autocomplete="off" required>
        </div>
        <div class="filter-pills">
            <button type="button" class="pill-btn ${defaultVal === 100 ? "active" : ""}" aria-pressed="${defaultVal === 100 ? "true" : "false"}" data-amt="100">100 ₽</button>
            <button type="button" class="pill-btn ${defaultVal === 250 ? "active" : ""}" aria-pressed="${defaultVal === 250 ? "true" : "false"}" data-amt="250">250 ₽</button>
            <button type="button" class="pill-btn ${defaultVal === 500 ? "active" : ""}" aria-pressed="${defaultVal === 500 ? "true" : "false"}" data-amt="500">500 ₽</button>
            <button type="button" class="pill-btn ${defaultVal === 1000 ? "active" : ""}" aria-pressed="${defaultVal === 1000 ? "true" : "false"}" data-amt="1000">1000 ₽</button>
        </div>
        <button type="submit" class="btn btn-primary btn-lg">Перейти к оплате</button>
    `;
    const close = openModal("Пополнение баланса", form);
    const amountInput = form.querySelector("#topupAmountInput");
    const syncAmtPills = () => {
        const cur = Number((amountInput && amountInput.value) || 0);
        form.querySelectorAll("[data-amt]").forEach((b) => {
            const on = Number(b.dataset.amt) === cur;
            b.classList.toggle("active", on);
            b.setAttribute("aria-pressed", on ? "true" : "false");
        });
    };
    if (amountInput) {
        amountInput.addEventListener("input", syncAmtPills);
    }
    form.querySelectorAll("[data-amt]").forEach((b) => {
        b.addEventListener("click", () => {
            if (amountInput) amountInput.value = b.dataset.amt;
            syncAmtPills();
        });
    });
    let idemKey = newIdempotencyKey();
    form.addEventListener("submit", async (e) => {
        e.preventDefault();
        const raw = String((amountInput && amountInput.value) || "").trim();
        const amount = Number(raw);
        if (!/^\d+$/.test(raw) || !Number.isInteger(amount) || amount < minTopup) {
            showToast(`Минимальная сумма: ${minTopup} ₽`, "error");
            return;
        }
        if (amount > 50000) {
            showToast("Максимальная сумма пополнения: 50000 ₽", "error");
            return;
        }
        const btn = form.querySelector("button[type='submit']");
        btn.disabled = true;
        try {
            const res = await api.topupBalance(amount, idemKey);
            close();
            _handlePaymentResponse(res, "Баланс пополнен", onReload, onTabSwitch);
        } catch (err) {
            idemKey = newIdempotencyKey();
            btn.disabled = false;
            showToast(err.message || "Не удалось создать платёж", "error");
        }
    });
}

export function openStandardPlanModal(d, mode, onReload, helpers) {
    const { getStdGraceInfo, safeFormatDate = _uiSafeFormatDate, serverNowMs, onTabSwitch } = helpers || {};
    const isRenew = mode === "renew";
    const std = d.standard || {};
    const bal = d.balance || { real: 0, bonus: 0, total: 0, debt: 0 };
    const availBal = Math.max(0, Number(bal.total || 0));
    const balDebt = Math.max(0, Number(bal.debt || 0));
    const pricing = d.pricing || {};
    const ref = d.referrals || {};
    const minTopup = Number(pricing.min_topup_rub || 39);
    const topupBlocked = Boolean(d.topup_blocked);
    const topupDisabled = Boolean(d.financial_hold || d.payments_maintenance || topupBlocked);
    const isPermanent = isPermanentIso(std.expires_at);
    const effDiscount = _resolveEffectiveDiscount(d, {
        allowWelcome: mode === "buy" || mode === "renew",
    });
    const durations = pricing.standard_durations || [7, 30, 90];
    const isGraceRenew = mode === "renew" && getStdGraceInfo(d, std).isStdGrace;
    const allowDeviceChoice = mode === "buy" || isGraceRenew;

    let devices = mode === "renew" ? Math.max(2, Number(std.device_limit || 2)) : 2;
    let duration = 30;
    let useBalance = availBal > 0;
    let quote = null;
    let idemKey = newIdempotencyKey();

    const wrap = document.createElement("div");
    wrap.className = "field";
    wrap.style.gap = "12px";

    const close = openModal(mode === "renew" ? "Продление · Стандарт" : "Подключение · Стандарт", wrap);

    const getCheckoutText = (price, cardDue, balUsed) => {
        if (price == null) return "Расчёт цены...";
        const verb = mode === "renew" ? "Продлить" : "Подключить";
        if (cardDue === 0 && price > 0) return `Оплатить с баланса (${price} ₽)`;
        if (balUsed > 0 && cardDue > 0) return `${verb} · доплата ${cardDue} ₽`;
        return `${verb} за ${cardDue} ₽`;
    };

    const updateSummary = () => {
        const summaryEl = wrap.querySelector("#modalStdSummary");
        const submitBtn = wrap.querySelector("#modalStdPayBtn");
        if (!summaryEl || !submitBtn) return;

        const basePrice = calcStdPrice(d, devices, duration);
        const previewDiscount = (effDiscount.pct > 0 && basePrice != null)
            ? Math.floor((basePrice * effDiscount.pct) / 100)
            : 0;
        const originalPrice = quote ? Number(quote.original_price_rub ?? basePrice ?? 0) : basePrice;
        const discount = quote ? Number(quote.discount_rub || 0) : previewDiscount;
        const discountLabelText = (() => {
            if (quote && quote.discount_label) {
                const qPct = Number(quote.discount_pct || 0);
                return qPct > 0 ? `${quote.discount_label} −${qPct}%` : String(quote.discount_label);
            }
            return effDiscount.label || "Скидка";
        })();
        const price = quote
            ? Number(quote.due_rub ?? basePrice ?? 0)
            : (basePrice != null ? Math.max(1, basePrice - previewDiscount) : null);
        const split = price != null
            ? calcBalanceSplit(price, bal, useBalance, minTopup)
            : { balUsed: 0, cardDue: 0, changeLeft: 0 };

        const lines = [
            `<div class="quote-line"><span>Тариф (${devices} устр. · ${duration} дн.)</span><strong>${originalPrice != null ? `${originalPrice} ₽` : "—"}</strong></div>`,
        ];
        if (mode === "renew" && !isPermanent && safeFormatDate) {
            const projIso = (quote && quote.projected_expires_at)
                || (serverNowMs ? _calcProjectedExpiryIso(std.expires_at, duration, serverNowMs()) : null);
            const nextExpStr = projIso ? safeFormatDate(projIso) : "";
            if (nextExpStr) {
                lines.push(`<div class="quote-line"><span>Активно после продления</span><strong>до ${escapeHtml(nextExpStr)}</strong></div>`);
            }
        }
        if (discount > 0) {
            lines.push(`<div class="quote-line"><span>${escapeHtml(discountLabelText)}</span><strong style="color:var(--accent-emerald);">-${discount} ₽</strong></div>`);
        }
        if (price != null) {
            lines.push(..._renderSplitQuoteLines(split, minTopup, availBal));
        }
        const blockedReason = quote && quote.blocked_reason ? quote.blocked_reason : null;
        const blockedByDebt = balDebt > 0;
        const blockedByTopup = !blockedByDebt && topupBlocked && split.cardDue > 0;
        if (blockedByDebt) {
            lines.push(`
                <div class="notice-box notice-warn" style="margin-top:8px; flex-direction:column; align-items:flex-start; gap:8px;">
                    <span>На счёте задолженность ${balDebt} ₽ — оформление тарифов приостановлено до погашения.</span>
                    <button id="stdDebtTopupBtn" type="button" class="btn btn-sm" ${topupDisabled ? "disabled" : ""}>Погасить долг</button>
                </div>
            `);
        } else if (blockedByTopup) {
            lines.push(`
                <div class="notice-box notice-warn" style="margin-top:8px;">
                    <span>Новые пополнения временно ограничены. Доступна оплата только с баланса. Напишите в поддержку.</span>
                </div>
            `);
        } else if (blockedReason) {
            const tooManyDevices = Boolean(quote && quote.blocked_by_devices);
            lines.push(`
                <div class="notice-box notice-warn" style="margin-top:8px; flex-direction:column; align-items:flex-start; gap:8px;">
                    <span>${escapeHtml(blockedReason)}</span>
                    ${tooManyDevices ? `<button id="stdRenewGoDevicesBtn" type="button" class="btn btn-sm">Управлять устройствами</button>` : ""}
                </div>
            `);
        }
        summaryEl.innerHTML = lines.join("");
        const debtBtn = summaryEl.querySelector("#stdDebtTopupBtn");
        if (debtBtn && !topupDisabled) {
            debtBtn.addEventListener("click", () => {
                close();
                openTopupModal(minTopup, onReload, onTabSwitch, Math.max(minTopup, balDebt));
            });
        }
        const goDevBtn = summaryEl.querySelector("#stdRenewGoDevicesBtn");
        if (goDevBtn) {
            goDevBtn.addEventListener("click", () => {
                close();
                onTabSwitch("connect");
                onReload({ tab: "connect" });
            });
        }
        if (blockedByDebt) {
            submitBtn.textContent = "Погасите задолженность";
            submitBtn.disabled = true;
        } else if (blockedByTopup) {
            submitBtn.textContent = "Пополнение недоступно";
            submitBtn.disabled = true;
        } else {
            submitBtn.textContent = getCheckoutText(price, split.cardDue, split.balUsed);
            submitBtn.disabled = Boolean(blockedReason || price == null);
        }
    };

    const _calcSavePct = (devCount, days) => {
        if (days <= 30) return 0;
        const p30 = calcStdPrice(d, devCount, 30);
        const pCur = calcStdPrice(d, devCount, days);
        if (!p30 || !pCur) return 0;
        const fullRef = p30 * (days / 30);
        const pct = Math.round(((fullRef - pCur) / fullRef) * 100);
        return pct >= 5 ? pct : 0;
    };

    const updateControls = () => {
        wrap.querySelectorAll("[data-preset]").forEach((b) => {
            const isActive = devices === Number(b.dataset.preset);
            b.classList.toggle("active", isActive);
            b.setAttribute("aria-pressed", isActive ? "true" : "false");
        });
        const stepVal = wrap.querySelector("#stepDevVal");
        if (stepVal) stepVal.textContent = `${devices} устр.`;
        const minus = wrap.querySelector("#stepMinus");
        const plus = wrap.querySelector("#stepPlus");
        if (minus) minus.disabled = devices <= 2;
        if (plus) plus.disabled = devices >= 10;

        wrap.querySelectorAll("[data-dur]").forEach((b) => {
            const dDays = Number(b.dataset.dur);
            const isActive = duration === dDays;
            b.classList.toggle("active", isActive);
            b.setAttribute("aria-pressed", isActive ? "true" : "false");
            const priceEl = b.querySelector(".price-tile-price");
            const p = calcStdPrice(d, devices, dDays);
            if (priceEl) priceEl.innerHTML = _formatTilePriceHtml(p, effDiscount.pct);
            const saveEl = b.querySelector(".price-tile-save");
            if (saveEl) {
                const savePct = _calcSavePct(devices, dDays);
                saveEl.textContent = savePct ? `−${savePct}%` : "";
                saveEl.hidden = !savePct;
            }
        });
        updateSummary();
    };

    const fetchQuote = async () => {
        if (!wrap.isConnected) return;
        const reqDev = devices;
        const reqDur = duration;
        try {
            const q = await api.quoteStandard(reqDev, reqDur, isGraceRenew ? "renew" : null);
            if (!wrap.isConnected || reqDev !== devices || reqDur !== duration) return;
            quote = q;
            updateSummary();
        } catch {
            if (!wrap.isConnected || reqDev !== devices || reqDur !== duration) return;
            updateSummary();
            const sumEl = wrap.querySelector("#modalStdSummary");
            if (sumEl && !sumEl.querySelector(".std-quote-warn")) {
                const warn = document.createElement("div");
                warn.className = "meta-text std-quote-warn";
                warn.style.cssText = "color:var(--accent-amber); font-size:12px; margin-top:4px;";
                warn.textContent = "Не удалось обновить расчёт с сервера — показана базовая оценка";
                sumEl.appendChild(warn);
            }
        }
    };
    const debouncedQuote = _createDebouncedTask(fetchQuote, 150);

    wrap.innerHTML = `
        ${allowDeviceChoice ? `
            ${isGraceRenew ? `<div class="notice-box notice-warn"><span>Льготный период: при продлении можно сразу выбрать нужное число устройств.</span></div>` : ""}
            <div class="field">
                <span id="stdStepperLabel" style="font-size:12px; color:var(--text-secondary);">Устройства (от 2 до 10)</span>
                <div class="compact-dev-row">
                    <div class="filter-pills" role="group" aria-label="Быстрый выбор">
                        <button type="button" class="pill-btn ${devices === 2 ? "active" : ""}" aria-pressed="${devices === 2 ? "true" : "false"}" data-preset="2">2</button>
                        <button type="button" class="pill-btn ${devices === 5 ? "active" : ""}" aria-pressed="${devices === 5 ? "true" : "false"}" data-preset="5">5</button>
                        <button type="button" class="pill-btn ${devices === 10 ? "active" : ""}" aria-pressed="${devices === 10 ? "true" : "false"}" data-preset="10">10</button>
                    </div>
                    <div class="stepper compact-stepper" role="group" aria-labelledby="stdStepperLabel">
                        <button type="button" class="stepper-btn" id="stepMinus" aria-label="Уменьшить количество устройств" ${devices <= 2 ? "disabled" : ""}>−</button>
                        <span class="stepper-val" id="stepDevVal">${devices} устр.</span>
                        <button type="button" class="stepper-btn" id="stepPlus" aria-label="Увеличить количество устройств" ${devices >= 10 ? "disabled" : ""}>+</button>
                    </div>
                </div>
            </div>
        ` : `
            <div class="notice-box">
                <span>Текущий лимит: <strong style="color:var(--text-primary);">${devices} устр.</strong></span>
                <span>+ дни к сроку</span>
            </div>
            ${std.pending_device_limit ? (() => {
                const stdPendStr = safeFormatDate ? safeFormatDate(std.pending_from || std.expires_at) : "";
                return `
                    <div class="notice-box notice-info notice-compact">
                        <span>Запланировано снижение до ${Number(std.pending_device_limit)} устр.${stdPendStr ? ` с ${escapeHtml(stdPendStr)}` : ""}. При досрочном продлении на ${devices} устр. дата снижения перенесётся на новый конец срока.</span>
                    </div>
                `;
            })() : ""}
        `}
        <div class="field">
            <span id="stdDurationLabel" style="font-size:12px; color:var(--text-secondary);">Выберите срок</span>
            <div class="price-tile-grid" role="group" aria-labelledby="stdDurationLabel">
                ${durations.map((days) => {
                    const p = calcStdPrice(d, devices, days);
                    const savePct = _calcSavePct(devices, days);
                    return `
                        <button type="button" class="price-tile ${duration === days ? "active" : ""}" aria-pressed="${duration === days ? "true" : "false"}" data-dur="${days}">
                            <span class="price-tile-top">${days} дн.${savePct ? ` <span class="price-tile-save">−${savePct}%</span>` : `<span class="price-tile-save" hidden></span>`}</span>
                            <span class="price-tile-price">${_formatTilePriceHtml(p, effDiscount.pct)}</span>
                        </button>
                    `;
                }).join("")}
            </div>
        </div>
        ${availBal > 0 ? `
        <label class="toggle-row" for="modalStdBalChk">
            <span class="toggle-label">Списать с баланса (доступно ${availBal}&nbsp;₽)</span>
            <span class="switch">
                <input id="modalStdBalChk" type="checkbox" ${useBalance ? "checked" : ""}>
                <span class="switch-track"></span>
            </span>
        </label>
        ` : ""}
        <div id="modalStdSummary" class="quote-box"></div>
        <button id="modalStdPayBtn" type="button" class="btn btn-primary btn-lg"></button>
        <div class="modal-pay-note">${isRenew ? "Срок обновится сразу после оплаты" : "Доступ активируется сразу после оплаты"}</div>
    `;

    wrap.querySelectorAll("[data-preset]").forEach((b) => {
        b.addEventListener("click", () => {
            devices = Number(b.dataset.preset);
            quote = null;
            idemKey = newIdempotencyKey();
            updateControls();
            debouncedQuote.schedule();
        });
    });

    const minus = wrap.querySelector("#stepMinus");
    const plus = wrap.querySelector("#stepPlus");
    if (minus) {
        minus.addEventListener("click", () => {
            if (devices > 2) {
                devices -= 1;
                quote = null;
                idemKey = newIdempotencyKey();
                updateControls();
                debouncedQuote.schedule();
            }
        });
    }
    if (plus) {
        plus.addEventListener("click", () => {
            if (devices < 10) {
                devices += 1;
                quote = null;
                idemKey = newIdempotencyKey();
                updateControls();
                debouncedQuote.schedule();
            }
        });
    }

    wrap.querySelectorAll("[data-dur]").forEach((b) => {
        b.addEventListener("click", () => {
            duration = Number(b.dataset.dur);
            quote = null;
            idemKey = newIdempotencyKey();
            updateControls();
            debouncedQuote.schedule();
        });
    });

    const balChk = wrap.querySelector("#modalStdBalChk");
    if (balChk) {
        balChk.addEventListener("change", () => {
            useBalance = balChk.checked;
            idemKey = newIdempotencyKey();
            updateSummary();
        });
    }

    const payBtn = wrap.querySelector("#modalStdPayBtn");
    payBtn.addEventListener("click", async () => {
        debouncedQuote.cancel();
        payBtn.disabled = true;
        try {
            const res = await api.checkoutStandard(devices, duration, useBalance, idemKey, isGraceRenew ? "renew" : null);
            close();
            _handlePaymentResponse(res, "Подписка «Стандарт» оформлена", onReload, onTabSwitch);
        } catch (err) {
            idemKey = newIdempotencyKey();
            payBtn.disabled = false;
            showToast(err.message || "Ошибка оплаты", "error");
        }
    });

    updateSummary();
    fetchQuote();
}

/** Создаёт отложенный вызов с отменой предыдущего таймера при быстрых кликах. */
function _createDebouncedTask(fn, delayMs = 150) {
    let timer = null;
    return {
        schedule() {
            if (timer) clearTimeout(timer);
            timer = setTimeout(() => {
                timer = null;
                fn();
            }, delayMs);
        },
        cancel() {
            if (timer) {
                clearTimeout(timer);
                timer = null;
            }
        },
    };
}

export function openStandardDevicesModal(d, onReload, helpers) {
    const { safeFormatDate = _uiSafeFormatDate, onTabSwitch } = helpers || {};
    const std = d.standard || {};
    const bal = d.balance || { real: 0, bonus: 0, total: 0, debt: 0 };
    const availBal = Math.max(0, Number(bal.total || 0));
    const balDebt = Math.max(0, Number(bal.debt || 0));
    const minTopup = Number((d.pricing && d.pricing.min_topup_rub) || 39);
    const currentLimit = Math.max(2, Number(std.device_limit || 2));
    const pendingLimit = std.pending_device_limit ? Number(std.pending_device_limit) : null;
    const payDisabled = Boolean(d.financial_hold || d.payments_maintenance);
    const topupBlocked = Boolean(d.topup_blocked);
    const topupDisabled = Boolean(payDisabled || topupBlocked);
    const payBlockMsg = d.financial_hold
        ? "Профиль на проверке, платные изменения временно недоступны."
        : "Приём платежей временно приостановлен (техработы).";
    const isPermanent = isPermanentIso(std.expires_at);
    let targetLimit = payDisabled && currentLimit > 2
        ? currentLimit - 1
        : (currentLimit < 10 ? currentLimit + 1 : currentLimit - 1);
    let useBalance = availBal > 0;
    let quote = null;
    let quoteError = null;
    let idemKey = newIdempotencyKey();

    const wrap = document.createElement("div");
    wrap.className = "field";
    wrap.style.gap = "12px";

    const close = openModal("Устройства · Стандарт", wrap);
    const expStr = safeFormatDate(std.expires_at);
    const pendStr = safeFormatDate(std.pending_from || std.expires_at);

    wrap.innerHTML = `
        <div class="notice-box">
            <span>Сейчас активно: <strong style="color:var(--text-primary);">${currentLimit} устр.</strong></span>
            <span>${isPermanent ? "Бессрочно" : (expStr ? `до ${expStr}` : "")}</span>
        </div>
        ${pendingLimit ? `
            <div class="notice-box notice-warn">
                <span>Снижение до ${pendingLimit} устр.${pendStr ? ` с ${pendStr}` : ""}</span>
                <button id="modalStdCancelDgBtn" type="button" class="btn btn-sm btn-danger">Отменить</button>
            </div>
        ` : ""}
        <div class="field">
            <span id="devStepperLabel" style="font-size:12px; color:var(--text-secondary);">Новый лимит устройств (от 2 до 10)</span>
            <div class="stepper" role="group" aria-labelledby="devStepperLabel">
                <button type="button" class="stepper-btn" id="devMinus" aria-label="Уменьшить лимит устройств">−</button>
                <span class="stepper-val" id="devTargetVal">${targetLimit} устр.</span>
                <button type="button" class="stepper-btn" id="devPlus" aria-label="Увеличить лимит устройств">+</button>
            </div>
        </div>
        <label class="toggle-row" id="devBalWrap" for="devBalChk" hidden>
            <span class="toggle-label">Списать с баланса (доступно ${availBal}&nbsp;₽)</span>
            <span class="switch">
                <input id="devBalChk" type="checkbox" ${useBalance ? "checked" : ""}>
                <span class="switch-track"></span>
            </span>
        </label>
        <div id="devInfoBox"></div>
        <button id="devApplyBtn" type="button" class="btn btn-primary btn-lg" disabled>Выберите другой лимит</button>
    `;

    const devMinus = wrap.querySelector("#devMinus");
    const devPlus = wrap.querySelector("#devPlus");
    const devTargetVal = wrap.querySelector("#devTargetVal");
    const devBalWrap = wrap.querySelector("#devBalWrap");
    const devBalChk = wrap.querySelector("#devBalChk");
    const devInfoBox = wrap.querySelector("#devInfoBox");
    const devApplyBtn = wrap.querySelector("#devApplyBtn");

    const updateView = () => {
        const isSame = targetLimit === currentLimit;
        const isUpgrade = targetLimit > currentLimit;
        const isDowngrade = targetLimit < currentLimit;
        const isAlreadyPending = Boolean(isDowngrade && pendingLimit && targetLimit === pendingLimit);
        const price = quote ? Number(quote.due_rub || 0) : 0;
        const split = calcBalanceSplit(price, bal, useBalance, minTopup);
        const blockedReason = isUpgrade && quote && quote.blocked_reason ? quote.blocked_reason : null;
        const quoteNotUpgrade = Boolean(isUpgrade && quote && quote.operation && quote.operation !== "upgrade");
        const blockedByDebt = isUpgrade && balDebt > 0;
        const blockedByTopup = isUpgrade && !blockedByDebt && !payDisabled && Boolean(quote) && !quoteNotUpgrade && !blockedReason && topupBlocked && split.cardDue > 0;

        devTargetVal.textContent = `${targetLimit} устр.`;
        devMinus.disabled = targetLimit <= 2;
        devPlus.disabled = targetLimit >= 10;
        devBalWrap.hidden = !isUpgrade || payDisabled || blockedByDebt || availBal <= 0;

        let infoHtml = `<div class="muted">Сейчас у вас ${currentLimit} устр. Выберите другое число выше.</div>`;
        if (isUpgrade && payDisabled) {
            infoHtml = `<div class="notice-box notice-warn">${escapeHtml(payBlockMsg)}</div>`;
        } else if (blockedByDebt) {
            infoHtml = `
                <div class="notice-box notice-warn" style="flex-direction:column; align-items:flex-start; gap:8px;">
                    <span>На счёте задолженность ${balDebt} ₽ — оформление тарифов приостановлено до погашения.</span>
                    <button id="devDebtTopupBtn" type="button" class="btn btn-sm" ${topupDisabled ? "disabled" : ""}>Погасить долг</button>
                </div>
            `;
        } else if (isUpgrade && quoteError) {
            infoHtml = `
                <div class="notice-box notice-warn" style="flex-direction:column; align-items:flex-start; gap:8px;">
                    <span>${escapeHtml(quoteError)}</span>
                    <button id="devRetryQuoteBtn" type="button" class="btn btn-sm">Повторить</button>
                </div>
            `;
        } else if (isUpgrade && !quote) {
            infoHtml = `<div class="muted">Расчёт условий...</div>`;
        } else if (isUpgrade && quoteNotUpgrade) {
            infoHtml = `<div class="notice-box notice-warn"><span>Подписка завершилась. Продлите её на вкладке «Тарифы».</span></div>`;
        } else if (isUpgrade && quote) {
            infoHtml = blockedReason
                ? `<div class="notice-box notice-warn">${escapeHtml(blockedReason)}</div>`
                : `
                <div class="quote-box">
                    <div class="quote-line"><span>Доплата до конца текущего срока (${quote.days_left || 1} дн.)</span><strong>${price} ₽</strong></div>
                    ${_renderSplitQuoteLines(split, minTopup, availBal).join("")}
                </div>
                ${blockedByTopup ? `<div class="notice-box notice-warn" style="margin-top:8px;"><span>Новые пополнения временно ограничены. Доступна оплата только с баланса. Напишите в поддержку.</span></div>` : ""}
            `;
        } else if (isDowngrade && isPermanent) {
            infoHtml = `<div class="notice-box notice-warn">Для бессрочной подписки снижение лимита доступно через поддержку.</div>`;
        } else if (isDowngrade) {
            const nextPrice30 = calcStdPrice(d, targetLimit, 30, std.expires_at);
            infoHtml = `
                <div class="quote-box">
                    <div class="quote-line"><span>Текущий лимит</span><strong>${currentLimit} устр.${expStr ? ` до ${escapeHtml(expStr)}` : ""}</strong></div>
                    <div class="quote-line"><span>Со следующего периода</span><strong>${targetLimit} устр.${nextPrice30 != null ? ` (${nextPrice30} ₽ / 30 дн.)` : ""}</strong></div>
                </div>
                <div class="muted" style="font-size:12px; margin-top:8px;">До конца оплаченного срока останутся все ${currentLimit} устр. Новый лимит включится со следующего периода.</div>
            `;
        }

        devInfoBox.innerHTML = infoHtml;

        const debtBtn = devInfoBox.querySelector("#devDebtTopupBtn");
        if (debtBtn && !topupDisabled) {
            debtBtn.addEventListener("click", () => {
                close();
                openTopupModal(minTopup, onReload, onTabSwitch, Math.max(minTopup, balDebt));
            });
        }

        let btnLabel = "Выберите другой лимит";
        if (!isSame) {
            if (isUpgrade) {
                if (payDisabled) {
                    btnLabel = "Увеличение временно недоступно";
                } else if (blockedByDebt) {
                    btnLabel = "Погасите задолженность";
                } else if (quoteError || blockedReason || quoteNotUpgrade) {
                    btnLabel = "Недоступно";
                } else if (!quote) {
                    btnLabel = "Расчёт...";
                } else if (blockedByTopup) {
                    btnLabel = "Пополнение недоступно";
                } else {
                    btnLabel = split.cardDue === 0
                        ? `Увеличить за ${price} ₽ с баланса`
                        : `Доплатить ${split.cardDue} ₽`;
                }
            } else {
                btnLabel = isAlreadyPending
                    ? `Снижение до ${targetLimit} устр. уже запланировано`
                    : `Снизить до ${targetLimit} устр. со след. периода`;
            }
        }
        devApplyBtn.textContent = btnLabel;
        devApplyBtn.disabled = Boolean(
            isSame
            || isAlreadyPending
            || (isDowngrade && isPermanent)
            || (isUpgrade && (payDisabled || blockedByDebt || blockedByTopup || !quote || blockedReason || quoteError || quoteNotUpgrade))
        );

        const retryBtn = devInfoBox.querySelector("#devRetryQuoteBtn");
        if (retryBtn) {
            retryBtn.addEventListener("click", () => fetchQuote());
        }
    };

    const fetchQuote = async () => {
        if (!wrap.isConnected) return;
        if (targetLimit <= currentLimit || payDisabled) {
            quote = null;
            quoteError = null;
            updateView();
            return;
        }
        quote = null;
        quoteError = null;
        updateView();
        const reqTarget = targetLimit;
        try {
            const q = await api.quoteStandard(reqTarget, 30);
            if (!wrap.isConnected || reqTarget !== targetLimit) return;
            quote = q;
            quoteError = null;
            updateView();
        } catch (err) {
            if (!wrap.isConnected || reqTarget !== targetLimit) return;
            quote = null;
            quoteError = (err && err.message) || "Не удалось рассчитать изменение";
            showToast(quoteError, "error");
            updateView();
        }
    };
    const debouncedQuote = _createDebouncedTask(fetchQuote, 150);

    devMinus.addEventListener("click", () => {
        if (targetLimit > 2) {
            targetLimit -= 1;
            idemKey = newIdempotencyKey();
            quote = null;
            quoteError = null;
            updateView();
            if (targetLimit <= currentLimit) debouncedQuote.cancel();
            else debouncedQuote.schedule();
        }
    });
    devPlus.addEventListener("click", () => {
        if (targetLimit < 10) {
            targetLimit += 1;
            idemKey = newIdempotencyKey();
            quote = null;
            quoteError = null;
            updateView();
            if (targetLimit <= currentLimit) debouncedQuote.cancel();
            else debouncedQuote.schedule();
        }
    });
    if (devBalChk) {
        devBalChk.addEventListener("change", () => {
            useBalance = devBalChk.checked;
            idemKey = newIdempotencyKey();
            updateView();
        });
    }

    const cancelDgBtn = wrap.querySelector("#modalStdCancelDgBtn");
    if (cancelDgBtn) {
        cancelDgBtn.addEventListener("click", async () => {
            cancelDgBtn.disabled = true;
            try {
                await api.cancelStandardDowngrade();
                close();
                showToast("Отложенное снижение отменено");
                onReload();
            } catch (err) {
                showToast(err.message || "Ошибка отмены", "error");
            } finally {
                cancelDgBtn.disabled = false;
            }
        });
    }

    devApplyBtn.addEventListener("click", async () => {
        const isUpgrade = targetLimit > currentLimit;
        if (isUpgrade) {
            devApplyBtn.disabled = true;
            try {
                const res = await api.checkoutStandard(targetLimit, 30, useBalance, idemKey);
                close();
                _handlePaymentResponse(res, `Лимит увеличен до ${targetLimit} устр.`, onReload, onTabSwitch);
            } catch (err) {
                idemKey = newIdempotencyKey();
                devApplyBtn.disabled = false;
                showToast(err.message || "Не удалось изменить лимит", "error");
            }
            return;
        }
        showConfirmModal({
            title: "Снизить лимит устройств?",
            message: `Со следующего периода${expStr ? ` (${expStr})` : ""} лимит уменьшится до ${targetLimit} устр. До конца текущего срока сохранится ${currentLimit} устр.`,
            confirmText: `Снизить до ${targetLimit} устр.`,
            cancelText: "Отмена",
            onConfirm: async () => {
                devApplyBtn.disabled = true;
                try {
                    await api.downgradeStandard(targetLimit);
                    showToast("Снижение запланировано на следующий период");
                    queueMicrotask(() => {
                        close();
                        onReload();
                    });
                } catch (err) {
                    devApplyBtn.disabled = false;
                    throw new Error((err && err.message) || "Не удалось запланировать снижение");
                }
            },
        });
    });

    updateView();
    if (targetLimit > currentLimit && !payDisabled) fetchQuote();
}

export function openWiPurchaseModal(d, mode, onReload, helpers) {
    const { serverNowMs, safeFormatDate = _uiSafeFormatDate, onTabSwitch } = helpers || {};
    const isRenew = mode === "renew";
    const wi = d.wi || {};
    const bal = d.balance || { real: 0, bonus: 0, total: 0, debt: 0 };
    const availBal = Math.max(0, Number(bal.total || 0));
    const balDebt = Math.max(0, Number(bal.debt || 0));
    const pricing = d.pricing || {};
    const ref = d.referrals || {};
    const minTopup = Number(pricing.min_topup_rub || 39);
    const topupBlocked = Boolean(d.topup_blocked);
    const topupDisabled = Boolean(d.financial_hold || d.payments_maintenance || topupBlocked);
    const base = Number(pricing.wi_base_price_rub || 250);
    const wiBaseGb = Number(pricing.wi_base_traffic_gb || 50);
    const extra = Number(pricing.wi_extra_device_price_rub || 200);
    const curLimit = Math.max(1, Number(wi.device_limit || 1));
    const isActivePeriod = Boolean(
        isRenew && wi.expires_at && new Date(wi.expires_at).getTime() > serverNowMs()
    );
    const defaultDevices = isRenew
        ? (isActivePeriod ? curLimit : Math.max(1, Number(wi.pending_device_limit || curLimit)))
        : 1;
    let devices = defaultDevices;
    let useBalance = availBal > 0;
    let idemKey = newIdempotencyKey();

    const wiStatus = String(wi.status || "").toUpperCase();
    const isExpiredRebuy = !isRenew && wiStatus === "EXPIRED";
    const effDiscount = _resolveEffectiveDiscount(d, { allowWelcome: !isActivePeriod });

    const wrap = document.createElement("div");
    wrap.className = "field";
    wrap.style.gap = "12px";
    const modalTitle = isRenew
        ? "Продление · Белый интернет"
        : isExpiredRebuy
            ? "Возобновление · Белый интернет"
            : "Подключение · Белый интернет";
    const close = openModal(modalTitle, wrap);

    const wiExpStr = safeFormatDate(wi.expires_at);
    const wiPendStr = safeFormatDate(wi.pending_from || wi.expires_at);

    wrap.innerHTML = `
        ${isRenew ? `
            <div class="notice-box">
                <span>Сейчас активно: <strong style="color:var(--text-primary);">${curLimit} устр.</strong></span>
                <span>${wiExpStr ? `до ${wiExpStr}` : ""}</span>
            </div>
            ${wi.pending_device_limit ? `
                <div class="notice-box notice-info notice-compact">
                    <span id="modalWiPendingNoticeText">${isActivePeriod
                        ? `Запланировано снижение до ${wi.pending_device_limit} устр.${wiPendStr ? ` с ${wiPendStr}` : ""}. При досрочном продлении на ${curLimit} устр. дата снижения перенесётся на новый конец срока.`
                        : `Запланировано снижение до ${wi.pending_device_limit} устр. Можно продлить на ${wi.pending_device_limit} устр. или выбрать другое число слотов ниже.`
                    }</span>
                </div>
            ` : ""}
        ` : `
            <div class="muted" style="font-size:12px;">
                ${isExpiredRebuy
                    ? "Срок предыдущего периода завершился. Выберите количество слотов на новый период (+30 дн.) для возобновления доступа."
                    : "Отдельная подписка на 30 дней для мобильной сети. Работает сама по себе или вместе со «Стандартом»."}
            </div>
            ${d.devices && d.devices.length > 1 ? (() => {
                const sortedDevs = [...d.devices].sort((a, b) => (a.id || 0) - (b.id || 0));
                const firstDevName = sortedDevs[0]?.device_name || sortedDevs[0]?.platform || "Устройство";
                return `
                <div id="modalWiPrimaryDevNotice" class="notice-box notice-info notice-compact" style="margin-top:4px;" ${d.devices.length > devices ? "" : "hidden"}>
                    <span>Слот будет привязан к основному устройству (${escapeHtml(firstDevName)}). Выбрать другое можно в любой момент на вкладке подключения.</span>
                </div>
                `;
            })() : ""}
        `}
        <div class="field">
            <span id="wiPurchaseDevicesLabel" style="font-size:12px; color:var(--text-secondary);">${isRenew ? "Количество слотов на новый период (+30 дн.)" : `Количество устройств (по ${wiBaseGb} ГБ на слот)`}</span>
            <div class="price-tile-grid" role="group" aria-labelledby="wiPurchaseDevicesLabel">
                ${[1, 2, 3].map((n) => {
                    const p = base + (n - 1) * extra;
                    const isDisabled = isActivePeriod && n < curLimit;
                    return `
                        <button type="button" class="price-tile ${devices === n ? "active" : ""}" aria-pressed="${devices === n ? "true" : "false"}" data-wi-cnt="${n}" ${isDisabled ? "disabled" : ""}>
                            <span class="price-tile-top">${n} устр. · ${n * wiBaseGb} ГБ</span>
                            <span class="price-tile-price">${_formatTilePriceHtml(p, effDiscount.pct)}</span>
                        </button>
                    `;
                }).join("")}
            </div>
            ${isActivePeriod && curLimit > 1 ? `
                <div class="muted" style="font-size:12px;">Снизить число слотов со следующего периода можно в «Слоты и трафик».</div>
            ` : ""}
        </div>
        ${availBal > 0 ? `
        <label class="toggle-row" for="modalWiBalChk">
            <span class="toggle-label">Списать с баланса (доступно ${availBal}&nbsp;₽)</span>
            <span class="switch switch-wi">
                <input id="modalWiBalChk" type="checkbox" ${useBalance ? "checked" : ""}>
                <span class="switch-track"></span>
            </span>
        </label>
        ` : ""}
        <div id="modalWiQuote" class="quote-box"></div>
        <button id="modalWiPayBtn" type="button" class="btn btn-primary btn-lg"></button>
        <div class="modal-pay-note">${isRenew ? "Срок обновится сразу после оплаты" : "Настройка занимает 1–2 минуты после оплаты"}</div>
    `;

    const quoteEl = wrap.querySelector("#modalWiQuote");
    const payBtn = wrap.querySelector("#modalWiPayBtn");
    const primaryDevNotice = wrap.querySelector("#modalWiPrimaryDevNotice");
    const pendingNoticeText = wrap.querySelector("#modalWiPendingNoticeText");

    const updateView = () => {
        if (primaryDevNotice) {
            primaryDevNotice.hidden = !(d.devices && d.devices.length > devices);
        }
        if (pendingNoticeText && isRenew && wi.pending_device_limit && isActivePeriod) {
            pendingNoticeText.textContent = devices > curLimit
                ? `Запланировано снижение до ${wi.pending_device_limit} устр.${wiPendStr ? ` с ${wiPendStr}` : ""}. Выбор ${devices} устр. отменит запланированное снижение.`
                : `Запланировано снижение до ${wi.pending_device_limit} устр.${wiPendStr ? ` с ${wiPendStr}` : ""}. При досрочном продлении на ${curLimit} устр. дата снижения перенесётся на новый конец срока.`;
        }
        const originalPrice = base + Math.max(0, devices - 1) * extra;
        const discount = effDiscount.pct > 0
            ? Math.floor((originalPrice * effDiscount.pct) / 100)
            : 0;
        const total = Math.max(1, originalPrice - discount);
        const split = calcBalanceSplit(total, bal, useBalance, minTopup);
        const blockedByDebt = balDebt > 0;
        const blockedByTopup = !blockedByDebt && topupBlocked && split.cardDue > 0;
        const verb = isRenew ? "Продлить" : "Подключить";
        const ctaText = split.cardDue === 0
            ? `Оплатить с баланса (${total} ₽)`
            : (split.balUsed > 0 ? `${verb} · доплата ${split.cardDue} ₽` : `${verb} за ${split.cardDue} ₽`);

        wrap.querySelectorAll("[data-wi-cnt]").forEach((b) => {
            const isSel = Number(b.dataset.wiCnt) === devices;
            b.classList.toggle("active", isSel);
            b.setAttribute("aria-pressed", isSel ? "true" : "false");
        });
        const nextWiExpStr = isRenew && safeFormatDate && serverNowMs
            ? safeFormatDate(_calcProjectedExpiryIso(wi.expires_at, 30, serverNowMs()))
            : "";
        const quoteLines = [
            `<div class="quote-line"><span>${isRenew ? "Продление" : "Подписка"} (${devices} устр. · +30 дн.)</span><strong>${originalPrice} ₽</strong></div>`,
        ];
        if (isRenew) {
            if (nextWiExpStr) {
                quoteLines.push(`<div class="quote-line"><span>Активно после продления</span><strong>до ${escapeHtml(nextWiExpStr)}</strong></div>`);
            }
            quoteLines.push(`<div class="quote-line"><span>Трафик</span><strong>+${devices * wiBaseGb} ГБ к текущему остатку</strong></div>`);
        }
        if (discount > 0) {
            quoteLines.push(`<div class="quote-line"><span>${escapeHtml(effDiscount.label || "Скидка")}</span><strong style="color:var(--accent-emerald);">-${discount} ₽</strong></div>`);
        }
        quoteLines.push(..._renderSplitQuoteLines(split, minTopup, availBal));
        if (blockedByDebt) {
            quoteLines.push(`
                <div class="notice-box notice-warn" style="margin-top:8px; flex-direction:column; align-items:flex-start; gap:8px;">
                    <span>На счёте задолженность ${balDebt} ₽ — оформление тарифов приостановлено до погашения.</span>
                    <button id="wiDebtTopupBtn" type="button" class="btn btn-sm" ${topupDisabled ? "disabled" : ""}>Погасить долг</button>
                </div>
            `);
        } else if (blockedByTopup) {
            quoteLines.push(`
                <div class="notice-box notice-warn" style="margin-top:8px;">
                    <span>Новые пополнения временно ограничены. Доступна оплата только с баланса. Напишите в поддержку.</span>
                </div>
            `);
        }
        quoteEl.innerHTML = quoteLines.join("");
        const debtBtn = quoteEl.querySelector("#wiDebtTopupBtn");
        if (debtBtn && !topupDisabled) {
            debtBtn.addEventListener("click", () => {
                close();
                openTopupModal(minTopup, onReload, onTabSwitch, Math.max(minTopup, balDebt));
            });
        }
        if (blockedByDebt) {
            payBtn.textContent = "Погасите задолженность";
            payBtn.disabled = true;
        } else if (blockedByTopup) {
            payBtn.textContent = "Пополнение недоступно";
            payBtn.disabled = true;
        } else {
            payBtn.textContent = ctaText;
            payBtn.disabled = false;
        }
    };

    wrap.querySelectorAll("[data-wi-cnt]").forEach((b) => {
        b.addEventListener("click", () => {
            devices = Number(b.dataset.wiCnt);
            idemKey = newIdempotencyKey();
            updateView();
        });
    });

    const balChk = wrap.querySelector("#modalWiBalChk");
    if (balChk) {
        balChk.addEventListener("change", () => {
            useBalance = balChk.checked;
            idemKey = newIdempotencyKey();
            updateView();
        });
    }

    payBtn.addEventListener("click", async () => {
        payBtn.disabled = true;
        try {
            const res = await api.checkoutWi({
                action: isRenew ? "renew" : "buy",
                device_limit: devices,
                use_balance: useBalance,
                idempotency_key: idemKey,
            });
            close();
            _handlePaymentResponse(
                res,
                isRenew ? "Подписка продлена на 30 дней" : "Подписка «Белый интернет» подключена",
                onReload,
                onTabSwitch
            );
        } catch (err) {
            idemKey = newIdempotencyKey();
            payBtn.disabled = false;
            showToast(err.message || (isRenew ? "Ошибка продления" : "Ошибка подключения"), "error");
        }
    });

    updateView();
}

export function openWiManageModal(d, onReload, helpers, initialPackGb = null) {
    const { safeFormatDate = _uiSafeFormatDate, onTabSwitch } = helpers || {};
    const wi = d.wi || {};
    const bal = d.balance || { real: 0, bonus: 0, total: 0, debt: 0 };
    const availBal = Math.max(0, Number(bal.total || 0));
    const balDebt = Math.max(0, Number(bal.debt || 0));
    const pricing = d.pricing || {};
    const minTopup = Number(pricing.min_topup_rub || 39);
    const wiCurLimit = Number(wi.device_limit || 1);
    const wiMaxDevices = pricing.wi_max_devices || 3;
    const wiBaseGb = Number(pricing.wi_base_traffic_gb || 50);
    const wiPacks = pricing.wi_topup_packs || [];
    const wiLimitBytes = Math.max(0, Number(wi.traffic_limit_bytes || 0));
    const wiRemBytes = wi.available_traffic_bytes != null
        ? Math.max(0, Number(wi.available_traffic_bytes))
        : Math.max(0, wiLimitBytes - Number(wi.traffic_used_bytes || 0));
    const wiUsedGb = formatBytesGb(Math.max(0, wiLimitBytes - wiRemBytes));
    const wiTotalGb = formatBytesGb(wiLimitBytes);
    const canAddSlot = Boolean(wiCurLimit < wiMaxDevices && wi.add_slot_price_rub != null);
    const addSlotPrice = Number(wi.add_slot_price_rub || 0);
    const addSlotGb = Number(wi.add_slot_gb || wiBaseGb);
    const payDisabled = Boolean(d.financial_hold || d.payments_maintenance);
    const topupBlocked = Boolean(d.topup_blocked);
    const topupDisabled = Boolean(payDisabled || topupBlocked);
    const payBlockMsg = d.financial_hold
        ? "Профиль на проверке, платные опции временно недоступны."
        : "Приём платежей временно приостановлен (техработы).";

    const preselectedPack = initialPackGb != null
        ? wiPacks.find((p) => Number(p.gb) === Number(initialPackGb))
        : null;
    let selectedItem = preselectedPack
        ? { kind: "pack", gb: Number(preselectedPack.gb), price: Number(preselectedPack.price_rub) }
        : (wiPacks.length
            ? { kind: "pack", gb: Number(wiPacks[0].gb), price: Number(wiPacks[0].price_rub) }
            : (canAddSlot ? { kind: "slot" } : null));
    let useBalance = availBal > 0;
    let idemKey = newIdempotencyKey();

    const wrap = document.createElement("div");
    wrap.className = "field";
    wrap.style.gap = "12px";

    const close = openModal("Слоты и трафик · Белый интернет", wrap);
    const wiPendStr = safeFormatDate(wi.pending_from);
    const wiExpStr = safeFormatDate(wi.expires_at);

    wrap.innerHTML = `
        <div class="quote-box">
            <div class="quote-line"><span>Трафик</span><strong>${wiUsedGb} / ${wiTotalGb} ГБ</strong></div>
            <div class="quote-line"><span>Слотов устройств</span><strong>${wiCurLimit}</strong></div>
            <div class="quote-line"><span>Баланс аккаунта</span><strong>${availBal} ₽</strong></div>
        </div>
        ${canAddSlot ? `
            <div class="field">
                <span id="wiManageSlotLabel" style="font-size:12px; color:var(--text-secondary);">Дополнительный слот (до ${wiMaxDevices} слотов в тарифе)</span>
                <button id="modalWiSelectSlotBtn" type="button" class="price-tile ${selectedItem && selectedItem.kind === "slot" ? "active" : ""}" aria-pressed="${selectedItem && selectedItem.kind === "slot" ? "true" : "false"}" aria-labelledby="wiManageSlotLabel" style="width:100%; flex-direction:row; justify-content:space-between; padding:12px 16px;">
                    <span class="price-tile-top">+1 слот устройства (+${addSlotGb} ГБ)</span>
                    <span class="price-tile-price">${addSlotPrice} ₽</span>
                </button>
            </div>
        ` : (wiCurLimit >= wiMaxDevices ? `
            <div class="notice-box notice-info" style="font-size:12px; margin-top:4px;">
                <span>Подключено максимум слотов (${wiMaxDevices} из ${wiMaxDevices}).</span>
            </div>
        ` : "")}
        ${wiPacks.length ? `
            <div class="field">
                <span id="wiManagePacksLabel" style="font-size:12px; color:var(--text-secondary);">Дополнительный трафик</span>
                <div class="price-tile-grid" role="group" aria-labelledby="wiManagePacksLabel">
                    ${wiPacks.map((p) => {
                        const isSel = selectedItem && selectedItem.kind === "pack" && Number(selectedItem.gb) === Number(p.gb);
                        return `
                            <button type="button" class="price-tile ${isSel ? "active" : ""}" aria-pressed="${isSel ? "true" : "false"}" data-modal-wi-pack="${p.gb}" data-modal-wi-price="${p.price_rub}">
                                <span class="price-tile-top">+${p.gb} ГБ</span>
                                <span class="price-tile-price">${p.price_rub} ₽</span>
                            </button>
                        `;
                    }).join("")}
                </div>
            </div>
        ` : ""}
        ${selectedItem ? `
            ${payDisabled ? `<div class="notice-box notice-warn" style="font-size:12px;">${escapeHtml(payBlockMsg)}</div>` : ""}
            ${!payDisabled && availBal > 0 ? `
            <label class="toggle-row" for="modalWiManageBalChk">
                <span class="toggle-label">Списать с баланса (доступно ${availBal}&nbsp;₽)</span>
                <span class="switch switch-wi">
                    <input id="modalWiManageBalChk" type="checkbox" ${useBalance ? "checked" : ""}>
                    <span class="switch-track"></span>
                </span>
            </label>
            ` : ""}
            <div id="modalWiManageQuote" class="quote-box"></div>
            <button id="modalWiManagePayBtn" type="button" class="btn btn-primary btn-lg" ${payDisabled ? "disabled" : ""}></button>
        ` : ""}
        ${wi.pending_device_limit ? `
            <div class="notice-box notice-warn">
                <span>Снижение до ${wi.pending_device_limit} устр.${wiPendStr ? ` с ${wiPendStr}` : ""}</span>
                <button id="modalWiCancelDgBtn" type="button" class="btn btn-sm btn-danger">Отменить</button>
            </div>
        ` : (wiCurLimit > 1 ? `
            <details class="guide-details">
                <summary class="guide-summary">
                    <span>Снизить число слотов со следующего периода</span>
                    <span class="disclosure-pill"><span>Изменить</span>${_CHEVRON_DOWN_SVG}</span>
                </summary>
                <div class="guide-body">
                    <div class="actions-row">
                        ${Array.from({ length: wiCurLimit - 1 }, (_, i) => i + 1).map((target) => `
                            <button type="button" class="btn btn-sm" data-modal-wi-dg="${target}">
                                Снизить до ${target} устр.
                            </button>
                        `).join("")}
                    </div>
                </div>
            </details>
        ` : "")}
    `;

    const selectSlotBtn = wrap.querySelector("#modalWiSelectSlotBtn");
    const quoteEl = wrap.querySelector("#modalWiManageQuote");
    const payBtn = wrap.querySelector("#modalWiManagePayBtn");

    const updateView = () => {
        if (selectSlotBtn) {
            const isSlot = Boolean(selectedItem && selectedItem.kind === "slot");
            selectSlotBtn.classList.toggle("active", isSlot);
            selectSlotBtn.setAttribute("aria-pressed", isSlot ? "true" : "false");
        }
        wrap.querySelectorAll("[data-modal-wi-pack]").forEach((b) => {
            const isSel = Boolean(
                selectedItem && selectedItem.kind === "pack" && Number(selectedItem.gb) === Number(b.dataset.modalWiPack)
            );
            b.classList.toggle("active", isSel);
            b.setAttribute("aria-pressed", isSel ? "true" : "false");
        });
        if (!selectedItem || !quoteEl || !payBtn) return;

        let itemLabel = "";
        let itemPrice = 0;
        if (selectedItem.kind === "slot") {
            itemLabel = `Доп. слот (+1 устр. · +${addSlotGb} ГБ)`;
            itemPrice = addSlotPrice;
        } else {
            itemLabel = `Пакет трафика (+${selectedItem.gb} ГБ)`;
            itemPrice = selectedItem.price;
        }
        const split = calcBalanceSplit(itemPrice, bal, useBalance, minTopup);
        const blockedByDebt = balDebt > 0;
        const blockedByTopup = !payDisabled && !blockedByDebt && topupBlocked && split.cardDue > 0;
        const ctaText = split.cardDue === 0
            ? `Оплатить с баланса (${itemPrice} ₽)`
            : (split.balUsed > 0 ? `Оплатить · доплата ${split.cardDue} ₽` : `Оплатить ${split.cardDue} ₽`);

        const manageLines = [
            `<div class="quote-line"><span>${escapeHtml(itemLabel)}</span><strong>${itemPrice} ₽</strong></div>`,
            ..._renderSplitQuoteLines(split, minTopup, availBal),
        ];
        if (!payDisabled && blockedByDebt) {
            manageLines.push(`
                <div class="notice-box notice-warn" style="margin-top:8px; flex-direction:column; align-items:flex-start; gap:8px;">
                    <span>На счёте задолженность ${balDebt} ₽ — оформление тарифов приостановлено до погашения.</span>
                    <button id="wiManageDebtTopupBtn" type="button" class="btn btn-sm" ${topupDisabled ? "disabled" : ""}>Погасить долг</button>
                </div>
            `);
        } else if (blockedByTopup) {
            manageLines.push(`
                <div class="notice-box notice-warn" style="margin-top:8px;">
                    <span>Новые пополнения временно ограничены. Доступна оплата только с баланса. Напишите в поддержку.</span>
                </div>
            `);
        }
        quoteEl.innerHTML = manageLines.join("");
        const debtBtn = quoteEl.querySelector("#wiManageDebtTopupBtn");
        if (debtBtn && !topupDisabled) {
            debtBtn.addEventListener("click", () => {
                close();
                openTopupModal(minTopup, onReload, onTabSwitch, Math.max(minTopup, balDebt));
            });
        }
        if (payDisabled) {
            payBtn.textContent = "Оплата временно недоступна";
            payBtn.disabled = true;
        } else if (blockedByDebt) {
            payBtn.textContent = "Погасите задолженность";
            payBtn.disabled = true;
        } else if (blockedByTopup) {
            payBtn.textContent = "Пополнение недоступно";
            payBtn.disabled = true;
        } else {
            payBtn.textContent = ctaText;
            payBtn.disabled = false;
        }
    };

    if (selectSlotBtn) {
        selectSlotBtn.addEventListener("click", () => {
            selectedItem = { kind: "slot" };
            idemKey = newIdempotencyKey();
            updateView();
        });
    }

    wrap.querySelectorAll("[data-modal-wi-pack]").forEach((b) => {
        b.addEventListener("click", () => {
            selectedItem = {
                kind: "pack",
                gb: Number(b.dataset.modalWiPack),
                price: Number(b.dataset.modalWiPrice),
            };
            idemKey = newIdempotencyKey();
            updateView();
        });
    });

    const balChk = wrap.querySelector("#modalWiManageBalChk");
    if (balChk) {
        balChk.addEventListener("change", () => {
            useBalance = balChk.checked;
            idemKey = newIdempotencyKey();
            updateView();
        });
    }

    if (payBtn && selectedItem) {
        payBtn.addEventListener("click", async () => {
            if (payDisabled) return;
            payBtn.disabled = true;
            try {
                if (selectedItem.kind === "slot") {
                    const res = await api.checkoutWi({
                        action: "add_slot",
                        use_balance: useBalance,
                        idempotency_key: idemKey,
                    });
                    close();
                    _handlePaymentResponse(res, "Слот добавлен", onReload, onTabSwitch);
                } else {
                    const res = await api.checkoutWi({
                        action: "topup",
                        gb: Number(selectedItem.gb),
                        use_balance: useBalance,
                        idempotency_key: idemKey,
                    });
                    close();
                    _handlePaymentResponse(res, "Пакет трафика добавлен", onReload, onTabSwitch);
                }
            } catch (err) {
                idemKey = newIdempotencyKey();
                payBtn.disabled = false;
                showToast(err.message || "Ошибка оформления", "error");
            }
        });
    }

    wrap.querySelectorAll("[data-modal-wi-dg]").forEach((b) => {
        b.addEventListener("click", () => {
            const target = Number(b.dataset.modalWiDg);
            showConfirmModal({
                title: "Снизить число слотов?",
                message: `Со следующего периода${wiExpStr ? ` (${wiExpStr})` : ""} лимит уменьшится до ${target} устр. (${target * wiBaseGb} ГБ). До конца текущего срока сохранится ${wiCurLimit} устр.`,
                confirmText: `Снизить до ${target} устр.`,
                cancelText: "Отмена",
                onConfirm: async () => {
                    b.disabled = true;
                    try {
                        await api.scheduleWiDowngrade(target);
                        showToast("Снижение запланировано на следующий период");
                        queueMicrotask(() => {
                            close();
                            onReload();
                        });
                    } catch (err) {
                        throw new Error((err && err.message) || "Не удалось запланировать снижение. Попробуйте ещё раз.");
                    } finally {
                        b.disabled = false;
                    }
                },
            });
        });
    });

    const cancelDgBtn = wrap.querySelector("#modalWiCancelDgBtn");
    if (cancelDgBtn) {
        cancelDgBtn.addEventListener("click", async () => {
            cancelDgBtn.disabled = true;
            try {
                await api.cancelWiDowngrade();
                close();
                showToast("Отложенное снижение отменено");
                onReload();
            } catch (err) {
                showToast(err.message || "Ошибка отмены", "error");
            } finally {
                cancelDgBtn.disabled = false;
            }
        });
    }

    updateView();
}

export function openSlotReplaceModal(slotTitle, targetDev, activeDevices, applyFn, onReplaced, chipClass = "chip-wi", nowMs = Date.now()) {
    const wrap = document.createElement("div");
    wrap.className = "field";
    wrap.style.gap = "12px";

    const targetLabel = targetDev.device_name || targetDev.platform || "Устройство";
    const close = openModal(`Замена слота · ${slotTitle}`, wrap);

    wrap.innerHTML = `
        <div class="muted" style="font-size:12px; line-height:1.45;">
            Все слоты (${activeDevices.length} из ${activeDevices.length}) уже заняты. Выберите, с какого устройства перенести «${escapeHtml(slotTitle)}» на <strong style="color:var(--text-primary);">${escapeHtml(targetLabel)}</strong>:
        </div>
        <div style="display:flex; flex-direction:column; gap:8px;">
            ${activeDevices.map((dev) => {
                const label = dev.device_name || dev.platform || "Устройство";
                const osText = [dev.platform, dev.os_version].filter(Boolean).join(" ");
                const meta = [osText, dev.app_version].filter(Boolean).join(" · ");
                const rawSeen = dev.last_seen_at ? formatRelativeTime(dev.last_seen_at, nowMs) : "";
                const seenShort = rawSeen && rawSeen !== "—" ? rawSeen.split(",")[0].trim() : "";
                return `
                    <button type="button" class="item-row" data-replace-from="${escapeHtml(dev.hwid)}" style="text-align:left; cursor:pointer; align-items:center; flex-direction:row; justify-content:space-between; gap:12px; padding:12px; border-color:rgba(255,255,255,0.25);">
                        <div style="min-width:0; flex:1;">
                            <div style="display:flex; align-items:baseline; justify-content:space-between; gap:8px; min-width:0;">
                                <div style="font-weight:600; font-size:13px; color:var(--text-primary); white-space:nowrap; overflow:hidden; text-overflow:ellipsis; min-width:0;">${escapeHtml(label)}</div>
                                ${seenShort ? `<span class="device-seen">${escapeHtml(seenShort)}</span>` : ""}
                            </div>
                            ${meta ? `<div class="muted" style="font-size:12px; white-space:nowrap; overflow:hidden; text-overflow:ellipsis;">${escapeHtml(meta)}</div>` : ""}
                        </div>
                        <span class="chip ${chipClass}" style="flex-shrink:0;">Перенести</span>
                    </button>
                `;
            }).join("")}
        </div>
    `;

    wrap.querySelectorAll("[data-replace-from]").forEach((btn) => {
        btn.addEventListener("click", async () => {
            const fromHwid = btn.dataset.replaceFrom;
            wrap.querySelectorAll("[data-replace-from]").forEach((b) => { b.disabled = true; });
            try {
                await applyFn(targetDev.hwid, 10, fromHwid);
                close();
                showToast("Слот перенесён. Обновите список в приложении");
                onReplaced();
            } catch (err) {
                showToast(err.message || "Не удалось перенести слот", "error");
                wrap.querySelectorAll("[data-replace-from]").forEach((b) => { b.disabled = false; });
            }
        });
    });
}
