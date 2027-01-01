import { api } from "../api.js?v=2.8.0";
import {
    copyText,
    escapeHtml,
    formatBytesGb,
    formatGenitiveMonthYear,
    formatRelativeTime,
    formatTrafficGb,
    isPermanentIso,
    openExternalLink,
    openModal,
    remountAppRoot,
    renderDeviceTrafficHtml,
    safeFormatDate,
    setCabinetNavVisible,
    setPageBackButton,
    showConfirmModal,
    showToast,
} from "../ui.js?v=2.8.0";
import {
    calcStdPrice as _calcStdPrice,
    openSlotReplaceModal as _openSlotReplaceModal,
    openStandardDevicesModal as _openStandardDevicesModal,
    openStandardPlanModal as _openStandardPlanModal,
    openTopupModal as _openTopupModal,
    openWiManageModal as _openWiManageModal,
    openWiPurchaseModal as _openWiPurchaseModal,
    resumePendingPaymentOrder as _resumePendingPaymentOrder,
    syncPendingOrderUserId as _syncPendingOrderUserId,
} from "./user_cabinet_modals.js?v=2.8.0";
import {
    bindNyEventBanner,
    openNyEventModal,
    renderNyEventBannerHtml,
    syncWinterTheme,
} from "../ny_event.js?v=2.8.0";
import { getPlatformApps, loadGuidesData, renderUserGuidesView } from "./user_guides.js?v=2.8.0";

function _consumeInitialTopupParam() {
    try {
        const params = new URLSearchParams(window.location.search || "");
        const raw = params.get("topup");
        if (!raw) return null;
        const parsed = Number.parseInt(raw, 10);
        params.delete("topup");
        const nextSearch = params.toString();
        const nextUrl = `${window.location.pathname}${nextSearch ? `?${nextSearch}` : ""}${window.location.hash || ""}`;
        window.history.replaceState(null, "", nextUrl);
        if (!Number.isFinite(parsed) || parsed <= 0 || parsed > 50000) return null;
        return parsed;
    } catch {
        return null;
    }
}

const _state = {
    tab: null,
    platform: _detectPlatform(),
    data: null,
    serverClockOffsetMs: 0,
    avatarFailed: false,
    guidesReturnTab: "connect",
    guidesReturnScrollY: 0,
    profileReturnScrollY: 0,
    historyFilter: "all",
    guideTab: null,
    guideIosMethod: "region",
    guideAndroidMethod: "play",
    guideDesktopMethod: null,
    pendingTopupAmount: _consumeInitialTopupParam(),
};

let _dashReqId = 0;

function _syncServerClock(d) {
    const serverMs = d && d.server_now ? Date.parse(d.server_now) : NaN;
    _state.serverClockOffsetMs = Number.isFinite(serverMs) ? (serverMs - Date.now()) : 0;
}

function _serverNowMs() {
    return Date.now() + (_state.serverClockOffsetMs || 0);
}

function _getStdGraceInfo(d, std) {
    const stdExpMs = std && std.expires_at ? new Date(std.expires_at).getTime() : 0;
    const nowMs = _serverNowMs();
    const rawGrace = d && (d.grace_hours ?? (d.pricing && d.pricing.grace_hours));
    const graceHours = Number.isFinite(Number(rawGrace)) && Number(rawGrace) > 0 ? Number(rawGrace) : 4;
    const isStdGrace = Boolean(std && std.active && Number.isFinite(stdExpMs) && stdExpMs > 0 && stdExpMs < nowMs);
    const graceEndMs = stdExpMs + (graceHours * 3600 * 1000);
    const graceHoursLeft = Math.max(1, Math.ceil((graceEndMs - nowMs) / (3600 * 1000)));
    return { stdExpMs, isStdGrace, graceHoursLeft };
}

function _pauseAllVideos(container) {
    if (!container) return;
    container.querySelectorAll("video").forEach((v) => {
        try {
            if (!v.paused) v.pause();
        } catch {
            // Non-critical
        }
    });
}

function _captureDetailStates(container) {
    const states = new Map();
    if (!container) return states;
    container.querySelectorAll("details").forEach((det) => {
        const key = det.id
            ? `id:${det.id}`
            : `sum:${(det.querySelector("summary")?.textContent || "").trim()}`;
        if (key !== "sum:") states.set(key, Boolean(det.open));
    });
    return states;
}

function _restoreDetailStates(container, states) {
    if (!container || !states || !states.size) return;
    container.querySelectorAll("details").forEach((det) => {
        const key = det.id
            ? `id:${det.id}`
            : `sum:${(det.querySelector("summary")?.textContent || "").trim()}`;
        if (states.has(key)) det.open = states.get(key);
    });
}

function _getWiTrafficMetrics(wi) {
    const limitBytes = Math.max(0, Number((wi && wi.traffic_limit_bytes) || 0));
    const usedBytes = Math.max(0, Number((wi && wi.traffic_used_bytes) || 0));
    const remainingBytes = (wi && wi.available_traffic_bytes != null)
        ? Math.max(0, Number(wi.available_traffic_bytes))
        : Math.max(0, limitBytes - usedBytes);
    const effUsedBytes = Math.max(0, limitBytes - remainingBytes);
    const usedPct = limitBytes > 0
        ? Math.min(100, Math.max(0, Math.round((effUsedBytes / limitBytes) * 100)))
        : 0;
    const remainingPct = limitBytes > 0
        ? Math.min(100, Math.max(0, Math.round((remainingBytes / limitBytes) * 100)))
        : 0;
    const wiStatus = String((wi && wi.status) || "").toUpperCase();
    const exhausted = Boolean(wiStatus === "EXHAUSTED" || (limitBytes > 0 && remainingBytes <= 0));
    return {
        limitBytes,
        usedBytes,
        remainingBytes,
        effUsedBytes,
        usedPct,
        remainingPct,
        exhausted,
    };
}

const _ICONS = {
    copy: `<svg class="icon-svg" aria-hidden="true" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.5" stroke-linecap="round" stroke-linejoin="round"><rect x="9" y="9" width="13" height="13" rx="2"/><path d="M5 15H4a2 2 0 0 1-2-2V4a2 2 0 0 1 2-2h9a2 2 0 0 1 2 2v1"/></svg>`,
    bolt: `<svg class="icon-svg" aria-hidden="true" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.5" stroke-linecap="round" stroke-linejoin="round"><polygon points="13 2 3 14 12 14 11 22 21 10 12 10 13 2"/></svg>`,
    share: `<svg class="icon-svg" aria-hidden="true" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.5" stroke-linecap="round" stroke-linejoin="round"><circle cx="18" cy="5" r="3"/><circle cx="6" cy="12" r="3"/><circle cx="18" cy="19" r="3"/><line x1="8.59" y1="13.51" x2="15.42" y2="17.49"/><line x1="15.41" y1="6.51" x2="8.59" y2="10.49"/></svg>`,
    plus: `<svg class="icon-svg" aria-hidden="true" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.5" stroke-linecap="round" stroke-linejoin="round"><line x1="12" y1="5" x2="12" y2="19"/><line x1="5" y1="12" x2="19" y2="12"/></svg>`,
    phone: `<svg class="icon-svg" aria-hidden="true" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.5" stroke-linecap="round" stroke-linejoin="round"><rect x="5" y="2" width="14" height="20" rx="2"/><line x1="12" y1="18" x2="12.01" y2="18"/></svg>`,
    desktop: `<svg class="icon-svg" aria-hidden="true" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.5" stroke-linecap="round" stroke-linejoin="round"><rect x="2" y="3" width="20" height="14" rx="2"/><line x1="8" y1="21" x2="16" y2="21"/><line x1="12" y1="17" x2="12" y2="21"/></svg>`,
    refresh: `<svg class="icon-svg" aria-hidden="true" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.5" stroke-linecap="round" stroke-linejoin="round"><polyline points="23 4 23 10 17 10"/><path d="M20.49 15a9 9 0 1 1-2.12-9.36L23 10"/></svg>`,
    trash: `<svg class="icon-svg" aria-hidden="true" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.5" stroke-linecap="round" stroke-linejoin="round"><polyline points="3 6 5 6 21 6"/><path d="M19 6l-1 14a2 2 0 0 1-2 2H8a2 2 0 0 1-2-2L5 6"/><path d="M10 11v6"/><path d="M14 11v6"/></svg>`,
    alert: `<svg class="icon-svg" aria-hidden="true" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.5" stroke-linecap="round" stroke-linejoin="round"><path d="M10.29 3.86L1.82 18a2 2 0 0 0 1.71 3h16.94a2 2 0 0 0 1.71-3L13.71 3.86a2 2 0 0 0-3.42 0z"/><line x1="12" y1="9" x2="12" y2="13"/><line x1="12" y1="17" x2="12.01" y2="17"/></svg>`,
    wrench: `<svg class="icon-svg" aria-hidden="true" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.5" stroke-linecap="round" stroke-linejoin="round"><path d="M14.7 6.3a1 1 0 0 0 0 1.4l1.6 1.6a1 1 0 0 0 1.4 0l3.77-3.77a6 6 0 0 1-7.94 7.94l-6.91 6.91a2.12 2.12 0 0 1-3-3l6.91-6.91a6 6 0 0 1 7.94-7.94l-3.76 3.76z"/></svg>`,
    send: `<svg class="icon-svg" aria-hidden="true" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.5" stroke-linecap="round" stroke-linejoin="round"><line x1="22" y1="2" x2="11" y2="13"/><polygon points="22 2 15 22 11 13 2 9 22 2"/></svg>`,
    message: `<svg class="icon-svg" aria-hidden="true" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.5" stroke-linecap="round" stroke-linejoin="round"><path d="M21 15a2 2 0 0 1-2 2H7l-4 4V5a2 2 0 0 1 2-2h14a2 2 0 0 1 2 2z"/></svg>`,
    card: `<svg class="icon-svg" aria-hidden="true" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.5" stroke-linecap="round" stroke-linejoin="round"><rect x="2" y="5" width="20" height="14" rx="2"/><line x1="2" y1="10" x2="22" y2="10"/></svg>`,
    more: `<svg class="icon-svg" aria-hidden="true" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.5" stroke-linecap="round" stroke-linejoin="round"><circle cx="12" cy="12" r="1"/><circle cx="19" cy="12" r="1"/><circle cx="5" cy="12" r="1"/></svg>`,
    file: `<svg class="icon-svg" aria-hidden="true" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.5" stroke-linecap="round" stroke-linejoin="round"><path d="M14 2H6a2 2 0 0 0-2 2v16a2 2 0 0 0 2 2h12a2 2 0 0 0 2-2V8z"/><polyline points="14 2 14 8 20 8"/></svg>`,
    book: `<svg class="icon-svg" aria-hidden="true" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.5" stroke-linecap="round" stroke-linejoin="round"><path d="M4 19.5A2.5 2.5 0 0 1 6.5 17H20"/><path d="M6.5 2H20v20H6.5A2.5 2.5 0 0 1 4 19.5v-15A2.5 2.5 0 0 1 6.5 2z"/></svg>`,
    shield: `<svg class="icon-svg" aria-hidden="true" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.5" stroke-linecap="round" stroke-linejoin="round"><path d="M12 22s8-4 8-10V5l-8-3-8 3v7c0 6 8 10 8 10z"/></svg>`,
    globe: `<svg class="icon-svg" aria-hidden="true" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.5" stroke-linecap="round" stroke-linejoin="round"><circle cx="12" cy="12" r="9"/><path d="M3.6 9h16.8M3.6 15h16.8"/><path d="M11.5 3a15 15 0 0 0 0 18M12.5 3a15 15 0 0 1 0 18"/></svg>`,
    chevronRight: `<svg class="icon-svg" aria-hidden="true" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.5" stroke-linecap="round" stroke-linejoin="round"><polyline points="9 18 15 12 9 6"/></svg>`,
    chevronDown: `<svg class="icon-svg" aria-hidden="true" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.5" stroke-linecap="round" stroke-linejoin="round"><polyline points="6 9 12 15 18 9"/></svg>`,
};

function _detectPlatform() {
    const ua = navigator.userAgent || "";
    const isMac = /(Macintosh)|(MacIntel)/i.test(ua);
    const isTouch = ("ontouchend" in document) || (navigator.maxTouchPoints > 0);
    if (/(iPad|iPhone|iPod)/i.test(ua) || (isMac && isTouch)) return "ios";
    if (/Android/i.test(ua)) return "android";
    if (/Windows/i.test(ua)) return "windows";
    if (isMac) return "macos";
    if (/Linux/i.test(ua)) return "linux";
    return "ios";
}

function _wiHasActivePeriod(wi) {
    if (!wi) return false;
    if (wi.has_period || wi.active) return true;
    const status = String(wi.status || "").toUpperCase();
    return Boolean(
        ["ACTIVE", "EXHAUSTED"].includes(status)
        && wi.expires_at
        && new Date(wi.expires_at).getTime() > _serverNowMs()
    );
}

export function getCabinetTab() {
    return _state.tab;
}

export function syncTopbarProfilePreview(d = _state.data) {
    const pill = document.getElementById("profilePillBtn");
    const avatarEl = document.getElementById("profileAvatar");
    const balEl = document.getElementById("profileBalanceText");
    if (!pill) return;

    const meta = _getProfileMeta();
    const avatarKey = meta.photoUrl && !_state.avatarFailed ? meta.photoUrl : meta.initial;
    if (avatarEl && avatarEl.dataset.renderedKey !== avatarKey) {
        avatarEl.dataset.renderedKey = avatarKey;
        avatarEl.innerHTML = _renderAvatarInner(meta);
        _bindAvatarImg(avatarEl, meta.initial);
    }
    if (balEl) {
        if (d && d.balance) {
            balEl.textContent = `${d.balance.total ?? 0} ₽`;
        } else if (!_state.data) {
            balEl.textContent = "···";
        }
    }
    pill.setAttribute("aria-label", `Профиль: ${meta.displayName}`);
}

let _inflightDashboardPromise = null;
let _lastBundleFetchedAt = 0;
const _BUNDLE_COALESCE_MS = 1500;

function _fetchDashboardBundle({ force = false } = {}) {
    if (!force && !_inflightDashboardPromise && _state.data && (Date.now() - _lastBundleFetchedAt) < _BUNDLE_COALESCE_MS) {
        return Promise.resolve([_state.data, null]);
    }
    if (force || !_inflightDashboardPromise) {
        const reqPromise = Promise.all([
            api.getUserDashboard(),
            loadGuidesData().catch(() => null),
        ]).then((res) => {
            _lastBundleFetchedAt = Date.now();
            return res;
        }).finally(() => {
            if (_inflightDashboardPromise === reqPromise) {
                _inflightDashboardPromise = null;
            }
        });
        _inflightDashboardPromise = reqPromise;
    }
    return _inflightDashboardPromise;
}

export async function prefetchCabinetBalance() {
    if (_state.data) {
        syncTopbarProfilePreview(_state.data);
        return;
    }
    try {
        const [data] = await _fetchDashboardBundle();
        if (!data) return;
        _state.data = data;
        _syncPendingOrderUserId(data?.user_profile?.telegram_id);
        _syncServerClock(data);
        syncTopbarProfilePreview(data);
    } catch {
        // Non-critical background prefetch when opening directly in admin mode
    }
}

