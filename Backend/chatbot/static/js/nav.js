// The counts in the navigation (users/app_nav.html). The server draws them; a page that hears news calls show().
(function () {
    'use strict';

    // counts: {chats, inbox, reminders, alerts}; one that is left out stays as it is.
    function show(counts) {
        document.querySelectorAll('[data-count]').forEach((badge) => {
            const count = counts[badge.dataset.count];
            if (count === undefined) return;
            badge.textContent = count > 99 ? '99+' : String(count);
            badge.classList.toggle('is-hidden', !(count > 0));
        });
    }

    function add(key, more) {
        const badge = document.querySelector(`[data-count="${key}"]`);
        show({ [key]: (badge ? parseInt(badge.textContent, 10) || 0 : 0) + more });
    }

    // After something on the page was read or dismissed: the server knows what is left.
    function refresh() {
        return fetch('/notifications/api/counts/', { credentials: 'same-origin' })
            .then((res) => (res.ok ? res.json() : null))
            .then((now) => { if (now) show({ chats: now.unread_rooms, reminders: now.pending_reminders, inbox: now.inbox, alerts: now.inbox_alerts }); })
            .catch(() => {});
    }

    window.KaziNav = { show, add, refresh };
})();
