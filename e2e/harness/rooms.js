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
async function open(browser, room, { hold } = {}) {
    const context = await browser.newContext({ viewport: { width: 1280, height: 800 } });
    await context.addCookies([{ name: seed.session_cookie, value: seed.session_key, url: base }]);
    await context.addInitScript(() => {
        localStorage.setItem('kazi_tour_seen', 'true');
        // Notes each answer once the page's own code has dealt with it.
        window.answers = [];
        // Messages stop here: a saved one would change the room for the harness steps after this one.
        window.sent = [];
        const send = WebSocket.prototype.send;
        WebSocket.prototype.send = function (data) {
            const frame = JSON.parse(data);
            if (!['new_message', 'voice_message'].includes(frame.command)) return send.call(this, data);
            window.sent.push([Number(this.url.match(/chat\/(\d+)/)[1]), Number(frame.chatid), frame.message || `${frame.command} ${frame.file_data.length > 100}${frame.text ? `: ${frame.text}` : ''}`]);
            return undefined;
        };
        const real = window.fetch;
        window.fetch = async (url, options) => {
            const response = await real(url, options);
            const json = response.json.bind(response);
            response.json = async () => {
                const data = await json();
                setTimeout(() => window.answers.push(String(url)));
                return data;
            };
            return response;
        };
    });
    const page = await context.newPage();
    const held = {};
    page.hold = (name) => {
        let release;
        const gate = new Promise((resolve) => { release = resolve; });
        held[name] = gate;
        return () => { if (held[name] === gate) delete held[name]; release(); };
    };
    if (hold) page.release = page.hold(hold);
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
        const isConnected = who === 'demo-amina';
        return answer(route, `link-${who}`, { isConnected, bookingLink: isConnected ? `https://calendly.test/${who}` : null });
    });
    await page.route('**/uploads/', (route) => answer(route, 'upload', { content: 'the attached file' }));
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
const answered = (page, part, times = 1) => page.waitForFunction(([p, n]) => window.answers.filter((url) => url.includes(p)).length >= n,
    [part, times], { timeout: 5000 });
// Lets a held answer go and waits until the page has dealt with it.
const late = async (page, release, part) => {
    const before = await page.evaluate((p) => window.answers.filter((url) => url.includes(p)).length, part);
    release();
    await answered(page, part, before + 1);
};

const CHECKS = [];
const check = (name, fn) => CHECKS.push([name, fn]);

check('export: the link exports the room on screen', async (browser) => {
    const page = await open(browser, AI);
    for (const room of [TEAM, DIRECT, AI]) {
        await go(page, room);
        const href = await page.evaluate(() => [...document.querySelectorAll('.chat-header a.menu-item')]
            .find((a) => /Export chat/.test(a.textContent)).getAttribute('href'));
        assert.strictEqual(href, `/chatbot/rooms/${room}/export/`);
        assert.strictEqual((await page.request.get(base + href)).status(), 200);
    }
});

check('back: Back and Forward show the room in the address', async (browser) => {
    const page = await open(browser, AI);
    const shown = () => page.evaluate(() => [location.pathname.match(/home\/(\d+)/)[1], window.currentRoomId,
        [...document.querySelectorAll('.room-view')].filter((el) => el.style.display !== 'none').map((el) => el.id.replace('room-container-', '')).join(),
        document.getElementById('exportChatLink').getAttribute('href').match(/rooms\/(\d+)/)[1]]);
    const name = () => page.evaluate(() => document.querySelector('.chat-header h6').textContent.trim());
    const first = await name();
    await go(page, TEAM);
    const second = await name();
    await go(page, DIRECT);
    for (const [step, room, called] of [['goBack', TEAM, second], ['goBack', AI, first], ['goForward', TEAM, second]]) {
        await page[step]();
        await page.waitForFunction((id) => window.currentRoomId === String(id), room, { timeout: 5000 });
        await onScreen(page, room);
        assert.deepStrictEqual([...await shown(), await name()], [...Array(4).fill(String(room)), called]);
    }
    // A dialog would act on the room Back brings up.
    // `over` is set once the dialog can no longer open by itself: the upload window's wait has ended.
    const dialogs = {
        invite: "KaziOverlay.open(document.getElementById('inviteUserModal')); window.over = true;",
        upload: 'window.messageActions.openUploadModal().then(() => { window.over = true; });',
        form: "window.kaziAssistant.openActionForm({ label: 'Sample' }, document.body); window.over = true;",
    };
    const shows = 'dialog[open]';
    for (const dialog of Object.values(dialogs)) {
        for (const slidIn of [true, false]) {
            await go(page, TEAM);
            await page.evaluate(`window.over = false; ${dialog} ${slidIn ? '' : 'history.back();'} 0`);
            if (slidIn) {
                await page.waitForFunction((s) => document.querySelector(s)
                    && document.querySelector(s).getAnimations({ subtree: true }).every((a) => a.playState === 'finished'), shows, { timeout: 5000 });
                await page.goBack();
            }
            await page.waitForFunction((id) => window.currentRoomId === String(id), AI, { timeout: 5000 });
            await onScreen(page, AI);
            await page.waitForFunction((s) => window.over && !document.querySelector(s), shows, { timeout: 5000 });
        }
    }
});

