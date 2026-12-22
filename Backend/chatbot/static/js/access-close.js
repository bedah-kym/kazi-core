// Shared handling for a final close: 4003 (no access to this room any more) and
// 4001 (the login ended). Stop reconnecting and tell the user, once. Any other
// close code keeps each client's existing reconnect behaviour.
(function (global) {
    const CLOSE_CODE = 4003;
    const MESSAGE = 'You no longer have access to this room.';
    const SIGNED_OUT_CODE = 4001;

    function handleClose(code, options) {
        if (code === SIGNED_OUT_CODE) return endSocket(options, writeSignedOut);
        if (code !== CLOSE_CODE) return false;
        return endSocket(options, (line) => { line.textContent = MESSAGE; });
    }

    // The sign-in link leads back to the room the line stands in.
    function writeSignedOut(line, doc, container) {
        const room = /^messages-room-(\d+)$/.exec(container.id || '');
        const link = doc.createElement('a');
        link.href = '/accounts/login/' + (room ? '?next=/chatbot/home/' + room[1] + '/' : '');
        link.textContent = 'Sign in';
        line.setAttribute('role', 'alert');
        line.append('You are signed out. ', link, ' to keep chatting.');
    }

    function endSocket(options, write) {
        const opts = options || {};
        if (opts.socket && typeof opts.socket.close === 'function') {
            try {
                opts.socket.close();
            } catch (e) { /* already closed */ }
        }
        const doc = opts.document
            || (typeof document !== 'undefined' ? document : null);
        if (doc && opts.container) {
            const existing = typeof opts.container.querySelector === 'function'
                ? opts.container.querySelector('[data-access-lost="1"]')
                : null;
            if (!existing && typeof opts.container.appendChild === 'function') {
                const line = doc.createElement('div');
                line.className = 'message system-message';
                line.setAttribute('data-access-lost', '1');
                write(line, doc, opts.container);
                opts.container.appendChild(line);
                // Someone reading further up is left where they are.
                if (global.chatScroll && global.chatScroll.isFollowing()) line.scrollIntoView({ block: 'end' });
            }
        }
        return true;
    }

    const api = {
        CLOSE_CODE: CLOSE_CODE, MESSAGE: MESSAGE, SIGNED_OUT_CODE: SIGNED_OUT_CODE, handleClose: handleClose,
    };
    if (typeof module !== 'undefined' && module.exports) module.exports = api;
    global.KaziAccessClose = api;
})(typeof window !== 'undefined' ? window : globalThis);
