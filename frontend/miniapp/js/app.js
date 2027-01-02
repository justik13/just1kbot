import { api, setOnInitDataExpired } from "./api.js?v=2.8.0";
import { closeNyEventModal, syncWinterTheme } from "./ny_event.js?v=2.8.0";
import { closeAllModals, escapeHtml, remountAppRoot, setCabinetNavVisible, setPageBackButton, showToast } from "./ui.js?v=2.8.0";
import {
    getCabinetTab,
    loadAndRenderUserCabinet,
    prefetchCabinetBalance,
    syncTopbarProfilePreview,
} from "./views/user_cabinet.js?v=2.8.0";

const _ADMIN_MODULE_LOADERS = {
    broadcasts: () => import("./views/admin_broadcasts.js?v=2.8.0"),
    finances: () => import("./views/admin_finances.js?v=2.8.0"),
    overview: () => import("./views/admin_overview.js?v=2.8.0"),
    users: () => import("./views/admin_users.js?v=2.8.0"),
    nodeDetail: () => import("./views/node_detail.js?v=2.8.0"),
    nodes: () => import("./views/nodes.js?v=2.8.0"),
    status: () => import("./views/admin_status.js?v=2.8.0"),
    subscriptionSettings: () => import("./views/subscription_settings.js?v=2.8.0"),
    userDetail: () => import("./views/user_detail.js?v=2.8.0"),
};
const _adminModuleCache = {};

function _loadAdminModule(key) {
    if (!_adminModuleCache[key]) {
        _adminModuleCache[key] = _ADMIN_MODULE_LOADERS[key]().catch((err) => {
            delete _adminModuleCache[key];
            throw err;
        });
    }
    return _adminModuleCache[key];
}

function _clearBroadcastPollTimerIfLoaded() {
    if (_adminModuleCache.broadcasts) {
        void _adminModuleCache.broadcasts
            .then((mod) => mod.clearBroadcastPollTimer?.())
            .catch(() => {});
    }
}

const _ADMIN_TABS = [
    { id: "overview", label: "Обзор" },
    { id: "nodes", label: "Ноды" },
    { id: "users", label: "Пользователи" },
    { id: "finances", label: "Финансы" },
    { id: "broadcasts", label: "Рассылки" },
    { id: "subscription", label: "Подписка" },
    { id: "status", label: "Статус нод" },
];
const _VALID_ADMIN_TABS = new Set(_ADMIN_TABS.map((t) => t.id));

let _tabSwitchSeq = 0;

function _parsePositiveInt(raw) {
    if (raw === null || raw === undefined || String(raw).trim() === "") return null;
    const n = Number(raw);
    return Number.isInteger(n) && n > 0 ? n : null;
}

function _resolveStartParam() {
    try {
        const tgStart = window.Telegram?.WebApp?.initDataUnsafe?.start_param;
        if (tgStart) return String(tgStart).trim().toLowerCase();
        const params = new URLSearchParams(window.location.search || "");
        const raw = params.get("tgWebAppStartParam") || params.get("startapp") || "";
        return String(raw).trim().toLowerCase();
    } catch {
        return "";
    }
}

function _parseDeepLink() {
    try {
        const params = new URLSearchParams(window.location.search || "");
        const mode = params.get("mode") || "";
        if (mode !== "admin") return null;
        const rawTab = params.get("tab") || "";
        const nodeIdRaw = params.get("node_id");
        const userIdRaw = params.get("user_id");
        const q = (params.get("q") || "").trim();
        const nodeId = _parsePositiveInt(nodeIdRaw);
        const userId = _parsePositiveInt(userIdRaw);
        let tab = _VALID_ADMIN_TABS.has(rawTab) ? rawTab : "";
        if (!tab) {
            if (nodeId != null) tab = "nodes";
            else if (userId != null) tab = "users";
            else if (q) tab = "users";
            else tab = "overview";
        }
        return { mode: "admin", tab, nodeId, userId, q };
    } catch {
        return null;
    }
}

function _applyDeepLink(target) {
    if (!target) return;
    appState.adminTab = target.tab || "overview";
    appState.selectedNodeId = target.nodeId ?? null;
    appState.selectedUserId = target.userId ?? null;
    if (target.q) {
        if (appState.adminTab === "finances") {
            appState.finQuery = target.q;
            appState.financesData = null;
            appState.financesLoadAttempted = false;
        } else {
            appState.usersQuery = target.q;
            appState.usersData = null;
        }
    }
}

