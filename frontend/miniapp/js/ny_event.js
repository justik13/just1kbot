/**
 * Modular Winter 2026 theme controller, snowfall canvas, year-in-review story,
 * horizontal prize-roll reveal, and festive celebration effects.
 */

import { api } from "./api.js?v=2.8.0";
import { copyText, escapeHtml, openExternalLink, setOverlayBackButton, showToast } from "./ui.js?v=2.8.0";

const GIFT_ASSET_URL = "/app/assets/img/ny_gift_3d.jpg?v=2.8.0";
const SNOW_STORAGE_KEY = "j1k_ny2026_snow_enabled";

const _MONTHS_GEN = [
    "",
    "января",
    "февраля",
    "марта",
    "апреля",
    "мая",
    "июня",
    "июля",
    "августа",
    "сентября",
    "октября",
    "ноября",
    "декабря",
];

const _ICONS = {
    chevronLeft: `<svg class="icon-svg" aria-hidden="true" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.5" stroke-linecap="round" stroke-linejoin="round"><polyline points="15 18 9 12 15 6"/></svg>`,
    chevronRight: `<svg class="icon-svg" aria-hidden="true" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.5" stroke-linecap="round" stroke-linejoin="round"><polyline points="9 18 15 12 9 6"/></svg>`,
    copy: `<svg class="icon-svg" aria-hidden="true" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.5" stroke-linecap="round" stroke-linejoin="round"><rect x="9" y="9" width="13" height="13" rx="2"/><path d="M5 15H4a2 2 0 0 1-2-2V4a2 2 0 0 1 2-2h9a2 2 0 0 1 2 2v1"/></svg>`,
    share: `<svg class="icon-svg" aria-hidden="true" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.5" stroke-linecap="round" stroke-linejoin="round"><circle cx="18" cy="5" r="3"/><circle cx="6" cy="12" r="3"/><circle cx="18" cy="19" r="3"/><line x1="8.59" y1="13.51" x2="15.42" y2="17.49"/><line x1="15.41" y1="6.51" x2="8.59" y2="10.49"/></svg>`,
    gift: `<svg class="icon-svg" aria-hidden="true" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.5" stroke-linecap="round" stroke-linejoin="round"><polyline points="20 12 20 22 4 22 4 12"/><rect x="2" y="7" width="20" height="5"/><line x1="12" y1="22" x2="12" y2="7"/><path d="M12 7H7.5a2.5 2.5 0 0 1 0-5C11 2 12 7 12 7z"/><path d="M12 7h4.5a2.5 2.5 0 0 0 0-5C13 2 12 7 12 7z"/></svg>`,
    phone: `<svg class="icon-svg" aria-hidden="true" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.5" stroke-linecap="round" stroke-linejoin="round"><rect x="5" y="2" width="14" height="20" rx="2"/><line x1="12" y1="18" x2="12.01" y2="18"/></svg>`,
    desktop: `<svg class="icon-svg" aria-hidden="true" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.5" stroke-linecap="round" stroke-linejoin="round"><rect x="2" y="3" width="20" height="14" rx="2"/><line x1="8" y1="21" x2="16" y2="21"/><line x1="12" y1="17" x2="12" y2="21"/></svg>`,
    crest: `<svg class="ny-crest-emblem" aria-hidden="true" viewBox="0 0 56 56" fill="none" stroke="currentColor" stroke-width="1.5" stroke-linecap="round" stroke-linejoin="round"><circle cx="28" cy="28" r="24" stroke-opacity="0.28"/><path d="M28 8v40M10.7 18l34.6 20M45.3 18L10.7 38" stroke-opacity="0.65"/><polygon points="28 14 32.2 22.8 42 24.2 35 31 36.6 40.6 28 36 19.4 40.6 21 31 14 24.2 23.8 22.8" fill="currentColor" fill-opacity="0.16"/></svg>`,
};

const _DAY_MS = 86_400_000;
let _countdownTimerId = null;
let _countdownBoundVis = false;

function _daysUntilLocalNewYear(targetYear, now = null) {
    const targetY = Math.max(2027, Number(targetYear) || 2027);
    if (now === null && typeof globalThis.Temporal?.Now?.plainDateISO === "function") {
        try {
            const today = globalThis.Temporal.Now.plainDateISO();
            const target = globalThis.Temporal.PlainDate.from({
                year: targetY,
                month: 1,
                day: 1,
                calendar: "iso8601",
            });
            return today.until(target, { largestUnit: "day" }).days;
        } catch {
            /* fallback to calendar UTC arithmetic below */
        }
    }
    const ref = now instanceof Date ? now : new Date();
    const todayUtc = Date.UTC(ref.getFullYear(), ref.getMonth(), ref.getDate());
    const targetUtc = Date.UTC(targetY, 0, 1);
    return Math.round((targetUtc - todayUtc) / _DAY_MS);
}

export function getNewYearCountdown(targetYear = 2027, now = null) {
    const nextYear = Math.max(2027, Number(targetYear) || 2027);
    const days = _daysUntilLocalNewYear(nextYear, now);
    if (days <= 0) {
        return {
            days: 0,
            arrived: true,
            label: `С ${nextYear} годом!`,
            heading: `С наступившим ${nextYear} годом`,
        };
    }
    const daysWord = pluralRu(days, ["день", "дня", "дней"]);
    return {
        days,
        arrived: false,
        label: `До ${nextYear}: ${days} ${daysWord}`,
        heading: `С наступающим ${nextYear} годом`,
    };
}

function _stopCountdownTimer() {
    if (_countdownTimerId !== null) {
        clearTimeout(_countdownTimerId);
        _countdownTimerId = null;
    }
}

function _syncCountdownNodes() {
    const nodes = document.querySelectorAll("[data-ny-countdown]");
    if (!nodes.length) return false;
    for (const el of nodes) {
        const targetYear = Number(el.dataset.targetYear || 2027);
        const cd = getNewYearCountdown(targetYear);
        const role = el.dataset.nyCountdown;
        if (role === "banner-badge") {
            el.textContent = cd.label;
            el.classList.toggle("is-reward", cd.arrived);
        } else if (role === "modal-badge") {
            el.textContent = cd.label;
            el.classList.toggle("chip-ok", cd.arrived);
            el.classList.toggle("ny-chip-ruby", !cd.arrived);
        } else if (role === "heading") {
            el.textContent = cd.heading;
        }
    }
    return true;
}

function _scheduleCountdownRefresh() {
    _stopCountdownTimer();
    if (document.hidden || !document.querySelector("[data-ny-countdown]")) return;
    const now = new Date();
    const nextMidnight = new Date(now.getFullYear(), now.getMonth(), now.getDate() + 1, 0, 0, 0, 60);
    const ms = Math.max(1000, Math.min(3_600_000, nextMidnight.getTime() - now.getTime()));
    _countdownTimerId = setTimeout(() => {
        _countdownTimerId = null;
        if (_syncCountdownNodes()) _scheduleCountdownRefresh();
    }, ms);
    if (!_countdownBoundVis) {
        _countdownBoundVis = true;
        document.addEventListener("visibilitychange", () => {
            if (document.hidden) {
                _stopCountdownTimer();
            } else if (_syncCountdownNodes()) {
                _scheduleCountdownRefresh();
            }
        });
    }
}

export function pluralRu(n, forms) {
    const abs = Math.abs(Math.round(Number(n) || 0));
    const mod10 = abs % 10;
    const mod100 = abs % 100;
    if (mod10 === 1 && mod100 !== 11) return forms[0];
    if (mod10 >= 2 && mod10 <= 4 && (mod100 < 10 || mod100 >= 20)) return forms[1];
    return forms[2];
}

export function formatGenitiveMonthYear(isoString) {
    if (!isoString) return "";
    const dt = new Date(isoString);
    if (Number.isNaN(dt.getTime())) return "";
    const m = _MONTHS_GEN[dt.getMonth() + 1] || "";
    return m ? `${m} ${dt.getFullYear()}` : "";
}

export function formatTrafficGb(bytes) {
    const val = Math.max(0, Number(bytes) || 0);
    if (val === 0) return "0 ГБ";
    const gb = val / (1024 ** 3);
    if (gb < 0.1) return `${Math.max(1, Math.round(val / (1024 ** 2)))} МБ`;
    return `${gb.toFixed(1)} ГБ`;
}

function _prefersReducedMotion() {
    return Boolean(window.matchMedia && window.matchMedia("(prefers-reduced-motion: reduce)").matches);
}

function _triggerHaptic(kind) {
    try {
        const hf = window.Telegram && window.Telegram.WebApp && window.Telegram.WebApp.HapticFeedback;
        if (!hf) return;
        if (kind === "tick") hf.selectionChanged?.();
        else if (kind === "success") hf.notificationOccurred?.("success");
    } catch {
        /* ignore outside Telegram */
    }
}

