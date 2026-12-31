'use strict';
// Self-test for the harness: the metric functions against two fixture pages
// (one with known defects, one clean) and the shrink-only baseline rules.
// Run: node e2e/harness/selftest.js
const assert = require('assert');
const fs = require('fs');
const http = require('http');
const os = require('os');
const path = require('path');
const { pathToFileURL } = require('url');
const vm = require('vm');

const { launchBrowser } = require('./browser');
const { collectPageMetrics } = require('./metrics');
const { findUnreadable, openEverything, openPage, report, tooWide } = require('./contrast');
const { compareToBaseline, updatedBaseline } = require('./baseline');
const { parseArgs, visit } = require('./run');
let accessClose = null;
try {
    accessClose = require('../../Backend/chatbot/static/js/access-close.js');
} catch (err) {
    accessClose = null;
}

const results = [];
async function check(name, fn) {
    try {
        await fn();
        results.push([name, null]);
    } catch (err) {
        results.push([name, err]);
    }
}

async function metricsFor(browser, fixture, width) {
    const context = await browser.newContext({ viewport: { width, height: 844 }, deviceScaleFactor: 1 });
    const page = await context.newPage();
    await page.route('**/*', (route) => route.abort());
    const html = fs.readFileSync(path.join(__dirname, 'fixtures', fixture), 'utf8');
    await page.setContent(html, { waitUntil: 'load' });
    const metrics = await page.evaluate(collectPageMetrics);
    await context.close();
    return metrics;
}

async function unreadableIn(browser, fixture, dark) {
    const context = await browser.newContext({ viewport: { width: 1280, height: 800 } });
    const page = await context.newPage();
    await page.setContent(fs.readFileSync(path.join(__dirname, 'fixtures', fixture), 'utf8'), { waitUntil: 'load' });
    const found = await page.evaluate(findUnreadable, { dark });
    await context.close();
    return found;
}

const ids = (items) => items.map((item) => item.id).sort();

const CLIENT_FILES = [
    'reconnecting-websocket.js',
    'access-close.js', 'main.js',
];

function clientScriptFiles(template) {
    const files = [];
    const re = /<script src="\{%\s*static\s+'js\/([^']+)'\s*%\}"[^>]*><\/script>/g;
    for (const match of template.matchAll(re)) {
        if (CLIENT_FILES.includes(match[1])) files.push(match[1]);
    }
    return files;
}

async function runClientPage(browser, templateRel, code) {
    const root = path.resolve(__dirname, '..', '..');
    const template = fs.readFileSync(path.join(root, templateRel), 'utf8');
    const context = await browser.newContext();
    const page = await context.newPage();
    await page.clock.install();
    await page.setContent('<body><div id="chat-messages"></div><div id="messages-room-1"></div><div id="chat-rooms-container"></div></body>');
    await page.evaluate(() => {
        window.__sockets = [];
        class FakeWebSocket {
            constructor(url) {
                this.url = url;
                this.readyState = 0;
                window.__sockets.push(this);
            }
            send() {}
            close() { this.readyState = 3; }
        }
        FakeWebSocket.CONNECTING = 0;
        FakeWebSocket.OPEN = 1;
        FakeWebSocket.CLOSING = 2;
        FakeWebSocket.CLOSED = 3;
        window.WebSocket = FakeWebSocket;
    });
    for (const file of clientScriptFiles(template)) {
        const source = fs.readFileSync(path.join(root, 'Backend/chatbot/static/js', file), 'utf8');
        await page.addScriptTag({ content: source });
    }
    await page.evaluate(() => {
        connectToChat(1);
        const socket = window.__sockets[window.__sockets.length - 1];
        if (socket && socket.reconnectInterval !== undefined) {
            socket.reconnectInterval = 5;
            socket.maxReconnectInterval = 5;
        }
    });
    const initial = await page.evaluate(() => window.__sockets.length);
    await page.evaluate((closeCode) => {
        const socket = window.__sockets[window.__sockets.length - 1];
        if (socket && socket.onclose) {
            socket.onclose({ code: closeCode, reason: '', wasClean: false });
        }
    }, code);
    await page.clock.fastForward(60000);
    const count = await page.evaluate(() => window.__sockets.length);
    const message = await page.locator('[data-access-lost="1"]').count()
        ? await page.locator('[data-access-lost="1"]').first().textContent()
        : null;
    await context.close();
    return { initial, count, message };
}


