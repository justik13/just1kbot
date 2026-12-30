import { api } from "../api.js?v=2.8.0";
import { formatNodeDisabledReason } from "../admin_labels.js?v=2.8.0";
import {
    copyText,
    escapeHtml,
    formatDate,
    formatRelativeTime,
    healthChipInfo,
    openModal,
    renderCountryFlagField,
    renderFlagHtml,
    roleLabel,
    showConfirmModal,
    showToast,
    wireCountryFlagFields,
    withButtonLoading,
} from "../ui.js?v=2.8.0";

function _renderModules(node) {
    const mods = node.modules || {};
    const names = Object.keys(mods);
    if (!names.length) {
        return `<span class="chip chip-muted">Модули не настроены</span>`;
    }
    return names
        .map((name) => {
            const info = mods[name];
            const enabled = Boolean(info && typeof info === "object" ? info.enabled : info);
            const port = info && typeof info === "object" && info.port ? `:${info.port}` : "";
            return `<span class="chip ${enabled ? "chip-ok" : "chip-muted"}">${escapeHtml(name)}${escapeHtml(port)}</span>`;
        })
        .join("");
}

function _renderModuleErrors(node) {
    const errs = node.module_errors || {};
    const entries = Object.entries(errs);
    if (!entries.length) return "";
    const lines = entries
        .map(([k, v]) => `<div>• <b>${escapeHtml(k)}</b>: ${escapeHtml(v)}</div>`)
        .join("");
    return `<section class="danger-card"><h2 class="danger-card-title">Ошибки модулей (${entries.length})</h2><div class="meta-list text-err">${lines}</div></section>`;
}

function _metricBarHtml(label, pctRaw, extraText = "", errThreshold = 95) {
    if (pctRaw == null || !Number.isFinite(Number(pctRaw))) return "";
    const pct = Math.max(0, Math.min(100, Number(pctRaw)));
    const scale = (pct / 100).toFixed(4);
    const cls = pct >= errThreshold ? "err" : pct >= 80 ? "warn" : "";
    return `
        <div style="display:flex; flex-direction:column; gap:4px;">
            <div class="row" style="font-size:12px;">
                <span class="detail-label">${escapeHtml(label)}</span>
                <span class="tabular"><b>${pct.toFixed(1).replace(/\.0$/, "")}%</b>${extraText ? ` <span class="muted">(${escapeHtml(extraText)})</span>` : ""}</span>
            </div>
            <div class="metric-bar"><div class="metric-fill ${cls}" style="transform:scaleX(${scale})"></div></div>
        </div>
    `;
}

const _TRAFFIC_MODE_LABELS = {
    tx: "Исходящий (TX)",
    rx_tx: "Вх + Исх (RX+TX)",
    rx: "Входящий (RX)",
};

function _formatTrafficValue(bytes, unitBytes) {
    const val = Math.max(0, Number(bytes || 0)) / (unitBytes || (1024 ** 3));
    return (val >= 100 ? val.toFixed(1) : val.toFixed(2)).replace(/\.?0+$/, "");
}

function _getHostingTrafficMeta(node) {
    const tl = node.traffic_limit && typeof node.traffic_limit === "object" ? node.traffic_limit : null;
    const mode = String(tl?.mode || node.hosting_traffic_mode || "rx_tx");
    const unit = String(tl?.unit || node.hosting_traffic_unit || "gib");
    const unitBytes = Number(tl?.unit_bytes) || (unit === "gb" ? 1000 ** 3 : 1024 ** 3);
    const unitLabel = unit === "gb" ? "ГБ" : "ГиБ";
    const limitGb = Number(
        node.hosting_limit_gb != null
            ? node.hosting_limit_gb
            : tl && tl.limit_bytes
              ? Math.round(Number(tl.limit_bytes) / unitBytes)
              : 0
    ) || 0;
    const resetDay = Number(node.hosting_reset_day ?? tl?.reset_day ?? 1) || 1;
    const usedBytes = Number(tl?.used_bytes || 0);
    const txBytes = Number(tl?.tx_bytes || 0);
    const rxBytes = Number(tl?.rx_bytes || 0);
    const pct = tl && tl.pct != null ? Number(tl.pct) : (limitGb > 0 ? (usedBytes / (limitGb * unitBytes)) * 100 : 0);
    return {
        tl,
        mode,
        modeLabel: _TRAFFIC_MODE_LABELS[mode] || _TRAFFIC_MODE_LABELS.rx_tx,
        unit,
        unitBytes,
        unitLabel,
        limitGb,
        resetDay,
        usedBytes,
        txBytes,
        rxBytes,
        pct,
        usedText: _formatTrafficValue(usedBytes, unitBytes),
        txText: _formatTrafficValue(txBytes, unitBytes),
        rxText: _formatTrafficValue(rxBytes, unitBytes),
    };
}

