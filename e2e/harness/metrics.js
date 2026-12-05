'use strict';

const METRICS = ['overflowRight', 'smallTapTargets', 'smallInputs', 'smallText'];

// Runs inside the page (page.evaluate serialises it), so it must not close over
// anything in this module. Returns, per metric, the offending elements.
//   overflowRight   visible elements cut off by the right edge of the viewport
//                   (they start inside it and end past it) that also stick out
//                   of their own parent, so each source of overflow counts once
//                   and children that only ride along with it do not. Anything
//                   inside a box that scrolls or clips is that box's overflow,
//                   not the page's. Off-canvas elements (wholly past an edge,
//                   or parked within 1 px of it) are not counted.
//   smallTapTargets visible controls narrower or shorter than 44 CSS px.
//   smallInputs     visible typing fields with a computed font-size under 16 px
//                   (iOS zooms the page on focus).
//   smallText       visible elements whose own text is under 12 px.
function collectPageMetrics() {
    const vw = document.documentElement.clientWidth;
    const EPS = 1;
    const TAP = 44;
    const INPUT_PX = 16;
    const TEXT_PX = 12;
    const NON_TYPING = new Set(['checkbox', 'radio', 'range', 'color', 'file', 'submit', 'button',
        'reset', 'image', 'hidden']);
    const CONTROL = 'a[href], button, input, select, textarea, summary, [role="button"], [role="link"], '
        + '[role="checkbox"], [role="radio"], [role="switch"], [role="tab"], [role="menuitem"], '
        + '[tabindex]:not([tabindex="-1"])';

    const styleOf = (el) => getComputedStyle(el);
    const describe = (el) => {
        const r = el.getBoundingClientRect();
        let sel = el.tagName.toLowerCase();
        if (el.id) sel += `#${el.id}`;
        else if (typeof el.className === 'string' && el.className.trim()) {
            sel += `.${el.className.trim().split(/\s+/).slice(0, 3).join('.')}`;
        }
        const text = (el.innerText || el.value || el.getAttribute('aria-label') || '').trim().slice(0, 40);
        return { id: el.id || null, selector: sel, text, x: Math.round(r.left), y: Math.round(r.top),
            w: Math.round(r.width), h: Math.round(r.height), right: Math.round(r.right) };
    };

    const hiddenCache = new Map();
    const isRendered = (el) => {
        if (hiddenCache.has(el)) return hiddenCache.get(el);
        let ok = true;
        if (el.closest('[hidden], [aria-hidden="true"], [inert]')) ok = false;
        else {
            const cs = styleOf(el);
            if (cs.display === 'none' || cs.visibility === 'hidden' || cs.visibility === 'collapse') ok = false;
            else if (el.getClientRects().length === 0) ok = false;
            else {
                const r = el.getBoundingClientRect();
                if (r.width <= 0 || r.height <= 0) ok = false;
                // Wholly past the left or right edge: off-canvas, not visible.
                else if (r.right <= EPS || r.left >= vw - EPS) ok = false;
            }
        }
        hiddenCache.set(el, ok);
        return ok;
    };

    // Content inside an ancestor that scrolls or clips horizontally belongs to
    // that ancestor, which is counted on its own if it is cut off. html and
    // body are not containers here: content they clip is lost to the user.
    const contained = (el) => {
        for (let a = el.parentElement; a && a !== document.body && a !== document.documentElement; a = a.parentElement) {
            if (styleOf(a).overflowX !== 'visible') return true;
        }
        return false;
    };

    const all = Array.from(document.body ? document.body.querySelectorAll('*') : []);
    const skipTags = new Set(['SCRIPT', 'STYLE', 'NOSCRIPT', 'TEMPLATE', 'OPTION', 'OPTGROUP', 'BR', 'WBR']);

    const overflowRight = [];
    for (const el of all) {
        if (skipTags.has(el.tagName) || !isRendered(el)) continue;
        const r = el.getBoundingClientRect();
        if (r.right <= vw + EPS) continue;
        const parent = el.parentElement;
        if (parent && parent !== document.body && r.right <= parent.getBoundingClientRect().right + EPS) continue;
        if (contained(el)) continue;
        overflowRight.push(describe(el));
    }

    const smallTapTargets = [];
    for (const el of document.querySelectorAll(CONTROL)) {
        if (!isRendered(el)) continue;
        const r = el.getBoundingClientRect();
        if (r.width < TAP || r.height < TAP) smallTapTargets.push(describe(el));
    }

    const smallInputs = [];
    for (const el of document.querySelectorAll('input, select, textarea, [contenteditable=""], [contenteditable="true"]')) {
        if (el.tagName === 'INPUT' && NON_TYPING.has((el.type || 'text').toLowerCase())) continue;
        if (!isRendered(el)) continue;
        if (parseFloat(styleOf(el).fontSize) < INPUT_PX) smallInputs.push(describe(el));
    }

    const smallText = [];
    for (const el of all) {
        if (skipTags.has(el.tagName)) continue;
        const ownText = Array.from(el.childNodes).some((n) => n.nodeType === Node.TEXT_NODE && n.textContent.trim());
        if (!ownText || !isRendered(el)) continue;
        if (parseFloat(styleOf(el).fontSize) < TEXT_PX) smallText.push(describe(el));
    }

    return { overflowRight, smallTapTargets, smallInputs, smallText };
}

module.exports = { METRICS, collectPageMetrics };
