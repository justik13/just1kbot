import { api } from "../api.js?v=2.8.0";
import {
    COUNTRY_OPTIONS,
    countryCodeToEmoji,
    escapeHtml,
    formatRelativeTime,
    healthChipInfo,
    openModal,
    parseDate,
    renderCountryFlagField,
    renderFlagHtml,
    roleLabel,
    showConfirmModal,
    showToast,
    wireCountryFlagFields,
    wireTwoTapReset,
    withButtonLoading,
} from "../ui.js?v=2.8.0";

const _REFRESH_ICON = `<svg class="icon-svg" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.5" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><polyline points="23 4 23 10 17 10"/><path d="M20.49 15a9 9 0 1 1-2.12-9.36L23 10"/></svg>`;
const _DRAG_ICON = `<svg class="icon-svg" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.5" stroke-linecap="round" aria-hidden="true"><line x1="6" y1="9" x2="18" y2="9"/><line x1="6" y1="15" x2="18" y2="15"/></svg>`;
const _CHEVRON_ICON = `<svg class="icon-svg" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.5" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><polyline points="9 18 15 12 9 6"/></svg>`;
const _BOLT_ICON = `<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><polygon points="13 2 3 14 12 14 11 22 21 10 12 10 13 2"/></svg>`;
const _ROLE_ORDER = { ru_hub: 0, eu_hub: 1, exit_node: 2 };

const _UPDATE_INTERVAL_PRESETS = [
    { value: 1, label: "1 ч (каждый час)" },
    { value: 2, label: "2 ч" },
    { value: 3, label: "3 ч" },
    { value: 6, label: "6 ч (рекомендуется)" },
    { value: 12, label: "12 ч" },
    { value: 24, label: "24 ч (раз в сутки)" },
];
const _PROFILE_LABELS = {
    combo: "Стандарт + БИ",
    standard: "Стандарт",
    bi: "БИ",
};
const _PROFILE_HINTS = {
    combo: "Выдача для пользователей, у которых активны оба тарифа.",
    standard: "Выдача для пользователей только с тарифом «Стандарт».",
    bi: "Выдача для пользователей только с тарифом «Белый Интернет».",
};

let currentFilter = "all";
let currentOrderProfile = "combo";
let currentStubGroup = "full";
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

function _resolveBiRouteValues(rawName, rawBadge, baseLocName, cdnType) {
    const cdnSuffix = cdnType === "cdn_turboflare" ? "Turboflare" : "Yandex";
    const defaultName = baseLocName ? `${baseLocName} ${cdnSuffix}` : cdnSuffix;
    const customName = String(rawName || "").trim();
    const customBadge = String(rawBadge || "").trim();
    return {
        defaultName,
        title: customName || defaultName,
        badge: customBadge.slice(0, 30),
    };
}

function _composeAnnouncePreviewText({ mode, customText, showDev }) {
    const devStd = showDev ? " • устр. 1/2" : "";
    const devBi = showDev ? " • устр. 1/1" : "";
    const autoText = `Стандарт: 6 дн. • ∞${devStd}\nБелый интернет: 29 дн. • 0/50 ГБ${devBi}`;
    const custom = String(customText || "").trim();
    if (!custom) return autoText.slice(0, 200);
    if (mode === "replace") return custom.slice(0, 200);
    return `${autoText}\n${custom}`.slice(0, 200);
}

function _formatStubPreviewText(raw, botName = "just1k_bot") {
    return String(raw || "")
        .replaceAll("{bot_username}", botName)
        .replaceAll("{active}", "4")
        .replaceAll("{limit}", "5");
}

export function openLocationSubModal(node, onDone, { focusRoute = null } = {}) {
    const inStdChecked = node.in_standard !== false;
    const inWiChecked = Boolean(node.in_white_internet);
    const isNodeActiveChecked = Boolean(node.is_active);
    const focusStd = focusRoute === "standard";
    const focusYan = focusRoute === "cdn_yandex";
    const focusTf = focusRoute === "cdn_turboflare";
    const focusPill = `<span class="chip chip-ok" style="padding:1px 8px; font-size:11px;">Открыта из списка</span>`;
    const baseLocName = String(node.vless_name || node.name || "").trim();
    const initYan = _resolveBiRouteValues(node.wi_yandex_name, node.wi_yandex_badge, baseLocName, "cdn_yandex");
    const initTf = _resolveBiRouteValues(node.wi_turboflare_name, node.wi_turboflare_badge, baseLocName, "cdn_turboflare");

    const box = document.createElement("form");
    box.className = "field";
    box.style.gap = "12px";
    box.autocomplete = "off";
    box.innerHTML = `
        <label for="locNodeActive" class="checkbox-row">
            <input id="locNodeActive" name="is_active" type="checkbox" ${isNodeActiveChecked ? "checked" : ""}>
            <span>Нода включена (выдаётся клиентам)</span>
        </label>
        <div id="locInactiveWarn" class="meta-text" style="color:var(--accent-amber); margin-top:-6px;" ${isNodeActiveChecked ? "hidden" : ""}>Нода выключена — в клиент не попадёт (помечена «Выкл»), но место в списке сохранится.</div>
        ${renderCountryFlagField({ value: node.country_flag || "" })}
        <label for="locInStd" class="checkbox-row">
            <input id="locInStd" name="in_standard" type="checkbox" ${inStdChecked ? "checked" : ""}>
            <span>Входит в Стандарт</span>
        </label>
        <label for="locInWi" class="checkbox-row">
            <input id="locInWi" name="in_white_internet" type="checkbox" ${inWiChecked ? "checked" : ""}>
            <span>Входит в Белый Интернет</span>
        </label>
        ${focusRoute ? `<div class="meta-text" style="margin-top:-2px;">Подсвечен маршрут, с которого вы нажали; остальные каналы этой же ноды доступны ниже.</div>` : ""}
        <hr style="border:none; border-top:1px solid var(--border-subtle); margin:2px 0;">
        <div class="route-section-box ${focusStd ? "is-focused" : ""}">
            <div class="route-section-head">
                <span class="meta-text" style="font-weight:600; color:var(--text-primary);">Стандарт</span>
                ${focusStd ? focusPill : ""}
            </div>
            <div class="grid-2">
                <div class="field">
                    <label for="locStdName">Название</label>
                    <input id="locStdName" name="vless_name" class="input" maxlength="120" value="${escapeHtml(node.vless_name || "")}" placeholder="${escapeHtml(node.name)}" autocomplete="off">
                </div>
                <div class="field">
                    <label for="locStdBadge">Бейдж (до 30 симв.)</label>
                    <input id="locStdBadge" name="server_description" class="input" maxlength="30" value="${escapeHtml(node.server_description || "")}" placeholder="Опционально" autocomplete="off">
                </div>
            </div>
        </div>
        <div class="modal-subhead-row">
            <span class="meta-text" style="font-weight:600;">Белый Интернет · Yandex / Turboflare</span>
            <button type="button" id="resetBiDefaultsBtn" class="btn-link-reset">↺ Сбросить до дефолта</button>
        </div>
        <div class="route-section-box ${focusYan ? "is-focused" : ""}">
            <div class="route-section-head">
                <span class="meta-text" style="font-weight:600; color:var(--text-primary);">БИ · Yandex</span>
                ${focusYan ? focusPill : ""}
            </div>
            <div class="grid-2">
                <div class="field">
                    <label for="locYanName">Название</label>
                    <input id="locYanName" name="wi_yandex_name" class="input" maxlength="120" value="${escapeHtml(initYan.title)}" placeholder="${escapeHtml(initYan.defaultName)}" autocomplete="off">
                </div>
                <div class="field">
                    <label for="locYanBadge">Бейдж (до 30 симв.)</label>
                    <input id="locYanBadge" name="wi_yandex_badge" class="input" maxlength="30" value="${escapeHtml(node.wi_yandex_badge || "")}" placeholder="Опционально" autocomplete="off">
                </div>
            </div>
        </div>
        <div class="route-section-box ${focusTf ? "is-focused" : ""}">
            <div class="route-section-head">
                <span class="meta-text" style="font-weight:600; color:var(--text-primary);">БИ · Turboflare</span>
                ${focusTf ? focusPill : ""}
            </div>
            <div class="grid-2">
                <div class="field">
                    <label for="locTfName">Название</label>
                    <input id="locTfName" name="wi_turboflare_name" class="input" maxlength="120" value="${escapeHtml(initTf.title)}" placeholder="${escapeHtml(initTf.defaultName)}" autocomplete="off">
                </div>
                <div class="field">
                    <label for="locTfBadge">Бейдж (до 30 симв.)</label>
                    <input id="locTfBadge" name="wi_turboflare_badge" class="input" maxlength="30" value="${escapeHtml(node.wi_turboflare_badge || "")}" placeholder="Опционально" autocomplete="off">
                </div>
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
        const activeOn = Boolean(box.querySelector("input[name='is_active']")?.checked);
        const warnEl = box.querySelector("#locInactiveWarn");
        if (warnEl) warnEl.hidden = activeOn;
        const stdNameRaw = String(box.querySelector("input[name='vless_name']")?.value || "").trim();
        const stdName = stdNameRaw || node.name || "";
        const stdBadge = String(box.querySelector("input[name='server_description']")?.value || "").trim();
        const yan = _resolveBiRouteValues(
            box.querySelector("input[name='wi_yandex_name']")?.value,
            box.querySelector("input[name='wi_yandex_badge']")?.value,
            stdName,
            "cdn_yandex"
        );
        const tf = _resolveBiRouteValues(
            box.querySelector("input[name='wi_turboflare_name']")?.value,
            box.querySelector("input[name='wi_turboflare_badge']")?.value,
            stdName,
            "cdn_turboflare"
        );
        box.querySelector("#locYanName").placeholder = yan.defaultName;
        box.querySelector("#locTfName").placeholder = tf.defaultName;
        const lines = [];
        if (stdOn) {
            lines.push(`<div><b>Стандарт:</b> ${renderFlagHtml(flagVal, 16)} ${escapeHtml(stdName)}${stdBadge ? ` <span class="muted">(${escapeHtml(stdBadge)})</span>` : ""}</div>`);
        }
        if (wiOn) {
            lines.push(`<div><b>БИ Yandex:</b> ${renderFlagHtml(flagVal, 16)} ${escapeHtml(yan.title)}${yan.badge ? ` <span class="muted">(${escapeHtml(yan.badge)})</span>` : ""}</div>`);
            lines.push(`<div><b>БИ Turboflare:</b> ${renderFlagHtml(flagVal, 16)} ${escapeHtml(tf.title)}${tf.badge ? ` <span class="muted">(${escapeHtml(tf.badge)})</span>` : ""}</div>`);
        }
        if (!lines.length) {
            lines.push(`<div class="muted">Локация скрыта из всех подписок</div>`);
        } else if (!activeOn) {
            lines.push(`<div style="color:var(--accent-amber);">Нода выключена — клиентам сейчас не выдаётся</div>`);
        }
        previewEl.innerHTML = `<div class="meta-text">Как будет выглядеть в клиенте:</div>${lines.join("")}`;
    };
    wireTwoTapReset(box.querySelector("#resetBiDefaultsBtn"), "↺ Сбросить до дефолта", () => {
        const stdName = String(box.querySelector("input[name='vless_name']")?.value || "").trim() || node.name || "";
        box.querySelector("#locYanName").value = `${stdName} Yandex`;
        box.querySelector("#locYanBadge").value = "";
        box.querySelector("#locTfName").value = `${stdName} Turboflare`;
        box.querySelector("#locTfBadge").value = "";
        refreshLocPreview();
        showToast("Метки БИ сброшены до дефолта");
    });
    wireCountryFlagFields(box);
    box.addEventListener("input", refreshLocPreview);
    box.addEventListener("change", refreshLocPreview);
    refreshLocPreview();
    const close = openModal(`${node.name} (#${node.id})`, box);
    if (focusRoute) {
        requestAnimationFrame(() => {
            box.querySelector(".route-section-box.is-focused")?.scrollIntoView({ block: "nearest", behavior: "smooth" });
        });
    }

    const saveLocRequest = async () => {
        const fd = new FormData(box);
        const btn = box.querySelector("button[type='submit']");
        const nextActive = Boolean(box.querySelector("input[name='is_active']")?.checked);
        const prevActive = Boolean(node.is_active);
        await withButtonLoading(btn, "Сохранение...", async () => {
            let didMutate = false;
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
                didMutate = true;
                if (res && res.node && typeof res.node === "object") {
                    Object.assign(node, res.node);
                }
                if (nextActive !== prevActive) {
                    const toggleRes = await api.toggleNode(node.id, nextActive);
                    if (toggleRes && toggleRes.node && typeof toggleRes.node === "object") {
                        Object.assign(node, toggleRes.node);
                    } else {
                        node.is_active = nextActive;
                    }
                }
                showToast("Локация обновлена");
                close();
                if (typeof onDone === "function") {
                    await onDone(res?.node || node);
                }
            } catch (err) {
                if (didMutate && typeof onDone === "function") {
                    await onDone(node);
                }
                showToast(err.message || "Ошибка обновления локации", "error");
            }
        });
    };

    box.addEventListener("submit", async (e) => {
        e.preventDefault();
        const nextActive = Boolean(box.querySelector("input[name='is_active']")?.checked);
        if (node.is_active && !nextActive) {
            showConfirmModal({
                title: `Выключить ноду «${node.vless_name || node.name}»?`,
                message: "Нода пропадёт из подписок у всех клиентов до повторного включения.",
                confirmText: "Выключить",
                cancelText: "Отмена",
                isDestructive: true,
                onConfirm: saveLocRequest,
            });
            return;
        }
        await saveLocRequest();
    });
}

