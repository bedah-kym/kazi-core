// Global variables
// MULTI-ROOM ARCHITECTURE
const activeRooms = {}; // { roomId: { socket, initialized, oldestMsgId, hasMore, isLoadingHistory } }
// Always a string, like the ids switchRoom is given, so the two compare.
window.currentRoomId = typeof roomName !== 'undefined' && roomName !== null ? String(roomName) : null;
window.usernameGlobal = typeof username !== 'undefined' ? username : null;
window.replyToMessageId = null;
const userPresenceMap = new Map();

// Helper function to get current socket
function getCurrentSocket() {
    const room = activeRooms[window.currentRoomId];
    return room ? room.socket : null;
}
window.getCurrentSocket = getCurrentSocket;

const CHAT_SCROLL_ID = 'chat-rooms-container';
const CHAT_NEAR_BOTTOM_PX = 140;
const CHAT_BOTTOM_SLACK_PX = 2;

let chatFollowing = true;
let chatLastScrollTop = null;
let chatRestoreScrollTop = null;
const chatFollowingSubscribers = [];

function getChatScrollContainer() {
    return document.getElementById(CHAT_SCROLL_ID) || document.querySelector('.chat-history');
}

function getChatDistanceFromBottom(scroller) {
    if (!scroller) return 0;
    return scroller.scrollHeight - scroller.scrollTop - scroller.clientHeight;
}

function isChatFollowing() {
    return chatFollowing;
}

function notifyChatFollowing() {
    chatFollowingSubscribers.slice().forEach(function (fn) {
        try {
            fn(chatFollowing);
        } catch (err) {
            console.warn('Follow-state subscriber failed:', err);
        }
    });
}

function setChatFollowing(following) {
    const next = Boolean(following);
    if (next === chatFollowing) return;
    chatFollowing = next;
    notifyChatFollowing();
}

function subscribeChatFollowing(fn) {
    if (typeof fn !== 'function') return function () {};
    chatFollowingSubscribers.push(fn);
    return function () {
        const index = chatFollowingSubscribers.indexOf(fn);
        if (index !== -1) chatFollowingSubscribers.splice(index, 1);
    };
}

function isChatNearBottom(threshold = CHAT_NEAR_BOTTOM_PX) {
    const scroller = getChatScrollContainer();
    if (!scroller) return true;
    if (!chatFollowing) return false;
    return getChatDistanceFromBottom(scroller) < threshold;
}

function handleChatScroll() {
    const scroller = getChatScrollContainer();
    if (!scroller) return;
    const top = scroller.scrollTop;
    if (chatRestoreScrollTop !== null && Math.abs(top - chatRestoreScrollTop) <= 1) {
        chatRestoreScrollTop = null;
        chatLastScrollTop = top;
        return;
    }
    chatRestoreScrollTop = null;
    if (getChatDistanceFromBottom(scroller) <= CHAT_BOTTOM_SLACK_PX) {
        setChatFollowing(true);
    } else if (chatLastScrollTop !== null && top < chatLastScrollTop) {
        setChatFollowing(false);
    }
    chatLastScrollTop = top;
}

function isEditableTarget(target) {
    if (!target || !target.tagName) return false;
    const tag = String(target.tagName).toLowerCase();
    return tag === 'input' || tag === 'textarea' || tag === 'select' || target.isContentEditable === true;
}

function isInsideChatScroller(target, scroller) {
    let node = target;
    while (node) {
        if (node === scroller) return true;
        node = node.parentNode;
    }
    return false;
}

function isInsideNestedVerticalScroller(target, scroller) {
    let node = target;
    while (node && node !== scroller && node !== document.body && node !== document.documentElement) {
        if (node.nodeType === 1) {
            const style = typeof window.getComputedStyle === 'function' ? window.getComputedStyle(node) : null;
            const overflowY = style ? style.overflowY : (node.style && node.style.overflowY);
            if ((overflowY === 'auto' || overflowY === 'scroll' || overflowY === 'overlay') &&
                node.scrollHeight > node.clientHeight) {
                return true;
            }
        }
        node = node.parentNode;
    }
    return false;
}

function requestOlderFromTop(scroller, target) {
    if (!scroller || isInsideNestedVerticalScroller(target, scroller)) return false;
    if (scroller.scrollTop > 0) return false;
    const roomId = window.currentRoomId || (typeof roomName !== 'undefined' ? roomName : null);
    const room = roomId ? activeRooms[roomId] : null;
    if (!room || !room.hasMore || room.isLoadingHistory) return false;
    if (!room.messagesLoaded || room.oldestMsgId === null || room.oldestMsgId === undefined) return false;
    setChatFollowing(false);
    loadOlderMessages(roomId);
    return true;
}

function stopChatFollowingForUpwardInput(target) {
    const scroller = getChatScrollContainer();
    if (!scroller) return;
    if (isInsideNestedVerticalScroller(target, scroller)) return;
    chatRestoreScrollTop = null;
    if (scroller.scrollTop <= 0) {
        requestOlderFromTop(scroller, target);
        return;
    }
    setChatFollowing(false);
}

function isScrollUpKey(event) {
    if (!event) return false;
    if (event.key === 'ArrowUp' || event.key === 'PageUp' || event.key === 'Home') return true;
    return event.key === ' ' && event.shiftKey === true;
}

function handleChatKeydown(event) {
    if (isEditableTarget(event && event.target)) return;
    if (!isScrollUpKey(event)) return;
    const scroller = getChatScrollContainer();
    if (!scroller) return;
    if (!isInsideChatScroller(event && event.target, scroller)) return;
    stopChatFollowingForUpwardInput(event && event.target);
}

function bindChatScrollTracking() {
    const scroller = getChatScrollContainer();
    if (!scroller || scroller._kaziScrollTracking) return;
    scroller._kaziScrollTracking = true;
    scroller.addEventListener('scroll', handleChatScroll, { passive: true });
    scroller.addEventListener('wheel', function (event) {
        if (event && event.deltaY < 0) stopChatFollowingForUpwardInput(event.target || scroller);
    }, { passive: true });
    let touchY = null;
    scroller.addEventListener('touchstart', function (event) {
        const touch = event && event.touches && event.touches[0];
        touchY = touch ? touch.clientY : null;
    }, { passive: true });
    scroller.addEventListener('touchmove', function (event) {
        const touch = event && event.touches && event.touches[0];
        if (touchY !== null && touch && touch.clientY > touchY) {
            stopChatFollowingForUpwardInput(event.target || scroller);
        }
    }, { passive: true });
    // A keyboard, a growing message box or a new column changes its size and not where the reader wants to be.
    if (typeof ResizeObserver === 'function') {
        new ResizeObserver(() => { if (chatFollowing) scrollChatToBottom(); }).observe(scroller);
    }
    scroller.addEventListener('keydown', handleChatKeydown);
    document.addEventListener('keydown', handleChatKeydown, { passive: true });
}

function scrollChatToBottom(roomId) {
    const targetRoom = roomId || window.currentRoomId || (typeof roomName !== 'undefined' ? roomName : null);
    if (targetRoom && window.currentRoomId && String(targetRoom) !== String(window.currentRoomId)) return;
    const scroller = getChatScrollContainer();
    if (scroller) scroller.scrollTop = scroller.scrollHeight;
    if (scroller) chatLastScrollTop = scroller.scrollTop;
}

// An iPhone lays its keyboard over the page and only reports what is left to see: the chat takes that.
// Two fingers make the same number smaller, by the scale it reports, so that is taken out.
function fitChatToView() {
    const view = window.visualViewport;
    const page = document.documentElement;
    const seen = Math.round(view.height * view.scale);
    const covered = page.clientHeight - seen > 1;
    document.getElementById('chatApp').classList.toggle('keyboard-open', covered);
    if (covered) {
        page.style.setProperty('--view-height', `${seen}px`);
        page.style.setProperty('--view-top', `${view.scale > 1.01 ? 0 : view.offsetTop}px`);
    } else {
        page.style.removeProperty('--view-height');
        page.style.removeProperty('--view-top');
    }
}

if (window.visualViewport) {
    window.visualViewport.addEventListener('resize', fitChatToView);
    window.visualViewport.addEventListener('scroll', fitChatToView);
}

function followChatAfterSend() {
    setChatFollowing(true);
    scrollChatToBottom(window.currentRoomId);
}

window.chatScroll = {
    isFollowing: isChatFollowing,
    setFollowing: setChatFollowing,
    subscribe: subscribeChatFollowing,
    bind: bindChatScrollTracking,
    scrollToBottom: scrollChatToBottom,
    isNearBottom: isChatNearBottom,
};
window.isChatNearBottom = isChatNearBottom;

// Initialize when DOM is ready
document.addEventListener('DOMContentLoaded', () => {
    bindChatScrollTracking();
    const initialRoomId = window.currentRoomId || (typeof roomName !== 'undefined' ? roomName : null);
    if (initialRoomId) {
        initRoom(initialRoomId);
    } else {
        console.warn('⚠️ No initial room ID found for initialization');
    }
});

/**
 * Room Loader Management
 */
function showRoomLoader(roomId) {
    const container = document.getElementById(`room-container-${roomId}`);
    if (!container) return;

    // Remove existing if any
    hideRoomLoader(roomId);

    const loader = document.createElement('div');
    loader.className = 'room-loader-overlay';
    loader.id = `loader-room-${roomId}`;
    loader.innerHTML = `
        <div class="room-loader-content">
            <div class="room-loader-spinner"></div>
            <div class="room-loader-text">Loading Room...</div>
        </div>
    `;
    container.appendChild(loader);
}

function hideRoomLoader(roomId) {
    const loader = document.getElementById(`loader-room-${roomId}`);
    if (loader) {
        loader.classList.add('loader-hidden');
        setTimeout(() => loader.remove(), 400);
    }
}
window.showRoomLoader = showRoomLoader;
window.hideRoomLoader = hideRoomLoader;

/**
 * Initialize a room (UI + Socket)
 */
function initRoom(roomId) {
    console.log(`🚀 Initializing room ${roomId}`);

    // 1. Create UI Container if missing
    getOrCreateRoomUI(roomId);

    // 2. Room Switch / Loader Logic
    const roomRecord = activeRooms[roomId];

    if (roomRecord && roomRecord.socket && roomRecord.socket.readyState === WebSocket.OPEN) {
        console.log(`♻️ Room ${roomId} already connected, skipping init`);
        activateRoomUI(roomId);
        // Ensure loader is hidden if it was somehow left over
        hideRoomLoader(roomId);
        // Refresh messages for consistency
        FetchMessages(roomId);
    } else {
        // Show Loader for new/reconnecting rooms
        showRoomLoader(roomId);
        connectToChat(roomId);
        activateRoomUI(roomId);
    }
}

/**
 * Ensure the DOM elements for this room exist
 */
function getOrCreateRoomUI(roomId) {
    const container = document.getElementById('chat-rooms-container');
    let roomDiv = document.getElementById(`room-container-${roomId}`);

    if (!roomDiv) {
        // Create wrapper
        roomDiv = document.createElement('div');
        roomDiv.id = `room-container-${roomId}`;
        roomDiv.className = 'room-view';
        roomDiv.style.display = 'none';

        // Create Message List
        const ul = document.createElement('ul');
        ul.id = `messages-room-${roomId}`;
        ul.className = 'list-unstyled mb-0';

        // Create history loader (shown when loading older messages)
        const historyLoader = document.createElement('div');
        historyLoader.id = `history-loader-${roomId}`;
        historyLoader.className = 'history-loader';
        historyLoader.style.display = 'none';
        historyLoader.innerHTML = '<div class="history-loader-dot"></div><div class="history-loader-dot"></div><div class="history-loader-dot"></div>';

        // Create sentinel for infinite scroll detection
        const sentinel = document.createElement('div');
        sentinel.id = `history-sentinel-${roomId}`;
        sentinel.className = 'history-sentinel';

        // Append to UL so they are part of scroll flow
        // Order: Sentinel -> Loader -> Messages
        ul.appendChild(sentinel);
        ul.appendChild(historyLoader);

        roomDiv.appendChild(ul);
        container.appendChild(roomDiv);

        // Setup infinite scroll observer after DOM is ready
        setTimeout(() => setupHistoryObserver(roomId), 100);
    }
    return roomDiv;
}

/**
 * Switch valid visible room
 */
function activateRoomUI(roomId) {
    if (!roomId) return;

    // Update global state
    window.currentRoomId = roomId;

    // Hide all rooms
    document.querySelectorAll('.room-view').forEach(el => el.style.display = 'none');

    // Show target room
    const target = getOrCreateRoomUI(roomId);
    if (target) target.style.display = 'block';
    window.KaziRooms?.show(roomId);
    window.KaziRooms?.hear(roomId, 'shown', {}); // something may have changed while another chat was open

    const room = activeRooms[roomId];
    if (room) {
        room.scrollGeneration = (room.scrollGeneration || 0) + 1;
    }
    bindChatScrollTracking();
    chatLastScrollTop = null;
    setChatFollowing(true);

    // A room opens at its newest message; the outer history box is the scroller.
    scrollChatToBottom(roomId);

    // Update Context Panel. Until context-panel.js's DOMContentLoaded handler runs,
    // window.contextPanel is the <div id="contextPanel"> element, not the panel.
    if (window.contextPanel && typeof window.contextPanel.updateRoom === 'function') {
        window.contextPanel.updateRoom(roomId);
    }

    if (window.notificationCenter && typeof window.notificationCenter.markRoomRead === 'function') {
        window.notificationCenter.markRoomRead(roomId);
    }
}

