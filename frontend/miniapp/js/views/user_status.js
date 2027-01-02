import { api } from "../api.js?v=2.8.0";
import {
    escapeHtml,
    formatRelativeTime,
    parseDate,
    pluralRu,
    renderFlagHtml,
    safeFormatDate,
} from "../ui.js?v=2.8.0";

const _STATUS_ICONS = {
    ok: `<svg class="status-chip-icon" aria-hidden="true" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><polyline points="20 6 9 17 4 12"/></svg>`,
    partial: `<svg class="status-chip-icon" aria-hidden="true" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M10.29 3.86L1.82 18a2 2 0 0 0 1.71 3h16.94a2 2 0 0 0 1.71-3L13.71 3.86a2 2 0 0 0-3.42 0z"/><line x1="12" y1="9" x2="12" y2="13"/><line x1="12" y1="17" x2="12.01" y2="17"/></svg>`,
    checking: `<svg class="status-chip-icon" aria-hidden="true" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><circle cx="12" cy="12" r="9"/><polyline points="12 7 12 12 15 14"/></svg>`,
    down: `<svg class="status-chip-icon" aria-hidden="true" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><circle cx="12" cy="12" r="9"/><line x1="15" y1="9" x2="9" y2="15"/><line x1="9" y1="9" x2="15" y2="15"/></svg>`,
    maintenance: `<svg class="status-chip-icon" aria-hidden="true" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><circle cx="12" cy="12" r="9"/><line x1="8" y1="12" x2="16" y2="12"/></svg>`,
};

const _BANNER_ICONS = {
    info: `<svg class="status-banner-icon" aria-hidden="true" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.75" stroke-linecap="round" stroke-linejoin="round"><circle cx="12" cy="12" r="9"/><line x1="12" y1="11" x2="12" y2="16"/><line x1="12" y1="8" x2="12.01" y2="8"/></svg>`,
    warn: `<svg class="status-banner-icon" aria-hidden="true" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.75" stroke-linecap="round" stroke-linejoin="round"><path d="M14.7 6.3a1 1 0 0 0 0 1.4l1.6 1.6a1 1 0 0 0 1.4 0l3.77-3.77a6 6 0 0 1-7.94 7.94l-6.91 6.91a2.12 2.12 0 0 1-3-3l6.91-6.91a6 6 0 0 1 7.94-7.94l-3.76 3.76z"/></svg>`,
    down: `<svg class="status-banner-icon" aria-hidden="true" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.75" stroke-linecap="round" stroke-linejoin="round"><path d="M10.29 3.86L1.82 18a2 2 0 0 0 1.71 3h16.94a2 2 0 0 0 1.71-3L13.71 3.86a2 2 0 0 0-3.42 0z"/><line x1="12" y1="9" x2="12" y2="13"/><line x1="12" y1="17" x2="12.01" y2="17"/></svg>`,
};

export function renderStatusBannerHtml(banner) {
    if (!banner || typeof banner !== "object") return "";
    const text = String(banner.text || "").trim();
    if (!text) return "";
    const level = banner.level === "down" ? "down" : (banner.level === "info" ? "info" : "warn");
    const endsLabel = String(banner.ends_label || "").trim();
    return `
        <div class="status-banner is-${level}" role="${level === "down" ? "alert" : "status"}">
            ${_BANNER_ICONS[level]}
            <div class="status-banner-body">
                <div class="status-banner-text">${escapeHtml(text)}</div>
                ${endsLabel ? `<div class="status-banner-meta">До ${escapeHtml(endsLabel)}</div>` : ""}
            </div>
        </div>
    `;
}

function _chipClass(state) {
    if (state === "ok") return "chip-ok";
    if (state === "down") return "chip-err";
    if (state === "partial" || state === "checking") return "chip-warn";
    return "chip-muted";
}

let _regionNamesRu = null;
try {
    if (typeof Intl !== "undefined" && typeof Intl.DisplayNames === "function") {
        _regionNamesRu = new Intl.DisplayNames(["ru"], { type: "region" });
    }
} catch {
    _regionNamesRu = null;
}

function _formatStatusName(rawName, countryCode) {
    const name = String(rawName || "").trim();
    const cc = String(countryCode || "").trim().toUpperCase();
    if (_regionNamesRu && /^[A-Z]{2}$/.test(cc) && name) {
        const suffixMatch = name === cc
            ? ""
            : (name.match(new RegExp(`^${cc}(\\s+#\\d+)$`))?.[1] ?? null);
        if (suffixMatch !== null) {
            try {
                const localized = _regionNamesRu.of(cc);
                if (localized && localized.toUpperCase() !== cc) {
                    return `${localized}${suffixMatch}`;
                }
            } catch {
                // Keep raw name fallback
            }
        }
    }
    return name || "Локация";
}

