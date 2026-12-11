import { copyText, escapeHtml, openExternalLink, openModal } from "../ui.js?v=2.8.0";

let _guidesDataCache = null;
let _guidesDataPromise = null;

export async function loadGuidesData() {
    if (_guidesDataCache) return _guidesDataCache;
    if (!_guidesDataPromise) {
        _guidesDataPromise = fetch("/app/assets/guides_data.json?v=2.8.0")
            .then((resp) => {
                if (!resp.ok) throw new Error(`HTTP ${resp.status}`);
                return resp.json();
            })
            .then((data) => {
                _guidesDataCache = data;
                return data;
            })
            .catch((err) => {
                _guidesDataPromise = null;
                throw err;
            });
    }
    return _guidesDataPromise;
}

export function getPlatformApps(platform) {
    const appsMap = (_guidesDataCache && _guidesDataCache.platform_apps) || {};
    const links = (_guidesDataCache && _guidesDataCache.links) || {};
    const list = appsMap[platform] || appsMap.ios || [];
    return list.map((item) => ({
        name: item.name,
        sub: item.sub,
        url: links[item.link_key] || "",
    })).filter((item) => Boolean(item.url));
}

function _openImageModal(src, title) {
    const wrap = document.createElement("div");
    wrap.className = "field";
    wrap.style.gap = "8px";
    wrap.innerHTML = `<img src="${escapeHtml(src)}" alt="${escapeHtml(title)}" class="guide-modal-img">`;
    openModal(title || "Скриншот", wrap);
}

function _renderVideoCard(video) {
    if (!video) return "";
    return `
        <details class="guide-details guide-video-priority">
            <summary class="guide-summary guide-video-summary">
                <span class="guide-video-info">
                    <span class="guide-video-title-row">
                        <span class="guide-video-title">${escapeHtml(video.title || "Видеоинструкция")}</span>
                        <span class="guide-video-tag">${escapeHtml(video.tag)}</span>
                    </span>
                    <span class="guide-video-meta">${escapeHtml(video.meta)}</span>
                </span>
                <span class="disclosure-pill"><span>Открыть</span><svg class="guide-video-chevron" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.5" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><polyline points="6 9 12 15 18 9"/></svg></span>
            </summary>
            <div class="guide-body">
                <video class="guide-video" controls playsinline preload="none" poster="/app/assets/guides/${escapeHtml(video.poster_file)}">
                    <source src="/app/assets/guides/${escapeHtml(video.video_file)}" type="video/mp4">
                    <track kind="captions" srclang="ru" label="Русские субтитры" src="${escapeHtml(video.vtt_src)}">
                </video>
                <p class="muted" style="font-size:12px; margin-top:6px;">${escapeHtml(video.caption)}</p>
            </div>
        </details>
    `;
}