function applyVoiceTranscript(data) {
    const row = document.getElementById(`message-${data.message_id}`);
    const msgEl = row ? row.querySelector('.voice-transcript') : null;
    if (msgEl) {
        msgEl.textContent = data.transcript;
        msgEl.style.display = 'block';
        window.markVoiceText?.(msgEl);
    }
}

function reloadRoomMessages(roomId) {
    const room = activeRooms[roomId];
    const messagesList = document.getElementById(`messages-room-${roomId}`);
    const sentinelId = `history-sentinel-${roomId}`;
    const loaderId = `history-loader-${roomId}`;
    if (messagesList) {
        Array.prototype.slice.call(messagesList.childNodes).forEach(function (node) {
            if (node.id !== sentinelId && node.id !== loaderId) {
                messagesList.removeChild(node);
            }
        });
    }
    if (room && room.turnView) {
        room.turnView.clear();
        const turns = (room.turnState && room.turnState.turns) || {};
        room.turnView.hideTurns(Object.keys(turns).filter(function (id) {
            return turns[id] && turns[id].ended;
        }));
    }
    if (room) {
        const historyLoader = document.getElementById(loaderId);
        if (historyLoader) historyLoader.style.display = 'none';
        room.messagesLoaded = false;
        room.oldestMsgId = null;
        room.hasMore = true;
        room.isLoadingHistory = false;
        room.scrollGeneration = (room.scrollGeneration || 0) + 1;
        room.scrollRestoreData = null;
    }
    FetchMessages(roomId);
}

function matchesOlderHistoryRequest(request, data) {
    if (!request || request.kind !== 'older') return false;
    if (request.beforeId === null || request.beforeId === undefined) return false;
    const messages = (data && data.messages) || [];
    return messages.every(function (msg) {
        return msg && msg.id !== null && msg.id !== undefined &&
            Number(msg.id) < Number(request.beforeId);
    });
}

function consumeMessagesRequest(room, data) {
    if (!room || !Array.isArray(room.pendingFetches) || !room.pendingFetches.length) {
        return null;
    }
    const queue = room.pendingFetches;
    let index = 0;
    const front = queue[0];
    if (front && front.kind === 'older' && front.beforeId !== null && front.beforeId !== undefined) {
        const strictIndex = queue.findIndex(function (item) {
            return matchesOlderHistoryRequest(item, data);
        });
        if (strictIndex !== -1) {
            index = strictIndex;
        } else {
            const latestIndex = queue.findIndex(function (item) {
                return item && item.kind === 'latest';
            });
            if (latestIndex !== -1) index = latestIndex;
        }
    }
    return queue.splice(index, 1)[0];
}

function handleFailedFetch(roomId) {
    const room = activeRooms[roomId];
    if (!room || !Array.isArray(room.pendingFetches) || !room.pendingFetches.length) return;
    const request = room.pendingFetches.shift();
    if (!request || request.kind !== 'older') return;
    const restore = room.scrollRestoreData;
    const ownsState = restore && restore.token === request.token;
    if (ownsState) {
        room.isLoadingHistory = false;
        room.scrollRestoreData = null;
        const loader = document.getElementById(`history-loader-${roomId}`);
        if (loader) loader.style.display = 'none';
    } else if (!restore && !room.isLoadingHistory) {
        const loader = document.getElementById(`history-loader-${roomId}`);
        if (loader) loader.style.display = 'none';
    }
}

function handleMessagesFrame(data, roomId, wasNear) {
    const room = activeRooms[roomId];
    const restore = room && room.scrollRestoreData;
    const request = consumeMessagesRequest(room, data);
    if (request?.kind === 'latest') settleAfterReconnect(roomId, data);
    noteNewest(roomId, data.messages || []);
    let isHistoryLoad = Boolean(room && room.isLoadingHistory);
    let staleOlder = false;
    if (request && request.kind === 'older') {
        staleOlder = request.token !== (room.scrollGeneration || 0) ||
            !restore || restore.token !== request.token;
        isHistoryLoad = !staleOlder;
    } else if (request && request.kind === 'latest') {
        isHistoryLoad = false;
    } else if (isHistoryLoad && restore && restore.token !== undefined &&
        restore.token !== (room.scrollGeneration || 0)) {
        staleOlder = true;
        isHistoryLoad = false;
    }
    if (staleOlder && room) {
        const ownsState = !request || (restore && restore.token === request.token);
        if (ownsState) {
            room.isLoadingHistory = false;
            room.scrollRestoreData = null;
            const staleLoader = document.getElementById(`history-loader-${roomId}`);
            if (staleLoader) staleLoader.style.display = 'none';
        }
        return;
    }
    // The newest page again, after a reconnection. When it reaches a message already here, nothing is
    // missing in between, and older messages go on from where they were.
    const place = request && request.kind === 'latest' && room.messagesLoaded &&
        room.oldestMsgId && room.oldestMsgId < data.oldest_id &&
        document.getElementById(`message-${data.oldest_id}`)
        ? { oldestMsgId: room.oldestMsgId, hasMore: room.hasMore } : null;
    const messagesList = document.getElementById(`messages-room-${roomId}`);
    const scroller = getChatScrollContainer();
    const prevScrollHeight = restore ? restore.prevScrollHeight
        : (scroller ? scroller.scrollHeight : 0);
    const prevScrollTop = restore ? restore.prevScrollTop
        : (scroller ? scroller.scrollTop : 0);

    if (isHistoryLoad && messagesList) {
        const historyLoader = document.getElementById(`history-loader-${roomId}`);
        if (historyLoader) historyLoader.style.display = 'none';
        for (let i = 0; i < data.messages.length; i++) {
            createMessage(data.messages[i], roomId, true);
        }
        const restoreCurrent = scroller && String(window.currentRoomId) === String(roomId);
        if (scroller && String(window.currentRoomId) === String(roomId)) {
            scroller.scrollTop = prevScrollTop + (scroller.scrollHeight - prevScrollHeight);
        }
        if (restoreCurrent) {
            chatRestoreScrollTop = scroller.scrollTop;
        }
    } else {
        // Newest first: the first one of a turn from Kazi is what its live row shows.
        const newestOfTurn = {};
        data.messages.forEach((msg) => {
            if (msg && msg.turn_id && isKaziName(msg.member) && !newestOfTurn[msg.turn_id]) {
                newestOfTurn[msg.turn_id] = msg.id;
            }
        });
        for (let i = data.messages.length - 1; i >= 0; i--) {
            const msg = data.messages[i];
            if (msg && msg.turn_id && room && room.turnState) {
                const turn = room.turnState.turns && room.turnState.turns[msg.turn_id];
                // An earlier question that has its own row is not the one that waits now.
                const drawn = document.getElementById(`message-${msg.id}`);
                if (turn && turn.paused && drawn && room.turnView &&
                    drawn !== room.turnView.getTurnElement(msg.turn_id)) continue;
                // The question that waits now is not an earlier one, also when that one never got its id.
                const waitsNow = turn && turn.paused && room.turnView && newestOfTurn[msg.turn_id] === msg.id &&
                    window.KaziTurnView.fitsSavedText(room.turnView.stretch(msg.turn_id, turn), msg.content);
                if (turn && isKaziName(msg.member) && room.turnView && !waitsNow &&
                    !document.getElementById(`message-${msg.id}`) &&
                    String(turn.final_message_id) !== String(msg.id) &&
                    room.turnView.bindEarlierRow(msg.turn_id, msg.id)) continue;
                if (turn && turn.paused && !turn.ended && newestOfTurn[msg.turn_id] === msg.id &&
                    (!room.turnView || room.turnView.shows(msg.turn_id, turn))) {
                    if (room.turnView) room.turnView.setSavedId(msg.turn_id, msg.id);
                    continue;
                } else if (turn && turn.resync_state && turn.ended) {
                    // Drop the live bubble so the reloaded saved reply is the one drawn.
                    if (room.turnView) room.turnView.removeTurn(msg.turn_id);
                    if (room.turnView && turn.final_text !== null && turn.final_text !== undefined) {
                        room.turnView.hideTurns([msg.turn_id]);
                    }
                } else if (turn && turn.ended &&
                    (turn.final_text === null || turn.final_text === undefined)) {
                    if (isSavedReplyOf(room, turn, msg, newestOfTurn)) {
                        room.turnState = room.turnSession.applySavedText(
                            msg.turn_id, msg.content,
                        );
                        if (room.turnView) room.turnView.setSavedId(msg.turn_id, msg.id);
                    }
                }
            }
            const existed = msg && msg.id && document.getElementById(`message-${msg.id}`);
            createMessage(msg, roomId);
            if (!existed && msg && msg.id && room && room.turnView &&
                msg.turn_id && room.turnState) {
                const turn = room.turnState.turns && room.turnState.turns[msg.turn_id];
                const isFinal = turn && (turn.final_message_id === null ||
                    turn.final_message_id === undefined ||
                    String(turn.final_message_id) === String(msg.id));
                if (turn && turn.ended && isFinal && turn.final_text !== null &&
                    turn.final_text !== undefined) {
                    const live = room.turnView.getTurnElement(msg.turn_id);
                    const saved = document.getElementById(`message-${msg.id}`);
                    if (live && saved && live !== saved && live.parentNode && saved.parentNode) {
                        saved.parentNode.insertBefore(live, saved);
                        saved.parentNode.removeChild(saved);
                        live.id = `message-${msg.id}`;
                    }
                }
            }
        }
        if (room && room.turnView) room.turnView.update();
        putInOrder(messagesList, (room && room.turnState && room.turnState.turns) || {});
        const isFirstLoad = !room || !room.messagesLoaded;
        if (isFirstLoad || wasNear) scrollToLastMessage(roomId);
    }

    if (room) {
        room.hasMore = data.has_more !== false;
        if (data.oldest_id) room.oldestMsgId = data.oldest_id;
        if (place) Object.assign(room, place);
        if (!request || request.kind === 'older') {
            room.isLoadingHistory = false;
            room.scrollRestoreData = null;
        }
        room.messagesLoaded = true;
    }

    hideRoomLoader(roomId);
    const historyLoader = document.getElementById(`history-loader-${roomId}`);
    if (historyLoader) historyLoader.style.display = 'none';
}

// The whole name, never a part of it: registration reserves only "kazi", so anyone may be called "kazi-helper".
function isKaziName(name) {
    return String(name || '').toLowerCase() === 'kazi';
}

// Whether a fetched message is the reply of a turn that ended, and not its request or an earlier question.
function isSavedReplyOf(room, turn, msg, newestOfTurn) {
    if (turn.final_message_id !== null && turn.final_message_id !== undefined) {
        return String(turn.final_message_id) === String(msg.id);
    }
    if (newestOfTurn[msg.turn_id] !== msg.id) return false;
    if (!room.turnView) return true;
    const drawn = document.getElementById(`message-${msg.id}`);
    if (drawn && drawn !== room.turnView.getTurnElement(msg.turn_id)) return false;
    return !room.turnView.isSplit(msg.turn_id) ||
        window.KaziTurnView.fitsSavedText(room.turnView.stretch(msg.turn_id, turn), msg.content);
}

// A fetch can bring messages that belong above rows already here: the order is the one a reload shows.
function putInOrder(list, turns) {
    if (!list) return;
    const rows = Array.from(list.childNodes);
    const ranks = new Map();
    const newestRow = {};
    rows.forEach((row) => { if (row.dataset && row.dataset.turnId) newestRow[row.dataset.turnId] = row; });
    let above = 0;
    rows.forEach((row) => {
        const saved = /^message-(\d+)$/.exec(row.id || '');
        const turn = row.dataset && turns[row.dataset.turnId];
        if (saved) {
            above = Math.max(above, Number(saved[1]));
            ranks.set(row, Number(saved[1]));
        } else if (turn && newestRow[row.dataset.turnId] !== row) {
            ranks.set(row, above + 0.5); // an earlier question keeps its place
        } else if (turn && turn.request_message_id) {
            // A reply still being written, or a question not saved yet, will be saved after everything here.
            // One that ended with nothing saved keeps its place, below the message it answers.
            ranks.set(row, turn.started && !turn.ended ? Infinity : Math.max(above, Number(turn.request_message_id)) + 0.5);
        }
    });
    const passed = [];
    let moved = false;
    rows.forEach((row) => {
        if (!ranks.has(row)) return;
        const next = passed.find((other) => ranks.get(other) > ranks.get(row));
        if (!next) {
            passed.push(row);
            return;
        }
        list.insertBefore(row, next);
        passed.splice(passed.indexOf(next), 0, row);
        moved = true;
    });
    if (moved) placeDayLabels(list);
}

