'use strict';
// Can a person read it? Opens the pages seed_pages.py lists, in both themes, on a laptop and a phone size, first as
// they load and then with dialogs, menus and closed details shown. Fails on faint text, a faint placeholder, a
// light box on a dark page, or a page that scrolls sideways, also on the smallest phone. Not seen: text over a photo, hover colours, and what only a live answer draws.
// Run through run.sh, which seeds the pages first. For one page and its picture:
//   HARNESS_STEPS=contrast HARNESS_ONLY=wallet,settings HARNESS_SHOTS=1 bash e2e/harness/run.sh
const fs = require('fs');
const path = require('path');

const { launchBrowser } = require('./browser');

const SIZES = { laptop: { width: 1280, height: 800 }, phone: { width: 390, height: 844 } };
const SMALLEST = { width: 320, height: 640 };
const WIDE_AT_SMALLEST = ['wallet']; // its chart, #506: the page is on a protected path
const STILL = '*, *::before, *::after { transition: none !important; animation: none !important; }';
// Shows what a click would show: dialogs, menus, panels, badges, the steps of a form.
const HIDDEN = ['.modal', '.dropdown-menu', '.dialog', '.menu', '#moreModels', '.wizard-step', '#chatApp .search-panel', '#searchNavigation',
    '.message-actions-menu', '#chatApp .kazi-quick-prompts', '#voice-recording-overlay', '#calendarConnected',
    '#navUnreadNotifications', '#topbarUnreadBadge'];
const OPENED = `${HIDDEN.join(', ')} {
    display: block !important; position: static !important; opacity: 1 !important; transform: none !important; visibility: visible !important;
}
.fade, .notif-actions { opacity: 1 !important; }`;

// Runs in the page. What the stylesheet above cannot show: closed details, and dialogs a script builds on a click.
// Answers which of the hidden parts this page has.
function openAll(hidden) {
    document.querySelectorAll('details').forEach((el) => { el.open = true; });
    if (document.getElementById('chatApp')) { // fails here if the button or the assistant is gone
        document.getElementById('openSettings').click();
        window.kaziAssistant.openActionForm({ label: 'Sample', fields: [
            { label: 'To', name: 'to', placeholder: 'A hint' }, { label: 'Kind', name: 'kind', type: 'select', options: ['One', 'Two'] },
            { label: 'Note', name: 'note', type: 'textarea', placeholder: 'A hint' }] }, document.body);
    }
    return hidden.filter((selector) => document.querySelector(selector));
}

