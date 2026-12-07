'use strict';
// Shrink-only baseline: baseline.pages[page][viewport][metric] = count.

function entries(pages) {
    const out = [];
    for (const [page, byVp] of Object.entries(pages || {})) {
        for (const [viewport, counts] of Object.entries(byVp)) out.push([page, String(viewport), counts]);
    }
    return out;
}

// Every count, matched or added, must be a nonnegative integer; anything else
// would compare as "unchanged" and let a rise through.
function validateCounts(pages) {
    for (const [page, viewport, counts] of entries(pages)) {
        for (const [metric, n] of Object.entries(counts || {})) {
            if (!Number.isInteger(n) || n < 0) throw new Error(`invalid count ${page}@${viewport} ${metric}: ${JSON.stringify(n)}`);
        }
    }
}

function compareToBaseline(baseline, current) {
    const base = (baseline && baseline.pages) || {};
    validateCounts(base);
    validateCounts(current);
    const rises = [];
    const lowered = [];
    const missing = [];
    const added = [];
    for (const [page, viewport, counts] of entries(base)) {
        const cur = current[page] && current[page][viewport];
        if (!cur) {
            missing.push({ page, viewport });
            continue;
        }
        for (const [metric, was] of Object.entries(counts)) {
            const now = cur[metric];
            if (now === undefined) missing.push({ page, viewport, metric });
            else if (now > was) rises.push({ page, viewport, metric, baseline: was, current: now });
            else if (now < was) lowered.push({ page, viewport, metric, baseline: was, current: now });
        }
        for (const metric of Object.keys(cur)) {
            if (!(metric in counts)) added.push({ page, viewport, metric });
        }
    }
    for (const [page, viewport] of entries(current)) {
        if (!(base[page] && base[page][viewport])) added.push({ page, viewport });
    }
    return { rises, missing, added, lowered };
}

// A new baseline from `current`. Lowers counts and adds new pages or metrics;
// refuses (throws) to raise a count or drop anything the baseline measures.
function updatedBaseline(baseline, current) {
    const diff = compareToBaseline(baseline, current);
    const problems = [
        ...diff.rises.map((r) => `refusing to raise ${r.page}@${r.viewport} ${r.metric} ${r.baseline} -> ${r.current}`),
        ...diff.missing.map((m) => `refusing to drop ${m.page}@${m.viewport}${m.metric ? ` ${m.metric}` : ''}: not measured in this run`),
    ];
    if (problems.length) throw new Error(problems.join('\n'));
    const pages = {};
    for (const [page, viewport, counts] of entries(current)) {
        pages[page] = pages[page] || {};
        pages[page][viewport] = { ...counts };
    }
    return { ...(baseline || {}), pages };
}

module.exports = { compareToBaseline, updatedBaseline };