// Moved rows leave their day label behind: each day's label goes back above its first message.
function placeDayLabels(list) {
    const isLabel = (row) => Boolean(row.classList && row.classList.contains('date-separator'));
    const rows = Array.from(list.childNodes).filter((row) => isLabel(row) || (row.tagName === 'LI' && row.dataset.timestamp));
    const startsWithLabel = rows.length > 0 && isLabel(rows[0]);
    let last = null;
    rows.forEach((row) => {
        if (isLabel(row)) {
            list.removeChild(row);
            return;
        }
        const day = getMessageDate(parseInt(row.dataset.timestamp, 10));
        if (last ? day.getTime() !== last.getTime() : startsWithLabel) list.insertBefore(createDateSeparator(day), row);
        last = day;
    });
}

function handleMessageCreated(data, roomId, wasNear) {
    if (!data || !data.message) return;
    const owned = data.message.member === (window.usernameGlobal || username);
    if (notSavedYet.delete(data.client_id)) cannotBeOlderThan(roomId, data.message.id);
    noteNewest(roomId, [data.message]);
    createMessage(data.message, roomId);
    if (data.message.spoken_url) { // made while the reply is still being written: it stands above it, as after a reload
        const room = activeRooms[roomId];
        putInOrder(document.getElementById(`messages-room-${roomId}`), (room && room.turnState && room.turnState.turns) || {});
    }
    if (!owned && isKaziName(data.message.member) && !data.message.about && window.kaziAssistant) {
        window.kaziAssistant.hideAIThinking();
    }
    if (owned && window.kaziAssistant) {
        window.kaziAssistant.checkForTrigger({
            command: 'new_message', message: data.message,
        });
    }
    if (wasNear) scrollChatToBottom(roomId);
    window.voiceCheck?.answered(roomId, data.message);
}

function handleV2SavedMessage(data, roomId, wasNear) {
    const message = data && data.message;
    if (!message) return;
    const room = activeRooms[roomId];
    if (message.turn_continues === true) {
        // "Autopilot armed" comes only as this message, between the answer and the rest of the turn.
        // A turn that is running shows its own notices.
        const live = (room && room.turnState && room.turnState.turns) || {};
        const open = Object.keys(live).filter((id) => !live[id].ended);
        if (open.some((id) => live[id].paused) || !open.some((id) => live[id].started)) {
            createMessage(message, roomId);
            if (wasNear) scrollChatToBottom(roomId);
        }
        return;
    }
    if (!room || !room.turnSession || !window.KaziTurnView) {
        createMessage(message, roomId);
        if (wasNear) scrollChatToBottom(roomId);
        return;
    }
    const state = room.turnSession.getState();
    const turns = state.turns || {};
    const turnId = window.KaziTurnView.matchSavedTurn(
        state, message, room.turnView && room.turnView.stretch,
    );
    if (!turnId) {
        const waiting = Object.keys(turns).filter((id) => turns[id].paused && !turns[id].ended);
        const asked = waiting.find((id) => room.turnView &&
            window.KaziTurnView.fitsSavedText(room.turnView.stretch(id, turns[id]), message.content));
        if (asked) {
            room.turnView.setSavedId(asked, message.id);
            return;
        }
        // A reply that runs beside a waiting question brings its own id when it ends.
        if (Object.keys(turns).some((id) => !turns[id].paused && !turns[id].ended && turns[id].started)) return;
        const unnamed = waiting.find((id) => !room.turnView || !room.turnView.hasSavedId(id));
        if (unnamed) {
            if (room.turnView) room.turnView.setSavedId(unnamed, message.id);
            return;
        }
    }
    if (turnId && turns[turnId]) {
        room.turnState = room.turnSession.applySavedText(turnId, message.content);
        if (room.turnView) {
            room.turnView.setSavedId(turnId, message.id);
            room.turnView.update();
        }
        addMessageActionsToTurn(
            room, turnId, message.id, message.content,
            message.status === 'failed' || message.error === true,
        );
        if (wasNear) scrollChatToBottom(roomId);
        return;
    }
    if (message.id && document.getElementById(`message-${message.id}`)) return;
    createMessage(message, roomId);
    if (wasNear) scrollChatToBottom(roomId);
}

function addMessageActionsToTurn(room, turnId, messageId, content, isFailed) {
    if (!room || !room.turnView || !window.messageActions ||
        typeof window.messageActions.addDropdownToMessage !== 'function' ||
        messageId === null || messageId === undefined) {
        return;
    }
    const live = room.turnView.getTurnElement(turnId);
    const bubble = live ? live.querySelector('.kazi-message') : null;
    if (!bubble || bubble.querySelector('.message-actions-dropdown')) return;
    window.messageActions.addDropdownToMessage(
        bubble, messageId, content, true, Boolean(isFailed), room.id,
    );
}

function tellActivity(roomId) {
    // Until its own script has run, window.contextPanel is the element of that id.
    if (typeof window.contextPanel?.activityChanged === 'function') window.contextPanel.activityChanged(roomId);
}

function handleV2Frame(data, roomId) {
    const room = activeRooms[roomId];
    if (!room) return;
    const wasNear = isChatNearBottom();
    const type = data && data.type;
    const result = room.turnSession.feed(data);
    room.turnState = room.turnSession.getState();
    if (type === 'session.ready') {
        room.namesMessages = data.protocol === 2; // a v1 answer never says which message it is about
        if (room.awaitingReconnect) {
            room.awaitingReconnect = false;
            FetchMessages(roomId);
            tellActivity(roomId); // what ended meanwhile may never be sent again
        }
        return;
    }
    if (type === 'messages') { handleMessagesFrame(data, roomId, wasNear); return; }
    if (type === 'message.created') { handleMessageCreated(data, roomId, wasNear); return; }
    if (type === 'ai_message_saved') { handleV2SavedMessage(data, roomId, wasNear); return; }
    if (type === 'presence_snapshot' || type === 'presence') {
        handlePresenceUpdate(Object.assign({ command: type }, data));
        return;
    }
    if (type === 'typing') return; // js/rooms/typing-sign.js
    if (type === 'user_quotas') {
        if (typeof updateQuotaUI === 'function') updateQuotaUI(data.quotas);
        return;
    }
    if (type === 'ai_voice_ready') {
        if (window.kaziAssistant) {
            window.kaziAssistant.handleMessage(Object.assign({ command: 'ai_voice_ready' }, data));
        }
        return;
    }
    if (type === 'voice_transcription_ready') { applyVoiceTranscript(data); return; }
    if (type === 'error') {
        if (data.code === 'fetch_failed') handleFailedFetch(roomId);
        console.error('Error from server:', data.message || data.code, data.code);
        if (data.client_id) answerNotSaved(roomId, data);
        else if (data.code !== 'fetch_failed' && !data.turn_id) window.voiceCheck?.refused(roomId, data.message);
        if (window.kaziAssistant) window.kaziAssistant.hideAIThinking();
        if (result && result.dropTurn && room.turnView) {
            room.turnView.removeTurn(result.dropTurn);
        }
        return;
    }
    if (type === 'turn.resync') {
        tellActivity(roomId);
        if (room.turnView) room.turnView.removeTurn(data.turn_id);
        return;
    }
    if (/^(tool\.result|approval\.(requested|resolved)|turn\.(completed|failed|cancelled|superseded|expired|paused))$/.test(type)) {
        tellActivity(roomId);
    }
    if (type !== 'turn.queued') {
        const turns = (room.turnState && room.turnState.turns) || {};
        const awaiting = Object.keys(turns).find(function (id) {
            const turn = turns[id];
            return turn && turn.awaiting_reload &&
                turn.final_message_id !== null &&
                turn.final_message_id !== undefined &&
                !room.reloadingTurns[id];
        });
        if (awaiting) {
            room.reloadingTurns[awaiting] = true;
            reloadRoomMessages(roomId);
            return;
        }
    }
    if (room.turnView) room.turnView.update();
    if (type === 'tool.result' && room.turnView) room.turnView.settle(data.turn_id, data.settled);
    if (typeof type === 'string' && type.indexOf('turn.') === 0 &&
        (type === 'turn.completed' || type === 'turn.failed' ||
         type === 'turn.cancelled' || type === 'turn.superseded' ||
         type === 'turn.expired')) {
        const turns = (room.turnState && room.turnState.turns) || {};
        Object.keys(turns).forEach(function (turnId) {
            const turn = turns[turnId];
            if (!turn || !turn.terminal) return;
            if (turn.terminal.final_message_id !== null &&
                turn.terminal.final_message_id !== undefined &&
                typeof turn.final_text === 'string') {
                addMessageActionsToTurn(
                    room, turnId, turn.terminal.final_message_id,
                    // No Retry for a turn that is partly done: it could send something a second time.
                    turn.final_text, turn.terminal.type === 'turn.failed' && !window.KaziTurnView.isPartlyDone(turn),
                );
            }
        });
    }
    if (window.kaziAssistant && typeof type === 'string' &&
        type !== 'turn.queued' && type.indexOf('turn.') === 0) {
        window.kaziAssistant.hideAIThinking();
    }
    if (wasNear && !(result && result.action === 'reload')) {
        scrollChatToBottom(roomId);
    }
}

function connectToChat(roomId) {
    if (activeRooms[roomId] && activeRooms[roomId].socket) {
        console.log(`Checking connection for ${roomId}: ${activeRooms[roomId].socket.readyState}`);
        if (activeRooms[roomId].socket.readyState === WebSocket.OPEN) return;
    }

    console.log(`🔌 Connecting socket for room ${roomId}...`);
    const protocol = window.location.protocol === 'https:' ? 'wss://' : 'ws://';
    const socketUrl = protocol + window.location.host + '/ws/chat/' + roomId + '/';
    const socket = new ReconnectingWebSocket(socketUrl, ['kazi.v2', 'kazi.v1']);
    const originalSend = socket.send.bind(socket);
    socket.send = function (payload) {
        const result = originalSend(payload);
        if (roomId !== window.currentRoomId) return result; // a late upload must not scroll another room
        try {
            const sent = JSON.parse(payload);
            if (sent && sent.command === 'new_message') followChatAfterSend();
        } catch (err) {
            // non-JSON payloads still go through unchanged
        }
        return result;
    };
    const roomRecord = {
        id: roomId,
        socket: socket,
        initialized: false,
        awaitingReconnect: false,
        oldestMsgId: null,
        hasMore: true,
        isLoadingHistory: false,
        messagesLoaded: false,
        pendingFetches: [],
        turnState: null,
        turnView: null,
        turnSession: null,
        reloadingTurns: {},
        olderWanted: false,
    };
    activeRooms[roomId] = roomRecord;
    if (window.KaziTurns && window.KaziTurnView) {
        roomRecord.turnState = window.KaziTurns.emptyState();
        roomRecord.turnView = window.KaziTurnView.createTurnView({
            getList: () => document.getElementById(`messages-room-${roomId}`),
            getState: () => roomRecord.turnState,
        });
        roomRecord.turnSession = window.KaziTurnView.createTurnSession({
            store: window.KaziTurns,
            send: (payload) => {
                if (socket.readyState === WebSocket.OPEN) {
                    socket.send(JSON.stringify(payload));
                }
            },
            reload: () => reloadRoomMessages(roomId),
        });
    }

    window.KaziRooms?.open(roomId, {
        view: getOrCreateRoomUI(roomId),
        face: (shown) => roomFaceChanged(roomId, shown),
        left: (onScreen) => {
            if (onScreen) window.location.assign('/chatbot/redirect/#chats');
            else document.getElementById(`room-li-${roomId}`)?.remove();
        },
        ended: () => { // its window to leave went with it
            const row = document.getElementById(`room-li-${roomId}`);
            if (row) row.dataset.leave = 'false';
            if (row?.classList.contains('active')) document.getElementById('leaveRoomItem').hidden = true;
        },
        name: () => document.querySelector(`#room-li-${roomId} .room-name`)?.textContent || 'Another chat',
        send: (frame) => {
            const line = activeRooms[roomId].socket; // a later connection may have taken this one's place
            return line.readyState === WebSocket.OPEN && line.send(JSON.stringify({ from: window.usernameGlobal, ...frame })) !== false;
        },
    });

    // Initialize chat connection
    socket.onopen = function () {
        console.log('✅ WebSocket connection established for room ' + roomId);
        roomRecord.pendingFetches = [];
        if (!roomRecord.initialized) {
            roomRecord.initialized = true;
            FetchMessages(roomId);
        } else {
            roomRecord.awaitingReconnect = true;
        }
        const olderWanted = roomRecord.olderWanted;
        roomRecord.olderWanted = false;
        if (olderWanted && roomId === window.currentRoomId) loadOlderMessages(roomId);
    };

    socket.onclose = function (e) {
        roomRecord.pendingFetches = [];
        notSavedYet.forEach((sent) => { if (sent.room === String(roomId)) sent.unheard = true; });
        roomRecord.isLoadingHistory = false;
        roomRecord.scrollRestoreData = null;
        if (roomRecord.turnSession) {
            roomRecord.turnState = roomRecord.turnSession.disconnect();
        }
        if (window.KaziAccessClose && window.KaziAccessClose.handleClose(e.code, {
            socket: socket,
            container: document.getElementById(`messages-room-${roomId}`),
            document: document,
        })) {
            if (activeRooms[roomId] === roomRecord) window.KaziRooms?.close(roomId); // else another line has the room now
            return;
        }
        console.error(`❌ Chat socket closed for room ${roomId}`);
    };

    // WebSocket message handling
    socket.onmessage = function (e) {
        const data = JSON.parse(e.data);
        const rId = roomId;
        const room = activeRooms[rId];
        // A room that was opened again while offline has two lines for a while. Its parts hear one.
        if (room === roomRecord) window.KaziRooms?.hear(rId, data.v === 2 ? data.type : data.command, data);
        if (data && data.v === 2 && room && room.turnSession) {
            handleV2Frame(data, rId);
            return;
        }

        if (data.command === 'presence_snapshot' || data.command === 'presence') {
            handlePresenceUpdate(data);
            return;
        }
        if (data.command === 'messages') {
            handleMessagesFrame(data, rId, isChatNearBottom());
            return;
        }
        if (data.command === 'new_message') {
            handleMessageCreated({ message: data.message }, rId, isChatNearBottom());
            return;
        }
        if (data.command === 'ai_message_saved' && data.message?.about) { // who came or went: not a reply of Kazi
            handleMessageCreated({ message: data.message }, rId, isChatNearBottom());
            return;
        }
        // AI Integration
        if (data.command === 'ai_stream' || data.command === 'ai_message_saved' || data.command === 'ai_voice_ready' || data.command === 'orchestration_step') {
            if (window.kaziAssistant) {
                window.kaziAssistant.handleMessage(data);
            }
            return;
        }
        if (data.command === 'voice_transcription_ready') {
            const msgEl = document.querySelector(`#message-${data.message_id} .voice-transcript`);
            if (msgEl) {
                msgEl.textContent = data.transcript;
                msgEl.style.display = 'block';
                window.markVoiceText?.(msgEl);
            }
            return;
        }
        if (data.command === 'user_quotas') {
            if (typeof updateQuotaUI === 'function') {
                updateQuotaUI(data.quotas);
            }
            return;
        }
        if (data.command === 'error') {
            if (data.code === 'fetch_failed') handleFailedFetch(rId);
            console.error('Error from server:', data.message);
            return;
        }
    };
}