check('bell: a room you open leaves the count, and one you were reading does not come back', async (browser) => {
    const page = await open(browser, AI);
    const unread = new Set([TEAM, DIRECT].map(String));
    await page.route(/\/api\/rooms\/\d+\/read\/$/, async (route) => {
        await new Promise((resolve) => { setTimeout(resolve, 200); }); // slower than the count: the order must not rest on luck
        unread.delete(route.request().url().match(/rooms\/(\d+)/)[1]);
        await route.fulfill({ json: { status: 'ok' } });
    });
    await page.route(/\/notifications\/api\/counts\//, (route) => {
        const here = new URL(route.request().url()).searchParams.get('exclude_room_id');
        return route.fulfill({ json: { unread_rooms: [...unread].filter((id) => id !== here).length, pending_reminders: 0, unread_notifications: 0 } });
    });
    const says = (count) => page.waitForFunction((want) => document.getElementById('unreadRoomsBadge').textContent === String(want), count, { timeout: 5000 });
    await page.evaluate(() => window.notificationCenter.refresh());
    await says(2);
    await go(page, TEAM);
    await says(1);
    unread.add(String(TEAM)); // someone writes while you read
    await go(page, DIRECT);
    await says(0);
});

check('menu: a reply that ended in a hidden room has a menu that opens', async (browser) => {
    const page = await open(browser, AI);
    await go(page, TEAM);
    await page.evaluate((id) => {
        [{ type: 'turn.started', request_message_id: 1, model: 'm', user: 'demo', persona: null }, { type: 'part.started', part_id: 'p0', channel: 'answer' },
            { type: 'text.delta', part_id: 'p0', text: 'Done.' }, { type: 'turn.completed', final_message_id: 990002, final_text: 'Done.' }]
            .forEach((frame, seq) => handleV2Frame({ v: 2, turn_id: 'hidden-turn', seq, ...frame }, id));
        createMessage({ id: 990003, member: 'kazi', content: 'Saved', timestamp: new Date().toISOString() }, id);
    }, String(AI));
    await page.waitForSelector('.message-actions-btn[data-message-id="990003"]', { state: 'attached', timeout: 5000 }); // added a moment later
    await go(page, AI);
    for (const id of [990002, 990003]) {
        await page.click(`.message-actions-btn[data-message-id="${id}"]`);
        await page.waitForSelector(`.message-actions-menu:popover-open [data-action="pin"][data-message-id="${id}"]`, { state: 'visible', timeout: 5000 });
        await page.keyboard.press('Escape');
    }
});

check('history: older messages asked for while the connection is away come once it is back', async (browser) => {
    const page = await open(browser, DIRECT);
    const errors = [];
    const asked = [];
    page.on('pageerror', (err) => errors.push(String(err)));
    page.on('websocket', (socket) => socket.on('framesent', ({ payload }) => { if (/before_id/.test(payload)) asked.push(JSON.parse(payload).before_id); }));
    await page.hover('#chat-rooms-container');
    await page.mouse.wheel(0, -200);
    await page.waitForFunction(() => !window.chatScroll.isFollowing(), null, { timeout: 5000 });
    const oldest = await page.evaluate((id) => activeRooms[id].oldestMsgId, DIRECT);
    await page.evaluate((id) => activeRooms[id].socket.refresh(), DIRECT);
    await page.waitForFunction((id) => activeRooms[id].socket.readyState !== 1, DIRECT, { timeout: 5000 });
    await page.evaluate((id) => { setTimeout(() => loadOlderMessages(String(id))); }, DIRECT); // on its own, as the page calls it
    await page.waitForFunction(([id, last]) => [...document.querySelectorAll(`#messages-room-${id} li[id^="message-"]`)]
        .some((el) => Number(el.id.slice(8)) < last), [DIRECT, oldest], { timeout: 10000 });
    assert.deepStrictEqual([errors, asked], [[], [oldest]]);
});

