        const subUrl = window.location.origin + window.location.pathname.replace(/\/$/, "");

        // Populate dynamic deep links and visible address text
        const subUrlTextEl = document.getElementById("subUrlText");
        if (subUrlTextEl) subUrlTextEl.textContent = subUrl;

        function _openClientScheme(url) {
            const ua = navigator.userAgent || "";
            const isApple = /iPad|iPhone|iPod|Macintosh|MacIntel/i.test(ua);
            const isSafari = /^((?!chrome|android).)*safari/i.test(ua);
            if (isApple || isSafari) {
                window.location.href = url;
                return;
            }
            try {
                const iframe = document.createElement("iframe");
                iframe.style.display = "none";
                iframe.src = url;
                document.body.appendChild(iframe);
                window.setTimeout(function() {
                    try {
                        iframe.remove();
                    } catch (e) {
                        /* already detached */
                    }
                }, 2000);
            } catch (e) {
                window.location.href = url;
            }
        }

        const deepLinkHapp = document.getElementById("deepLinkHapp");
        if (deepLinkHapp) {
            deepLinkHapp.href = "happ://add/" + subUrl;
            deepLinkHapp.addEventListener("click", function(e) {
                e.preventDefault();
                _openClientScheme("happ://add/" + subUrl);
            });
        }

        const deepLinkIncy = document.getElementById("deepLinkIncy");
        if (deepLinkIncy) {
            deepLinkIncy.href = "incy://add/" + subUrl;
            deepLinkIncy.addEventListener("click", function(e) {
                e.preventDefault();
                _openClientScheme("incy://add/" + subUrl);
            });
        }

        function updateActiveClient(client) {
            const btnHapp = document.getElementById("deepLinkHapp");
            const btnIncy = document.getElementById("deepLinkIncy");
            if (!btnHapp || !btnIncy) return;

            if (client === "happ") {
                btnHapp.classList.add("btn-primary");
                btnHapp.classList.remove("btn-secondary");
                btnIncy.classList.add("btn-secondary");
                btnIncy.classList.remove("btn-primary");
            } else {
                btnIncy.classList.add("btn-primary");
                btnIncy.classList.remove("btn-secondary");
                btnHapp.classList.add("btn-secondary");
                btnHapp.classList.remove("btn-primary");
            }
        }

        const openClientParam = (new URLSearchParams(window.location.search).get("open") || "").toLowerCase();
        const hasExplicitClient = openClientParam === "happ" || openClientParam === "incy";
        if (hasExplicitClient) {
            updateActiveClient(openClientParam);
            _openClientScheme(openClientParam + "://add/" + subUrl);
        }

        let activePlatform = "ios";

        const _TRIGGER_COPY = {
            ios: "Видео и шаги смены региона App Store за 2 минуты",
            android: "Установка из Google Play или прямой APK без сервисов",
            windows: "Установка клиента для Windows и выбор режима работы",
            macos: "Установка образа .dmg или App Store на macOS",
            github: "Сборка и запуск AppImage / deb / rpm для Linux"
        };

        let preserveExplicitClient = hasExplicitClient;

        function switchPlatformTab(platform) {
            activePlatform = platform;
            const platforms = ["ios", "android", "windows", "macos", "github"];
            platforms.forEach(function(p) {
                const panel = document.getElementById("tab-" + p);
                const btnId = "tabBtn" + p.charAt(0).toUpperCase() + p.slice(1);
                const btn = document.getElementById(btnId);
                if (panel) panel.style.display = (p === platform) ? "block" : "none";
                if (btn) {
                    const isSelected = (p === platform);
                    btn.classList.toggle("active", isSelected);
                    btn.setAttribute("aria-selected", isSelected ? "true" : "false");
                    btn.setAttribute("tabindex", isSelected ? "0" : "-1");
                }
            });
            const triggerSub = document.getElementById("guidesTriggerSub");
            if (triggerSub && _TRIGGER_COPY[platform]) {
                triggerSub.textContent = _TRIGGER_COPY[platform];
            }
            if (preserveExplicitClient) {
                preserveExplicitClient = false;
            } else if (platform === "windows" || platform === "macos" || platform === "github") {
                updateActiveClient("happ");
            } else if (platform === "ios" || platform === "android") {
                updateActiveClient("incy");
            }
        }

        // Auto-detect device
        (function initDevice() {
            const ua = navigator.userAgent || "";
            const isMac = /(Macintosh)|(MacIntel)/i.test(ua);
            const isTouch = ("ontouchend" in document) || (navigator.maxTouchPoints > 0);
            const isIOS = /(iPad|iPhone|iPod)/i.test(ua) || (isMac && isTouch);

            if (isIOS && !window.MSStream) {
                switchPlatformTab("ios");
            } else if (/Android/i.test(ua)) {
                switchPlatformTab("android");
            } else if (isMac) {
                switchPlatformTab("macos");
            } else if (/Windows|Win32|Win64/i.test(ua)) {
                switchPlatformTab("windows");
            } else if (/Linux/i.test(ua) && !/Android/i.test(ua)) {
                switchPlatformTab("github");
            } else {
                switchPlatformTab("ios");
            }
        })();

        let copyResetTimer = null;
        let copyRemainingMs = 0;
        let copyShownAt = 0;
        const copyBtnTimers = new WeakMap();

        function hideCopyToast() {
            const toast = document.getElementById("copyToast");
            if (copyResetTimer) {
                clearTimeout(copyResetTimer);
                copyResetTimer = null;
            }
            copyRemainingMs = 0;
            if (!toast) return;
            if (typeof toast.hidePopover === "function" && toast.hasAttribute("popover")) {
                try {
                    if (toast.matches(":popover-open")) toast.hidePopover();
                } catch (e) {
                    // Fallback below
                }
            }
            toast.classList.remove("visible", "error");
            toast.hidden = true;
        }

        function startCopyToastTimer(ms) {
            if (copyResetTimer) {
                clearTimeout(copyResetTimer);
                copyResetTimer = null;
            }
            const delay = Math.max(800, Number(ms) || 2600);
            copyRemainingMs = delay;
            copyShownAt = Date.now();
            copyResetTimer = setTimeout(hideCopyToast, delay);
        }

        function pauseCopyToastTimer() {
            if (!copyResetTimer) return;
            clearTimeout(copyResetTimer);
            copyResetTimer = null;
            copyRemainingMs = Math.max(800, copyRemainingMs - (Date.now() - copyShownAt));
        }

        function showCopyToast(msg, isError) {
            const toast = document.getElementById("copyToast");
            const liveEl = document.getElementById("copyToastLive");
            if (liveEl) {
                liveEl.textContent = "";
                requestAnimationFrame(function() { liveEl.textContent = msg; });
            }
            if (!toast) return;

            toast.innerHTML = "";
            const msgSpan = document.createElement("span");
            msgSpan.className = "copy-toast-msg";
            msgSpan.textContent = msg;

            const closeBtn = document.createElement("button");
            closeBtn.type = "button";
            closeBtn.className = "copy-toast-close";
            closeBtn.setAttribute("popovertarget", "copyToast");
            closeBtn.setAttribute("popovertargetaction", "hide");
            closeBtn.setAttribute("aria-label", "Закрыть уведомление");
            closeBtn.textContent = "×";
            closeBtn.addEventListener("click", function(e) {
                e.stopPropagation();
                hideCopyToast();
            });

            toast.appendChild(msgSpan);
            toast.appendChild(closeBtn);
            toast.classList.toggle("error", Boolean(isError));
            toast.hidden = false;

            if (typeof toast.showPopover === "function" && toast.hasAttribute("popover")) {
                try {
                    if (toast.matches(":popover-open")) toast.hidePopover();
                    toast.showPopover();
                } catch (e) {
                    toast.classList.add("visible");
                }
            } else {
                toast.classList.add("visible");
            }

            toast.onmouseenter = pauseCopyToastTimer;
            toast.onmouseleave = function() {
                if (!toast.hidden && !toast.contains(document.activeElement)) {
                    startCopyToastTimer(copyRemainingMs);
                }
            };
            toast.onfocusin = pauseCopyToastTimer;
            toast.onfocusout = function(e) {
                if (!toast.hidden && !toast.contains(e.relatedTarget)) {
                    startCopyToastTimer(copyRemainingMs);
                }
            };

            startCopyToastTimer(isError ? 3600 : 2600);
        }

        function fallbackCopyText(text) {
            try {
                const ta = document.createElement("textarea");
                ta.value = text;
                ta.style.position = "fixed";
                ta.style.left = "-9999px";
                ta.style.top = "-9999px";
                ta.style.opacity = "0";
                ta.setAttribute("readonly", "");
                document.body.appendChild(ta);
                ta.focus();
                ta.select();
                const ok = document.execCommand("copy");
                document.body.removeChild(ta);
                return ok;
            } catch (e) {
                return false;
            }
        }

        function copyLink(btnEl) {
            const btn = btnEl && btnEl.nodeType === 1 ? btnEl : document.getElementById("copyUrlBtn");
            const targetUrl = (btn && btn.dataset && btn.dataset.copyUrl) ? btn.dataset.copyUrl : subUrl;
            const toastMsg = (btn && btn.dataset && btn.dataset.copyToast) ? btn.dataset.copyToast : "Адрес подключения скопирован в буфер";
            const label = btn ? (btn.querySelector(".copy-btn-label") || document.getElementById("copyBtnLabel")) : document.getElementById("copyBtnLabel");

            function onCopySuccess() {
                if (label) label.textContent = "Скопировано";
                if (btn) {
                    btn.classList.add("copied");
                    const prevT = copyBtnTimers.get(btn);
                    if (prevT) clearTimeout(prevT);
                    copyBtnTimers.set(btn, setTimeout(function() {
                        if (label) label.textContent = "Скопировать";
                        btn.classList.remove("copied");
                    }, 2200));
                }
                showCopyToast(toastMsg, false);
            }

            function onCopyFail() {
                showCopyToast("Не удалось скопировать. Выделите адрес вручную", true);
            }

            if (navigator.clipboard && navigator.clipboard.writeText) {
                try {
                    navigator.clipboard.writeText(targetUrl).then(onCopySuccess).catch(function() {
                        if (fallbackCopyText(targetUrl)) {
                            onCopySuccess();
                        } else {
                            onCopyFail();
                        }
                    });
                } catch (e) {
                    if (fallbackCopyText(targetUrl)) {
                        onCopySuccess();
                    } else {
                        onCopyFail();
                    }
                }
            } else {
                if (fallbackCopyText(targetUrl)) {
                    onCopySuccess();
                } else {
                    onCopyFail();
                }
            }
        }

        (function initSupportAccordion() {
            const accordion = document.getElementById("supportAccordion");
            if (!accordion) return;
            accordion.addEventListener("toggle", function() {
                if (!accordion.open) return;
                const input = document.getElementById("supportContact");
                if (input) {
                    if (window.requestAnimationFrame) {
                        requestAnimationFrame(function() { input.focus(); });
                    } else {
                        input.focus();
                    }
                }
            });
        })();

        async function submitSupportReport(event) {
            event.preventDefault();
            const contactInput = document.getElementById("supportContact");
            const messageInput = document.getElementById("supportMessage");
            const submitBtn = document.getElementById("supportSubmitBtn");
            const statusMsg = document.getElementById("supportStatusMsg");
            if (!contactInput || !messageInput || !submitBtn || !statusMsg) return;

            const contact = contactInput.value.trim();
            const message = messageInput.value.trim();
            if (contact.length < 3) {
                statusMsg.textContent = "Укажите контакт для связи (минимум 3 символа)";
                statusMsg.className = "support-status-msg error";
                statusMsg.style.display = "block";
                return;
            }
            if (message.length < 5) {
                statusMsg.textContent = "Опишите вопрос подробнее (минимум 5 символов)";
                statusMsg.className = "support-status-msg error";
                statusMsg.style.display = "block";
                return;
            }

            submitBtn.disabled = true;
            submitBtn.innerHTML = '<div class="support-spinner"></div><span>Отправка...</span>';
            statusMsg.style.display = "none";

            try {
                const reportUrl = window.location.pathname.replace(/\/$/, "") + "/report";
                const response = await fetch(reportUrl, {
                    method: "POST",
                    headers: { "Content-Type": "application/json" },
                    body: JSON.stringify({ contact: contact, message: message })
                });

                const data = await response.json().catch(() => ({}));
                if (response.ok && data.ok) {
                    statusMsg.innerHTML = '<span>Обращение отправлено. Оператор ответит по указанному контакту</span><br><button type="button" class="support-reset-btn" onclick="resetSupportForm()">Отправить ещё сообщение</button>';
                    statusMsg.className = "support-status-msg success";
                    statusMsg.style.display = "block";
                    contactInput.disabled = true;
                    messageInput.disabled = true;
                    submitBtn.style.display = "none";
                } else {
                    const errText = data.error || "Не удалось отправить. Попробуйте позже.";
                    statusMsg.textContent = errText;
                    statusMsg.className = "support-status-msg error";
                    statusMsg.style.display = "block";
                    submitBtn.disabled = false;
                    submitBtn.innerHTML = '<span>Отправить</span>';
                }
            } catch (err) {
                statusMsg.textContent = "Ошибка сети при отправке. Пожалуйста, проверьте соединение.";
                statusMsg.className = "support-status-msg error";
                statusMsg.style.display = "block";
                submitBtn.disabled = false;
                submitBtn.innerHTML = '<span>Отправить</span>';
            }
        }

        function resetSupportForm() {
            const contactInput = document.getElementById("supportContact");
            const messageInput = document.getElementById("supportMessage");
            const submitBtn = document.getElementById("supportSubmitBtn");
            const statusMsg = document.getElementById("supportStatusMsg");
            if (contactInput) {
                contactInput.disabled = false;
                contactInput.value = "";
            }
            if (messageInput) {
                messageInput.disabled = false;
                messageInput.value = "";
            }
            if (submitBtn) {
                submitBtn.disabled = false;
                submitBtn.style.display = "";
                submitBtn.innerHTML = '<span>Отправить</span>';
            }
            if (statusMsg) {
                statusMsg.style.display = "none";
                statusMsg.innerHTML = "";
            }
            if (contactInput) contactInput.focus();
        }
    
        function _scrollTopSmooth() {
            const reduce = window.matchMedia && window.matchMedia("(prefers-reduced-motion: reduce)").matches;
            window.scrollTo({ top: 0, behavior: reduce ? "auto" : "smooth" });
        }

        function openGuidesTab(platform) {
            const main = document.getElementById("mainView");
            const guides = document.getElementById("guidesView");
            if (main) main.classList.add("view-hidden");
            if (guides) guides.classList.remove("view-hidden");
            if (platform) switchGuideTab(platform);
            window.location.hash = "guides";
            _scrollTopSmooth();
        }

        function openGuidesCurrentTab() {
            let guideTab = "ios";
            if (activePlatform === "android") {
                guideTab = "android";
            } else if (activePlatform === "windows" || activePlatform === "macos" || activePlatform === "github") {
                guideTab = "desktop";
            }
            openGuidesTab(guideTab);
            if (activePlatform === "macos") {
                switchDesktopMethod("mac");
            } else if (activePlatform === "windows") {
                switchDesktopMethod("win");
            } else if (activePlatform === "github") {
                switchDesktopMethod("linux");
            }
        }

        function pauseGuideVideos(scope) {
            const root = scope || document;
            root.querySelectorAll("video").forEach(function(v) {
                try {
                    if (!v.paused) v.pause();
                } catch (e) {
                    // Non-critical
                }
            });
        }

        function closeGuidesTab() {
            pauseGuideVideos();
            const main = document.getElementById("mainView");
            const guides = document.getElementById("guidesView");
            if (guides) guides.classList.add("view-hidden");
            if (main) main.classList.remove("view-hidden");
            if (window.location.hash === "#guides") {
                history.replaceState(null, document.title, window.location.pathname + window.location.search);
            }
            _scrollTopSmooth();
        }

        function switchGuideTab(tab) {
            pauseGuideVideos();
            const tabs = ["ios", "android", "desktop", "faq"];
            tabs.forEach(function(t) {
                const btn = document.getElementById("guideNavBtn" + t.charAt(0).toUpperCase() + t.slice(1));
                const sec = document.getElementById("guideSection" + t.charAt(0).toUpperCase() + t.slice(1));
                const isActive = (t === tab);
                if (btn) {
                    btn.classList.toggle("active", isActive);
                    btn.setAttribute("aria-selected", isActive ? "true" : "false");
                    btn.setAttribute("tabindex", isActive ? "0" : "-1");
                }
                if (sec) sec.style.display = isActive ? "block" : "none";
            });
        }

        function switchIosMethod(method) {
            pauseGuideVideos();
            const methods = {
                "region": { btn: "tabBtnIosRegion", sec: "iosSubGuideRegion" },
                "newid": { btn: "tabBtnIosNewId", sec: "iosSubGuideNewId" }
            };
            Object.keys(methods).forEach(function(k) {
                const b = document.getElementById(methods[k].btn);
                const s = document.getElementById(methods[k].sec);
                const isActive = (k === method);
                if (b) {
                    b.classList.toggle("active", isActive);
                    b.setAttribute("aria-selected", isActive ? "true" : "false");
                    b.setAttribute("tabindex", isActive ? "0" : "-1");
                }
                if (s) s.style.display = isActive ? "block" : "none";
            });
            const step1Num = document.getElementById("iosCommonStep1Num");
            const step2Num = document.getElementById("iosCommonStep2Num");
            if (step1Num && step2Num) {
                if (method === "region") {
                    step1Num.textContent = "5";
                    step2Num.textContent = "6";
                } else {
                    step1Num.textContent = "3";
                    step2Num.textContent = "4";
                }
            }
        }

        function switchAndroidMethod(method) {
            const btnPlay = document.getElementById("tabBtnAndroidPlay");
            const btnApk = document.getElementById("tabBtnAndroidApk");
            const secPlay = document.getElementById("androidSubPlay");
            const secApk = document.getElementById("androidSubApk");
            const isPlay = (method === "play");
            if (btnPlay) {
                btnPlay.classList.toggle("active", isPlay);
                btnPlay.setAttribute("aria-selected", isPlay ? "true" : "false");
                btnPlay.setAttribute("tabindex", isPlay ? "0" : "-1");
            }
            if (btnApk) {
                btnApk.classList.toggle("active", !isPlay);
                btnApk.setAttribute("aria-selected", !isPlay ? "true" : "false");
                btnApk.setAttribute("tabindex", !isPlay ? "0" : "-1");
            }
            if (secPlay) secPlay.style.display = isPlay ? "block" : "none";
            if (secApk) secApk.style.display = !isPlay ? "block" : "none";
        }

        function switchDesktopMethod(method) {
            const btnWin = document.getElementById("tabBtnDesktopWin");
            const btnMac = document.getElementById("tabBtnDesktopMac");
            const btnLinux = document.getElementById("tabBtnDesktopLinux");
            const secWin = document.getElementById("desktopSubWin");
            const secMac = document.getElementById("desktopSubMac");
            const secLinux = document.getElementById("desktopSubLinux");
            const isWin = (method === "win");
            const isMac = (method === "mac");
            const isLinux = (method === "linux");
            if (btnWin) {
                btnWin.classList.toggle("active", isWin);
                btnWin.setAttribute("aria-selected", isWin ? "true" : "false");
                btnWin.setAttribute("tabindex", isWin ? "0" : "-1");
            }
            if (btnMac) {
                btnMac.classList.toggle("active", isMac);
                btnMac.setAttribute("aria-selected", isMac ? "true" : "false");
                btnMac.setAttribute("tabindex", isMac ? "0" : "-1");
            }
            if (btnLinux) {
                btnLinux.classList.toggle("active", isLinux);
                btnLinux.setAttribute("aria-selected", isLinux ? "true" : "false");
                btnLinux.setAttribute("tabindex", isLinux ? "0" : "-1");
            }
            if (secWin) secWin.style.display = isWin ? "block" : "none";
            if (secMac) secMac.style.display = isMac ? "block" : "none";
            if (secLinux) secLinux.style.display = isLinux ? "block" : "none";
        }

        document.querySelectorAll('[role="tablist"]').forEach(function(tablist) {
            tablist.addEventListener("keydown", function(e) {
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
                    tabs[next].focus();
                    tabs[next].click();
                }
            });
        });

        function copyGuideField(text, btn) {
            if (!btn || btn.classList.contains("copied") || btn.classList.contains("copy-failed")) return;
            const originalHtml = btn.getAttribute("data-original-html") || btn.innerHTML;
            btn.setAttribute("data-original-html", originalHtml);
            btn.classList.add("copied");

            function onSuccess() {
                btn.innerHTML = '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" style="width:11px;height:11px;"><polyline points="20 6 9 17 4 12"/></svg><span class="copy-lbl">Скопировано</span>';
                setTimeout(function() {
                    btn.classList.remove("copied");
                    btn.innerHTML = btn.getAttribute("data-original-html") || originalHtml;
                    btn.removeAttribute("data-original-html");
                }, 1400);
            }

            function onFail() {
                btn.classList.remove("copied");
                btn.classList.add("copy-failed");
                btn.innerHTML = '<span class="copy-lbl" style="color:var(--negative);">Ошибка</span>';
                setTimeout(function() {
                    btn.classList.remove("copy-failed");
                    btn.innerHTML = btn.getAttribute("data-original-html") || originalHtml;
                    btn.removeAttribute("data-original-html");
                }, 1400);
            }

            try {
                if (navigator.clipboard && navigator.clipboard.writeText) {
                    navigator.clipboard.writeText(text).then(onSuccess).catch(function() {
                        if (fallbackCopyText(text)) {
                            onSuccess();
                        } else {
                            onFail();
                        }
                    });
                } else {
                    if (fallbackCopyText(text)) {
                        onSuccess();
                    } else {
                        onFail();
                    }
                }
            } catch (e) {
                if (fallbackCopyText(text)) {
                    onSuccess();
                } else {
                    onFail();
                }
            }
        }

        function markImgLoaded(img) {
            if (!img) return;
            img.classList.add("loaded");
            const w = img.closest(".guide-screenshot-wrapper");
            if (w) w.classList.add("img-loaded");
        }

        function openImageLightbox(imgSrc, imgAlt) {
            const lightbox = document.getElementById("imageLightbox");
            const img = document.getElementById("lightboxImg");
            const caption = document.getElementById("lightboxCaption");
            if (!lightbox || !img) return;
            img.src = imgSrc;
            img.alt = imgAlt || "";
            img.classList.remove("zoomed");
            if (caption) caption.textContent = imgAlt || "Скриншот настройки";
            if (typeof lightbox.showModal === "function") {
                if (!lightbox.open) lightbox.showModal();
            } else {
                lightbox.setAttribute("open", "");
            }
            const closeBtn = lightbox.querySelector(".lightbox-close-btn");
            if (closeBtn) closeBtn.focus();
        }

        function closeImageLightbox() {
            const lightbox = document.getElementById("imageLightbox");
            if (!lightbox) return;
            const isOpen = lightbox.open || lightbox.hasAttribute("open");
            if (!isOpen) return;
            if (typeof lightbox.close === "function") {
                lightbox.close();
            } else {
                lightbox.removeAttribute("open");
            }
        }

        function toggleLightboxZoom(event) {
            if (event) event.stopPropagation();
            const img = document.getElementById("lightboxImg");
            if (img) img.classList.toggle("zoomed");
        }

        const lightboxModal = document.getElementById("imageLightbox");
        if (lightboxModal) {
            lightboxModal.addEventListener("close", function() {
                lightboxModal.returnValue = "";
                const img = document.getElementById("lightboxImg");
                if (img) img.classList.remove("zoomed");
            });

            if (!("closedBy" in HTMLDialogElement.prototype)) {
                const isOutsideDialog = function(e, dialog) {
                    const r = dialog.getBoundingClientRect();
                    return e.clientX < r.left || e.clientX > r.right || e.clientY < r.top || e.clientY > r.bottom;
                };
                let pressedOutside = false;
                lightboxModal.addEventListener("pointerdown", function(e) {
                    pressedOutside = isOutsideDialog(e, lightboxModal);
                });
                lightboxModal.addEventListener("pointerup", function(e) {
                    if (pressedOutside && isOutsideDialog(e, lightboxModal)) {
                        closeImageLightbox();
                    }
                    pressedOutside = false;
                });
            }
        }

        document.addEventListener("keydown", function(e) {
            if (e.key === "Enter" || e.key === " ") {
                const wrapper = e.target.closest && e.target.closest(".guide-screenshot-wrapper");
                if (wrapper) {
                    e.preventDefault();
                    const img = wrapper.querySelector("img");
                    if (img && img.src) {
                        openImageLightbox(img.src, img.alt);
                    }
                }
            }
        });

        document.addEventListener("click", function(e) {
            const img = e.target.closest(".guide-real-screenshot") || (e.target.closest(".guide-screenshot-wrapper") ? e.target.closest(".guide-screenshot-wrapper").querySelector("img") : null);
            if (img && img.src) {
                openImageLightbox(img.src, img.alt);
            }
        });

        window.addEventListener("hashchange", function() {
            const guides = document.getElementById("guidesView");
            if (window.location.hash === "#guides") {
                if (guides && guides.classList.contains("view-hidden")) {
                    openGuidesCurrentTab();
                }
            } else if (!window.location.hash) {
                if (guides && !guides.classList.contains("view-hidden")) {
                    closeGuidesTab();
                }
            }
        });

        if (window.location.hash === "#guides") {
            openGuidesCurrentTab();
        }

        // Initialize any cached images that loaded before DOMContentLoaded
        document.querySelectorAll(".guide-real-screenshot").forEach(function(img) {
            if (img.complete && img.naturalWidth > 0) {
                markImgLoaded(img);
            }
        });

        document.querySelectorAll("details.guide-video-details, #guidesView details").forEach(function(det) {
            det.addEventListener("toggle", function() {
                if (!det.open) pauseGuideVideos(det);
            });
        });