export async function loadAndRenderUserCabinet(initialRoot, options = {}) {
    let root = initialRoot || document.getElementById("appRoot");
    const persistentLoadOptions = {
        isActive: typeof options.isActive === "function" ? options.isActive : undefined,
    };
    _state.loadOptions = persistentLoadOptions;
    if (options.tab) {
        if (options.tab === "profile" && ["connect", "tariffs", "more"].includes(_state.tab)) {
            _state.profileReturnTab = _state.tab;
            if (options.returnScrollY != null) _state.profileReturnScrollY = options.returnScrollY;
        }
        _state.tab = options.tab;
    } else if (options.resetTab) {
        _state.tab = null;
    }
    const isActive = () => (typeof options.isActive === "function" ? options.isActive() : true);
    const reqId = ++_dashReqId;

    const resolveDefaultTab = (d) => {
        if (_state.tab) return;
        const stdActive = Boolean(d.standard && d.standard.active);
        const wiActive = _wiHasActivePeriod(d.wi);
        const urlParams = new URLSearchParams(window.location.search);
        const requestedTab = urlParams.get("tab");
        if (requestedTab && ["connect", "tariffs", "profile", "more"].includes(requestedTab)) {
            _state.tab = requestedTab;
        } else {
            _state.tab = (stdActive || wiActive) ? "connect" : "tariffs";
        }
    };

    const hasCached = Boolean(_state.data);
    const currentDisplayedTab = root?.querySelector("#userTabBody")?.dataset?.tab;
    if (hasCached) {
        resolveDefaultTab(_state.data);
    }
    const shouldSkipStale = Boolean(options.skipStaleRender && currentDisplayedTab === _state.tab);
    if (hasCached && !shouldSkipStale) {
        root = _render(root, {
            loadOptions: persistentLoadOptions,
            preserveScroll: false,
            remount: Boolean(currentDisplayedTab && currentDisplayedTab !== _state.tab),
        });
    } else if (!hasCached) {
        setCabinetNavVisible(false);
        root.innerHTML = `<section class="card card-center"><div class="muted">Загрузка кабинета...</div></section>`;
    }

    try {
        const [data] = await _fetchDashboardBundle({ force: Boolean(options.forceFetch) });
        const liveRoot = document.getElementById("appRoot");
        if (reqId !== _dashReqId || !isActive() || !liveRoot || !liveRoot.isConnected) return;
        _state.data = data;
        _syncPendingOrderUserId(data?.user_profile?.telegram_id);
        _syncServerClock(data);
        resolveDefaultTab(data);

        if (hasCached) {
            const hasPlayingVideo = Array.from(liveRoot.querySelectorAll("video")).some((v) => !v.paused);
            if (hasPlayingVideo) {
                syncTopbarProfilePreview(data);
                return;
            }
            _render(liveRoot, { loadOptions: persistentLoadOptions, preserveScroll: true, preserveDetails: true });
        } else {
            _render(liveRoot, {
                loadOptions: persistentLoadOptions,
                preserveScroll: false,
            });
        }
        if (options.checkPendingPayment) {
            const onReload = (extraOpts = {}) => {
                if (extraOpts.localOnly && _state.data) {
                    if (extraOpts.tab) _state.tab = extraOpts.tab;
                    _render(document.getElementById("appRoot") || liveRoot, {
                        loadOptions: persistentLoadOptions,
                        preserveScroll: false,
                        remount: Boolean(extraOpts.tab),
                    });
                    return;
                }
                return loadAndRenderUserCabinet(document.getElementById("appRoot") || liveRoot, {
                    ...(persistentLoadOptions || {}),
                    resetTab: false,
                    skipStaleRender: !extraOpts.tab,
                    ...extraOpts,
                });
            };
            void _resumePendingPaymentOrder(data, onReload, (tab) => { _state.tab = tab; });
        }
    } catch (err) {
        const liveRoot = document.getElementById("appRoot");
        if (reqId !== _dashReqId || !isActive() || !liveRoot || !liveRoot.isConnected) return;
        if (err && err.code === "init_data_expired") return;
        if (hasCached) {
            showToast(err.message || "Не удалось обновить данные кабинета", "error");
            return;
        }
        setCabinetNavVisible(false);
        liveRoot.innerHTML = `
            <section class="card card-center">
                <div class="card-title">Не удалось загрузить кабинет</div>
                <p class="muted">${escapeHtml(err.message || "Попробуйте обновить экран")}</p>
                <button id="retryDashBtn" type="button" class="btn btn-primary btn-sm">Повторить</button>
            </section>
        `;
        const retry = liveRoot.querySelector("#retryDashBtn");
        if (retry) retry.addEventListener("click", () => loadAndRenderUserCabinet(document.getElementById("appRoot") || liveRoot, options));
    }
}

function _getProfileMeta() {
    const tgUser = (window.Telegram && window.Telegram.WebApp && window.Telegram.WebApp.initDataUnsafe && window.Telegram.WebApp.initDataUnsafe.user) || {};
    const rawName = [tgUser.first_name, tgUser.last_name].filter(Boolean).join(" ") || (tgUser.username ? `@${tgUser.username}` : "");
    const displayName = rawName || "Профиль";
    const initial = String(displayName.replace(/^@/, "").trim().charAt(0) || "П").toUpperCase();
    const photoUrl = tgUser.photo_url || "";
    return {
        displayName,
        hasName: Boolean(rawName),
        username: tgUser.username ? `@${tgUser.username}` : "",
        userId: tgUser.id || "",
        initial,
        photoUrl,
    };
}

function _renderAvatarInner(meta) {
    const fallback = `<span>${escapeHtml(meta.initial)}</span>`;
    if (meta.photoUrl && !_state.avatarFailed) {
        return `${fallback}<img class="avatar-img" src="${escapeHtml(meta.photoUrl)}" alt="">`;
    }
    return fallback;
}

function _bindAvatarImg(container, key) {
    const img = container && container.querySelector("img.avatar-img");
    if (!img) return;
    img.addEventListener("load", () => img.classList.add("is-loaded"));
    img.addEventListener("error", () => {
        _state.avatarFailed = true;
        img.remove();
        if (container.dataset) container.dataset.renderedKey = key;
    });
}

function _syncTopbarProfile(d) {
    const pill = document.getElementById("profilePillBtn");
    if (!pill) return;
    syncTopbarProfilePreview(d);
    pill.classList.toggle("active", _state.tab === "profile");
    if (_state.tab === "profile") pill.setAttribute("aria-current", "page");
    else pill.removeAttribute("aria-current");
}

function _setCabinetBackButton(onBack) {
    setPageBackButton(onBack);
}

function _render(initialRoot, { preserveScroll = true, preserveDetails = false, remount = false, loadOptions = _state.loadOptions } = {}) {
    const d = _state.data;
    const prevRoot = initialRoot || document.getElementById("appRoot");
    if (!d || !prevRoot) return prevRoot;
    const stdActive = Boolean(d.standard && d.standard.active);
    const wiActive = _wiHasActivePeriod(d.wi);
    const hasAny = stdActive || wiActive;

    const navTabs = [
        { id: "connect", label: "Доступ", icon: _ICONS.shield },
        { id: "tariffs", label: "Тарифы", icon: _ICONS.card },
        { id: "more", label: "Ещё", icon: _ICONS.more },
    ];
    const validTabs = ["connect", "tariffs", "more", "profile", "guides"];

    if (!validTabs.includes(_state.tab)) {
        _state.tab = hasAny ? "connect" : "tariffs";
    }

    const prevBody = prevRoot.querySelector("#userTabBody");
    const isSameTab = Boolean(prevBody && prevBody.dataset.tab === _state.tab);
    const savedDetails = (preserveDetails && isSameTab) ? _captureDetailStates(prevBody) : null;
    const prevScrollY = preserveScroll ? window.scrollY : 0;

    _syncTopbarProfile(d);
    syncWinterTheme({
        enabled: Boolean(d.ny_event && (d.ny_event.theme_enabled ?? d.ny_event.enabled)),
        isAdmin: false,
    });

    const root = remount ? remountAppRoot(prevRoot) : prevRoot;
    let body = root.querySelector("#userTabBody");
    if (!body) {
        root.innerHTML = `<div id="userTabBody" class="stack-md"></div>`;
        body = root.querySelector("#userTabBody");
    }
    body.dataset.tab = _state.tab;

    const nav = document.getElementById("cabinetNav");
    if (nav) {
        if (!nav.dataset.bound) {
            nav.dataset.bound = "1";
            nav.innerHTML = navTabs.map((t) => `
                <button type="button" class="nav-item" data-utab="${t.id}">
                    ${t.icon}
                    <span>${escapeHtml(t.label)}</span>
                </button>
            `).join("");
            nav.querySelectorAll("[data-utab]").forEach((b) => {
                b.addEventListener("click", () => {
                    const nextTab = b.dataset.utab;
                    if (!nextTab || _state.tab === nextTab) return;
                    const curRoot = document.getElementById("appRoot");
                    _pauseAllVideos(curRoot);
                    _state.tab = nextTab;
                    _render(curRoot, { preserveScroll: false, remount: true });
                    window.scrollTo(0, 0);
                });
            });
        }
        nav.querySelectorAll("[data-utab]").forEach((b) => {
            const isCurrent = _state.tab === b.dataset.utab;
            b.classList.toggle("active", isCurrent);
            if (isCurrent) b.setAttribute("aria-current", "page");
            else b.removeAttribute("aria-current");
        });
        const isMainTab = ["connect", "tariffs", "more"].includes(_state.tab);
        setCabinetNavVisible(isMainTab);
    }

    const reload = (extraOpts = {}) => loadAndRenderUserCabinet(document.getElementById("appRoot") || root, {
        ...(loadOptions || {}),
        resetTab: false,
        skipStaleRender: !extraOpts.tab,
        ...extraOpts,
    });

    if (_state.tab === "connect") {
        _setCabinetBackButton(null);
        _renderConnectTab(body, d, reload, root);
    } else if (_state.tab === "tariffs") {
        _setCabinetBackButton(null);
        _renderTariffsTab(body, d, reload, root);
    } else if (_state.tab === "more") {
        _setCabinetBackButton(null);
        _renderMoreTab(body, d, reload, root);
    } else if (_state.tab === "guides") {
        const goBack = () => {
            _pauseAllVideos(body);
            _setCabinetBackButton(null);
            _state.tab = _state.guidesReturnTab || (hasAny ? "connect" : "tariffs");
            _render(document.getElementById("appRoot"), { preserveScroll: false, remount: true });
            requestAnimationFrame(() => window.scrollTo(0, _state.guidesReturnScrollY || 0));
        };
        _setCabinetBackButton(goBack);
        renderUserGuidesView(body, _state, d, goBack);
    } else {
        const goBackProfile = () => {
            _setCabinetBackButton(null);
            _state.tab = _state.profileReturnTab || (hasAny ? "connect" : "tariffs");
            _render(document.getElementById("appRoot"), { preserveScroll: false, remount: true });
            requestAnimationFrame(() => window.scrollTo(0, _state.profileReturnScrollY || 0));
        };
        _setCabinetBackButton(goBackProfile);
        _renderProfileTab(body, d, reload, goBackProfile, root);
    }

    if (savedDetails) {
        _restoreDetailStates(body, savedDetails);
    }
    if (preserveScroll && prevScrollY > 0 && _state.tab !== "profile" && _state.tab !== "guides") {
        window.scrollTo(0, prevScrollY);
    }
    return root;
}

function _buildGuideHtml({ defaultOpen = false, stepNum = null } = {}) {
    const platformLabels = { ios: "iOS", android: "Android", windows: "Windows", macos: "macOS", linux: "Linux" };
    const platformIcons = {
        ios: `<svg class="pill-btn-icon" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.5" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><rect x="6" y="2" width="12" height="20" rx="2.5"/><line x1="12" y1="18" x2="12.01" y2="18"/></svg>`,
        android: `<svg class="pill-btn-icon" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.5" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><rect x="5" y="7" width="14" height="11" rx="2"/><path d="M8 7V5a4 4 0 0 1 8 0v2"/><line x1="9" y1="3" x2="7.5" y2="1.5"/><line x1="15" y1="3" x2="16.5" y2="1.5"/><line x1="9" y1="11" x2="9.01" y2="11"/><line x1="15" y1="11" x2="15.01" y2="11"/></svg>`,
        windows: `<svg class="pill-btn-icon" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.5" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><rect x="3" y="3" width="8" height="8" rx="1"/><rect x="13" y="3" width="8" height="8" rx="1"/><rect x="3" y="13" width="8" height="8" rx="1"/><rect x="13" y="13" width="8" height="8" rx="1"/></svg>`,
        macos: `<svg class="pill-btn-icon" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.5" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><rect x="3" y="4" width="18" height="12" rx="2"/><line x1="2" y1="20" x2="22" y2="20"/></svg>`,
        linux: `<svg class="pill-btn-icon" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.5" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><polyline points="4 17 10 11 4 5"/><line x1="12" y1="19" x2="20" y2="19"/></svg>`,
    };
    const clients = getPlatformApps(_state.platform);
    const titlePrefix = stepNum != null ? `<span class="step-badge-sm" aria-hidden="true">${stepNum}</span>` : "";

    return `
        <details class="guide-details guide-details-prominent" id="connectGuide"${defaultOpen ? " open" : ""}>
            <summary class="guide-summary">
                <span class="guide-summary-title">${titlePrefix}<span>${stepNum != null ? "Установите приложение" : `Скачать приложение (${platformLabels[_state.platform] || "iOS"})`}</span></span>
                <span class="disclosure-pill"><span>${defaultOpen ? "Свернуть" : "Открыть"}</span>${_ICONS.chevronDown}</span>
            </summary>
            <div class="guide-body">
                <div class="platform-pills-grid" role="group" aria-label="Выбор платформы">
                    ${Object.entries(platformLabels).map(([key, label]) => `
                        <button type="button" class="pill-btn pill-btn-with-icon ${_state.platform === key ? "active" : ""}" aria-pressed="${_state.platform === key ? "true" : "false"}" data-platform="${key}">${platformIcons[key] || ""}<span>${label}</span></button>
                    `).join("")}
                </div>
                <div class="field" style="gap:8px;">
                    ${clients.map((c) => `
                        <div class="client-row">
                            <div>
                                <div style="font-weight:600; font-size:13px;">${escapeHtml(c.name)}</div>
                                <div class="muted" style="font-size:12px;">${escapeHtml(c.sub)}</div>
                            </div>
                            <button type="button" class="btn btn-sm" data-download="${escapeHtml(c.url)}">Скачать</button>
                        </div>
                    `).join("")}
                </div>
            </div>
        </details>
    `;
}

