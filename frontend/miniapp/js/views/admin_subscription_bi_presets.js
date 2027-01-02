import { api } from "../api.js?v=2.8.0";
import {
    escapeHtml,
    openModal,
    showToast,
    wireTwoTapReset,
    withButtonLoading,
} from "../ui.js?v=2.8.0";
import { _isNodeActiveExit } from "./admin_subscription_modals.js?v=2.8.0";

export function _detectActiveBiCdns(nodes) {
    const ruHubs = (nodes || []).filter((n) => n.role === "ru_hub" && n.is_active);
    const cdns = new Set();
    ruHubs.forEach((hub) => {
        const cdnDomains = hub.cdn_domains && typeof hub.cdn_domains === "object" ? hub.cdn_domains : {};
        if (cdnDomains.cdn_yandex || cdnDomains.yandex || hub.cdn_domain) cdns.add("cdn_yandex");
        if (cdnDomains.cdn_turboflare || cdnDomains.turboflare) cdns.add("cdn_turboflare");
        const xlocs = Array.isArray(hub.xhttp_locations) ? hub.xhttp_locations : [];
        xlocs.forEach((loc) => {
            if (!loc || typeof loc !== "object") return;
            const hint = String(loc.cdn || loc.cdn_type || "").trim().toLowerCase();
            if (hint === "cdn_turboflare" || String(loc.inbound_tag || "").toLowerCase() === "just1k-wl-turboflare") {
                cdns.add("cdn_turboflare");
            } else if (hint) {
                cdns.add("cdn_yandex");
            }
        });
    });
    if (!cdns.size) {
        cdns.add("cdn_yandex");
        cdns.add("cdn_turboflare");
    }
    return ["cdn_yandex", "cdn_turboflare"].filter((c) => cdns.has(c));
}

export function _detectCdnDomain(nodes, cdnKey) {
    const ruHubs = (nodes || []).filter((n) => n.role === "ru_hub" && n.is_active);
    for (const hub of ruHubs) {
        const cdnDomains = hub.cdn_domains && typeof hub.cdn_domains === "object" ? hub.cdn_domains : {};
        const dom = cdnKey === "cdn_turboflare"
            ? String(cdnDomains.cdn_turboflare || cdnDomains.turboflare || "").trim()
            : String(cdnDomains.cdn_yandex || cdnDomains.yandex || hub.cdn_domain || "").trim();
        if (dom) return dom;
    }
    return "";
}

const _BI_PRESET_DEFAULT_CARDS = [
    {
        slot: "primary",
        key: "bi:preset:primary",
        cdn: "cdn_yandex",
        label: "Основная",
        enabled: true,
        title: "Основная",
        badge: "Автовыбор",
        address: "",
        profile: "prod",
        exit_ids: [],
        default_enabled: true,
        default_title: "Основная",
        default_badge: "Автовыбор",
        default_address: "",
        default_profile: "prod",
        default_exit_ids: [],
    },
    {
        slot: "backup",
        key: "bi:preset:backup",
        cdn: "cdn_yandex",
        label: "Резерв",
        enabled: true,
        title: "Резерв",
        badge: "Запасной канал",
        address: "188.72.112.2",
        profile: "prod",
        exit_ids: [],
        default_enabled: true,
        default_title: "Резерв",
        default_badge: "Запасной канал",
        default_address: "188.72.112.2",
        default_profile: "prod",
        default_exit_ids: [],
    },
    {
        slot: "backup2",
        key: "bi:preset:backup2",
        cdn: "cdn_yandex",
        label: "Резерв 2",
        enabled: true,
        title: "Резерв 2",
        badge: "Ускоренный",
        address: "",
        profile: "fast",
        exit_ids: [],
        default_enabled: true,
        default_title: "Резерв 2",
        default_badge: "Ускоренный",
        default_address: "",
        default_profile: "fast",
        default_exit_ids: [],
    },
    {
        slot: "turboflare",
        key: "bi:preset:turboflare",
        cdn: "cdn_turboflare",
        label: "Резерв TF",
        enabled: true,
        title: "Резерв TF",
        badge: "Резервный канал",
        address: "",
        profile: "prod",
        exit_ids: [],
        default_enabled: true,
        default_title: "Резерв TF",
        default_badge: "Резервный канал",
        default_address: "",
        default_profile: "prod",
        default_exit_ids: [],
    },
];

