"""Today's chat page on stream v2, live replies and #459 scrolling.

Runs the shipped ``turn-store.js``, ``turn-view.js``, ``main.js`` and
``ai-assistant.js`` under Node with a small fake DOM, and guards the template
wiring. The real-browser scroll cases live in ``e2e/harness/scroll.js``.
"""
from __future__ import annotations

import json
import os
import shutil
import unittest
from pathlib import Path

from django.test import SimpleTestCase

from tests.turn_store_node import run_node

HERE = Path(__file__).resolve().parent
STATIC_JS = HERE / "static" / "js"
TEMPLATE = HERE / "templates" / "chatbot" / "chatbase.html"
CSS = HERE / "static" / "css" / "chatbase.css"
STORE = STATIC_JS / "turn-store.js"
VIEW = STATIC_JS / "turn-view.js"
MAIN = STATIC_JS / "main.js"
ASSISTANT = STATIC_JS / "ai-assistant.js"


def _ci_is_set(environ):
    value = environ.get("CI")
    if value is None:
        return False
    value = str(value).strip().lower()
    return bool(value) and value not in ("false", "0")


def _require_node(which=None, environ=None):
    which = which or shutil.which
    env = os.environ if environ is None else environ
    node = which("node")
    if node:
        return node
    if _ci_is_set(env):
        raise AssertionError(
            "node is required for the today-page v2 JS tests when CI is set",
        )
    raise unittest.SkipTest("node is not installed and CI is not set")