// The header, the hint in the text box and what the menu offers, from the room's row in the list.
function showInHeader(roomId, name) {
    document.querySelector('.chat-header h6').textContent = name;
    const rowAvatar = document.querySelector(`#room-li-${roomId} .avatar`);
    const headerAvatar = document.getElementById('headerAvatar');
    if (rowAvatar && headerAvatar) {
        headerAvatar.replaceChildren(...Array.from(rowAvatar.childNodes, (node) => node.cloneNode(true)));
    }
    const row = document.getElementById(`room-li-${roomId}`);
    if (row) {
        document.querySelector('.chat-list [aria-current]')?.removeAttribute('aria-current');
        row.querySelector('.room-row').setAttribute('aria-current', 'page');
        window.isAiOnlyRoom = row.dataset.ai === 'true';
        document.body.classList.toggle('ai-only-room', window.isAiOnlyRoom);
        document.body.classList.toggle('had-people', row.dataset.shared === 'true');
        const leave = document.getElementById('leaveRoomItem');
        leave.hidden = row.dataset.leave !== 'true';
        leave.dataset.dialog = `leave-${roomId}`;
        document.getElementById('chat-message-input').placeholder = window.isAiOnlyRoom ? 'Message Kazi' : 'Message or @kazi';
        // The last room's presence says nothing about this one.
        window.otherUser = row.dataset.peer;
        document.getElementById('header-presence').classList.remove('online', 'offline');
        document.getElementById('header-lastseen').textContent = row.querySelector('.room-kind').textContent;
        const known = userPresenceMap.get(window.otherUser);
        if (known) updateHeaderPresence(window.otherUser, known.status, known.lastSeen);
    }
}

// Someone came or went: the room's row, and the header while it is on screen, show what the server says now.
function roomFaceChanged(roomId, shown) {
    const row = document.getElementById(`room-li-${roomId}`);
    if (!row) return;
    const now = { ai: String(shown.is_ai), shared: String(shown.shared), leave: String(shown.can_leave), peer: shown.peer };
    const name = row.querySelector('.room-name');
    const kind = row.querySelector('.room-kind');
    const face = row.querySelector('.avatar');
    const pictured = face.querySelector('img')?.getAttribute('src') || face.textContent.trim();
    if (kind.textContent === shown.kind && row.dataset.name === shown.name && pictured === (shown.avatar || shown.initials)
        && Object.keys(now).every((key) => row.dataset[key] === now[key])) return;
    Object.assign(row.dataset, now, { name: shown.name });
    name.textContent = shown.name;
    delete name.dataset.originalName; // what the search box put aside
    kind.textContent = shown.kind;
    const dot = row.querySelector('.sidebar-dot');
    if (dot.getAttribute('data-user') !== shown.peer) { // it told about someone else
        const online = userPresenceMap.get(shown.peer)?.status === 'online';
        dot.setAttribute('data-user', shown.peer);
        dot.classList.toggle('online', online);
        dot.classList.toggle('offline', !online);
    }
    row.querySelector('.room-row').onclick = (event) => switchRoom(event, String(roomId), shown.name);
    const picture = document.createElement('img');
    picture.setAttribute('src', shown.avatar);
    picture.alt = '';
    face.replaceChildren(shown.avatar ? picture : shown.initials);
    if (row.classList.contains('active')) showInHeader(roomId, shown.name);
    if (typeof window.contextPanel?.peopleChanged === 'function') window.contextPanel.peopleChanged(roomId);
}

/**
 * Switch Room Function (SPA Style + Concurrency)
 */
function switchRoom(event, roomId, roomDisplayName, fromHistory = false) {
    event.preventDefault();
    console.log(`🔄 Switching to room ${roomId} (${roomDisplayName})`);

    if (currentRoomId === roomId) return;

    // 1. Update UI Sidebar State
    document.querySelectorAll('.chat-list li').forEach(li => li.classList.remove('active'));
    document.getElementById(`room-li-${roomId}`)?.classList.add('active');

    showInHeader(roomId, roomDisplayName);

    // 2. Update URL (without reload). After Back or Forward it already names this room.
    if (!fromHistory) window.history.pushState(null, '', `/chatbot/home/${roomId}/`);

    // 3. Multi-Room Switch
    lendTheBox(String(window.currentRoomId), String(roomId));
    window.currentRoomId = roomId;
    document.getElementById('exportChatLink').setAttribute('href', `/chatbot/rooms/${roomId}/export/`);
    // The model picker, the meeting button, the search and the invite form follow the room through this.
    document.dispatchEvent(new CustomEvent('kazi:room-changed', { detail: { roomId } }));
    initRoom(roomId);
}

// Every dialog acts on the room on screen, so none may stay open while Back changes it.
function closeDialogs() {
    window.KaziOverlay.closeAll();
    window.messageActions?.closeUploadModal();
}

// Back and Forward show the room in the address
window.addEventListener('popstate', function (event) {
    const [, roomId] = window.location.pathname.match(/^\/chatbot\/home\/(\d+)\/$/) || [];
    if (!roomId || roomId === window.currentRoomId) return;
    const name = document.querySelector(`#room-li-${roomId} .room-name`);
    if (!name) return window.location.reload();
    closeDialogs();
    switchRoom(event, roomId, name.textContent, true);
});

// On a phone the list of chats is a screen of its own, with the tab bar under it
window.addEventListener('load', function () {
    const PHONE = '(max-width: 767.98px)';
    const button = document.getElementById('menuToggle');
    const list = document.querySelector('.people-list');
    if (!button || !list) return;
    const drawer = window.KaziOverlay.drawer(list, {
        button,
        beside: document.getElementById('appNav'),
        over: PHONE,
        onOpen: () => document.body.classList.add('people-open'),
        onClose: () => document.body.classList.remove('people-open'),
    });
    list.addEventListener('click', (e) => { if (e.target.closest('.room-row')) drawer.close(); });
    window.kaziChatList = drawer;
    document.querySelector('[data-nav="chats"]')?.addEventListener('click', (e) => { // they are on screen, and the link would leave this one
        if (!e.ctrlKey && !e.metaKey && !e.shiftKey) e.preventDefault();
    });
    if (window.location.hash === '#chats') {
        window.history.replaceState(window.history.state, '', window.location.pathname + window.location.search);
        // The guided tour opens and shuts the list itself.
        if (window.matchMedia(PHONE).matches && !document.body.classList.contains('driver-active')) drawer.open();
    }
});

// Who came or went, or a room that was linked: a small line between the messages, not something Kazi says.
function asRoomLine(row, about, words, time) {
    const line = document.createElement('p');
    line.className = 'content-text'; // where the search looks
    line.textContent = words;
    const at = document.createElement('span');
    at.className = 'time-label';
    at.textContent = time;
    row.classList.add('room-line');
    row.classList.toggle('is-link', about === 'links');
    row.textContent = '';
    if (about === 'links') line.prepend(window.KaziOverlay.icon('link'));
    row.appendChild(line);
    row.appendChild(at);
}

