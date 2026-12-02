import { api } from "../api.js?v=2.8.0";
import {
    escapeHtml,
    formatRelativeTime,
    healthChipInfo,
    openModal,
    parseDate,
    renderCountryFlagField,
    renderFlagHtml,
    roleLabel,
    showToast,
    wireCountryFlagFields,
    withButtonLoading,
} from "../ui.js?v=2.8.0";

const _REFRESH_ICON = `<svg class="icon-svg" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.5" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><polyline points="23 4 23 10 17 10"/><path d="M20.49 15a9 9 0 1 1-2.12-9.36L23 10"/></svg>`;
const _DRAG_ICON = `<svg class="icon-svg" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.5" stroke-linecap="round" aria-hidden="true"><line x1="6" y1="9" x2="18" y2="9"/><line x1="6" y1="15" x2="18" y2="15"/></svg>`;
const _CHEVRON_ICON = `<svg class="icon-svg" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.5" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><polyline points="9 18 15 12 9 6"/></svg>`;
const _ROLE_ORDER = { ru_hub: 0, eu_hub: 1, exit_node: 2 };

let currentFilter = "all";
let _subSettingsReqId = 0;
let _subViewAbortCtrl = null;

function _isLastApplyFailed(node) {
    const la = node && node.last_apply && typeof node.last_apply === "object" ? node.last_apply : null;
    if (!la) return false;
    const st = String(la.status || "").toLowerCase();
    return (
        la.ok === false ||
        st === "failed" ||
        st === "error" ||
        st === "rollback" ||
        Boolean(la.rollback_error || la.error || la.rolled_back)
    );
}

function _isProblemNode(node) {
    if (!node) return false;
    if (node.is_active && node.health_state !== "ONLINE") return true;
    if (Number(node.module_errors_count || 0) > 0) return true;
    if (node.ingress_problem || node.cdn_problem) return true;
    if (node.disabled_reason) return true;
    if (
        node.traffic_limit &&
        typeof node.traffic_limit === "object" &&
        Number(node.traffic_limit.pct || 0) >= 80
    ) {
        return true;
    }
    if (node.ssl_cert && node.ssl_cert.days_left != null && Number(node.ssl_cert.days_left) < 14) {
        return true;
    }
    if (_isLastApplyFailed(node)) {
        return true;
    }
    const sys = node.system_load && typeof node.system_load === "object" ? node.system_load : null;
    if (sys) {
        const cpu = sys.cpu_percent != null ? Number(sys.cpu_percent) : 0;
        const ram = sys.ram_percent != null ? Number(sys.ram_percent) : 0;
        if (Math.max(Number.isFinite(cpu) ? cpu : 0, Number.isFinite(ram) ? ram : 0) >= 85) {
            return true;
        }
    }
    return false;
}

export function openLocationSubModal(node, onDone) {
    const inStdChecked = node.in_standard !== false;
    const inWiChecked = Boolean(node.in_white_internet);
    const baseLocName = String(node.vless_name || node.name || "").trim();
    const defaultYandexName = baseLocName ? `${baseLocName} Yandex` : "Yandex";
    const defaultTurboflareName = baseLocName ? `${baseLocName} Turboflare` : "Turboflare";
    const box = document.createElement("form");
    box.className = "field";
    box.style.gap = "12px";
    box.innerHTML = `
        ${renderCountryFlagField({ value: node.country_flag || "" })}
        <label for="locInStd" class="checkbox-row">
            <input id="locInStd" name="in_standard" type="checkbox" ${inStdChecked ? "checked" : ""}>
            <span>Входит в Стандарт</span>
        </label>
        <label for="locInWi" class="checkbox-row">
            <input id="locInWi" name="in_white_internet" type="checkbox" ${inWiChecked ? "checked" : ""}>
            <span>Входит в Белый Интернет</span>
        </label>
        <hr style="border:none; border-top:1px solid var(--border-subtle); margin:4px 0;">
        <div class="meta-text" style="font-weight:600;">Стандарт</div>
        <div class="grid-2">
            <div class="field">
                <label for="locStdName">Название</label>
                <input id="locStdName" name="vless_name" class="input" maxlength="120" value="${escapeHtml(node.vless_name || "")}" placeholder="${escapeHtml(node.name)}">
            </div>
            <div class="field">
                <label for="locStdBadge">Бейдж (до 30 симв.)</label>
                <input id="locStdBadge" name="server_description" class="input" maxlength="30" value="${escapeHtml(node.server_description || "")}" placeholder="Опционально">
            </div>
        </div>
        <div class="meta-text" style="font-weight:600;">Белый Интернет · Yandex</div>
        <div class="grid-2">
            <div class="field">
                <label for="locYanName">Название</label>
                <input id="locYanName" name="wi_yandex_name" class="input" maxlength="120" value="${escapeHtml(node.wi_yandex_name || "")}" placeholder="${escapeHtml(defaultYandexName)}">
            </div>
            <div class="field">
                <label for="locYanBadge">Бейдж (до 30 симв.)</label>
                <input id="locYanBadge" name="wi_yandex_badge" class="input" maxlength="30" value="${escapeHtml(node.wi_yandex_badge || "")}" placeholder="Опционально">
            </div>
        </div>
        <div class="meta-text" style="font-weight:600;">Белый Интернет · Turboflare</div>
        <div class="grid-2">
            <div class="field">
                <label for="locTfName">Название</label>
                <input id="locTfName" name="wi_turboflare_name" class="input" maxlength="120" value="${escapeHtml(node.wi_turboflare_name || "")}" placeholder="${escapeHtml(defaultTurboflareName)}">
            </div>
            <div class="field">
                <label for="locTfBadge">Бейдж (до 30 симв.)</label>
                <input id="locTfBadge" name="wi_turboflare_badge" class="input" maxlength="30" value="${escapeHtml(node.wi_turboflare_badge || "")}" placeholder="Опционально">
            </div>
        </div>
        <div id="locPreviewBox" class="notice-box" style="flex-direction:column; align-items:flex-start; gap:4px; font-size:12px;"></div>
        <button type="submit" class="btn btn-primary">Сохранить локацию</button>
    `;
    const previewEl = box.querySelector("#locPreviewBox");
    const refreshLocPreview = () => {
        const flagVal = String(box.querySelector("input[name='country_flag']")?.value || "").trim();
        const stdOn = Boolean(box.querySelector("input[name='in_standard']")?.checked);
        const wiOn = Boolean(box.querySelector("input[name='in_white_internet']")?.checked);
        const stdNameRaw = String(box.querySelector("input[name='vless_name']")?.value || "").trim();
        const stdName = stdNameRaw || node.name || "";
        const stdBadge = String(box.querySelector("input[name='server_description']")?.value || "").trim();
        const yanDefault = stdName ? `${stdName} Yandex` : defaultYandexName;
        const tfDefault = stdName ? `${stdName} Turboflare` : defaultTurboflareName;
        const yanName = String(box.querySelector("input[name='wi_yandex_name']")?.value || "").trim() || yanDefault;
        const yanBadge = String(box.querySelector("input[name='wi_yandex_badge']")?.value || "").trim();
        const tfName = String(box.querySelector("input[name='wi_turboflare_name']")?.value || "").trim() || tfDefault;
        const tfBadge = String(box.querySelector("input[name='wi_turboflare_badge']")?.value || "").trim();
        const lines = [];
        if (stdOn) {
            lines.push(`<div><b>Стандарт:</b> ${renderFlagHtml(flagVal, 16)} ${escapeHtml(stdName)}${stdBadge ? ` <span class="muted">(${escapeHtml(stdBadge)})</span>` : ""}</div>`);
        }
        if (wiOn) {
            lines.push(`<div><b>БИ Yandex:</b> ${renderFlagHtml(flagVal, 16)} ${escapeHtml(yanName)}${yanBadge ? ` <span class="muted">(${escapeHtml(yanBadge)})</span>` : ""}</div>`);
            lines.push(`<div><b>БИ Turboflare:</b> ${renderFlagHtml(flagVal, 16)} ${escapeHtml(tfName)}${tfBadge ? ` <span class="muted">(${escapeHtml(tfBadge)})</span>` : ""}</div>`);
        }
        if (!lines.length) {
            lines.push(`<div class="muted">Локация скрыта из всех подписок</div>`);
        }
        previewEl.innerHTML = `<div class="meta-text">Как будет выглядеть в клиенте:</div>${lines.join("")}`;
    };
    wireCountryFlagFields(box);
    box.addEventListener("input", refreshLocPreview);
    box.addEventListener("change", refreshLocPreview);
    refreshLocPreview();
    const close = openModal(`${node.name} (#${node.id})`, box);
    box.addEventListener("submit", async (e) => {
        e.preventDefault();
        const fd = new FormData(box);
        const btn = box.querySelector("button[type='submit']");
        await withButtonLoading(btn, "Сохранение...", async () => {
            try {
                const res = await api.patchNode(node.id, {
                    country_flag: String(fd.get("country_flag") || "").trim(),
                    in_standard: Boolean(box.querySelector("input[name='in_standard']")?.checked),
                    in_white_internet: Boolean(box.querySelector("input[name='in_white_internet']")?.checked),
                    vless_name: String(fd.get("vless_name") || "").trim(),
                    server_description: String(fd.get("server_description") || "").trim(),
                    wi_yandex_name: String(fd.get("wi_yandex_name") || "").trim(),
                    wi_yandex_badge: String(fd.get("wi_yandex_badge") || "").trim(),
                    wi_turboflare_name: String(fd.get("wi_turboflare_name") || "").trim(),
                    wi_turboflare_badge: String(fd.get("wi_turboflare_badge") || "").trim(),
                });
                if (res && res.node && typeof res.node === "object") {
                    Object.assign(node, res.node);
                }
                showToast("Локация обновлена");
                close();
                if (typeof onDone === "function") {
                    await onDone(res?.node || node);
                }
            } catch (err) {
                showToast(err.message || "Ошибка обновления локации", "error");
            }
        });
    });
}

