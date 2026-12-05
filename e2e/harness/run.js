'use strict';
// F-01 harness: drives the real templates at four widths, writes screenshots
// and per-page metrics, and compares counts with the shrink-only baseline.
//
//   node e2e/harness/run.js [--check] [--update] [--strict]
//        [--base-url http://127.0.0.1:8765] [--seed e2e/harness/out/seed.json]
//        [--out e2e/harness/out] [--only settings,chat-ai] [--viewports 390,1440]
//
// --check   exit 1 if any count rose above baseline.json, or a baseline entry was not measured
// --update  rewrite baseline.json; refuses to raise any count or drop an entry
// --strict  exit 1 if any count is above the target of 0 (today's known defects fail this)
// Every request to a host other than the local server is aborted and counted.
const fs = require('fs');
const path = require('path');

const { launchBrowser } = require('./browser');
const { METRICS, collectPageMetrics } = require('./metrics');
const { compareToBaseline, updatedBaseline } = require('./baseline');

const VIEWPORTS = [
    { width: 390, height: 844 },
    { width: 820, height: 1180 },
    { width: 1280, height: 800 },
    { width: 1440, height: 900 },
];

// `chat` pages wait for the seeded history to render over the socket.
const PAGES = [
    { name: 'dashboard', path: '/accounts/dashboard/' },
    { name: 'chat-ai', path: (s) => `/chatbot/home/${s.ai_room}/`, chat: true },
    { name: 'chat-team', path: (s) => `/chatbot/home/${s.team_room}/`, chat: true },
    { name: 'settings', path: '/accounts/settings/' },
    { name: 'reminders', path: '/accounts/reminders/' },
    { name: 'personas', path: '/accounts/personas/' },
    { name: 'skills', path: '/accounts/skills/' },
    { name: 'workflows', path: '/workflows/' },
    { name: 'workflows-inbox', path: '/workflows/inbox/' },
    { name: 'travel-plan', path: '/travel/plan/' },
    { name: 'travel-itineraries', path: '/travel/itineraries/' },
    { name: 'payments-wallet', path: '/payments/wallet/' },
    { name: 'payments-transactions', path: '/payments/transactions/' },
    { name: 'notifications', path: '/notifications/' },
    { name: 'login', path: '/accounts/login/', signedOut: true },
    { name: 'register', path: (s) => `/accounts/register/?invite=${encodeURIComponent(s.invite_token)}`, signedOut: true },
];

// Freeze motion and the caret so screenshots of the same page match.
const STILL_CSS = '*, *::before, *::after { animation: none !important; transition: none !important; '
    + 'caret-color: transparent !important; scroll-behavior: auto !important; }';

function parseArgs(argv) {
    const here = __dirname;
    const args = {
        baseUrl: 'http://127.0.0.1:8765',
        seed: path.join(here, 'out', 'seed.json'),
        out: path.join(here, 'out'),
        baseline: path.join(here, 'baseline.json'),
        check: false, update: false, strict: false, only: null, viewports: null,
    };
    for (let i = 0; i < argv.length; i += 1) {
        const a = argv[i];
        const next = () => argv[++i];
        if (a === '--check') args.check = true;
        else if (a === '--update') args.update = true;
        else if (a === '--strict') args.strict = true;
        else if (a === '--base-url') args.baseUrl = next().replace(/\/$/, '');
        else if (a === '--seed') args.seed = next();
        else if (a === '--out') args.out = next();
        else if (a === '--baseline') args.baseline = next();
        else if (a === '--only') args.only = next().split(',');
        else if (a === '--viewports') args.viewports = next().split(',').map(Number);
        else throw new Error(`unknown argument: ${a}`);
    }
    if (args.update && (args.only || args.viewports)) {
        throw new Error('--update needs a full run: drop --only and --viewports');
    }
    return args;
}

async function visit(browser, args, seed, pageDef, viewport) {
    const base = new URL(args.baseUrl);
    const context = await browser.newContext({
        viewport, deviceScaleFactor: 1, reducedMotion: 'reduce', locale: 'en-US', timezoneId: 'Africa/Nairobi',
    });
    if (!pageDef.signedOut) {
        await context.addCookies([{ name: seed.session_cookie, value: seed.session_key, url: args.baseUrl }]);
    }
    const external = [];
    await context.route('**/*', (route) => {
        const url = new URL(route.request().url());
        if (url.host === base.host || url.protocol === 'data:' || url.protocol === 'blob:') return route.continue();
        external.push(url.origin);
        return route.abort('blockedbyclient');
    });
    const page = await context.newPage();
    const errors = [];
    page.on('pageerror', (err) => errors.push(String(err.message).split('\n')[0]));

    const rel = typeof pageDef.path === 'function' ? pageDef.path(seed) : pageDef.path;
    const target = `${args.baseUrl}${rel}`;
    const response = await page.goto(target, { waitUntil: 'load', timeout: 30000 });
    const status = response ? response.status() : 0;
    const finalPath = new URL(page.url()).pathname;
    await page.addStyleTag({ content: STILL_CSS });
    let rendered = null;
    if (pageDef.chat) {
        // Wait on the real condition: the seeded history is on screen.
        rendered = await page.waitForFunction(() => document.querySelectorAll('.message').length >= 3,
            null, { timeout: 15000 }).then(() => true, () => false);
    }
    // Panels fill in from fetches after load; measure once the network is quiet.
    const settled = await page.waitForLoadState('networkidle', { timeout: 15000 }).then(() => true, () => false);
    await page.evaluate(() => document.fonts.ready);
    await page.evaluate(() => new Promise((r) => requestAnimationFrame(() => requestAnimationFrame(r))));

    const found = await page.evaluate(collectPageMetrics);
    const shotDir = path.join(args.out, 'screenshots', String(viewport.width));
    fs.mkdirSync(shotDir, { recursive: true });
    await page.screenshot({ path: path.join(shotDir, `${pageDef.name}.png`), fullPage: true });
    await context.close();

    const problems = [];
    if (status !== 200) problems.push(`HTTP ${status}`);
    if (finalPath !== new URL(target).pathname) problems.push(`redirected to ${finalPath}`);
    if (rendered === false) problems.push('chat history did not render within 15 s');
    if (!settled) problems.push('network did not go quiet within 15 s');
    return {
        page: pageDef.name, viewport: viewport.width, status, finalPath, problems, errors,
        counts: {
            ...Object.fromEntries(METRICS.map((m) => [m, found[m].length])),
            externalRequests: external.length,
        },
        externalOrigins: [...new Set(external)].sort(),
        details: found,
    };
}

