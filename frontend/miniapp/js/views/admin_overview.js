import { api } from "../api.js?v=2.8.0";
import { formatNodeDisabledReason, formatNodeHealthState } from "../admin_labels.js?v=2.8.0";
import {
    escapeHtml,
    formatDate,
    openModal,
    roleLabel,
    showConfirmModal,
    showToast,
    withButtonLoading,
} from "../ui.js?v=2.8.0";

const _GIFT_CLICK_STATUS_LABELS = {
    claimed: { text: "Активирован", cls: "chip-ok" },
    already_claimed: { text: "Уже забран", cls: "chip-muted" },
    already_claimed_by_self: { text: "Повторно (свой)", cls: "chip-muted" },
    not_eligible: { text: "Не новый юзер", cls: "chip-warn" },
    self_claim: { text: "Своя ссылка", cls: "chip-muted" },
    event_disabled: { text: "Истёк / выкл.", cls: "chip-muted" },
    not_found: { text: "Не найден", cls: "chip-err" },
};

function _formatAdminUser(u) {
    if (!u) return "—";
    if (u.username) return `@${u.username}`;
    if (u.first_name) return `${u.first_name} (${u.telegram_id})`;
    return `ID ${u.telegram_id}`;
}

async function _openNyEventDetailsModal(state) {
    const wrap = document.createElement("div");
    wrap.className = "field";
    wrap.style.gap = "12px";
    wrap.innerHTML = `<div class="muted" style="text-align:center; padding:24px 0;">Загрузка статистики ивента...</div>`;
    const close = openModal("Статистика Новогоднего ивента", wrap);

    let data;
    try {
        data = await api.getNyEventDetails();
    } catch (err) {
        if (!wrap.isConnected) return;
        wrap.innerHTML = `<div class="text-err">${escapeHtml(err.message || "Не удалось загрузить статистику")}</div>`;
        return;
    }
    if (!wrap.isConnected) return;

    const s = data.summary || {};
    const prizes = data.prize_breakdown || [];
    const participants = data.participants || [];
    const giftPasses = data.gift_passes || [];
    const giftClicks = data.gift_clicks || [];
    const newUsers = data.new_event_users || [];

    let activeTab = "participants";
    let partFilter = "all";

    const pct = (num, den) => (den > 0 ? `${Math.round((num / den) * 100)}%` : "0%");
    const openUserBtn = (u, extraStyle = "") => {
        if (!u || !u.id) return `<span class="muted">—</span>`;
        return `<button type="button" class="btn btn-sm btn-ghost btn-ghost-inline" data-ny-open-user="${u.id}" style="padding:0; font-weight:600; text-align:left; ${extraStyle}">${escapeHtml(_formatAdminUser(u))}</button>`;
    };

    const renderList = () => {
        const listEl = wrap.querySelector("#nyStatsTabBody");
        if (!listEl) return;

        if (activeTab === "participants") {
            const filters = [
                { id: "all", label: `Все (${participants.length})` },
                { id: "box", label: `Коробка (${participants.filter((p) => p.box_opened_at).length})` },
                { id: "gift", label: `Пропуск (${participants.filter((p) => p.gift_created_at).length})` },
                { id: "viewed_only", label: `Смотрели (${participants.filter((p) => p.wrapped_viewed_at && !p.box_opened_at).length})` },
                { id: "unpaid", label: `Неопл. (${participants.filter((p) => !p.qualified).length})` },
                { id: "not_entered", label: `Не зашли (${participants.filter((p) => p.qualified && !p.wrapped_viewed_at && !p.box_opened_at).length})` },
            ];
            const filtered = participants.filter((p) => {
                if (partFilter === "box") return Boolean(p.box_opened_at);
                if (partFilter === "gift") return Boolean(p.gift_created_at);
                if (partFilter === "viewed_only") return Boolean(p.wrapped_viewed_at && !p.box_opened_at);
                if (partFilter === "unpaid") return !p.qualified;
                if (partFilter === "not_entered") return Boolean(p.qualified && !p.wrapped_viewed_at && !p.box_opened_at);
                return true;
            });
            const cohortLabel = (c) => (c === "recap" ? "Итоги 2026" : (c === "box" ? "Коробка" : "Неопл."));
            listEl.innerHTML = `
                <div class="filter-pills" style="margin-bottom:8px;">
                    ${filters.map((f) => `<button type="button" class="pill-btn ${partFilter === f.id ? "active" : ""}" data-ny-pfilter="${f.id}">${escapeHtml(f.label)}</button>`).join("")}
                </div>
                ${filtered.length ? `
                    <div class="history-list">
                        ${filtered.map((p) => {
                            const prizeChip = p.box_prize_rub != null
                                ? `<span class="chip chip-ok">+${p.box_prize_rub} ₽</span>`
                                : (p.wrapped_viewed_at ? `<span class="chip chip-muted">Смотрел</span>` : `<span class="chip chip-muted">Не зашёл</span>`);
                            const giftLine = p.gift_claimed
                                ? `Пропуск активирован (${escapeHtml(_formatAdminUser(p.gift_claimed_by))})`
                                : (p.gift_created_at ? "Пропуск создан, ждёт друга" : "Пропуск не создан");
                            return `
                                <div class="history-row">
                                    <div class="row">
                                        <span>${openUserBtn(p.user)} <span class="muted" style="font-size:11px;">· ${cohortLabel(p.cohort)}</span></span>
                                        ${prizeChip}
                                    </div>
                                    <div class="history-row-meta">
                                        <span>Вход: ${p.wrapped_viewed_at ? formatDate(p.wrapped_viewed_at) : "—"}</span>
                                        <span>Оплат: ${Number(p.real_paid_rub || 0)} ₽</span>
                                    </div>
                                    ${p.box_opened_at ? `<div class="meta-text">Бонус получен: ${formatDate(p.box_opened_at)} · ${giftLine}</div>` : `<div class="meta-text">${giftLine}</div>`}
                                </div>
                            `;
                        }).join("")}
                    </div>
                ` : `<div class="meta-text" style="padding:12px 0; text-align:center;">Записей нет</div>`}
            `;
            listEl.querySelectorAll("[data-ny-pfilter]").forEach((btn) => {
                btn.addEventListener("click", () => {
                    partFilter = btn.dataset.nyPfilter || "all";
                    renderList();
                });
            });
        } else if (activeTab === "passes") {
            listEl.innerHTML = giftPasses.length ? `
                <div class="history-list">
                    ${giftPasses.map((g) => `
                        <div class="history-row">
                            <div class="row">
                                <span>${openUserBtn(g.sender)} → ${g.recipient ? openUserBtn(g.recipient) : `<span class="muted">ждёт друга</span>`}</span>
                                <span class="chip ${g.gift_claimed ? (g.recipient_is_active ? "chip-ok" : "chip-warn") : "chip-muted"}">
                                    ${g.gift_claimed ? (g.recipient_paid_rub > 0 ? `Оплатил ${g.recipient_paid_rub} ₽` : "Активирован") : "Ожидает"}
                                </span>
                            </div>
                            <div class="history-row-meta">
                                <span>Создан: ${g.gift_created_at ? formatDate(g.gift_created_at) : "—"}</span>
                                <span>Активирован: ${g.gift_claimed_at ? formatDate(g.gift_claimed_at) : "—"}</span>
                            </div>
                            ${g.gift_claimed ? `<div class="meta-text">${g.referrer_attached ? "Привязан как реферал" : "Реферер уже был другой"} · Оплат после пропуска: ${Number(g.recipient_paid_rub || 0)} ₽</div>` : ""}
                        </div>
                    `).join("")}
                </div>
            ` : `<div class="meta-text" style="padding:12px 0; text-align:center;">Гостевые пропуска ещё не создавались</div>`;
        } else if (activeTab === "clicks") {
            const clicksTotal = Number(s.gift_clicks_total ?? giftClicks.length);
            const clicksTruncated = clicksTotal > giftClicks.length
                ? `<div class="meta-text" style="margin-bottom:6px;">Показаны последние ${giftClicks.length} из ${clicksTotal}</div>`
                : "";
            listEl.innerHTML = giftClicks.length ? `
                ${clicksTruncated}
                <div class="history-list">
                    ${giftClicks.map((c) => {
                        const meta = _GIFT_CLICK_STATUS_LABELS[c.status] || { text: c.status, cls: "chip-muted" };
                        return `
                            <div class="history-row">
                                <div class="row">
                                    <span>${openUserBtn(c.user)}${c.sender ? ` <span class="muted" style="font-size:11px;">от ${escapeHtml(_formatAdminUser(c.sender))}</span>` : ""}</span>
                                    <span class="chip ${meta.cls}">${escapeHtml(meta.text)}</span>
                                </div>
                                <div class="meta-text">${c.created_at ? formatDate(c.created_at) : "—"}</div>
                            </div>
                        `;
                    }).join("")}
                </div>
            ` : `<div class="meta-text" style="padding:12px 0; text-align:center;">Переходов по ссылкам пропуска пока нет</div>`;
        } else {
            const srcLabels = {
                ny_gift: { text: "Новогодний пропуск", cls: "chip-ok" },
                referral: { text: "Рефералка", cls: "chip-standard" },
                direct: { text: "Напрямую", cls: "chip-muted" },
            };
            const newTotal = Number(s.new_users_total ?? newUsers.length);
            const newTruncated = newTotal > newUsers.length
                ? `<div class="meta-text" style="margin-bottom:6px;">Показаны последние ${newUsers.length} из ${newTotal}</div>`
                : "";
            listEl.innerHTML = newUsers.length ? `
                ${newTruncated}
                <div class="history-list">
                    ${newUsers.map((n) => {
                        const sl = srcLabels[n.source] || srcLabels.direct;
                        return `
                            <div class="history-row">
                                <div class="row">
                                    <span>${openUserBtn(n.user)}</span>
                                    <span class="chip ${sl.cls}">${sl.text}</span>
                                </div>
                                <div class="history-row-meta">
                                    <span>Вход в бот: ${n.created_at ? formatDate(n.created_at) : "—"}</span>
                                    <span>Оплатил: ${Number(n.real_paid_rub || 0)} ₽</span>
                                </div>
                                ${n.inviter ? `<div class="meta-text">Пригласил: ${openUserBtn(n.inviter)}</div>` : ""}
                            </div>
                        `;
                    }).join("")}
                </div>
            ` : `<div class="meta-text" style="padding:12px 0; text-align:center;">Новых регистраций с 9 декабря пока нет</div>`;
        }

        listEl.querySelectorAll("[data-ny-open-user]").forEach((btn) => {
            btn.addEventListener("click", () => {
                const uid = Number(btn.dataset.nyOpenUser);
                if (Number.isFinite(uid)) {
                    close();
                    state.onOpenUser?.(uid);
                }
            });
        });
    };

    wrap.innerHTML = `
        <div class="overview-grid">
            <div class="pulse-card">
                <span class="pulse-label">Открыли ивент</span>
                <span class="pulse-val">${Number(s.views || 0)} / ${Number(s.qualified_total || 0)}</span>
                <span class="pulse-sub">Конверсия ${pct(s.views, s.qualified_total)} · +${Number(s.unpaid_views || 0)} неопл.</span>
            </div>
            <div class="pulse-card">
                <span class="pulse-label">Коробки</span>
                <span class="pulse-val">${Number(s.boxes_opened || 0)}</span>
                <span class="pulse-sub">${Number(s.bonus_total_rub || 0)} ₽ · ср. ${Number(s.avg_prize_rub || 0)} ₽</span>
            </div>
            <div class="pulse-card">
                <span class="pulse-label">Пропуска</span>
                <span class="pulse-val">${Number(s.gifts_claimed || 0)} / ${Number(s.gifts_created || 0)}</span>
                <span class="pulse-sub">Кликов: ${Number(s.gift_clicks_total || 0)} · Оплатили: ${Number(s.gifts_converted_paid_count || 0)} (${Number(s.gifts_converted_paid_rub || 0)} ₽)</span>
            </div>
            <div class="pulse-card">
                <span class="pulse-label">Новые в боте</span>
                <span class="pulse-val">${Number(s.new_users_total || 0)}</span>
                <span class="pulse-sub">Пропуск: ${Number(s.new_users_via_gift || 0)} · Реф: ${Number(s.new_users_via_referral || 0)} · Прямые: ${Number(s.new_users_direct || 0)}</span>
            </div>
        </div>
        <div class="filter-pills" aria-label="Разбивка по призам">
            ${prizes.map((pr) => `<span class="chip ${pr.count > 0 ? "chip-ok" : "chip-muted"}">+${pr.rub} ₽: ${pr.count} шт. (${pr.total_rub} ₽)</span>`).join("")}
        </div>
        <div class="seg-group" id="nyStatsTabs">
            <button type="button" class="seg-btn active" data-ny-tab="participants">Участники</button>
            <button type="button" class="seg-btn" data-ny-tab="passes">Пропуска (${giftPasses.length})</button>
            <button type="button" class="seg-btn" data-ny-tab="clicks">Переходы (${Number(s.gift_clicks_total ?? giftClicks.length)})</button>
            <button type="button" class="seg-btn" data-ny-tab="new_users">Новые (${Number(s.new_users_total ?? newUsers.length)})</button>
        </div>
        <div id="nyStatsTabBody" style="max-height:46vh; overflow-y:auto;"></div>
    `;

    wrap.querySelectorAll("[data-ny-tab]").forEach((btn) => {
        btn.addEventListener("click", () => {
            activeTab = btn.dataset.nyTab || "participants";
            wrap.querySelectorAll("[data-ny-tab]").forEach((b) => b.classList.toggle("active", b === btn));
            renderList();
        });
    });

    renderList();
}