function _openAutoCardModal(autoCfg, settingsState, nodes, onDone) {
    const scope = autoCfg.contour === "standard" ? "standard" : "bi";
    const defTitle = autoCfg.default_title || (scope === "standard" ? "⚡ Авто · Стандарт" : "⚡ Авто · БЕЛЫЙ ИНТЕРНЕТ");
    const defBadge = autoCfg.default_badge ?? "Автовыбор сервера";
    const defPingUrl = autoCfg.default_ping_url || "https://www.gstatic.com/generate_204";

    const box = document.createElement("form");
    box.className = "field";
    box.style.gap = "12px";
    box.autocomplete = "off";
    box.innerHTML = `
        <div class="field">
            <label for="autoCardMode">Кому показывать</label>
            <select id="autoCardMode" name="mode" class="input">
                <option value="all" ${autoCfg.mode === "all" ? "selected" : ""}>Включена (видят все)</option>
                <option value="off" ${autoCfg.mode !== "all" ? "selected" : ""}>Выключена</option>
            </select>
        </div>
        <div class="modal-subhead-row">
            <span class="meta-text" style="font-weight:600;">Отображение и проверка пинга</span>
            <button type="button" id="resetAutoDefaultsBtn" class="btn-link-reset">↺ Сбросить до дефолта</button>
        </div>
        <div class="grid-2">
            <div class="field">
                <label for="autoCardTitle">Название</label>
                <input id="autoCardTitle" name="title" class="input" maxlength="120" value="${escapeHtml(autoCfg.title || defTitle)}" placeholder="${escapeHtml(defTitle)}" autocomplete="off">
            </div>
            <div class="field">
                <label for="autoCardBadge">Бейдж (до 30 симв.)</label>
                <input id="autoCardBadge" name="badge" class="input" maxlength="30" value="${escapeHtml(autoCfg.badge ?? "")}" placeholder="${escapeHtml(defBadge)}" autocomplete="off">
            </div>
        </div>
        <div class="field">
            <label for="autoCardPing">URL проверки (generate_204)</label>
            <input id="autoCardPing" name="ping_url" class="input mono" maxlength="300" value="${escapeHtml(autoCfg.ping_url || defPingUrl)}" placeholder="${escapeHtml(defPingUrl)}" autocomplete="off" autocorrect="off" autocapitalize="none" spellcheck="false">
            <div class="meta-text">Запрос идёт внутри туннеля каждые 45с (sampling: 1) по активным RU-хабам этого тарифа.</div>
        </div>
        <div id="autoPreviewBox" class="notice-box" style="flex-direction:column; align-items:flex-start; gap:4px; font-size:12px;"></div>
        <button type="submit" class="btn btn-primary">Сохранить</button>
    `;
    const previewEl = box.querySelector("#autoPreviewBox");
    const refreshAutoPreview = () => {
        const mode = String(box.querySelector("#autoCardMode")?.value || "off");
        const title = String(box.querySelector("#autoCardTitle")?.value || "").trim() || defTitle;
        const badge = String(box.querySelector("#autoCardBadge")?.value || "").trim();
        const hasExits = (nodes || []).some(
            (n) => n.role === "exit_node" && n.is_active && (scope === "standard" ? n.in_standard !== false : Boolean(n.in_white_internet))
        );
        if (mode === "off") {
            previewEl.innerHTML = `<div class="meta-text">Как будет выглядеть в клиенте:</div><div class="muted">Карточка выключена и убрана в скрытые.</div>`;
            return;
        }
        const warnLines = [];
        if (!hasExits) {
            warnLines.push(`<div style="color:var(--accent-amber);">Сейчас нет активных нод этого тарифа — клиентам не попадёт.</div>`);
        }
        if (scope === "bi" && settingsState?.bi_presets?.enabled) {
            warnLines.push(`<div style="color:var(--accent-amber);">Включён серверный Авто-режим БИ (без JSON) — эта JSON-карточка сейчас подавлена.</div>`);
        }
        previewEl.innerHTML = `
            <div class="meta-text">Как будет выглядеть в клиенте:</div>
            <div><b>${escapeHtml(title)}</b>${badge ? ` <span class="muted">(${escapeHtml(badge)})</span>` : ""}</div>
            ${warnLines.join("")}
        `;
    };
    wireTwoTapReset(box.querySelector("#resetAutoDefaultsBtn"), "↺ Сбросить до дефолта", () => {
        box.querySelector("#autoCardTitle").value = defTitle;
        box.querySelector("#autoCardBadge").value = defBadge;
        box.querySelector("#autoCardPing").value = defPingUrl;
        refreshAutoPreview();
        showToast("Параметры «Авто» сброшены до дефолта");
    });
    box.addEventListener("input", refreshAutoPreview);
    box.addEventListener("change", refreshAutoPreview);
    refreshAutoPreview();
    const close = openModal(defTitle, box);

    const saveAutoRequest = async () => {
        const fd = new FormData(box);
        const btn = box.querySelector("button[type='submit']");
        const patch = {
            mode: String(fd.get("mode") || "off"),
            title: String(fd.get("title") || "").trim() || defTitle,
            badge: String(fd.get("badge") || "").trim(),
            ping_url: String(fd.get("ping_url") || "").trim() || defPingUrl,
        };
        await withButtonLoading(btn, "Сохранение...", async () => {
            try {
                const res = await api.updateIncySettings({ auto_cards: { [scope]: patch } });
                if (res && res.settings) {
                    Object.assign(settingsState, res.settings);
                }
                showToast("Настройки «Авто» сохранены");
                close();
                if (typeof onDone === "function") onDone();
            } catch (err) {
                showToast(err.message || "Ошибка сохранения «Авто»", "error");
            }
        });
    };

    box.addEventListener("submit", async (e) => {
        e.preventDefault();
        const nextMode = String(box.querySelector("#autoCardMode")?.value || "off");
        if (autoCfg.mode !== "all" && nextMode === "all") {
            showConfirmModal({
                title: `Включить «${defTitle}» для всех?`,
                message: "Карточка появится в подписке у всех пользователей этого тарифа.",
                confirmText: "Включить всем",
                cancelText: "Отмена",
                onConfirm: saveAutoRequest,
            });
            return;
        }
        if (autoCfg.mode === "all" && nextMode === "off") {
            showConfirmModal({
                title: `Выключить «${defTitle}»?`,
                message: "Карточка пропадёт из выдачи и уйдёт в список скрытых.",
                confirmText: "Выключить",
                cancelText: "Отмена",
                isDestructive: true,
                onConfirm: saveAutoRequest,
            });
            return;
        }
        await saveAutoRequest();
    });
}