check('model: the list arriving while the menu is open keeps the focus in it', async (browser) => {
    const page = await open(browser, AI);
    await labelIs(page, 'Model One');
    const release = page.hold(`model-${TEAM}`);
    await go(page, TEAM);
    await page.click('[popovertarget="modelMenu"]');
    await page.waitForFunction(() => document.activeElement.closest('#modelMenu'), null, { timeout: 3000 });
    await page.keyboard.press('ArrowDown');
    const at = () => page.evaluate(() => (document.activeElement.closest('#modelMenu') ? document.activeElement.dataset.model : 'outside'));
    const before = await at();
    await late(page, release, `/rooms/${TEAM}/model/`);
    await labelIs(page, 'Model Two');
    assert.deepStrictEqual([before !== 'outside', await at()], [true, before]);
});

check('dialogs: Tab stays in the one on top, whatever their order on the page', async (browser) => {
    const page = await open(browser, AI);
    await page.evaluate(() => ['quotaModal', 'createRoomModal'].forEach((id) => KaziOverlay.open(document.getElementById(id))));
    const seen = [];
    for (let i = 0; i < 4; i += 1) {
        await page.keyboard.press('Tab');
        seen.push(await page.evaluate(() => document.activeElement.closest('dialog')?.id + ' ' + document.activeElement.textContent.trim().slice(0, 7)));
    }
    assert.deepStrictEqual(seen, ['createRoomModal General', 'createRoomModal Private', 'createRoomModal', 'createRoomModal General'].map((s) => (s.includes(' ') ? s : `${s} `)));
});

check('model: the picker shows and saves the model of the room on screen', async (browser) => {
    const page = await open(browser, AI);
    await labelIs(page, 'Model One');
    await go(page, TEAM);
    await labelIs(page, 'Model Two');
    await page.click('.chat-tools > .model-selector > button');
    assert.deepStrictEqual(await page.evaluate(() => [...document.querySelectorAll('.chat-tools > .model-selector .model-option[aria-current="true"]')]
        .map((el) => el.dataset.model)), ['deepseek/two']);
    await page.click('.chat-tools > .model-selector [data-model="openai/one"]');
    await page.waitForSelector('#modelMenu', { state: 'hidden', timeout: 3000 });
    await page.waitForFunction(() => document.activeElement.matches('[popovertarget="modelMenu"]'), null, { timeout: 3000 });
    await labelIs(page, 'Model One');
    assert.deepStrictEqual(page.posts, [[TEAM, 'openai/one']]);
    await go(page, DIRECT);
    await labelIs(page, 'Auto');
    await go(page, TEAM);
    await labelIs(page, 'Model One');
});

check('model: a late answer for the old room changes nothing on screen', async (browser) => {
    const page = await open(browser, AI, { hold: `model-${AI}` });
    await go(page, TEAM);
    await labelIs(page, 'Model Two');
    await late(page, page.release, `rooms/${AI}/model`);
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
    await answered(page, 'booking-link');
    assert.strictEqual(await offered(page, MEET), false);
    await go(page, DIRECT);
    await page.waitForFunction((s) => document.querySelector(s).style.display !== 'none', MEET, { timeout: 5000 });
    await go(page, TEAM);
    assert.strictEqual(await offered(page, MEET), false);
});

check('meeting: a late answer about the old person changes nothing', async (browser) => {
    const page = await open(browser, DIRECT, { hold: 'link-demo-amina' });
    await go(page, TEAM);
    await late(page, page.release, 'booking-link');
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
    await late(page, release, 'booking-link');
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
    await page.click('#contextTab-context');
    await page.waitForFunction(() => document.querySelector('#contextPanelContent .context-section'), null, { timeout: 5000 });
});