function _formatPct(val, winKey, observedUnits) {
    const num = Number(val);
    const pctText = Number.isFinite(num)
        ? (num >= 100 ? "100%" : `${num.toFixed(2).replace(/\.?0+$/, "")}%`)
        : "100%";
    const maxUnits = winKey === "24h" ? 24 : 30;
    if (observedUnits && observedUnits < maxUnits) {
        return `${pctText} (${observedUnits} ${winKey === "24h" ? "ч." : "дн."})`;
    }
    return pctText;
}

const _AUTO_REFRESH_INTERVAL_MS = 120_000;
let _activeStatusCleanup = null;

function _formatUpdatedLabel(iso, nowMs = Date.now()) {
    const d = iso ? parseDate(iso) : null;
    if (!d) return "";
    const diffSec = Math.floor((nowMs - d.getTime()) / 1000);
    if (diffSec >= 1 && diffSec < 60) {
        return `Обновлено ${diffSec} ${pluralRu(diffSec, ["секунду", "секунды", "секунд"])} назад`;
    }
    return `Обновлено ${formatRelativeTime(iso, nowMs)}`;
}

export function renderUserStatusView(body, state, onBack) {
    if (_activeStatusCleanup) _activeStatusCleanup();
    if (!state.statusRange) state.statusRange = "30d";
    if (!state.statusSelectedBar) state.statusSelectedBar = {};

    let statusData = null;
    let loadError = "";
    let loading = false;
    let lastFetchAt = 0;
    let clockOffsetMs = 0;
    let pendingFocusBar = null;
    let disposed = false;
    let tickTimerId = null;

    const cleanup = () => {
        if (disposed) return;
        disposed = true;
        if (tickTimerId !== null) {
            clearInterval(tickTimerId);
            tickTimerId = null;
        }
        document.removeEventListener("visibilitychange", onVisibilityChange);
        if (_activeStatusCleanup === cleanup) _activeStatusCleanup = null;
    };
    _activeStatusCleanup = cleanup;

    const isAlive = () => {
        if (!disposed && body.isConnected && state.tab === "status") return true;
        cleanup();
        return false;
    };

    const handleBack = () => {
        cleanup();
        onBack();
    };

    const updateFooterLabel = () => {
        if (!isAlive() || !statusData) return;
        const labelEl = body.querySelector("#statusUpdatedLabel");
        if (!labelEl) return;
        const text = _formatUpdatedLabel(statusData.updated_at, Date.now() + clockOffsetMs);
        if (labelEl.textContent !== text) labelEl.textContent = text;
    };

    const maybeAutoRefresh = () => {
        if (!isAlive() || document.hidden || loading || !statusData) return;
        if ((Date.now() - lastFetchAt) >= _AUTO_REFRESH_INTERVAL_MS) {
            void fetchStatus(true);
        }
    };

    const renderContent = () => {
        if (!isAlive()) return;

        const winKey = state.statusRange === "24h" ? "24h" : "30d";
        const headerHtml = `
            <div class="detail-header-nav">
                <button id="statusBackBtn" type="button" class="btn btn-sm btn-ghost">Назад</button>
                <span class="detail-sticky-meta">Статус серверов</span>
            </div>
            <section class="hero-title-group">
                <h1 class="hero-headline-lg">Статус серверов</h1>
            </section>
        `;

        if (loading && !statusData) {
            body.innerHTML = `${headerHtml}<section class="card card-center"><div class="muted">Загрузка статуса...</div></section>`;
            body.querySelector("#statusBackBtn")?.addEventListener("click", handleBack);
            return;
        }

        if (loadError && !statusData) {
            body.innerHTML = `
                ${headerHtml}
                <section class="card card-center">
                    <div class="card-title">Не удалось загрузить статус</div>
                    <p class="muted">${escapeHtml(loadError)}</p>
                    <button id="statusRefreshBtn" type="button" class="btn btn-primary btn-sm">Повторить</button>
                </section>
            `;
            body.querySelector("#statusBackBtn")?.addEventListener("click", handleBack);
            body.querySelector("#statusRefreshBtn")?.addEventListener("click", () => void fetchStatus(false));
            return;
        }

        const data = statusData || {};
        const items = Array.isArray(data.items) ? data.items : [];
        const recent = Array.isArray(data.recent_incidents) ? data.recent_incidents : [];
        const overall = String(data.overall_state || "ok");
        const hasEmptyBars = items.some((it) => {
            const bars = it?.windows?.[winKey]?.bars;
            return Array.isArray(bars) && bars.some((b) => b.st === "empty");
        });
        const leftLbl = winKey === "24h" ? "24 ч назад" : "30 дн. назад";
        const updatedText = _formatUpdatedLabel(data.updated_at, Date.now() + clockOffsetMs);

        const rowsHtml = items.length
            ? items.map((it) => {
                const key = String(it.key || it.name || "");
                const win = it?.windows?.[winKey] || { uptime_pct: 100, observed_units: 1, bars: [] };
                const bars = Array.isArray(win.bars) ? win.bars : [];
                const selIdx = state.statusSelectedBar[key];
                const hasSel = selIdx != null && bars[selIdx];
                const lastIncText = it.last_incident && it.last_incident.text
                    ? `${it.last_incident.active ? "Текущий сбой" : "Последний сбой"}: ${it.last_incident.text}`
                    : (hasEmptyBars ? "Наблюдение начато недавно" : `Сбоев за ${winKey === "24h" ? "24 ч" : "30 дн."} не было`);
                const detailLine = hasSel ? bars[selIdx].label : lastIncText;
                const displayName = _formatStatusName(it.name, it.country_code);
                const flagSource = it.country_code || (it.kind === "infra" ? "\u{1F310}" : it.flag || "");
                const icon = _STATUS_ICONS[it.state] || _STATUS_ICONS.maintenance;

                return `
                    <div class="status-service-row">
                        <div class="status-service-head">
                            <span class="status-service-title">
                                ${renderFlagHtml(flagSource, 20)}
                                <span class="status-service-name">${escapeHtml(displayName)}</span>
                            </span>
                            <span class="chip ${_chipClass(it.state)}">${icon}<span>${escapeHtml(it.label || "")}</span></span>
                        </div>
                        <div class="uptime-bars" role="group" aria-label="${escapeHtml(`История доступности: ${displayName}`)}">
                            ${bars.map((b, idx) => `
                                <button
                                    type="button"
                                    class="uptime-bar is-${escapeHtml(b.st || "empty")}"
                                    data-bar-row="${escapeHtml(key)}"
                                    data-bar-idx="${idx}"
                                    aria-label="${escapeHtml(`${displayName}: ${b.label || ""}`)}"
                                    aria-pressed="${selIdx === idx ? "true" : "false"}"
                                ></button>
                            `).join("")}
                        </div>
                        <div class="uptime-meta">
                            <span>${leftLbl}</span>
                            <span class="uptime-pct">${escapeHtml(_formatPct(win.uptime_pct, winKey, win.observed_units))}</span>
                            <span>сейчас</span>
                        </div>
                        <div class="status-detail-line${hasSel ? " is-selected" : ""}">${escapeHtml(detailLine)}</div>
                    </div>
                `;
            }).join("")
            : `<div class="status-service-row"><span class="muted">Список локаций пока пуст</span></div>`;

        const recentHtml = recent.length
            ? recent.map((inc) => {
                const displayName = _formatStatusName(inc.name, inc.country_code);
                const flagSource = inc.country_code || "\u{1F310}";
                const icon = _STATUS_ICONS[inc.state] || _STATUS_ICONS.ok;
                const exactTime = inc.started_at ? safeFormatDate(inc.started_at) : "";
                return `
                    <div class="status-event-row">
                        <div class="status-event-head">
                            <span class="status-service-title">
                                ${renderFlagHtml(flagSource, 18)}
                                <span class="status-service-name">${escapeHtml(displayName)}</span>
                            </span>
                            <span class="chip ${_chipClass(inc.state)}">${icon}<span>${escapeHtml(inc.note || "")}</span></span>
                        </div>
                        <div class="status-event-meta">
                            <span>${escapeHtml(inc.time_text || "")}</span>
                            ${exactTime ? `<span>${escapeHtml(exactTime)}</span>` : ""}
                        </div>
                    </div>
                `;
            }).join("")
            : `<div class="status-event-row"><span class="muted">Событий пока нет. История начнёт заполняться при первом подтверждённом сбое.</span></div>`;

        body.innerHTML = `
            ${headerHtml}
            ${renderStatusBannerHtml(data.banner)}
            <section class="status-summary status-summary-${escapeHtml(overall)}">
                <div class="status-summary-head">
                    <span class="status-summary-dot" aria-hidden="true"></span>
                    <span>${escapeHtml(data.summary || "Статус серверов")}</span>
                </div>
                ${data.subtitle ? `<p class="status-summary-sub">${escapeHtml(data.subtitle)}</p>` : ""}
            </section>

            <div class="status-controls-row">
                <div class="status-seg" data-active="${winKey}" role="group" aria-label="Период истории">
                    <button type="button" class="status-seg-btn ${winKey === "24h" ? "active" : ""}" data-status-range="24h" aria-pressed="${winKey === "24h"}">24 часа</button>
                    <button type="button" class="status-seg-btn ${winKey === "30d" ? "active" : ""}" data-status-range="30d" aria-pressed="${winKey === "30d"}">30 дней</button>
                </div>
                <span class="muted" style="font-size:12px;">Нажмите на столбик</span>
            </div>

            <section class="list-group">
                ${rowsHtml}
            </section>

            <div class="uptime-legend" aria-label="Обозначения">
                <span class="legend-item"><span class="legend-swatch is-ok"></span><span>Норма</span></span>
                <span class="legend-item"><span class="legend-swatch is-partial"></span><span>Перебои</span></span>
                <span class="legend-item"><span class="legend-swatch is-down"></span><span>Сбой</span></span>
                ${hasEmptyBars ? `<span class="legend-item"><span class="legend-swatch is-empty"></span><span>Нет данных</span></span>` : ""}
            </div>

            <section class="section-block">
                <div class="section-head">
                    <h2 class="section-title">Последние события</h2>
                </div>
                <div class="status-events-list">
                    ${recentHtml}
                </div>
            </section>

            <div class="status-footer-row">
                <span id="statusUpdatedLabel" class="muted" style="font-size:12px;">${escapeHtml(updatedText)}</span>
            </div>
        `;

        body.querySelector("#statusBackBtn")?.addEventListener("click", handleBack);
        body.querySelectorAll("[data-status-range]").forEach((btn) => {
            btn.addEventListener("click", () => {
                const nextRange = btn.dataset.statusRange === "24h" ? "24h" : "30d";
                if (state.statusRange === nextRange) return;
                state.statusRange = nextRange;
                state.statusSelectedBar = {};
                renderContent();
            });
        });
        body.querySelectorAll("[data-bar-row]").forEach((bar) => {
            bar.addEventListener("click", () => {
                const rowKey = bar.dataset.barRow || "";
                const idx = Number(bar.dataset.barIdx);
                if (!rowKey || !Number.isFinite(idx)) return;
                if (state.statusSelectedBar[rowKey] === idx) {
                    delete state.statusSelectedBar[rowKey];
                } else {
                    state.statusSelectedBar[rowKey] = idx;
                }
                pendingFocusBar = { rowKey, idx };
                renderContent();
            });
        });
        if (pendingFocusBar) {
            const { rowKey, idx } = pendingFocusBar;
            pendingFocusBar = null;
            const targetBar = Array.from(body.querySelectorAll("[data-bar-row]")).find(
                (el) => el.dataset.barRow === rowKey && Number(el.dataset.barIdx) === idx
            );
            targetBar?.focus({ preventScroll: true });
        }
    };

    const fetchStatus = async (silent = false) => {
        if (!isAlive() || loading) return;
        loading = true;
        loadError = "";
        lastFetchAt = Date.now();
        if (!silent) renderContent();
        let hasNewData = false;
        try {
            const nextData = await api.getServersStatus();
            if (!isAlive()) return;
            const serverNowDate = nextData && nextData.server_now ? parseDate(nextData.server_now) : null;
            clockOffsetMs = serverNowDate ? (serverNowDate.getTime() - Date.now()) : 0;
            statusData = nextData;
            hasNewData = true;
        } catch (err) {
            if (!isAlive()) return;
            if (!statusData) {
                loadError = (err && err.message) || "Не удалось обновить статус";
            }
        } finally {
            lastFetchAt = Date.now();
            loading = false;
            if (isAlive() && (!silent || hasNewData || loadError)) {
                renderContent();
            }
        }
    };

    const onVisibilityChange = () => {
        if (!isAlive() || document.hidden) return;
        updateFooterLabel();
        maybeAutoRefresh();
    };

    tickTimerId = setInterval(() => {
        if (!isAlive() || document.hidden) return;
        updateFooterLabel();
        maybeAutoRefresh();
    }, 1000);
    document.addEventListener("visibilitychange", onVisibilityChange);

    void fetchStatus(false);
}