const appState = {
    user: null,
    mode: "cabinet",
    adminTab: "overview",
    overviewData: null,
    nodes: [],
    nodesLoaded: false,
    nodesLastProbeAt: null,
    nodesLastProbeSummary: null,
    nodeCheckResults: {},
    nodeCheckSeq: {},
    nodesMutationSeq: {},
    selectedNodeId: null,
    pendingSubscriptionNodeId: null,
    usersData: null,
    usersQuery: "",
    usersFilter: "all",
    usersOffset: 0,
    selectedUserId: null,
    broadcastsData: null,
    massTab: "bonus",
    finSubTab: "orders",
    financesData: null,
    financesLoadAttempted: false,
    finQuery: "",
    finStatus: "",
    finAttentionOnly: false,
    auditLogsData: null,
    auditLoadAttempted: false,
    auditQuery: "",
    pendingDeepLink: _parseDeepLink(),
    pendingPaidCheck: _resolveStartParam() === "paid",
    onOpenUser: (userId) => {
        const id = _parsePositiveInt(userId);
        if (id == null) return;
        closeAllModals();
        appState.mode = "admin";
        appState.adminTab = "users";
        appState.selectedNodeId = null;
        appState.selectedUserId = id;
        _renderAdminView();
    },
    onOpenNode: (nodeId) => {
        const id = nodeId == null ? null : _parsePositiveInt(nodeId);
        if (nodeId != null && id == null) return;
        closeAllModals();
        appState.mode = "admin";
        appState.adminTab = "nodes";
        appState.selectedUserId = null;
        appState.selectedNodeId = id;
        if (id != null && (!appState.nodesLoaded || !appState.nodes.some((n) => n.id === id))) {
            appState.nodesLoaded = false;
        }
        _renderAdminView();
    },
    onOpenFinances: (query = "", attentionOnly = false, subTab = "orders") => {
        closeAllModals();
        appState.mode = "admin";
        appState.adminTab = "finances";
        appState.finSubTab = subTab || "orders";
        appState.finQuery = String(query || "");
        appState.finStatus = "";
        appState.finAttentionOnly = Boolean(attentionOnly);
        appState.financesData = null;
        appState.financesLoadAttempted = false;
        if (appState.finSubTab === "audit") {
            appState.auditLogsData = null;
            appState.auditLoadAttempted = false;
        }
        appState.selectedNodeId = null;
        appState.selectedUserId = null;
        window.scrollTo(0, 0);
        _renderAdminView();
    },
    onOpenAudit: (query = "") => {
        closeAllModals();
        appState.mode = "admin";
        appState.adminTab = "finances";
        appState.finSubTab = "audit";
        appState.auditQuery = String(query || "");
        appState.auditLogsData = null;
        appState.auditLoadAttempted = false;
        appState.selectedNodeId = null;
        appState.selectedUserId = null;
        window.scrollTo(0, 0);
        _renderAdminView();
    },
    onOpenUsersFilter: (filter = "all", query = "") => {
        closeAllModals();
        appState.mode = "admin";
        appState.adminTab = "users";
        appState.usersFilter = String(filter || "all");
        appState.usersQuery = String(query || "");
        appState.usersOffset = 0;
        appState.usersData = null;
        appState.selectedNodeId = null;
        appState.selectedUserId = null;
        window.scrollTo(0, 0);
        _renderAdminView();
    },
    onOpenBroadcasts: () => {
        closeAllModals();
        appState.mode = "admin";
        appState.adminTab = "broadcasts";
        appState.selectedNodeId = null;
        appState.selectedUserId = null;
        window.scrollTo(0, 0);
        _renderAdminView();
    },
    onOpenSubscription: (nodeId = null) => {
        const id = nodeId == null ? null : _parsePositiveInt(nodeId);
        closeAllModals();
        appState.mode = "admin";
        appState.adminTab = "subscription";
        appState.selectedNodeId = null;
        appState.selectedUserId = null;
        appState.pendingSubscriptionNodeId = id;
        window.scrollTo(0, 0);
        _renderAdminView();
    },
};

function _initTelegramChrome() {
    const tg = window.Telegram && window.Telegram.WebApp;
    if (!tg) return;
    try {
        tg.ready();
        tg.expand();
        tg.disableVerticalSwipes?.();
        tg.setHeaderColor("#0b0b0e");
        tg.setBackgroundColor("#0b0b0e");
    } catch {
        // Non-critical in older Telegram clients
    }
}

