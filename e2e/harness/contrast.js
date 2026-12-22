'use strict';
// Can a person read it? Opens every app page in both themes, on a laptop and a phone size, with its dialogs
// and menus opened too, and fails on faint text, a faint placeholder, or a light box on a dark page.
// Run through run.sh, which seeds a sample of every status first (seed_pages.py). For one page and its picture:
//   HARNESS_STEPS=contrast HARNESS_ONLY=wallet,settings HARNESS_SHOTS=1 bash e2e/harness/run.sh
const fs = require('fs');
const path = require('path');

const { launchBrowser } = require('./browser');

const SIZES = { laptop: { width: 1280, height: 800 }, phone: { width: 390, height: 844 } };
const STILL = '*, *::before, *::after { transition: none !important; animation: none !important; }';
// Shows what a click would show: dialogs, menus, panels, tabs.
const OPENED = `.modal, .dropdown-menu, .collapse:not(.show), .tab-pane {
    display: block !important; position: static !important; opacity: 1 !important; transform: none !important; visibility: visible !important;
}
.fade { opacity: 1 !important; }`;

// Marketing pages are not here: they have no dark theme until they are rebuilt.
function pagesOf(seed) {
    const room = `/chatbot/rooms/${seed.ai_room}/export/`;
    const as = { new: 'new_session_key' };
    return [
        ['chat', `/chatbot/home/${seed.ai_room}/`], ['team-chat', `/chatbot/home/${seed.team_room}/`],
        ['dashboard', '/accounts/dashboard/'], ['settings', '/accounts/settings/'], ['reminders', '/accounts/reminders/'],
        ['personas', '/accounts/personas/'], ['skills', '/accounts/skills/'], ['trial-applications', '/accounts/trial/applications/'],
        ['notifications', '/notifications/'], ['workflows', '/workflows/'], ['inbox', '/workflows/inbox/'],
        ['plan-trip', '/travel/plan/'], ['trips', '/travel/itineraries/'], ['wallet', '/payments/wallet/'],
        ['transactions', '/payments/transactions/'], ['invoice-new', '/payments/invoice/create/'],
        ['export', room], ['export-dates', `${room}?range=custom`],
        ...Object.entries(seed.pages),
        ...[1, 2, 3, 4, 5].map((step) => [`setup-${step}`, `/accounts/onboarding/?step=${step}`, as.new]),
        ['sign-in', '/accounts/login/', null], ['sign-up', `/accounts/register/?invite=${encodeURIComponent(seed.invite_token)}`, null],
    ].map(([name, url, who = 'session_key']) => ({ name, url, session: who && seed[who] }));
}

