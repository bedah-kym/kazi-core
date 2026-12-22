// After switching rooms, every control in the header and its menus acts on the
// room on screen, also when an answer for the old room comes late (#485).
// Run through run.sh.
const assert = require('assert');
const fs = require('fs');

const { launchBrowser } = require('./browser');

const args = Object.fromEntries([0, 2].map((i) => process.argv.slice(2 + i, 4 + i)));
const base = (args['--base-url'] || 'http://127.0.0.1:8765').replace(/\/$/, '');
const seed = JSON.parse(fs.readFileSync(args['--seed'], 'utf8'));
const { ai_room: AI, team_room: TEAM, scroll_room: DIRECT } = seed; // DIRECT is the chat with demo-amina

const MODELS = [['openai/one', 'Model One'], ['deepseek/two', 'Model Two']]
    .map(([id, label]) => ({ id, label, provider: id.split('/')[0], tier: 'fast' }));
const CHOSEN = { [AI]: 'openai/one', [TEAM]: 'deepseek/two', [DIRECT]: null };

// A page with the server's answers under the check's control. `page.hold(name)` keeps the
// next answers of that name back until the function it returns is called.
async function open(browser, room, { connected = ['demo-amina'], width = 1280 } = {}) {
    const context = await browser.newContext({ viewport: { width, height: 800 } });
    await context.addCookies([{ name: seed.session_cookie, value: seed.session_key, url: base }]);
    await context.addInitScript(() => localStorage.setItem('kazi_tour_seen', 'true'));
    const page = await context.newPage();
    const held = {};
    page.hold = (name) => {
        let release;
        const gate = new Promise((resolve) => { release = resolve; });
        held[name] = gate;
        return () => { if (held[name] === gate) delete held[name]; release(); };
    };
    page.posts = [];
    const answer = async (route, name, json) => {
        await held[name];
        await route.fulfill({ json }).catch(() => {});
    };
    await page.route(/\/api\/rooms\/\d+\/model\/$/, (route) => {
        const id = Number(route.request().url().match(/rooms\/(\d+)/)[1]);
        if (route.request().method() === 'POST') {
            page.posts.push([id, route.request().postDataJSON().model]);
            return answer(route, 'save', { models: MODELS, selected: null });
        }
        return answer(route, `model-${id}`, { models: MODELS, selected: CHOSEN[id] });
    });
    await page.route(/\/booking-link\/$/, (route) => {
        const who = decodeURIComponent(route.request().url().match(/username\/([^/]+)/)[1]);
        const isConnected = connected.includes(who);
        return answer(route, `link-${who}`, { isConnected, bookingLink: isConnected ? `https://calendly.test/${who}` : null });
    });
    await page.route('**/uploads/', (route) => answer(route, 'upload', { content: 'the attached file' }));
    page.sent = [];
    page.on('websocket', (ws) => ws.on('framesent', ({ payload }) => {
        const frame = JSON.parse(payload);
        if (frame.command === 'new_message') page.sent.push([Number(ws.url().match(/chat\/(\d+)/)[1]), Number(frame.chatid), frame.message]);
    }));
    await page.goto(`${base}/chatbot/home/${room}/`, { waitUntil: 'load' });
    await onScreen(page, room);
    return page;
}

const onScreen = (page, room) => page.waitForFunction((id) => document.querySelectorAll(`#messages-room-${id} .message`).length >= 3
    && !document.querySelector('.room-loader-overlay'), room, { timeout: 15000 });
const go = async (page, room) => { await page.click(`#room-li-${room} a`); await onScreen(page, room); };
const label = (page) => page.evaluate(() => [...document.querySelectorAll('.model-selector-label')].map((el) => el.textContent));
const labelIs = (page, text) => page.waitForFunction((want) => [...document.querySelectorAll('.model-selector-label')]
    .every((el) => el.textContent === want), text, { timeout: 5000 });
