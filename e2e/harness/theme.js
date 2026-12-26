'use strict';
// F-10 real-browser checks: the theme is right at the first paint and has one owner.
// Run through run.sh after the seed writes seed.json.
const assert = require('assert');
const fs = require('fs');

const { launchBrowser } = require('./browser');

const DARK_MAX = 90; // a dark page background has every channel below this
const LIGHT_MIN = 200;

function parseArgs(argv) {
    const args = { baseUrl: 'http://127.0.0.1:8765', seed: null };
    for (let i = 0; i < argv.length; i += 2) {
        const value = argv[i + 1];
        if (!value || value.startsWith('--')) throw new Error(`${argv[i]} needs a value`);
        if (argv[i] === '--base-url') args.baseUrl = value.replace(/\/$/, '');
        else if (argv[i] === '--seed') args.seed = value;
        else throw new Error(`unknown argument: ${argv[i]}`);
    }
    if (!args.seed) throw new Error('--seed is required');
    return args;
}

// firstPaint: only theme.js may run, so the page shows what it shows before any later script.
async function open(browser, args, seed, path, { system, stored = {}, firstPaint = false, signedOut = false }) {
    const base = new URL(args.baseUrl);
    const context = await browser.newContext({ viewport: { width: 1280, height: 800 }, colorScheme: system });
    if (!signedOut) {
        await context.addCookies([{ name: seed.session_cookie, value: seed.session_key, url: args.baseUrl }]);
    }
    await context.route('**/*', (route) => {
        const url = new URL(route.request().url());
        const late = route.request().resourceType() === 'script' && !/\/js\/theme(\.[0-9a-f]+)?\.js$/.test(url.pathname);
        return url.host !== base.host || (firstPaint && late) ? route.abort('blockedbyclient') : route.continue();
    });
    const page = await context.newPage();
    // Seed the storage once, from a page of this origin that runs no script.
    await page.goto(`${args.baseUrl}/static/css/tokens.css`);
    await page.evaluate((items) => Object.entries(items).forEach(([k, v]) => localStorage.setItem(k, v)), stored);
    await page.goto(`${args.baseUrl}${path}`, { waitUntil: 'load' });
    return { context, page };
}

function look(page) {
    return page.evaluate(() => {
        const rgb = getComputedStyle(document.body).backgroundColor.match(/[\d.]+/g).map(Number);
        return { rgb: rgb.slice(0, 3), alpha: rgb.length > 3 ? rgb[3] : 1, saved: localStorage.getItem('kazi-theme') };
    });
}

function assertTheme(seen, theme) {
    assert.strictEqual(seen.alpha, 1, 'the page body has no background of its own');
    const ok = theme === 'dark' ? seen.rgb.every((c) => c < DARK_MAX) : seen.rgb.every((c) => c > LIGHT_MIN);
    assert.ok(ok, `expected a ${theme} page, its background is rgb(${seen.rgb.join(', ')})`);
}

const FIRST_PAINT = [
    ['a saved dark choice beats a light system', { system: 'light', stored: { 'kazi-theme': 'dark' } }, 'dark'],
    ['a saved light choice beats a dark system', { system: 'dark', stored: { 'kazi-theme': 'light' } }, 'light'],
    ['no choice follows a dark system', { system: 'dark' }, 'dark'],
    ['no choice follows a light system', { system: 'light' }, 'light'],
    ['dark chosen on an older version is kept', { system: 'light', stored: { theme: 'dark' } }, 'dark'],
    ['light saved by an older version was no choice', { system: 'dark', stored: { theme: 'light' } }, 'dark'],
];

