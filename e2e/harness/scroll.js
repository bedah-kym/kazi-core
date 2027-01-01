'use strict';
// #459 real-browser checks: the chat history scrolls on #chat-rooms-container.
// Run through run.sh after the seed writes seed.json.
const assert = require('assert');
const fs = require('fs');

const { launchBrowser } = require('./browser');

const STILL_CSS = '*, *::before, *::after { animation: none !important; transition: none !important; '
    + 'scroll-behavior: auto !important; }';
const STAY_SCROLL_TOP = 200;

function parseArgs(argv) {
    const args = { baseUrl: 'http://127.0.0.1:8765', seed: null };
    for (let i = 0; i < argv.length; i += 1) {
        const a = argv[i];
        const next = () => {
            const v = argv[++i];
            if (v === undefined || v === '' || v.startsWith('--')) throw new Error(`${a} needs a value`);
            return v;
        };
        if (a === '--base-url') args.baseUrl = next().replace(/\/$/, '');
        else if (a === '--seed') args.seed = next();
        else throw new Error(`unknown argument: ${a}`);
    }
    if (!args.seed) throw new Error('--seed is required');
    return args;
}

async function openRoom(browser, args, seed) {
    const base = new URL(args.baseUrl);
    const context = await browser.newContext({
        viewport: { width: 1100, height: 820 },
        reducedMotion: 'reduce',
        locale: 'en-US',
        timezoneId: 'Africa/Nairobi',
    });
    await context.addCookies([{
        name: seed.session_cookie, value: seed.session_key, url: args.baseUrl,
    }]);
    await context.route('**/*', (route) => {
        const url = new URL(route.request().url());
        if (url.host === base.host || url.protocol === 'data:' || url.protocol === 'blob:') {
            return route.continue();
        }
        return route.abort('blockedbyclient');
    });
    if (typeof context.routeWebSocket === 'function') {
        await context.routeWebSocket((url) => new URL(url).host !== base.host, (ws) => ws.close());
    }
    await context.addInitScript(() => localStorage.setItem('kazi_tour_seen', 'true'));
    const page = await context.newPage();
    const errors = [];
    page.on('pageerror', (err) => errors.push(String(err.message).split('\n')[0]));
    await page.goto(`${args.baseUrl}/chatbot/home/${seed.scroll_room}/`, { waitUntil: 'load' });
    await page.addStyleTag({ content: STILL_CSS });
    await page.waitForFunction(() => document.querySelectorAll('.message').length >= 20,
        null, { timeout: 15000 });
    return { context, page, errors };
}

async function openLiveRoom(browser, args, seed, options = {}) {
    const roomId = options.roomId || seed.scroll_room;
    const minMessages = options.minMessages || 20;
    const base = new URL(args.baseUrl);
    const context = await browser.newContext({
        viewport: options.viewport || { width: 1100, height: 820 },
        locale: 'en-US',
        timezoneId: 'Africa/Nairobi',
    });
    await context.addCookies([{
        name: seed.session_cookie, value: seed.session_key, url: args.baseUrl,
    }]);
    await context.route('**/*', (route) => {
        const url = new URL(route.request().url());
        if (url.host === base.host || url.protocol === 'data:' || url.protocol === 'blob:') {
            return route.continue();
        }
        return route.abort('blockedbyclient');
    });
    if (typeof context.routeWebSocket === 'function') {
        await context.routeWebSocket((url) => new URL(url).host !== base.host, (ws) => ws.close());
    }
    const page = await context.newPage();
    const errors = [];
    page.on('pageerror', (err) => errors.push(String(err.message).split('\n')[0]));
    await page.addInitScript(() => {
        try {
            localStorage.setItem('kazi_tour_seen', 'true');
        } catch (err) {
            // storage is unavailable on about:blank; the page origin sets it
        }
        document.addEventListener('DOMContentLoaded', () => {
            const style = document.createElement('style');
            // Bootstrap is blocked, so the chat box collapses to 48 px below the fold;
            // pin it over the viewport (with Bootstrap's border-box sizing) without
            // touching the page's scroll-behavior.
            style.textContent = '#chat-rooms-container { position: fixed !important; '
                + 'inset: 0 !important; height: auto !important; '
                + 'box-sizing: border-box !important; z-index: 2147483000 !important; }';
            document.head.appendChild(style);
        });
        window.__scrollProbe = {
            wheelEvents: 0,
            frames: 0,
            sent: [],
            ioCallbacks: 0,
            ioIntersecting: 0,
            openFrames: [],
        };
        const originalSend = WebSocket.prototype.send;
        WebSocket.prototype.send = function (data) {
            try {
                const message = JSON.parse(data);
                if (message && message.command === 'fetch_messages') {
                    window.__scrollProbe.sent.push({
                        hasBefore: Object.prototype.hasOwnProperty.call(message, 'before_id'),
                    });
                }
            } catch (err) {
                // non-JSON socket payloads are not fetch requests
            }
            return originalSend.apply(this, arguments);
        };
        const OriginalObserver = window.IntersectionObserver;
        window.IntersectionObserver = class extends OriginalObserver {
            constructor(callback, options) {
                super((entries, observer) => {
                    window.__scrollProbe.ioCallbacks += 1;
                    if (entries.some((entry) => entry.isIntersecting)) {
                        window.__scrollProbe.ioIntersecting += 1;
                    }
                    callback(entries, observer);
                }, options);
            }
        };
        const record = () => {
            const el = document.getElementById('chat-rooms-container');
            if (el) {
                const messages = document.querySelectorAll('.message').length;
                if (messages > 0) {
                    window.__scrollProbe.openFrames.push([
                        messages,
                        Math.round(el.scrollHeight - el.scrollTop - el.clientHeight),
                        Math.round(el.scrollTop),
                    ]);
                }
            }
            requestAnimationFrame(record);
        };
        requestAnimationFrame(record);
    });
    await page.goto(`${args.baseUrl}/chatbot/home/${roomId}/`, { waitUntil: 'load' });
    await page.waitForFunction((count) => document.querySelectorAll('.message').length >= count,
        minMessages, { timeout: 15000 });
    return { context, page, errors };
}

