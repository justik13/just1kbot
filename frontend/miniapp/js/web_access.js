import { api, hasTelegramInitData } from "./api.js?v=2.8.0";
import {
    copyText,
    escapeHtml,
    formatRelativeTime,
    openInExternalBrowser,
    openModal,
    safeFormatDate,
    showConfirmModal,
    showToast,
} from "./ui.js?v=2.8.0";

export function clearClientStorage() {
    try {
        for (const store of [window.localStorage, window.sessionStorage]) {
            if (!store) continue;
            const keysToRemove = [];
            for (let i = 0; i < store.length; i += 1) {
                const key = store.key(i);
                if (key && (String(key).startsWith("j1k_") || String(key).startsWith("just1k_"))) {
                    keysToRemove.push(key);
                }
            }
            for (const key of keysToRemove) {
                store.removeItem(key);
            }
        }
    } catch {
        // Storage may be unavailable in restricted contexts
    }
}

export function renderWebAccessCardSkeleton() {
    return `
        <section class="card" id="webAccessCard" aria-label="Доступ без Telegram">
            <div class="row">
                <h2 class="card-title">Доступ без Telegram</h2>
                <span class="chip chip-muted" id="webAccessBadge">...</span>
            </div>
            <div id="webAccessBody" class="stack-sm">
                <div class="muted" style="font-size:13px;">Загрузка...</div>
            </div>
        </section>
    `;
}

