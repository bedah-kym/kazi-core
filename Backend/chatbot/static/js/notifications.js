(() => {
    const unreadBadge = document.getElementById('unreadRoomsBadge');
    const remindersBadge = document.getElementById('pendingRemindersBadge');
    const unreadNotificationsBadge = document.getElementById('unreadNotificationsBadge');
    const totalBadge = document.getElementById('notificationTotalBadge');
    const mobileUnread = document.getElementById('unreadRoomsBadgeMobile');
    const mobileReminders = document.getElementById('pendingRemindersBadgeMobile');
    const menuButton = document.getElementById('notificationMenuButton');
    const notificationList = document.getElementById('notificationList');
    const noNotifications = document.getElementById('noNotifications');

    if (!unreadBadge || !remindersBadge || !totalBadge) {
        return;
    }

    const parseCount = (value) => {
        const parsed = parseInt(value, 10);
        return Number.isFinite(parsed) ? parsed : 0;
    };

    let lastUnread = parseCount(menuButton?.dataset?.unread || unreadBadge.textContent);
    let lastReminders = parseCount(menuButton?.dataset?.reminders || remindersBadge.textContent);
    let lastUnreadNotifications = 0;
    let lastTotal = lastUnread + lastReminders;
    let lastMarkedRoom = null;
    let lastMarkedAt = 0;
    let markTimer = null;
    let countsAsked = 0;
    let alertsHeard = 0;
    let notifSocket = null;
    let reconnectTimer = null;
    let usePolling = false;
    // The login this page was opened with is over. The cookie may already belong to
    // another account, so the bell does nothing more until the page is reloaded.
    let loginOver = false;
    let unreadNotifCount = 0;

    // ------------------------------------------------------------------ //
    //  Badge helpers                                                      //
    // ------------------------------------------------------------------ //

    const updateBadgeVisibility = (el, value) => {
        if (!el) return;
        el.textContent = value;
        if (value > 0) {
            el.classList.remove('is-hidden');
        } else {
            el.classList.add('is-hidden');
        }
    };

    const updateCounts = (unread, reminders) => {
        const total = unread + reminders;
        updateBadgeVisibility(unreadBadge, unread);
        updateBadgeVisibility(remindersBadge, reminders);
        updateBadgeVisibility(totalBadge, total);
        if (mobileUnread) mobileUnread.textContent = unread;
        if (mobileReminders) mobileReminders.textContent = reminders;
        lastTotal = total;
        window.KaziNav?.show({ chats: unread, reminders });
    };

    let inbox = parseCount(document.querySelector('[data-count="inbox"]')?.textContent);
    const showInbox = (count) => {
        inbox = count;
        window.KaziNav?.show({ inbox });
    };

    const updateUnifiedBadge = (count) => {
        alertsHeard += 1;
        unreadNotifCount = count;
        lastUnreadNotifications = count;
        if (unreadNotificationsBadge) unreadNotificationsBadge.textContent = count;
        // Unified count is added to the total badge alongside legacy counts
        const total = lastUnread + lastReminders + count;
        updateBadgeVisibility(totalBadge, total);
    };

    // ------------------------------------------------------------------ //
    //  Sound                                                              //
    // ------------------------------------------------------------------ //

    const playSound = () => {
        try {
            const AudioContextClass = window.AudioContext || window.webkitAudioContext;
            if (!AudioContextClass) return;
            const ctx = new AudioContextClass();
            const oscillator = ctx.createOscillator();
            const gain = ctx.createGain();
            oscillator.type = 'sine';
            oscillator.frequency.value = 880;
            gain.gain.setValueAtTime(0.001, ctx.currentTime);
            gain.gain.exponentialRampToValueAtTime(0.2, ctx.currentTime + 0.02);
            gain.gain.exponentialRampToValueAtTime(0.001, ctx.currentTime + 0.18);
            oscillator.connect(gain);
            gain.connect(ctx.destination);
            oscillator.start();
            oscillator.stop(ctx.currentTime + 0.2);
        } catch (err) {
            // Ignore audio failures
        }
    };

    // ------------------------------------------------------------------ //
    //  CSRF                                                               //
    // ------------------------------------------------------------------ //

    const getCsrfToken = () => {
        if (typeof window.getCookie === 'function') {
            return window.getCookie('csrftoken');
        }
        return null;
    };

    // ------------------------------------------------------------------ //
    //  Notification list rendering                                        //
    // ------------------------------------------------------------------ //

    const escapeHtml = (str) => {
        const div = document.createElement('div');
        div.textContent = str;
        return div.innerHTML.split('"').join('&quot;').split("'").join('&#39;');
    };

    const timeAgo = (isoStr) => {
        try {
            const diff = (Date.now() - new Date(isoStr).getTime()) / 1000;
            if (diff < 60) return 'just now';
            if (diff < 3600) return `${Math.floor(diff / 60)}m ago`;
            if (diff < 86400) return `${Math.floor(diff / 3600)}h ago`;
            return `${Math.floor(diff / 86400)}d ago`;
        } catch {
            return '';
        }
    };

    const severityIcon = (severity) => {
        const map = { success: 'fa-check-circle text-success', warning: 'fa-exclamation-triangle text-warning', error: 'fa-times-circle text-danger' };
        return map[severity] || 'fa-info-circle text-info';
    };

    const renderNotificationItem = (n) => {
        const item = document.createElement('div');
        item.className = `notification-item d-flex align-items-start gap-2 px-3 py-2 border-bottom${n.is_read ? '' : ' bg-light'}`;
        item.dataset.id = n.id;
        item.style.cursor = 'pointer';
        item.innerHTML = `
            <i class="fas ${severityIcon(n.severity)} mt-1" style="font-size: 0.9rem;"></i>
            <div class="flex-grow-1" style="min-width: 0;">
                <div class="fw-semibold text-truncate" style="font-size: 0.85rem;">${escapeHtml(n.title)}</div>
                ${n.body ? `<div class="text-muted text-truncate" style="font-size: 0.8rem;">${escapeHtml(n.body)}</div>` : ''}
                <small class="text-muted">${timeAgo(n.created_at)}</small>
            </div>
            <button class="btn btn-sm btn-link text-muted p-0 ms-1 notif-dismiss" title="Dismiss" style="font-size: 0.75rem;">
                <i class="fas fa-times"></i>
            </button>
        `;

        // Click to mark read
        item.addEventListener('click', (e) => {
            if (e.target.closest('.notif-dismiss')) return;
            const wasUnread = item.classList.contains('bg-light');
            markNotificationRead(n.id);
            if (wasUnread) {
                unreadNotifCount = Math.max(0, unreadNotifCount - 1);
                updateUnifiedBadge(unreadNotifCount);
            }
            item.classList.remove('bg-light');
        });

        // Dismiss button
        item.querySelector('.notif-dismiss').addEventListener('click', (e) => {
            e.stopPropagation();
            const wasUnread = item.classList.contains('bg-light');
            dismissNotification(n.id);
            if (wasUnread) {
                unreadNotifCount = Math.max(0, unreadNotifCount - 1);
                updateUnifiedBadge(unreadNotifCount);
            }
            item.remove();
            checkEmptyState();
        });

        return item;
    };

    const checkEmptyState = () => {
        if (!notificationList) return;
        const items = notificationList.querySelectorAll('.notification-item');
        if (noNotifications) {
            noNotifications.style.display = items.length === 0 ? 'block' : 'none';
        }
    };

    const loadNotificationList = () => {
        if (!notificationList || loginOver) return;
        fetch('/notifications/api/?per_page=20', { credentials: 'same-origin' })
            .then((res) => (res.ok ? res.json() : null))
            .then((data) => {
                if (!data || !data.notifications) return;
                // Clear existing items (keep the empty state placeholder)
                notificationList.querySelectorAll('.notification-item').forEach((el) => el.remove());
                data.notifications.forEach((n) => {
                    notificationList.appendChild(renderNotificationItem(n));
                });
                checkEmptyState();
            })
            .catch(() => {});
    };

    // Load notification list when dropdown opens
    if (menuButton) {
        menuButton.addEventListener('click', () => {
            loadNotificationList();
        });
    }

    // ------------------------------------------------------------------ //
    //  WebSocket connection                                               //
    // ------------------------------------------------------------------ //

    let connected = false;
    const connectNotifSocket = () => {
        try {
            const wsScheme = window.location.protocol === 'https:' ? 'wss' : 'ws';
            const wsUrl = `${wsScheme}://${window.location.host}/ws/notifications/`;
            notifSocket = new WebSocket(wsUrl);

            notifSocket.onopen = () => {
                usePolling = false;
                if (reconnectTimer) {
                    clearTimeout(reconnectTimer);
                    reconnectTimer = null;
                }
            };

            notifSocket.onmessage = (event) => {
                try {
                    const data = JSON.parse(event.data);

                    if (data.type === 'init') {
                        updateUnifiedBadge(data.unread_count);
                        if (connected) fetchCounts({ silent: true }); // back after a break: news may have come meanwhile
                        connected = true;
                    } else if (data.type === 'notification') {
                        // New notification arrived
                        unreadNotifCount++;
                        updateUnifiedBadge(unreadNotifCount);
                        playSound();
                        showInbox(inbox + 1); // an approval and its alert are one

                        // Prepend to dropdown if open
                        if (notificationList) {
                            const item = renderNotificationItem({
                                id: data.id,
                                event_type: data.event_type,
                                severity: data.severity,
                                title: data.title,
                                body: data.body,
                                created_at: data.created_at,
                                is_read: false,
                            });
                            notificationList.prepend(item);
                            checkEmptyState();
                        }
                    } else if (data.type === 'ack') {
                        if (Object.prototype.hasOwnProperty.call(data, 'unread_count')) {
                            updateUnifiedBadge(parseCount(data.unread_count));
                        } else if (data.action === 'mark_all_read') {
                            unreadNotifCount = 0;
                            updateUnifiedBadge(0);
                        }
                        fetchCounts({ silent: true }); // what was read may be the alert of an approval that still waits
                    }
                } catch {
                    // Ignore parse errors
                }
            };

            notifSocket.onclose = (event) => {
                notifSocket = null;
                // 4001: signed out. Neither a new socket nor polling can work until the next sign-in.
                usePolling = event.code !== 4001;
                loginOver = !usePolling;
                if (!usePolling) return;
                reconnectTimer = setTimeout(connectNotifSocket, 5000);
            };

            notifSocket.onerror = () => {
                // onclose will fire after onerror
            };
        } catch {
            usePolling = true;
        }
    };

    // ------------------------------------------------------------------ //
    //  Actions via WebSocket (with REST fallback)                         //
    // ------------------------------------------------------------------ //

    const markNotificationRead = (id) => {
        if (loginOver) return;
        if (notifSocket && notifSocket.readyState === WebSocket.OPEN) {
            notifSocket.send(JSON.stringify({ action: 'mark_read', id }));
        } else {
            const csrf = getCsrfToken();
            fetch(`/notifications/api/${id}/read/`, {
                method: 'POST',
                headers: csrf ? { 'X-CSRFToken': csrf } : {},
                credentials: 'same-origin',
            }).catch(() => {});
        }
    };

    const markAllRead = () => {
        if (loginOver) return;
        if (notifSocket && notifSocket.readyState === WebSocket.OPEN) {
            notifSocket.send(JSON.stringify({ action: 'mark_all_read' }));
        } else {
            const csrf = getCsrfToken();
            fetch('/notifications/api/read-all/', {
                method: 'POST',
                headers: csrf ? { 'X-CSRFToken': csrf } : {},
                credentials: 'same-origin',
            }).catch(() => {});
        }

        // Optimistic UI update
        if (notificationList) {
            notificationList.querySelectorAll('.notification-item.bg-light').forEach((el) => {
                el.classList.remove('bg-light');
            });
        }
        unreadNotifCount = 0;
        updateUnifiedBadge(0);
    };

    const dismissNotification = (id) => {
        if (loginOver) return;
        if (notifSocket && notifSocket.readyState === WebSocket.OPEN) {
            notifSocket.send(JSON.stringify({ action: 'dismiss', id }));
        } else {
            const csrf = getCsrfToken();
            fetch(`/notifications/api/${id}/dismiss/`, {
                method: 'POST',
                headers: csrf ? { 'X-CSRFToken': csrf } : {},
                credentials: 'same-origin',
            }).catch(() => {});
        }
    };

    // ------------------------------------------------------------------ //
    //  Legacy polling (fallback when WebSocket is down)                   //
    // ------------------------------------------------------------------ //

    const fetchCounts = ({ silent = false } = {}) => {
        if (loginOver) return;
        countsAsked += 1;
        const asked = countsAsked;
        const heard = alertsHeard;
        const currentRoom = window.currentRoomId || '';
        fetch(`/notifications/api/counts/?exclude_room_id=${currentRoom}`, {
            credentials: 'same-origin',
        })
            .then((res) => (res.ok ? res.json() : null))
            .then((payload) => {
                if (!payload || asked !== countsAsked) return; // a newer question may be about another room
                const unread = parseCount(payload.unread_rooms);
                const reminders = parseCount(payload.pending_reminders);
                // An alert that came in after the question is not in the answer.
                const unreadNotifications = heard === alertsHeard ? parseCount(payload.unread_notifications) : unreadNotifCount;

                if (!silent && (
                    unread > lastUnread ||
                    reminders > lastReminders ||
                    unreadNotifications > lastUnreadNotifications
                )) {
                    playSound();
                }

                lastUnread = unread;
                lastReminders = reminders;
                lastUnreadNotifications = unreadNotifications;
                updateCounts(unread, reminders);
                if (heard === alertsHeard) showInbox(parseCount(payload.inbox));
                else fetchCounts({ silent: true });
                updateUnifiedBadge(unreadNotifications);
            })
            .catch(() => {});
    };

    const sendRead = (roomId) => {
        if (loginOver) return Promise.resolve();
        const csrfToken = getCsrfToken();
        return fetch(`/chatbot/api/rooms/${roomId}/read/`, {
            method: 'POST',
            headers: csrfToken ? { 'X-CSRFToken': csrfToken } : {},
            credentials: 'same-origin',
        }).catch(() => {});
    };

    // Called for the room on screen.
    const markRoomRead = (roomId) => {
        if (!roomId) return;
        const now = Date.now();
        if (lastMarkedRoom && lastMarkedRoom !== roomId) {
            // What came in while the last room was open was seen there: read first, then count.
            sendRead(lastMarkedRoom).then(() => fetchCounts({ silent: true }));
        }
        if (lastMarkedRoom === roomId && now - lastMarkedAt < 15000) {
            return;
        }
        lastMarkedRoom = roomId;
        lastMarkedAt = now;

        if (markTimer) clearTimeout(markTimer);
        markTimer = setTimeout(() => sendRead(roomId), 400);
    };

    // ------------------------------------------------------------------ //
    //  Initialize                                                         //
    // ------------------------------------------------------------------ //

    updateCounts(lastUnread, lastReminders);
    fetchCounts();

    // Connect notification WebSocket
    connectNotifSocket();

    // Polling runs as fallback — check flag each interval
    setInterval(() => {
        if (usePolling) fetchCounts();
    }, 30000);

    // Public API
    window.notificationCenter = {
        refresh: fetchCounts,
        markRoomRead,
        markAllRead,
    };
})();