let _overviewReqId = 0;

function _translateWorkerState(state) {
    const s = String(state || "").trim().toLowerCase();
    const map = {
        ok: "ОК",
        healthy: "ОК",
        running: "Работает",
        idle: "Ожидание",
        starting: "Запуск",
        restarting: "Перезапуск",
        degraded: "Сбой",
        stale: "Устарел",
        cooldown: "Пауза",
        warn: "Внимание",
        warning: "Внимание",
        error: "Ошибка",
        failed: "Ошибка",
        dead: "Остановлен",
        stopped: "Остановлен",
    };
    return map[s] || state || "—";
}

function _formatAgeSec(sec) {
    if (sec == null || !Number.isFinite(Number(sec))) return "";
    const s = Math.max(0, Math.round(Number(sec)));
    if (s < 60) return `${s} сек назад`;
    const m = Math.floor(s / 60);
    if (m < 60) return `${m} мин назад`;
    const h = Math.floor(m / 60);
    if (h < 24) return `${h} ч назад`;
    const d = Math.floor(h / 24);
    return `${d} дн назад`;
}

function _translateBroadcastStatus(status) {
    const s = String(status || "").trim().toLowerCase();
    const map = {
        in_progress: "выполняется",
        completed: "завершена",
        cancelled: "остановлена",
        failed: "ошибка",
    };
    return map[s] || status || "выполняется";
}

