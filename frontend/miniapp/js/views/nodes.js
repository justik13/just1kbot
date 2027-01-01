import { api } from "../api.js?v=2.8.0";
import { healthChipInfo, roleLabel } from "../admin_labels.js?v=2.8.0";
import {
    escapeHtml,
    formatRelativeTime,
    openModal,
    parseDate,
    renderCountryFlagField,
    renderFlagHtml,
    showToast,
    wireCountryFlagFields,
    withButtonLoading,
} from "../ui.js?v=2.8.0";

const _REFRESH_ICON = `<svg class="icon-svg" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.5" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><polyline points="23 4 23 10 17 10"/><path d="M20.49 15a9 9 0 1 1-2.12-9.36L23 10"/></svg>`;
const _ROLE_ORDER = { ru_hub: 0, eu_hub: 1, exit_node: 2 };

let currentFilter = "all";

function _isLastApplyFailed(node) {
    const la = node && node.last_apply && typeof node.last_apply === "object" ? node.last_apply : null;
    if (!la) return false;
    const st = String(la.status || "").toLowerCase();
    return (
        la.ok === false
        || st === "failed"
        || st === "error"
        || st === "rollback"
        || Boolean(la.rollback_error || la.error || la.rolled_back)
    );
}

function _isProblemNode(node) {
    if (!node) return false;
    if (node.is_active && node.health_state !== "ONLINE") return true;
    if (Number(node.module_errors_count || 0) > 0) return true;
    if (node.ingress_problem || node.cdn_problem) return true;
    if (node.disabled_reason) return true;
    if (
        node.traffic_limit
        && typeof node.traffic_limit === "object"
        && Number(node.traffic_limit.pct || 0) >= 80
    ) {
        return true;
    }
    if (node.ssl_cert && node.ssl_cert.days_left != null && Number(node.ssl_cert.days_left) < 14) {
        return true;
    }
    if (_isLastApplyFailed(node)) return true;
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

const _LIVE_STATE_META = {
    ok: { label: "Работает", cls: "chip-ok" },
    partial: { label: "Перебои", cls: "chip-warn" },
    checking: { label: "Проверка", cls: "chip-warn" },
    down: { label: "Сбой", cls: "chip-err" },
    maintenance: { label: "Техработы", cls: "chip-muted" },
};

function _isoToMskInput(iso) {
    if (!iso) return "";
    const dt = new Date(iso);
    if (Number.isNaN(dt.getTime())) return "";
    const msk = new Date(dt.getTime() + 3 * 3600 * 1000);
    const pad = (n) => String(n).padStart(2, "0");
    return `${msk.getUTCFullYear()}-${pad(msk.getUTCMonth() + 1)}-${pad(msk.getUTCDate())}T${pad(msk.getUTCHours())}:${pad(msk.getUTCMinutes())}`;
}

function _buildIncidentsTabHtml(data) {
    const list = Array.isArray(data.incidents) ? data.incidents : [];
    const uptimePct = Number(data.uptime_30d_pct ?? 100);
    const pctStr = uptimePct >= 100 ? "100%" : `${uptimePct.toFixed(2)}%`;
    return `
        <div class="grid-2">
            <div class="pulse-card">
                <span class="pulse-label">Аптайм 30 дн.</span>
                <span class="pulse-val">${escapeHtml(pctStr)}</span>
            </div>
            <div class="pulse-card">
                <span class="pulse-label">Сбоев (30 дн.)</span>
                <span class="pulse-val">${Number(data.total_30d || 0)}</span>
                ${Number(data.open_count || 0) > 0 ? `<span class="pulse-sub" style="color:var(--accent-red);">Активных: ${Number(data.open_count)}</span>` : ""}
            </div>
        </div>
        ${list.length ? `
            <div class="history-list">
                ${list.map((inc) => `
                    <div class="history-row">
                        <div class="history-row-head">
                            <span class="mono" style="font-weight:600;">${escapeHtml(inc.server_name || `Server #${inc.server_id || "?"}`)}</span>
                            <span class="chip ${inc.active ? (inc.severity === "down" ? "chip-err" : "chip-warn") : "chip-ok"}">${escapeHtml(inc.active ? inc.scope : `${inc.scope} · ок`)}</span>
                        </div>
                        <div class="meta-text">${escapeHtml(inc.cause || inc.server_role || "")}</div>
                        <div class="history-row-meta">
                            <span>${escapeHtml(formatRelativeTime(inc.started_at))}</span>
                            <span>${escapeHtml(inc.active ? `идёт ${_formatIncidentDuration(inc.duration_sec)}` : _formatIncidentDuration(inc.duration_sec))}</span>
                        </div>
                    </div>
                `).join("")}
            </div>
        ` : `<div class="muted" style="text-align:center; padding:12px 0;">Подтверждённых сбоев пока не зафиксировано.</div>`}
    `;
}

function _buildStatusConfigTabHtml(data) {
    const cfg = data && data.config ? data.config : {};
    const banner = cfg.banner || {};
    const rows = Array.isArray(data && data.rows) ? data.rows : [];
    const bEnabled = Boolean(banner.enabled);
    const bLevel = ["info", "warn", "down"].includes(banner.level) ? banner.level : "warn";
    const bText = String(banner.text || "");
    const bEnds = _isoToMskInput(banner.ends_at);
    const tgShowAll = Boolean(cfg.tg_show_all);
    const allHidden = rows.length > 0 && rows.every((r) => Boolean(r.hidden));

    return `
        <form id="statusCfgForm" class="stack-md" autocomplete="off">
            <section class="status-cfg-card">
                <div class="status-cfg-head">
                    <span class="status-cfg-title">Баннер о техработах</span>
                    <label class="switch" aria-label="Показывать баннер">
                        <input id="statusBannerEnabled" type="checkbox" ${bEnabled ? "checked" : ""}>
                        <span class="switch-track"></span>
                    </label>
                </div>
                <div class="field">
                    <label for="statusBannerLevel">Важность</label>
                    <select id="statusBannerLevel" class="select">
                        <option value="info" ${bLevel === "info" ? "selected" : ""}>Инфо</option>
                        <option value="warn" ${bLevel === "warn" ? "selected" : ""}>Предупреждение</option>
                        <option value="down" ${bLevel === "down" ? "selected" : ""}>Критично</option>
                    </select>
                </div>
                <div class="field">
                    <label for="statusBannerText">Текст сообщения</label>
                    <textarea id="statusBannerText" class="textarea" rows="2" maxlength="240" placeholder="Например: плановое обслуживание до 04:00 МСК">${escapeHtml(bText)}</textarea>
                </div>
                <div class="field">
                    <label for="statusBannerEnds">Действует до (МСК, необязательно)</label>
                    <div class="status-cfg-ends-row">
                        <input id="statusBannerEnds" class="input" type="datetime-local" value="${escapeHtml(bEnds)}">
                        <button id="statusBannerEndsClear" type="button" class="btn btn-sm">Сброс</button>
                    </div>
                    <div id="statusBannerPastHint" class="text-err" style="font-size:12px;" hidden>Дата окончания уже прошла — укажите будущую дату или нажмите «Сброс».</div>
                </div>
                <div class="status-cfg-head" style="padding-top:4px; border-top:1px solid var(--border-subtle);">
                    <span style="font-size:13px; color:var(--text-secondary);">Показывать все локации в TG-боте</span>
                    <label class="switch" aria-label="Показывать все локации в TG-боте">
                        <input id="statusTgShowAll" type="checkbox" ${tgShowAll ? "checked" : ""}>
                        <span class="switch-track"></span>
                    </label>
                </div>
            </section>

            <section class="stack-md" style="gap:8px;">
                <div class="status-cfg-title">Локации и узлы</div>
                <div id="statusAllHiddenHint" class="meta-text" style="color:var(--accent-amber-ink);" ${allHidden ? "" : "hidden"}>Все локации скрыты: пользователи увидят сообщение, что данные временно недоступны.</div>
                ${rows.length ? rows.map((row) => {
                    const live = _LIVE_STATE_META[row.live_state] || _LIVE_STATE_META.maintenance;
                    const flagSrc = row.country_code || "\u{1F310}";
                    const rowKey = String(row.key || "");
                    const isVisible = !row.hidden;
                    const mode = row.mode === "maintenance" ? "maintenance" : "auto";
                    return `
                        <div class="status-cfg-row" data-status-cfg-row="${escapeHtml(rowKey)}">
                            <div class="status-cfg-row-head">
                                <span class="status-service-title">
                                    ${renderFlagHtml(flagSrc, 18)}
                                    <span class="status-service-name">${escapeHtml(row.admin_name || rowKey)}</span>
                                </span>
                                <span class="chip ${live.cls}">${escapeHtml(live.label)}</span>
                            </div>
                            <div class="status-cfg-controls">
                                <label class="status-cfg-toggle">
                                    <span class="switch">
                                        <input type="checkbox" data-cfg-visible ${isVisible ? "checked" : ""}>
                                        <span class="switch-track"></span>
                                    </span>
                                    <span>Показывать</span>
                                </label>
                                <select class="select status-cfg-mode" data-cfg-mode aria-label="Режим отображения">
                                    <option value="auto" ${mode === "auto" ? "selected" : ""}>Авто</option>
                                    <option value="maintenance" ${mode === "maintenance" ? "selected" : ""}>Техработы</option>
                                </select>
                            </div>
                            <div class="field" style="gap:4px;">
                                <label class="status-cfg-label">Название для пользователей</label>
                                <input class="input" type="text" maxlength="60" data-cfg-name placeholder="${escapeHtml(row.auto_name || "")}" value="${escapeHtml(row.custom_name || "")}">
                            </div>
                        </div>
                    `;
                }).join("") : `<div class="muted">Нет активных локаций для настройки.</div>`}
            </section>

            <button id="statusCfgSaveBtn" type="submit" class="btn btn-primary">Сохранить</button>
        </form>
    `;
}

function _openNodeStatusModal() {
    const wrap = document.createElement("div");
    wrap.className = "stack-md";
    wrap.innerHTML = `
        <div class="seg-tabs seg-tabs-2" role="tablist" aria-label="Раздел статуса">
            <button type="button" class="seg-tab-btn active" role="tab" aria-selected="true" data-status-modal-tab="history">История сбоев</button>
            <button type="button" class="seg-tab-btn" role="tab" aria-selected="false" data-status-modal-tab="config">Настройки</button>
        </div>
        <div id="statusModalPane"></div>
    `;
    openModal("Статус серверов", wrap);

    const pane = wrap.querySelector("#statusModalPane");
    let activeTab = "history";
    let historyData = null;
    let historyError = "";
    let historyLoading = false;
    let configData = null;
    let configError = "";
    let configLoading = false;

    const bindConfigForm = () => {
        const form = pane.querySelector("#statusCfgForm");
        if (!form) return;
        const clearBtn = form.querySelector("#statusBannerEndsClear");
        const endsInput = form.querySelector("#statusBannerEnds");
        const bannerEnabledInput = form.querySelector("#statusBannerEnabled");
        const pastHint = form.querySelector("#statusBannerPastHint");
        const allHiddenHint = form.querySelector("#statusAllHiddenHint");
        const syncHints = () => {
            if (pastHint && endsInput && bannerEnabledInput) {
                const rawEnds = endsInput.value.trim();
                const endsIso = rawEnds.length === 16 ? `${rawEnds}:00+03:00` : `${rawEnds}+03:00`;
                const endsMs = rawEnds ? new Date(endsIso).getTime() : NaN;
                const isPast = Boolean(
                    bannerEnabledInput.checked
                    && Number.isFinite(endsMs)
                    && endsMs <= Date.now()
                );
                pastHint.hidden = !isPast;
            }
            if (allHiddenHint) {
                const visInputs = Array.from(form.querySelectorAll("[data-cfg-visible]"));
                allHiddenHint.hidden = !(visInputs.length > 0 && visInputs.every((el) => !el.checked));
            }
        };
        clearBtn?.addEventListener("click", () => {
            if (endsInput) endsInput.value = "";
            syncHints();
        });
        endsInput?.addEventListener("input", syncHints);
        endsInput?.addEventListener("change", syncHints);
        bannerEnabledInput?.addEventListener("change", syncHints);
        form.querySelectorAll("[data-cfg-visible]").forEach((el) => el.addEventListener("change", syncHints));
        syncHints();

        form.addEventListener("submit", async (e) => {
            e.preventDefault();
            const saveBtn = form.querySelector("#statusCfgSaveBtn");
            const hiddenKeys = [];
            const maintenanceKeys = [];
            const customNames = {};
            form.querySelectorAll("[data-status-cfg-row]").forEach((rowEl) => {
                const key = rowEl.dataset.statusCfgRow || "";
                if (!key) return;
                const vis = rowEl.querySelector("[data-cfg-visible]");
                if (vis && !vis.checked) hiddenKeys.push(key);
                const mode = rowEl.querySelector("[data-cfg-mode]");
                if (mode && mode.value === "maintenance") maintenanceKeys.push(key);
                const nameInp = rowEl.querySelector("[data-cfg-name]");
                const nameVal = nameInp ? nameInp.value.trim() : "";
                if (nameVal) customNames[key] = nameVal;
            });
            const bannerPayload = {
                enabled: Boolean(form.querySelector("#statusBannerEnabled")?.checked),
                level: form.querySelector("#statusBannerLevel")?.value || "warn",
                text: form.querySelector("#statusBannerText")?.value.trim() || "",
                ends_at: (endsInput && endsInput.value.trim()) ? endsInput.value.trim() : null,
            };

            await withButtonLoading(saveBtn, "Сохраняю...", async () => {
                try {
                    const res = await api.updateAdminServersStatusConfig({
                        hidden_keys: hiddenKeys,
                        maintenance_keys: maintenanceKeys,
                        custom_names: customNames,
                        tg_show_all: Boolean(form.querySelector("#statusTgShowAll")?.checked),
                        banner: bannerPayload,
                    });
                    configData = res;
                    showToast("Настройки статуса сохранены");
                    if (wrap.isConnected && activeTab === "config") {
                        pane.innerHTML = _buildStatusConfigTabHtml(configData);
                        bindConfigForm();
                    }
                } catch (err) {
                    showToast(err.message || "Не удалось сохранить настройки", "error");
                }
            });
        });
    };

    const renderPane = () => {
        if (!wrap.isConnected) return;
        wrap.querySelectorAll("[data-status-modal-tab]").forEach((btn) => {
            const isAct = btn.dataset.statusModalTab === activeTab;
            btn.classList.toggle("active", isAct);
            btn.setAttribute("aria-selected", isAct ? "true" : "false");
        });
        if (activeTab === "history") {
            if (historyLoading && !historyData) {
                pane.innerHTML = `<div class="muted" style="text-align:center; padding:16px 0;">Загрузка журнала сбоев...</div>`;
            } else if (historyError && !historyData) {
                pane.innerHTML = `<div class="text-err">${escapeHtml(historyError)}</div>`;
            } else if (historyData) {
                pane.innerHTML = _buildIncidentsTabHtml(historyData);
            }
            return;
        }
        if (configLoading && !configData) {
            pane.innerHTML = `<div class="muted" style="text-align:center; padding:16px 0;">Загрузка настроек...</div>`;
        } else if (configError && !configData) {
            pane.innerHTML = `<div class="text-err">${escapeHtml(configError)}</div>`;
        } else if (configData) {
            pane.innerHTML = _buildStatusConfigTabHtml(configData);
            bindConfigForm();
        }
    };

    const loadHistory = () => {
        historyLoading = true;
        historyError = "";
        renderPane();
        void api.getAdminServersIncidents(60).then((data) => {
            historyData = data;
        }).catch((err) => {
            historyError = (err && err.message) || "Не удалось загрузить историю сбоев";
        }).finally(() => {
            historyLoading = false;
            if (activeTab === "history") renderPane();
        });
    };

    const loadConfig = () => {
        configLoading = true;
        configError = "";
        renderPane();
        void api.getAdminServersStatusConfig().then((data) => {
            configData = data;
        }).catch((err) => {
            configError = (err && err.message) || "Не удалось загрузить настройки";
        }).finally(() => {
            configLoading = false;
            if (activeTab === "config") renderPane();
        });
    };

    wrap.querySelectorAll("[data-status-modal-tab]").forEach((btn) => {
        btn.addEventListener("click", () => {
            const nextTab = btn.dataset.statusModalTab === "config" ? "config" : "history";
            if (activeTab === nextTab) return;
            activeTab = nextTab;
            if (activeTab === "config" && !configData && !configLoading) {
                loadConfig();
            } else {
                renderPane();
            }
        });
    });

    loadHistory();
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
                        <button id="nodeIncidentsOpenBtn" type="button" class="btn btn-sm">Статус</button>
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
    root.querySelector("#nodeIncidentsOpenBtn")?.addEventListener("click", () => {
        _openNodeStatusModal();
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