function _prefersReducedMotion() {
    return window.matchMedia && window.matchMedia("(prefers-reduced-motion: reduce)").matches;
}

function _detectActiveBiCdns(nodes) {
    const ruHubs = (nodes || []).filter((n) => n.role === "ru_hub" && n.is_active);
    const cdns = new Set();
    ruHubs.forEach((hub) => {
        const cdnDomains = hub.cdn_domains && typeof hub.cdn_domains === "object" ? hub.cdn_domains : {};
        if (cdnDomains.cdn_yandex || cdnDomains.yandex || hub.cdn_domain) {
            cdns.add("cdn_yandex");
        }
        if (cdnDomains.cdn_turboflare || cdnDomains.turboflare) {
            cdns.add("cdn_turboflare");
        }
        const xlocs = Array.isArray(hub.xhttp_locations) ? hub.xhttp_locations : [];
        xlocs.forEach((loc) => {
            if (!loc || typeof loc !== "object") return;
            const hint = String(loc.cdn || loc.cdn_type || "").trim().toLowerCase();
            if (hint === "cdn_turboflare") cdns.add("cdn_turboflare");
            else if (hint) cdns.add("cdn_yandex");
        });
    });
    if (!cdns.size) {
        cdns.add("cdn_yandex");
        cdns.add("cdn_turboflare");
    }
    return ["cdn_yandex", "cdn_turboflare"].filter((c) => cdns.has(c));
}

function _formatBiRouteMeta(node, cdnType, settings) {
    const isTf = cdnType === "cdn_turboflare";
    const mode = String(settings.cdn_label_mode || "name");
    const cdnLabel = (
        isTf
            ? String(settings.cdn_turboflare_label || "Turboflare")
            : String(settings.cdn_yandex_label || "Yandex")
    ).trim() || (isTf ? "Turboflare" : "Yandex");

    const baseName = String(node.vless_name || node.name || "").trim();
    const customName = String(
        isTf ? (node.wi_turboflare_name || "") : (node.wi_yandex_name || "")
    ).trim();
    let title = customName || baseName;
    if (!customName && mode === "name" && cdnLabel) {
        title = title ? `${title} ${cdnLabel}`.trim() : cdnLabel;
    }

    const customBadge = String(
        isTf ? (node.wi_turboflare_badge || "") : (node.wi_yandex_badge || "")
    ).trim();
    let badge = customBadge;
    if (!badge && mode === "badge" && cdnLabel) {
        badge = cdnLabel;
    }

    return {
        title: title || node.name || `#${node.id}`,
        badge: badge.slice(0, 30),
        tierLabel: `БИ · ${cdnLabel}`,
        tierClass: "chip-wi",
    };
}

function _buildSubscriptionRouteItems(nodes, savedOrder, draftOrder, settings) {
    const exitNodes = (nodes || [])
        .filter((n) => n.role === "exit_node")
        .slice()
        .sort((a, b) => Number(a.id || 0) - Number(b.id || 0));
    const biCdns = _detectActiveBiCdns(nodes);
    const itemsMap = new Map();
    const naturalKeys = [];

    // Collect standard routes first, then BI routes by CDN to match default feed order
    exitNodes.forEach((node) => {
        if (node.in_standard === false) return;
        const key = `exit:${node.id}:standard`;
        const flag = node.country_flag || node.location_code || "";
        itemsMap.set(key, {
            key,
            node,
            contour: "standard",
            cdn: null,
            flag,
            title: String(node.vless_name || node.name || `#${node.id}`).trim(),
            badge: String(node.server_description || "").trim().slice(0, 30),
            tierLabel: "Стандарт",
            tierClass: "chip-standard",
        });
        naturalKeys.push(key);
    });

    biCdns.forEach((cdn) => {
        exitNodes.forEach((node) => {
            if (!node.in_white_internet) return;
            const key = `exit:${node.id}:${cdn}`;
            const flag = node.country_flag || node.location_code || "";
            const meta = _formatBiRouteMeta(node, cdn, settings);
            itemsMap.set(key, {
                key,
                node,
                contour: "bi",
                cdn,
                flag,
                title: meta.title,
                badge: meta.badge,
                tierLabel: meta.tierLabel,
                tierClass: meta.tierClass,
            });
            naturalKeys.push(key);
        });
    });

    const normalizeOrder = (src) => {
        const list = Array.isArray(src) ? src : [];
        const kept = [];
        const seen = new Set();
        list.forEach((k) => {
            if (itemsMap.has(k) && !seen.has(k)) {
                seen.add(k);
                kept.push(k);
            }
        });
        naturalKeys.forEach((k) => {
            if (!seen.has(k)) {
                seen.add(k);
                kept.push(k);
            }
        });
        return kept;
    };

    const normalizedSaved = normalizeOrder(savedOrder);
    const activeOrder = draftOrder ? normalizeOrder(draftOrder) : [...normalizedSaved];
    const hiddenNodes = exitNodes.filter(
        (n) => n.in_standard === false && !n.in_white_internet
    );
    return { itemsMap, activeOrder, normalizedSaved, hiddenNodes };
}

function _moveNodeAtomically(container, node, referenceNode) {
    if (typeof container.moveBefore === "function") {
        container.moveBefore(node, referenceNode);
    } else if (referenceNode) {
        referenceNode.before(node);
    } else {
        container.append(node);
    }
}

function _flipAnimateOrder(container, mutateDomFn) {
    const children = [...container.children];
    const prevRects = new Map(
        children.map((el) => {
            if (typeof el.getAnimations === "function") {
                el.getAnimations().forEach((anim) => anim.finish());
            }
            return [el, el.getBoundingClientRect()];
        })
    );
    mutateDomFn();
    if (_prefersReducedMotion()) return;
    [...container.children].forEach((el) => {
        const prev = prevRects.get(el);
        if (!prev) return;
        const dy = prev.top - el.getBoundingClientRect().top;
        if (dy !== 0 && typeof el.animate === "function") {
            el.animate(
                [{ transform: `translateY(${dy}px)` }, { transform: "translateY(0px)" }],
                { duration: 200, easing: "cubic-bezier(0.22, 1, 0.36, 1)" }
            );
        }
    });
}