function _openStubModal(stub, settingsState, onDone) {
    const hasAnnounce = stub.default_announce != null;
    const box = document.createElement("form");
    box.className = "field";
    box.style.gap = "12px";
    box.autocomplete = "off";
    box.innerHTML = `
        <div class="modal-subhead-row">
            <span class="meta-text" style="font-weight:600;">${escapeHtml(stub.group === "full" ? "Экран без активных серверов" : "Строка внутри активного списка")}</span>
            <button type="button" id="resetStubDefaultsBtn" class="btn-link-reset">↺ Сбросить до дефолта</button>
        </div>
        ${stub.vars_hint ? `<div class="meta-text">Подстановки: <span class="mono">${escapeHtml(stub.vars_hint)}</span></div>` : ""}
        <div class="field">
            <label for="stubTitleInput">Название строки в клиенте</label>
            <input id="stubTitleInput" name="title" class="input" maxlength="100" required value="${escapeHtml(stub.title)}" placeholder="${escapeHtml(stub.default_title)}" autocomplete="off">
        </div>
        <div class="field">
            <label for="stubDescInput">Подпись справа / бейдж (до 30 симв.)</label>
            <input id="stubDescInput" name="desc" class="input" maxlength="30" value="${escapeHtml(stub.desc || "")}" placeholder="${escapeHtml(stub.default_desc)}" autocomplete="off">
        </div>
        ${hasAnnounce ? `
            <div class="field">
                <label for="stubAnnounceInput">Текст баннера сверху (Announce, до 200 симв.)</label>
                <textarea id="stubAnnounceInput" name="announce" class="textarea" maxlength="200" style="min-height:68px;" placeholder="${escapeHtml(stub.default_announce)}" autocomplete="off">${escapeHtml(stub.announce || "")}</textarea>
            </div>
        ` : ""}
        <div id="stubPreviewBox" class="notice-box" style="flex-direction:column; align-items:flex-start; gap:4px; font-size:12px;"></div>
        <button type="submit" class="btn btn-primary">Сохранить текст</button>
    `;
    const previewEl = box.querySelector("#stubPreviewBox");
    const refreshStubPreview = () => {
        const tVal = String(box.querySelector("#stubTitleInput")?.value || "").trim() || stub.default_title;
        const dVal = String(box.querySelector("#stubDescInput")?.value || "").trim();
        const aVal = hasAnnounce
            ? (String(box.querySelector("#stubAnnounceInput")?.value || "").trim() || stub.default_announce)
            : "";
        previewEl.innerHTML = `
            <div class="meta-text">Как увидит пользователь (пример подстановок):</div>
            <div><b>Строка:</b> ${escapeHtml(_formatStubPreviewText(tVal))}${dVal ? ` <span class="muted">(${escapeHtml(_formatStubPreviewText(dVal))})</span>` : ""}</div>
            ${hasAnnounce ? `<div><b>Баннер:</b> <i>${escapeHtml(_formatStubPreviewText(aVal))}</i></div>` : ""}
        `;
    };
    wireTwoTapReset(box.querySelector("#resetStubDefaultsBtn"), "↺ Сбросить до дефолта", () => {
        box.querySelector("#stubTitleInput").value = stub.default_title;
        box.querySelector("#stubDescInput").value = stub.default_desc;
        if (hasAnnounce) box.querySelector("#stubAnnounceInput").value = stub.default_announce;
        refreshStubPreview();
        showToast("Текст заглушки сброшен до дефолта");
    });
    box.addEventListener("input", refreshStubPreview);
    refreshStubPreview();
    const close = openModal(stub.label, box);

    box.addEventListener("submit", async (e) => {
        e.preventDefault();
        const btn = box.querySelector("button[type='submit']");
        const patch = {
            title: String(box.querySelector("#stubTitleInput")?.value || "").trim() || stub.default_title,
            desc: String(box.querySelector("#stubDescInput")?.value || "").trim(),
        };
        if (hasAnnounce) {
            patch.announce = String(box.querySelector("#stubAnnounceInput")?.value || "").trim() || stub.default_announce;
        }
        await withButtonLoading(btn, "Сохранение...", async () => {
            try {
                const res = await api.updateIncySettings({ stub_texts: { [stub.key]: patch } });
                if (res && res.settings) {
                    Object.assign(settingsState, res.settings);
                }
                showToast("Заглушка сохранена");
                close();
                if (typeof onDone === "function") onDone();
            } catch (err) {
                showToast(err.message || "Ошибка сохранения заглушки", "error");
            }
        });
    });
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

function _detectYandexCdnDomain(nodes) {
    const ruHubs = (nodes || []).filter((n) => n.role === "ru_hub" && n.is_active);
    for (const hub of ruHubs) {
        const cdnDomains = hub.cdn_domains && typeof hub.cdn_domains === "object" ? hub.cdn_domains : {};
        const dom = String(cdnDomains.cdn_yandex || cdnDomains.yandex || hub.cdn_domain || "").trim();
        if (dom) return dom;
    }
    return "";
}

const _BI_PRESET_QUICK_ICONS = [
    ["🌐", "🌐"],
    ["⚡", "⚡"],
    ["🚀", "🚀"],
    ["🛡️", "🛡️"],
    ["⭐", "⭐"],
    ["", "Без"],
];

const _BI_PRESET_DEFAULT_CARDS = [
    {
        slot: "primary",
        key: "bi:preset:primary",
        label: "Основная",
        enabled: true,
        icon: "🌐",
        title: "Основная",
        badge: "Автовыбор",
        address: "",
        profile: "prod",
        default_enabled: true,
        default_icon: "🌐",
        default_title: "Основная",
        default_badge: "Автовыбор",
        default_address: "",
        default_profile: "prod",
    },
    {
        slot: "backup",
        key: "bi:preset:backup",
        label: "Резерв",
        enabled: true,
        icon: "🌐",
        title: "Резерв",
        badge: "Запасной канал",
        address: "188.72.112.2",
        profile: "prod",
        default_enabled: true,
        default_icon: "🌐",
        default_title: "Резерв",
        default_badge: "Запасной канал",
        default_address: "188.72.112.2",
        default_profile: "prod",
    },
    {
        slot: "backup2",
        key: "bi:preset:backup2",
        label: "Резерв 2",
        enabled: true,
        icon: "🌐",
        title: "Резерв 2",
        badge: "Ускоренный",
        address: "",
        profile: "fast",
        default_enabled: true,
        default_icon: "🌐",
        default_title: "Резерв 2",
        default_badge: "Ускоренный",
        default_address: "",
        default_profile: "fast",
    },
];

function _normalizeBiPresets(raw) {
    const enabled = Boolean(raw && raw.enabled);
    const bySlot = new Map();
    if (raw && Array.isArray(raw.cards)) {
        raw.cards.forEach((c) => {
            if (c && typeof c === "object" && c.slot) bySlot.set(String(c.slot), c);
        });
    }
    const cards = _BI_PRESET_DEFAULT_CARDS.map((def) => {
        const src = bySlot.get(def.slot) || {};
        let icon = def.default_icon;
        let title = def.default_title;
        if (src.icon !== undefined && src.icon !== null) {
            icon = String(src.icon).trim().slice(0, 16);
            title = String(src.title || "").trim() || def.default_title;
        } else if (src.title !== undefined && src.title !== null) {
            const rawTitle = String(src.title).trim();
            if (!rawTitle) {
                icon = def.default_icon;
                title = def.default_title;
            } else if (def.default_icon && rawTitle.startsWith(`${def.default_icon} `)) {
                icon = def.default_icon;
                title = rawTitle.slice(def.default_icon.length).trim() || def.default_title;
            } else {
                icon = "";
                title = rawTitle;
            }
        }
        return {
            ...def,
            enabled: src.enabled !== undefined ? Boolean(src.enabled) : def.default_enabled,
            icon,
            title,
            badge: src.badge !== undefined && src.badge !== null ? String(src.badge).trim() : def.default_badge,
            address: src.address !== undefined && src.address !== null ? String(src.address).trim() : def.default_address,
            profile: src.profile === "fast" ? "fast" : (src.profile === "prod" ? "prod" : def.default_profile),
        };
    });
    return { enabled, cards };
}

function _openBiPresetsModal(settingsState, { focusSlot = null, nodes = [] } = {}, onDone) {
    const cur = _normalizeBiPresets(settingsState.bi_presets);
    const yandexCdnDomain = _detectYandexCdnDomain(nodes);
    const yandexCdnPlaceholder = yandexCdnDomain || "cdn.just1k.pro";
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
    const sanitizePresetIcon = (val) => {
        const clean = String(val || "").replace(/[?&\r\n]/g, "").trim().slice(0, 16);
        if (/^[A-Za-z]{2}$/.test(clean)) return countryCodeToEmoji(clean);
        return clean;
    };
    const composeDisplayTitle = (iconVal, titleVal) => {
        const ci = sanitizePresetIcon(iconVal);
        const ct = sanitizePresetText(titleVal, 60);
        if (!ct) return "";
        if (!ci || ct.startsWith(ci)) return ct;
        return `${ci} ${ct}`.slice(0, 60);
    };
    const renderIconPreviewHtml = (iconVal) => {
        const clean = sanitizePresetIcon(iconVal);
        if (!clean) return `<span class="meta-text">—</span>`;
        return renderFlagHtml(clean, 20);
    };
    const flagOptionsHtml = COUNTRY_OPTIONS.map(
        (c) => `<option value="${c.code}">${escapeHtml(c.name)} (${c.code})</option>`
    ).join("");
    const quickIconsHtml = (slot) => _BI_PRESET_QUICK_ICONS.map(
        ([val, lbl]) => `<button type="button" class="pill-btn" data-bp-quick-icon="${escapeHtml(val)}" data-bp-slot="${slot}">${escapeHtml(lbl)}</button>`
    ).join("");

    const renderCardEditorHtml = (card) => {
        const s = card.slot;
        const isFocused = focusSlot === s;
        return `
            <div class="notice-box" data-bp-card="${s}" style="flex-direction:column; align-items:stretch; gap:8px; transition:opacity 150ms ease; ${isFocused ? "border-color:var(--border-focus);" : ""}">
                <div class="row" style="gap:8px;">
                    <label class="checkbox-row" style="margin:0;">
                        <input type="checkbox" name="${s}_enabled" ${card.enabled ? "checked" : ""}>
                        <span><b>${escapeHtml(card.label)}</b></span>
                    </label>
                    <span class="meta-text mono">${escapeHtml(card.key)}</span>
                </div>
                <div class="field">
                    <label for="bp_${s}_icon">Иконка (флаг или эмодзи)</label>
                    <div class="flag-picker">
                        <span class="flag-picker-preview" data-bp-icon-preview="${s}">${renderIconPreviewHtml(card.icon)}</span>
                        <input id="bp_${s}_icon" name="${s}_icon" class="input" maxlength="16" value="${escapeHtml(card.icon)}" placeholder="Эмодзи или флаг (пусто = без)" autocomplete="off" enterkeyhint="next" aria-invalid="false">
                        <select class="select" data-bp-icon-flag-select="${s}" aria-label="Выбрать флаг для ${escapeHtml(card.label)}" style="max-width:132px;">
                            <option value="">Флаг…</option>
                            ${flagOptionsHtml}
                        </select>
                    </div>
                    <div class="sub-order-presets-row" style="gap:6px; margin-top:4px;">
                        ${quickIconsHtml(s)}
                    </div>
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
                <div class="grid-2">
                    <div class="field">
                        <label for="bp_${s}_address">Адрес / Edge IP</label>
                        <input id="bp_${s}_address" name="${s}_address" class="input mono" maxlength="253" value="${escapeHtml(card.address)}" placeholder="Пусто = ${escapeHtml(yandexCdnPlaceholder)}" autocomplete="off" autocorrect="off" autocapitalize="none" spellcheck="false" enterkeyhint="done" aria-invalid="false">
                        <div class="sub-order-presets-row" style="gap:6px; margin-top:4px;">
                            <button type="button" class="pill-btn" data-bp-quick-addr="" data-bp-slot="${s}">CNAME</button>
                            <button type="button" class="pill-btn" data-bp-quick-addr="188.72.112.2" data-bp-slot="${s}">.2</button>
                            <button type="button" class="pill-btn" data-bp-quick-addr="188.72.112.3" data-bp-slot="${s}">.3</button>
                            <button type="button" class="pill-btn" data-bp-quick-addr="188.72.112.4" data-bp-slot="${s}">.4</button>
                        </div>
                    </div>
                    <div class="field">
                        <label for="bp_${s}_profile">Профиль</label>
                        <select id="bp_${s}_profile" name="${s}_profile" class="input">
                            <option value="prod" ${card.profile === "prod" ? "selected" : ""}>Прод (16 КБ · 10 мс · 2 конн.)</option>
                            <option value="fast" ${card.profile === "fast" ? "selected" : ""}>Ускоренный · Тест-10 (32 КБ · 20 мс · 8 конн.)</option>
                        </select>
                    </div>
                </div>
            </div>
        `;
    };

    box.innerHTML = `
        <div class="row">
            <label for="bpEnabledMode" style="margin:0;">Режим выдачи БИ (Yandex)</label>
            <button id="resetBiPresetsBtn" type="button" class="btn-link-reset">↺ Сбросить до дефолта</button>
        </div>
        <select id="bpEnabledMode" name="enabled" class="input">
            <option value="off" ${!cur.enabled ? "selected" : ""}>По странам (текущие карточки локаций)</option>
            <option value="on" ${cur.enabled ? "selected" : ""}>Авто · 3 карточки (без JSON, через серверный балансировщик)</option>
        </select>
        <div class="meta-text">В авто-режиме клиенты получают обычные ссылки на серверный вход /default (без JSON-формата). Выходы балансируются на РУ-хабах автоматически.</div>
        <div id="bpContextWarnings" class="notice-box notice-warn" style="flex-direction:column; align-items:flex-start; gap:4px; font-size:12px;" hidden></div>
        <div id="bpCardsWrap" class="field" style="gap:10px;">
            ${cur.cards.map(renderCardEditorHtml).join("")}
        </div>
        <button type="submit" class="btn btn-primary">Сохранить настройки</button>
    `;

    const syncBiPresetsVisualState = () => {
        const modeOn = String(box.querySelector("#bpEnabledMode")?.value || "off") === "on";
        const wrap = box.querySelector("#bpCardsWrap");
        if (wrap) wrap.style.opacity = modeOn ? "1" : "0.62";
        const warnEl = box.querySelector("#bpContextWarnings");
        if (warnEl) {
            const warnings = [];
            const hiddenSet = new Set(Array.isArray(settingsState.hidden_cdns) ? settingsState.hidden_cdns : []);
            if (modeOn && hiddenSet.has("cdn_yandex")) {
                warnings.push("Канал Yandex сейчас скрыт в «Каналы БИ» — карточки не появятся у пользователей, пока Yandex выключен.");
            }
            if (modeOn && settingsState.auto_cards?.bi?.mode === "all") {
                warnings.push("Включена старая JSON-карточка «Авто · БЕЛЫЙ ИНТЕРНЕТ» — при активном серверном Авто БИ она подавляется.");
            }
            if (modeOn && settingsState.auto_cards?.standard?.mode === "all") {
                warnings.push("У тарифа «Стандарт» включён JSON «Авто · Стандарт» — комбо-пользователи получат JSON-фид (пользователи только с БИ получат обычные ссылки).");
            }
            warnEl.hidden = warnings.length === 0;
            warnEl.innerHTML = warnings.map((w) => `<div>${escapeHtml(w)}</div>`).join("");
        }
        _BI_PRESET_DEFAULT_CARDS.forEach((def) => {
            const s = def.slot;
            const cardEl = box.querySelector(`[data-bp-card="${s}"]`);
            const cb = box.querySelector(`input[name="${s}_enabled"]`);
            if (cardEl && cb) {
                cardEl.style.opacity = cb.checked ? "1" : "0.52";
            }
            const iconVal = sanitizePresetIcon(box.querySelector(`#bp_${s}_icon`)?.value || "");
            const iconPreviewEl = box.querySelector(`[data-bp-icon-preview="${s}"]`);
            if (iconPreviewEl) iconPreviewEl.innerHTML = renderIconPreviewHtml(iconVal);
            box.querySelectorAll(`[data-bp-quick-icon][data-bp-slot="${s}"]`).forEach((btn) => {
                btn.classList.toggle("active", (btn.dataset.bpQuickIcon || "") === iconVal);
            });
            const addrVal = String(box.querySelector(`#bp_${s}_address`)?.value || "").trim();
            box.querySelectorAll(`[data-bp-quick-addr][data-bp-slot="${s}"]`).forEach((btn) => {
                btn.classList.toggle("active", (btn.dataset.bpQuickAddr || "") === addrVal);
            });
        });
    };

    box.querySelectorAll("[data-bp-quick-icon]").forEach((btn) => {
        btn.addEventListener("click", () => {
            const slot = btn.dataset.bpSlot;
            const inp = box.querySelector(`#bp_${slot}_icon`);
            if (inp) {
                inp.value = btn.dataset.bpQuickIcon || "";
                inp.setAttribute("aria-invalid", "false");
            }
            syncBiPresetsVisualState();
        });
    });

    box.querySelectorAll("[data-bp-icon-flag-select]").forEach((sel) => {
        sel.addEventListener("change", () => {
            const slot = sel.dataset.bpIconFlagSelect;
            const code = String(sel.value || "").trim();
            if (!code) return;
            const inp = box.querySelector(`#bp_${slot}_icon`);
            if (inp) {
                inp.value = countryCodeToEmoji(code);
                inp.setAttribute("aria-invalid", "false");
            }
            sel.value = "";
            syncBiPresetsVisualState();
        });
    });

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
        if (el && el.matches && el.matches("input")) {
            el.setAttribute("aria-invalid", "false");
        }
        syncBiPresetsVisualState();
    });
    box.addEventListener("change", syncBiPresetsVisualState);
    syncBiPresetsVisualState();

    wireTwoTapReset(box.querySelector("#resetBiPresetsBtn"), "↺ Сбросить до дефолта", () => {
        _BI_PRESET_DEFAULT_CARDS.forEach((def) => {
            const cb = box.querySelector(`input[name="${def.slot}_enabled"]`);
            if (cb) cb.checked = def.default_enabled;
            const ic = box.querySelector(`#bp_${def.slot}_icon`);
            if (ic) { ic.value = def.default_icon; ic.setAttribute("aria-invalid", "false"); }
            const t = box.querySelector(`#bp_${def.slot}_title`);
            if (t) { t.value = def.default_title; t.setAttribute("aria-invalid", "false"); }
            const b = box.querySelector(`#bp_${def.slot}_badge`);
            if (b) { b.value = def.default_badge; b.setAttribute("aria-invalid", "false"); }
            const a = box.querySelector(`#bp_${def.slot}_address`);
            if (a) { a.value = def.default_address; a.setAttribute("aria-invalid", "false"); }
            const p = box.querySelector(`#bp_${def.slot}_profile`);
            if (p) p.value = def.default_profile;
        });
        syncBiPresetsVisualState();
        showToast("Параметры карточек сброшены до дефолта");
    });

    const close = openModal("Авто-режим БИ (без JSON)", box, {
        restoreFocusSelector: "[data-sub-bi-presets-open]",
    });

    const collectAndValidateBiPresets = () => {
        const fd = new FormData(box);
        const nextEnabled = String(fd.get("enabled") || "off") === "on";
        const cardsPatch = {};
        const seenLabels = new Set();
        let enabledCount = 0;
        for (const def of _BI_PRESET_DEFAULT_CARDS) {
            const cEn = Boolean(fd.get(`${def.slot}_enabled`));
            const cIcon = sanitizePresetIcon(fd.get(`${def.slot}_icon`));
            const cTitle = sanitizePresetText(fd.get(`${def.slot}_title`), 60) || def.default_title;
            const cBadge = sanitizePresetText(fd.get(`${def.slot}_badge`), 30);
            const cAddr = String(fd.get(`${def.slot}_address`) || "").trim();
            const cProf = String(fd.get(`${def.slot}_profile`) || def.default_profile) === "fast" ? "fast" : "prod";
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
                if (nextEnabled) {
                    const displayTitle = composeDisplayTitle(cIcon, cTitle);
                    const normBadge = cBadge.toLowerCase() === "none" ? "" : cBadge.toLowerCase();
                    const lk = `${displayTitle.toLowerCase()}\u0000${normBadge}`;
                    if (seenLabels.has(lk)) {
                        if (titleEl) {
                            titleEl.setAttribute("aria-invalid", "true");
                            titleEl.focus();
                        }
                        showToast(`Дублируется название и бейдж: «${displayTitle}» — сделайте их разными`, "error");
                        return null;
                    }
                    seenLabels.add(lk);
                }
            }
            cardsPatch[def.slot] = {
                enabled: cEn,
                icon: cIcon,
                title: cTitle,
                badge: cBadge,
                address: cAddr,
                profile: cProf,
            };
        }
        if (nextEnabled && enabledCount === 0) {
            box.querySelector(`input[name="${_BI_PRESET_DEFAULT_CARDS[0].slot}_enabled"]`)?.focus();
            showToast("При включённом авто-режиме выберите хотя бы 1 карточку", "error");
            return null;
        }
        return { enabled: nextEnabled, cards: cardsPatch };
    };

    const persistBiPresets = async (biPresetsPayload) => {
        const res = await api.updateIncySettings({
            bi_presets: biPresetsPayload,
        });
        if (res && res.settings) {
            Object.assign(settingsState, res.settings);
        }
        showToast("Настройки авто-режима БИ сохранены");
    };

    const saveBiPresetsDirect = async (biPresetsPayload) => {
        const btn = box.querySelector("button[type='submit']");
        await withButtonLoading(btn, "Сохранение...", async () => {
            try {
                await persistBiPresets(biPresetsPayload);
                if (typeof onDone === "function") onDone();
                close();
            } catch (err) {
                showToast((err && err.message) || "Ошибка сохранения", "error");
            }
        });
    };

    const saveBiPresetsWithConfirm = (biPresetsPayload, confirmOpts) => {
        let saved = false;
        showConfirmModal({
            ...confirmOpts,
            restoreFocusSelector: "[data-sub-bi-presets-open]",
            onConfirm: async () => {
                await persistBiPresets(biPresetsPayload);
                saved = true;
            },
            onClose: () => {
                if (saved) {
                    if (typeof onDone === "function") onDone();
                    close();
                }
            },
        });
    };

    box.addEventListener("submit", async (e) => {
        e.preventDefault();
        const biPresetsPayload = collectAndValidateBiPresets();
        if (!biPresetsPayload) return;
        const nextEnabled = biPresetsPayload.enabled;
        if (!cur.enabled && nextEnabled) {
            saveBiPresetsWithConfirm(biPresetsPayload, {
                title: "Включить Авто-режим БИ для всех?",
                message: "Вместо карточек стран БИ пользователи получат настроенные авто-карточки (обычные ссылки без JSON).",
                confirmText: "Включить",
                cancelText: "Отмена",
            });
            return;
        }
        if (cur.enabled && !nextEnabled) {
            saveBiPresetsWithConfirm(biPresetsPayload, {
                title: "Вернуть карточки БИ по странам?",
                message: "Авто-карточки БИ скроются, в подписку вернутся отдельные карточки стран.",
                confirmText: "Вернуть страны",
                cancelText: "Отмена",
            });
            return;
        }
        await saveBiPresetsDirect(biPresetsPayload);
    });
}

