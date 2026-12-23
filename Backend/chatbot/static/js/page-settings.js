/* Settings page: scrollspy + platform invite. */
(function () {
    'use strict';

    function initScrollSpy() {
        if (window.location.hash) {
            var target = document.querySelector(window.location.hash);
            if (target) target.scrollIntoView({ behavior: 'smooth' });
        }
        var links = document.querySelectorAll('#settingsNav .nav-link');
        var sections = document.querySelectorAll('.settings-section');
        if (!links.length || !sections.length) return;

        function onScroll() {
            var current = '';
            sections.forEach(function (section) {
                if (window.scrollY >= section.offsetTop - 120) current = section.id;
            });
            links.forEach(function (link) {
                link.classList.toggle('active', link.getAttribute('href') === '#' + current);
            });
        }
        window.addEventListener('scroll', onScroll);
        onScroll();
    }

    /* navigator.clipboard is missing on plain http, which is common on a self-hosted install. */
    function copyText(text) {
        if (navigator.clipboard) return navigator.clipboard.writeText(text);
        var field = document.createElement('textarea');
        field.value = text;
        document.body.appendChild(field);
        field.select();
        var copied = document.execCommand('copy');
        field.remove();
        return copied ? Promise.resolve() : Promise.reject(new Error('copy refused'));
    }

    function initCopyLinks() {
        document.addEventListener('click', function (event) {
            var button = event.target.closest('[data-copy-link]');
            if (!button) return;
            copyText(button.dataset.copyLink).then(function () {
                button.textContent = 'Copied';
            }, function () {
                window.prompt('Copy this link:', button.dataset.copyLink);
            });
        });
    }

    /* No email on this install: the invite is saved, and the person sends the link themselves. */
    function showInviteLink(alertDiv, email, data) {
        alertDiv.textContent = 'Email is not set up on this install, so nothing was sent. Send this link to ' +
            email + ' yourself. It works once, for 7 days. ' + data.remaining + ' remaining.';
        var field = document.createElement('input');
        field.type = 'text';
        field.readOnly = true;
        field.className = 'form-input my-2';
        field.value = data.link;
        field.setAttribute('aria-label', 'Invite link');
        var button = document.createElement('button');
        button.type = 'button';
        button.className = 'app-btn app-btn-primary app-btn-sm';
        button.dataset.copyLink = data.link;
        button.textContent = 'Copy link';
        alertDiv.append(field, button);
    }

    function initInvite() {
        var sendBtn = document.getElementById('sendInviteBtn');
        if (!sendBtn) return;

        sendBtn.addEventListener('click', function () {
            var emailInput = document.getElementById('inviteEmail');
            var alertDiv = document.getElementById('inviteAlert');
            var email = emailInput.value.trim();
            if (!email) return;

            var url = sendBtn.dataset.inviteUrl;
            var csrf = window.AppShell ? window.AppShell.csrfToken() : '';

            sendBtn.disabled = true;
            fetch(url, {
                method: 'POST',
                headers: {
                    'Content-Type': 'application/x-www-form-urlencoded',
                    'X-CSRFToken': csrf
                },
                body: 'email=' + encodeURIComponent(email)
            })
                .then(function (r) { return r.json(); })
                .then(function (data) {
                    alertDiv.classList.remove('d-none', 'alert-danger', 'alert-success');
                    if (data.ok) {
                        alertDiv.classList.add('alert-success');
                        emailInput.value = '';
                        if (data.link) {
                            showInviteLink(alertDiv, email, data);
                            document.getElementById('invitesLeft').textContent = data.remaining + ' of 3 invites remaining';
                        } else {
                            alertDiv.textContent = 'Invite sent to ' + email + '! ' + data.remaining + ' remaining.';
                            setTimeout(function () { window.location.reload(); }, 1500);
                        }
                    } else {
                        alertDiv.classList.add('alert-danger');
                        alertDiv.textContent = data.error;
                    }
                    sendBtn.disabled = data.ok && data.remaining === 0;
                })
                .catch(function () {
                    alertDiv.classList.remove('d-none', 'alert-success');
                    alertDiv.classList.add('alert-danger');
                    alertDiv.textContent = 'Something went wrong. Please try again.';
                    sendBtn.disabled = false;
                });
        });
    }

    function init() {
        initScrollSpy();
        initInvite();
        initCopyLinks();
    }

    if (document.readyState === 'loading') {
        document.addEventListener('DOMContentLoaded', init);
    } else {
        init();
    }
})();