export function _normalizeBiPresets(raw) {
    const bySlot = new Map();
    if (raw && Array.isArray(raw.cards)) {
        raw.cards.forEach((c) => {
            if (c && typeof c === "object" && c.slot) bySlot.set(String(c.slot), c);
        });
    }
    const cards = _BI_PRESET_DEFAULT_CARDS.map((def) => {
        const src = bySlot.get(def.slot) || {};
        const isTf = def.cdn === "cdn_turboflare";
        const defaultEnabled = src.default_enabled !== undefined ? Boolean(src.default_enabled) : def.default_enabled;
        const defaultTitle = String(src.default_title || "").trim() || def.default_title;
        const defaultBadge = src.default_badge !== undefined && src.default_badge !== null ? String(src.default_badge).trim() : def.default_badge;
        const defaultAddress = src.default_address !== undefined && src.default_address !== null ? String(src.default_address).trim() : def.default_address;
        const defaultProfile = isTf
            ? "prod"
            : (src.default_profile === "fast" ? "fast" : (src.default_profile === "prod" ? "prod" : def.default_profile));
        const normExitIds = (arr) => (
            Array.isArray(arr)
                ? Array.from(new Set(arr.filter((x) => Number.isInteger(x) && x > 0))).sort((a, b) => a - b)
                : []
        );
        return {
            ...def,
            default_enabled: defaultEnabled,
            default_title: defaultTitle,
            default_badge: defaultBadge,
            default_address: defaultAddress,
            default_profile: defaultProfile,
            default_exit_ids: [],
            enabled: src.enabled !== undefined ? Boolean(src.enabled) : defaultEnabled,
            title: String(src.title || "").trim() || defaultTitle,
            badge: src.badge !== undefined && src.badge !== null ? String(src.badge).trim() : defaultBadge,
            address: src.address !== undefined && src.address !== null ? String(src.address).trim() : defaultAddress,
            profile: isTf ? "prod" : (src.profile === "fast" ? "fast" : (src.profile === "prod" ? "prod" : defaultProfile)),
            exit_ids: isTf ? [] : normExitIds(src.exit_ids),
        };
    });
    return { enabled: true, cards };
}