function _formatBiRouteMeta(node, cdnType) {
    const isTf = cdnType === "cdn_turboflare";
    const cdnLabel = isTf ? "Turboflare" : "Yandex";
    const baseName = String(node.vless_name || node.name || "").trim();
    const resolved = _resolveBiRouteValues(
        isTf ? node.wi_turboflare_name : node.wi_yandex_name,
        isTf ? node.wi_turboflare_badge : node.wi_yandex_badge,
        baseName,
        cdnType
    );

    return {
        title: resolved.title || node.name || `#${node.id}`,
        badge: resolved.badge,
        tierLabel: `БИ · ${cdnLabel}`,
        tierClass: "chip-wi",
    };
}

function _buildSubscriptionRouteItems(nodes, savedOrders, draftOrders, settings, profileKey = "combo") {
    const includeStd = profileKey === "combo" || profileKey === "standard";
    const includeBi = profileKey === "combo" || profileKey === "bi";

    const exitNodes = (nodes || [])
        .filter((n) => n.role === "exit_node")
        .slice()
        .sort((a, b) => Number(a.id || 0) - Number(b.id || 0));
    const hiddenCdns = new Set(Array.isArray(settings.hidden_cdns) ? settings.hidden_cdns : []);
    const biCdns = _detectActiveBiCdns(nodes).filter((c) => !hiddenCdns.has(c));
    const autoCardsMap = settings.auto_cards || {};
    const stdAuto = autoCardsMap.standard || {
        key: "auto:standard",
        contour: "standard",
        mode: "off",
        title: "⚡ Авто · Стандарт",
        badge: "Автовыбор сервера",
        ping_url: "https://www.gstatic.com/generate_204",
    };
    const biAuto = autoCardsMap.bi || {
        key: "auto:bi",
        contour: "bi",
        mode: "off",
        title: "⚡ Авто · БЕЛЫЙ ИНТЕРНЕТ",
        badge: "Автовыбор сервера",
        ping_url: "https://www.gstatic.com/generate_204",
    };

    const itemsMap = new Map();
    const naturalKeys = [];

    const registerAutoCard = (cfg) => {
        if (!cfg || (cfg.mode || "off") === "off") return;
        const isStd = cfg.contour === "standard";
        itemsMap.set(cfg.key, {
            key: cfg.key,
            isAuto: true,
            autoCfg: cfg,
            contour: cfg.contour,
            cdn: null,
            isActive: true,
            mode: cfg.mode,
            title: cfg.title || cfg.default_title || (isStd ? "⚡ Авто · Стандарт" : "⚡ Авто · БЕЛЫЙ ИНТЕРНЕТ"),
            badge: cfg.badge || "",
            tierLabel: isStd ? "Стандарт · Авто" : "БИ · Авто",
            tierClass: isStd ? "chip-standard" : "chip-wi",
        });
        naturalKeys.push(cfg.key);
    };

    if (includeStd) {
        registerAutoCard(stdAuto);
        exitNodes.forEach((node) => {
            if (node.in_standard === false) return;
            const key = `exit:${node.id}:standard`;
            const flag = node.country_flag || node.location_code || "";
            itemsMap.set(key, {
                key,
                node,
                isAuto: false,
                contour: "standard",
                cdn: null,
                isActive: Boolean(node.is_active),
                flag,
                title: String(node.vless_name || node.name || `#${node.id}`).trim(),
                badge: String(node.server_description || "").trim().slice(0, 30),
                tierLabel: "Стандарт",
                tierClass: "chip-standard",
            });
            naturalKeys.push(key);
        });
    }

    const biPresets = _normalizeBiPresets(settings.bi_presets);
    const hasActiveBiExits = exitNodes.some((n) => Boolean(n.in_white_internet));
    const useYandexPresets = Boolean(biPresets.enabled && biCdns.includes("cdn_yandex") && hasActiveBiExits);

    if (includeBi) {
        if (biCdns.length && !useYandexPresets) registerAutoCard(biAuto);
        if (useYandexPresets) {
            biPresets.cards.forEach((card, idx) => {
                if (!card.enabled) return;
                const profShort = card.profile === "fast" ? "Тест-10" : "Прод";
                itemsMap.set(card.key, {
                    key: card.key,
                    isAuto: false,
                    isBiPreset: true,
                    presetCard: card,
                    presetIdx: idx,
                    contour: "bi",
                    cdn: "cdn_yandex",
                    isActive: true,
                    flag: card.icon || "",
                    title: card.title,
                    badge: card.badge,
                    tierLabel: `БИ · Авто · ${profShort}`,
                    tierClass: "chip-wi",
                });
                naturalKeys.push(card.key);
            });
        }
        biCdns.forEach((cdn) => {
            if (useYandexPresets && cdn === "cdn_yandex") return;
            exitNodes.forEach((node) => {
                if (!node.in_white_internet) return;
                const key = `exit:${node.id}:${cdn}`;
                const flag = node.country_flag || node.location_code || "";
                const meta = _formatBiRouteMeta(node, cdn);
                itemsMap.set(key, {
                    key,
                    node,
                    isAuto: false,
                    contour: "bi",
                    cdn,
                    isActive: Boolean(node.is_active),
                    flag,
                    title: meta.title,
                    badge: meta.badge,
                    tierLabel: meta.tierLabel,
                    tierClass: meta.tierClass,
                });
                naturalKeys.push(key);
            });
        });
    }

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
        const newRest = naturalKeys.filter((k) => !seen.has(k) && !itemsMap.get(k)?.isAuto);
        const result = [...kept, ...newRest];
        if (itemsMap.has("auto:standard") && !seen.has("auto:standard")) {
            const idx = result.findIndex((k) => k.endsWith(":standard"));
            result.splice(idx >= 0 ? idx : 0, 0, "auto:standard");
        }
        if (itemsMap.has("auto:bi") && !seen.has("auto:bi")) {
            const idx = result.findIndex((k) => k.startsWith("bi:preset:") || k.endsWith(":cdn_yandex") || k.endsWith(":cdn_turboflare"));
            if (idx >= 0) {
                result.splice(idx, 0, "auto:bi");
            } else {
                let afterStd = -1;
                for (let i = result.length - 1; i >= 0; i--) {
                    if (result[i] === "auto:standard" || result[i].endsWith(":standard")) {
                        afterStd = i;
                        break;
                    }
                }
                result.splice(afterStd >= 0 ? afterStd + 1 : 0, 0, "auto:bi");
            }
        }
        return result;
    };

    const savedList = savedOrders?.[profileKey];
    const effectiveSaved = Array.isArray(savedList) && savedList.length
        ? savedList
        : (profileKey !== "combo" && Array.isArray(savedOrders?.combo) ? savedOrders.combo : []);
    const normalizedSaved = normalizeOrder(effectiveSaved);
    const draftList = draftOrders?.[profileKey];
    const activeOrder = Array.isArray(draftList) ? normalizeOrder(draftList) : [...normalizedSaved];
    const hiddenNodes = exitNodes.filter((n) => {
        const stdVis = includeStd && n.in_standard !== false;
        const biVis = includeBi && biCdns.length > 0 && Boolean(n.in_white_internet);
        return !stdVis && !biVis;
    });
    const hiddenAutoCards = [
        ...(includeStd && (stdAuto.mode || "off") === "off" ? [stdAuto] : []),
        ...(includeBi && ((biAuto.mode || "off") === "off" || useYandexPresets) ? [biAuto] : []),
    ];
    return { itemsMap, activeOrder, normalizedSaved, hiddenNodes, hiddenAutoCards };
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