function _readCanvasPalette() {
    const st = getComputedStyle(document.documentElement);
    const parseTriplet = (prop, fallback) => {
        const raw = st.getPropertyValue(prop).trim();
        const parts = raw.split(",").map((x) => Number(x.trim()));
        return parts.length === 3 && parts.every(Number.isFinite) ? parts : fallback;
    };
    return {
        flake: parseTriplet("--ny-canvas-flake-rgb", [245, 248, 253]),
        bokehA: parseTriplet("--ny-canvas-bokeh-a-rgb", [242, 120, 144]),
        bokehB: parseTriplet("--ny-canvas-bokeh-b-rgb", [230, 238, 250]),
        gold: parseTriplet("--ny-canvas-gold-rgb", [246, 202, 108]),
        emerald: parseTriplet("--ny-canvas-emerald-rgb", [63, 216, 159]),
    };
}

/* =========================================================
   CALM WEIGHTLESS SNOWFALL CONTROLLER
   ========================================================= */
const _snow = {
    festiveActive: false,
    enabled: !_prefersReducedMotion(),
    rafId: null,
    lastTime: 0,
    lastDraw: 0,
    flakes: [],
    bokeh: [],
    initialized: false,
};

try {
    const stored = localStorage.getItem(SNOW_STORAGE_KEY);
    if (stored === "0") _snow.enabled = false;
    else if (stored === "1") _snow.enabled = true;
} catch {
    /* storage blocked */
}

function _snowIsRunning() {
    return _snow.festiveActive && _snow.enabled && !_modal.open && !document.hidden && !_prefersReducedMotion();
}

function _spawnBokeh(w, h) {
    const specs = [
        { x: 0.86, y: 0.14, r: 46, isB: false, a: 0.08 },
        { x: 0.78, y: 0.24, r: 28, isB: true, a: 0.05 },
        { x: 0.14, y: 0.30, r: 36, isB: false, a: 0.06 },
        { x: 0.90, y: 0.68, r: 42, isB: false, a: 0.05 },
    ];
    return specs.map((b, i) => ({
        x: b.x * w,
        y: b.y * h,
        r: b.r,
        isB: b.isB,
        baseAlpha: b.a,
        phase: i * 1.4,
    }));
}

function _spawnFlake(w, h, randomY = true) {
    const p = Math.random();
    if (p < 0.18) {
        return {
            kind: "crystal",
            x: Math.random() * w,
            y: randomY ? Math.random() * h : -14,
            r: 5.0 + Math.random() * 4.2,
            vy: 11 + Math.random() * 9,
            vx: (Math.random() - 0.5) * 4,
            alpha: 0.28 + Math.random() * 0.24,
            angle: Math.random() * Math.PI * 2,
            vrot: (Math.random() - 0.5) * 0.24,
            phase: Math.random() * Math.PI * 2,
        };
    }
    if (p < 0.58) {
        return {
            kind: "bokeh",
            x: Math.random() * w,
            y: randomY ? Math.random() * h : -10,
            r: 2.2 + Math.random() * 2.6,
            vy: 14 + Math.random() * 11,
            vx: (Math.random() - 0.5) * 5,
            alpha: 0.40 + Math.random() * 0.30,
            phase: Math.random() * Math.PI * 2,
        };
    }
    return {
        kind: "powder",
        x: Math.random() * w,
        y: randomY ? Math.random() * h : -4,
        r: 1.0 + Math.random() * 1.1,
        vy: 8 + Math.random() * 7,
        vx: (Math.random() - 0.5) * 3,
        alpha: 0.30 + Math.random() * 0.30,
        phase: Math.random() * Math.PI * 2,
    };
}

function _initSnowCanvas() {
    if (_snow.initialized) return;
    const canvas = document.getElementById("nySnowCanvas");
    if (!canvas) return;
    const ctx = canvas.getContext("2d");
    if (!ctx) return;
    _snow.initialized = true;
    const palette = _readCanvasPalette();
    let lastW = 0;
    let lastH = 0;
    let resizeTimer = null;

    const buildRadialSprite = (rgb, size = 32) => {
        const off = document.createElement("canvas");
        off.width = size;
        off.height = size;
        const octx = off.getContext("2d");
        if (!octx) return null;
        const half = size / 2;
        const g = octx.createRadialGradient(half, half, 0, half, half, half);
        g.addColorStop(0, `rgba(${rgb[0]}, ${rgb[1]}, ${rgb[2]}, 1)`);
        g.addColorStop(1, `rgba(${rgb[0]}, ${rgb[1]}, ${rgb[2]}, 0)`);
        octx.fillStyle = g;
        octx.beginPath();
        octx.arc(half, half, half, 0, Math.PI * 2);
        octx.fill();
        return off;
    };
    const buildCrystalSprite = (rgb, size = 40) => {
        const off = document.createElement("canvas");
        off.width = size;
        off.height = size;
        const octx = off.getContext("2d");
        if (!octx) return null;
        const half = size / 2;
        const radius = size * 0.44;
        octx.translate(half, half);
        octx.strokeStyle = `rgba(${rgb[0]}, ${rgb[1]}, ${rgb[2]}, 1)`;
        octx.lineWidth = 2.1;
        octx.lineCap = "round";
        for (let i = 0; i < 6; i++) {
            const a = (i * Math.PI) / 3;
            const cx = Math.cos(a);
            const sy = Math.sin(a);
            octx.beginPath();
            octx.moveTo(0, 0);
            octx.lineTo(cx * radius, sy * radius);
            octx.stroke();
            const bx = cx * radius * 0.62;
            const by = sy * radius * 0.62;
            const wing = radius * 0.28;
            octx.beginPath();
            octx.moveTo(bx, by);
            octx.lineTo(bx + Math.cos(a + 0.62) * wing, by + Math.sin(a + 0.62) * wing);
            octx.moveTo(bx, by);
            octx.lineTo(bx + Math.cos(a - 0.62) * wing, by + Math.sin(a - 0.62) * wing);
            octx.stroke();
        }
        return off;
    };
    const flakeBokehSprite = buildRadialSprite(palette.flake, 32);
    const ambientBokehASprite = buildRadialSprite(palette.bokehA, 64);
    const ambientBokehBSprite = buildRadialSprite(palette.bokehB, 64);
    const crystalSprite = buildCrystalSprite(palette.flake, 40);

    const resize = (forceRespawn = false) => {
        const w = window.innerWidth || 390;
        const h = window.innerHeight || 760;
        const dpr = Math.min(2, window.devicePixelRatio || 1);
        canvas.width = Math.max(1, Math.floor(w * dpr));
        canvas.height = Math.max(1, Math.floor(h * dpr));
        ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
        const significantResize = forceRespawn || !_snow.flakes.length || Math.abs(w - lastW) > 16 || Math.abs(h - lastH) > 90;
        lastW = w;
        lastH = h;
        _snow.bokeh = _spawnBokeh(w, h);
        if (significantResize) {
            const count = Math.min(82, Math.max(52, Math.round((w * h) / 4800)));
            _snow.flakes = Array.from({ length: count }, () => _spawnFlake(w, h, true));
        }
    };

    const drawCrystal = (x, y, radius, angle, alpha) => {
        const rgb = palette.flake;
        ctx.save();
        ctx.translate(x, y);
        ctx.rotate(angle);
        ctx.strokeStyle = `rgba(${rgb[0]}, ${rgb[1]}, ${rgb[2]}, ${alpha})`;
        ctx.lineWidth = radius > 7 ? 1.0 : 0.85;
        ctx.lineCap = "round";
        for (let i = 0; i < 6; i++) {
            const a = (i * Math.PI) / 3;
            const cx = Math.cos(a);
            const sy = Math.sin(a);
            ctx.beginPath();
            ctx.moveTo(0, 0);
            ctx.lineTo(cx * radius, sy * radius);
            ctx.stroke();
            const bx = cx * radius * 0.62;
            const by = sy * radius * 0.62;
            const wing = radius * 0.28;
            ctx.beginPath();
            ctx.moveTo(bx, by);
            ctx.lineTo(bx + Math.cos(a + 0.62) * wing, by + Math.sin(a + 0.62) * wing);
            ctx.moveTo(bx, by);
            ctx.lineTo(bx + Math.cos(a - 0.62) * wing, by + Math.sin(a - 0.62) * wing);
            ctx.stroke();
        }
        ctx.restore();
    };

    const drawScene = () => {
        const w = lastW || 390;
        const h = lastH || 760;
        ctx.clearRect(0, 0, w, h);
        const rgbF = palette.flake;
        for (const b of _snow.bokeh) {
            const pulse = 0.88 + 0.12 * Math.sin(b.phase);
            const a = b.baseAlpha * pulse;
            const sprite = b.isB ? ambientBokehBSprite : ambientBokehASprite;
            if (sprite) {
                ctx.globalAlpha = a;
                ctx.drawImage(sprite, b.x - b.r, b.y - b.r, b.r * 2, b.r * 2);
            } else {
                const col = b.isB ? palette.bokehB : palette.bokehA;
                const g = ctx.createRadialGradient(b.x, b.y, 0, b.x, b.y, b.r);
                g.addColorStop(0, `rgba(${col[0]}, ${col[1]}, ${col[2]}, ${a})`);
                g.addColorStop(1, `rgba(${col[0]}, ${col[1]}, ${col[2]}, 0)`);
                ctx.fillStyle = g;
                ctx.beginPath();
                ctx.arc(b.x, b.y, b.r, 0, Math.PI * 2);
                ctx.fill();
            }
        }
        ctx.globalAlpha = 1;
        for (const f of _snow.flakes) {
            if (f.kind === "crystal") {
                if (crystalSprite) {
                    ctx.save();
                    ctx.translate(f.x, f.y);
                    ctx.rotate(f.angle);
                    ctx.globalAlpha = f.alpha;
                    ctx.drawImage(crystalSprite, -f.r, -f.r, f.r * 2, f.r * 2);
                    ctx.restore();
                } else {
                    ctx.globalAlpha = 1;
                    drawCrystal(f.x, f.y, f.r, f.angle, f.alpha);
                }
            } else if (f.kind === "bokeh") {
                if (flakeBokehSprite) {
                    ctx.globalAlpha = f.alpha;
                    ctx.drawImage(flakeBokehSprite, f.x - f.r, f.y - f.r, f.r * 2, f.r * 2);
                } else {
                    ctx.globalAlpha = 1;
                    const g = ctx.createRadialGradient(f.x, f.y, 0, f.x, f.y, f.r);
                    g.addColorStop(0, `rgba(${rgbF[0]}, ${rgbF[1]}, ${rgbF[2]}, ${f.alpha})`);
                    g.addColorStop(1, `rgba(${rgbF[0]}, ${rgbF[1]}, ${rgbF[2]}, 0)`);
                    ctx.fillStyle = g;
                    ctx.beginPath();
                    ctx.arc(f.x, f.y, f.r, 0, Math.PI * 2);
                    ctx.fill();
                }
            } else {
                ctx.globalAlpha = 1;
                ctx.beginPath();
                ctx.arc(f.x, f.y, f.r, 0, Math.PI * 2);
                ctx.fillStyle = `rgba(${rgbF[0]}, ${rgbF[1]}, ${rgbF[2]}, ${f.alpha})`;
                ctx.fill();
            }
        }
        ctx.globalAlpha = 1;
    };

    const shouldClearSnow = () => !_snow.festiveActive || !_snow.enabled || _prefersReducedMotion();

    const tick = (now) => {
        _snow.rafId = null;
        const w = lastW || 390;
        const h = lastH || 760;
        if (!_snowIsRunning()) {
            if (shouldClearSnow()) ctx.clearRect(0, 0, w, h);
            return;
        }
        if (_snow.lastDraw && (now - _snow.lastDraw) < 32) {
            _snow.rafId = requestAnimationFrame(tick);
            return;
        }
        _snow.lastDraw = now;
        const dt = _snow.lastTime ? Math.min(0.06, (now - _snow.lastTime) / 1000) : 0.033;
        _snow.lastTime = now;
        for (const b of _snow.bokeh) b.phase += 0.45 * dt;
        for (const f of _snow.flakes) {
            f.phase += 0.65 * dt;
            f.x += (f.vx + Math.sin(f.phase) * 7) * dt;
            f.y += f.vy * dt;
            if (f.kind === "crystal") f.angle += f.vrot * dt;
            if (f.y > h + 16) Object.assign(f, _spawnFlake(w, h, false));
            if (f.x > w + 16) f.x = -16;
            if (f.x < -16) f.x = w + 16;
        }
        drawScene();
        _snow.rafId = requestAnimationFrame(tick);
    };

    _snow.syncLoop = () => {
        if (_snowIsRunning()) {
            if (_snow.rafId === null) {
                _snow.lastTime = 0;
                _snow.lastDraw = 0;
                drawScene();
                _snow.rafId = requestAnimationFrame(tick);
            }
        } else {
            if (_snow.rafId !== null) {
                cancelAnimationFrame(_snow.rafId);
                _snow.rafId = null;
            }
            if (shouldClearSnow()) {
                ctx.clearRect(0, 0, lastW || 390, lastH || 760);
            }
        }
    };

    resize(true);
    window.addEventListener("resize", () => {
        if (!_snow.festiveActive) return;
        if (resizeTimer) clearTimeout(resizeTimer);
        resizeTimer = setTimeout(() => {
            resizeTimer = null;
            resize(false);
            _snow.syncLoop();
        }, 180);
    });
    document.addEventListener("visibilitychange", () => _snow.syncLoop());

    const toggleBtn = document.getElementById("snowToggleBtn");
    if (toggleBtn && !toggleBtn.dataset.bound) {
        toggleBtn.dataset.bound = "1";
        toggleBtn.addEventListener("click", () => {
            _snow.enabled = !_snow.enabled;
            try {
                localStorage.setItem(SNOW_STORAGE_KEY, _snow.enabled ? "1" : "0");
            } catch {
                /* ignore */
            }
            syncWinterTheme({ enabled: _snow.festiveActive, isAdmin: false });
        });
    }
}

