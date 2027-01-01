import { api } from "../api.js?v=2.8.0";
import {
    escapeHtml,
    showConfirmModal,
    showToast,
    withButtonLoading,
} from "../ui.js?v=2.8.0";
import { openLocationSubModal } from "./admin_subscription_modals.js?v=2.8.0";
import {
    _normalizeBiPresets,
    _openBiPresetsModal,
} from "./admin_subscription_bi_presets.js?v=2.8.0";
import {
    _PROFILE_LABELS,
    _buildSubSettingsViewHtml,
    _buildSubscriptionRouteItems,
    _createSubOrderSortable,
    _presetSortRank,
    _renderHiddenSubNodesBlock,
    _renderSubNoticePreview,
    _renderSubStubsSection,
} from "./admin_subscription_order.js?v=2.8.0";

export { openLocationSubModal };

const _UPDATE_INTERVAL_PRESETS = [
    { value: 1, label: "1 ч (каждый час)" },
    { value: 2, label: "2 ч" },
    { value: 3, label: "3 ч" },
    { value: 6, label: "6 ч (рекомендуется)" },
    { value: 12, label: "12 ч" },
    { value: 24, label: "24 ч (раз в сутки)" },
];
const _PROFILE_HINTS = {
    combo: "Выдача для пользователей, у которых активны оба тарифа.",
    standard: "Выдача для пользователей только с тарифом «Стандарт».",
    bi: "Выдача для пользователей только с тарифом «Белый Интернет».",
};

let currentOrderProfile = "combo";
let currentStubGroup = "full";
let _subSettingsReqId = 0;
let _subViewAbortCtrl = null;

function _bindSubSettingsForm(body, current, renderOrderSection) {
    const form = body.querySelector("#subSettingsForm");
    const onInputChange = () => _renderSubNoticePreview(body);
    form?.addEventListener("input", onInputChange);
    form?.addEventListener("change", onInputChange);
    _renderSubNoticePreview(body);

    form?.addEventListener("submit", async (e) => {
        e.preventDefault();
        const fd = new FormData(form);
        const intervalInput = form.querySelector("#subUpdateInterval");
        const rawInterval = String(fd.get("profile_update_interval") ?? "").trim();
        if (!/^\d+$/.test(rawInterval)) {
            showToast("Интервал автообновления должен быть целым числом от 1 до 24 часов", "error");
            intervalInput?.focus();
            return;
        }
        const intervalVal = Number(rawInterval);
        if (!Number.isInteger(intervalVal) || intervalVal < 1 || intervalVal > 24) {
            showToast("Интервал автообновления должен быть от 1 до 24 часов", "error");
            intervalInput?.focus();
            return;
        }
        const payload = {
            profile_title: String(fd.get("profile_title") || "").trim(),
            profile_update_interval: intervalVal,
            profile_show_devices: Boolean(fd.get("profile_show_devices")),
            announce_mode: String(fd.get("announce_mode") || "append"),
            announce: String(fd.get("announce") || "").trim(),
            announce_url: String(fd.get("announce_url") || "").trim(),
            support_url: String(fd.get("support_url") || "").trim(),
            web_page_url: String(fd.get("web_page_url") || "").trim(),
        };
        const btn = form.querySelector("button[type='submit']");
        await withButtonLoading(btn, "Сохранение...", async () => {
            try {
                const res = await api.updateIncySettings(payload);
                Object.assign(current, (res && res.settings) || payload);
                _renderSubNoticePreview(body);
                renderOrderSection();
                showToast("Настройки оформления сохранены");
            } catch (err) {
                showToast(err.message || "Ошибка сохранения", "error");
            }
        });
    });
}

