/* App shell behaviour: the login token for page scripts, toasts.
   Plain JS, exposes window.AppShell for page scripts. */
(function () {
    'use strict';

    function csrfToken() {
        var cookies = document.cookie.split(';');
        for (var i = 0; i < cookies.length; i++) {
            var c = cookies[i].trim();
            if (c.indexOf('csrftoken=') === 0) {
                return c.substring('csrftoken='.length);
            }
        }
        return '';
    }

    function initToastDismiss() {
        document.querySelectorAll('[data-auto-dismiss]').forEach(function (el) {
            setTimeout(function () {
                el.style.opacity = '0';
                el.style.transform = 'translateY(8px)';
                setTimeout(function () { el.remove(); }, 300);
            }, 3600);
        });
    }

    function init() {
        initToastDismiss();
    }

    window.AppShell = {
        csrfToken: csrfToken
    };

    if (document.readyState === 'loading') {
        document.addEventListener('DOMContentLoaded', init);
    } else {
        init();
    }
})();