function _renderTelemetryCard(node) {
    const sys = node.system_load && typeof node.system_load === "object" ? node.system_load : null;
    const disk = node.disk_usage && typeof node.disk_usage === "object" ? node.disk_usage : null;
    const tm = _getHostingTrafficMeta(node);
    const tl = tm.tl;
    const ssl = node.ssl_cert && typeof node.ssl_cert === "object" ? node.ssl_cert : null;
    const lastApply = node.last_apply && typeof node.last_apply === "object" ? node.last_apply : null;

    const cpuPct = sys && sys.cpu_percent != null ? sys.cpu_percent : null;
    const cpuSteal =
        sys && sys.cpu_steal_pct != null && Number.isFinite(Number(sys.cpu_steal_pct))
            ? Number(sys.cpu_steal_pct)
            : null;
    const cpuExtraParts = [];
    if (sys && sys.load_1m != null && Number.isFinite(Number(sys.load_1m))) {
        cpuExtraParts.push(`LA ${Number(sys.load_1m).toFixed(2)}`);
    }
    if (cpuSteal != null && cpuSteal > 0) {
        cpuExtraParts.push(`steal ${cpuSteal.toFixed(1).replace(/\.0$/, "")}%`);
    }
    const cpuLaExtra = cpuExtraParts.join(" · ");
    const ramPct = sys && sys.ram_percent != null ? sys.ram_percent : null;
    const diskPct =
        sys && sys.disk_percent != null
            ? sys.disk_percent
            : disk && disk.used_percent != null
                ? disk.used_percent
                : null;
    const diskSizeText =
        disk && disk.used_gb != null && disk.total_gb != null
            ? `${disk.used_gb} / ${disk.total_gb} ГБ`
            : disk && disk.used_bytes != null && disk.total_bytes != null
                ? `${(Number(disk.used_bytes) / 1024 ** 3).toFixed(1)} / ${(Number(disk.total_bytes) / 1024 ** 3).toFixed(1)} ГБ`
                : "";
    const diskInodes =
        sys && sys.disk_inodes_pct != null && Number.isFinite(Number(sys.disk_inodes_pct))
            ? Number(sys.disk_inodes_pct)
            : null;
    const diskExtraParts = [];
    if (diskSizeText) diskExtraParts.push(diskSizeText);
    if (diskInodes != null) {
        diskExtraParts.push(`inodes ${diskInodes.toFixed(1).replace(/\.0$/, "")}%`);
    }
    const diskExtra = diskExtraParts.join(" · ");

    const trafficText = tm.limitGb > 0
        ? `${tm.usedText} / ${tm.limitGb} ${tm.unitLabel}`
        : `${tm.usedText} ${tm.unitLabel}`;

    const hasOutageInfo =
        Boolean(node.disabled_reason) ||
        Boolean(node.ingress_problem) ||
        Boolean(node.cdn_problem) ||
        Number(node.consecutive_fails || 0) > 0 ||
        Number(node.consecutive_ingress_fails || 0) > 0 ||
        Number(node.consecutive_cdn_fails || 0) > 0 ||
        Boolean(node.problem_started_at) ||
        Boolean(ssl && (ssl.days_left != null || ssl.expires_at)) ||
        Boolean(lastApply);

    const sslDaysLeft = ssl && ssl.days_left != null && Number.isFinite(Number(ssl.days_left)) ? Math.floor(Number(ssl.days_left)) : null;
    const sslCls = sslDaysLeft != null ? (sslDaysLeft < 7 ? "chip-err" : sslDaysLeft < 14 ? "chip-warn" : "chip-ok") : "chip-muted";

    const applyStatusRaw = lastApply ? String(lastApply.status || "").toLowerCase() : "";
    const applyFailed = Boolean(
        lastApply &&
        (lastApply.ok === false ||
            applyStatusRaw === "failed" ||
            applyStatusRaw === "error" ||
            applyStatusRaw === "rollback" ||
            lastApply.rollback_error ||
            lastApply.error ||
            lastApply.rolled_back)
    );
    const applyBadgeCls = applyFailed ? "chip-err" : "chip-ok";
    const applyLabel = lastApply?.rolled_back
        ? "Откат"
        : applyFailed
          ? "Ошибка"
          : "Успешно";
    const applyAt = lastApply ? (lastApply.applied_at || lastApply.timestamp || lastApply.ts || lastApply.at || null) : null;
    const applyErrText = lastApply ? (lastApply.rollback_error || lastApply.error || "") : "";

    const hasEpochs = node.vless_synced_epoch != null || node.xray_instance_epoch != null;
    const epochMismatch =
        node.vless_synced_epoch != null &&
        node.xray_instance_epoch != null &&
        String(node.vless_synced_epoch) !== String(node.xray_instance_epoch);

    const bars = [
        _metricBarHtml("CPU", cpuPct, cpuLaExtra),
        _metricBarHtml("RAM", ramPct),
        _metricBarHtml("Диск", diskPct, diskExtra),
        tm.limitGb > 0 ? _metricBarHtml("Трафик хостинга", tm.pct, trafficText, 90) : "",
    ]
        .filter(Boolean)
        .join("");

    const modeUnitText = `${tm.modeLabel} · ${tm.unit === "gb" ? "ГБ (1000)" : "ГиБ (1024)"} · сброс ${tm.resetDay}-го`;

    return `
        <section class="card">
            <div class="row">
                <h2 class="card-title">Телеметрия и диагностика</h2>
                <button type="button" id="copyDiagBtn" class="btn btn-sm">Скопировать диагностику</button>
            </div>
            ${bars ? `<div class="stack-sm">${bars}</div>` : ""}
            <div class="detail-grid">
                ${tm.limitGb === 0 ? `
                <div class="detail-item">
                    <span class="detail-label">Трафик хостинга</span>
                    <span>${escapeHtml(tm.usedText)} ${tm.unitLabel} <span class="muted">(без лимита)</span></span>
                </div>` : ""}
                <div class="detail-item">
                    <span class="detail-label">Учёт и сброс</span>
                    <span>${escapeHtml(modeUnitText)}</span>
                </div>
                ${tm.txBytes > 0 || tm.rxBytes > 0 ? `
                <div class="detail-item">
                    <span class="detail-label">Счётчики с ноды (цикл)</span>
                    <span class="tabular">Исх (TX): ${escapeHtml(tm.txText)} ${tm.unitLabel} · Вх (RX): ${escapeHtml(tm.rxText)} ${tm.unitLabel}</span>
                </div>` : ""}
                ${tl && (tl.exceeded || Number(tl.pct) >= 90) ? `
                <div class="detail-item">
                    <span class="detail-label">Лимит трафика</span>
                    <span class="chip chip-err">${tl.exceeded ? "Превышен (≥100%)" : (!node.is_active && node.disabled_reason === "HOSTING_TRAFFIC_LIMIT" ? "Отключена по лимиту (≥90%)" : "≥90% лимита")}</span>
                </div>` : ""}
                ${node.disabled_reason ? `
                <div class="detail-item">
                    <span class="detail-label">Причина отключения</span>
                    <span class="chip chip-err">${escapeHtml(formatNodeDisabledReason(node.disabled_reason))}</span>
                </div>` : ""}
                ${node.ingress_problem || Number(node.consecutive_ingress_fails || 0) > 0 ? `
                <div class="detail-item">
                    <span class="detail-label">Ingress</span>
                    <span class="chip ${node.ingress_problem ? "chip-err" : "chip-warn"}">
                        ${node.ingress_problem ? "Проблема" : "Сбои"} (ошибок: ${Number(node.consecutive_ingress_fails || 0)})
                    </span>
                </div>` : ""}
                ${node.cdn_problem || Number(node.consecutive_cdn_fails || 0) > 0 ? `
                <div class="detail-item">
                    <span class="detail-label">CDN</span>
                    <span class="chip ${node.cdn_problem ? "chip-err" : "chip-warn"}">
                        ${node.cdn_problem ? "Проблема" : "Сбои"} (ошибок: ${Number(node.consecutive_cdn_fails || 0)})
                    </span>
                </div>` : ""}
                ${Number(node.consecutive_fails || 0) > 0 ? `
                <div class="detail-item">
                    <span class="detail-label">Ошибки опроса подряд</span>
                    <span class="chip chip-warn">${Number(node.consecutive_fails)}</span>
                </div>` : ""}
                ${node.problem_started_at ? `
                <div class="detail-item">
                    <span class="detail-label">Начало проблемы</span>
                    <span>${escapeHtml(formatRelativeTime(node.problem_started_at))} <span class="muted">(${escapeHtml(formatDate(node.problem_started_at))})</span></span>
                </div>` : ""}
                ${hasEpochs ? `
                <div class="detail-item">
                    <span class="detail-label">Epoch (Синхр. / Ядро)</span>
                    <span class="mono">
                        ${escapeHtml(node.vless_synced_epoch ?? "—")} / ${escapeHtml(node.xray_instance_epoch ?? "—")}
                        ${epochMismatch ? ` <span class="chip chip-warn">Рассинхрон</span>` : ""}
                    </span>
                </div>` : ""}
                ${ssl && (sslDaysLeft != null || ssl.expires_at) ? `
                <div class="detail-item">
                    <span class="detail-label">SSL-сертификат</span>
                    <span>
                        ${sslDaysLeft != null ? `<span class="chip ${sslCls}">${sslDaysLeft <= 0 ? "истёк" : `осталось ${sslDaysLeft} дн.`}</span>` : ""}
                        ${ssl.expires_at ? ` <span class="muted">(до ${escapeHtml(formatDate(ssl.expires_at))})</span>` : ""}
                    </span>
                </div>` : ""}
                ${lastApply ? `
                <div class="detail-item">
                    <span class="detail-label">Последний apply</span>
                    <span>
                        <span class="chip ${applyBadgeCls}">${escapeHtml(applyLabel)}</span>
                        ${applyAt ? ` <span class="muted">${escapeHtml(formatRelativeTime(applyAt))} (${escapeHtml(formatDate(applyAt))})</span>` : ""}
                    </span>
                </div>` : ""}
                <div class="detail-item">
                    <span class="detail-label">Последняя проверка</span>
                    <span>${escapeHtml(formatRelativeTime(node.last_successful_check))}${node.last_successful_check ? ` <span class="muted">(${escapeHtml(formatDate(node.last_successful_check))})</span>` : ""}</span>
                </div>
                ${!bars && !hasOutageInfo && !hasEpochs ? `<div class="muted" style="font-size:12px;">Метрики нагрузки пока не поступали.</div>` : ""}
            </div>
            ${applyErrText ? `<div class="text-err" style="margin-top:8px; padding:8px 12px; border-radius:8px; background:var(--accent-red-soft); border:1px solid rgba(248,113,113,0.32); font-size:12px; white-space:pre-wrap;">Ошибка применения: ${escapeHtml(applyErrText)}</div>` : ""}
        </section>
    `;
}

function _formatLinkItem(item) {
    if (item && typeof item === "object") {
        return item.name || item.domain || item.ip || item.host || item.id || JSON.stringify(item);
    }
    return String(item ?? "—");
}