export async function renderSubscriptionSettingsView(body, state = null, onReloadNodes = null) {
    const reqId = ++_subSettingsReqId;
    if (_subViewAbortCtrl) {
        _subViewAbortCtrl.abort();
        _subViewAbortCtrl = null;
    }
    document.body?.classList.remove("is-reordering");
    document.getElementById("subOrderMoveMenu")?.remove();

    body.innerHTML = `<section class="card card-center"><div class="muted">Загрузка настроек подписки...</div></section>`;

    const [incyResult, orderResult] = await Promise.allSettled([
        api.getIncySettings(),
        api.getSubscriptionOrder(),
    ]);
    if (reqId !== _subSettingsReqId || !body.isConnected || (state && (state.adminTab !== "subscription" || state.mode !== "admin"))) {
        return;
    }

    if (incyResult.status !== "fulfilled") {
        const err = incyResult.reason;
        if (err && err.code === "init_data_expired") return;
        showToast((err && err.message) || "Не удалось загрузить настройки подписки", "error");
        body.innerHTML = `
            <section class="card card-center">
                <h2 class="card-title">Не удалось загрузить настройки подписки</h2>
                <p class="muted">${escapeHtml((err && err.message) || "Ошибка запроса")}</p>
                <button id="subSettingsRetryBtn" type="button" class="btn btn-primary btn-sm">Повторить</button>
            </section>
        `;
        body.querySelector("#subSettingsRetryBtn")?.addEventListener("click", () => {
            renderSubscriptionSettingsView(body, state, onReloadNodes);
        });
        return;
    }

    const current = (incyResult.value && incyResult.value.settings) || {};
    const savedOrders = { combo: [], standard: [], bi: [] };
    if (orderResult.status === "fulfilled") {
        const rawOrders = orderResult.value?.orders;
        if (rawOrders && typeof rawOrders === "object") {
            savedOrders.combo = Array.isArray(rawOrders.combo) ? [...rawOrders.combo] : [];
            savedOrders.standard = Array.isArray(rawOrders.standard) ? [...rawOrders.standard] : [];
            savedOrders.bi = Array.isArray(rawOrders.bi) ? [...rawOrders.bi] : [];
        } else if (Array.isArray(orderResult.value?.order)) {
            savedOrders.combo = [...orderResult.value.order];
        }
    } else {
        const orderErr = orderResult.reason;
        if (orderErr && orderErr.code === "init_data_expired") return;
        showToast("Не удалось загрузить сохранённый порядок серверов", "error");
    }

    const draftOrders = { combo: null, standard: null, bi: null };
    const intervalValNum = Number(current.profile_update_interval || 6);
    const hasPreset = _UPDATE_INTERVAL_PRESETS.some((p) => p.value === intervalValNum);
    const intervalOptions = _UPDATE_INTERVAL_PRESETS.map(
        (p) => `<option value="${p.value}" ${p.value === intervalValNum ? "selected" : ""}>${escapeHtml(p.label)}</option>`
    );
    if (!hasPreset) {
        intervalOptions.unshift(`<option value="${intervalValNum}" selected>${intervalValNum} ч (текущее)</option>`);
    }

    body.innerHTML = _buildSubSettingsViewHtml(current, intervalOptions.join(""));

    const abortCtrl = new AbortController();
    _subViewAbortCtrl = abortCtrl;
    const { signal } = abortCtrl;
    const getAllNodes = () => (state && Array.isArray(state.nodes) ? state.nodes : []);

    const orderListEl = body.querySelector("#subOrderList");
    const hiddenNodesEl = body.querySelector("#subHiddenNodesBlock");
    const saveBarEl = body.querySelector("#subOrderSaveBar");
    const saveOrderBtn = body.querySelector("#subOrderSaveBtn");
    const resetOrderBtn = body.querySelector("#subOrderResetBtn");
    const totalChipEl = body.querySelector("#subOrderTotalChip");
    const liveStatusEl = body.querySelector("#subOrderLiveStatus");
    const profileHintEl = body.querySelector("#subOrderProfileHint");
    const biCdnsRowEl = body.querySelector("#subBiCdnsRow");
    const presetsRowEl = body.querySelector("#subOrderPresetsRow");
    const resetAllStubsBtn = body.querySelector("#resetAllStubsBtn");

    let sortable;
    async function handleLocationSaved() {
        renderOrderSection();
        if (state && Array.isArray(state.nodes)) {
            try {
                const res = await api.listNodes();
                if (reqId !== _subSettingsReqId || !body.isConnected || state.adminTab !== "subscription" || state.mode !== "admin") {
                    return;
                }
                if (res && Array.isArray(res.nodes)) {
                    state.nodes = res.nodes;
                    state.nodesLoaded = true;
                    renderOrderSection();
                }
            } catch {
                // Local updated node fields are already rendered above
            }
        } else if (typeof onReloadNodes === "function") {
            await onReloadNodes({ skipRender: true });
        }
    }

    function renderOrderSection() {
        if (!orderListEl.isConnected) return;
        sortable.closeMoveMenu();
        const prof = currentOrderProfile || "combo";
        body.querySelectorAll("[data-sub-order-profile]").forEach((btn) => {
            const active = btn.dataset.subOrderProfile === prof;
            btn.classList.toggle("active", active);
            btn.setAttribute("aria-selected", String(active));
        });
        if (profileHintEl) profileHintEl.textContent = _PROFILE_HINTS[prof] || "";
        if (biCdnsRowEl) {
            const showBiCdns = prof === "combo" || prof === "bi";
            biCdnsRowEl.hidden = !showBiCdns;
            if (showBiCdns) {
                const hiddenSet = new Set(Array.isArray(current.hidden_cdns) ? current.hidden_cdns : []);
                const cdnItems = [
                    ["cdn_yandex", "Yandex"],
                    ["cdn_turboflare", "Turboflare"],
                ];
                const allHidden = cdnItems.every(([id]) => hiddenSet.has(id));
                const togglesHtml = cdnItems.map(([id, label]) => {
                    const isVisible = !hiddenSet.has(id);
                    return `<label class="checkbox-row"><input type="checkbox" data-sub-cdn-toggle="${id}" ${isVisible ? "checked" : ""}><span>${escapeHtml(label)}</span></label>`;
                }).join("");
                const biPresetsCfg = _normalizeBiPresets(current.bi_presets);
                const enabledPresetsCount = biPresetsCfg.cards.filter((c) => c.enabled && !hiddenSet.has(c.cdn)).length;
                const biAutoBtnHtml = `<button type="button" class="pill-btn" data-sub-bi-presets-open="1">⚡ Авто-карточки БИ (${enabledPresetsCount})</button>`;
                const warnHtml = allHidden
                    ? `<span class="meta-text" style="color:var(--accent-amber);">Оба канала скрыты. Выдача БИ пуста.</span>`
                    : "";
                biCdnsRowEl.innerHTML = `<span class="meta-text">Каналы БИ:</span>${togglesHtml}${biAutoBtnHtml}${warnHtml}`;
            }
        }
        if (presetsRowEl) {
            const presetButtons = prof === "combo"
                ? [["std_first", "Стандарт, затем БИ"], ["bi_first", "БИ, затем Стандарт"], ["by_country", "По странам"]]
                : prof === "standard"
                    ? [["by_country", "По странам"]]
                    : [];
            presetsRowEl.hidden = presetButtons.length === 0;
            presetsRowEl.innerHTML = presetButtons.length
                ? `<span class="meta-text">Собрать:</span>${presetButtons.map(([id, label]) => `<button type="button" class="pill-btn" data-sub-preset="${id}">${escapeHtml(label)}</button>`).join("")}`
                : "";
        }

        const { itemsMap, activeOrder, normalizedSaved, hiddenNodes } = _buildSubscriptionRouteItems(
            getAllNodes(),
            savedOrders,
            draftOrders,
            current,
            prof
        );
        sortable.renderList(itemsMap, activeOrder, normalizedSaved);
        _renderHiddenSubNodesBlock({
            hiddenNodesEl,
            hiddenNodes,
            prof,
            handleLocationSaved,
        });
    }

    sortable = _createSubOrderSortable({
        body,
        orderListEl,
        saveBarEl,
        totalChipEl,
        liveStatusEl,
        draftOrders,
        getCurrentProfile: () => currentOrderProfile,
        signal,
        abortCtrl,
        onEditItem: (item) => {
            if (item.isBiPreset) {
                _openBiPresetsModal(current, { focusSlot: item.presetCard?.slot || null, nodes: getAllNodes() }, renderOrderSection);
            } else {
                const focusRoute = item.contour === "standard" ? "standard" : item.cdn;
                openLocationSubModal(item.node, handleLocationSaved, { focusRoute });
            }
        },
    });

    body.querySelectorAll("[data-sub-order-profile]").forEach((btn) => {
        btn.addEventListener("click", () => {
            const nextProfile = btn.dataset.subOrderProfile;
            if (!nextProfile || nextProfile === currentOrderProfile) return;
            currentOrderProfile = nextProfile;
            renderOrderSection();
        });
    });

    biCdnsRowEl?.addEventListener("click", (e) => {
        const openBtn = e.target.closest("[data-sub-bi-presets-open]");
        if (!openBtn) return;
        _openBiPresetsModal(current, { nodes: getAllNodes() }, renderOrderSection);
    });

    biCdnsRowEl?.addEventListener("change", async (e) => {
        const input = e.target.closest("[data-sub-cdn-toggle]");
        if (!input || input.disabled) return;
        const cdnId = input.dataset.subCdnToggle;
        if (cdnId !== "cdn_yandex" && cdnId !== "cdn_turboflare") return;
        const isVisible = Boolean(input.checked);
        const nextSet = new Set(Array.isArray(current.hidden_cdns) ? current.hidden_cdns : []);
        if (isVisible) nextSet.delete(cdnId);
        else nextSet.add(cdnId);
        const nextHidden = ["cdn_yandex", "cdn_turboflare"].filter((id) => nextSet.has(id));
        const inputs = [...biCdnsRowEl.querySelectorAll("[data-sub-cdn-toggle]")];
        inputs.forEach((el) => { el.disabled = true; });
        try {
            const res = await api.updateIncySettings({ hidden_cdns: nextHidden });
            if (reqId !== _subSettingsReqId || !body.isConnected) return;
            current.hidden_cdns = Array.isArray(res?.settings?.hidden_cdns)
                ? res.settings.hidden_cdns
                : nextHidden;
            renderOrderSection();
            const label = cdnId === "cdn_turboflare" ? "Turboflare" : "Yandex";
            showToast(isVisible ? `${label} включён` : `${label} скрыт`);
        } catch (err) {
            showToast((err && err.message) || "Ошибка обновления каналов БИ", "error");
            renderOrderSection();
        }
    });

    presetsRowEl?.addEventListener("click", (e) => {
        const btn = e.target.closest("[data-sub-preset]");
        if (!btn || btn.disabled) return;
        const curKeys = sortable.getCurrentKeys();
        const itemsMap = sortable.getCurrentItemsMap();
        const cur = curKeys.map((k) => itemsMap.get(k)).filter(Boolean);
        const preset = btn.dataset.subPreset;
        const sorted = [...cur].sort((a, b) => {
            if (preset === "by_country") {
                if (a.isBiPreset !== b.isBiPreset) return a.isBiPreset ? 1 : -1;
                if (a.isBiPreset && b.isBiPreset) return Number(a.presetIdx || 0) - Number(b.presetIdx || 0);
                return Number(a.node?.id || 0) - Number(b.node?.id || 0) || _presetSortRank(preset, a) - _presetSortRank(preset, b);
            }
            return _presetSortRank(preset, a) - _presetSortRank(preset, b)
                || (a.isBiPreset && b.isBiPreset ? Number(a.presetIdx || 0) - Number(b.presetIdx || 0) : Number(a.node?.id || 0) - Number(b.node?.id || 0));
        });
        const nextKeys = sorted.map((x) => x.key);
        const unchanged = nextKeys.length === curKeys.length && nextKeys.every((k, i) => k === curKeys[i]);
        if (unchanged) {
            showToast("Список уже отсортирован по этому шаблону");
            return;
        }
        showConfirmModal({
            title: `Собрать список: «${btn.textContent.trim()}»?`,
            message: `Текущий порядок на вкладке «${_PROFILE_LABELS[currentOrderProfile]}» будет перестроен (изменения применятся после нажатия «Сохранить порядок»).`,
            confirmText: "Применить шаблон",
            cancelText: "Отмена",
            onConfirm: () => {
                sortable.applySortedOrder(nextKeys);
                showToast(`Применён шаблон «${btn.textContent.trim()}»`);
            },
        });
    });

    saveOrderBtn.addEventListener("click", async () => {
        const orderToSave = sortable.getCurrentKeys();
        const targetProfile = currentOrderProfile || "combo";
        await withButtonLoading(saveOrderBtn, "Сохранение...", async () => {
            try {
                const res = await api.updateSubscriptionOrder(orderToSave, targetProfile);
                savedOrders[targetProfile] = Array.isArray(res?.order) ? [...res.order] : [...orderToSave];
                draftOrders[targetProfile] = null;
                renderOrderSection();
                showToast(`Порядок для «${_PROFILE_LABELS[targetProfile]}» сохранён`);
            } catch (err) {
                showToast((err && err.message) || "Ошибка сохранения порядка", "error");
            }
        });
    });

    resetOrderBtn.addEventListener("click", () => {
        showConfirmModal({
            title: "Сбросить несохранённый порядок?",
            message: `Перестановки на вкладке «${_PROFILE_LABELS[currentOrderProfile]}» вернутся к последнему сохранённому варианту.`,
            confirmText: "Сбросить",
            cancelText: "Отмена",
            isDestructive: true,
            onConfirm: () => {
                draftOrders[currentOrderProfile] = null;
                sortable.applySortedOrder(sortable.getBaselineOrder());
                showToast("Изменения порядка сброшены");
            },
        });
    });

    body.querySelectorAll("[data-sub-stub-group]").forEach((btn) => {
        btn.addEventListener("click", () => {
            currentStubGroup = btn.dataset.subStubGroup;
            _renderSubStubsSection(body, current, () => currentStubGroup);
        });
    });

    resetAllStubsBtn?.addEventListener("click", () => {
        const allStubs = Array.isArray(current.stubs) ? current.stubs : [];
        if (!allStubs.length) return;
        showConfirmModal({
            title: "Сбросить все тексты заглушек?",
            message: "Все отредактированные названия и баннеры заглушек вернутся к исходным текстам по умолчанию.",
            confirmText: "Сбросить все",
            cancelText: "Отмена",
            isDestructive: true,
            onConfirm: async () => {
                const resetPayload = {};
                allStubs.forEach((s) => {
                    const entry = { title: s.default_title, desc: s.default_desc };
                    if (s.default_announce != null) entry.announce = s.default_announce;
                    resetPayload[s.key] = entry;
                });
                try {
                    const res = await api.updateIncySettings({ stub_texts: resetPayload });
                    if (res && res.settings) Object.assign(current, res.settings);
                    _renderSubStubsSection(body, current, () => currentStubGroup);
                    showToast("Все заглушки сброшены до дефолта");
                } catch (err) {
                    showToast(err.message || "Не удалось сбросить заглушки", "error");
                }
            },
        });
    });

    const getStubGroup = () => currentStubGroup;
    _bindSubSettingsForm(body, current, renderOrderSection);
    renderOrderSection();
    _renderSubStubsSection(body, current, getStubGroup);

    if (state && state.pendingSubscriptionNodeId != null) {
        const targetId = state.pendingSubscriptionNodeId;
        state.pendingSubscriptionNodeId = null;
        const targetNode = getAllNodes().find((n) => Number(n.id) === Number(targetId));
        if (targetNode) {
            requestAnimationFrame(() => {
                body.querySelector("#subOrderCard")?.scrollIntoView({ behavior: "auto", block: "start" });
                openLocationSubModal(targetNode, handleLocationSaved);
            });
        }
    }
}