NODE_RUNNER = r"""
const fs = require('fs');
const vm = require('vm');
const input = JSON.parse(fs.readFileSync(0, 'utf8'));
const out = {};

function FakeText(doc, text) {
    this.nodeType = 3;
    this.ownerDocument = doc;
    this.parentNode = null;
    this._text = String(text);
}
Object.defineProperty(FakeText.prototype, 'textContent', {
    get() { return this._text; },
    set(value) { this._text = String(value); },
});

function FakeElement(tag, doc) {
    this.nodeType = 1;
    this.tagName = String(tag).toUpperCase();
    this.ownerDocument = doc;
    this.childNodes = [];
    this.parentNode = null;
    this.attributes = {};
    this.dataset = {};
    this.style = {};
    this.className = '';
    this.id = '';
    this.value = '';
    this._innerHTML = '';
    this._listeners = {};
    this.scrollTop = 0;
    this.scrollHeight = 0;
    this.clientHeight = 0;
    const el = this;
    this.classList = {
        add() {
            Array.prototype.slice.call(arguments).forEach(function (name) {
                if (name && !el.classList.contains(name)) {
                    el.className = (el.className ? el.className + ' ' : '') + name;
                }
            });
        },
        remove() {
            const names = Array.prototype.slice.call(arguments);
            names.forEach(function (name) {
                const kept = String(el.className || '').split(/\s+/).filter(function (part) {
                    return part && part !== name;
                });
                el.className = kept.join(' ');
            });
        },
        contains(name) {
            return String(el.className || '').split(/\s+/).indexOf(name) !== -1;
        },
        toggle(name, force) {
            const want = force === undefined ? !el.classList.contains(name) : !!force;
            if (want) el.classList.add(name); else el.classList.remove(name);
            return want;
        },
    };
}

function serializeHtmlNode(node) {
    if (node.nodeType === 3) {
        return String(node.textContent)
            .replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;');
    }
    if (node.nodeType !== 1) return '';
    const tag = node.tagName.toLowerCase();
    let attrs = '';
    if (node.className) attrs += ' class="' + node.className + '"';
    if (node.id) attrs += ' id="' + node.id + '"';
    return '<' + tag + attrs + '>' + node.childNodes.map(serializeHtmlNode).join('') + '</' + tag + '>';
}

Object.defineProperty(FakeElement.prototype, 'innerHTML', {
    get() {
        if (this._innerHTML) return this._innerHTML;
        return this.childNodes.map(serializeHtmlNode).join('');
    },
    set(value) {
        const text = String(value);
        this._innerHTML = text;
        if (this.ownerDocument && this.ownerDocument._writes) {
            this.ownerDocument._writes.push({
                kind: 'innerHTML', tag: this.tagName, id: this.id,
                className: this.className, value: text,
            });
        }
        this.childNodes.forEach(function (child) { child.parentNode = null; });
        this.childNodes = [];
    },
});

Object.defineProperty(FakeElement.prototype, 'textContent', {
    get() {
        return this.childNodes.map(function (child) { return child.textContent; }).join('');
    },
    set(value) {
        this.childNodes.forEach(function (child) { child.parentNode = null; });
        this.childNodes = [];
        this._innerHTML = '';
        const text = value == null ? '' : String(value);
        if (text !== '') this.appendChild(new FakeText(this.ownerDocument, text));
    },
});

Object.defineProperty(FakeElement.prototype, 'children', {
    get() { return this.childNodes.filter(function (c) { return c.nodeType === 1; }); },
});
Object.defineProperty(FakeElement.prototype, 'firstChild', {
    get() { return this.childNodes.length ? this.childNodes[0] : null; },
});
Object.defineProperty(FakeElement.prototype, 'lastChild', {
    get() { return this.childNodes.length ? this.childNodes[this.childNodes.length - 1] : null; },
});

FakeElement.prototype.appendChild = function (child) {
    if (child == null) return child;
    if (typeof child === 'string') child = new FakeText(this.ownerDocument, child);
    if (child.parentNode) child.parentNode.removeChild(child);
    child.parentNode = this;
    this.childNodes.push(child);
    this._innerHTML = '';
    return child;
};
FakeElement.prototype.append = function () {
    for (const child of arguments) this.appendChild(child);
};
FakeElement.prototype.insertBefore = function (child, ref) {
    if (typeof child === 'string') child = new FakeText(this.ownerDocument, child);
    if (!ref) return this.appendChild(child);
    const index = this.childNodes.indexOf(ref);
    if (index === -1) return this.appendChild(child);
    if (child.parentNode) child.parentNode.removeChild(child);
    child.parentNode = this;
    this.childNodes.splice(index, 0, child);
    return child;
};
FakeElement.prototype.removeChild = function (child) {
    const index = this.childNodes.indexOf(child);
    if (index !== -1) {
        this.childNodes.splice(index, 1);
        child.parentNode = null;
    }
    return child;
};
FakeElement.prototype.remove = function () {
    if (this.parentNode) this.parentNode.removeChild(this);
};
FakeElement.prototype.setAttribute = function (name, value) {
    name = String(name); value = String(value);
    this.attributes[name] = value;
    if (name === 'id') this.id = value;
    if (name === 'class') this.className = value;
};
FakeElement.prototype.getAttribute = function (name) {
    name = String(name);
    if (Object.prototype.hasOwnProperty.call(this.attributes, name)) return this.attributes[name];
    if (name === 'id' && this.id) return this.id;
    if (name === 'class' && this.className) return this.className;
    return null;
};
FakeElement.prototype.addEventListener = function (type, fn) {
    (this._listeners[type] = this._listeners[type] || []).push(fn);
};
FakeElement.prototype.removeEventListener = function () {};
FakeElement.prototype.insertAdjacentHTML = function (position, html) {
    if (this.ownerDocument && this.ownerDocument._writes) {
        this.ownerDocument._writes.push({
            kind: 'insertAdjacentHTML', position: String(position),
            tag: this.tagName, value: String(html),
        });
    }
};
FakeElement.prototype.querySelectorAll = function (selector) {
    const found = [];
    collectDescendants(this, found);
    return found.filter(function (el) { return matchesSelector(el, selector); });
};
FakeElement.prototype.querySelector = function (selector) {
    return this.querySelectorAll(selector)[0] || null;
};

function collectDescendants(el, found) {
    for (const child of el.childNodes) {
        if (child.nodeType === 1) {
            found.push(child);
            collectDescendants(child, found);
        }
    }
}
function matchesSimple(el, part) {
    if (!part || part === '*') return true;
    let rest = part;
    const idMatch = rest.match(/#([\w-]+)/);
    if (idMatch && el.id !== idMatch[1]) return false;
    const classes = rest.match(/\.[\w-]+/g) || [];
    for (const cls of classes) {
        if (!el.classList.contains(cls.slice(1))) return false;
    }
    const tag = rest.match(/^([a-zA-Z][\w-]*)/);
    if (tag && el.tagName !== tag[1].toUpperCase()) return false;
    return true;
}
function matchesSelector(el, selector) {
    const parts = String(selector).trim().split(/\s+/);
    if (!matchesSimple(el, parts[parts.length - 1])) return false;
    let ancestor = el.parentNode;
    for (let i = parts.length - 2; i >= 0; i -= 1) {
        while (ancestor && ancestor.nodeType === 1 && !matchesSimple(ancestor, parts[i])) {
            ancestor = ancestor.parentNode;
        }
        if (!ancestor || ancestor.nodeType !== 1) return false;
        ancestor = ancestor.parentNode;
    }
    return true;
}

function createDocument() {
    const doc = {
        _writes: [],
        _listeners: {},
        cookie: '',
        readyState: 'complete',
        body: null,
        documentElement: null,
        createElement(tag) { return new FakeElement(tag, doc); },
        createTextNode(text) { return new FakeText(doc, text); },
        getElementById(id) {
            for (const el of allElements(doc)) if (el.id === id) return el;
            return null;
        },
        querySelectorAll(selector) {
            return allElements(doc).filter(function (el) { return matchesSelector(el, selector); });
        },
        querySelector(selector) {
            return doc.querySelectorAll(selector)[0] || null;
        },
        addEventListener(type, fn) {
            (doc._listeners[type] = doc._listeners[type] || []).push(fn);
        },
        removeEventListener() {},
    };
    doc.documentElement = new FakeElement('html', doc);
    doc.body = new FakeElement('body', doc);
    doc.documentElement.appendChild(doc.body);
    return doc;
}
function allElements(doc) {
    const found = [doc.documentElement];
    collectDescendants(doc.documentElement, found);
    return found;
}

function makeEnv() {
    const doc = createDocument();
    const sandbox = {
        document: doc,
        console: { log() {}, warn() {}, error() {}, debug() {}, info() {} },
        setTimeout() { return 0; },
        clearTimeout() {},
        setInterval() { return 0; },
        clearInterval() {},
        requestAnimationFrame(fn) { sandbox.__raf.push(fn); return sandbox.__raf.length; },
        cancelAnimationFrame() {},
        Date,
        Math,
        JSON,
        Object,
        Array,
        String,
        Number,
        Boolean,
        RegExp,
        Error,
        Promise,
        URL,
        encodeURIComponent,
        decodeURIComponent,
        location: { href: 'http://localhost/', origin: 'http://localhost', protocol: 'http:', host: 'localhost' },
        navigator: { userAgent: '', clipboard: { writeText() { return Promise.resolve(); } } },
        localStorage: { getItem() { return null; }, setItem() {} },
        WebSocket: { OPEN: 1, CLOSED: 3, CONNECTING: 0, CLOSING: 2 },
        fetch() { return Promise.resolve({ json() { return Promise.resolve({}); } }); },
        addEventListener() {},
        removeEventListener() {},
        __raf: [],
    };
    sandbox.window = sandbox;
    sandbox.globalThis = sandbox;
    sandbox.self = sandbox;
    vm.createContext(sandbox);
    return { doc, sandbox };
}

function loadSource(sandbox, source, name) {
    vm.runInContext(source, sandbox, { filename: name });
}

function loadViewEnv(storeSource, viewSource) {
    const env = makeEnv();
    loadSource(env.sandbox, storeSource, 'turn-store.js');
    loadSource(env.sandbox, viewSource, 'turn-view.js');
    return env;
}

function feed(session, view, frames) {
    let last = null;
    for (const frame of frames) {
        last = session.feed(frame);
    }
    if (view) view.update();
    return last;
}

function snapshot(env, list) {
    const items = list.children.filter(function (el) {
        return String(el.className || '').indexOf('turn-item') !== -1;
    });
    return {
        count: items.length,
        ids: items.map(function (el) { return el.id || ''; }),
        text: items.map(function (el) { return el.textContent; }),
        html: items.map(function (el) { return serializeHtmlNode(el); }),
        narration: list.querySelectorAll('.turn-narration').map(function (el) {
            return { text: el.textContent, className: el.className };
        }),
        answers: list.querySelectorAll('.turn-answer').map(function (el) {
            return el.textContent;
        }),
        timeline: list.querySelectorAll('.kazi-tool-timeline').map(function (el) {
            return el.textContent;
        }),
        cards: list.querySelectorAll('.turn-approval-card').map(function (el) {
            return el.textContent;
        }),
        cutoff: list.querySelectorAll('.turn-cutoff').map(function (el) {
            return el.textContent;
        }),
        notices: list.querySelectorAll('.turn-notice').map(function (el) {
            return el.textContent;
        }),
    };
}

function runViewCases() {
    const storeSource = input.store;
    const viewSource = input.view;
    const result = {};

    function setup() {
        const env = loadViewEnv(storeSource, viewSource);
        const sandbox = env.sandbox;
        const list = env.doc.createElement('ul');
        env.doc.body.appendChild(list);
        const api = sandbox.KaziTurnView;
        const store = sandbox.KaziTurns;
        const sent = [];
        const reloads = [];
        const timers = [];
        const session = api.createTurnSession({
            store: store,
            send(frame) { sent.push(frame); },
            reload() { reloads.push(1); },
            setTimeout(fn, ms) {
                const entry = { fn: fn, ms: ms, cleared: false };
                timers.push(entry);
                return timers.length;
            },
            clearTimeout(id) {
                if (timers[id - 1]) timers[id - 1].cleared = true;
            },
        });
        const view = api.createTurnView({
            getList() { return list; },
            getState() { return session.getState(); },
        });
        return {
            env, sandbox, list, api, store, session, view, sent, reloads, timers,
            feed(frames) { return feed(session, view, frames); },
            snap() { return snapshot(env, list); },
        };
    }

    // streamed answer: a pending part's text appears at once and grows
    {
        const t = setup();
        const tid = 't-stream';
        const started = { v: 2, type: 'turn.started', turn_id: tid, seq: 0,
            request_message_id: 1, model: 'm', user: 'alice', persona: null };
        t.feed([started,
            { v: 2, type: 'part.started', turn_id: tid, seq: 1, part_id: 'p0', channel: 'pending' },
            { v: 2, type: 'text.delta', turn_id: tid, seq: 2, part_id: 'p0', text: 'Hel' }]);
        const during = t.snap();
        t.feed([
            { v: 2, type: 'text.delta', turn_id: tid, seq: 3, part_id: 'p0', text: 'lo' },
            { v: 2, type: 'part.ended', turn_id: tid, seq: 4, part_id: 'p0', channel: 'answer' },
            { v: 2, type: 'turn.completed', turn_id: tid, seq: 5,
              final_message_id: 7, final_text: 'Hello', end_reason: 'finished' },
        ]);
        result.streamed_answer = { during, after: t.snap() };
    }

    // narration apart, tool timeline, and narration gone from the saved answer
    {
        const t = setup();
        const tid = 't-narr';
        const started = { v: 2, type: 'turn.started', turn_id: tid, seq: 0,
            request_message_id: 1, model: 'm', user: 'alice', persona: null };
        t.feed([started,
            { v: 2, type: 'part.started', turn_id: tid, seq: 1, part_id: 'p0', channel: 'narration' },
            { v: 2, type: 'text.delta', turn_id: tid, seq: 2, part_id: 'p0', text: 'Checking.' },
            { v: 2, type: 'part.ended', turn_id: tid, seq: 3, part_id: 'p0', channel: 'narration' },
            { v: 2, type: 'tool.started', turn_id: tid, seq: 4, call_id: 'c1',
              name: 'get_weather', kind: 'tool', summary: 'city: Paris' },
            { v: 2, type: 'tool.result', turn_id: tid, seq: 5, call_id: 'c1',
              status: 'ok', duration_ms: 12 },
            { v: 2, type: 'part.started', turn_id: tid, seq: 6, part_id: 'p1', channel: 'answer' },
            { v: 2, type: 'text.delta', turn_id: tid, seq: 7, part_id: 'p1', text: 'It is 22C.' }]);
        const live = t.snap();
        t.feed([{ v: 2, type: 'part.ended', turn_id: tid, seq: 8, part_id: 'p1', channel: 'answer' },
            { v: 2, type: 'turn.completed', turn_id: tid, seq: 9,
              final_message_id: 9, final_text: 'It is 22C.', end_reason: 'finished' }]);
        result.narration_apart = { live, saved: t.snap() };
    }

    // an approval pause shows the card; answering carries on in the same reply
    {
        const t = setup();
        const tid = 't-pause';
        t.feed([
            { v: 2, type: 'turn.started', turn_id: tid, seq: 0,
              request_message_id: 1, model: 'm', user: 'alice', persona: null },
            { v: 2, type: 'notice', turn_id: tid, seq: 1, kind: 'info',
              text: 'I would like to run command: ls (yes / no)' },
            { v: 2, type: 'approval.requested', turn_id: tid, seq: 2,
              approval_id: 'a1b2c3d4', owner: 'alice',
              prompt_text: 'I would like to run command: ls (yes / no)',
              calls: [{ call_id: 'c1', name: 'run_command',
                input: { command: 'ls' }, effects: null }],
              effects: null, tier: 'bounded', expires_at: null },
            { v: 2, type: 'turn.paused', turn_id: tid, seq: 3,
              pause_kind: 'approval', expires_at: null, approval_id: 'a1b2c3d4' },
        ]);
        const paused = t.snap();
        t.feed([
            { v: 2, type: 'approval.resolved', turn_id: tid, seq: 4,
              approval_id: 'a1b2c3d4', decision: 'approved', by: 'alice' },
            { v: 2, type: 'turn.resumed', turn_id: tid, seq: 5,
              request_message_id: 2 },
            { v: 2, type: 'part.started', turn_id: tid, seq: 6, part_id: 'p0', channel: 'answer' },
            { v: 2, type: 'text.delta', turn_id: tid, seq: 7, part_id: 'p0', text: 'Done.' },
            { v: 2, type: 'turn.completed', turn_id: tid, seq: 8,
              final_message_id: 12, final_text: 'Done.', end_reason: 'finished' },
        ]);
        result.pause_then_answer = { paused, resumed: t.snap() };
    }

    // a stopped reply keeps what was shown and its stop notice
    {
        const t = setup();
        const tid = 't-stop';
        const stopLine = '\n\n[Harness: you stopped this turn while the reply was being written. Nothing after that ran.]';
        t.feed([
            { v: 2, type: 'turn.started', turn_id: tid, seq: 0,
              request_message_id: 1, model: 'm', user: 'alice', persona: null },
            { v: 2, type: 'part.started', turn_id: tid, seq: 1, part_id: 'p0', channel: 'pending' },
            { v: 2, type: 'text.delta', turn_id: tid, seq: 2, part_id: 'p0', text: 'Half a' },
            { v: 2, type: 'notice', turn_id: tid, seq: 3, kind: 'info', text: stopLine },
            { v: 2, type: 'turn.cancelled', turn_id: tid, seq: 4,
              reason: 'user_cancel', partial: true },
        ]);
        result.stop = t.snap();
    }

    // a provider failure is marked as cut off
    {
        const t = setup();
        const tid = 't-fail';
        t.feed([
            { v: 2, type: 'turn.started', turn_id: tid, seq: 0,
              request_message_id: 1, model: 'm', user: 'alice', persona: null },
            { v: 2, type: 'part.started', turn_id: tid, seq: 1, part_id: 'p0', channel: 'pending' },
            { v: 2, type: 'text.delta', turn_id: tid, seq: 2, part_id: 'p0', text: 'Half way' },
            { v: 2, type: 'turn.failed', turn_id: tid, seq: 3,
              reason_code: 'error', partial: true },
        ]);
        result.partial_failure = t.snap();
    }

    // after end, the saved message replaces what was drawn
    {
        const t = setup();
        const tid = 't-saved';
        t.feed([
            { v: 2, type: 'turn.started', turn_id: tid, seq: 0,
              request_message_id: 1, model: 'm', user: 'alice', persona: null },
            { v: 2, type: 'part.started', turn_id: tid, seq: 1, part_id: 'p0', channel: 'pending' },
            { v: 2, type: 'text.delta', turn_id: tid, seq: 2, part_id: 'p0', text: 'Shown' },
            { v: 2, type: 'notice', turn_id: tid, seq: 3, kind: 'info', text: 'stopped' },
            { v: 2, type: 'turn.cancelled', turn_id: tid, seq: 4,
              reason: 'user_cancel', partial: true },
        ]);
        const saved = { id: 42, member: 'kazi', content: 'Shown\n\n[Harness: saved]', timestamp: '2026-12-21T10:00:00Z' };
        const match = t.api.matchSavedTurn(t.session.getState(), saved);
        t.session.applySavedText(match, saved.content);
        t.view.setSavedId(match, saved.id);
        t.view.update();
        result.saved_matches = { match: match, snap: t.snap(), saved: saved };
    }

    // reconnect resumes from the last seq and applies a replay once, in order
    {
        const t = setup();
        const tid = 't-replay';
        t.feed([{ v: 2, type: 'session.ready', protocol: 2, resumable: true }]);
        t.feed([
            { v: 2, type: 'turn.started', turn_id: tid, seq: 0,
              request_message_id: 1, model: 'm', user: 'alice', persona: null },
            { v: 2, type: 'part.started', turn_id: tid, seq: 1, part_id: 'p0', channel: 'answer' },
            { v: 2, type: 'text.delta', turn_id: tid, seq: 2, part_id: 'p0', text: 'Hi' },
        ]);
        t.session.disconnect();
        const beforeResume = t.sent.slice();
        t.session.feed({ v: 2, type: 'session.ready', protocol: 2, resumable: true });
        const afterReady = t.sent.slice();
        t.feed([
            { v: 2, type: 'text.delta', turn_id: tid, seq: 1, part_id: 'p0', text: 'DUPLICATE' },
            { v: 2, type: 'text.delta', turn_id: tid, seq: 2, part_id: 'p0', text: 'DUPLICATE' },
            { v: 2, type: 'text.delta', turn_id: tid, seq: 3, part_id: 'p0', text: ' there' },
            { v: 2, type: 'part.ended', turn_id: tid, seq: 4, part_id: 'p0', channel: 'answer' },
            { v: 2, type: 'turn.completed', turn_id: tid, seq: 5,
              final_message_id: 8, final_text: 'Hi there', end_reason: 'finished' },
        ]);
        const turn = t.session.getState().turns[tid];
        result.reconnect_replay = {
            beforeResume, afterReady, applied: turn.applied_seqs,
            snap: t.snap(),
        };
    }

    // resync reloads the messages and keeps the open part's later text
    {
        const t = setup();
        const tid = 't-resync';
        t.feed([{ v: 2, type: 'session.ready', protocol: 2, resumable: true }]);
        t.feed([
            { v: 2, type: 'turn.started', turn_id: tid, seq: 0,
              request_message_id: 1, model: 'm', user: 'alice', persona: null },
            { v: 2, type: 'part.started', turn_id: tid, seq: 1, part_id: 'p0', channel: 'answer' },
            { v: 2, type: 'text.delta', turn_id: tid, seq: 2, part_id: 'p0', text: 'Old' },
        ]);
        t.feed([
            { v: 2, type: 'turn.resync', turn_id: tid, state: 'running',
              final_message_id: null, active_part: { part_id: 'p2', channel: 'answer' } },
        ]);
        const afterResync = t.snap();
        t.feed([
            { v: 2, type: 'text.delta', turn_id: tid, seq: 10, part_id: 'p2', text: 'Later' },
        ]);
        result.resync_active_part = {
            reloads: t.reloads.length,
            afterResync, later: t.snap(),
        };
    }

    // resume errors: resume_unavailable reloads; resume_limited waits then retries
    {
        const t = setup();
        const tid = 't-unavail';
        t.feed([{ v: 2, type: 'session.ready', protocol: 2, resumable: true }]);
        t.feed([
            { v: 2, type: 'turn.started', turn_id: tid, seq: 0,
              request_message_id: 1, model: 'm', user: 'alice', persona: null },
        ]);
        const res = t.feed([{ v: 2, type: 'error', code: 'resume_unavailable',
            message: "That turn can't be replayed. Reload the messages.", turn_id: tid }]);
        result.resume_unavailable = {
            reloads: t.reloads.length,
            action: t.session.getState().turns[tid].resume_action,
            result: res,
        };
    }
    {
        const t = setup();
        const tid = 't-limited';
        t.feed([{ v: 2, type: 'session.ready', protocol: 2, resumable: true }]);
        t.feed([
            { v: 2, type: 'turn.started', turn_id: tid, seq: 0,
              request_message_id: 1, model: 'm', user: 'alice', persona: null },
        ]);
        t.session.disconnect();
        t.session.feed({ v: 2, type: 'session.ready', protocol: 2, resumable: true });
        const sentBefore = t.sent.length;
        t.feed([{ v: 2, type: 'error', code: 'resume_limited',
            message: 'Too many resume requests.', turn_id: tid }]);
        const afterError = {
            sent: t.sent.length,
            timers: t.timers.map(function (x) { return x.ms; }),
            action: t.session.getState().turns[tid].resume_action,
        };
        if (t.timers[0]) t.timers[0].fn();
        result.resume_limited = {
            sentBefore, afterError, afterRetry: t.sent.slice(),
        };
    }

    // safety: frame text is shown as text, never written through innerHTML
    {
        const t = setup();
        const tid = 't-xss';
        const payload = '<img src=x onerror=boom()>';
        t.feed([
            { v: 2, type: 'turn.started', turn_id: tid, seq: 0,
              request_message_id: 1, model: 'm', user: 'alice', persona: null },
            { v: 2, type: 'part.started', turn_id: tid, seq: 1, part_id: 'p0', channel: 'answer' },
            { v: 2, type: 'text.delta', turn_id: tid, seq: 2, part_id: 'p0', text: payload },
        ]);
        result.safety = {
            snap: t.snap(),
            writes: t.env.doc._writes.map(function (w) { return w.value; }),
            payload: payload,
        };
    }

    return result;
}

function runScrollCases() {
    const env = makeEnv();
    const sandbox = env.sandbox;
    const doc = env.doc;
    sandbox.roomName = '1';
    sandbox.username = 'alice';
    const sockets = [];
    sandbox.ReconnectingWebSocket = function (url, protocols) {
        this.url = url;
        this.protocols = protocols;
        this.readyState = 1;
        this.sent = [];
        sockets.push(this);
    };
    sandbox.ReconnectingWebSocket.prototype.send = function (payload) {
        this.sent.push(JSON.parse(payload));
    };
    sandbox.ReconnectingWebSocket.prototype.close = function () {};
    const scroller = doc.createElement('div');
    scroller.id = 'chat-rooms-container';
    scroller.className = 'chat-history';
    doc.body.appendChild(scroller);
    scroller.scrollHeight = 1000;
    scroller.clientHeight = 500;
    scroller.scrollTop = 0;

    loadSource(sandbox, input.store, 'turn-store.js');
    loadSource(sandbox, input.view, 'turn-view.js');
    loadSource(sandbox, input.main, 'main.js');
    loadSource(sandbox, input.assistant, 'ai-assistant.js');

    function run(code) {
        return vm.runInContext(code, sandbox);
    }
    const result = {};
    run("getOrCreateRoomUI('1'); connectToChat('1')");
    result.subprotocols = sockets.length ? sockets[0].protocols : null;
    const list = doc.getElementById('messages-room-1');

    // v2 frames go through turn-store.js and turn-view.js on the page socket
    const socket = sockets[0];
    [
        { v: 2, type: 'turn.started', turn_id: 't-page', seq: 0,
          request_message_id: 1, model: 'm', user: 'alice', persona: null },
        { v: 2, type: 'part.started', turn_id: 't-page', seq: 1,
          part_id: 'p0', channel: 'answer' },
        { v: 2, type: 'text.delta', turn_id: 't-page', seq: 2,
          part_id: 'p0', text: 'Drawn from the store.' },
    ].forEach(function (frame) {
        socket.onmessage({ data: JSON.stringify(frame) });
    });
    const liveTurn = list.querySelector('.turn-item');
    result.v2Live = liveTurn ? liveTurn.textContent : null;

    // a room opens at its newest message (outer box)
    scroller.scrollTop = 0;
    scroller.scrollHeight = 1000;
    result.open = run("scrollToLastMessage('1'); document.getElementById('chat-rooms-container').scrollTop");
    result.innerOpen = list.scrollTop;
    scroller.scrollTop = 0;
    run("activateRoomUI('1')");
    result.activateOpen = scroller.scrollTop;
    result.activateInner = list.scrollTop;

    // a live message follows when near the bottom, stays put when scrolled up
    scroller.scrollHeight = 1400;
    scroller.clientHeight = 500;
    scroller.scrollTop = 870;
    list.scrollTop = 0;
    run("createMessage({ id: 501, member: 'bob', content: 'live', timestamp: '2026-12-21T10:00:00Z' }, '1')");
    result.followNear = scroller.scrollTop;
    result.followNearInner = list.scrollTop;

    scroller.scrollHeight = 1800;
    scroller.scrollTop = 0;
    list.scrollTop = 0;
    run("createMessage({ id: 502, member: 'bob', content: 'up', timestamp: '2026-12-21T10:00:00Z' }, '1')");
    result.staysUp = scroller.scrollTop;
    result.staysUpInner = list.scrollTop;

    // older messages keep the reader's place on the outer box
    scroller.scrollHeight = 2000;
    scroller.scrollTop = 300;
    list.scrollTop = 0;
    run("activeRooms['1'].isLoadingHistory = true; activeRooms['1'].scrollRestoreData = { prevScrollHeight: 2000, prevScrollTop: 300 };");
    scroller.scrollHeight = 2500;
    run("handleMessagesFrame({ messages: [{ id: 601, member: 'bob', content: 'old', timestamp: '2026-12-20T10:00:00Z' }], has_more: true, oldest_id: 601 }, '1', false)");
    result.olderScrollTop = scroller.scrollTop;
    result.olderInner = list.scrollTop;

    // ai-assistant reads and moves the outer box
    scroller.scrollHeight = 2000;
    scroller.clientHeight = 500;
    scroller.scrollTop = 1485;
    list.scrollHeight = 100;
    list.clientHeight = 500;
    list.scrollTop = 0;
    result.assistantNear = run("var a = Object.create(window.KaziAssistant.prototype); a.chatHistory = document.getElementById('chat-rooms-container'); a._isNearBottom()");
    scroller.scrollHeight = 2500;
    list.scrollTop = 0;
    run("a._scrollToBottom()");
    sandbox.__raf.forEach(function (fn) { fn(); });
    sandbox.__raf.length = 0;
    result.assistantScrolled = scroller.scrollTop;
    result.assistantInner = list.scrollTop;
    scroller.scrollTop = 0;
    result.assistantFar = run("a._isNearBottom()");

    result.extra = runMainExtraCases();
    return result;
}

function bootMain() {
    const env = makeEnv();
    const sandbox = env.sandbox;
    const doc = env.doc;
    sandbox.roomName = '1';
    sandbox.username = 'alice';
    const sockets = [];
    sandbox.ReconnectingWebSocket = function (url, protocols) {
        this.url = url;
        this.protocols = protocols;
        this.readyState = 1;
        this.sent = [];
        sockets.push(this);
    };
    sandbox.ReconnectingWebSocket.prototype.send = function (payload) {
        this.sent.push(JSON.parse(payload));
    };
    sandbox.ReconnectingWebSocket.prototype.close = function () {};
    const scroller = doc.createElement('div');
    scroller.id = 'chat-rooms-container';
    scroller.className = 'chat-history';
    doc.body.appendChild(scroller);
    scroller.scrollHeight = 1000;
    scroller.clientHeight = 500;
    scroller.scrollTop = 0;
    loadSource(sandbox, input.store, 'turn-store.js');
    loadSource(sandbox, input.view, 'turn-view.js');
    loadSource(sandbox, input.main, 'main.js');
    loadSource(sandbox, input.assistant, 'ai-assistant.js');
    function run(code) { return vm.runInContext(code, sandbox); }
    run("getOrCreateRoomUI('1'); connectToChat('1')");
    const socket = sockets[0];
    function emit(frame) { socket.onmessage({ data: JSON.stringify(frame) }); }
    const list = doc.getElementById('messages-room-1');
    return { env, sandbox, doc, scroller, sockets, socket, run, emit, list };
}

function runMainExtraCases() {
    const out = {};

    // a mid-turn saved notice never replaces the live turn reply
    {
        const p = bootMain();
        p.emit({ v: 2, type: 'turn.started', turn_id: 't-mid', seq: 0,
            request_message_id: 1, model: 'm', user: 'alice', persona: null });
        p.emit({ v: 2, type: 'part.started', turn_id: 't-mid', seq: 1,
            part_id: 'p0', channel: 'answer' });
        p.emit({ v: 2, type: 'text.delta', turn_id: 't-mid', seq: 2,
            part_id: 'p0', text: 'Live' });
        p.emit({ v: 2, type: 'ai_message_saved', command: 'ai_message_saved',
            message: { id: 88, member: 'kazi', content: 'Arm notice',
                timestamp: '2026-12-21T10:00:00Z', turn_continues: true } });
        p.emit({ v: 2, type: 'ai_message_saved', command: 'ai_message_saved',
            message: { id: 89, member: 'kazi', content: 'Premature saved',
                timestamp: '2026-12-21T10:00:01Z' } });
        p.emit({ v: 2, type: 'text.delta', turn_id: 't-mid', seq: 3,
            part_id: 'p0', text: ' continues' });
        const items = p.list.querySelectorAll('.turn-item');
        out.midTurnSaved = {
            turnText: items.length ? items[0].textContent : '',
            messages: p.list.querySelectorAll('.message').length,
        };
    }

    // non-turn v2 pass-through frames keep working
    {
        const p = bootMain();
        const calls = { voice: [], hide: 0, quotas: null, errors: [] };
        const typingIndicator = p.doc.getElementById('typing-indicator-1');
        const typingName = p.doc.createElement('em');
        typingName.className = 'user-name';
        typingIndicator.appendChild(typingName);
        const voiceRow = p.doc.createElement('li');
        voiceRow.id = 'message-77';
        const transcript = p.doc.createElement('div');
        transcript.className = 'voice-transcript';
        voiceRow.appendChild(transcript);
        p.list.appendChild(voiceRow);
        p.sandbox.kaziAssistant = {
            handleMessage(data) { calls.voice.push(data); },
            hideAIThinking() { calls.hide += 1; },
            checkForTrigger() {},
        };
        p.sandbox.updateQuotaUI = function (q) { calls.quotas = q; };
        p.sandbox.console.error = function () {
            calls.errors.push(Array.prototype.slice.call(arguments).join(' '));
        };
        p.sandbox.presenceDebug = p.run('window.presenceDebug');
        p.emit({ v: 2, type: 'message.created', message: {
            id: 501, member: 'bob', content: 'hi there',
            timestamp: '2026-12-21T10:00:00Z', turn_id: null } });
        p.emit({ v: 2, type: 'message.created', message: {
            id: 502, member: 'kazi', content: 'out of turn note',
            timestamp: '2026-12-21T10:00:01Z', turn_id: null } });
        p.emit({ v: 2, type: 'typing', from: 'bob' });
        p.emit({ v: 2, type: 'presence_snapshot', presence: [
            { user: 'bob', status: 'online', kind: 'human' }] });
        p.emit({ v: 2, type: 'user_quotas', quotas: { daily: { used: 1, limit: 2 } } });
        p.emit({ v: 2, type: 'ai_voice_ready', message_id: 501, audio_url: '/media/a.mp3' });
        p.emit({ v: 2, type: 'voice_transcription_ready',
            message_id: 77, transcript: 'spoken words' });
        p.emit({ v: 2, type: 'error', code: 'cancel_denied',
            message: 'That turn cannot be cancelled.', turn_id: 't-x' });
        const typing = p.doc.getElementById('typing-indicator-1');
        out.nonTurn = {
            created: Boolean(p.doc.getElementById('message-501')),
            kaziCreated: Boolean(p.doc.getElementById('message-502')),
            hide: calls.hide,
            typingDisplay: typing.style.display,
            typingName: typing.querySelector('.user-name').textContent,
            online: p.run("isUserOnline('bob')"),
            quotas: calls.quotas,
            voice: calls.voice.length ? calls.voice[0].type : null,
            transcript: transcript.textContent,
            errors: calls.errors,
        };
    }

    // a terminal with final_message_id but no final_text reloads the saved reply
    {
        const p = bootMain();
        p.emit({ v: 2, type: 'turn.started', turn_id: 't-await', seq: 0,
            request_message_id: 1, model: 'm', user: 'alice', persona: null });
        p.emit({ v: 2, type: 'part.started', turn_id: 't-await', seq: 1,
            part_id: 'p0', channel: 'narration' });
        p.emit({ v: 2, type: 'text.delta', turn_id: 't-await', seq: 2,
            part_id: 'p0', text: 'Old narration' });
        const sentBefore = p.socket.sent.length;
        p.emit({ v: 2, type: 'turn.completed', turn_id: 't-await', seq: 3,
            final_message_id: 77, end_reason: 'finished' });
        const sentAfter = p.socket.sent.slice(sentBefore);
        p.emit({ v: 2, type: 'messages', messages: [{
            id: 77, member: 'kazi', content: 'Saved reply', turn_id: 't-await',
            timestamp: '2026-12-21T10:00:02Z', parent_id: null }],
            has_more: false, oldest_id: 77 });
        const saved = p.doc.getElementById('message-77');
        out.awaitingReload = {
            fetched: sentAfter.some(function (m) { return m.command === 'fetch_messages'; }),
            savedText: saved ? saved.textContent : null,
            turnItems: p.list.querySelectorAll('.turn-item').length,
            sentinel: Boolean(p.doc.getElementById('history-sentinel-1')),
            narration: p.list.querySelectorAll('.turn-narration').length,
        };
    }

    // resync reload hides previously ended turns and keeps one saved message
    {
        const p = bootMain();
        p.emit({ v: 2, type: 'turn.started', turn_id: 't-one', seq: 0,
            request_message_id: 1, model: 'm', user: 'alice', persona: null });
        p.emit({ v: 2, type: 'part.started', turn_id: 't-one', seq: 1,
            part_id: 'p0', channel: 'answer' });
        p.emit({ v: 2, type: 'text.delta', turn_id: 't-one', seq: 2,
            part_id: 'p0', text: 'First' });
        p.emit({ v: 2, type: 'turn.completed', turn_id: 't-one', seq: 3,
            final_message_id: 55, final_text: 'First', end_reason: 'finished' });
        p.emit({ v: 2, type: 'turn.started', turn_id: 't-two', seq: 0,
            request_message_id: 2, model: 'm', user: 'alice', persona: null });
        p.emit({ v: 2, type: 'part.started', turn_id: 't-two', seq: 1,
            part_id: 'p0', channel: 'answer' });
        p.emit({ v: 2, type: 'text.delta', turn_id: 't-two', seq: 2,
            part_id: 'p0', text: 'Old' });
        p.emit({ v: 2, type: 'turn.resync', turn_id: 't-two', state: 'running',
            final_message_id: null, active_part: { part_id: 'p2', channel: 'answer' } });
        p.emit({ v: 2, type: 'messages', messages: [{
            id: 55, member: 'kazi', content: 'First', turn_id: 't-one',
            timestamp: '2026-12-21T10:00:00Z', parent_id: null }],
            has_more: false, oldest_id: 55 });
        const beforeLater = {
            id55: p.list.querySelectorAll('#message-55').length,
            turnItems: p.list.querySelectorAll('.turn-item').length,
            sentinel: Boolean(p.doc.getElementById('history-sentinel-1')),
        };
        p.emit({ v: 2, type: 'text.delta', turn_id: 't-two', seq: 10,
            part_id: 'p2', text: 'Later' });
        const items = p.list.querySelectorAll('.turn-item');
        out.resyncPage = {
            beforeLater,
            laterText: items.length ? items[0].textContent : '',
        };
    }

    return out;
}

try {
    if (input.mode === 'view') out.result = runViewCases();
    else if (input.mode === 'scroll') out.result = runScrollCases();
    else throw new Error('unknown mode ' + input.mode);
} catch (err) {
    out.error = err && err.stack ? err.stack : String(err);
}
process.stdout.write(JSON.stringify(out));
"""