export function _openBiPresetsModal(settingsState, { focusSlot = null, nodes = [] } = {}, onDone) {
    const cur = _normalizeBiPresets(settingsState.bi_presets);
    const activeBiExits = (nodes || [])
        .filter((n) => _isNodeActiveExit(n) && Boolean(n.in_white_internet))
        .slice()
        .sort((a, b) => Number(a.id || 0) - Number(b.id || 0));
    const activeBiExitIdSet = new Set(activeBiExits.map((n) => Number(n.id)));
    const allNodesById = new Map((nodes || []).map((n) => [Number(n.id), n]));
    const yandexCdnPlaceholder = _detectCdnDomain(nodes, "cdn_yandex") || "CNAME-домен Yandex";
    const tfCdnPlaceholder = _detectCdnDomain(nodes, "cdn_turboflare") || "CNAME-домен Turboflare";
    const box = document.createElement("form");
    box.className = "field";
    box.style.gap = "12px";
    box.setAttribute("autocomplete", "off");

    const _IPV4_RE = /^((25[0-5]|2[0-4]\d|1\d\d|[1-9]?\d)\.){3}(25[0-5]|2[0-4]\d|1\d\d|[1-9]?\d)$/;
    const _FQDN_RE = /^(?=.{1,253}$)(?:[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?\.)+(?:[A-Za-z]{2,63}|xn--[A-Za-z0-9-]{2,59})$/;
    const isPublicIpv4 = (val) => {
        if (!_IPV4_RE.test(val)) return false;
        const [a, b, c] = val.split(".").map(Number);
        if (a === 0 || a === 10 || a === 127 || a >= 224) return false;
        if (a === 100 && b >= 64 && b <= 127) return false;
        if (a === 169 && b === 254) return false;
        if (a === 172 && b >= 16 && b <= 31) return false;
        if (a === 192 && b === 168) return false;
        if (a === 192 && b === 88 && c === 99) return false;
        if (a === 192 && b === 0 && (c === 0 || c === 2)) return false;
        if (a === 198 && (b === 18 || b === 19)) return false;
        if (a === 198 && b === 51 && c === 100) return false;
        if (a === 203 && b === 0 && c === 113) return false;
        return true;
    };
    const isValidEdgeAddress = (val) => {
        const clean = String(val || "").trim();
        return !clean || isPublicIpv4(clean) || _FQDN_RE.test(clean);
    };
    const sanitizePresetText = (val, maxLen) =>
        String(val || "").replace(/[?&\r\n]/g, " ").trim().slice(0, maxLen);

    const profileMeta = settingsState.bi_profile_meta && typeof settingsState.bi_profile_meta === "object"
        ? settingsState.bi_profile_meta
        : {};
    const _profLabel = (key, fallbackTitle, fbKb, fbMs, fbConn) => {
        const m = profileMeta[key] && typeof profileMeta[key] === "object" ? profileMeta[key] : {};
        const kb = Number.isFinite(Number(m.post_kb)) && Number(m.post_kb) > 0 ? Number(m.post_kb) : fbKb;
        const ms = Number.isFinite(Number(m.interval_ms)) && Number(m.interval_ms) >= 0 ? Number(m.interval_ms) : fbMs;
        const conn = Number.isFinite(Number(m.max_connections)) && Number(m.max_connections) > 0 ? Number(m.max_connections) : fbConn;
        return `${fallbackTitle} (${kb} КБ · ${ms} мс · ${conn} конн.)`;
    };
    const prodProfileLabel = _profLabel("prod", "Прод", 16, 10, 2);
    const fastProfileLabel = _profLabel("fast", "Ускоренный", 32, 20, 8);

    const renderCardEditorHtml = (card) => {
        const s = card.slot;
        const isTf = card.cdn === "cdn_turboflare";
        const isFocused = focusSlot === s;
        const cdnPlaceholder = isTf ? tfCdnPlaceholder : yandexCdnPlaceholder;
        const quickPillsHtml = isTf
            ? `
                <button type="button" class="pill-btn" data-bp-quick-addr="" data-bp-slot="${s}">CNAME</button>
                <button type="button" class="pill-btn" data-bp-quick-addr="151.236.109.225" data-bp-slot="${s}">.225</button>
                <button type="button" class="pill-btn" data-bp-quick-addr="62.152.61.236" data-bp-slot="${s}">.236</button>
            `
            : `
                <button type="button" class="pill-btn" data-bp-quick-addr="" data-bp-slot="${s}">CNAME</button>
                <button type="button" class="pill-btn" data-bp-quick-addr="188.72.112.2" data-bp-slot="${s}">.2</button>
                <button type="button" class="pill-btn" data-bp-quick-addr="188.72.112.3" data-bp-slot="${s}">.3</button>
                <button type="button" class="pill-btn" data-bp-quick-addr="188.72.112.4" data-bp-slot="${s}">.4</button>
            `;

        const savedIds = Array.isArray(card.exit_ids) ? card.exit_ids : [];
        const hasExplicitFilter = savedIds.length > 0;
        const inactiveSavedIds = hasExplicitFilter
            ? savedIds.filter((id) => !activeBiExitIdSet.has(id))
            : [];
        const activeChecksHtml = activeBiExits.map((ex) => {
            const exId = Number(ex.id);
            const checked = !hasExplicitFilter || savedIds.includes(exId);
            return `
                <label class="checkbox-row" style="margin:0; color:var(--text-primary);">
                    <input type="checkbox" name="${s}_exit_ids" value="${exId}" ${checked ? "checked" : ""}>
                    <span>${escapeHtml(ex.name || `#${exId}`)}</span>
                </label>
            `;
        }).join("");
        const inactiveChecksHtml = inactiveSavedIds.map((exId) => {
            const exNode = allNodesById.get(Number(exId));
            const label = exNode?.name ? `${exNode.name} (неактивна)` : `Нода #${exId} (неактивна)`;
            return `
                <label class="checkbox-row" style="margin:0; color:var(--text-muted);">
                    <input type="checkbox" name="${s}_exit_ids" value="${exId}" data-inactive-exit="1" checked>
                    <span>${escapeHtml(label)}</span>
                </label>
            `;
        }).join("");
        const exitChecksHtml = (activeChecksHtml || inactiveChecksHtml)
            ? `${activeChecksHtml}${inactiveChecksHtml}`
            : `<span class="meta-text">Нет активных выходных нод с включённым БИ</span>`;

        const routingSectionHtml = isTf
            ? `<div class="meta-text">Маршрутизация: общий сбалансированный пул <span class="mono">/turboflare</span>.</div>`
            : `
                <hr style="border:none; border-top:1px solid var(--border-subtle); margin:2px 0;">
                <div class="field" style="gap:6px;">
                    <label>Выходные ноды</label>
                    <div style="display:flex; flex-wrap:wrap; gap:10px 14px; padding-top:2px;">${exitChecksHtml}</div>
                </div>
            `;

        return `
            <div class="notice-box" data-bp-card="${s}" style="flex-direction:column; align-items:stretch; gap:8px; transition:opacity 150ms ease; ${isFocused ? "border-color:var(--border-focus);" : ""}">
                <div class="row" style="gap:8px;">
                    <label class="checkbox-row" style="margin:0;">
                        <input type="checkbox" name="${s}_enabled" ${card.enabled ? "checked" : ""}>
                        <span><b>${escapeHtml(card.label)}</b></span>
                    </label>
                    <span class="meta-text mono">${escapeHtml(card.key)}</span>
                </div>
                <div class="grid-2">
                    <div class="field">
                        <label for="bp_${s}_title">Название</label>
                        <input id="bp_${s}_title" name="${s}_title" class="input" maxlength="60" value="${escapeHtml(card.title)}" placeholder="${escapeHtml(card.default_title)}" autocomplete="off" enterkeyhint="next" aria-invalid="false">
                    </div>
                    <div class="field">
                        <label for="bp_${s}_badge">Бейдж (до 30 симв.)</label>
                        <input id="bp_${s}_badge" name="${s}_badge" class="input" maxlength="30" value="${escapeHtml(card.badge)}" placeholder="Пусто = без бейджа" autocomplete="off" enterkeyhint="next" aria-invalid="false">
                    </div>
                </div>
                <div class="${isTf ? "field" : "grid-2"}">
                    <div class="field">
                        <label for="bp_${s}_address">Адрес / Edge IP</label>
                        <input id="bp_${s}_address" name="${s}_address" class="input mono" maxlength="253" value="${escapeHtml(card.address)}" placeholder="Пусто = ${escapeHtml(cdnPlaceholder)}" autocomplete="off" autocorrect="off" autocapitalize="none" spellcheck="false" enterkeyhint="done" aria-invalid="false">
                        <div class="sub-order-presets-row" style="gap:6px; margin-top:4px;">${quickPillsHtml}</div>
                    </div>
                    ${isTf ? "" : `
                        <div class="field">
                            <label for="bp_${s}_profile">Профиль</label>
                            <select id="bp_${s}_profile" name="${s}_profile" class="input">
                                <option value="prod" ${card.profile === "prod" ? "selected" : ""}>${escapeHtml(prodProfileLabel)}</option>
                                <option value="fast" ${card.profile === "fast" ? "selected" : ""}>${escapeHtml(fastProfileLabel)}</option>
                            </select>
                        </div>
                    `}
                </div>
                ${routingSectionHtml}
            </div>
        `;
    };

    box.innerHTML = `
        <div class="row">
            <span class="meta-text" style="font-weight:600; color:var(--text-primary);">Авто-карточки БИ (Yandex + Turboflare)</span>
            <button id="resetBiPresetsBtn" type="button" class="btn-link-reset">↺ Сбросить до дефолта</button>
        </div>
        <div class="meta-text">Выдача работает строго в авто-режиме через серверные входы <span class="mono">/default</span> и <span class="mono">/turboflare</span>.</div>
        <div id="bpContextWarnings" class="notice-box notice-warn" style="flex-direction:column; align-items:flex-start; gap:4px; font-size:12px;" hidden></div>
        <div id="bpCardsWrap" class="field" style="gap:10px;">
            ${cur.cards.map(renderCardEditorHtml).join("")}
        </div>
        <button type="submit" class="btn btn-primary">Сохранить настройки</button>
    `;

    const syncBiPresetsVisualState = () => {
        const warnEl = box.querySelector("#bpContextWarnings");
        if (warnEl) {
            const warnings = [];
            const hiddenSet = new Set(Array.isArray(settingsState.hidden_cdns) ? settingsState.hidden_cdns : []);
            if (hiddenSet.has("cdn_yandex")) {
                warnings.push("Канал Yandex сейчас скрыт в «Каналы БИ» — карточки Yandex не появятся у пользователей.");
            }
            if (hiddenSet.has("cdn_turboflare")) {
                warnings.push("Канал Turboflare сейчас скрыт в «Каналы БИ» — карточка Turboflare не появится у пользователей.");
            }
            if (activeBiExits.length > 0) {
                cur.cards.forEach((def) => {
                    if (def.cdn === "cdn_turboflare") return;
                    const cb = box.querySelector(`input[name="${def.slot}_enabled"]`);
                    if (!cb || !cb.checked) return;
                    const checkedExitEls = Array.from(box.querySelectorAll(`input[name="${def.slot}_exit_ids"]:checked`));
                    if (checkedExitEls.length === 0) {
                        warnings.push(`В «${def.label}» должна быть выбрана хотя бы 1 выходная нода.`);
                    }
                    const savedIds = Array.isArray(def.exit_ids) ? def.exit_ids : [];
                    if (savedIds.length > 0 && savedIds.every((id) => !activeBiExitIdSet.has(id))) {
                        warnings.push(`Ранее выбранные ноды в «${def.label}» сейчас неактивны — до их возвращения используется общий вход /default.`);
                    }
                });
            }
            warnEl.hidden = warnings.length === 0;
            warnEl.innerHTML = warnings.map((w) => `<div>${escapeHtml(w)}</div>`).join("");
        }
        cur.cards.forEach((def) => {
            const s = def.slot;
            const cardEl = box.querySelector(`[data-bp-card="${s}"]`);
            const cb = box.querySelector(`input[name="${s}_enabled"]`);
            if (cardEl && cb) cardEl.style.opacity = cb.checked ? "1" : "0.52";
            const addrVal = String(box.querySelector(`#bp_${s}_address`)?.value || "").trim();
            box.querySelectorAll(`[data-bp-quick-addr][data-bp-slot="${s}"]`).forEach((btn) => {
                btn.classList.toggle("active", (btn.dataset.bpQuickAddr || "") === addrVal);
            });
        });
    };

    box.querySelectorAll("[data-bp-quick-addr]").forEach((btn) => {
        btn.addEventListener("click", () => {
            const slot = btn.dataset.bpSlot;
            const inp = box.querySelector(`#bp_${slot}_address`);
            if (inp) {
                inp.value = btn.dataset.bpQuickAddr || "";
                inp.setAttribute("aria-invalid", "false");
            }
            syncBiPresetsVisualState();
        });
    });

    box.addEventListener("input", (e) => {
        const el = e.target;
        if (el && el.matches && el.matches("input")) el.setAttribute("aria-invalid", "false");
        syncBiPresetsVisualState();
    });
    box.addEventListener("change", syncBiPresetsVisualState);
    syncBiPresetsVisualState();

    wireTwoTapReset(box.querySelector("#resetBiPresetsBtn"), "↺ Сбросить до дефолта", () => {
        cur.cards.forEach((def) => {
            const cb = box.querySelector(`input[name="${def.slot}_enabled"]`);
            if (cb) cb.checked = def.default_enabled;
            const t = box.querySelector(`#bp_${def.slot}_title`);
            if (t) { t.value = def.default_title; t.setAttribute("aria-invalid", "false"); }
            const b = box.querySelector(`#bp_${def.slot}_badge`);
            if (b) { b.value = def.default_badge; b.setAttribute("aria-invalid", "false"); }
            const a = box.querySelector(`#bp_${def.slot}_address`);
            if (a) { a.value = def.default_address; a.setAttribute("aria-invalid", "false"); }
            const p = box.querySelector(`#bp_${def.slot}_profile`);
            if (p) p.value = def.default_profile;
            box.querySelectorAll(`input[name="${def.slot}_exit_ids"]`).forEach((ecb) => {
                ecb.checked = ecb.dataset.inactiveExit !== "1";
            });
        });
        syncBiPresetsVisualState();
        showToast("Параметры карточек сброшены до дефолта");
    });

    const close = openModal("Авто-карточки БИ", box, {
        restoreFocusSelector: "[data-sub-bi-presets-open]",
    });

    const collectAndValidateBiPresets = () => {
        const fd = new FormData(box);
        const cardsPatch = {};
        const seenLabels = new Set();
        let enabledCount = 0;
        for (const def of cur.cards) {
            const isTf = def.cdn === "cdn_turboflare";
            const cEn = Boolean(fd.get(`${def.slot}_enabled`));
            const cTitle = sanitizePresetText(fd.get(`${def.slot}_title`), 60) || def.default_title;
            const cBadge = sanitizePresetText(fd.get(`${def.slot}_badge`), 30);
            const cAddr = String(fd.get(`${def.slot}_address`) || "").trim();
            const cProf = isTf ? "prod" : (String(fd.get(`${def.slot}_profile`) || def.default_profile) === "fast" ? "fast" : "prod");
            const addrEl = box.querySelector(`#bp_${def.slot}_address`);
            const titleEl = box.querySelector(`#bp_${def.slot}_title`);
            if (cAddr && !isValidEdgeAddress(cAddr)) {
                if (addrEl) {
                    addrEl.setAttribute("aria-invalid", "true");
                    addrEl.focus();
                }
                showToast(`Некорректный адрес в «${def.label}»: укажите публичный IPv4, домен или оставьте пустым`, "error");
                return null;
            }
            if (cEn) {
                enabledCount += 1;
                const normBadge = cBadge.toLowerCase() === "none" ? "" : cBadge.toLowerCase();
                const lk = `${cTitle.toLowerCase()}\u0000${normBadge}`;
                if (seenLabels.has(lk)) {
                    if (titleEl) {
                        titleEl.setAttribute("aria-invalid", "true");
                        titleEl.focus();
                    }
                    showToast(`Дублируется название и бейдж: «${cTitle}» — сделайте их разными`, "error");
                    return null;
                }
                seenLabels.add(lk);
            }
            let cExitIds = [];
            if (!isTf) {
                const allExitInputs = Array.from(
                    box.querySelectorAll(`input[name="${def.slot}_exit_ids"]`)
                );
                if (allExitInputs.length > 0) {
                    const checkedInputs = allExitInputs.filter((el) => el.checked);
                    const selectedIds = checkedInputs
                        .map((el) => Number(el.value))
                        .filter((id) => Number.isInteger(id) && id > 0)
                        .sort((a, b) => a - b);
                    const selectedInactiveIds = checkedInputs
                        .filter((el) => el.dataset.inactiveExit === "1")
                        .map((el) => Number(el.value));
                    if (cEn && activeBiExits.length > 0 && selectedIds.length === 0) {
                        allExitInputs[0]?.focus();
                        showToast(`В «${def.label}» выберите хотя бы 1 выходную ноду`, "error");
                        return null;
                    }
                    const allActiveSelected = activeBiExits.length > 0
                        && selectedIds.length === activeBiExits.length
                        && selectedInactiveIds.length === 0;
                    cExitIds = allActiveSelected ? [] : selectedIds;
                }
            }
            cardsPatch[def.slot] = {
                enabled: cEn,
                title: cTitle,
                badge: cBadge,
                address: cAddr,
                profile: cProf,
                exit_ids: cExitIds,
            };
        }
        if (enabledCount === 0) {
            box.querySelector(`input[name="${cur.cards[0].slot}_enabled"]`)?.focus();
            showToast("Выберите хотя бы 1 активную карточку", "error");
            return null;
        }
        return { cards: cardsPatch };
    };

    box.addEventListener("submit", async (e) => {
        e.preventDefault();
        const biPresetsPayload = collectAndValidateBiPresets();
        if (!biPresetsPayload) return;
        const btn = box.querySelector("button[type='submit']");
        await withButtonLoading(btn, "Сохранение...", async () => {
            try {
                const res = await api.updateIncySettings({ bi_presets: biPresetsPayload });
                if (res && res.settings) Object.assign(settingsState, res.settings);
                showToast("Настройки авто-карточек БИ сохранены");
                if (typeof onDone === "function") onDone();
                close();
            } catch (err) {
                showToast((err && err.message) || "Ошибка сохранения", "error");
            }
        });
    });
}