async function scrollState(page) {
    return page.evaluate(() => {
        const el = document.getElementById('chat-rooms-container');
        return {
            scrollTop: el.scrollTop,
            scrollHeight: el.scrollHeight,
            clientHeight: el.clientHeight,
            distance: el.scrollHeight - el.scrollTop - el.clientHeight,
            messages: document.querySelectorAll('.message').length,
        };
    });
}

async function caseOpensAtNewest(browser, args, seed, check) {
    const { context, page, errors } = await openRoom(browser, args, seed);
    try {
        await page.evaluate(() => new Promise((r) => requestAnimationFrame(() => requestAnimationFrame(r))));
        const state = await scrollState(page);
        await check('scroll: a room opens at its newest message', () => {
            assert.ok(state.scrollHeight > state.clientHeight, 'the seeded room must have more than one screen of history');
            assert.ok(state.scrollTop > 0, `outer #chat-rooms-container stayed at scrollTop 0 (scrollHeight ${state.scrollHeight})`);
            assert.ok(state.distance <= 2, `outer distance from bottom was ${state.distance}px`);
        });
        await check('scroll: opening the long room throws no page error', () => {
            assert.deepStrictEqual(errors.filter((e) => !/bootstrap is not defined/.test(e)), []);
        });
    } finally {
        await context.close();
    }
}

async function caseOlderKeepsPlace(browser, args, seed, check) {
    const { context, page, errors } = await openRoom(browser, args, seed);
    try {
        const before = await page.evaluate(() => {
            const el = document.getElementById('chat-rooms-container');
            el.scrollTop = 0;
            el.dispatchEvent(new Event('scroll'));
            const anchor = document.querySelector('#chat-rooms-container .message');
            const row = anchor.closest('li');
            return {
                anchorId: row ? row.id : '',
                anchorTop: anchor.getBoundingClientRect().top - el.getBoundingClientRect().top,
                count: document.querySelectorAll('.message').length,
                roomId: (window.roomName || window.currentRoomId || '').toString(),
            };
        });
        await page.evaluate((roomId) => {
            loadOlderMessages(roomId);
        }, before.roomId);
        await page.waitForFunction((count) => document.querySelectorAll('.message').length > count,
            before.count, { timeout: 15000 });
        await page.evaluate(() => new Promise((r) => requestAnimationFrame(() => requestAnimationFrame(r))));
        const after = await scrollState(page);
        const anchorTop = await page.evaluate((anchorId) => {
            const el = document.getElementById('chat-rooms-container');
            const row = document.getElementById(anchorId);
            const anchor = row ? row.querySelector('.message') : null;
            return anchor ? anchor.getBoundingClientRect().top - el.getBoundingClientRect().top : null;
        }, before.anchorId);
        await check('scroll: loading older messages keeps the reader place', () => {
            assert.ok(after.scrollTop > 40,
                `outer #chat-rooms-container stayed at scrollTop ${after.scrollTop} after prepending older messages`);
            assert.ok(anchorTop !== null, 'the reader anchor message is gone');
            assert.ok(Math.abs(anchorTop - before.anchorTop) <= 3,
                `the reader's message moved from ${before.anchorTop}px to ${anchorTop}px`);
        });
        await check('scroll: loading older messages throws no page error', () => {
            assert.deepStrictEqual(errors.filter((e) => !/bootstrap is not defined/.test(e)), []);
        });
    } finally {
        await context.close();
    }
}