// FIX: createMessage now accepts roomId parameter and prepend flag
function createMessage(data, roomId, prepend = false) {
    const hasAudio = data && data.audio_url && data.audio_url !== "null";
    const isVoiceMessage = data && (data.is_voice || hasAudio);
    const hasContent = data && typeof data.content === 'string' && data.content.trim() !== '';
    if (!data || !data.member || !data.timestamp || (!hasContent && !isVoiceMessage)) {
        console.error('Invalid message data:', data);
        return;
    }

    // Dedup guard — skip if this message is already rendered in the DOM
    const drawnBefore = data.id && document.getElementById(`message-${data.id}`);
    if (drawnBefore) {
        // Its sound can be made while the connection is down.
        if (data.spoken_url) window.KaziSound?.attach(drawnBefore.querySelector('.kazi-message'), data.spoken_url);
        return;
    }

    // Use provided roomId or fall back to currentRoomId
    const targetRoomId = roomId || currentRoomId;
    const messagesList = document.getElementById(`messages-room-${targetRoomId}`);

    if (!messagesList) {
        console.error(`Messages list not found for room ${targetRoomId}`);
        return;
    }
    const wasNearBottom = isChatNearBottom();

    const formattedTime = new Date(data.timestamp).toLocaleTimeString([], { hour: 'numeric', minute: '2-digit' });
    const time = `<span class="time-label">${formattedTime}</span>`;

    const msgListTag = document.createElement('li');
    const currentUsername = window.usernameGlobal || (typeof username !== 'undefined' ? username : null);
    msgListTag.classList.add(data.member === currentUsername ? 'my' : 'other');
    msgListTag.className = 'clearfix';
    // Give each message LI a unique id to avoid duplicate IDs in the DOM
    // (previously every li used 'tracker' which can cause query/getElementById
    // ambiguity and unexpected behavior).
    if (data.id) {
        msgListTag.id = `message-${data.id}`;
    } else {
        msgListTag.id = `message-temp-${Date.now()}`;
    }

    const msgDivTag = document.createElement('div');
    const msgdivtag = document.createElement('p');
    const msgSpanTag = document.createElement('span');
    const msgpTag = document.createElement('div');
    const msgTextTag = document.createElement('div');

    let safeHtml = '';
    if (isVoiceMessage && typeof renderVoiceBubble === 'function') {
        renderVoiceBubble(msgTextTag, {
            id: data.id,
            audio_url: data.audio_url || '',
            voice_transcript: data.voice_transcript,
            member: data.member
        });
    } else {
        const rawContent = data.content == null ? '' : String(data.content);
        if (window.KaziRender && typeof window.KaziRender.renderInto === 'function') {
            window.KaziRender.renderInto(msgTextTag, rawContent);
        } else {
            msgTextTag.textContent = rawContent;
        }
        safeHtml = msgTextTag.innerHTML;
    }
    msgdivtag.textContent = data.member;
    // Your side and Kazi's badge already say who wrote it; a screen reader still gets the name.
    msgdivtag.className = 'message-author';
    msgpTag.innerHTML = time;

    if (data.member === username) {
        msgDivTag.className = 'message-data text-end';
        msgdivtag.classList.add('visually-hidden');
        msgTextTag.className = 'message my-message';
    } else {
        msgDivTag.className = 'message-data';
        msgTextTag.className = 'message other-message';
    }

    if (safeHtml && safeHtml.includes('<img')) {
        msgTextTag.classList.add('sentimage');
    }

    // SPECIAL STYLING FOR KAZI
    if (isKaziName(data.member)) {
        msgTextTag.classList.add('kazi-message');
        msgdivtag.classList.add('visually-hidden');
        const steps = window.KaziTurnView?.savedSteps?.(data.steps);
        if (steps) msgTextTag.insertBefore(steps, msgTextTag.firstChild);
        // kaziBadgeHtml returns the whole badge element; wrapping it again doubles .kazi-badge styles.
        const icon = window.KAZI_AVATAR_URL ? '<img class="kazi-icon" src="' + window.KAZI_AVATAR_URL + '" alt=""> ' : '';
        msgTextTag.insertAdjacentHTML('afterbegin', (window.kaziBadgeHtml && window.kaziBadgeHtml(targetRoomId))
            || '<div class="kazi-badge">' + icon + '<span>Kazi</span></div>');
        const strip = window.KaziTurnView?.savedStrip?.(data.steps, data.turn_id);
        if (strip) msgTextTag.appendChild(strip);
        window.KaziSound?.attach(msgTextTag, data.spoken_url);
    }

    msgListTag.appendChild(msgDivTag);
    msgDivTag.appendChild(msgpTag);
    msgDivTag.appendChild(msgdivtag);
    msgDivTag.appendChild(msgSpanTag);
    msgSpanTag.appendChild(msgTextTag);
    window.KaziSound?.drawn(msgListTag);
    if (data.about) asRoomLine(msgListTag, data.about, data.content, formattedTime);

    if (targetRoomId === window.currentRoomId &&
        window.notificationCenter &&
        typeof window.notificationCenter.markRoomRead === 'function') {
        window.notificationCenter.markRoomRead(targetRoomId);
    }

    if (window.KaziRender && typeof window.KaziRender.decorateCode === 'function') {
        window.KaziRender.decorateCode(msgTextTag);
    }

    // DATE SEPARATOR LOGIC
    const msgDate = getMessageDate(data.timestamp);

    if (prepend && messagesList.firstChild) {
        // Prepending: Check if the *next* message (current firstChild) has a different date
        // If so, it means the current firstChild is the start of a new day relative to us
        // So we need to put a separator *above* the current firstChild

        let refNode = messagesList.firstChild;
        // Skip existing separators or loaders to find actual message
        while (refNode && (refNode.classList.contains('date-separator') || refNode.classList.contains('history-loader'))) {
            refNode = refNode.nextSibling;
        }

        if (refNode && refNode.dataset && refNode.dataset.timestamp) {
            const nextMsgDate = getMessageDate(parseInt(refNode.dataset.timestamp)); // timestamp stored on li?
            // Actually, createMessage doesn't store timestamp on li yet. Let's fix that below.

            // Wait, we can't easily get timestamp from DOM unless we store it.
            // Strategy: We rely on the fact that refNode implies a date.
            // Better: Store timestamp on the li element always.
        }
    }

    // Let's modify the li creation to store timestamp for this logic
    msgListTag.dataset.timestamp = new Date(data.timestamp).getTime();

    if (prepend) {
        // PREPEND LOGIC
        if (messagesList.firstChild) {
            // Check the node that is currently at the top
            let nextNode = messagesList.firstChild;
            // If the top node is a loader or sentinel, skip it
            while (nextNode && (nextNode.classList.contains('history-loader') || nextNode.classList.contains('history-sentinel'))) {
                nextNode = nextNode.nextSibling;
            }

            // If the top node is a date separator, that separator belongs to the group below it.
            // We are inserting *above* that separator.
            // So we just insert our message.
            // BUT: If the top node is a MESSAGE, we compare dates.

            if (nextNode && nextNode.tagName === 'LI' && nextNode.dataset.timestamp) {
                const nextDate = getMessageDate(parseInt(nextNode.dataset.timestamp));
                if (msgDate.getTime() !== nextDate.getTime()) {
                    // Different days. The message BELOW us needs a separator above it.
                    // Insert Separator BEFORE nextNode
                    const sep = createDateSeparator(nextDate);
                    messagesList.insertBefore(sep, nextNode);
                }
            }
        }
        // Always insert the message at top (before whatever is first now)
        // If we just inserted a sep, it is now first. We insert before it. 
        // Logic: [Msg_A] -> Prepend Msg_B (diff date)
        // 1. Insert Sep_A before Msg_A. List: [Sep_A, Msg_A]
        // 2. Insert Msg_B before Sep_A. List: [Msg_B, Sep_A, Msg_A] -> Correct.

        // Wait, insertBefore(newNode, referenceNode).
        // If we insert Sep, reference matches NextNode.
        // Then we insert Msg, reference matches (Sep? No, we want Msg to be above Sep? No.)
        // Visual:
        // [Jan 2 Msg]
        // Prepend Jan 1 Msg.
        // Result: [Jan 1 Msg] [Sep Jan 2] [Jan 2 Msg].

        let targetNode = messagesList.firstChild;
        // Ensure we insert after the loader if it exists/visible?
        // Actually loader is usually hidden or removed.
        // But if we have one, we want to insert AFTER it (visually below).
        // But prepend adds to TOP.

        // Simplified Prepend:
        // 1. If date(next_msg) != date(us), inject Sep(date(next_msg)) above next_msg.
        // 2. Inject us at very top (below loader if exists).

        // Find the effective "top" message
        let topNode = messagesList.firstChild;
        while (topNode && (topNode.classList.contains('history-loader') || topNode.classList.contains('history-sentinel'))) {
            topNode = topNode.nextSibling;
        }

        if (topNode && topNode.tagName === 'LI' && topNode.dataset.timestamp) {
            const topDate = getMessageDate(parseInt(topNode.dataset.timestamp));
            if (msgDate.getTime() !== topDate.getTime()) {
                const sep = createDateSeparator(topDate);
                messagesList.insertBefore(sep, topNode);
            }
        }

        // Now find insertion point again (might have changed if we added sep)
        // actually we want to insert 'msgListTag' BEFORE 'topNode' (which might be the sep we just added? No).
        // If we added Sep, 'topNode' is still the message. Sep is prevSibling of topNode.
        // We want Msg to be before Sep. 
        // So we insert before (Sep if existed, else topNode).

        // Let's restart logic cleanly:
        // We want: [Msg] [Sep?] [OldTop]

        let insertionPoint = messagesList.firstChild;
        // Skip loader and sentinel logic for date separator insertion point
        while (insertionPoint && (insertionPoint.classList.contains('history-loader') || insertionPoint.classList.contains('history-sentinel'))) {
            insertionPoint = insertionPoint.nextSibling;
        }

        if (insertionPoint && insertionPoint.tagName === 'LI' && insertionPoint.dataset.timestamp) {
            const topDate = getMessageDate(parseInt(insertionPoint.dataset.timestamp));
            // If dates different, we need a separator for the OLD top message
            if (msgDate.getTime() !== topDate.getTime()) {
                const sep = createDateSeparator(topDate);
                messagesList.insertBefore(sep, insertionPoint);
                // Now insertionPoint is still the old message.
                // The Sep is at insertionPoint.previousSibling
                // We want our new message to be BEFORE the Sep? 
                // [Msg] [Sep] [OldMsg]
                // So we insert before Sep.
                insertionPoint = sep;
            }
        } else if (insertionPoint && insertionPoint.classList.contains('date-separator')) {
            // If top is already a separator (e.g. from previous batch), it belongs to the message below it.
            // We are adding a message ABOVE it.
            // Does that separator date match our new message?
            const sepDateLabel = insertionPoint.textContent; // "Today", etc.
            // Hard to compare text.
            // But valid logic: If a separator is there, we assume it separates the day below from the day above.
            // Since we are adding above, we are in "day above".
            // So we just insert before it. 
            // IF dates match, we might have a double separator?
            // e.g. [Sep Jan 1] [Msg Jan 1 A].
            // We add [Msg Jan 1 B].
            // We insert before Sep? -> [Msg B] [Sep] [Msg A]. -> Wrong visually.

            // Issue: Prepend logic relies on the assumption that we are traversing BACKWARDS in time.
            // If we have [Sep Jan 2] [Msg Jan 2].
            // We add [Msg Jan 1]. Different day.
            // Reference is [Sep Jan 2].
            // We insert [Msg Jan 1] before [Sep Jan 2].
            // Result: [Msg Jan 1] [Sep Jan 2] [Msg Jan 2]. -> Correct!

            // Case: [Sep Jan 1] [Msg Jan 1 A].
            // We add [Msg Jan 1 B]. Same day.
            // We insert before [Sep Jan 1].
            // Result: [Msg Jan 1 B] [Sep Jan 1] [Msg Jan 1 A]. -> WRONG.
            // Separator should be above the GROUP.
            // Correct: [Sep Jan 1] [Msg B] [Msg A].

            // So, if top is a separator:
            // Check if `date(Msg)` matches `date(Separator)`.
            // IF MATCH: We should insert AFTER separator?
            //    Only if we want the separator to stay at top.
            //    If we insert after separtor: [Sep] [Msg B] [Msg A]. -> Correct.

            // Strategy: Store timestamp on Separator too.
            if (insertionPoint.dataset.timestamp) {
                const sepDate = getMessageDate(parseInt(insertionPoint.dataset.timestamp));
                if (msgDate.getTime() === sepDate.getTime()) {
                    // Same day! The separator is already here.
                    // We put our message BELOW the separator (so separator stays top).
                    if (insertionPoint.nextSibling) {
                        messagesList.insertBefore(msgListTag, insertionPoint.nextSibling);
                    } else {
                        messagesList.appendChild(msgListTag);
                    }
                    return; // Done
                }
            }
        }

        messagesList.insertBefore(msgListTag, insertionPoint);

    } else {
        // APPEND LOGIC (Normal)
        // Check last child
        const lastNode = messagesList.lastChild;
        if (lastNode && lastNode.tagName === 'LI' && lastNode.dataset.timestamp) {
            const lastDate = getMessageDate(parseInt(lastNode.dataset.timestamp));
            if (msgDate.getTime() !== lastDate.getTime()) {
                const sep = createDateSeparator(msgDate);
                messagesList.appendChild(sep);
            }
        } else if (!lastNode) {
            // First message ever? Show separator?
            // Usually yes for "Today".
            const sep = createDateSeparator(msgDate);
            messagesList.appendChild(sep);
        }

        messagesList.appendChild(msgListTag);
    }

    // Add dropdown menu to AI messages
    if (window.messageActions && data.id) {
        const isAIMessage = isKaziName(data.member);
        const isFailed = data.status === 'failed' || data.error === true;

        if (isAIMessage) {
            // Wait for DOM to be ready
            setTimeout(() => {
                window.messageActions.addDropdownToMessage(
                    msgTextTag,  // message element
                    data.id,     // message ID
                    data.content, // message content
                    true,        // isAIMessage
                    isFailed,    // isFailed
                    targetRoomId
                );
            }, 50);
        }
    }

    // Follow a live message only when the reader was already near the bottom.
    if (!prepend) {
        const currentRid = window.currentRoomId || (typeof roomName !== 'undefined' ? roomName : null);
        if (targetRoomId === currentRid && wasNearBottom) {
            scrollChatToBottom(targetRoomId);
        }
    }
}

// The server says these two in place of the words of a voice note.
function markVoiceText(el) {
    const failed = el.textContent === 'Transcription failed';
    el.classList.toggle('is-waiting', el.textContent === 'Transcribing...');
    el.classList.toggle('is-failed', failed);
    if (failed) el.textContent = "Couldn't turn this into text";
}

/**
 * Render a premium voice bubble with WaveSurfer
 */