function _bindGuideEvents(container, root) {
    const guideEl = container.querySelector("#connectGuide");
    if (guideEl) {
        guideEl.addEventListener("toggle", () => {
            const lbl = guideEl.querySelector(".disclosure-pill > span");
            if (lbl) lbl.textContent = guideEl.open ? "Свернуть" : "Открыть";
        });
    }
    container.querySelectorAll("[data-platform]").forEach((btn) => {
        btn.addEventListener("click", () => {
            _state.platform = btn.dataset.platform;
            const guideWasOpen = Boolean(container.querySelector("#connectGuide")?.open);
            const nextRoot = _render(document.getElementById("appRoot") || root, {
                preserveScroll: true,
                preserveDetails: true,
            });
            if (guideWasOpen) {
                const nextGuide = nextRoot?.querySelector("#connectGuide");
                if (nextGuide) nextGuide.open = true;
            }
            nextRoot?.querySelector(`[data-platform="${_state.platform}"]`)?.focus({ preventScroll: true });
        });
    });
    container.querySelectorAll("[data-download]").forEach((btn) => {
        btn.addEventListener("click", () => openExternalLink(btn.dataset.download));
    });
}

function _makeNyModalOptions(d, reload, root) {
    return {
        nyEvent: d.ny_event,
        devices: d.devices || [],
        onUpdated: ({ balance, refreshBalance, nyEventPatch } = {}) => {
            if (nyEventPatch && _state.data && _state.data.ny_event) {
                Object.assign(_state.data.ny_event, nyEventPatch);
            }
            if (balance && _state.data) {
                _state.data.balance = balance;
                _syncTopbarProfile(_state.data);
            }
            if (refreshBalance) {
                void reload({ forceFetch: true });
            } else {
                _render(document.getElementById("appRoot") || root, { preserveScroll: true });
            }
        },
        onGoTariffs: () => {
            _state.tab = "tariffs";
            _render(document.getElementById("appRoot") || root, { preserveScroll: false, remount: true });
            window.scrollTo(0, 0);
        },
    };
}

function _renderConnectTab(body, d, reload, root) {
    if (d.financial_hold) {
        body.innerHTML = `
            <section class="hero-section">
                <div class="hero-title-group">
                    <span class="hero-status err">Ограничение доступа</span>
                    <h1 class="hero-headline-lg" style="color:var(--accent-red);">Доступ приостановлен</h1>
                    <p class="hero-sub">Доступ временно ограничен. Напишите в поддержку — поможем разобраться.</p>
                </div>
                ${d.support && d.support.support_url ? `
                    <button id="holdContactSupportBtn" type="button" class="btn btn-primary btn-lg">Написать в поддержку</button>
                ` : ""}
            </section>
            ${(d.devices || []).length ? _buildDevicesSectionHtml(d) : ""}
        `;
        const supBtn = body.querySelector("#holdContactSupportBtn");
        if (supBtn) {
            supBtn.addEventListener("click", () => openExternalLink(d.support.support_url));
        }
        _bindDevicesEvents(body, d, reload);
        return;
    }

    const std = d.standard || {};
    const wi = d.wi || {};
    const wiHasPeriod = _wiHasActivePeriod(wi);
    const isAnyActive = Boolean(std.active || wiHasPeriod);
    const subUrl = d.subscription_url || "";
    const backupSubUrl = d.subscription_backup_url || "";
    const desktopFirst = _state.platform === "windows" || _state.platform === "macos" || _state.platform === "linux";

    if (!isAnyActive) {
        body.innerHTML = `
            <section class="hero-section">
                <div class="hero-title-group">
                    <span class="hero-status muted"><span class="status-dot-sm" aria-hidden="true"></span>Не подключено</span>
                    <h1 class="hero-headline-lg">Нет активных подписок</h1>
                    <p class="hero-sub">Оформите «Стандарт» или «Белый интернет»: ссылка подключения активируется сразу после оплаты</p>
                </div>
                ${renderNyEventBannerHtml(d.ny_event)}
                <button id="goTariffsBtn" type="button" class="btn btn-primary btn-lg">Перейти к тарифам</button>
                ${_buildGuideHtml()}
                <button id="openGuidesFromInactiveBtn" type="button" class="guides-trigger-card">
                    <span class="settings-left">
                        <span class="guides-trigger-icon" aria-hidden="true">${_ICONS.book}</span>
                        <span>
                            <span style="display:block; font-weight:600; font-size:14px; color:var(--text-primary);">Пошаговая инструкция</span>
                            <span class="muted" style="font-size:12px;">iOS, Android, ПК / Mac, видео и частые вопросы</span>
                        </span>
                    </span>
                    <span class="node-chevron" style="display:inline-flex;">${_ICONS.chevronRight}</span>
                </button>
            </section>
            ${(d.devices || []).length ? _buildDevicesSectionHtml(d) : ""}
        `;
        body.querySelector("#goTariffsBtn").addEventListener("click", () => {
            _state.tab = "tariffs";
            _render(document.getElementById("appRoot") || root, { preserveScroll: false, remount: true });
            window.scrollTo(0, 0);
        });
        body.querySelector("#openGuidesFromInactiveBtn")?.addEventListener("click", () => {
            _state.guidesReturnTab = "connect";
            _state.guidesReturnScrollY = window.scrollY;
            _state.tab = "guides";
            _render(document.getElementById("appRoot") || root, { preserveScroll: false, remount: true });
            window.scrollTo(0, 0);
        });
        _bindGuideEvents(body, root);
        _bindDevicesEvents(body, d, reload);
        bindNyEventBanner(body, _makeNyModalOptions(d, reload, root));
        return;
    }

    const { isStdGrace, graceHoursLeft } = _getStdGraceInfo(d, std);
    const stdIsPermanent = isPermanentIso(std.expires_at);

    const wiMetrics = _getWiTrafficMetrics(wi);
    const wiRemainingBytes = wiMetrics.remainingBytes;
    const wiRemainingGb = formatBytesGb(wiRemainingBytes);
    const wiRemainingPct = wiMetrics.remainingPct;
    const wiExhausted = Boolean(wiHasPeriod && wiMetrics.exhausted);

    const _shortDate = (iso) => {
        const dStr = safeFormatDate(iso);
        return dStr ? dStr.split(",")[0].trim() : "";
    };
    const stdShortDate = _shortDate(std.expires_at);
    const wiShortDate = _shortDate(wi.expires_at);
    const wiTotalGb = formatBytesGb(wiMetrics.limitBytes);

    const stdTileHtml = std.active
        ? `
            <button type="button" class="channel-col ${isStdGrace ? "is-warn" : "is-active"}" data-jump-tariffs="1">
                <div>
                    <div class="channel-tile-head">
                        <span class="channel-name">Стандарт</span>
                        <span class="channel-indicator"></span>
                    </div>
                    <div class="channel-purpose">Для Wi-Fi и дома</div>
                </div>
                <div class="channel-metric">∞ <span class="channel-metric-unit">безлимит</span></div>
                <div class="channel-foot">
                    <div class="progress-track" aria-hidden="true">
                        <div class="progress-fill" style="background:${isStdGrace ? "var(--accent-amber)" : "var(--accent-emerald)"}; transform:scaleX(1);"></div>
                    </div>
                    <div class="channel-meta">
                        <span>${Number(std.device_limit || 2)} устр. · ${isStdGrace ? `~${graceHoursLeft} ч.` : (stdIsPermanent ? "Бессрочно" : (stdShortDate ? `до ${stdShortDate}` : ""))}</span>
                        <span class="channel-affordance">Тариф ›</span>
                    </div>
                </div>
            </button>
        `
        : `
            <button type="button" class="channel-col is-inactive" data-quick-buy="standard">
                <div>
                    <div class="channel-tile-head">
                        <span class="channel-name">Стандарт</span>
                        <span class="channel-indicator"></span>
                    </div>
                    <div class="channel-purpose">Для Wi-Fi и дома</div>
                </div>
                <div class="channel-metric">—</div>
                <div class="channel-foot">
                    <div class="channel-meta">
                        <span>Не подключён</span>
                        <span class="channel-affordance">Подключить +</span>
                    </div>
                </div>
            </button>
        `;

    const wiTileHtml = wiHasPeriod
        ? `
            <button type="button" class="channel-col is-wi ${wiExhausted ? "is-warn" : "is-active"}" data-jump-tariffs="1">
                <div>
                    <div class="channel-tile-head">
                        <span class="channel-name">Белый интернет</span>
                        <span class="channel-indicator"></span>
                    </div>
                    <div class="channel-purpose">Для мобильной сети</div>
                </div>
                <div class="channel-metric">${wiExhausted ? "0" : wiRemainingGb} <span class="channel-metric-unit">из ${wiTotalGb} ГБ</span></div>
                <div class="channel-foot">
                    <div class="progress-track" aria-hidden="true">
                        <div class="progress-fill" style="background:${wiExhausted ? "var(--accent-amber)" : "var(--accent-white)"}; transform:scaleX(${wiExhausted ? 0.03 : (Number(wiRemainingPct || 0) / 100).toFixed(3)});"></div>
                    </div>
                    <div class="channel-meta">
                        <span>${Number(wi.device_limit || 1)} устр.${wiShortDate ? ` · до ${wiShortDate}` : ""}</span>
                        <span class="channel-affordance">Тариф ›</span>
                    </div>
                </div>
            </button>
        `
        : `
            <button type="button" class="channel-col is-wi is-inactive" data-quick-buy="wi">
                <div>
                    <div class="channel-tile-head">
                        <span class="channel-name">Белый интернет</span>
                        <span class="channel-indicator"></span>
                    </div>
                    <div class="channel-purpose">Для мобильной сети</div>
                </div>
                <div class="channel-metric">—</div>
                <div class="channel-foot">
                    <div class="channel-meta">
                        <span>Не подключён</span>
                        <span class="channel-affordance">Подключить +</span>
                    </div>
                </div>
            </button>
        `;

    const isWiOnlyExhausted = Boolean(!std.active && wiExhausted);
    const isFirstSetup = Boolean((d.devices || []).length === 0 && !isWiOnlyExhausted);
    const payDisabled = Boolean(d.financial_hold || d.payments_maintenance);
    const pricing = d.pricing || {};
    const wiPacks = pricing.wi_topup_packs || [
        { gb: 10, price_rub: 40 },
        { gb: 25, price_rub: 100 },
        { gb: 50, price_rub: 200 },
    ];
    const balTotal = Math.max(0, Number((d.balance && d.balance.total) || 0));

    const connectDockHtml = `
        <div class="connect-dock">
            <div class="connect-dock-head">
                <span class="connect-dock-title">${isFirstSetup ? `<span class="step-badge-sm" aria-hidden="true">2</span>` : ""}<span>${isFirstSetup ? "Подключите профиль" : "Подключение профиля"}</span></span>
                ${isFirstSetup ? "" : `<span class="muted" style="font-size:12px;">${desktopFirst ? "Для ПК рекомендуем Happ" : "Для смартфона рекомендуем INCY"}</span>`}
            </div>
            ${isFirstSetup ? `<p class="connect-dock-note">Нажмите после установки — ${desktopFirst ? "для ПК рекомендуем Happ" : "для смартфона рекомендуем INCY"}</p>` : ""}
            ${desktopFirst ? `
                <button type="button" data-open-client="happ" class="btn btn-primary btn-lg">${_ICONS.bolt} Подключить в Happ</button>
                <button type="button" data-open-client="incy" class="btn btn-secondary btn-lg">${_ICONS.globe} Подключить в INCY</button>
            ` : `
                <button type="button" data-open-client="incy" class="btn btn-primary btn-lg">${_ICONS.globe} Подключить в INCY</button>
                <button type="button" data-open-client="happ" class="btn btn-secondary btn-lg">${_ICONS.bolt} Подключить в Happ</button>
            `}
            ${(subUrl || backupSubUrl) ? `
                <div class="sub-links-group">
                    ${subUrl ? `
                        <button type="button" class="sub-link-row" data-copy-link="${escapeHtml(subUrl)}" data-copy-toast="Основная ссылка скопирована" title="Нажмите, чтобы скопировать основную ссылку">
                            <span class="sub-link-info">
                                <span class="sub-link-label">Основная ссылка</span>
                                <span class="sub-link-text">${escapeHtml(subUrl)}</span>
                            </span>
                            <span class="sub-link-action">${_ICONS.copy}<span data-copy-label>Копировать</span></span>
                        </button>
                    ` : ""}
                    ${backupSubUrl ? `
                        <button type="button" class="sub-link-row" data-copy-link="${escapeHtml(backupSubUrl)}" data-copy-toast="Резервная ссылка скопирована" title="Нажмите, чтобы скопировать резервную ссылку">
                            <span class="sub-link-info">
                                <span class="sub-link-label">Резервная (прямая)</span>
                                <span class="sub-link-text">${escapeHtml(backupSubUrl)}</span>
                            </span>
                            <span class="sub-link-action">${_ICONS.copy}<span data-copy-label>Копировать</span></span>
                        </button>
                    ` : ""}
                </div>
                <div class="sub-links-hint">Если не открылось автоматически, скопируйте ссылку и вставьте вручную в приложение${backupSubUrl ? " · резервная, если основная не грузится" : ""}</div>
            ` : ""}
        </div>
    `;

    const exhaustedDockHtml = `
        <div class="connect-dock">
            <div class="connect-dock-head">
                <span class="connect-dock-title">Докупить трафик</span>
                <span class="muted tabular" style="font-size:12px;">Баланс: ${balTotal} ₽</span>
            </div>
            <div class="price-tile-grid">
                ${wiPacks.map((p) => `
                    <button type="button" class="price-tile" data-exhausted-pack="${p.gb}" ${payDisabled ? "disabled" : ""}>
                        <span class="price-tile-top">+${p.gb} ГБ</span>
                        <span class="price-tile-price">${p.price_rub} ₽</span>
                    </button>
                `).join("")}
            </div>
            <button id="wiExhaustedTopupBtn" type="button" class="btn btn-primary btn-lg" ${payDisabled ? "disabled" : ""}>Докупить трафик</button>
            <div class="connect-pair">
                <button type="button" class="btn btn-sm" id="wiExhaustedRenewBtn" ${payDisabled ? "disabled" : ""}>Продлить +30 дн.</button>
                <button type="button" class="btn btn-sm" data-quick-buy="standard" ${payDisabled ? "disabled" : ""}>Подключить Стандарт</button>
            </div>
        </div>
    `;

    const guidesTriggerHtml = `
        <button id="openGuidesFromConnectBtn" type="button" class="guides-trigger-card">
            <span class="settings-left">
                <span class="guides-trigger-icon" aria-hidden="true">${_ICONS.book}</span>
                <span>
                    <span style="display:block; font-weight:600; font-size:14px; color:var(--text-primary);">Пошаговая инструкция</span>
                    <span style="display:block; font-size:12px; color:var(--text-secondary);">iOS, Android, ПК / Mac, видео и частые вопросы</span>
                </span>
            </span>
            <span class="node-chevron" style="display:inline-flex; flex-shrink:0;">${_ICONS.chevronRight}</span>
        </button>
    `;

    const appInstallHtml = `
        <div class="connect-install-stack">
            ${_buildGuideHtml({ defaultOpen: isFirstSetup, stepNum: isFirstSetup ? 1 : null })}
            ${isFirstSetup ? "" : guidesTriggerHtml}
        </div>
    `;

    const troubleshootHtml = `
        <div class="troubleshoot-box" style="margin-top:0;">
            <div class="troubleshoot-title">
                <span class="status-dot warn" style="width:6px; height:6px;"></span>
                <span>Если нет подключения</span>
            </div>
            <ul class="troubleshoot-list">
                <li>Выберите другую локацию в списке приложения</li>
                <li>Обновите подписку (потяните список серверов вниз)</li>
            </ul>
            ${d.support && d.support.support_url ? `
                <button id="connectSupportBtn" type="button" class="btn btn-sm" style="margin-top:4px; width:100%;">${_ICONS.message} Написать в поддержку</button>
            ` : `<div class="muted" style="font-size:12px;">Напишите в поддержку (раздел «Ещё»), если ничего не изменилось</div>`}
        </div>
    `;

    const statusBadgeText = isStdGrace
        ? `Льготный период · ~${graceHoursLeft} ч.`
        : (isWiOnlyExhausted
            ? "Белый интернет · 0 ГБ"
            : "Активен");
    const headlineText = isStdGrace
        ? "Подписка закончилась"
        : (isWiOnlyExhausted
            ? "Трафик закончился"
            : "Доступ");

    body.innerHTML = `
        <section class="hero-section">
            <div class="hero-title-group">
                <span class="hero-status ${isStdGrace || isWiOnlyExhausted ? "warn" : ""}"><span class="status-dot-sm" aria-hidden="true"></span>${statusBadgeText}</span>
                <h1 class="hero-headline-lg">${headlineText}</h1>
                ${isStdGrace ? `<p class="hero-sub">Продлите подписку сейчас, чтобы доступ не отключился.</p>` : ""}
            </div>

            ${d.payments_maintenance && (isStdGrace || wiExhausted) ? `
                <div class="notice-box notice-warn" style="margin:0;">
                    <span style="display:flex; align-items:center; gap:8px;">${_ICONS.wrench}<span>Идут техработы — оплата временно на паузе. Активные подписки работают как обычно.</span></span>
                </div>
            ` : ""}

            ${isStdGrace ? `
                <button id="graceRenewBtn" type="button" class="btn btn-primary btn-lg" ${payDisabled ? "disabled" : ""}>Продлить подписку</button>
            ` : ""}

            ${renderNyEventBannerHtml(d.ny_event)}

            <div class="channels-split-strip">
                ${stdTileHtml}
                ${wiTileHtml}
            </div>

            ${isFirstSetup ? `
                ${appInstallHtml}
                ${connectDockHtml}
                ${guidesTriggerHtml}
            ` : `
                ${isWiOnlyExhausted ? exhaustedDockHtml : connectDockHtml}
                ${appInstallHtml}
                ${isWiOnlyExhausted ? "" : troubleshootHtml}
            `}
        </section>

        ${_buildDevicesSectionHtml(d)}

        ${(isFirstSetup || isWiOnlyExhausted) ? troubleshootHtml : ""}
    `;

    const connectModalHelpers = {
        getStdGraceInfo: _getStdGraceInfo,
        safeFormatDate,
        serverNowMs: _serverNowMs,
        onTabSwitch: (tab) => { _state.tab = tab; },
    };

    bindNyEventBanner(body, _makeNyModalOptions(d, reload, root));

    body.querySelectorAll("[data-jump-tariffs]").forEach((btn) => {
        btn.addEventListener("click", () => {
            _state.tab = "tariffs";
            _render(document.getElementById("appRoot") || root, { preserveScroll: false, remount: true });
            window.scrollTo(0, 0);
        });
    });
    body.querySelectorAll("[data-quick-buy]").forEach((btn) => {
        btn.addEventListener("click", () => {
            if (payDisabled) {
                _state.tab = "tariffs";
                _render(document.getElementById("appRoot") || root, { preserveScroll: false, remount: true });
                window.scrollTo(0, 0);
                return;
            }
            const target = btn.dataset.quickBuy;
            if (target === "standard") {
                _openStandardPlanModal(d, "buy", reload, connectModalHelpers);
            } else if (target === "wi") {
                _openWiPurchaseModal(d, "buy", reload, connectModalHelpers);
            }
        });
    });
    body.querySelectorAll("[data-open-client]").forEach((btn) => {
        btn.addEventListener("click", () => {
            const client = btn.dataset.openClient;
            if (!subUrl) return;
            const targetUrl = `${subUrl}${subUrl.includes("?") ? "&" : "?"}open=${encodeURIComponent(client)}`;
            openExternalLink(targetUrl);
        });
    });
    body.querySelectorAll("[data-copy-link]").forEach((row) => {
        let resetTimer = null;
        row.addEventListener("click", () => {
            const url = row.dataset.copyLink || "";
            if (!url) return;
            copyText(url, row.dataset.copyToast || "Ссылка скопирована");
            const action = row.querySelector(".sub-link-action");
            const lbl = row.querySelector("[data-copy-label]");
            if (action) action.classList.add("is-copied");
            if (lbl) lbl.textContent = "Скопировано";
            if (resetTimer) clearTimeout(resetTimer);
            resetTimer = setTimeout(() => {
                if (action) action.classList.remove("is-copied");
                if (lbl) lbl.textContent = "Копировать";
                resetTimer = null;
            }, 1800);
        });
    });
    const graceBtn = body.querySelector("#graceRenewBtn");
    if (graceBtn) {
        graceBtn.addEventListener("click", () => {
            if (payDisabled) return;
            _openStandardPlanModal(d, "renew", reload, connectModalHelpers);
        });
    }
    const wiExhaustedBtn = body.querySelector("#wiExhaustedTopupBtn");
    if (wiExhaustedBtn) {
        wiExhaustedBtn.addEventListener("click", () => {
            if (payDisabled) return;
            _openWiManageModal(d, reload, connectModalHelpers);
        });
    }
    body.querySelectorAll("[data-exhausted-pack]").forEach((btn) => {
        btn.addEventListener("click", () => {
            if (payDisabled) return;
            const packGb = Number(btn.dataset.exhaustedPack);
            _openWiManageModal(d, reload, connectModalHelpers, Number.isFinite(packGb) ? packGb : null);
        });
    });
    const wiExhaustedRenewBtn = body.querySelector("#wiExhaustedRenewBtn");
    if (wiExhaustedRenewBtn) {
        wiExhaustedRenewBtn.addEventListener("click", () => {
            if (payDisabled) return;
            _openWiPurchaseModal(d, "renew", reload, connectModalHelpers);
        });
    }
    _bindGuideEvents(body, root);
    _bindDevicesEvents(body, d, reload);
    body.querySelector("#openGuidesFromConnectBtn")?.addEventListener("click", () => {
        _state.guidesReturnTab = "connect";
        _state.guidesReturnScrollY = window.scrollY;
        _state.tab = "guides";
        _render(document.getElementById("appRoot") || root, { preserveScroll: false, remount: true });
        window.scrollTo(0, 0);
    });
    body.querySelector("#connectSupportBtn")?.addEventListener("click", () => {
        if (d.support && d.support.support_url) openExternalLink(d.support.support_url);
    });
}