export async function renderSubscriptionSettingsView(body, state = null, onReloadNodes = null) {
    const reqId = ++_subSettingsReqId;
    if (_subViewAbortCtrl) {
        _subViewAbortCtrl.abort();
        _subViewAbortCtrl = null;
    }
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

    let current = (incyResult.value && incyResult.value.settings) || {};
    let savedOrder = [];
    if (orderResult.status === "fulfilled") {
        savedOrder = Array.isArray(orderResult.value?.order) ? [...orderResult.value.order] : [];
    } else {
        const orderErr = orderResult.reason;
        if (orderErr && orderErr.code === "init_data_expired") return;
        showToast("Не удалось загрузить сохранённый порядок серверов", "error");
    }
    let draftOrder = null;

    const getAllNodes = () => (state && Array.isArray(state.nodes) ? state.nodes : []);

    body.innerHTML = `
        <section class="card">
            <h2 class="card-title">Оформление подписки (INCY / Happ)</h2>
            <div class="notice-box" style="flex-direction:column; align-items:flex-start; gap:4px; font-size:12px;">
                <strong>Пример карточки в INCY / Happ:</strong>
                <span><b>\u2726 Just1k</b> <span class="muted">(Profile-Title, автообновление 6 ч)</span></span>
                <span><span class="mono">Стандарт: 6 дн. • ∞ • устр. 1/2</span><br><span class="mono" style="display:inline-block; padding-left:16px;">Белый интернет: 29 дн. • 0/50 ГБ • устр. 1/1</span> <span class="muted">(Announce)</span></span>
                <span>Кнопки: <b>Поддержка</b> (Support-Url) • <b>Канал / Бот</b> (Announce-Url)</span>
            </div>
            <form id="subSettingsForm" class="field" style="gap:12px;">
                <div class="grid-2">
                    <div class="field">
                        <label for="subProfileTitle">Название (Profile-Title)</label>
                        <input id="subProfileTitle" name="profile_title" class="input" maxlength="120" value="${escapeHtml(current.profile_title || "")}" placeholder="\u2726 Just1k">
                    </div>
                    <div class="field">
                        <label for="subUpdateInterval">Автообновление (часы)</label>
                        <input id="subUpdateInterval" name="profile_update_interval" class="input tabular" type="number" min="1" max="720" step="1" required value="${escapeHtml(String(current.profile_update_interval || 6))}">
                    </div>
                </div>
                <label for="subShowDevices" class="checkbox-row">
                    <input id="subShowDevices" name="profile_show_devices" type="checkbox" ${current.profile_show_devices ? "checked" : ""}>
                    <span>Показывать счётчик устройств в Announce (при пустом поле Announce)</span>
                </label>
                <div class="field">
                    <label for="subAnnounce">Баннер / Анонс (Announce)</label>
                    <textarea id="subAnnounce" name="announce" class="textarea" maxlength="300" style="min-height:64px;" placeholder="Оставьте пустым для авто-статуса в 2 строки (дни + ГБ)">${escapeHtml(current.announce || "")}</textarea>
                    <div class="meta-text">Жёлтая плашка сверху. Пусто = авто-сводка по срокам и ГБ обоих тарифов.</div>
                </div>
                <div class="field">
                    <label for="subAnnounceUrl">Ссылка анонса (Announce-Url)</label>
                    <input id="subAnnounceUrl" name="announce_url" class="input" maxlength="500" value="${escapeHtml(current.announce_url || "")}" placeholder="https://t.me/...">
                </div>
                <div class="grid-2">
                    <div class="field">
                        <label for="subSupportUrl">Support-Url (кнопка «Поддержка»)</label>
                        <input id="subSupportUrl" name="support_url" class="input" maxlength="500" value="${escapeHtml(current.support_url || "")}" placeholder="По умолчанию из настроек бота">
                    </div>
                    <div class="field">
                        <label for="subWebPageUrl">Profile-Web-Page-Url (сайт/бот)</label>
                        <input id="subWebPageUrl" name="web_page_url" class="input" maxlength="500" value="${escapeHtml(current.web_page_url || "")}" placeholder="По умолчанию ссылка на бота">
                    </div>
                </div>

                <div class="grid-3">
                    <div class="field">
                        <label for="subCdnLabelMode">Подписи маршрутов</label>
                        <select id="subCdnLabelMode" name="cdn_label_mode" class="input">
                            <option value="name" ${(current.cdn_label_mode || "name") === "name" ? "selected" : ""}>В названии (name)</option>
                            <option value="badge" ${current.cdn_label_mode === "badge" ? "selected" : ""}>В бейдже (badge)</option>
                            <option value="none" ${current.cdn_label_mode === "none" ? "selected" : ""}>Скрыть (none)</option>
                        </select>
                    </div>
                    <div class="field">
                        <label for="subCdnYandexLabel">Метка канала Y</label>
                        <input id="subCdnYandexLabel" name="cdn_yandex_label" class="input" maxlength="32" value="${escapeHtml(current.cdn_yandex_label || "Yandex")}" placeholder="Yandex">
                    </div>
                    <div class="field">
                        <label for="subCdnTurboflareLabel">Метка канала T</label>
                        <input id="subCdnTurboflareLabel" name="cdn_turboflare_label" class="input" maxlength="32" value="${escapeHtml(current.cdn_turboflare_label || "Turboflare")}" placeholder="Turboflare">
                    </div>
                </div>

                <hr style="border:none; border-top:1px solid var(--border-subtle); margin:4px 0;">
                <div class="grid-2">
                    <div class="field">
                        <label for="subAutoMode">Карточка «Авто» (INCY / Happ)</label>
                        <select id="subAutoMode" name="auto_mode" class="input">
                            <option value="off" ${(current.auto_mode || "off") === "off" ? "selected" : ""}>Выключена (обычный список)</option>
                            <option value="admins" ${current.auto_mode === "admins" ? "selected" : ""}>Только админам (тест)</option>
                            <option value="all" ${current.auto_mode === "all" ? "selected" : ""}>Всем пользователям</option>
                        </select>
                        <div class="meta-text">Объединяет активные RU-хабы в одну кнопку «⚡ Авто» с приоритетом резервного узла.</div>
                    </div>
                    <div class="field">
                        <label for="subAutoPingUrl">URL проверки «Авто» (generate_204)</label>
                        <input id="subAutoPingUrl" name="auto_ping_url" class="input mono" maxlength="300" value="${escapeHtml(current.auto_ping_url || "https://www.gstatic.com/generate_204")}" placeholder="https://www.gstatic.com/generate_204">
                        <div class="meta-text">Запрос идёт внутри туннеля каждые 45с (sampling: 1).</div>
                    </div>
                </div>

                <button type="submit" class="btn btn-primary">Сохранить настройки</button>
            </form>
        </section>

        <section class="card" aria-labelledby="subOrderCardTitle">
            <div class="row">
                <h2 id="subOrderCardTitle" class="card-title">Сервера в подписке</h2>
                <span id="subOrderTotalChip" class="chip chip-muted tabular">0 поз.</span>
            </div>
            <div class="meta-text">Тап по строке — настройка локации, ручка слева — перетаскивание или сдвиг</div>
            <div class="sub-order-presets-row" role="group" aria-label="Быстрые шаблоны сортировки">
                <span class="meta-text">Собрать:</span>
                <button type="button" class="pill-btn" data-sub-preset="std_first">Стандарт, затем БИ</button>
                <button type="button" class="pill-btn" data-sub-preset="bi_first">БИ, затем Стандарт</button>
                <button type="button" class="pill-btn" data-sub-preset="by_country">По странам</button>
            </div>
            <p id="subOrderLiveStatus" role="status" class="visually-hidden" aria-live="polite"></p>
            <div id="subOrderList" class="sub-order-list" role="list" aria-label="Порядок серверов в подписке"></div>
            <div id="subHiddenNodesBlock" class="sub-hidden-nodes-block" hidden></div>
            <div id="subOrderSaveBar" class="sub-save-bar" hidden>
                <span class="sub-save-bar-status">Порядок изменён</span>
                <div class="sub-save-bar-actions">
                    <button id="subOrderResetBtn" type="button" class="btn btn-sm">Сбросить</button>
                    <button id="subOrderSaveBtn" type="button" class="btn btn-sm btn-primary">Сохранить порядок</button>
                </div>
            </div>
        </section>
    `;

    const abortCtrl = new AbortController();
    _subViewAbortCtrl = abortCtrl;
    const { signal } = abortCtrl;

    const orderListEl = body.querySelector("#subOrderList");
    const hiddenNodesEl = body.querySelector("#subHiddenNodesBlock");
    const saveBarEl = body.querySelector("#subOrderSaveBar");
    const saveOrderBtn = body.querySelector("#subOrderSaveBtn");
    const resetOrderBtn = body.querySelector("#subOrderResetBtn");
    const totalChipEl = body.querySelector("#subOrderTotalChip");
    const liveStatusEl = body.querySelector("#subOrderLiveStatus");

    const moveMenuEl = document.createElement("div");
    moveMenuEl.id = "subOrderMoveMenu";
    moveMenuEl.className = "sub-move-menu";
    moveMenuEl.setAttribute("role", "menu");
    moveMenuEl.hidden = true;
    moveMenuEl.innerHTML = `
        <button type="button" class="sub-move-menu-btn" data-sub-menu-move="top">В начало списка</button>
        <button type="button" class="sub-move-menu-btn" data-sub-menu-move="up">Поднять выше</button>
        <button type="button" class="sub-move-menu-btn" data-sub-menu-move="down">Опустить ниже</button>
        <button type="button" class="sub-move-menu-btn" data-sub-menu-move="bottom">В конец списка</button>
    `;
    document.body.appendChild(moveMenuEl);

    let currentItemsMap = new Map();
    let baselineOrder = [];
    let activeDrag = null;
    let autoScrollRaf = null;
    let announceTimer = null;
    let menuTargetRow = null;
    let menuTriggerHandle = null;
    let menuHideTimer = null;

    const getOrderRows = () => [...orderListEl.children].filter((el) => el.dataset && el.dataset.key);
    const getCurrentKeys = () => getOrderRows().map((el) => el.dataset.key);
    const isOrderDirty = () => {
        const cur = getCurrentKeys();
        return (
            cur.length !== baselineOrder.length ||
            cur.some((k, idx) => k !== baselineOrder[idx])
        );
    };

    const syncPositionsAndControls = () => {
        const rows = getOrderRows();
        rows.forEach((row, idx) => {
            const posEl = row.querySelector(".sub-order-pos");
            if (posEl) posEl.textContent = String(idx + 1);
        });
        const dirty = isOrderDirty();
        draftOrder = dirty ? getCurrentKeys() : null;
        saveBarEl.hidden = !dirty;
        totalChipEl.textContent = `${rows.length} поз.`;
        body.querySelectorAll("[data-sub-preset]").forEach((btn) => {
            btn.disabled = rows.length < 2;
        });
    };

    const announce = (text) => {
        clearTimeout(announceTimer);
        liveStatusEl.textContent = "";
        announceTimer = setTimeout(() => {
            if (liveStatusEl.isConnected) liveStatusEl.textContent = text;
        }, 60);
    };

    const moveRowToIndex = (row, targetIdx, { animate = true } = {}) => {
        const rows = getOrderRows();
        const idx = rows.indexOf(row);
        const clamped = Math.max(0, Math.min(rows.length - 1, targetIdx));
        if (idx < 0 || clamped === idx) return false;
        const refNode = clamped < idx ? rows[clamped] : rows[clamped].nextElementSibling;
        if (animate) {
            _flipAnimateOrder(orderListEl, () => _moveNodeAtomically(orderListEl, row, refNode));
        } else {
            _moveNodeAtomically(orderListEl, row, refNode);
        }
        syncPositionsAndControls();
        row.scrollIntoView({ block: "nearest", inline: "nearest" });
        const item = currentItemsMap.get(row.dataset.key);
        announce(`${item ? item.title : "Сервер"} на позиции ${clamped + 1}`);
        return true;
    };

    const closeMoveMenu = ({ restoreFocus = false } = {}) => {
        clearTimeout(menuHideTimer);
        const handleToFocus = restoreFocus ? menuTriggerHandle : null;
        moveMenuEl.classList.remove("is-open");
        menuTargetRow = null;
        menuTriggerHandle = null;
        if (handleToFocus && handleToFocus.isConnected) {
            handleToFocus.focus({ preventScroll: true });
        }
        menuHideTimer = setTimeout(() => {
            if (!moveMenuEl.classList.contains("is-open")) moveMenuEl.hidden = true;
        }, 160);
    };

    const openMoveMenu = (handle, row) => {
        clearTimeout(menuHideTimer);
        const rows = getOrderRows();
        const idx = rows.indexOf(row);
        menuTargetRow = row;
        menuTriggerHandle = handle;
        moveMenuEl.querySelector('[data-sub-menu-move="top"]').disabled = idx === 0;
        moveMenuEl.querySelector('[data-sub-menu-move="up"]').disabled = idx === 0;
        moveMenuEl.querySelector('[data-sub-menu-move="down"]').disabled = idx === rows.length - 1;
        moveMenuEl.querySelector('[data-sub-menu-move="bottom"]').disabled = idx === rows.length - 1;
        moveMenuEl.hidden = false;
        const rect = handle.getBoundingClientRect();
        const menuRect = moveMenuEl.getBoundingClientRect();
        moveMenuEl.style.left = `${Math.min(rect.left, Math.max(8, window.innerWidth - menuRect.width - 8))}px`;
        moveMenuEl.style.top = `${Math.min(rect.bottom + 4, Math.max(8, window.innerHeight - menuRect.height - 8))}px`;
        requestAnimationFrame(() => {
            if (!orderListEl.isConnected) return;
            moveMenuEl.classList.add("is-open");
            const firstEnabled = [...moveMenuEl.querySelectorAll(".sub-move-menu-btn")].find((b) => !b.disabled);
            firstEnabled?.focus({ preventScroll: true });
        });
    };

    moveMenuEl.addEventListener("keydown", (e) => {
        const btns = [...moveMenuEl.querySelectorAll(".sub-move-menu-btn")].filter((b) => !b.disabled);
        if (!btns.length) return;
        const curIdx = btns.indexOf(document.activeElement);
        if (e.key === "ArrowDown") {
            e.preventDefault();
            btns[(curIdx + 1) % btns.length].focus({ preventScroll: true });
        } else if (e.key === "ArrowUp") {
            e.preventDefault();
            btns[(curIdx - 1 + btns.length) % btns.length].focus({ preventScroll: true });
        } else if (e.key === "Tab" || e.key === "Escape") {
            e.preventDefault();
            closeMoveMenu({ restoreFocus: e.key === "Escape" });
        }
    }, { signal });

    moveMenuEl.addEventListener("click", (e) => {
        const btn = e.target.closest("[data-sub-menu-move]");
        if (!btn || !menuTargetRow || !orderListEl.contains(menuTargetRow)) return;
        const rows = getOrderRows();
        const idx = rows.indexOf(menuTargetRow);
        const action = btn.dataset.subMenuMove;
        if (action === "top") moveRowToIndex(menuTargetRow, 0);
        else if (action === "up") moveRowToIndex(menuTargetRow, idx - 1);
        else if (action === "down") moveRowToIndex(menuTargetRow, idx + 1);
        else if (action === "bottom") moveRowToIndex(menuTargetRow, rows.length - 1);
        closeMoveMenu({ restoreFocus: true });
    }, { signal });

    document.addEventListener("pointerdown", (e) => {
        if (!orderListEl.isConnected) {
            abortCtrl.abort();
            moveMenuEl.remove();
            return;
        }
        if (!moveMenuEl.hidden && !moveMenuEl.contains(e.target) && !e.target.closest(".sub-drag-handle")) {
            closeMoveMenu();
        }
    }, { signal });

    const DRAG_THRESHOLD_PX = 5;
    const computeDropReferenceByLayout = (clientY) => {
        const listRect = orderListEl.getBoundingClientRect();
        const pointerInListY = clientY - listRect.top - orderListEl.clientTop;
        const rows = getOrderRows().filter((el) => el !== activeDrag.row);
        for (const sibling of rows) {
            if (pointerInListY < sibling.offsetTop + sibling.offsetHeight / 2) {
                return sibling;
            }
        }
        return null;
    };

    const updateDropMarker = (refNode) => {
        const rows = getOrderRows();
        const dragged = activeDrag.row;
        if (refNode === dragged || refNode === dragged.nextElementSibling) {
            orderListEl.removeAttribute("data-drop");
            return;
        }
        const listRect = orderListEl.getBoundingClientRect();
        let markerY;
        if (refNode) {
            const prev = refNode.previousElementSibling === dragged
                ? dragged.previousElementSibling
                : refNode.previousElementSibling;
            const refRect = refNode.getBoundingClientRect();
            markerY = prev
                ? (prev.getBoundingClientRect().bottom + refRect.top) / 2
                : refRect.top - 4;
        } else {
            const last = rows[rows.length - 1] === dragged
                ? dragged.previousElementSibling
                : rows[rows.length - 1];
            markerY = last ? last.getBoundingClientRect().bottom + 4 : listRect.bottom;
        }
        orderListEl.setAttribute("data-drop", "");
        orderListEl.style.setProperty("--drop-x", `${listRect.left + 8}px`);
        orderListEl.style.setProperty("--drop-w", `${Math.max(40, listRect.width - 16)}px`);
        orderListEl.style.setProperty("--drop-y", `${markerY}px`);
    };

    const stopAutoScroll = () => {
        if (autoScrollRaf !== null) {
            cancelAnimationFrame(autoScrollRaf);
            autoScrollRaf = null;
        }
    };

    const tickAutoScroll = () => {
        if (!activeDrag || !activeDrag.started || !orderListEl.isConnected) {
            autoScrollRaf = null;
            return;
        }
        const zone = 56;
        const y = activeDrag.lastY;
        const vh = window.innerHeight;
        let delta = 0;
        if (y < zone) delta = -Math.ceil(((zone - y) / zone) * 10);
        else if (y > vh - zone) delta = Math.ceil(((y - (vh - zone)) / zone) * 10);
        if (delta !== 0) {
            window.scrollBy(0, delta);
            const scrollDelta = window.scrollY - activeDrag.startScrollY;
            activeDrag.row.style.transform = `translateY(${activeDrag.lastY - activeDrag.startY + scrollDelta}px) scale(1.01)`;
            activeDrag.refNode = computeDropReferenceByLayout(activeDrag.lastY);
            updateDropMarker(activeDrag.refNode);
        }
        autoScrollRaf = requestAnimationFrame(tickAutoScroll);
    };

    const endPointerDrag = (commit) => {
        if (!activeDrag) return;
        const { row, handle, started, startY, lastY, startScrollY, refNode, pointerId } = activeDrag;
        activeDrag = null;
        stopAutoScroll();
        document.body.classList.remove("is-reordering");
        orderListEl.removeAttribute("data-drop");
        row.classList.remove("is-dragging");
        if (handle.hasPointerCapture && handle.hasPointerCapture(pointerId)) {
            handle.releasePointerCapture(pointerId);
        }
        if (!started) {
            if (commit) openMoveMenu(handle, row);
            return;
        }
        const movedY = lastY - startY + (window.scrollY - startScrollY);
        const currentRect = row.getBoundingClientRect();
        row.style.transform = "";
        if (commit && refNode !== row && refNode !== row.nextElementSibling) {
            const prevRects = new Map(getOrderRows().map((el) => [el, el.getBoundingClientRect()]));
            _moveNodeAtomically(orderListEl, row, refNode);
            syncPositionsAndControls();
            if (!_prefersReducedMotion()) {
                getOrderRows().forEach((el) => {
                    const prev = el === row ? currentRect : prevRects.get(el);
                    if (!prev) return;
                    const dy = prev.top - el.getBoundingClientRect().top;
                    if (dy !== 0 && typeof el.animate === "function") {
                        el.animate(
                            [{ transform: `translateY(${dy}px)` }, { transform: "translateY(0px)" }],
                            { duration: 200, easing: "cubic-bezier(0.22, 1, 0.36, 1)" }
                        );
                    }
                });
            }
        } else if (!_prefersReducedMotion() && Math.abs(movedY) > 1 && typeof row.animate === "function") {
            row.animate(
                [{ transform: `translateY(${movedY}px)` }, { transform: "translateY(0px)" }],
                { duration: 180, easing: "cubic-bezier(0.22, 1, 0.36, 1)" }
            );
        }
    };

    window.addEventListener("keydown", (e) => {
        if (e.key === "Escape") {
            if (activeDrag) {
                e.preventDefault();
                endPointerDrag(false);
                announce("Перетаскивание отменено");
            } else if (!moveMenuEl.hidden) {
                e.preventDefault();
                closeMoveMenu({ restoreFocus: true });
            }
        }
    }, { signal });

    const buildOrderRow = (item) => {
        const row = document.createElement("div");
        row.className = `sub-order-item${item.node.is_active ? "" : " is-disabled-node"}`;
        row.setAttribute("role", "listitem");
        row.dataset.key = item.key;

        const handleBtn = document.createElement("button");
        handleBtn.type = "button";
        handleBtn.className = "sub-drag-handle";
        handleBtn.setAttribute("aria-label", `Переместить ${item.title} (${item.tierLabel})`);
        handleBtn.setAttribute("aria-pressed", "false");
        handleBtn.innerHTML = _DRAG_ICON;

        const editBtn = document.createElement("button");
        editBtn.type = "button";
        editBtn.className = "sub-order-edit-btn";
        editBtn.setAttribute("aria-label", `Настроить локацию ${item.title}`);
        editBtn.innerHTML = `
            <span class="sub-order-main-col">
                <span class="sub-order-title-group">
                    <span class="sub-order-pos">1</span>
                    ${renderFlagHtml(item.flag, 18)}
                    <span class="sub-order-title">${escapeHtml(item.title)}</span>
                </span>
                <span class="sub-order-meta">
                    <span class="chip ${item.tierClass}">${escapeHtml(item.tierLabel)}</span>
                    ${!item.node.is_active ? `<span class="chip chip-warn">Выкл</span>` : ""}
                    ${item.badge ? `<span class="sub-order-badge-note" title="${escapeHtml(item.badge)}">${escapeHtml(item.badge)}</span>` : ""}
                </span>
                <span class="sub-order-kbd-hint" aria-hidden="true">Space — захватить · ↑↓ — сдвиг · Esc — отмена</span>
            </span>
            <span class="sub-order-chevron" aria-hidden="true">${_CHEVRON_ICON}</span>
        `;
        editBtn.addEventListener("click", () => openLocationSubModal(item.node, handleLocationSaved));

        handleBtn.addEventListener("pointerdown", (e) => {
            if (e.button !== 0 || activeDrag) return;
            e.preventDefault();
            closeMoveMenu();
            handleBtn.setPointerCapture(e.pointerId);
            activeDrag = {
                pointerId: e.pointerId,
                row,
                handle: handleBtn,
                started: false,
                startX: e.clientX,
                startY: e.clientY,
                lastY: e.clientY,
                startScrollY: window.scrollY,
                refNode: row.nextElementSibling,
            };
        });
        handleBtn.addEventListener("pointermove", (e) => {
            if (!activeDrag || e.pointerId !== activeDrag.pointerId) return;
            activeDrag.lastY = e.clientY;
            if (!activeDrag.started) {
                if (Math.hypot(e.clientX - activeDrag.startX, e.clientY - activeDrag.startY) < DRAG_THRESHOLD_PX) return;
                activeDrag.started = true;
                document.body.classList.add("is-reordering");
                row.classList.add("is-dragging");
                autoScrollRaf = requestAnimationFrame(tickAutoScroll);
            }
            const dy = e.clientY - activeDrag.startY + (window.scrollY - activeDrag.startScrollY);
            activeDrag.row.style.transform = `translateY(${dy}px) scale(1.01)`;
            activeDrag.refNode = computeDropReferenceByLayout(e.clientY);
            updateDropMarker(activeDrag.refNode);
        });
        handleBtn.addEventListener("pointerup", (e) => {
            if (activeDrag && e.pointerId === activeDrag.pointerId) endPointerDrag(true);
        });
        handleBtn.addEventListener("pointercancel", (e) => {
            if (activeDrag && e.pointerId === activeDrag.pointerId) endPointerDrag(false);
        });
        handleBtn.addEventListener("lostpointercapture", (e) => {
            if (activeDrag && e.pointerId === activeDrag.pointerId) endPointerDrag(false);
        });

        let grabbed = false;
        let originRef = null;
        const setGrabbed = (val) => {
            grabbed = val;
            handleBtn.setAttribute("aria-pressed", val ? "true" : "false");
            const hint = row.querySelector(".sub-order-kbd-hint");
            if (hint) {
                hint.textContent = val
                    ? "↑↓ — переместить · Space — поставить · Esc — отмена"
                    : "Space — захватить · ↑↓ — сдвиг · Esc — отмена";
            }
        };
        handleBtn.addEventListener("keydown", (e) => {
            if (e.key === " " || e.key === "Enter") {
                e.preventDefault();
                if (!grabbed) {
                    originRef = row.nextElementSibling;
                    setGrabbed(true);
                    announce(`${item.title} захвачен`);
                } else {
                    setGrabbed(false);
                    announce(`Позиция ${getOrderRows().indexOf(row) + 1} зафиксирована`);
                }
                return;
            }
            if (!grabbed) return;
            if (e.key === "ArrowUp") {
                e.preventDefault();
                moveRowToIndex(row, getOrderRows().indexOf(row) - 1, { animate: false });
                handleBtn.focus({ preventScroll: true });
            } else if (e.key === "ArrowDown") {
                e.preventDefault();
                moveRowToIndex(row, getOrderRows().indexOf(row) + 1, { animate: false });
                handleBtn.focus({ preventScroll: true });
            } else if (e.key === "Escape") {
                e.preventDefault();
                _moveNodeAtomically(orderListEl, row, originRef);
                syncPositionsAndControls();
                setGrabbed(false);
                handleBtn.focus({ preventScroll: true });
                announce("Перемещение отменено");
            }
        });
        handleBtn.addEventListener("blur", () => {
            if (grabbed) setGrabbed(false);
        });

        row.append(handleBtn, editBtn);
        return row;
    };

    const renderOrderSection = () => {
        if (!orderListEl.isConnected) return;
        closeMoveMenu();
        const { itemsMap, activeOrder, normalizedSaved, hiddenNodes } = _buildSubscriptionRouteItems(
            getAllNodes(),
            savedOrder,
            draftOrder,
            current
        );
        currentItemsMap = itemsMap;
        baselineOrder = normalizedSaved;
        orderListEl.innerHTML = "";
        if (!activeOrder.length) {
            orderListEl.innerHTML = `<div class="muted" style="text-align:center; padding:16px;">Нет маршрутов для подписки. Включите Стандарт или БИ в настройках локации (или добавьте exit-ноду во вкладке «Ноды»).</div>`;
        } else {
            activeOrder.forEach((key) => {
                const item = itemsMap.get(key);
                if (item) orderListEl.appendChild(buildOrderRow(item));
            });
        }

        if (hiddenNodes.length) {
            hiddenNodesEl.hidden = false;
            hiddenNodesEl.innerHTML = `<div class="meta-text">Отключены в обоих тарифах</div>`;
            hiddenNodes.forEach((node) => {
                const btn = document.createElement("button");
                btn.type = "button";
                btn.className = "sub-hidden-node-row";
                btn.innerHTML = `
                    <span style="display:flex; align-items:center; gap:8px; min-width:0;">
                        ${renderFlagHtml(node.country_flag || node.location_code || "", 18)}
                        <span style="font-weight:600; color:var(--text-primary);">${escapeHtml(node.vless_name || node.name)}</span>
                        <span class="chip chip-muted" style="padding:2px 8px; font-size:11px;">Скрыта</span>
                    </span>
                    <span class="sub-order-chevron" aria-hidden="true">${_CHEVRON_ICON}</span>
                `;
                btn.addEventListener("click", () => openLocationSubModal(node, handleLocationSaved));
                hiddenNodesEl.appendChild(btn);
            });
        } else {
            hiddenNodesEl.hidden = true;
            hiddenNodesEl.innerHTML = "";
        }

        syncPositionsAndControls();
    };

    async function handleLocationSaved() {
        // Re-render only the server order card so unsaved edits in #subSettingsForm stay intact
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

    const applySortedOrder = (newKeys) => {
        const rowByKey = new Map(getOrderRows().map((el) => [el.dataset.key, el]));
        _flipAnimateOrder(orderListEl, () => {
            newKeys.forEach((k) => {
                const row = rowByKey.get(k);
                if (row) _moveNodeAtomically(orderListEl, row, null);
            });
        });
        syncPositionsAndControls();
    };

    body.querySelectorAll("[data-sub-preset]").forEach((btn) => {
        btn.addEventListener("click", () => {
            const cur = getCurrentKeys().map((k) => currentItemsMap.get(k)).filter(Boolean);
            const preset = btn.dataset.subPreset;
            const rankByPreset = (item) => {
                if (preset === "std_first") {
                    return item.contour === "standard" ? 0 : item.cdn === "cdn_yandex" ? 1 : 2;
                }
                if (preset === "bi_first") {
                    return item.cdn === "cdn_yandex" ? 0 : item.cdn === "cdn_turboflare" ? 1 : 2;
                }
                return item.contour === "standard" ? 0 : item.cdn === "cdn_yandex" ? 1 : 2;
            };
            const sorted = [...cur].sort((a, b) => {
                if (preset === "by_country") {
                    return Number(a.node.id) - Number(b.node.id) || rankByPreset(a) - rankByPreset(b);
                }
                return rankByPreset(a) - rankByPreset(b) || Number(a.node.id) - Number(b.node.id);
            });
            applySortedOrder(sorted.map((x) => x.key));
        });
    });

    saveOrderBtn.addEventListener("click", async () => {
        const orderToSave = getCurrentKeys();
        await withButtonLoading(saveOrderBtn, "Сохранение...", async () => {
            try {
                const res = await api.updateSubscriptionOrder(orderToSave);
                savedOrder = Array.isArray(res?.order) ? [...res.order] : [...orderToSave];
                draftOrder = null;
                renderOrderSection();
                showToast("Порядок серверов сохранён");
            } catch (err) {
                showToast((err && err.message) || "Ошибка сохранения порядка", "error");
            }
        });
    });

    resetOrderBtn.addEventListener("click", () => {
        draftOrder = null;
        applySortedOrder(baselineOrder);
        showToast("Изменения порядка сброшены");
    });

    renderOrderSection();

    const form = body.querySelector("#subSettingsForm");
    form.addEventListener("submit", async (e) => {
        e.preventDefault();
        const fd = new FormData(form);
        const intervalInput = form.querySelector("#subUpdateInterval");
        const rawInterval = String(fd.get("profile_update_interval") ?? "").trim();
        if (!/^\d+$/.test(rawInterval)) {
            showToast("Интервал автообновления должен быть целым числом от 1 до 720 часов", "error");
            intervalInput?.focus();
            return;
        }
        const intervalVal = Number(rawInterval);
        if (!Number.isInteger(intervalVal) || intervalVal < 1 || intervalVal > 720) {
            showToast("Интервал автообновления должен быть от 1 до 720 часов", "error");
            intervalInput?.focus();
            return;
        }
        const payload = {
            profile_title: String(fd.get("profile_title") || "").trim(),
            profile_update_interval: intervalVal,
            profile_show_devices: Boolean(fd.get("profile_show_devices")),
            announce: String(fd.get("announce") || "").trim(),
            announce_url: String(fd.get("announce_url") || "").trim(),
            support_url: String(fd.get("support_url") || "").trim(),
            web_page_url: String(fd.get("web_page_url") || "").trim(),
            cdn_label_mode: String(fd.get("cdn_label_mode") || "name"),
            cdn_yandex_label: String(fd.get("cdn_yandex_label") || "").trim(),
            cdn_turboflare_label: String(fd.get("cdn_turboflare_label") || "").trim(),
            auto_mode: String(fd.get("auto_mode") || "off"),
            auto_ping_url: String(fd.get("auto_ping_url") || "").trim(),
        };
        const btn = form.querySelector("button[type='submit']");
        await withButtonLoading(btn, "Сохранение...", async () => {
            try {
                const res = await api.updateIncySettings(payload);
                current = (res && res.settings) || { ...current, ...payload };
                renderOrderSection();
                showToast("Настройки подписки сохранены");
            } catch (err) {
                showToast(err.message || "Ошибка сохранения", "error");
            }
        });
    });
}

function _nodeScopeBadges(node) {
    if (node.role === "exit_node") {
        const hasStd = node.in_standard !== false;
        const hasBi = Boolean(node.in_white_internet);
        const badges = [];
        if (hasStd) badges.push(`<span class="chip chip-muted">Стандарт</span>`);
        if (hasBi) badges.push(`<span class="chip chip-wi">БИ</span>`);
        if (!hasStd && !hasBi) badges.push(`<span class="chip chip-muted">Скрыта</span>`);
        return badges.join("");
    }
    if (node.role === "eu_hub") {
        return `<span class="chip chip-muted">Мост</span>`;
    }
    const caps = Array.isArray(node.capabilities) ? node.capabilities : [];
    const links = node.links && typeof node.links === "object" ? node.links : {};
    const hasStd = caps.includes("vless") || caps.includes("standard") || Boolean(links.standard && Object.keys(links.standard).length);
    const hasBi = caps.includes("white_internet") || Boolean(links.bi && Object.keys(links.bi).length);
    const badges = [];
    if (node.test_only) badges.push(`<span class="chip chip-warn">Тест</span>`);
    if (hasStd) badges.push(`<span class="chip chip-muted">Стандарт</span>`);
    if (hasBi) badges.push(`<span class="chip chip-wi">БИ</span>`);
    if (node.std_fp) badges.push(`<span class="chip chip-muted">FP: ${escapeHtml(node.std_fp)}</span>`);
    if (node.fragment_enabled) badges.push(`<span class="chip chip-muted">Фрагм.</span>`);
    return badges.join("");
}

function _openAddNodeModal(onReload, onSelectNode) {
    const form = document.createElement("form");
    form.className = "field";
    form.style.gap = "12px";
    form.innerHTML = `
        <div class="field">
            <label for="addApiUrl">URL API ноды</label>
            <input id="addApiUrl" name="api_url" class="input" type="url" required placeholder="https://node.domain.com:8444">
        </div>
        <div class="field">
            <label for="addApiKey">API Токен</label>
            <input id="addApiKey" name="api_key" class="input" type="password" required placeholder="Bearer / X-API-Key токен">
        </div>
        <div class="grid-2">
            <div class="field">
                <label for="addName">Название (опционально)</label>
                <input id="addName" name="name" class="input" type="text" maxlength="255">
            </div>
            ${renderCountryFlagField({ id: "addFlag", label: "Страна (опционально)", emptyLabel: "Авто (GeoIP)" })}
        </div>
        <button id="addSubmitBtn" type="submit" class="btn btn-primary">Проверить и добавить</button>
    `;
    wireCountryFlagFields(form);
    const close = openModal("Добавить ноду (v2 auto-discovery)", form);

    const addBtn = form.querySelector("#addSubmitBtn");
    form.addEventListener("submit", async (e) => {
        e.preventDefault();
        await withButtonLoading(addBtn, "Проверка...", async () => {
            try {
                const res = await api.addNode({
                    api_url: form.querySelector("#addApiUrl").value.trim(),
                    api_key: form.querySelector("#addApiKey").value.trim(),
                    name: form.querySelector("#addName").value.trim(),
                    country_flag: form.querySelector("#addFlag").value.trim() || null,
                });
                showToast("Нода добавлена и выключена. Откройте её для включения.");
                close();
                const ok = await onReload({ skipRender: true });
                if (!ok) return;
                if (res && res.node && res.node.id && typeof onSelectNode === "function") {
                    onSelectNode(res.node.id);
                }
            } catch (err) {
                showToast(err.message || "Не удалось добавить ноду", "error");
            }
        });
    });
}

function _nodeDiagnosticBadges(node) {
    const badges = [];
    const errCount = Number(node.module_errors_count || 0);
    if (errCount > 0) {
        badges.push(`<span class="chip chip-err">Ошибки: ${errCount}</span>`);
    }
    const sys = node.system_load && typeof node.system_load === "object" ? node.system_load : null;
    if (sys && (sys.cpu_percent != null || sys.ram_percent != null)) {
        const formatPct = (val) => {
            const num = Number(val);
            if (!Number.isFinite(num)) return "—";
            return num < 10 ? num.toFixed(1).replace(/\.0$/, "") : String(Math.round(num));
        };
        const cpu = sys.cpu_percent != null ? Number(sys.cpu_percent) : null;
        const ram = sys.ram_percent != null ? Number(sys.ram_percent) : null;
        const maxLoad = Math.max(cpu ?? 0, ram ?? 0);
        const cls = maxLoad >= 95 ? "chip-err" : maxLoad >= 85 ? "chip-warn" : "chip-muted";
        const parts = [];
        if (cpu !== null) parts.push(`CPU ${formatPct(cpu)}%`);
        if (ram !== null) parts.push(`RAM ${formatPct(ram)}%`);
        badges.push(`<span class="chip ${cls}">${parts.join(" · ")}</span>`);
        if (sys.load_1m != null && Number.isFinite(Number(sys.load_1m))) {
            const la = Number(sys.load_1m);
            const cores = Math.max(1, Number(sys.cpu_cores || 1));
            if (la >= cores * 0.85) {
                badges.push(`<span class="chip chip-muted">LA ${la.toFixed(2)}</span>`);
            }
        }
    }
    const tl = node.traffic_limit && typeof node.traffic_limit === "object" ? node.traffic_limit : null;
    if (tl && Number(tl.pct || 0) >= 80) {
        const cls = tl.exceeded || Number(tl.pct) >= 95 ? "chip-err" : "chip-warn";
        badges.push(`<span class="chip ${cls}">Трафик ${tl.pct}%</span>`);
    }
    const ssl = node.ssl_cert && typeof node.ssl_cert === "object" ? node.ssl_cert : null;
    if (ssl && ssl.days_left != null && Number.isFinite(Number(ssl.days_left)) && Number(ssl.days_left) < 14) {
        const rawDays = Math.floor(Number(ssl.days_left));
        const sslLabel = rawDays <= 0 ? "SSL: истёк" : `SSL: ${rawDays} дн.`;
        badges.push(`<span class="chip ${rawDays < 7 ? "chip-err" : "chip-warn"}">${sslLabel}</span>`);
    }
    if (_isLastApplyFailed(node)) {
        badges.push(`<span class="chip chip-err">Ошибка apply</span>`);
    }
    return badges.join("");
}

export function renderNodesView(root, state, onReload, onSelectNode) {
    const nodes = state.nodes || [];
    const problemNodes = nodes.filter(_isProblemNode);
    const counts = {
        all: nodes.length,
        problems: problemNodes.length,
        ru_hub: nodes.filter((n) => n.role === "ru_hub").length,
        eu_hub: nodes.filter((n) => n.role === "eu_hub").length,
        exit_node: nodes.filter((n) => n.role === "exit_node").length,
    };
    const filteredRaw =
        currentFilter === "all"
            ? nodes
            : currentFilter === "problems"
                ? problemNodes
                : nodes.filter((n) => n.role === currentFilter);
    const filtered = [...filteredRaw].sort((a, b) => {
        const probDiff = Number(_isProblemNode(b)) - Number(_isProblemNode(a));
        if (probDiff !== 0) return probDiff;
        const roleDiff = (_ROLE_ORDER[a.role] ?? 3) - (_ROLE_ORDER[b.role] ?? 3);
        if (roleDiff !== 0) return roleDiff;
        return Number(a.id || 0) - Number(b.id || 0);
    });

    const latestCheckDate = nodes.reduce((latest, n) => {
        const dt = parseDate(n.last_successful_check);
        if (!dt) return latest;
        return !latest || dt.getTime() > latest.getTime() ? dt : latest;
    }, null);
    const probeAtDate = parseDate(state.nodesLastProbeAt);
    const probeSummary =
        state.nodesLastProbeSummary && typeof state.nodesLastProbeSummary === "object"
            ? state.nodesLastProbeSummary
            : null;
    let pollStatusLabel;
    if (probeAtDate) {
        const probed = Number(probeSummary?.probed_count ?? 0);
        const succeeded = Number(probeSummary?.succeeded_count ?? 0);
        const failedCount = Array.isArray(probeSummary?.failed_node_ids)
            ? probeSummary.failed_node_ids.length
            : Math.max(0, probed - succeeded);
        const attemptRel = formatRelativeTime(probeAtDate);
        if (probed === 0) {
            pollStatusLabel = `Попытка опроса: ${attemptRel} · нет активных целей`;
        } else if (failedCount > 0) {
            const lastOkText = latestCheckDate
                ? ` · посл. успех: ${formatRelativeTime(latestCheckDate)}`
                : " · успешных проверок нет";
            pollStatusLabel = `Попытка опроса: ${attemptRel} (${succeeded}/${probed} ОК)${lastOkText}`;
        } else {
            pollStatusLabel = `Попытка опроса: ${attemptRel} · все ОК (${succeeded}/${probed})`;
        }
    } else {
        pollStatusLabel = latestCheckDate
            ? `Последняя успешная проверка: ${formatRelativeTime(latestCheckDate)}`
            : "Успешных проверок ещё не было";
    }

    root.innerHTML = `
        <section class="stats-strip">
            <div class="stat-box"><div class="stat-val">${counts.all}</div><div class="stat-lbl">Всего</div></div>
            <div class="stat-box"><div class="stat-val">${counts.ru_hub}</div><div class="stat-lbl">RU Hub</div></div>
            <div class="stat-box"><div class="stat-val">${counts.eu_hub}</div><div class="stat-lbl">EU Hub</div></div>
            <div class="stat-box"><div class="stat-val">${counts.exit_node}</div><div class="stat-lbl">Exit</div></div>
        </section>

        <section class="card">
            <div class="row" style="flex-wrap:wrap; gap:8px; align-items:center;">
                <div class="nodes-head-title">
                    <h2 class="card-title">Список нод</h2>
                    <span class="meta-text">${escapeHtml(pollStatusLabel)}</span>
                </div>
                <div class="actions-row" style="gap:8px; flex-shrink:0;">
                    <button id="addNodeOpenBtn" type="button" class="btn btn-sm btn-primary">+ Добавить</button>
                    <button id="reloadNodesBtn" type="button" class="btn btn-sm">${_REFRESH_ICON}<span>Обновить</span></button>
                </div>
            </div>
            <div class="filter-pills nodes-filter-pills">
                <button type="button" class="pill-btn ${currentFilter === "all" ? "active" : ""}" data-filter="all" aria-pressed="${currentFilter === "all" ? "true" : "false"}">Все (${counts.all})</button>
                <button type="button" class="pill-btn ${currentFilter === "problems" ? "active" : ""}" data-filter="problems" aria-pressed="${currentFilter === "problems" ? "true" : "false"}">Проблемы (${counts.problems})</button>
                <button type="button" class="pill-btn ${currentFilter === "ru_hub" ? "active" : ""}" data-filter="ru_hub" aria-pressed="${currentFilter === "ru_hub" ? "true" : "false"}">RU Hub (${counts.ru_hub})</button>
                <button type="button" class="pill-btn ${currentFilter === "eu_hub" ? "active" : ""}" data-filter="eu_hub" aria-pressed="${currentFilter === "eu_hub" ? "true" : "false"}">EU Hub (${counts.eu_hub})</button>
                <button type="button" class="pill-btn ${currentFilter === "exit_node" ? "active" : ""}" data-filter="exit_node" aria-pressed="${currentFilter === "exit_node" ? "true" : "false"}">Exit (${counts.exit_node})</button>
            </div>
            <div id="nodesListContainer" class="nodes-list"></div>
        </section>
    `;

    root.querySelector("#addNodeOpenBtn").addEventListener("click", () => {
        _openAddNodeModal(onReload, onSelectNode);
    });

    const reloadBtn = root.querySelector("#reloadNodesBtn");
    if (reloadBtn) {
        let reloadInFlight = false;
        reloadBtn.addEventListener("click", async () => {
            if (reloadInFlight) return;
            reloadInFlight = true;
            reloadBtn.disabled = true;
            reloadBtn.setAttribute("aria-busy", "true");
            const labelEl = reloadBtn.querySelector("span");
            if (labelEl) labelEl.textContent = "Опрос...";
            try {
                const ok = await onReload({ probe: true });
                if (ok) {
                    const summary = state.nodesLastProbeSummary;
                    const probed = Number(summary?.probed_count ?? 0);
                    const succeeded = Number(summary?.succeeded_count ?? 0);
                    const failedIds = Array.isArray(summary?.failed_node_ids)
                        ? summary.failed_node_ids
                        : [];
                    if (probed > 0 && succeeded === 0) {
                        showToast(
                            `Не удалось опросить ни одну ноду (0/${probed})`,
                            "error"
                        );
                    } else if (failedIds.length > 0) {
                        const idsLabel = failedIds.slice(0, 5).map((id) => `#${id}`).join(", ");
                        const more = failedIds.length > 5 ? ` и ещё ${failedIds.length - 5}` : "";
                        showToast(
                            `Опрошено ${succeeded}/${probed}. Ошибка на нодах: ${idsLabel}${more}`,
                            "warn"
                        );
                    }
                }
            } catch (err) {
                showToast(err.message || "Не удалось обновить список", "error");
            } finally {
                reloadInFlight = false;
                reloadBtn.disabled = false;
                reloadBtn.removeAttribute("aria-busy");
                if (labelEl) labelEl.textContent = "Обновить";
            }
        });
    }

    root.querySelectorAll("[data-filter]").forEach((btn) => {
        btn.addEventListener("click", () => {
            currentFilter = btn.dataset.filter;
            renderNodesView(root, state, onReload, onSelectNode);
        });
    });

    const listEl = root.querySelector("#nodesListContainer");
    if (!filtered.length) {
        listEl.innerHTML = `<div class="muted" style="text-align:center; padding:16px;">Ноды не найдены</div>`;
        return;
    }

    filtered.forEach((node) => {
        const health = healthChipInfo(node);
        const scopeBadges = _nodeScopeBadges(node);
        const diagBadges = _nodeDiagnosticBadges(node);
        const checkText = formatRelativeTime(node.last_successful_check);
        const card = document.createElement("button");
        card.type = "button";
        card.className = "node-card node-card-compact card-btn";
        card.innerHTML = `
            <span class="row" style="align-items:center; gap:8px;">
                <span class="node-compact-title">
                    ${renderFlagHtml(node.country_flag || node.location_code || "", 20)}
                    <span class="node-compact-name">${escapeHtml(node.name)}</span>
                    <span class="meta-text" style="flex-shrink:0;">#${node.id}</span>
                </span>
                <span class="row" style="gap:6px; align-items:center; flex-shrink:0; width:auto;">
                    <span class="chip ${health.cls}">${escapeHtml(health.text)}</span>
                    <span class="node-chevron" aria-hidden="true">›</span>
                </span>
            </span>
            <span class="row meta-text" style="gap:8px; align-items:center;">
                <span class="node-domain-line"><span class="node-role-inline">${escapeHtml(roleLabel(node.role))}</span> · <span class="mono">${escapeHtml(node.domain || node.api_url)}</span></span>
                <span title="Последняя успешная проверка">${health.text === "Отключена" ? escapeHtml(checkText) : `${node.is_active ? "● " : ""}${escapeHtml(checkText)}`}</span>
            </span>
            ${scopeBadges || diagBadges ? `
                <span class="nodes-badges-row">
                    ${scopeBadges ? `<span class="nodes-badges-group">${scopeBadges}</span>` : ""}
                    ${diagBadges ? `<span class="nodes-badges-group">${diagBadges}</span>` : ""}
                </span>
            ` : ""}
        `;

        card.addEventListener("click", () => {
            if (typeof onSelectNode === "function") {
                onSelectNode(node.id);
            }
        });

        listEl.appendChild(card);
    });
}