function _formatCascadeLinks(links) {
    if (!links || typeof links !== "object") return "";
    const entries = Object.entries(links);
    if (!entries.length) return "";
    return entries
        .map(([group, val]) => {
            if (val && typeof val === "object" && !Array.isArray(val)) {
                const sub = Object.entries(val)
                    .map(([k, v]) => {
                        const txt = Array.isArray(v)
                            ? v.map(_formatLinkItem).join(", ") || "—"
                            : typeof v === "object" && v !== null
                              ? _formatLinkItem(v)
                              : String(v ?? "—");
                        return `<span class="chip chip-muted">${escapeHtml(k)}: ${escapeHtml(txt)}</span>`;
                    })
                    .join(" ");
                return `<div class="detail-item"><span class="detail-label">${escapeHtml(group)}</span><div class="filter-pills">${sub || "—"}</div></div>`;
            }
            const formatted = Array.isArray(val)
                ? val.map(_formatLinkItem).join(", ") || "—"
                : String(val ?? "—");
            return `<div class="detail-item"><span class="detail-label">${escapeHtml(group)}</span><span class="mono">${escapeHtml(formatted)}</span></div>`;
        })
        .join("");
}

function _renderTopologyCard(node) {
    const cdnDomains = node.cdn_domains && typeof node.cdn_domains === "object" ? Object.entries(node.cdn_domains) : [];
    const xhttpLocs = Array.isArray(node.xhttp_locations) ? node.xhttp_locations : [];
    const linksHtml = _formatCascadeLinks(node.links);

    if (!cdnDomains.length && !xhttpLocs.length && !linksHtml) {
        return "";
    }

    return `
        <section class="card">
            <h2 class="card-title">Multi-CDN и каскад</h2>
            <div class="detail-grid">
                ${cdnDomains.map(([k, v]) => `
                    <div class="detail-item">
                        <span class="detail-label">CDN (${escapeHtml(k)})</span>
                        <button type="button" class="mono-copy" data-copy="${escapeHtml(v)}">${escapeHtml(v)}</button>
                    </div>
                `).join("")}
                ${xhttpLocs.length ? `
                    <div class="detail-item">
                        <span class="detail-label" title="XHTTP Locations">Пути XHTTP</span>
                        <div class="filter-pills">
                            ${xhttpLocs.map((loc) => `<span class="chip chip-muted">${escapeHtml(typeof loc === "object" && loc !== null ? (loc.path || loc.location || JSON.stringify(loc)) : String(loc))}</span>`).join("")}
                        </div>
                    </div>
                ` : ""}
                ${linksHtml}
            </div>
        </section>
    `;
}

function _buildDiagnosticsText(node, lastCheck = null) {
    const health = healthChipInfo(node);
    const sys = node.system_load && typeof node.system_load === "object" ? node.system_load : null;
    const tm = _getHostingTrafficMeta(node);
    const tl = tm.tl;
    const cdnDomainsList = node.cdn_domains && typeof node.cdn_domains === "object" ? Object.entries(node.cdn_domains) : [];
    const cdnLine = cdnDomainsList.length
        ? `CDN Domains: ${cdnDomainsList.map(([k, v]) => `${k}=${v}`).join(", ")}`
        : (node.cdn_domain ? `CDN Domain: ${node.cdn_domain}` : null);
    const manualCheckLine = lastCheck && typeof lastCheck === "object"
        ? `Manual check: ok=${Boolean(lastCheck.ok)} http=${lastCheck.http_status ?? "—"} core=${lastCheck.core_running ?? "—"} grpc=${lastCheck.grpc_ok ?? "—"} latency=${lastCheck.latency_ms ?? "—"}ms checked=${lastCheck.checked_at || "—"}${lastCheck.error ? ` error=${lastCheck.error}` : ""}`
        : null;
    const lines = [
        `Node #${node.id}: ${node.name} (${roleLabel(node.role)})`,
        `Health: ${health.text} (${node.health_state || "—"}) | Active: ${Boolean(node.is_active)} | Lifecycle: ${node.lifecycle_status || "ACTIVE"}`,
        node.disabled_reason ? `Disabled reason: ${node.disabled_reason}` : null,
        `API URL: ${node.api_url || "—"}`,
        node.domain ? `Domain: ${node.domain}` : null,
        cdnLine,
        `Fails: total=${node.consecutive_fails || 0}, ingress=${node.consecutive_ingress_fails || 0} (problem=${Boolean(node.ingress_problem)}), cdn=${node.consecutive_cdn_fails || 0} (problem=${Boolean(node.cdn_problem)})`,
        sys ? `Load: CPU=${sys.cpu_percent ?? "—"}%${sys.cpu_steal_pct != null ? ` (steal=${sys.cpu_steal_pct}%)` : ""}, RAM=${sys.ram_percent ?? "—"}%, Disk=${sys.disk_percent ?? node.disk_usage?.used_percent ?? "—"}%${sys.disk_inodes_pct != null ? ` (inodes=${sys.disk_inodes_pct}%)` : ""}${sys.load_1m != null ? `, LA=${sys.load_1m}` : ""}` : null,
        tl || tm.limitGb > 0 ? `Traffic: ${tm.usedText}${tm.limitGb ? `/${tm.limitGb}` : ""} ${tm.unitLabel} (${Number(tm.pct || 0).toFixed(1)}%, mode=${tm.mode}, unit=${tm.unit}, exceeded=${Boolean(tl?.exceeded)}, reset_day=${tm.resetDay})` : null,
        `Epochs: sync=${node.vless_synced_epoch ?? "—"} / core=${node.xray_instance_epoch ?? "—"}`,
        `Last check: ${node.last_successful_check || "—"}`,
        manualCheckLine,
        node.module_errors && Object.keys(node.module_errors).length ? `Module errors: ${JSON.stringify(node.module_errors)}` : null,
    ];
    return lines.filter(Boolean).join("\n");
}