function _renderTariffsTab(body, d, reload, root) {
    const bal = d.balance || { real: 0, bonus: 0, total: 0, debt: 0 };
    const balTotal = Math.max(0, Number(bal.total || 0));
    const balDebt = Math.max(0, Number(bal.debt || 0));
    const std = d.standard || {};
    const wi = d.wi || {};
    const pricing = d.pricing || {};
    const ref = d.referrals || {};
    const minTopup = Number(pricing.min_topup_rub || 39);
    const payDisabled = Boolean(d.financial_hold || d.payments_maintenance);
    const topupBlocked = Boolean(d.topup_blocked);
    const topupDisabled = Boolean(payDisabled || topupBlocked);
    const welcomeDiscountEligible = Boolean(ref.welcome_discount_eligible);
    const welcomeDiscountPct = Number(ref.welcome_discount_pct || 25);
    const promo = d.promo_discount || {};
    const promoPct = promo.active ? Math.max(0, Number(promo.percent || 0)) : 0;
    const promoActive = promoPct > 0;
    const promoLabel = String(promo.label || "Праздничная скидка").trim() || "Праздничная скидка";
    const promoEndsLabel = String(promo.ends_label || "").trim();
    const effBuyDiscountPct = Math.max(promoPct, welcomeDiscountEligible ? welcomeDiscountPct : 0);
    const applyPlanDisc = (price) => {
        if (price == null || effBuyDiscountPct <= 0) return price;
        return Math.max(1, price - Math.floor((price * effBuyDiscountPct) / 100));
    };
    const renderPlanPriceTag = (prefix, basePrice, suffix) => {
        if (basePrice == null) return "";
        const disc = applyPlanDisc(basePrice);
        if (disc != null && disc < basePrice) {
            return `${prefix}<s style="opacity:0.55; font-weight:400;">${basePrice}</s> ${disc} ₽${suffix}`;
        }
        return `${prefix}${basePrice} ₽${suffix}`;
    };

    const stdIsPermanent = isPermanentIso(std.expires_at);
    const stdLimit = Number(std.device_limit || 2);
    const stdPendingLimit = std.pending_device_limit ? Number(std.pending_device_limit) : null;
    const stdRenewLimit = stdPendingLimit || stdLimit;
    const stdRenewPrice = std.autorenew_price_rub != null
        ? Number(std.autorenew_price_rub)
        : _calcStdPrice(d, stdRenewLimit, 30);
    const stdAutoRenewShortfall = Boolean(
        std.active && !stdIsPermanent && std.auto_renew_enabled && stdRenewPrice != null && (balDebt > 0 || balTotal < stdRenewPrice)
    )
        ? Math.max(0, balDebt + stdRenewPrice - balTotal)
        : 0;

    const stdMin7 = _calcStdPrice(d, 2, 7);
    const stdMin30 = _calcStdPrice(d, 2, 30);
    const stdNextPricing = pricing.standard_next_pricing || null;
    const stdNextMin30 = stdNextPricing && stdNextPricing.min_30d_rub != null
        ? Number(stdNextPricing.min_30d_rub)
        : null;
    const stdNextLabel = stdNextPricing && stdNextPricing.effective_label
        ? String(stdNextPricing.effective_label).trim()
        : "с 8 января";
    const { isStdGrace, graceHoursLeft } = _getStdGraceInfo(d, std);
    const stdExpStr = safeFormatDate(std.expires_at);
    const wiExpStr = safeFormatDate(wi.expires_at);

    const wiBase = Number(pricing.wi_base_price_rub || 250);
    const wiExtra = Number(pricing.wi_extra_device_price_rub || 200);
    const wiMetrics = _getWiTrafficMetrics(wi);
    const wiUsedGb = formatBytesGb(wiMetrics.effUsedBytes);
    const wiTotalGb = formatBytesGb(wiMetrics.limitBytes);
    const wiPct = wiMetrics.usedPct;
    const wiCurLimit = Number(wi.device_limit || 1);
    const wiPendingLimit = wi.pending_device_limit ? Number(wi.pending_device_limit) : null;
    const wiRenewLimit = wiPendingLimit || wiCurLimit;
    const wiRenewPrice = wi.autorenew_price_rub != null
        ? Number(wi.autorenew_price_rub)
        : (wiBase + Math.max(0, wiRenewLimit - 1) * wiExtra);
    const wiHasPeriod = _wiHasActivePeriod(wi);
    const wiAutoRenewShortfall = Boolean(wiHasPeriod && wi.auto_renew_enabled && (balDebt > 0 || balTotal < wiRenewPrice))
        ? Math.max(0, balDebt + wiRenewPrice - balTotal)
        : 0;
    const wiStatus = String(wi.status || "").toUpperCase();
    const wiExhausted = Boolean(wiHasPeriod && wiMetrics.exhausted);

    const hasExistingDevices = Boolean((d.devices || []).length > 0);
    const neitherActive = Boolean(!std.active && !wiHasPeriod);
    const showBalanceBelowPlans = Boolean(neitherActive && balTotal === 0 && balDebt === 0);

    const balanceCardHtml = `
        <section class="balance-card">
            <div>
                <div class="muted" style="font-size:12px;">Баланс аккаунта</div>
                <div class="balance-value" style="white-space:nowrap;">${balTotal}&nbsp;₽</div>
                <div class="balance-sub">Основной: <span style="white-space:nowrap;">${bal.real}&nbsp;₽</span> · Бонусы: <span style="white-space:nowrap;">${bal.bonus}&nbsp;₽</span></div>
                ${balDebt > 0 ? `<div class="balance-sub" style="color:var(--accent-red); margin-top:2px;">Задолженность: <span style="white-space:nowrap;">${balDebt}&nbsp;₽</span></div>` : ""}
            </div>
            <button id="topupBtn" type="button" class="btn btn-secondary btn-sm" ${topupDisabled ? "disabled" : ""}>${_ICONS.plus} Пополнить</button>
        </section>
    `;

    body.innerHTML = `
        <section class="hero-title-group">
            <h1 class="hero-headline-lg">Тарифы</h1>
        </section>

        ${neitherActive && hasExistingDevices ? `
            <div class="notice-box notice-warn" style="margin-bottom:4px;">
                <span>Подписка закончилась — продлите доступ или выберите тариф</span>
            </div>
        ` : ""}

        ${d.financial_hold ? `
            <div class="notice-box notice-warn" style="margin-bottom:8px;">
                <span style="display:flex; align-items:center; gap:8px;">${_ICONS.alert}<span>Оплата временно ограничена — профиль на проверке. Напишите в поддержку.</span></span>
            </div>
        ` : (d.payments_maintenance ? `
            <div class="notice-box notice-warn" style="margin-bottom:8px;">
                <span style="display:flex; align-items:center; gap:8px;">${_ICONS.wrench}<span>Идут техработы — оплата временно на паузе. Активные подписки работают как обычно.</span></span>
            </div>
        ` : "")}

        ${topupBlocked && !d.financial_hold ? `
            <div class="notice-box notice-warn notice-compact" style="margin-bottom:8px;">
                <span style="display:flex; align-items:center; gap:8px;">${_ICONS.alert}<span>Новые пополнения временно ограничены. Напишите в поддержку.</span></span>
            </div>
        ` : ""}

        ${balDebt > 0 ? `
            <div class="notice-box notice-warn" style="margin-bottom:8px; flex-wrap:wrap;">
                <span>На счёте задолженность ${balDebt} ₽ — оформление тарифов приостановлено до погашения</span>
                <button type="button" class="btn btn-sm" data-quick-topup="${Math.max(minTopup, balDebt)}" ${topupDisabled ? "disabled" : ""}>Погасить ${balDebt} ₽</button>
            </div>
        ` : ""}

        ${(neitherActive || (d.ny_event && d.ny_event.enabled && !d.ny_event.qualified)) ? renderNyEventBannerHtml(d.ny_event) : ""}
        ${promoActive ? `
            <div class="notice-box notice-info" style="margin-bottom:8px; flex-direction:column; align-items:flex-start; gap:3px;">
                <strong style="color:var(--accent-emerald);">🎉 ${escapeHtml(promoLabel)} −${promoPct}%${promoEndsLabel ? ` · ${escapeHtml(promoEndsLabel)}` : ""}</strong>
                <span style="font-size:12px;">Скидка применяется автоматически при покупке и продлении тарифов</span>
            </div>
        ` : ""}
        ${showBalanceBelowPlans ? "" : balanceCardHtml}

        <section class="plan-card ${std.active && !isStdGrace ? "plan-active" : ""} ${isStdGrace ? "plan-warn" : ""}">
            <div class="plan-card-head">
                <div class="row">
                    <h2 class="card-title">Стандарт</h2>
                    ${std.active ? `
                        <span class="chip ${isStdGrace ? "chip-warn" : "chip-ok"}">
                            ${isStdGrace ? `Продлить · ~${graceHoursLeft} ч.` : (stdIsPermanent ? "Бессрочно" : (stdExpStr ? `до ${stdExpStr}` : "Активен"))}
                        </span>
                    ` : (promoActive
                        ? `<span class="promo-inline-text">−${effBuyDiscountPct}%${promoEndsLabel ? ` ${escapeHtml(promoEndsLabel)}` : ""}</span>`
                        : (welcomeDiscountEligible ? `<span class="promo-inline-text">−${welcomeDiscountPct}% на первый заказ</span>` : ""))}
                </div>
                <div class="plan-card-sub">${neitherActive ? "Для дома, Wi-Fi и повседневных задач · базовый выбор" : "Для дома, Wi-Fi и повседневных задач"}</div>
            </div>
            <ul class="plan-features-list">
                <li>Без ограничений по трафику, от 2 до 10 устройств</li>
                <li>Скидка при оплате на 90 дней</li>
            </ul>
            ${stdNextMin30 && !(std.active && stdIsPermanent) ? `
                <div class="notice-box notice-info notice-compact">
                    <span>${escapeHtml(stdNextLabel.charAt(0).toUpperCase() + stdNextLabel.slice(1))} «Стандарт» обновится: от <strong>${stdNextMin30} ₽ / 30 дн.</strong>${promoActive ? (std.active ? ` До 7 января можно продлить по старым ценам со скидкой −${promoPct}%.` : ` До 7 января действует скидка −${promoPct}% от текущих цен.`) : ""}</span>
                </div>
            ` : ""}
            ${std.active ? `
                ${!promoActive && welcomeDiscountEligible ? `
                    <div class="notice-box notice-info notice-compact">
                        <span>Скидка <strong>−${welcomeDiscountPct}%</strong> применится к вашему первому оплаченному заказу</span>
                    </div>
                ` : ""}
                ${stdPendingLimit ? `
                    <div class="notice-box notice-info notice-compact">
                        <span>Со следующего периода: <strong style="color:var(--text-primary);">${stdPendingLimit} устр.</strong></span>
                    </div>
                ` : ""}
                ${!stdIsPermanent ? `
                    <label class="toggle-row" for="stdAutoRenewChk">
                        <span class="toggle-label">Автопродление с баланса${stdRenewPrice != null ? ` · ${stdRenewPrice} ₽ / 30 дн.` : ` (${stdRenewLimit} устр.)`}</span>
                        <span class="switch">
                            <input id="stdAutoRenewChk" type="checkbox" ${std.auto_renew_enabled ? "checked" : ""}>
                            <span class="switch-track"></span>
                        </span>
                    </label>
                    ${stdAutoRenewShortfall > 0 ? `
                        <div class="notice-box notice-warn notice-compact">
                            <span>Не хватает ${stdAutoRenewShortfall} ₽ для следующего продления</span>
                            <button type="button" class="btn btn-sm" data-quick-topup="${Math.max(minTopup, stdAutoRenewShortfall)}" ${topupDisabled ? "disabled" : ""}>Пополнить ${Math.max(minTopup, stdAutoRenewShortfall)} ₽</button>
                        </div>
                    ` : ""}
                ` : ""}
                ${isStdGrace ? `
                    <button id="stdRenewBtn" type="button" class="btn btn-primary btn-lg" ${payDisabled ? "disabled" : ""}>Продлить подписку</button>
                ` : (stdIsPermanent ? `
                    <button id="stdDevicesBtn" type="button" class="btn" style="width:100%;">Устройства (${stdLimit})</button>
                ` : `
                    <div class="connect-pair">
                        <button id="stdRenewBtn" type="button" class="btn btn-primary" ${payDisabled ? "disabled" : ""}>Продлить</button>
                        <button id="stdDevicesBtn" type="button" class="btn">Устройства (${stdLimit})</button>
                    </div>
                `)}
            ` : `
                <div class="plan-meta-row">
                    <div class="plan-price-col">
                        <span class="plan-price-tag">${stdMin7 != null ? renderPlanPriceTag("от ", stdMin7, " / 7 дн.") : "7 дн."}</span>
                        ${stdMin30 != null ? `<span class="plan-price-sub">${renderPlanPriceTag("от ", stdMin30, " / 30 дн.")}</span>` : ""}
                    </div>
                    <button id="stdBuyBtn" type="button" class="btn btn-primary" ${payDisabled ? "disabled" : ""}>Подключить</button>
                </div>
            `}
        </section>

        <section class="plan-card plan-wi ${wi.active && !wiExhausted ? "plan-active" : ""}">
            <div class="plan-card-head">
                <div class="row">
                    <h2 class="card-title">Белый интернет</h2>
                    ${wiHasPeriod ? `
                        <span class="chip ${
                            wiExhausted
                                ? "chip-warn"
                                : wi.active
                                    ? "chip-wi"
                                    : "chip-muted"
                        }">
                            ${
                                wiExhausted
                                    ? "Трафик исчерпан"
                                    : wi.active
                                        ? (wiExpStr ? `до ${wiExpStr}` : "Активен")
                                        : wiStatus === "EXPIRED"
                                            ? "Истёк"
                                            : "Не подключён"
                            }
                        </span>
                    ` : (promoActive
                        ? `<span class="promo-inline-text">−${effBuyDiscountPct}%${promoEndsLabel ? ` ${escapeHtml(promoEndsLabel)}` : ""}</span>`
                        : (welcomeDiscountEligible ? `<span class="promo-inline-text">−${welcomeDiscountPct}% на первый заказ</span>` : ""))}
                </div>
                <div class="plan-card-sub">Для мобильной сети при жёстких ограничениях</div>
            </div>
            <ul class="plan-features-list">
                <li>Работает отдельно от «Стандарта» или вместе с ним</li>
                <li>${Number(pricing.wi_base_traffic_gb || 50)} ГБ на устройство · 30 дней · доп. устройство +${wiExtra} ₽</li>
            </ul>
            ${wiHasPeriod ? `
                <div class="field">
                    <div class="row muted" style="font-size:12px;">
                        <span class="tabular">Трафик: <strong style="color:var(--text-primary);">${wiUsedGb} / ${wiTotalGb} ГБ</strong></span>
                        <span class="tabular">Устройств: <strong style="color:var(--text-primary);">${wiCurLimit}</strong></span>
                    </div>
                    <div class="progress-track" aria-hidden="true"><div class="progress-fill" style="transform:scaleX(${(wiPct / 100).toFixed(3)});"></div></div>
                </div>
                ${wiPendingLimit ? `
                    <div class="notice-box notice-info notice-compact">
                        <span>Со следующего периода: <strong style="color:var(--text-primary);">${wiPendingLimit} устр.</strong></span>
                    </div>
                ` : ""}
                <label class="toggle-row" for="wiAutoRenewChk">
                    <span class="toggle-label">Автопродление с баланса · ${wiRenewPrice} ₽ / 30 дн.</span>
                    <span class="switch switch-wi">
                        <input id="wiAutoRenewChk" type="checkbox" ${wi.auto_renew_enabled ? "checked" : ""}>
                        <span class="switch-track"></span>
                    </span>
                </label>
                ${wiAutoRenewShortfall > 0 ? `
                    <div class="notice-box notice-warn notice-compact">
                        <span>Не хватает ${wiAutoRenewShortfall} ₽ для следующего продления</span>
                        <button type="button" class="btn btn-sm" data-quick-topup="${Math.max(minTopup, wiAutoRenewShortfall)}" ${topupDisabled ? "disabled" : ""}>Пополнить ${Math.max(minTopup, wiAutoRenewShortfall)} ₽</button>
                    </div>
                ` : ""}
                <div class="connect-pair">
                    <button id="wiRenewBtn" type="button" class="btn btn-primary" ${payDisabled ? "disabled" : ""}>Продлить +30 дн.</button>
                    <button id="wiManageBtn" type="button" class="btn">Слоты и трафик</button>
                </div>
            ` : `
                <div class="plan-meta-row">
                    <div class="plan-price-col">
                        <span class="plan-price-tag">${renderPlanPriceTag("от ", wiBase, " / 30 дн.")}</span>
                    </div>
                    <button id="wiBuyBtn" type="button" class="btn ${std.active ? "btn-primary" : "btn-secondary"}" ${payDisabled ? "disabled" : ""}>Подключить</button>
                </div>
            `}
        </section>

        ${showBalanceBelowPlans ? balanceCardHtml : ""}

        <details class="guide-details wi-onboarding-details" id="tariffsCompareDetails">
            <summary class="guide-summary">
                <span class="guide-summary-title"><span>В чём разница между тарифами</span></span>
                <span class="disclosure-pill"><span>Открыть</span>${_ICONS.chevronDown}</span>
            </summary>
            <div class="guide-body">
                <ul class="wi-guide-list">
                    <li><strong>Стандарт:</strong> безлимитный трафик для Wi-Fi, дома и обычной мобильной сети.</li>
                    <li><strong>Белый интернет:</strong> пакет ГБ для мобильной сети при строгих ограничениях.</li>
                    <li><strong>Оба вместе:</strong> дома и на Wi-Fi работает «Стандарт» без расхода ГБ, а в мобильной сети переключайтесь на «Белый интернет» в INCY или Happ.</li>
                </ul>
            </div>
        </details>
    `;

    const checkCanPay = () => {
        if (d.financial_hold) {
            showToast("Профиль на проверке, свяжитесь с поддержкой", "error");
            return false;
        }
        if (d.payments_maintenance) {
            showToast("Идут техработы — оплата временно на паузе", "error");
            return false;
        }
        return true;
    };

    const checkCanTopup = () => {
        if (!checkCanPay()) return false;
        if (topupBlocked) {
            showToast("Новые пополнения временно ограничены. Напишите в поддержку.", "error");
            return false;
        }
        return true;
    };

    const modalHelpers = {
        getStdGraceInfo: _getStdGraceInfo,
        safeFormatDate,
        serverNowMs: _serverNowMs,
        onTabSwitch: (tab) => { _state.tab = tab; },
    };

    const topupBtn = body.querySelector("#topupBtn");
    if (topupBtn) {
        topupBtn.addEventListener("click", () => {
            if (checkCanTopup()) _openTopupModal(minTopup, reload, modalHelpers.onTabSwitch);
        });
    }

    body.querySelectorAll("[data-quick-topup]").forEach((btn) => {
        btn.addEventListener("click", () => {
            if (checkCanTopup()) {
                _openTopupModal(minTopup, reload, modalHelpers.onTabSwitch, Number(btn.dataset.quickTopup));
            }
        });
    });

    _bindDisclosurePills(body);

    if (_state.pendingTopupAmount != null) {
        const prefill = _state.pendingTopupAmount;
        _state.pendingTopupAmount = null;
        if (checkCanTopup()) {
            _openTopupModal(minTopup, reload, modalHelpers.onTabSwitch, Math.max(minTopup, prefill));
        }
    }

    const stdBuyBtn = body.querySelector("#stdBuyBtn");
    if (stdBuyBtn) stdBuyBtn.addEventListener("click", () => {
        if (checkCanPay()) _openStandardPlanModal(d, "buy", reload, modalHelpers);
    });

    const stdRenewBtn = body.querySelector("#stdRenewBtn");
    if (stdRenewBtn) stdRenewBtn.addEventListener("click", () => {
        if (checkCanPay()) _openStandardPlanModal(d, "renew", reload, modalHelpers);
    });

    const stdDevBtn = body.querySelector("#stdDevicesBtn");
    if (stdDevBtn) stdDevBtn.addEventListener("click", () => {
        _openStandardDevicesModal(d, reload, modalHelpers);
    });

    const rerenderTariffs = (focusedId) => {
        if (!body.isConnected || _state.tab !== "tariffs") return;
        const sy = window.scrollY;
        _renderTariffsTab(body, _state.data || d, reload, root);
        window.scrollTo(0, sy);
        if (focusedId) body.querySelector(`#${focusedId}`)?.focus({ preventScroll: true });
    };
    _bindAutoRenewToggle(body.querySelector("#stdAutoRenewChk"), "standard", "standard", rerenderTariffs);

    const wiBuyBtn = body.querySelector("#wiBuyBtn");
    if (wiBuyBtn) wiBuyBtn.addEventListener("click", () => {
        if (checkCanPay()) _openWiPurchaseModal(d, "buy", reload, modalHelpers);
    });

    _bindAutoRenewToggle(body.querySelector("#wiAutoRenewChk"), "wi", "wi", rerenderTariffs);

    const wiRenewBtn = body.querySelector("#wiRenewBtn");
    if (wiRenewBtn) {
        wiRenewBtn.addEventListener("click", () => {
            if (checkCanPay()) _openWiPurchaseModal(d, "renew", reload, modalHelpers);
        });
    }

    const wiManageBtn = body.querySelector("#wiManageBtn");
    if (wiManageBtn) {
        wiManageBtn.addEventListener("click", () => {
            _openWiManageModal(d, reload, modalHelpers);
        });
    }
    bindNyEventBanner(body, _makeNyModalOptions(d, reload, root));
}