function _updateTelegramBackButton(onBack) {
    setPageBackButton(onBack);
}

function _renderErrorCard(root, title, desc, showRetry = false) {
    root.innerHTML = `
        <section class="card card-center">
            <span class="chip chip-muted">Доступ</span>
            <h1 class="card-title">${escapeHtml(title)}</h1>
            <p class="muted">${escapeHtml(desc)}</p>
            ${showRetry ? '<button id="bootstrapRetryBtn" type="button" class="btn btn-primary btn-sm">Повторить</button>' : ""}
        </section>
    `;
    if (showRetry) {
        root.querySelector("#bootstrapRetryBtn")?.addEventListener("click", () => {
            root.innerHTML = `<section class="card card-center"><div class="muted">Проверка доступа...</div></section>`;
            bootstrap();
        });
    }
}

function _renderTabErrorCard(container, title, message, onRetry) {
    container.innerHTML = `
        <section class="card card-center">
            <h2 class="card-title">${escapeHtml(title)}</h2>
            <p class="muted">${escapeHtml(message || "Ошибка запроса")}</p>
            <button id="adminTabRetryBtn" type="button" class="btn btn-primary btn-sm">Повторить</button>
        </section>
    `;
    container.querySelector("#adminTabRetryBtn")?.addEventListener("click", () => {
        if (typeof onRetry === "function") onRetry();
    });
}

function _syncModeSwitch() {
    const modeSwitch = document.getElementById("modeSwitch");
    const profilePill = document.getElementById("profilePillBtn");
    const shell = document.querySelector(".app-shell");
    const isAdmin = Boolean(appState.user && appState.user.is_admin);
    const inAdminMode = isAdmin && appState.mode === "admin";
    if (shell) shell.classList.toggle("mode-admin", inAdminMode);
    if (inAdminMode) {
        closeNyEventModal();
        syncWinterTheme({ enabled: false, isAdmin: true });
        setCabinetNavVisible(false);
    }
    if (profilePill) {
        profilePill.hidden = !appState.user;
        if (inAdminMode) {
            profilePill.classList.remove("active");
            profilePill.removeAttribute("aria-current");
        }
    }
    if (!modeSwitch) return;
    modeSwitch.hidden = !isAdmin;
    if (!isAdmin) return;
    modeSwitch.dataset.activeMode = inAdminMode ? "admin" : "cabinet";
    modeSwitch.querySelectorAll("[data-mode]").forEach((btn) => {
        const isCurrent = btn.dataset.mode === appState.mode;
        btn.classList.toggle("active", isCurrent);
        btn.setAttribute("aria-pressed", isCurrent ? "true" : "false");
    });
}