check('attach: a file goes to the room it was attached in and does not scroll another', async (browser) => {
    const page = await open(browser, AI);
    const release = page.hold('upload');
    await page.setInputFiles('#fileInput', { name: 'a.txt', mimeType: 'text/plain', buffer: Buffer.from('a') });
    await go(page, DIRECT);
    const top = () => page.evaluate(() => Math.round(document.getElementById('chat-rooms-container').scrollTop));
    await page.hover('#chat-rooms-container');
    await page.mouse.wheel(0, -400);
    await page.waitForFunction(() => !window.chatScroll.isFollowing(), null, { timeout: 5000 });
    const reading = await top();
    await late(page, release, '/uploads/');
    assert.deepStrictEqual(await page.evaluate(() => window.sent), [[AI, AI, 'the attached file']]);
    assert.strictEqual(await page.evaluate(() => window.chatScroll.isFollowing()), false);
    assert.ok(await top() <= reading, 'the reader stays where they were');
});

const DOT = Buffer.from('iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mNk+M9QDwADhgGAWjR9awAAAABJRU5ErkJggg==', 'base64');
check('attach: a picture waits above the text box and goes out with the words, on a phone and a laptop', async (browser) => {
    const page = await open(browser, AI);
    const picture = { name: `${'a long name '.repeat(12)}.png`, mimeType: 'image/png', buffer: DOT };
    const card = () => page.evaluate(() => {
        const box = (s) => document.querySelector(s).getBoundingClientRect();
        const [all, x, words] = ['.file-preview', '.close-preview', '.input-group'].map(box);
        return { shown: all.height > 0, above: all.bottom <= words.top, inside: all.left >= 0 && all.right <= window.innerWidth && x.right <= all.right && x.width > 0, low: all.height < 100 };
    });
    for (const size of [{ width: 390, height: 844 }, { width: 1280, height: 800 }]) {
        await page.setViewportSize(size);
        await page.evaluate(() => { window.sent = []; });
        await page.setInputFiles('#fileInput', picture);
        await page.waitForFunction(() => document.querySelector('.preview-content img')?.naturalWidth > 0, null, { timeout: 5000 });
        assert.deepStrictEqual(await card(), { shown: true, above: true, inside: true, low: true });
        await page.click('.close-preview');
        assert.strictEqual((await card()).shown, false);
        await page.setInputFiles('#fileInput', picture); // the same one again
        await page.fill('#chat-message-input', 'what is this?');
        assert.deepStrictEqual(await page.evaluate(() => window.sent), []);
        await page.click('#chat-message-submit');
        await page.waitForFunction(() => window.sent.length, null, { timeout: 5000 });
        assert.deepStrictEqual(await page.evaluate(() => window.sent), [[AI, AI, 'what is this?\n\nthe attached file']]);
        assert.strictEqual((await card()).shown, false);
    }
});

check('attach: a file can be cancelled while a picture waits, on a phone and a laptop', async (browser) => {
    const page = await open(browser, AI);
    const row = page.locator('.file-on-its-way');
    await page.evaluate(() => {
        const upload = window.uploadFile;
        window.uploadsEnded = 0;
        window.uploadFile = (...args) => upload(...args).finally(() => { window.uploadsEnded += 1; });
    });
    let uploads = 0;
    for (const size of [{ width: 390, height: 844 }, { width: 1280, height: 800 }]) {
        await page.setViewportSize(size);
        await page.setInputFiles('#fileInput', { name: 'dot.png', mimeType: 'image/png', buffer: DOT });
        const release = page.hold('upload');
        await page.setInputFiles('#fileInput', { name: `${'a long name '.repeat(12)}.pdf`, mimeType: 'application/pdf', buffer: Buffer.from('a') });
        await row.waitFor({ timeout: 5000 });
        const seen = await page.evaluate(() => {
            const [file, x, card, words] = ['.file-on-its-way', '.cancel-file', '.file-preview', '.input-group'].map((s) => document.querySelector(s).getBoundingClientRect());
            return { above: file.bottom <= card.top && card.bottom <= words.top, inside: file.left >= 0 && file.right <= window.innerWidth && x.right <= file.right, low: file.height < 100, finger: x.width >= 24 && x.height >= 24 };
        });
        assert.deepStrictEqual(seen, { above: true, inside: true, low: true, finger: true });
        await page.click('.cancel-file');
        await row.waitFor({ state: 'detached', timeout: 5000 });
        release();
        uploads += 1;
        await page.waitForFunction((ended) => window.uploadsEnded === ended, uploads, { timeout: 5000 });
        assert.deepStrictEqual(await page.evaluate(() => window.sent), []);
        assert.strictEqual(await page.locator('.close-preview').isVisible(), true, 'the picture still waits');
        await page.click('.close-preview');
    }
});