/** Привязать переключатель автопродления с защитой от двойного нажатия. */
function _bindAutoRenewToggle(chk, scope, stateKey, onChanged = null) {
    if (!chk) return;
    let inFlight = false;
    chk.addEventListener("change", async () => {
        if (inFlight) return;
        const nextVal = chk.checked;
        inFlight = true;
        chk.disabled = true;
        chk.setAttribute("aria-busy", "true");
        try {
            await api.setAutoRenew(scope, nextVal);
            if (_state.data && _state.data[stateKey]) {
                _state.data[stateKey].auto_renew_enabled = nextVal;
            }
            showToast(nextVal ? "Автопродление включено" : "Автопродление выключено");
            if (typeof onChanged === "function" && chk.isConnected) onChanged(chk.id);
        } catch (err) {
            chk.checked = !nextVal;
            if (_state.data && _state.data[stateKey]) {
                _state.data[stateKey].auto_renew_enabled = !nextVal;
            }
            showToast(err.message || "Ошибка настройки автопродления", "error");
        } finally {
            inFlight = false;
            chk.disabled = false;
            chk.removeAttribute("aria-busy");
        }
    });
}

function _bindDisclosurePills(container) {
    if (!container) return;
    container.querySelectorAll("details.wi-onboarding-details").forEach((el) => {
        const sync = () => {
            const lbl = el.querySelector(":scope > summary .disclosure-pill > span");
            if (lbl) lbl.textContent = el.open ? "Свернуть" : "Открыть";
        };
        sync();
        el.addEventListener("toggle", sync);
    });
}

function _getDeviceActivityInfo(dev, nowMs) {
    const raw = dev && dev.last_seen_at ? String(dev.last_seen_at) : "";
    const relFull = raw ? formatRelativeTime(raw, nowMs) : "";
    const relShort = relFull && relFull !== "—" ? relFull.split(",")[0].trim() : "";
    const exact = raw ? safeFormatDate(raw) : "";
    return { relShort, exact };
}