async function caseFollowAndStay(browser, args, seed, check) {
    const { context, page, errors } = await openRoom(browser, args, seed);
    try {
        const tall = 'A long live line.\n\n'.repeat(60);
        const near = await page.evaluate(async (content) => {
            const el = document.getElementById('chat-rooms-container');
            el.scrollTop = el.scrollHeight;
            el.dispatchEvent(new Event('scroll'));
            await new Promise((r) => requestAnimationFrame(() => requestAnimationFrame(r)));
            const before = el.scrollHeight;
            createMessage({
                id: 90001, member: 'demo-amina', content,
                timestamp: '2026-12-21T10:00:00Z',
            }, (window.roomName || window.currentRoomId || '').toString());
            await new Promise((r) => requestAnimationFrame(() => requestAnimationFrame(r)));
            return {
                before,
                scrollTop: el.scrollTop,
                scrollHeight: el.scrollHeight,
                distance: el.scrollHeight - el.scrollTop - el.clientHeight,
            };
        }, tall);
        await check('scroll: the view follows a live reply while near the bottom', () => {
            assert.ok(near.scrollHeight > near.before + 100, 'the tall reply did not grow the history');
            assert.ok(near.distance <= 2,
                `outer distance from bottom was ${near.distance}px after a live reply`);
        });

        const up = await page.evaluate(async ({ content, stayTop }) => {
            const el = document.getElementById('chat-rooms-container');
            el.scrollTop = stayTop;
            el.dispatchEvent(new Event('scroll'));
            await new Promise((r) => requestAnimationFrame(() => requestAnimationFrame(r)));
            const before = el.scrollTop;
            createMessage({
                id: 90002, member: 'demo-amina', content,
                timestamp: '2026-12-21T10:01:00Z',
            }, (window.roomName || window.currentRoomId || '').toString());
            await new Promise((r) => requestAnimationFrame(() => requestAnimationFrame(r)));
            return { before, scrollTop: el.scrollTop };
        }, { content: tall, stayTop: STAY_SCROLL_TOP });
        await check('scroll: the view stays put when the reader scrolled up', () => {
            assert.strictEqual(up.before, STAY_SCROLL_TOP);
            assert.strictEqual(up.scrollTop, STAY_SCROLL_TOP,
                `outer scrollTop moved to ${up.scrollTop} while the reader was scrolled up`);
        });
        await check('scroll: live replies throw no page error', () => {
            assert.deepStrictEqual(errors.filter((e) => !/bootstrap is not defined/.test(e)), []);
        });
    } finally {
        await context.close();
    }
}

async function caseObserverFollows(browser, args, seed, check) {
    const { context, page } = await openRoom(browser, args, seed);
    try {
        const near = await page.evaluate(async () => {
            const el = document.getElementById('chat-rooms-container');
            const list = document.querySelector('#chat-rooms-container .room-view > ul');
            el.scrollTop = el.scrollHeight;
            el.dispatchEvent(new Event('scroll'));
            await new Promise((r) => requestAnimationFrame(() => requestAnimationFrame(r)));
            const before = el.scrollHeight;
            const block = document.createElement('div');
            block.className = 'message other-message';
            for (let i = 0; i < 80; i += 1) {
                const p = document.createElement('p');
                p.textContent = 'A streamed turn paragraph that grows the history.';
                block.appendChild(p);
            }
            list.appendChild(block);
            await new Promise((r) => requestAnimationFrame(() => requestAnimationFrame(r)));
            return {
                before,
                scrollTop: el.scrollTop,
                scrollHeight: el.scrollHeight,
                distance: el.scrollHeight - el.scrollTop - el.clientHeight,
            };
        });
        await check('scroll: the observer follows an appended live reply near the bottom', () => {
            assert.ok(near.scrollHeight > near.before + 100, 'the appended reply did not grow the history');
            assert.ok(near.distance <= 2,
                `outer distance from bottom was ${near.distance}px after an appended live reply`);
        });
        const up = await page.evaluate(async (stayTop) => {
            const el = document.getElementById('chat-rooms-container');
            const list = document.querySelector('#chat-rooms-container .room-view > ul');
            el.scrollTop = stayTop;
            el.dispatchEvent(new Event('scroll'));
            await new Promise((r) => requestAnimationFrame(() => requestAnimationFrame(r)));
            const block = document.createElement('div');
            block.className = 'message other-message';
            for (let i = 0; i < 80; i += 1) {
                const p = document.createElement('p');
                p.textContent = 'Another streamed paragraph while scrolled up.';
                block.appendChild(p);
            }
            list.appendChild(block);
            await new Promise((r) => requestAnimationFrame(() => requestAnimationFrame(r)));
            return el.scrollTop;
        }, STAY_SCROLL_TOP);
        await check('scroll: the observer stays put when the reader scrolled up', () => {
            assert.strictEqual(up, STAY_SCROLL_TOP,
                `outer scrollTop moved to ${up} while the reader was scrolled up`);
        });
    } finally {
        await context.close();
    }
}