check('draft: each room keeps its own words and the message they answer', async (browser) => {
    const page = await open(browser, AI);
    const box = page.locator('#chat-message-input');
    await box.fill('for Kazi\nonly');
    await page.evaluate(() => { window.replyToMessageId = 77; });
    const tall = (await box.boundingBox()).height;
    await go(page, TEAM);
    assert.deepStrictEqual([await box.inputValue(), await page.evaluate(() => window.replyToMessageId)], ['', null]);
    assert.ok((await box.boundingBox()).height < tall, 'the empty box is low again');
    await box.fill('for the team');
    await go(page, AI);
    assert.deepStrictEqual([await box.inputValue(), await page.evaluate(() => window.replyToMessageId)], ['for Kazi\nonly', 77]);
    assert.strictEqual((await box.boundingBox()).height, tall);
    await page.goBack();
    await onScreen(page, TEAM);
    assert.strictEqual(await box.inputValue(), 'for the team');
});

check('notice: it stands above the text box and what waits there, on a phone and a laptop', async (browser) => {
    const page = await open(browser, AI);
    for (const size of [{ width: 390, height: 844 }, { width: 1280, height: 800 }]) {
        await page.setViewportSize(size);
        await page.setInputFiles('#fileInput', { name: 'dot.png', mimeType: 'image/png', buffer: DOT });
        const seen = await page.evaluate(() => {
            const say = (text) => window.messageActions.showToast(text, 'error');
            const places = () => {
                const all = [...document.querySelectorAll('.action-toast')];
                all.forEach((el) => el.getAnimations().forEach((move) => move.finish())); // where they come to rest
                const boxes = all.map((el) => el.getBoundingClientRect());
                const card = document.querySelector('.file-preview').getBoundingClientRect();
                return {
                    count: all.length,
                    apart: boxes.every((box, i) => !i || box.bottom <= boxes[i - 1].top),
                    above: boxes.every((box) => box.height > 0 && box.bottom <= card.top),
                    inside: boxes.every((box) => box.top >= 0 && box.left >= 0 && box.right <= window.innerWidth),
                };
            };
            say('Your picture is too large.');
            const one = places();
            giveWordsBack('one line\n'.repeat(8)); // the text box grows while the first notice is still there
            say('Not sent. The connection was lost. Your message is back in the text box.');
            const grown = places();
            for (let i = 0; i < 12; i++) say(i % 2 ? 'Your picture is too large.' : 'Not sent. The connection was lost. Your message is back in the text box.');
            const repeated = places();
            document.querySelectorAll('.action-toast').forEach((el) => el.remove());
            return { one, grown, repeated };
        });
        const good = { apart: true, above: true, inside: true };
        assert.deepStrictEqual(seen, { one: { count: 1, ...good }, grown: { count: 2, ...good }, repeated: { count: 2, ...good } });
        await page.click('.close-preview');
        await page.fill('#chat-message-input', '');
    }
});

