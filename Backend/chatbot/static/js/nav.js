// The counts in the navigation (users/app_nav.html). The server draws them; a page that hears news calls show(),
// or refresh() when only the server knows what is left.
(function () {
    'use strict';

    let asked = 0;

    // counts: {chats, inbox, reminders, alerts, approvals}; one that is left out stays as it is.
    function show(counts) {
        document.querySelectorAll('[data-count]').forEach((badge) => {
            const count = counts[badge.dataset.count];
            if (count === undefined) return;
            badge.textContent = count > 99 ? '99+' : String(count);
            badge.classList.toggle('is-hidden', !(count > 0));
        });
        const link = document.querySelector('[data-nav="inbox"]');
        if (link && counts.approvals !== undefined) link.href = counts.approvals > 0 ? link.dataset.approvals : link.dataset.alerts;
    }

    // What waits in the Inbox. An approval and its alert are one there, so a page cannot count it by itself.
    function refresh() {
        const mine = ++asked;
        return fetch('/notifications/api/counts/', { credentials: 'same-origin' })
            .then((res) => (res.ok ? res.json() : null))
            .then((now) => {
                if (!now || mine !== asked) return; // a newer question is on its way
                show({ inbox: now.inbox, alerts: now.inbox_alerts, approvals: now.inbox_approvals });
            })
            .catch(() => {});
    }

    window.KaziNav = { show, refresh };
})();