async function openEverything(page) {
    await page.addStyleTag({ content: OPENED });
    return page.evaluate(openAll, HIDDEN);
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
    const stopsOf = (style) => [...style.backgroundImage.matchAll(/(?:rgba?|color)\([^)]+\)/g)].map((m) => parse(m[0]));
    // Every colour that can lie behind an element: each stop of a gradient counts.
    const behind = (el, pseudo) => {
        const layers = [];
        const styles = pseudo ? [pseudo] : [];
        for (let at = el; at; at = at.parentElement) styles.push(getComputedStyle(at));
        for (const style of styles) {
            const stops = stopsOf(style);
            if (stops.length) layers.push(stops);
            const colour = parse(style.backgroundColor);
            if (colour && colour[3] > 0) layers.push([colour]);
            if (colour && colour[3] === 1) break;
        }
        return layers.reverse().reduce((under, stops) => under.flatMap((b) => stops.map((s) => over(s, b))).slice(0, 12),
            [dark ? [18, 18, 18, 1] : [255, 255, 255, 1]]);
    };
    const found = [];
    const compare = (kind, el, colour, alpha, needed, text, pseudo) => {
        const ink = parse(colour);
        const [ratio, ground] = behind(el, pseudo).map((b) => [contrast(over([ink[0], ink[1], ink[2], ink[3] * alpha], b), b), b])
            .sort((a, b) => a[0] - b[0])[0];
        if (ratio < needed) {
            found.push({ kind, id: el.id, where: where(el), detail: `${ratio.toFixed(2)}:1, ${hex(ink)} on ${hex(ground)}`, text: text.trim().slice(0, 40) });
        }
    };
    const enough = (style) => {
        const size = parseFloat(style.fontSize);
        return size >= 24 || (size >= 18.66 && Number(style.fontWeight) >= 700) ? 3 : 4.5;
    };
    const exempt = '[disabled], .disabled, .crumb-sep, .leaflet-container'; // switched off, decoration, or a map's own
    const texts = document.createTreeWalker(document.body, NodeFilter.SHOW_TEXT);
    const holders = new Set();
    while (texts.nextNode()) if (texts.currentNode.textContent.trim()) holders.add(texts.currentNode.parentElement);
    for (const el of holders) {
        if (/^(SCRIPT|STYLE|NOSCRIPT|OPTION|TEMPLATE)$/.test(el.tagName) || el.closest(exempt) || !shown(el)) continue;
        const style = getComputedStyle(el);
        compare('text', el, style.color, opacity(el), enough(style), el.textContent);
    }
    // What a person typed or chose is not a text node. An empty field counts too: its colour is waiting for the typing.
    for (const el of document.querySelectorAll('input:not([type=checkbox], [type=radio], [type=range], [type=color], [type=file]), select, textarea')) {
        const text = el.tagName === 'SELECT' ? (el.selectedOptions[0] || {}).textContent : el.value;
        const style = getComputedStyle(el);
        if (!el.closest(exempt) && shown(el)) compare('value', el, style.color, opacity(el), enough(style), text || el.name || '');
    }
    // Words and signs a stylesheet writes.
    for (const el of document.querySelectorAll('body *')) {
        for (const part of ['::before', '::after']) {
            const style = getComputedStyle(el, part);
            const text = (style.content.match(/"((?:[^"\\]|\\.)*)"/) || [])[1] || (/^attr\(([\w-]+)\)$/.test(style.content) ? el.getAttribute(style.content.slice(5, -1)) : '');
            if (!text || !text.trim() || style.display === 'none' || style.visibility === 'hidden' || el.closest(exempt) || !shown(el)) continue;
            const drawing = /^[^\p{L}\p{N}]+$/u.test(text); // an icon font's glyph, a tick, a bullet
            compare('written by css', el, style.color, opacity(el) * Number(style.opacity), drawing ? 3 : enough(style), text, style);
        }
    }
    for (const el of document.querySelectorAll('svg.icon')) {
        if (!el.closest(exempt) && shown(el)) compare('icon', el, getComputedStyle(el).color, opacity(el), 3, '');
    }
    for (const el of document.querySelectorAll('input[placeholder], textarea[placeholder]')) {
        const style = getComputedStyle(el, '::placeholder');
        if (!el.disabled && shown(el)) compare('placeholder', el, style.color, opacity(el) * Number(style.opacity), 4.5, el.placeholder);
    }
    for (const el of dark ? document.querySelectorAll('body, body *') : []) {
        const box = el.getBoundingClientRect();
        const style = getComputedStyle(el);
        const colour = [parse(style.backgroundColor), ...stopsOf(style)].find((c) => c && c[3] > 0.6 && luminance(c) > 0.4);
        if (!colour || box.width * box.height < 300) continue;
        if (!el.closest('svg, .leaflet-container') && shown(el)) {
            found.push({ kind: 'light box', id: el.id, where: where(el), detail: hex(colour), text: el.textContent.trim().replace(/\s+/g, ' ').slice(0, 40) });
        }
    }
    return found;
}

// Runs in the page. What sticks out past the screen's edge, when the page scrolls sideways because of it.
function tooWide() {
    const edge = document.documentElement.clientWidth;
    const over = document.documentElement.scrollWidth - edge;
    if (over <= 0) return [];
    const widest = [...document.querySelectorAll('body *')].reduce((a, b) => (b.getBoundingClientRect().right > a.getBoundingClientRect().right ? b : a));
    return [{ kind: 'too wide', id: widest.id, where: `${widest.tagName.toLowerCase()}.${widest.classList[0] || ''}`, detail: `${over}px past the edge`,
        text: widest.textContent.trim().replace(/\s+/g, ' ').slice(0, 40) }];
}

