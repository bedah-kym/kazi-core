// The counts in the navigation (users/app_nav.html). The server draws them; a page that hears news calls show().
(function () {
    'use strict';

    // counts: {chats, inbox, reminders}; one that is left out stays as it is.
    function show(counts) {
        document.querySelectorAll('[data-count]').forEach((badge) => {
            const count = counts[badge.dataset.count];
            if (count === undefined) return;
            badge.textContent = count > 99 ? '99+' : String(count);
            badge.classList.toggle('is-hidden', !(count > 0));
        });
    }

    window.KaziNav = { show };
})();