function _openTrafficLimitModal(node, onDone) {
    const tm = _getHostingTrafficMeta(node);
    const box = document.createElement("form");
    box.className = "field";
    box.style.gap = "12px";
    box.autocomplete = "off";
    box.innerHTML = `
        <div class="field">
            <label for="trafficModeSelect">Что учитывать</label>
            <select id="trafficModeSelect" name="hosting_traffic_mode" class="input" autofocus>
                <option value="tx" ${tm.mode === "tx" ? "selected" : ""}>Исходящий (TX), как у хостера</option>
                <option value="rx_tx" ${tm.mode === "rx_tx" ? "selected" : ""}>Входящий + Исходящий (RX + TX)</option>
                <option value="rx" ${tm.mode === "rx" ? "selected" : ""}>Входящий (RX)</option>
            </select>
        </div>
        <div class="field">
            <label for="trafficUnitSelect">Единицы измерения</label>
            <select id="trafficUnitSelect" name="hosting_traffic_unit" class="input">
                <option value="gb" ${tm.unit === "gb" ? "selected" : ""}>ГБ (1000 МБ, как у хостера)</option>
                <option value="gib" ${tm.unit === "gib" ? "selected" : ""}>ГиБ (1024 МиБ, бинарные)</option>
            </select>
        </div>
        <div class="grid-2">
            <div class="field">
                <label for="editNodeLimitGbInput">Лимит трафика (<span id="trafficLimitUnitLbl">${tm.unitLabel}</span>)</label>
                <input id="editNodeLimitGbInput" name="hosting_limit_gb" class="input tabular" type="number" min="0" max="1000000" step="1" value="${tm.limitGb}" aria-describedby="editNodeLimitHint" autocomplete="off">
                <div id="editNodeLimitHint" class="meta-text">0 = без ограничений</div>
            </div>
            <div class="field">
                <label for="editNodeResetDayInput">День сброса (1–31)</label>
                <input id="editNodeResetDayInput" name="hosting_reset_day" class="input tabular" type="number" min="1" max="31" step="1" value="${tm.resetDay}" autocomplete="off">
            </div>
        </div>
        <div class="field">
            <label for="editNodeUsedGbInput">Уже израсходовано за период (<span id="trafficUsedUnitLbl">${tm.unitLabel}</span>)</label>
            <input id="editNodeUsedGbInput" name="host_used_gb" class="input tabular" type="number" min="0" max="1000000" step="0.01" value="${escapeHtml(tm.usedBytes > 0 ? tm.usedText : "0")}" aria-describedby="editNodeUsedHint" autocomplete="off">
            <div id="editNodeUsedHint" class="meta-text">Введите расход из панели хостера или 0 для сброса</div>
        </div>
        <div id="trafficThresholdHint" class="meta-text"></div>
        <button type="submit" class="btn btn-primary">Сохранить</button>
    `;
    const close = openModal(`Лимит трафика #${node.id}`, box);
    const unitSelect = box.querySelector("#trafficUnitSelect");
    const limitInput = box.querySelector("#editNodeLimitGbInput");
    const usedInput = box.querySelector("#editNodeUsedGbInput");
    const limitUnitLbl = box.querySelector("#trafficLimitUnitLbl");
    const usedUnitLbl = box.querySelector("#trafficUsedUnitLbl");
    const thresholdHint = box.querySelector("#trafficThresholdHint");

    const syncUnitHints = () => {
        const curUnit = unitSelect.value === "gb" ? "gb" : "gib";
        const uLabel = curUnit === "gb" ? "ГБ" : "ГиБ";
        const uBytes = curUnit === "gb" ? 1000 ** 3 : 1024 ** 3;
        if (limitUnitLbl) limitUnitLbl.textContent = uLabel;
        if (usedUnitLbl) usedUnitLbl.textContent = uLabel;
        if (usedInput && usedInput.dataset.edited !== "1") {
            usedInput.value = tm.usedBytes > 0 ? _formatTrafficValue(tm.usedBytes, uBytes) : "0";
        }
        const lim = Number(limitInput?.value || 0);
        if (thresholdHint) {
            thresholdHint.textContent = Number.isFinite(lim) && lim > 0
                ? `Предупреждение при 80% (${Math.round(lim * 0.8)} ${uLabel}), отключение при 90% (${Math.round(lim * 0.9)} ${uLabel}).`
                : "Лимит выключен, расход только для статистики.";
        }
    };

    usedInput?.addEventListener("input", () => {
        usedInput.dataset.edited = "1";
    });
    unitSelect?.addEventListener("change", syncUnitHints);
    limitInput?.addEventListener("input", syncUnitHints);
    syncUnitHints();

    box.addEventListener("submit", async (e) => {
        e.preventDefault();
        const fd = new FormData(box);
        const btn = box.querySelector("button[type='submit']");
        await withButtonLoading(btn, "Сохранение...", async () => {
            try {
                const payload = {};
                const nextMode = String(fd.get("hosting_traffic_mode") || "").trim();
                if (nextMode && nextMode !== tm.mode) {
                    payload.hosting_traffic_mode = nextMode;
                }
                const nextUnit = String(fd.get("hosting_traffic_unit") || "").trim();
                if (nextUnit && nextUnit !== tm.unit) {
                    payload.hosting_traffic_unit = nextUnit;
                }

                const rawLimit = String(fd.get("hosting_limit_gb") ?? "").trim();
                const parsedLimit = rawLimit === "" ? 0 : Number(rawLimit);
                if (!Number.isInteger(parsedLimit) || parsedLimit < 0 || parsedLimit > 1000000) {
                    showToast("Лимит трафика должен быть целым числом от 0 до 1000000", "error");
                    return;
                }
                if (parsedLimit !== tm.limitGb) {
                    payload.hosting_limit_gb = parsedLimit;
                }

                const rawReset = String(fd.get("hosting_reset_day") ?? "").trim();
                const parsedReset = Number(rawReset);
                if (!Number.isInteger(parsedReset) || parsedReset < 1 || parsedReset > 31) {
                    showToast("День сброса должен быть от 1 до 31", "error");
                    return;
                }
                if (parsedReset !== tm.resetDay) {
                    payload.hosting_reset_day = parsedReset;
                }

                const rawUsed = String(fd.get("host_used_gb") ?? "").trim().replace(",", ".");
                if (usedInput?.dataset.edited === "1" && rawUsed !== "") {
                    const parsedUsed = Number(rawUsed);
                    if (!Number.isFinite(parsedUsed) || parsedUsed < 0 || parsedUsed > 1000000) {
                        showToast("Расход за период должен быть числом от 0 до 1000000", "error");
                        return;
                    }
                    payload.host_used_gb = parsedUsed;
                }

                if (!Object.keys(payload).length) {
                    close();
                    return;
                }

                await api.patchNode(node.id, payload);
                showToast("Параметры трафика обновлены");
                close();
                await onDone();
            } catch (err) {
                showToast(err.message || "Ошибка обновления", "error");
            }
        });
    });
}

function _openEditModal(node, onDone) {
    const box = document.createElement("form");
    box.className = "field";
    box.style.gap = "12px";
    box.autocomplete = "off";
    box.innerHTML = `
        <div class="field">
            <label for="editNodeNameInput">Название</label>
            <input id="editNodeNameInput" name="name" class="input" required maxlength="255" value="${escapeHtml(node.name)}" autocomplete="off" autofocus>
        </div>
        ${renderCountryFlagField({ value: node.country_flag || "" })}
        <div class="field">
            <label for="editNodeApiUrlInput">URL API ноды</label>
            <input id="editNodeApiUrlInput" name="api_url" class="input" type="url" required maxlength="500" value="${escapeHtml(node.api_url || "")}" autocomplete="off" autocorrect="off" autocapitalize="none" spellcheck="false">
        </div>
        <div class="field">
            <label for="editNodeApiKeyInput">Новый API Токен (оставьте пустым, чтобы не менять)</label>
            <input id="editNodeApiKeyInput" name="api_key" class="input" type="password" maxlength="512" placeholder="••••••••" autocomplete="new-password" autocorrect="off" autocapitalize="none" spellcheck="false">
        </div>
        <div class="meta-text">Лимит и режим учёта трафика настраиваются кнопкой «Лимит трафика» в карточке сервера.</div>
        <button type="submit" class="btn btn-primary">Сохранить</button>
    `;
    const close = openModal(`Редактировать #${node.id}`, box);
    wireCountryFlagFields(box);
    box.addEventListener("submit", async (e) => {
        e.preventDefault();
        const fd = new FormData(box);
        const btn = box.querySelector("button[type='submit']");
        await withButtonLoading(btn, "Сохранение...", async () => {
            try {
                const payload = {
                    name: String(fd.get("name") || "").trim(),
                };
                const newFlag = String(fd.get("country_flag") || "").trim();
                if (newFlag !== (node.country_flag || "")) {
                    payload.country_flag = newFlag;
                }
                const newUrl = String(fd.get("api_url") || "").trim();
                if (newUrl && newUrl !== node.api_url) {
                    payload.api_url = newUrl;
                }
                const newKey = String(fd.get("api_key") || "").trim();
                if (newKey) {
                    payload.api_key = newKey;
                }

                await api.patchNode(node.id, payload);
                showToast("Параметры обновлены");
                close();
                await onDone(
                    payload.api_url || payload.api_key ? { clearCheckNodeId: node.id } : undefined
                );
            } catch (err) {
                showToast(err.message || "Ошибка обновления", "error");
            }
        });
    });
}

const _UTLS_FINGERPRINT_OPTIONS = [
    ["", "По умолчанию (firefox)"],
    ["firefox", "firefox (актуальный Firefox 148+)"],
    ["hellochrome_155", "hellochrome_155 (INCY 4.0+ · для Happ -> firefox)"],
];

function _fpOptionsHtml(currentVal) {
    const norm = String(currentVal || "").trim().toLowerCase();
    return _UTLS_FINGERPRINT_OPTIONS.map(
        ([val, label]) =>
            `<option value="${escapeHtml(val)}" ${norm === val ? "selected" : ""}>${escapeHtml(label)}</option>`
    ).join("");
}

function _renderRuAntiTspuCard(node) {
    if (node.role !== "ru_hub") return "";
    const stdFpLabel = node.std_fp ? escapeHtml(node.std_fp) : "по умолч. (firefox)";
    const fragLabel = node.fragment_enabled
        ? `${escapeHtml(node.fragment_packets || "tlshello")} · len ${escapeHtml(node.fragment_length || "10-30")} · int ${escapeHtml(node.fragment_interval || "5-15")}`
        : "выключена";
    const wiFpLabel = node.wi_fp ? escapeHtml(node.wi_fp) : "по умолч. (firefox)";

    return `
        <section class="card">
            <h2 class="card-title">Клиентские анти-ТСПУ параметры</h2>
            <div class="detail-grid" style="margin-top:8px;">
                <div class="detail-item"><span class="detail-label">Стандарт uTLS (fp)</span><span class="mono">${stdFpLabel}</span></div>
                <div class="detail-item"><span class="detail-label">Фрагментация ClientHello</span><span class="mono">${fragLabel}</span></div>
                <div class="detail-item"><span class="detail-label">БИ uTLS (wi_fp)</span><span class="mono">${wiFpLabel}</span></div>
            </div>
            <div class="actions-row" style="margin-top:10px;">
                <button type="button" id="detailAntiTspuBtn" class="btn btn-sm btn-primary">Настроить анти-ТСПУ</button>
            </div>
        </section>
    `;
}