function _buildSubSettingsViewHtml(current, intervalOptionsHtml) {
    return `
        <section class="card">
            <h2 class="card-title">Оформление подписки (INCY / Happ)</h2>
            <div class="notice-box" id="subCardNoticePreview" style="flex-direction:column; align-items:flex-start; gap:4px; font-size:12px;"></div>
            <form id="subSettingsForm" class="field" style="gap:12px;" autocomplete="off">
                <div class="grid-2">
                    <div class="field">
                        <label for="subProfileTitle">Название (Profile-Title)</label>
                        <input id="subProfileTitle" name="profile_title" class="input" maxlength="120" value="${escapeHtml(current.profile_title || "")}" placeholder="\u2726 Just1k" autocomplete="off">
                    </div>
                    <div class="field">
                        <label for="subUpdateInterval">Автообновление (INCY / Happ)</label>
                        <select id="subUpdateInterval" name="profile_update_interval" class="input">${intervalOptionsHtml}</select>
                        <div class="meta-text">Заголовок Profile-Update-Interval (целые часы в INCY / Happ).</div>
                    </div>
                </div>
                <label for="subShowDevices" class="checkbox-row">
                    <input id="subShowDevices" name="profile_show_devices" type="checkbox" ${current.profile_show_devices ? "checked" : ""}>
                    <span>Показывать счётчик устройств в авто-статусе</span>
                </label>
                <div class="field">
                    <label for="subAnnounceMode">Баннер / Анонс (Announce)</label>
                    <select id="subAnnounceMode" name="announce_mode" class="input">
                        <option value="append" ${(current.announce_mode || "append") === "append" ? "selected" : ""}>Авто-статус (дни + ГБ) + дописать ваш текст</option>
                        <option value="replace" ${current.announce_mode === "replace" ? "selected" : ""}>Только ваш текст (заменить авто-статус)</option>
                    </select>
                </div>
                <div class="field">
                    <div class="row">
                        <label id="subAnnounceTextLabel" for="subAnnounce">Дополнительный текст баннера</label>
                        <span id="subAnnounceCounter" class="meta-text tabular">0 / 200</span>
                    </div>
                    <textarea id="subAnnounce" name="announce" class="textarea" maxlength="200" style="min-height:64px;" placeholder="Оставьте пустым — будет только авто-статус (дни + ГБ). Напишете текст — допишется снизу." autocomplete="off">${escapeHtml(current.announce || "")}</textarea>
                    <div id="subAnnounceHint" class="meta-text">Максимум 200 символов суммарно в Happ.</div>
                </div>
                <div class="field">
                    <label for="subAnnounceUrl">Ссылка анонса (Announce-Url)</label>
                    <input id="subAnnounceUrl" name="announce_url" class="input" maxlength="500" value="${escapeHtml(current.announce_url || "")}" placeholder="https://t.me/..." autocomplete="off" autocorrect="off" autocapitalize="none" spellcheck="false">
                </div>
                <div class="grid-2">
                    <div class="field">
                        <label for="subSupportUrl">Support-Url (кнопка «Поддержка»)</label>
                        <input id="subSupportUrl" name="support_url" class="input" maxlength="500" value="${escapeHtml(current.support_url || "")}" placeholder="По умолчанию из настроек бота" autocomplete="off" autocorrect="off" autocapitalize="none" spellcheck="false">
                    </div>
                    <div class="field">
                        <label for="subWebPageUrl">Profile-Web-Page-Url (сайт/бот)</label>
                        <input id="subWebPageUrl" name="web_page_url" class="input" maxlength="500" value="${escapeHtml(current.web_page_url || "")}" placeholder="По умолчанию ссылка на бота" autocomplete="off" autocorrect="off" autocapitalize="none" spellcheck="false">
                    </div>
                </div>
                <button type="submit" class="btn btn-primary">Сохранить оформление</button>
            </form>
        </section>

        <section id="subOrderCard" class="card" aria-labelledby="subOrderCardTitle">
            <div class="row">
                <h2 id="subOrderCardTitle" class="card-title">Сервера в подписке</h2>
                <span id="subOrderTotalChip" class="chip chip-muted tabular">0 поз.</span>
            </div>
            <div class="seg-tabs" role="tablist" aria-label="Для какого тарифа настраивается выдача">
                <button type="button" role="tab" class="seg-tab-btn" data-sub-order-profile="combo" aria-selected="false">
                    <span>Стандарт + БИ</span>
                    <span class="seg-dirty-dot" data-sub-dirty-dot="combo" hidden></span>
                </button>
                <button type="button" role="tab" class="seg-tab-btn" data-sub-order-profile="standard" aria-selected="false">
                    <span>Стандарт</span>
                    <span class="seg-dirty-dot" data-sub-dirty-dot="standard" hidden></span>
                </button>
                <button type="button" role="tab" class="seg-tab-btn" data-sub-order-profile="bi" aria-selected="false">
                    <span>БИ</span>
                    <span class="seg-dirty-dot" data-sub-dirty-dot="bi" hidden></span>
                </button>
            </div>
            <div id="subOrderProfileHint" class="meta-text"></div>
            <div id="subBiCdnsRow" class="sub-order-presets-row" style="gap:12px;" role="group" aria-label="Каналы БИ в выдаче" hidden></div>
            <div id="subOrderPresetsRow" class="sub-order-presets-row" role="group" aria-label="Быстрые шаблоны сортировки"></div>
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

        <section class="card" aria-labelledby="subStubsCardTitle">
            <div class="row">
                <h2 id="subStubsCardTitle" class="card-title">Тексты заглушек</h2>
                <button id="resetAllStubsBtn" type="button" class="btn-link-reset">↺ Сбросить все</button>
            </div>
            <div class="meta-text">Что видит пользователь в приложении, когда закончился трафик, срок подписки или лимит устройств.</div>
            <div class="seg-tabs seg-tabs-2" role="tablist" aria-label="Группы заглушек">
                <button type="button" role="tab" class="seg-tab-btn" data-sub-stub-group="full" aria-selected="false">Нет доступа (экран)</button>
                <button type="button" role="tab" class="seg-tab-btn" data-sub-stub-group="inline" aria-selected="false">Второй тариф в списке</button>
            </div>
            <div id="subStubsList" class="stub-list"></div>
        </section>
    `;
}