// A page that was redirected, lost a stylesheet or is still loading would pass without having been looked at.
async function openPage(page, url, theme, patience = 15000) {
    const lost = new Set(); // asked from the network: a stylesheet that failed still has a sheet, an empty one
    const note = (request) => { if (request.resourceType() === 'stylesheet') lost.add(request.url()); };
    page.on('requestfailed', note);
    page.on('response', (response) => { if (response.status() >= 400) note(response.request()); });
    for (let attempt = 1; ; attempt += 1) {
        lost.clear();
        try {
            const answer = await page.goto(url, { waitUntil: 'load', timeout: 20000 });
            const at = new URL(page.url());
            if (answer.status() !== 200 || at.pathname !== new URL(url).pathname) throw new Error(`answered ${answer.status()} at ${at.pathname}`);
            if (lost.size) throw new Error(`a stylesheet did not load: ${[...lost].join(', ')}`);
            break;
        } catch (err) {
            if (attempt === 2) throw err;
        }
    }
    const shows = await page.evaluate(() => document.documentElement.getAttribute('data-theme'));
    if (shows !== theme) throw new Error(`the page is ${shows}, not ${theme}`);
    await page.addStyleTag({ content: STILL });
    if (await page.$('#chatApp')) { // its messages and side panel arrive after the page
        await page.waitForFunction(() => document.querySelectorAll('.message').length >= 3 && !document.querySelector('.room-loader-overlay')
            && document.getElementById('contextPanel').dataset.loaded === 'true', null, { timeout: patience })
            .catch(() => { throw new Error('the messages or the side panel never came'); });
    }
    await page.waitForLoadState('networkidle', { timeout: 4000 }).catch(() => {}); // a page that polls never idles
}

async function look(context, base, target, theme, shots, opened) {
    const page = await context.newPage();
    try {
        await openPage(page, base + target.path, theme);
        const found = [];
        for (const state of ['', ' opened']) {
            if (state) (await openEverything(page)).forEach((selector) => opened.add(selector));
            for (const [size, viewport] of Object.entries(SIZES)) {
                await page.setViewportSize(viewport);
                await page.waitForTimeout(150);
                // Shown side by side, opened dialogs can be wider than any click makes them.
                const wide = state ? [] : await page.evaluate(tooWide);
                [...wide, ...await page.evaluate(findUnreadable, { dark: theme === 'dark' })]
                    .forEach((item) => found.push({ ...item, at: `${target.name} ${theme} ${size}${state}` }));
                const file = `${target.name}-${theme}-${size}${state.replace(' ', '-')}.png`;
                if (shots) await page.screenshot({ path: path.join(shots, file), fullPage: Boolean(state) || !/chat$/.test(target.name) });
            }
            if (state || WIDE_AT_SMALLEST.includes(target.name)) continue;
            await page.setViewportSize(SMALLEST);
            await page.waitForFunction(() => document.getAnimations().every((a) => a.playState !== 'running'
                || a.effect.getComputedTiming().endTime === Infinity), null, { timeout: 5000 });
            (await page.evaluate(tooWide)).forEach((item) => found.push({ ...item, at: `${target.name} ${theme} smallest phone` }));
            if (shots) await page.screenshot({ path: path.join(shots, `${target.name}-${theme}-smallest.png`), fullPage: !/chat$/.test(target.name) });
        }
        return found;
    } finally {
        await page.close();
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
    const all = seed.pages;
    const unknown = only.filter((name) => !all.some((p) => p.name === name));
    if (unknown.length) throw new Error(`no such page: ${unknown.join(', ')}. Pages: ${all.map((p) => p.name).join(' ')}`);
    const shots = process.env.HARNESS_SHOTS ? path.join(__dirname, 'out', 'shots') : null;
    if (shots) fs.mkdirSync(shots, { recursive: true });

    const jobs = all.filter((p) => !only.length || only.includes(p.name)).flatMap((p) => ['dark', 'light'].map((theme) => [p, theme]));
    const total = jobs.length;
    const found = [];
    const broken = [];
    const opened = new Set();
    const browser = await launchBrowser();
    // One per person and theme, so a library from a CDN is fetched a few times and not once a page.
    const contexts = new Map();
    const contextFor = async (session, theme) => {
        const context = await browser.newContext({ viewport: SIZES.laptop, colorScheme: theme });
        if (session) await context.addCookies([{ name: seed.session_cookie, value: session, url: base }]);
        await context.addInitScript(() => localStorage.setItem('kazi_tour_seen', 'true'));
        return context;
    };
    const worker = async () => {
        while (jobs.length) {
            const [target, theme] = jobs.shift();
            try {
                const key = `${target.session} ${theme}`;
                if (!contexts.has(key)) contexts.set(key, contextFor(target.session, theme));
                found.push(...await look(await contexts.get(key), base, target, theme, shots, opened));
            } catch (err) {
                broken.push(`${target.name} ${theme}: ${String(err.message).split('\n')[0]}`);
            }
        }
    };
    await Promise.all([worker(), worker(), worker()]);
    await browser.close();
    // A renamed class would leave a dialog closed, and nobody would know.
    if (!only.length) HIDDEN.filter((selector) => !opened.has(selector)).forEach((selector) => broken.push(`${selector}: no page has one`));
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

module.exports = { findUnreadable, openEverything, openPage, report, tooWide };
