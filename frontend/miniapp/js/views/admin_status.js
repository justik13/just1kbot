import { api } from "../api.js?v=2.8.0";
import {
    escapeHtml,
    formatRelativeTime,
    renderFlagHtml,
    showToast,
    withButtonLoading,
} from "../ui.js?v=2.8.0";

const _LIVE_STATE_META = {
    ok: { label: "Работает", cls: "chip-ok" },
    partial: { label: "Перебои", cls: "chip-warn" },
    checking: { label: "Проверка", cls: "chip-warn" },
    down: { label: "Сбой", cls: "chip-err" },
    maintenance: { label: "Техработы", cls: "chip-muted" },
};

const _CHEVRON_UP_SVG = `<svg class="icon-svg" width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.5" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M18 15l-6-6-6 6"/></svg>`;
const _CHEVRON_DOWN_SVG = `<svg class="icon-svg" width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.5" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M6 9l6 6 6-6"/></svg>`;
const _GLOBE_SVG = `<svg class="icon-svg" width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.5" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><circle cx="12" cy="12" r="9"/><path d="M3 12h18M12 3a14 14 0 0 1 0 18M12 3a14 14 0 0 0 0 18"/></svg>`;

let _statusViewReqId = 0;

function _formatIncidentDuration(sec) {
    const s = Math.max(0, Number(sec || 0));
    if (s < 60) return "меньше 1 мин";
    const mins = Math.floor(s / 60);
    if (mins < 60) return `${mins} мин`;
    const hours = Math.floor(mins / 60);
    const rem = mins % 60;
    if (hours < 24) return rem ? `${hours} ч ${rem} мин` : `${hours} ч`;
    const days = Math.floor(hours / 24);
    const remH = hours % 24;
    return remH ? `${days} дн. ${remH} ч` : `${days} дн.`;
}

function _isoToMskInput(iso) {
    if (!iso) return "";
    const dt = new Date(iso);
    if (Number.isNaN(dt.getTime())) return "";
    const msk = new Date(dt.getTime() + 3 * 3600 * 1000);
    const pad = (n) => String(n).padStart(2, "0");
    return `${msk.getUTCFullYear()}-${pad(msk.getUTCMonth() + 1)}-${pad(msk.getUTCDate())}T${pad(msk.getUTCHours())}:${pad(msk.getUTCMinutes())}`;
}

function _renderRowMark(row) {
    if (row.kind === "infra") {
        return `<span class="status-admin-mark" aria-hidden="true">${_GLOBE_SVG}</span>`;
    }
    return renderFlagHtml(row.country_code || "\u{1F310}", 18);
}

function _buildDraftFromResponse(data) {
    const cfg = data && data.config ? data.config : {};
    const banner = cfg.banner || {};
    const rows = Array.isArray(data && data.rows) ? data.rows : [];
    return {
        banner: {
            enabled: Boolean(banner.enabled),
            level: ["info", "warn", "down"].includes(banner.level) ? banner.level : "warn",
            text: String(banner.text || ""),
            ends_at: _isoToMskInput(banner.ends_at),
        },
        tg_show_all: Boolean(cfg.tg_show_all),
        rows: rows.map((r) => ({
            key: String(r.key || ""),
            kind: String(r.kind || "exit"),
            server_id: r.server_id ?? null,
            admin_name: String(r.admin_name || r.key || ""),
            country_code: String(r.country_code || ""),
            auto_name: String(r.auto_name || ""),
            custom_name: String(r.custom_name || ""),
            visible: r.visible !== undefined ? Boolean(r.visible) : !r.hidden,
            is_new: Boolean(r.is_new),
            mode: r.mode === "maintenance" ? "maintenance" : "auto",
            live_state: String(r.live_state || "maintenance"),
        })),
    };
}

