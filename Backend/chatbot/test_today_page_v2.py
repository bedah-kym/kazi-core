"""Today's chat page on stream v2, live replies and #459 scrolling.

Runs the shipped ``turn-store.js``, ``turn-view.js``, ``main.js`` and
``ai-assistant.js`` under Node with a small fake DOM, and guards the template
wiring. The real-browser scroll cases live in ``e2e/harness/scroll.js``.
"""
from __future__ import annotations

import json
import os
import re
import shutil
import unittest
from pathlib import Path

from django.test import SimpleTestCase

from chatbot.activity_api import _OUTCOMES
from tests.turn_store_node import run_node

HERE = Path(__file__).resolve().parent
STATIC_JS = HERE / "static" / "js"
TEMPLATE = HERE / "templates" / "chatbot" / "chatbase.html"
CSS = HERE / "static" / "css" / "chatbase.css"
STORE = STATIC_JS / "turn-store.js"
VIEW = STATIC_JS / "turn-view.js"
MAIN = STATIC_JS / "main.js"
ROOM_PARTS = [STATIC_JS / "room-host.js", *sorted((STATIC_JS / "rooms").glob("*.js"))]
ASSISTANT = STATIC_JS / "ai-assistant.js"
ROOT = HERE.parent.parent
SCROLL_JS = ROOT / "e2e" / "harness" / "scroll.js"
SEED_PY = ROOT / "e2e" / "harness" / "seed.py"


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
FakeElement.prototype.prepend = function (child) { this.insertBefore(child, this.childNodes[0] || null); };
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
        AbortController,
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
        cursorOn: items.map(function (el) {
            return String(el.className || '').split(/\s+/).indexOf('ai-stream-container') !== -1;
        }),
        streamContentCount: items.map(function (el) {
            return el.querySelectorAll('.stream-content').length;
        }),
        toolSteps: list.querySelectorAll('.kazi-step').map(function (el) {
            const icon = el.querySelector('.kazi-step-icon');
            return {
                text: el.textContent,
                className: el.className,
                iconClassName: icon ? icon.className : '',
                iconText: icon ? icon.textContent : '',
            };
        }),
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
        sandbox.__hljsCalls = 0;
        sandbox.hljs = {
            highlightElement(el) {
                sandbox.__hljsCalls += 1;
                el.className = (el.className ? el.className + ' ' : '') + 'hljs';
            },
        };
        function fakeRenderText(container, text) {
            const value = text == null ? '' : String(text);
            if (value.indexOf('```') !== -1) {
                const pieces = value.split('```');
                if (pieces[0]) container.appendChild(env.doc.createTextNode(pieces[0]));
                const pre = env.doc.createElement('pre');
                const code = env.doc.createElement('code');
                code.className = 'language-text';
                code.textContent = String(pieces[1] || '').trim();
                pre.appendChild(code);
                container.appendChild(pre);
                if (pieces[2]) container.appendChild(env.doc.createTextNode(pieces[2]));
                return;
            }
            container.textContent = value;
        }
        const view = api.createTurnView({
            getList() { return list; },
            getState() { return session.getState(); },
            renderText: fakeRenderText,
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

    // before the first word: working dots; at the end: code is coloured, copyable and left alone
    {
        const t = setup();
        vm.runInContext(input.render, t.sandbox);
        const tid = 't-code';
        const dots = function () { return t.list.querySelectorAll('.thinking-dots').length; };
        t.feed([{ v: 2, type: 'turn.started', turn_id: tid, seq: 0, request_message_id: 1, model: 'm', user: 'alice', persona: null }]);
        const waiting = dots();
        t.feed([{ v: 2, type: 'part.started', turn_id: tid, seq: 1, part_id: 'p0', channel: 'pending' },
            { v: 2, type: 'text.delta', turn_id: tid, seq: 2, part_id: 'p0', text: 'Here' }]);
        const writing = dots();
        t.feed([{ v: 2, type: 'part.ended', turn_id: tid, seq: 3, part_id: 'p0', channel: 'answer' },
            { v: 2, type: 'turn.completed', turn_id: tid, seq: 4, final_message_id: 9,
              final_text: 'Here ```let a = 1``` ok', end_reason: 'finished' }]);
        const pre = t.list.querySelectorAll('.turn-answer pre')[0];
        const button = pre.querySelector('.copy-btn');
        t.feed([{ v: 2, type: 'turn.started', turn_id: 't-next', seq: 0, request_message_id: 2, model: 'm', user: 'alice', persona: null }]);
        result.live_code = {
            waiting, writing, ended: t.list.children[0].querySelectorAll('.thinking-dots').length,
            code: pre.querySelector('code').className, copies: Boolean(button && pre.id && button.dataset.copyTarget === pre.id),
            kept: t.list.querySelectorAll('.turn-answer pre')[0] === pre,
        };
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

    // the steps fold into one line, and stay open when the reader opened them
    {
        const t = setup();
        const step = (seq, id, name) => [
            { v: 2, type: 'tool.started', turn_id: 't-fold', seq, call_id: id, name, kind: 'tool', summary: '' },
            { v: 2, type: 'tool.result', turn_id: 't-fold', seq: seq + 1, call_id: id, status: 'ok', duration_ms: 1600 }];
        const line = () => t.list.querySelector('.kazi-steps-line').textContent;
        const first = step(1, 'c1', 'read_file');
        t.feed([{ v: 2, type: 'turn.started', turn_id: 't-fold', seq: 0,
            request_message_id: 1, model: 'm', user: 'alice', persona: null }, first[0]]);
        const running = line();
        const closed = t.list.querySelector('.kazi-tool-timeline').open;
        t.feed([first[1]]);
        const box = t.list.querySelector('.kazi-tool-timeline');
        box.open = true;
        dispatchFake(box, 'toggle', { type: 'toggle', target: box });
        t.feed(step(3, 'c2', 'run_command'));
        result.folded = { running, closed, done: line(),
            open: t.list.querySelector('.kazi-tool-timeline').open,
            same: t.list.querySelector('.kazi-tool-timeline') === box,
            steps: t.list.querySelectorAll('.kazi-step').length };
    }

    // each step says how it ended, in Activity's words, and the folded line says it too
    {
        const draw = (steps) => {
            const t = setup();
            t.feed([{ v: 2, type: 'turn.started', turn_id: 't-ends', seq: 0,
                request_message_id: 1, model: 'm', user: 'alice', persona: null }]);
            let seq = 0;
            steps.forEach(([name, ended, parent], n) => t.feed([
                { v: 2, type: 'tool.started', turn_id: 't-ends', seq: ++seq, call_id: 'c' + n, name, kind: name === 'run_command' ? 'shell' : 'tool', summary: '',
                    ...(parent ? { parent_call_id: parent } : {}) },
                { v: 2, type: 'tool.result', turn_id: 't-ends', seq: ++seq, call_id: 'c' + n, duration_ms: null, ...ended }]));
            const line = t.list.querySelector('.kazi-steps-line');
            return { line: line.textContent, mark: line.querySelectorAll('.kazi-step-icon').map((el) => el.className),
                steps: t.list.querySelectorAll('.kazi-step').map((step) => [
                    step.querySelector('.kazi-step-icon').className.replace('kazi-step-icon ', ''),
                    step.querySelector('.kazi-step-body').childNodes.map((el) => el.textContent).filter(Boolean).join(' | ')]) };
        };
        result.step_ends = {
            exit: draw([['run_command', { status: 'error', exit_code: 7, duration_ms: 12 }]]),
            fine: draw([['run_command', { status: 'ok', exit_code: 0, duration_ms: 12 }]]),
            helper: draw([['delegate_task', { status: 'error', stopped_early: true }]]),
            inside: draw([['delegate_task', { status: 'ok' }], ['web_search', { status: 'error' }, 'c0']]),
            many: draw([['run_command', { status: 'error', exit_code: 1 }], ['run_command', { status: 'error', exit_code: 2 }],
                ['delegate_task', { status: 'error', stopped_early: true }], ['send_email', { status: 'declined' }],
                ['send_email', { status: 'outcome_unknown' }], ['create_note', { status: 'ok' }]]),
            odd: draw([['create_note', { status: 'constructor' }]]),
            unsure: draw([['run_command', { status: 'ok' }], ['set_reminder', { status: 'ok', no_receipt: true }],
                ['delegate_task', { status: 'ok' }], ['run_command', { status: 'ok' }, 'c2'], ['web_search', { status: 'ok' }, 'c2']]),
            blocked: draw([['send_email', { status: 'policy_stopped' }], ['delegate_task', { status: 'ok' }], ['web_search', { status: 'error' }, 'c1']]),
        };
        result.step_words = Object.fromEntries((input.statuses || []).map((status) => [
            status, draw([['create_note', { status }]]).steps[0]]));
    }

    // a finished reply keeps its steps, above the answer, and open when they were open
    {
        const t = setup();
        const feed = (seq, type, more) => t.feed([{ v: 2, type, turn_id: 't-keep', seq, ...more }]);
        feed(0, 'turn.started', { request_message_id: 1, model: 'm', user: 'alice', persona: null });
        feed(1, 'tool.started', { call_id: 'c1', name: 'run_command', kind: 'shell', summary: '' });
        feed(2, 'tool.result', { call_id: 'c1', status: 'error', exit_code: 7, duration_ms: 1600 });
        const box = t.list.querySelector('.kazi-tool-timeline');
        box.open = true;
        feed(3, 'turn.completed', { final_message_id: 9, final_text: 'Two tests failed.', end_reason: 'finished' });
        const content = t.list.querySelector('.turn-content');
        const saved = t.sandbox.KaziTurnView.savedSteps([{ call_id: 'c1', name: 'run_command', kind: 'shell', status: 'error', exit_code: 7 }]);
        result.kept_steps = { order: content.childNodes.map((el) => el.className), same: content.childNodes[0] === box, open: box.open,
            live: box.textContent, saved: saved.textContent,
            unread: t.sandbox.KaziTurnView.savedSteps([{ name: 'delegate_task', kind: 'delegate', status: 'error', stopped_early: null },
                { name: 'web_search', kind: 'provider', status: 'ok' }]).textContent,
            none: [t.sandbox.KaziTurnView.savedSteps([]), t.sandbox.KaziTurnView.savedSteps(undefined)] };
        const e = setup();
        [['turn.started', { request_message_id: 1, model: 'm', user: 'alice', persona: null }],
            ['tool.started', { call_id: 'c1', name: 'create_note', kind: 'tool', summary: '' }],
            ['tool.result', { call_id: 'c1', status: 'ok', duration_ms: null }],
            ['turn.completed', { final_message_id: null, final_text: '', end_reason: 'finished' }]]
            .forEach(([type, more], seq) => e.feed([{ v: 2, type, turn_id: 't-none', seq, ...more }]));
        // drawn only once it was done, as after a reconnect
        const late = setup();
        late.feed([['turn.started', { request_message_id: 1, model: 'm', user: 'alice', persona: null }],
            ['tool.started', { call_id: 'c1', name: 'create_note', kind: 'tool', summary: '' }],
            ['tool.result', { call_id: 'c1', status: 'ok', duration_ms: null }],
            ['turn.completed', { final_message_id: 9, final_text: 'Noted.', end_reason: 'finished' }]]
            .map(([type, more], seq) => ({ v: 2, type, turn_id: 't-late', seq, ...more })));
        result.kept_steps.late = late.list.querySelector('.turn-content').childNodes.map((el) => [el.className, el.textContent]);
        result.kept_steps.empty = e.list.querySelector('.turn-content').childNodes.map((el) => [el.className, el.textContent]);
    }

    // what was saved is said under the answer, live and from the saved messages
    {
        const words = (strip) => strip && strip.querySelectorAll('.kazi-save').map((el) => [el.className.replace('kazi-save', '').trim(), el.textContent]);
        const live = (user, saves, ending) => {
            const t = setup();
            t.sandbox.usernameGlobal = 'alice';
            let seq = 0;
            t.feed([{ v: 2, type: 'turn.started', turn_id: 't-save', seq: 0, request_message_id: 1, model: 'm', user, persona: null }]);
            saves.forEach((said, n) => t.feed([
                { v: 2, type: 'tool.started', turn_id: 't-save', seq: ++seq, call_id: 'c' + n, name: said.name, kind: 'tool', summary: '' },
                { v: 2, type: 'tool.result', turn_id: 't-save', seq: ++seq, call_id: 'c' + n, status: 'ok', duration_ms: null, ...said }]));
            const before = t.list.querySelectorAll('.kazi-save').length;
            if (ending) t.feed([{ v: 2, turn_id: 't-save', seq: ++seq, ...ending }]);
            return { t, before, strip: t.list.querySelector('.kazi-saves'), content: t.list.querySelector('.turn-content') };
        };
        const done = { type: 'turn.completed', final_message_id: 9, final_text: 'Saved.', end_reason: 'finished' };
        const note = { name: 'create_note', effect: 'verified', target: 'Rent is due' };
        const reminder = { name: 'set_reminder', effect: 'verified', target: 'Call mum', receipt_id: 4 };
        const mine = live('alice', [note, reminder], done);
        const opened = [];
        mine.t.sandbox.contextPanel = { isOpen: false, drawer: { open() { opened.push('open'); } }, showTab(name) { opened.push(name); } };
        mine.strip.querySelector('.kazi-save-receipt')._listeners.click[0]();
        const saved = (steps) => mine.t.sandbox.KaziTurnView.savedStrip(steps);
        const many = ['a', 'b', 'c', 'd'].map((target) => ({ ...note, target }));
        const five = saved([...many, { name: 'save_contact', effect: 'missing', target: 'Jo' }]);
        const bad = ['a', 'b', 'c', 'd'].map((target) => ({ ...note, target, effect: 'missing' }));
        const wrong = saved([note, ...bad]);
        result.saves = {
            wrong: wrong.childNodes.map((el) => el.className.replace('kazi-save warn', 'warn')),
            order: mine.content.childNodes.map((el) => el.className), before: mine.before, mine: words(mine.strip), opened,
            other: words(live('bob', [note, reminder], done).strip),
            other_link: live('bob', [reminder], done).strip.querySelectorAll('.kazi-save-receipt').length,
            silent: live('alice', [note], { type: 'turn.completed', final_message_id: null, final_text: '', end_reason: 'finished' })
                .content.childNodes.map((el) => el.className),
            each: words(saved([{ ...note, name: 'archive_note', effect: 'failed', target: '12' }, { ...note, effect: 'missing' },
                { ...note, effect: 'unknown', target: 'x' }])),
            theirs: words(saved([{ name: 'generate_speech', effect: 'verified' }, { name: 'post_it', effect: 'accepted' },
                { name: 'handoff_to_workflow', effect: 'verified' }])),
            sends: words(saved([{ name: 'send_email', effect: 'accepted', target: 'Hi' },
                { name: 'send_telegram_message', effect: 'unknown', target: 'hi' }, { name: 'send_email', effect: 'failed' }])),
            both: words(saved([{ ...reminder, effect: 'failed' }, reminder])),
            cut: words(saved([{ ...note, effect: 'failed', target: 'a long\u2026' }, { ...note, target: 'a long\u2026' }])),
            other_twice: ['alice', 'bob'].map((who) => words(live(who, [{ ...note, effect: 'missing' }, { ...note, settled: ['c0'] }], done).strip)),
            again: words(saved([{ ...note, effect: 'missing', settled: true }, { ...note, target: 'other', effect: 'failed' }, note])),
            untold: words(saved([{ ...note, effect: 'missing' }, note])),
            twice: words(saved([{ ...note, effect: 'missing', settled: true }, { ...note, effect: 'missing' }, { ...note, name: 'complete_note', target: '#7' }])),
            more: [words(five).map((line) => line[0]), five.childNodes.length, Boolean(five.childNodes[3].open), five.childNodes[3].textContent],
            none: [saved([]), saved(undefined), saved([{ name: 'get_weather', status: 'ok' }]), saved([{ name: 'x', effect: 'constructor' }])],
        };
    }

    // a turn that ends with nothing to show says how it ended
    result.silent = ['turn.completed', 'turn.failed', 'turn.cancelled', 'turn.superseded', 'turn.expired'].map((type) => {
        const t = setup();
        t.feed([{ v: 2, type: 'turn.started', turn_id: 't-quiet', seq: 0,
            request_message_id: 1, model: 'm', user: 'alice', persona: null },
        { v: 2, type, turn_id: 't-quiet', seq: 1, final_message_id: null, end_reason: 'finished', reason: 'x',
            reason_code: 'error', partial: false }]);
        return t.list.querySelector('.turn-content').textContent;
    });
    // the same when it stopped in or after a step: the steps alone do not say so
    result.stopped_in_a_step = ['turn.completed', 'turn.failed', 'turn.cancelled', 'turn.superseded', 'turn.expired'].map((type) =>
        [false, true].map((done) => {
            const t = setup();
            t.feed([{ v: 2, type: 'turn.started', turn_id: 't-mid', seq: 0, request_message_id: 1, model: 'm', user: 'alice', persona: null },
                { v: 2, type: 'tool.started', turn_id: 't-mid', seq: 1, call_id: 'c1', name: 'get_weather', kind: 'tool', summary: '' },
                ...(done ? [{ v: 2, type: 'tool.result', turn_id: 't-mid', seq: 2, call_id: 'c1', status: 'ok', duration_ms: null }] : []),
                { v: 2, type, turn_id: 't-mid', seq: done ? 3 : 2, final_message_id: null, end_reason: 'finished', reason: 'x',
                    reason_code: 'error', partial: false }]);
            return [t.list.querySelector('.kazi-steps-line').textContent,
                ...t.list.querySelector('.turn-content').childNodes.slice(1).map((el) => el.textContent)];
        }));
    {
        const t = setup();
        t.feed([{ v: 2, type: 'turn.started', turn_id: 't-empty', seq: 0,
            request_message_id: 1, model: 'm', user: 'alice', persona: null },
        { v: 2, type: 'turn.completed', turn_id: 't-empty', seq: 1, final_message_id: null, final_text: '', end_reason: 'finished' }]);
        result.emptyFinal = t.list.querySelector('.turn-content').childNodes.map((el) => [el.className, el.textContent]);
    }

    // an approval pause shows the card; answering carries on in the same reply
    {
        const t = setup();
        const tid = 't-pause';
        const promptText = 'I would like to run command:\n```\nls /etc\n```\n(yes / no)';
        t.feed([
            { v: 2, type: 'turn.started', turn_id: tid, seq: 0,
              request_message_id: 1, model: 'm', user: 'alice', persona: null },
            { v: 2, type: 'notice', turn_id: tid, seq: 1, kind: 'info',
              text: promptText },
            { v: 2, type: 'approval.requested', turn_id: tid, seq: 2,
              approval_id: 'a1b2c3d4', owner: 'alice',
              prompt_text: promptText,
              calls: [{ call_id: 'c1', name: 'run_command',
                input: { command: 'ls' }, effects: null }],
              effects: null, tier: 'bounded', expires_at: null },
            { v: 2, type: 'turn.paused', turn_id: tid, seq: 3,
              pause_kind: 'approval', expires_at: null, approval_id: 'a1b2c3d4' },
        ]);
        const paused = t.snap();
        const hljsCalls = t.sandbox.__hljsCalls;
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
        result.pause_then_answer = { paused, hljsCalls, resumed: t.snap() };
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

    // partly done: the reply is whole, and the strip says what did not go through
    const partly = (reason, reply) => {
        const t = setup();
        t.feed([
            { v: 2, type: 'turn.started', turn_id: 't-partly', seq: 0, request_message_id: 1, model: 'm', user: 'alice', persona: null },
            { v: 2, type: 'tool.started', turn_id: 't-partly', seq: 1, call_id: 'c1', name: 'send_email', kind: 'tool', summary: '' },
            { v: 2, type: 'tool.result', turn_id: 't-partly', seq: 2, call_id: 'c1', status: 'error', duration_ms: 3, effect: 'failed' },
            { v: 2, type: 'turn.failed', turn_id: 't-partly', seq: 3, reason_code: reason, partial: true, ...reply },
        ]);
        const shown = t.snap();
        return [reason, shown.answers, shown.cutoff, t.list.querySelectorAll('.kazi-save').map((el) => el.textContent)];
    };
    result.partly_done = ['effect_missing', 'effect_unknown', 'effect_failed', 'error'].map(
        (reason) => partly(reason, { final_message_id: 9, final_text: 'All sent.' }));
    result.partly_done_silent = partly('effect_failed', { final_text: '' });

    // after end, the saved message replaces what was drawn
    {
        const t = setup();
        const tid = 't-saved';
        t.feed([
            { v: 2, type: 'turn.started', turn_id: tid, seq: 0,
              request_message_id: 1, model: 'm', user: 'alice', persona: null },
            { v: 2, type: 'part.started', turn_id: tid, seq: 1, part_id: 'p0', channel: 'pending' },
            { v: 2, type: 'text.delta', turn_id: tid, seq: 2, part_id: 'p0', text: 'Shown' },
            { v: 2, type: 'notice', turn_id: tid, seq: 3, kind: 'info', text: '\n\n[Harness: saved]' },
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

    // an unmatched saved reply is never assigned to an older ended turn
    {
        const t = setup();
        const oldId = 't-old';
        t.feed([
            { v: 2, type: 'turn.started', turn_id: oldId, seq: 0,
              request_message_id: 1, model: 'm', user: 'alice', persona: null },
            { v: 2, type: 'part.started', turn_id: oldId, seq: 1,
              part_id: 'p0', channel: 'answer' },
            { v: 2, type: 'text.delta', turn_id: oldId, seq: 2,
              part_id: 'p0', text: 'Old' },
            { v: 2, type: 'turn.cancelled', turn_id: oldId, seq: 3,
              reason: 'user_cancel', partial: true },
        ]);
        const newId = 't-new';
        t.feed([
            { v: 2, type: 'turn.started', turn_id: newId, seq: 0,
              request_message_id: 2, model: 'm', user: 'alice', persona: null },
            { v: 2, type: 'part.started', turn_id: newId, seq: 1,
              part_id: 'p0', channel: 'answer' },
            { v: 2, type: 'text.delta', turn_id: newId, seq: 2,
              part_id: 'p0', text: 'New reply' },
        ]);
        const saved = {
            id: 188, member: 'kazi', content: 'New reply',
            timestamp: '2026-12-21T10:00:00Z',
        };
        const beforeMatch = t.api.matchSavedTurn(t.session.getState(), saved);
        t.feed([{ v: 2, type: 'turn.completed', turn_id: newId, seq: 3,
            final_message_id: 188, final_text: 'New reply', end_reason: 'finished' }]);
        result.unmatched_saved = {
            match: beforeMatch,
            snap: t.snap(),
        };
    }

    // a stopped reply with narration whitespace before the notice binds to one row
    {
        const t = setup();
        const tid = 't-stopped-spaced';
        const story = 'The baker of Eldoret kneaded the dough.\n\n';
        const stopLine = '\n\n[Harness: you stopped this turn while the reply was being written. Nothing after that ran.]';
        t.feed([
            { v: 2, type: 'turn.started', turn_id: tid, seq: 0,
              request_message_id: 1, model: 'm', user: 'alice', persona: null },
            { v: 2, type: 'part.started', turn_id: tid, seq: 1,
              part_id: 'p0', channel: 'pending' },
            { v: 2, type: 'text.delta', turn_id: tid, seq: 2,
              part_id: 'p0', text: story },
            { v: 2, type: 'notice', turn_id: tid, seq: 3, kind: 'info',
              text: stopLine },
            { v: 2, type: 'turn.cancelled', turn_id: tid, seq: 4,
              reason: 'user_cancel', partial: true },
        ]);
        const saved = {
            id: 214, member: 'kazi', content: story + stopLine.trim(),
            timestamp: '2026-12-21T10:00:00Z',
        };
        const match = t.api.matchSavedTurn(t.session.getState(), saved);
        if (match) {
            t.session.applySavedText(match, saved.content);
            t.view.setSavedId(match, saved.id);
            t.view.update();
        }
        result.stopped_spaced = { match: match, snap: t.snap(), saved: saved };
    }

    // narration then answer binds to a saved message holding only the answer
    {
        const t = setup();
        const tid = 't-narr-answer';
        t.feed([
            { v: 2, type: 'turn.started', turn_id: tid, seq: 0,
              request_message_id: 1, model: 'm', user: 'alice', persona: null },
            { v: 2, type: 'part.started', turn_id: tid, seq: 1,
              part_id: 'p0', channel: 'narration' },
            { v: 2, type: 'text.delta', turn_id: tid, seq: 2,
              part_id: 'p0', text: 'Let me check the oven.' },
            { v: 2, type: 'part.ended', turn_id: tid, seq: 3,
              part_id: 'p0', channel: 'narration' },
            { v: 2, type: 'part.started', turn_id: tid, seq: 4,
              part_id: 'p1', channel: 'answer' },
            { v: 2, type: 'text.delta', turn_id: tid, seq: 5,
              part_id: 'p1', text: 'The bread is ready.' },
            { v: 2, type: 'part.ended', turn_id: tid, seq: 6,
              part_id: 'p1', channel: 'answer' },
            { v: 2, type: 'turn.cancelled', turn_id: tid, seq: 7,
              reason: 'user_cancel', partial: true },
        ]);
        const saved = {
            id: 215, member: 'kazi', content: 'The bread is ready.',
            timestamp: '2026-12-21T10:00:01Z',
        };
        const match = t.api.matchSavedTurn(t.session.getState(), saved);
        if (match) {
            t.session.applySavedText(match, saved.content);
            t.view.setSavedId(match, saved.id);
            t.view.update();
        }
        result.narration_then_answer = {
            match: match, snap: t.snap(), saved: saved,
        };
    }

    // a tool call closed by a terminal is not drawn as still running
    {
        const t = setup();
        const tid = 't-closed-tool';
        t.feed([
            { v: 2, type: 'turn.started', turn_id: tid, seq: 0,
              request_message_id: 1, model: 'm', user: 'alice', persona: null },
            { v: 2, type: 'tool.started', turn_id: tid, seq: 1, call_id: 'c1',
              name: 'run_command', kind: 'shell', summary: 'command: ls' },
            { v: 2, type: 'turn.cancelled', turn_id: tid, seq: 2,
              reason: 'user_cancel', partial: false },
        ]);
        result.closed_tools = t.snap();
    }

    // recovery clears the outstanding resume marker so a later gap resumes again
    {
        const t = setup();
        const tid = 't-gap';
        t.feed([{ v: 2, type: 'session.ready', protocol: 2, resumable: true }]);
        t.feed([
            { v: 2, type: 'turn.started', turn_id: tid, seq: 0,
              request_message_id: 1, model: 'm', user: 'alice', persona: null },
            { v: 2, type: 'part.started', turn_id: tid, seq: 1,
              part_id: 'p0', channel: 'answer' },
            { v: 2, type: 'text.delta', turn_id: tid, seq: 2,
              part_id: 'p0', text: 'a' },
        ]);
        t.session.disconnect();
        t.session.feed({ v: 2, type: 'session.ready', protocol: 2, resumable: true });
        t.feed([
            { v: 2, type: 'text.delta', turn_id: tid, seq: 3,
              part_id: 'p0', text: 'b' },
        ]);
        const afterCatchUp = t.sent.slice();
        t.feed([
            { v: 2, type: 'text.delta', turn_id: tid, seq: 5,
              part_id: 'p0', text: 'gap' },
        ]);
        result.resume_then_gap = {
            afterCatchUp,
            afterGap: t.sent.slice(),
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
    loadSource(sandbox, input.rooms, 'room-host.js');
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

    // a saved reply shows its steps under the badge, above its words; a person's message never does
    run("window.KaziTurnView = { savedSteps: (steps) => { const el = document.createElement('div'); el.className = 'fake-steps'; el.textContent = String(steps && steps.length); return steps ? el : null; }, savedStrip: (steps) => { const el = document.createElement('div'); el.className = 'fake-saves'; return steps ? el : null; } }");
    result.savedSteps = [['kazi', [{}, {}]], ['kazi', undefined], ['bob', [{}]]].map(function ([member, steps], at) {
        const id = 540 + at;
        sandbox.__made = { id: id, member: member, content: 'hi', timestamp: '2026-12-21T10:00:00Z', steps: steps };
        run("createMessage(window.__made, '1')");
        const found = doc.getElementById('message-' + id).querySelectorAll('.fake-steps');
        const saves = doc.getElementById('message-' + id).querySelectorAll('.fake-saves');
        return found.map((el) => [el.textContent, el.parentNode.childNodes.indexOf(el)]).concat(
            saves.map((el) => ['saves', el.parentNode.childNodes.length - el.parentNode.childNodes.indexOf(el)]));
    });
    run("delete window.KaziTurnView");

    // who a message says it is from
    result.authors = ['kazi', 'KAZI', 'kazi-helper', '@kazi', 'mykazi', 'bob'].map(function (member, at) {
        const id = 520 + at;
        sandbox.__made = { id: id, member: member, content: 'hi', timestamp: '2026-12-21T10:00:00Z' };
        run("createMessage(window.__made, '1')");
        const row = doc.getElementById('message-' + id);
        const author = row.querySelector('.message-author');
        return [member, Boolean(row.querySelector('.kazi-message')), !author.classList.contains('visually-hidden')];
    });

    // a line about who is in the room is not a message from Kazi, and its words are only words
    run("createMessage({ id: 530, member: 'kazi', about: 'people', content: 'a<b>b added *dan*.', timestamp: '2026-12-21T10:00:00Z' }, '1')");
    const line = doc.getElementById('message-530');
    result.peopleLine = [line.classList.contains('room-line'), line.querySelectorAll('.content-text').map((el) => el.textContent),
        line.querySelectorAll('.time-label').length, Boolean(line.querySelector('.kazi-badge') || line.querySelector('.message')), Boolean(line.dataset.timestamp)];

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

function bootMain(withComposer) {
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
    if (withComposer) {
        const textarea = doc.createElement('textarea');
        textarea.id = 'chat-message-input';
        doc.body.appendChild(textarea);
        const submit = doc.createElement('button');
        submit.id = 'chat-message-submit';
        doc.body.appendChild(submit);
    }
    loadSource(sandbox, input.store, 'turn-store.js');
    loadSource(sandbox, input.view, 'turn-view.js');
    loadSource(sandbox, input.rooms, 'room-host.js');
    loadSource(sandbox, input.main, 'main.js');
    loadSource(sandbox, input.assistant, 'ai-assistant.js');
    function run(code) { return vm.runInContext(code, sandbox); }
    run("getOrCreateRoomUI('1'); connectToChat('1')");
    const socket = sockets[0];
    function emit(frame) { socket.onmessage({ data: JSON.stringify(frame) }); }
    const list = doc.getElementById('messages-room-1');
    return { env, sandbox, doc, scroller, sockets, socket, run, emit, list };
}

function dispatchFake(target, type, event) {
    const listeners = (target._listeners && target._listeners[type]) || [];
    listeners.slice().forEach(function (fn) { fn(event || { type: type, target: target }); });
}

function runFollowCases() {
    const out = {};

    function openRoom(withComposer) {
        const p = bootMain(withComposer);
        p.run("activateRoomUI('1')");
        p.scroller.scrollHeight = 3000;
        p.scroller.clientHeight = 500;
        p.scroller.clientWidth = 1000;
        p.scroller.scrollTop = 2500;
        dispatchFake(p.scroller, 'scroll', { type: 'scroll', target: p.scroller });
        return p;
    }
    function startTurn(p, turnId) {
        p.emit({ v: 2, type: 'turn.started', turn_id: turnId, seq: 0,
            request_message_id: 1, model: 'm', user: 'alice', persona: null });
        p.emit({ v: 2, type: 'part.started', turn_id: turnId, seq: 1,
            part_id: 'p0', channel: 'answer' });
    }
    function textFrame(p, turnId, seq, text) {
        p.emit({ v: 2, type: 'text.delta', turn_id: turnId, seq: seq,
            part_id: 'p0', text: text });
    }

    function topRoom() {
        const p = bootMain();
        p.run("activateRoomUI('1')");
        p.run("activeRooms['1'].messagesLoaded = true;" +
            "activeRooms['1'].oldestMsgId = 900; activeRooms['1'].hasMore = true;");
        p.scroller.scrollHeight = 500;
        p.scroller.clientHeight = 500;
        p.scroller.clientWidth = 1000;
        p.scroller.scrollTop = 0;
        dispatchFake(p.scroller, 'scroll', { type: 'scroll', target: p.scroller });
        return p;
    }

    function inputStops(kind) {
        const p = openRoom();
        startTurn(p, 't-' + kind);
        p.scroller.scrollTop = 2500;
        dispatchFake(p.scroller, 'scroll', { type: 'scroll', target: p.scroller });
        if (kind === 'wheel') {
            dispatchFake(p.scroller, 'wheel', { deltaY: -120, target: p.scroller });
        } else if (kind === 'touch') {
            dispatchFake(p.scroller, 'touchstart', { touches: [{ clientY: 200 }], target: p.scroller });
            dispatchFake(p.scroller, 'touchmove', { touches: [{ clientY: 320 }], target: p.scroller });
        } else if (kind === 'keyboard') {
            dispatchFake(p.doc, 'keydown', { key: 'ArrowUp', target: p.scroller });
        } else if (kind === 'scrollbar') {
            p.scroller.scrollTop = 2400;
            dispatchFake(p.scroller, 'scroll', { type: 'scroll', target: p.scroller });
            p.scroller.scrollTop = 2500;
        }
        p.scroller.scrollHeight = 3010;
        textFrame(p, 't-' + kind, 2, 'one more live line');
        return p.scroller.scrollTop;
    }

    out.inputs = {
        wheel: inputStops('wheel'),
        touch: inputStops('touch'),
        keyboard: inputStops('keyboard'),
        scrollbar: inputStops('scrollbar'),
    };

    {
        const p = bootMain();
        p.run("activateRoomUI('1')");
        p.scroller.scrollHeight = 500;
        p.scroller.clientHeight = 500;
        p.scroller.clientWidth = 1000;
        p.scroller.scrollTop = 0;
        dispatchFake(p.scroller, 'scroll', { type: 'scroll', target: p.scroller });
        startTurn(p, 't-short');
        p.scroller.scrollTop = 0;
        dispatchFake(p.scroller, 'scroll', { type: 'scroll', target: p.scroller });
        let height = 500;
        Object.defineProperty(p.scroller, 'scrollHeight', {
            configurable: true,
            get() {
                return p.list.textContent.indexOf('long reply text') !== -1 ? 1805 : 500;
            },
            set(value) { height = value; void height; },
        });
        dispatchFake(p.scroller, 'wheel', { deltaY: -120, target: p.scroller });
        const followingAfter = p.run("isChatFollowing()");
        textFrame(p, 't-short', 2, 'long reply text that grows out of view');
        out.nonMoving = {
            shortRoom: { followingAfter: followingAfter, scrollTop: p.scroller.scrollTop },
        };
    }

    {
        const p = openRoom();
        startTurn(p, 't-keyout');
        p.scroller.scrollTop = 2500;
        dispatchFake(p.scroller, 'scroll', { type: 'scroll', target: p.scroller });
        dispatchFake(p.doc, 'keydown', { key: 'ArrowUp', target: { tagName: 'BODY' } });
        const followingAfter = p.run("isChatFollowing()");
        p.scroller.scrollHeight = 3010;
        textFrame(p, 't-keyout', 2, 'one more live line');
        out.nonMoving.keyOutside = { followingAfter: followingAfter, scrollTop: p.scroller.scrollTop };
    }

    {
        const p = openRoom();
        startTurn(p, 't-press');
        p.scroller.scrollTop = 2500;
        dispatchFake(p.scroller, 'scroll', { type: 'scroll', target: p.scroller });
        dispatchFake(p.scroller, 'mousedown', {
            target: p.scroller, offsetX: p.scroller.clientWidth,
        });
        const followingAfter = p.run("isChatFollowing()");
        p.scroller.scrollHeight = 3010;
        textFrame(p, 't-press', 2, 'one more live line');
        out.nonMoving.scrollbarPress = { followingAfter: followingAfter, scrollTop: p.scroller.scrollTop };
    }

    {
        const p = openRoom();
        startTurn(p, 't-inner');
        p.scroller.scrollTop = 2500;
        dispatchFake(p.scroller, 'scroll', { type: 'scroll', target: p.scroller });
        const inner = p.doc.createElement('div');
        inner.style.overflowY = 'auto';
        inner.scrollHeight = 600;
        inner.clientHeight = 200;
        inner.scrollTop = 100;
        p.scroller.appendChild(inner);
        dispatchFake(p.scroller, 'wheel', { deltaY: -120, target: inner });
        const followingAfter = p.run("isChatFollowing()");
        p.scroller.scrollHeight = 3010;
        textFrame(p, 't-inner', 2, 'one more live line');
        out.nonMoving.innerWheel = { followingAfter: followingAfter, scrollTop: p.scroller.scrollTop };
    }

    {
        const p = openRoom();
        startTurn(p, 't-return');
        p.scroller.scrollTop = 2500;
        dispatchFake(p.scroller, 'scroll', { type: 'scroll', target: p.scroller });
        dispatchFake(p.scroller, 'wheel', { deltaY: -120, target: p.scroller });
        p.scroller.scrollHeight = 3010;
        textFrame(p, 't-return', 2, 'stays put');
        const stayed = p.scroller.scrollTop;
        p.scroller.scrollTop = 2510;
        dispatchFake(p.scroller, 'scroll', { type: 'scroll', target: p.scroller });
        p.scroller.scrollHeight = 3020;
        textFrame(p, 't-return', 3, 'follows again');
        out.returnToBottom = { stayed: stayed, resumed: p.scroller.scrollTop };
    }

    {
        const p = openRoom(true);
        p.scroller.scrollTop = 100;
        dispatchFake(p.scroller, 'scroll', { type: 'scroll', target: p.scroller });
        const inputEl = p.doc.getElementById('chat-message-input');
        inputEl.value = 'hello there';
        const before = p.socket.sent.length;
        dispatchFake(p.doc.getElementById('chat-message-submit'), 'click', { type: 'click' });
        const afterSend = p.scroller.scrollTop;
        p.scroller.scrollHeight = 3010;
        p.emit({ v: 2, type: 'turn.started', turn_id: 't-send', seq: 0,
            request_message_id: 1, model: 'm', user: 'alice', persona: null });
        out.send = {
            sent: p.socket.sent.slice(before).map(function (m) { return m.command; }),
            scrollTop: afterSend,
            scrollHeight: 3000,
            afterFrame: p.scroller.scrollTop,
        };

        const q = openRoom(true);
        q.scroller.scrollTop = 100;
        dispatchFake(q.scroller, 'scroll', { type: 'scroll', target: q.scroller });
        const beforeDirect = q.socket.sent.length;
        q.socket.send(JSON.stringify({
            command: 'new_message', message: 'quick reply', from: 'alice', chatid: '1',
        }));
        const directScrollTop = q.scroller.scrollTop;
        q.scroller.scrollHeight = 3010;
        q.emit({ v: 2, type: 'turn.started', turn_id: 't-direct', seq: 0,
            request_message_id: 1, model: 'm', user: 'alice', persona: null });
        out.directSend = {
            sent: q.socket.sent.slice(beforeDirect).map(function (m) { return m.command; }),
            scrollTop: directScrollTop,
            afterFrame: q.scroller.scrollTop,
        };
    }

    {
        const p = openRoom();
        p.run("activeRooms['1'].messagesLoaded = true; activeRooms['1'].oldestMsgId = 900;");
        p.scroller.scrollTop = 2500;
        dispatchFake(p.scroller, 'scroll', { type: 'scroll', target: p.scroller });
        const before = p.socket.sent.length;
        p.run("loadOlderMessages('1')");
        const blocked = {
            sent: p.socket.sent.length - before,
            loading: Boolean(p.run("activeRooms['1'].isLoadingHistory")),
        };
        dispatchFake(p.scroller, 'wheel', { deltaY: -120, target: p.scroller });
        p.scroller.scrollTop = 2400;
        dispatchFake(p.scroller, 'scroll', { type: 'scroll', target: p.scroller });
        p.run("loadOlderMessages('1')");
        const lastSent = p.socket.sent[p.socket.sent.length - 1];
        out.olderUntilScrollUp = {
            blocked: blocked,
            allowedSent: p.socket.sent.length - before,
            allowedLoading: Boolean(p.run("activeRooms['1'].isLoadingHistory")),
            fetchBeforeId: Boolean(lastSent && lastSent.command === 'fetch_messages' &&
                Object.prototype.hasOwnProperty.call(lastSent, 'before_id')),
        };
    }

    out.olderWhileConnecting = ['1', '2'].map(function (shown) {
        const p = openRoom();
        p.socket.onopen();
        p.run("activeRooms['1'].messagesLoaded = true; activeRooms['1'].oldestMsgId = 900;");
        dispatchFake(p.scroller, 'wheel', { deltaY: -120, target: p.scroller });
        const before = p.socket.sent.length;
        p.socket.readyState = 0;
        p.run("loadOlderMessages('1'); loadOlderMessages('1')");
        const waiting = p.socket.sent.length - before;
        p.run("window.currentRoomId = '" + shown + "'");
        p.socket.readyState = 1;
        p.socket.onopen();
        const asked = p.socket.sent.slice(before);
        p.socket.onclose({ code: 1006 });
        p.socket.onopen();
        return { waiting: waiting, asked: asked, later: p.socket.sent.length - before - asked.length };
    });

    // Two pages are on screen when the connection drops; `newest` is the oldest message of the page it comes back with.
    out.olderAfterReconnect = [1100, 1300].map(function (newest) {
        const p = openRoom();
        const page = function (id) {
            p.emit({ v: 2, type: 'messages', messages: [{
                id: id, member: 'bob', content: 'message ' + id, turn_id: null,
                timestamp: '2026-12-20T10:00:00Z', parent_id: null }],
                has_more: true, oldest_id: id });
        };
        const older = function () {
            dispatchFake(p.scroller, 'wheel', { deltaY: -120, target: p.scroller });
            p.run("loadOlderMessages('1')");
        };
        const before = p.socket.sent.length;
        p.socket.onopen(); page(1100); older(); page(1000);
        p.socket.onclose({ code: 1006 });
        p.socket.readyState = 0; older(); p.socket.readyState = 1;
        p.socket.onopen(); p.emit({ v: 2, type: 'session.ready' });
        page(900); page(newest); older();
        return p.socket.sent.slice(before).map(function (sent) { return sent.before_id || 'newest'; });
    });

    {
        const p = openRoom();
        p.run("activeRooms['1'].messagesLoaded = true; activeRooms['1'].oldestMsgId = 900;");
        dispatchFake(p.scroller, 'wheel', { deltaY: -120, target: p.scroller });
        p.scroller.scrollTop = 200;
        dispatchFake(p.scroller, 'scroll', { type: 'scroll', target: p.scroller });
        p.run("loadOlderMessages('1')");
        const snapshot = p.run("activeRooms['1'].scrollRestoreData");
        p.run("activateRoomUI('2')");
        p.run("activateRoomUI('1')");
        p.scroller.scrollHeight = 3500;
        p.emit({ v: 2, type: 'messages', messages: [{
            id: 601, member: 'bob', content: 'old', turn_id: null,
            timestamp: '2026-12-20T10:00:00Z', parent_id: null }],
            has_more: true, oldest_id: 601 });
        out.staleOlder = {
            snapshot: snapshot ? {
                prevScrollTop: snapshot.prevScrollTop,
                prevScrollHeight: snapshot.prevScrollHeight,
            } : null,
            scrollTop: p.scroller.scrollTop,
            inserted: Boolean(p.doc.getElementById('message-601')),
        };
    }

    {
        const p = openRoom();
        p.run("activeRooms['1'].oldestMsgId = 1000;" +
            "activeRooms['1'].messagesLoaded = true; activeRooms['1'].hasMore = true;");
        dispatchFake(p.scroller, 'wheel', { deltaY: -120, target: p.scroller });
        p.scroller.scrollTop = 200;
        dispatchFake(p.scroller, 'scroll', { type: 'scroll', target: p.scroller });
        p.run("loadOlderMessages('1')");
        p.run("reloadRoomMessages('1')");
        p.emit({ v: 2, type: 'messages', messages: [{
            id: 1100, member: 'bob', content: 'fresh newest', turn_id: null,
            timestamp: '2026-12-21T10:00:00Z', parent_id: null }],
            has_more: true, oldest_id: 1100 });
        const fresh = {
            inserted: Boolean(p.doc.getElementById('message-1100')),
            scrollTop: p.scroller.scrollTop,
        };
        p.scroller.scrollHeight = 3600;
        p.emit({ v: 2, type: 'messages', messages: [{
            id: 601, member: 'bob', content: 'stale older', turn_id: null,
            timestamp: '2026-12-20T10:00:00Z', parent_id: null }],
            has_more: true, oldest_id: 601 });
        out.staleReload = {
            fresh: fresh,
            insertedStale: Boolean(p.doc.getElementById('message-601')),
            scrollTop: p.scroller.scrollTop,
        };
    }

    {
        const p = openRoom();
        p.run("activeRooms['1'].oldestMsgId = 1000;" +
            "activeRooms['1'].messagesLoaded = true; activeRooms['1'].hasMore = true;");
        dispatchFake(p.scroller, 'wheel', { deltaY: -120, target: p.scroller });
        p.scroller.scrollTop = 200;
        dispatchFake(p.scroller, 'scroll', { type: 'scroll', target: p.scroller });
        p.run("loadOlderMessages('1')");
        p.run("reloadRoomMessages('1')");
        p.scroller.scrollHeight = 3500;
        p.emit({ v: 2, type: 'messages', messages: [], has_more: true, oldest_id: null });
        p.emit({ v: 2, type: 'messages', messages: [{
            id: 1100, member: 'bob', content: 'newest after empty', turn_id: null,
            timestamp: '2026-12-21T10:00:00Z', parent_id: null }],
            has_more: true, oldest_id: 1100 });
        out.emptyOlder = {
            inserted: Boolean(p.doc.getElementById('message-1100')),
            scrollTop: p.scroller.scrollTop,
        };
    }

    {
        const p = openRoom();
        p.run("reloadRoomMessages('1')");
        dispatchFake(p.scroller, 'wheel', { deltaY: -120, target: p.scroller });
        p.scroller.scrollTop = 200;
        dispatchFake(p.scroller, 'scroll', { type: 'scroll', target: p.scroller });
        const before = p.socket.sent.length;
        p.run("loadOlderMessages('1')");
        const blocked = {
            sent: p.socket.sent.length - before,
            loading: Boolean(p.run("activeRooms['1'].isLoadingHistory")),
            snapshot: Boolean(p.run("activeRooms['1'].scrollRestoreData")),
        };
        p.scroller.scrollHeight = 3500;
        p.emit({ v: 2, type: 'messages', messages: [{
            id: 1100, member: 'bob', content: 'newest page', turn_id: null,
            timestamp: '2026-12-21T10:00:00Z', parent_id: null }],
            has_more: true, oldest_id: 1100 });
        out.nullBefore = {
            blocked: blocked,
            scrollTop: p.scroller.scrollTop,
            inserted: Boolean(p.doc.getElementById('message-1100')),
            loading: Boolean(p.run("activeRooms['1'].isLoadingHistory")),
            snapshot: Boolean(p.run("activeRooms['1'].scrollRestoreData")),
            consumedKind: p.run(
                "typeof consumeMessagesRequest === 'function' ? " +
                "consumeMessagesRequest({ pendingFetches: [{ kind: 'latest' }, " +
                "{ kind: 'older', token: 1, beforeId: null }] }, " +
                "{ messages: [{ id: 1100 }] }).kind : null"
            ),
        };
    }

    {
        const p = openRoom();
        p.run("activeRooms['1'].oldestMsgId = 1000;" +
            "activeRooms['1'].messagesLoaded = true; activeRooms['1'].hasMore = true;");
        dispatchFake(p.scroller, 'wheel', { deltaY: -120, target: p.scroller });
        p.scroller.scrollTop = 200;
        dispatchFake(p.scroller, 'scroll', { type: 'scroll', target: p.scroller });
        p.run("loadOlderMessages('1')");
        p.run("reloadRoomMessages('1')");
        p.emit({ v: 2, type: 'messages', messages: [{
            id: 1100, member: 'bob', content: 'fresh newest', turn_id: null,
            timestamp: '2026-12-21T10:00:00Z', parent_id: null }],
            has_more: true, oldest_id: 1100 });
        p.run("loadOlderMessages('1')");
        p.emit({ v: 2, type: 'messages', messages: [{
            id: 701, member: 'bob', content: 'stale old', turn_id: null,
            timestamp: '2026-12-20T09:00:00Z', parent_id: null }],
            has_more: true, oldest_id: 701 });
        p.emit({ v: 2, type: 'messages', messages: [{
            id: 601, member: 'bob', content: 'valid older', turn_id: null,
            timestamp: '2026-12-20T10:00:00Z', parent_id: null }],
            has_more: true, oldest_id: 601 });
        const order = p.list.children.filter(function (el) {
            return el.id && el.id.indexOf('message-') === 0;
        }).map(function (el) { return el.id; });
        let pendingAfterClose = null;
        if (p.run("Array.isArray(activeRooms['1'].pendingFetches)")) {
            p.run("activeRooms['1'].pendingFetches.push({ kind: 'latest' });" +
                "activeRooms['1'].socket.onclose({ code: 1000 });");
            pendingAfterClose = p.run("activeRooms['1'].pendingFetches.length");
        }
        out.newerOlder = {
            staleInserted: Boolean(p.doc.getElementById('message-701')),
            validInserted: Boolean(p.doc.getElementById('message-601')),
            order: order,
            pendingAfterClose: pendingAfterClose,
        };
    }

    {
        function topRequestSite(kind) {
            const p = topRoom();
            const before = p.socket.sent.length;
            if (kind === 'wheel') {
                for (let i = 0; i < 4; i += 1) {
                    dispatchFake(p.scroller, 'wheel', { deltaY: -120, target: p.scroller });
                }
            } else if (kind === 'touch') {
                dispatchFake(p.scroller, 'touchstart', {
                    touches: [{ clientY: 200 }], target: p.scroller,
                });
                for (let i = 0; i < 4; i += 1) {
                    dispatchFake(p.scroller, 'touchmove', {
                        touches: [{ clientY: 240 + i * 40 }], target: p.scroller,
                    });
                }
            } else if (kind === 'keyboard') {
                for (let i = 0; i < 4; i += 1) {
                    dispatchFake(p.doc, 'keydown', { key: 'ArrowUp', target: p.scroller });
                }
            }
            const sent = p.socket.sent.slice(before).filter(function (m) {
                return m.command === 'fetch_messages';
            });
            return {
                count: sent.length,
                beforeId: sent.length ? sent[0].before_id : null,
                loading: Boolean(p.run("activeRooms['1'].isLoadingHistory")),
                following: p.run("isChatFollowing()"),
                queue: p.run("activeRooms['1'].pendingFetches.map(function (r) { return r.kind; })"),
            };
        }
        out.topRequests = {
            wheel: topRequestSite('wheel'),
            touch: topRequestSite('touch'),
            keyboard: topRequestSite('keyboard'),
        };
    }

    {
        const p = topRoom();
        Object.defineProperty(p.scroller, 'scrollHeight', {
            configurable: true,
            get() {
                const text = p.list.textContent;
                if (text.indexOf('LIVE AFTER OLDER') !== -1) return 1000;
                if (text.indexOf('OLDER PAGE MARKER') !== -1) return 900;
                return 500;
            },
            set() {},
        });
        dispatchFake(p.scroller, 'wheel', { deltaY: -120, target: p.scroller });
        const afterRequest = {
            sent: p.socket.sent.filter(function (m) { return m.command === 'fetch_messages'; }).length,
            following: p.run("isChatFollowing()"),
        };
        p.emit({ v: 2, type: 'messages', messages: [{
            id: 601, member: 'bob', content: 'OLDER PAGE MARKER', turn_id: null,
            timestamp: '2026-12-20T10:00:00Z', parent_id: null }],
            has_more: true, oldest_id: 601 });
        const afterOlder = {
            scrollTop: p.scroller.scrollTop,
            inserted: Boolean(p.doc.getElementById('message-601')),
            following: p.run("isChatFollowing()"),
            loading: Boolean(p.run("activeRooms['1'].isLoadingHistory")),
        };
        startTurn(p, 't-after-older');
        textFrame(p, 't-after-older', 2, 'LIVE AFTER OLDER');
        const afterLive = {
            scrollTop: p.scroller.scrollTop,
            following: p.run("isChatFollowing()"),
        };
        out.olderPlace = { afterRequest: afterRequest, afterOlder: afterOlder, afterLive: afterLive };
    }

    {
        const p = topRoom();
        dispatchFake(p.scroller, 'wheel', { deltaY: -120, target: p.scroller });
        p.emit({ v: 2, type: 'messages', messages: [{
            id: 601, member: 'bob', content: 'older still fits', turn_id: null,
            timestamp: '2026-12-20T10:00:00Z', parent_id: null }],
            has_more: true, oldest_id: 601 });
        const afterFirst = {
            scrollTop: p.scroller.scrollTop,
            loading: Boolean(p.run("activeRooms['1'].isLoadingHistory")),
            oldest: p.run("activeRooms['1'].oldestMsgId"),
        };
        dispatchFake(p.scroller, 'wheel', { deltaY: -120, target: p.scroller });
        out.nextOlderPage = {
            afterFirst: afterFirst,
            sent: p.socket.sent.filter(function (m) { return m.command === 'fetch_messages'; })
                .map(function (m) { return m.before_id; }),
        };
    }

    function loadedRoomWithOlderLoading(loadLatestBeforeOlder) {
        const p = openRoom();
        p.run("activeRooms['1'].messagesLoaded = true;" +
            "activeRooms['1'].oldestMsgId = 900; activeRooms['1'].hasMore = true;");
        dispatchFake(p.scroller, 'wheel', { deltaY: -120, target: p.scroller });
        if (loadLatestBeforeOlder) {
            p.run("FetchMessages('1')");
            p.run("loadOlderMessages('1')");
        } else {
            p.run("loadOlderMessages('1')");
            p.run("FetchMessages('1')");
        }
        return p;
    }

    {
        const p = loadedRoomWithOlderLoading(false);
        const beforeErr = p.socket.sent.length;
        p.emit({ v: 2, type: 'error', code: 'fetch_failed', message: 'Messages could not be loaded.' });
        const failed = {
            queue: p.run("activeRooms['1'].pendingFetches.map(function (r) { return r.kind; })"),
            loading: Boolean(p.run("activeRooms['1'].isLoadingHistory")),
            restore: Boolean(p.run("activeRooms['1'].scrollRestoreData")),
            loader: p.doc.getElementById('history-loader-1').style.display,
        };
        p.run("loadOlderMessages('1')");
        const afterRetry = {
            queue: p.run("activeRooms['1'].pendingFetches.map(function (r) { return r.kind; })"),
            loading: Boolean(p.run("activeRooms['1'].isLoadingHistory")),
            restore: Boolean(p.run("activeRooms['1'].scrollRestoreData")),
            sentBeforeId: p.socket.sent.slice(beforeErr).filter(function (m) {
                return m.command === 'fetch_messages' && m.before_id === 900;
            }).length,
        };
        const q = loadedRoomWithOlderLoading(false);
        q.emit({ v: 2, type: 'error', code: 'server_error', message: 'boom' });
        const otherError = {
            queue: q.run("activeRooms['1'].pendingFetches.map(function (r) { return r.kind; })"),
            loading: Boolean(q.run("activeRooms['1'].isLoadingHistory")),
            restore: Boolean(q.run("activeRooms['1'].scrollRestoreData")),
            loader: q.doc.getElementById('history-loader-1').style.display,
        };
        q.emit({ v: 2, type: 'error', code: 'fetch_failed', message: 'Messages could not be loaded.' });
        const afterOtherThenFail = {
            queue: q.run("activeRooms['1'].pendingFetches.map(function (r) { return r.kind; })"),
            loading: Boolean(q.run("activeRooms['1'].isLoadingHistory")),
            restore: Boolean(q.run("activeRooms['1'].scrollRestoreData")),
            loader: q.doc.getElementById('history-loader-1').style.display,
        };
        out.fetchFailed = {
            failed: failed,
            afterRetry: afterRetry,
            otherError: otherError,
            afterOtherThenFail: afterOtherThenFail,
        };
    }

    {
        const p = loadedRoomWithOlderLoading(true);
        p.emit({ v: 2, type: 'error', code: 'fetch_failed', message: 'Messages could not be loaded.' });
        out.fetchFailedLatest = {
            queue: p.run("activeRooms['1'].pendingFetches.map(function (r) { return r.kind; })"),
            loading: Boolean(p.run("activeRooms['1'].isLoadingHistory")),
            restore: Boolean(p.run("activeRooms['1'].scrollRestoreData")),
            loader: p.doc.getElementById('history-loader-1').style.display,
        };
    }

    {
        const p = openRoom();
        p.run("activeRooms['1'].messagesLoaded = true;" +
            "activeRooms['1'].oldestMsgId = 900; activeRooms['1'].hasMore = true;");
        dispatchFake(p.scroller, 'wheel', { deltaY: -120, target: p.scroller });
        p.run("loadOlderMessages('1')");
        p.run("reloadRoomMessages('1')");
        p.emit({ v: 2, type: 'error', code: 'fetch_failed', message: 'Messages could not be loaded.' });
        const afterOlderFail = {
            queue: p.run("activeRooms['1'].pendingFetches.map(function (r) { return r.kind; })"),
            loading: Boolean(p.run("activeRooms['1'].isLoadingHistory")),
            restore: Boolean(p.run("activeRooms['1'].scrollRestoreData")),
            loader: p.doc.getElementById('history-loader-1').style.display,
        };
        p.emit({ v: 2, type: 'error', code: 'fetch_failed', message: 'Messages could not be loaded.' });
        out.fetchFailedReload = {
            afterOlderFail: afterOlderFail,
            afterLatestFail: {
                queue: p.run("activeRooms['1'].pendingFetches.map(function (r) { return r.kind; })"),
                loader: p.doc.getElementById('history-loader-1').style.display,
            },
        };
    }

    {
        const p = openRoom();
        const nearBefore = p.run(
            "var sharedA = Object.create(window.KaziAssistant.prototype);" +
            "sharedA.username = 'alice';" +
            "sharedA.chatHistory = document.getElementById('chat-rooms-container');" +
            "sharedA.isThinking = false; sharedA._isNearBottom();"
        );
        dispatchFake(p.scroller, 'wheel', { deltaY: -120, target: p.scroller });
        p.scroller.scrollTop = 2380;
        dispatchFake(p.scroller, 'scroll', { type: 'scroll', target: p.scroller });
        out.sharedFollow = {
            nearBefore: nearBefore,
            nearAfter: p.run("sharedA._isNearBottom()"),
        };
    }

    return out;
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

    // after an answered pause the rest of the turn is drawn below the answer (#473)
    {
        const p = bootMain();
        const say = (id, member, content, extra) => Object.assign({ id, member, content,
            turn_id: null, parent_id: null, timestamp: '2026-12-21T10:00:00Z' }, extra);
        const saved = (message) => p.emit({ v: 2, type: 'ai_message_saved', command: 'ai_message_saved', message });
        const human = (id, content) => p.emit({ v: 2, type: 'message.created', message: say(id, 'alice', content) });
        let seq = 0;
        const turn = (type, extra) => p.emit(Object.assign({ v: 2, type, turn_id: 't-split', seq: seq++ }, extra));
        const ask = (approval, prompt, id) => {
            turn('notice', { kind: 'info', text: prompt });
            turn('approval.requested', { approval_id: approval, owner: 'alice', prompt_text: prompt,
                calls: [], effects: null, tier: 'bounded', expires_at: null });
            turn('turn.paused', { pause_kind: 'approval', expires_at: null, approval_id: approval });
            saved(say(id, 'kazi', prompt));
        };
        const goOn = (approval, id) => {
            turn('approval.resolved', { approval_id: approval, decision: 'approved', by: 'alice' });
            turn('turn.resumed', { request_message_id: id });
        };
        const words = ['Please run', 'Question one', 'Autopilot', 'Armed notice', 'Question two', 'Yes', 'All done'];
        const order = () => p.list.querySelectorAll('.message').map((el) =>
            words.filter((word) => el.textContent.indexOf(word) !== -1).join('+'));
        human(1, 'Please run');
        turn('turn.started', { request_message_id: 1, model: 'm', user: 'alice', persona: null });
        ask('a1', 'Question one', 2);
        human(3, 'Autopilot');
        saved(say(4, 'kazi', 'Armed notice', { turn_continues: true }));
        goOn('a1', 3);
        ask('a2', 'Question two', 5);
        human(6, 'Yes');
        goOn('a2', 6);
        turn('part.started', { part_id: 'p0', channel: 'answer' });
        turn('text.delta', { part_id: 'p0', text: 'All done' });
        const during = order();
        const history = { v: 2, type: 'messages', has_more: false, oldest_id: 1, messages: [
            say(6, 'alice', 'Yes'), say(5, 'kazi', 'Question two', { turn_id: 't-split' }),
            say(4, 'kazi', 'Armed notice'), say(3, 'alice', 'Autopilot'),
            say(2, 'kazi', 'Question one', { turn_id: 't-split' }),
            say(1, 'alice', 'Please run', { turn_id: 't-split' })] };
        p.emit(history);
        const reconnected = order();
        turn('turn.completed', { final_message_id: 7, final_text: 'All done', end_reason: 'finished' });
        saved(say(7, 'kazi', 'All done'));
        const ended = order();
        p.emit(Object.assign({}, history, { messages:
            [say(7, 'kazi', 'All done', { turn_id: 't-split' })].concat(history.messages) }));
        out.answeredPause = { during, reconnected, ended, refetched: order(),
            ids: p.list.childNodes.map((el) => String(el.id || '')).filter((id) => id.indexOf('message-') === 0) };
    }

    // a turn that saves, asks, and saves again: each row keeps its own saves, and an opened list stays open
    {
        const p = bootMain();
        let seq = 0;
        const turn = (type, extra) => p.emit(Object.assign({ v: 2, type, turn_id: 't-saves', seq: seq++ }, extra));
        const human = (id, content) => p.emit({ v: 2, type: 'message.created', message: { id, member: 'alice', content,
            turn_id: null, parent_id: null, timestamp: '2026-12-21T10:00:00Z' } });
        const save = (target) => {
            turn('tool.started', { call_id: target, name: 'create_note', kind: 'tool', summary: '' });
            turn('tool.result', { call_id: target, status: 'ok', duration_ms: null, effect: 'verified', target });
        };
        const strips = () => p.list.querySelectorAll('.kazi-saves').map((el) => el.querySelectorAll('.kazi-save-target').map((x) => x.textContent));
        human(1, 'Save these');
        turn('turn.started', { request_message_id: 1, model: 'm', user: p.sandbox.usernameGlobal, persona: null });
        ['a', 'b', 'c', 'd'].forEach(save);
        turn('approval.requested', { approval_id: 'a1', owner: 'alice', prompt_text: 'Go on?', calls: [], effects: null, tier: 'bounded', expires_at: null });
        turn('turn.paused', { pause_kind: 'approval', expires_at: null, approval_id: 'a1' });
        const waiting = strips();
        p.list.querySelector('.kazi-saves-more').open = true;
        human(2, 'Yes');
        turn('approval.resolved', { approval_id: 'a1', decision: 'approved', by: 'alice' });
        const open = Boolean(p.list.querySelector('.kazi-saves-more').open);
        turn('turn.resumed', { request_message_id: 2 });
        save('e');
        turn('turn.completed', { final_message_id: 3, final_text: 'All saved.', end_reason: 'finished' });
        out.savesAroundAPause = { waiting, open, ended: strips() };
    }

    // what failed before a question and went out after the yes: the row above loses its line, as a reload shows it
    out.madeUpAcrossAPause = [false, true].map((fetched) => {
        const p = bootMain();
        let seq = 0;
        const turn = (type, extra) => p.emit(Object.assign({ v: 2, type, turn_id: 't-made', seq: seq++ }, extra));
        const human = (id, content) => p.emit({ v: 2, type: 'message.created', message: { id, member: 'alice', content,
            turn_id: null, parent_id: null, timestamp: '2026-12-21T10:00:00Z' } });
        const send = (call_id, effect, extra) => {
            turn('tool.started', { call_id, name: 'send_telegram_message', kind: 'tool', summary: '' });
            turn('tool.result', Object.assign({ call_id, status: effect === 'failed' ? 'error' : 'ok', duration_ms: null, effect, target: call_id }, extra));
        };
        const lines = () => p.list.querySelectorAll('.kazi-save').map((el) => el.textContent);
        if (fetched) {
            const step = (call_id) => ({ call_id, name: 'send_telegram_message', kind: 'tool', status: 'error', effect: 'failed', target: call_id });
            const row = (id, turn_id) => ({ id, member: 'kazi', content: 'Go on? ' + id, turn_id, parent_id: null,
                timestamp: '2026-12-21T10:00:00Z', steps: [step('a'), step('b')] });
            p.emit({ v: 2, type: 'turn.resync', turn_id: 't-made', state: 'paused', final_message_id: null, active_part: null });
            p.emit({ v: 2, type: 'messages', has_more: false, oldest_id: 1, messages: [row(2, 't-made'), row(1, 't-other')] });
            seq = 6;
        } else {
            human(1, 'Tell them');
            turn('turn.started', { request_message_id: 1, model: 'm', user: p.sandbox.usernameGlobal, persona: null });
            send('a', 'failed');
            send('b', 'failed');
            turn('turn.paused', { pause_kind: 'approval', expires_at: null, approval_id: 'a1' });
        }
        const waiting = lines();
        human(3, 'Yes');
        turn('turn.resumed', { request_message_id: 3 });
        send('c', 'accepted', { settled: ['a'] });
        turn('turn.failed', { reason_code: 'effect_failed', partial: true, final_message_id: 4, final_text: 'Told.' });
        return [waiting, lines()];
    });

    // the page fetched afresh while a second question waits: nothing earlier is left out
    {
        const p = bootMain();
        const row = (id, member, content) => ({ id, member, content, turn_id: 't-again',
            parent_id: null, timestamp: '2026-12-21T10:00:00Z' });
        p.emit({ v: 2, type: 'turn.started', turn_id: 't-again', seq: 0,
            request_message_id: 1, model: 'm', user: 'alice', persona: null });
        p.emit({ v: 2, type: 'notice', turn_id: 't-again', seq: 1, kind: 'info', text: 'Second question' });
        p.emit({ v: 2, type: 'turn.paused', turn_id: 't-again', seq: 2,
            pause_kind: 'approval', expires_at: null, approval_id: 'b2' });
        p.emit({ v: 2, type: 'messages', has_more: false, oldest_id: 1, messages: [
            row(3, 'kazi', 'Second question'), row(2, 'kazi', 'First question'), row(1, 'alice', 'Please run')] });
        out.pausedAgainFetch = ['message-1', 'message-2', 'message-3'].map((id) =>
            p.list.querySelectorAll('#' + id).length);
    }

    // a reply that ended live, then a fetch that brings its turn's question for the first time
    {
        const p = bootMain();
        const row = (id, member, content) => ({ id, member, content, turn_id: 't-late',
            parent_id: null, timestamp: '2026-12-21T10:00:00Z' });
        p.emit({ v: 2, type: 'turn.started', turn_id: 't-late', seq: 0,
            request_message_id: 1, model: 'm', user: 'alice', persona: null });
        p.emit({ v: 2, type: 'turn.completed', turn_id: 't-late', seq: 1,
            final_message_id: 4, final_text: 'The reply', end_reason: 'finished' });
        p.emit({ v: 2, type: 'messages', has_more: false, oldest_id: 2, messages: [
            row(4, 'kazi', 'The reply'), row(3, 'alice', 'Yes'), row(2, 'kazi', 'The question')] });
        out.lateQuestion = ['The question', 'The reply'].map((text) => p.list.childNodes
            .filter((el) => String(el.textContent || '').indexOf(text) !== -1).map((el) => el.id));
    }

    // a pause that ends in every other way: each message once, in the order a reload shows (#473)
    {
        const story = (answer) => {
            const p = bootMain();
            const say = (id, member, content, turnId, at) => ({ id, member, content,
                turn_id: turnId || null, parent_id: null, timestamp: at || '2026-12-21T10:00:00Z' });
            const seqs = {};
            const s = {
                turn: (type, extra, id = 't-1') => p.emit(Object.assign(
                    { v: 2, type, turn_id: id, seq: seqs[id] = (id in seqs ? seqs[id] + 1 : 0) }, extra)),
                skip: (n) => { seqs['t-1'] = n; },
                raw: p.emit,
                saved: (id, text, extra) => p.emit({ v: 2, type: 'ai_message_saved', command: 'ai_message_saved',
                    message: Object.assign(say(id, 'kazi', text), extra) }),
                human: (id, text) => p.emit({ v: 2, type: 'message.created', message: say(id, 'alice', text) }),
                fetch: (...rows) => p.emit({ v: 2, type: 'messages', has_more: false, oldest_id: 1,
                    messages: rows.reverse().map((row) => say(...row)) }),
                start: (id, request) => s.turn('turn.started',
                    { request_message_id: request, model: 'm', user: 'alice', persona: null }, id),
                ask: (saved = true) => {
                    s.human(1, 'Please run');
                    s.start('t-1', 1);
                    s.turn('notice', { kind: 'info', text: 'The question' });
                    s.turn('approval.requested', { approval_id: 'a1', owner: 'alice', prompt_text: 'The question',
                        calls: [], effects: null, tier: 'bounded', expires_at: null });
                    s.turn('turn.paused', { pause_kind: 'approval', expires_at: null, approval_id: 'a1' });
                    if (saved) s.saved(2, 'The question');
                },
                goOn: (text) => {
                    s.turn('approval.resolved', { approval_id: 'a1', decision: 'approved', by: 'alice' });
                    s.turn('turn.resumed', { request_message_id: 3 });
                    s.turn('part.started', { part_id: 'p0', channel: 'answer' });
                    s.turn('text.delta', { part_id: 'p0', text });
                },
                end: (type, id, text) => s.turn(type, { final_message_id: id, final_text: text,
                    end_reason: 'finished', reason: 'x', reason_code: 'error', partial: false }),
                days: () => p.list.childNodes.filter((el) => el.className === 'date-separator' || el.tagName === 'LI')
                    .map((el) => (el.className === 'date-separator' ? 'day' : String(el.id || ''))),
                rows: () => p.list.childNodes.filter((el) => el.querySelector && el.querySelector('.message'))
                    .map((el) => [String(el.id || ''), ['Please run', 'The question', 'Answered', 'Okay, cancelled.',
                        'The rest', 'Armed', 'Stopped.', 'Something else', 'Other reply', 'Kazi could not finish this.']
                        .filter((word) => el.textContent.indexOf(word) !== -1).join('+')]),
            };
            return s;
        };
        const asked = [[1, 'alice', 'Please run', 't-1'], [2, 'kazi', 'The question', 't-1']];
        const yes = [3, 'alice', 'Answered'];
        const rest = [7, 'kazi', 'The rest', 't-1'];
        const cases = out.pauses = {};
        let s = story();
        s.ask(); s.goOn('The rest'); s.fetch(...asked, yes);
        cases.reconnectRunning = s.rows().map((row) => row[1]);
        s.end('turn.completed', 7, 'The rest');
        cases.reconnectRunningEnded = s.rows();

        s = story();
        s.ask(); s.goOn('The rest'); s.end('turn.completed', 7, 'The rest'); s.fetch(...asked, yes, rest);
        cases.reconnectEnded = s.rows();

        s = story();
        s.ask(); s.human(3, 'Answered');
        s.turn('notice', { kind: 'info', text: 'Okay, cancelled.' });
        s.turn('approval.resolved', { approval_id: 'a1', decision: 'declined', by: 'alice' });
        s.end('turn.cancelled', null); s.saved(4, 'Okay, cancelled.');
        cases.declined = s.rows();
        s.fetch(...asked, yes, [4, 'kazi', 'Okay, cancelled.', 't-1']);
        cases.declinedRefetched = s.rows();

        s = story();
        s.ask(); s.human(3, 'Answered'); s.goOn('The rest');
        s.end('turn.cancelled', null); s.saved(4, 'The rest');
        cases.stopped = s.rows();

        s = story();
        s.ask(); s.human(3, 'Answered');
        s.turn('approval.resolved', { approval_id: 'a1', decision: 'approved', by: 'alice' });
        s.turn('turn.resumed', { request_message_id: 3 });
        s.end('turn.cancelled', null); s.fetch(...asked, yes);
        cases.stoppedSilently = s.rows().map((row) => row[1]);

        s = story();
        s.human(1, 'Please run'); s.start('t-1', 1); s.end('turn.failed', null); s.fetch(asked[0]);
        cases.failedRefetched = s.rows().map((row) => row[1]);

        // a turn that another device started: its request comes only with the fetch
        s = story();
        s.start('t-1', 1); s.end('turn.failed', null); s.fetch(asked[0]);
        cases.requestFetched = s.rows().map((row) => row[1]);

        s = story();
        s.ask();
        s.raw({ v: 2, type: 'turn.resync', turn_id: 't-1', state: 'paused', final_message_id: null });
        s.fetch(...asked);
        cases.resyncWaiting = s.rows();
        s.human(3, 'Answered'); s.skip(9); s.goOn('The rest'); s.end('turn.completed', 7, 'The rest');
        cases.resyncAnswered = s.rows();

        // the same resync, then a no; and the room is opened again later
        const no = () => {
            s.turn('notice', { kind: 'info', text: 'Okay, cancelled.' });
            s.turn('approval.resolved', { approval_id: 'a1', decision: 'declined', by: 'alice' });
            s.end('turn.cancelled', null); s.saved(4, 'Okay, cancelled.');
        };
        s = story();
        s.ask();
        s.raw({ v: 2, type: 'turn.resync', turn_id: 't-1', state: 'paused', final_message_id: null });
        s.fetch(...asked); s.human(3, 'Answered'); s.skip(9); no();
        cases.resyncDeclined = s.rows();
        s.fetch(...asked, yes, [4, 'kazi', 'Okay, cancelled.', 't-1']);
        cases.resyncDeclinedRefetched = s.rows();

        s = story();
        s.fetch(...asked); s.human(3, 'Answered'); s.skip(9); no();
        cases.openedThenDeclined = s.rows();

        s = story();
        s.ask(); s.human(3, 'Answered');
        s.turn('turn.resumed', { request_message_id: 3 });
        s.turn('notice', { kind: 'info', text: 'Continuing.' });
        s.turn('part.started', { part_id: 'p0', channel: 'answer' });
        s.turn('text.delta', { part_id: 'p0', text: 'The rest' });
        s.end('turn.cancelled', null); s.saved(4, 'Continuing. The rest [Harness: you stopped this]');
        cases.stoppedAfterNotice = s.rows();

        s = story();
        s.ask(); s.start('t-2', 1); s.human(3, 'Answered');
        s.saved(4, 'Armed', { turn_continues: true });
        cases.armedBesideAnother = s.rows().filter((row) => row[1] === 'Armed').length;

        s = story();
        s.fetch(...asked); s.human(3, 'Answered');
        s.saved(4, 'Armed', { turn_continues: true });
        s.skip(9); s.goOn('The rest'); s.saved(7, 'The rest'); s.end('turn.completed', 7, 'The rest');
        cases.openedWhileWaiting = s.rows();

        // a reconnect while the approved work runs: the notice came first, live or only with the fetch
        const armed = [4, 'kazi', 'Armed']; // saved without a turn, as the server does
        s = story();
        s.ask(); s.human(3, 'Answered'); s.saved(4, 'Armed', { turn_continues: true }); s.goOn('The rest');
        s.fetch(...asked, yes, armed);
        cases.armedRefetched = s.rows();
        s.end('turn.completed', 7, 'The rest');
        cases.armedRefetchedEnded = s.rows();
        s = story();
        s.ask(); s.human(3, 'Answered'); s.goOn('The rest'); s.fetch(...asked, yes, armed);
        s.end('turn.completed', 7, 'The rest');
        cases.armedMissed = s.rows();

        // a reconnect just after a second question was asked, before it is saved
        const askedAgain = (firstSaved = true) => {
            s = story();
            s.ask(firstSaved); s.human(3, 'Answered');
            s.turn('approval.resolved', { approval_id: 'a1', decision: 'approved', by: 'alice' });
            s.turn('turn.resumed', { request_message_id: 3 });
            s.turn('notice', { kind: 'info', text: 'Something else' });
            s.turn('turn.paused', { pause_kind: 'approval', expires_at: null, approval_id: 'a2' });
        };
        askedAgain(); s.fetch(...asked, yes);
        cases.secondAsked = s.rows();
        s.saved(5, 'Something else'); s.fetch(...asked, yes, [5, 'kazi', 'Something else', 't-1']);
        cases.secondSaved = s.rows();
        askedAgain(); s.fetch(...asked, yes, [4, 'bob', 'Other reply']);
        cases.secondAskedAfterAnother = s.rows();
        // the first question's saved copy never came, and is not on the newest page
        askedAgain(false); s.fetch(yes, [5, 'kazi', 'Something else', 't-1']);
        cases.firstNeverSaved = s.rows();
        askedAgain(false); s.fetch(...asked, yes);
        cases.firstSavedLate = s.rows();

        // the approved work failed with nothing saved
        s = story();
        s.ask(); s.human(3, 'Answered'); s.saved(4, 'Armed', { turn_continues: true }); s.goOn('The rest');
        s.turn('turn.failed', { reason_code: 'error', partial: true });
        const failed = s.rows();
        s.fetch(...asked, yes, armed);
        cases.failedKept = [failed, s.rows()];

        // a message of the next day comes with the fetch while a reply is being written
        s = story();
        s.ask(); s.human(3, 'Answered'); s.goOn('The rest');
        s.fetch(...asked, yes, [4, 'bob', 'Something else', null, '2026-12-22T10:00:00Z']);
        cases.midnight = s.days();

        s = story();
        s.ask(); s.human(3, 'Something else'); s.start('t-2', 3);
        s.saved(4, 'Other reply');
        s.turn('turn.completed', { final_message_id: 4, final_text: 'Other reply', end_reason: 'finished' }, 't-2');
        cases.besideAnother = s.rows();
    }

    // non-turn v2 pass-through frames keep working
    {
        const p = bootMain();
        const calls = { voice: [], hide: 0, quotas: null, errors: [] };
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
        const typing = p.doc.getElementById('room-container-1').querySelector('.typing-indicator');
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

    // the parts of a room hear, send and speak through their own room, also with another one on screen
    {
        const p = bootMain(), said = [];
        p.sandbox.messageActions = { showToast: (text) => said.push(text) };
        p.sandbox.KaziAccessClose = { handleClose: (code) => code === 4003 };
        p.run("window.held = {}; window.heard = []; const fail = () => { throw new Error('faulty'); };" +
            "KaziRooms.module({ name: 'faulty', mount(room) { room.on('typing', fail); fail(); } });" +
            "KaziRooms.module({ name: 'probe', mount(room) { held[room.id] = room; room.on('typing', () => heard.push(room.id)); } });" +
            "activateRoomUI('1'); getOrCreateRoomUI('2'); connectToChat('2'); activateRoomUI('2')");
        const sign = (id) => { const el = p.doc.getElementById('room-container-' + id).querySelector('.typing-indicator'); return el ? el.style.display : 'gone'; };
        const signs = () => [sign('1'), sign('2')];
        const steps = [signs()];
        p.emit({ v: 2, type: 'typing', from: 'alice' }); steps.push(signs()); // her own typing
        p.emit({ v: 2, type: 'typing', from: 'bob' }); steps.push(signs());
        p.sockets[1].onmessage({ data: JSON.stringify({ command: 'typing', from: 'bob' }) }); steps.push(signs()); // a v1 frame
        const { held } = p.sandbox, sent = () => p.sockets.map((socket) => socket.sent.filter((frame) => frame.command === 'probe'));
        const went = [held['1'].send({ command: 'probe', chatid: '2' })];
        held['1'].say('Ready.'); held['2'].say('Ready.');
        p.socket.readyState = 0; went.push(held['1'].send({ command: 'probe' })); p.socket.readyState = 1;
        p.socket.onclose({ code: 1006 }); went.push(held['1'].send({ command: 'probe' })); // it reconnects by itself
        const first = held['1'];
        p.socket.onclose({ code: 4003 }); went.push(first.send({ command: 'probe' })); first.say('Late.'); steps.push(signs());
        p.socket.readyState = 3; p.run("connectToChat('1')"); // let in again
        went.push(first.send({ command: 'probe' }), held['1'].send({ command: 'probe' })); steps.push(signs());
        const wentOut = sent();
        // offline, and opened again before the first line is back: both are open in the end
        const old = p.sockets.at(-1), heard = p.sandbox.heard.length;
        old.readyState = 0; p.run("connectToChat('1')"); old.readyState = 1;
        for (const line of [old, p.sockets.at(-1)]) line.onmessage({ data: JSON.stringify({ v: 2, type: 'typing', from: 'bob' }) });
        const twice = p.sandbox.heard.splice(heard);
        // the first line is told that access ended: the parts belong to the line that took its place
        const current = p.sockets.at(-1), types = { data: JSON.stringify({ v: 2, type: 'typing', from: 'bob' }) };
        old.onclose({ code: 4003 }); current.onmessage(types); const kept = p.sandbox.heard.splice(heard);
        current.onclose({ code: 4003 }); current.onmessage(types); const ended = p.sandbox.heard.splice(heard);
        out.roomParts = { steps, went, sent: wentOut, said, heard: p.sandbox.heard, twice, kept, ended };
    }

    // every way a request ends or pauses is told to the open Activity
    {
        const ends = { 'turn.completed': { final_message_id: 77, end_reason: 'finished' },
            'turn.failed': { reason_code: 'x', partial: false }, 'turn.cancelled': { reason: 'user', partial: false },
            'turn.superseded': { by_turn_id: 't-z' }, 'turn.expired': { reason: 'x' },
            'turn.paused': { pause_kind: 'budget', expires_at: null } };
        out.activityTold = Object.keys(ends).filter((type) => {
            const p = bootMain();
            p.run('window.told = []; window.contextPanel = { activityChanged: (room) => window.told.push(room) };');
            p.emit({ v: 2, type: 'turn.started', turn_id: 't-end', seq: 0,
                request_message_id: 1, model: 'm', user: 'alice', persona: null });
            const before = p.run('window.told.length');
            p.emit({ v: 2, type, turn_id: 't-end', seq: 1, ...ends[type] });
            return before === 0 && p.run('window.told.length') === 1;
        });
    }

    // what ended while the page was away may come only as a resync, or not at all
    {
        const p = bootMain();
        p.run('window.told = []; window.contextPanel = { activityChanged: (room) => window.told.push(room) };');
        const ready = { v: 2, type: 'session.ready', protocol: 2, resumable: true };
        p.emit(ready);
        const told = [p.run('window.told.length')];
        p.run("activeRooms['1'].awaitingReconnect = true");
        p.emit(ready);
        told.push(p.run('window.told.length'));
        p.emit({ v: 2, type: 'turn.started', turn_id: 't-gap', seq: 0,
            request_message_id: 1, model: 'm', user: 'alice', persona: null });
        p.emit({ v: 2, type: 'turn.resync', turn_id: 't-gap', state: 'completed', final_message_id: 77 });
        told.push(p.run('window.told.length'));
        out.activityAfterReturn = told;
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
        // one that ended without naming its saved message
        p.emit({ v: 2, type: 'turn.started', turn_id: 't-gone', seq: 0,
            request_message_id: 1, model: 'm', user: 'alice', persona: null });
        p.emit({ v: 2, type: 'turn.cancelled', turn_id: 't-gone', seq: 1,
            final_message_id: null, reason: 'x', partial: false });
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

    // a fetched saved message for a paused turn keeps one row and binds its ID
    {
        const p = bootMain();
        const promptText = 'I would like to run command: ls /etc (yes / no)';
        p.emit({ v: 2, type: 'turn.started', turn_id: 't-paused', seq: 0,
            request_message_id: 1, model: 'm', user: 'alice', persona: null });
        p.emit({ v: 2, type: 'notice', turn_id: 't-paused', seq: 1,
            kind: 'info', text: promptText });
        p.emit({ v: 2, type: 'approval.requested', turn_id: 't-paused', seq: 2,
            approval_id: 'a1b2c3d4', owner: 'alice', prompt_text: promptText,
            calls: [{ call_id: 'c1', name: 'run_command',
                input: { command: 'ls /etc' }, effects: null }],
            effects: null, tier: 'bounded', expires_at: null });
        p.emit({ v: 2, type: 'turn.paused', turn_id: 't-paused', seq: 3,
            pause_kind: 'approval', expires_at: null, approval_id: 'a1b2c3d4' });
        p.emit({ v: 2, type: 'messages', messages: [{
            id: 88, member: 'kazi', content: promptText, turn_id: 't-paused',
            timestamp: '2026-12-21T10:00:00Z', parent_id: null }],
            has_more: false, oldest_id: 88 });
        const live = p.list.querySelector('.turn-item');
        out.pausedFetch = {
            idCount: p.list.querySelectorAll('#message-88').length,
            turnItems: p.list.querySelectorAll('.turn-item').length,
            savedMessages: p.list.querySelectorAll('li.message-sent').length,
            liveId: live ? live.id : null,
            cards: p.list.querySelectorAll('.turn-approval-card').length,
        };
    }

    // an older-history response for a hidden room does not move the current room
    {
        const p = bootMain();
        p.run("window.currentRoomId = '2'; activeRooms['1'].isLoadingHistory = true;");
        p.run("activeRooms['1'].scrollRestoreData = { prevScrollHeight: 1000, prevScrollTop: 400 };");
        p.scroller.scrollTop = 123;
        p.scroller.scrollHeight = 1500;
        p.emit({ v: 2, type: 'messages', messages: [{
            id: 601, member: 'bob', content: 'older', turn_id: null,
            timestamp: '2026-12-20T10:00:00Z', parent_id: null }],
            has_more: true, oldest_id: 601 });
        out.olderOtherRoom = {
            scrollTop: p.scroller.scrollTop,
            inserted: Boolean(p.doc.getElementById('message-601')),
        };
    }

    // finalizing a live reply adds the saved message actions once
    {
        const p = bootMain();
        const calls = [];
        p.sandbox.messageActions = {
            addDropdownToMessage(bubble, id, content, isAI, isFailed) {
                calls.push({ id: id, content: content, isAI: isAI, isFailed: isFailed });
                const dd = p.doc.createElement('div');
                dd.className = 'message-actions-dropdown';
                bubble.appendChild(dd);
            },
        };
        p.emit({ v: 2, type: 'turn.started', turn_id: 't-act', seq: 0,
            request_message_id: 1, model: 'm', user: 'alice', persona: null });
        p.emit({ v: 2, type: 'part.started', turn_id: 't-act', seq: 1,
            part_id: 'p0', channel: 'answer' });
        p.emit({ v: 2, type: 'text.delta', turn_id: 't-act', seq: 2,
            part_id: 'p0', text: 'Answer' });
        p.emit({ v: 2, type: 'turn.cancelled', turn_id: 't-act', seq: 3,
            reason: 'user_cancel', partial: true });
        p.emit({ v: 2, type: 'ai_message_saved', command: 'ai_message_saved',
            message: { id: 91, member: 'kazi', content: 'Answer',
                timestamp: '2026-12-21T10:00:01Z' } });
        const live = p.list.querySelector('.turn-item');
        out.savedActions = {
            calls: calls,
            dropdowns: live ? live.querySelectorAll('.message-actions-dropdown').length : 0,
        };
    }

    // a reply of a turn that failed offers Retry, one that is only partly done does not
    out.retryOffered = ['effect_missing', 'effect_unknown', 'effect_failed', 'error'].map((reason) => {
        const p = bootMain();
        const offered = [];
        p.sandbox.messageActions = { addDropdownToMessage(bubble, id, content, isAI, isFailed) { offered.push(isFailed); } };
        p.emit({ v: 2, type: 'turn.started', turn_id: 't-retry', seq: 0, request_message_id: 1, model: 'm', user: 'alice', persona: null });
        p.emit({ v: 2, type: 'turn.failed', turn_id: 't-retry', seq: 1, reason_code: reason, partial: true, final_message_id: 92, final_text: 'All sent.' });
        return [reason, offered];
    });

    // automatic scroll callers in the assistant keep a scrolled-up reader in place
    {
        const p = bootMain();
        const stream = p.doc.createElement('li');
        stream.className = 'clearfix kazi-message-item ai-stream-container';
        const msg = p.doc.createElement('div');
        msg.className = 'message other-message kazi-message';
        const content = p.doc.createElement('div');
        content.className = 'kazi-content stream-content';
        msg.appendChild(content);
        stream.appendChild(msg);
        p.list.appendChild(stream);
        p.sandbox.__assistant = p.run(
            "var a = Object.create(window.KaziAssistant.prototype);" +
            "a.username = 'alice';" +
            "a.chatHistory = document.getElementById('chat-rooms-container');" +
            "a.isThinking = false; a;"
        );
        function flushRaf() {
            p.sandbox.__raf.forEach(function (fn) { fn(); });
            p.sandbox.__raf.length = 0;
        }
        p.scroller.scrollHeight = 1000;
        p.scroller.clientHeight = 500;
        p.scroller.scrollTop = 900;
        p.run("__assistant._addTimelineStep('toolA', 'running')");
        flushRaf();
        const nearTimeline = p.scroller.scrollTop;
        p.scroller.scrollTop = 0;
        p.run("__assistant._addTimelineStep('toolB', 'running')");
        flushRaf();
        const farTimeline = p.scroller.scrollTop;
        p.run("__assistant.showAIThinking()");
        flushRaf();
        const farThinking = p.scroller.scrollTop;

        const q = bootMain();
        q.scroller.scrollHeight = 1000;
        q.scroller.clientHeight = 500;
        q.scroller.scrollTop = 0;
        q.run(
            "var b = Object.create(window.KaziAssistant.prototype);" +
            "b.username = 'alice';" +
            "b.chatHistory = document.getElementById('chat-rooms-container');" +
            "b.isThinking = false;" +
            "b.handleMessage({ command: 'ai_message_saved', message: {" +
            " id: 700, member: 'kazi', content: 'saved reply'," +
            " timestamp: '2026-12-21T10:00:00Z' } });"
        );
        q.sandbox.__raf.forEach(function (fn) { fn(); });
        out.assistantScroll = {
            nearTimeline: nearTimeline,
            farTimeline: farTimeline,
            farThinking: farThinking,
            savedFar: q.scroller.scrollTop,
        };
    }

    return out;
}

try {
    if (input.mode === 'view') out.result = runViewCases();
    else if (input.mode === 'scroll') out.result = runScrollCases();
    else if (input.mode === 'follow') out.result = runFollowCases();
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

    def test_chat_approval_prompt_code_has_a_light_foreground(self):
        template = TEMPLATE.read_text(encoding="utf-8")
        self.assertIn(
            ".turn-approval-prompt pre,\n"
            "        .turn-approval-prompt pre code {\n"
            "            color: #abb2bf;\n"
            "        }",
            template,
        )

    def test_harness_scroll_stay_cases_stay_away_from_the_sentinel(self):
        source = SCROLL_JS.read_text(encoding="utf-8")
        match = re.search(r"const STAY_SCROLL_TOP = (\d+);", source)
        self.assertIsNotNone(match)
        self.assertGreaterEqual(int(match.group(1)), 50)
        self.assertGreaterEqual(source.count("el.scrollTop = stayTop;"), 2)
        self.assertGreaterEqual(source.count("STAY_SCROLL_TOP"), 3)

    def test_chat_approval_prompt_code_has_a_light_foreground_in_styles(self):
        template = TEMPLATE.read_text(encoding="utf-8")
        self.assertIn(".turn-approval-prompt pre,", template)
        self.assertIn("color: #abb2bf;", template)

    def test_harness_seed_annotates_participants_before_membership_filters(self):
        source = SEED_PY.read_text(encoding="utf-8")
        block = source[source.index("scroll_room = ("):source.index("if scroll_room is None:")]
        annotate = block.index('annotate(participant_count=Count("participants"))')
        demo_filter = block.index(".filter(participants=demo_m)")
        mate_filter = block.index(".filter(participants=mate1_m)")
        self.assertLess(annotate, demo_filter)
        self.assertLess(annotate, mate_filter)

    def test_room_opens_without_a_smooth_scroll_sweep(self):
        css = CSS.read_text(encoding="utf-8")
        start = css.index("\n.chat-history {")
        block = css[start:css.index("}", start)]
        self.assertIn("scroll-behavior: auto;", block)
        self.assertNotIn("scroll-behavior: smooth", block)
        main = MAIN.read_text(encoding="utf-8")
        start = main.index("function activateRoomUI(roomId) {")
        activate = main[start:main.index("function applyVoiceTranscript", start)]
        self.assertIn("setChatFollowing(true);", activate)
        self.assertIn("scrollChatToBottom(roomId);", activate)

    def test_chat_scroll_observer_uses_the_shared_following_state(self):
        template = TEMPLATE.read_text(encoding="utf-8")
        main = MAIN.read_text(encoding="utf-8")
        self.assertIn("window.chatScroll.isFollowing()", template)
        self.assertIn("window.chatScroll.subscribe(syncFollowing)", template)
        self.assertIn("window.chatScroll.scrollToBottom()", template)
        self.assertNotIn(
            "chatHistory.scrollHeight - chatHistory.scrollTop - chatHistory.clientHeight",
            template,
        )
        self.assertIn("subscribe: subscribeChatFollowing", main)
        self.assertNotIn("chatHistory.addEventListener('scroll'", template)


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
            "render": VIEW.with_name("kazi-render.js").read_text(encoding="utf-8"),
            "statuses": list(_OUTCOMES),
        })

    def test_a_reply_with_no_words_yet_shows_that_kazi_is_working(self):
        result = self._view()["live_code"]
        self.assertEqual([result["waiting"], result["writing"], result["ended"]], [1, 0, 0])

    def test_code_in_a_live_reply_is_coloured_and_copyable_like_a_reloaded_one(self):
        result = self._view()["live_code"]
        self.assertEqual([result["code"], result["copies"]], ["language-text hljs", True])

    def test_a_finished_reply_is_not_redrawn_by_later_frames(self):
        self.assertTrue(self._view()["live_code"]["kept"])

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
        self.assertIn("get weather", live["timeline"][0])
        self.assertNotIn("Checking.", " ".join(live["answers"]))
        saved = result["saved"]
        self.assertEqual(saved["narration"], [])
        self.assertEqual(saved["answers"], ["It is 22C."])
        self.assertEqual(len(saved["timeline"]), 1)

    def test_a_finished_reply_keeps_its_steps_as_a_reloaded_one_shows_them(self):
        kept = self._view()["kept_steps"]
        self.assertEqual(kept, {
            "order": ["kazi-tool-timeline", "turn-answer"], "same": True, "open": True,
            "live": "1 step: run command, exit 72srun commandFailed, exit code 71600 ms",
            "saved": "1 step: run command, exit 7run commandFailed, exit code 7",
            "unread": "2 steps, 1 failed: delegate task, web searchdelegate taskFailed or stopped earlyweb search",
            "none": [None, None],
            "late": [["kazi-tool-timeline", "1 step: create notecreate note"], ["turn-answer", "Noted."]],
            "empty": [["kazi-tool-timeline", "1 step: create notecreate note"], ["turn-ending", "Kazi finished without a reply."]],
        })

    def test_a_save_says_under_the_answer_what_the_record_shows(self):
        saves = self._view()["saves"]
        self.assertEqual((saves["order"], saves["before"]), (["kazi-tool-timeline", "turn-answer", "kazi-saves"], 0))
        self.assertEqual(saves["mine"], [["", "Verified: note saved, \u201cRent is due\u201d"],
                                         ["", "Verified: reminder saved, \u201cCall mum\u201dReceipt"]])
        self.assertEqual(saves["opened"], ["open", "activity"])
        self.assertEqual(saves["silent"], ["kazi-tool-timeline", "turn-ending", "kazi-saves"])
        self.assertEqual(saves["each"], [
            ["warn", "Not done: archiving a note, \u201c12\u201d"], ["warn", "Did not happen: saving a note, \u201cRent is due\u201d"],
            ["warn", "Not sure: saving a note, \u201cx\u201d. Check before you ask again."]])
        self.assertEqual(saves["none"], [None] * 4)

    def test_others_see_that_something_was_saved_and_not_what(self):
        saves = self._view()["saves"]
        self.assertEqual(saves["other"], [["", "Verified: note saved"], ["", "Verified: reminder saved"]])
        self.assertEqual(saves["other_link"], 0)
        self.assertEqual(saves["theirs"], [["", "Verified: voice note is in the chat"], ["", "Sent: post it"],
                                           ["", "Verified: workflow saved"]])

    def test_a_send_says_who_accepted_it_or_that_nobody_knows(self):
        self.assertEqual(self._view()["saves"]["sends"], [
            ["warn", "Not sure: sending a Telegram message, \u201chi\u201d. It may or may not have gone. Check before you ask again."],
            ["warn", "Not done: sending an email"],
            ["", "Sent: the mail service accepted the email, \u201cHi\u201d"]])

    def test_what_went_wrong_is_never_folded_away_and_a_second_try_that_worked_replaces_the_first(self):
        saves = self._view()["saves"]
        self.assertEqual(saves["more"], [["warn", "", "", "", ""], 4, False,
                                         "and 2 moreVerified: note saved, \u201cc\u201dVerified: note saved, \u201cd\u201d"])
        self.assertEqual(saves["twice"], [["warn", "Did not happen: saving a note, \u201cRent is due\u201d"],
                                          ["", "Verified: note marked done, #7"]])
        self.assertEqual(saves["wrong"], ["warn"] * 4 + ["kazi-saves-more"])
        self.assertEqual(saves["again"], [["warn", "Not done: saving a note, \u201cother\u201d"],
                                          ["", "Verified: note saved, \u201cRent is due\u201d"]])

    def test_two_saves_that_only_look_the_same_are_both_shown(self):
        # Two reminders can say the same words for two times, and a long text is cut.
        saves = self._view()["saves"]
        self.assertEqual(saves["both"], [["warn", "Not done: saving a reminder, \u201cCall mum\u201dReceipt"],
                                         ["", "Verified: reminder saved, \u201cCall mum\u201dReceipt"]])
        self.assertEqual([line[0] for line in saves["cut"]], ["warn", ""])
        # Only the server knows whether the second one is the same: the page never guesses from the words.
        self.assertEqual([line[0] for line in saves["untold"]], ["warn", ""])

    def test_others_see_the_same_lines_live_as_after_a_reload(self):
        self.assertEqual(self._view()["saves"]["other_twice"], [
            [["", "Verified: note saved, \u201cRent is due\u201d"]],
            [["", "Verified: note saved"]]])

    def test_saves_before_and_after_a_question_stay_with_their_own_row(self):
        saves = self._scroll()["extra"]["savesAroundAPause"]
        self.assertEqual(saves["waiting"], [[f"\u201c{one}\u201d" for one in "abcd"]])
        self.assertTrue(saves["open"])
        self.assertEqual(saves["ended"], [*saves["waiting"], ["\u201ce\u201d"]])

    def test_a_line_above_a_question_goes_when_the_send_goes_out_after_the_yes(self):
        a, b = (f"Not done: sending a Telegram message, \u201c{one}\u201d" for one in "ab")
        sent = "Sent: Telegram accepted the message"
        live, fetched = self._scroll()["extra"]["madeUpAcrossAPause"]
        self.assertEqual(live, [[a, b], [b, f"{sent}, \u201cc\u201d"]])
        # a page that came in later was not told who asked, so the new line has no name until the next reload
        self.assertEqual(fetched, [[a, b, a, b], [a, b, b, sent]], "only the row of this turn changes")

    def test_steps_fold_into_one_line_and_stay_open_once_opened(self):
        self.assertEqual(self._view()["folded"], {
            "running": "Working: read file", "closed": False,
            "done": "2 steps: read file, run command3s", "open": True, "same": True, "steps": 2,
        })

    def test_a_step_that_did_not_work_says_so_folded_and_open(self):
        ends = self._view()["step_ends"]
        red, unsure = ["kazi-step-icon error"], ["kazi-step-icon pending"]
        self.assertEqual(ends["exit"], {
            "line": "1 step: run command, exit 7<1s", "mark": red,
            "steps": [["error", "run command | Failed, exit code 7 | 12 ms"]]})
        self.assertEqual(ends["fine"], {
            "line": "1 step: run command<1s", "mark": [], "steps": [["success", "run command | 12 ms"]]})
        self.assertEqual(ends["helper"], {
            "line": "1 step: delegate task, stopped early", "mark": red,
            "steps": [["error", "delegate task | Stopped early"]]})
        self.assertEqual(ends["inside"]["steps"][1], ["error", "web search | Failed or did not run"])
        self.assertEqual(ends["many"]["line"], (
            "6 steps, 2 failed, 1 stopped, 1 did not run, 1 unclear: "
            "run command, run command, delegate task, send email, send email, create note"))
        self.assertEqual(ends["many"]["mark"], red)
        self.assertEqual(ends["odd"], {
            "line": "1 step: create note, outcome unknown", "mark": unsure,
            "steps": [["pending", "create note | Outcome unknown"]]})

    def test_a_step_with_nothing_to_prove_it_is_not_shown_as_done(self):
        unsure = self._view()["step_ends"]["unsure"]
        self.assertEqual(unsure["line"], (
            "5 steps, 3 unclear: run command, set reminder, delegate task, run command, web search"))
        self.assertEqual(unsure["steps"], [
            ["pending", "run command | Ran, result not recorded"], ["pending", "set reminder | Ran, no receipt"],
            ["success", "delegate task"], ["pending", "run command | Ran, result not recorded"], ["success", "web search"]])

    def test_a_step_that_was_blocked_is_not_counted_as_failed(self):
        self.assertEqual(self._view()["step_ends"]["blocked"]["line"], (
            "3 steps, 1 stopped, 1 unclear: send email, delegate task, web search"))

    def test_a_turn_that_stopped_in_or_after_a_step_says_how_it_ended(self):
        steps = ["1 step: get weather, outcome unknown"], ["1 step: get weather"]
        self.assertEqual(self._view()["stopped_in_a_step"], [[[*step, ending] for step in steps] for ending in (
            "Kazi finished without a reply.", "Kazi could not finish this.", "Stopped.",
            "Replaced by a newer request.", "This waited too long and was closed.")])

    def test_a_step_and_activity_use_the_same_words(self):
        words = self._view()["step_words"]
        self.assertEqual(words, {
            status: [look, f"create note | {text}"] for status, (look, text) in _OUTCOMES.items()})

    def test_a_turn_that_ends_with_nothing_to_show_says_how_it_ended(self):
        self.assertEqual(self._view()["silent"], [
            "Kazi finished without a reply.", "Kazi could not finish this.", "Stopped.",
            "Replaced by a newer request.", "This waited too long and was closed.",
        ])

    def test_a_turn_that_ends_with_an_empty_reply_says_so_and_draws_no_empty_bubble(self):
        self.assertEqual(self._view()["emptyFinal"], [["turn-ending", "Kazi finished without a reply."]])

    def test_approval_pause_shows_a_card_and_answering_continues_the_same_reply(self):
        result = self._view()["pause_then_answer"]
        paused = result["paused"]
        self.assertEqual(paused["count"], 1)
        self.assertEqual(len(paused["cards"]), 1)
        self.assertIn("I would like to run command", paused["cards"][0])
        self.assertIn("run_command", paused["cards"][0])
        self.assertIn("ls", paused["cards"][0])
        self.assertEqual(paused["notices"], [])
        self.assertGreaterEqual(result["hljsCalls"], 1)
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

    def test_a_partly_done_reply_is_whole_and_says_what_did_not_go_through(self):
        line = ["Not done: sending an email"]
        self.assertEqual(self._view()["partly_done"], [
            *([reason, ["All sent."], [], line] for reason in ("effect_missing", "effect_unknown", "effect_failed")),
            ["error", ["All sent."], ["Reply cut off."], line]])
        self.assertEqual(self._view()["partly_done_silent"], ["effect_failed", [], [], line])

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

    def test_one_writing_cursor_is_on_only_while_writing(self):
        data = self._view()
        streamed = data["streamed_answer"]
        self.assertEqual(streamed["during"]["cursorOn"], [True])
        self.assertEqual(streamed["during"]["streamContentCount"], [1])
        self.assertEqual(streamed["after"]["cursorOn"], [False])
        pause = data["pause_then_answer"]
        self.assertEqual(pause["paused"]["cursorOn"], [False])
        self.assertEqual(pause["paused"]["streamContentCount"], [1])
        self.assertEqual(pause["resumed"]["cursorOn"], [False])
        self.assertEqual(data["stop"]["cursorOn"], [False])
        self.assertEqual(data["partial_failure"]["cursorOn"], [False])

    def test_an_unmatched_saved_reply_is_not_taken_by_an_older_ended_turn(self):
        result = self._view()["unmatched_saved"]
        self.assertIsNone(result["match"])
        self.assertEqual(result["snap"]["ids"], ["", "message-188"])
        self.assertIn("Old", result["snap"]["text"][0])
        self.assertIn("New reply", result["snap"]["text"][1])

    def test_round3_stopped_turn_with_spaced_notice_binds_to_live_row(self):
        result = self._view()["stopped_spaced"]
        self.assertEqual(result["match"], "t-stopped-spaced")
        self.assertEqual(result["snap"]["count"], 1)
        self.assertEqual(result["snap"]["ids"], ["message-214"])
        self.assertEqual(result["snap"]["answers"], [result["saved"]["content"]])

    def test_round3_narration_then_answer_binds_saved_answer(self):
        result = self._view()["narration_then_answer"]
        self.assertEqual(result["match"], "t-narr-answer")
        self.assertEqual(result["snap"]["count"], 1)
        self.assertEqual(result["snap"]["ids"], ["message-215"])
        self.assertEqual(result["snap"]["answers"], ["The bread is ready."])

    def test_round3_unmatched_saved_reply_still_binds_to_none(self):
        result = self._view()["unmatched_saved"]
        self.assertIsNone(result["match"])

    def test_terminal_closed_tool_is_not_drawn_as_running(self):
        result = self._view()["closed_tools"]
        self.assertEqual(len(result["toolSteps"]), 1)
        step = result["toolSteps"][0]
        self.assertNotIn("running", step["className"].split())
        self.assertNotIn("running", step["iconClassName"].split())
        self.assertNotIn("In progress", step["text"])
        self.assertNotIn("fa-spinner", step["iconClassName"])
        self.assertNotIn("success", step["iconClassName"].split())
        self.assertNotIn("error", step["iconClassName"].split())

    def test_recovery_releases_the_resume_marker_for_a_later_gap(self):
        result = self._view()["resume_then_gap"]
        self.assertEqual(result["afterCatchUp"], [{
            "type": "turn.resume", "turn_id": "t-gap", "last_seq": 2,
        }])
        self.assertEqual(result["afterGap"], [
            {"type": "turn.resume", "turn_id": "t-gap", "last_seq": 2},
            {"type": "turn.resume", "turn_id": "t-gap", "last_seq": 3},
        ])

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
            "rooms": "\n".join(path.read_text(encoding="utf-8") for path in ROOM_PARTS),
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

    def test_after_an_answered_pause_the_live_order_is_the_order_after_a_reload(self):
        result = self._scroll()["extra"]["answeredPause"]
        order = ["Please run", "Question one", "Autopilot", "Armed notice", "Question two", "Yes", "All done"]
        self.assertEqual(result["during"], order)
        self.assertEqual(result["reconnected"], order)
        self.assertEqual(result["ended"], order)
        self.assertEqual(result["refetched"], order)
        self.assertEqual(result["ids"], ["message-%d" % n for n in range(1, 8)])

    def test_a_fetch_during_a_second_question_leaves_out_nothing_before_it(self):
        self.assertEqual(self._scroll()["extra"]["pausedAgainFetch"], [1, 1, 1])

    def test_a_finished_reply_is_not_moved_to_its_turns_earlier_question(self):
        self.assertEqual(self._scroll()["extra"]["lateQuestion"], [["message-2"], ["message-4"]])

    def _pauses(self, name):
        return self._scroll()["extra"]["pauses"][name]

    ASKED = [["message-1", "Please run"], ["message-2", "The question"], ["message-3", "Answered"]]

    def test_an_answer_that_arrives_after_a_reconnect_stands_above_the_rest(self):
        whole = self.ASKED + [["message-7", "The rest"]]
        self.assertEqual(self._pauses("reconnectRunning"), [text for _id, text in whole])
        self.assertEqual(self._pauses("reconnectRunningEnded"), whole)

    def test_messages_fetched_after_the_reply_go_above_it(self):
        self.assertEqual(self._pauses("reconnectEnded"), self.ASKED + [["message-7", "The rest"]])

    def test_a_declined_question_gets_one_answer_below_the_no(self):
        whole = self.ASKED + [["message-4", "Okay, cancelled."]]
        self.assertEqual(self._pauses("declined"), whole)
        self.assertEqual(self._pauses("declinedRefetched"), whole)

    def test_a_reply_stopped_after_an_approval_is_drawn_once(self):
        self.assertEqual(self._pauses("stopped"), self.ASKED + [["message-4", "The rest"]])

    def test_a_fetch_never_puts_other_words_in_the_row_of_an_ended_turn(self):
        self.assertEqual(self._pauses("failedRefetched"), ["Please run", "Kazi could not finish this."])
        self.assertEqual(self._pauses("requestFetched"), ["Please run", "Kazi could not finish this."])
        self.assertEqual(
            self._pauses("stoppedSilently"), ["Please run", "The question", "Answered", "Stopped."])

    def test_a_waiting_question_is_shown_after_a_resync(self):
        self.assertEqual(self._pauses("resyncWaiting"), self.ASKED[:2])
        self.assertEqual(self._pauses("resyncAnswered"), self.ASKED + [["message-7", "The rest"]])

    def test_a_page_opened_while_a_question_waits_misses_nothing_and_repeats_nothing(self):
        self.assertEqual(
            self._pauses("openedWhileWaiting"), self.ASKED + [["message-4", "Armed"], ["message-7", "The rest"]])

    def test_a_no_after_a_resync_is_answered_once_also_when_the_room_opens_again(self):
        whole = self.ASKED + [["message-4", "Okay, cancelled."]]
        self.assertEqual(self._pauses("resyncDeclined"), whole)
        self.assertEqual(self._pauses("resyncDeclinedRefetched"), whole)

    def test_a_page_opened_while_a_question_waits_shows_one_answer_to_a_no(self):
        self.assertEqual(self._pauses("openedThenDeclined"), self.ASKED + [["message-4", "Okay, cancelled."]])

    def test_a_reply_stopped_after_a_notice_is_drawn_once(self):
        self.assertEqual(self._pauses("stoppedAfterNotice"), self.ASKED + [["message-4", "The rest"]])

    def test_the_autopilot_notice_shows_while_another_turn_runs(self):
        self.assertEqual(self._pauses("armedBesideAnother"), 1)

    def test_a_reconnect_keeps_the_autopilot_notice_above_the_work_it_allowed(self):
        above = self.ASKED + [["message-4", "Armed"]]
        self.assertEqual(self._pauses("armedRefetched"), above + [["", "The rest"]])
        self.assertEqual(self._pauses("armedRefetchedEnded"), above + [["message-7", "The rest"]])
        self.assertEqual(self._pauses("armedMissed"), above + [["message-7", "The rest"]])

    def test_a_question_just_asked_stays_below_the_last_answer_after_a_reconnect(self):
        self.assertEqual(self._pauses("secondAsked"), self.ASKED + [["", "Something else"]])
        self.assertEqual(self._pauses("secondSaved"), self.ASKED + [["message-5", "Something else"]])
        self.assertEqual(self._pauses("secondAskedAfterAnother"),
                         self.ASKED + [["message-4", "Other reply"], ["", "Something else"]])

    def test_a_second_question_never_takes_the_row_of_a_first_one_without_an_id(self):
        first = [["message-1", "Please run"], ["", "The question"], ["message-3", "Answered"]]
        self.assertEqual(self._pauses("firstNeverSaved"), first + [["message-5", "Something else"]])
        self.assertEqual(self._pauses("firstSavedLate"), self.ASKED + [["", "Something else"]])

    def test_a_reply_that_failed_keeps_its_place_after_a_reconnect(self):
        before, after = self._pauses("failedKept")
        self.assertEqual([row[0] for row in before], ["message-1", "message-2", "message-3", "message-4", ""])
        self.assertEqual(after, before)

    def test_a_day_label_stands_above_its_first_message_after_a_reconnect(self):
        days = self._pauses("midnight")
        self.assertEqual(days[-3:], ["day", "message-4", ""])
        self.assertEqual(days.count("day"), 2 if days[0] == "day" else 1)

    def test_a_reply_beside_a_waiting_question_does_not_take_its_place(self):
        self.assertEqual(self._pauses("besideAnother"), [
            ["message-1", "Please run"], ["message-2", "The question"],
            ["message-3", "Something else"], ["message-4", "Other reply"]])

    def test_the_parts_of_a_room_hear_send_and_speak_in_their_own_room(self):
        result = self._scroll()["extra"]["roomParts"]
        off = "none"
        self.assertEqual(result["steps"], [[off, off], [off, off], ["flex", off], ["flex", "flex"], ["gone", "flex"], [off, "flex"]])
        self.assertEqual(result["went"], [True, False, True, False, False, True])
        frame = {"from": "alice", "command": "probe", "chatid": "1"}
        self.assertEqual(result["sent"], [[frame, frame], [], [frame]])
        self.assertEqual(result["said"], ["Another chat: Ready.", "Ready."])
        self.assertEqual(result["heard"], ["1", "1", "2"])  # also after a part that fails
        self.assertEqual(result["twice"], ["1"])  # a room with two lines hears one
        self.assertEqual([result["kept"], result["ended"]], [["1"], []])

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

    def test_every_way_a_request_ends_or_pauses_refreshes_the_activity(self):
        self.assertEqual(self._scroll()["extra"]["activityTold"], [
            "turn.completed", "turn.failed", "turn.cancelled", "turn.superseded", "turn.expired", "turn.paused"])

    def test_activity_is_asked_again_after_a_reconnect_and_after_a_resync(self):
        self.assertEqual(self._scroll()["extra"]["activityAfterReturn"], [0, 1, 2])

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

    def test_fetched_paused_reply_binds_to_the_live_row_and_is_not_drawn_twice(self):
        result = self._scroll()["extra"]["pausedFetch"]
        self.assertEqual(result["idCount"], 1)
        self.assertEqual(result["turnItems"], 1)
        self.assertEqual(result["liveId"], "message-88")
        self.assertEqual(result["cards"], 1)

    def test_older_history_for_a_hidden_room_does_not_move_the_current_room(self):
        result = self._scroll()["extra"]["olderOtherRoom"]
        self.assertEqual(result["scrollTop"], 123)
        self.assertTrue(result["inserted"])

    def test_a_partly_done_reply_offers_no_retry(self):
        # Retry could send again what went out, or may have gone out.
        self.assertEqual(self._scroll()["extra"]["retryOffered"], [
            ["effect_missing", [False]], ["effect_unknown", [False]], ["effect_failed", [False]], ["error", [True]]])

    def test_finalized_live_reply_gets_message_actions_once(self):
        result = self._scroll()["extra"]["savedActions"]
        self.assertEqual(len(result["calls"]), 1)
        self.assertEqual(result["calls"][0]["id"], 91)
        self.assertTrue(result["calls"][0]["isAI"])
        self.assertEqual(result["dropdowns"], 1)

    def test_assistant_automatic_scroll_keeps_a_scrolled_up_reader_in_place(self):
        result = self._scroll()["extra"]["assistantScroll"]
        self.assertEqual(result["nearTimeline"], 1000)
        self.assertEqual(result["farTimeline"], 0)
        self.assertEqual(result["farThinking"], 0)
        self.assertEqual(result["savedFar"], 0)

    def test_a_saved_kazi_reply_shows_its_steps_above_its_words(self):
        self.assertEqual(self._scroll()["savedSteps"], [[["2", 0], ["saves", 1]], [], []])

    def test_only_the_exact_name_kazi_is_shown_as_kazi(self):
        # [name, has Kazi's badge look, the sender's own name is visible]
        self.assertEqual(self._scroll()["authors"], [
            ["kazi", True, False], ["KAZI", True, False], ["kazi-helper", False, True],
            ["@kazi", False, True], ["mykazi", False, True], ["bob", False, True],
        ])

    def test_a_line_about_people_is_not_a_message_from_kazi(self):
        # [its own look, its words as they are, one time, a message's look, it has a place in the days]
        self.assertEqual(self._scroll()["peopleLine"], [True, ["a<b>b added *dan*."], 1, False, True])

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

    def _follow(self):
        return self._run({
            "mode": "follow",
            "store": STORE.read_text(encoding="utf-8"),
            "view": VIEW.read_text(encoding="utf-8"),
            "rooms": "\n".join(path.read_text(encoding="utf-8") for path in ROOM_PARTS),
            "main": MAIN.read_text(encoding="utf-8"),
            "assistant": ASSISTANT.read_text(encoding="utf-8"),
        })

    def test_upward_wheel_touch_keyboard_and_scrollbar_stop_following_before_the_next_frame(self):
        result = self._follow()["inputs"]
        for kind in ("wheel", "touch", "keyboard", "scrollbar"):
            with self.subTest(site=kind):
                self.assertEqual(
                    result[kind], 2500,
                    "%s up moved the view to %s after a live frame" % (kind, result[kind]),
                )

    def test_following_resumes_when_the_reader_returns_to_the_bottom(self):
        result = self._follow()["returnToBottom"]
        self.assertEqual(result["stayed"], 2500)
        self.assertEqual(result["resumed"], 3020)

    def test_upward_input_that_does_not_move_the_chat_keeps_following(self):
        result = self._follow()["nonMoving"]
        expected = {
            "shortRoom": 1805,
            "keyOutside": 3010,
            "scrollbarPress": 3010,
            "innerWheel": 3010,
        }
        for site, scroll_top in expected.items():
            with self.subTest(site=site):
                self.assertTrue(
                    result[site]["followingAfter"],
                    "%s turned following off even though the view did not move" % site,
                )
                self.assertEqual(
                    result[site]["scrollTop"], scroll_top,
                    "%s did not follow the next live frame" % site,
                )

    def test_sending_a_message_turns_following_back_on(self):
        result = self._follow()
        send = result["send"]
        self.assertIn("new_message", send["sent"])
        self.assertEqual(send["scrollTop"], send["scrollHeight"])
        self.assertEqual(send["scrollTop"], 3000)
        self.assertEqual(send["afterFrame"], 3010)
        direct = result["directSend"]
        self.assertIn("new_message", direct["sent"])
        self.assertEqual(direct["scrollTop"], 3000)
        self.assertEqual(direct["afterFrame"], 3010)

    def test_opening_a_room_does_not_load_older_messages_until_the_reader_scrolls_up(self):
        result = self._follow()["olderUntilScrollUp"]
        self.assertEqual(result["blocked"]["sent"], 0)
        self.assertFalse(result["blocked"]["loading"])
        self.assertEqual(result["allowedSent"], 1)
        self.assertTrue(result["allowedLoading"])
        self.assertTrue(result["fetchBeforeId"])

    def test_older_messages_asked_for_while_connecting_are_asked_for_once_it_is_open(self):
        on_screen, hidden = self._follow()["olderWhileConnecting"]
        self.assertEqual(on_screen, {
            "waiting": 0, "asked": [{"command": "fetch_messages", "chatid": "1", "before_id": 900}], "later": 0,
        })
        self.assertEqual(hidden, {"waiting": 0, "asked": [], "later": 0})

    def test_older_messages_go_on_from_where_they_were_after_a_reconnection(self):
        nothing_missed, _ = self._follow()["olderAfterReconnect"]
        self.assertEqual(nothing_missed, ["newest", 1100, 1000, "newest", 900])

    def test_older_messages_fill_what_a_long_break_left_out(self):
        _, missed = self._follow()["olderAfterReconnect"]
        self.assertEqual(missed, ["newest", 1100, 1000, "newest", 1300])

    def test_stale_older_history_snapshot_is_not_applied_after_leaving_and_returning(self):
        result = self._follow()
        stale = result["staleOlder"]
        self.assertIsNotNone(stale["snapshot"])
        self.assertEqual(stale["snapshot"]["prevScrollTop"], 200)
        self.assertEqual(stale["snapshot"]["prevScrollHeight"], 3000)
        self.assertEqual(stale["scrollTop"], 3000)
        self.assertFalse(stale["inserted"])
        reloaded = result["staleReload"]
        self.assertTrue(reloaded["fresh"]["inserted"])
        self.assertFalse(reloaded["insertedStale"])
        self.assertEqual(reloaded["scrollTop"], 3000)
        empty = result["emptyOlder"]
        self.assertTrue(empty["inserted"])
        self.assertEqual(empty["scrollTop"], 3500)

    def test_newest_page_response_is_not_taken_for_a_null_cursor_older_request(self):
        result = self._follow()["nullBefore"]
        self.assertEqual(result["scrollTop"], 3500)
        self.assertTrue(result["inserted"])
        self.assertFalse(result["loading"])
        self.assertFalse(result["snapshot"])
        self.assertEqual(result["consumedKind"], "latest")

    def test_no_older_fetch_before_the_first_page_has_loaded(self):
        result = self._follow()["nullBefore"]["blocked"]
        self.assertEqual(result["sent"], 0)
        self.assertFalse(result["loading"])
        self.assertFalse(result["snapshot"])

    def test_upward_input_at_top_requests_older_history(self):
        result = self._follow()["topRequests"]
        for kind in ("wheel", "touch", "keyboard"):
            with self.subTest(site=kind):
                self.assertEqual(
                    result[kind]["count"], 1,
                    "%s burst sent %s older requests" % (kind, result[kind]["count"]),
                )
                self.assertEqual(result[kind]["beforeId"], 900)
                self.assertTrue(result[kind]["loading"])
                self.assertFalse(result[kind]["following"])
                self.assertEqual(result[kind]["queue"], ["older"])

    def test_older_page_preserves_reader_place_and_next_live_frame_does_not_jump(self):
        result = self._follow()["olderPlace"]
        self.assertEqual(result["afterRequest"]["sent"], 1)
        self.assertFalse(result["afterRequest"]["following"])
        self.assertEqual(result["afterOlder"]["scrollTop"], 400)
        self.assertTrue(result["afterOlder"]["inserted"])
        self.assertFalse(result["afterOlder"]["loading"])
        self.assertFalse(result["afterOlder"]["following"])
        self.assertEqual(result["afterLive"]["scrollTop"], 400)
        self.assertFalse(result["afterLive"]["following"])

    def test_next_upward_input_loads_next_older_page_when_page_still_fits(self):
        result = self._follow()["nextOlderPage"]
        self.assertEqual(result["afterFirst"]["scrollTop"], 0)
        self.assertFalse(result["afterFirst"]["loading"])
        self.assertEqual(result["afterFirst"]["oldest"], 601)
        self.assertEqual(result["sent"], [900, 601])

    def test_fetch_failed_clears_older_loading_and_removes_its_request(self):
        result = self._follow()["fetchFailed"]
        failed = result["failed"]
        self.assertEqual(failed["queue"], ["latest"])
        self.assertFalse(failed["loading"])
        self.assertFalse(failed["restore"])
        self.assertEqual(failed["loader"], "none")
        retry = result["afterRetry"]
        self.assertEqual(retry["queue"], ["latest", "older"])
        self.assertTrue(retry["loading"])
        self.assertTrue(retry["restore"])
        self.assertEqual(retry["sentBeforeId"], 1)
        other = result["otherError"]
        self.assertEqual(other["queue"], ["older", "latest"])
        self.assertTrue(other["loading"])
        self.assertTrue(other["restore"])
        self.assertEqual(other["loader"], "flex")
        after = result["afterOtherThenFail"]
        self.assertEqual(after["queue"], ["latest"])
        self.assertFalse(after["loading"])
        self.assertFalse(after["restore"])
        self.assertEqual(after["loader"], "none")

    def test_fetch_failed_keeps_older_request_loading_when_latest_fails(self):
        result = self._follow()["fetchFailedLatest"]
        self.assertEqual(result["queue"], ["older"])
        self.assertTrue(result["loading"])
        self.assertTrue(result["restore"])
        self.assertEqual(result["loader"], "flex")

    def test_fetch_failed_after_reload_does_not_leave_history_loader_visible(self):
        result = self._follow()["fetchFailedReload"]
        older = result["afterOlderFail"]
        self.assertEqual(older["queue"], ["latest"])
        self.assertFalse(older["loading"])
        self.assertFalse(older["restore"])
        self.assertEqual(older["loader"], "none")
        latest = result["afterLatestFail"]
        self.assertEqual(latest["queue"], [])
        self.assertEqual(latest["loader"], "none")

    def test_stale_older_response_does_not_clear_a_newer_older_request(self):
        result = self._follow()["newerOlder"]
        self.assertFalse(result["staleInserted"])
        self.assertTrue(result["validInserted"])
        self.assertEqual(result["pendingAfterClose"], 0)

    def test_ai_assistant_uses_the_shared_following_state(self):
        result = self._follow()["sharedFollow"]
        self.assertTrue(result["nearBefore"])
        self.assertFalse(result["nearAfter"])

    def test_chat_follow_is_one_shared_state_across_three_sites(self):
        main = MAIN.read_text(encoding="utf-8")
        assistant = ASSISTANT.read_text(encoding="utf-8")
        template = TEMPLATE.read_text(encoding="utf-8")
        with self.subTest(site="main"):
            self.assertIn("function isChatFollowing()", main)
            self.assertIn("window.chatScroll = {", main)
            self.assertIn("subscribe: subscribeChatFollowing", main)
        with self.subTest(site="assistant"):
            self.assertIn(
                "return typeof window.isChatNearBottom === 'function' ? window.isChatNearBottom() : true;",
                assistant,
            )
            self.assertNotIn("scrollHeight - scroller.scrollTop", assistant)
        with self.subTest(site="observer"):
            self.assertIn("window.chatScroll.isFollowing()", template)
            self.assertIn("window.chatScroll.subscribe(syncFollowing)", template)
            self.assertIn("window.chatScroll.scrollToBottom()", template)
            self.assertNotIn(
                "chatHistory.scrollHeight - chatHistory.scrollTop - chatHistory.clientHeight",
                template,
            )
        result = self._follow()["sharedFollow"]
        self.assertTrue(result["nearBefore"])
        self.assertFalse(result["nearAfter"])


if __name__ == "__main__":
    unittest.main()