// Runs in the page. WCAG 2.1 AA: 4.5:1, or 3:1 for large text and icons.
function findUnreadable({ dark }) {
    const parse = (colour) => {
        const parts = (colour.replace(/^color\(\S+/, '').match(/[\d.]+/g) || []).map(Number);
        if (parts.length < 3) return null;
        const scale = colour.startsWith('color(') ? 255 : 1;
        return [parts[0] * scale, parts[1] * scale, parts[2] * scale, parts.length > 3 ? parts[3] : 1];
    };
    const over = (top, under) => [0, 1, 2].map((i) => top[i] * top[3] + under[i] * (1 - top[3])).concat(1);
    const luminance = (colour) => {
        const [r, g, b] = colour.map((v) => (v / 255 <= 0.03928 ? v / 255 / 12.92 : ((v / 255 + 0.055) / 1.055) ** 2.4));
        return 0.2126 * r + 0.7152 * g + 0.0722 * b;
    };
    const contrast = (a, b) => {
        const [low, high] = [luminance(a), luminance(b)].sort((x, y) => x - y);
        return (high + 0.05) / (low + 0.05);
    };
    const hex = (colour) => `#${colour.slice(0, 3).map((v) => Math.round(v).toString(16).padStart(2, '0')).join('')}`;
    const name = (el) => el.tagName.toLowerCase() + (el.id ? `#${el.id}` : '') + [...el.classList].slice(0, 4).map((c) => `.${c}`).join('');
    const where = (el) => (el.parentElement ? `${name(el.parentElement)} > ` : '') + name(el);
    const shown = (el) => {
        const box = el.getBoundingClientRect();
        return box.width > 1 && box.height > 1 && el.checkVisibility({ opacityProperty: true, visibilityProperty: true });
    };
    const opacity = (el) => (el ? Number(getComputedStyle(el).opacity) * opacity(el.parentElement) : 1);
    // Every colour that can lie behind an element: each stop of a gradient counts.
    const behind = (el) => {
        const layers = [];
        for (let at = el; at; at = at.parentElement) {
            const style = getComputedStyle(at);
            const stops = [...style.backgroundImage.matchAll(/(?:rgba?|color)\([^)]+\)/g)].map((m) => parse(m[0]));
            if (stops.length) layers.push(stops);
            const colour = parse(style.backgroundColor);
            if (colour && colour[3] > 0) layers.push([colour]);
            if (colour && colour[3] === 1) break;
        }
        return layers.reverse().reduce((under, stops) => under.flatMap((b) => stops.map((s) => over(s, b))).slice(0, 12),
            [dark ? [18, 18, 18, 1] : [255, 255, 255, 1]]);
    };
    const found = [];
    const compare = (kind, el, colour, alpha, needed, text) => {
        const ink = parse(colour);
        const [ratio, ground] = behind(el).map((b) => [contrast(over([ink[0], ink[1], ink[2], ink[3] * alpha], b), b), b])
            .sort((a, b) => a[0] - b[0])[0];
        if (ratio < needed) {
            found.push({ kind, id: el.id, where: where(el), detail: `${ratio.toFixed(2)}:1, ${hex(ink)} on ${hex(ground)}`, text: text.trim().slice(0, 40) });
        }
    };
    const exempt = '[disabled], .disabled, .crumb-sep, .leaflet-container'; // switched off, decoration, or a map's own
    const texts = document.createTreeWalker(document.body, NodeFilter.SHOW_TEXT);
    const holders = new Set();
    while (texts.nextNode()) if (texts.currentNode.textContent.trim()) holders.add(texts.currentNode.parentElement);
    for (const el of holders) {
        if (/^(SCRIPT|STYLE|NOSCRIPT|OPTION|TEMPLATE)$/.test(el.tagName) || el.closest(exempt) || !shown(el)) continue;
        const style = getComputedStyle(el);
        const size = parseFloat(style.fontSize);
        const large = size >= 24 || (size >= 18.66 && Number(style.fontWeight) >= 700);
        compare('text', el, style.color, opacity(el), large ? 3 : 4.5, el.textContent);
    }
    for (const el of document.querySelectorAll('i[class*="fa-"], svg.icon')) {
        if (!el.closest(exempt) && shown(el)) compare('icon', el, getComputedStyle(el).color, opacity(el), 3, '');
    }
    for (const el of document.querySelectorAll('input[placeholder], textarea[placeholder]')) {
        const style = getComputedStyle(el, '::placeholder');
        if (!el.disabled && shown(el)) compare('placeholder', el, style.color, opacity(el) * Number(style.opacity), 4.5, el.placeholder);
    }
    for (const el of dark ? document.querySelectorAll('body, body *') : []) {
        const box = el.getBoundingClientRect();
        const colour = parse(getComputedStyle(el).backgroundColor);
        if (!colour || colour[3] <= 0.6 || luminance(colour) <= 0.4 || box.width * box.height < 300) continue;
        if (!el.closest('svg, .leaflet-container') && shown(el)) {
            found.push({ kind: 'light box', id: el.id, where: where(el), detail: hex(colour), text: el.textContent.trim().replace(/\s+/g, ' ').slice(0, 40) });
        }
    }
    return found;
}

// A page that was redirected, or lost a stylesheet, would pass without having been looked at.
async function openPage(page, base, target, theme) {
    for (let attempt = 1; ; attempt += 1) {
        const answer = await page.goto(base + target.url, { waitUntil: 'load', timeout: 40000 });
        const at = new URL(page.url());
        const wanted = new URL(base + target.url);
        if (answer.status() !== 200 || at.pathname !== wanted.pathname) throw new Error(`answered ${answer.status()} at ${at.pathname}`);
        const missing = await page.evaluate(() => [...document.querySelectorAll('link[rel="stylesheet"]')].filter((l) => !l.sheet).map((l) => l.href));
        if (!missing.length) break;
        if (attempt === 3) throw new Error(`a stylesheet did not load: ${missing.join(', ')}`);
    }
    const shows = await page.evaluate(() => document.documentElement.getAttribute('data-theme'));
    if (shows !== theme) throw new Error(`the page is ${shows}, not ${theme}`);
    await page.addStyleTag({ content: STILL });
    await page.waitForLoadState('networkidle', { timeout: 4000 }).catch(() => {}); // a page that polls never idles
}