const offered = (page, selector) => page.evaluate((s) => {
    const el = document.querySelector(s);
    return Boolean(el) && getComputedStyle(el).display !== 'none';
}, selector);
const MEET = '#profileScheduleBtn';
const INVITE = '.invite-user-action';
// Everything already answered has been handled once a round trip through the page is done.
const settle = (page) => page.evaluate(() => new Promise((r) => { setTimeout(r, 100); }));

const CHECKS = [];
const check = (name, fn) => CHECKS.push([name, fn]);

check('export: the link exports the room on screen', async (browser) => {
    const page = await open(browser, AI);
    for (const room of [TEAM, DIRECT, AI]) {
        await go(page, room);
        const href = await page.evaluate(() => [...document.querySelectorAll('.chat-header a.dropdown-item')]
            .find((a) => /Export chat/.test(a.textContent)).getAttribute('href'));
        assert.strictEqual(href, `/chatbot/rooms/${room}/export/`);
        assert.strictEqual((await page.request.get(base + href)).status(), 200);
    }
});

check('model: the picker shows and saves the model of the room on screen', async (browser) => {
    const page = await open(browser, AI);
    await labelIs(page, 'Model One');
    await go(page, TEAM);
    await labelIs(page, 'Model Two');
    await page.click('.chat-tools > .model-selector > button');
    assert.deepStrictEqual(await page.evaluate(() => [...document.querySelectorAll('.chat-tools > .model-selector .model-option.active')]
        .map((el) => el.dataset.model)), ['deepseek/two']);
    await page.click('.chat-tools > .model-selector [data-model="openai/one"]');
    await labelIs(page, 'Model One');
    assert.deepStrictEqual(page.posts, [[TEAM, 'openai/one']]);
    await go(page, DIRECT);
    await labelIs(page, 'Auto');
    await go(page, TEAM);
    await labelIs(page, 'Model One');
});

check('model: a late answer for the old room changes nothing on screen', async (browser) => {
    const page = await open(browser, DIRECT);
    const release = page.hold(`model-${AI}`);
    await go(page, AI);
    await go(page, TEAM);
    await labelIs(page, 'Model Two');
    release();
    await settle(page);
    assert.deepStrictEqual(await label(page), ['Model Two', 'Model Two']);
    await go(page, AI);
    await labelIs(page, 'Model One');
});

check('model: a reply that lands in a hidden room is labelled with that room\'s model', async (browser) => {
    const page = await open(browser, AI);
    await labelIs(page, 'Model One');
    await go(page, TEAM);
    await labelIs(page, 'Model Two');
    assert.strictEqual(await page.evaluate((id) => {
        createMessage({ id: 990001, member: 'kazi', content: 'Late reply', timestamp: new Date().toISOString() }, id);
        return [...document.querySelectorAll(`#messages-room-${id} .kazi-badge`)].pop().textContent.trim();
    }, AI), 'Model One');
});

check('meeting: the button shows for the person on screen only', async (browser) => {
    const page = await open(browser, AI);
    await settle(page);
    assert.strictEqual(await offered(page, MEET), false);
    await go(page, DIRECT);
    await page.waitForFunction((s) => document.querySelector(s).style.display !== 'none', MEET, { timeout: 5000 });
    await go(page, TEAM);
    assert.strictEqual(await offered(page, MEET), false);
});

check('meeting: a late answer about the old person changes nothing', async (browser) => {
    const page = await open(browser, TEAM);
    const release = page.hold('link-demo-amina');
    await go(page, DIRECT);
    await go(page, TEAM);
    release();
    await settle(page);
    assert.strictEqual(await offered(page, MEET), false);
});

