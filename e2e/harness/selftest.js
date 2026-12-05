'use strict';
// Self-test for the harness: the metric functions against two fixture pages
// (one with known defects, one clean) and the shrink-only baseline rules.
// Run: node e2e/harness/selftest.js
const assert = require('assert');
const fs = require('fs');
const path = require('path');

const { launchBrowser } = require('./browser');
const { collectPageMetrics } = require('./metrics');
const { compareToBaseline, updatedBaseline } = require('./baseline');
const { parseArgs } = require('./run');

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

const ids = (items) => items.map((item) => item.id).sort();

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
        await check('clean page has zero on every metric', () => {
            assert.deepStrictEqual(
                Object.fromEntries(Object.entries(clean).map(([k, v]) => [k, v.length])),
                { overflowRight: 0, smallTapTargets: 0, smallInputs: 0, smallText: 0 },
            );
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