export function syncWinterTheme({ enabled = false, isAdmin = false } = {}) {
    const active = Boolean(enabled) && !isAdmin;
    if (active) _initSnowCanvas();
    _snow.festiveActive = active;
    document.body.classList.toggle("ny-theme", active);
    document.body.classList.toggle("ny-snow-active", active && _snow.enabled && !_prefersReducedMotion());

    const toggleBtn = document.getElementById("snowToggleBtn");
    if (toggleBtn) {
        toggleBtn.hidden = !active || _prefersReducedMotion();
        toggleBtn.classList.toggle("is-on", _snow.enabled);
        toggleBtn.setAttribute("aria-pressed", String(_snow.enabled));
        toggleBtn.setAttribute("aria-label", _snow.enabled ? "Поставить снег на паузу" : "Включить снег");
    }

    _snow.syncLoop?.();
    if (!active && !_modal.open) {
        _stopCountdownTimer();
    }
}

/* =========================================================
   ENTRY BANNER
   ========================================================= */
function _endLabel(nyEvent) {
    return escapeHtml((nyEvent && nyEvent.end_label) || "По 1 января");
}

export function renderNyEventBannerHtml(nyEvent) {
    if (!nyEvent || !nyEvent.enabled) return "";
    const year = Number(nyEvent.event_year || 2026);
    const nextYear = Number(nyEvent.next_year || year + 1);
    const minPaid = Number(nyEvent.min_paid_rub || 67);
    const endLabel = _endLabel(nyEvent);
    const cd = getNewYearCountdown(nextYear);
    const cdBadgeCls = cd.arrived ? "ny-banner-badge is-reward" : "ny-banner-badge";

    if (!nyEvent.qualified) {
        const prices = (nyEvent.prize_table || []).map((x) => Number(x.rub || 0)).filter((n) => n > 0);
        const minPrize = prices.length ? Math.min(...prices) : 30;
        const maxPrize = prices.length ? Math.max(...prices) : 250;
        return `
            <button type="button" id="nyBannerTriggerBtn" class="ny-banner-card">
                <div class="ny-banner-content">
                    <span class="ny-banner-title">Новогодний подарок к заказу</span>
                    <span class="meta-text">Оформите доступ от ${minPaid}&nbsp;₽, откроется коробка с бонусом от ${minPrize} до ${maxPrize}&nbsp;₽</span>
                    <div class="ny-banner-meta-row">
                        <span class="${cdBadgeCls}" data-ny-countdown="banner-badge" data-target-year="${nextYear}">${cd.label}</span>
                        <span class="meta-text" style="font-size:11px;">${endLabel}</span>
                    </div>
                </div>
                <div class="ny-banner-thumb" aria-hidden="true">
                    <img src="${GIFT_ASSET_URL}" alt="" loading="lazy">
                </div>
            </button>
        `;
    }

    const openedPrize = nyEvent.box_opened && nyEvent.box_prize ? nyEvent.box_prize : null;
    const hasRecap = Boolean(nyEvent.has_year_recap);
    const passDays = Number(nyEvent.friend_pass_days || 7);
    const title = hasRecap ? `Ваш ${year} год в Just1k` : "Новогодний подарок";
    const desc = hasRecap
        ? (openedPrize ? "Итоги года и пропуск для друга" : "Итоги года, бонус на баланс и пропуск другу")
        : (openedPrize ? "Бонус на балансе и пропуск для друга" : `Бонус на баланс и пропуск другу на ${passDays} дней`);
    const metaBadgesHtml = openedPrize
        ? `
            <span class="ny-banner-badge is-reward">+${openedPrize.rub}&nbsp;₽ на балансе</span>
            <span class="${cdBadgeCls}" data-ny-countdown="banner-badge" data-target-year="${nextYear}">${cd.label}</span>
        `
        : `
            <span class="${cdBadgeCls}" data-ny-countdown="banner-badge" data-target-year="${nextYear}">${cd.label}</span>
            <span class="meta-text" style="font-size:11px;">${endLabel}</span>
        `;

    return `
        <button type="button" id="nyBannerTriggerBtn" class="ny-banner-card">
            <div class="ny-banner-content">
                <span class="ny-banner-title">${title}</span>
                <span class="meta-text">${desc}</span>
                <div class="ny-banner-meta-row">
                    ${metaBadgesHtml}
                </div>
            </div>
            <div class="ny-banner-thumb" aria-hidden="true">
                <img src="${GIFT_ASSET_URL}" alt="" loading="lazy">
            </div>
        </button>
    `;
}