function renderVoiceBubble(container, data) {
    const themeColor = (name) => getComputedStyle(document.documentElement).getPropertyValue(name).trim();
    const audioUrl = data.audio_url || '';
    const currentUname = window.usernameGlobal || (typeof username !== 'undefined' ? username : null);
    const transcript = data.voice_transcript || (data.member === currentUname ? 'Transcribing...' : '');

    container.textContent = '';
    const bubble = document.createElement('div');
    bubble.className = 'voice-bubble';
    const playBtnEl = document.createElement('button');
    playBtnEl.className = 'play-btn';
    playBtnEl.id = `play-${data.id}`;
    playBtnEl.type = 'button';
    const playIcon = document.createElement('i');
    playIcon.setAttribute('aria-hidden', 'true');
    playBtnEl.appendChild(playIcon);
    const showPlaying = (playing) => {
        playIcon.className = playing ? 'fas fa-pause' : 'fas fa-play';
        playBtnEl.setAttribute('aria-label', playing ? 'Pause voice note' : 'Play voice note');
    };
    showPlaying(false);
    const waveformEl = document.createElement('div');
    waveformEl.id = `waveform-${data.id}`;
    waveformEl.className = 'voice-waveform';
    const durationEl = document.createElement('span');
    durationEl.className = 'voice-duration';
    durationEl.id = `duration-${data.id}`;
    durationEl.textContent = '0:00';
    bubble.appendChild(playBtnEl);
    bubble.appendChild(waveformEl);
    bubble.appendChild(durationEl);
    const transcriptEl = document.createElement('div');
    transcriptEl.className = 'voice-transcript';
    if (!transcript) transcriptEl.style.display = 'none';
    transcriptEl.textContent = transcript;
    window.markVoiceText?.(transcriptEl);
    container.appendChild(bubble);
    container.appendChild(transcriptEl);
    if (data.member === currentUname) { // shown by the styles while the words are missing
        const retry = document.createElement('div');
        retry.className = 'voice-retry';
        for (const [label, act] of [
            ['Try again', (button) => window.tryVoiceNoteAgain(button, data.id)],
            ['Type it instead', () => document.getElementById('chat-message-input').focus()],
        ]) {
            const button = document.createElement('button');
            button.type = 'button';
            button.className = 'pill-btn';
            button.textContent = label;
            button.onclick = () => act(button);
            retry.appendChild(button);
        }
        container.appendChild(retry);
    }

    if (!audioUrl) return;

    const load = () => {
        const mine = data.member === currentUname; // on the dark bubble, light bars; the unplayed ones see-through
        const wavesurfer = WaveSurfer.create({
            container: `#waveform-${data.id}`,
            waveColor: mine ? `${themeColor('--bubble-own-text')}80` : themeColor('--line-strong'),
            progressColor: themeColor(mine ? '--bubble-own-text' : '--clay-fg'),
            cursorColor: 'transparent',
            barWidth: 3,
            barGap: 3,
            barRadius: 2,
            barMinHeight: 3,
            barHeight: 1.5, // as in the recorder; stretched to fit, silence would look loud
            height: 28,
            url: /^(\/|https?:)/.test(audioUrl) ? audioUrl : `/uploads/${audioUrl}`, // short ones are on Kazi's own disk
        });

        const playBtn = document.getElementById(`play-${data.id}`);
        const durationSpan = document.getElementById(`duration-${data.id}`);

        playBtn.onclick = () => wavesurfer.playPause();

        wavesurfer.on('play', () => showPlaying(true));
        wavesurfer.on('pause', () => showPlaying(false));
        wavesurfer.on('finish', () => showPlaying(false));

        wavesurfer.on('ready', () => {
            const duration = wavesurfer.getDuration();
            const mins = Math.floor(duration / 60);
            const secs = Math.floor(duration % 60);
            durationSpan.textContent = `${mins}:${secs.toString().padStart(2, '0')}`;
        });

        wavesurfer.on('audioprocess', () => {
            const current = wavesurfer.getCurrentTime();
            const mins = Math.floor(current / 60);
            const secs = Math.floor(current % 60);
            durationSpan.textContent = `${mins}:${secs.toString().padStart(2, '0')}`;
        });
    };
    // Use a small timeout to ensure container is in DOM. A note's sound is fetched once it comes near the screen.
    setTimeout(() => {
        if (typeof IntersectionObserver === 'undefined') return load();
        new IntersectionObserver((seen, watcher) => {
            if (!seen.some((entry) => entry.isIntersecting)) return;
            watcher.disconnect();
            load();
        }, { rootMargin: '300px' }).observe(bubble);
    }, 50);
}

/**
 * Infinite Scroll: Setup IntersectionObserver to trigger loading older messages
 */
function setupHistoryObserver(roomId) {
    const sentinel = document.getElementById(`history-sentinel-${roomId}`);
    if (!sentinel) return;

    const observer = new IntersectionObserver((entries) => {
        if (entries[0].isIntersecting) {
            loadOlderMessages(roomId);
        }
    }, { threshold: 0.1 });

    observer.observe(sentinel);
    console.log(`📜 History observer setup for room ${roomId}`);
}

/**
 * Infinite Scroll: Load older messages with scroll position lock
 */
function loadOlderMessages(roomId) {
    const room = activeRooms[roomId];
    if (!room || !room.hasMore || room.isLoadingHistory) return;
    if (!room.messagesLoaded || room.oldestMsgId === null || room.oldestMsgId === undefined) return;
    if (room.socket.readyState !== WebSocket.OPEN) {
        room.olderWanted = !isChatFollowing(); // send would throw; onopen asks
        return;
    }
    if (isChatFollowing()) return;

    room.isLoadingHistory = true;

    // Record the outer history box's place before loading older messages.
    const scroller = getChatScrollContainer();
    const prevScrollHeight = scroller ? scroller.scrollHeight : 0;
    const prevScrollTop = scroller ? scroller.scrollTop : 0;

    // Show history loader
    const loader = document.getElementById(`history-loader-${roomId}`);
    if (loader) loader.style.display = 'flex';

    console.log(`📜 Loading older messages for room ${roomId}, before_id: ${room.oldestMsgId}`);

    // Request older messages via WebSocket
    const request = {
        kind: 'older',
        token: room.scrollGeneration || 0,
        beforeId: room.oldestMsgId,
    };
    if (!Array.isArray(room.pendingFetches)) room.pendingFetches = [];
    room.pendingFetches.push(request);
    room.socket.send(JSON.stringify({
        command: 'fetch_messages',
        chatid: roomId,
        before_id: room.oldestMsgId
    }));

    // Store scroll restoration data for message handler
    room.scrollRestoreData = {
        prevScrollHeight,
        prevScrollTop,
        token: request.token,
    };
}

// FIX: FetchMessages now uses room-specific socket
function FetchMessages(roomId) {
    const targetRoom = roomId || window.currentRoomId || (typeof roomName !== 'undefined' ? roomName : null);
    if (!targetRoom) return;
    const room = activeRooms[targetRoom];

    if (!room || !room.socket) {
        console.error(`No socket available for room ${targetRoom}`);
        return;
    }

    if (!Array.isArray(room.pendingFetches)) room.pendingFetches = [];
    room.pendingFetches.push({ kind: 'latest' });
    room.socket.send(JSON.stringify({
        "command": "fetch_messages",
        "chatid": targetRoom
    }));
}

// FIX: scrollToLastMessage now room-specific
function getCurrentMessageList() {
    const roomId = window.currentRoomId || (typeof roomName !== 'undefined' ? roomName : null);
    if (roomId) {
        return document.getElementById(`messages-room-${roomId}`);
    }
    return null;
}

function scrollToLastMessage(roomId) {
    const targetRoom = roomId || window.currentRoomId || (typeof roomName !== 'undefined' ? roomName : null);
    if (!targetRoom) return;
    const currentRid = window.currentRoomId || (typeof roomName !== 'undefined' ? roomName : null);
    if (currentRid && String(targetRoom) !== String(currentRid)) return;
    scrollChatToBottom(targetRoom);
}

function getCookie(name) {
    const cookies = document.cookie.split(';');
    for (let cookie of cookies) {
        cookie = cookie.trim();
        if (cookie.startsWith(name + '=')) return cookie.substring(name.length + 1);
    }
    return null;
}

// FIX: Typing indicator now uses current socket
let typingTimer;
const chatInput = document.querySelector('#chat-message-input');
if (chatInput) {
    // Auto-grow the composer so long messages wrap instead of scrolling
    // horizontally off the right edge. Backend send is unchanged.
    const autoGrowInput = () => {
        chatInput.style.height = 'auto';
        chatInput.style.height = Math.min(chatInput.scrollHeight, 180) + 'px';
        if (chatFollowing) scrollChatToBottom(); // measuring the box moved the messages for a moment
    };

    chatInput.addEventListener('input', function () {
        if (!chatInput.value) backInTheBox = '';
        if (quoted ? !chatInput.value.includes(quoted.trimEnd()) : !chatInput.value) { // nothing shows any more what it would answer
            window.replyToMessageId = null;
            quoted = '';
        }
        autoGrowInput();
        const socket = getCurrentSocket();
        if (socket && socket.readyState === WebSocket.OPEN) {
            socket.send(JSON.stringify({
                'command': 'typing',
                'from': window.usernameGlobal,
                "chatid": window.currentRoomId
            }));
        }
    });

    // Enter sends; Shift+Enter inserts a newline.
    chatInput.addEventListener('keydown', function (e) {
        if (e.key === 'Enter' && !e.shiftKey) {
            e.preventDefault();
            document.querySelector('#chat-message-submit')?.click();
        }
    });
}

// Date Separator Helpers
function getMessageDate(timestamp) {
    if (!timestamp) return null;
    const d = new Date(timestamp);
    return new Date(d.getFullYear(), d.getMonth(), d.getDate());
}

function formatDateLabel(dateObj) {
    const today = new Date();
    today.setHours(0, 0, 0, 0);

    const yesterday = new Date(today);
    yesterday.setDate(yesterday.getDate() - 1);

    if (dateObj.getTime() === today.getTime()) return 'Today';
    if (dateObj.getTime() === yesterday.getTime()) return 'Yesterday';

    return dateObj.toLocaleDateString('en-US', { weekday: 'short', month: 'short', day: 'numeric' });
}

function createDateSeparator(dateObj) {
    const div = document.createElement('div');
    div.className = 'date-separator';
    // Store timestamp for potential comparisons
    div.dataset.timestamp = dateObj.getTime();
    div.innerHTML = `<span class="separator-text">${formatDateLabel(dateObj)}</span>`;
    return div;
}

// Delegated handler for copy buttons (created dynamically in createMessage)
document.addEventListener('click', function (e) {
    const cb = e.target.closest('.copy-btn');
    if (!cb) return;
    e.preventDefault();
    e.stopPropagation();
    const targetId = cb.dataset.copyTarget;
    if (!targetId) return;
    const src = document.getElementById(targetId);
    if (!src) return;
    // The button sits inside the <pre>, so its own label must not be copied.
    const text = (src.querySelector('code') || src).textContent || '';
    navigator.clipboard.writeText(text).then(() => {
        const old = cb.innerHTML;
        cb.innerHTML = '<i class="fas fa-check"></i> Copied!';
        setTimeout(() => cb.innerHTML = old, 2000);
    }).catch(err => {
        console.error('Copy failed:', err);
    });
});

// What was sent, by the id we gave it, until the server says that it was saved.
const notSavedYet = new Map();
let sentSoFar = 0;
const BLANK_ENDS = /^[\s\x1c-\x1f\x85]+|[\s\x1c-\x1f\x85]+$/g; // what the server strips before it saves; trim() keeps a few

function noteNewest(roomId, messages) {
    const room = activeRooms[roomId];
    if (room) room.newestMsgId = Math.max(room.newestMsgId || 0, ...messages.map((message) => Number(message.id) || 0));
}

// False when there is no connection, or it was closing and dropped the message. `giveBack` gets the reason of a refusal.
function sendMessageTo(room, message, replyTo, giveBack) {
    const socket = activeRooms[room]?.socket;
    const clientId = `m${++sentSoFar}`;
    if (socket?.readyState !== WebSocket.OPEN || socket.send(JSON.stringify({
        message,
        from: window.usernameGlobal,
        command: 'new_message',
        chatid: room,
        reply_to: replyTo,
        client_id: clientId
    })) === false) return false;
    if (activeRooms[room].namesMessages) {
        notSavedYet.set(clientId, { room: String(room), message: message.replace(BLANK_ENDS, ''), replyTo, after: activeRooms[room].newestMsgId || 0, giveBack });
    }
    return true;
}

// The server takes one message at a time, so what still waits for an answer is newer than what it just told us.
function cannotBeOlderThan(roomId, id) {
    notSavedYet.forEach((sent) => { if (sent.room === String(roomId) && !sent.unheard) sent.after = Math.max(sent.after, Number(id) || 0); });
}

function answerNotSaved(roomId, error) {
    const sent = notSavedYet.get(error.client_id);
    if (!sent) return;
    notSavedYet.delete(error.client_id);
    if (error.saved) reloadRoomMessages(roomId); // it is in the chat, and what came after it failed
    else sent.giveBack(`Not sent. ${error.message}`);
}

// The connection was lost before an answer came: the newest messages tell what was saved.
function settleAfterReconnect(roomId, page) {
    const messages = page.messages || [];
    const mine = messages.filter((message) => message.member === window.usernameGlobal);
    notSavedYet.forEach((sent, clientId) => {
        if (!sent.unheard || sent.room !== String(roomId)) return;
        notSavedYet.delete(clientId);
        const at = mine.findIndex((message) => Number(message.id) > sent.after && message.content === sent.message
            && Number(message.parent_id || 0) === Number(sent.replyTo || 0));
        if (at >= 0) mine.splice(at, 1);
        else if (page.has_more && Number(page.oldest_id) > sent.after) sent.giveBack('The connection was lost. Look further up in the chat before you send this again: it may be there.');
        else sent.giveBack('Not sent. The connection was lost.');
    });
    messages.forEach((message) => cannotBeOlderThan(roomId, message.id));
}