async function caseOpensAtNewestWithoutSweep(browser, args, seed, check) {
    const { context, page, errors } = await openLiveRoom(browser, args, seed);
    try {
        await page.waitForFunction(() => {
            const el = document.getElementById('chat-rooms-container');
            if (!el) return false;
            return document.querySelectorAll('.message').length >= 20
                && window.__scrollProbe.ioCallbacks > 0
                && (el.scrollHeight - el.scrollTop - el.clientHeight) <= 2;
        }, null, { timeout: 15000 });
        const state = await page.evaluate(() => {
            const el = document.getElementById('chat-rooms-container');
            return {
                scrollTop: el.scrollTop,
                scrollHeight: el.scrollHeight,
                clientHeight: el.clientHeight,
                distance: el.scrollHeight - el.scrollTop - el.clientHeight,
                messages: document.querySelectorAll('.message').length,
                olderFetches: window.__scrollProbe.sent.filter((m) => m.hasBefore).length,
                frames: window.__scrollProbe.openFrames.slice(),
            };
        });
        await check('scroll: a room opens at its newest message with no sweep', () => {
            assert.ok(state.scrollHeight > state.clientHeight,
                'the seeded room must have more than one screen of history');
            assert.ok(state.distance <= 2,
                `outer distance from bottom was ${state.distance}px after opening`);
            const swept = state.frames.filter((frame) => frame[0] >= 20 && frame[1] > 2);
            assert.strictEqual(swept.length, 0,
                `the view swept across ${swept.length} frame(s), first ${JSON.stringify(swept[0])}`);
        });
        await check('scroll: opening a room loads no older page before the reader scrolls up', () => {
            assert.strictEqual(state.messages, 20,
                `opening showed ${state.messages} messages instead of the newest page of 20`);
            assert.strictEqual(state.olderFetches, 0,
                `opening asked for ${state.olderFetches} older page(s) before any upward scroll`);
        });
        await check('scroll: opening the long room without frozen CSS throws no page error', () => {
            assert.deepStrictEqual(errors.filter((e) => !/bootstrap is not defined/.test(e)), []);
        });
    } finally {
        await context.close();
    }
}