async function main() {
    const args = parseArgs(process.argv.slice(2));
    const seed = JSON.parse(fs.readFileSync(args.seed, 'utf8'));
    const pages = [['dashboard', '/accounts/dashboard/'], ['chat', `/chatbot/home/${seed.ai_room}/`]];
    const browser = await launchBrowser();
    let passed = 0;
    let failed = 0;
    async function check(name, path, options, fn) {
        let opened;
        try {
            opened = await open(browser, args, seed, path, options);
            await fn(opened.page);
            passed += 1;
            console.log(`ok   ${name}`);
        } catch (err) {
            failed += 1;
            console.log(`FAIL ${name}\n  ${String(err.message).split('\n').join('\n  ')}`);
        } finally {
            if (opened) await opened.context.close();
        }
    }
    try {
        for (const [pageName, path] of pages) {
            for (const [name, options, theme] of FIRST_PAINT) {
                await check(`theme first paint, ${pageName}: ${name}`, path, { ...options, firstPaint: true },
                    async (page) => assertTheme(await look(page), theme));
            }
            await check(`theme, ${pageName}: opening a page saves no choice`, path, { system: 'dark' }, async (page) => {
                const seen = await look(page);
                assertTheme(seen, 'dark');
                assert.strictEqual(seen.saved, null);
            });
            await check(`theme, ${pageName}: the button switches once and the choice stays`, path, { system: 'light' }, async (page) => {
                await page.evaluate(() => (document.getElementById('darkModeToggle') || document.querySelector('[data-theme-toggle]')).click());
                await page.addStyleTag({ content: '* { transition: none !important; }' });
                const clicked = await look(page);
                assertTheme(clicked, 'dark');
                assert.strictEqual(clicked.saved, 'dark');
                assert.deepStrictEqual(await page.evaluate(() => {
                    const button = document.getElementById('darkModeToggle') || document.querySelector('[data-theme-toggle]');
                    return [...button.querySelectorAll('.icon')].filter((icon) => icon.getClientRects().length)
                        .map((icon) => icon.querySelector('use').getAttribute('href').split('#')[1]);
                }), ['sun']);
                await page.reload({ waitUntil: 'load' });
                assertTheme(await look(page), 'dark');
            });
            await check(`theme, ${pageName}: an open page follows the system until a choice is made`, path, { system: 'light' }, async (page) => {
                await page.addStyleTag({ content: '* { transition: none !important; }' });
                await page.emulateMedia({ colorScheme: 'dark' });
                await page.waitForFunction(() => document.documentElement.getAttribute('data-theme') === 'dark', null, { timeout: 3000 });
                assertTheme(await look(page), 'dark');
            });
        }
        // Every field, the browser's own controls and its top bar follow too. A page's fields have our own
        // colour exactly: a field the browser colours on its own is dark too, so "dark enough" would prove nothing.
        for (const [pageName, path, ours] of [['settings', '/accounts/settings/', '--surface'], ['plan a trip', '/travel/plan/', '--surface'],
            ['sign in', '/accounts/login/', '--raised'], ['chat export', `/chatbot/rooms/${seed.ai_room}/export/?range=custom`, '--raised'], pages[1]]) {
            for (const theme of ['dark', 'light']) {
                await check(`theme, ${pageName}: fields, native controls and the browser bar are ${theme}`, path, { system: theme, signedOut: pageName === 'sign in' }, async (page) => {
                    const seen = await page.evaluate((token) => {
                        const root = document.documentElement;
                        const fields = [...document.querySelectorAll('input, select, textarea')].filter((el) => el.offsetParent
                            && !['checkbox', 'radio', 'range', 'file', 'hidden'].includes(el.type));
                        const paint = (el) => { // the first ancestor that paints a background
                            for (let at = el; at; at = at.parentElement) {
                                const parts = getComputedStyle(at).backgroundColor.match(/[\d.]+/g).map(Number);
                                if (parts.length < 4 || parts[3] === 1) return parts.slice(0, 3);
                            }
                            return [255, 255, 255];
                        };
                        const probe = document.body.appendChild(document.createElement('i'));
                        probe.style.background = `var(${token})`;
                        const ours = paint(probe);
                        probe.remove();
                        return { ours, scheme: getComputedStyle(root).colorScheme, bootstrap: root.getAttribute('data-bs-theme'),
                            bar: document.querySelector('meta[name="theme-color"]').content,
                            surface: getComputedStyle(root).getPropertyValue('--surface').trim(),
                            fields: fields.map((el) => [el.name || el.id, paint(el)]) };
                    }, ours);
                    assert.deepStrictEqual([seen.scheme, seen.bootstrap, seen.bar], [theme, theme, seen.surface]);
                    assert.ok(seen.fields.length, 'no field to look at');
                    for (const [name, rgb] of seen.fields) {
                        if (ours) assert.deepStrictEqual(rgb, seen.ours, `the field ${name} is not our field colour`);
                        const ok = theme === 'dark' ? rgb.every((c) => c < DARK_MAX) : rgb.every((c) => c > LIGHT_MIN);
                        assert.ok(ok, `the field ${name} is rgb(${rgb.join(', ')}) on a ${theme} page`);
                    }
                });
            }
        }
        await check('theme, chat export: a long chat name stays inside a phone screen', `/chatbot/rooms/${seed.ai_room}/export/`, { system: 'dark' }, async (page) => {
            await page.setViewportSize({ width: 320, height: 640 });
            const [content, screen] = await page.evaluate(() => {
                document.querySelector('.lead strong').textContent = 'a'.repeat(150);
                return [document.documentElement.scrollWidth, document.documentElement.clientWidth];
            });
            assert.ok(content <= screen, `the page is ${content} wide on a ${screen} screen`);
        });
        await check('theme, setup: a phone still reads out every step', '/accounts/login/', { system: 'dark', signedOut: true }, async (page) => {
            await page.setViewportSize({ width: 320, height: 640 });
            const names = await page.evaluate(() => {
                const steps = document.createElement('ol');
                steps.className = 'steps';
                steps.innerHTML = '<li class="is-done"><span class="step-name">One</span></li><li class="is-now"><span class="step-name">Two</span></li>';
                document.querySelector('main').append(steps);
                return [...steps.querySelectorAll('.step-name')].map((el) => [getComputedStyle(el).display !== 'none', el.offsetWidth > 1]);
            });
            assert.deepStrictEqual(names, [[true, false], [true, true]]);
        });
        await check('theme, sign in: the browser bar is right when the stylesheet is slow', '/accounts/login/', { system: 'dark', signedOut: true }, async (page) => {
            await page.route(/\/css\/tokens[^/]*\.css/, async (route) => {
                await new Promise((done) => { setTimeout(done, 500); });
                await route.continue();
            });
            await page.reload({ waitUntil: 'load' });
            assert.strictEqual(...await page.evaluate(() => [document.querySelector('meta[name="theme-color"]').content,
                getComputedStyle(document.documentElement).getPropertyValue('--surface').trim()]));
        });
        await check('theme, sign in: the button works before anyone signs in', '/accounts/login/', { system: 'light', signedOut: true }, async (page) => {
            await page.click('#darkModeToggle');
            assertTheme(await look(page), 'dark');
            await page.reload({ waitUntil: 'load' });
            const seen = await look(page);
            assertTheme(seen, 'dark');
            assert.strictEqual(seen.saved, 'dark');
        });
        await check('theme, chat: the quick settings buttons change and save the theme', pages[1][1], { system: 'light' }, async (page) => {
            await page.addStyleTag({ content: '* { transition: none !important; }' });
            for (const theme of ['dark', 'light']) {
                await page.evaluate((t) => document.querySelector(`.theme-btn[data-theme-choice="${t}"]`).click(), theme);
                const seen = await look(page);
                assertTheme(seen, theme);
                assert.strictEqual(seen.saved, theme);
                assert.deepStrictEqual(await page.evaluate(() => [
                    document.querySelector('.theme-btn[aria-pressed="true"]').textContent.toLowerCase(),
                    document.querySelector('em-emoji-picker').getAttribute('theme'),
                ]), [theme, theme]);
            }
        });
    } finally {
        await browser.close();
    }
    console.log(`${passed} passed, ${failed} failed`);
    process.exit(failed ? 1 : 0);
}

main().catch((err) => {
    console.error(err);
    process.exit(2);
});