function _isBannerEndsPast(draftBanner) {
    if (!draftBanner.enabled || !draftBanner.ends_at) return false;
    const raw = draftBanner.ends_at.trim();
    if (!raw) return false;
    const endsIso = raw.length === 16 ? `${raw}:00+03:00` : `${raw}+03:00`;
    const endsMs = new Date(endsIso).getTime();
    return Number.isFinite(endsMs) && endsMs <= Date.now();
}

function _buildHistoryHtml(data) {
    const list = Array.isArray(data.incidents) ? data.incidents : [];
    const uptimePct = Number(data.uptime_30d_pct ?? 100);
    const pctStr = uptimePct >= 100 ? "100%" : `${uptimePct.toFixed(2)}%`;
    const openCount = Number(data.open_count || 0);

    return `
        <div class="grid-2">
            <div class="pulse-card">
                <span class="pulse-label">Аптайм за 30 дн.</span>
                <span class="pulse-val">${escapeHtml(pctStr)}</span>
            </div>
            <div class="pulse-card">
                <span class="pulse-label">Сбоев за 30 дн.</span>
                <span class="pulse-val">${Number(data.total_30d || 0)}</span>
                ${openCount > 0 ? `<span class="pulse-sub" style="color:var(--accent-red);">Активных: ${openCount}</span>` : ""}
            </div>
        </div>
        <section class="card stack-md">
            <h2 class="card-title">Журнал событий</h2>
            ${list.length ? `
                <div class="history-list">
                    ${list.map((inc) => `
                        <div class="history-row">
                            <div class="history-row-head">
                                <span class="mono" style="font-weight:500;">${escapeHtml(inc.server_name || `Server #${inc.server_id || "?"}`)}</span>
                                <span class="chip ${inc.active ? (inc.severity === "down" ? "chip-err" : "chip-warn") : "chip-ok"}">${escapeHtml(inc.active ? inc.scope : `${inc.scope} · норма`)}</span>
                            </div>
                            <div class="meta-text">${escapeHtml(inc.cause || inc.server_role || "")}</div>
                            <div class="history-row-meta">
                                <span>${escapeHtml(formatRelativeTime(inc.started_at))}</span>
                                <span>${escapeHtml(inc.active ? `идёт ${_formatIncidentDuration(inc.duration_sec)}` : _formatIncidentDuration(inc.duration_sec))}</span>
                            </div>
                        </div>
                    `).join("")}
                </div>
            ` : `<div class="muted status-admin-empty">Подтверждённых сбоев пока нет</div>`}
        </section>
    `;
}

function _buildShowcaseHtml(draft, uiState) {
    const visibleRows = draft.rows.filter((r) => r.visible);
    const hiddenRows = draft.rows.filter((r) => !r.visible);
    const bannerSummary = draft.banner.enabled ? "Баннер включён" : "Баннер выключен";
    const tgSummary = draft.tg_show_all ? "Telegram: все локации" : "Telegram: только сбои";
    const bannerPast = _isBannerEndsPast(draft.banner);
    const invalidKeys = uiState.invalidKeys;

    const visibleHtml = visibleRows.length
        ? `<div class="status-admin-list">
            ${visibleRows.map((row, idx) => {
                const effState = row.mode === "maintenance" ? "maintenance" : row.live_state;
                const live = _LIVE_STATE_META[effState] || _LIVE_STATE_META.maintenance;
                const isInvalid = invalidKeys.has(row.key);
                const placeholder = row.kind === "infra"
                    ? "Инфраструктура подключения"
                    : "Название для клиентов";
                return `
                    <div class="status-cfg-row${isInvalid ? " is-invalid" : ""}" data-status-row="${escapeHtml(row.key)}">
                        <div class="status-admin-row-head">
                            <div class="status-admin-row-id">
                                <div class="status-admin-order" role="group" aria-label="Порядок строки">
                                    <button type="button" class="status-admin-move-btn" data-move-up="${escapeHtml(row.key)}" aria-label="Поднять выше" ${idx === 0 ? "disabled" : ""}>${_CHEVRON_UP_SVG}</button>
                                    <button type="button" class="status-admin-move-btn" data-move-down="${escapeHtml(row.key)}" aria-label="Опустить ниже" ${idx === visibleRows.length - 1 ? "disabled" : ""}>${_CHEVRON_DOWN_SVG}</button>
                                </div>
                                ${_renderRowMark(row)}
                                <span class="status-admin-name">${escapeHtml(row.admin_name)}</span>
                            </div>
                            <div class="status-admin-row-right">
                                <span class="chip ${live.cls}">${escapeHtml(live.label)}</span>
                                <label class="switch" aria-label="Показывать клиентам: ${escapeHtml(row.admin_name)}">
                                    <input type="checkbox" data-vis-toggle="${escapeHtml(row.key)}" checked>
                                    <span class="switch-track"></span>
                                </label>
                            </div>
                        </div>
                        <div class="status-admin-row-fields">
                            <div class="field">
                                <input class="input${isInvalid ? " is-invalid" : ""}" type="text" maxlength="60" data-cfg-name="${escapeHtml(row.key)}" placeholder="${escapeHtml(placeholder)}" value="${escapeHtml(row.custom_name)}" aria-label="Название для клиентов: ${escapeHtml(row.admin_name)}">
                                ${isInvalid ? `<span class="text-err status-admin-field-err">Укажите название перед сохранением</span>` : ""}
                            </div>
                            <select class="select status-cfg-mode" data-cfg-mode="${escapeHtml(row.key)}" aria-label="Режим: ${escapeHtml(row.admin_name)}">
                                <option value="auto" ${row.mode === "auto" ? "selected" : ""}>Авто</option>
                                <option value="maintenance" ${row.mode === "maintenance" ? "selected" : ""}>Техработы</option>
                            </select>
                        </div>
                    </div>
                `;
            }).join("")}
        </div>`
        : `<div class="muted status-admin-empty">Локации не выбраны. Клиенты увидят, что список временно пуст</div>`;

    const hiddenHtml = hiddenRows.length
        ? `<div class="status-admin-list">
            ${hiddenRows.map((row) => {
                const live = _LIVE_STATE_META[row.live_state] || _LIVE_STATE_META.maintenance;
                return `
                    <div class="status-admin-hidden-row" data-hidden-row="${escapeHtml(row.key)}">
                        <div class="status-admin-row-id">
                            ${_renderRowMark(row)}
                            <div class="status-admin-hidden-meta">
                                <span class="status-admin-name">${escapeHtml(row.admin_name)}</span>
                                <span class="meta-text">${row.custom_name ? escapeHtml(row.custom_name) : (row.is_new ? "Новая, скрыта по умолчанию" : "Скрыта")}</span>
                            </div>
                        </div>
                        <div class="status-admin-row-right">
                            <span class="chip ${live.cls}">${escapeHtml(live.label)}</span>
                            <button type="button" class="btn btn-sm" data-show-row="${escapeHtml(row.key)}">Показать</button>
                        </div>
                    </div>
                `;
            }).join("")}
        </div>`
        : `<div class="muted status-admin-empty">Все активные узлы выведены на витрину</div>`;

    return `
        <form id="adminStatusForm" class="stack-md" autocomplete="off">
            <section class="card stack-md">
                <div class="status-cfg-head">
                    <div>
                        <h2 class="card-title">Баннер и Telegram</h2>
                        <div id="statusBannerSummary" class="meta-text">${escapeHtml(bannerSummary)} · ${escapeHtml(tgSummary)}</div>
                    </div>
                    <button id="statusBannerPanelToggle" type="button" class="btn btn-sm">${uiState.bannerOpen ? "Свернуть" : "Настроить"}</button>
                </div>
                ${uiState.bannerOpen ? `
                    <div class="status-admin-divider stack-md">
                        <div class="status-cfg-head">
                            <span>Показывать баннер клиентам</span>
                            <label class="switch" aria-label="Показывать баннер">
                                <input id="statusBannerEnabled" type="checkbox" ${draft.banner.enabled ? "checked" : ""}>
                                <span class="switch-track"></span>
                            </label>
                        </div>
                        <div class="grid-2">
                            <div class="field">
                                <label for="statusBannerLevel">Важность</label>
                                <select id="statusBannerLevel" class="select">
                                    <option value="info" ${draft.banner.level === "info" ? "selected" : ""}>Инфо</option>
                                    <option value="warn" ${draft.banner.level === "warn" ? "selected" : ""}>Предупреждение</option>
                                    <option value="down" ${draft.banner.level === "down" ? "selected" : ""}>Критично</option>
                                </select>
                            </div>
                            <div class="field">
                                <label for="statusBannerEnds">Действует до (МСК)</label>
                                <div class="status-cfg-ends-row">
                                    <input id="statusBannerEnds" class="input" type="datetime-local" value="${escapeHtml(draft.banner.ends_at)}">
                                    <button id="statusBannerEndsClear" type="button" class="btn btn-sm">Сброс</button>
                                </div>
                            </div>
                        </div>
                        <div id="statusBannerPastHint" class="text-err status-admin-field-err" ${bannerPast ? "" : "hidden"}>Дата окончания уже прошла. Укажите будущую дату или нажмите «Сброс»</div>
                        <div class="field">
                            <label for="statusBannerText" class="status-admin-label-row">
                                <span>Текст сообщения</span>
                                <span id="statusBannerCount" class="mono meta-text">${draft.banner.text.length}/240</span>
                            </label>
                            <textarea id="statusBannerText" class="textarea" rows="2" maxlength="240" placeholder="Плановое обслуживание до 04:00 МСК">${escapeHtml(draft.banner.text)}</textarea>
                        </div>
                        <div class="status-admin-divider status-cfg-head">
                            <span>Показывать все локации в TG-боте</span>
                            <label class="switch" aria-label="Показывать все локации в TG-боте">
                                <input id="statusTgShowAll" type="checkbox" ${draft.tg_show_all ? "checked" : ""}>
                                <span class="switch-track"></span>
                            </label>
                        </div>
                    </div>
                ` : ""}
            </section>

            <section class="card stack-md">
                <div>
                    <h2 class="card-title">Витрина для клиентов (${visibleRows.length})</h2>
                    <div class="meta-text">Порядок задаётся стрелками, флаг берётся из карточки ноды</div>
                </div>
                ${visibleHtml}
            </section>

            <section class="card stack-md">
                <div>
                    <h2 class="card-title">Скрытые и новые ноды (${hiddenRows.length})</h2>
                    <div class="meta-text">Новые серверы скрыты, пока вы не включите их здесь</div>
                </div>
                ${hiddenHtml}
            </section>

            <div class="status-admin-save-bar">
                <span id="statusDirtyLabel" class="meta-text">${uiState.dirty ? "Есть несохранённые изменения" : "Изменений нет"}</span>
                <button id="statusCfgSaveBtn" type="submit" class="btn btn-primary">Сохранить</button>
            </div>
        </form>
    `;
}

export async function renderAdminStatusView(body, state) {
    const reqId = ++_statusViewReqId;
    const isAlive = () => (
        reqId === _statusViewReqId
        && body.isConnected
        && (!state || (state.adminTab === "status" && state.mode === "admin"))
    );

    let activeTab = state && state.statusSubTab === "history" ? "history" : "config";
    let draft = null;
    let configError = "";
    let historyData = null;
    let historyError = "";
    let historyLoading = false;
    const uiState = {
        bannerOpen: false,
        dirty: false,
        invalidKeys: new Set(),
    };

    body.innerHTML = `
        <div class="seg-tabs seg-tabs-2" role="tablist" aria-label="Раздел статуса">
            <button type="button" class="seg-tab-btn${activeTab === "config" ? " active" : ""}" role="tab" aria-selected="${activeTab === "config" ? "true" : "false"}" data-status-tab="config">Витрина</button>
            <button type="button" class="seg-tab-btn${activeTab === "history" ? " active" : ""}" role="tab" aria-selected="${activeTab === "history" ? "true" : "false"}" data-status-tab="history">История сбоев</button>
        </div>
        <div id="adminStatusPane" class="stack-md"></div>
    `;

    const pane = body.querySelector("#adminStatusPane");
    const syncTabs = () => {
        body.querySelectorAll("[data-status-tab]").forEach((btn) => {
            const isAct = btn.dataset.statusTab === activeTab;
            btn.classList.toggle("active", isAct);
            btn.setAttribute("aria-selected", isAct ? "true" : "false");
        });
    };
    const syncDirtyText = () => {
        const el = pane.querySelector("#statusDirtyLabel");
        if (el) el.textContent = uiState.dirty ? "Есть несохранённые изменения" : "Изменений нет";
    };
    const syncBannerSummary = () => {
        const el = pane.querySelector("#statusBannerSummary");
        if (el && draft) {
            el.textContent = `${draft.banner.enabled ? "Баннер включён" : "Баннер выключен"} · ${draft.tg_show_all ? "Telegram: все локации" : "Telegram: только сбои"}`;
        }
    };

    const moveVisibleRow = (key, delta) => {
        if (!draft) return;
        const visKeys = draft.rows.filter((r) => r.visible).map((r) => r.key);
        const pos = visKeys.indexOf(key);
        const targetPos = pos + delta;
        if (pos < 0 || targetPos < 0 || targetPos >= visKeys.length) return;
        const otherKey = visKeys[targetPos];
        const idxA = draft.rows.findIndex((r) => r.key === key);
        const idxB = draft.rows.findIndex((r) => r.key === otherKey);
        [draft.rows[idxA], draft.rows[idxB]] = [draft.rows[idxB], draft.rows[idxA]];
        uiState.dirty = true;
        renderPane();
    };

    const setRowVisibility = (key, nextVisible) => {
        if (!draft) return;
        const row = draft.rows.find((r) => r.key === key);
        if (!row) return;
        row.visible = nextVisible;
        if (nextVisible) row.is_new = false;
        else uiState.invalidKeys.delete(key);
        uiState.dirty = true;
        renderPane();
        if (nextVisible && row.kind === "exit" && !row.custom_name.trim()) {
            const inp = pane.querySelector(`[data-cfg-name="${key}"]`);
            inp?.focus();
        }
    };

    const bindConfigForm = () => {
        const form = pane.querySelector("#adminStatusForm");
        if (!form || !draft) return;

        form.querySelector("#statusBannerPanelToggle")?.addEventListener("click", () => {
            uiState.bannerOpen = !uiState.bannerOpen;
            renderPane();
        });
        form.querySelector("#statusBannerEnabled")?.addEventListener("change", (e) => {
            draft.banner.enabled = Boolean(e.target.checked);
            uiState.dirty = true;
            syncDirtyText();
            syncBannerSummary();
            const hint = form.querySelector("#statusBannerPastHint");
            if (hint) hint.hidden = !_isBannerEndsPast(draft.banner);
        });
        form.querySelector("#statusBannerLevel")?.addEventListener("change", (e) => {
            draft.banner.level = e.target.value;
            uiState.dirty = true;
            syncDirtyText();
        });
        const endsInput = form.querySelector("#statusBannerEnds");
        const syncEnds = () => {
            draft.banner.ends_at = endsInput ? endsInput.value.trim() : "";
            uiState.dirty = true;
            syncDirtyText();
            const hint = form.querySelector("#statusBannerPastHint");
            if (hint) hint.hidden = !_isBannerEndsPast(draft.banner);
        };
        endsInput?.addEventListener("input", syncEnds);
        endsInput?.addEventListener("change", syncEnds);
        form.querySelector("#statusBannerEndsClear")?.addEventListener("click", () => {
            if (endsInput) endsInput.value = "";
            syncEnds();
        });
        form.querySelector("#statusBannerText")?.addEventListener("input", (e) => {
            draft.banner.text = e.target.value;
            uiState.dirty = true;
            syncDirtyText();
            const cnt = form.querySelector("#statusBannerCount");
            if (cnt) cnt.textContent = `${draft.banner.text.length}/240`;
        });
        form.querySelector("#statusTgShowAll")?.addEventListener("change", (e) => {
            draft.tg_show_all = Boolean(e.target.checked);
            uiState.dirty = true;
            syncDirtyText();
            syncBannerSummary();
        });

        form.querySelectorAll("[data-move-up]").forEach((btn) => {
            btn.addEventListener("click", () => moveVisibleRow(btn.dataset.moveUp, -1));
        });
        form.querySelectorAll("[data-move-down]").forEach((btn) => {
            btn.addEventListener("click", () => moveVisibleRow(btn.dataset.moveDown, 1));
        });
        form.querySelectorAll("[data-vis-toggle]").forEach((inp) => {
            inp.addEventListener("change", () => setRowVisibility(inp.dataset.visToggle, Boolean(inp.checked)));
        });
        form.querySelectorAll("[data-show-row]").forEach((btn) => {
            btn.addEventListener("click", () => setRowVisibility(btn.dataset.showRow, true));
        });
        form.querySelectorAll("[data-cfg-mode]").forEach((sel) => {
            sel.addEventListener("change", () => {
                const row = draft.rows.find((r) => r.key === sel.dataset.cfgMode);
                if (!row) return;
                row.mode = sel.value === "maintenance" ? "maintenance" : "auto";
                uiState.dirty = true;
                renderPane();
            });
        });
        form.querySelectorAll("[data-cfg-name]").forEach((inp) => {
            inp.addEventListener("input", () => {
                const key = inp.dataset.cfgName;
                const row = draft.rows.find((r) => r.key === key);
                if (!row) return;
                row.custom_name = inp.value;
                uiState.dirty = true;
                syncDirtyText();
                if (inp.value.trim() && uiState.invalidKeys.has(key)) {
                    uiState.invalidKeys.delete(key);
                    inp.classList.remove("is-invalid");
                    inp.closest(".status-cfg-row")?.classList.remove("is-invalid");
                    inp.closest(".field")?.querySelector(".status-admin-field-err")?.remove();
                }
            });
        });

        form.addEventListener("submit", async (e) => {
            e.preventDefault();
            uiState.invalidKeys.clear();
            const visibleRows = draft.rows.filter((r) => r.visible);
            for (const row of visibleRows) {
                if (row.kind === "exit" && !row.custom_name.trim()) {
                    uiState.invalidKeys.add(row.key);
                }
            }
            if (uiState.invalidKeys.size > 0) {
                renderPane();
                const firstBad = [...uiState.invalidKeys][0];
                pane.querySelector(`[data-cfg-name="${firstBad}"]`)?.focus();
                showToast("Укажите название для каждой включённой локации", "error");
                return;
            }

            const visibleKeys = visibleRows.map((r) => r.key);
            const hiddenKeys = draft.rows.filter((r) => !r.visible).map((r) => r.key);
            const maintenanceKeys = draft.rows.filter((r) => r.mode === "maintenance").map((r) => r.key);
            const customNames = {};
            for (const row of draft.rows) {
                const clean = row.custom_name.trim();
                if (clean) customNames[row.key] = clean;
            }
            const saveBtn = form.querySelector("#statusCfgSaveBtn");
            await withButtonLoading(saveBtn, "Сохраняю...", async () => {
                try {
                    const res = await api.updateAdminServersStatusConfig({
                        visible_keys: visibleKeys,
                        hidden_keys: hiddenKeys,
                        row_order: visibleKeys,
                        maintenance_keys: maintenanceKeys,
                        custom_names: customNames,
                        tg_show_all: draft.tg_show_all,
                        banner: {
                            enabled: draft.banner.enabled,
                            level: draft.banner.level,
                            text: draft.banner.text.trim(),
                            ends_at: draft.banner.ends_at ? draft.banner.ends_at : null,
                        },
                    });
                    if (!isAlive()) return;
                    draft = _buildDraftFromResponse(res);
                    uiState.dirty = false;
                    uiState.invalidKeys.clear();
                    showToast("Настройки статуса сохранены");
                    renderPane();
                } catch (err) {
                    showToast((err && err.message) || "Не удалось сохранить настройки", "error");
                }
            });
        });
    };

    const renderPane = () => {
        if (!isAlive()) return;
        syncTabs();
        if (activeTab === "history") {
            if (historyLoading && !historyData) {
                pane.innerHTML = `<section class="card card-center"><div class="muted">Загрузка журнала сбоев...</div></section>`;
            } else if (historyError && !historyData) {
                pane.innerHTML = `
                    <section class="card card-center stack-md">
                        <div class="text-err">${escapeHtml(historyError)}</div>
                        <button id="statusHistoryRetryBtn" type="button" class="btn btn-sm btn-primary">Повторить</button>
                    </section>
                `;
                pane.querySelector("#statusHistoryRetryBtn")?.addEventListener("click", loadHistory);
            } else if (historyData) {
                pane.innerHTML = _buildHistoryHtml(historyData);
            }
            return;
        }
        if (configError && !draft) {
            pane.innerHTML = `
                <section class="card card-center stack-md">
                    <div class="text-err">${escapeHtml(configError)}</div>
                    <button id="statusCfgRetryBtn" type="button" class="btn btn-sm btn-primary">Повторить</button>
                </section>
            `;
            pane.querySelector("#statusCfgRetryBtn")?.addEventListener("click", loadConfig);
            return;
        }
        if (!draft) {
            pane.innerHTML = `<section class="card card-center"><div class="muted">Загрузка настроек статуса...</div></section>`;
            return;
        }
        pane.innerHTML = _buildShowcaseHtml(draft, uiState);
        bindConfigForm();
    };

    const loadConfig = async () => {
        configError = "";
        renderPane();
        try {
            const res = await api.getAdminServersStatusConfig();
            if (!isAlive()) return;
            draft = _buildDraftFromResponse(res);
            uiState.bannerOpen = Boolean(draft.banner.enabled);
        } catch (err) {
            if (!isAlive()) return;
            if (err && err.code === "init_data_expired") return;
            configError = (err && err.message) || "Не удалось загрузить настройки статуса";
        }
        renderPane();
    };

    const loadHistory = async () => {
        historyLoading = true;
        historyError = "";
        renderPane();
        try {
            const res = await api.getAdminServersIncidents(60);
            if (!isAlive()) return;
            historyData = res;
        } catch (err) {
            if (!isAlive()) return;
            if (err && err.code === "init_data_expired") return;
            historyError = (err && err.message) || "Не удалось загрузить историю сбоев";
        } finally {
            historyLoading = false;
        }
        if (activeTab === "history") renderPane();
    };

    body.querySelectorAll("[data-status-tab]").forEach((btn) => {
        btn.addEventListener("click", () => {
            const nextTab = btn.dataset.statusTab === "history" ? "history" : "config";
            if (activeTab === nextTab) return;
            activeTab = nextTab;
            if (state) state.statusSubTab = activeTab;
            if (activeTab === "history" && !historyData && !historyLoading) {
                void loadHistory();
            } else {
                renderPane();
            }
        });
    });

    if (activeTab === "history") {
        await loadHistory();
    } else {
        await loadConfig();
    }
}