async function caseShortRoomWheelKeepsFollowing(browser, args, seed, check) {
    const { context, page, errors } = await openLiveRoom(browser, args, seed, {
        roomId: seed.team_room,
        minMessages: 3,
    });
    try {
        // Without Bootstrap the room wrapper keeps height: 100% and overflows the
        // padded pinned box by 48 px; let a short room actually fit its box.
        await page.evaluate(() => {
            document.querySelectorAll('#chat-rooms-container .room-view').forEach((el) => {
                el.style.setProperty('height', 'auto', 'important');
                el.style.setProperty('min-height', '0', 'important');
            });
        });
        await page.waitForFunction(() => {
            const el = document.getElementById('chat-rooms-container');
            return el && el.scrollHeight <= el.clientHeight + 1;
        }, null, { timeout: 15000 });
        const point = await page.evaluate(() => {
            const el = document.getElementById('chat-rooms-container');
            const rect = el.getBoundingClientRect();
            const left = Math.max(rect.left, 0);
            const right = Math.min(rect.right, window.innerWidth);
            const top = Math.max(rect.top, 0);
            const bottom = Math.min(rect.bottom, window.innerHeight);
            const spots = [[0.5, 0.5], [0.5, 0.3], [0.5, 0.7], [0.25, 0.5], [0.75, 0.5]];
            for (const [fx, fy] of spots) {
                const x = Math.round(left + (right - left) * fx);
                const y = Math.round(top + (bottom - top) * fy);
                const hit = document.elementFromPoint(x, y);
                if (hit && el.contains(hit)) {
                    return { x, y, inside: true };
                }
            }
            return {
                x: Math.round(left + (right - left) * 0.5),
                y: Math.round(top + (bottom - top) * 0.5),
                inside: false,
            };
        });
        await page.mouse.move(point.x, point.y);
        const before = await page.evaluate(() => {
            const el = document.getElementById('chat-rooms-container');
            const probe = window.__scrollProbe;
            probe.wheelEvents = 0;
            el.addEventListener('wheel', () => {
                probe.wheelEvents += 1;
            }, { passive: true });
            return {
                scrollHeight: el.scrollHeight,
                clientHeight: el.clientHeight,
                scrollTop: el.scrollTop,
            };
        });
        await page.mouse.wheel(0, -120);
        const wheelArrived = await page.waitForFunction(() => window.__scrollProbe.wheelEvents > 0,
            null, { timeout: 5000 }).then(() => true, () => false);
        const after = await page.evaluate(() => {
            const el = document.getElementById('chat-rooms-container');
            const probe = window.__scrollProbe;
            const roomId = String(window.currentRoomId || window.roomName || '');
            const turn = 'scroll-short-room';
            let seq = 0;
            const send = (type, extra) => {
                const frame = Object.assign({
                    v: 2, type, turn_id: turn, seq: seq++,
                }, extra || {});
                window.handleV2Frame(frame, roomId);
                probe.frames += 1;
            };
            send('turn.started', {
                request_message_id: 1, model: 'm',
                user: window.usernameGlobal || 'demo', persona: null,
            });
            send('part.started', { part_id: 'p1', channel: 'answer' });
            send('text.delta', {
                part_id: 'p1',
                text: 'A long live reply line that pushes the chat far past the box.\n\n'.repeat(60),
            });
            return {
                wheelEvents: probe.wheelEvents,
                frames: probe.frames,
                scrollTop: el.scrollTop,
                scrollHeight: el.scrollHeight,
                clientHeight: el.clientHeight,
                distance: el.scrollHeight - el.scrollTop - el.clientHeight,
            };
        });
        await check('scroll: wheel in a short room keeps following a long reply', () => {
            assert.ok(point.inside, 'no point inside the chat history was under the mouse target');
            assert.ok(before.scrollHeight <= before.clientHeight + 1,
                `the short room did not fit its box (${before.scrollHeight} of ${before.clientHeight}px)`);
            assert.strictEqual(before.scrollTop, 0,
                `the short room was not at the top (scrollTop ${before.scrollTop})`);
            assert.ok(after.wheelEvents > 0 && wheelArrived, 'the wheel event never arrived');
            assert.ok(after.scrollHeight > before.clientHeight + 200,
                'the long reply did not grow the short room');
            assert.ok(after.scrollTop > 0, `outer scrollTop stayed at ${after.scrollTop} after a long reply`);
            assert.ok(after.distance <= 2,
                `outer distance from bottom was ${after.distance}px after a long reply in a short room`);
        });
        await check('scroll: short room live reply throws no page error', () => {
            assert.deepStrictEqual(errors.filter((e) => !/bootstrap is not defined/.test(e)), []);
        });
    } finally {
        await context.close();
    }
}

