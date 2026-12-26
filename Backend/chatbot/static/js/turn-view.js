/*
 * Plain drawing and connection glue for the v2 turn stream.
 * turn-store.js owns the protocol state; this file draws that state and
 * handles resume timing for the chat page.
 */
(function (global) {
    'use strict';

    var host = global || (typeof globalThis !== 'undefined' ? globalThis : {});
    var RESUME_RETRY_MS = 60000;
    var hasOwn = Object.prototype.hasOwnProperty;

    function owns(obj, key) {
        return obj !== null && obj !== undefined && hasOwn.call(obj, key);
    }

    function make(tag, className, text) {
        var el = document.createElement(tag);
        if (className) el.className = className;
        if (text !== undefined && text !== null) el.textContent = String(text);
        return el;
    }

    function defaultRenderText(container, text) {
        var value = text == null ? '' : String(text);
        if (host.KaziRender && typeof host.KaziRender.renderInto === 'function') {
            host.KaziRender.renderInto(container, value);
        } else {
            container.textContent = value;
        }
    }

    function hasTools(turn) {
        return turn && turn.tools && Object.keys(turn.tools).length > 0;
    }

    function hasNotices(turn) {
        return Boolean(turn && turn.notices && turn.notices.length);
    }

    function hasOpenApproval(turn) {
        if (!turn || !turn.approvals) return false;
        return Object.keys(turn.approvals).some(function (id) {
            return turn.approvals[id].open;
        });
    }

    function isCutOff(turn) {
        if (!turn) return false;
        var terminal = turn.terminal;
        if (terminal) {
            if (terminal.type === 'turn.failed') {
                return terminal.partial === true || turn.incomplete === true;
            }
            if (terminal.type === 'turn.completed') {
                return Boolean(turn.incomplete);
            }
            return false;
        }
        return Boolean(turn.incomplete);
    }

    function isRenderable(turn) {
        if (!turn) return false;
        if (turn.resync_ended) return false;
        if (turn.resume_action === 'reload') return false;
        if (turn.final_text !== null && turn.final_text !== undefined) return true;
        if (hasTools(turn) || hasNotices(turn) || hasOpenApproval(turn)) return true;
        if (turn.part_order && turn.part_order.length) {
            return turn.part_order.some(function (partId) {
                var part = turn.parts && turn.parts[partId];
                return part && part.text;
            });
        }
        if (turn.ended || turn.terminal) return true;
        if (turn.resync_state) return false;
        return Boolean(turn.started || turn.paused);
    }

    // One line for all steps: the running one, or how many there were and how long they took.
    function stepsLine(tools) {
        var running = tools.filter(function (tool) {
            return (tool.status === null || tool.status === undefined) && tool.closed !== true;
        });
        var names = tools.map(function (tool) { return tool.name || 'action'; });
        var line = make('summary', 'kazi-steps-line');
        line.appendChild(make('span', 'kazi-steps-text', running.length
            ? 'Working: ' + (running[running.length - 1].name || 'action')
            : tools.length + (tools.length === 1 ? ' step: ' : ' steps: ') + names.join(', ')));
        var ms = tools.reduce(function (sum, tool) { return sum + (Number(tool.duration_ms) || 0); }, 0);
        if (!running.length && ms) {
            line.appendChild(make('span', 'kazi-step-detail', ms < 1000 ? '<1s' : Math.round(ms / 1000) + 's'));
        }
        return line;
    }

    var ENDINGS = {
        'turn.completed': 'Kazi finished without a reply.',
        'turn.failed': 'Kazi could not finish this.',
        'turn.cancelled': 'Stopped.',
        'turn.superseded': 'Replaced by a newer request.',
        'turn.expired': 'This waited too long and was closed.'
    };

    function renderTools(container, turn, folds) {
        if (!hasTools(turn)) return;
        var timeline = make('details', 'kazi-tool-timeline');
        timeline.open = folds.open === true;
        timeline.addEventListener('toggle', function () { folds.open = timeline.open; });
        timeline.appendChild(stepsLine(Object.keys(turn.tools).map(function (id) { return turn.tools[id] || {}; })));
        Object.keys(turn.tools).forEach(function (callId) {
            var tool = turn.tools[callId] || {};
            var closed = tool.closed === true;
            var running = (tool.status === null || tool.status === undefined) && !closed;
            var ok = tool.status === 'ok';
            var step = make(
                'div',
                'kazi-step' + (running ? ' running' : ' completed'),
            );
            var iconWrap = make(
                'div',
                'kazi-step-icon ' + (running ? 'running' : (closed ? '' : (ok ? 'success' : 'error'))),
            );
            var icon = document.createElement('i');
            icon.className = running
                ? 'fas fa-spinner'
                : (closed ? 'fas fa-circle' : (ok ? 'fas fa-check' : 'fas fa-times'));
            iconWrap.appendChild(icon);
            var body = make('div', 'kazi-step-body');
            body.appendChild(make('div', 'kazi-step-label', tool.name || 'action'));
            var detail = running
                ? 'In progress…'
                : (closed ? '' : (tool.duration_ms != null ? String(tool.duration_ms) + ' ms' : (tool.status || '')));
            body.appendChild(make('div', 'kazi-step-detail', detail));
            step.appendChild(iconWrap);
            step.appendChild(body);
            timeline.appendChild(step);
        });
        container.appendChild(timeline);
    }

    function renderParts(container, turn, renderText) {
        var narration = [];
        var answer = [];
        (turn.part_order || []).forEach(function (partId) {
            var part = turn.parts && turn.parts[partId];
            if (!part || !part.text) return;
            if (part.channel === 'narration') {
                narration.push(part.text);
            } else if (part.channel === 'answer' || part.channel === 'pending') {
                answer.push(part.text);
            }
        });
        if (narration.length) {
            var narr = make('div');
            narration.forEach(function (text) {
                var block = make('div', 'turn-narration');
                renderText(block, text);
                narr.appendChild(block);
            });
            container.appendChild(narr);
        }
        if (answer.length) {
            var ans = make('div', 'turn-answer');
            renderText(ans, answer.join(''));
            container.appendChild(ans);
        }
    }

    function approvalPrompt(turn, text) {
        if (!turn || !turn.approvals) return false;
        return Object.keys(turn.approvals).some(function (id) {
            var entry = turn.approvals[id];
            var prompt = entry && entry.open && entry.card && entry.card.prompt_text;
            return typeof prompt === 'string' && prompt &&
                (text === prompt || text.indexOf(prompt) === 0);
        });
    }

    function renderNotices(container, turn, renderText) {
        if (!hasNotices(turn)) return;
        var holder = make('div', 'turn-notices');
        turn.notices.forEach(function (notice) {
            if (!notice || typeof notice.text !== 'string' || !notice.text) return;
            if (approvalPrompt(turn, notice.text)) return;
            var block = make('div', 'turn-notice');
            renderText(block, notice.text);
            holder.appendChild(block);
        });
        if (holder.childNodes && holder.childNodes.length) container.appendChild(holder);
    }

    function formatInput(input) {
        try {
            if (typeof input === 'string') return input;
            return JSON.stringify(input);
        } catch (err) {
            return String(input);
        }
    }

    function renderApprovals(container, turn, renderText) {
        if (!turn || !turn.approvals) return;
        Object.keys(turn.approvals).forEach(function (approvalId) {
            var entry = turn.approvals[approvalId];
            if (!entry || !entry.open || !entry.card) return;
            var card = entry.card;
            var box = make('div', 'card p-2 mb-2 turn-approval-card');
            box.dataset.approvalId = approvalId;
            if (typeof card.prompt_text === 'string' && card.prompt_text) {
                var prompt = make('div', 'turn-approval-prompt');
                renderText(prompt, card.prompt_text);
                if (host.hljs && typeof host.hljs.highlightElement === 'function') {
                    prompt.querySelectorAll('pre code').forEach(function (block) {
                        try {
                            host.hljs.highlightElement(block);
                        } catch (err) {
                            // highlighting is optional
                        }
                    });
                }
                box.appendChild(prompt);
            }
            var calls = Array.isArray(card.calls) ? card.calls : [];
            if (calls.length) {
                var list = make('div', 'turn-approval-calls');
                calls.forEach(function (call) {
                    var name = call && call.name ? String(call.name) : 'action';
                    var line = name + ': ' + formatInput(call && call.input);
                    list.appendChild(make('div', 'turn-approval-call', line));
                });
                box.appendChild(list);
            }
            if (Array.isArray(card.effects) && card.effects.length) {
                var effects = make('div', 'turn-approval-effects');
                card.effects.forEach(function (effect) {
                    effects.appendChild(make('div', null, String(effect)));
                });
                box.appendChild(effects);
            }
            container.appendChild(box);
        });
    }

    function createTurnView(opts) {
        opts = opts || {};
        var getList = opts.getList || function () { return opts.list || null; };
        var getState = opts.getState || function () { return opts.state || null; };
        var renderText = opts.renderText || defaultRenderText;
        var elements = {};
        var savedIds = {};
        var hidden = {};
        var drawnFinals = {};
        // A turn that goes on after a pause goes on in a new row, below the answer to it.
        var pausedTurns = {};
        var drawnUpTo = {};
        var earlierRows = {};
        var folds = {};

        // The turn without what its earlier rows already show.
        function currentStretch(turnId, turn) {
            var from = drawnUpTo[turnId];
            if (!from) return turn;
            var stretch = Object.assign({}, turn);
            stretch.part_order = turn.part_order.slice(from.parts);
            stretch.notices = turn.notices.slice(from.notices);
            stretch.tools = {};
            Object.keys(turn.tools).slice(from.tools).forEach(function (id) {
                stretch.tools[id] = turn.tools[id];
            });
            return stretch;
        }

        function somethingBelow(li) {
            var rows = li.parentNode ? Array.prototype.slice.call(li.parentNode.childNodes) : [];
            return rows.slice(rows.indexOf(li) + 1).some(function (row) {
                return String(row.id || '').indexOf('message-') === 0 ||
                    String(row.className || '').indexOf('turn-item') !== -1;
            });
        }

        function splitAfterPause(turnId, turn) {
            if (turn.paused) {
                pausedTurns[turnId] = true;
                return;
            }
            if (!owns(pausedTurns, turnId)) return;
            delete pausedTurns[turnId];
            var ownReply = turn.final_message_id !== null && turn.final_message_id !== undefined &&
                owns(savedIds, turnId) && String(savedIds[turnId]) !== String(turn.final_message_id);
            if (turn.ended && !ownReply) return;
            var li = elements[turnId];
            if (li && !somethingBelow(li)) return;
            if (li) {
                if (owns(savedIds, turnId)) li.id = 'message-' + savedIds[turnId];
                li.classList.remove('ai-stream-container');
                var content = li.querySelector('.turn-content');
                content.textContent = '';
                drawStretch(content, currentStretch(turnId, turn), {});
                (earlierRows[turnId] = earlierRows[turnId] || []).push(li);
            }
            delete elements[turnId];
            delete savedIds[turnId];
            delete drawnFinals[turnId];
            delete folds[turnId];
            drawnUpTo[turnId] = {
                parts: turn.part_order.length,
                notices: turn.notices.length,
                tools: Object.keys(turn.tools).length
            };
        }

        function drawStretch(content, stretch, fold) {
            renderTools(content, stretch, fold);
            renderParts(content, stretch, renderText);
            renderNotices(content, stretch, renderText);
            renderApprovals(content, stretch, renderText);
        }

        // Gives a saved message to the earlier row that shows it. False when there is none.
        function bindEarlierRow(turnId, messageId) {
            return (earlierRows[turnId] || []).some(function (li) {
                if (li.id) return false;
                li.id = 'message-' + messageId;
                return true;
            });
        }

        function forgetTurn(turnId) {
            (earlierRows[turnId] || []).forEach(function (li) {
                if (li.parentNode) li.parentNode.removeChild(li);
            });
            delete earlierRows[turnId];
            delete pausedTurns[turnId];
            delete drawnUpTo[turnId];
            delete folds[turnId];
            removeTurn(turnId);
        }

        function badge() {
            var wrap = make('div', 'kazi-badge');
            if (host.KAZI_AVATAR_URL) {
                var img = document.createElement('img');
                img.className = 'kazi-badge-avatar';
                img.src = host.KAZI_AVATAR_URL;
                img.alt = '';
                wrap.appendChild(img);
            }
            wrap.appendChild(make('span', null, 'Kazi'));
            return wrap;
        }

        function workingDots() {
            var dots = make('div', 'thinking-dots');
            dots.setAttribute('role', 'img');
            dots.setAttribute('aria-label', 'Kazi is working');
            for (var i = 0; i < 3; i += 1) dots.appendChild(make('span'));
            return dots;
        }

        function ensureTurn(turnId) {
            if (owns(elements, turnId)) return elements[turnId];
            var list = getList();
            if (!list) return null;
            var li = document.createElement('li');
            li.className = 'clearfix kazi-message-item turn-item';
            li.dataset.turnId = turnId;
            var data = make('div', 'message-data');
            var time = make('div', 'time-label');
            try {
                time.textContent = new Date().toLocaleTimeString([], { hour: 'numeric', minute: '2-digit' });
            } catch (err) {
                time.textContent = '';
            }
            data.appendChild(time);
            var msg = make('div', 'message other-message kazi-message');
            msg.appendChild(badge());
            msg.appendChild(make('div', 'kazi-content stream-content turn-content'));
            li.appendChild(data);
            li.appendChild(msg);
            list.appendChild(li);
            elements[turnId] = li;
            return li;
        }

        function removeTurn(turnId) {
            if (!owns(elements, turnId)) return;
            var li = elements[turnId];
            if (li && li.parentNode) li.parentNode.removeChild(li);
            delete elements[turnId];
            delete savedIds[turnId];
            delete drawnFinals[turnId];
        }

        function hideTurns(ids) {
            (ids || []).forEach(function (turnId) {
                hidden[turnId] = true;
                removeTurn(turnId);
            });
        }

        function unhideTurn(turnId) {
            delete hidden[turnId];
        }

        function renderTurn(turnId, whole) {
            splitAfterPause(turnId, whole);
            var turn = currentStretch(turnId, whole);
            if (hidden[turnId] || !isRenderable(turn)) {
                removeTurn(turnId);
                return;
            }
            var li = ensureTurn(turnId);
            if (!li) return;
            var writing = Boolean(turn.started && !turn.ended && !turn.paused &&
                !turn.terminal && !turn.resync_ended && !turn.resume_action);
            li.classList.toggle('ai-stream-container', writing);
            if (turn.final_message_id !== null && turn.final_message_id !== undefined) {
                li.id = 'message-' + turn.final_message_id;
            } else if (owns(savedIds, turnId)) {
                li.id = 'message-' + savedIds[turnId];
            }
            var content = li.querySelector('.turn-content');
            if (!content) return;
            var hasFinal = turn.final_text !== null && turn.final_text !== undefined;
            // A finished reply stays as drawn: redrawing it on every later frame drops a text selection.
            var finalKey = hasFinal ? (isCutOff(turn) ? 'cut:' : 'whole:') + turn.final_text : null;
            if (hasFinal && drawnFinals[turnId] === finalKey) return;
            drawnFinals[turnId] = finalKey;
            content.textContent = '';
            if (hasFinal) {
                var answer = make('div', 'turn-answer');
                renderText(answer, turn.final_text);
                if (host.KaziRender && typeof host.KaziRender.decorateCode === 'function') {
                    host.KaziRender.decorateCode(answer);
                }
                content.appendChild(answer);
            } else {
                drawStretch(content, turn, folds[turnId] = folds[turnId] || {});
            }
            if (isCutOff(turn) && content.childNodes.length) {
                content.appendChild(make('div', 'turn-cutoff', 'Reply cut off.'));
            }
            // A turn never just goes quiet: with nothing to show, its row says how it ended.
            if (turn.terminal && !turn.awaiting_reload && !content.childNodes.length) {
                content.appendChild(make('div', 'turn-ending', ENDINGS[turn.terminal.type]));
            }
            if (writing && !content.childNodes.length) content.appendChild(workingDots());
        }

        function update() {
            var state = getState() || {};
            var turns = state.turns || {};
            Object.keys(elements).forEach(function (turnId) {
                if (!owns(turns, turnId)) forgetTurn(turnId);
            });
            Object.keys(turns).forEach(function (turnId) {
                renderTurn(turnId, turns[turnId]);
            });
        }

        function clear() {
            Object.keys(elements).forEach(function (turnId) {
                removeTurn(turnId);
            });
            elements = {};
            savedIds = {};
            hidden = {};
            earlierRows = {}; // Their messages are drawn again from the saved ones; drawnUpTo stays.
        }

        return {
            update: update,
            clear: clear,
            removeTurn: forgetTurn,
            bindEarlierRow: bindEarlierRow,
            hideTurns: hideTurns,
            unhideTurn: unhideTurn,
            getTurnElement: function (turnId) { return elements[turnId] || null; },
            setSavedId: function (turnId, id) { savedIds[turnId] = id; },
            hasSavedId: function (turnId) { return owns(savedIds, turnId); }
        };
    }

    function normalizeText(text) {
        return String(text == null ? '' : text).replace(/\s+/g, ' ').trim();
    }

    function matchSavedTurn(state, message) {
        if (!state || !state.turns || !message) return null;
        var turns = state.turns;
        var ids = Object.keys(turns);
        if (message.id !== null && message.id !== undefined) {
            for (var i = 0; i < ids.length; i += 1) {
                var turn = turns[ids[i]];
                var terminal = turn && turn.terminal;
                if (terminal && terminal.final_message_id !== null &&
                    terminal.final_message_id !== undefined &&
                    String(terminal.final_message_id) === String(message.id)) {
                    return ids[i];
                }
            }
        }
        var content = normalizeText(message.content);
        if (!content) return null;
        var candidates = ids.filter(function (id) {
            var turn = turns[id];
            return turn && turn.ended && !turn.paused &&
                (turn.final_text === null || turn.final_text === undefined);
        });
        for (var j = candidates.length - 1; j >= 0; j -= 1) {
            var candidate = turns[candidates[j]];
            var visibleAll = '';
            var visibleAnswer = '';
            (candidate.part_order || []).forEach(function (partId) {
                var part = candidate.parts && candidate.parts[partId];
                if (!part || !part.text) return;
                visibleAll += part.text;
                if (part.channel !== 'narration') visibleAnswer += part.text;
            });
            (candidate.notices || []).forEach(function (notice) {
                if (notice && typeof notice.text === 'string') {
                    visibleAll += notice.text;
                    visibleAnswer += notice.text;
                }
            });
            var normalizedAll = normalizeText(visibleAll);
            var normalizedAnswer = normalizeText(visibleAnswer);
            if (normalizedAll && content.indexOf(normalizedAll) === 0) {
                return candidates[j];
            }
            if (normalizedAnswer && content.indexOf(normalizedAnswer) === 0) {
                return candidates[j];
            }
        }
        return null;
    }

    function createTurnSession(opts) {
        opts = opts || {};
        var store = opts.store || host.KaziTurns;
        if (!store) throw new Error('KaziTurns is not loaded');
        var send = opts.send || function () {};
        var reload = opts.reload || function () {};
        var setTimer = opts.setTimeout || function (fn, ms) {
            return host.setTimeout(fn, ms);
        };
        var clearTimer = opts.clearTimeout || function (id) {
            if (host.clearTimeout) host.clearTimeout(id);
        };
        var retryMs = opts.retryMs || RESUME_RETRY_MS;
        var state = store.emptyState();
        var protocol = null;
        var resumable = false;
        var timers = {};
        var sentOnSocket = {};

        function clearRetry(key) {
            if (!owns(timers, key)) return;
            clearTimer(timers[key]);
            delete timers[key];
        }

        function requestResume(turnId) {
            if (!resumable) return false;
            var turns = state.turns || {};
            if (!owns(turns, turnId)) return false;
            var turn = turns[turnId];
            if (!turn || turn.ended) return false;
            if (turn.last_seq === null || turn.last_seq === undefined || turn.last_seq < 0) {
                return false;
            }
            send({
                type: 'turn.resume',
                turn_id: turnId,
                last_seq: turn.last_seq
            });
            sentOnSocket[turnId] = true;
            return true;
        }

        function requestResumes() {
            var turns = state.turns || {};
            Object.keys(turns).forEach(function (turnId) {
                if (owns(sentOnSocket, turnId) || owns(timers, turnId)) return;
                requestResume(turnId);
            });
        }

        function scheduleRetry(turnId) {
            var key = turnId || '__socket__';
            if (owns(timers, key)) return timers[key];
            timers[key] = setTimer(function () {
                if (!owns(timers, key)) return;
                delete timers[key];
                if (turnId) {
                    delete sentOnSocket[turnId];
                    requestResume(turnId);
                } else {
                    sentOnSocket = {};
                    requestResumes();
                }
            }, retryMs);
            return timers[key];
        }

        function feed(frame) {
            var type = frame && frame.type;
            if (type === 'session.ready') {
                protocol = frame.protocol;
                resumable = frame.resumable === true;
                sentOnSocket = {};
                if (protocol === 2 && resumable) requestResumes();
                return { sessionReady: true, protocol: protocol, resumable: resumable };
            }
            if (type === 'turn.resync') {
                state = store.reduce(state, frame);
                if (typeof frame.turn_id === 'string') {
                    delete sentOnSocket[frame.turn_id];
                }
                reload();
                return { resync: true, frame: frame, dropTurn: frame.turn_id };
            }
            var previousState = state;
            state = store.reduce(state, frame);
            if (type === 'error') {
                if (frame.code === 'resume_unavailable') {
                    reload();
                    return { error: frame, action: 'reload', dropTurn: frame.turn_id };
                }
                if (frame.code === 'resume_limited') {
                    var refused = typeof frame.turn_id === 'string' && frame.turn_id
                        ? frame.turn_id : null;
                    scheduleRetry(refused);
                    return { error: frame, action: 'wait_and_retry', turnId: refused };
                }
            }
            if (frame && typeof frame.turn_id === 'string' && frame.turn_id) {
                var beforeTurn = previousState.turns && previousState.turns[frame.turn_id];
                var turn = state.turns && state.turns[frame.turn_id];
                if (turn && (turn.ended ||
                    (beforeTurn && turn.last_seq > beforeTurn.last_seq) ||
                    (turn.resync_state && !turn.resync_running))) {
                    delete sentOnSocket[frame.turn_id];
                }
                if (turn && turn.ended) {
                    clearRetry(frame.turn_id);
                } else if (turn && turn.needs_resume && resumable &&
                           !owns(sentOnSocket, frame.turn_id) &&
                           !owns(timers, frame.turn_id)) {
                    requestResume(frame.turn_id);
                }
            }
            return { error: type === 'error' ? frame : null };
        }

        return {
            getState: function () { return state; },
            getResumable: function () { return resumable; },
            disconnect: function () {
                state = store.onDisconnect(state);
                return state;
            },
            feed: feed,
            requestResumes: requestResumes,
            applySavedText: function (turnId, text) {
                state = store.applyPersistedText(state, turnId, text);
                return state;
            },
            clear: function () {
                Object.keys(timers).forEach(function (key) { clearRetry(key); });
                state = store.emptyState();
                protocol = null;
                resumable = false;
                sentOnSocket = {};
                return state;
            }
        };
    }

    var api = {
        createTurnView: createTurnView,
        create_turn_view: createTurnView,
        createTurnSession: createTurnSession,
        create_turn_session: createTurnSession,
        matchSavedTurn: matchSavedTurn,
        match_saved_turn: matchSavedTurn,
        isCutOff: isCutOff,
        is_cut_off: isCutOff,
        RESUME_RETRY_MS: RESUME_RETRY_MS
    };

    if (typeof module !== 'undefined' && module.exports) module.exports = api;
    if (global) global.KaziTurnView = api;
})(typeof window !== 'undefined' ? window : null);