export function hydrateWebAccessCard(container, { onLoggedOut } = {}) {
    const card = container && container.querySelector("#webAccessCard");
    const badge = container && container.querySelector("#webAccessBadge");
    const body = container && container.querySelector("#webAccessBody");
    if (!card || !badge || !body) return;

    const isTg = hasTelegramInitData();

    function renderSessionRows(sessions) {
        if (!Array.isArray(sessions) || !sessions.length) return "";
        return `
            <div class="list-group">
                ${sessions.map((s) => {
                    const lastSeen = formatRelativeTime(s && s.last_seen_at) || safeFormatDate(s && s.last_seen_at) || "—";
                    const expires = safeFormatDate(s && s.expires_at) || "—";
                    const label = escapeHtml((s && s.device_label) || "Браузер");
                    const currentChip = s && s.is_current
                        ? `<span class="chip chip-ok" style="margin-left:6px;">Это устройство</span>`
                        : "";
                    return `
                        <div class="list-row">
                            <div>
                                <div style="font-size:13px; font-weight:500;">${label}${currentChip}</div>
                                <div class="muted" style="font-size:12px;">Активность: ${escapeHtml(lastSeen)} · до ${escapeHtml(expires)}</div>
                            </div>
                        </div>
                    `;
                }).join("")}
            </div>
        `;
    }

    async function loadSessions() {
        try {
            const res = await api.listWebSessions();
            if (!card.isConnected) return;
            const sessions = Array.isArray(res && res.sessions) ? res.sessions : [];

            if (isTg) {
                badge.textContent = sessions.length ? `Активных: ${sessions.length}` : "Не настроен";
                badge.className = `chip ${sessions.length ? "chip-ok" : "chip-muted"}`;
                body.innerHTML = `
                    <p class="muted" style="font-size:13px;">Откройте кабинет в обычном браузере и сохраните страницу на экран «Домой» или в закладки, чтобы продлевать доступ и управлять устройствами даже без Telegram.</p>
                    <button id="createWebLinkBtn" type="button" class="btn btn-primary btn-sm" style="width:100%;">Открыть в браузере</button>
                    ${renderSessionRows(sessions)}
                    ${sessions.length ? `<button id="logoutAllWebBtn" type="button" class="btn btn-ghost btn-sm" style="width:100%; color:var(--accent-red, #f87171);">Выйти на всех устройствах (${sessions.length})</button>` : ""}
                `;

                const createBtn = body.querySelector("#createWebLinkBtn");
                if (createBtn) {
                    createBtn.addEventListener("click", async () => {
                        createBtn.disabled = true;
                        try {
                            const linkRes = await api.createWebLink();
                            const loginUrl = String((linkRes && linkRes.url) || "").trim();
                            if (!loginUrl) {
                                showToast("Не удалось получить ссылку для входа", "error");
                                return;
                            }
                            const modalBody = document.createElement("div");
                            modalBody.className = "stack-sm";
                            modalBody.innerHTML = `
                                <p class="muted" style="font-size:13px; line-height:1.5;">Ссылка одноразовая и действует 10 минут — не пересылайте её другим. После входа добавьте страницу в закладки или на экран «Домой».</p>
                                <div class="connect-pair">
                                    <button id="webOpenBtn" type="button" class="btn btn-primary btn-sm">Открыть в браузере</button>
                                    <button id="webCopyBtn" type="button" class="btn btn-secondary btn-sm">Скопировать ссылку</button>
                                </div>
                            `;
                            modalBody.querySelector("#webOpenBtn")?.addEventListener("click", () => {
                                openInExternalBrowser(loginUrl);
                            });
                            modalBody.querySelector("#webCopyBtn")?.addEventListener("click", () => {
                                copyText(loginUrl, "Ссылка для входа скопирована");
                            });
                            openModal("Вход в браузере", modalBody, {
                                restoreFocusSelector: "#createWebLinkBtn",
                            });
                        } catch (err) {
                            showToast((err && err.message) || "Не удалось создать ссылку для входа", "error");
                        } finally {
                            if (createBtn.isConnected) createBtn.disabled = false;
                        }
                    });
                }

                const logoutAllBtn = body.querySelector("#logoutAllWebBtn");
                if (logoutAllBtn) {
                    logoutAllBtn.addEventListener("click", () => {
                        showConfirmModal({
                            title: "Завершить все сессии?",
                            message: "Доступ в браузере будет закрыт на всех устройствах. В Telegram-боте кабинет продолжит работать.",
                            confirmText: "Выйти везде",
                            isDestructive: true,
                            onConfirm: async () => {
                                await api.logoutAllWebSessions();
                                showToast("Все браузерные сессии завершены");
                                await loadSessions();
                            },
                            restoreFocusSelector: "#logoutAllWebBtn",
                        });
                    });
                }
            } else {
                badge.textContent = "Веб-кабинет";
                badge.className = "chip chip-ok";
                body.innerHTML = `
                    <p class="muted" style="font-size:13px;">Сохраните эту страницу в закладки или на экран «Домой» — сессия продлевается автоматически на 60 дней при каждом визите.</p>
                    ${renderSessionRows(sessions)}
                    <div class="connect-pair">
                        <button id="logoutCurrentWebBtn" type="button" class="btn btn-secondary btn-sm">Выйти</button>
                        <button id="logoutAllWebBtn" type="button" class="btn btn-ghost btn-sm" style="color:var(--accent-red, #f87171);">Выйти везде</button>
                    </div>
                `;

                const logoutCurrentBtn = body.querySelector("#logoutCurrentWebBtn");
                if (logoutCurrentBtn) {
                    logoutCurrentBtn.addEventListener("click", async () => {
                        logoutCurrentBtn.disabled = true;
                        try {
                            await api.logoutWebSession();
                            clearClientStorage();
                            if (typeof onLoggedOut === "function") {
                                onLoggedOut("Вы вышли из веб-кабинета.");
                            }
                        } catch (err) {
                            if (logoutCurrentBtn.isConnected) logoutCurrentBtn.disabled = false;
                            showToast((err && err.message) || "Не удалось завершить сессию", "error");
                        }
                    });
                }

                const logoutAllBtn = body.querySelector("#logoutAllWebBtn");
                if (logoutAllBtn) {
                    logoutAllBtn.addEventListener("click", () => {
                        showConfirmModal({
                            title: "Выйти на всех устройствах?",
                            message: "Все активные браузерные сессии будут завершены.",
                            confirmText: "Выйти везде",
                            isDestructive: true,
                            onConfirm: async () => {
                                await api.logoutAllWebSessions();
                                clearClientStorage();
                                if (typeof onLoggedOut === "function") {
                                    onLoggedOut("Все браузерные сессии завершены.");
                                }
                            },
                            restoreFocusSelector: "#logoutAllWebBtn",
                        });
                    });
                }
            }
        } catch (err) {
            if (!card.isConnected) return;
            if (err && (err.code === "init_data_expired" || err.code === "web_session_expired")) return;
            badge.textContent = "Ошибка";
            badge.className = "chip chip-muted";
            body.innerHTML = `
                <div class="muted" style="font-size:13px;">Не удалось загрузить состояние браузерных сессий.</div>
                <button id="retryWebAccessBtn" type="button" class="btn btn-secondary btn-sm">Повторить</button>
            `;
            body.querySelector("#retryWebAccessBtn")?.addEventListener("click", () => {
                void loadSessions();
            });
        }
    }

    void loadSessions();
}