function _openRuAntiTspuModal(node, onDone) {
    const box = document.createElement("form");
    box.className = "field";
    box.style.gap = "10px";
    box.autocomplete = "off";
    const curFragPkts = String(node.fragment_packets || "tlshello").toLowerCase();
    box.innerHTML = `
        <div class="meta-text" style="font-weight:600;">Стандарт (TCP TLS)</div>
        <div class="field">
            <label for="ruStdFpSelect">uTLS Fingerprint (fp)</label>
            <select id="ruStdFpSelect" name="std_fp" class="input">${_fpOptionsHtml(node.std_fp)}</select>
        </div>
        <label for="ruFragCb" class="checkbox-row">
            <input id="ruFragCb" name="fragment_enabled" type="checkbox" ${node.fragment_enabled ? "checked" : ""}>
            <span>Включить TCP-фрагментацию ClientHello</span>
        </label>
        <div class="grid-3">
            <div class="field">
                <label for="ruFragPackets">packets</label>
                <select id="ruFragPackets" name="fragment_packets" class="input">
                    <option value="tlshello" ${curFragPkts === "tlshello" ? "selected" : ""}>tlshello</option>
                    <option value="1-3" ${curFragPkts === "1-3" ? "selected" : ""}>1-3</option>
                    <option value="1" ${curFragPkts === "1" ? "selected" : ""}>1</option>
                    <option value="all" ${curFragPkts === "all" ? "selected" : ""}>all</option>
                </select>
            </div>
            <div class="field">
                <label for="ruFragLen">length (байт)</label>
                <input id="ruFragLen" name="fragment_length" class="input mono" maxlength="32" value="${escapeHtml(node.fragment_length || "10-30")}" placeholder="10-30" autocomplete="off" autocorrect="off" autocapitalize="none" spellcheck="false">
            </div>
            <div class="field">
                <label for="ruFragInt">interval (мс)</label>
                <input id="ruFragInt" name="fragment_interval" class="input mono" maxlength="32" value="${escapeHtml(node.fragment_interval || "5-15")}" placeholder="5-15" autocomplete="off" autocorrect="off" autocapitalize="none" spellcheck="false">
            </div>
        </div>
        <hr style="border:none; border-top:1px solid var(--border-subtle); margin:2px 0;">
        <div class="meta-text" style="font-weight:600;">БЕЛЫЙ ИНТЕРНЕТ (XHTTP over TLS)</div>
        <div class="field">
            <label for="ruWiFpSelect">БИ uTLS Fingerprint</label>
            <select id="ruWiFpSelect" name="wi_fp" class="input">${_fpOptionsHtml(node.wi_fp)}</select>
        </div>
        <div class="meta-text">Пустое значение сбрасывает отпечаток на значение по умолчанию (firefox).</div>
        <button type="submit" class="btn btn-primary">Сохранить параметры ноды</button>
    `;
    const close = openModal(`Анти-ТСПУ · ${node.name} (#${node.id})`, box);
    box.addEventListener("submit", async (e) => {
        e.preventDefault();
        const fd = new FormData(box);
        const btn = box.querySelector("button[type='submit']");
        await withButtonLoading(btn, "Сохранение...", async () => {
            try {
                const payload = {
                    std_fp: String(fd.get("std_fp") || "").trim(),
                    fragment_enabled: Boolean(box.querySelector("#ruFragCb")?.checked),
                    fragment_packets: String(fd.get("fragment_packets") || "").trim(),
                    fragment_length: String(fd.get("fragment_length") || "").trim(),
                    fragment_interval: String(fd.get("fragment_interval") || "").trim(),
                    wi_fp: String(fd.get("wi_fp") || "").trim(),
                };
                await api.patchNode(node.id, payload);
                showToast("Клиентские анти-ТСПУ параметры сохранены");
                close();
                await onDone();
            } catch (err) {
                showToast(err.message || "Ошибка сохранения параметров", "error");
            }
        });
    });
}

function _toNumIdSet(items) {
    return new Set((items || []).map((x) => Number(x)).filter(Number.isFinite));
}

function _getActiveEuIds(allNodes = []) {
    return new Set(
        (allNodes || [])
            .filter(
                (n) => n && n.role === "eu_hub" && n.is_active && (!n.lifecycle_status || String(n.lifecycle_status).toUpperCase() === "ACTIVE")
            )
            .map((n) => Number(n.id))
            .filter(Number.isFinite)
    );
}

function _isManualMaskInFailSafe(manualIds, activeEuIds) {
    return activeEuIds.size > 0 && [...activeEuIds].every((id) => manualIds.has(id));
}

function _bridgeRouteStatusChip(isManualBlocked, isFailSafe, isBlocked, fails, entry) {
    if (isManualBlocked && isFailSafe) return `<span class="chip chip-warn">Аварийный обход</span>`;
    if (isManualBlocked) return `<span class="chip chip-muted">Отключён вручную</span>`;
    if (isBlocked) return `<span class="chip chip-err">ТСПУ-блокировка</span>`;
    if (fails > 0) return `<span class="chip chip-warn">Сбои (${fails})</span>`;
    if (entry && entry.last_checked_at != null) return `<span class="chip chip-ok">Доступен</span>`;
    return `<span class="chip chip-muted">Нет данных</span>`;
}

function _ruSupportsReverse(ruNode) {
    return Boolean(ruNode && ruNode.supports_reverse);
}

function _renderBridgeRouteRow({
    label,
    ruId,
    euId,
    isManual,
    isFailSafe,
    isBlocked,
    isReverse,
    canReverse,
    fails,
    entry,
    showToggle,
}) {
    const badgeHtml = _bridgeRouteStatusChip(isManual, isFailSafe, isBlocked, fails, entry);
    const dirBadgeHtml = isReverse
        ? `<span class="chip chip-ok" title="Обратный канал: внешний шлюз сам подключается к входному на :443">Обратный ⇐</span>`
        : "";
    const reverseBtnHtml =
        showToggle && (isReverse || canReverse)
            ? `<button type="button" class="btn btn-sm" data-reverse-ru="${ruId}" data-reverse-eu="${euId}" data-reverse-next="${isReverse ? "0" : "1"}" data-reverse-target="${escapeHtml(label)}">${isReverse ? "Прямой →" : "Обратный ⇐"}</button>`
            : "";
    const toggleBtnHtml = showToggle
        ? `<button type="button" class="btn btn-sm ${isManual ? "btn-primary" : ""}" data-manual-ru="${ruId}" data-manual-eu="${euId}" data-manual-enable="${isManual ? "1" : "0"}" data-manual-target="${escapeHtml(label)}">${isManual ? "Включить" : "Отключить"}</button>`
        : "";
    const actionsHtml =
        reverseBtnHtml || toggleBtnHtml
            ? `<div class="row" style="gap:6px; flex-wrap:wrap;">${reverseBtnHtml}${toggleBtnHtml}</div>`
            : "";
    let noteHtml = "";
    if (isManual && isFailSafe) {
        noteHtml = `<div class="meta-text" style="margin-top:2px;">Единственный активный внешний шлюз — ручное отключение временно игнорируется</div>`;
    } else if (!isManual && entry && entry.last_error && (isBlocked || fails > 0)) {
        noteHtml = `<div class="meta-text" style="margin-top:2px;">${escapeHtml(String(entry.last_error).slice(0, 140))}</div>`;
    }
    return `
        <div class="detail-item" style="grid-column: 1 / -1;">
            <div class="row" style="gap:8px; justify-content:space-between; align-items:center; flex-wrap:wrap;">
                <div class="row" style="gap:8px; align-items:center; flex-wrap:wrap;">
                    <span>${escapeHtml(label)}</span>
                    ${badgeHtml}
                    ${dirBadgeHtml}
                </div>
                ${actionsHtml}
            </div>
            ${noteHtml}
        </div>
    `;
}