function _renderStepCard(step, guideData) {
    const links = guideData.links || {};
    const bodyHtml = step.html_miniapp || step.html || "";
    const shot = step.shot;
    const kzRows = (step.has_kz_address && guideData.kz_billing_address && guideData.kz_billing_address.rows) || [];
    const buttons = step.miniapp_buttons || [];

    return `
        <div class="guide-step-card">
            <div class="guide-step-head"><span class="guide-step-num">${escapeHtml(step.num)}</span><span>${escapeHtml(step.title)}</span></div>
            ${bodyHtml ? `<p class="muted">${bodyHtml}</p>` : ""}
            ${step.linux_cmd ? `<div class="sub-url-box" style="font-size:12px;">${escapeHtml(step.linux_cmd)}</div>` : ""}
            ${kzRows.length ? `
                <div class="guide-kv-list">
                    ${kzRows.map((row) => `
                        <div class="guide-kv-row"><span>${escapeHtml(row.label)}</span><span class="guide-kv-val"><code>${escapeHtml(row.display)}</code><button type="button" class="btn btn-sm guide-kv-copy" data-copy="${escapeHtml(row.copy)}">Копировать</button></span></div>
                    `).join("")}
                </div>
            ` : ""}
            ${(buttons.length || step.linux_cmd) ? `
                <div class="connect-pair">
                    ${step.linux_cmd ? `<button type="button" class="btn btn-sm" data-copy="${escapeHtml(step.linux_cmd)}">Копировать команду</button>` : ""}
                    ${buttons.map((b) => {
                        const url = links[b.link_key] || "";
                        const cls = b.primary ? "btn btn-primary btn-sm" : "btn btn-sm";
                        return url ? `<button type="button" class="${cls}" data-ext="${escapeHtml(url)}">${escapeHtml(b.label)}</button>` : "";
                    }).join("")}
                </div>
            ` : ""}
            ${shot ? `
                <button type="button" class="guide-shot-btn" data-shot="/app/assets/guides/${escapeHtml(shot.file)}" data-shot-title="${escapeHtml(shot.alt)}">
                    <img src="/app/assets/guides/${escapeHtml(shot.file)}" alt="${escapeHtml(shot.alt)}" loading="lazy">
                    <span class="guide-shot-hint">Увеличить</span>
                </button>
            ` : ""}
            ${step.note ? `<p class="muted">${step.note}</p>` : ""}
        </div>
    `;
}

function _renderPlatformGuideContent(sectionData, selectedMethodId, guideData) {
    if (!sectionData || !Array.isArray(sectionData.methods)) return "";
    const method = sectionData.methods.find((m) => m.id === selectedMethodId) || sectionData.methods[0];
    if (!method) return "";

    const parts = [];
    if (method.has_video) {
        parts.push(_renderVideoCard(guideData.video));
    }
    for (const c of (method.callouts || [])) {
        const cls = c.tone === "warn" ? "notice-box notice-warn" : "notice-box";
        parts.push(`<div class="${cls}"><span>${c.html}</span></div>`);
    }
    const methodSteps = method.steps || [];
    for (const st of methodSteps) {
        parts.push(_renderStepCard(st, guideData));
    }
    for (const [idx, st] of (sectionData.common_steps || []).entries()) {
        parts.push(_renderStepCard({ ...st, num: methodSteps.length + idx + 1 }, guideData));
    }
    return parts.join("");
}

function _formatDeviceLimitUpTo(count) {
    const n = Math.max(1, Number(count || 1));
    return n === 1 ? "до 1 устройства" : `до ${n} устройств`;
}

function _renderFaqContent(faqItems, deviceLimitPhrase) {
    const fallbackPhrase = _formatDeviceLimitUpTo(2);
    const phrase = String(deviceLimitPhrase || fallbackPhrase);
    return (faqItems || [])
        .map((item, idx) => {
            const rawAnswer = String(item.a_html || "");
            const answer = rawAnswer.includes("до {device_limit} устройств")
                ? rawAnswer.replace("до {device_limit} устройств", phrase)
                : rawAnswer.replace("{device_limit}", phrase);
            return `
                <details class="guide-details" ${idx === 0 ? "open" : ""}>
                    <summary class="guide-summary">
                        <span>${escapeHtml(item.q)}</span>
                        <span class="disclosure-pill"><span>Ответ</span><svg class="guide-video-chevron" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.5" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><polyline points="6 9 12 15 18 9"/></svg></span>
                    </summary>
                    <div class="guide-body">
                        <p class="muted">${answer}</p>
                    </div>
                </details>
            `;
        })
        .join("");
}

function _pauseGuideVideos(container) {
    if (!container) return;
    container.querySelectorAll("video").forEach((v) => {
        try {
            if (!v.paused) v.pause();
        } catch {
            // Non-critical
        }
    });
}

