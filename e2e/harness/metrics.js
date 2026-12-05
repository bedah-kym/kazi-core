'use strict';

const METRICS = ['overflowRight', 'smallTapTargets', 'smallInputs', 'smallText'];

// Runs inside the page (page.evaluate serialises it), so it must not close over
// anything in this module. Returns, per metric, the offending elements.
//   overflowRight   visible elements that end past the right edge of the viewport
//                   and also stick out of their own parent, so each source of
//                   overflow counts once and children that only ride along with
//                   it do not. Content inside a box that scrolls (overflow auto
//                   or scroll) is reachable and belongs to that box; content a
//                   box hides or clips is lost, so it still counts, even when a
//                   box further out scrolls. A fixed box
//                   escapes its ancestors' scrolling. An element wholly past the
//                   edge counts only when it and its ancestors are in normal
//                   flow (no fixed/absolute position, no transform): positioned
//                   or moved panels parked off-canvas are deliberate.
//   smallTapTargets visible controls narrower or shorter than 44 CSS px, except
//                   links inline in a sentence (WCAG's inline exception).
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

    // Painted at all: not display:none, visibility:hidden or [hidden], and larger
    // than the 1x1 px box of a visually hidden (screen-reader-only) element.
    const renderCache = new Map();
    const isRendered = (el) => {
        if (renderCache.has(el)) return renderCache.get(el);
        let ok = true;
        if (el.closest('[hidden]')) ok = false;
        else {
            const cs = styleOf(el);
            if (cs.display === 'none' || cs.visibility === 'hidden' || cs.visibility === 'collapse') ok = false;
            else if (el.getClientRects().length === 0) ok = false;
            else {
                const r = el.getBoundingClientRect();
                if (r.width <= 0 || r.height <= 0 || (r.width <= 1 && r.height <= 1)) ok = false;
            }
        }
        renderCache.set(el, ok);
        return ok;
    };
    // Wholly past the left or right edge, or parked within 1 px of it.
    const offCanvas = (el) => {
        const r = el.getBoundingClientRect();
        return r.right <= EPS || r.left >= vw - EPS;
    };
    const inNormalFlow = (el) => {
        for (let a = el; a && a !== document.body; a = a.parentElement) {
            const cs = styleOf(a);
            if (cs.position === 'fixed' || cs.position === 'absolute' || cs.transform !== 'none') return false;
        }
        return true;
    };
    // Inside an ancestor that scrolls horizontally, below any fixed box between
    // them. html and body are not containers here.
    const contained = (el) => {
        if (styleOf(el).position === 'fixed') return false;
        for (let a = el.parentElement; a && a !== document.body && a !== document.documentElement; a = a.parentElement) {
            const cs = styleOf(a);
            if (cs.overflowX === 'auto' || cs.overflowX === 'scroll') return true;
            // Clipped before any scroller is reached: lost, whatever scrolls further out.
            if (cs.overflowX === 'hidden' || cs.overflowX === 'clip') return false;
            if (cs.position === 'fixed') return false;
        }
        return false;
    };
    const inlineInSentence = (el) => el.tagName === 'A' && styleOf(el).display === 'inline' && el.parentElement
        && Array.from(el.parentElement.childNodes).some((n) => n.nodeType === Node.TEXT_NODE && n.textContent.trim());

    const all = Array.from(document.body ? document.body.querySelectorAll('*') : []);
    const skipTags = new Set(['SCRIPT', 'STYLE', 'NOSCRIPT', 'TEMPLATE', 'OPTION', 'OPTGROUP', 'BR', 'WBR']);

    const overflowRight = [];
    for (const el of all) {
        if (skipTags.has(el.tagName) || !isRendered(el)) continue;
        const r = el.getBoundingClientRect();
        if (r.right <= vw + EPS) continue;
        if (offCanvas(el) && !inNormalFlow(el)) continue;
        const parent = el.parentElement;
        if (parent && parent !== document.body && r.right <= parent.getBoundingClientRect().right + EPS) continue;
        if (contained(el)) continue;
        overflowRight.push(describe(el));
    }

    const smallTapTargets = [];
    for (const el of document.querySelectorAll(CONTROL)) {
        if (!isRendered(el) || offCanvas(el) || el.closest('[inert]') || inlineInSentence(el)) continue;
        const r = el.getBoundingClientRect();
        if (r.width < TAP || r.height < TAP) smallTapTargets.push(describe(el));
    }

    const smallInputs = [];
    for (const el of document.querySelectorAll('input, select, textarea, [contenteditable=""], [contenteditable="true"]')) {
        if (el.tagName === 'INPUT' && NON_TYPING.has((el.type || 'text').toLowerCase())) continue;
        if (!isRendered(el) || offCanvas(el)) continue;
        if (parseFloat(styleOf(el).fontSize) < INPUT_PX) smallInputs.push(describe(el));
    }

    const smallText = [];
    for (const el of all) {
        if (skipTags.has(el.tagName)) continue;
        const ownText = Array.from(el.childNodes).some((n) => n.nodeType === Node.TEXT_NODE && n.textContent.trim());
        if (!ownText || !isRendered(el) || offCanvas(el)) continue;
        if (parseFloat(styleOf(el).fontSize) < TEXT_PX) smallText.push(describe(el));
    }

    return { overflowRight, smallTapTargets, smallInputs, smallText };
}

module.exports = { METRICS, collectPageMetrics };
