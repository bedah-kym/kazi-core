/* The one owner of the light/dark theme. Load it in <head> before any
   stylesheet, without defer: it must run before the first paint. */
(function () {
    'use strict';

    var KEY = 'kazi-theme';
    // Older pages saved "light" here on every load, chosen or not, so only a
    // saved "dark" is known to be the user's choice.
    var OLD_KEY = 'theme';
    var root = document.documentElement;
    var system = window.matchMedia ? window.matchMedia('(prefers-color-scheme: dark)') : null;
    var chosen = readChoice();

    function valid(theme) {
        return theme === 'dark' || theme === 'light' ? theme : null;
    }

    function readChoice() {
        try {
            return valid(localStorage.getItem(KEY))
                || (localStorage.getItem(OLD_KEY) === 'dark' ? 'dark' : null);
        } catch (e) {
            return null;
        }
    }

    function get() {
        return root.getAttribute('data-theme') === 'dark' ? 'dark' : 'light';
    }

    function show() {
        root.setAttribute('data-theme', chosen || (system && system.matches ? 'dark' : 'light'));
        root.setAttribute('data-bs-theme', get()); // Bootstrap's own arrows and close buttons
        syncControls();
    }

    function syncControls() {
        var icon = document.querySelector('#darkModeToggle i');
        if (icon) icon.className = get() === 'dark' ? 'fas fa-sun' : 'fas fa-moon';
        // The browser's own bar takes the colour of our top bar.
        var bar = document.querySelector('meta[name="theme-color"]');
        var surface = bar && getComputedStyle(root).getPropertyValue('--surface').trim();
        if (surface) bar.setAttribute('content', surface);
        var picker = document.querySelector('em-emoji-picker');
        if (picker) picker.setAttribute('theme', get());
        document.querySelectorAll('.theme-btn[data-theme-choice]').forEach(function (button) {
            button.setAttribute('aria-pressed', String(button.getAttribute('data-theme-choice') === get()));
        });
    }

    function set(theme) {
        if (!valid(theme)) return;
        chosen = theme;
        try {
            localStorage.setItem(KEY, theme);
        } catch (e) {
            /* storage unavailable: the choice lasts for this page */
        }
        show();
    }

    show();
    if (system && system.addEventListener) system.addEventListener('change', show);
    window.addEventListener('storage', function (event) {
        if (event.key !== KEY && event.key !== null) return;
        chosen = readChoice();
        show();
    });
    document.addEventListener('DOMContentLoaded', syncControls);
    window.addEventListener('load', syncControls); // a page can be ready before its stylesheet is
    document.addEventListener('click', function (event) {
        if (event.target.closest && (event.target.closest('#darkModeToggle') || event.target.closest('[data-theme-toggle]'))) {
            set(get() === 'dark' ? 'light' : 'dark');
        }
    });

    window.KaziTheme = { get: get, set: set };
})();