function _normalizeWorkers(workersPayload) {
    if (!workersPayload) return [];
    const inner =
        typeof workersPayload === "object" &&
        !Array.isArray(workersPayload) &&
        workersPayload.workers !== undefined
            ? workersPayload.workers
            : workersPayload;
    if (!inner) return [];
    if (Array.isArray(inner)) {
        return inner.map((w, idx) => ({
            name: w.name || w.worker || `worker-${idx + 1}`,
            ...w,
        }));
    }
    if (typeof inner === "object") {
        return Object.entries(inner).map(([name, info]) => ({
            name,
            ...(info && typeof info === "object" ? info : { state: String(info ?? "") }),
        }));
    }
    return [];
}

function _workerStatusChip(state, failures) {
    const s = String(state || "").toLowerCase();
    const failCount = Number(failures || 0);
    const label = _translateWorkerState(state);
    if (failCount > 0 || s === "error" || s === "failed" || s === "dead" || s === "stopped") {
        return `<span class="chip chip-err">${escapeHtml(label === "—" ? "Ошибка" : label)}</span>`;
    }
    if (s === "degraded" || s === "warn" || s === "warning" || s === "stale" || s === "cooldown" || s === "starting" || s === "restarting") {
        return `<span class="chip chip-warn">${escapeHtml(label === "—" ? "Внимание" : label)}</span>`;
    }
    if (s === "ok" || s === "running" || s === "healthy" || s === "idle") {
        return `<span class="chip chip-ok">${escapeHtml(label === "—" ? "ОК" : label)}</span>`;
    }
    return `<span class="chip chip-muted">${escapeHtml(label)}</span>`;
}

function _problemLabel(p) {
    const parts = [];
    if (p.disabled_reason) parts.push(formatNodeDisabledReason(p.disabled_reason));
    if (p.ingress_problem) parts.push("проблема Ingress");
    if (p.cdn_problem) parts.push("проблема CDN");
    if (Number(p.module_errors_count || 0) > 0) parts.push(`ошибки модулей: ${p.module_errors_count}`);
    if (!parts.length && p.health_state) parts.push(formatNodeHealthState(p.health_state));
    return parts.join(" · ");
}

