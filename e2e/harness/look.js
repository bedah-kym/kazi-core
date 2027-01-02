// What a person sees on the chat screen: our own font, sizes from the scale,
// nothing cut off, readable code, a room list that opens. Run through run.sh.
// LOOK_ONLY="shared parts" runs the checks whose name holds those words.
const assert = require('assert');
const fs = require('fs');

const { launchBrowser } = require('./browser');

const args = Object.fromEntries([0, 2].map((i) => process.argv.slice(2 + i, 4 + i)));
const base = (args['--base-url'] || 'http://127.0.0.1:8765').replace(/\/$/, '');
const seed = JSON.parse(fs.readFileSync(args['--seed'], 'utf8'));
const AI = `/chatbot/home/${seed.ai_room}/`;
const TEAM = `/chatbot/home/${seed.team_room}/`;

async function open(browser, path, { width = 1280, height = 800, theme = 'light', signedOut = false } = {}) {
    const context = await browser.newContext({ viewport: { width, height }, permissions: ['clipboard-read', 'clipboard-write'] });
    if (!signedOut) await context.addCookies([{ name: seed.session_cookie, value: seed.session_key, url: base }]);
    await context.addInitScript((t) => {
        localStorage.setItem('kazi_tour_seen', 'true');
        localStorage.setItem('kazi-theme', t);
    }, theme);
    // Only this server answers, so a slow or missing outside file cannot change a measure (#594).
    await context.route('**/*', (route) => {
        const url = new URL(route.request().url());
        if (url.host === new URL(base).host || url.protocol === 'data:' || url.protocol === 'blob:') return route.continue();
        return route.abort('blockedbyclient');
    });
    const page = await context.newPage();
    page.asked = [];
    page.on('request', (r) => page.asked.push(r.url()));
    await page.goto(base + path, { waitUntil: 'load' });
    if (path === AI || path === TEAM) {
        await page.waitForFunction(() => document.querySelectorAll('.message').length >= 3
            && !document.querySelector('.room-loader-overlay'), null, { timeout: 15000 });
    }
    return page;
}

const CODE = 'Run this:\n\n```\nkazi export --month 2026-11\nplain words with no language\n```';
const say = (page, member, content) => page.evaluate(([m, c]) => createMessage(
    { id: `look-${Math.random()}`, member: m, content: c, timestamp: new Date().toISOString() }, window.currentRoomId), [member, content]);

// Contrast of every piece of text inside `selector` against the block's own background.
const worstContrast = (selector) => {
    const rgb = (value) => value.match(/[\d.]+/g).slice(0, 3).map(Number);
    const light = (c) => c.map((v) => v / 255).map((v) => (v <= 0.03928 ? v / 12.92 : ((v + 0.055) / 1.055) ** 2.4))
        .reduce((sum, v, i) => sum + v * [0.2126, 0.7152, 0.0722][i], 0);
    const block = document.querySelector(selector);
    const back = light(rgb(getComputedStyle(block).backgroundColor));
    return Math.min(...[block, ...block.querySelectorAll('code, code *')].map((el) => {
        const front = light(rgb(getComputedStyle(el).color));
        return (Math.max(front, back) + 0.05) / (Math.min(front, back) + 0.05);
    }));
};

const CHECKS = [];
const check = (name, fn) => CHECKS.push([name, fn]);
// The clipboard belongs to the machine: two checks that run side by side would read each other's text.
let clipboardTurn = Promise.resolve();
const copied = (page, button) => (clipboardTurn = clipboardTurn.catch(() => {}).then(async () => {
    await page.click(button);
    await page.waitForFunction((at) => /Copied/.test(document.querySelector(at).textContent), button);
    return (await page.evaluate(() => navigator.clipboard.readText())).trim();
}));