async function _renderAdminView(options = {}) {
    const { cabinetTab = null, returnScrollY = null } = options;
    let root = document.getElementById("appRoot");
    if (!root) return;
    const seq = ++_tabSwitchSeq;
    _syncModeSwitch();

    if (appState.mode === "cabinet") {
        _clearBroadcastPollTimerIfLoaded();
        appState.selectedNodeId = null;
        appState.selectedUserId = null;
        _updateTelegramBackButton(null);
        root = remountAppRoot(root);
        const checkPendingPayment = Boolean(appState.pendingPaidCheck);
        appState.pendingPaidCheck = false;
        await loadAndRenderUserCabinet(root, {
            isActive: () => seq === _tabSwitchSeq && appState.mode === "cabinet",
            tab: cabinetTab,
            returnScrollY,
            checkPendingPayment,
        });
        return;
    }

    if (appState.adminTab !== "broadcasts") {
        _clearBroadcastPollTimerIfLoaded();
    }

    let nodesFetchedThisRender = false;
    let nodesFetchError = null;

    if (appState.adminTab === "nodes" && appState.selectedNodeId != null) {
        root = remountAppRoot(root);
        if (!appState.nodesLoaded) {
            root.innerHTML = `<section class="card card-center"><div class="muted">Загрузка ноды...</div></section>`;
            nodesFetchedThisRender = true;
            try {
                const res = await api.listNodes();
                if (seq !== _tabSwitchSeq || appState.mode !== "admin") return;
                appState.nodes = res.nodes || [];
                appState.nodesLoaded = true;
            } catch (err) {
                if (seq !== _tabSwitchSeq || appState.mode !== "admin") return;
                nodesFetchError = err;
                showToast(err.message || "Не удалось загрузить ноды", "error");
            }
        }
        if (nodesFetchError && !appState.nodesLoaded) {
            const onBack = () => {
                appState.selectedNodeId = null;
                _updateTelegramBackButton(null);
                window.scrollTo(0, 0);
                _renderAdminView();
            };
            _updateTelegramBackButton(onBack);
            root.innerHTML = `
                <div class="detail-header-nav">
                    <button id="nodeLinkErrorBackBtn" type="button" class="btn btn-sm btn-ghost" style="white-space:nowrap; flex-shrink:0;">← Все ноды</button>
                </div>
                <div id="nodeLinkErrorBody"></div>
            `;
            root.querySelector("#nodeLinkErrorBackBtn")?.addEventListener("click", onBack);
            _renderTabErrorCard(
                root.querySelector("#nodeLinkErrorBody"),
                "Не удалось загрузить ноду",
                nodesFetchError.message || "Ошибка запроса",
                () => _renderAdminView()
            );
            return;
        }
        const node = appState.nodes.find((n) => n.id === appState.selectedNodeId);
        if (node) {
            const onBack = () => {
                appState.selectedNodeId = null;
                _updateTelegramBackButton(null);
                window.scrollTo(0, 0);
                _renderAdminView();
            };
            _updateTelegramBackButton(onBack);
            try {
                const { renderNodeDetailView } = await _loadAdminModule("nodeDetail");
                if (seq !== _tabSwitchSeq || appState.mode !== "admin") return;
                const currentCheckSeq = appState.nodeCheckSeq[node.id] || 0;
                const currentMutationSeq = appState.nodesMutationSeq[node.id] || 0;
                const onNodeChecked = (updatedNode, checkResult, expectedSeq = null) => {
                    if (expectedSeq != null && expectedSeq !== (appState.nodeCheckSeq[node.id] || 0)) {
                        return;
                    }
                    const idx = appState.nodes.findIndex((n) => n.id === node.id);
                    if (idx < 0) return;
                    const canReplaceNode = currentMutationSeq === (appState.nodesMutationSeq[node.id] || 0);
                    if (
                        canReplaceNode &&
                        updatedNode &&
                        typeof updatedNode === "object" &&
                        updatedNode.id === node.id
                    ) {
                        appState.nodes[idx] = updatedNode;
                    }
                    if (checkResult && typeof checkResult === "object") {
                        appState.nodeCheckResults[node.id] = checkResult;
                    }
                    if (
                        appState.mode === "admin" &&
                        appState.adminTab === "nodes" &&
                        appState.selectedNodeId === node.id
                    ) {
                        _renderAdminView();
                    }
                };
                renderNodeDetailView(
                    root,
                    node,
                    onBack,
                    _reloadNodesAndRender,
                    appState.nodes || [],
                    appState.onOpenSubscription,
                    appState.nodeCheckResults[node.id] || null,
                    onNodeChecked,
                    currentCheckSeq
                );
                window.scrollTo(0, 0);
            } catch (err) {
                if (seq !== _tabSwitchSeq || appState.mode !== "admin") return;
                if (err && err.code === "init_data_expired") return;
                showToast(err.message || "Ошибка загрузки раздела", "error");
                _renderTabErrorCard(
                    root,
                    "Ошибка загрузки раздела",
                    err.message || "Попробуйте повторить запрос",
                    () => _renderAdminView()
                );
            }
            return;
        }
        appState.selectedNodeId = null;
    }

    if (appState.adminTab === "users" && appState.selectedUserId != null) {
        root = remountAppRoot(root);
        const usersList = (appState.usersData && appState.usersData.users) || [];
        const userSummary = usersList.find((u) => u.id === appState.selectedUserId) || {
            id: appState.selectedUserId,
            telegram_id: null,
        };
        const onBack = () => {
            appState.selectedUserId = null;
            _updateTelegramBackButton(null);
            window.scrollTo(0, 0);
            _renderAdminView();
        };
        const onReloadUser = async () => {
            const q = appState.usersQuery || "";
            const off = appState.usersOffset || 0;
            const flt = appState.usersFilter || "all";
            appState.usersData = null;
            try {
                const nextUsers = await api.listUsers(q, off, 25, flt);
                if (
                    appState.mode !== "admin" ||
                    (appState.usersQuery || "") !== q ||
                    (appState.usersOffset || 0) !== off ||
                    (appState.usersFilter || "all") !== flt
                ) {
                    return;
                }
                appState.usersData = nextUsers;
            } catch (err) {
                if (appState.mode !== "admin") return;
                if (err && err.code === "init_data_expired") return;
                showToast(err.message || "Не удалось обновить список пользователей", "error");
            }
        };
        _updateTelegramBackButton(onBack);
        window.scrollTo(0, 0);
        try {
            const { renderUserDetailView } = await _loadAdminModule("userDetail");
            if (seq !== _tabSwitchSeq || appState.mode !== "admin") return;
            const detailPromise = renderUserDetailView(root, userSummary, onBack, onReloadUser, appState, {
                isActive: () => seq === _tabSwitchSeq && appState.mode === "admin",
            });
            await detailPromise;
        } catch (err) {
            if (seq !== _tabSwitchSeq || appState.mode !== "admin") return;
            if (err && err.code === "init_data_expired") return;
            showToast(err.message || "Ошибка загрузки раздела", "error");
            _renderTabErrorCard(
                root,
                "Ошибка загрузки раздела",
                err.message || "Попробуйте повторить запрос",
                () => _renderAdminView()
            );
        }
        return;
    }

    _updateTelegramBackButton(null);
    const activeTabMeta = _ADMIN_TABS.find((t) => t.id === appState.adminTab) || _ADMIN_TABS[0];
    let tabsBar = root.querySelector("#adminTabsBar");
    let pageTitleEl = root.querySelector("#adminPageTitle");
    let body = root.querySelector("#adminTabBody");
    const isFreshShell = !tabsBar || !pageTitleEl || !body;

    if (isFreshShell) {
        root = remountAppRoot(root);
        const tabsHtml = _ADMIN_TABS
            .map((t) => `<button type="button" class="tab-btn" data-atab="${t.id}">${t.label}</button>`)
            .join("");
        root.innerHTML = `
            <nav id="adminTabsBar" class="tabs-bar" aria-label="Разделы админки">${tabsHtml}</nav>
            <div class="admin-page-head">
                <h1 id="adminPageTitle" class="admin-page-title"></h1>
            </div>
            <div id="adminTabBody" class="stack-md"></div>
        `;
        tabsBar = root.querySelector("#adminTabsBar");
        pageTitleEl = root.querySelector("#adminPageTitle");
        body = root.querySelector("#adminTabBody");

        tabsBar.querySelectorAll("[data-atab]").forEach((btn) => {
            btn.addEventListener("click", () => {
                const nextTab = btn.dataset.atab;
                if (!nextTab || nextTab === appState.adminTab) return;
                closeAllModals();
                if (appState.adminTab === "broadcasts" && nextTab !== "broadcasts") {
                    _clearBroadcastPollTimerIfLoaded();
                }
                appState.adminTab = nextTab;
                appState.selectedNodeId = null;
                appState.selectedUserId = null;
                _renderAdminView();
            });
        });
    }

    pageTitleEl.textContent = activeTabMeta.label;
    tabsBar.querySelectorAll("[data-atab]").forEach((btn) => {
        const isActive = appState.adminTab === btn.dataset.atab;
        btn.classList.toggle("active", isActive);
        if (isActive) {
            btn.setAttribute("aria-current", "page");
        } else {
            btn.removeAttribute("aria-current");
        }
    });

    const activeBtn = tabsBar.querySelector(".tab-btn.active");
    if (activeBtn) {
        const reduced =
            window.matchMedia && window.matchMedia("(prefers-reduced-motion: reduce)").matches;
        activeBtn.scrollIntoView({
            inline: "nearest",
            block: "nearest",
            behavior: isFreshShell || reduced ? "auto" : "smooth",
        });
    }

    const renderLoadingCard = (label = "Загрузка...") => {
        body.innerHTML = `<section class="card card-center"><div class="muted">${escapeHtml(label)}</div></section>`;
    };

    try {
        if (appState.adminTab === "overview") {
            const { renderAdminOverviewView } = await _loadAdminModule("overview");
            if (seq !== _tabSwitchSeq || appState.mode !== "admin") return;
            await renderAdminOverviewView(body, appState);
        } else if (appState.adminTab === "nodes") {
            const nodesModPromise = _loadAdminModule("nodes");
            if (!appState.nodesLoaded && !nodesFetchedThisRender) {
                renderLoadingCard("Загрузка нод...");
                const nodesReq = api.listNodes();
                try {
                    const res = await nodesReq;
                    if (seq !== _tabSwitchSeq || appState.mode !== "admin") return;
                    appState.nodes = res.nodes || [];
                    appState.nodesLoaded = true;
                } catch (err) {
                    if (seq !== _tabSwitchSeq || appState.mode !== "admin") return;
                    if (err && err.code === "init_data_expired") return;
                    nodesFetchError = err;
                    showToast(err.message || "Не удалось загрузить ноды", "error");
                }
            }
            const { renderNodesView } = await nodesModPromise;
            if (seq !== _tabSwitchSeq || appState.mode !== "admin") return;
            if (nodesFetchError && !appState.nodesLoaded) {
                _renderTabErrorCard(
                    body,
                    "Не удалось загрузить ноды",
                    nodesFetchError.message || "Ошибка запроса",
                    () => _renderAdminView()
                );
                return;
            }
            renderNodesView(body, appState, _reloadNodesAndRender, (id) => {
                appState.selectedNodeId = id;
                _renderAdminView();
            });
        } else if (appState.adminTab === "subscription") {
            const subModPromise = _loadAdminModule("subscriptionSettings");
            let subNodesErr = null;
            if (!appState.nodesLoaded) {
                renderLoadingCard("Загрузка нод...");
                const subNodesReq = api.listNodes();
                try {
                    const res = await subNodesReq;
                    if (seq !== _tabSwitchSeq || appState.mode !== "admin") return;
                    appState.nodes = res.nodes || [];
                    appState.nodesLoaded = true;
                } catch (err) {
                    if (err && err.code === "init_data_expired") throw err;
                    subNodesErr = err;
                }
            }
            const { renderSubscriptionSettingsView } = await subModPromise;
            if (seq !== _tabSwitchSeq || appState.mode !== "admin") return;
            if (subNodesErr && !appState.nodesLoaded) {
                showToast(subNodesErr.message || "Не удалось загрузить ноды", "error");
                _renderTabErrorCard(
                    body,
                    "Не удалось загрузить локации подписки",
                    subNodesErr.message || "Ошибка запроса",
                    () => _renderAdminView()
                );
                return;
            }
            await renderSubscriptionSettingsView(body, appState, _reloadNodesAndRender);
        } else if (appState.adminTab === "status") {
            const { renderAdminStatusView } = await _loadAdminModule("status");
            if (seq !== _tabSwitchSeq || appState.mode !== "admin") return;
            await renderAdminStatusView(body, appState);
        } else if (appState.adminTab === "users") {
            const usersModPromise = _loadAdminModule("users");
            let usersErr = null;
            if (!appState.usersData) {
                renderLoadingCard("Загрузка пользователей...");
                const usersReq = api.listUsers(
                    appState.usersQuery || "",
                    appState.usersOffset || 0,
                    25,
                    appState.usersFilter || "all"
                );
                try {
                    const res = await usersReq;
                    if (seq !== _tabSwitchSeq || appState.mode !== "admin") return;
                    appState.usersData = res;
                } catch (err) {
                    if (err && err.code === "init_data_expired") throw err;
                    usersErr = err;
                }
            }
            const { renderAdminUsersView } = await usersModPromise;
            if (seq !== _tabSwitchSeq || appState.mode !== "admin") return;
            if (usersErr && !appState.usersData) {
                showToast(usersErr.message || "Не удалось загрузить пользователей", "error");
                _renderTabErrorCard(
                    body,
                    "Не удалось загрузить пользователей",
                    usersErr.message || "Ошибка запроса",
                    () => _renderAdminView()
                );
                return;
            }
            renderAdminUsersView(body, appState, (u) => {
                appState.selectedUserId = u.id;
                _renderAdminView();
            });
        } else if (appState.adminTab === "broadcasts") {
            const broadcastsModPromise = _loadAdminModule("broadcasts");
            let bcErr = null;
            if (!appState.broadcastsData) {
                renderLoadingCard("Загрузка рассылок...");
                const broadcastsReq = api.listBroadcasts();
                try {
                    const res = await broadcastsReq;
                    if (seq !== _tabSwitchSeq || appState.mode !== "admin") return;
                    appState.broadcastsData = res.broadcasts || [];
                    appState.broadcastsTotal = res.total ?? appState.broadcastsData.length;
                    appState.broadcastsOffset = res.offset ?? 0;
                    appState.broadcastsLimit = res.limit ?? 15;
                } catch (err) {
                    if (err && err.code === "init_data_expired") throw err;
                    bcErr = err;
                }
            }
            const { renderAdminBroadcastsView } = await broadcastsModPromise;
            if (seq !== _tabSwitchSeq || appState.mode !== "admin") return;
            if (bcErr && !appState.broadcastsData) {
                showToast(bcErr.message || "Не удалось загрузить рассылки", "error");
                _renderTabErrorCard(
                    body,
                    "Не удалось загрузить рассылки",
                    bcErr.message || "Ошибка запроса",
                    () => _renderAdminView()
                );
                return;
            }
            renderAdminBroadcastsView(body, appState);
        } else {
            const financesModPromise = _loadAdminModule("finances");
            const subTab = appState.finSubTab || "orders";
            if (subTab === "audit") {
                if (appState.auditLogsData == null && !appState.auditLoadAttempted) {
                    renderLoadingCard("Загрузка аудит-лога...");
                    const auditReq = api.listAuditLogs(
                        "",
                        appState.auditQuery || "",
                        0,
                        40,
                        ""
                    );
                    try {
                        const res = await auditReq;
                        if (seq !== _tabSwitchSeq || appState.mode !== "admin") return;
                        appState.auditLogsData = res;
                        appState.auditLoadAttempted = true;
                    } catch (err) {
                        if (err && err.code === "init_data_expired") throw err;
                        appState.auditLoadAttempted = true;
                        showToast(err.message || "Не удалось загрузить аудит-лог", "error");
                    }
                }
            } else if (appState.financesData == null && !appState.financesLoadAttempted) {
                renderLoadingCard("Загрузка финансов...");
                const kind = ["orders", "gateway", "topups"].includes(subTab) ? subTab : "orders";
                const finReq = api.listFinances(
                    kind,
                    appState.finStatus || "",
                    appState.finQuery || "",
                    0,
                    25,
                    Boolean(appState.finAttentionOnly)
                );
                try {
                    const res = await finReq;
                    if (seq !== _tabSwitchSeq || appState.mode !== "admin") return;
                    appState.financesData = res;
                    appState.financesLoadAttempted = true;
                } catch (err) {
                    if (err && err.code === "init_data_expired") throw err;
                    appState.financesLoadAttempted = true;
                    showToast(err.message || "Не удалось загрузить финансы", "error");
                }
            }
            const { renderAdminFinancesView } = await financesModPromise;
            if (seq !== _tabSwitchSeq || appState.mode !== "admin") return;
            renderAdminFinancesView(body, appState);
        }
    } catch (err) {
        if (seq !== _tabSwitchSeq || appState.mode !== "admin") return;
        if (err && err.code === "init_data_expired") return;
        showToast(err.message || "Ошибка загрузки раздела", "error");
        _renderTabErrorCard(
            body,
            "Ошибка загрузки раздела",
            err.message || "Попробуйте повторить запрос",
            () => _renderAdminView()
        );
    }
}