function table(results) {
    const cols = [...METRICS, 'externalRequests'];
    const short = { overflowRight: 'overflow', smallTapTargets: 'tap<44', smallInputs: 'input<16', smallText: 'text<12', externalRequests: 'external' };
    const lines = [];
    const widths = [...new Set(results.map((r) => r.viewport))];
    for (const w of widths) {
        lines.push(`\n@${w}px            ${cols.map((c) => short[c].padStart(9)).join('')}`);
        for (const r of results.filter((x) => x.viewport === w)) {
            lines.push(`  ${r.page.padEnd(22)}${cols.map((c) => String(r.counts[c]).padStart(9)).join('')}`
                + `${r.problems.length ? `   !! ${r.problems.join('; ')}` : ''}`);
        }
    }
    return lines.join('\n');
}

async function main() {
    const args = parseArgs(process.argv.slice(2));
    const seed = JSON.parse(fs.readFileSync(args.seed, 'utf8'));
    const pages = PAGES.filter((p) => !args.only || args.only.includes(p.name));
    const viewports = VIEWPORTS.filter((v) => !args.viewports || args.viewports.includes(v.width));
    fs.mkdirSync(args.out, { recursive: true });

    const browser = await launchBrowser();
    const results = [];
    try {
        for (const viewport of viewports) {
            for (const pageDef of pages) results.push(await visit(browser, args, seed, pageDef, viewport));
        }
    } finally {
        await browser.close();
    }

    const current = {};
    for (const r of results) {
        current[r.page] = current[r.page] || {};
        current[r.page][String(r.viewport)] = r.counts;
    }
    fs.writeFileSync(path.join(args.out, 'metrics.json'), `${JSON.stringify(results, null, 2)}\n`);

    console.log('Counts per page (target for every column: 0)');
    console.log(table(results));
    let exit = 0;

    const broken = results.filter((r) => r.problems.length);
    if (broken.length) {
        console.log(`\nFAIL: ${broken.length} page visit(s) did not load as expected (see !! above)`);
        exit = 1;
    }

    const aboveTarget = results.flatMap((r) => Object.entries(r.counts)
        .filter(([, n]) => n > 0).map(([m, n]) => `${r.page}@${r.viewport} ${m}=${n}`));
    console.log(`\nAgainst target 0: ${aboveTarget.length} page/viewport/metric cells above target`);
    if (args.strict && aboveTarget.length) exit = 1;

    const baseline = fs.existsSync(args.baseline) ? JSON.parse(fs.readFileSync(args.baseline, 'utf8')) : null;
    if (args.check) {
        if (!baseline) {
            console.log(`FAIL: no baseline at ${args.baseline}`);
            exit = 1;
        } else {
            const diff = compareToBaseline(baseline, current);
            const scoped = args.only || args.viewports
                ? diff.missing.filter((m) => (!args.only || args.only.includes(m.page))
                    && (!args.viewports || args.viewports.includes(Number(m.viewport))))
                : diff.missing;
            for (const r of diff.rises) console.log(`ROSE  ${r.page}@${r.viewport} ${r.metric}: ${r.baseline} -> ${r.current}`);
            for (const m of scoped) console.log(`MISSING ${m.page}@${m.viewport}${m.metric ? ` ${m.metric}` : ''}`);
            for (const l of diff.lowered) console.log(`lower ${l.page}@${l.viewport} ${l.metric}: ${l.baseline} -> ${l.current} (run --update to lock in)`);
            for (const a of diff.added) console.log(`new   ${a.page}@${a.viewport}${a.metric ? ` ${a.metric}` : ''} (not in baseline)`);
            if (diff.rises.length || scoped.length) exit = 1;
            console.log(diff.rises.length || scoped.length ? 'Baseline check: FAIL' : 'Baseline check: ok (no count rose)');
        }
    }
    if (args.update) {
        const next = updatedBaseline(baseline || { version: 1, metrics: [...METRICS, 'externalRequests'] }, current);
        fs.writeFileSync(args.baseline, `${JSON.stringify(next, null, 2)}\n`);
        console.log(`Baseline written: ${args.baseline}`);
    }
    process.exit(exit);
}

main().catch((err) => {
    console.error(err.message || err);
    process.exit(2);
});