function _renderBridgeHealthCard(node, allNodes = []) {
    const activeEuIds = _getActiveEuIds(allNodes);

    if (node.role === "ru_hub") {
        const bh = node.bridge_health_state && typeof node.bridge_health_state === "object" ? node.bridge_health_state : {};
        const blockedIds = _toNumIdSet(node.blocked_eu_ids);
        const manualIds = _toNumIdSet(node.manual_blocked_eu_ids);
        const reverseIds = _toNumIdSet(node.reverse_eu_ids);
        const canReverse = _ruSupportsReverse(node);
        const manualFailSafe = _isManualMaskInFailSafe(manualIds, activeEuIds);
        const euMap = new Map();
        (allNodes || []).forEach((n) => {
            if (n && n.role === "eu_hub") euMap.set(Number(n.id), n);
        });
        const allIds = new Set([...euMap.keys(), ...blockedIds, ...manualIds, ...reverseIds]);
        Object.keys(bh).forEach((k) => {
            const n = Number(k);
            if (Number.isFinite(n)) allIds.add(n);
        });
        if (!allIds.size) return "";

        const rowsHtml = [...allIds]
            .sort((a, b) => a - b)
            .map((eid) => {
                const entry = bh[String(eid)] && typeof bh[String(eid)] === "object" ? bh[String(eid)] : null;
                const euNode = euMap.get(eid);
                const isManual = manualIds.has(eid);
                return _renderBridgeRouteRow({
                    label: euNode ? `${euNode.name} (#${eid})` : `Внешний шлюз #${eid}`,
                    ruId: Number(node.id),
                    euId: eid,
                    isManual,
                    isFailSafe: isManual && manualFailSafe,
                    isBlocked: blockedIds.has(eid) || Boolean(entry && entry.blocked),
                    isReverse: reverseIds.has(eid),
                    canReverse,
                    fails: Number(entry?.fails ?? entry?.consecutive_fails ?? 0),
                    entry,
                    showToggle: Boolean(euNode),
                });
            })
            .join("");

        return `
            <section class="card">
                <h2 class="card-title">Маршруты к внешним шлюзам</h2>
                <div class="detail-grid">
                    ${rowsHtml}
                </div>
            </section>
        `;
    }

    if (node.role === "eu_hub") {
        const ruNodes = (allNodes || [])
            .filter((n) => n && n.role === "ru_hub")
            .sort((a, b) => Number(a.id) - Number(b.id));
        if (!ruNodes.length) return "";
        const euId = Number(node.id);
        const rowsHtml = ruNodes
            .map((ru) => {
                const bh = ru.bridge_health_state && typeof ru.bridge_health_state === "object" ? ru.bridge_health_state : {};
                const entry = bh[String(euId)] && typeof bh[String(euId)] === "object" ? bh[String(euId)] : null;
                const ruManualIds = _toNumIdSet(ru.manual_blocked_eu_ids);
                const ruReverseIds = _toNumIdSet(ru.reverse_eu_ids);
                const isManual = ruManualIds.has(euId);
                return _renderBridgeRouteRow({
                    label: `${ru.name} (#${ru.id})`,
                    ruId: Number(ru.id),
                    euId,
                    isManual,
                    isFailSafe: isManual && _isManualMaskInFailSafe(ruManualIds, activeEuIds),
                    isBlocked: _toNumIdSet(ru.blocked_eu_ids).has(euId) || Boolean(entry && entry.blocked),
                    isReverse: ruReverseIds.has(euId),
                    canReverse: _ruSupportsReverse(ru),
                    fails: Number(entry?.fails ?? entry?.consecutive_fails ?? 0),
                    entry,
                    showToggle: true,
                });
            })
            .join("");

        return `
            <section class="card">
                <h2 class="card-title">Маршруты от входных шлюзов</h2>
                <div class="detail-grid">
                    ${rowsHtml}
                </div>
            </section>
        `;
    }

    return "";
}

function _renderExitSubscriptionCard(node) {
    if (node.role !== "exit_node") return "";
    const baseName = String(node.vless_name || node.name || "").trim();
    const flagHtml = renderFlagHtml(node.country_flag || node.location_code || "", 15);
    const stdLine = node.in_standard !== false
        ? `<div class="detail-sub-line"><b>Стандарт:</b> ${flagHtml} <span>${escapeHtml(baseName)}${node.server_description ? ` (${escapeHtml(node.server_description)})` : ""}</span></div>`
        : "";
    let wiLines = "";
    if (node.in_white_internet) {
        const yanName = String(node.wi_yandex_name || "").trim() || (baseName ? `${baseName} Yandex` : "Yandex");
        const yanBadge = String(node.wi_yandex_badge || "").trim();
        const tfName = String(node.wi_turboflare_name || "").trim() || (baseName ? `${baseName} Turboflare` : "Turboflare");
        const tfBadge = String(node.wi_turboflare_badge || "").trim();
        wiLines = `
            <div class="detail-sub-line"><b>БИ Yandex:</b> ${flagHtml} <span>${escapeHtml(yanName)}${yanBadge ? ` (${escapeHtml(yanBadge)})` : ""}</span></div>
            <div class="detail-sub-line"><b>БИ Turboflare:</b> ${flagHtml} <span>${escapeHtml(tfName)}${tfBadge ? ` (${escapeHtml(tfBadge)})` : ""}</span></div>
        `;
    }
    const summaryHtml = stdLine || wiLines
        ? `${stdLine}${wiLines}`
        : `<div class="muted">Локация скрыта из клиентских подписок.</div>`;

    return `
        <section class="card">
            <h2 class="card-title">Витрина в подписке</h2>
            <div class="detail-sub-summary">
                ${!node.is_active ? `<div style="color:var(--accent-amber); font-weight:600;">Нода отключена, клиентам сейчас не выдаётся</div>` : ""}
                ${summaryHtml}
            </div>
            <div class="meta-text">Флаг, названия, тарифы и порядок выдачи настраиваются в разделе «Подписка».</div>
            <button type="button" id="detailJumpSubBtn" class="btn btn-sm btn-primary">Открыть в «Подписке» →</button>
        </section>
    `;
}

function _renderManualCheckNotice(node, lastCheck) {
    if (!lastCheck || typeof lastCheck !== "object") {
        if (node.is_active) return "";
        return `
            <div class="notice-box notice-info" style="flex-direction:column; align-items:flex-start; gap:4px; margin-top:10px;">
                <span class="meta-text">Нода отключена — в фоне не опрашивается. Нажмите «Проверить», чтобы убедиться в готовности агента и ядра.</span>
            </div>
        `;
    }
    const rel = formatRelativeTime(lastCheck.checked_at);
    const msText = Number.isFinite(Number(lastCheck.latency_ms)) && Number(lastCheck.latency_ms) > 0
        ? ` · ${Math.round(Number(lastCheck.latency_ms))} мс`
        : "";
    if (lastCheck.ok) {
        const subNote = !node.is_active
            ? `<span class="meta-text">Нода остаётся отключённой, трафик клиентов не идёт. Сквозной мост проверяется только после включения.</span>`
            : "";
        return `
            <div class="notice-box notice-info" style="flex-direction:column; align-items:flex-start; gap:4px; margin-top:10px;">
                <span style="color:var(--accent-emerald); font-weight:600;">Проверка связи (${escapeHtml(rel)}${escapeHtml(msText)}): агент отвечает, ядро и gRPC работают</span>
                ${subNote}
            </div>
        `;
    }
    const errText = lastCheck.error || (lastCheck.http_status ? `HTTP ${lastCheck.http_status}` : "Нода недоступна");
    const hasFlags = typeof lastCheck.core_running === "boolean" || typeof lastCheck.grpc_ok === "boolean";
    const flagsText = hasFlags
        ? `<span class="meta-text mono">Ядро: ${lastCheck.core_running === null || lastCheck.core_running === undefined ? "—" : (lastCheck.core_running ? "ok" : "error")} · gRPC: ${lastCheck.grpc_ok === null || lastCheck.grpc_ok === undefined ? "—" : (lastCheck.grpc_ok ? "ok" : "error")}</span>`
        : "";
    const subNote = !node.is_active
        ? `<span class="meta-text">Нода остаётся отключённой, статус и маршруты не менялись.</span>`
        : "";
    return `
        <div class="notice-box notice-warn" style="flex-direction:column; align-items:flex-start; gap:4px; margin-top:10px;">
            <span style="font-weight:600;">Ошибка проверки (${escapeHtml(rel)}${escapeHtml(msText)}): ${escapeHtml(errText)}</span>
            ${flagsText}
            ${subNote}
        </div>
    `;
}