function _renderOverviewContent(root, state, data) {
    const nodes = data.nodes || {};
    const problems = Array.isArray(nodes.problems) ? nodes.problems : [];
    const finances = data.finances || {};
    const users = data.users || {};
    const activeBroadcast = data.active_broadcast || null;
    const workers = _normalizeWorkers(data.workers);

    const banners = [];
    if (data.payments_maintenance_enabled) {
        banners.push(`
            <button type="button" class="alert-banner warn" data-nav="finances">
                <span style="min-width:0; flex:1;">Техническое обслуживание платежей включено</span>
                <span class="chip chip-warn" style="white-space:nowrap; flex-shrink:0;">Финансы →</span>
            </button>
        `);
    }
    for (const p of problems) {
        banners.push(`
            <button type="button" class="alert-banner err" data-open-node="${escapeHtml(p.id)}">
                <div style="min-width:0; flex:1;">
                    <strong>${escapeHtml(p.name || `Нода #${p.id}`)}</strong>
                    <span class="muted">(${escapeHtml(roleLabel(p.role))})</span>
                    <div class="pulse-sub">${escapeHtml(_problemLabel(p))}</div>
                </div>
                <span class="chip chip-err" style="white-space:nowrap; flex-shrink:0;">Открыть →</span>
            </button>
        `);
    }
    if (Number(finances.attention_orders_count || 0) > 0) {
        banners.push(`
            <button type="button" class="alert-banner warn" data-nav="attention-orders">
                <span style="min-width:0; flex:1;">Заказы требуют внимания: <strong>${Number(finances.attention_orders_count)}</strong></span>
                <span class="chip chip-warn" style="white-space:nowrap; flex-shrink:0;">Проверить →</span>
            </button>
        `);
    }

    const degradedOrOffline = Number(nodes.degraded || 0) + Number(nodes.offline || 0);
    const workerSnapshot =
        data.workers && typeof data.workers === "object" && !Array.isArray(data.workers)
            ? data.workers
            : null;
    const supervisorHealthy = workerSnapshot && "supervisor_healthy" in workerSnapshot
        ? Boolean(workerSnapshot.supervisor_healthy)
        : null;
    const fatalShutdown = workerSnapshot ? Boolean(workerSnapshot.fatal_shutdown) : false;
    const supervisorBadgeHtml = fatalShutdown
        ? `<span class="chip chip-err">Аварийная остановка</span>`
        : supervisorHealthy === true
            ? `<span class="chip chip-ok">Воркеры ОК</span>`
            : supervisorHealthy === false
                ? `<span class="chip chip-warn">Сбой</span>`
                : "";
    const workersWithErrors = workers.filter((w) => {
        const st = String(w.state || "").toLowerCase();
        return (
            Number(w.consecutive_failures || 0) > 0 ||
            Boolean(w.last_error_type) ||
            st === "failed" ||
            st === "error" ||
            st === "dead" ||
            st === "cooldown"
        );
    }).length;

    const activeProcessed = activeBroadcast
        ? Number(activeBroadcast.processed_count ?? activeBroadcast.success_count ?? 0)
        : 0;
    const fourthTileHtml = activeBroadcast
        ? `
            <button type="button" class="pulse-card" data-nav="broadcasts">
                <span class="pulse-label">Активная рассылка</span>
                <span class="pulse-val">${activeProcessed} / ${Number(activeBroadcast.total_count || 0)}</span>
                <span class="pulse-sub">Статус: ${escapeHtml(_translateBroadcastStatus(activeBroadcast.status))}</span>
            </button>
        `
        : "";

    const workersHtml = workers.length
        ? workers
            .map((w) => {
                const fails = Number(w.consecutive_failures || 0);
                const stateVal = w.state || "—";
                const stateLabel = _translateWorkerState(stateVal);
                const errorType = w.last_error_type || "";
                const startedAge = _formatAgeSec(w.last_started_age_sec);
                const errorAge = _formatAgeSec(w.last_error_age_sec);
                const criticalBadge = w.critical
                    ? ` <span class="chip chip-muted">критич.</span>`
                    : "";
                return `
                    <div class="history-row">
                        <div class="history-row-head">
                            <span><strong>${escapeHtml(w.name)}</strong>${criticalBadge}</span>
                            ${_workerStatusChip(stateVal, fails)}
                        </div>
                        <div class="history-row-meta">
                            <span>Состояние: ${escapeHtml(stateLabel)}</span>
                            <span>Сбоев подряд: ${fails}</span>
                        </div>
                        ${startedAge ? `<div class="meta-text">Запуск: ${escapeHtml(startedAge)}</div>` : ""}
                        ${errorType ? `<div class="pulse-sub text-err">Последняя ошибка: ${escapeHtml(errorType)}${errorAge ? ` (${escapeHtml(errorAge)})` : ""}</div>` : ""}
                    </div>
                `;
            })
            .join("")
        : `<div class="meta-text">Нет данных о фоновых воркерах.</div>`;

    const mtprotoUrl = state.mtprotoProxyUrl ?? "";
    const settingsLoaded = Boolean(state.incySettingsLoaded);
    const nyEv = data.ny_event || null;
    const nyAllowed = nyEv ? Boolean(nyEv.allowed) : true;
    const nyThemeAllowed = nyEv ? (nyEv.theme_allowed !== undefined ? Boolean(nyEv.theme_allowed) : true) : true;
    const nyStatusLabel = nyEv ? escapeHtml(nyEv.status_label || (nyEv.enabled ? "Активен" : "Выключен")) : "";
    const nyThemeStatusLabel = nyEv
        ? escapeHtml(nyEv.theme_status_label || (nyEv.theme_enabled ? "Активна" : "Выключена"))
        : "";
    const nyScheduleLabel = nyEv ? escapeHtml(nyEv.schedule_label || "9 дек — 1 янв (МСК)") : "";
    const nyLaunchStatus = nyEv
        ? escapeHtml(
            nyEv.launch_status_label
            || (nyEv.launch_notified_at
                ? `отправлена (${Number(nyEv.launch_notified_count || 0)} чел.)`
                : (nyAllowed ? "ждёт старта" : "отключена (ивент выключен)"))
        )
        : "";
    const nyLaunchLine = nyEv ? `Рассылка старта: ${nyLaunchStatus}` : "";
    const promoCfg = data.promo_discount || {};
    const promoEnabled = Boolean(promoCfg.enabled);
    const promoActive = Boolean(promoCfg.active);
    const promoExpired = Boolean(promoCfg.expired);
    const promoPercent = Number(promoCfg.percent || 0);
    const promoLabel = String(promoCfg.label || "Праздничная скидка");
    const promoEndsDate = String(promoCfg.ends_date_msk || "");
    const promoEndsLabel = String(promoCfg.ends_label || "");
    const promoChipClass = promoActive ? "chip-ok" : (promoExpired ? "chip-warn" : "chip-muted");
    const promoChipText = promoActive
        ? `−${promoPercent}%${promoEndsLabel ? ` · ${promoEndsLabel}` : ""}`
        : (promoExpired ? "Истекла" : "Выключена");
    const promoDiscountCardHtml = `
            <section class="card">
                <div class="row">
                    <h2 class="card-title">Акционная скидка</h2>
                    <span class="chip ${promoChipClass}">${escapeHtml(promoChipText)}</span>
                </div>
                <form id="overviewPromoDiscountForm" class="field" style="gap:10px;" autocomplete="off">
                    <label class="toggle-row" for="overviewPromoEnabledChk">
                        <span>Включить скидку на покупку и продление</span>
                        <span class="switch">
                            <input id="overviewPromoEnabledChk" name="enabled" type="checkbox" ${promoEnabled ? "checked" : ""}>
                            <span class="switch-track"></span>
                        </span>
                    </label>
                    <div class="grid-2">
                        <div class="field">
                            <label for="overviewPromoPercentInput">Скидка (%)</label>
                            <input id="overviewPromoPercentInput" name="percent" class="input" type="number" min="0" max="50" step="1" value="${promoPercent}" autocomplete="off">
                        </div>
                        <div class="field">
                            <label for="overviewPromoEndsInput">По какое число (МСК)</label>
                            <input id="overviewPromoEndsInput" name="ends_at" class="input" type="date" value="${escapeHtml(promoEndsDate)}" autocomplete="off">
                        </div>
                    </div>
                    <div class="field">
                        <label for="overviewPromoLabelInput">Название акции</label>
                        <input id="overviewPromoLabelInput" name="label" class="input" type="text" maxlength="60" value="${escapeHtml(promoLabel)}" placeholder="Новогодняя скидка" autocomplete="off">
                    </div>
                    <div class="meta-text">Применяется к покупке, продлению и автопродлению Стандарта и БИ (без суммирования с реферальной скидкой). Пустая дата = без ограничения по сроку.</div>
                    <button id="overviewPromoSaveBtn" type="submit" class="btn btn-primary btn-sm">Сохранить скидку</button>
                </form>
            </section>
    `;

    const nyEventCardHtml = nyEv ? `
            <section class="card">
                <div class="row">
                    <h2 class="card-title">Новогодний ивент ${Number(nyEv.event_year || 2026)}</h2>
                    <span class="chip ${nyEv.enabled ? "chip-ok" : "chip-muted"}">${nyStatusLabel}</span>
                </div>
                <label class="toggle-row" for="overviewNyEventChk">
                    <span>Ивент и подарки (${nyScheduleLabel})</span>
                    <span class="switch">
                        <input id="overviewNyEventChk" type="checkbox" ${nyAllowed ? "checked" : ""}>
                        <span class="switch-track"></span>
                    </span>
                </label>
                <label class="toggle-row" for="overviewNyThemeChk">
                    <span>Зимнее оформление и снег (${nyThemeStatusLabel})</span>
                    <span class="switch">
                        <input id="overviewNyThemeChk" type="checkbox" ${nyThemeAllowed ? "checked" : ""}>
                        <span class="switch-track"></span>
                    </span>
                </label>
                <div class="meta-text">${nyLaunchLine} · Зимняя тема включается с 9 дек и остаётся до ручного выключения</div>
                <div class="overview-grid">
                    <div class="pulse-card">
                        <span class="pulse-label">Открыли ивент</span>
                        <span class="pulse-val">${Number(nyEv.views || 0)} / ${Number(nyEv.qualified_total || 0)}</span>
                        <span class="pulse-sub">Оплата от ${Number(nyEv.min_paid_rub || 67)} ₽${Number(nyEv.unpaid_views || 0) > 0 ? ` · +${Number(nyEv.unpaid_views)} неопл.` : ""}</span>
                    </div>
                    <div class="pulse-card">
                        <span class="pulse-label">Коробки</span>
                        <span class="pulse-val">${Number(nyEv.boxes_opened || 0)}</span>
                        <span class="pulse-sub">Выдано ${Number(nyEv.bonus_total_rub || 0)} ₽ бонусами</span>
                    </div>
                    <div class="pulse-card">
                        <span class="pulse-label">Пропуска другу</span>
                        <span class="pulse-val">${Number(nyEv.gifts_created || 0)}</span>
                        <span class="pulse-sub">Активир.: ${Number(nyEv.gifts_claimed || 0)}${Number(nyEv.gift_clicks_total || 0) > 0 ? ` · Переходов: ${Number(nyEv.gift_clicks_total)}` : ""}</span>
                    </div>
                </div>
                <div class="row">
                    <button id="overviewNyDetailsBtn" type="button" class="btn btn-sm btn-ghost btn-ghost-inline">Подробная статистика →</button>
                </div>
            </section>
    ` : "";

    const refOv = data.referrals || null;
    const topRefs = (refOv && Array.isArray(refOv.top_referrers)) ? refOv.top_referrers : [];
    const referralsCardHtml = refOv ? `
            <section class="card">
                <div class="row">
                    <h2 class="card-title">Реферальная программа</h2>
                    <span class="chip chip-muted">от ${Number(refOv.active_min_topup_rub || 67)} ₽</span>
                </div>
                <div class="overview-grid">
                    <div class="pulse-card">
                        <span class="pulse-label">Рефералов</span>
                        <span class="pulse-val">${Number(refOv.active_referrals_total || 0)} / ${Number(refOv.total_referred_users || 0)}</span>
                        <span class="pulse-sub">Активных / всего</span>
                    </div>
                    <div class="pulse-card">
                        <span class="pulse-label">Пригласили</span>
                        <span class="pulse-val">${Number(refOv.distinct_referrers || 0)}</span>
                        <span class="pulse-sub">Участников с рефералами</span>
                    </div>
                    <div class="pulse-card">
                        <span class="pulse-label">Выплачено</span>
                        <span class="pulse-val">${Number(refOv.total_bonus_paid_rub || 0)} ₽</span>
                        <span class="pulse-sub">${Number(refOv.bonus_entries_count || 0)} начислений</span>
                    </div>
                </div>
                ${topRefs.length ? `
                    <details class="guide-details" style="margin-top:4px;">
                        <summary class="guide-summary">
                            <span>Топ пригласивших (${topRefs.length})</span>
                            <span class="meta-text">Показать</span>
                        </summary>
                        <div class="history-list" style="margin-top:8px;">
                            ${topRefs.map((r, idx) => `
                                <div class="history-row">
                                    <div class="row">
                                        <button type="button" class="btn btn-sm btn-ghost btn-ghost-inline" data-open-user="${r.id}" style="padding:0; font-weight:600;">
                                            #${idx + 1} ${escapeHtml(_formatAdminUser(r))}
                                        </button>
                                        <span class="chip chip-ok">${escapeHtml(r.tier_name)} ${Number(r.rate_pct || 15)}%</span>
                                    </div>
                                    <div class="history-row-meta">
                                        <span>Активных: ${Number(r.active_count || 0)} / ${Number(r.invited_count || 0)}</span>
                                        <span>Бонусов: +${Number(r.earned_rub || 0)} ₽</span>
                                    </div>
                                </div>
                            `).join("")}
                        </div>
                    </details>
                ` : ""}
            </section>
    ` : "";

    root.innerHTML = `
        <div class="stack-md">
            ${banners.length ? `<div class="stack-sm">${banners.join("")}</div>` : ""}

            <div class="overview-grid">
                <button type="button" class="pulse-card" data-nav="nodes">
                    <span class="pulse-label">Ноды</span>
                    <span class="pulse-val">${Number(nodes.online || 0)} / ${Number(nodes.total || 0)}</span>
                    <span class="pulse-sub">Проблемы: ${degradedOrOffline} · Откл.: ${Number(nodes.disabled || 0)}</span>
                </button>
                <div class="pulse-card">
                    <span class="pulse-label">Пользователи</span>
                    <span class="pulse-val">${Number(users.total || 0)}</span>
                    <span class="pulse-sub">Стандарт: ${Number(users.active_standard || 0)} · БИ: ${Number(users.active_wi || 0)}</span>
                    <div class="row row-start">
                        <button type="button" class="btn btn-sm btn-ghost btn-ghost-inline" data-nav="users">
                            Все →
                        </button>
                        <button type="button" class="btn btn-sm btn-ghost btn-ghost-inline" data-nav="expiring-users">
                            Истекают (3д): ${Number(users.expiring_3d || 0)} →
                        </button>
                    </div>
                </div>
                <button type="button" class="pulse-card" data-nav="finances">
                    <span class="pulse-label">Выручка</span>
                    <span class="pulse-val">${Number(finances.revenue_24h || 0)} ₽</span>
                    <span class="pulse-sub">24ч · 7д: ${Number(finances.revenue_7d || 0)} ₽${finances.attention_orders_count ? ` · Внимание: ${finances.attention_orders_count}` : ""}</span>
                </button>
                ${fourthTileHtml}
            </div>

            <section class="card">
                <form id="overviewQuickSearchForm" class="row-nowrap" autocomplete="off">
                    <label for="overviewQuickSearchInput" class="visually-hidden">Быстрый поиск пользователя</label>
                    <input
                        id="overviewQuickSearchInput"
                        class="input"
                        type="search"
                        placeholder="Поиск пользователя (@username, ID)"
                        autocomplete="off"
                        autocorrect="off"
                        autocapitalize="none"
                        spellcheck="false"
                    />
                    <button type="submit" class="btn btn-primary btn-sm">Найти</button>
                </form>
            </section>

            <details class="guide-details">
                <summary class="guide-summary">
                    <span>Фоновые воркеры (${workers.length})${workersWithErrors ? ` · Ошибки: ${workersWithErrors}` : ""}</span>
                    ${supervisorBadgeHtml}
                </summary>
                <div class="history-list" style="margin-top:12px;">
                    ${workersHtml}
                </div>
            </details>

            ${promoDiscountCardHtml}

            ${nyEventCardHtml}

            ${referralsCardHtml}

            <section class="card">
                <div class="row">
                    <h2 class="card-title">Системные настройки</h2>
                    <span class="chip chip-muted">Telegram</span>
                </div>
                <form id="overviewSystemSettingsForm" class="field" style="gap:8px;" autocomplete="off">
                    <label for="overviewMtprotoProxyInput">Ссылка на доступ к Telegram (MTProto Proxy URL)</label>
                    ${
                        !settingsLoaded
                            ? `<div class="text-err" style="font-size:12px;">Не удалось загрузить текущие настройки. Сохранение отключено, чтобы не перезаписать ссылку.</div>`
                            : ""
                    }
                    <div class="row-nowrap">
                        <input
                            id="overviewMtprotoProxyInput"
                            name="mtproto_proxy_url"
                            class="input"
                            type="text"
                            maxlength="500"
                            value="${escapeHtml(mtprotoUrl)}"
                            placeholder="https://t.me/proxy?server=...&port=...&secret=..."
                            autocomplete="off"
                            autocorrect="off"
                            autocapitalize="none"
                            spellcheck="false"
                            ${settingsLoaded ? "" : "disabled"}
                        />
                        <button id="overviewSaveMtprotoBtn" type="submit" class="btn btn-primary btn-sm" style="flex-shrink:0;" ${settingsLoaded ? "" : "disabled"}>Сохранить</button>
                    </div>
                    <div class="meta-text">Кнопка быстрого подключения в боте и личном кабинете. Оставьте пустым, чтобы скрыть.</div>
                </form>
            </section>

            <div class="row">
                <button id="overviewRefreshBtn" type="button" class="btn btn-sm">Обновить</button>
            </div>
        </div>
    `;

    root.querySelectorAll("[data-open-node]").forEach((el) => {
        el.addEventListener("click", () => {
            const nodeId = Number(el.dataset.openNode);
            if (Number.isFinite(nodeId)) state.onOpenNode?.(nodeId);
        });
    });

    root.querySelectorAll("[data-nav]").forEach((el) => {
        el.addEventListener("click", (e) => {
            const target = el.dataset.nav;
            if (target === "finances") {
                state.onOpenFinances?.("", false, "orders");
            } else if (target === "attention-orders") {
                state.onOpenFinances?.("", true, "orders");
            } else if (target === "nodes") {
                state.onOpenNode?.(null);
            } else if (target === "users") {
                state.onOpenUsersFilter?.("all", "");
            } else if (target === "expiring-users") {
                e.stopPropagation();
                state.onOpenUsersFilter?.("expiring_3d", "");
            } else if (target === "broadcasts") {
                state.onOpenBroadcasts?.();
            }
        });
    });

    const searchForm = root.querySelector("#overviewQuickSearchForm");
    const searchInput = root.querySelector("#overviewQuickSearchInput");
    if (searchForm && searchInput) {
        searchForm.addEventListener("submit", (e) => {
            e.preventDefault();
            const q = searchInput.value.trim().replace(/^@/, "");
            state.onOpenUsersFilter?.("all", q);
        });
    }

    const sysForm = root.querySelector("#overviewSystemSettingsForm");
    const mtprotoInput = root.querySelector("#overviewMtprotoProxyInput");
    const saveMtprotoBtn = root.querySelector("#overviewSaveMtprotoBtn");
    if (sysForm && mtprotoInput) {
        mtprotoInput.addEventListener("input", () => mtprotoInput.removeAttribute("aria-invalid"));
        sysForm.addEventListener("submit", async (e) => {
            e.preventDefault();
            if (!state.incySettingsLoaded) {
                showToast("Не удалось загрузить текущие настройки. Обновите обзор.", "error");
                return;
            }
            const val = mtprotoInput.value.trim();
            if (val && !/^(https:\/\/t\.me\/proxy\?|tg:\/\/proxy\?)/i.test(val)) {
                mtprotoInput.setAttribute("aria-invalid", "true");
                mtprotoInput.focus();
                showToast("Ссылка должна начинаться с https://t.me/proxy? или tg://proxy?", "error");
                return;
            }
            await withButtonLoading(saveMtprotoBtn, "Сохранение...", async () => {
                try {
                    const res = await api.updateIncySettings({ mtproto_proxy_url: val });
                    const savedVal = res?.settings?.mtproto_proxy_url ?? val;
                    state.mtprotoProxyUrl = savedVal;
                    if (root.isConnected) mtprotoInput.value = savedVal;
                    showToast("Системные настройки сохранены");
                } catch (err) {
                    showToast(err.message || "Не удалось сохранить настройки", "error");
                }
            });
        });
    }

    const promoForm = root.querySelector("#overviewPromoDiscountForm");
    if (promoForm) {
        promoForm.addEventListener("submit", async (e) => {
            e.preventDefault();
            const enabledVal = Boolean(root.querySelector("#overviewPromoEnabledChk")?.checked);
            const pctRaw = String(root.querySelector("#overviewPromoPercentInput")?.value ?? "").trim();
            const pctVal = Number(pctRaw || 0);
            if (!Number.isInteger(pctVal) || pctVal < 0 || pctVal > 50) {
                showToast("Скидка должна быть целым числом от 0 до 50%", "error");
                return;
            }
            if (enabledVal && pctVal <= 0) {
                showToast("Для включения скидки укажите процент от 1 до 50%", "error");
                return;
            }
            const endsVal = String(root.querySelector("#overviewPromoEndsInput")?.value ?? "").trim();
            const labelVal = String(root.querySelector("#overviewPromoLabelInput")?.value ?? "").trim();
            const btn = root.querySelector("#overviewPromoSaveBtn");
            await withButtonLoading(btn, "Сохранение...", async () => {
                try {
                    const res = await api.setPromoDiscountSettings({
                        enabled: enabledVal,
                        percent: pctVal,
                        ends_at: endsVal || null,
                        label: labelVal || "Праздничная скидка",
                    });
                    if (res && res.promo_discount && state.overviewData) {
                        state.overviewData.promo_discount = res.promo_discount;
                    }
                    showToast(
                        res?.promo_discount?.active
                            ? `Акция включена: −${res.promo_discount.percent}%`
                            : "Настройки скидки сохранены"
                    );
                    if (root.isConnected && state.overviewData) {
                        _renderOverviewContent(root, state, state.overviewData);
                    }
                } catch (err) {
                    showToast(err.message || "Не удалось сохранить скидку", "error");
                }
            });
        });
    }

    const nyChk = root.querySelector("#overviewNyEventChk");
    if (nyChk) {
        let nyInFlight = false;
        nyChk.addEventListener("change", async () => {
            if (nyInFlight) return;
            const nextVal = nyChk.checked;
            nyInFlight = true;
            nyChk.disabled = true;
            try {
                const res = await api.setNyEventSettings({ enabled: nextVal });
                if (res && res.ny_event && state.overviewData) {
                    state.overviewData.ny_event = res.ny_event;
                }
                const sched = (res && res.ny_event && res.ny_event.schedule_label) || (nyEv && nyEv.schedule_label) || "";
                showToast(nextVal ? `Автозапуск ивента включён${sched ? ` (${sched})` : ""}` : "Новогодний ивент выключен");
                if (root.isConnected && state.overviewData) {
                    _renderOverviewContent(root, state, state.overviewData);
                }
            } catch (err) {
                nyChk.checked = !nextVal;
                showToast(err.message || "Не удалось изменить состояние ивента", "error");
            } finally {
                nyInFlight = false;
                if (nyChk.isConnected) nyChk.disabled = false;
            }
        });
    }

    const nyThemeChk = root.querySelector("#overviewNyThemeChk");
    if (nyThemeChk) {
        let nyThemeInFlight = false;
        nyThemeChk.addEventListener("change", async () => {
            if (nyThemeInFlight) return;
            const nextVal = nyThemeChk.checked;
            nyThemeInFlight = true;
            nyThemeChk.disabled = true;
            try {
                const res = await api.setNyEventSettings({ theme_enabled: nextVal });
                if (res && res.ny_event && state.overviewData) {
                    state.overviewData.ny_event = res.ny_event;
                }
                showToast(nextVal ? "Зимнее оформление включено (с 9 дек, до ручного выключения)" : "Зимнее оформление выключено");
                if (root.isConnected && state.overviewData) {
                    _renderOverviewContent(root, state, state.overviewData);
                }
            } catch (err) {
                nyThemeChk.checked = !nextVal;
                showToast(err.message || "Не удалось изменить зимнее оформление", "error");
            } finally {
                nyThemeInFlight = false;
                if (nyThemeChk.isConnected) nyThemeChk.disabled = false;
            }
        });
    }

    root.querySelectorAll("[data-open-user]").forEach((el) => {
        el.addEventListener("click", () => {
            const uid = Number(el.dataset.openUser);
            if (Number.isFinite(uid)) state.onOpenUser?.(uid);
        });
    });

    root.querySelector("#overviewNyDetailsBtn")?.addEventListener("click", () => {
        _openNyEventDetailsModal(state);
    });

    const refreshBtn = root.querySelector("#overviewRefreshBtn");
    if (refreshBtn) {
        refreshBtn.addEventListener("click", () => {
            withButtonLoading(refreshBtn, "Обновление...", () => renderAdminOverviewView(root, state));
        });
    }
}

export async function renderAdminOverviewView(root, state) {
    const reqId = ++_overviewReqId;
    if (state.overviewData) {
        _renderOverviewContent(root, state, state.overviewData);
    } else {
        root.innerHTML = `
            <section class="card card-center">
                <div class="muted">Загрузка обзора...</div>
            </section>
        `;
    }
    try {
        const [overviewRes, settingsRes] = await Promise.allSettled([
            api.getAdminOverview(),
            api.getIncySettings(),
        ]);
        if (reqId !== _overviewReqId || !root.isConnected || state.adminTab !== "overview" || state.mode !== "admin") return;
        if (overviewRes.status === "rejected") {
            throw overviewRes.reason;
        }
        const data = overviewRes.value;
        state.overviewData = data;
        if (settingsRes.status === "fulfilled" && settingsRes.value?.settings) {
            state.mtprotoProxyUrl = settingsRes.value.settings.mtproto_proxy_url || "";
            state.incySettingsLoaded = true;
        } else {
            state.incySettingsLoaded = false;
        }
        const activeId = document.activeElement && root.contains(document.activeElement) ? document.activeElement.id : "";
        const searchDraft = root.querySelector("#overviewQuickSearchInput")?.value ?? "";
        const mtprotoDraft = root.querySelector("#overviewMtprotoProxyInput")?.value ?? "";
        _renderOverviewContent(root, state, data);
        if (searchDraft) {
            const nextSearch = root.querySelector("#overviewQuickSearchInput");
            if (nextSearch) nextSearch.value = searchDraft;
        }
        if (activeId === "overviewMtprotoProxyInput") {
            const nextMtproto = root.querySelector("#overviewMtprotoProxyInput");
            if (nextMtproto) nextMtproto.value = mtprotoDraft;
        }
        if (activeId) {
            root.querySelector(`#${CSS.escape(activeId)}`)?.focus({ preventScroll: true });
        }
    } catch (err) {
        if (reqId !== _overviewReqId || !root.isConnected || state.adminTab !== "overview" || state.mode !== "admin") return;
        if (err && err.code === "init_data_expired") return;
        showToast(err.message || "Не удалось загрузить обзор", "error");
        if (state.overviewData) return;
        root.innerHTML = `
            <section class="card card-center">
                <h2 class="card-title">Не удалось загрузить обзор</h2>
                <p class="muted">${escapeHtml(err.message || "Ошибка запроса")}</p>
                <button id="overviewRetryBtn" type="button" class="btn btn-primary btn-sm">Повторить</button>
            </section>
        `;
        root.querySelector("#overviewRetryBtn")?.addEventListener("click", () => {
            renderAdminOverviewView(root, state);
        });
    }
}