class TodayPageWiringTests(SimpleTestCase):
    def test_chatbase_loads_turn_store_before_the_view_and_opens_kazi_v2(self):
        template = TEMPLATE.read_text(encoding="utf-8")
        store_at = template.index("js/turn-store.js")
        view_at = template.index("js/turn-view.js")
        main_at = template.index("js/main.js")
        self.assertLess(store_at, view_at)
        self.assertLess(view_at, main_at)
        main = MAIN.read_text(encoding="utf-8")
        self.assertIn(
            "new ReconnectingWebSocket(socketUrl, ['kazi.v2', 'kazi.v1'])",
            main,
        )

    def test_chat_scroll_observer_follows_the_outer_box_without_jumping(self):
        template = TEMPLATE.read_text(encoding="utf-8")
        self.assertIn(
            "const chatHistory = document.getElementById('chat-rooms-container')",
            template,
        )
        self.assertIn("following = distanceFromBottom() < 140;", template)
        self.assertIn("if (following) {", template)

    def test_chat_ships_narration_and_cut_off_styles_on_existing_tokens(self):
        css = CSS.read_text(encoding="utf-8")
        self.assertIn(".turn-narration", css)
        self.assertIn("var(--ink-soft)", css)
        self.assertIn(".turn-cutoff", css)
        self.assertIn("var(--danger-hex)", css)