async function openRoomPage(browser, realPanel) {
    // The room page as chatbase.html builds it: its <div id="contextPanel"> makes
    // window.contextPanel that element until context-panel.js's DOMContentLoaded
    // handler replaces it, and main.js's handler (registered first) runs before it.
    const root = path.resolve(__dirname, '..', '..');
    const template = fs.readFileSync(path.join(root, 'Backend/chatbot/templates/chatbot/chatbase.html'), 'utf8');
    assert.match(template, /id="contextPanel"/, 'the room page must still have the panel element');
    assert.ok(template.indexOf('js/main.js') < template.indexOf('js/context-panel.js'),
        'main.js loads before context-panel.js, so its handler runs first');
    const context = await browser.newContext();
    const page = await context.newPage();
    await page.setContent('<body><div id="chat-rooms-container"></div><div class="context-panel" id="contextPanel"></div></body>');
    await page.evaluate((withPanel) => {
        window.WebSocket = class { constructor() { this.readyState = 0; } send() {} close() {} };
        window.__marked = [];
        window.__panelRooms = [];
        window.notificationCenter = { markRoomRead: (id) => window.__marked.push(id) };
        if (withPanel) window.contextPanel = { updateRoom: (id) => window.__panelRooms.push(id) };
    }, realPanel);
    for (const file of clientScriptFiles(template)) {
        const source = fs.readFileSync(path.join(root, 'Backend/chatbot/static/js', file), 'utf8');
        await page.addScriptTag({ content: source });
    }
    const error = await page.evaluate(() => {
        try { initRoom(1); return null; } catch (e) { return String(e); }
    });
    const result = await page.evaluate(() => ({ marked: window.__marked, panelRooms: window.__panelRooms }));
    await context.close();
    return { error, ...result };
}

