// What sits over the page: dialogs, sheets, drawers and menus. The browser's own <dialog> and popover do the
// work; this adds what they leave out. In a page:
//   data-dialog="id"     opens that dialog; data-close closes the one it is in
//   popovertarget="id"   opens the .menu with that id
//   data-fold="id"       shows and hides a list inside a menu
(function () {
    'use strict';

    const GAP = 4;
    const EDGE = 8;
    const openers = new WeakMap(); // dialog -> what gets the focus back
    const drawers = [];
    let shown = []; // the dialogs that were opened, the top one last: the order on the page says nothing about that
    let pressed = null; // the dialog whose backdrop the pointer went down on

    const byId = (id) => document.getElementById(id);
    const all = (selector) => Array.from(document.querySelectorAll(selector));
    const inside = (el, selector) => (el && el.closest ? el.closest(selector) : null);
    const buttonOf = (menu) => document.querySelector(`[popovertarget="${menu.id}"]`);
    const openMenu = () => (document.body.showPopover ? document.querySelector('.menu:popover-open') : null); // an old browser cannot read that name
    const modalDrawer = () => drawers.find((drawer) => drawer.modal);

    function stops(box) {
        return Array.from(box.querySelectorAll('a[href], button, input, select, textarea, summary, iframe, [tabindex]'))
            .filter((el) => !el.disabled && el.tabIndex >= 0 && el.getClientRects().length && getComputedStyle(el).visibility === 'visible');
    }

    // What is inside a menu or a drawer goes away with it: the focus then returns to the button that opened that.
    function home(el) {
        const menu = inside(el, '.menu');
        if (menu) return home(buttonOf(menu));
        const drawer = modalDrawer();
        return drawer && drawer.box.contains(el) ? drawer.button : el;
    }

    // ---------- Dialogs and sheets ----------
    function open(dialog, from) {
        if (!dialog || dialog.open) return;
        openers.set(dialog, home(from || document.activeElement));
        if (modalDrawer() && !modalDrawer().has(dialog)) modalDrawer().close(); // it would keep the dialog out of reach
        dialog.showModal();
        shown = shown.filter((other) => other.open).concat(dialog);
        dialog.dispatchEvent(new CustomEvent('kazi:open'));
    }

    function close(dialog) {
        if (dialog && dialog.open) dialog.close();
    }

    // Is anything over the page, so that a key belongs to it?
    function covers() {
        return Boolean(openMenu() || document.querySelector('dialog[open]') || modalDrawer());
    }

    function closeAll() {
        const menu = openMenu();
        if (menu) menu.hidePopover();
        all('dialog[open]').forEach(close);
    }

    function iconOf(name) {
        const SVG = 'http://www.w3.org/2000/svg';
        const svg = document.createElementNS(SVG, 'svg');
        const use = document.createElementNS(SVG, 'use');
        svg.setAttribute('class', 'icon');
        svg.setAttribute('aria-hidden', 'true');
        use.setAttribute('href', `${window.KAZI_ICONS_URL || ''}#${name}`);
        svg.appendChild(use);
        return svg;
    }

    // The same frame as kit/dialog_head.html, for a dialog a script builds.
    function make(id, title, className, into = document.body) {
        const dialog = document.createElement('dialog');
        const head = document.createElement('div');
        const heading = document.createElement('h2');
        const shut = document.createElement('button');
        const body = document.createElement('div');
        dialog.id = id;
        dialog.className = `dialog ${className || ''}`.trim();
        dialog.setAttribute('aria-labelledby', `${id}-title`);
        head.className = 'dialog-head';
        heading.className = 'dialog-title';
        heading.id = `${id}-title`;
        heading.textContent = title;
        shut.type = 'button';
        shut.className = 'icon-btn';
        shut.setAttribute('data-close', '');
        shut.setAttribute('aria-label', 'Close');
        shut.appendChild(iconOf('x'));
        body.className = 'dialog-body';
        head.appendChild(heading);
        head.appendChild(shut);
        dialog.appendChild(head);
        dialog.appendChild(body);
        into.appendChild(dialog);
        return { dialog, heading, body };
    }

    function onBackdrop(event) {
        if (event.target.localName !== 'dialog') return false;
        const box = event.target.getBoundingClientRect();
        return event.clientX < box.left || event.clientX > box.right || event.clientY < box.top || event.clientY > box.bottom;
    }

    // ---------- Drawers ----------
    // A panel that belongs to the page on a wide screen, and lies over it where `over` (a media query) matches.
    // `beside` stays in reach next to the open panel: a phone's tab bar.
    function drawer(box, { button, backdrop, beside, over, onOpen, onClose }) {
        const small = window.matchMedia(over);
        let shut = [];
        const self = {
            box, button, beside, isOpen: false, modal: false,
            has: (el) => box.contains(el) || Boolean(beside && beside.contains(el)),
            stops: () => stops(box).concat(beside ? stops(beside) : []),
            // plain: the guided tour shows the panel and keeps the focus and the rest of the page.
            open({ plain = false } = {}) {
                if (self.isOpen) return;
                self.isOpen = true;
                self.modal = small.matches && !plain;
                box.classList.add('open');
                button.setAttribute('aria-expanded', 'true');
                if (onOpen) onOpen();
                if (!self.modal) return;
                if (backdrop) backdrop.classList.add('show');
                box.setAttribute('role', 'dialog');
                if (!beside) box.setAttribute('aria-modal', 'true'); // it would hide the bar from a screen reader
                for (let el = box; el && el !== document.body; el = el.parentElement) {
                    shut.push(...Array.from(el.parentElement.children).filter((other) => other !== el && other !== backdrop && other !== beside && !other.inert));
                }
                shut.forEach((el) => { el.inert = true; });
                const [first] = stops(box);
                if (first) first.focus({ preventScroll: true });
            },
            close() {
                if (!self.isOpen) return;
                const had = self.has(document.activeElement) || (self.modal && document.activeElement === document.body);
                if (beside) beside.querySelectorAll('dialog[open]').forEach(close); // it can go away with the panel, and would keep the page shut off
                self.isOpen = false;
                self.modal = false;
                shut.forEach((el) => { el.inert = false; });
                shut = [];
                box.classList.remove('open');
                box.removeAttribute('role');
                box.removeAttribute('aria-modal');
                if (backdrop) backdrop.classList.remove('show');
                button.setAttribute('aria-expanded', 'false');
                if (had) button.focus({ preventScroll: true });
                if (onClose) onClose();
            },
            toggle() { if (self.isOpen) self.close(); else self.open(); },
        };
        button.setAttribute('aria-expanded', 'false');
        button.addEventListener('click', self.toggle);
        if (backdrop) backdrop.addEventListener('click', self.close);
        small.addEventListener('change', self.close); // the same panel is something else at the new width
        drawers.push(self);
        return self;
    }

    // ---------- Menus ----------
    // Under its button, or above when there is more room there. It starts where the button does, and ends
    // with it when there is no room for that; always whole on the screen.
    function place(menu) {
        const button = buttonOf(menu);
        const at = button.getBoundingClientRect();
        const wide = document.documentElement.clientWidth;
        const below = window.innerHeight - at.bottom - GAP - EDGE;
        const above = at.top - GAP - EDGE;
        menu.style.maxHeight = '';
        const cap = parseFloat(getComputedStyle(menu).maxHeight) || Infinity;
        const box = menu.getBoundingClientRect();
        const up = box.height > below && above > below;
        const left = at.left + box.width + EDGE <= wide ? at.left : at.right - box.width;
        menu.style.left = `${Math.max(EDGE, Math.min(left, wide - box.width - EDGE))}px`;
        menu.style.top = up ? 'auto' : `${at.bottom + GAP}px`;
        menu.style.bottom = up ? `${window.innerHeight - at.top + GAP}px` : 'auto';
        menu.style.maxHeight = `${Math.min(cap, up ? above : below)}px`;
    }

    function fold(button, show) {
        button.setAttribute('aria-expanded', String(show));
        byId(button.dataset.fold).hidden = !show;
    }

    const isMenu = (el) => Boolean(el && el.classList && el.classList.contains('menu'));

    document.addEventListener('beforetoggle', ({ target: menu, newState }) => {
        if (!isMenu(menu)) return;
        const opening = newState === 'open';
        buttonOf(menu).setAttribute('aria-expanded', String(opening));
        menu.style.visibility = opening ? 'hidden' : ''; // until it has its place
        if (!opening) menu.querySelectorAll('[data-fold]').forEach((button) => fold(button, false));
    }, true);

    document.addEventListener('toggle', ({ target: menu, newState }) => {
        if (!isMenu(menu)) return;
        if (newState !== 'open') {
            if (document.activeElement === document.body) buttonOf(menu)?.focus({ preventScroll: true });
            return;
        }
        place(menu);
        menu.style.visibility = '';
        const [first] = stops(menu);
        if (first) first.focus({ preventScroll: true });
    }, true);

    function follow() {
        const menu = openMenu();
        if (menu) place(menu);
    }
    window.addEventListener('resize', follow);
    document.addEventListener('scroll', (event) => {
        const menu = openMenu();
        if (menu && event.target.contains(buttonOf(menu))) place(menu);
    }, true);

    // ---------- What all of them share ----------
    document.addEventListener('pointerdown', (event) => { pressed = onBackdrop(event) ? event.target : null; }, true);

    document.addEventListener('click', (event) => {
        if (pressed && event.target === pressed && onBackdrop(event)) { close(pressed); return; }
        const path = event.composedPath(); // a click may have redrawn the list it was in, so its button has no parents left
        const on = (selector) => path.find((el) => el.matches && el.matches(selector));
        const folds = on('[data-fold]');
        if (folds) { fold(folds, folds.getAttribute('aria-expanded') !== 'true'); return; }
        const opens = on('[data-dialog]');
        const menu = on('.menu');
        if (menu && on('a, button') && menu.hidePopover) menu.hidePopover();
        if (opens) open(byId(opens.dataset.dialog), opens);
        else if (on('[data-close]')) close(on('dialog'));
    });

    document.addEventListener('close', ({ target: dialog }) => {
        const from = openers.get(dialog);
        openers.delete(dialog);
        const lost = document.activeElement === document.body || dialog.contains(document.activeElement);
        if (from && from.isConnected && lost) from.focus({ preventScroll: true });
    }, true);

    document.addEventListener('keydown', (event) => {
        if (event.defaultPrevented || event.isComposing) return;
        const menu = openMenu();
        const dialog = shown.filter((one) => one.open).pop();
        const panel = modalDrawer();
        if (event.key === 'Escape' && !menu && !dialog && panel) { // the browser closes the others
            event.preventDefault(); // used: a recording under it must not take the same key as Cancel
            panel.close();
            return;
        }
        const box = menu || dialog;
        if (!box && !panel) return;
        const reach = box ? stops(box) : panel.stops();
        const at = reach.indexOf(document.activeElement);
        const steps = { ArrowDown: at + 1, ArrowUp: at - 1, Home: 0, End: reach.length - 1 };
        let next = null;
        if (event.key === 'Tab') {
            if (at < 0 || at === (event.shiftKey ? 0 : reach.length - 1)) next = event.shiftKey ? reach.length - 1 : 0;
            else if (!box && panel.beside) next = at + (event.shiftKey ? -1 : 1); // the bar is not next to the panel on the page
        } else if (menu && event.key in steps) next = (steps[event.key] + reach.length) % reach.length;
        if (next === null || !reach.length) return;
        event.preventDefault();
        reach[next].focus();
    });

    window.KaziOverlay = { open, close, closeAll, covers, make, drawer, icon: iconOf };
})();