function _renderSubNoticePreview(body) {
    const noticeEl = body.querySelector("#subCardNoticePreview");
    const announceModeEl = body.querySelector("#subAnnounceMode");
    const announceTextareaEl = body.querySelector("#subAnnounce");
    const announceLabelEl = body.querySelector("#subAnnounceTextLabel");
    const announceCounterEl = body.querySelector("#subAnnounceCounter");
    const announceHintEl = body.querySelector("#subAnnounceHint");

    const title = String(body.querySelector("#subProfileTitle")?.value || "\u2726 Just1k").trim() || "\u2726 Just1k";
    const interval = Number(body.querySelector("#subUpdateInterval")?.value ?? 6);
    const showDev = Boolean(body.querySelector("#subShowDevices")?.checked);
    const annMode = String(announceModeEl?.value || "append");
    const customAnnounce = String(announceTextareaEl?.value || "").trim();

    if (annMode === "replace") {
        announceLabelEl.textContent = "Текст баннера (вместо авто-статуса)";
        announceTextareaEl.placeholder = "Заменит авто-статус полностью. Пусто = останется авто-статус.";
    } else {
        announceLabelEl.textContent = "Дополнительный текст баннера";
        announceTextareaEl.placeholder = "Оставьте пустым — будет только авто-статус (дни + ГБ). Напишете текст — допишется снизу.";
    }

    const composed = _composeAnnouncePreviewText({ mode: annMode, customText: customAnnounce, showDev });
    announceCounterEl.textContent = `${composed.length} / 200`;
    announceCounterEl.style.color = composed.length >= 200 ? "var(--accent-amber)" : "";
    if (annMode === "append" && customAnnounce && composed.length >= 200) {
        announceHintEl.textContent = "В сумме с авто-статусом достигнут лимит Happ (200 симв.) — хвост обрежется.";
        announceHintEl.style.color = "var(--accent-amber)";
    } else {
        announceHintEl.textContent = "Максимум 200 символов суммарно в Happ.";
        announceHintEl.style.color = "";
    }

    const annHtml = escapeHtml(composed).replaceAll("\n", "<br>");
    noticeEl.innerHTML = `
        <strong>Пример карточки в INCY / Happ:</strong>
        <span><b>${escapeHtml(title)}</b> <span class="muted">(Profile-Title, автообновление ${escapeHtml(String(interval))} ч)</span></span>
        <span><span class="mono">${annHtml}</span> <span class="muted">(Announce)</span></span>
        <span>Кнопки: <b>Поддержка</b> (Support-Url) • <b>Канал / Бот</b> (Announce-Url)</span>
    `;
}