export function bindNyEventBanner(container, opts) {
    if (!container) return;
    const banner = container.querySelector("#nyBannerTriggerBtn");
    if (!banner) return;
    _scheduleCountdownRefresh();
    banner.addEventListener("pointermove", (e) => {
        const rect = banner.getBoundingClientRect();
        if (!rect.width || !rect.height) return;
        const x = Math.round(((e.clientX - rect.left) / rect.width) * 100);
        const y = Math.round(((e.clientY - rect.top) / rect.height) * 100);
        banner.style.setProperty("--mx", `${x}%`);
        banner.style.setProperty("--my", `${y}%`);
    });
    banner.addEventListener("click", () => openNyEventModal(opts));
}

/* =========================================================
   MODAL: STORY + HORIZONTAL PRIZE-ROLL + DUAL CONFETTI
   ========================================================= */
const _modal = {
    open: false,
    slide: 0,
    slideDir: 0,
    nyEvent: null,
    devices: [],
    onUpdated: null,
    onGoTariffs: null,
    isRolling: false,
    openBoxInFlight: false,
    createGiftInFlight: false,
    pendingPrize: null,
    pendingBalance: null,
    shouldAnimateReveal: false,
    reelRaf: null,
    confettiRaf: null,
    counterRafs: [],
    reelTimer: null,
    closeTimer: null,
    escBound: false,
    viewedSent: false,
};

function _cancelModalAnimations() {
    if (_modal.reelRaf !== null) {
        cancelAnimationFrame(_modal.reelRaf);
        _modal.reelRaf = null;
    }
    if (_modal.confettiRaf !== null) {
        cancelAnimationFrame(_modal.confettiRaf);
        _modal.confettiRaf = null;
    }
    for (const id of _modal.counterRafs) cancelAnimationFrame(id);
    _modal.counterRafs = [];
    if (_modal.reelTimer !== null) {
        clearTimeout(_modal.reelTimer);
        _modal.reelTimer = null;
    }
}

function _animateCounter(el, target, suffixOrFn = "", decimals = 0) {
    if (!el) return;
    const fmt = (val) => {
        const s = typeof suffixOrFn === "function" ? suffixOrFn(val) : suffixOrFn;
        return `${val.toFixed(decimals)} ${s}`.trim();
    };
    if (_prefersReducedMotion()) {
        el.textContent = fmt(target);
        return;
    }
    const start = performance.now();
    const duration = 520;
    const step = (now) => {
        const t = Math.min(1, (now - start) / duration);
        const eased = 1 - Math.pow(1 - t, 3);
        el.textContent = fmt(target * eased);
        if (t < 1 && _modal.open) {
            _modal.counterRafs.push(requestAnimationFrame(step));
        }
    };
    _modal.counterRafs.push(requestAnimationFrame(step));
}

function _fireModalConfetti({ count = 90, originYRatio = 0.34 } = {}) {
    if (_prefersReducedMotion()) return;
    const canvas = document.getElementById("nyConfettiCanvas");
    if (!canvas) return;
    if (_modal.confettiRaf !== null) {
        cancelAnimationFrame(_modal.confettiRaf);
        _modal.confettiRaf = null;
    }
    const sheet = canvas.parentElement;
    const w = sheet?.clientWidth || 358;
    const h = sheet?.clientHeight || 500;
    const dpr = Math.min(2, window.devicePixelRatio || 1);
    canvas.width = Math.floor(w * dpr);
    canvas.height = Math.floor(h * dpr);
    const ctx = canvas.getContext("2d");
    if (!ctx) return;
    ctx.setTransform(dpr, 0, 0, dpr, 0, 0);

    const pal = _readCanvasPalette();
    const colors = [pal.bokehA, pal.gold, pal.emerald, pal.flake, pal.bokehB];
    const particles = Array.from({ length: count }, (_, idx) => {
        const cannon = idx % 3;
        const ox = cannon === 0 ? w * 0.24 : (cannon === 1 ? w * 0.76 : w * 0.50);
        const oy = h * originYRatio + (Math.random() - 0.5) * 18;
        const baseAngle = cannon === 0
            ? -Math.PI * 0.34 + (Math.random() - 0.5) * 0.75
            : (cannon === 1
                ? -Math.PI * 0.66 + (Math.random() - 0.5) * 0.75
                : -Math.PI * 0.5 + (Math.random() - 0.5) * 1.45);
        const speed = 2.6 + Math.random() * 5.2;
        const kind = idx % 5 === 0 ? "star" : (idx % 4 === 0 ? "dot" : "ribbon");
        return {
            kind,
            x: ox,
            y: oy,
            vx: Math.cos(baseAngle) * speed,
            vy: Math.sin(baseAngle) * speed - 0.6,
            w: 4.5 + Math.random() * 5.5,
            h: 2.6 + Math.random() * 3.2,
            r: 2.2 + Math.random() * 2.6,
            rot: Math.random() * Math.PI * 2,
            vrot: (Math.random() - 0.5) * 0.22,
            tilt: Math.random() * Math.PI * 2,
            vtilt: 0.08 + Math.random() * 0.14,
            swayPhase: Math.random() * Math.PI * 2,
            life: 1,
            decay: 0.0055 + Math.random() * 0.0055,
            rgb: colors[idx % colors.length],
        };
    });

    const drawStar = (x, y, r, rot, color) => {
        ctx.save();
        ctx.translate(x, y);
        ctx.rotate(rot);
        ctx.fillStyle = color;
        ctx.beginPath();
        for (let i = 0; i < 4; i++) {
            const a = (i * Math.PI) / 2;
            ctx.lineTo(Math.cos(a) * r * 1.65, Math.sin(a) * r * 1.65);
            ctx.lineTo(Math.cos(a + Math.PI / 4) * r * 0.45, Math.sin(a + Math.PI / 4) * r * 0.45);
        }
        ctx.closePath();
        ctx.fill();
        ctx.restore();
    };

    let prevTs = 0;
    const loop = (now) => {
        _modal.confettiRaf = null;
        const step = prevTs ? Math.min(2.2, Math.max(0.4, (now - prevTs) / 16.667)) : 1;
        prevTs = now;
        ctx.clearRect(0, 0, w, h);
        let alive = false;
        for (const p of particles) {
            if (p.life <= 0 || p.y > h + 24) continue;
            alive = true;
            p.swayPhase += 0.08 * step;
            p.x += (p.vx + Math.sin(p.swayPhase) * 0.35) * step;
            p.y += p.vy * step;
            p.vy += 0.095 * step;
            p.vx *= Math.pow(0.985, step);
            p.rot += p.vrot * step;
            p.tilt += p.vtilt * step;
            p.life -= p.decay * step;
            const alpha = Math.min(1, Math.max(0, p.life * 1.25));
            const col = `rgba(${p.rgb[0]}, ${p.rgb[1]}, ${p.rgb[2]}, ${alpha.toFixed(3)})`;
            if (p.kind === "ribbon") {
                ctx.save();
                ctx.translate(p.x, p.y);
                ctx.rotate(p.rot);
                ctx.scale(1, Math.max(0.22, Math.abs(Math.cos(p.tilt))));
                ctx.fillStyle = col;
                ctx.fillRect(-p.w / 2, -p.h / 2, p.w, p.h);
                ctx.restore();
            } else if (p.kind === "star") {
                drawStar(p.x, p.y, p.r, p.rot, col);
            } else {
                ctx.fillStyle = col;
                ctx.beginPath();
                ctx.arc(p.x, p.y, p.r, 0, Math.PI * 2);
                ctx.fill();
            }
        }
        if (alive && _modal.open) {
            _modal.confettiRaf = requestAnimationFrame(loop);
        } else {
            ctx.clearRect(0, 0, w, h);
        }
    };
    _modal.confettiRaf = requestAnimationFrame(loop);
}