check('voice: a note goes to the room it was started in, says so, and Cancel sends nothing', async (browser) => {
    const page = await open(browser, AI);
    await page.evaluate(() => {
        // Counts a recording once the page is done with it, its sending included.
        window.recordingsEnded = 0;
        const voice = window.voiceAssistant;
        const done = voice.handleRecordingStop.bind(voice);
        voice.handleRecordingStop = async (note) => { await done(note); window.recordingsEnded += 1; };
    });
    const label = () => page.evaluate(() => ['.recording-room', '.recording-state'].map((part) => document.querySelector(part))
        .filter((el) => el.textContent && el.getBoundingClientRect().width > 0).map((el) => el.textContent).join('. '));
    const record = async () => {
        await page.click('#voice-record-btn');
        await page.waitForSelector('#cancel-recording', { state: 'visible', timeout: 5000 });
        await page.waitForTimeout(400); // some sound to send
    };
    const sent = () => page.evaluate(() => window.sent.splice(0));
    const ended = (count) => page.waitForFunction((n) => window.recordingsEnded === n, count, { timeout: 5000 });
    const micStops = () => page.evaluate(() => window.voiceAssistant.mediaRecorder.stream.getTracks().forEach((track) => track.stop()));
    await record();
    assert.strictEqual(await label(), '');
    await page.click('#cancel-recording');
    await ended(1); // the browser hands over the audio after the click
    assert.deepStrictEqual(await sent(), []);
    await record();
    const name = await page.evaluate(() => document.querySelector('.chat-header h6').textContent.trim());
    await go(page, DIRECT);
    assert.strictEqual(await label(), `For ${name}`);
    await page.click('#voice-record-btn');
    await ended(2);
    assert.deepStrictEqual(await sent(), [[AI, AI, 'voice_message true']]);
    const says = (text) => page.waitForFunction((want) => document.querySelector('.recording-state').textContent === want, text, { timeout: 5000 });
    let count = 2;
    for (const [button, want] of [['#cancel-recording', []], ['#voice-record-btn', [[DIRECT, DIRECT, 'voice_message true']]]]) {
        await record();
        await micStops();
        await says('Mic stopped');
        await ended(count += 1);
        assert.deepStrictEqual(await sent(), [], 'nothing goes before Stop');
        await page.click(button);
        if (want.length) await page.waitForFunction(() => window.sent.length > 0, null, { timeout: 5000 });
        else await page.waitForTimeout(300); // nothing to wait for: time in which a note could wrongly go
        assert.deepStrictEqual(await sent(), want);
    }
    // The note's room loses its connection: the note is kept, and goes there once it is back.
    const online = (yes) => page.evaluate(([id, state]) => { activeRooms[id].socket.readyState = state; }, [DIRECT, yes ? 1 : 3]);
    await record();
    await page.evaluate(() => { window.voiceAssistant.note.roomName = 'A room with a very long name '.repeat(4); });
    await go(page, AI);
    await online(false);
    await page.click('#voice-record-btn');
    await says('Not sent, try again');
    const cut = await page.evaluate(() => {
        const [room, state] = ['.recording-room', '.recording-state'].map((part) => document.querySelector(part));
        return [room.scrollWidth > room.clientWidth, state.scrollWidth > state.clientWidth];
    });
    assert.deepStrictEqual(cut, [true, false], 'a long room name is cut, never the state');
    assert.deepStrictEqual(await sent(), []);
    const shot = async (name) => {
        if (!process.env.HARNESS_SHOTS) return;
        const out = require('path').join(__dirname, 'out', 'shots');
        fs.mkdirSync(out, { recursive: true });
        await page.waitForTimeout(600); // a picture of the page at rest: the phone's sidebar slides away first
        await page.screenshot({ path: `${out}/${name}.png` });
    };
    await shot('unsent-laptop');
    await page.setViewportSize({ width: 390, height: 780 });
    const shown = await page.evaluate(() => {
        const width = (part) => document.querySelector(part).getBoundingClientRect().width;
        return [width('.recording-room') > 100, ...['.when-unsent', '.when-recording', '.recording-timer', '#recording-waveform'].map((part) => width(part) > 0)];
    });
    assert.deepStrictEqual(shown, [true, true, false, false, false], 'on a phone: a readable room, a send button, no dead recorder parts');
    await shot('unsent-phone');
    await page.setViewportSize({ width: 1280, height: 800 });
    await online(true);
    await page.click('#voice-record-btn');
    await page.waitForFunction(() => window.sent.length > 0, null, { timeout: 5000 });
    assert.deepStrictEqual(await sent(), [[DIRECT, DIRECT, 'voice_message true']]);
});

check('voice: Cancel and Send can be reached while recording, and the level fills its place, on a phone and a laptop', async (browser) => {
    const page = await open(browser, AI);
    for (const [width, height] of [[390, 780], [1280, 800]]) {
        await page.setViewportSize({ width, height });
        await page.focus('#chat-message-input'); // the shortcut works while typing too
        await page.keyboard.press('Control+m');
        await page.waitForSelector('#cancel-recording', { state: 'visible', timeout: 5000 });
        await page.waitForTimeout(500);
        const seen = await page.evaluate(() => {
            const reached = ['#cancel-recording', '#voice-record-btn'].map((part) => {
                const box = document.querySelector(part).getBoundingClientRect();
                const top = document.elementFromPoint(box.x + box.width / 2, box.y + box.height / 2);
                return Boolean(top && top.closest(part)) && box.width >= 44 && box.height >= 44;
            });
            const level = document.querySelector('.recording-canvas');
            return [...reached, Math.abs(level.width / devicePixelRatio - level.clientWidth) <= 1];
        });
        assert.deepStrictEqual(seen, [true, true, true], `at ${width}`);
        const focus = () => page.evaluate(() => document.activeElement.id);
        assert.strictEqual(await focus(), 'voice-record-btn');
        await page.keyboard.press('Escape');
        await page.waitForSelector('#cancel-recording', { state: 'hidden', timeout: 5000 });
        assert.strictEqual(await focus(), 'chat-message-input', 'typing goes on where it was');
    }
    assert.deepStrictEqual(await page.evaluate(() => window.sent), []);
    await page.focus('#chat-message-input');
    await page.keyboard.press('Control+m');
    await page.waitForSelector('#cancel-recording', { state: 'visible', timeout: 5000 });
    await page.waitForTimeout(400); // some sound to send
    await page.keyboard.press('Enter');
    await page.waitForFunction(() => window.sent.length > 0, null, { timeout: 5000 });
    assert.deepStrictEqual(await page.evaluate(() => window.sent), [[AI, AI, 'voice_message true']]);
});