async function _reloadNodesAndRender({ skipRender = false, removeNodeId = null, probe = false, clearCheckNodeId = null } = {}) {
    const seq = _tabSwitchSeq;
    if (removeNodeId != null) {
        appState.nodes = appState.nodes.filter((n) => n.id !== removeNodeId);
        delete appState.nodeCheckResults[removeNodeId];
        appState.nodeCheckSeq[removeNodeId] = (appState.nodeCheckSeq[removeNodeId] || 0) + 1;
        appState.nodesMutationSeq[removeNodeId] = (appState.nodesMutationSeq[removeNodeId] || 0) + 1;
    }
    if (clearCheckNodeId != null) {
        delete appState.nodeCheckResults[clearCheckNodeId];
        appState.nodeCheckSeq[clearCheckNodeId] = (appState.nodeCheckSeq[clearCheckNodeId] || 0) + 1;
    }
    try {
        const res = probe ? await api.refreshNodes() : await api.listNodes();
        if (seq !== _tabSwitchSeq || appState.mode !== "admin") return false;
        const prevNodes = appState.nodes || [];
        appState.nodes = res.nodes || [];
        appState.nodesLoaded = true;
        const knownIds = new Set([
            ...prevNodes.map((n) => String(n.id)),
            ...appState.nodes.map((n) => String(n.id)),
            ...Object.keys(appState.nodeCheckResults || {}),
            ...Object.keys(appState.nodeCheckSeq || {}),
            ...Object.keys(appState.nodesMutationSeq || {}),
        ]);
        for (const nid of knownIds) {
            appState.nodesMutationSeq[nid] = (appState.nodesMutationSeq[nid] || 0) + 1;
        }
        if (probe) {
            appState.nodeCheckResults = {};
            for (const nid of knownIds) {
                appState.nodeCheckSeq[nid] = (appState.nodeCheckSeq[nid] || 0) + 1;
            }
            const probeMeta = res.probe && typeof res.probe === "object" ? res.probe : null;
            appState.nodesLastProbeSummary = probeMeta;
            appState.nodesLastProbeAt = (probeMeta && probeMeta.probed_at) || new Date().toISOString();
        } else {
            appState.nodesLastProbeSummary = null;
            appState.nodesLastProbeAt = null;
        }
    } catch (err) {
        if (err && err.code === "init_data_expired") return false;
        if (seq !== _tabSwitchSeq || appState.mode !== "admin") return false;
        showToast(err.message || "Не удалось загрузить ноды", "error");
        return false;
    }
    if (
        !skipRender &&
        seq === _tabSwitchSeq &&
        appState.mode === "admin" &&
        (appState.adminTab === "nodes" || appState.adminTab === "subscription")
    ) {
        _renderAdminView();
    }
    return true;
}