for (const [name, path, signedOut] of [['chat', AI], ['dashboard', '/accounts/dashboard/'], ['sign-in', '/accounts/login/', true]]) {
    check(`font, ${name}: Inter comes from our own server`, async (browser) => {
        const page = await open(browser, path, { signedOut });
        await page.evaluate(() => document.fonts.ready);
        const font = await page.evaluate(() => ({
            family: getComputedStyle(document.body).fontFamily.split(',')[0].replace(/"/g, ''),
            loaded: [...document.fonts].some((f) => /Inter/.test(f.family) && f.status === 'loaded'),
        }));
        assert.deepStrictEqual(font, { family: 'Inter', loaded: true });
        assert.deepStrictEqual(page.asked.filter((u) => /fonts\.(googleapis|gstatic)\.com|ui-avatars\.com/.test(u)), []);
    });
}

for (const width of [320, 360, 390, 820, 1280, 1366]) {
    check(`layout, ${width}px: nothing is cut off and every text size is on the scale`, async (browser) => {
        for (const path of [AI, TEAM]) {
            const page = await open(browser, path, { width, height: 700 });
            await say(page, 'kazi', `${CODE}\n\n| Item | KES |\n|---|---|\n| Messages | 1,240 |\n\n${'long'.repeat(60)}`);
            const seen = await page.evaluate(() => {
                const root = getComputedStyle(document.documentElement);
                const px = (value) => (value.endsWith('rem') ? parseFloat(value) * 16 : parseFloat(value));
                const scale = new Set(['eyebrow', 'meta', 'secondary', 'control', 'body', 'title', 'heading']
                    .map((step) => px(root.getPropertyValue(`--text-${step}`).trim())));
                const input = document.getElementById('chat-message-input');
                const name = document.querySelector('.chat-header h6').getBoundingClientRect();
                const shown = [...document.querySelectorAll('#chatApp *')].filter((el) => {
                    const r = el.getBoundingClientRect();
                    return r.width > 1 && r.height > 1 && getComputedStyle(el).visibility !== 'hidden';
                });
                return {
                    looked: shown.length > 40 && scale.size === 7 && !scale.has(NaN),
                    pastEdge: shown.filter((el) => el.getBoundingClientRect().right > innerWidth + 1 && !el.closest('table')).map((el) => el.className),
                    offScale: shown.filter((el) => !el.closest('code, i')
                        && [...el.childNodes].some((n) => n.nodeType === 3 && n.textContent.trim())
                        && !scale.has(parseFloat(getComputedStyle(el).fontSize))).map((el) => `${el.className} ${getComputedStyle(el).fontSize}`),
                    composerCut: input.scrollHeight > input.clientHeight,
                    nameWidth: name.width >= 64,
                    pageScrolls: document.documentElement.scrollHeight > innerHeight || document.body.scrollHeight > innerHeight,
                };
            });
            assert.deepStrictEqual(seen, { looked: true, pastEdge: [], offScale: [], composerCut: false, nameWidth: true, pageScrolls: false }, path);
            await page.context().close();
        }
    });
}

check('composer: a long message still grows the box', async (browser) => {
    const page = await open(browser, AI, { width: 360, height: 700 });
    const height = () => page.evaluate(() => document.getElementById('chat-message-input').offsetHeight);
    assert.strictEqual(await height(), 44);
    await page.fill('#chat-message-input', 'one\ntwo\nthree\nfour');
    assert.ok(await height() > 90, `grew to ${await height()}`);
});

for (const theme of ['light', 'dark']) {
    check(`code with no language is readable, ${theme}`, async (browser) => {
        const page = await open(browser, AI, { theme });
        await say(page, 'kazi', CODE);
        await say(page, 'demo', CODE);
        for (const who of ['.kazi-message', '.my-message']) {
            const ratio = await page.evaluate(worstContrast, `#chatApp ${who} pre`);
            assert.ok(ratio >= 4.5, `${who} ${ratio.toFixed(2)}`);
        }
    });
}

check('copy: the button copies the code and not its own label', async (browser) => {
    const page = await open(browser, AI);
    await say(page, 'kazi', CODE);
    assert.strictEqual(await copied(page, '.kazi-message .copy-btn'),
        'kazi export --month 2026-11\nplain words with no language');
});

check('live reply: dots until the first word, then code with colours and a Copy button', async (browser) => {
    const page = await open(browser, AI);
    const feed = (frames) => page.evaluate((all) => all.forEach((f) => handleV2Frame({ v: 2, turn_id: 'look-live', ...f }, window.currentRoomId)), frames);
    await feed([{ type: 'turn.started', seq: 0, request_message_id: 1, model: 'm', user: 'demo', persona: null }]);
    const dots = await page.evaluate(() => [...document.querySelectorAll('.turn-item .thinking-dots span')].map((el) => el.getBoundingClientRect().width));
    assert.deepStrictEqual(dots, [6, 6, 6]);
    await feed([
        { type: 'part.started', seq: 1, part_id: 'p0', channel: 'answer' },
        { type: 'text.delta', seq: 2, part_id: 'p0', text: 'Here' },
        { type: 'part.ended', seq: 3, part_id: 'p0', channel: 'answer' },
        { type: 'turn.completed', seq: 4, final_message_id: 987654, final_text: '```python\ndef add(a, b):\n    return a + b\n```', end_reason: 'finished' },
    ]);
    assert.strictEqual(await page.locator('.turn-item .thinking-dots').count(), 0);
    assert.ok(await page.locator('.turn-item pre .hljs-keyword').count() >= 2);
    assert.strictEqual(await copied(page, '.turn-item .copy-btn'), 'def add(a, b):\n    return a + b');
});

const LINK = `https://example.com/invoices/${'2026-11-statement-'.repeat(6)}final.pdf`;
const EMAIL = { to: 'accounts.payable.november@a-long-company-name.example.com', subject: 'Invoice for November', text: `Hello,\n\nthe invoice is here: ${LINK}\n\nThank you` };
const COMMAND = { command: `cp /srv/${'quarterly_reports_'.repeat(6)}2026.csv /tmp/`, options: ['--keep', LINK] };
const details = (input) => Object.entries(input).map(([key, value]) => {
    const [kind, raw] = typeof value === 'string' ? ['text', value] : ['JSON', JSON.stringify(value, null, 2)];
    const lines = raw.split('\n').length;
    return `\`${key}\` (${kind}) \u2014 ${raw.length} characters, ${lines} line${lines > 1 ? 's' : ''}:\n\`\`\`text\n${raw}\n\`\`\``;
}).join('\n\n');
// Written like build_confirmation_prompt(_many) in agent_prompts.py does.
const APPROVALS = [
    [`I'd like to \`send email\` with the following details:\n${details(EMAIL)}\n\nShould I go ahead? (yes / no)\n\n(approval id a1b2c3d4)`,
        [['send_email', EMAIL]]],
    [`I'd like to run **2 actions** together, in this order:\n\n### 1. \`send email\`\n\n${details(EMAIL)}\n\n### 2. \`run command\`\n\n${details(COMMAND)}\n\nShould I go ahead with all of them? (yes / no)\n\n(approval id a1b2c3d4)`,
        [['send_email', EMAIL], ['run_command', COMMAND]]],
];
const feedTurn = (page, frames) => page.evaluate((all) => all.forEach((f, seq) => handleV2Frame({ v: 2, turn_id: 'look-turn', seq, ...f }, window.currentRoomId)),
    [{ type: 'turn.started', request_message_id: 1, model: 'm', user: 'demo', persona: null }, ...frames]);
// Lines of text that run out of the box, and what would need sideways scrolling to be read.
const cutOff = (page, selector) => page.evaluate((at) => {
    const card = document.querySelector(at);
    const box = card.getBoundingClientRect();
    const words = document.createTreeWalker(card, NodeFilter.SHOW_TEXT);
    const lines = [];
    while (words.nextNode()) {
        const range = document.createRange();
        range.selectNodeContents(words.currentNode);
        lines.push(...[...range.getClientRects()].filter((r) => r.width > 0));
    }
    return {
        looked: lines.length > 2 && box.width > 200,
        boxOnScreen: box.left >= 0 && box.right <= innerWidth,
        cutLines: lines.filter((r) => r.left < box.left || r.right > box.right).length,
        sideways: [card, ...card.querySelectorAll('*')].filter((el) => el.clientWidth && el.scrollWidth > el.clientWidth + 1).map((el) => el.className || el.tagName),
    };
}, selector);
const WHOLE = { looked: true, boxOnScreen: true, cutLines: 0, sideways: [] };
for (const width of [320, 390, 1280]) {
    check(`approval, ${width}px: all of what you approve is inside the box`, async (browser) => {
        for (const [prompt, calls] of APPROVALS) {
            const page = await open(browser, AI, { width, height: 844 });
            await feedTurn(page, [
                {
                    type: 'approval.requested', approval_id: 'a1b2c3d4', owner: 'demo', prompt_text: prompt, tier: 'bounded', expires_at: null,
                    effects: [`Send an email to ${EMAIL.to}`], calls: calls.map(([name, input], i) => ({ call_id: `c${i}`, name, input, effects: null })),
                },
                { type: 'turn.paused', pause_kind: 'approval', expires_at: null, approval_id: 'a1b2c3d4' },
            ]);
            const drawn = await page.evaluate(() => ['pre', '.turn-approval-call', '.turn-approval-effects > div']
                .map((what) => document.querySelectorAll(`.turn-approval-card ${what}`).length));
            assert.deepStrictEqual(drawn, [calls.reduce((sum, [, input]) => sum + Object.keys(input).length, 0), calls.length, 1]);
            assert.deepStrictEqual(await cutOff(page, '.turn-approval-card'), WHOLE);
        }
    });
}

check('notice, 320px: a long name in it stays inside the notice', async (browser) => {
    const page = await open(browser, AI, { width: 320, height: 700 });
    await feedTurn(page, [{ type: 'notice', text: `Approved \`${'registry'.repeat(6)}.mirror.example.com\` for this room's sandboxed shell.` }]);
    assert.deepStrictEqual(await cutOff(page, '.turn-notices'), WHOLE);
});

for (const theme of ['light', 'dark']) {
    check(`steps, ${theme}, 320px: a failed one is red folded and open, and the counts stay in view`, async (browser) => {
        const page = await open(browser, AI, { width: 320, height: 700, theme });
        const ends = [['run_command', { status: 'error', exit_code: 2 }], ['delegate_task', { status: 'error', stopped_early: true }],
            ['create_a_workflow_with_a_rather_long_name', { status: 'budget_skipped' }], ['create_note', { status: 'ok' }]];
        await feedTurn(page, ends.flatMap(([name, end], n) => [
            { type: 'tool.started', call_id: `c${n}`, name, kind: 'tool', summary: '' },
            { type: 'tool.result', call_id: `c${n}`, duration_ms: 1200, ...end }]));
        const seen = () => page.evaluate(() => {
            const probe = document.body.appendChild(document.createElement('i'));
            probe.style.color = 'var(--danger-text)';
            const danger = getComputedStyle(probe).color;
            probe.remove();
            const red = (el) => el !== null && getComputedStyle(el).color === danger;
            const text = document.querySelector('.kazi-steps-text');
            const said = document.createRange();
            said.setStart(text.firstChild, 0);
            said.setEnd(text.firstChild, '4 steps, 1 failed'.length);
            const room = Math.min(innerWidth, text.getBoundingClientRect().right);
            return { line: text.textContent.split(':')[0], inView: said.getBoundingClientRect().right <= room,
                fits: document.querySelector('.kazi-steps-line').getBoundingClientRect().right <= innerWidth,
                red: red(document.querySelector('.kazi-steps-line .kazi-step-icon')),
                steps: [...document.querySelectorAll('.kazi-step')].map((el) => [red(el.querySelector('.kazi-step-icon')), el.checkVisibility()]) };
        });
        assert.deepStrictEqual(await seen(), { line: '4 steps, 1 failed, 1 stopped, 1 did not run', inView: true, fits: true, red: true,
            steps: [[true, false], [true, false], [false, false], [false, false]] });
        await page.click('.kazi-steps-line');
        assert.deepStrictEqual((await seen()).steps, [[true, true], [true, true], [false, true], [false, true]]);
        assert.deepStrictEqual(await cutOff(page, '.kazi-step:nth-child(3)'), WHOLE);
        const reloaded = await page.evaluate((steps) => {
            createMessage({ id: 990101, member: 'kazi', content: 'All done.', timestamp: new Date().toISOString(), steps }, window.currentRoomId);
            const parts = [...document.querySelectorAll('#message-990101 .message > *')];
            const says = (el) => [...el.querySelectorAll('.kazi-steps-line > *, .kazi-step')].map((part) => part.textContent);
            return { order: parts.slice(0, 2).map((el) => el.className), same: says(parts[1]).join('|') === says(document.querySelector('.kazi-tool-timeline')).join('|') };
        }, ends.map(([name, end], n) => ({ call_id: `c${n}`, name, kind: 'tool', duration_ms: 1200, ...end })));
        assert.deepStrictEqual(reloaded, { order: ['kazi-badge', 'kazi-tool-timeline'], same: true });
    });
}

// #473: the live page and a page loaded afterwards show the same messages in the same order.
check('answered approval: the live order is the order after a reload, and the newest text is last', async (browser) => {
    const at = new Date().toISOString();
    const saved = [['demo', 'Look one: please run it'], ['kazi', 'Look two: shall I?'], ['demo', 'Look three: Autopilot'],
        ['kazi', 'Look four: armed'], ['kazi', 'Look five: all done']]
        .map(([member, content], i) => ({ id: 990001 + i, member, content, timestamp: at, parent_id: null, turn_id: [0, 1, 4].includes(i) ? 'look-turn' : null }));
    const rows = (page) => page.evaluate(() => [...document.querySelectorAll('.message')]
        .map((el) => (el.textContent.match(/Look (one|two|three|four|five)/) || [])[1]).filter(Boolean));
    const live = await open(browser, AI, { width: 390, height: 844 });
    await live.evaluate((all) => {
        let seq = 0;
        const give = (frame) => handleV2Frame({ v: 2, ...frame }, window.currentRoomId);
        const turn = (type, more) => give({ type, turn_id: 'look-turn', seq: seq++, ...more });
        const keep = (message, more) => give({ type: 'ai_message_saved', command: 'ai_message_saved', message: { ...message, ...more } });
        give({ type: 'message.created', message: all[0] });
        turn('turn.started', { request_message_id: all[0].id, model: 'm', user: 'demo', persona: null });
        turn('notice', { kind: 'info', text: all[1].content });
        turn('approval.requested', { approval_id: 'a1b2c3d4', owner: 'demo', prompt_text: all[1].content, calls: [], effects: null, tier: 'bounded', expires_at: null });
        turn('turn.paused', { pause_kind: 'approval', expires_at: null, approval_id: 'a1b2c3d4' });
        keep(all[1]);
        give({ type: 'message.created', message: all[2] });
        keep(all[3], { turn_continues: true });
        turn('approval.resolved', { approval_id: 'a1b2c3d4', decision: 'approved', by: 'demo' });
        turn('turn.resumed', { request_message_id: all[2].id });
        turn('tool.started', { call_id: 'c1', name: 'run_command', kind: 'tool', summary: '' });
    }, saved);
    const line = await live.evaluate(() => {
        const steps = document.querySelector('.kazi-steps-line');
        if (!steps) return null;
        const box = steps.getBoundingClientRect();
        return { tall: box.height >= 36, inside: box.left >= 0 && box.right <= innerWidth, open: document.querySelector('.kazi-tool-timeline').open };
    });
    await live.evaluate((last) => {
        handleV2Frame({ v: 2, type: 'tool.result', turn_id: 'look-turn', seq: 7, call_id: 'c1', status: 'ok', duration_ms: 5 }, window.currentRoomId);
        handleV2Frame({ v: 2, type: 'turn.completed', turn_id: 'look-turn', seq: 8, final_message_id: last.id, final_text: last.content, end_reason: 'finished' }, window.currentRoomId);
    }, saved[4]);
    const reloaded = await open(browser, AI, { width: 390, height: 844 });
    await reloaded.evaluate((all) => all.forEach((message) => createMessage(message, window.currentRoomId)), saved);
    assert.deepStrictEqual(await rows(live), ['one', 'two', 'three', 'four', 'five']);
    assert.deepStrictEqual(await rows(live), await rows(reloaded));
    assert.deepStrictEqual(line, { tall: true, inside: true, open: false });
});

const KINDS = [
    'Text with `code`.\n\n```bash\nkazi export --month 2026-11 --out a-rather-long-file-name-for-a-phone.csv\n```',
    '```output\nwrote 1592 rows\n```\n\n```diff\n- a\n+ b\n```',
    '| Item | KES | Notes about this row |\n|---|---|---|\n| Search | 1,240 | none so far |\n| Voice | 90 | none so far |',
    '> [!WARNING]\n> Replaces the old file.\n>\n> ```python\n> def add(a):  # one\n>     return "x"\n> ```\n>\n> - step\n>   ```\n>   ls x\n>   ```\n\n**Tip:** use `--json`.\n\n- [x] rent\n- [ ] power',
    '[a.pdf](/uploads/documents/a.pdf)\n\n[broken](http://%)\n\n[mybank.com](https://evil.test)',
];
for (const theme of ['light', 'dark']) {
    check(`formatting, ${theme}: every kind of content has its look, for Kazi and for you`, async (browser) => {
        const page = await open(browser, AI, { width: 390, height: 844, theme });
        for (const who of ['kazi', 'demo']) for (const text of KINDS) await say(page, who, text);
        const seen = await page.evaluate(() => ['.kazi-message', '.my-message'].map((who) => {
            const look = (sel) => [...document.querySelectorAll(`#chatApp ${who} ${sel}`)].map((el) => getComputedStyle(el));
            const bubbles = [...document.querySelectorAll(`#chatApp ${who}`)];
            return {
                kinds: [...document.querySelectorAll(`#chatApp ${who} pre[data-kind]`)].map((el) => el.dataset.kind),
                codeAndOutputDiffer: look('pre[data-kind="shell"]')[0].backgroundColor !== look('pre[data-kind="output"]')[0].backgroundColor,
                callouts: new Set(look('.callout').map((s) => s.backgroundColor)).size,
                icons: [...document.querySelectorAll(`#chatApp ${who} .callout > .icon use`)].map((el) => el.getAttribute('href').split('#')[1]),
                numbers: look('td.num').map((s) => s.textAlign),
                boxes: look('.task-box').length,
                chip: document.querySelectorAll(`#chatApp ${who} a.file-chip .icon`).length,
                sites: [...document.querySelectorAll(`#chatApp ${who} a[data-host]`)].map((el) => el.dataset.host),
                sideways: bubbles.some((b) => b.scrollWidth > b.clientWidth + 1),
            };
        }));
        const want = { kinds: ['shell', 'output', 'diff', 'code'], codeAndOutputDiffer: true, callouts: 2, icons: ['triangle-alert', 'lightbulb'], numbers: ['right', 'right'], boxes: 2, chip: 1, sites: ['evil.test'], sideways: false };
        assert.deepStrictEqual(seen, [want, want]);
        for (const who of ['.kazi-message', '.my-message']) {
            for (const block of ['pre[data-kind="shell"]', 'pre[data-kind="output"]', 'pre[data-kind="diff"]', '.callout pre[data-kind="code"]', '.callout li pre']) {
                const ratio = await page.evaluate(worstContrast, `#chatApp ${who} ${block}`);
                assert.ok(ratio >= 4.5, `${who} ${block} ${ratio.toFixed(2)}`);
            }
        }
    });
}

check('icons: every icon on the page is in the sprite we serve', async (browser) => {
    const page = await open(browser, AI);
    const seen = await page.evaluate(async () => {
        const wanted = [...document.querySelectorAll('.icon use')].map((el) => new URL(el.getAttribute('href'), location.href));
        const files = [...new Set(wanted.map((url) => url.origin + url.pathname))];
        const sprite = new DOMParser().parseFromString(await (await fetch(files[0])).text(), 'image/svg+xml');
        return {
            enough: wanted.length > 20,
            files: files.length,
            ours: new URL(files[0]).origin === location.origin,
            missing: wanted.map((url) => url.hash.slice(1)).filter((id) => !sprite.querySelector(`symbol[id="${id}"] > *`)),
        };
    });
    assert.deepStrictEqual(seen, { enough: true, files: 1, ours: true, missing: [] });
});

check('phone: the room list opens over the chat, closes, and takes no focus while closed', async (browser) => {
    const page = await open(browser, TEAM, { width: 390, height: 844 });
    const visible = () => page.evaluate(() => {
        const list = document.querySelector('.people-list');
        return getComputedStyle(list).visibility === 'visible' && list.getBoundingClientRect().left === 0;
    });
    assert.strictEqual(await visible(), false);
    await page.evaluate(() => document.getElementById('search').focus());
    assert.notStrictEqual(await page.evaluate(() => document.activeElement.id), 'search');
    await page.click('#menuToggle');
    await page.waitForFunction(() => document.querySelector('.people-list').getBoundingClientRect().left === 0);
    assert.strictEqual(await visible(), true);
    const closed = () => page.waitForFunction(() => getComputedStyle(document.querySelector('.people-list')).visibility === 'hidden'
        && document.getElementById('menuToggle').getAttribute('aria-expanded') === 'false');
    await page.click(`#room-li-${seed.team_room} a`); // it fills the screen: the chat you were in is the way back
    await closed();
    await page.click('#menuToggle');
    await page.keyboard.press('Escape');
    await closed();
    assert.strictEqual(await page.evaluate(() => document.activeElement.id), 'menuToggle');
    await page.click('#menuToggle');
    await page.click(`#room-li-${seed.ai_room} a`);
    await closed();
});

check('names: a teammate is named above the message, you and Kazi are not named twice', async (browser) => {
    const page = await open(browser, TEAM);
    await say(page, 'kazi', 'On it.');
    const rows = await page.evaluate(() => [...document.querySelectorAll('.message-data')].map((row) => {
        const author = row.querySelector('.message-author');
        const bubble = row.querySelector('.message');
        return [author.textContent, author.offsetHeight > 1, author.offsetHeight > 1 && author.getBoundingClientRect().bottom <= bubble.getBoundingClientRect().top];
    }));
    assert.deepStrictEqual(rows, [['demo-amina', true, true], ['demo-otieno', true, true], ['demo', false, false], ['kazi', false, false]]);
});

check('rooms: switching rooms changes the name and the picture in the header', async (browser) => {
    const page = await open(browser, AI);
    const header = () => page.evaluate(() => [document.querySelector('.chat-header h6').textContent,
        Boolean(document.querySelector('#headerAvatar img')), document.getElementById('headerAvatar').textContent.trim()]);
    assert.deepStrictEqual(await header(), ['General (AI)', true, '']);
    await page.click(`#room-li-${seed.team_room} a`);
    assert.deepStrictEqual(await header(), ['demo-amina, demo-otieno +1', false, 'DA']);
    // Not the last room's presence, and not one member's.
    await page.evaluate(() => updateUserPresence('demo-amina', 'online', null));
    assert.deepStrictEqual(await page.evaluate(() => [document.getElementById('header-lastseen').textContent,
        getComputedStyle(document.getElementById('header-presence')).display, document.getElementById('chat-message-input').placeholder,
        document.querySelector('.chat-list [aria-current]').closest('li').id]),
    ['Group of 4', 'none', 'Message or @kazi', `room-li-${seed.team_room}`]);
});

check('presence: no dot until we know, then online or offline', async (browser) => {
    const page = await open(browser, AI);
    const direct = await page.evaluate(() => document.querySelector('[data-peer="demo-amina"] a').getAttribute('href'));
    await page.goto(base + direct, { waitUntil: 'load' });
    // Set and read in one step: the server's own presence message may land between two.
    const [before, after] = await page.evaluate(() => {
        const dot = document.getElementById('header-presence');
        const read = () => [getComputedStyle(dot).display !== 'none', document.getElementById('header-lastseen').textContent.trim()];
        dot.className = 'status-dot';
        const unknown = read();
        updateUserPresence('demo-amina', 'online', null);
        return [unknown, read()];
    });
    assert.strictEqual(before[0], false);
    assert.deepStrictEqual(after, [true, 'Online now']);
});

for (const width of [390, 820, 1280]) {
    check(`quick settings, ${width}px: the gear opens them on screen and they work`, async (browser) => {
        const page = await open(browser, AI, { width, height: 700 });
        const size = () => page.evaluate(() => getComputedStyle(document.querySelector('.message')).fontSize);
        assert.strictEqual(await size(), '15px');
        if (width < 768) await page.click('#menuToggle');
        await page.click('#openSettings');
        await still(page, '.mini-settings');
        const box = await page.evaluate(() => {
            const r = document.querySelector('.mini-settings').getBoundingClientRect();
            return [r.left >= 0, r.top >= 0, r.right <= innerWidth, r.bottom <= innerHeight, r.width > 200];
        });
        assert.deepStrictEqual(box, [true, true, true, true, true]);
        await page.focus('.mini-font');
        await page.keyboard.press('End');
        assert.strictEqual(await size(), '21px');
        await page.click('.theme-btn[data-theme-choice="dark"]');
        assert.strictEqual(await page.evaluate(() => document.documentElement.dataset.theme), 'dark');
        await page.click('.mini-settings [data-close]');
        await page.waitForSelector('.mini-settings', { state: 'hidden' });
    });

    check(`authors, ${width}px: a person called kazi-helper is not shown as Kazi`, async (browser) => {
        const page = await open(browser, TEAM, { width });
        const seen = [];
        for (const who of ['kazi', 'kazi-helper']) {
            await say(page, who, 'Ok');
            seen.push(await page.evaluate(() => {
                const row = [...document.querySelectorAll('.message-data')].pop();
                return [Boolean(row.querySelector('.kazi-badge')), row.querySelector('.message-author').getBoundingClientRect().width > 20];
            }));
        }
        assert.deepStrictEqual(seen, [[true, false], [false, true]]);
    });

    check(`message menu, ${width}px: all of it is on screen, on a short reply too`, async (browser) => {
        const page = await open(browser, AI, { width, height: 700 });
        for (const who of ['kazi', 'demo']) {
            await say(page, who, 'Ok');
            const button = page.locator(who === 'kazi' ? '.kazi-message' : '.my-message').last().locator('.message-actions-btn');
            if (who === 'demo') {
                await page.waitForTimeout(150); // a menu would be added a moment after the message
                assert.strictEqual(await button.count(), 0);
                continue;
            }
            await button.waitFor({ state: 'attached' });
            await button.click({ force: true });
            await still(page, '.message-actions-menu:popover-open');
            const cut = await page.evaluate(() => [...document.querySelectorAll('.message-actions-menu:popover-open')].map((menu) => {
                const r = menu.getBoundingClientRect();
                const pane = document.querySelector('.chat-history').getBoundingClientRect();
                return r.left < pane.left || r.right > pane.right;
            }));
            assert.deepStrictEqual(cut, [false], who);
            await page.mouse.click(width / 2, 90);
        }
    });
}

// Runs in the page. What a finger or a keyboard would find wrong with a control.
const poorControls = () => [...document.querySelectorAll('button, input, select, textarea')].filter((el) => el.getClientRects().length && getComputedStyle(el).visibility === 'visible').flatMap((el) => {
    el.scrollIntoView({ block: 'center', inline: 'center' });
    const name = el.getAttribute('aria-label') || (el.labels && el.labels[0] ? el.labels[0].textContent.trim() : el.textContent.trim());
    const box = (el.closest('.search-field') || el).getBoundingClientRect();
    const [x, y] = [box.left + box.width / 2, box.top + box.height / 2];
    const mine = (dx, dy) => { const at = document.elementFromPoint(x + dx, y + dy); return Boolean(at) && (el.contains(at) || at.contains(el) && at.matches('label')); };
    const wrong = [];
    if (![[0, -21.5], [0, 21.5], [-21.5, 0], [21.5, 0]].every(([dx, dy]) => mine(dx, dy))) wrong.push('smaller than 44px');
    if (!name) wrong.push('no name');
    if (!getComputedStyle(el).fontFamily.startsWith('Inter')) wrong.push(`drawn in ${getComputedStyle(el).fontFamily}`);
    if (!el.disabled) {
        el.focus();
        const ring = [el, el.closest('.search-field')].filter(Boolean).map((part) => getComputedStyle(part));
        if (!ring.some((s) => (s.outlineStyle === 'solid' && parseFloat(s.outlineWidth) >= 1) || s.boxShadow.includes('0px 0px 0px 1px'))) wrong.push('no focus ring');
    }
    return wrong.map((what) => `${name || el.outerHTML.slice(0, 60)}: ${what}`);
});

for (const width of [320, 390, 820, 1440]) {
    check(`shared parts, ${width}px: big enough to tap, named, a ring on focus, nothing sideways`, async (browser) => {
        const page = await open(browser, '/accounts/ui-kit/', { width, signedOut: true });
        await page.keyboard.press('Tab'); // from here on focus is a keyboard's
        const seen = await page.evaluate(() => [document.querySelectorAll('button, input, select, textarea').length >= 30,
            document.documentElement.scrollWidth - document.documentElement.clientWidth]);
        assert.deepStrictEqual([...seen, await page.evaluate(poorControls)], [true, 0, []]);
    });
}

check('shared parts: the buttons by the message box are round', async (browser) => {
    const page = await open(browser, AI);
    const corners = await page.evaluate(() => ['upload', 'emoji', 'voice-record-btn', 'chat-message-submit'].map((id) => {
        const s = getComputedStyle(document.getElementById(id));
        return [s.borderTopLeftRadius, s.borderTopRightRadius, s.borderBottomRightRadius, s.borderBottomLeftRadius].join(' ');
    }));
    assert.deepStrictEqual(corners, Array(4).fill('50% 50% 50% 50%'));
});

check('shared parts: people are circles, assistants are rounded squares', async (browser) => {
    const page = await open(browser, '/accounts/ui-kit/', { signedOut: true });
    const corners = await page.evaluate(() => [...document.querySelectorAll('.avatar')].map((el) => getComputedStyle(el).borderTopLeftRadius));
    assert.deepStrictEqual(corners, ['50%', '50%', '10px', '50%', '8px']);
    assert.deepStrictEqual(await page.evaluate(() => { const r = document.querySelector('.count-badge').getBoundingClientRect(); return [r.width, r.height]; }), [20, 20]);
});

const still = (page, selector) => page.waitForFunction((at) => {
    const box = document.querySelector(at);
    return box && box.getClientRects().length && box.style.visibility !== 'hidden' && getComputedStyle(box).visibility === 'visible'
        && box.getAnimations().every((a) => a.playState === 'finished');
}, selector, { timeout: 5000 });
const hasFocus = (page, selector) => page.waitForFunction((at) => document.activeElement.matches(at), selector, { timeout: 3000 })
    .catch(async () => assert.fail(`the focus is not on ${selector} but on ${await page.evaluate(() => document.activeElement.outerHTML.slice(0, 160))}`));
const onScreenWhole = (page, selector) => page.evaluate((at) => {
    const r = document.querySelector(at).getBoundingClientRect();
    return r.left >= 0 && r.top >= 0 && r.right <= innerWidth && r.bottom <= innerHeight + 1;
}, selector);

const OVER = { dialog: ['[data-dialog="k-dialog"].pill-btn', '#k-dialog'], sheet: ['[data-dialog="k-sheet"]', '#k-sheet'], drawer: ['#k-drawer-button', '#k-drawer'], menu: ['[popovertarget="k-menu"]', '#k-menu'] };
for (const [kind, [button, box]] of Object.entries(OVER)) {
    for (const width of [390, 1280]) {
        check(`overlay, ${kind}, ${width}px: opens, keeps Tab inside, closes on Escape and outside, gives the focus back`, async (browser) => {
            const page = await open(browser, '/accounts/ui-kit/', { width, height: 700, signedOut: true });
            const shut = async () => { await page.waitForSelector(box, { state: 'hidden' }); await hasFocus(page, button); };
            await page.focus(button);
            await page.keyboard.press('Enter');
            await still(page, box);
            assert.strictEqual(await onScreenWhole(page, box), true);
            const atButton = async () => kind !== 'menu' || assert.deepStrictEqual(await page.evaluate(([b, m]) => {
                    const [at, menu] = [b, m].map((s) => document.querySelector(s).getBoundingClientRect());
                    return [Math.round(menu.top > at.top ? menu.top - at.bottom : at.top - menu.bottom), menu.left <= at.left + 1 && menu.right >= at.right - 1];
                }, [button, box]), [4, true], 'the menu is not at its button');
            const at = () => page.evaluate((b) => (document.querySelector(b).contains(document.activeElement) ? document.activeElement.outerHTML.slice(0, 90) : 'outside'), box);
            await page.waitForFunction((b) => document.querySelector(b).contains(document.activeElement), box);
            const start = await at();
            const stops = [start];
            for (let i = 0; i < 12; i += 1) {
                await page.keyboard.press('Tab');
                if (await at() === start) break;
                stops.push(await at());
            }
            assert.ok(stops.length > 1 && stops.length < 12 && !stops.includes('outside'), stops.join('\n'));
            await page.keyboard.press('Shift+Tab');
            assert.strictEqual(await at(), stops[stops.length - 1]);
            await page.keyboard.press('Escape');
            await shut();
            await page.click(button); // the page stands still now: only opening can have placed the menu
            await still(page, box);
            await atButton();
            await page.mouse.click(width - 4, 4);
            await shut();
        });
    }
}

check('overlay: Tab goes on into a page that a dialog shows inside itself', async (browser) => {
    const page = await open(browser, '/accounts/ui-kit/', { signedOut: true });
    await page.evaluate(() => {
        const frame = document.createElement('iframe');
        frame.srcdoc = '<button>Pick a time</button>';
        document.querySelector('#k-sheet .dialog-body').replaceChildren(frame);
        return new Promise((done) => { frame.onload = done; });
    });
    await page.click(OVER.sheet[0]);
    await still(page, '#k-sheet');
    await hasFocus(page, '#k-sheet [data-close]');
    await page.keyboard.press('Tab');
    await hasFocus(page, 'iframe');
});

check('overlay: a press that starts in a dialog and ends outside does not close it', async (browser) => {
    const page = await open(browser, '/accounts/ui-kit/', { signedOut: true });
    await page.click(OVER.dialog[0]);
    await still(page, '#k-dialog');
    await page.mouse.move(640, 400);
    await page.mouse.down();
    await page.mouse.move(4, 4);
    await page.mouse.up();
    assert.strictEqual(await page.evaluate(() => document.getElementById('k-dialog').open), true);
});

check('overlay: a list folded into a menu opens in place, by keyboard too, and is folded again next time', async (browser) => {
    const page = await open(browser, '/accounts/ui-kit/', { signedOut: true });
    await page.click(OVER.menu[0]);
    await still(page, '#k-menu');
    await page.keyboard.press('ArrowDown');
    await page.keyboard.press('Enter');
    await page.waitForSelector('#k-more', { state: 'visible' });
    await page.keyboard.press('End');
    await page.keyboard.press('Enter'); // Remove, which opens a dialog
    await still(page, '#k-dialog');
    await page.keyboard.press('Escape');
    await hasFocus(page, OVER.menu[0]);
    await page.click(OVER.menu[0]);
    await still(page, '#k-menu');
    assert.strictEqual(await page.isVisible('#k-more'), false);
});

// Everything the chat opens, from where a person opens it. [what, taps on the way, what shows, where the focus ends]
const CHAT_OPENS = {
    390: [
        ['the chats', ['#menuToggle'], '.people-list', '#menuToggle'],
        ['details', ['#contextPanelToggle'], '#contextPanel', '#contextPanelToggle'],
        ['new chat', ['#menuToggle', '.rooms-head [data-dialog]'], '#createRoomModal', '#menuToggle'],
        ['settings', ['#menuToggle', '#openSettings'], '#quickSettings', '#menuToggle'],
        ['more', ['#moreMenuButton'], '#moreMenu', '#moreMenuButton'],
        ['notifications', ['#notificationMenuButton'], '#notificationMenu', '#notificationMenuButton'],
        ['invite', ['#moreMenuButton', '.invite-user-action'], '#inviteUserModal', '#moreMenuButton'],
    ],
    1280: [
        ['model', ['[popovertarget="modelMenu"]'], '#modelMenu', '[popovertarget="modelMenu"]'],
        ['calendar', ['.btn-calendar'], '#calendarModal', '.btn-calendar'],
        ['usage', ['[onclick="fetchQuotas()"]'], '#quotaModal', '[onclick="fetchQuotas()"]'],
        ['settings', ['#openSettings'], '#quickSettings', '#openSettings'],
        ['more', ['#moreMenuButton'], '#moreMenu', '#moreMenuButton'],
        ['invite', ['#moreMenuButton', '.invite-user-action'], '#inviteUserModal', '#moreMenuButton'],
    ],
};
for (const [width, list] of Object.entries(CHAT_OPENS)) {
    check(`overlay, chat, ${width}px: all of it opens on screen with the focus in it, and gives the focus back`, async (browser) => {
        const page = await open(browser, TEAM, { width: Number(width), height: 740 });
        for (const [what, taps, box, back] of list) {
            for (const tap of taps) await page.click(tap);
            await still(page, box);
            await page.waitForFunction((b) => document.querySelector(b).contains(document.activeElement), box, { timeout: 3000 }).catch(() => { throw new Error(`${what}: the focus is not in it`); });
            if (what === 'details') await hasFocus(page, '.context-panel-close').catch(() => { throw new Error('details: the focus is in the part that is drawn again'); });
            if (what === 'more') {
                assert.deepStrictEqual(await page.evaluate(() => [...document.querySelectorAll('#moreMenu > li')]
                    .filter((li) => !li.querySelector('.menu-item')?.getClientRects().length).map((li) => li.offsetHeight).filter((h) => h > 13)), [], 'an empty row, or a divider, is taller than it should be');
            }
            if (what !== 'details' && what !== 'the chats') assert.strictEqual(await onScreenWhole(page, box), true, what);
            await page.keyboard.press('Escape');
            await page.waitForSelector(box, { state: 'hidden', timeout: 3000 }).catch(() => { throw new Error(`${what}: Escape did not close it`); });
            await hasFocus(page, back).catch(() => { throw new Error(`${what}: the focus did not come back`); });
        }
    });
}

const MODEL_MENUS = [[1280, ['[popovertarget="modelMenu"]'], '#modelMenu'], [390, ['#moreMenuButton', '[data-fold="moreModels"]'], '#moreModels']];
for (const [width, taps, menu] of MODEL_MENUS) {
    check(`model menu, ${width}px: who gets what Kazi reads stays in sight, and covers no model in focus`, async (browser) => {
        const page = await open(browser, TEAM, { width, height: 740 });
        for (const tap of taps) await page.click(tap);
        await still(page, menu);
        const seen = await page.evaluate((at) => {
            const box = document.querySelector(at);
            const says = box.querySelector('.model-menu-says');
            const row = box.querySelector('.model-option').closest('li');
            for (let i = 0; i < 12; i += 1) { // more models than fit, with names that make the menu wide
                row.after(row.cloneNode(true));
                row.nextSibling.querySelector('.model-option-label').textContent = 'A model with quite a long name';
            }
            const inSight = () => {
                const [b, s] = [box, says].map((el) => el.getBoundingClientRect());
                return s.top >= b.top && s.bottom <= b.bottom + 1;
            };
            const scrolls = box.scrollHeight > box.clientHeight + 20;
            const first = inSight();
            const last = [...box.querySelectorAll('.model-option')].pop();
            last.focus();
            const clear = last.getBoundingClientRect().bottom <= says.getBoundingClientRect().top + 1;
            box.scrollTop = box.scrollHeight;
            const solid = getComputedStyle(says).backgroundColor !== 'rgba(0, 0, 0, 0)';
            const wide = says.getBoundingClientRect().right >= last.getBoundingClientRect().right - 0.5; // no row shows beside it
            return { scrolls, first, clear, end: inSight(), solid, wide };
        }, menu);
        assert.deepStrictEqual(seen, { scrolls: true, first: true, clear: true, end: true, solid: true, wide: true });
    });
}

// ---------- The navigation: one markup, laid out for the width ----------
const DASHBOARD = '/accounts/dashboard/';
const navOf = (page) => page.evaluate(() => {
    const nav = document.getElementById('appNav');
    const box = nav.getBoundingClientRect();
    const shown = (el) => el.getClientRects().length > 0;
    return {
        at: [box.left, box.width, Math.round(innerHeight - box.bottom), box.height === innerHeight],
        items: [...nav.querySelectorAll('.nav-item')].filter(shown).map((el) => el.innerText.replace(/[\d+\s]+$/, '').trim()),
        shadow: getComputedStyle(nav).boxShadow,
        body: parseFloat(getComputedStyle(document.body).paddingLeft),
        sideways: document.documentElement.scrollWidth > innerWidth,
    };
});
const ALL = ['Dashboard', 'Chats', 'Automations', 'Inbox', 'Reminders', 'Travel', 'Settings']; // the wallet waits for PAYMENTS_ENABLED
for (const [width, side] of [[1440, 232], [820, 72]]) {
    check(`navigation, ${width}px: the chat and the dashboard have the same one down the left side`, async (browser) => {
        for (const path of [DASHBOARD, TEAM]) {
            const seen = await navOf(await open(browser, path, { width, height: 900 }));
            assert.deepStrictEqual({ ...seen, items: seen.items.filter((name) => name !== 'Wallet') },
                { at: [0, side, 0, true], items: ALL, shadow: 'none', body: side, sideways: false }, path);
        }
    });
}

check('chat list: it stands on the same wall as the conversation, in both themes', async (browser) => {
    for (const [width, theme] of [[1440, 'light'], [1440, 'dark'], [820, 'light']]) {
        const page = await open(browser, TEAM, { width, height: 900 });
        const [list, chat] = await page.evaluate((name) => {
            document.documentElement.dataset.theme = name;
            return ['.people-list', '.chat-container'].map((s) => {
                const el = document.querySelector(s), style = getComputedStyle(el), box = el.getBoundingClientRect();
                return { wall: style.backgroundImage, base: style.backgroundColor, from: style.backgroundPosition.split(', ')[1], origin: style.backgroundOrigin.split(', ')[1], left: box.left, right: box.right, top: box.top };
            });
        }, theme);
        assert.match(list.wall, /brick-wall/);
        assert.deepStrictEqual([list.wall, list.base], [chat.wall, chat.base]);
        // The bricks run on: the list counts them from the edge where the conversation's begin.
        assert.deepStrictEqual([list.from, list.origin, list.right, list.top], ['100% 0%', 'border-box', chat.left, chat.top]);
        assert.strictEqual(chat.from, '0% 0%');
    }
});

// ---------- The columns and sheets of the chat ----------
const boxOf = (page, selector) => page.evaluate((at) => {
    const r = document.querySelector(at).getBoundingClientRect();
    return { left: r.left, right: r.right, top: r.top, bottom: r.bottom, width: r.width };
}, selector);

for (const [width, list, theme] of [[1366, 300, 'light'], [1440, 300, 'dark']]) {
    check(`details, ${width}px: a column beside the conversation, there again after a reload and after a narrow window`, async (browser) => {
        const page = await open(browser, TEAM, { width, height: 900, theme });
        const shown = () => page.isVisible('#contextPanel');
        assert.strictEqual(await shown(), false);
        await page.focus('#chat-message-input');
        await page.click('#contextPanelToggle');
        const [chats, chat, details] = [await boxOf(page, '.people-list'), await boxOf(page, '.chat-container'), await boxOf(page, '#contextPanel')];
        assert.deepStrictEqual([chats.width, chats.right, chat.right, details.width, details.right, details.bottom], [list, chat.left, details.left, 332, width, 900]);
        assert.ok(chat.width >= 500, `the conversation has ${chat.width}px`);
        assert.strictEqual(await page.evaluate(() => document.documentElement.scrollWidth), width);
        await page.fill('#chat-message-input', 'typed beside the details');

        // Its first frame already has the column, and nothing moves after that.
        await page.addInitScript(() => {
            window.widths = new Set();
            const look = () => { const el = document.querySelector('.chat-container'); if (el && document.readyState !== 'loading') window.widths.add(el.offsetWidth); requestAnimationFrame(look); };
            requestAnimationFrame(look);
        });
        await page.reload({ waitUntil: 'load' });
        await page.waitForFunction(() => window.contextPanel && window.contextPanel.isOpen);
        assert.strictEqual(await shown(), true);
        assert.deepStrictEqual(await page.evaluate(() => [[...window.widths], document.activeElement.closest('#contextPanel') === null]), [[chat.width], true]);

        await page.setViewportSize({ width: 1280, height: 900 });
        await page.waitForSelector('#contextPanel', { state: 'hidden' });
        await page.setViewportSize({ width, height: 900 });
        await page.waitForSelector('#contextPanel', { state: 'visible' });
        await page.click('.context-panel-close');
        await page.waitForSelector('#contextPanel', { state: 'hidden' });
        await page.reload({ waitUntil: 'load' });
        await page.waitForFunction(() => window.contextPanel && window.contextPanel.drawer);
        assert.strictEqual(await shown(), false);
    });
}

for (const [width, list, from] of [[320, 0, 'below'], [390, 0, 'below'], [820, 264, 'side'], [1280, 300, 'side']]) {
    check(`details, ${width}px: a sheet from ${from}, over a page that waits`, async (browser) => {
        const page = await open(browser, TEAM, { width, height: 800 });
        const before = await boxOf(page, '.chat-container');
        if (list) {
            assert.strictEqual((await boxOf(page, '.people-list')).width, list);
            const [row, last] = [await boxOf(page, '.listbottom'), await boxOf(page, '.listbottom form button')];
            const chats = await boxOf(page, '.people-list');
            assert.ok(last.right <= Math.min(row.right, chats.right) && last.width === 44, `the last icon is ${last.width}px wide and ends ${last.right - chats.right}px past the list`);
        }
        await page.click('#contextPanelToggle');
        await still(page, '#contextPanel');
        const details = await boxOf(page, '#contextPanel');
        assert.deepStrictEqual([details.right, details.bottom], [width, 800]);
        assert.deepStrictEqual(from === 'below' ? [details.left, details.top] : [details.width, details.top], from === 'below' ? [0, 200] : [360, 0]);
        assert.deepStrictEqual(await boxOf(page, '.chat-container'), before); // it lies over the chat and moves nothing
        assert.strictEqual(await page.evaluate(() => document.querySelector('.chat-container').inert), true);
        await page.mouse.click(from === 'below' ? width / 2 : 90, 100); // outside it
        await page.waitForSelector('#contextPanel', { state: 'hidden' });
        await hasFocus(page, '#contextPanelToggle');
        assert.strictEqual(await page.evaluate(() => document.documentElement.scrollWidth), width);
    });
}

check('details: a half-written note survives a narrower window and a failed refresh', async (browser) => {
    const page = await open(browser, TEAM, { width: 1440, height: 900 });
    await page.click('#contextPanelToggle');
    await page.click('#contextPanel [data-tab="notes"]');
    await page.locator('#contextPanel [data-add-note]').first().click();
    await page.fill('#noteContent', 'Ask the hall about chairs');
    await page.setViewportSize({ width: 1300, height: 900 });
    await page.waitForFunction(() => !document.getElementById('contextPanel').classList.contains('open'));
    await page.setViewportSize({ width: 1440, height: 900 });
    await page.waitForFunction(() => document.getElementById('contextPanel').classList.contains('open'));
    assert.strictEqual(await page.inputValue('#noteContent'), 'Ask the hall about chairs');
    await page.route('**/context/', (route) => route.abort());
    await page.evaluate(() => window.contextPanel.loadContext());
    assert.strictEqual(await page.locator('#noteContent').count(), 1, 'the failed refresh took the form');
    assert.strictEqual(await page.inputValue('#noteContent'), 'Ask the hall about chairs');
});

const action = (id, summary, extra) => ({ id, summary, status: 'success', outcome: 'Done', duration_ms: null,
    by_helper: false, reversible: false, created_at: '2026-12-26T09:00:00Z', ...extra });

check('details: Activity tells what ran, and a new action leaves the open one alone', async (browser) => {
    const page = await open(browser, TEAM, { width: 1440, height: 900 });
    const list = { actions: [action(7, 'run command: npm test', { turn: 'a', status: 'error', outcome: 'Failed, exit code 7' })], requests: { a: { asked: 'Run <i>my</i> tests', state: 'completed', steps: 1 }, b: { asked: 'Find chairs', state: 'completed', steps: 1 } }, more: false, waiting: false };
    await page.route('**/activity/', (route) => route.fulfill({ json: list }));
    await page.route('**/activity/7/', (route) => route.fulfill({ json: { id: 7, receipt_id: 3, input: 'npm test', output: '<b>bad</b>\n'.repeat(60), cut: true } }));
    await page.click('#contextPanelToggle');
    await page.waitForSelector('#contextPanel .receipt-error');
    assert.match(await page.textContent('#contextPanel .receipt-error .receipt-meta'), /^Failed, exit code 7 /);
    await page.click('#contextPanel .receipt-main');
    const output = page.locator('#contextPanel .receipt-text').nth(1);
    assert.match(await output.textContent(), /^<b>bad<\/b>/);
    await output.evaluate((el) => { el.scrollTop = 200; });
    list.actions.unshift(action(8, 'web search: chairs', { turn: 'b' }));
    list.waiting = true;
    await page.evaluate(() => window.contextPanel.activityChanged(window.currentRoomId));
    await page.waitForSelector('#contextPanel [data-action-id="8"]');
    assert.deepStrictEqual(await page.evaluate(() => [
        [...document.querySelectorAll('#contextPanel [data-action-id]')].map((row) => [row.dataset.actionId, row.open]),
        document.querySelectorAll('#contextPanel .receipt-text')[1].scrollTop,
        document.activeElement.closest('[data-action-id]').dataset.actionId,
        document.querySelector('.activity-waiting').hidden]),
    [[['8', false], ['7', true]], 200, '7', false]);
    assert.deepStrictEqual(await page.locator('#contextPanel .activity-asked').allTextContents(), ['Find chairs', 'Run <i>my</i> tests']);
    assert.ok(await page.locator('#contextPanel [data-action-id="7"]').isVisible(), 'a new request folded the one being read');
});

check('details: a hundred steps are a few lines, and a repeat does not close the step being read', async (browser) => {
    const page = await open(browser, TEAM, { width: 1440, height: 900 });
    const moves = (from, count) => Array.from({ length: count }, (_, n) => action(from - n, 'run command: mv *.png images/', { turn: 'old' }));
    const list = { actions: [action(90, 'run command: ls', { turn: 'new' }), action(80, 'run command: cat x', { turn: 'old', status: 'error', outcome: 'Failed, exit code 1' }), ...moves(70, 36)],
        requests: { new: { asked: 'List my files', state: 'completed', steps: 1 }, old: { asked: 'Clean up the project folder', state: 'completed', steps: 37 } }, more: false, waiting: false };
    await page.route('**/activity/', (route) => route.fulfill({ json: list }));
    await page.route('**/activity/9*/', (route) => route.fulfill({ json: { id: 90, receipt_id: 3, input: 'ls', output: 'a\nb', cut: false } }));
    await page.click('#contextPanelToggle');
    await page.waitForSelector('#contextPanel .activity-group');
    const shown = (part) => page.locator(`#contextPanel ${part}`).evaluateAll((all) => all.filter((el) => el.checkVisibility()).map((el) => el.textContent.trim().replace(/\s+/g, ' ')));
    assert.deepStrictEqual(await shown('.receipt-summary'), ['Run ls']);
    assert.match((await shown('.activity-ends'))[1], /^37 steps1 failed/);
    await page.locator('#contextPanel .activity-group > summary').nth(1).click();
    assert.deepStrictEqual(await shown('.receipt-summary'), ['Run ls', 'Run mv *.png images/', 'Run cat x']);
    assert.ok((await shown('.receipt-took')).includes('36 times'));
    await page.click('#contextPanel [data-action-id="90"] .receipt-main');
    await page.waitForSelector('#contextPanel [data-action-id="90"] .receipt-text');
    await page.evaluate(() => { window.readRow = document.querySelector('[data-action-id="90"]'); });
    list.actions.unshift(action(91, 'run command: ls', { turn: 'new' }));
    await page.evaluate(() => window.contextPanel.activityChanged(window.currentRoomId));
    await page.waitForSelector('#contextPanel [data-action-id="91"]');
    assert.ok(await page.evaluate(() => window.readRow.isConnected && window.readRow.open && window.readRow.checkVisibility()));
    assert.deepStrictEqual(await page.evaluate(() => [...document.querySelectorAll('#contextPanel .activity-group')].map((el) => el.open)), [true, true]);
    await page.locator('#contextPanel .activity-group > summary').nth(1).click();
    list.actions.unshift(action(92, 'run command: pwd', { turn: 'new' }));
    await page.evaluate(() => window.contextPanel.loadActivity());
    await page.waitForSelector('#contextPanel [data-action-id="92"]', { state: 'attached' });
    assert.strictEqual(await page.evaluate(() => document.querySelectorAll('#contextPanel .activity-group')[1].open), false, 'a refresh opened what the person folded');
});

check('details: a step being read inside a repeat stays as it is when the list slides and its request moves up', async (browser) => {
    const page = await open(browser, TEAM, { width: 1440, height: 900 });
    const moves = Array.from({ length: 30 }, (_, n) => action(70 - n, 'run command: mv *.png images/', { turn: 'old' }));
    const list = { actions: [action(90, 'web search: chairs', { turn: 'new' }), ...moves], more: true, waiting: false,
        requests: { new: { asked: 'Find chairs', state: 'running', steps: 1 }, old: { asked: 'Clean up', state: 'running', steps: 60 } } };
    await page.route('**/activity/', (route) => route.fulfill({ json: list }));
    await page.route('**/activity/50/', (route) => route.fulfill({ json: { id: 50, receipt_id: 3, input: 'mv', output: 'line\n'.repeat(80), cut: false } }));
    await page.click('#contextPanelToggle');
    await page.waitForSelector('#contextPanel .activity-group');
    await page.locator('#contextPanel .activity-group > summary').nth(1).click();
    await page.locator('#contextPanel .is-many > summary').click();
    assert.match(await page.locator('#contextPanel .is-many > summary').ariaSnapshot(), /30 times/);
    await page.click('#contextPanel [data-action-id="50"] .receipt-main');
    const output = page.locator('#contextPanel [data-action-id="50"] .receipt-text').nth(1);
    await output.evaluate((el) => { el.scrollTop = 300; window.readRow = el.closest('[data-action-id]'); });
    list.actions.pop();
    list.actions.unshift(action(91, 'run command: ls', { turn: 'old' }));
    await page.evaluate(() => window.contextPanel.loadActivity());
    await page.waitForSelector('#contextPanel [data-action-id="91"]');
    assert.deepStrictEqual(await page.evaluate(() => [window.readRow.isConnected, window.readRow.checkVisibility(),
        window.readRow.querySelectorAll('.receipt-text')[1].scrollTop, window.readRow.contains(document.activeElement),
        [...document.querySelectorAll('#contextPanel .activity-asked')].map((el) => el.textContent)]),
    [true, true, 300, true, ['Clean up', 'Find chairs']]);
});

check('details: the tabs work with a mouse and the arrow keys, and a tab does not take a half-written note', async (browser) => {
    const page = await open(browser, TEAM, { width: 1440, height: 900 });
    const chosen = () => page.evaluate(() => [...document.querySelectorAll('#contextPanelTabs [aria-selected="true"]')].map((tab) => tab.textContent));
    await page.click('#contextPanelToggle');
    assert.deepStrictEqual(await chosen(), ['Activity']);
    await page.focus('#contextTab-activity');
    await page.keyboard.press('ArrowLeft');
    assert.deepStrictEqual([await chosen(), await page.evaluate(() => document.activeElement.id)], [["Who's here"], 'contextTab-people']);
    await page.keyboard.press('ArrowLeft');
    assert.deepStrictEqual([await chosen(), await page.evaluate(() => document.activeElement.id)], [['Context'], 'contextTab-context']);
    assert.deepStrictEqual(await page.locator('#contextPanel .context-section-label').allTextContents(), ['Summary', 'Contacts']);
    // one scroll for the whole tab: a long summary is not cut inside its own box
    await page.evaluate(() => { document.querySelector('#contextPanel .context-summary-text').textContent = 'A long summary. '.repeat(120); });
    assert.ok(await page.evaluate(() => { const box = document.getElementById('section-content-summary'); return box.clientHeight === box.scrollHeight && box.clientHeight > 600; }));
    await page.click('#contextTab-notes');
    await page.click('#contextPanel [data-add-note]');
    await page.fill('#noteContent', 'Ask about chairs');
    await page.click('#contextTab-activity');
    assert.deepStrictEqual([await chosen(), await page.inputValue('#noteContent')], [['Notes'], 'Ask about chairs']);
});

check('details: a private chat has no list of people, and the arrow keys pass over it', async (browser) => {
    const page = await open(browser, AI, { width: 1440, height: 900 });
    await page.click('#contextPanelToggle');
    assert.deepStrictEqual(await page.evaluate(() => [...document.querySelectorAll('#contextPanelTabs [role="tab"]')].filter((tab) => tab.checkVisibility()).map((tab) => tab.textContent)),
        ['Activity', 'Notes', 'Context']);
    await page.focus('#contextTab-activity');
    await page.keyboard.press('ArrowLeft');
    assert.strictEqual(await page.evaluate(() => document.activeElement.id), 'contextTab-context');
});

// The other rooms Kazi reads. The answers are made here: other checks use the same rooms.
const linkedRoom = (more) => ({ id: 901, name: 'Spring campaign', state: 'reading', why: null, notes: 5, summary_date: null, contacts: 0, cannot_see: ['Amina'], only_you: false, reads_this: false, ...more });
async function linked(browser, size, own) {
    const page = await open(browser, TEAM, size);
    const now = { own, linkable: [{ id: 903, name: 'Trip planning' }],
        linked: [linkedRoom(), linkedRoom({ id: 902, name: 'Brand assets', state: 'quiet', why: 'not everyone', notes: 0, cannot_see: [] })] };
    page.did = [];
    page.now = now;
    await page.route(`**/api/rooms/${seed.team_room}/linked/**`, (route) => {
        const method = route.request().method();
        if (method === 'GET') return route.fulfill({ json: now });
        page.did.push(method);
        if (method === 'POST') now.linked = [linkedRoom({ id: 903, name: 'Trip planning' }), ...now.linked];
        else now.linked = now.linked.filter(({ id }) => !route.request().url().endsWith(`/linked/${id}/`));
        return route.fulfill({ json: { success: true } });
    });
    await page.reload({ waitUntil: 'load' });
    await page.waitForFunction(() => !document.querySelector('.room-loader-overlay') && document.querySelectorAll('.message').length >= 3);
    return page;
}

for (const [width, theme] of [[390, 'dark'], [1440, 'light']]) {
    check(`links, ${width}px: the line at the top stays in sight, and a room is added in the window and stopped with the keyboard`, async (browser) => {
        const page = await linked(browser, { width, height: 844, theme }, true);
        await page.waitForSelector('.also-reads:visible');
        const line = () => page.evaluate(() => {
            const at = document.querySelector('.also-reads').getBoundingClientRect();
            const box = document.getElementById('chat-rooms-container').getBoundingClientRect();
            return { text: document.querySelector('.also-reads').textContent, whole: at.left >= box.left && at.right <= box.right && at.top >= box.top && at.bottom <= box.bottom };
        });
        assert.deepStrictEqual(await line(), { text: 'Kazi also reads Spring campaign', whole: true });
        for (let i = 0; i < 12; i += 1) await say(page, 'demo', `Line ${i}. ${'More words. '.repeat(30)}`);
        await page.evaluate(() => { const box = document.getElementById('chat-rooms-container'); box.scrollTop = box.scrollHeight; });
        assert.strictEqual((await line()).whole, true);
        await page.click('#contextPanelToggle');
        await page.click('#contextTab-context');
        await page.waitForSelector('#contextPanel .link-card');
        assert.deepStrictEqual(await page.evaluate(() => {
            const panel = document.getElementById('contextPanelContent');
            const cards = [...panel.querySelectorAll('.link-card')];
            return { first: panel.firstElementChild.className, words: cards.map((card) => card.querySelector('.link-words').textContent),
                open: cards.map((card) => card.querySelector('.link-head').getAttribute('aria-expanded')), wide: panel.scrollWidth > panel.clientWidth };
        }), { first: 'room-part part-links', wide: false, open: ['true', 'true'],
            words: ['5 notes. Amina cannot see this room.', 'Quiet: not everyone here is in Brand assets. It works again when they are.'] });
        await page.focus('#contextPanel .list-top .pill-btn');
        await page.keyboard.press('Enter');
        await page.waitForSelector('dialog[open] .link-choice');
        await still(page, 'dialog[open]');
        assert.ok(await page.evaluate(() => { const at = document.querySelector('dialog[open]').getBoundingClientRect(); return at.left >= 0 && at.right <= innerWidth && at.bottom <= innerHeight + 1; }));
        await page.click('dialog[open] .link-choice', { timeout: 5000 });
        await page.waitForFunction(() => !document.querySelector('dialog[open]') && document.querySelectorAll('#contextPanel .link-card').length === 3);
        if (width < 1360) { // the sheet made room for the window
            await hasFocus(page, '#contextPanelToggle');
            await page.keyboard.press('Enter');
        } else await hasFocus(page, '#contextPanel .list-top .pill-btn');
        assert.strictEqual((await line()).text, 'Kazi also reads Spring campaign and Trip planning');
        await page.focus('#contextPanel .link-card .pill-btn');
        page.now.linked.find(({ id }) => id === 901).notes = 6;
        await page.evaluate(() => window.KaziRooms.hear(window.currentRoomId, 'panel', {})); // read again under the keyboard
        await page.waitForFunction(() => document.querySelector('#contextPanel .link-words').textContent.startsWith('6 notes'));
        await hasFocus(page, '#contextPanel .link-card .pill-btn');
        await page.keyboard.press('Enter');
        await page.waitForFunction(() => document.querySelectorAll('#contextPanel .link-card').length === 2);
        await hasFocus(page, '#contextPanel .list-top .pill-btn');
        assert.deepStrictEqual(page.did, ['POST', 'DELETE']);
    });
}

for (const [width, theme] of [[390, 'light'], [1440, 'dark']]) {
    check(`links, ${width}px: with many rooms a few are shown, and one is found by its name and opened`, async (browser) => {
        const page = await linked(browser, { width, height: 900, theme }, true);
        const names = ['Book club', 'Client: Acacia', 'Family trip', 'Finance', 'House repairs', 'Marketing', 'My recipes', 'A room with a name that is much longer than the line it has to fit in'];
        page.now.linked = [...names.map((name, at) => linkedRoom({ id: 910 + at, name })), linkedRoom({ id: 930, name: 'Brand assets', state: 'quiet', why: 'not everyone' })];
        page.now.linkable = names.map((name, at) => ({ id: 950 + at, name: `${name} 2` }));
        await page.click('#contextPanelToggle');
        await page.click('#contextTab-context');
        await page.waitForSelector('#contextPanel .part-links > .list-more');
        const at = () => page.evaluate(() => {
            const panel = document.getElementById('contextPanelContent');
            const rows = [...panel.querySelectorAll('.link-card')].filter((row) => row.checkVisibility()).map((row) => row.getBoundingClientRect());
            return { rows: rows.length, gaps: rows.slice(1).every((row, i) => row.top - rows[i].bottom === 1), small: rows.every((row) => row.height >= 44), wide: panel.scrollWidth > panel.clientWidth,
                more: panel.querySelector('.part-links > .list-more').textContent, find: panel.querySelector('.part-links > .search-field').checkVisibility() };
        });
        const few = { rows: 4, gaps: true, small: true, wide: false, more: 'Show all 9 1 quiet', find: false };
        assert.deepStrictEqual(await at(), few);
        await page.click('#contextPanel .part-links > .list-more');
        assert.deepStrictEqual(await at(), { ...few, rows: 9, more: 'Show fewer', find: true });
        await page.fill('#contextPanel .part-links > .search-field input', 'fin');
        assert.deepStrictEqual(await at(), { ...few, rows: 1, more: 'Show fewer', find: true });
        assert.strictEqual(await page.locator('#contextPanel .link-card .pill-btn:visible').count(), 0);
        await page.click('#contextPanel .link-card:visible .link-head');
        assert.strictEqual(await page.locator('#contextPanel .link-card .pill-btn:visible').count(), 1);
        await page.click('#contextPanel .list-top .pill-btn');
        await page.waitForSelector('dialog[open] .link-choice');
        await still(page, 'dialog[open]');
        assert.strictEqual(await page.locator('dialog[open] .link-choice:visible').count(), 8);
        await page.fill('dialog[open] .search-field input', 'trip');
        assert.deepStrictEqual(await page.locator('dialog[open] .link-choice:visible').allTextContents(), ['Family trip 2']);
    });
}

check("links: a room with others has the cards under Who's here, no line at the top, and a small line for a new link", async (browser) => {
    const page = await linked(browser, { width: 1440, height: 900 }, false);
    await page.click('#contextPanelToggle');
    const order = () => page.evaluate(() => [...document.querySelectorAll('#contextPanelContent .room-part')].filter((el) => el.firstChild).map((el) => el.className));
    await page.click('#contextTab-people');
    await page.waitForSelector('#contextPanel .link-card');
    assert.deepStrictEqual(await order(), ['room-part part-people', 'room-part part-links']);
    assert.ok(await page.evaluate(() => document.querySelector('#contextPanel .part-links').getBoundingClientRect().top - document.querySelector('#contextPanel .part-people').getBoundingClientRect().bottom >= 24));
    await page.click('#contextTab-context');
    await page.waitForSelector('#contextPanel .link-card');
    assert.deepStrictEqual(await order(), ['room-part part-links']);
    await page.click('#contextTab-people');
    await page.waitForSelector('#contextPanel .link-card');
    assert.deepStrictEqual(await order(), ['room-part part-people', 'room-part part-links']);
    assert.strictEqual(await page.locator('.also-reads').isVisible(), false);
    await page.evaluate(() => createMessage({ id: 'look-link', member: 'kazi', content: 'Amina linked another room.', about: 'links', timestamp: new Date().toISOString() }, window.currentRoomId));
    assert.deepStrictEqual(await page.locator('.room-line.is-link').last().evaluate((el) => [el.textContent.includes('Amina linked another room.'), Boolean(el.querySelector('.icon'))]), [true, true]);
});

// The room as its owner sees it. Nothing really stops: other checks use the same room.
const PEOPLE = [{ id: 1, name: 'demo', owner: true, you: true }, { id: 2, name: 'demo-amina' }, { id: 3, name: 'demo-otieno' }]
    .map((one) => ({ initials: 'D', avatar: '', owner: false, you: false, ...one }));
async function owned(browser, size, answer) {
    const page = await open(browser, AI, size); // on a page that is already open the people were read before the route
    const face = { is_ai: false, shared: true, can_leave: true, name: 'demo-amina, demo-otieno', kind: 'Group of 4', avatar: '', initials: 'DA', peer: '' };
    page.did = [];
    await page.route(`**/api/rooms/${seed.team_room}/people/**`, (route) => {
        const url = new URL(route.request().url());
        if (route.request().method() !== 'GET') { page.did.push(`${route.request().method()} ${url.pathname.split('/people/')[1]}`); return route.fulfill(answer); }
        const of = url.searchParams.get('leaving');
        return route.fulfill({ json: { people: PEOPLE, room: face, ...(of && { leaving: { working: true, approvals: 1, next_owner: of === '1' ? 'demo-amina' : null } }) } });
    });
    await page.route(`**/api/rooms/${seed.team_room}/leave/`, (route) => { page.did.push('leave'); return route.fulfill(answer); });
    await page.goto(base + TEAM, { waitUntil: 'load' });
    await page.waitForFunction(() => !document.querySelector('.room-loader-overlay') && document.querySelector('.chat-header h6').textContent === 'demo-amina, demo-otieno');
    return page;
}
// A team of 24 with 30 contacts, 40 notes and long texts: every tab of the details starts short, and the rest is one tap away.
for (const [width, theme] of [[390, 'dark'], [1440, 'light']]) {
    check(`busy, ${width}px: the details of a busy team start short, and what is not shown is found`, async (browser) => {
        const page = await owned(browser, { width, height: 900, theme }, { json: { success: true } });
        const names = 'Amina Baraka Chege Deng Esther Farah Gathoni Hassan Imani Juma Kamau Lulu Mwangi Njeri Otieno Purity Rehema Salim Tabitha Umar Wanjiru Yusuf Zawadi'.split(' ');
        const people = [PEOPLE[0], ...names.map((name, at) => ({ ...PEOPLE[1], id: 50 + at, name, initials: name[0] }))];
        await page.route(`**/api/rooms/${seed.team_room}/people/**`, (route) => route.fulfill({ json: { people, room: { is_ai: false, shared: true, can_leave: true, name: 'demo-amina, demo-otieno', initials: 'DA', avatar: '' } } }));
        const contacts = names.map((name, at) => ({ id: at + 1, name: `${name} Client`, email: `${name.toLowerCase()}@example.com`, phone: '', room_id: null }));
        const shared = Array.from({ length: 7 }, (_, at) => ({ id: 90 + at, name: `Shared ${at}`, email: '', phone: '0700', room_id: seed.team_room, mine: false }));
        await page.route('**/api/contacts/**', (route) => route.fulfill({ json: { contacts: route.request().url().includes('/search/') ? contacts.filter((one) => one.name.includes(new URL(route.request().url()).searchParams.get('q'))) : contacts } }));
        const long = 'The supplier moved the delivery to the second week, so the stand is built from the parts we have. '.repeat(8);
        const notes = Array.from({ length: 8 }, (_, id) => ({ id, type: 'decision', priority: 'high', content: id ? 'Print 200 flyers' : long }));
        await page.route(`**/api/rooms/${seed.team_room}/context/`, (route) => route.fulfill({ json: { summary: long, active_topics: ['stand'], recent_notes: notes, notes_total: 40, contacts: shared } }));
        await page.route(`**/api/rooms/${seed.team_room}/linked/`, (route) => route.fulfill({ json: { own: false, linked: [], linkable: [] } }));
        await page.reload({ waitUntil: 'load' });
        await page.waitForFunction(() => !document.querySelector('.room-loader-overlay'));
        await page.click('#contextPanelToggle');
        const panel = '#contextPanelContent';
        const picture = async (name) => { if (process.env.HARNESS_SHOTS) await page.screenshot({ path: `${__dirname}/out/busy-${width}-${name}.png` }); };
        const fits = () => page.evaluate((s) => { const el = document.querySelector(s); return el.scrollWidth <= el.clientWidth; }, panel);
        const count = (what) => page.locator(`${panel} ${what}:visible`).count();

        await page.click('#contextTab-people');
        await page.waitForFunction((s) => document.querySelectorAll(`${s} .person-row`).length === 24, panel);
        assert.deepStrictEqual([await count('.person-row'), await count('.search-field'), await page.locator(`${panel} .list-more:visible`).innerText(), await fits()], [4, 0, 'Show all 24', true]);
        assert.ok(await page.evaluate((s) => [...document.querySelectorAll(`${s} .part-people > .pill-btn`)].filter((el) => el.checkVisibility()).at(-1).getBoundingClientRect().bottom <= innerHeight, panel)); // Leave room is in sight
        await picture('people');
        await page.click(`${panel} .list-more:visible`);
        assert.strictEqual(await count('.person-row'), 24);
        await page.fill(`${panel} .search-field:visible input`, 'nje');
        assert.deepStrictEqual(await page.locator(`${panel} .person-row:visible .person-name`).allTextContents(), ['Njeri']);
        await picture('people-found');

        await page.click('#contextTab-notes');
        await page.waitForSelector(`${panel} .note-card`);
        const height = () => page.locator(`${panel} .note-content`).first().evaluate((el) => [el.clientHeight, el.scrollHeight > el.clientHeight + 2]);
        const [short, cut] = await height();
        assert.deepStrictEqual([cut, await count('.long-more'), await page.locator(`${panel} .receipts-hint`).innerText(), await fits()], [true, 1, 'These 8 matter most now. 40 are kept in this room.', true]);
        await picture('notes');
        await page.click(`${panel} .long-more`);
        const [whole, still] = await height();
        assert.ok(whole > short && !still);
        await page.evaluate(() => window.contextPanel.loadContext()); // as it does every 30 seconds
        await page.waitForTimeout(500);
        assert.deepStrictEqual(await height(), [whole, false]);
        assert.strictEqual(await page.evaluate(() => document.activeElement.textContent), 'Show less');

        await page.click('#contextTab-context');
        await page.waitForSelector(`${panel} .contact-item`);
        assert.deepStrictEqual([await count('.contact-item'), await page.locator(`${panel} .list-more:visible`).innerText(), await fits()], [4, 'Show all 30', true]);
        await picture('context');
        await page.focus(`${panel} [data-more-contacts]`);
        await page.keyboard.press('Enter');
        assert.deepStrictEqual([await count('.contact-item'), await page.evaluate(() => document.activeElement.textContent)], [30, 'Show fewer']);
        await page.fill(`${panel} .contact-search`, 'Shared 3');
        await page.waitForFunction((s) => document.querySelectorAll(`${s} .contact-item`).length === 1, panel);
        assert.strictEqual(await page.locator(`${panel} .contact-item-name`).innerText(), 'Shared 3');
    });
}
const inWindow = (page) => page.evaluate(() => {
    const box = document.querySelector('dialog[open]');
    const at = box.getBoundingClientRect();
    return { said: [...box.querySelectorAll('h2, li, .what-stops-after')].map((el) => el.textContent), whole: at.left >= 0 && at.right <= innerWidth && at.bottom <= innerHeight + 1,
        small: [...box.querySelectorAll('button')].filter((el) => el.offsetHeight < 44).length,
        gap: Math.round(box.querySelectorAll('li')[1].getBoundingClientRect().top - box.querySelector('li').getBoundingClientRect().bottom) };
});
const LEAVING = ['Leave this room?', 'Work Kazi is doing for you here stops.', 'Your 1 waiting approval here is cancelled.',
    'Your messages and shared notes stay, with your name.', 'demo-amina becomes the owner.', 'To come back, someone in the room has to add you.'];

for (const width of [390, 1440]) {
    check(`leaving, ${width}px: the menu opens the window, a refusal is said there, and then the page goes on to the chats`, async (browser) => {
        const answer = { status: 409, json: { error: 'You are the last person here.' } };
        const page = await owned(browser, { width, height: 844 }, answer);
        await page.click('#moreMenuButton');
        await page.click('#leaveRoomItem');
        await page.waitForSelector('dialog[open] .pill-btn.is-danger:enabled');
        await still(page, 'dialog[open]');
        assert.deepStrictEqual(await inWindow(page), { said: LEAVING, whole: true, small: 0, gap: 6 });
        await page.keyboard.press('Escape');
        await hasFocus(page, '#moreMenuButton');
        assert.deepStrictEqual(page.did, []);
        await page.click('#moreMenuButton');
        await page.click('#leaveRoomItem');
        await page.click('dialog[open] .pill-btn.is-danger:enabled');
        await page.waitForFunction(() => document.querySelector('dialog[open] .what-stops-problem').textContent === 'You are the last person here.');
        Object.assign(answer, { status: 200, json: { status: 'out' } });
        await Promise.all([page.waitForURL((url) => !url.pathname.includes(`/home/${seed.team_room}/`)), page.click('dialog[open] .pill-btn.is-danger:enabled')]);
        assert.deepStrictEqual(page.did, ['leave', 'leave']);
        if (width < 768) await page.waitForFunction(() => document.body.classList.contains('people-open'));
    });

    check(`removing, ${width}px: the owner has a menu on each person, and the window names the one it was opened for`, async (browser) => {
        const page = await owned(browser, { width, height: 844 }, { json: { status: 'out' } });
        await page.click('#contextPanelToggle');
        await page.click("#contextTab-people");
        assert.strictEqual(await page.locator('.person-more').count(), 2);
        await page.click('.person-more[aria-label="More about demo-otieno"]');
        await page.click('.menu:popover-open .menu-item');
        await page.waitForSelector('dialog[open] .pill-btn.is-danger:enabled');
        await still(page, 'dialog[open]');
        assert.deepStrictEqual(await inWindow(page), { said: ['Remove demo-otieno?', 'demo-otieno can no longer open this room.',
            'Work Kazi is doing for demo-otieno here stops, and 1 waiting approval is cancelled.',
            "demo-otieno's messages and shared notes stay, with demo-otieno's name.", 'Everyone in the room sees that you removed demo-otieno.'], whole: true, small: 0, gap: 6 });
        await page.click('dialog[open] .pill-btn.is-danger');
        await page.waitForFunction(() => !document.querySelector('dialog[open]'));
        assert.deepStrictEqual(page.did, ['DELETE 3/']);
    });
}

check('phone: searching in a chat moves the messages and not the page', async (browser) => {
    const page = await open(browser, TEAM, { width: 390, height: 420 });
    await say(page, 'demo-amina', 'The very last word is pineapple');
    await page.click('#moreMenuButton');
    await page.click('#moreMenu li.only-narrow .menu-item');
    await page.fill('#messageSearchInput', 'pineapple');
    await page.waitForFunction(() => document.querySelector('.search-highlight.active-match'), null, { timeout: 5000 });
    await page.waitForTimeout(700); // a smooth scroll that should not happen has no end to wait for
    assert.deepStrictEqual(await page.evaluate(() => [document.getElementById('chatApp').scrollTop, document.querySelector('.chat-header').getBoundingClientRect().top]), [0, 0]);
});

check('phone: the list of chats is a screen of its own', async (browser) => {
    for (const width of [320, 390, 700]) {
        const page = await open(browser, TEAM, { width, height: 800 });
        await page.click('#menuToggle');
        await still(page, '.people-list');
        const chats = await boxOf(page, '.people-list');
        assert.deepStrictEqual([chats.left, chats.right, chats.top, chats.bottom], [0, width, 0, (await boxOf(page, '#appNav')).top]);
    }
});

check('messages: a line holds about 65 characters at every text size, and a table may be wider', async (browser) => {
    const words = 'The quick brown fox jumps over the lazy dog while the small band plays on and on in the old hall. '.repeat(5);
    const page = await open(browser, TEAM, { width: 1440, height: 900 });
    for (const size of [14, 20]) {
        await page.evaluate((px) => document.documentElement.style.setProperty('--chat-font-size', `${px}px`), size);
        await say(page, 'kazi', words);
        const longest = await page.evaluate(() => {
            const p = [...document.querySelectorAll('.kazi-message p')].pop(), text = p.firstChild, range = document.createRange();
            const lines = {};
            for (let i = 0; i < text.length; i += 1) { range.setStart(text, i); range.setEnd(text, i + 1); const y = Math.round(range.getBoundingClientRect().top); lines[y] = (lines[y] || 0) + 1; }
            return Math.max(...Object.values(lines));
        });
        assert.ok(longest >= 55 && longest <= 75, `${longest} characters in a line at ${size}px`);
    }
    await page.evaluate(() => document.documentElement.style.removeProperty('--chat-font-size'));
    await say(page, 'kazi', `${words}\n\n| ${'A wide heading | '.repeat(6)}\n|${'---|'.repeat(6)}\n| ${'some value here | '.repeat(6)}`);
    const [bubble, text] = await page.evaluate(() => {
        const last = [...document.querySelectorAll('.kazi-message')].pop();
        return [last.offsetWidth, last.querySelector('p').offsetWidth];
    });
    assert.ok(bubble === 640 && text <= 496, `the bubble has ${bubble}px and its text ${text}px`);
});

check('navigation, phone: the dashboard has a bar at the bottom, and nothing of a side menu', async (browser) => {
    const page = await open(browser, DASHBOARD, { width: 390, height: 844 });
    assert.deepStrictEqual(await navOf(page), { at: [0, 390, 0, false], items: ['Home', 'Chats', 'Automations', 'Inbox', 'More'], shadow: 'none', body: 0, sideways: false });
    assert.ok(await page.evaluate(() => { // in one go: the dashboard grows when its numbers come
        window.scrollTo({ top: document.body.scrollHeight, behavior: 'instant' });
        return document.querySelector('.app-main').lastElementChild.getBoundingClientRect().bottom <= document.getElementById('appNav').getBoundingClientRect().top;
    }), 'the bar covers the end of the page');
    await page.click('.nav-more');
    await still(page, '#navMore');
    assert.strictEqual(await onScreenWhole(page, '#navMore'), true);
    await page.keyboard.press('Escape');
    await hasFocus(page, '.nav-more');
    await page.click('[data-nav="chats"]');
    await page.waitForURL(/\/chatbot\/home\/\d+\/$/);
    await still(page, '.people-list');
});

check('navigation, phone: the bar comes with the list of chats, and the row of icons stays whole above it', async (browser) => {
    const page = await open(browser, TEAM, { width: 390, height: 844 });
    assert.strictEqual(await page.isVisible('#appNav'), false);
    await page.click('#menuToggle');
    await page.waitForFunction(() => document.querySelector('.people-list').getBoundingClientRect().left === 0);
    assert.deepStrictEqual((await navOf(page)).items, ['Home', 'Chats', 'Automations', 'Inbox', 'More']);
    assert.deepStrictEqual(await page.evaluate(() => {
        const row = document.querySelector('.listbottom');
        const bar = document.getElementById('appNav').getBoundingClientRect().top;
        return [row.getBoundingClientRect().bottom <= bar, [...row.querySelectorAll('button')].filter((b) => b.getClientRects().length).map((b) => b.title)];
    }), [true, ['My calendar', 'Quick settings', 'Guided tour', 'Usage quotas', 'Theme', 'Log out']]);
    const met = new Set();
    for (let i = 0; i < 40; i += 1) {
        await page.keyboard.press('Tab');
        met.add(await page.evaluate(() => (document.activeElement.closest('.app-nav') ? 'bar' : document.activeElement.closest('.people-list') ? 'list' : 'elsewhere')));
    }
    assert.deepStrictEqual([...met].sort(), ['bar', 'list']);
    await page.click('.nav-more');
    await still(page, '#navMore');
    await page.keyboard.press('Escape');
    await hasFocus(page, '.nav-more');
    assert.strictEqual(await page.isVisible('.people-list'), true);
    await page.click('.nav-more'); // turned on its side and back, the page can still be used
    await still(page, '#navMore');
    await page.setViewportSize({ width: 844, height: 390 });
    await page.waitForFunction(() => !document.body.classList.contains('people-open'));
    await page.setViewportSize({ width: 390, height: 844 });
    await page.click('#menuToggle', { timeout: 3000 });
    await still(page, '.people-list');
    await page.keyboard.press('Escape');
    await hasFocus(page, '#menuToggle');
    assert.strictEqual(await page.isVisible('#appNav'), false);
});

// The tour's cut-out has stopped: the same shape for ten frames.
const glided = (page) => page.evaluate(() => { window.glide = { at: '', still: 0 }; }).then(() => page.waitForFunction(() => {
    const at = document.querySelector('.driver-overlay path')?.getAttribute('d') || '';
    window.glide = { at, still: at === window.glide.at ? window.glide.still + 1 : 0 };
    return window.glide.still >= 10;
}));

check('tour: a phone that is turned keeps its step, on what can be seen there', async (browser) => {
    const page = await open(browser, TEAM, { width: 390, height: 844 });
    await page.click('#menuToggle');
    await page.click('#startTour');
    const on = (step, target) => page.waitForFunction(([n, s]) => document.querySelector('.driver-popover-progress-text')?.textContent.startsWith(`${n} of`)
        && document.querySelector('.driver-active-element')?.matches(s) && document.querySelector('.driver-active-element').getClientRects().length > 0, [step, target]);
    for (let step = 1; step < 5; step += 1) {
        await page.waitForFunction((n) => document.querySelector('.driver-popover-progress-text')?.textContent.startsWith(`${n} of`), step);
        await glided(page);
        await page.click('.driver-popover-next-btn');
    }
    await on(5, '.nav-more');
    await page.setViewportSize({ width: 844, height: 844 });
    await on(5, '[data-nav="reminders"]');
    await page.setViewportSize({ width: 390, height: 844 });
    await on(5, '.nav-more');
});

for (const width of [390, 820, 1440]) {
    check(`tour, ${width}px: every step points at something a person can see, with buttons to tap`, async (browser) => {
        const page = await open(browser, TEAM, { width, height: 844 });
        await page.addStyleTag({ content: '.driver-active * { pointer-events: auto !important; }' }); // or elementsFromPoint cannot see them
        if (width < 768) await page.click('#menuToggle');
        await page.click('#startTour');
        const steps = [];
        const small = new Set(); // the tour's own buttons a finger would miss
        for (let step = 1; step <= 10; step += 1) {
            await page.waitForFunction((n) => document.querySelector('.driver-popover-progress-text')?.textContent.startsWith(`${n} of`)
                && document.querySelector('.driver-popover').style.display !== 'none', step);
            await glided(page);
            steps.push(await page.evaluate(() => {
                const at = document.querySelector('.driver-active-element');
                if (at.id === 'driver-dummy-element') return 'middle';
                const r = at.getBoundingClientRect();
                const top = document.elementsFromPoint(r.left + r.width / 2, r.top + Math.min(r.height / 2, 40)).find((el) => !el.closest('.driver-overlay, .driver-popover'));
                return r.width > 0 && r.left >= 0 && r.right <= innerWidth && r.bottom <= innerHeight + 1 && at.contains(top) ? 'seen' : `hidden: ${at.id || at.className}`;
            }));
            (await page.$$eval('.driver-popover button', (all) => all.filter((one) => one.offsetWidth < 44 || one.offsetHeight < 44)
                .map((one) => `${one.className} ${one.offsetWidth}x${one.offsetHeight}`))).forEach((one) => small.add(one));
            await page.click('.driver-popover-next-btn');
        }
        assert.deepStrictEqual(steps, ['middle', ...Array(8).fill('seen'), 'middle']);
        assert.deepStrictEqual([...small], []);
        await page.waitForFunction(() => !document.querySelector('.driver-popover'));
        if (width < 768) assert.strictEqual(await page.isVisible('.people-list'), false);
    });
}

(async () => {
    const browser = await launchBrowser();
    let failed = 0;
    const run = async ([name, fn]) => {
        const contexts = [];
        const own = { newContext: async (options) => { const c = await browser.newContext(options); contexts.push(c); return c; } };
        try {
            await fn(own);
            console.log(`ok   look, ${name}`);
        } catch (err) {
            failed += 1;
            console.log(`FAIL look, ${name}\n  ${String(err.message).split('\n').slice(0, 24).join('\n  ')}`);
        }
        await Promise.all(contexts.map((c) => c.close()));
    };
    // Each check has its own browser context, so two can run side by side.
    const chosen = CHECKS.filter(([name]) => name.includes(process.env.LOOK_ONLY || ''));
    if (!chosen.length) throw new Error(`no check is called ${process.env.LOOK_ONLY}`);
    const queue = [...chosen];
    const lane = async () => { while (queue.length) await run(queue.shift()); };
    await Promise.all([lane(), lane()]);
    await browser.close();
    console.log(`${chosen.length - failed} passed, ${failed} failed`);
    process.exit(failed ? 1 : 0);
})().catch((err) => { console.error(err); process.exit(1); });
