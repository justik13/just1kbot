import { api } from "../api.js?v=2.8.0";
import {
    escapeHtml,
    openModal,
    renderCountryFlagField,
    renderFlagHtml,
    showConfirmModal,
    showToast,
    wireCountryFlagFields,
    wireTwoTapReset,
    withButtonLoading,
} from "../ui.js?v=2.8.0";

export function _isNodeActiveExit(n) {
    return Boolean(
        n
        && n.role === "exit_node"
        && n.is_active
        && (!n.lifecycle_status || n.lifecycle_status === "ACTIVE")
    );
}

export function _composeAnnouncePreviewText({ mode, customText, showDev }) {
    const devStd = showDev ? " • устр. 1/2" : "";
    const devBi = showDev ? " • устр. 1/1" : "";
    const autoText = `Стандарт: 6 дн. • ∞${devStd}\nБелый интернет: 29 дн. • 0/50 ГБ${devBi}`;
    const custom = String(customText || "").trim();
    if (!custom) return autoText.slice(0, 200);
    if (mode === "replace") return custom.slice(0, 200);
    return `${autoText}\n${custom}`.slice(0, 200);
}

export function _formatStubPreviewText(raw, botName = "just1k_bot") {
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
    const focusPill = `<span class="chip chip-ok" style="padding:1px 8px; font-size:11px;">Открыта из списка</span>`;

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
            <span>Участвует в авто-пуле БИ</span>
        </label>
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
        const lines = [];
        if (stdOn) {
            lines.push(`<div><b>Стандарт:</b> ${renderFlagHtml(flagVal, 16)} ${escapeHtml(stdName)}${stdBadge ? ` <span class="muted">(${escapeHtml(stdBadge)})</span>` : ""}</div>`);
        }
        if (wiOn) {
            lines.push(`<div><b>БИ:</b> Участвует в авто-пуле</div>`);
        }
        if (!lines.length) {
            lines.push(`<div class="muted">Локация скрыта из всех подписок</div>`);
        } else if (!activeOn) {
            lines.push(`<div style="color:var(--accent-amber);">Нода выключена — клиентам сейчас не выдаётся</div>`);
        }
        previewEl.innerHTML = `<div class="meta-text">Как будет выглядеть в клиенте:</div>${lines.join("")}`;
    };
    wireCountryFlagFields(box);
    box.addEventListener("input", refreshLocPreview);
    box.addEventListener("change", refreshLocPreview);
    refreshLocPreview();
    const close = openModal(`${node.name} (#${node.id})`, box);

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

export function _openStubModal(stub, settingsState, onDone) {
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
                if (res && res.settings) Object.assign(settingsState, res.settings);
                showToast("Заглушка сохранена");
                close();
                if (typeof onDone === "function") onDone();
            } catch (err) {
                showToast(err.message || "Ошибка сохранения заглушки", "error");
            }
        });
    });
}