const wordsBack = []; // refused, and waiting for their room to be on screen
// The text box holds, from the top: the quote, the messages that came back, what was typed since. Each may be missing.
let quoted = ''; // the words that say which message it answers
let backInTheBox = '';

function splitAtQuote(words, quote) {
    const line = quote.trimEnd();
    const end = line && words.includes(line) ? words.indexOf(line) + line.length : 0;
    return [words.slice(0, end), end ? words.slice(end).replace(/^\n+/, '') : words];
}

function giveWordsBack(words, replyTo = null, quote = '') {
    let [top, rest] = splitAtQuote(document.querySelector('#chat-message-input').value, quoted);
    if (replyTo && [null, replyTo].includes(window.replyToMessageId || null)) {
        window.replyToMessageId = replyTo;
        const [theirs, own] = splitAtQuote(words, quote);
        if (!top && theirs) [top, words, quoted] = [theirs, own, quote];
        else if (quote === quoted && theirs === quote.trimEnd()) words = own; // it is there already
    }
    let end = 0;
    if (backInTheBox) { // the next one goes under it, also when it was edited, and never into a line
        const at = rest.indexOf(backInTheBox);
        end = at < 0 ? rest.split('\n', backInTheBox.split('\n').length).join('\n').length : at + backInTheBox.length;
        end += rest.slice(end).split('\n', 1)[0].length;
    }
    backInTheBox = [rest.slice(0, end), words].filter(Boolean).join('\n');
    const under = [backInTheBox, rest.slice(end).replace(/^\n/, '')].filter(Boolean).join('\n');
    fillTheBox(top ? `${top}\n\n${under}` : under);
}

function fillTheBox(words) {
    const box = document.querySelector('#chat-message-input');
    box.value = words;
    box.style.height = 'auto';
    if (words) box.style.height = Math.min(box.scrollHeight, 180) + 'px';
}

const drafts = new Map(); // room id -> what its text box held when another room was opened

// There is one text box on the page, lent to the room on screen: words written for one room never reach another.
function lendTheBox(from, to) {
    const words = document.querySelector('#chat-message-input').value;
    if (words || window.replyToMessageId) drafts.set(from, { words, replyTo: window.replyToMessageId, backInTheBox, quoted });
    emptyTheBox();
    const draft = drafts.get(to);
    if (!draft) return;
    drafts.delete(to);
    fillTheBox(draft.words);
    backInTheBox = draft.backInTheBox;
    window.replyToMessageId = draft.replyTo;
    quoted = draft.quoted;
}

// The quote goes above what is written in the room it was asked for, in place of the last one. That room may be off the screen by now.
function answerMessage(room, messageId, quote) {
    quote = quote.replace(/\r\n?/g, '\n'); // as the text box keeps it
    const under = (words, last) => {
        const [top, rest] = splitAtQuote(words, last);
        return top.slice(0, -last.trimEnd().length || 0) + quote + rest; // @kazi may stand before the quote
    };
    if (room !== String(window.currentRoomId)) {
        const draft = drafts.get(room) || { words: '', quoted: '', backInTheBox: '' };
        drafts.set(room, { ...draft, words: under(draft.words, draft.quoted), replyTo: messageId, quoted: quote });
        return;
    }
    const box = document.querySelector('#chat-message-input');
    fillTheBox(under(box.value, quoted));
    quoted = quote;
    window.replyToMessageId = messageId;
    box.focus();
}

function emptyTheBox() {
    quoted = '';
    backInTheBox = '';
    fillTheBox('');
    window.replyToMessageId = null;
}

function showWordsBack() {
    wordsBack.filter((back) => back.room === String(window.currentRoomId)).forEach((back) => {
        wordsBack.splice(wordsBack.indexOf(back), 1);
        giveWordsBack(back.words, back.replyTo, back.quote);
    });
}

function refuseWords(room, words, replyTo, quote, why) {
    const place = room === String(window.currentRoomId) ? 'back in the text box' : 'waiting in the chat you wrote it in';
    wordsBack.push({ room, words, replyTo, quote });
    showWordsBack();
    window.messageActions?.showToast(`${why} Your message is ${place}.`, 'error'); // last: it stands above the grown text box
}

// FIX: Submit button now uses current socket
const chatSubmit = document.querySelector('#chat-message-submit');
if (chatSubmit) {
    chatSubmit.addEventListener('click', function () {
        const messageInputDom = document.querySelector('#chat-message-input');
        const message = messageInputDom?.value?.trim();

        if (waitingPictures.has(String(window.currentRoomId))) {
            sendWaitingPicture();
        } else if (message) {
            const room = String(window.currentRoomId);
            const replyTo = window.replyToMessageId || null;
            const quote = quoted;
            if (sendMessageTo(room, message, replyTo, (why) => refuseWords(room, message, replyTo, quote, why))) {
                emptyTheBox();
            } else {
                console.error('Socket not ready for room:', room);
            }
        }
    });
}

// File handling
const MAX_MESSAGE = 5000; // chatbot/inbound.py refuses a longer one
const waitingPictures = new Map(); // room id -> the picture that Send takes along with the words
const picturesBack = []; // refused, and waiting until no other picture waits in their room
const filesOnTheirWay = []; // in every room; each has its own row above the text box, with a button that cancels it

async function uploadFile(file, uploadRoomId, signal) {
    const formData = new FormData();
    formData.append('room_id', uploadRoomId);
    formData.append('file', file);
    const response = await fetch('/uploads/', {
        method: 'POST',
        body: formData,
        headers: { 'X-CSRFToken': getCookie('csrftoken') },
        signal
    });
    const data = await response.json();
    if (typeof data?.content === 'string' && data.content) return data.content;
    throw Object.assign(new Error('Upload response did not include message content'), { shown: data?.error });
}

function waitWithPicture(file) {
    const room = String(window.currentRoomId);
    if (waitingPictures.get(room)?.sending) return;
    const waiting = { file, image: document.createElement('img'), words: '', problem: '' };
    waiting.image.alt = 'preview';
    const reader = new FileReader();
    reader.onload = (e) => { waiting.image.src = e.target.result; };
    reader.readAsDataURL(file);
    waitingPictures.set(room, waiting);
    showWaitingPicture();
    document.querySelector('#chat-message-input')?.focus();
}

function showWaitingPicture() {
    const card = document.querySelector('.file-preview');
    if (!card) return;
    const waiting = waitingPictures.get(String(window.currentRoomId));
    if (!waiting) {
        if (card.classList.contains('is-picture')) card.style.display = 'none';
        return;
    }
    const status = card.querySelector('.picture-status');
    const content = card.querySelector('.preview-content');
    card.classList.add('is-picture');
    card.style.display = 'block';
    card.querySelector('.file-name').textContent = waiting.file.name;
    if (status) status.textContent = waiting.sending ? 'Sending…' : waiting.problem;
    content.textContent = '';
    content.appendChild(waiting.image);
    if (!waiting.sending && (waiting.words || waiting.replyTo)) giveBackPictureWords(waiting);
}

function giveBackPictureWords(waiting) {
    giveWordsBack(waiting.words, waiting.replyTo, waiting.quote);
    waiting.words = '';
    waiting.replyTo = null; // the text box has it now
}

function refusePicture(room, waiting, why) {
    waiting.problem = why;
    const later = waitingPictures.has(room);
    picturesBack.push({ room, waiting });
    showPictureBack(room);
    if (later || room !== String(window.currentRoomId)) {
        window.messageActions?.showToast(`${why} Your picture ${later ? 'comes back after the one that waits now' : 'is waiting in the chat you sent it to'}.`, 'error');
    }
}

function showPictureBack(room) {
    const at = waitingPictures.has(room) ? -1 : picturesBack.findIndex((back) => back.room === room);
    if (at >= 0) waitingPictures.set(room, picturesBack.splice(at, 1)[0].waiting);
    showWaitingPicture();
}

function removeWaitingPicture() {
    const room = String(window.currentRoomId);
    const waiting = waitingPictures.get(room);
    if (!waiting) return;
    waitingPictures.delete(room);
    waiting.sending?.abort();
    if (waiting.words || waiting.replyTo) giveBackPictureWords(waiting);
    showPictureBack(room);
    document.querySelector('#chat-message-input')?.focus();
}

async function sendWaitingPicture() {
    const room = String(window.currentRoomId);
    const waiting = waitingPictures.get(room);
    if (waiting.sending) return;
    waiting.words = document.querySelector('#chat-message-input').value.trim();
    waiting.replyTo = window.replyToMessageId || null;
    waiting.quote = quoted;
    waiting.sending = new AbortController();
    emptyTheBox();
    showWaitingPicture();
    try {
        waiting.content = waiting.content || await uploadFile(waiting.file, room, waiting.sending.signal);
        if (waitingPictures.get(room) !== waiting) return; // removed while it was on its way
        // The words come first: in a group chat Kazi answers only when @kazi opens the message.
        const message = [waiting.words, waiting.content].filter(Boolean).join('\n\n');
        if ([...message].length > MAX_MESSAGE) { // an emoji counts as one, as it does there
            waiting.problem = 'Too long to send with a picture. Shorten your message.';
        } else if (!sendMessageTo(room, message, waiting.replyTo, (why) => refusePicture(room, waiting, why))) {
            waiting.problem = 'No connection. Try again.';
        } else {
            waitingPictures.delete(room);
        }
    } catch (error) {
        console.error('Error uploading picture:', error);
        waiting.problem = error.shown || "Couldn't send the picture. Try again.";
    }
    waiting.sending = null;
    showPictureBack(room);
}

function showFilesOnTheirWay() {
    const here = filesOnTheirWay.filter((file) => file.room === String(window.currentRoomId));
    document.querySelector('.files-on-their-way')?.replaceChildren(...here.map((file) => file.row));
}

function forgetFile(onItsWay) {
    const at = filesOnTheirWay.indexOf(onItsWay);
    if (at >= 0) filesOnTheirWay.splice(at, 1);
    showFilesOnTheirWay();
}

async function sendFile(file) {
    // The upload may finish after the reader has moved to another room.
    const uploadRoomId = String(window.currentRoomId);
    const uploadReplyTo = window.replyToMessageId || null;
    const row = document.querySelector('#fileOnItsWay').content.firstElementChild.cloneNode(true);
    const status = row.querySelector('.file-status');
    const onItsWay = { room: uploadRoomId, row };
    const sending = new AbortController();
    row.querySelector('.file-name').textContent = file.name;
    status.textContent = 'Sending…';
    row.querySelector('.cancel-file').addEventListener('click', () => {
        sending.abort();
        forgetFile(onItsWay);
        document.querySelector('#chat-message-input')?.focus();
    });
    filesOnTheirWay.push(onItsWay);
    showFilesOnTheirWay();
    try {
        const content = await uploadFile(file, uploadRoomId, sending.signal);
        if (sending.signal.aborted) return;
        const refused = (why) => {
            status.textContent = `${why} Choose the file again.`;
            filesOnTheirWay.push(onItsWay);
            showFilesOnTheirWay();
            wordsBack.push({ room: uploadRoomId, words: '', replyTo: uploadReplyTo });
            showWordsBack();
        };
        if (!sendMessageTo(uploadRoomId, content, uploadReplyTo, refused)) {
            status.textContent = 'Not sent: no connection. Choose the file again.';
            return;
        }
        if (window.replyToMessageId === uploadReplyTo) window.replyToMessageId = null;
        forgetFile(onItsWay);
    } catch (error) {
        if (sending.signal.aborted) return;
        console.error('Error uploading file:', error);
        status.textContent = `Not sent: ${error.shown || 'the upload failed. Choose the file again.'}`;
    }
}

function initPictureDrop() {
    document.querySelector('#chat-message-input')?.addEventListener('paste', (e) => {
        const picture = Array.from(e.clipboardData?.files || []).find((file) => file.type.startsWith('image/'));
        // Cells copied from a spreadsheet bring a picture of themselves along; their words are what is wanted.
        if (!picture || e.clipboardData.getData('text/plain')) return;
        e.preventDefault();
        waitWithPicture(picture);
    });
    const chat = document.querySelector('.chat-container');
    const withFiles = (e) => Array.from(e.dataTransfer?.types || []).includes('Files');
    chat?.addEventListener('dragover', (e) => {
        if (!withFiles(e)) return;
        e.preventDefault();
        chat.classList.add('is-dropping');
    });
    chat?.addEventListener('dragleave', (e) => { if (!chat.contains(e.relatedTarget)) chat.classList.remove('is-dropping'); });
    chat?.addEventListener('drop', (e) => {
        if (!withFiles(e)) return;
        e.preventDefault(); // the browser would open the file in place of the chat
        chat.classList.remove('is-dropping');
        const picture = Array.from(e.dataTransfer.files).find((file) => file.type.startsWith('image/'));
        if (picture) waitWithPicture(picture);
        else window.messageActions?.showToast('Only pictures can be dropped here. Use the paperclip for other files.', 'error');
    });
}