setOnInitDataExpired(() => {
    _clearBroadcastPollTimerIfLoaded();
    closeAllModals();
    closeNyEventModal();
    syncWinterTheme({ enabled: false, isAdmin: true });
    setCabinetNavVisible(false);
    if (!appState.initDataExpiredShown) {
        appState.initDataExpiredShown = true;
        showToast("Сессия Telegram устарела. Закройте и откройте Mini App заново.", "error");
    }
    const root = document.getElementById("appRoot");
    if (root) {
        _renderErrorCard(
            root,
            "Сессия устарела",
            "Закройте и откройте Mini App заново через Telegram-бота."
        );
    }
});

async function bootstrap() {
    _initTelegramChrome();

    const root = document.getElementById("appRoot");
    const modeSwitch = document.getElementById("modeSwitch");
    const profilePill = document.getElementById("profilePillBtn");

    if (modeSwitch && !modeSwitch.dataset.bound) {
        modeSwitch.dataset.bound = "1";
        modeSwitch.querySelectorAll("[data-mode]").forEach((btn) => {
            btn.addEventListener("click", () => {
                const nextMode = btn.dataset.mode;
                if (!nextMode || nextMode === appState.mode) return;
                closeAllModals();
                appState.mode = nextMode;
                window.scrollTo(0, 0);
                _renderAdminView();
            });
        });
    }

    if (profilePill && !profilePill.dataset.bound) {
        profilePill.dataset.bound = "1";
        profilePill.addEventListener("click", () => {
            if (!appState.user) return;
            if (appState.mode === "cabinet" && getCabinetTab() === "profile") return;
            closeAllModals();
            const savedScrollY = appState.mode === "cabinet" ? window.scrollY : 0;
            appState.mode = "cabinet";
            window.scrollTo(0, 0);
            _renderAdminView({
                cabinetTab: "profile",
                returnScrollY: savedScrollY,
            });
        });
    }

    try {
        const isAdminDeepLink = Boolean(
            appState.pendingDeepLink && appState.pendingDeepLink.mode === "admin"
        );
        const hasInitData = Boolean(
            window.Telegram && window.Telegram.WebApp && window.Telegram.WebApp.initData
        );
        if (!isAdminDeepLink && hasInitData) {
            void prefetchCabinetBalance();
        }
        const me = await api.getMe();
        appState.user = me.user;
        syncTopbarProfilePreview(null);

        if (!me.user.is_admin) {
            if (modeSwitch) modeSwitch.hidden = true;
            _syncModeSwitch();
            const checkPendingPayment = Boolean(appState.pendingPaidCheck);
            appState.pendingPaidCheck = false;
            await loadAndRenderUserCabinet(root, {
                isActive: () => appState.mode === "cabinet",
                checkPendingPayment,
            });
            return;
        }

        if (appState.pendingDeepLink && appState.pendingDeepLink.mode === "admin") {
            appState.mode = "admin";
            _applyDeepLink(appState.pendingDeepLink);
            appState.pendingDeepLink = null;
            void prefetchCabinetBalance();
            await _renderAdminView();
            return;
        }

        appState.mode = "cabinet";
        await _renderAdminView();
    } catch (err) {
        if (err && err.code === "init_data_expired") {
            return;
        }
        const isUnauthorized = Boolean(err && err.status === 401);
        _renderErrorCard(
            root,
            "Вход через Telegram",
            isUnauthorized
                ? "Откройте панель через кнопку внутри Telegram-бота."
                : "Сервис временно недоступен.",
            !isUnauthorized
        );
    }
}

bootstrap();