function _buildDevicesSectionHtml(d) {
    const devices = [...(d.devices || [])].sort((a, b) => (a.id || 0) - (b.id || 0));
    const nowMs = _serverNowMs();
    const std = d.standard || {};
    const stdActive = Boolean(!d.financial_hold && std && std.active);
    const wi = d.wi || {};
    const wiActive = Boolean(!d.financial_hold && _wiHasActivePeriod(wi));
    const hasActiveSubs = Boolean(stdActive || wiActive);
    const wiLimit = Number(wi.device_limit || 1);
    const stdLimit = Number(std.device_limit || 2);
    const totalLimit = hasActiveSubs ? ((stdActive ? stdLimit : 0) + (wiActive ? wiLimit : 0)) : 0;
    const isLimitReached = Boolean(hasActiveSubs && totalLimit > 0 && devices.length >= totalLimit);
    const stdAssignedCount = stdActive ? devices.filter((dev) => dev.is_std_assigned).length : 0;
    const biAssignedCount = wiActive ? devices.filter((dev) => dev.is_bi_assigned).length : 0;
    const isWiExhausted = Boolean(wiActive && _getWiTrafficMetrics(wi).exhausted);
    const needStdToggles = Boolean(
        stdActive && (devices.length > stdLimit || stdAssignedCount < devices.length || (wiActive && devices.length > 1))
    );
    const needBiToggles = Boolean(
        wiActive && (devices.length > wiLimit || biAssignedCount < devices.length || (stdActive && devices.length > 1))
    );

    const rowsHtml = !devices.length
        ? `
            <div class="card card-center" style="padding:24px 16px;">
                <div style="color:var(--text-secondary);">${_ICONS.phone}</div>
                <div style="font-weight:600; font-size:14px;">Устройств пока нет</div>
                <p class="muted" style="font-size:12px;">
                    Нажмите «Подключить в INCY» или «Подключить в Happ» выше, чтобы привязать устройство
                </p>
            </div>
        `
        : `<div class="list-group">${devices.map((dev, idx) => {
            const label = dev.device_name || dev.platform || "Устройство";
            const rawHwid = String(dev.hwid || "");
            const shortHwid = rawHwid.length > 14 ? `${rawHwid.slice(0, 6)}…${rawHwid.slice(-4)}` : rawHwid;
            const osText = [dev.platform, dev.os_version].filter(Boolean).join(" ");
            const meta = [osText, dev.app_version].filter(Boolean).join(" · ");
            const isDesktop = /win|mac|linux|desktop|amd64|x86_64/i.test(`${label} ${meta}`);
            const devIcon = isDesktop ? _ICONS.desktop : _ICONS.phone;
            const isStd = Boolean(stdActive && dev.is_std_assigned);
            const isBi = Boolean(wiActive && dev.is_bi_assigned);

            const leftMeta = meta || shortHwid;
            const activity = _getDeviceActivityInfo(dev, nowMs);
            const trafficHtml = renderDeviceTrafficHtml(dev, {
                hasStd: stdActive,
                hasBi: wiActive,
                indented: true,
            });

            let stdRowHtml = "";
            if (needStdToggles) {
                const stdInputId = `devStdSwitch_${idx}`;
                stdRowHtml = `
                    <label class="device-bi-bar" for="${stdInputId}">
                        <span style="color:${isStd ? "var(--text-primary)" : "var(--text-secondary)"};">
                            Стандарт
                        </span>
                        <span class="slot-switch-wrap">
                            <span class="slot-state-text ${isStd ? "is-on-std" : ""}">${isStd ? "Вкл" : "Выкл"}</span>
                            <span class="switch">
                                <input id="${stdInputId}" type="checkbox" data-std-toggle="${escapeHtml(dev.hwid)}" data-name="${escapeHtml(label)}" aria-label="Слот «Стандарт» для ${escapeHtml(label)}" ${isStd ? "checked" : ""}>
                                <span class="switch-track"></span>
                            </span>
                        </span>
                    </label>
                `;
            }

            let biRowHtml = "";
            if (needBiToggles) {
                const biInputId = `devBiSwitch_${idx}`;
                biRowHtml = `
                    <label class="device-bi-bar" for="${biInputId}">
                        <span style="color:${isBi ? "var(--text-primary)" : "var(--text-secondary)"};">
                            Белый интернет
                        </span>
                        <span class="slot-switch-wrap">
                            <span class="slot-state-text ${isBi ? "is-on-wi" : ""}">${isBi ? "Вкл" : "Выкл"}</span>
                            <span class="switch switch-wi">
                                <input id="${biInputId}" type="checkbox" data-bi-toggle="${escapeHtml(dev.hwid)}" data-name="${escapeHtml(label)}" aria-label="Слот «Белый интернет» для ${escapeHtml(label)}" ${isBi ? "checked" : ""}>
                                <span class="switch-track"></span>
                            </span>
                        </span>
                    </label>
                `;
            }

            return `
                <div class="device-item">
                    <div class="device-top">
                        <div class="device-info">
                            <div class="device-icon-box ${isBi && needBiToggles ? "is-bi" : ""}">${devIcon}</div>
                            <div class="device-info-body">
                                <div class="device-name-row">
                                    <div class="device-name">${escapeHtml(label)}</div>
                                    ${activity.relShort ? `<span class="device-seen"${activity.exact ? ` title="${escapeHtml(`Последняя активность: ${activity.exact}`)}"` : ""}>${escapeHtml(activity.relShort)}</span>` : ""}
                                </div>
                                <div class="device-meta">${escapeHtml(leftMeta)}</div>
                            </div>
                        </div>
                        <button type="button" class="btn btn-icon btn-danger" data-del="${escapeHtml(dev.hwid)}" data-name="${escapeHtml(label)}" aria-label="Удалить ${escapeHtml(label)}" title="Удалить">${_ICONS.trash}</button>
                    </div>
                    ${trafficHtml}
                    ${stdRowHtml}
                    ${biRowHtml}
                </div>
            `;
        }).join("")}</div>`;

    const bothActive = Boolean(stdActive && wiActive);
    const singleTariffLimit = stdActive ? stdLimit : (wiActive ? wiLimit : 0);
    const singleAssignedCount = stdActive ? stdAssignedCount : (wiActive ? biAssignedCount : 0);
    let slotMetaText = "";
    if (!hasActiveSubs) {
        slotMetaText = `Привязано: ${devices.length}`;
    } else if (bothActive) {
        slotMetaText = `Слоты: Стандарт ${stdAssignedCount}/${stdLimit} · Белый интернет ${biAssignedCount}/${wiLimit}`;
    } else if (devices.length > singleTariffLimit || singleAssignedCount < devices.length) {
        slotMetaText = `Активно ${singleAssignedCount} из ${singleTariffLimit} · привязано ${devices.length}`;
    } else {
        slotMetaText = `Слоты: ${devices.length} из ${singleTariffLimit}`;
    }

    return `
        <section class="section-block">
            <div class="devices-head-block">
                <div class="devices-head-top">
                    <h2 class="section-title">Устройства</h2>
                    <div style="display:flex; align-items:center; gap:4px; flex-shrink:0;">
                        <button type="button" class="btn-ghost-action" id="refreshDevicesBtn" aria-label="Обновить список устройств">${_ICONS.refresh} Обновить</button>
                        ${devices.length > 1 ? `<button type="button" class="btn-ghost-action is-danger" id="resetAllDevicesBtn">Отвязать все</button>` : ""}
                    </div>
                </div>
                <div class="devices-sub-meta tabular">${slotMetaText}</div>
            </div>
            ${isLimitReached && !(needStdToggles || needBiToggles) ? `
                <div class="notice-box notice-warn" style="margin:0;">
                    <span>${bothActive
                        ? "Все слоты по обоим тарифам заняты: удалите устройство, чтобы подключить новое."
                        : `Все слоты (${devices.length} из ${singleTariffLimit}) заняты: удалите устройство, чтобы подключить новое.`}</span>
                </div>
            ` : ""}
            ${(needStdToggles || needBiToggles) ? `
                <p class="devices-refresh-note">После смены слота потяните список вниз в INCY или Happ</p>
            ` : ""}
            ${rowsHtml}
        </section>
    `;
}

function _bindDevicesEvents(container, d, reload) {
    const devices = [...(d?.devices || [])].sort((a, b) => (a.id || 0) - (b.id || 0));

    container.querySelectorAll("[data-del]").forEach((btn) => {
        btn.addEventListener("click", () => {
            const hwid = btn.dataset.del;
            const dev = devices.find((item) => item.hwid === hwid) || null;
            const devName = btn.dataset.name || "это устройство";
            const nowMs = _serverNowMs();
            const act = _getDeviceActivityInfo(dev, nowMs);
            const osText = dev ? [dev.platform, dev.os_version].filter(Boolean).join(" ") : "";
            const detailParts = [
                osText,
                act.relShort ? `последняя активность: ${act.relShort}` : "",
            ].filter(Boolean);
            const message = detailParts.length
                ? `«${devName}» потеряет доступ к подключению. Вы сможете добавить его снова позже.\n\n${detailParts.join(" · ")}`
                : `«${devName}» потеряет доступ к подключению. Вы сможете добавить его снова позже.`;
            showConfirmModal({
                title: "Удалить устройство?",
                message,
                confirmText: "Удалить",
                cancelText: "Отмена",
                isDestructive: true,
                onConfirm: async () => {
                    btn.disabled = true;
                    try {
                        await api.deleteDevice(hwid);
                        showToast("Устройство удалено");
                        await reload();
                    } catch (err) {
                        throw new Error((err && err.message) || "Не удалось удалить устройство");
                    } finally {
                        btn.disabled = false;
                    }
                },
            });
        });
    });

    const refreshBtn = container.querySelector("#refreshDevicesBtn");
    if (refreshBtn) {
        let refreshInFlight = false;
        refreshBtn.addEventListener("click", async () => {
            if (refreshInFlight) return;
            refreshInFlight = true;
            refreshBtn.disabled = true;
            refreshBtn.setAttribute("aria-busy", "true");
            try {
                await reload();
            } finally {
                refreshInFlight = false;
                refreshBtn.disabled = false;
                refreshBtn.removeAttribute("aria-busy");
            }
        });
    }

    const resetBtn = container.querySelector("#resetAllDevicesBtn");
    if (resetBtn) {
        resetBtn.addEventListener("click", () => {
            const devCount = container.querySelectorAll("[data-del]").length;
            showConfirmModal({
                title: "Сбросить все устройства?",
                message: `Все привязанные устройства (${devCount} шт.) потеряют доступ к подключению. Слоты станут свободными.`,
                confirmText: "Сбросить все",
                cancelText: "Отмена",
                isDestructive: true,
                onConfirm: async () => {
                    resetBtn.disabled = true;
                    try {
                        await api.resetAllDevices();
                        showToast("Все устройства отвязаны");
                        await reload();
                    } catch (err) {
                        throw new Error((err && err.message) || "Не удалось сбросить устройства");
                    } finally {
                        resetBtn.disabled = false;
                    }
                },
            });
        });
    }

    const stdLimit = Number((d?.standard && d.standard.device_limit) || 2);
    const wiLimit = Number((d?.wi && d.wi.device_limit) || 1);
    const activeStdDevices = devices.filter((dev) => dev.is_std_assigned);
    const activeBiDevices = devices.filter((dev) => dev.is_bi_assigned);

    const bindSlotToggle = ({
        selector,
        dataAttr,
        slotTitle,
        slotLimit,
        activeDevices,
        applyFn,
        chipClass,
    }) => {
        let inFlight = false;
        container.querySelectorAll(selector).forEach((chk) => {
            chk.addEventListener("change", async () => {
                if (inFlight) {
                    chk.checked = !chk.checked;
                    return;
                }
                const hwid = chk.dataset[dataAttr];
                const wantEnable = chk.checked;
                const targetDev = devices.find((dev) => dev.hwid === hwid) || { hwid, device_name: chk.dataset.name };

                if (wantEnable && activeDevices.length >= slotLimit) {
                    chk.checked = false;
                    if (activeDevices.length === 1) {
                        const fromDev = activeDevices[0];
                        const fromLabel = fromDev.device_name || fromDev.platform || "текущего устройства";
                        const toLabel = targetDev.device_name || targetDev.platform || "это устройство";
                        showConfirmModal({
                            title: `Перенести «${slotTitle}»?`,
                            message: `Слот занят устройством «${fromLabel}». Перенести «${slotTitle}» на «${toLabel}»?`,
                            confirmText: "Перенести слот",
                            cancelText: "Отмена",
                            onConfirm: async () => {
                                inFlight = true;
                                chk.disabled = true;
                                chk.setAttribute("aria-busy", "true");
                                try {
                                    await applyFn(hwid, 10, fromDev.hwid);
                                    showToast("Слот перенесён. Обновите список в приложении");
                                    await reload();
                                } catch (err) {
                                    throw new Error((err && err.message) || "Не удалось перенести слот");
                                } finally {
                                    inFlight = false;
                                    chk.disabled = false;
                                    chk.removeAttribute("aria-busy");
                                }
                            },
                        });
                        return;
                    }
                    _openSlotReplaceModal(slotTitle, targetDev, activeDevices, applyFn, reload, chipClass, _serverNowMs());
                    return;
                }

                inFlight = true;
                chk.disabled = true;
                chk.setAttribute("aria-busy", "true");
                try {
                    await applyFn(hwid, wantEnable ? 10 : -1);
                    showToast(
                        wantEnable
                            ? `${slotTitle} включён. Обновите список в приложении`
                            : `${slotTitle} отключён на устройстве`
                    );
                    await reload();
                } catch (err) {
                    chk.checked = !wantEnable;
                    showToast(err.message || "Не удалось изменить статус слота", "error");
                } finally {
                    inFlight = false;
                    chk.disabled = false;
                    chk.removeAttribute("aria-busy");
                }
            });
        });
    };

    bindSlotToggle({
        selector: "[data-std-toggle]",
        dataAttr: "stdToggle",
        slotTitle: "Стандарт",
        slotLimit: stdLimit,
        activeDevices: activeStdDevices,
        applyFn: (hwid, prio, rep) => api.setDeviceStdPriority(hwid, prio, rep),
        chipClass: "chip-muted",
    });
    bindSlotToggle({
        selector: "[data-bi-toggle]",
        dataAttr: "biToggle",
        slotTitle: "Белый интернет",
        slotLimit: wiLimit,
        activeDevices: activeBiDevices,
        applyFn: (hwid, prio, rep) => api.setDevicePriority(hwid, prio, rep),
        chipClass: "chip-wi",
    });
}