function _buildDonutSvg(pctA, mainNum, unitText, label) {
    const r = 38;
    const c = 2 * Math.PI * r;
    const clampedA = Math.max(3, Math.min(97, Number(pctA) || 0));
    const dashA = Math.max(0, (clampedA / 100) * c - 3);
    const dashB = Math.max(0, c - (clampedA / 100) * c - 6);
    const segAHtml = dashA > 0.5
        ? `<circle class="ny-donut-seg-std" cx="48" cy="48" r="${r}" fill="none" stroke-width="8" stroke-linecap="round"
                stroke-dasharray="${dashA.toFixed(1)} ${c.toFixed(1)}" transform="rotate(-90 48 48)"/>`
        : "";
    const segBHtml = dashB > 0.5
        ? `<circle class="ny-donut-seg-bi" cx="48" cy="48" r="${r}" fill="none" stroke-width="8" stroke-linecap="round"
                stroke-dasharray="${dashB.toFixed(1)} ${c.toFixed(1)}" transform="rotate(${(-90 + (clampedA / 100) * 360 + 4).toFixed(1)} 48 48)"/>`
        : "";
    return `
        <svg class="ny-data-chart" role="img" aria-label="${escapeHtml(label)}" viewBox="0 0 96 96">
            <circle class="ny-donut-track" cx="48" cy="48" r="${r}" fill="none" stroke-width="8"/>
            ${segAHtml}
            ${segBHtml}
            <text class="ny-donut-val" x="48" y="47" text-anchor="middle">${escapeHtml(String(mainNum))}</text>
            <text class="ny-donut-unit" x="48" y="61" text-anchor="middle">${escapeHtml(String(unitText))}</text>
        </svg>
    `;
}

function _buildPrizeScaleHtml(prizeTable) {
    const items = Array.isArray(prizeTable) ? prizeTable : [];
    return `
        <div class="ny-prize-scale-row" aria-label="Возможные бонусы">
            ${items.map((item) => {
                const cls = item.tier === "rare" ? "is-tier-rare" : (item.tier === "mid" ? "is-tier-mid" : "");
                return `<span class="ny-prize-pill ${cls}">+${Number(item.rub)}&nbsp;₽</span>`;
            }).join("")}
        </div>
    `;
}

function _pickVisualFiller(table, fallback) {
    if (!Array.isArray(table) || !table.length) return fallback;
    const tierWeight = (item) => (item.tier === "rare" ? 1 : (item.tier === "mid" ? 3 : 6));
    const sum = table.reduce((acc, item) => acc + tierWeight(item), 0);
    let r = Math.random() * sum;
    for (const item of table) {
        r -= tierWeight(item);
        if (r <= 0) return item;
    }
    return table[0] || fallback;
}

function _buildReelCards(prizeTable, winningPrize) {
    const total = 44;
    const winIdx = 36;
    const safeTable = Array.isArray(prizeTable) && prizeTable.length ? prizeTable : [winningPrize];
    const rareItem = safeTable[safeTable.length - 1] || winningPrize;
    const cards = [];
    for (let i = 0; i < total; i++) {
        if (i === winIdx) {
            cards.push(winningPrize);
        } else {
            cards.push(i % 9 === 5 ? rareItem : _pickVisualFiller(safeTable, winningPrize));
        }
    }
    return { cards, winIdx };
}

function _finalizePendingPrize({ notify = true } = {}) {
    if (!_modal.pendingPrize || !_modal.nyEvent) return;
    _cancelModalAnimations();
    const prize = _modal.pendingPrize;
    _modal.nyEvent.box_opened = true;
    _modal.nyEvent.box_prize = prize;
    const balance = _modal.pendingBalance;
    _modal.pendingPrize = null;
    _modal.pendingBalance = null;
    _modal.isRolling = false;
    if (notify) {
        showToast(`Зачислено +${prize.rub} ₽ бонусами`);
    }
    if (typeof _modal.onUpdated === "function") {
        _modal.onUpdated({
            balance,
            refreshBalance: true,
            nyEventPatch: { box_opened: true, box_prize: prize },
        });
    }
}

function _startPrizeRoll(winningPrize) {
    const track = document.getElementById("nyReelTrack");
    const vp = document.getElementById("nyReelViewport");
    const needle = document.getElementById("nyReelNeedle");
    const statusEl = document.getElementById("nyReelStatus");
    const skipBtn = document.getElementById("nySkipRollBtn");
    if (!track || !vp) {
        _finalizePendingPrize();
        _modal.shouldAnimateReveal = true;
        _renderNyModal(false);
        return;
    }

    const CARD_W = 84;
    const GAP = 8;
    const STEP = CARD_W + GAP;
    const WIN_IDX = 36;
    const vpWidth = vp.clientWidth || 320;
    const jitter = Math.round((Math.random() - 0.5) * 22);
    const targetX = Math.max(0, WIN_IDX * STEP + CARD_W / 2 - vpWidth / 2 + jitter);
    const startX = 12;
    const duration = 5400;
    let lastCrossed = -1;
    let finished = false;

    const finishRoll = (instant = false) => {
        if (finished) return;
        finished = true;
        if (_modal.reelRaf !== null) {
            cancelAnimationFrame(_modal.reelRaf);
            _modal.reelRaf = null;
        }
        track.style.transform = `translate3d(${-targetX}px, 0, 0)`;
        const winCard = track.children[WIN_IDX];
        if (winCard) winCard.classList.add("is-winner");
        if (statusEl) statusEl.textContent = `Выпал бонус +${winningPrize.rub} ₽`;
        if (skipBtn) skipBtn.hidden = true;
        _triggerHaptic("success");

        if (!instant && !_prefersReducedMotion()) {
            _fireModalConfetti({ count: 64, originYRatio: 0.42 });
        }

        const settleDelay = instant || _prefersReducedMotion() ? 140 : 1050;
        _modal.reelTimer = setTimeout(() => {
            _modal.reelTimer = null;
            _finalizePendingPrize({ notify: true });
            _modal.shouldAnimateReveal = true;
            _modal.slideDir = 0;
            if (_modal.open) _renderNyModal(false);
        }, settleDelay);
    };

    skipBtn?.addEventListener("click", () => finishRoll(true));

    if (_prefersReducedMotion()) {
        finishRoll(true);
        return;
    }

    const startTs = performance.now();
    const frame = (now) => {
        _modal.reelRaf = null;
        if (!_modal.open || !_modal.isRolling) return;
        const t = Math.min(1, (now - startTs) / duration);
        const eased = 1 - Math.pow(1 - t, 3.6);
        const curX = startX + (targetX - startX) * eased;
        track.style.transform = `translate3d(${-curX.toFixed(2)}px, 0, 0)`;

        const centerIdx = Math.floor((curX + vpWidth / 2) / STEP);
        if (centerIdx !== lastCrossed) {
            lastCrossed = centerIdx;
            _triggerHaptic("tick");
            if (needle) {
                needle.classList.add("is-tick");
                setTimeout(() => needle.classList.remove("is-tick"), 75);
            }
        }

        if (t < 1) {
            _modal.reelRaf = requestAnimationFrame(frame);
        } else {
            finishRoll(false);
        }
    };
    _modal.reelRaf = requestAnimationFrame(frame);
}

export function closeNyEventModal() {
    const layer = document.getElementById("nyDialogLayer");
    if (!_modal.open || !layer) return;
    _finalizePendingPrize({ notify: true });
    _cancelModalAnimations();
    _modal.open = false;
    _snow.syncLoop?.();
    if (!document.querySelector(".ny-banner-card [data-ny-countdown]")) {
        _stopCountdownTimer();
    }
    setOverlayBackButton(null);
    layer.classList.remove("is-open");
    if (_prefersReducedMotion()) {
        layer.hidden = true;
        layer.innerHTML = "";
        return;
    }
    _modal.closeTimer = setTimeout(() => {
        if (!_modal.open) {
            layer.hidden = true;
            layer.innerHTML = "";
        }
    }, 220);
}

export function openNyEventModal({ nyEvent, devices = [], onUpdated = null, onGoTariffs = null, slideIndex = 0 } = {}) {
    if (!nyEvent || !nyEvent.enabled || _modal.open) return;
    if (_modal.closeTimer) {
        clearTimeout(_modal.closeTimer);
        _modal.closeTimer = null;
    }
    _cancelModalAnimations();
    _modal.open = true;
    _snow.syncLoop?.();
    _modal.nyEvent = nyEvent;
    _modal.devices = Array.isArray(devices) ? devices : [];
    _modal.onUpdated = onUpdated;
    _modal.onGoTariffs = onGoTariffs;
    _modal.slide = nyEvent.has_year_recap
        ? Math.max(0, Math.min(3, Number(slideIndex) || 0))
        : 3;
    _modal.slideDir = 0;
    _modal.isRolling = false;
    _modal.pendingPrize = null;
    _modal.pendingBalance = null;
    _modal.shouldAnimateReveal = false;
    setOverlayBackButton(() => closeNyEventModal());

    if (!_modal.escBound) {
        _modal.escBound = true;
        document.addEventListener("keydown", (e) => {
            if (e.key === "Escape" && _modal.open) closeNyEventModal();
        });
    }

    if (!_modal.viewedSent) {
        _modal.viewedSent = true;
        void api.markNyEventViewed().catch(() => {});
    }

    _renderNyModal(true);
}

