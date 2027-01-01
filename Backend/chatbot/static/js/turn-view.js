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

    // The reply is there and whole, but a save or a send of the turn did not land: the strip says which.
    function isPartlyDone(turn) {
        var terminal = turn && turn.terminal;
        return Boolean(terminal) && terminal.type === 'turn.failed' &&
            ['effect_missing', 'effect_unknown', 'effect_failed'].indexOf(terminal.reason_code) !== -1;
    }

    function isCutOff(turn) {
        if (!turn) return false;
        var terminal = turn.terminal;
        if (terminal) {
            if (isPartlyDone(turn)) return Boolean(turn.incomplete);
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
        if (turn.ended || turn.terminal) return Boolean(turn.started);
        if (turn.resync_state) return false;
        return Boolean(turn.started || turn.paused);
    }

    // How a step looks and what it says: the words of chatbot/activity_api.py.
    var OUTCOMES = {
        error: ['error', 'Failed'],
        denied: ['cancelled', 'Not allowed, did not run'],
        skipped: ['cancelled', 'Did not run'],
        declined: ['cancelled', 'Declined, did not run'],
        expired: ['cancelled', 'Waited too long, did not run'],
        superseded: ['cancelled', 'Replaced by a newer request, did not run'],
        budget_skipped: ['cancelled', "Did not run: the turn's budget was used up"],
        policy_stopped: ['error', 'Stopped by the safety rules'],
        outcome_unknown: ['pending', 'Outcome unknown']
    };
    var ICONS = {
        running: 'fa-spinner', success: 'fa-check', error: 'fa-times',
        cancelled: 'fa-minus', pending: 'fa-question', '': 'fa-circle'
    };

    function toolName(tool) {
        return String(tool.name || 'action').replace(/_/g, ' ');
    }

    function outcome(tool) {
        if (tool.status === null || tool.status === undefined) {
            return tool.closed === true ? OUTCOMES.outcome_unknown : ['running', 'In progress…'];
        }
        if (Number.isInteger(tool.exit_code) && tool.exit_code !== 0) {
            return ['error', 'Failed, exit code ' + tool.exit_code];
        }
        if (tool.stopped_early === true) return ['error', 'Stopped early'];
        if (tool.stopped_early === null) return ['error', 'Failed or stopped early'];
        if (tool.status === 'ok') {
            if (tool.kind === 'shell' && !Number.isInteger(tool.exit_code)) return ['pending', 'Ran, result not recorded'];
            return tool.no_receipt === true ? ['pending', 'Ran, no receipt'] : ['success', ''];
        }
        // A helper's own call that was refused looks like one that failed.
        if (tool.status === 'error' && tool.parent_call_id) return ['error', 'Failed or did not run'];
        return owns(OUTCOMES, tool.status) ? OUTCOMES[tool.status] : OUTCOMES.outcome_unknown;
    }

    // What the folded line says: one step in full, several as counts, before the names that may be cut.
    function stepsText(tools, ends) {
        var names = tools.map(toolName).join(', ');
        if (tools.length === 1) {
            var said = ends[0][1].replace('Failed, exit code', 'exit');
            return '1 step: ' + names + (said ? ', ' + said.charAt(0).toLowerCase() + said.slice(1) : '');
        }
        // The same groups as Activity's.
        var counts = { failed: 0, stopped: 0, 'did not run': 0, unclear: 0 };
        ends.forEach(function (end) {
            if (end[0] === 'pending' || end[1] === 'Failed or did not run') counts.unclear += 1;
            else if (end[0] === 'error') counts[end[1].indexOf('Failed') === 0 ? 'failed' : 'stopped'] += 1;
            else if (end[0] === 'cancelled') counts['did not run'] += 1;
        });
        return tools.length + ' steps' + Object.keys(counts).map(function (word) {
            return counts[word] ? ', ' + counts[word] + ' ' + word : '';
        }).join('') + ': ' + names;
    }

    function stepIcon(look) {
        var wrap = make('span', 'kazi-step-icon ' + look);
        wrap.appendChild(make('i', 'fas ' + ICONS[look]));
        return wrap;
    }

    // One line for all steps: the running one, or how many there were, how they ended and how long they took.
    function stepsLine(line, tools) {
        var running = tools.filter(function (tool) {
            return (tool.status === null || tool.status === undefined) && tool.closed !== true;
        });
        var ends = tools.map(outcome);
        line.textContent = '';
        if (!running.length) {
            ['error', 'pending', 'cancelled'].some(function (look) {
                if (!ends.some(function (end) { return end[0] === look; })) return false;
                line.appendChild(stepIcon(look));
                return true;
            });
        }
        line.appendChild(make('span', 'kazi-steps-text', running.length
            ? 'Working: ' + toolName(running[running.length - 1])
            : stepsText(tools, ends)));
        var ms = tools.reduce(function (sum, tool) { return sum + (Number(tool.duration_ms) || 0); }, 0);
        if (!running.length && ms) {
            line.appendChild(make('span', 'kazi-step-detail', ms < 1000 ? '<1s' : Math.round(ms / 1000) + 's'));
        }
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
        // Kept while the row lives: a new one on every frame would lose a click, the focus and what is open.
        var timeline = folds.box;
        if (!timeline) {
            timeline = folds.box = make('details', 'kazi-tool-timeline');
            timeline.open = false;
            timeline.appendChild(make('summary', 'kazi-steps-line'));
            timeline.appendChild(make('div'));
        }
        stepsLine(timeline.childNodes[0], Object.keys(turn.tools).map(function (id) { return turn.tools[id] || {}; }));
        var steps = timeline.childNodes[1];
        steps.textContent = '';
        Object.keys(turn.tools).forEach(function (callId) {
            var tool = turn.tools[callId] || {};
            var end = outcome(tool);
            var step = make('div', 'kazi-step' + (end[0] === 'running' ? ' running' : ' completed'));
            var body = make('div', 'kazi-step-body');
            body.appendChild(make('div', 'kazi-step-label', toolName(tool)));
            if (end[1]) body.appendChild(make('div', 'kazi-step-words', end[1]));
            if (tool.duration_ms != null) {
                body.appendChild(make('div', 'kazi-step-detail', String(tool.duration_ms) + ' ms'));
            }
            step.appendChild(stepIcon(end[0]));
            step.appendChild(body);
            steps.appendChild(step);
        });
        if (timeline.parentNode !== container) container.appendChild(timeline);
    }

    // What each save is called when the record shows it, and when it does not.
    var SAVES = {
        create_note: ['note saved', 'saving a note'],
        update_note: ['note changed', 'changing a note'],
        complete_note: ['note marked done', 'marking a note done'],
        archive_note: ['note archived', 'archiving a note'],
        save_contact: ['contact saved', 'saving a contact'],
        set_reminder: ['reminder saved', 'saving a reminder'],
        generate_speech: ['voice note is in the chat', 'sending a voice note'],
        save_skill: ['skill drafted, waiting for an OK', 'drafting a skill'],
        create_itinerary: ['trip saved', 'saving a trip'],
        add_to_itinerary: ['added to the trip', 'adding to a trip'],
        remove_from_itinerary: ['removed from the trip', 'removing from a trip'],
        handoff_to_workflow: ['workflow saved', 'setting up and running a workflow']
    };
    // A send can only be accepted by its service. Nobody can say that it was read, or that it arrived.
    var SENDS = {
        send_email: ['the mail service accepted the email', 'sending an email'],
        send_telegram_message: ['Telegram accepted the message', 'sending a Telegram message'],
        send_telegram_media: ['Telegram accepted the file', 'sending a file on Telegram'],
        send_telegram_keyboard: ['Telegram accepted the message', 'sending a Telegram message'],
        edit_telegram_message: ['Telegram accepted the change', 'changing a Telegram message'],
        delete_telegram_message: ['Telegram accepted the deletion', 'deleting a Telegram message']
    };
    var EFFECTS = {
        verified: 'Verified: ', accepted: 'Sent: ', missing: 'Did not happen: ', failed: 'Not done: ', unknown: 'Not sure: '
    };
    var SHOWN_SAVES = 3;

    function wentWell(tool) {
        return tool.effect === 'verified' || tool.effect === 'accepted';
    }

    function openActivity() {
        var panel = host.contextPanel;
        if (!panel) return;
        if (!panel.isOpen) panel.drawer.open();
        panel.showTab('activity');
    }

    function saveLine(tool) {
        var good = wentWell(tool);
        var line = make('div', 'kazi-save' + (good ? '' : ' warn'));
        var icon = make('i', 'fas ' + (good ? 'fa-check' : 'fa-exclamation-triangle'));
        icon.setAttribute('aria-hidden', 'true');
        line.appendChild(icon);
        var sends = owns(SENDS, tool.name);
        var words = sends ? SENDS[tool.name] : owns(SAVES, tool.name) ? SAVES[tool.name] : [toolName(tool), toolName(tool)];
        var text = make('span', 'kazi-save-text', EFFECTS[tool.effect] + words[good ? 0 : 1]);
        if (tool.target) {
            text.appendChild(make('span', null, ', '));
            text.appendChild(make('span', 'kazi-save-target', /^#\d+$/.test(tool.target) ? tool.target : '\u201c' + tool.target + '\u201d'));
        }
        if (tool.effect === 'unknown') text.appendChild(make('span', null, (sends ? '. It may or may not have gone' : '') + '. Check before you ask again.'));
        line.appendChild(text);
        if (tool.receipt_id) {
            var receipt = make('button', 'kazi-save-receipt', 'Receipt');
            receipt.type = 'button';
            receipt.addEventListener('click', openActivity);
            line.appendChild(receipt);
        }
        return line;
    }

    // The saves of a reply, under its answer: what went wrong first and always open, then up to three in all.
    function saveStrip(tools, turnId) {
        // The server says which tries a later one made up for (orchestration/endings.py).
        var saves = tools.filter(function (tool) { return tool && owns(EFFECTS, tool.effect) && tool.settled !== true; });
        if (!saves.length) return null;
        var wrong = saves.filter(function (tool) { return !wentWell(tool); });
        var open = Math.max(SHOWN_SAVES, wrong.length);
        saves = wrong.concat(saves.filter(wentWell));
        var box = make('div', 'kazi-saves');
        var into = box;
        saves.forEach(function (tool, at) {
            if (at === open) {
                into = make('details', 'kazi-saves-more');
                into.appendChild(make('summary', null, 'and ' + (saves.length - open) + ' more'));
                box.appendChild(into);
            }
            into.appendChild(saveLine(tool));
        });
        box.shownSaves = { turn: turnId, tools: tools };
        return box;
    }

    // A later call made up for these. A row from before a question is not drawn again, so its lines go here.
    function dropSettled(list, turnId, ids) {
        Array.prototype.slice.call(list.querySelectorAll('.kazi-saves')).forEach(function (box) {
            var shown = box.shownSaves;
            if (!shown || String(shown.turn) !== String(turnId)) return;
            var gone = shown.tools.filter(function (tool) { return tool.settled !== true && ids.indexOf(tool.call_id) !== -1; });
            if (!gone.length) return;
            gone.forEach(function (tool) { tool.settled = true; });
            var more = box.querySelector('.kazi-saves-more');
            var strip = saveStrip(shown.tools, turnId);
            var still = strip && strip.querySelector('.kazi-saves-more');
            if (still) still.open = Boolean(more && more.open);
            if (strip) box.parentNode.insertBefore(strip, box);
            box.parentNode.removeChild(box);
        });
    }

    // Everyone in the room gets the live frames. What a save was about is for the person who asked.
    function liveStrip(turn, turnId) {
        var mine = Boolean(turn.user) && turn.user === host.usernameGlobal;
        return saveStrip(Object.keys(turn.tools || {}).map(function (id) {
            return Object.assign({}, turn.tools[id], { call_id: id }, mine ? {} : { target: '', receipt_id: null }); // as after a reload
        }), turnId);
    }

    // The history gives a step its target only for the person who asked.
    function savedStrip(steps, turnId) {
        return Array.isArray(steps) ? saveStrip(steps, turnId) : null;
    }

    // The same line for a reply that comes from the saved messages.
    function savedSteps(steps) {
        if (!Array.isArray(steps) || !steps.length) return null;
        var box = make('div');
        renderTools(box, { tools: Object.assign({}, steps) }, {});
        return box.childNodes[0];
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
        var pauses = {};
        var drawnUpTo = {};
        var earlierRows = {};
        var folds = {};

        function countsOf(turn) {
            return {
                parts: turn.part_order.length,
                notices: turn.notices.length,
                tools: Object.keys(turn.tools).length
            };
        }

        function goesPast(a, b) {
            return a.parts > b.parts || a.notices > b.notices || a.tools > b.tools;
        }

        // The turn without what its earlier rows show, up to `to` when that is given.
        function currentStretch(turnId, turn, to) {
            var from = drawnUpTo[turnId] || { parts: 0, notices: 0, tools: 0 };
            to = to || {};
            var stretch = Object.assign({}, turn);
            stretch.part_order = turn.part_order.slice(from.parts, to.parts);
            stretch.notices = turn.notices.slice(from.notices, to.notices);
            stretch.tools = {};
            Object.keys(turn.tools).slice(from.tools, to.tools).forEach(function (id) {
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
            var now = countsOf(turn);
            // A resync empties the turn, so older counts no longer say anything.
            if (drawnUpTo[turnId] && goesPast(drawnUpTo[turnId], now)) delete drawnUpTo[turnId];
            if (pauses[turnId] && goesPast(pauses[turnId], now)) delete pauses[turnId];
            var pause = pauses[turnId];
            if (turn.paused) {
                if (pause && !pause.answered) return;
                if (pause) splitAt(turnId, turn, pause);
                pauses[turnId] = now;
                return;
            }
            if (!pause) return;
            pause.answered = true;
            var li = elements[turnId];
            var below = !li || somethingBelow(li);
            var past = goesPast(now, pause);
            if (turn.ended) {
                delete pauses[turnId];
                var finalId = turn.final_message_id;
                if (finalId === null || finalId === undefined) {
                    if (!past) return;
                } else if (!below || !(past || (owns(savedIds, turnId) &&
                    String(savedIds[turnId]) !== String(finalId)))) {
                    return;
                }
            } else if (!below) {
                return; // The answer may still arrive, after a reconnect: split then.
            }
            delete pauses[turnId];
            splitAt(turnId, turn, pause);
        }

        function splitAt(turnId, turn, pause) {
            var li = elements[turnId];
            if (li) {
                if (owns(savedIds, turnId)) li.id = 'message-' + savedIds[turnId];
                li.classList.remove('ai-stream-container');
                var content = li.querySelector('.turn-content');
                content.textContent = '';
                var stretch = currentStretch(turnId, turn, pause);
                stretch.approvals = {}; // An open card belongs to the row below.
                Object.keys(turn.approvals || {}).forEach(function (id) {
                    if (!turn.approvals[id].open) stretch.approvals[id] = turn.approvals[id];
                });
                drawStretch(content, stretch, folds[turnId] || {});
                var saved = liveStrip(stretch, turnId);
                if (saved) content.appendChild(saved);
                // After a resync the question is drawn from its saved message, and this part is empty.
                if (content.childNodes.length) (earlierRows[turnId] = earlierRows[turnId] || []).push(li);
                else if (li.parentNode) li.parentNode.removeChild(li);
            }
            delete elements[turnId];
            delete savedIds[turnId];
            delete drawnFinals[turnId];
            delete folds[turnId];
            drawnUpTo[turnId] = { parts: pause.parts, notices: pause.notices, tools: pause.tools };
        }

        function drawStretch(content, stretch, fold) {
            renderTools(content, stretch, fold);
            renderParts(content, stretch, renderText);
            renderNotices(content, stretch, renderText);
            renderApprovals(content, stretch, renderText);
        }

        // Gives a saved question to the row that shows it. False when there is none.
        function bindEarlierRow(turnId, messageId) {
            var bound = (earlierRows[turnId] || []).some(function (li) {
                if (li.id) return false;
                li.id = 'message-' + messageId;
                return true;
            });
            if (bound) return true;
            if (!pauses[turnId] || !pauses[turnId].answered || !elements[turnId] || owns(savedIds, turnId)) return false;
            savedIds[turnId] = messageId;
            elements[turnId].id = 'message-' + messageId;
            return true;
        }

        // A reply already drawn from its saved message, on a page that did not see the whole turn.
        function drawnElsewhere(turnId, messageId) {
            var list = getList();
            return Boolean(list) && Array.prototype.some.call(list.childNodes, function (row) {
                return row.id === 'message-' + messageId && row !== elements[turnId];
            });
        }

        function forgetTurn(turnId) {
            (earlierRows[turnId] || []).forEach(function (li) {
                if (li.parentNode) li.parentNode.removeChild(li);
            });
            delete earlierRows[turnId];
            delete pauses[turnId];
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

        function settle(turnId, ids) {
            var list = getList();
            if (list && Array.isArray(ids)) dropSettled(list, turnId, ids);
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
            if (turn.final_message_id !== null && turn.final_message_id !== undefined &&
                drawnElsewhere(turnId, turn.final_message_id)) {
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
            if (host.KaziSound) host.KaziSound.drawn(li);
            var content = li.querySelector('.turn-content');
            if (!content) return;
            var hasFinal = turn.final_text !== null && turn.final_text !== undefined;
            // A finished reply stays as drawn: redrawing it on every later frame drops a text selection.
            var finalKey = hasFinal ? (isCutOff(turn) ? 'cut:' : 'whole:') + turn.final_text : null;
            if (hasFinal && drawnFinals[turnId] === finalKey) return;
            drawnFinals[turnId] = finalKey;
            var fold = folds[turnId] = folds[turnId] || {};
            var more = content.querySelector('.kazi-saves-more');
            var moreOpen = Boolean(more && more.open);
            Array.prototype.slice.call(content.childNodes).forEach(function (node) {
                if (node !== fold.box) content.removeChild(node);
            });
            if (hasFinal) renderTools(content, turn, fold);
            if (hasFinal && !normalizeText(turn.final_text)) {
                // No words: the ending below says so.
            } else if (hasFinal) {
                var answer = make('div', 'turn-answer');
                renderText(answer, turn.final_text);
                if (host.KaziRender && typeof host.KaziRender.decorateCode === 'function') {
                    host.KaziRender.decorateCode(answer);
                }
                content.appendChild(answer);
            } else {
                drawStretch(content, turn, fold);
            }
            // Steps alone are not a reply.
            var silent = !Array.prototype.some.call(content.childNodes, function (node) { return node !== fold.box; });
            if (isCutOff(turn) && !silent) {
                content.appendChild(make('div', 'turn-cutoff', 'Reply cut off.'));
            }
            // A turn never just goes quiet: with no reply to show, its row says how it ended.
            if (turn.terminal && !turn.awaiting_reload && silent) {
                content.appendChild(make('div', 'turn-ending', ENDINGS[turn.terminal.type]));
            }
            var saves = writing ? null : liveStrip(turn, turnId);
            if (saves) content.appendChild(saves);
            more = moreOpen && content.querySelector('.kazi-saves-more');
            if (more) more.open = true;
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
            settle: settle,
            unhideTurn: unhideTurn,
            getTurnElement: function (turnId) { return elements[turnId] || null; },
            setSavedId: function (turnId, id) { savedIds[turnId] = id; },
            hasSavedId: function (turnId) { return owns(savedIds, turnId); },
            // What the live row shows of a turn, and whether there is anything to show.
            stretch: currentStretch,
            isSplit: function (turnId) { return owns(drawnUpTo, turnId); },
            shows: function (turnId, turn) {
                return !hidden[turnId] && isRenderable(currentStretch(turnId, turn));
            }
        };
    }

    function normalizeText(text) {
        return String(text == null ? '' : text).replace(/\s+/g, ' ').trim();
    }

    // A notice can come before the text it stands with, and the turn does not say which was first.
    function holdsNoticeAndText(turn, content) {
        var texts = (turn.part_order || []).map(function (id) { return (turn.parts && turn.parts[id]) || {}; })
            .filter(function (part) { return part.channel !== 'narration'; })
            .map(function (part) { return normalizeText(part.text); }).filter(Boolean);
        var notices = (turn.notices || []).map(function (notice) {
            return normalizeText(notice && notice.text);
        }).filter(Boolean);
        return texts.length > 0 && notices.length > 0 && content.indexOf(notices[0]) === 0 &&
            texts.concat(notices).every(function (piece) { return content.indexOf(piece) !== -1; });
    }

    // Whether a saved text is what this stretch of a turn shows, or starts with it.
    function fitsSavedText(turn, text) {
        var content = normalizeText(text);
        var visibleAll = '';
        var visibleAnswer = '';
        (turn.part_order || []).forEach(function (partId) {
            var part = turn.parts && turn.parts[partId];
            if (!part || !part.text) return;
            visibleAll += part.text;
            if (part.channel !== 'narration') visibleAnswer += part.text;
        });
        (turn.notices || []).forEach(function (notice) {
            if (notice && typeof notice.text === 'string') {
                visibleAll += notice.text;
                visibleAnswer += notice.text;
            }
        });
        return [visibleAll, visibleAnswer].map(normalizeText).some(function (seen) {
            return Boolean(seen) && content.indexOf(seen) === 0;
        }) || holdsNoticeAndText(turn, content);
    }

    // `stretchOf` (the view's) leaves out what earlier rows of the turn already show.
    function matchSavedTurn(state, message, stretchOf) {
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
        var candidates = ids.filter(function (id) {
            var turn = turns[id];
            return turn && turn.ended && !turn.paused &&
                (turn.final_text === null || turn.final_text === undefined);
        });
        for (var j = candidates.length - 1; j >= 0; j -= 1) {
            var candidate = turns[candidates[j]];
            if (stretchOf) candidate = stretchOf(candidates[j], candidate);
            if (fitsSavedText(candidate, message.content)) return candidates[j];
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
        fitsSavedText: fitsSavedText,
        savedSteps: savedSteps,
        savedStrip: savedStrip,
        isCutOff: isCutOff,
        isPartlyDone: isPartlyDone,
        is_cut_off: isCutOff,
        RESUME_RETRY_MS: RESUME_RETRY_MS
    };

    if (typeof module !== 'undefined' && module.exports) module.exports = api;
    if (global) global.KaziTurnView = api;
})(typeof window !== 'undefined' ? window : null);