class TodayPageNodeTests(SimpleTestCase):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.node = _require_node()

    def _run(self, payload):
        stdin = json.dumps(payload)
        proc = run_node([self.node, "-e", NODE_RUNNER], stdin, 60)
        if proc.returncode != 0:
            raise AssertionError(
                "node exited %d: %s" % (proc.returncode, proc.stderr[-2000:]),
            )
        data = json.loads(proc.stdout)
        if "error" in data:
            raise AssertionError("node runner error: %s" % data["error"])
        return data["result"]

    def _view(self):
        return self._run({
            "mode": "view",
            "store": STORE.read_text(encoding="utf-8"),
            "view": VIEW.read_text(encoding="utf-8"),
        })

    def test_a_streamed_answer_grows_from_pending_text_and_matches_the_saved_reply(self):
        result = self._view()["streamed_answer"]
        self.assertEqual(result["during"]["count"], 1)
        self.assertIn("Hel", result["during"]["text"][0])
        self.assertIn("Hello", result["after"]["text"][0])
        self.assertEqual(result["after"]["answers"], ["Hello"])
        self.assertEqual(result["after"]["ids"], ["message-7"])

    def test_narration_is_apart_from_the_answer_and_absent_from_the_saved_answer(self):
        result = self._view()["narration_apart"]
        live = result["live"]
        self.assertEqual([n["text"] for n in live["narration"]], ["Checking."])
        self.assertIn("turn-narration", live["narration"][0]["className"])
        self.assertEqual(live["answers"], ["It is 22C."])
        self.assertEqual(len(live["timeline"]), 1)
        self.assertIn("get_weather", live["timeline"][0])
        self.assertNotIn("Checking.", " ".join(live["answers"]))
        saved = result["saved"]
        self.assertEqual(saved["narration"], [])
        self.assertEqual(saved["answers"], ["It is 22C."])
        self.assertEqual(saved["timeline"], [])

    def test_approval_pause_shows_a_card_and_answering_continues_the_same_reply(self):
        result = self._view()["pause_then_answer"]
        paused = result["paused"]
        self.assertEqual(paused["count"], 1)
        self.assertEqual(len(paused["cards"]), 1)
        self.assertIn("I would like to run command", paused["cards"][0])
        self.assertIn("run_command", paused["cards"][0])
        self.assertIn("ls", paused["cards"][0])
        self.assertEqual(paused["notices"], [])
        resumed = result["resumed"]
        self.assertEqual(resumed["count"], 1)
        self.assertEqual(resumed["cards"], [])
        self.assertEqual(resumed["answers"], ["Done."])

    def test_a_stopped_reply_keeps_what_was_shown_and_its_stop_notice(self):
        result = self._view()["stop"]
        self.assertEqual(result["count"], 1)
        self.assertIn("Half a", result["text"][0])
        self.assertEqual(result["notices"], [
            "\n\n[Harness: you stopped this turn while the reply was being "
            "written. Nothing after that ran.]",
        ])
        self.assertEqual(result["cutoff"], [])

    def test_a_provider_failure_keeps_the_text_and_is_marked_cut_off(self):
        result = self._view()["partial_failure"]
        self.assertEqual(result["count"], 1)
        self.assertIn("Half way", result["text"][0])
        self.assertEqual(result["cutoff"], ["Reply cut off."])

    def test_after_a_turn_ends_the_reply_matches_the_saved_message(self):
        result = self._view()["saved_matches"]
        self.assertEqual(result["match"], "t-saved")
        self.assertEqual(result["snap"]["answers"], [result["saved"]["content"]])
        self.assertEqual(result["snap"]["ids"], ["message-42"])

    def test_reconnect_resumes_from_last_seq_and_applies_a_replay_once_in_order(self):
        result = self._view()["reconnect_replay"]
        self.assertEqual(result["beforeResume"], [])
        self.assertEqual(result["afterReady"], [{
            "type": "turn.resume", "turn_id": "t-replay", "last_seq": 2,
        }])
        self.assertEqual(result["applied"], [0, 1, 2, 3, 4])
        self.assertEqual(result["snap"]["answers"], ["Hi there"])
        self.assertNotIn("DUPLICATE", result["snap"]["text"][0])

    def test_turn_resync_reloads_messages_and_keeps_the_active_parts_later_text(self):
        result = self._view()["resync_active_part"]
        self.assertEqual(result["reloads"], 1)
        self.assertEqual(result["afterResync"]["count"], 0)
        self.assertEqual(result["later"]["answers"], ["Later"])
        self.assertNotIn("Old", result["later"]["text"][0])

    def test_resume_unavailable_reloads_the_rooms_messages(self):
        result = self._view()["resume_unavailable"]
        self.assertEqual(result["reloads"], 1)
        self.assertEqual(result["action"], "reload")
        self.assertEqual(result["result"]["action"], "reload")

    def test_resume_limited_waits_before_resuming_that_turn_again(self):
        result = self._view()["resume_limited"]
        self.assertGreaterEqual(result["sentBefore"], 1)
        self.assertEqual(result["afterError"]["sent"], result["sentBefore"])
        self.assertEqual(result["afterError"]["action"], "wait_and_retry")
        self.assertEqual(result["afterError"]["timers"], [60000])
        self.assertEqual(result["afterRetry"][-1], {
            "type": "turn.resume", "turn_id": "t-limited", "last_seq": 0,
        })

    def test_frame_text_is_rendered_as_text_never_through_inner_html(self):
        result = self._view()["safety"]
        self.assertIn(result["payload"], result["snap"]["text"][0])
        self.assertNotIn("<img", result["snap"]["html"][0])
        self.assertEqual(result["writes"], [])

    def _scroll(self):
        return self._run({
            "mode": "scroll",
            "store": STORE.read_text(encoding="utf-8"),
            "view": VIEW.read_text(encoding="utf-8"),
            "main": MAIN.read_text(encoding="utf-8"),
            "assistant": ASSISTANT.read_text(encoding="utf-8"),
        })

    def test_the_socket_offers_kazi_v2_and_the_scroll_uses_the_outer_container(self):
        result = self._scroll()
        self.assertEqual(result["subprotocols"], ["kazi.v2", "kazi.v1"])
        self.assertEqual(result["open"], 1000)
        self.assertEqual(result["innerOpen"], 0)
        self.assertEqual(result["activateOpen"], 1000)
        self.assertEqual(result["activateInner"], 0)

    def test_the_page_feeds_v2_frames_through_the_store_and_view(self):
        result = self._scroll()
        self.assertIn("Drawn from the store.", result["v2Live"] or "")

    def test_a_mid_turn_saved_notice_does_not_replace_the_live_reply(self):
        result = self._scroll()["extra"]["midTurnSaved"]
        self.assertIn("Live continues", result["turnText"])
        self.assertNotIn("Arm notice", result["turnText"])
        self.assertNotIn("Premature saved", result["turnText"])
        self.assertEqual(result["messages"], 1)

    def test_non_turn_v2_commands_keep_working(self):
        result = self._scroll()["extra"]["nonTurn"]
        self.assertTrue(result["created"])
        self.assertTrue(result["kaziCreated"])
        self.assertGreaterEqual(result["hide"], 1)
        self.assertEqual(result["typingDisplay"], "flex")
        self.assertEqual(result["typingName"], "bob")
        self.assertTrue(result["online"])
        self.assertEqual(result["quotas"], {"daily": {"used": 1, "limit": 2}})
        self.assertEqual(result["voice"], "ai_voice_ready")
        self.assertEqual(result["transcript"], "spoken words")
        self.assertTrue(any("cancel_denied" in text or "cannot be cancelled" in text
                            for text in result["errors"]))

    def test_terminal_without_final_text_reloads_the_saved_reply(self):
        result = self._scroll()["extra"]["awaitingReload"]
        self.assertTrue(result["fetched"])
        self.assertIn("Saved reply", result["savedText"] or "")
        self.assertEqual(result["turnItems"], 0)
        self.assertTrue(result["sentinel"])
        self.assertEqual(result["narration"], 0)

    def test_resync_reload_hides_ended_turns_and_keeps_the_sentinel(self):
        result = self._scroll()["extra"]["resyncPage"]
        self.assertEqual(result["beforeLater"]["id55"], 1)
        self.assertEqual(result["beforeLater"]["turnItems"], 0)
        self.assertTrue(result["beforeLater"]["sentinel"])
        self.assertIn("Later", result["laterText"])
        self.assertNotIn("Old", result["laterText"])

    def test_a_live_message_follows_near_the_bottom_and_stays_put_when_scrolled_up(self):
        result = self._scroll()
        self.assertEqual(result["followNear"], 1400)
        self.assertEqual(result["followNearInner"], 0)
        self.assertEqual(result["staysUp"], 0)
        self.assertEqual(result["staysUpInner"], 0)

    def test_older_messages_restore_the_outer_scroll_position(self):
        result = self._scroll()
        self.assertEqual(result["olderScrollTop"], 800)
        self.assertEqual(result["olderInner"], 0)

    def test_ai_assistant_reads_and_scrolls_the_outer_history_box(self):
        result = self._scroll()
        self.assertTrue(result["assistantNear"])
        self.assertEqual(result["assistantScrolled"], 2500)
        self.assertEqual(result["assistantInner"], 0)
        self.assertFalse(result["assistantFar"])


if __name__ == "__main__":
    unittest.main()