function _renderMoreTab(body, d, reload, root) {
    const ref = d.referrals || {};
    const bal = d.balance || { real: 0, bonus: 0, total: 0 };
    const minActive = ref.active_min_topup_rub || 67;
    const shareText = `Держи приглашение: скидка ${ref.welcome_discount_pct ?? 25}% на первый заказ`;
    const shareUrl = `https://t.me/share/url?url=${encodeURIComponent(ref.link || "")}&text=${encodeURIComponent(shareText)}`;
    const sup = d.support || {};
    const invitedUsers = ref.invited_users || [];
    const leaderboard = ref.leaderboard || [];

    const _formatFriendsCount = (n) => {
        const rem10 = n % 10;
        const rem100 = n % 100;
        if (rem10 === 1 && rem100 !== 11) return `${n} активный друг`;
        if (rem10 >= 2 && rem10 <= 4 && (rem100 < 10 || rem100 >= 20)) return `${n} активных друга`;
        return `${n} активных друзей`;
    };

    body.innerHTML = `
        <section class="hero-title-group">
            <h1 class="hero-headline-lg">Ещё</h1>
            <p class="hero-sub">Помощь, инструкции и рефералы</p>
        </section>

        ${renderNyEventBannerHtml(d.ny_event)}

        <section class="section-block">
            <div class="section-head">
                <h2 class="section-title">Помощь и инструкции</h2>
            </div>
            <div class="list-group">
                <button id="openGuidesFromMoreBtn" type="button" class="settings-row">
                    <span class="settings-left">${_ICONS.book}<span>Пошаговая инструкция и видео</span></span>
                    <span style="display:inline-flex; color:var(--text-muted);">${_ICONS.chevronRight}</span>
                </button>
                <button id="openServersStatusBtn" type="button" class="settings-row">
                    <span class="settings-left">${_ICONS.activity || _ICONS.globe || _ICONS.file}<span>Статус серверов</span></span>
                    <span style="display:inline-flex; color:var(--text-muted);">${_ICONS.chevronRight}</span>
                </button>
                ${sup.support_url ? `
                    <button id="supportContactBtn" type="button" class="settings-row">
                        <span class="settings-left">${_ICONS.message}<span>Написать в поддержку</span></span>
                        <span style="display:inline-flex; color:var(--text-muted);">${_ICONS.chevronRight}</span>
                    </button>
                ` : ""}
                ${sup.tg_proxy_url ? `
                    <button id="tgProxyBtn" type="button" class="settings-row">
                        <span class="settings-left">${_ICONS.send}<span>Доступ к Telegram</span></span>
                        <span style="display:inline-flex; color:var(--text-muted);">${_ICONS.chevronRight}</span>
                    </button>
                ` : ""}
            </div>
        </section>

        <section class="stats-strip">
            <div class="stat-box"><div class="stat-val">${ref.invited_count ?? 0}</div><div class="stat-lbl">Приглашено</div></div>
            <div class="stat-box"><div class="stat-val">${ref.active_count ?? 0}</div><div class="stat-lbl">Активных</div></div>
            <div class="stat-box"><div class="stat-val">${ref.rate_pct ?? 15}%</div><div class="stat-lbl">Ваш %</div></div>
            <div class="stat-box stat-lead"><div class="stat-val">${ref.total_earned_rub ?? 0} ₽</div><div class="stat-lbl">Заработано</div></div>
        </section>

        <section class="card">
            <div class="row">
                <h2 class="card-title">Приглашения и бонусы</h2>
                <span class="chip chip-ok">${escapeHtml(ref.tier_name || "Standard")}</span>
            </div>
            ${ref.invited_by ? `
                <div class="muted" style="font-size:12px;">Вас пригласил: <strong style="color:var(--text-primary);">${escapeHtml(ref.invited_by)}</strong></div>
            ` : ""}
            <p class="muted">
                Друг получает скидку <b>${ref.welcome_discount_pct ?? 25}%</b> на первый заказ.
                Реферал считается активным после суммарных оплат от <b>${minActive} ₽</b>.
                Бонусами можно оплатить до 100% любого заказа.
            </p>
            ${Array.isArray(ref.tiers) && ref.tiers.length ? `
                <div class="ref-tiers-line" aria-label="Уровни партнёрской программы">
                    ${ref.tiers.map((t) => {
                        const isCur = t.name === ref.tier_name;
                        const reqLbl = t.min_active > 0 ? ` от ${t.min_active}` : "";
                        return `<span class="ref-tier-item ${isCur ? "is-current" : ""}">${escapeHtml(t.name)} ${t.rate_pct}%${reqLbl}</span>`;
                    }).join(`<span class="ref-tier-sep" aria-hidden="true">·</span>`)}
                </div>
            ` : ""}
            ${ref.needed_for_next ? `
                <div class="notice-box">
                    <span>До уровня <b>${escapeHtml(ref.next_tier_name)}</b> (${ref.next_rate_pct}%): ещё ${_formatFriendsCount(ref.needed_for_next)}</span>
                </div>
            ` : ""}
            <button id="refLinkBox" type="button" class="sub-url-box clickable" style="width:100%; text-align:left;" aria-label="Скопировать реферальную ссылку">${escapeHtml(ref.link || "")}</button>
            <div class="connect-pair">
                <button id="shareRefBtn" type="button" class="btn btn-primary">${_ICONS.share} Пригласить</button>
                <button id="copyRefBtn" type="button" class="btn">${_ICONS.copy} Копировать</button>
            </div>
            ${invitedUsers.length ? `
                <details id="moreRefInvitedDetails" class="guide-details ref-disclosure">
                    <summary class="guide-summary">
                        <span>Приглашённые пользователи (${ref.invited_count ?? invitedUsers.length})</span>
                        <span class="disclosure-pill"><span>Показать</span>${_ICONS.chevronDown}</span>
                    </summary>
                    <div class="guide-body">
                        ${invitedUsers.map((u) => {
                            const earned = Number(u.earned_rub || 0);
                            const paid = Number(u.paid_rub || 0);
                            const statusSub = u.is_active
                                ? (earned > 0 ? `+${earned} ₽ бонусов` : "Активен")
                                : (paid > 0 ? `Оплачено ${paid} из ${minActive} ₽` : "Ожидает оплаты");
                            return `
                                <div class="ref-list-row">
                                    <div class="row">
                                        <span style="font-size:13px; font-weight:500;">${escapeHtml(u.label)}</span>
                                        <span class="chip ${u.is_active ? "chip-ok" : "chip-muted"}">${u.is_active ? (earned > 0 ? `+${earned} ₽` : "Активен") : "Ожидает"}</span>
                                    </div>
                                    <div class="muted" style="font-size:12px;">${safeFormatDate(u.created_at) || "—"} · ${escapeHtml(statusSub)}</div>
                                </div>
                            `;
                        }).join("")}
                    </div>
                </details>
            ` : ""}
            ${leaderboard.length ? `
                <details id="moreRefLeaderboardDetails" class="guide-details ref-disclosure">
                    <summary class="guide-summary">
                        <span>Рейтинг лидеров ${ref.user_rank ? `(Ваше место: #${ref.user_rank})` : ""}</span>
                        <span class="disclosure-pill"><span>Показать</span>${_ICONS.chevronDown}</span>
                    </summary>
                    <div class="guide-body">
                        ${leaderboard.map((item, idx) => {
                            const rankLabel = `#${item.rank || idx + 1}`;
                            return `
                                <div class="ref-list-row ${item.is_you ? "is-current-user" : ""}">
                                    <div class="row">
                                        <span style="font-size:13px; font-weight:500;">
                                            <span class="mono muted">${rankLabel}</span> ${escapeHtml(item.label)}
                                            ${item.is_you ? `<span class="chip chip-standard" style="font-size:12px; padding:2px 8px; margin-left:4px;">Вы</span>` : ""}
                                        </span>
                                        <span class="muted" style="font-size:12px;">${item.count} активных</span>
                                    </div>
                                </div>
                            `;
                        }).join("")}
                        ${ref.user_rank && !leaderboard.some((l) => l.is_you) ? `
                            <div class="notice-box" style="margin-top:4px;">
                                <span>Ваше место в рейтинге: <b>#${ref.user_rank}</b> (${ref.active_count ?? 0} активных)</span>
                            </div>
                        ` : ""}
                    </div>
                </details>
            ` : ""}
        </section>

        ${(sup.tos_url || sup.privacy_url) ? `
            <section class="section-block">
                <div class="section-head">
                    <h2 class="section-title">Документы</h2>
                </div>
                <div class="list-group">
                    ${sup.tos_url ? `
                        <button id="tosLinkBtn" type="button" class="settings-row">
                            <span class="settings-left">${_ICONS.file}<span>Пользовательское соглашение</span></span>
                            <span style="display:inline-flex; color:var(--text-muted);">${_ICONS.chevronRight}</span>
                        </button>
                    ` : ""}
                    ${sup.privacy_url ? `
                        <button id="privacyLinkBtn" type="button" class="settings-row">
                            <span class="settings-left">${_ICONS.file}<span>Политика конфиденциальности</span></span>
                            <span style="display:inline-flex; color:var(--text-muted);">${_ICONS.chevronRight}</span>
                        </button>
                    ` : ""}
                </div>
            </section>
        ` : ""}
    `;

    body.querySelector("#openGuidesFromMoreBtn")?.addEventListener("click", () => {
        _state.guidesReturnTab = "more";
        _state.guidesReturnScrollY = window.scrollY;
        _state.tab = "guides";
        _render(document.getElementById("appRoot") || root, { preserveScroll: false, remount: true });
        window.scrollTo(0, 0);
    });
    body.querySelector("#openServersStatusBtn")?.addEventListener("click", () => _openServersStatusModal());
    body.querySelector("#shareRefBtn").addEventListener("click", () => openExternalLink(shareUrl));
    body.querySelector("#copyRefBtn").addEventListener("click", () => copyText(ref.link, "Ссылка скопирована"));
    body.querySelector("#refLinkBox")?.addEventListener("click", () => copyText(ref.link, "Ссылка скопирована"));
    const supBtn = body.querySelector("#supportContactBtn");
    if (supBtn && sup.support_url) supBtn.addEventListener("click", () => openExternalLink(sup.support_url));
    const tgProxyBtn = body.querySelector("#tgProxyBtn");
    if (tgProxyBtn && sup.tg_proxy_url) tgProxyBtn.addEventListener("click", () => openExternalLink(sup.tg_proxy_url));
    const tosBtn = body.querySelector("#tosLinkBtn");
    if (tosBtn && sup.tos_url) tosBtn.addEventListener("click", () => openExternalLink(sup.tos_url));
    const privBtn = body.querySelector("#privacyLinkBtn");
    if (privBtn && sup.privacy_url) privBtn.addEventListener("click", () => openExternalLink(sup.privacy_url));
    bindNyEventBanner(body, _makeNyModalOptions(d, reload, root));
}

function _openServersStatusModal() {
    const wrap = document.createElement("div");
    wrap.style.display = "flex";
    wrap.style.flexDirection = "column";
    wrap.style.gap = "12px";

    const _chipClass = (state) => {
        if (state === "ok") return "chip-ok";
        if (state === "down") return "chip-err";
        if (state === "checking" || state === "partial") return "chip-warn";
        return "chip-muted";
    };

    const _renderBody = (data) => {
        const items = Array.isArray(data?.items) ? data.items : [];
        const updatedText = data?.updated_at ? `Обновлено ${formatRelativeTime(data.updated_at)}` : "";
        wrap.innerHTML = `
            <div class="notice-box">
                <span>${escapeHtml(data?.summary || "Статус серверов")}</span>
            </div>
            <div class="list-group">
                ${items.length ? items.map((it) => `
                    <div class="settings-row" style="cursor:default;">
                        <span class="settings-left"><span>${escapeHtml(it.flag || "")}</span><span>${escapeHtml(it.name || "Локация")}</span></span>
                        <span class="chip ${_chipClass(it.state)}">${escapeHtml(it.label || "")}</span>
                    </div>
                `).join("") : `<div class="settings-row" style="cursor:default;"><span class="muted">Список локаций пока пуст</span></div>`}
            </div>
            ${updatedText ? `<div class="muted" style="font-size:12px;">${escapeHtml(updatedText)}</div>` : ""}
            <button id="refreshServersStatusBtn" type="button" class="btn btn-primary" style="width:100%;">Обновить</button>
        `;
        wrap.querySelector("#refreshServersStatusBtn")?.addEventListener("click", () => _load(true));
    };

    const _load = async (refresh = false) => {
        const btn = wrap.querySelector("#refreshServersStatusBtn");
        if (btn) {
            btn.disabled = true;
            btn.textContent = "Обновляю...";
        } else {
            wrap.innerHTML = `<div class="muted" style="font-size:13px;">Загрузка статуса...</div>`;
        }
        try {
            const data = await api.getServersStatus(refresh);
            _renderBody(data);
        } catch (err) {
            wrap.innerHTML = `
                <div class="notice-box"><span>${escapeHtml(err?.message || "Не удалось загрузить статус")}</span></div>
                <button id="refreshServersStatusBtn" type="button" class="btn btn-primary" style="width:100%;">Повторить</button>
            `;
            wrap.querySelector("#refreshServersStatusBtn")?.addEventListener("click", () => _load(true));
        }
    };

    openModal("Статус серверов", wrap);
    void _load(false);
}

function _resolveNextAutoRenew(d) {
    const candidates = [];
    const nowMs = _serverNowMs();
    const std = d.standard || {};
    const { isStdGrace } = _getStdGraceInfo(d, std);
    if (std.active && !isStdGrace && std.auto_renew_enabled && std.expires_at && !isPermanentIso(std.expires_at)) {
        const ms = Date.parse(std.expires_at);
        const amt = Number(std.autorenew_price_rub || 0);
        if (Number.isFinite(ms) && ms > nowMs && amt > 0) {
            candidates.push({ ms, date: safeFormatDate(std.expires_at), amountRub: amt });
        }
    }
    const wi = d.wi || {};
    if (_wiHasActivePeriod(wi) && wi.auto_renew_enabled && wi.expires_at) {
        const ms = Date.parse(wi.expires_at);
        const amt = Number(wi.autorenew_price_rub || 0);
        if (Number.isFinite(ms) && ms > nowMs && amt > 0) {
            candidates.push({ ms, date: safeFormatDate(wi.expires_at), amountRub: amt });
        }
    }
    if (!candidates.length) return null;
    candidates.sort((a, b) => a.ms - b.ms);
    return candidates[0];
}

function _historyMatchesFilter(op, filterId) {
    if (!filterId || filterId === "all") return true;
    const amt = Number(op.amount_rub ?? op.amount ?? 0);
    const type = String(op.type || "");
    const bucket = String(op.bucket || "");
    if (filterId === "bonus") return bucket === "bonus" && amt > 0;
    if (filterId === "topup") return (type === "payment_credit" || amt > 0) && bucket !== "bonus";
    if (filterId === "debit") return amt < 0 || type === "purchase_debit" || type === "refund_debit";
    return true;
}