async function look(browser, base, seed, target, theme, shots) {
    const context = await browser.newContext({ viewport: SIZES.laptop, colorScheme: theme });
    try {
        if (target.session) await context.addCookies([{ name: seed.session_cookie, value: target.session, url: base }]);
        await context.addInitScript(() => localStorage.setItem('kazi_tour_seen', 'true'));
        const page = await context.newPage();
        await openPage(page, base, target, theme);
        const found = [];
        const collect = async (state) => (await page.evaluate(findUnreadable, { dark: theme === 'dark' }))
            .forEach((item) => found.push({ ...item, at: `${target.name} ${theme} ${state}` }));
        for (const [size, viewport] of Object.entries(SIZES)) {
            await page.setViewportSize(viewport);
            await page.waitForTimeout(150);
            await collect(size);
            if (shots) await page.screenshot({ path: path.join(shots, `${target.name}-${theme}-${size}.png`), fullPage: !/chat$/.test(target.name) });
        }
        await page.setViewportSize(SIZES.laptop);
        await page.addStyleTag({ content: OPENED });
        await collect('opened');
        return found;
    } finally {
        await context.close();
    }
}

// One line for each thing to fix, however many pages show it.
function report(found) {
    const groups = new Map();
    for (const item of found) {
        const key = [item.kind, item.where, item.detail].join(' | ');
        if (!groups.has(key)) groups.set(key, { text: item.text, at: new Set() });
        groups.get(key).at.add(item.at);
    }
    return [...groups].map(([key, { text, at }]) => `${key}${text ? ` | "${text}"` : ''}\n       ${[...at].slice(0, 4).join(', ')}${at.size > 4 ? ` and ${at.size - 4} more` : ''}`);
}

async function main() {
    const args = Object.fromEntries([0, 2].map((i) => process.argv.slice(2 + i, 4 + i)));
    const base = args['--base-url'].replace(/\/$/, '');
    const seed = JSON.parse(fs.readFileSync(args['--seed'], 'utf8'));
    const only = (process.env.HARNESS_ONLY || '').split(',').filter(Boolean);
    const all = pagesOf(seed);
    const unknown = only.filter((name) => !all.some((p) => p.name === name));
    if (unknown.length) throw new Error(`no such page: ${unknown.join(', ')}. Pages: ${all.map((p) => p.name).join(' ')}`);
    const shots = process.env.HARNESS_SHOTS ? path.join(__dirname, 'out', 'shots') : null;
    if (shots) fs.mkdirSync(shots, { recursive: true });

    const jobs = all.filter((p) => !only.length || only.includes(p.name)).flatMap((p) => ['dark', 'light'].map((theme) => [p, theme]));
    const total = jobs.length;
    const found = [];
    const broken = [];
    const browser = await launchBrowser();
    const worker = async () => {
        while (jobs.length) {
            const [target, theme] = jobs.shift();
            try {
                found.push(...await look(browser, base, seed, target, theme, shots));
            } catch (err) {
                broken.push(`${target.name} ${theme}: ${String(err.message).split('\n')[0]}`);
            }
        }
    };
    await Promise.all([worker(), worker(), worker()]);
    await browser.close();
    const lines = report(found);
    lines.forEach((line) => console.log(`FAIL ${line}`));
    broken.forEach((line) => console.log(`FAIL could not look at ${line}`));
    console.log(`contrast: ${total} views of ${total / 2} pages, ${lines.length} things to fix, ${broken.length} not seen`);
    if (lines.length || broken.length) process.exitCode = 1;
}

if (require.main === module) {
    main().catch((err) => {
        console.error(err);
        process.exit(1);
    });
}

module.exports = { findUnreadable, report };
