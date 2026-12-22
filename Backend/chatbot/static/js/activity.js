// A login lasts an hour from the last time the person did something (#365).
// Opening a page counts, and so does a click, a key or a scroll. What a page does
// by itself (polling, a live reply, a reconnect) does not, so an abandoned tab
// still ends. Told at most every five minutes; the server alone decides.
(function () {
    'use strict';

    const EVERY_MS = 5 * 60 * 1000;
    const RETRY_MS = 30 * 1000;
    let next = 0;

    function active() {
        const now = Date.now();
        // A clock that was set back must not silence the page until it catches up.
        if (now < next && next - now <= EVERY_MS) return;
        next = now + EVERY_MS;
        const token = /(?:^|;\s*)csrftoken=([^;]*)/.exec(document.cookie);
        fetch('/accounts/active/', {
            method: 'POST',
            headers: { 'X-CSRFToken': token ? token[1] : '' },
            credentials: 'same-origin',
        }).then((response) => {
            if (!response.ok) next = now + RETRY_MS;
        }).catch(() => { next = now + RETRY_MS; });
    }

    ['pointerdown', 'keydown', 'wheel'].forEach((name) => {
        window.addEventListener(name, active, { capture: true, passive: true });
    });
    active();
})();