async function caseFittingPageLoadsOlderOnWheel(browser, args, seed, check) {
    const { context, page, errors } = await openLiveRoom(browser, args, seed);
    try {
        await page.evaluate(() => {
            document.querySelectorAll('#chat-rooms-container .room-view').forEach((el) => {
                el.style.setProperty('height', 'auto', 'important');
                el.style.setProperty('min-height', '0', 'important');
            });
            const style = document.createElement('style');
            // Freeze only the decorative background transform so it cannot add
            // scroll overflow to a page that otherwise fits its box.
            style.textContent = '#chat-rooms-container::before { animation: none !important; '
                + 'transform: none !important; }';
            document.head.appendChild(style);
        });
        const contentHeight = await page.evaluate(() => {
            const el = document.getElementById('chat-rooms-container');
            return el ? Math.ceil(el.scrollHeight) : 0;
        });
        await page.setViewportSize({
            width: 1100,
            height: Math.max(820, contentHeight),
        });
        await page.waitForFunction(() => {
            const el = document.getElementById('chat-rooms-container');
            return el && document.querySelectorAll('.message').length >= 20
                && el.scrollHeight <= el.clientHeight + 1;
        }, null, { timeout: 15000 });
        await page.evaluate(() => {
            const el = document.getElementById('chat-rooms-container');
            el.scrollTop = 0;
            el.dispatchEvent(new Event('scroll'));
        });
        const point = await page.evaluate(() => {
            const el = document.getElementById('chat-rooms-container');
            const rect = el.getBoundingClientRect();
            const left = Math.max(rect.left, 0);
            const right = Math.min(rect.right, window.innerWidth);
            const top = Math.max(rect.top, 0);
            const bottom = Math.min(rect.bottom, window.innerHeight);
            const spots = [[0.5, 0.5], [0.5, 0.3], [0.5, 0.7], [0.25, 0.5], [0.75, 0.5]];
            for (const [fx, fy] of spots) {
                const x = Math.round(left + (right - left) * fx);
                const y = Math.round(top + (bottom - top) * fy);
                const hit = document.elementFromPoint(x, y);
                if (hit && el.contains(hit)) {
                    return { x, y, inside: true };
                }
            }
            return {
                x: Math.round(left + (right - left) * 0.5),
                y: Math.round(top + (bottom - top) * 0.5),
                inside: false,
            };
        });
        const state = (anchorId) => page.evaluate((wantedId) => {
            const el = document.getElementById('chat-rooms-container');
            const probe = window.__scrollProbe;
            const messages = document.querySelectorAll('#chat-rooms-container .message');
            const first = messages[0] || null;
            const anchorRow = wantedId ? document.getElementById(wantedId) : (first ? first.closest('li') : null);
            const anchor = anchorRow
                ? (anchorRow.classList.contains('message') ? anchorRow : anchorRow.querySelector('.message'))
                : null;
            return {
                count: messages.length,
                firstText: first ? first.textContent.trim() : '',
                anchorId: anchorRow ? anchorRow.id : '',
                anchorTop: anchor ? anchor.getBoundingClientRect().top - el.getBoundingClientRect().top : null,
                scrollTop: el.scrollTop,
                scrollHeight: el.scrollHeight,
                clientHeight: el.clientHeight,
                distance: el.scrollHeight - el.scrollTop - el.clientHeight,
                wheelEvents: probe.wheelEvents,
                olderFetches: probe.sent.filter((m) => m.hasBefore).length,
            };
        }, anchorId || null);
        await page.mouse.move(point.x, point.y);
        await page.evaluate(() => {
            const probe = window.__scrollProbe;
            probe.wheelEvents = 0;
            document.getElementById('chat-rooms-container').addEventListener('wheel', () => {
                probe.wheelEvents += 1;
            }, { passive: true });
        });
        const beforeState = await state();
        await page.mouse.wheel(0, -120);
        const wheelArrived = await page.waitForFunction(() => window.__scrollProbe.wheelEvents > 0,
            null, { timeout: 5000 }).then(() => true, () => false);
        const olderArrived = await page.waitForFunction(
            (count) => document.querySelectorAll('#chat-rooms-container .message').length > count,
            beforeState.count, { timeout: 15000 },
        ).then(() => true, () => false);
        await page.evaluate(() => new Promise((r) => requestAnimationFrame(() => requestAnimationFrame(r))));
        const after = await state(beforeState.anchorId);
        await check('scroll: wheel on a fitting page loads older history above and holds place', () => {
            assert.ok(point.inside, 'no point inside the chat history was under the mouse target');
            assert.ok(beforeState.scrollHeight <= beforeState.clientHeight + 1);
            assert.strictEqual(beforeState.scrollTop, 0, `the fitting page started at scrollTop ${beforeState.scrollTop}`);
            assert.ok(wheelArrived && after.wheelEvents > 0, 'the wheel event never arrived');
            assert.ok(olderArrived, `older messages did not arrive (count stayed ${after.count})`);
            assert.ok(after.count > beforeState.count,
                `message count stayed at ${after.count}`);
            assert.notStrictEqual(after.firstText, beforeState.firstText,
                'no older message appeared above the previous first message');
            assert.strictEqual(after.anchorId, beforeState.anchorId);
            assert.ok(after.anchorTop !== null, 'the reader anchor message is gone');
            assert.ok(Math.abs(after.anchorTop - beforeState.anchorTop) <= 3,
                `the reader's message moved from ${beforeState.anchorTop}px to ${after.anchorTop}px`);
            assert.ok(after.olderFetches > beforeState.olderFetches,
                'no older-history fetch was sent');
        });
        await check('scroll: fitting page older load throws no page error', () => {
            assert.deepStrictEqual(errors.filter((e) => !/bootstrap is not defined/.test(e)), []);
        });
    } finally {
        await context.close();
    }
}

