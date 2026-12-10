// Shared handling for a mid-session 4003 close: stop reconnecting and tell the
// user. Any other close code keeps each client's existing reconnect behaviour.
(function (global) {
    const CLOSE_CODE = 4003;
    const MESSAGE = 'You no longer have access to this room.';

    function handleClose(code, options) {
        if (code !== CLOSE_CODE) return false;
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
                line.textContent = MESSAGE;
                opts.container.appendChild(line);
            }
        }
        return true;
    }

    const api = { CLOSE_CODE: CLOSE_CODE, MESSAGE: MESSAGE, handleClose: handleClose };
    if (typeof module !== 'undefined' && module.exports) module.exports = api;
    global.KaziAccessClose = api;
})(typeof window !== 'undefined' ? window : globalThis);