export function renderNodeDetailView(root, node, onBack, onReload, allNodes = [], onOpenSubscription = null, lastCheck = null, onNodeChecked = null, checkEpoch = 0) {
    const health = healthChipInfo(node);
    const isDecommissioning = String(node.lifecycle_status || "").toUpperCase() === "DECOMMISSIONING";

    root.innerHTML = `
        <div class="detail-header-nav">
            <button id="detailBackBtn" type="button" class="btn btn-sm btn-ghost" style="white-space:nowrap; flex-shrink:0;">← Все серверы</button>
            <span class="detail-sticky-meta">${escapeHtml(node.name)}</span>
        </div>

        <section class="card">
            <div class="row">
                <div style="display:flex; align-items:center; gap:12px;">
                    ${renderFlagHtml(node.country_flag || node.location_code || "", 26)}
                    <div>
                        <h1 class="detail-hero-title">${escapeHtml(node.name)}</h1>
                        <div class="muted">Сервер #${node.id}</div>
                    </div>
                </div>
                <div class="row" style="gap:8px; flex-wrap:wrap; justify-content:flex-end;">
                    <span class="chip chip-muted">${escapeHtml(roleLabel(node.role))}</span>
                    <span class="chip ${health.cls}">${escapeHtml(health.text)}</span>
                </div>
            </div>

            <div class="actions-row" style="margin-top:8px; flex-wrap:wrap;">
                <button type="button" id="detailToggleBtn" class="btn btn-sm ${node.is_active ? "" : "btn-primary"}">
                    ${node.is_active ? "Выключить" : "Включить"}
                </button>
                <button type="button" id="detailCheckBtn" class="btn btn-sm">Проверить</button>
                <button type="button" id="detailTrafficBtn" class="btn btn-sm">Лимит трафика</button>
                ${node.role === "ru_hub" ? `<button type="button" id="detailLifecycleBtn" class="btn btn-sm" title="${isDecommissioning ? "Вернуть ноду в активное обслуживание" : "Перевести ноду в режим вывода из эксплуатации"}">
                    ${isDecommissioning ? "Вернуть в работу" : "Вывести из работы"}
                </button>` : ""}
            </div>
            ${_renderManualCheckNotice(node, lastCheck)}
        </section>

        ${_renderExitSubscriptionCard(node)}

        ${_renderModuleErrors(node)}

        ${_renderTelemetryCard(node)}

        ${_renderBridgeHealthCard(node, allNodes)}

        ${_renderRuAntiTspuCard(node)}

        <section class="card">
            <h2 class="card-title">Сетевые параметры</h2>
            <div class="detail-grid">
                <div class="detail-item">
                    <span class="detail-label">API URL</span>
                    <button type="button" class="mono-copy" data-copy="${escapeHtml(node.api_url)}">${escapeHtml(node.api_url)}</button>
                </div>
                ${node.domain ? `
                <div class="detail-item">
                    <span class="detail-label">Домен</span>
                    <button type="button" class="mono-copy" data-copy="${escapeHtml(node.domain)}">${escapeHtml(node.domain)}</button>
                </div>` : ""}
                <div class="detail-item">
                    <span class="detail-label">Роль</span>
                    <span>${escapeHtml(roleLabel(node.role))}</span>
                </div>
                ${node.cdn_domain ? `
                <div class="detail-item">
                    <span class="detail-label">CDN Домен</span>
                    <button type="button" class="mono-copy" data-copy="${escapeHtml(node.cdn_domain)}">${escapeHtml(node.cdn_domain)}</button>
                </div>` : ""}
                ${node.bridge_uuid ? `
                <div class="detail-item">
                    <span class="detail-label">Bridge UUID</span>
                    <button type="button" class="mono-copy" data-copy="${escapeHtml(node.bridge_uuid)}">${escapeHtml(node.bridge_uuid)}</button>
                </div>` : ""}
                ${node.role === "eu_hub" ? `
                <div class="detail-item">
                    <span class="detail-label">Порт моста</span>
                    <span class="mono">${escapeHtml(String(node.relay_port || 443))}</span>
                </div>
                <div class="detail-item">
                    <span class="detail-label">Транспорт моста</span>
                    <span class="mono">${node.bridge_transport === "xhttp" ? "XHTTP (stream-one)" : "Vision (TCP)"}</span>
                </div>
                <div class="detail-item">
                    <span class="detail-label">uTLS моста</span>
                    <span class="mono">${escapeHtml(node.bridge_fp || "hellochrome_155")}</span>
                </div>` : ""}
                ${node.role === "exit_node" ? `
                <div class="detail-item">
                    <span class="detail-label">Код локации</span>
                    <span class="mono">${escapeHtml(node.location_code || "—")}</span>
                </div>` : ""}
            </div>
        </section>

        ${_renderTopologyCard(node)}

        <section class="card">
            <h2 class="card-title">Модули</h2>
            <div class="filter-pills" style="margin-bottom:8px;">${_renderModules(node)}</div>
            ${node.inbounds && node.inbounds.length ? `
                <div class="detail-item" style="margin-top:8px;">
                    <span class="detail-label" title="Inbounds">Входящие (Inbounds)</span>
                    <span class="mono">${node.inbounds.map((ib) => escapeHtml(ib)).join(", ")}</span>
                </div>
            ` : ""}
        </section>

        <section class="card">
            <h2 class="card-title">Настройки</h2>
            <div class="actions-row">
                <button type="button" id="detailEditBtn" class="btn btn-sm">Изменить</button>
            </div>
        </section>

        <section class="danger-card">
            <h2 class="danger-card-title">Опасная зона</h2>
            <div class="meta-text">Удаление сервера уберёт его из базы и запустит пересчёт топологии.</div>
            <div class="actions-row">
                <button type="button" id="detailDeleteBtn" class="btn btn-sm btn-danger">Удалить сервер</button>
            </div>
        </section>
    `;

    root.querySelector("#detailBackBtn").addEventListener("click", onBack);

    root.querySelectorAll("[data-copy]").forEach((el) => {
        el.addEventListener("click", () => {
            copyText(el.dataset.copy);
        });
    });

    const copyDiagBtn = root.querySelector("#copyDiagBtn");
    if (copyDiagBtn) {
        copyDiagBtn.addEventListener("click", () => {
            copyText(_buildDiagnosticsText(node, lastCheck), "Диагностика скопирована");
        });
    }

    const checkBtn = root.querySelector("#detailCheckBtn");
    if (checkBtn) {
        checkBtn.addEventListener("click", async () => {
            await withButtonLoading(checkBtn, "Проверка...", async () => {
                const startedEpoch = checkEpoch;
                try {
                    const res = await api.checkNode(node.id);
                    const checkResult = res && res.check && typeof res.check === "object" ? res.check : null;
                    if (checkBtn.isConnected) {
                        if (checkResult && checkResult.ok) {
                            const rawMs = Number(checkResult.latency_ms);
                            const ms = Number.isFinite(rawMs) && rawMs > 0 ? Math.round(rawMs) : 0;
                            showToast(`Нода #${node.id}: связь есть${ms > 0 ? ` (${ms} мс)` : ""}`);
                        } else {
                            showToast((checkResult && checkResult.error) || "Проверка не пройдена", "warn");
                        }
                    }
                    if (typeof onNodeChecked === "function") {
                        onNodeChecked(res && res.node ? res.node : null, checkResult, startedEpoch);
                    }
                } catch (err) {
                    if (err && err.code === "init_data_expired") return;
                    if (err && err.status === 409) {
                        if (checkBtn.isConnected) {
                            showToast(err.message || "Проверка уже выполняется", "warn");
                        }
                        return;
                    }
                    const failCheck = {
                        ok: false,
                        http_status: (err && err.status) || 0,
                        core_running: null,
                        grpc_ok: null,
                        error: (err && err.message) || "Ошибка запроса проверки",
                        latency_ms: 0,
                        checked_at: new Date().toISOString(),
                        source: "none",
                    };
                    if (checkBtn.isConnected) {
                        showToast(failCheck.error, "error");
                    }
                    if (typeof onNodeChecked === "function") {
                        onNodeChecked(null, failCheck, startedEpoch);
                    }
                }
            });
        });
    }

    root.querySelector("#detailTrafficBtn")?.addEventListener("click", () => _openTrafficLimitModal(node, onReload));

    root.querySelector("#detailToggleBtn").addEventListener("click", (e) => {
        const b = e.currentTarget;
        const willDisable = Boolean(node.is_active);
        showConfirmModal({
            title: willDisable ? `Выключить сервер #${node.id}?` : `Включить сервер #${node.id}?`,
            message: willDisable
                ? `Сервер «${node.name}» перестанет принимать новых клиентов и выдаваться в подписках.`
                : `Сервер «${node.name}» будет включён и начнёт обслуживать трафик.`,
            confirmText: willDisable ? "Выключить" : "Включить",
            cancelText: "Отмена",
            isDestructive: willDisable,
            onConfirm: async () => {
                await withButtonLoading(b, "Применение...", async () => {
                    await api.toggleNode(node.id, !willDisable);
                    showToast(`Статус ноды #${node.id} изменён`);
                    await onReload();
                });
            },
        });
    });

    const lifecycleBtn = root.querySelector("#detailLifecycleBtn");
    if (lifecycleBtn) {
        lifecycleBtn.addEventListener("click", (e) => {
            const b = e.currentTarget;
            const targetStatus = isDecommissioning ? "active" : "decommissioning";
            showConfirmModal({
                title: isDecommissioning ? `Вернуть ноду #${node.id} в работу?` : `Вывести ноду #${node.id} из работы?`,
                message: isDecommissioning
                    ? `Нода «${node.name}» снова начнёт принимать новых клиентов и трафик.`
                    : `Нода «${node.name}» перейдёт в режим вывода из эксплуатации и перестанет выдаваться новым клиентам.`,
                confirmText: isDecommissioning ? "Вернуть в работу" : "Вывести из работы",
                cancelText: "Отмена",
                isDestructive: !isDecommissioning,
                onConfirm: async () => {
                    await withButtonLoading(b, "Применение...", async () => {
                        await api.setNodeLifecycle(node.id, targetStatus);
                        showToast(
                            isDecommissioning
                                ? `Нода #${node.id} возвращена в работу`
                                : `Нода #${node.id} переведена в режим вывода из работы`
                        );
                        await onReload();
                    });
                },
            });
        });
    }

    const jumpSubBtn = root.querySelector("#detailJumpSubBtn");
    if (jumpSubBtn && typeof onOpenSubscription === "function") {
        jumpSubBtn.addEventListener("click", () => {
            onOpenSubscription(node.id);
        });
    }

    const antiTspuBtn = root.querySelector("#detailAntiTspuBtn");
    if (antiTspuBtn) {
        antiTspuBtn.addEventListener("click", () => {
            _openRuAntiTspuModal(node, onReload);
        });
    }

    root.querySelector("#detailEditBtn").addEventListener("click", () => {
        _openEditModal(node, onReload);
    });

    root.querySelectorAll("[data-reverse-ru][data-reverse-eu]").forEach((btn) => {
        btn.addEventListener("click", () => {
            const ruId = Number(btn.dataset.reverseRu);
            const euId = Number(btn.dataset.reverseEu);
            const enableReverse = btn.dataset.reverseNext === "1";
            const ruNode = Number(node.id) === ruId ? node : (allNodes || []).find((n) => Number(n.id) === ruId);
            if (!ruNode) return;
            const euNode = Number(node.id) === euId ? node : (allNodes || []).find((n) => Number(n.id) === euId);
            const ruLabel = `${ruNode.name} (#${ruId})`;
            const euLabel = euNode ? `${euNode.name} (#${euId})` : `внешний шлюз #${euId}`;
            const nextSet = _toNumIdSet(ruNode.reverse_eu_ids);
            if (enableReverse) {
                nextSet.add(euId);
            } else {
                nextSet.delete(euId);
            }
            const nextList = [...nextSet].sort((a, b) => a - b);
            showConfirmModal({
                title: enableReverse ? `Включить обратный канал?` : `Вернуть прямой канал?`,
                message: enableReverse
                    ? `Внешний шлюз «${euLabel}» сам установит соединение к «${ruLabel}» на :443. Старая авто-блокировка маршрута будет сброшена.`
                    : `Входной шлюз «${ruLabel}» вернётся к обычному прямому подключению к «${euLabel}».`,
                confirmText: enableReverse ? "Включить обратный" : "Вернуть прямой",
                cancelText: "Отмена",
                onConfirm: async () => {
                    await withButtonLoading(btn, "Применение...", async () => {
                        try {
                            await api.patchNode(ruId, { reverse_eu_ids: nextList });
                            showToast(enableReverse ? "Включён обратный канал" : "Включён прямой канал");
                            await onReload();
                        } catch (err) {
                            showToast(err.message || "Не удалось изменить направление маршрута", "error");
                        }
                    });
                },
            });
        });
    });

    root.querySelectorAll("[data-manual-ru][data-manual-eu]").forEach((btn) => {
        btn.addEventListener("click", () => {
            const ruId = Number(btn.dataset.manualRu);
            const euId = Number(btn.dataset.manualEu);
            const willEnable = btn.dataset.manualEnable === "1";
            const targetLabel = btn.dataset.manualTarget || `#${euId}`;
            const ruNode = Number(node.id) === ruId ? node : (allNodes || []).find((n) => Number(n.id) === ruId);
            if (!ruNode) return;
            const nextSet = _toNumIdSet(ruNode.manual_blocked_eu_ids);
            if (willEnable) {
                nextSet.delete(euId);
            } else {
                nextSet.add(euId);
            }
            const nextList = [...nextSet].sort((a, b) => a - b);
            showConfirmModal({
                title: willEnable ? `Включить маршрут?` : `Отключить маршрут вручную?`,
                message: willEnable
                    ? `Разрешить маршрут ${ruNode.name} (#${ruId}) → ${targetLabel} и сразу пересчитать топологию.`
                    : `Узел ${ruNode.name} (#${ruId}) перестанет использовать «${targetLabel}» для трафика и проверок до ручного включения.`,
                confirmText: willEnable ? "Включить" : "Отключить",
                cancelText: "Отмена",
                isDestructive: !willEnable,
                onConfirm: async () => {
                    await withButtonLoading(btn, "Применение...", async () => {
                        try {
                            await api.patchNode(ruId, { manual_blocked_eu_ids: nextList });
                            showToast(willEnable ? "Маршрут включён" : "Маршрут отключён вручную");
                            await onReload();
                        } catch (err) {
                            showToast(err.message || "Не удалось обновить маршрут", "error");
                        }
                    });
                },
            });
        });
    });

    root.querySelector("#detailDeleteBtn").addEventListener("click", () => {
        showConfirmModal({
            title: `Удалить сервер #${node.id}?`,
            message: `Сервер «${node.name}» будет удалён из базы.`,
            confirmText: "Удалить",
            cancelText: "Отмена",
            isDestructive: true,
            onConfirm: async () => {
                try {
                    await api.deleteNode(node.id);
                    showToast(`Сервер #${node.id} удалён`);
                    const ok = await onReload({ skipRender: true, removeNodeId: node.id });
                    if (ok !== false) onBack();
                } catch (err) {
                    if (err && err.status === 409) {
                        showConfirmModal({
                            title: "Принудительное удаление",
                            message: `${err.message}\n\nВсё равно принудительно удалить сервер?`,
                            confirmText: "Удалить принудительно",
                            cancelText: "Отмена",
                            isDestructive: true,
                            restoreFocusSelector: "#detailDeleteBtn",
                            onConfirm: async () => {
                                await api.deleteNode(node.id, true);
                                showToast(`Сервер #${node.id} принудительно удалён`);
                                const ok = await onReload({ skipRender: true, removeNodeId: node.id });
                                if (ok !== false) onBack();
                            },
                        });
                        return;
                    }
                    throw err;
                }
            },
        });
    });
}