check('meeting: a calendar that arrives after the switch does not open', async (browser) => {
    const page = await open(browser, DIRECT);
    await page.waitForFunction((s) => document.querySelector(s).style.display !== 'none', MEET, { timeout: 5000 });
    await page.evaluate(() => {
        window.opened = [];
        window.Calendly = { initInlineWidget: (o) => window.opened.push(o.url) };
        window.open = (url) => window.opened.push(url);
    });
    const release = page.hold('link-demo-amina');
    await page.click('#moreMenuButton');
    await page.click(MEET);
    await page.keyboard.press('Escape');
    await go(page, TEAM);
    release();
    await settle(page);
    assert.deepStrictEqual(await page.evaluate(() => window.opened), []);
    await go(page, DIRECT);
    await page.waitForFunction((s) => document.querySelector(s).style.display !== 'none', MEET, { timeout: 5000 });
    await page.evaluate((s) => document.querySelector(s).click(), MEET);
    await page.waitForFunction(() => window.opened.length === 1, null, { timeout: 5000 });
    assert.deepStrictEqual(await page.evaluate(() => window.opened), ['https://calendly.test/demo-amina']);
});

check('invite: offered in a room with people, whichever room the page opened in', async (browser) => {
    const page = await open(browser, AI);
    assert.strictEqual(await offered(page, INVITE), false);
    await go(page, TEAM);
    assert.strictEqual(await offered(page, INVITE), true);
    await go(page, AI);
    assert.strictEqual(await offered(page, INVITE), false);
});

check('search: a search ends with the room it was in', async (browser) => {
    const page = await open(browser, AI);
    const hidden = (room) => page.evaluate((id) => [...document.querySelectorAll(`#messages-room-${id} li`)]
        .filter((li) => getComputedStyle(li).display === 'none').length, room);
    await page.click('#searchToggle');
    await page.fill('#messageSearchInput', 'block');
    await page.waitForFunction(() => /\d result/.test(document.getElementById('searchCount').textContent));
    assert.ok(await hidden(AI) > 0);
    await go(page, TEAM);
    assert.deepStrictEqual(await page.evaluate(() => [document.getElementById('searchPanel').classList.contains('active'),
        document.getElementById('messageSearchInput').value, document.getElementById('searchCount').textContent]), [false, '', 'No results']);
    await go(page, AI);
    assert.strictEqual(await hidden(AI), 0);
    assert.strictEqual(await page.locator('.search-highlight').count(), 0);
});

check('memory panel: opened after a switch, it loads the room on screen', async (browser) => {
    const page = await open(browser, AI);
    await page.waitForFunction(() => document.getElementById('contextPanel').dataset.loaded === 'true');
    await go(page, TEAM);
    const asked = page.waitForRequest(new RegExp(`/api/rooms/${TEAM}/context/$`), { timeout: 5000 });
    await page.click('#contextPanelToggle');
    await asked;
    await page.waitForFunction(() => document.querySelector('#contextPanelContent .context-section'), null, { timeout: 5000 });
});

check('attach: a file goes to the room it was attached in', async (browser) => {
    const page = await open(browser, AI);
    const release = page.hold('upload');
    await page.setInputFiles('#fileInput', { name: 'a.txt', mimeType: 'text/plain', buffer: Buffer.from('a') });
    await go(page, TEAM);
    release();
    await settle(page);
    assert.deepStrictEqual(page.sent, [[AI, AI, 'the attached file']]);
});

(async () => {
    const browser = await launchBrowser();
    let failed = 0;
    for (const [name, fn] of CHECKS) {
        const contexts = [];
        const own = { newContext: async (options) => { const c = await browser.newContext(options); contexts.push(c); return c; } };
        try {
            await fn(own);
            console.log(`ok   rooms, ${name}`);
        } catch (err) {
            failed += 1;
            console.log(`FAIL rooms, ${name}\n  ${String(err.message).split('\n').slice(0, 12).join('\n  ')}`);
        }
        await Promise.all(contexts.map((c) => c.close()));
    }
    await browser.close();
    console.log(`${CHECKS.length - failed} passed, ${failed} failed`);
    process.exit(failed ? 1 : 0);
})().catch((err) => { console.error(err); process.exit(1); });