function _createSubOrderSortable({
    body,
    orderListEl,
    saveBarEl,
    totalChipEl,
    liveStatusEl,
    draftOrders,
    onEditItem,
    signal,
    abortCtrl,
}) {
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
        return cur.length !== baselineOrder.length || cur.some((k, idx) => k !== baselineOrder[idx]);
    };

    const syncPositionsAndControls = () => {
        const rows = getOrderRows();
        rows.forEach((row, idx) => {
            const posEl = row.querySelector(".sub-order-pos");
            if (posEl) posEl.textContent = String(idx + 1);
        });
        const dirty = isOrderDirty();
        draftOrders[currentOrderProfile] = dirty ? getCurrentKeys() : null;
        saveBarEl.hidden = !dirty;
        totalChipEl.textContent = `${rows.length} поз.`;
        body.querySelectorAll("[data-sub-dirty-dot]").forEach((dot) => {
            dot.hidden = !Array.isArray(draftOrders[dot.dataset.subDirtyDot]);
        });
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

    const moveRowToIndex = (row, targetIdx) => {
        const rows = getOrderRows();
        const idx = rows.indexOf(row);
        const clamped = Math.max(0, Math.min(rows.length - 1, targetIdx));
        if (idx < 0 || clamped === idx) return false;
        const refNode = clamped < idx ? rows[clamped] : rows[clamped].nextElementSibling;
        _moveNodeAtomically(orderListEl, row, refNode);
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
            if (pointerInListY < sibling.offsetTop + sibling.offsetHeight / 2) return sibling;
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
            markerY = prev ? (prev.getBoundingClientRect().bottom + refRect.top) / 2 : refRect.top - 4;
        } else {
            const last = rows[rows.length - 1] === dragged ? dragged.previousElementSibling : rows[rows.length - 1];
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
        const { row, handle, started, refNode, pointerId } = activeDrag;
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
        row.style.transform = "";
        if (commit && refNode !== row && refNode !== row.nextElementSibling) {
            _moveNodeAtomically(orderListEl, row, refNode);
            syncPositionsAndControls();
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
        row.className = `sub-order-item${item.isActive ? "" : " is-disabled-node"}`;
        row.setAttribute("role", "listitem");
        row.dataset.key = item.key;

        const handleBtn = document.createElement("button");
        handleBtn.type = "button";
        handleBtn.className = "sub-drag-handle";
        handleBtn.setAttribute("aria-label", `Переместить ${item.title} (${item.tierLabel})`);
        handleBtn.setAttribute("aria-pressed", "false");
        handleBtn.innerHTML = _DRAG_ICON;

        const iconHtml = item.isAuto
            ? `<span class="auto-bolt-badge" aria-hidden="true">${_BOLT_ICON}</span>`
            : item.isBiPreset
                ? (item.flag ? renderFlagHtml(item.flag, 18) : "")
                : renderFlagHtml(item.flag, 18);
        const displayTitle = item.isAuto ? item.title.replace(/^⚡\s*/, "") : item.title;
        const metaChips = item.isAuto
            ? `<span class="chip ${item.tierClass}">${escapeHtml(item.tierLabel)}</span><span class="chip ${item.mode === "all" ? "chip-ok" : "chip-warn"}">${item.mode === "all" ? "Вкл" : "Выкл"}</span>`
            : item.isBiPreset
                ? `<span class="chip ${item.tierClass}">${escapeHtml(item.tierLabel)}</span>${item.presetCard?.address ? `<span class="chip chip-muted mono">${escapeHtml(item.presetCard.address)}</span>` : ""}`
                : `<span class="chip ${item.tierClass}">${escapeHtml(item.tierLabel)}</span>${!item.isActive ? `<span class="chip chip-warn">Выкл</span>` : ""}`;

        const editBtn = document.createElement("button");
        editBtn.type = "button";
        editBtn.className = "sub-order-edit-btn";
        editBtn.setAttribute("aria-label", `Настроить ${item.title}`);
        editBtn.innerHTML = `
            <span class="sub-order-main-col">
                <span class="sub-order-title-group">
                    <span class="sub-order-pos">1</span>
                    ${iconHtml}
                    <span class="sub-order-title">${escapeHtml(displayTitle)}</span>
                </span>
                <span class="sub-order-meta">
                    ${metaChips}
                    ${item.badge ? `<span class="sub-order-badge-note" title="${escapeHtml(item.badge)}">${escapeHtml(item.badge)}</span>` : ""}
                </span>
                <span class="sub-order-kbd-hint" aria-hidden="true">Space — захватить · ↑↓ — сдвиг · Esc — отмена</span>
            </span>
            <span class="sub-order-chevron" aria-hidden="true">${_CHEVRON_ICON}</span>
        `;
        editBtn.addEventListener("click", () => onEditItem(item));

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
                moveRowToIndex(row, getOrderRows().indexOf(row) - 1);
                handleBtn.focus({ preventScroll: true });
            } else if (e.key === "ArrowDown") {
                e.preventDefault();
                moveRowToIndex(row, getOrderRows().indexOf(row) + 1);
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

    const applySortedOrder = (newKeys) => {
        const rowByKey = new Map(getOrderRows().map((el) => [el.dataset.key, el]));
        newKeys.forEach((k) => {
            const row = rowByKey.get(k);
            if (row) _moveNodeAtomically(orderListEl, row, null);
        });
        syncPositionsAndControls();
    };

    return {
        closeMoveMenu,
        getCurrentKeys,
        getCurrentItemsMap: () => currentItemsMap,
        getBaselineOrder: () => baselineOrder,
        applySortedOrder,
        renderList(itemsMap, activeOrder, normalizedSaved) {
            currentItemsMap = itemsMap;
            baselineOrder = normalizedSaved;
            orderListEl.innerHTML = "";
            if (!activeOrder.length) {
                orderListEl.innerHTML = `<div class="muted" style="text-align:center; padding:16px;">Нет маршрутов для этого тарифа. Включите Стандарт, БИ или карточку «Авто».</div>`;
            } else {
                activeOrder.forEach((key) => {
                    const item = itemsMap.get(key);
                    if (item) orderListEl.appendChild(buildOrderRow(item));
                });
            }
            syncPositionsAndControls();
        },
    };
}

function _renderHiddenSubNodesBlock({
    hiddenNodesEl,
    hiddenAutoCards,
    hiddenNodes,
    prof,
    current,
    getAllNodes,
    renderOrderSection,
    handleLocationSaved,
}) {
    if (!hiddenAutoCards.length && !hiddenNodes.length) {
        hiddenNodesEl.hidden = true;
        hiddenNodesEl.innerHTML = "";
        return;
    }
    hiddenNodesEl.hidden = false;
    hiddenNodesEl.innerHTML = `<div class="meta-text">Скрыты для «${escapeHtml(_PROFILE_LABELS[prof] || prof)}» (тап — настроить)</div>`;
    hiddenAutoCards.forEach((cfg) => {
        const btn = document.createElement("button");
        btn.type = "button";
        btn.className = "sub-hidden-node-row";
        const autoTitle = cfg.title || cfg.default_title || (cfg.contour === "standard" ? "⚡ Авто · Стандарт" : "⚡ Авто · БЕЛЫЙ ИНТЕРНЕТ");
        const autoStatusChip = (cfg.mode || "off") !== "off"
            ? `<span class="chip chip-warn" style="padding:2px 8px; font-size:11px;">JSON · Подавлена</span>`
            : `<span class="chip chip-muted" style="padding:2px 8px; font-size:11px;">Авто · Выкл</span>`;
        btn.innerHTML = `
            <span style="display:flex; align-items:center; gap:8px; min-width:0;">
                <span class="auto-bolt-badge" aria-hidden="true">${_BOLT_ICON}</span>
                <span style="font-weight:600; color:var(--text-primary);">${escapeHtml(autoTitle)}</span>
                ${autoStatusChip}
            </span>
            <span class="sub-order-chevron" aria-hidden="true">${_CHEVRON_ICON}</span>
        `;
        btn.addEventListener("click", () => _openAutoCardModal(cfg, current, getAllNodes(), renderOrderSection));
        hiddenNodesEl.appendChild(btn);
    });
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
}

function _presetSortRank(preset, item) {
    if (preset === "std_first") {
        return item.isAuto
            ? (item.contour === "standard" ? 0 : 2)
            : (item.contour === "standard" ? 1 : item.cdn === "cdn_yandex" ? 3 : 4);
    }
    if (preset === "bi_first") {
        return item.isAuto
            ? (item.contour === "bi" ? 0 : 3)
            : (item.cdn === "cdn_yandex" ? 1 : item.cdn === "cdn_turboflare" ? 2 : 4);
    }
    if (preset === "yandex_first") {
        return item.isAuto ? 0 : (item.cdn === "cdn_yandex" ? 1 : 2);
    }
    if (preset === "auto_top") {
        return item.isAuto ? 0 : (item.isBiPreset ? 1 : 2);
    }
    return item.isAuto
        ? (item.contour === "standard" ? 0 : 1)
        : (item.contour === "standard" ? 2 : item.cdn === "cdn_yandex" ? 3 : 4);
}

function _renderSubStubsSection(body, current) {
    const stubsListEl = body.querySelector("#subStubsList");
    const resetAllStubsBtn = body.querySelector("#resetAllStubsBtn");
    const activeGroup = currentStubGroup || "full";
    body.querySelectorAll("[data-sub-stub-group]").forEach((btn) => {
        const active = btn.dataset.subStubGroup === activeGroup;
        btn.classList.toggle("active", active);
        btn.setAttribute("aria-selected", String(active));
    });
    const allStubs = Array.isArray(current.stubs) ? current.stubs : [];
    const anyModified = allStubs.some(
        (s) =>
            s.title !== s.default_title ||
            (s.desc || "") !== (s.default_desc || "") ||
            (s.announce ?? null) !== (s.default_announce ?? null)
    );
    if (resetAllStubsBtn) resetAllStubsBtn.disabled = !anyModified;

    const items = allStubs.filter((s) => s.group === activeGroup);
    stubsListEl.innerHTML = "";
    items.forEach((stub) => {
        const isModified =
            stub.title !== stub.default_title ||
            (stub.desc || "") !== (stub.default_desc || "") ||
            (stub.announce ?? null) !== (stub.default_announce ?? null);
        const btn = document.createElement("button");
        btn.type = "button";
        btn.className = "stub-row";
        const subLine =
            stub.default_announce != null
                ? `${_formatStubPreviewText(stub.title)} · ${_formatStubPreviewText(stub.announce)}`
                : `${_formatStubPreviewText(stub.title)} (${_formatStubPreviewText(stub.desc)})`;
        btn.innerHTML = `
            <span class="stub-row-main">
                <span class="stub-row-title">
                    <span>${escapeHtml(stub.label)}</span>
                    ${isModified ? `<span class="chip chip-ok" style="padding:1px 6px; font-size:10px;">Изменено</span>` : ""}
                </span>
                <span class="stub-row-sub">${escapeHtml(subLine)}</span>
            </span>
            <span class="sub-order-chevron" aria-hidden="true">${_CHEVRON_ICON}</span>
        `;
        btn.addEventListener("click", () => _openStubModal(stub, current, () => _renderSubStubsSection(body, current)));
        stubsListEl.appendChild(btn);
    });
}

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
                const enabledPresetsCount = biPresetsCfg.cards.filter((c) => c.enabled).length;
                const biAutoStatus = biPresetsCfg.enabled
                    ? (hiddenSet.has("cdn_yandex") ? "Вкл (Yandex скрыт)" : `Вкл (${enabledPresetsCount})`)
                    : "Выкл";
                const biAutoBtnHtml = `<button type="button" class="pill-btn" data-sub-bi-presets-open="1">⚡ Авто БИ: ${biAutoStatus}</button>`;
                const warnHtml = allHidden
                    ? `<span class="meta-text" style="color:var(--accent-amber);">Оба канала скрыты. Пользователям только с БИ сохранится старый список</span>`
                    : "";
                biCdnsRowEl.innerHTML = `<span class="meta-text">Каналы БИ:</span>${togglesHtml}${biAutoBtnHtml}${warnHtml}`;
            }
        }
        if (presetsRowEl) {
            const presetButtons = prof === "combo"
                ? [["std_first", "Стандарт, затем БИ"], ["bi_first", "БИ, затем Стандарт"], ["by_country", "По странам"]]
                : prof === "standard"
                    ? [["auto_top", "Авто наверх"], ["by_country", "По странам"]]
                    : [["yandex_first", "Сначала Yandex"], ["auto_top", "Авто наверх"], ["by_country", "По странам"]];
            presetsRowEl.innerHTML = `<span class="meta-text">Собрать:</span>${presetButtons.map(([id, label]) => `<button type="button" class="pill-btn" data-sub-preset="${id}">${escapeHtml(label)}</button>`).join("")}`;
        }

        const { itemsMap, activeOrder, normalizedSaved, hiddenNodes, hiddenAutoCards } = _buildSubscriptionRouteItems(
            getAllNodes(),
            savedOrders,
            draftOrders,
            current,
            prof
        );
        sortable.renderList(itemsMap, activeOrder, normalizedSaved);
        _renderHiddenSubNodesBlock({
            hiddenNodesEl,
            hiddenAutoCards,
            hiddenNodes,
            prof,
            current,
            getAllNodes,
            renderOrderSection,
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
        signal,
        abortCtrl,
        onEditItem: (item) => {
            if (item.isAuto) {
                _openAutoCardModal(item.autoCfg, current, getAllNodes(), renderOrderSection);
            } else if (item.isBiPreset) {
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
                if (a.isAuto !== b.isAuto) return a.isAuto ? -1 : 1;
                if (a.isAuto && b.isAuto) return _presetSortRank(preset, a) - _presetSortRank(preset, b);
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
            _renderSubStubsSection(body, current);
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
                    _renderSubStubsSection(body, current);
                    showToast("Все заглушки сброшены до дефолта");
                } catch (err) {
                    showToast(err.message || "Не удалось сбросить заглушки", "error");
                }
            },
        });
    });

    _bindSubSettingsForm(body, current, renderOrderSection);
    renderOrderSection();
    _renderSubStubsSection(body, current);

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