function _buildGiftAndFriendHtml(ev, nextYear, passDays, passDevices, hasRecap = true) {
    let boxHtml = "";
    if (_modal.isRolling && _modal.pendingPrize) {
        const { cards } = _buildReelCards(ev.prize_table || [], _modal.pendingPrize);
        const cardsHtml = cards.map((c) => {
            const tCls = c.tier === "rare" ? "is-tier-rare" : (c.tier === "mid" ? "is-tier-mid" : "");
            return `
                <div class="ny-reel-card ${tCls}">
                    <span class="ny-reel-card-val">+${Number(c.rub)}&nbsp;₽</span>
                    <span class="ny-reel-card-lbl">${escapeHtml(c.label || "Бонус")}</span>
                </div>
            `;
        }).join("");
        boxHtml = `
            <div class="ny-box-open-stage">
                <div class="ny-reel-shell">
                    <div class="ny-reel-status-row">
                        <span id="nyReelStatus" class="meta-text">Открываем новогоднюю коробку...</span>
                        <button type="button" id="nySkipRollBtn" class="btn btn-ghost btn-ghost-inline">Пропустить</button>
                    </div>
                    <div id="nyReelViewport" class="ny-reel-viewport" aria-live="polite">
                        <div id="nyReelNeedle" class="ny-reel-needle" aria-hidden="true"></div>
                        <div id="nyReelTrack" class="ny-reel-track">${cardsHtml}</div>
                    </div>
                </div>
            </div>
        `;
    } else if (ev.box_opened && ev.box_prize) {
        const popCls = _modal.shouldAnimateReveal ? "is-pop" : "";
        boxHtml = `
            <div id="nyRevealBox" class="ny-box-open-stage">
                ${_modal.shouldAnimateReveal ? `<div class="ny-win-burst-ring" aria-hidden="true"></div>` : ""}
                <div class="ny-story-hero-num ny-story-prize-num ${popCls}" id="nyCountPrize">+${Number(ev.box_prize.rub)}&nbsp;₽</div>
                <span class="chip chip-ok">Бонус зачислен на баланс</span>
                <p class="meta-text">${escapeHtml(ev.box_prize.note || "")}. Бонусами можно оплатить до 100% заказа.</p>
            </div>
        `;
    } else {
        const prices = (ev.prize_table || []).map((x) => Number(x.rub || 0)).filter((n) => n > 0);
        const minPrize = prices.length ? Math.min(...prices) : 30;
        const maxPrize = prices.length ? Math.max(...prices) : 250;
        boxHtml = `
            <div class="ny-box-open-stage">
                <div class="ny-gift-render-wrap"><img src="${GIFT_ASSET_URL}" alt="Новогодняя коробка"></div>
                <div class="ny-box-heading">Новогодняя коробка</div>
                <p class="meta-text">Бонус от ${minPrize} до ${maxPrize}&nbsp;₽ сразу на баланс</p>
                ${_buildPrizeScaleHtml(ev.prize_table)}
                <button type="button" id="nyOpenBoxBtn" class="btn btn-primary btn-lg" ${_modal.openBoxInFlight ? "disabled" : ""}>${_modal.openBoxInFlight ? "Открываем..." : "Открыть подарок"}</button>
            </div>
        `;
    }

    const giftLink = ev.gift_link || "";
    const giftChipText = ev.gift_claimed ? "Активирован" : (giftLink ? "Готово" : "1 пропуск");
    const giftChipCls = (ev.gift_claimed || giftLink) ? "chip-ok" : "ny-chip-ruby";
    const createGiftDisabled = Boolean(_modal.isRolling || _modal.openBoxInFlight || _modal.createGiftInFlight);
    const friendHtml = `
        <div class="ny-story-divider-zone">
            <div class="row">
                <span style="font-weight:600;">Пропуск для друга на ${passDays} дней</span>
                <span class="chip ${giftChipCls}">${giftChipText}</span>
            </div>
            ${ev.gift_claimed ? `
                <p class="meta-text">Гостевой пропуск на ${passDays} дней уже активирован другом.</p>
            ` : giftLink ? `
                <button type="button" class="sub-url-box clickable" style="width:100%; text-align:left;" id="nyGiftUrlBox" aria-label="Скопировать ссылку пропуска">${escapeHtml(giftLink)}</button>
                <div class="connect-pair">
                    <button type="button" id="nyShareGiftBtn" class="btn btn-secondary btn-sm">${_ICONS.share} Поделиться</button>
                    <button type="button" id="nyCopyGiftBtn" class="btn btn-secondary btn-sm">${_ICONS.copy} Копировать</button>
                </div>
                <span class="meta-text">Тариф «Стандарт» на ${passDevices} устройства для нового участника</span>
            ` : `
                <p class="meta-text">Подарите другу ${passDays} дней «Стандарта». Ссылка сработает один раз для нового участника.</p>
                <button type="button" id="nyCreateGiftBtn" class="btn btn-secondary btn-sm" ${createGiftDisabled ? "disabled" : ""}>${_ICONS.gift} ${_modal.createGiftInFlight ? "Создаём..." : "Создать пропуск"}</button>
            `}
        </div>
    `;

    const cd = getNewYearCountdown(nextYear);
    const cdChipCls = cd.arrived ? "chip-ok" : "ny-chip-ruby";
    const endLabel = _endLabel(ev);
    return `
        <div class="ny-story-hero-block">
            <h2 class="ny-story-hero-num ny-story-hero-title" data-ny-countdown="heading" data-target-year="${nextYear}">${cd.heading}</h2>
            <div class="ny-countdown-row">
                <span class="chip ${cdChipCls}" data-ny-countdown="modal-badge" data-target-year="${nextYear}">${cd.label}</span>
                ${hasRecap ? `<span class="meta-text" style="font-size:12px;">${endLabel}</span>` : ""}
            </div>
        </div>
        ${boxHtml}
        ${friendHtml}
    `;
}

