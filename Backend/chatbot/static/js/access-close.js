// Shared handling for a final close: 4003 (no access to this room any more) and
// 4001 (the login ended). Stop reconnecting and tell the user, once. Any other
// close code keeps each client's existing reconnect behaviour.
(function (global) {
    const CLOSE_CODE = 4003;
    const MESSAGE = 'You no longer have access to this room.';
    const SIGNED_OUT_CODE = 4001;

    function handleClose(code, options) {
        if (code === SIGNED_OUT_CODE) return endSocket(options, code, writeSignedOut);
        if (code !== CLOSE_CODE) return false;
        return endSocket(options, code, (line) => { line.textContent = MESSAGE; });
    }

    // The link opens the room itself: the server asks for a sign-in first, unless
    // the person has already signed in again in another tab.
    function writeSignedOut(line, doc, room) {
        const link = doc.createElement('a');
        link.href = room ? '/chatbot/home/' + room + '/' : '/accounts/login/';
        link.textContent = 'Sign in';
        line.setAttribute('role', 'alert');
        line.append('You are signed out. ', link, ' to keep chatting.');
    }

    function endSocket(options, code, write) {
        const opts = options || {};
        if (opts.socket && typeof opts.socket.close === 'function') {
            try {
                opts.socket.close();
            } catch (e) { /* already closed */ }
        }
        const doc = opts.document
            || (typeof document !== 'undefined' ? document : null);
        if (doc && opts.container) {
            const room = (/^messages-room-(\d+)$/.exec(opts.container.id || '') || [])[1];
            // Nothing will load any more, and the cover would hide the line.
            if (room && global.hideRoomLoader) global.hideRoomLoader(room);
            const existing = typeof opts.container.querySelector === 'function'
                ? opts.container.querySelector('[data-access-lost="1"]')
                : null;
            // Said once per reason: a later one replaces the line.
            if (!(existing && existing.closeCode === code) && typeof opts.container.appendChild === 'function') {
                const line = existing || doc.createElement('div');
                line.closeCode = code;
                line.className = 'message system-message';
                line.setAttribute('data-access-lost', '1');
                line.textContent = '';
                write(line, doc, room);
                if (!existing) opts.container.appendChild(line);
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