function initFileHandlers() {
    initPictureDrop();
    document.addEventListener('kazi:room-changed', () => { showWaitingPicture(); showFilesOnTheirWay(); showWordsBack(); });
    const uploadBtn = document.querySelector('#upload');
    const fileInputEl = document.querySelector('#fileInput');
    if (uploadBtn) uploadBtn.addEventListener('click', () => fileInputEl?.click());
    if (!fileInputEl) return;

    fileInputEl.addEventListener('change', function (event) {
        const file = event.target.files[0];
        if (!file) return;
        if (file.type.startsWith('image/')) waitWithPicture(file);
        else sendFile(file);
        event.target.value = ''; // the same one can be chosen again after it was removed
    });

    document.querySelector('.close-preview')?.addEventListener('click', removeWaitingPicture);
}

// PRESENCE MANAGEMENT SYSTEM
function logAllUserStates() {
    console.log('=== ALL USER PRESENCE STATES ===');
    if (userPresenceMap.size === 0) {
        console.log('No users tracked yet');
        return;
    }

    userPresenceMap.forEach((presence, username) => {
        const statusIcon = presence.status === 'online' ? '🟢' : '🔴';
        const lastSeenText = presence.lastSeen
            ? humanizeLastSeen(new Date(presence.lastSeen))
            : 'never';
        console.log(`${statusIcon} ${username}: ${presence.status} (last seen: ${lastSeenText})`);
    });

    const onlineCount = Array.from(userPresenceMap.values())
        .filter(p => p.status === 'online').length;
    console.log(`Total: ${userPresenceMap.size} users, ${onlineCount} online`);
    console.log('================================');
}

function updateUserPresence(user, status, lastSeen) {
    console.log(`🔍 Updating presence for ${user}: ${status}`);

    userPresenceMap.set(user, { status, lastSeen });

    const dots = document.querySelectorAll(`[data-user="${user}"], .sidebar-dot[data-user="${user}"]`);
    dots.forEach(dot => {
        dot.classList.toggle('online', status === 'online');
        dot.classList.toggle('offline', status !== 'online');
        if (lastSeen) {
            dot.setAttribute('title', `Last seen: ${new Date(lastSeen).toLocaleString()}`);
        }
    });

    if (typeof otherUser !== 'undefined' && user === otherUser) {
        updateHeaderPresence(user, status, lastSeen);
    }

    logAllUserStates();
}

function updateHeaderPresence(user, status, lastSeen) {
    const headerDot = document.getElementById('header-presence');
    const headerLast = document.getElementById('header-lastseen');

    if (headerDot) {
        headerDot.classList.toggle('online', status === 'online');
        headerDot.classList.toggle('offline', status !== 'online');
    }

    if (headerLast) {
        if (status === 'online') {
            headerLast.textContent = 'Online now';
        } else if (lastSeen) {
            headerLast.textContent = humanizeLastSeen(new Date(lastSeen));
        } else {
            headerLast.textContent = 'Offline';
        }
    }
}

// An AI-only room is shown under its display name ("General (AI)" or a
// persona's name), so its header and sidebar dots are keyed by that name and
// never match the agent's username. Paint them from the agent's entry.
function applyAgentPresence(entry) {
    if (!entry || entry.kind !== 'agent') return;
    if (typeof isAiOnlyRoom === 'undefined' || !isAiOnlyRoom) return;
    if (typeof otherUser === 'undefined' || !otherUser) return;

    const online = entry.status === 'online';
    document.querySelectorAll('.sidebar-dot').forEach(dot => {
        if (dot.getAttribute('data-user') !== otherUser) return;
        dot.classList.toggle('online', online);
        dot.classList.toggle('offline', !online);
    });
    updateHeaderPresence(otherUser, entry.status, null);
}

function handlePresenceUpdate(data) {
    console.log('📡 handlePresenceUpdate called with:', data);
    const kind = data.command || data.type;

    if (kind === 'presence_snapshot') {
        const presenceList = data.presence || [];
        userPresenceMap.clear();
        presenceList.forEach(entry => {
            updateUserPresence(entry.user, entry.status, entry.last_seen);
            applyAgentPresence(entry);
        });
        updateGroupChatHeader();
    } else if (kind === 'presence') {
        updateUserPresence(data.user, data.status, data.last_seen);
        applyAgentPresence(data);
        updateGroupChatHeader();
    }
}

function updateGroupChatHeader() {
    if (typeof otherUser !== 'undefined') return;

    const headerLast = document.getElementById('header-lastseen');
    if (!headerLast) return;

    const onlineCount = Array.from(userPresenceMap.values())
        .filter(p => p.status === 'online').length;
    const totalCount = userPresenceMap.size;

    if (onlineCount > 0) {
        headerLast.textContent = `${onlineCount} of ${totalCount} members online`;
    } else {
        headerLast.textContent = `${totalCount} members`;
    }
}

function getUserPresence(username) {
    return userPresenceMap.get(username) || { status: 'offline', lastSeen: null };
}

function isUserOnline(username) {
    const presence = userPresenceMap.get(username);
    return presence ? presence.status === 'online' : false;
}

function humanizeLastSeen(date) {
    if (!date) return '';
    const now = new Date();
    const diff = Math.floor((now - date) / 1000);

    if (diff < 10) return 'just now';
    if (diff < 60) return `${diff}s ago`;
    if (diff < 3600) return `${Math.floor(diff / 60)}m ago`;
    if (diff < 86400) return `${Math.floor(diff / 3600)}h ago`;

    const days = Math.floor(diff / 86400);
    if (days === 1) return `Yesterday at ${date.toLocaleTimeString([], { hour: '2-digit', minute: '2-digit' })}`;
    if (days < 7) return `${days}d ago`;

    return date.toLocaleDateString();
}

// Debug commands
window.presenceDebug = {
    logAllStates: logAllUserStates,
    getPresence: getUserPresence,
    isOnline: isUserOnline,
    getUserMap: () => userPresenceMap,
    forceUpdate: (user, status, lastSeen) => {
        updateUserPresence(user, status, lastSeen);
    }
};

// PEOPLE SEARCH
function levenshtein(a, b) { a = String(a || ''); b = String(b || ''); if (a === b) return 0; if (!a.length) return b.length; if (!b.length) return a.length; let prev = new Array(b.length + 1).fill(0).map((_, i) => i); for (let i = 0; i < a.length; i++) { let curr = [i + 1]; for (let j = 0; j < b.length; j++) { curr[j + 1] = Math.min(curr[j] + 1, prev[j + 1] + 1, prev[j] + (a[i] === b[j] ? 0 : 1)); } prev = curr; } return prev[b.length]; }

function animateItemVisibility(li, show) { li.classList.add('people-anim'); if (show) { li.style.display = ''; requestAnimationFrame(() => li.classList.remove('fade-hidden')); } else { li.classList.add('fade-hidden'); li.addEventListener('transitionend', function onEnd(e) { if (e.propertyName === 'opacity') { li.style.display = 'none'; li.removeEventListener('transitionend', onEnd); } }); } }

function toggleEmojiPicker() { const element = document.querySelector('em-emoji-picker'); if (!element) return; element.style.display = element.style.display === 'none' ? '' : 'none'; }

function initPeopleSearch() {
    const input = document.getElementById('search');
    if (!input) return;
    let timeout;
    input.addEventListener('input', (e) => {
        clearTimeout(timeout);
        timeout = setTimeout(() => performPeopleSearch(e.target.value.trim()), 180);
    });
    input.addEventListener('search', (e) => {
        if (!e.target.value) performPeopleSearch('');
    });
    document.addEventListener('keydown', (e) => {
        if ((e.ctrlKey || e.metaKey) && e.key.toLowerCase() === 'k') {
            e.preventDefault();
            input.focus();
        }
    });
}

function performPeopleSearch(query) {
    const raw = (query || '').trim();
    const q = raw.toLowerCase();
    const tokenMatch = raw.match(/^(u:|e:)(.*)$/i);
    let token = null;
    let tokenQuery = '';
    if (tokenMatch) {
        token = tokenMatch[1].toLowerCase().replace(':', '');
        tokenQuery = tokenMatch[2].trim().toLowerCase();
    }
    document.querySelectorAll('.chat-list li').forEach(li => {
        const nameEl = li.querySelector('.fw-bold');
        if (!nameEl) return;
        if (!nameEl.dataset.originalName) {
            const orig = Array.from(nameEl.childNodes).filter(n => n.nodeType === Node.TEXT_NODE).map(n => n.textContent).join('').trim();
            nameEl.dataset.originalName = orig;
        }
        const original = nameEl.dataset.originalName || '';
        if (!q) {
            restoreNameText(nameEl);
            animateItemVisibility(li, true);
            return;
        }
        const searchable = [original.toLowerCase()];
        const anchor = li.querySelector('a');
        const datasetSource = (li.dataset && Object.keys(li.dataset).length) ? li.dataset : (anchor?.dataset || {});
        if (datasetSource.username) searchable.push(String(datasetSource.username).toLowerCase());
        if (datasetSource.email) searchable.push(String(datasetSource.email).toLowerCase());
        if (datasetSource.user) searchable.push(String(datasetSource.user).toLowerCase());
        let matches = false;
        if (token) {
            const field = token === 'u' ? (datasetSource.username || datasetSource.user || '') : (datasetSource.email || '');
            matches = field ? field.toLowerCase().includes(tokenQuery) : original.toLowerCase().includes(tokenQuery);
        } else {
            if (searchable.some(s => s.includes(q))) matches = true;
            else if (q.length >= 3) {
                const best = Math.max(...searchable.map(s => {
                    const dist = levenshtein(q, s);
                    return 1 - (dist / Math.max(q.length, s.length, 1));
                }));
                matches = best >= 0.45;
            }
        }
        if (matches) {
            highlightNameText(nameEl, q);
            animateItemVisibility(li, true);
        } else {
            restoreNameText(nameEl);
            animateItemVisibility(li, false);
        }
    });
}

function restoreNameText(nameEl) {
    const original = nameEl.dataset.originalName || '';
    Array.from(nameEl.childNodes).filter(n => n.nodeType === Node.TEXT_NODE).forEach(n => n.remove());
    if (original) nameEl.insertBefore(document.createTextNode(original + ' '), nameEl.firstChild || null);
}

function highlightNameText(nameEl, query) {
    const original = nameEl.dataset.originalName || '';
    const regex = new RegExp(escapeRegex(query), 'ig');
    const textNodes = Array.from(nameEl.childNodes).filter(n => n.nodeType === Node.TEXT_NODE);
    const text = textNodes.map(n => n.textContent).join('');
    if (!regex.test(text)) {
        restoreNameText(nameEl);
        nameEl.classList.add('fuzzy-match');
        setTimeout(() => nameEl.classList.remove('fuzzy-match'), 900);
        return;
    }
    const parts = text.split(regex);
    const matches = text.match(regex) || [];
    const frag = document.createDocumentFragment();
    for (let i = 0; i < parts.length; i++) {
        frag.appendChild(document.createTextNode(parts[i]));
        if (i < matches.length) {
            const span = document.createElement('span');
            span.className = 'search-highlight';
            span.textContent = matches[i];
            frag.appendChild(span);
        }
    }
    textNodes.forEach(n => n.remove());
    nameEl.insertBefore(frag, nameEl.firstChild || null);
    if (nameEl.firstChild?.nodeType === Node.TEXT_NODE && !/\s$/.test(nameEl.firstChild.textContent)) nameEl.firstChild.textContent += ' ';
}

function escapeRegex(string) {
    return string.replace(/[.*+?^${}()|[\]\\]/g, '\\$&');
}

// Emoji & init
function initEmojiPicker() {
    const pickerOptions = {
        data: function () {
            return fetch(window.KAZI_EMOJI_DATA_URL).then(function (response) { return response.json(); });
        },
        onEmojiSelect: function (emoji) {
            const input = document.getElementById('chat-message-input');
            if (input) input.value += emoji.native;
            toggleEmojiPicker();
        },
        theme: window.KaziTheme.get()
    };
    try {
        const picker = new EmojiMart.Picker(pickerOptions);
        picker.style.display = 'none';
        document.body.appendChild(picker);
    } catch (e) {
        console.log('Emoji picker not loaded');
    }
    document.getElementById('emoji')?.addEventListener('click', toggleEmojiPicker);
}

document.addEventListener('DOMContentLoaded', function () {
    initEmojiPicker();
    initFileHandlers();
    initPeopleSearch();
});

// Small accessibility improvements: ensure key interactive buttons have aria-labels
document.addEventListener('DOMContentLoaded', () => {
    const ensureAria = (selector, label) => {
        const el = document.querySelector(selector);
        if (el && !el.getAttribute('aria-label')) el.setAttribute('aria-label', label);
    };

    ensureAria('#voice-record-btn', 'Record or stop voice message');
    ensureAria('#chat-message-submit', 'Send message');
    ensureAria('#upload', 'Upload file');
    ensureAria('#emoji', 'Emoji picker');
    ensureAria('#search', 'Search people');
});