function _renderNyModal(animateOpen = false) {
    const layer = document.getElementById("nyDialogLayer");
    const ev = _modal.nyEvent;
    if (!_modal.open || !layer || !ev) return;

    _cancelModalAnimations();
    layer.hidden = false;
    const endLabel = _endLabel(ev);

    /* Clean 1-screen modal for unpaid / new users (zero fake year-in-review stats) */
    if (!ev.qualified) {
        const minPaid = Number(ev.min_paid_rub || 67);
        const passDays = Number(ev.friend_pass_days || 7);
        const unpaidNextYear = Number(ev.next_year || Number(ev.event_year || 2026) + 1);
        const unpaidCd = getNewYearCountdown(unpaidNextYear);
        const unpaidChipCls = unpaidCd.arrived ? "chip-ok" : "ny-chip-ruby";
        layer.innerHTML = `
            <div class="ny-dialog-backdrop" id="nyDialogBackdrop">
                <div class="ny-story-sheet" role="dialog" aria-modal="true" aria-label="Новогодний подарок к заказу">
                    <div class="ny-sheet-top">
                        <div class="ny-countdown-row">
                            <span class="chip ${unpaidChipCls}" data-ny-countdown="modal-badge" data-target-year="${unpaidNextYear}">${unpaidCd.label}</span>
                            <span class="meta-text" style="font-size:12px;">${endLabel}</span>
                        </div>
                        <button type="button" id="nyModalCloseBtn" class="ny-modal-close-x" aria-label="Закрыть">×</button>
                    </div>
                    <div class="ny-slide-stage">
                        <div class="ny-box-open-stage">
                            <div class="ny-gift-render-wrap"><img src="${GIFT_ASSET_URL}" alt="Новогодний подарок Just1k"></div>
                            <h2 class="ny-story-hero-num ny-story-hero-title">Новогодний подарок к заказу</h2>
                            <p class="meta-text">Оформите тариф или пополните баланс от ${minPaid}&nbsp;₽, и откроется коробка с бонусом на баланс</p>
                            ${_buildPrizeScaleHtml(ev.prize_table)}
                        </div>
                        <div class="ny-story-divider-zone">
                            <span class="meta-text">Бонусами можно оплатить до 100% следующего продления. После первой оплаты также откроется гостевой пропуск для друга на ${passDays} дней.</span>
                        </div>
                    </div>
                    <div class="connect-pair ny-sheet-foot">
                        <button type="button" id="nyDoneBtn" class="btn btn-secondary btn-sm">Позже</button>
                        <button type="button" id="nyGoTariffsBtn" class="btn btn-primary btn-sm">Выбрать тариф</button>
                    </div>
                </div>
            </div>
        `;
        if (animateOpen) requestAnimationFrame(() => layer.classList.add("is-open"));
        else layer.classList.add("is-open");
        _scheduleCountdownRefresh();

        layer.querySelector("#nyModalCloseBtn")?.addEventListener("click", closeNyEventModal);
        layer.querySelector("#nyDoneBtn")?.addEventListener("click", closeNyEventModal);
        layer.querySelector("#nyDialogBackdrop")?.addEventListener("click", (e) => {
            if (e.target.id === "nyDialogBackdrop") closeNyEventModal();
        });
        layer.querySelector("#nyGoTariffsBtn")?.addEventListener("click", () => {
            closeNyEventModal();
            _modal.onGoTariffs?.();
        });
        return;
    }

    const st = ev.stats || {};
    const year = Number(ev.event_year || 2026);
    const nextYear = Number(ev.next_year || year + 1);
    const passDays = Number(ev.friend_pass_days || 7);
    const passDevices = Number(ev.friend_pass_devices || 2);
    const hasRecap = Boolean(ev.has_year_recap);

    let bodyHtml = "";
    if (!hasRecap) {
        bodyHtml = _buildGiftAndFriendHtml(ev, nextYear, passDays, passDevices, false);
    } else if (_modal.slide === 0) {
        const days = Math.max(1, Number(st.days_with_us || 1));
        const memberNum = Math.max(1, Number(st.member_number || 1));
        const paidDays = Math.max(0, Number(st.paid_days || 0));
        const firstPaid = st.first_paid_date || st.joined_date || "";
        const daysWord = pluralRu(days, ["день", "дня", "дней"]);
        const rightVal = paidDays > 0 ? String(paidDays) : escapeHtml(firstPaid || `${year}`);
        const rightValCls = paidDays > 0 ? "is-emerald" : "is-emerald is-date";
        const rightLbl = paidDays > 0
            ? `${pluralRu(paidDays, ["день", "дня", "дней"])} доступа оформлено`
            : "первая оплата";
        bodyHtml = `
            <div class="ny-story-hero-block">
                <div class="ny-story-hero-num" id="nyCountDays">${days} ${daysWord}</div>
                <p class="meta-text">Вы с Just1k с ${escapeHtml(st.joined_date || `${year} года`)}</p>
            </div>
            <div class="ny-story-metric-pair">
                <div class="ny-story-metric-col">
                    <div class="ny-story-metric-val">№${memberNum}</div>
                    <div class="meta-text">участник Just1k</div>
                </div>
                <div class="ny-story-metric-col">
                    <div class="ny-story-metric-val ${rightValCls}">${rightVal}</div>
                    <div class="meta-text">${rightLbl}</div>
                </div>
            </div>
        `;
    } else if (_modal.slide === 1) {
        const trafficBytes = Math.max(0, Number(st.traffic_bytes || 0));
        const trafficGb = Number(st.traffic_gb || 0);
        const stdGb = Number(st.std_traffic_gb ?? trafficGb);
        const wiGb = Number(st.wi_traffic_gb || 0);
        const devicesCount = Number(st.devices_count || 0);
        const visibleDevices = _modal.devices.slice(0, 3);
        const devicesRowsHtml = visibleDevices.map((dev) => {
            const label = dev.device_name || dev.platform || "Устройство";
            const isDesk = /win|mac|linux|desktop|amd64|x86_64/i.test(`${label} ${dev.platform || ""}`);
            const isStd = Boolean(dev.is_std_assigned);
            const isBi = Boolean(dev.is_bi_assigned);
            const devChipCls = isBi ? "chip-wi" : (isStd ? "chip-ok" : "chip-muted");
            const devChipText = isStd && isBi
                ? "Стандарт и БИ"
                : (isBi ? "Белый интернет" : (isStd ? "Стандарт" : "В профиле"));
            return `
                <div class="ny-device-visual-row">
                    <div class="ny-device-visual-left">
                        <span class="device-icon-box">${isDesk ? _ICONS.desktop : _ICONS.phone}</span>
                        <span style="font-weight:500;">${escapeHtml(label)}</span>
                    </div>
                    <span class="chip ${devChipCls}">${devChipText}</span>
                </div>
            `;
        }).join("");

        if (trafficBytes > 0 || trafficGb > 0) {
            const hasBothChannels = stdGb > 0 && wiGb > 0;
            const stdShare = Math.max(0, Math.min(100, Number(st.std_share_pct ?? 100)));
            const trafficDisplay = (trafficBytes > 0 && trafficGb < 0.1)
                ? formatTrafficGb(trafficBytes)
                : `${trafficGb.toFixed(1)} ГБ`;
            const trafficSub = hasBothChannels
                ? `Стандарт: ${stdGb.toFixed(1)} ГБ · Белый интернет: ${wiGb.toFixed(1)} ГБ`
                : (stdShare === 0
                    ? `По тарифу «Белый интернет» за ${year} год`
                    : (stdShare === 100
                        ? `По тарифу «Стандарт» за ${year} год`
                        : `Трафик по тарифам за ${year} год`));
            const donutVal = trafficGb >= 10 ? trafficGb.toFixed(0) : trafficGb.toFixed(1);
            const heroSection = hasBothChannels
                ? `
                    <div class="ny-data-hero-row">
                        ${_buildDonutSvg(stdShare, donutVal, "ГБ", "Диаграмма распределения трафика по тарифам")}
                        <div class="ny-story-hero-block">
                            <div class="ny-story-hero-num" id="nyCountTraffic">${trafficDisplay}</div>
                            <p class="meta-text">${trafficSub}</p>
                        </div>
                    </div>
                `
                : `
                    <div class="ny-story-hero-block">
                        <div class="ny-story-hero-num" id="nyCountTraffic">${trafficDisplay}</div>
                        <p class="meta-text">${trafficSub}</p>
                    </div>
                `;
            bodyHtml = `
                ${heroSection}
                ${devicesCount > 0 ? `
                    <div class="ny-device-visual-list">
                        ${devicesRowsHtml}
                        <span class="meta-text">Привязано устройств: ${devicesCount}</span>
                    </div>
                ` : ""}
            `;
        } else if (devicesCount > 0) {
            bodyHtml = `
                <div class="ny-story-hero-block">
                    <div class="ny-story-hero-num">${devicesCount} ${pluralRu(devicesCount, ["устройство", "устройства", "устройств"])}</div>
                    <p class="meta-text">Привязано к вашему аккаунту в ${year} году</p>
                </div>
                <div class="ny-device-visual-list">
                    ${devicesRowsHtml}
                </div>
            `;
        } else {
            const clubGb = Number(st.club_traffic_gb || 0);
            const clubStdGb = Number(st.club_std_gb || 0);
            const clubWiGb = Number(st.club_wi_gb || 0);
            const clubDevs = Number(st.club_devices_count || 0);
            const clubSplitSub = clubStdGb > 0 && clubWiGb > 0
                ? `Стандарт: ${clubStdGb.toFixed(1)} ГБ · Белый интернет: ${clubWiGb.toFixed(1)} ГБ`
                : `Общий трафик участников Just1k в ${year} году`;
            bodyHtml = `
                <div class="ny-story-hero-block">
                    <div class="ny-story-hero-num">${clubGb.toFixed(1)} ГБ</div>
                    <p class="meta-text">${clubSplitSub}</p>
                </div>
                <div class="ny-device-visual-list">
                    <div class="ny-device-visual-row">
                        <div class="ny-device-visual-left">
                            <span class="device-icon-box">${_ICONS.phone}</span>
                            <span style="font-weight:500;">${clubDevs} ${pluralRu(clubDevs, ["активное устройство", "активных устройства", "активных устройств"])}</span>
                        </div>
                        <span class="chip chip-wi">Итоги Just1k</span>
                    </div>
                    <span class="meta-text">Смартфоны, ноутбуки и планшеты всех участников за ${year} год</span>
                </div>
            `;
        }
    } else if (_modal.slide === 2) {
        const orders = Number(st.paid_orders || 0);
        const friends = Number(st.active_friends || 0);
        const bonusEarned = Number(st.bonus_earned_rub || 0);
        const devicesCount = Number(st.devices_count || 0);
        const paidDays = Number(st.paid_days || 0);
        let rightMetricVal = "";
        let rightMetricLbl = "";
        if (friends > 0) {
            rightMetricVal = String(friends);
            rightMetricLbl = pluralRu(friends, ["активный друг", "активных друга", "активных друзей"]);
        } else if (bonusEarned > 0) {
            rightMetricVal = `+${bonusEarned}\u00a0₽`;
            rightMetricLbl = "получено бонусами";
        } else if (devicesCount > 0) {
            rightMetricVal = String(devicesCount);
            rightMetricLbl = pluralRu(devicesCount, ["активное устройство", "активных устройства", "активных устройств"]);
        } else {
            const fallbackDays = paidDays > 0 ? paidDays : Math.max(1, Number(st.days_with_us || 1));
            rightMetricVal = String(fallbackDays);
            rightMetricLbl = paidDays > 0
                ? `${pluralRu(fallbackDays, ["день", "дня", "дней"])} доступа`
                : `${pluralRu(fallbackDays, ["день", "дня", "дней"])} в сервисе`;
        }
        bodyHtml = `
            <div class="ny-crest-wrap">
                ${_ICONS.crest}
                <div class="ny-story-hero-block">
                    <h2 class="ny-story-hero-num ny-story-hero-title">${escapeHtml(st.title || "Участник клуба")}</h2>
                    <p class="meta-text">Ваши итоги за ${year} год</p>
                </div>
            </div>
            <div class="ny-story-metric-pair">
                <div class="ny-story-metric-col">
                    <div class="ny-story-metric-val">${orders}</div>
                    <div class="meta-text">${pluralRu(orders, ["оплаченный заказ", "оплаченных заказа", "оплаченных заказов"])}</div>
                </div>
                <div class="ny-story-metric-col">
                    <div class="ny-story-metric-val is-emerald">${rightMetricVal}</div>
                    <div class="meta-text">${rightMetricLbl}</div>
                </div>
            </div>
        `;
    } else {
        bodyHtml = _buildGiftAndFriendHtml(ev, nextYear, passDays, passDevices, true);
    }

    const segs = [0, 1, 2, 3].map((idx) => `
        <button type="button" class="ny-progress-seg ${idx <= _modal.slide ? "is-done" : ""}" data-slide="${idx}" aria-label="Слайд ${idx + 1}"></button>
    `).join("");
    const topLeftHtml = hasRecap
        ? `<div class="ny-progress-row">${segs}</div>`
        : `<span class="chip ny-chip-ruby">${endLabel}</span>`;
    const footHtml = hasRecap
        ? `
            <div class="connect-pair ny-sheet-foot">
                <button type="button" id="nyPrevBtn" class="btn btn-secondary btn-sm" ${_modal.slide === 0 || _modal.isRolling || _modal.openBoxInFlight ? "disabled" : ""}>${_ICONS.chevronLeft} Назад</button>
                ${_modal.slide < 3
                    ? `<button type="button" id="nyNextBtn" class="btn btn-primary btn-sm">Далее ${_ICONS.chevronRight}</button>`
                    : `<button type="button" id="nyDoneBtn" class="btn btn-secondary btn-sm">Готово</button>`}
            </div>
        `
        : `
            <div class="ny-sheet-foot">
                <button type="button" id="nyDoneBtn" class="btn btn-secondary btn-sm" style="width:100%;">Готово</button>
            </div>
        `;

    const dirClass = hasRecap && _modal.slideDir > 0
        ? "is-entering"
        : (hasRecap && _modal.slideDir < 0 ? "is-entering-back" : "");
    layer.innerHTML = `
        <div class="ny-dialog-backdrop" id="nyDialogBackdrop">
            <div class="ny-story-sheet" role="dialog" aria-modal="true" aria-label="${hasRecap ? `Ваш ${year} год в Just1k` : "Новогодний подарок Just1k"}">
                <canvas id="nyConfettiCanvas" class="ny-confetti-canvas" aria-hidden="true"></canvas>
                <div class="ny-sheet-top">
                    ${topLeftHtml}
                    <button type="button" id="nyModalCloseBtn" class="ny-modal-close-x" aria-label="Закрыть">×</button>
                </div>
                <div id="nySlideStage" class="ny-slide-stage ${dirClass}">
                    ${bodyHtml}
                </div>
                ${footHtml}
            </div>
        </div>
    `;

    if (animateOpen) requestAnimationFrame(() => layer.classList.add("is-open"));
    else layer.classList.add("is-open");
    _scheduleCountdownRefresh();

    if (dirClass) {
        requestAnimationFrame(() => {
            document.getElementById("nySlideStage")?.classList.remove("is-entering", "is-entering-back");
        });
    }

    if (hasRecap && _modal.slide === 0) {
        _animateCounter(
            document.getElementById("nyCountDays"),
            Math.max(1, Number(st.days_with_us || 1)),
            (v) => pluralRu(v, ["день", "дня", "дней"]),
            0
        );
    } else if (hasRecap && _modal.slide === 1 && Number(st.traffic_gb || 0) >= 0.1) {
        _animateCounter(document.getElementById("nyCountTraffic"), Number(st.traffic_gb), "ГБ", 1);
    }

    if (_modal.isRolling && _modal.pendingPrize) {
        requestAnimationFrame(() => _startPrizeRoll(_modal.pendingPrize));
    } else if (_modal.shouldAnimateReveal) {
        _modal.shouldAnimateReveal = false;
        requestAnimationFrame(() => _fireModalConfetti({ count: 96, originYRatio: 0.34 }));
    }

    layer.querySelector("#nyModalCloseBtn")?.addEventListener("click", closeNyEventModal);
    layer.querySelector("#nyDoneBtn")?.addEventListener("click", closeNyEventModal);
    layer.querySelector("#nyDialogBackdrop")?.addEventListener("click", (e) => {
        if (e.target.id === "nyDialogBackdrop") closeNyEventModal();
    });
    layer.querySelectorAll("[data-slide]").forEach((b) => {
        b.addEventListener("click", () => {
            const next = Number(b.dataset.slide);
            if (next === _modal.slide) return;
            if (_modal.isRolling) _finalizePendingPrize({ notify: true });
            _modal.slideDir = next - _modal.slide;
            _modal.slide = next;
            _renderNyModal(false);
        });
    });
    layer.querySelector("#nyPrevBtn")?.addEventListener("click", () => {
        if (_modal.slide > 0 && !_modal.isRolling && !_modal.openBoxInFlight) {
            _modal.slideDir = -1;
            _modal.slide -= 1;
            _renderNyModal(false);
        }
    });
    layer.querySelector("#nyNextBtn")?.addEventListener("click", () => {
        if (_modal.slide < 3) {
            _modal.slideDir = 1;
            _modal.slide += 1;
            _renderNyModal(false);
        }
    });

    const openBtn = layer.querySelector("#nyOpenBoxBtn");
    if (openBtn) {
        openBtn.addEventListener("click", async () => {
            if (_modal.isRolling || _modal.openBoxInFlight || ev.box_opened) return;
            _modal.openBoxInFlight = true;
            openBtn.disabled = true;
            openBtn.textContent = "Открываем...";
            try {
                const res = await api.openNyGiftBox();
                if (!res || !res.prize) throw new Error("Не удалось открыть подарок");
                if (res.already_opened || !_modal.open) {
                    ev.box_opened = true;
                    ev.box_prize = res.prize;
                    _modal.openBoxInFlight = false;
                    if (!res.already_opened) {
                        showToast(`Зачислено +${res.prize.rub} ₽ бонусами`);
                    }
                    _modal.onUpdated?.({
                        balance: res.balance,
                        refreshBalance: true,
                        nyEventPatch: { box_opened: true, box_prize: res.prize },
                    });
                    if (_modal.open) _renderNyModal(false);
                    return;
                }
                _modal.pendingPrize = res.prize;
                _modal.pendingBalance = res.balance || null;
                _modal.isRolling = true;
                _modal.openBoxInFlight = false;
                _modal.slide = 3;
                _modal.slideDir = 0;
                _renderNyModal(false);
            } catch (err) {
                if (openBtn.isConnected) {
                    openBtn.disabled = false;
                    openBtn.textContent = "Открыть подарок";
                }
                showToast(err.message || "Не удалось открыть подарок", "error");
            } finally {
                _modal.openBoxInFlight = false;
            }
        });
    }

    const createGiftBtn = layer.querySelector("#nyCreateGiftBtn");
    if (createGiftBtn) {
        createGiftBtn.addEventListener("click", async () => {
            if (_modal.isRolling || _modal.openBoxInFlight || _modal.createGiftInFlight) return;
            _modal.createGiftInFlight = true;
            createGiftBtn.disabled = true;
            try {
                const res = await api.createNyFriendPass();
                ev.gift_token = res.gift_token;
                ev.gift_link = res.gift_link;
                ev.gift_claimed = Boolean(res.gift_claimed);
                _modal.createGiftInFlight = false;
                showToast("Пропуск для друга готов");
                _modal.onUpdated?.({
                    refreshBalance: false,
                    nyEventPatch: {
                        gift_token: res.gift_token,
                        gift_link: res.gift_link,
                        gift_claimed: Boolean(res.gift_claimed),
                    },
                });
                if (_modal.open) _renderNyModal(false);
            } catch (err) {
                if (createGiftBtn.isConnected) createGiftBtn.disabled = false;
                showToast(err.message || "Не удалось создать приглашение", "error");
            } finally {
                _modal.createGiftInFlight = false;
            }
        });
    }

    const copyLink = () => {
        if (ev.gift_link) copyText(ev.gift_link, "Подарочная ссылка скопирована");
    };
    layer.querySelector("#nyCopyGiftBtn")?.addEventListener("click", copyLink);
    layer.querySelector("#nyGiftUrlBox")?.addEventListener("click", copyLink);
    layer.querySelector("#nyShareGiftBtn")?.addEventListener("click", () => {
        if (!ev.gift_link) return;
        const text = `Дарю новогодний пропуск в Just1k: ${passDays} дней тарифа «Стандарт» бесплатно`;
        const shareUrl = `https://t.me/share/url?url=${encodeURIComponent(ev.gift_link)}&text=${encodeURIComponent(text)}`;
        openExternalLink(shareUrl);
    });
}