function _renderProfileTab(body, d, reload, onBack, root) {
    const bal = d.balance || { real: 0, bonus: 0, total: 0, debt: 0 };
    const balTotal = Math.max(0, Number(bal.total || 0));
    const balDebt = Math.max(0, Number(bal.debt || 0));
    const payDisabled = Boolean(d.financial_hold || d.payments_maintenance);
    const topupBlocked = Boolean(d.topup_blocked);
    const topupDisabled = Boolean(payDisabled || topupBlocked);
    const minTopup = (d.pricing && d.pricing.min_topup_rub) || 39;
    const items = d.history || [];
    const meta = _getProfileMeta();
    const profileInfo = d.user_profile || {};
    const ref = d.referrals || {};
    const nyEv = d.ny_event || null;

    const joinedSince = formatGenitiveMonthYear(profileInfo.created_at);
    const totalTrafficBytes = Math.max(0, Number(profileInfo.total_traffic_bytes || 0));
    const totalTrafficStr = formatTrafficGb(totalTrafficBytes);
    const monthTrafficBytes = Math.max(0, Number(profileInfo.monthly_traffic_bytes || 0));
    const monthTrafficSub = monthTrafficBytes > 0
        ? `${formatTrafficGb(monthTrafficBytes)} за этот месяц`
        : (totalTrafficBytes > 0 ? "0 ГБ за этот месяц" : "Появится после подключения");

    const nextRenew = _resolveNextAutoRenew(d);
    let renewVal = "Не активно";
    let renewSub = "Включается в разделе Тарифы";
    let renewSubCls = "";
    if (nextRenew) {
        renewVal = `${nextRenew.amountRub}&nbsp;₽`;
        const diff = balDebt + nextRenew.amountRub - balTotal;
        if (diff <= 0) {
            renewSub = `${nextRenew.date}, баланса хватает`;
            renewSubCls = "is-ok";
        } else {
            renewSub = `${nextRenew.date}, не хватает ${diff}&nbsp;₽`;
            renewSubCls = "is-warn";
        }
    }

    const isNyEventActive = Boolean(nyEv && nyEv.enabled);
    const hasPostEventGiftLink = Boolean(nyEv && !nyEv.enabled && nyEv.gift_link && !nyEv.gift_claimed);
    const showNyProfileCard = Boolean(
        (isNyEventActive && nyEv.qualified && (nyEv.box_opened || nyEv.gift_link))
        || hasPostEventGiftLink
    );
    const nyEndLabel = escapeHtml((nyEv && nyEv.end_label) || "По 1 января");
    const nyOpenLabel = nyEv && nyEv.has_year_recap
        ? `Итоги ${Number(nyEv.event_year || 2026)}`
        : `Подарок ${Number((nyEv && nyEv.event_year) || 2026)}`;
    const nyProfileCardHtml = showNyProfileCard ? (
        hasPostEventGiftLink ? `
            <section class="profile-event-card">
                <div class="row">
                    <span style="font-weight:600;">Гостевой пропуск для друга</span>
                    <span class="chip chip-ok">Активен</span>
                </div>
                <p class="meta-text">Пропуск на ${Number(nyEv.friend_pass_days || 7)} дней для нового участника${nyEv.gift_expires_at ? ` · до ${escapeHtml(safeFormatDate(nyEv.gift_expires_at))}` : ""}</p>
                <button type="button" id="profileCopyGiftBtn" class="btn btn-secondary btn-sm" style="width:100%;">${_ICONS.copy} Скопировать ссылку другу</button>
            </section>
        ` : `
            <section class="profile-event-card">
                <div class="row">
                    <span style="font-weight:600;">Новогодний подарок ${Number(nyEv.event_year || 2026)}</span>
                    ${nyEv.box_opened && nyEv.box_prize
                        ? `<span class="chip chip-ok">+${Number(nyEv.box_prize.rub)}&nbsp;₽</span>`
                        : `<span class="chip ny-chip-ruby">${nyEndLabel}</span>`}
                </div>
                ${nyEv.gift_claimed ? `
                    <p class="meta-text">Гостевой пропуск на ${Number(nyEv.friend_pass_days || 7)} дней активирован другом</p>
                    <button type="button" id="profileOpenWrappedBtn" class="btn btn-secondary btn-sm" style="width:100%;">${nyOpenLabel}</button>
                ` : nyEv.gift_link ? `
                    <p class="meta-text">Гостевой пропуск для друга на ${Number(nyEv.friend_pass_days || 7)} дней готов к отправке</p>
                    <div class="connect-pair">
                        <button type="button" id="profileCopyGiftBtn" class="btn btn-secondary btn-sm">${_ICONS.copy} Ссылка другу</button>
                        <button type="button" id="profileOpenWrappedBtn" class="btn btn-ghost btn-sm">${nyOpenLabel}</button>
                    </div>
                ` : `
                    <p class="meta-text">Доступен 1 бесплатный пропуск на ${Number(nyEv.friend_pass_days || 7)} дней для друга</p>
                    <div class="connect-pair">
                        <button type="button" id="profileCreateGiftBtn" class="btn btn-secondary btn-sm">Создать пропуск</button>
                        <button type="button" id="profileOpenWrappedBtn" class="btn btn-ghost btn-sm">${nyOpenLabel}</button>
                    </div>
                `}
            </section>
        `
    ) : "";

    const filterDefs = [
        { id: "all", label: "Все" },
        { id: "topup", label: "Пополнения" },
        { id: "debit", label: "Списания" },
        { id: "bonus", label: "Бонусы" },
    ];
    const filterRowHtml = items.length ? `
        <div id="historyFilterRow" class="history-filter-row" role="group" aria-label="Фильтр операций">
            ${filterDefs.map((f) => `
                <button type="button" class="history-filter-chip ${_state.historyFilter === f.id ? "active" : ""}" data-hfilter="${f.id}">${f.label}</button>
            `).join("")}
        </div>
    ` : "";

    body.innerHTML = `
        <div class="detail-header-nav">
            <button id="profileBackBtn" type="button" class="btn btn-sm btn-ghost">← Назад</button>
            <span class="detail-sticky-meta">Профиль и баланс</span>
        </div>

        <section class="hero-title-group">
            <div class="profile-hero-row">
                <span id="profileLargeAvatar" class="avatar-circle avatar-lg">${_renderAvatarInner(meta)}</span>
                <div class="profile-name-col">
                    <h1 class="hero-headline-lg">${escapeHtml(meta.displayName)}</h1>
                    ${(meta.username || meta.userId) ? `
                        <button type="button" id="profileCopyIdBtn" class="mono-badge-btn" aria-label="${meta.userId ? `Скопировать ID ${escapeHtml(meta.userId)}` : "Профиль"}">
                            ${meta.username ? `<span>${escapeHtml(meta.username)}</span>` : ""}
                            ${meta.userId ? `<span>ID&nbsp;${escapeHtml(meta.userId)}</span>` : ""}
                            ${meta.userId ? _ICONS.copy : ""}
                        </button>
                    ` : ""}
                    ${joinedSince ? `<span class="profile-since">В Just1k с ${escapeHtml(joinedSince)}</span>` : ""}
                </div>
            </div>
        </section>

        ${d.financial_hold ? `
            <div class="notice-box notice-warn">
                <span style="display:flex; align-items:center; gap:8px;">${_ICONS.alert}<span>Оплата временно ограничена — профиль на проверке. Напишите в поддержку.</span></span>
            </div>
        ` : (d.payments_maintenance ? `
            <div class="notice-box notice-warn">
                <span style="display:flex; align-items:center; gap:8px;">${_ICONS.wrench}<span>Идут техработы — оплата временно на паузе. Активные подписки работают как обычно.</span></span>
            </div>
        ` : "")}

        ${topupBlocked && !d.financial_hold ? `
            <div class="notice-box notice-warn notice-compact">
                <span style="display:flex; align-items:center; gap:8px;">${_ICONS.alert}<span>Новые пополнения временно ограничены. Напишите в поддержку.</span></span>
            </div>
        ` : ""}

        ${balDebt > 0 ? `
            <div class="notice-box notice-warn" style="flex-wrap:wrap;">
                <span>На счёте задолженность ${balDebt} ₽ — оформление тарифов приостановлено до погашения</span>
                <button type="button" id="profilePayDebtBtn" class="btn btn-sm" ${topupDisabled ? "disabled" : ""}>Погасить ${balDebt} ₽</button>
            </div>
        ` : ""}

        <section class="balance-card">
            <div>
                <div class="muted" style="font-size:12px;">Баланс аккаунта</div>
                <div class="balance-value" style="white-space:nowrap;">${balTotal}&nbsp;₽</div>
                <div class="balance-sub">Основной: <span style="white-space:nowrap;">${bal.real}&nbsp;₽</span> · Бонусы: <span style="white-space:nowrap;">${bal.bonus}&nbsp;₽</span></div>
                ${balDebt > 0 ? `<div class="balance-sub" style="color:var(--accent-red); margin-top:2px;">Задолженность: <span style="white-space:nowrap;">${balDebt}&nbsp;₽</span></div>` : ""}
            </div>
            <button id="profileTopupBtn" type="button" class="btn btn-primary btn-sm" ${topupDisabled ? "disabled" : ""}>${_ICONS.plus} Пополнить</button>
        </section>

        ${ref.welcome_discount_eligible ? `
            <div class="profile-welcome-strip">
                <span>Скидка ${Number(ref.welcome_discount_pct ?? 25)}% на первый заказ активна</span>
                <button type="button" id="profileJumpTariffsBtn" class="btn btn-ghost btn-ghost-inline">Тарифы</button>
            </div>
        ` : ""}

        <section class="profile-summary-grid" aria-label="Сводка аккаунта">
            <div class="profile-summary-card">
                <span class="profile-summary-label">Трафик всего</span>
                <span class="profile-summary-val">${escapeHtml(totalTrafficStr)}</span>
                <span class="profile-summary-sub">${escapeHtml(monthTrafficSub)}</span>
            </div>
            <div class="profile-summary-card">
                <span class="profile-summary-label">Автопродление</span>
                <span class="profile-summary-val">${renewVal}</span>
                <span class="profile-summary-sub ${renewSubCls}">${renewSub}</span>
            </div>
        </section>

        ${nyProfileCardHtml}

        <section class="section-block">
            <div class="section-head">
                <h2 class="section-title">История операций</h2>
            </div>
            ${filterRowHtml}
            <div id="historyList"></div>
        </section>
    `;

    _bindAvatarImg(body.querySelector("#profileLargeAvatar"), meta.initial);

    body.querySelector("#profileBackBtn")?.addEventListener("click", () => {
        if (typeof onBack === "function") onBack();
    });
    body.querySelector("#profileCopyIdBtn")?.addEventListener("click", () => {
        if (meta.userId) copyText(String(meta.userId), `ID ${meta.userId} скопирован`);
    });
    body.querySelector("#profileJumpTariffsBtn")?.addEventListener("click", () => {
        _state.tab = "tariffs";
        _render(document.getElementById("appRoot") || root, { preserveScroll: false, remount: true });
        window.scrollTo(0, 0);
    });
    body.querySelector("#profileCopyGiftBtn")?.addEventListener("click", () => {
        if (nyEv && nyEv.gift_link) copyText(nyEv.gift_link, "Подарочная ссылка скопирована");
    });
    body.querySelector("#profileOpenWrappedBtn")?.addEventListener("click", () => {
        openNyEventModal(_makeNyModalOptions(d, reload, root));
    });
    const profileCreateGiftBtn = body.querySelector("#profileCreateGiftBtn");
    if (profileCreateGiftBtn) {
        profileCreateGiftBtn.addEventListener("click", async () => {
            profileCreateGiftBtn.disabled = true;
            try {
                const res = await api.createNyFriendPass();
                const targetEv = (_state.data && _state.data.ny_event) || nyEv;
                if (targetEv) {
                    targetEv.gift_token = res.gift_token;
                    targetEv.gift_link = res.gift_link;
                    targetEv.gift_claimed = Boolean(res.gift_claimed);
                }
                showToast("Пропуск для друга готов");
                if (_state.tab === "profile" && body.isConnected) {
                    _renderProfileTab(body, _state.data || d, reload, onBack, root);
                }
            } catch (err) {
                if (profileCreateGiftBtn.isConnected) profileCreateGiftBtn.disabled = false;
                showToast(err.message || "Не удалось создать приглашение", "error");
            }
        });
    }

    const openProfileTopup = (initialAmount = null) => {
        if (d.financial_hold) {
            showToast("Профиль на проверке, свяжитесь с поддержкой", "error");
            return;
        }
        if (d.payments_maintenance) {
            showToast("Идут техработы — оплата временно на паузе", "error");
            return;
        }
        if (topupBlocked) {
            showToast("Новые пополнения временно ограничены. Напишите в поддержку.", "error");
            return;
        }
        _openTopupModal(minTopup, reload, (tab) => { _state.tab = tab; }, initialAmount);
    };

    body.querySelector("#profileTopupBtn").addEventListener("click", () => {
        openProfileTopup();
    });

    body.querySelector("#profilePayDebtBtn")?.addEventListener("click", () => {
        openProfileTopup(Math.max(minTopup, balDebt));
    });

    const list = body.querySelector("#historyList");
    if (!items.length) {
        list.innerHTML = `<div class="card card-center" style="padding:20px 16px;"><span class="muted">Операций пока нет</span></div>`;
        return;
    }

    const renderHistory = () => {
        list.innerHTML = "";
        const filtered = items.filter((op) => _historyMatchesFilter(op, _state.historyFilter));
        if (!filtered.length) {
            list.innerHTML = `<div class="card card-center" style="padding:20px 16px;"><span class="muted">В этой категории операций пока нет</span></div>`;
            return;
        }

        const group = document.createElement("div");
        group.className = "list-group";

        const visibleLimit = _state.historyLimit || 5;
        const visibleItems = filtered.slice(0, visibleLimit);
        visibleItems.forEach((op) => {
            const row = document.createElement("div");
            row.className = "device-item";
            const amt = Number(op.amount_rub ?? op.amount ?? 0);
            const sign = amt > 0 ? "+" : "";
            const cls = amt > 0 ? "amount-pos" : amt < 0 ? "amount-err" : "amount-neg";
            const isBonus = String(op.bucket || "") === "bonus";
            const bucketLabel = isBonus ? "Бонусы" : "Основной";
            row.innerHTML = `
                <div class="history-row-head">
                    <span class="history-desc">${escapeHtml(op.description)}</span>
                    <span class="${cls} history-amount">${sign}${amt}&nbsp;₽</span>
                </div>
                <div class="history-meta-row">
                    <span class="device-meta">${safeFormatDate(op.created_at) || "—"}</span>
                    <span class="history-bucket-tag ${isBonus ? "is-bonus" : ""}">${bucketLabel}</span>
                </div>
            `;
            group.appendChild(row);
        });
        list.appendChild(group);

        if (filtered.length > visibleLimit) {
            const showMoreBtn = document.createElement("button");
            showMoreBtn.type = "button";
            showMoreBtn.className = "btn btn-secondary btn-sm";
            showMoreBtn.style.cssText = "margin-top:8px; width:100%;";
            showMoreBtn.textContent = `Показать ещё (осталось ${filtered.length - visibleLimit})`;
            showMoreBtn.addEventListener("click", () => {
                _state.historyLimit = visibleLimit + 10;
                renderHistory();
            });
            list.appendChild(showMoreBtn);
        } else if (filtered.length > 5 && visibleLimit > 5) {
            const collapseBtn = document.createElement("button");
            collapseBtn.type = "button";
            collapseBtn.className = "btn btn-sm";
            collapseBtn.style.cssText = "margin-top:8px; width:100%; color:var(--text-muted);";
            collapseBtn.textContent = "Свернуть список";
            collapseBtn.addEventListener("click", () => {
                _state.historyLimit = 5;
                renderHistory();
            });
            list.appendChild(collapseBtn);
        }
    };

    body.querySelectorAll("[data-hfilter]").forEach((btn) => {
        btn.addEventListener("click", () => {
            _state.historyFilter = btn.dataset.hfilter || "all";
            _state.historyLimit = 5;
            body.querySelectorAll("[data-hfilter]").forEach((el) => {
                el.classList.toggle("active", el.dataset.hfilter === _state.historyFilter);
            });
            renderHistory();
        });
    });

    renderHistory();
}