async function caseWheelUpStopsFollowing(browser, args, seed, check, gap) {
    const { context, page, errors } = await openLiveRoom(browser, args, seed);
    try {
        await page.waitForFunction(() => {
            const el = document.getElementById('chat-rooms-container');
            if (!el) return false;
            return (el.scrollHeight - el.scrollTop - el.clientHeight) <= 2;
        }, null, { timeout: 15000 });
        await page.evaluate((frameGap) => {
            const el = document.getElementById('chat-rooms-container');
            const probe = window.__scrollProbe;
            probe.wheelEvents = 0;
            probe.frames = 0;
            probe.seq = 0;
            probe.active = true;
            const roomId = String(window.currentRoomId || window.roomName || '');
            el.addEventListener('wheel', () => {
                probe.wheelEvents += 1;
            }, { passive: true });
            const turn = `scroll-${frameGap}`;
            const send = (type, extra) => {
                const frame = Object.assign({
                    v: 2, type, turn_id: turn, seq: probe.seq++,
                }, extra || {});
                window.handleV2Frame(frame, roomId);
                probe.frames += 1;
            };
            send('turn.started', {
                request_message_id: 1, model: 'm',
                user: window.usernameGlobal || 'demo', persona: null,
            });
            send('part.started', { part_id: 'p1', channel: 'answer' });
            probe.timer = setInterval(() => {
                if (!probe.active) return;
                send('text.delta', {
                    part_id: 'p1',
                    text: 'A line of reply text that is written live here now.\n\n',
                });
            }, frameGap);
        }, gap);
        await page.waitForFunction(() => window.__scrollProbe.frames >= 4,
            null, { timeout: 10000 });
        const point = await page.evaluate(() => {
            const el = document.getElementById('chat-rooms-container');
            const rect = el.getBoundingClientRect();
            const left = Math.max(rect.left, 0);
            const right = Math.min(rect.right, window.innerWidth);
            const top = Math.max(rect.top, 0);
            const bottom = Math.min(rect.bottom, window.innerHeight);
            const spots = [[0.5, 0.5], [0.5, 0.3], [0.5, 0.7], [0.25, 0.5], [0.75, 0.5]];
            for (const [fx, fy] of spots) {
                const x = Math.round(left + (right - left) * fx);
                const y = Math.round(top + (bottom - top) * fy);
                const hit = document.elementFromPoint(x, y);
                if (hit && el.contains(hit)) {
                    return { x, y, inside: true };
                }
            }
            return {
                x: Math.round(left + (right - left) * 0.5),
                y: Math.round(top + (bottom - top) * 0.5),
                inside: false,
            };
        });
        await page.mouse.move(point.x, point.y);
        const before = await page.evaluate(() => {
            const el = document.getElementById('chat-rooms-container');
            return {
                scrollTop: el.scrollTop,
                distance: el.scrollHeight - el.scrollTop - el.clientHeight,
                frames: window.__scrollProbe.frames,
            };
        });
        before.inside = point.inside;
        await page.mouse.wheel(0, -120);
        const wheelArrived = await page.waitForFunction(() => window.__scrollProbe.wheelEvents > 0,
            null, { timeout: 5000 }).then(() => true, () => false);
        await page.waitForFunction((target) => window.__scrollProbe.frames >= target,
            before.frames + 2, { timeout: 10000 });
        const after = await page.evaluate(() => {
            const el = document.getElementById('chat-rooms-container');
            const probe = window.__scrollProbe;
            probe.active = false;
            clearInterval(probe.timer);
            return {
                wheelEvents: probe.wheelEvents,
                scrollTop: el.scrollTop,
                distance: el.scrollHeight - el.scrollTop - el.clientHeight,
                frames: probe.frames,
            };
        });
        after.wheelArrived = wheelArrived;
        await check(`scroll: one wheel notch up stops following at ${gap} ms frames`, () => {
            assert.ok(before.inside, 'no point inside the chat history was under the mouse target');
            assert.ok(before.distance <= 2,
                `the room was not at the bottom before the wheel (distance ${before.distance}px)`);
            assert.ok(after.wheelEvents > 0 && after.wheelArrived, 'the wheel event never arrived');
            assert.ok(after.scrollTop < before.scrollTop - 40,
                `outer scrollTop went from ${before.scrollTop} to ${after.scrollTop} after one upward wheel`);
            assert.ok(after.distance > 40,
                `outer distance from bottom was ${after.distance}px after one upward wheel`);
        });
        await check(`scroll: ${gap} ms live frames throw no page error`, () => {
            assert.deepStrictEqual(errors.filter((e) => !/bootstrap is not defined/.test(e)), []);
        });
    } finally {
        await context.close();
    }
}