function _nodeScopeLabels(node) {
    if (node.role === "exit_node") {
        const hasStd = node.in_standard !== false;
        const hasBi = Boolean(node.in_white_internet);
        const items = [];
        if (hasStd) items.push(`<span class="node-scope-item">Стандарт</span>`);
        if (hasBi) items.push(`<span class="node-scope-item is-bi">БИ</span>`);
        if (!hasStd && !hasBi) items.push(`<span class="node-scope-item">Скрыта</span>`);
        return items.join("");
    }
    if (node.role === "eu_hub") {
        return `<span class="node-scope-item">Мост</span>`;
    }
    const caps = Array.isArray(node.capabilities) ? node.capabilities : [];
    const links = node.links && typeof node.links === "object" ? node.links : {};
    const hasStd = caps.includes("vless") || caps.includes("standard") || Boolean(links.standard && Object.keys(links.standard).length);
    const hasBi = caps.includes("white_internet") || Boolean(links.bi && Object.keys(links.bi).length);
    const items = [];
    if (hasStd) items.push(`<span class="node-scope-item">Стандарт</span>`);
    if (hasBi) items.push(`<span class="node-scope-item is-bi">БИ</span>`);
    if (node.std_fp) items.push(`<span class="node-scope-item">FP ${escapeHtml(node.std_fp)}</span>`);
    if (node.fragment_enabled) items.push(`<span class="node-scope-item">Фрагм.</span>`);
    return items.join("");
}

function _openAddNodeModal(onReload, onSelectNode) {
    const form = document.createElement("form");
    form.className = "field";
    form.style.gap = "12px";
    form.autocomplete = "off";
    form.innerHTML = `
        <div class="field">
            <label for="addApiUrl">URL API ноды</label>
            <input id="addApiUrl" name="api_url" class="input" type="url" required placeholder="https://node.domain.com:8444" autocomplete="off" autocorrect="off" autocapitalize="none" spellcheck="false">
        </div>
        <div class="field">
            <label for="addApiKey">API Токен</label>
            <input id="addApiKey" name="api_key" class="input" type="password" required placeholder="Bearer / X-API-Key токен" autocomplete="new-password" autocorrect="off" autocapitalize="none" spellcheck="false">
        </div>
        <div class="grid-2">
            <div class="field">
                <label for="addName">Название (опционально)</label>
                <input id="addName" name="name" class="input" type="text" maxlength="255" autocomplete="off">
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

function _nodeAlertBadges(node) {
    const badges = [];
    const errCount = Number(node.module_errors_count || 0);
    if (errCount > 0) {
        badges.push(`<span class="chip chip-err">Ошибки: ${errCount}</span>`);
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

function _nodeMetricsLine(node) {
    const groups = [];
    const sys = node.system_load && typeof node.system_load === "object" ? node.system_load : null;
    if (sys && (sys.cpu_percent != null || sys.ram_percent != null)) {
        const formatPct = (val) => {
            const num = Number(val);
            if (!Number.isFinite(num)) return "—";
            return num < 10 ? num.toFixed(1).replace(/\.0$/, "") : String(Math.round(num));
        };
        const cpu = sys.cpu_percent != null ? Number(sys.cpu_percent) : null;
        const ram = sys.ram_percent != null ? Number(sys.ram_percent) : null;
        const maxLoad = Math.max(
            cpu !== null && Number.isFinite(cpu) ? cpu : 0,
            ram !== null && Number.isFinite(ram) ? ram : 0
        );
        const loadCls = maxLoad >= 95 ? " is-err" : maxLoad >= 85 ? " is-warn" : "";
        const loadParts = [];
        if (cpu !== null) loadParts.push(`<span class="node-metric-part${loadCls}">CPU ${formatPct(cpu)}%</span>`);
        if (ram !== null) loadParts.push(`<span class="node-metric-part${loadCls}">RAM ${formatPct(ram)}%</span>`);
        if (sys.load_1m != null && Number.isFinite(Number(sys.load_1m))) {
            const la = Number(sys.load_1m);
            const cores = Math.max(1, Number(sys.cpu_cores || 1));
            if (la >= cores * 0.85) {
                loadParts.push(`<span class="node-metric-part">LA ${la.toFixed(2)}</span>`);
            }
        }
        if (loadParts.length) {
            groups.push(`<span class="node-metrics-load">${loadParts.join("")}</span>`);
        }
    }
    const tl = node.traffic_limit && typeof node.traffic_limit === "object" ? node.traffic_limit : null;
    if (tl && (Number(tl.limit_bytes || 0) > 0 || Number(tl.used_bytes || 0) > 0)) {
        const unitBytes = Number(tl.unit_bytes) || (1024 ** 3);
        const unitLabel = tl.unit === "gb" ? "ГБ" : "ГиБ";
        const usedNum = Number(tl.used_bytes || 0) / unitBytes;
        const usedStr = (usedNum >= 100 ? usedNum.toFixed(1) : usedNum.toFixed(2)).replace(/\.?0+$/, "");
        if (Number(tl.limit_bytes || 0) > 0) {
            const limitNum = Math.round(Number(tl.limit_bytes) / unitBytes);
            const pctRaw = Number(tl.pct || 0);
            const pctNum = Number.isFinite(pctRaw) ? pctRaw : 0;
            const pctStr = pctNum.toFixed(pctNum < 10 ? 1 : 0).replace(/\.0$/, "");
            const scale = (Math.max(0, Math.min(100, pctNum)) / 100).toFixed(4);
            const stateCls = tl.exceeded || pctNum >= 90 ? " is-err" : pctNum >= 80 ? " is-warn" : "";
            groups.push(
                `<span class="node-metrics-traffic">`
                + `<span class="node-metric-part">Трафик ${usedStr} / ${limitNum} ${unitLabel}</span>`
                + `<span class="node-traffic-meter" aria-hidden="true"><span class="node-traffic-meter-fill${stateCls}" style="transform:scaleX(${scale})"></span></span>`
                + `<span class="node-metric-pct${stateCls}">${pctStr}%</span>`
                + `</span>`
            );
        } else {
            groups.push(
                `<span class="node-metrics-traffic">`
                + `<span class="node-metric-part">Трафик ${usedStr} ${unitLabel}</span>`
                + `</span>`
            );
        }
    }
    return groups.length ? `<span class="node-metrics-line">${groups.join("")}</span>` : "";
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
        <section class="card nodes-ledger-card">
            <div class="nodes-ledger-head">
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
                    <button type="button" class="pill-btn ${currentFilter === "all" ? "active" : ""}" data-filter="all" aria-pressed="${currentFilter === "all" ? "true" : "false"}">Все <span class="pill-count">${counts.all}</span></button>
                    <button type="button" class="pill-btn ${currentFilter === "problems" ? "active" : ""}" data-filter="problems" aria-pressed="${currentFilter === "problems" ? "true" : "false"}">Проблемы <span class="pill-count">${counts.problems}</span></button>
                    <button type="button" class="pill-btn ${currentFilter === "ru_hub" ? "active" : ""}" data-filter="ru_hub" aria-pressed="${currentFilter === "ru_hub" ? "true" : "false"}">RU Hub <span class="pill-count">${counts.ru_hub}</span></button>
                    <button type="button" class="pill-btn ${currentFilter === "eu_hub" ? "active" : ""}" data-filter="eu_hub" aria-pressed="${currentFilter === "eu_hub" ? "true" : "false"}">EU Hub <span class="pill-count">${counts.eu_hub}</span></button>
                    <button type="button" class="pill-btn ${currentFilter === "exit_node" ? "active" : ""}" data-filter="exit_node" aria-pressed="${currentFilter === "exit_node" ? "true" : "false"}">Exit <span class="pill-count">${counts.exit_node}</span></button>
                </div>
            </div>
            <div id="nodesListContainer" class="nodes-ledger-list"></div>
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
                    if (probed === 0) {
                        showToast(
                            "Нет активных нод для опроса. Откройте нужную ноду для ручной проверки.",
                            "warn"
                        );
                    } else if (probed > 0 && succeeded === 0) {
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
                    } else if (probed > 0) {
                        showToast(`Опрошено ${succeeded}/${probed} — все ОК`);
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
        const scopeLabels = _nodeScopeLabels(node);
        const alertBadges = _nodeAlertBadges(node);
        const metricsLine = _nodeMetricsLine(node);
        const checkText = formatRelativeTime(node.last_successful_check);
        const row = document.createElement("button");
        row.type = "button";
        row.className = "node-row card-btn";
        row.innerHTML = `
            <span class="node-row-head">
                <span class="node-compact-title">
                    ${renderFlagHtml(node.country_flag || node.location_code || "", 20)}
                    <span class="node-compact-name">${escapeHtml(node.name)}</span>
                    <span class="node-row-id">#${node.id}</span>
                </span>
                <span class="node-row-status">
                    <span class="chip ${health.cls}">${escapeHtml(health.text)}</span>
                    <span class="node-chevron" aria-hidden="true">›</span>
                </span>
            </span>
            <span class="node-row-sub">
                <span class="node-domain-line"><span class="node-role-inline">${escapeHtml(roleLabel(node.role))}</span><span class="node-row-domain">${escapeHtml(node.domain || node.api_url)}</span></span>
                <span class="node-row-check" title="Последняя успешная проверка">${escapeHtml(checkText)}</span>
            </span>
            ${scopeLabels || alertBadges ? `
                <span class="node-row-tags">
                    ${scopeLabels ? `<span class="node-scope-list">${scopeLabels}</span>` : ""}
                    ${alertBadges ? `<span class="nodes-badges-group">${alertBadges}</span>` : ""}
                </span>
            ` : ""}
            ${metricsLine}
        `;

        row.addEventListener("click", () => {
            if (typeof onSelectNode === "function") {
                onSelectNode(node.id);
            }
        });

        listEl.appendChild(row);
    });
}
