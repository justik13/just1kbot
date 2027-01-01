import {
    escapeHtml,
    renderFlagHtml,
} from "../ui.js?v=2.8.0";
import {
    _composeAnnouncePreviewText,
    _formatStubPreviewText,
    openLocationSubModal,
    _openStubModal,
} from "./admin_subscription_modals.js?v=2.8.0";
import {
    _detectActiveBiCdns,
    _normalizeBiPresets,
} from "./admin_subscription_bi_presets.js?v=2.8.0";

const _DRAG_ICON = `<svg class="icon-svg" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.5" stroke-linecap="round" aria-hidden="true"><line x1="6" y1="9" x2="18" y2="9"/><line x1="6" y1="15" x2="18" y2="15"/></svg>`;
const _CHEVRON_ICON = `<svg class="icon-svg" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.5" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><polyline points="9 18 15 12 9 6"/></svg>`;
const _BOLT_ICON = `<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><polygon points="13 2 3 14 12 14 11 22 21 10 12 10 13 2"/></svg>`;

export const _PROFILE_LABELS = {
    combo: "Стандарт + БИ",
    standard: "Стандарт",
    bi: "БИ",
};

export function _buildSubscriptionRouteItems(nodes, savedOrders, draftOrders, settings, profileKey = "combo") {
    const includeStd = profileKey === "combo" || profileKey === "standard";
    const includeBi = profileKey === "combo" || profileKey === "bi";

    const exitNodes = (nodes || [])
        .filter((n) => n.role === "exit_node")
        .slice()
        .sort((a, b) => Number(a.id || 0) - Number(b.id || 0));
    const hiddenCdns = new Set(Array.isArray(settings.hidden_cdns) ? settings.hidden_cdns : []);
    const biCdns = _detectActiveBiCdns(nodes).filter((c) => !hiddenCdns.has(c));

    const itemsMap = new Map();
    const naturalKeys = [];

    if (includeStd) {
        exitNodes.forEach((node) => {
            if (node.in_standard === false) return;
            const key = `exit:${node.id}:standard`;
            const flag = node.country_flag || node.location_code || "";
            itemsMap.set(key, {
                key,
                node,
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
    if (includeBi) {
        biPresets.cards.forEach((card, idx) => {
            if (!card.enabled) return;
            if (!biCdns.includes(card.cdn)) return;
            const isTf = card.cdn === "cdn_turboflare";
            const tierLabel = isTf
                ? "БИ · Авто · TF"
                : `БИ · Авто · ${card.profile === "fast" ? "Ускор." : "Прод"}`;
            itemsMap.set(card.key, {
                key: card.key,
                isBiPreset: true,
                presetCard: card,
                presetIdx: idx,
                contour: "bi",
                cdn: card.cdn,
                isActive: true,
                flag: "",
                title: card.title,
                badge: card.badge,
                tierLabel,
                tierClass: "chip-wi",
            });
            naturalKeys.push(card.key);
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
        const newRest = naturalKeys.filter((k) => !seen.has(k));
        return [...kept, ...newRest];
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

export function _buildSubSettingsViewHtml(current, intervalOptionsHtml) {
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

export function _renderSubNoticePreview(body) {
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

export function _createSubOrderSortable({
    body,
    orderListEl,
    saveBarEl,
    totalChipEl,
    liveStatusEl,
    draftOrders,
    getCurrentProfile,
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
        draftOrders[getCurrentProfile()] = dirty ? getCurrentKeys() : null;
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
        if (handleToFocus && handleToFocus.isConnected) handleToFocus.focus({ preventScroll: true });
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

        const iconHtml = item.isBiPreset
            ? `<span class="auto-bolt-badge" aria-hidden="true">${_BOLT_ICON}</span>`
            : renderFlagHtml(item.flag, 18);
        const metaChips = item.isBiPreset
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
                    <span class="sub-order-title">${escapeHtml(item.title)}</span>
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
                orderListEl.innerHTML = `<div class="muted" style="text-align:center; padding:16px;">Нет маршрутов для этого тарифа. Включите Стандарт или авто-карточки БИ.</div>`;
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

export function _renderHiddenSubNodesBlock({
    hiddenNodesEl,
    hiddenNodes,
    prof,
    handleLocationSaved,
}) {
    if (!hiddenNodes.length) {
        hiddenNodesEl.hidden = true;
        hiddenNodesEl.innerHTML = "";
        return;
    }
    hiddenNodesEl.hidden = false;
    hiddenNodesEl.innerHTML = `<div class="meta-text">Скрыты для «${escapeHtml(_PROFILE_LABELS[prof] || prof)}» (тап — настроить)</div>`;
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

export function _presetSortRank(preset, item) {
    if (preset === "std_first") return item.contour === "standard" ? 1 : item.cdn === "cdn_yandex" ? 3 : 4;
    if (preset === "bi_first") return item.cdn === "cdn_yandex" ? 1 : item.cdn === "cdn_turboflare" ? 2 : 4;
    return item.contour === "standard" ? 2 : item.cdn === "cdn_yandex" ? 3 : 4;
}

export function _renderSubStubsSection(body, current, getStubGroup) {
    const stubsListEl = body.querySelector("#subStubsList");
    const resetAllStubsBtn = body.querySelector("#resetAllStubsBtn");
    const activeGroup = getStubGroup() || "full";
    body.querySelectorAll("[data-sub-stub-group]").forEach((btn) => {
        const active = btn.dataset.subStubGroup === activeGroup;
        btn.classList.toggle("active", active);
        btn.setAttribute("aria-selected", String(active));
    });
    const allStubs = Array.isArray(current.stubs) ? current.stubs : [];
    const anyModified = allStubs.some(
        (s) =>
            s.title !== s.default_title
            || (s.desc || "") !== (s.default_desc || "")
            || (s.announce ?? null) !== (s.default_announce ?? null)
    );
    if (resetAllStubsBtn) resetAllStubsBtn.disabled = !anyModified;

    const items = allStubs.filter((s) => s.group === activeGroup);
    stubsListEl.innerHTML = "";
    items.forEach((stub) => {
        const isModified =
            stub.title !== stub.default_title
            || (stub.desc || "") !== (stub.default_desc || "")
            || (stub.announce ?? null) !== (stub.default_announce ?? null);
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
        btn.addEventListener("click", () => _openStubModal(stub, current, () => _renderSubStubsSection(body, current, getStubGroup)));
        stubsListEl.appendChild(btn);
    });
}