check('voice: the words can be checked, corrected and sent, or tried again, on a phone and a laptop', async (browser) => {
    const page = await open(browser, AI);
    let reply;
    await page.route('**/voice/words/', (route) => route.fulfill(reply));
    const sent = () => page.evaluate(() => window.sent.splice(0));
    const card = (state) => page.waitForSelector(`#voice-check[data-state="${state}"]`, { state: 'visible', timeout: 5000 });
    // Which of these can be pressed: on top at their middle, and large enough for a finger.
    const reached = (...parts) => page.evaluate((ids) => ids.filter((id) => {
        const box = document.getElementById(id).getBoundingClientRect();
        const top = document.elementFromPoint(box.x + box.width / 2, box.y + box.height / 2);
        return top && top.closest(`#${id}`) && box.width >= 44 && box.height >= 44;
    }), parts);
    const all = ['play', 'discard', 'send', 'again', 'type', 'as-is'].map((name) => `voice-check-${name}`).concat('chat-message-input');
    const check = async () => {
        await page.click('#voice-record-btn');
        await page.waitForSelector('#check-recording', { state: 'visible', timeout: 5000 });
        await page.waitForTimeout(400); // some sound to send
        assert.deepStrictEqual(await reached('cancel-recording', 'check-recording', 'voice-record-btn'), ['cancel-recording', 'check-recording', 'voice-record-btn']);
        await page.click('#check-recording');
    };
    for (const [width, height] of [[390, 780], [1280, 800]]) {
        await page.setViewportSize({ width, height });
        reply = { status: 502, json: { error: 'The speech service did not answer.' } };
        await check();
        await card('failed');
        assert.deepStrictEqual(await reached(...all), ['voice-check-play', 'voice-check-discard', 'voice-check-again', 'voice-check-type', 'voice-check-as-is'], `failed at ${width}`);
        reply = { json: { text: 'What is the feather in Kisumu?' } };
        await page.click('#voice-check-again');
        await card('ready');
        assert.deepStrictEqual(await reached(...all), ['voice-check-play', 'voice-check-discard', 'voice-check-send'], `ready at ${width}`);
        await page.evaluate(() => {
            const Real = window.Audio;
            window.heardToTheEnd = false;
            window.Audio = function (src) { const sound = new Real(src); sound.addEventListener('ended', () => { window.heardToTheEnd = true; }); window.Audio = Real; return sound; };
        });
        await page.click('#voice-check-play');
        await page.waitForFunction(() => window.heardToTheEnd, null, { timeout: 5000 });
        await page.waitForSelector('#voice-check-play:not(.playing)', { timeout: 5000 });
        await page.fill('#voice-check-words', 'What is the weather in Kisumu?');
        assert.deepStrictEqual(await sent(), [], 'nothing goes before Send');
        await page.click('#voice-check-send');
        await page.waitForFunction(() => document.getElementById('voice-check-hint').textContent === 'Sending…');
        assert.strictEqual(await page.isVisible('#voice-check-words'), true, 'the words stay until the note is in the chat');
        await page.evaluate((room) => window.voiceCheck.answered(room, { member: window.usernameGlobal, is_voice: true }), AI);
        await page.waitForSelector('#voice-check', { state: 'hidden', timeout: 5000 });
        assert.deepStrictEqual(await sent(), [[AI, AI, 'voice_message true: What is the weather in Kisumu?']]);
        await check();
        await card('ready');
        await page.click('#voice-check-discard');
        await page.waitForSelector('#chat-message-input', { state: 'visible', timeout: 5000 });
        assert.deepStrictEqual(await sent(), []);
    }
});