async function main() {
    const browser = await launchBrowser();
    try {
        const defects = await metricsFor(browser, 'defects.html', 390);
        const clean = await metricsFor(browser, 'clean.html', 390);
        const defectsWide = await metricsFor(browser, 'defects.html', 1440);

        await check('overflowRight counts the boxes that stick out past 390, not their passengers', () => {
            assert.deepStrictEqual(ids(defects.overflowRight), ['clipped', 'clipped-in-scroller', 'deeper', 'fixed-child', 'fixed-pop', 'flex-spacer', 'nested-wide', 'pushed', 'wide', 'wide-box']);
        });
        await check('overflowRight is empty at 1440, where the table fits', () => {
            assert.deepStrictEqual(ids(defectsWide.overflowRight), []);
        });
        await check('smallTapTargets counts the two 30 px controls, not hidden fields or inline links', () => {
            assert.deepStrictEqual(ids(defects.smallTapTargets), ['tiny1', 'tiny2']);
        });
        await check('smallInputs counts the 14 px text input and select, not the checkbox', () => {
            assert.deepStrictEqual(ids(defects.smallInputs), ['small-in', 'small-sel']);
        });
        await check('smallText counts the 10 px paragraph and the aria-hidden 9 px badge', () => {
            assert.deepStrictEqual(ids(defects.smallText), ['badge', 'fine']);
        });
        await check('contrast finds each kind of unreadable thing, and nothing readable', async () => {
            const found = await unreadableIn(browser, 'contrast.html', true);
            assert.deepStrictEqual(found.map((item) => `${item.kind}: ${item.id}`).sort(), [
                'icon: bad-icon', 'light box: bad-box', 'light box: bad-sheen', 'placeholder: bad-placeholder',
                'text: bad-faded', 'text: bad-gradient', 'text: bad-text', 'text: bad-tint',
                'value: bad-choice', 'value: bad-empty', 'value: bad-value', 'written by css: bad-letter', 'written by css: bad-written',
            ]);
            assert.match(found.find((item) => item.id === 'bad-text').detail, /^4\.\d\d:1, #8a867c on #262624$/);
        });
        await check('contrast does not call a light box wrong on a light page', async () => {
            const found = await unreadableIn(browser, 'contrast.html', false);
            assert.deepStrictEqual(found.filter((item) => item.kind === 'light box'), []);
        });
        await check('contrast finds what is wrong inside closed details, a dialog and a form step', async () => {
            const page = await browser.newPage();
            await page.goto(pathToFileURL(path.join(__dirname, 'fixtures', 'contrast.html')).href);
            const hidden = async () => (await page.evaluate(findUnreadable, { dark: true })).map((item) => item.id).filter((id) => id.startsWith('hidden-')).sort();
            assert.deepStrictEqual(await hidden(), []);
            assert.deepStrictEqual(await openEverything(page), ['.modal', '.wizard-step']);
            assert.deepStrictEqual(await hidden(), ['hidden-details', 'hidden-modal', 'hidden-step']);
            await page.close();
        });
        await check('contrast fails on a chat whose dialogs it cannot open', async () => {
            const page = await browser.newPage();
            await page.setContent('<div id="chatApp"></div>');
            await assert.rejects(openEverything(page), /null/);
            await page.close();
        });
        const answers = {
            '/right/': [200, '<html data-theme="dark"><link rel="stylesheet" href="/here.css">'],
            '/broken/': [500, '<html data-theme="dark">'],
            '/moved/': [302, ''],
            '/lost/': [200, '<html data-theme="dark"><link rel="stylesheet" href="/lost.css">'],
            '/light/': [200, '<html data-theme="light">'],
            '/empty-chat/': [200, '<html data-theme="dark"><div id="chatApp"></div><div id="contextPanel"></div>'],
            '/login/': [200, '<html data-theme="dark">'],
            '/here.css': [200, 'p { color: red; }', 'text/css'],
        };
        const server = http.createServer((request, response) => {
            const [status, body, type = 'text/html'] = answers[request.url] || [404, ''];
            response.writeHead(status, { 'content-type': type, ...(status === 302 ? { location: '/login/' } : {}) });
            response.end(body);
        });
        await new Promise((ready) => { server.listen(0, '127.0.0.1', ready); });
        for (const [name, at, refused] of [
            ['a page that is right', '/right/', null],
            ['a page that answers 500', '/broken/', /answered 500/],
            ['a page sent somewhere else', '/moved/', /answered 200 at \/login\//],
            ['a page that lost a stylesheet', '/lost/', /did not load.*lost\.css/],
            ['a page in the other theme', '/light/', /is light, not dark/],
            ['a chat whose messages never come', '/empty-chat/', /never came/],
        ]) {
            await check(`contrast ${refused ? 'refuses' : 'looks at'} ${name}`, async () => {
                const page = await browser.newPage();
                const opened = openPage(page, `http://127.0.0.1:${server.address().port}${at}`, 'dark', 500);
                await (refused ? assert.rejects(opened, refused) : opened);
                await page.close();
            });
        }
        server.close();
        // The real tour with its real library, on a page that took longer to load than the tour waits.
        const files = path.join(__dirname, '../../Backend/chatbot/static');
        const slowPage = `<style>${fs.readFileSync(path.join(files, 'vendor/driver.js-1.0.1/driver.css'), 'utf8')}</style>
            <script>((later) => { window.setTimeout = (run) => later(run); })(window.setTimeout);</script>
            <script>${fs.readFileSync(path.join(files, 'vendor/driver.js-1.0.1/driver.js.iife.js'), 'utf8')}</script>
            <script>${fs.readFileSync(path.join(files, 'js/onboarding.js'), 'utf8')}</script><p>A page</p>`;
        const slow = http.createServer((request, response) => {
            response.writeHead(200, { 'content-type': 'text/html; charset=utf-8' });
            response.end(slowPage);
        });
        await new Promise((ready) => { slow.listen(0, '127.0.0.1', ready); });
        await check('run counts a slow page without the tour that opens on a first visit', async () => {
            const out = fs.mkdtempSync(path.join(os.tmpdir(), 'kazi-visit-'));
            const seen = await visit(browser, { baseUrl: `http://127.0.0.1:${slow.address().port}`, out }, {},
                { name: 'slow', path: '/', signedOut: true }, { width: 1280, height: 800 });
            assert.deepStrictEqual([seen.problems, seen.errors], [[], []]);
            assert.deepStrictEqual(seen.details.smallTapTargets.map(({ selector }) => selector), []);
        });
        slow.close();
        await check('contrast names what is wider than the screen, and nothing when all fits', async () => {
            const page = await browser.newPage({ viewport: { width: 390, height: 600 } });
            await page.setContent('<body style="margin: 0"><p>Fits</p><div style="overflow: auto"><div style="width: 900px">Scrolls in its own box</div></div>');
            assert.deepStrictEqual(await page.evaluate(tooWide), []);
            await page.setContent('<body style="margin: 0"><p>Fits</p><div id="wide" style="width: 441px">Hangs off</div>');
            assert.deepStrictEqual((await page.evaluate(tooWide)).map((f) => [f.id, f.detail]), [['wide', '51px past the edge']]);
            await page.close();
        });
        await check('contrast reports one line for the same thing on many pages', () => {
            const item = { kind: 'text', where: 'p > a', detail: '2.00:1', text: 'Hi' };
            const lines = report([{ ...item, at: 'wallet dark laptop' }, { ...item, at: 'trips dark laptop' }]);
            assert.strictEqual(lines.length, 1);
            assert.match(lines[0], /wallet dark laptop, trips dark laptop/);
        });
        await check('clean page has zero on every metric', () => {
            assert.deepStrictEqual(
                Object.fromEntries(Object.entries(clean).map(([k, v]) => [k, v.length])),
                { overflowRight: 0, smallTapTargets: 0, smallInputs: 0, smallText: 0 },
            );
        });
        for (const [template, mode] of [
            ['Backend/chatbot/templates/chatbot/chatbase.html', 'main'],
        ]) {
            await check(`${path.basename(template)}: 4003 shows one line and opens no socket`, async () => {
                const result = await runClientPage(browser, template, 4003);
                assert.ok(result.initial >= 1, 'the page must open a socket');
                assert.strictEqual(result.count, result.initial, '4003 must not reconnect');
                assert.strictEqual(result.message, 'You no longer have access to this room.');
            });
            await check(`${path.basename(template)}: 4001 says signed out and opens no socket`, async () => {
                const result = await runClientPage(browser, template, 4001);
                assert.strictEqual(result.count, result.initial, '4001 must not reconnect');
                assert.strictEqual(result.message, 'You are signed out. Sign in to keep chatting.');
            });
            await check(`${path.basename(template)}: 1006 reconnects`, async () => {
                const result = await runClientPage(browser, template, 1006);
                assert.ok(result.count > result.initial, '1006 must reconnect');
                assert.strictEqual(result.message, null);
            });
        }
        await check('chatbase.html: opening the room before the panel loads throws nothing and marks it read', async () => {
            const result = await openRoomPage(browser, false);
            assert.strictEqual(result.error, null);
            assert.deepStrictEqual(result.marked, [1]);
        });
        await check('chatbase.html: once the panel exists, opening a room tells it the room', async () => {
            const result = await openRoomPage(browser, true);
            assert.strictEqual(result.error, null);
            assert.deepStrictEqual(result.panelRooms, [1]);
            assert.deepStrictEqual(result.marked, [1]);
        });
    } finally {
        await browser.close();
    }

    const base = { pages: { chat: { 390: { smallTapTargets: 5, overflowRight: 0 } } } };

    await check('compare flags a rise and nothing else', () => {
        const cur = { chat: { 390: { smallTapTargets: 6, overflowRight: 0 } } };
        const diff = compareToBaseline(base, cur);
        assert.deepStrictEqual(diff.rises, [{ page: 'chat', viewport: '390', metric: 'smallTapTargets', baseline: 5, current: 6 }]);
        assert.deepStrictEqual([diff.missing, diff.added, diff.lowered], [[], [], []]);
    });
    await check('compare reports a page the baseline has but the run lacks as missing', () => {
        const diff = compareToBaseline(base, {});
        assert.deepStrictEqual(diff.missing, [{ page: 'chat', viewport: '390' }]);
    });
    await check('compare reports a lowered count so it can be locked in', () => {
        const diff = compareToBaseline(base, { chat: { 390: { smallTapTargets: 3, overflowRight: 0 } } });
        assert.deepStrictEqual(diff.lowered, [{ page: 'chat', viewport: '390', metric: 'smallTapTargets', baseline: 5, current: 3 }]);
        assert.deepStrictEqual(diff.rises, []);
    });
    await check('update lowers a count', () => {
        const next = updatedBaseline(base, { chat: { 390: { smallTapTargets: 3, overflowRight: 0 } } });
        assert.strictEqual(next.pages.chat['390'].smallTapTargets, 3);
    });
    await check('update refuses to raise a count', () => {
        assert.throws(
            () => updatedBaseline(base, { chat: { 390: { smallTapTargets: 6, overflowRight: 0 } } }),
            /refusing to raise chat@390 smallTapTargets 5 -> 6/,
        );
    });
    await check('update refuses to drop a measured page', () => {
        assert.throws(() => updatedBaseline(base, {}), /refusing to drop chat@390/);
    });
    await check('compare rejects a count that is not a nonnegative integer, on either side', () => {
        for (const bad of ['6', null, -1, 1.5, NaN]) {
            const cur = { chat: { 390: { smallTapTargets: bad, overflowRight: 0 } } };
            assert.throws(() => compareToBaseline(base, cur), /invalid count chat@390 smallTapTargets/, String(bad));
            const odd = { pages: { chat: { 390: { smallTapTargets: bad, overflowRight: 0 } } } };
            assert.throws(() => compareToBaseline(odd, { chat: { 390: { smallTapTargets: 1, overflowRight: 0 } } }),
                /invalid count chat@390 smallTapTargets/, String(bad));
        }
    });
    await check('compare rejects an invalid count in an added page or metric too', () => {
        const addedPage = { chat: { 390: { smallTapTargets: 5, overflowRight: 0 } }, login: { 390: { smallText: 'disabled' } } };
        assert.throws(() => compareToBaseline(base, addedPage), /invalid count login@390 smallText/);
        const addedMetric = { chat: { 390: { smallTapTargets: 5, overflowRight: 0, smallText: -2 } } };
        assert.throws(() => compareToBaseline(base, addedMetric), /invalid count chat@390 smallText/);
        const addedInBase = { pages: { chat: { 390: { smallTapTargets: 5, overflowRight: 0 } }, login: { 390: { smallText: null } } } };
        assert.throws(() => compareToBaseline(addedInBase, { chat: { 390: { smallTapTargets: 5, overflowRight: 0 } } }),
            /invalid count login@390 smallText/);
    });
    await check('a flag missing its value is an error, not a swallowed flag or a skipped check', () => {
        assert.throws(() => parseArgs(['--baseline', '--check']), /--baseline needs a value/);
        assert.throws(() => parseArgs(['--check', '--base-ref']), /--base-ref needs a value/);
        assert.throws(() => parseArgs(['--only', '']), /--only needs a value/);
        assert.strictEqual(parseArgs(['--check', '--base-ref', 'origin/main']).baseRef, 'origin/main');
    });

    function fakeCloseDom() {
        const children = [];
        let nextId = 1;
        return {
            document: {
                createElement: () => {
                    const el = {
                        id: nextId++,
                        textContent: '',
                        attributes: {},
                        setAttribute(name, value) { this.attributes[name] = value; },
                    };
                    return el;
                },
            },
            container: {
                children,
                appendChild(el) { children.push(el); },
                querySelector(selector) {
                    return children.find((el) => el.attributes['data-access-lost'] === '1') || null;
                },
            },
        };
    }

    await check('4003 stops the socket and shows exactly one plain access line', () => {
        if (!accessClose) throw new Error('access-close.js is missing');
        const dom = fakeCloseDom();
        const closed = [];
        const socket = { close() { closed.push(1); } };
        assert.strictEqual(accessClose.handleClose(4003, {
            socket, container: dom.container, document: dom.document,
        }), true);
        assert.strictEqual(accessClose.handleClose(4003, {
            socket, container: dom.container, document: dom.document,
        }), true);
        assert.deepStrictEqual(closed, [1, 1]);
        assert.strictEqual(dom.container.children.length, 1);
        assert.strictEqual(dom.container.children[0].textContent, 'You no longer have access to this room.');
    });

    await check('a 1006 close still reconnects: no close call, no access line', () => {
        if (!accessClose) throw new Error('access-close.js is missing');
        const dom = fakeCloseDom();
        const closed = [];
        const socket = { close() { closed.push(1); } };
        assert.strictEqual(accessClose.handleClose(1006, {
            socket, container: dom.container, document: dom.document,
        }), false);
        assert.deepStrictEqual(closed, []);
        assert.strictEqual(dom.container.children.length, 0);
    });

    await check('the live client routes its close through the shared handler', () => {
        const root = path.resolve(__dirname, '..', '..');
        const chatbase = fs.readFileSync(path.join(root, 'Backend/chatbot/templates/chatbot/chatbase.html'), 'utf8');
        const main = fs.readFileSync(path.join(root, 'Backend/chatbot/static/js/main.js'), 'utf8');
        assert.match(main, /window\.KaziAccessClose\.handleClose\(e\.code/);
        assert.match(main, /if \(window\.KaziAccessClose && window\.KaziAccessClose\.handleClose/);
        assert.match(chatbase, /js\/access-close\.js/);
        assert.match(chatbase, /js\/reconnecting-websocket\.js/);
        assert.doesNotMatch(chatbase, /reconnecting-websocket\.min\.js/);
    });

    await check('the reconnecting wrapper passes the code and refuses a forced reconnect', () => {
        const root = path.resolve(__dirname, '..', '..');
        const source = fs.readFileSync(path.join(root, 'Backend/chatbot/static/js/reconnecting-websocket.js'), 'utf8');
        assert.match(source, /closed\.code = event\.code;/);
        assert.match(source, /closeEvent\.code = event\.code;/);
        assert.match(source, /if \(forcedClose\) return;/);

        const sockets = [];
        function FakeWebSocket(url) {
            this.url = url;
            this.close = () => {};
            sockets.push(this);
        }
        FakeWebSocket.CONNECTING = 0;
        FakeWebSocket.OPEN = 1;
        FakeWebSocket.CLOSING = 2;
        FakeWebSocket.CLOSED = 3;
        const listeners = {};
        const target = {
            addEventListener(name, fn) { listeners[name] = fn; },
            removeEventListener(name) { delete listeners[name]; },
            dispatchEvent(event) { if (listeners[event.type]) listeners[event.type](event); },
        };
        const documentStub = {
            createElement: () => target,
            createEvent: () => ({
                initCustomEvent(type, bubbles, cancelable, detail) {
                    this.type = type;
                    this.detail = detail;
                },
            }),
        };
        const windowStub = { WebSocket: FakeWebSocket };
        const sandbox = {
            window: windowStub, document: documentStub, WebSocket: FakeWebSocket,
            setTimeout, clearTimeout, console,
        };
        windowStub.document = documentStub;
        vm.createContext(sandbox);
        vm.runInContext(source, sandbox);
        const Wrapper = sandbox.ReconnectingWebSocket;
        assert.ok(Wrapper);

        const stopped = new Wrapper('ws://stopped', null, { automaticOpen: false });
        stopped.open(false);
        let code = null;
        stopped.onclose = (event) => { code = event.code; stopped.close(); };
        sockets[0].onclose({ code: 4003, reason: 'gone', wasClean: false });
        assert.strictEqual(code, 4003);
        const afterStop = sockets.length;
        stopped.open(true);
        assert.strictEqual(sockets.length, afterStop, 'a forced close must not reopen');

        const retried = new Wrapper('ws://retried', null, { automaticOpen: false });
        retried.open(false);
        sockets[sockets.length - 1].onclose({ code: 1006, reason: '', wasClean: false });
        const afterDrop = sockets.length;
        retried.open(true);
        assert.strictEqual(sockets.length, afterDrop + 1, 'a 1006 close must reopen');
    });

    let failed = 0;
    for (const [name, err] of results) {
        if (err) {
            failed += 1;
            console.log(`FAIL ${name}\n  ${String(err.message).split('\n').join('\n  ')}`);
        } else {
            console.log(`ok   ${name}`);
        }
    }
    console.log(`${results.length - failed} passed, ${failed} failed`);
    process.exit(failed ? 1 : 0);
}

main().catch((err) => {
    console.error(err);
    process.exit(2);
});