// The test browser has no keyboard of its own: the page is told what an iPhone tells it, that less can be seen.
async function caseKeyboardAndGrowingBox(browser, args, seed, check) {
    const { context, page, errors } = await openRoom(browser, args, seed);
    const frames = () => page.evaluate(() => new Promise((r) => requestAnimationFrame(() => requestAnimationFrame(() => requestAnimationFrame(r)))));
    const seen = (height, offset = 0) => page.evaluate(([h, top]) => {
        Object.defineProperty(window.visualViewport, 'height', { configurable: true, value: h });
        Object.defineProperty(window.visualViewport, 'offsetTop', { configurable: true, value: top });
        window.visualViewport.dispatchEvent(new Event('resize'));
    }, [height, offset]).then(frames).then(() => page.evaluate(() => {
        const el = document.getElementById('chat-rooms-container');
        return { top: el.scrollTop, distance: el.scrollHeight - el.scrollTop - el.clientHeight,
            composer: Math.round(document.querySelector('#chatApp .input-group').getBoundingClientRect().bottom), chat: document.getElementById('chatApp').getBoundingClientRect().bottom };
    }));
    try {
        await page.setViewportSize({ width: 390, height: 844 });
        await page.evaluate(() => { window.chatScroll.setFollowing(true); window.chatScroll.scrollToBottom(); });
        await frames();
        const open = await seen(500);
        await check('scroll: with a keyboard open the message box and the newest message are in view', () => {
            assert.strictEqual(open.chat, 500);
            assert.ok(open.composer <= 500 && open.composer > 440, `the message box ends at ${open.composer}`);
            assert.ok(open.distance <= 2, `${open.distance}px from the newest message`);
        });
        const panned = await seen(500, 120);
        await check('scroll: the chat follows a page that the keyboard has moved', () => {
            assert.strictEqual(panned.chat, 620);
        });
        const shut = await seen(844);
        await check('scroll: with the keyboard gone the chat has its full height again', () => {
            assert.strictEqual(shut.chat, 844);
            assert.ok(shut.distance <= 2, `${shut.distance}px from the newest message`);
        });
        await page.focus('#chat-message-input');
        for (const step of ['Line\nLine\nLine\nLine', '!', '!']) await page.keyboard.insertText(step).then(frames);
        const typed = await page.evaluate(() => {
            const el = document.getElementById('chat-rooms-container');
            return { distance: el.scrollHeight - el.scrollTop - el.clientHeight, box: document.getElementById('chat-message-input').offsetHeight };
        });
        await check('scroll: a message box that grows keeps the newest message in view, key after key', () => {
            assert.ok(typed.box > 90, `the message box is ${typed.box}px high`);
            assert.ok(typed.distance <= 2, `${typed.distance}px from the newest message`);
        });
        await page.setViewportSize({ width: 1440, height: 844 });
        for (const turn of ['open', 'shut']) {
            await page.evaluate(() => document.getElementById('contextPanelToggle').click());
            const at = await seen(844);
            await check(`scroll: the newest message stays in view when the details ${turn}`, () => {
                assert.ok(at.distance <= 2, `${at.distance}px from the newest message`);
            });
        }
        await page.mouse.move(700, 400);
        await page.mouse.wheel(0, -900);
        await frames();
        const reader = await seen(844);
        const readerOpen = await seen(500);
        const readerShut = await seen(844);
        await check('scroll: a keyboard does not move someone who reads further up', () => {
            assert.ok(reader.distance > 500, `the reader is only ${reader.distance}px up`);
            assert.deepStrictEqual([readerOpen.top, readerShut.top], [reader.top, reader.top]);
        });
        await check('scroll: a keyboard throws no page error', () => {
            assert.deepStrictEqual(errors.filter((e) => !/bootstrap is not defined/.test(e)), []);
        });
    } finally {
        await context.close();
    }
}

async function main() {
    const args = parseArgs(process.argv.slice(2));
    const seed = JSON.parse(fs.readFileSync(args.seed, 'utf8'));
    const browser = await launchBrowser();
    const results = [];
    async function check(name, fn) {
        try {
            await fn();
            results.push([name, null]);
        } catch (err) {
            results.push([name, err]);
        }
    }
    try {
        await caseOpensAtNewest(browser, args, seed, check);
        await caseOlderKeepsPlace(browser, args, seed, check);
        await caseFollowAndStay(browser, args, seed, check);
        await caseKeyboardAndGrowingBox(browser, args, seed, check);
        await caseObserverFollows(browser, args, seed, check);
        await caseOpensAtNewestWithoutSweep(browser, args, seed, check);
        await caseShortRoomWheelKeepsFollowing(browser, args, seed, check);
        await caseFittingPageLoadsOlderOnWheel(browser, args, seed, check);
        await caseWheelUpStopsFollowing(browser, args, seed, check, 90);
        await caseWheelUpStopsFollowing(browser, args, seed, check, 250);
    } finally {
        await browser.close();
    }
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
