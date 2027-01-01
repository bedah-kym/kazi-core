/*
 * Chat frame adapter and turn store for the v2 turn stream.
 * Consumers must not rely on object key order: JS puts integer-like keys
 * first, so only part_order is ordered. seq values are assumed to be safe
 * integers: JS JSON numbers cannot tell 1.0 from 1 or preserve integers
 * beyond 2^53 (the contract only says integer; follow-up).
 */
(function (global) {
    'use strict';

    var TURN_FRAME_TYPES = new Set([
        'turn.started', 'turn.resumed', 'part.started', 'text.delta',
        'part.ended', 'notice', 'tool.started', 'tool.result',
        'approval.requested', 'approval.resolved', 'turn.paused',
        'turn.completed', 'turn.failed', 'turn.cancelled',
        'turn.superseded', 'turn.expired'
    ]);
    var TERMINAL_TYPES = new Set([
        'turn.completed', 'turn.failed', 'turn.cancelled',
        'turn.superseded', 'turn.expired'
    ]);
    var FINAL_CHANNELS = new Set(['narration', 'answer']);
    var CHANNELS = new Set(['narration', 'answer', 'pending']);
    // Same table as stream_reducer.py: only fields the type defines, so an
    // unknown field never drops a frame. applyError checks an error's code.
    var IDENTITY_FIELDS = {
        'part.started': ['part_id', 'channel'],
        'text.delta': ['part_id'],
        'part.ended': ['part_id', 'channel'],
        'approval.requested': ['approval_id'],
        'approval.resolved': ['approval_id'],
        'turn.paused': ['approval_id']
    };
    var RESUME_ACTIONS = {
        resume_unavailable: 'reload',
        resume_limited: 'wait_and_retry'
    };
    var hasOwn = Object.prototype.hasOwnProperty;

    function owns(obj, key) {
        return obj !== null && obj !== undefined && hasOwn.call(obj, key);
    }

    function isObject(value) {
        return value !== null && typeof value === 'object' && !Array.isArray(value);
    }

    function field(obj, key) {
        if (!owns(obj, key)) return null;
        var value = obj[key];
        return value === undefined ? null : value;
    }

    function hasMalformedIdentity(kind, frame) {
        return owns(IDENTITY_FIELDS, kind) && IDENTITY_FIELDS[kind].some(function (key) {
            return owns(frame, key) && typeof frame[key] !== 'string';
        });
    }

    function setOwn(obj, key, value) {
        if (key === '__proto__') {
            Object.defineProperty(obj, key, {
                value: value, writable: true, enumerable: true, configurable: true
            });
        } else {
            obj[key] = value;
        }
    }

    function clone(value) {
        if (Array.isArray(value)) return value.map(clone);
        if (value !== null && typeof value === 'object') {
            var out = {};
            Object.keys(value).forEach(function (key) {
                setOwn(out, key, clone(value[key]));
            });
            return out;
        }
        return value;
    }

    function emptyState() {
        return { connected: true, turns: {}, resume_action: null, resume_error: null };
    }

    function newTurn(turnId) {
        return {
            turn_id: String(turnId), last_seq: -1, applied_seqs: [], started: false,
            ended: false, terminal: null, incomplete: false, needs_resume: false,
            gap: false, gap_seq: -1, parts: {}, part_order: [], part_channels: {},
            notices: [], tools: {}, approvals: {}, paused: false, pause_kind: null,
            approval_id: null, expires_at: null, queued: null, final_text: null,
            final_text_source: null, final_message_id: null, resync_state: null,
            resync_running: false, resync_ended: false, awaiting_reload: false,
            resume_action: null, resume_error: null
        };
    }

    // A pending part takes the channel its ending names, or counts as narration.
    function closePart(part, channel) {
        part.ended = true;
        if (part.channel === 'pending') {
            part.channel = FINAL_CHANNELS.has(channel) ? channel : 'narration';
        }
    }

    function closeParts(turn) {
        Object.keys(turn.parts).forEach(function (partId) {
            closePart(turn.parts[partId], null);
        });
    }

    function closeCallsAndApprovals(turn) {
        Object.keys(turn.tools).forEach(function (callId) {
            var tool = turn.tools[callId];
            if (tool.status == null) tool.closed = true;
        });
        Object.keys(turn.approvals).forEach(function (approvalId) {
            var card = turn.approvals[approvalId];
            if (card.open) {
                card.open = false;
                card.closed_by_terminal = true;
            }
        });
    }

    function applyTurnFrame(turn, frame) {
        var kind = field(frame, 'type');
        var partId, channel, part, text, callId, tool, approvalId, card;
        if (kind === 'turn.started') {
            turn.started = true;
            turn.request_message_id = field(frame, 'request_message_id');
            turn.model = field(frame, 'model');
            turn.user = field(frame, 'user');
            turn.persona = clone(field(frame, 'persona'));
        } else if (kind === 'turn.resumed') {
            turn.started = true;
            turn.paused = false;
            turn.request_message_id = field(frame, 'request_message_id');
        } else if (kind === 'part.started') {
            partId = field(frame, 'part_id');
            channel = field(frame, 'channel');
            if (typeof partId === 'string' && CHANNELS.has(channel) &&
                !owns(turn.parts, partId)) {
                setOwn(turn.part_channels, partId, channel);
                setOwn(turn.parts, partId, { channel: channel, text: '', ended: false });
                turn.part_order.push(partId);
            }
        } else if (kind === 'text.delta') {
            partId = field(frame, 'part_id');
            text = field(frame, 'text');
            part = typeof partId === 'string' && owns(turn.parts, partId)
                ? turn.parts[partId] : null;
            if (part === null && typeof partId === 'string' &&
                owns(turn.part_channels, partId)) {
                channel = turn.part_channels[partId];
                part = { channel: channel, text: '', ended: false };
                setOwn(turn.parts, partId, part);
                turn.part_order.push(partId);
            }
            if (part !== null && typeof text === 'string') part.text += text;
        } else if (kind === 'part.ended') {
            partId = field(frame, 'part_id');
            part = typeof partId === 'string' && owns(turn.parts, partId)
                ? turn.parts[partId] : null;
            if (part !== null) closePart(part, field(frame, 'channel'));
        } else if (kind === 'notice') {
            turn.notices.push(clone(frame));
        } else if (kind === 'tool.started') {
            closeParts(turn);
            callId = field(frame, 'call_id');
            if (typeof callId === 'string') {
                setOwn(turn.tools, callId, {
                    name: field(frame, 'name'), kind: field(frame, 'kind'),
                    status: null, parent_call_id: field(frame, 'parent_call_id')
                });
            }
        } else if (kind === 'tool.result') {
            closeParts(turn);
            callId = field(frame, 'call_id');
            if (typeof callId === 'string') {
                if (!owns(turn.tools, callId)) {
                    setOwn(turn.tools, callId, {
                        name: null, kind: null, status: null, parent_call_id: null
                    });
                }
                tool = turn.tools[callId];
                tool.status = field(frame, 'status');
                tool.duration_ms = field(frame, 'duration_ms');
                if (owns(frame, 'exit_code')) tool.exit_code = frame.exit_code;
                if (owns(frame, 'stopped_early')) tool.stopped_early = frame.stopped_early;
                if (owns(frame, 'no_receipt')) tool.no_receipt = frame.no_receipt;
                ['receipt_id', 'effect', 'target'].forEach(function (key) {
                    if (owns(frame, key)) tool[key] = frame[key];
                });
                (Array.isArray(frame.settled) ? frame.settled : []).forEach(function (earlier) {
                    if (owns(turn.tools, earlier)) turn.tools[earlier].settled = true;
                });
            }
        } else if (kind === 'approval.requested') {
            approvalId = field(frame, 'approval_id');
            if (typeof approvalId === 'string') {
                setOwn(turn.approvals, approvalId, {
                    open: true, decision: null, by: null, card: clone(frame)
                });
            }
        } else if (kind === 'approval.resolved') {
            approvalId = field(frame, 'approval_id');
            card = typeof approvalId === 'string' && owns(turn.approvals, approvalId)
                ? turn.approvals[approvalId] : null;
            if (card !== null && card.open) {
                card.open = false;
                card.decision = field(frame, 'decision');
                card.by = field(frame, 'by');
            }
        } else if (kind === 'turn.paused') {
            closeParts(turn);
            turn.paused = true;
            turn.pause_kind = field(frame, 'pause_kind');
            turn.expires_at = field(frame, 'expires_at');
            turn.approval_id = field(frame, 'approval_id');
        }
    }

    function applyTerminal(turn, frame, gap) {
        closeParts(turn);
        closeCallsAndApprovals(turn);
        turn.ended = true;
        turn.paused = false;
        turn.terminal = clone(frame);
        turn.needs_resume = false;
        turn.resume_action = null;
        turn.resume_error = null;
        var finalText = field(frame, 'final_text');
        var finalId = field(frame, 'final_message_id');
        if (finalId !== null) turn.final_message_id = finalId;
        if (typeof finalText === 'string') {
            turn.final_text = finalText;
            turn.final_text_source = 'terminal';
            turn.incomplete = false;
            turn.awaiting_reload = false;
        } else if (finalId !== null) {
            turn.awaiting_reload = true;
            turn.incomplete = Boolean(gap);
        } else {
            var intentionalEmpty = field(frame, 'type') === 'turn.completed' && !gap;
            turn.incomplete = !intentionalEmpty;
            turn.awaiting_reload = false;
        }
    }

    function applyError(state, frame) {
        var code = field(frame, 'code');
        var action = typeof code === 'string' && owns(RESUME_ACTIONS, code)
            ? RESUME_ACTIONS[code] : null;
        if (action === null) return;
        var turnId = field(frame, 'turn_id');
        var hasTurn = typeof turnId === 'string' && Boolean(turnId);
        if (!hasTurn) {
            if (code === 'resume_limited') {
                state.resume_error = code;
                state.resume_action = action;
            }
            return;
        }
        var turn = owns(state.turns, turnId) ? state.turns[turnId] : null;
        if (turn === null) {
            turn = newTurn(turnId);
            setOwn(state.turns, turnId, turn);
        }
        if (turn.ended) return;
        turn.resume_error = code;
        turn.resume_action = action;
    }

    function reduce(state, frame) {
        if (!isObject(state)) state = emptyState();
        var newState = clone(state);
        if (!owns(newState, 'turns')) newState.turns = {};
        if (!isObject(frame) || field(frame, 'v') !== 2) return newState;
        var kind = field(frame, 'type');
        if (typeof kind !== 'string' || hasMalformedIdentity(kind, frame)) return newState;
        if (kind === 'turn.resync') return applyResync(newState, frame);
        if (kind === 'error') {
            applyError(newState, frame);
            return newState;
        }
        if (kind === 'turn.queued') {
            var queuedId = field(frame, 'turn_id');
            if (typeof queuedId !== 'string' || !queuedId) return newState;
            var queuedTurn = owns(newState.turns, queuedId)
                ? newState.turns[queuedId] : null;
            if (queuedTurn !== null && (queuedTurn.started || queuedTurn.ended)) {
                return newState;
            }
            if (queuedTurn === null) {
                queuedTurn = newTurn(queuedId);
                setOwn(newState.turns, queuedId, queuedTurn);
            }
            queuedTurn.queued = clone(frame);
            return newState;
        }
        var turnId = field(frame, 'turn_id');
        var seq = field(frame, 'seq');
        if (
            typeof turnId !== 'string' || !turnId ||
            typeof seq !== 'number' || !Number.isInteger(seq) || seq < 0
        ) {
            return newState;
        }
        var turn = owns(newState.turns, turnId) ? newState.turns[turnId] : null;
        if (turn === null) {
            turn = newTurn(turnId);
            setOwn(newState.turns, turnId, turn);
        }
        if (turn.terminal !== null || turn.resync_ended) return newState;
        if (TERMINAL_TYPES.has(kind)) {
            var gap = seq > turn.last_seq + 1;
            if (gap) {
                turn.gap = true;
                turn.gap_seq = Math.max(turn.gap_seq, seq);
            }
            turn.last_seq = Math.max(turn.last_seq, seq);
            applyTerminal(turn, frame, gap);
            newState.resume_action = null;
            newState.resume_error = null;
            return newState;
        }
        if (seq <= turn.last_seq) return newState;
        if (turn.resync_running) {
            turn.resync_running = false;
        } else if (seq !== turn.last_seq + 1) {
            turn.gap = true;
            turn.needs_resume = true;
            turn.gap_seq = Math.max(turn.gap_seq, seq);
            return newState;
        }
        turn.applied_seqs.push(seq);
        turn.last_seq = Math.max(turn.last_seq, seq);
        if (turn.needs_resume && seq >= turn.gap_seq) {
            turn.needs_resume = false;
            turn.gap = false;
        }
        if (turn.resume_action !== null) {
            turn.resume_action = null;
            turn.resume_error = null;
        }
        newState.resume_action = null;
        newState.resume_error = null;
        if (TURN_FRAME_TYPES.has(kind)) applyTurnFrame(turn, frame);
        return newState;
    }

    function applyResync(state, frame, persistedText) {
        if (persistedText === undefined) persistedText = null;
        if (!isObject(state)) state = emptyState();
        var newState = clone(state);
        if (!owns(newState, 'turns')) newState.turns = {};
        if (!isObject(frame) || field(frame, 'v') !== 2 ||
            field(frame, 'type') !== 'turn.resync') {
            return newState;
        }
        var turnId = field(frame, 'turn_id');
        var resyncState = field(frame, 'state');
        if (
            typeof turnId !== 'string' || !turnId ||
            ['running', 'paused', 'ended'].indexOf(resyncState) < 0
        ) {
            return newState;
        }
        var turn = owns(newState.turns, turnId) ? newState.turns[turnId] : null;
        if (turn === null) {
            turn = newTurn(turnId);
            setOwn(newState.turns, turnId, turn);
        }
        if (turn.ended) return newState;
        turn.parts = {};
        turn.part_order = [];
        turn.notices = [];
        turn.approvals = {};
        turn.tools = {};
        turn.queued = null;
        turn.paused = resyncState === 'paused';
        turn.resync_state = resyncState;
        turn.resync_running = resyncState === 'running' || resyncState === 'paused';
        turn.needs_resume = false;
        turn.gap = false;
        turn.gap_seq = -1;
        turn.incomplete = false;
        turn.awaiting_reload = false;
        turn.resume_action = null;
        turn.resume_error = null;
        turn.final_message_id = field(frame, 'final_message_id');
        if (resyncState === 'running' && owns(frame, 'active_part')) {
            var active = field(frame, 'active_part');
            var activeId = isObject(active) ? active.part_id : null;
            var activeChannel = isObject(active) ? active.channel : null;
            turn.part_channels = {};
            if (typeof activeId === 'string' && activeId &&
                CHANNELS.has(activeChannel)) {
                setOwn(turn.part_channels, activeId, activeChannel);
            }
        } else if (resyncState !== 'running' && owns(frame, 'active_part')) {
            turn.part_channels = {};
        }
        newState.resume_action = null;
        newState.resume_error = null;
        if (resyncState === 'ended') {
            turn.ended = true;
            turn.resync_ended = true;
            turn.resync_running = false;
            if (field(frame, 'final_message_id') !== null) {
                var source = persistedText !== null ? 'resync' : null;
                turn.final_text = persistedText;
                turn.final_text_source = source;
                turn.awaiting_reload = persistedText === null;
            } else {
                turn.final_text = '';
                turn.final_text_source = 'resync';
            }
        } else {
            turn.final_text = null;
            turn.final_text_source = null;
        }
        return newState;
    }

    function applyReplay(state, frames) {
        var newState = state;
        var list = frames || [];
        for (var i = 0; i < list.length; i += 1) newState = reduce(newState, list[i]);
        return newState;
    }

    function applyPersistedText(state, turnId, text) {
        var newState = clone(state);
        var turns = isObject(newState) && isObject(newState.turns)
            ? newState.turns : {};
        var key = String(turnId);
        var turn = owns(turns, key) ? turns[key] : null;
        if (turn !== null && turn !== undefined) {
            turn.final_text = text === undefined ? null : text;
            turn.final_text_source = 'message';
            turn.incomplete = false;
            turn.awaiting_reload = false;
        }
        return newState;
    }

    function onDisconnect(state) {
        var newState = clone(state);
        newState.connected = false;
        return newState;
    }

    function renderedParts(state, turnId) {
        var turns = isObject(state) && isObject(state.turns) ? state.turns : {};
        var key = String(turnId);
        var turn = owns(turns, key) ? turns[key] : null;
        return turn !== null && turn !== undefined ? clone(turn.parts) : {};
    }

    function answerText(state, turnId) {
        var turns = isObject(state) && isObject(state.turns) ? state.turns : {};
        var key = String(turnId);
        var turn = owns(turns, key) ? turns[key] : null;
        if (turn === null || turn === undefined) return '';
        if (turn.final_text !== null && turn.final_text !== undefined) {
            return turn.final_text;
        }
        var out = '';
        for (var i = 0; i < turn.part_order.length; i += 1) {
            var part = turn.parts[turn.part_order[i]];
            if (part.channel === 'answer') out += part.text;
        }
        return out;
    }

    function pendingText(state, turnId) {
        var turns = isObject(state) && isObject(state.turns) ? state.turns : {};
        var key = String(turnId);
        var turn = owns(turns, key) ? turns[key] : null;
        if (turn === null || turn === undefined) return '';
        var out = '';
        for (var i = 0; i < turn.part_order.length; i += 1) {
            var part = turn.parts[turn.part_order[i]];
            if (part.channel === 'pending') out += part.text;
        }
        return out;
    }

    function narrationText(state, turnId) {
        var turns = isObject(state) && isObject(state.turns) ? state.turns : {};
        var key = String(turnId);
        var turn = owns(turns, key) ? turns[key] : null;
        if (turn === null || turn === undefined) return '';
        var out = '';
        for (var i = 0; i < turn.part_order.length; i += 1) {
            var part = turn.parts[turn.part_order[i]];
            if (part.channel === 'narration') out += part.text;
        }
        return out;
    }

    var api = {
        emptyState: emptyState, empty_state: emptyState, reduce: reduce,
        applyResync: applyResync, apply_resync: applyResync,
        applyReplay: applyReplay, apply_replay: applyReplay,
        applyPersistedText: applyPersistedText, apply_persisted_text: applyPersistedText,
        onDisconnect: onDisconnect, on_disconnect: onDisconnect,
        renderedParts: renderedParts, rendered_parts: renderedParts,
        answerText: answerText, answer_text: answerText,
        pendingText: pendingText, pending_text: pendingText,
        narrationText: narrationText, narration_text: narrationText
    };

    if (typeof module !== 'undefined' && module.exports) module.exports = api;
    if (global) global.KaziTurns = api;
})(typeof window !== 'undefined' ? window : null);