export function renderUserGuidesView(root, state, data, onBack) {
    const validTabs = ["ios", "android", "desktop", "faq"];
    if (!validTabs.includes(state.guideTab)) {
        if (state.platform === "android") state.guideTab = "android";
        else if (state.platform === "windows" || state.platform === "macos" || state.platform === "linux") state.guideTab = "desktop";
        else state.guideTab = "ios";
    }
    if (!state.guideIosMethod || state.guideIosMethod === "tf") state.guideIosMethod = "region";
    if (!state.guideAndroidMethod) state.guideAndroidMethod = "play";
    if (!state.guideDesktopMethod) {
        if (state.platform === "macos") state.guideDesktopMethod = "mac";
        else if (state.platform === "linux") state.guideDesktopMethod = "linux";
        else state.guideDesktopMethod = "win";
    }

    if (!_guidesDataCache) {
        root.innerHTML = `
            <div class="detail-header-nav">
                <button id="guidesBackBtn" type="button" class="btn btn-sm btn-ghost">← Назад</button>
                <span class="detail-sticky-meta">Центр инструкций</span>
            </div>
            <section class="card card-center"><div class="muted">Загрузка инструкций...</div></section>
        `;
        root.querySelector("#guidesBackBtn")?.addEventListener("click", onBack);
        loadGuidesData()
            .then(() => {
                if (root.isConnected && state.tab === "guides") {
                    renderUserGuidesView(root, state, data, onBack);
                }
            })
            .catch(() => {
                if (root.isConnected && state.tab === "guides") {
                    root.innerHTML = `
                        <div class="detail-header-nav">
                            <button id="guidesBackBtn" type="button" class="btn btn-sm btn-ghost">← Назад</button>
                            <span class="detail-sticky-meta">Центр инструкций</span>
                        </div>
                        <section class="card card-center">
                            <div class="muted">Не удалось загрузить инструкции</div>
                        </section>
                    `;
                    root.querySelector("#guidesBackBtn")?.addEventListener("click", onBack);
                }
            });
        return;
    }

    const guideData = _guidesDataCache;
    const std = (data && data.standard) || {};
    const wi = (data && data.wi) || {};
    const stdActive = Boolean(std.active);
    const wiActive = Boolean(wi.has_period || wi.active);
    const stdLimit = Number(std.device_limit || 2);
    const wiLimit = Number(wi.device_limit || 1);
    let faqDeviceLimit = _formatDeviceLimitUpTo(stdLimit);
    if (stdActive && wiActive) {
        faqDeviceLimit = stdLimit === wiLimit
            ? _formatDeviceLimitUpTo(stdLimit)
            : `${_formatDeviceLimitUpTo(stdLimit)} («Стандарт») и ${_formatDeviceLimitUpTo(wiLimit)} («Белый интернет»)`;
    } else if (wiActive && !stdActive) {
        faqDeviceLimit = _formatDeviceLimitUpTo(wiLimit);
    }

    let subTabsHtml = "";
    let contentHtml = "";

    if (state.guideTab === "ios") {
        const methods = guideData.ios?.methods || [];
        subTabsHtml = `
            <div class="filter-pills" role="group" aria-label="Способ установки iOS">
                ${methods.map((m) => `
                    <button type="button" class="pill-btn ${state.guideIosMethod === m.id ? "active" : ""}" aria-pressed="${state.guideIosMethod === m.id ? "true" : "false"}" data-ios-m="${escapeHtml(m.id)}">${escapeHtml(m.title)}</button>
                `).join("")}
            </div>
        `;
        contentHtml = _renderPlatformGuideContent(guideData.ios, state.guideIosMethod, guideData);
    } else if (state.guideTab === "android") {
        const methods = guideData.android?.methods || [];
        subTabsHtml = `
            <div class="filter-pills" role="group" aria-label="Способ установки Android">
                ${methods.map((m) => `
                    <button type="button" class="pill-btn ${state.guideAndroidMethod === m.id ? "active" : ""}" aria-pressed="${state.guideAndroidMethod === m.id ? "true" : "false"}" data-and-m="${escapeHtml(m.id)}">${escapeHtml(m.title)}</button>
                `).join("")}
            </div>
        `;
        contentHtml = _renderPlatformGuideContent(guideData.android, state.guideAndroidMethod, guideData);
    } else if (state.guideTab === "desktop") {
        const methods = guideData.desktop?.methods || [];
        subTabsHtml = `
            <div class="filter-pills" role="group" aria-label="Операционная система">
                ${methods.map((m) => `
                    <button type="button" class="pill-btn ${state.guideDesktopMethod === m.id ? "active" : ""}" aria-pressed="${state.guideDesktopMethod === m.id ? "true" : "false"}" data-desk-m="${escapeHtml(m.id)}">${escapeHtml(m.title)}</button>
                `).join("")}
            </div>
        `;
        contentHtml = _renderPlatformGuideContent(guideData.desktop, state.guideDesktopMethod, guideData);
    } else {
        contentHtml = _renderFaqContent(guideData.faq, faqDeviceLimit);
    }

    root.innerHTML = `
        <div class="detail-header-nav">
            <button id="guidesBackBtn" type="button" class="btn btn-sm btn-ghost">← Назад</button>
            <span class="detail-sticky-meta">Центр инструкций</span>
        </div>

        <section class="hero-title-group">
            <h1 class="hero-headline-lg">Инструкции</h1>
            <p class="hero-sub">Пошаговая установка и настройка на вашем устройстве</p>
        </section>

        <div class="seg-group" role="tablist" aria-label="Платформы">
            <button id="guideTab_ios" type="button" class="seg-btn seg-btn-with-icon ${state.guideTab === "ios" ? "active" : ""}" role="tab" aria-selected="${state.guideTab === "ios" ? "true" : "false"}" aria-controls="guideTabPanel" tabindex="${state.guideTab === "ios" ? "0" : "-1"}" data-gtab="ios">
                <svg class="seg-btn-icon" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.5" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><rect x="6" y="2" width="12" height="20" rx="2.5"/><line x1="12" y1="18" x2="12.01" y2="18"/></svg>
                <span>iOS</span>
            </button>
            <button id="guideTab_android" type="button" class="seg-btn seg-btn-with-icon ${state.guideTab === "android" ? "active" : ""}" role="tab" aria-selected="${state.guideTab === "android" ? "true" : "false"}" aria-controls="guideTabPanel" tabindex="${state.guideTab === "android" ? "0" : "-1"}" data-gtab="android">
                <svg class="seg-btn-icon" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.5" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><rect x="5" y="7" width="14" height="11" rx="2"/><path d="M8 7V5a4 4 0 0 1 8 0v2"/><line x1="9" y1="3" x2="7.5" y2="1.5"/><line x1="15" y1="3" x2="16.5" y2="1.5"/><line x1="9" y1="11" x2="9.01" y2="11"/><line x1="15" y1="11" x2="15.01" y2="11"/></svg>
                <span>Android</span>
            </button>
            <button id="guideTab_desktop" type="button" class="seg-btn seg-btn-with-icon ${state.guideTab === "desktop" ? "active" : ""}" role="tab" aria-selected="${state.guideTab === "desktop" ? "true" : "false"}" aria-controls="guideTabPanel" tabindex="${state.guideTab === "desktop" ? "0" : "-1"}" data-gtab="desktop">
                <svg class="seg-btn-icon" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.5" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><rect x="3" y="4" width="18" height="12" rx="2"/><line x1="2" y1="20" x2="22" y2="20"/></svg>
                <span>ПК / Mac</span>
            </button>
            <button id="guideTab_faq" type="button" class="seg-btn seg-btn-with-icon ${state.guideTab === "faq" ? "active" : ""}" role="tab" aria-selected="${state.guideTab === "faq" ? "true" : "false"}" aria-controls="guideTabPanel" tabindex="${state.guideTab === "faq" ? "0" : "-1"}" data-gtab="faq">
                <svg class="seg-btn-icon" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.5" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><circle cx="12" cy="12" r="10"/><path d="M9.09 9a3 3 0 0 1 5.83 1c0 2-3 3-3 3"/><line x1="12" y1="17" x2="12.01" y2="17"/></svg>
                <span>Вопросы</span>
            </button>
        </div>

        ${subTabsHtml}

        <div id="guideTabPanel" class="field" style="gap:12px;" role="tabpanel" aria-labelledby="guideTab_${state.guideTab}">
            ${contentHtml}
        </div>
    `;

    root.querySelector("#guidesBackBtn").addEventListener("click", () => {
        _pauseGuideVideos(root);
        onBack();
    });

    root.querySelectorAll("details").forEach((det) => {
        det.addEventListener("toggle", () => {
            if (!det.open) _pauseGuideVideos(det);
        });
    });

    const tablist = root.querySelector('[role="tablist"]');
    if (tablist) {
        tablist.addEventListener("keydown", (e) => {
            const tabs = Array.from(tablist.querySelectorAll('[role="tab"]'));
            if (!tabs.length) return;
            const idx = tabs.indexOf(document.activeElement);
            if (idx === -1) return;
            let next = -1;
            if (e.key === "ArrowRight") next = (idx + 1) % tabs.length;
            else if (e.key === "ArrowLeft") next = (idx - 1 + tabs.length) % tabs.length;
            else if (e.key === "Home") next = 0;
            else if (e.key === "End") next = tabs.length - 1;
            if (next !== -1) {
                e.preventDefault();
                const nextTab = tabs[next].dataset.gtab;
                _pauseGuideVideos(root);
                state.guideTab = nextTab;
                renderUserGuidesView(root, state, data, onBack);
                root.querySelector(`#guideTab_${nextTab}`)?.focus();
            }
        });
    }

    root.querySelectorAll("[data-gtab]").forEach((btn) => {
        btn.addEventListener("click", () => {
            _pauseGuideVideos(root);
            state.guideTab = btn.dataset.gtab;
            renderUserGuidesView(root, state, data, onBack);
        });
    });

    root.querySelectorAll("[data-ios-m]").forEach((btn) => {
        btn.addEventListener("click", () => {
            _pauseGuideVideos(root);
            state.guideIosMethod = btn.dataset.iosM;
            renderUserGuidesView(root, state, data, onBack);
            root.querySelector(`[data-ios-m="${state.guideIosMethod}"]`)?.focus();
        });
    });
    root.querySelectorAll("[data-and-m]").forEach((btn) => {
        btn.addEventListener("click", () => {
            _pauseGuideVideos(root);
            state.guideAndroidMethod = btn.dataset.andM;
            renderUserGuidesView(root, state, data, onBack);
            root.querySelector(`[data-and-m="${state.guideAndroidMethod}"]`)?.focus();
        });
    });
    root.querySelectorAll("[data-desk-m]").forEach((btn) => {
        btn.addEventListener("click", () => {
            _pauseGuideVideos(root);
            state.guideDesktopMethod = btn.dataset.deskM;
            renderUserGuidesView(root, state, data, onBack);
            root.querySelector(`[data-desk-m="${state.guideDesktopMethod}"]`)?.focus();
        });
    });

    root.querySelectorAll("[data-ext]").forEach((btn) => {
        btn.addEventListener("click", () => openExternalLink(btn.dataset.ext));
    });

    root.querySelectorAll("[data-copy]").forEach((btn) => {
        btn.addEventListener("click", () => copyText(btn.dataset.copy, "Скопировано"));
    });

    root.querySelectorAll("[data-shot]").forEach((btn) => {
        btn.addEventListener("click", () => _openImageModal(btn.dataset.shot, btn.dataset.shotTitle));
    });
}