check('parts: the typing sign shows in the room where someone types, and goes', async (browser) => {
    const page = await open(browser, TEAM);
    await go(page, AI);
    const signs = () => page.evaluate((rooms) => rooms.map((id) => document.querySelector(`#room-container-${id} .typing-indicator`).checkVisibility()), [TEAM, AI]);
    const types = (room) => page.evaluate((id) => window.KaziRooms.hear(id, 'typing', { from: 'sam' }), room);
    assert.deepStrictEqual(await signs(), [false, false]);
    await types(TEAM);
    assert.deepStrictEqual(await signs(), [false, false]); // that room is not on screen
    await types(AI);
    assert.deepStrictEqual(await signs(), [false, true]);
    assert.strictEqual(await page.locator(`#room-container-${AI} .typing-indicator`).textContent(), 'sam');
    await page.waitForFunction((id) => !document.querySelector(`#room-container-${id} .typing-indicator`).checkVisibility(), AI, { timeout: 5000 });
});

check('reply: the quoted words go above the draft of the room they were asked in', async (browser) => {
    const page = await open(browser, AI);
    const reply = () => page.evaluate(() => {
        const row = [...document.querySelectorAll('.message-actions-btn')].filter((el) => el.closest('.room-view').style.display !== 'none').pop();
        return window.messageActions.replyToMessage(row.dataset.messageId, 'What Kazi said');
    });
    const box = () => page.inputValue('#chat-message-input');
    await page.fill('#chat-message-input', 'my own words');
    await reply();
    const quoted = await box();
    assert.match(quoted, /^Replying to [^]*What Kazi said[^]*\n\nmy own words$/);
    const release = await page.evaluateHandle(() => { // the answer comes when another room is on screen
        const real = window.fetch;
        let go;
        const gate = new Promise((resolve) => { go = resolve; });
        window.fetch = async (url, options) => { const answer = await real(url, options); if (String(url).includes('/reply/')) await gate; return answer; };
        return go;
    });
    const asked = reply();
    await go(page, TEAM);
    await release.evaluate((run) => run());
    await asked;
    assert.strictEqual(await box(), '');
    await go(page, AI);
    assert.strictEqual(await box(), quoted); // the new quote took the place of the first
    await page.fill('#chat-message-input', '');
    assert.strictEqual(await page.evaluate(() => window.replyToMessageId), null);
});

check('sign out: another tab says so once, and its link leads back to the room', async (browser) => {
    const context = await browser.newContext({ viewport: { width: 1280, height: 800 } });
    await context.addInitScript(() => localStorage.setItem('kazi_tour_seen', 'true'));
    const signIn = async (page) => {
        await page.fill('input[name="username"]', seed.username);
        await page.fill('input[name="password"]', 'harness-pass-not-secret');
        await page.press('input[name="password"]', 'Enter');
        await page.waitForURL((url) => url.pathname.startsWith('/chatbot/home/'));
        await onScreen(page, TEAM);
    };
    const reader = await context.newPage(); // its own login: the seeded one serves the steps after this
    await reader.goto(`${base}/accounts/login/?next=/chatbot/home/${TEAM}/`);
    const renewed = reader.waitForResponse('**/accounts/active/'); // opening the page renews the login
    await signIn(reader);
    assert.strictEqual((await renewed).status(), 204);
    const other = await context.newPage();
    await other.goto(`${base}/chatbot/home/${AI}/`);
    assert.strictEqual(await other.evaluate(async () => (await fetch('/accounts/logout/', {
        method: 'POST', headers: { 'X-CSRFToken': getCookie('csrftoken') },
    })).ok), true);
    const line = reader.locator('[data-access-lost="1"]');
    await line.waitFor({ timeout: 40000 });
    assert.strictEqual(await line.count(), 1);
    assert.strictEqual(await line.textContent(), 'You are signed out. Sign in to keep chatting.');
    // A room opened after that must say it too, not load for ever (a trial click fails while covered).
    await reader.click(`#room-li-${AI} a`);
    await reader.locator(`#messages-room-${AI} [data-access-lost="1"] a`).click({ trial: true, timeout: 5000 });
    await reader.click(`#room-li-${TEAM} a`);
    await reader.locator(`#messages-room-${TEAM} [data-access-lost="1"] a`).click();
    await signIn(reader);
    assert.strictEqual(new URL(reader.url()).pathname, `/chatbot/home/${TEAM}/`);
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
