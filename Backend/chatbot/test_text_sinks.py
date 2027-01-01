"""FE-3: untrusted text renders as text on the chat page, never as HTML."""
from __future__ import annotations

import json
import os
import re
import shutil
import unittest
from pathlib import Path

from django.template import Context, Template
from django.test import SimpleTestCase

from tests.turn_store_node import run_node

HERE = Path(__file__).resolve().parent
STATIC_JS = HERE / "static" / "js"
TEMPLATES = HERE / "templates" / "chatbot"
MAIN_JS = STATIC_JS / "main.js"
SEARCH_JS = STATIC_JS / "search.js"
MESSAGE_ACTIONS_JS = STATIC_JS / "message-actions.js"
CONTEXT_PANEL_JS = STATIC_JS / "context-panel.js"
CALENDAR_JS = STATIC_JS / "calendar.js"
CHATBASE = TEMPLATES / "chatbase.html"

PAYLOAD = "<img src=x onerror=boom()>"
QUOTES = "\" onmouseover=\"boom()'"
QUOTES_ESCAPED = "&quot; onmouseover=&quot;boom()&#39;"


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
            "node is required to run the FE-3 JS tests when CI is set; "
            "GitHub's ubuntu-latest runner provides Node 20+."
        )
    raise unittest.SkipTest("node is not installed and CI is not set")


def _skip_string(text, i):
    quote = text[i]
    i += 1
    while i < len(text):
        if text[i] == "\\":
            i += 2
            continue
        if text[i] == quote:
            return i + 1
        i += 1
    return i


def _skip_template(text, i):
    i += 1
    while i < len(text):
        char = text[i]
        if char == "\\":
            i += 2
            continue
        if char == "`":
            return i + 1
        if char == "$" and i + 1 < len(text) and text[i + 1] == "{":
            i = _skip_template_expression(text, i + 2)
            continue
        i += 1
    return i


def _skip_template_expression(text, i):
    depth = 1
    while i < len(text):
        char = text[i]
        if char in "'\"":
            i = _skip_string(text, i)
            continue
        if char == "`":
            i = _skip_template(text, i)
            continue
        if char == "/" and i + 1 < len(text) and text[i + 1] == "/":
            end = text.find("\n", i + 2)
            i = len(text) if end == -1 else end
            continue
        if char == "/" and i + 1 < len(text) and text[i + 1] == "*":
            end = text.find("*/", i + 2)
            i = len(text) if end == -1 else end + 2
            continue
        if char == "{":
            depth += 1
        elif char == "}":
            depth -= 1
            if depth == 0:
                return i + 1
        i += 1
    return i


def _skip_regex(text, i):
    j = i + 1
    in_class = False
    while j < len(text):
        char = text[j]
        if char == "\\":
            j += 2
            continue
        if char == "[":
            in_class = True
        elif char == "]":
            in_class = False
        elif char == "/" and not in_class:
            j += 1
            while j < len(text) and text[j].isalpha():
                j += 1
            return j
        elif char == "\n":
            return j
        j += 1
    return j


def _brace_block(text, start, open_index):
    depth = 0
    i = open_index
    last_significant = ""
    last_word = ""
    while i < len(text):
        char = text[i]
        pair = text[i:i + 2]
        if pair == "//":
            end = text.find("\n", i + 2)
            i = len(text) if end == -1 else end
            continue
        if pair == "/*":
            end = text.find("*/", i + 2)
            i = len(text) if end == -1 else end + 2
            continue
        if char in "'\"":
            i = _skip_string(text, i)
            last_significant = char
            last_word = ""
            continue
        if char == "`":
            i = _skip_template(text, i)
            last_significant = "`"
            last_word = ""
            continue
        if char == "/" and (
            last_significant == ""
            or last_significant in "([{:;,=!&|?+-*%^~<>"
            or last_word in {
                "return", "case", "throw", "typeof", "delete", "void",
                "in", "of", "new", "yield", "await",
            }
        ):
            i = _skip_regex(text, i)
            last_significant = "/"
            last_word = ""
            continue
        if char == "{":
            depth += 1
        elif char == "}":
            depth -= 1
            if depth == 0:
                return text[start:i + 1]
        if not char.isspace():
            last_significant = char
            if char.isalnum() or char in "_$":
                last_word += char
            else:
                last_word = ""
        i += 1
    raise AssertionError("unterminated brace block in source")


def _extract_function(source, name):
    match = re.search(
        r"\b(?:async\s+)?function\s+" + re.escape(name) + r"\s*\(", source,
    )
    if not match:
        raise AssertionError(f"function {name} not found")
    open_index = source.index("{", match.end())
    return _brace_block(source, match.start(), open_index)


def _extract_methods(source, names):
    return "{\n" + ",\n".join(
        _extract_method(source, name) for name in names
    ) + "\n}"


def _extract_voice_update_source(source):
    marker = "if (data.command === 'voice_transcription_ready') {"
    start = source.index(marker)
    open_index = source.index("{", start)
    block = _brace_block(source, start, open_index)
    return "function applyVoiceUpdate(data) {\n" + block + "\n}"


def _extract_method(source, name):
    match = re.search(
        r"(?m)^[ \t]*(" + re.escape(name) + r"\s*\([^)]*\)\s*\{)", source,
    )
    if not match:
        raise AssertionError(f"method {name} not found")
    start = match.start(1)
    open_index = source.index("{", match.end(1) - 1)
    return _brace_block(source, start, open_index)


def _extract_inline_function(template, name):
    for attrs, body in re.findall(
        r"<script\b([^>]*)>(.*?)</script\b[^>]*>", template, re.I | re.S,
    ):
        if re.search(r"\bsrc\s*=", attrs, re.I):
            continue
        if re.search(r"\bfunction\s+" + re.escape(name) + r"\s*\(", body):
            return _extract_function(body, name)
    raise AssertionError(f"inline function {name} not found")


_NODE_HARNESS = r"""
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
    this.disabled = false;
    this.checked = false;
    this.scrollTop = 0;
    this.scrollHeight = 0;
    this.clientHeight = 0;
    const el = this;
    this.classList = {
        add() {
            const names = Array.prototype.slice.call(arguments);
            names.forEach(function (name) {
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
            .replace(/&/g, '&amp;')
            .replace(/</g, '&lt;')
            .replace(/>/g, '&gt;');
    }
    if (node.nodeType !== 1) return '';
    const tag = node.tagName.toLowerCase();
    let attrs = '';
    if (node.className) attrs += ' class="' + node.className + '"';
    if (node.id) attrs += ' id="' + node.id + '"';
    const inner = node.childNodes.map(serializeHtmlNode).join('');
    return '<' + tag + attrs + '>' + inner + '</' + tag + '>';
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

Object.defineProperty(FakeElement.prototype, 'outerHTML', {
    get() { return this._outerHTML || ''; },
    set(value) {
        const text = String(value);
        this._outerHTML = text;
        if (this.ownerDocument && this.ownerDocument._writes) {
            this.ownerDocument._writes.push({
                kind: 'outerHTML', tag: this.tagName, value: text,
            });
        }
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
    get() {
        return this.childNodes.filter(function (child) { return child.nodeType === 1; });
    },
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
FakeElement.prototype.replaceChild = function (newChild, oldChild) {
    if (typeof newChild === 'string') newChild = new FakeText(this.ownerDocument, newChild);
    const index = this.childNodes.indexOf(oldChild);
    if (index === -1) return oldChild;
    if (newChild.parentNode) newChild.parentNode.removeChild(newChild);
    newChild.parentNode = this;
    oldChild.parentNode = null;
    this.childNodes[index] = newChild;
    return oldChild;
};
FakeElement.prototype.replaceWith = function () {
    const parent = this.parentNode;
    if (!parent) return;
    const nodes = Array.prototype.slice.call(arguments).map(function (node) {
        return typeof node === 'string' ? new FakeText(parent.ownerDocument, node) : node;
    });
    const index = parent.childNodes.indexOf(this);
    if (index === -1) return;
    parent.childNodes.splice(index, 1);
    this.parentNode = null;
    nodes.forEach(function (node, offset) {
        node.parentNode = parent;
        parent.childNodes.splice(index + offset, 0, node);
    });
};
FakeElement.prototype.normalize = function () {
    const merged = [];
    this.childNodes.forEach(function (child) {
        const last = merged[merged.length - 1];
        if (child.nodeType === 3 && last && last.nodeType === 3) {
            last.textContent += child.textContent;
            child.parentNode = null;
            return;
        }
        if (child.nodeType === 1) child.normalize();
        merged.push(child);
    });
    this.childNodes = merged;
};
FakeElement.prototype.remove = function () {
    if (this.parentNode) this.parentNode.removeChild(this);
};
FakeElement.prototype.setAttribute = function (name, value) {
    name = String(name);
    value = String(value);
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
FakeElement.prototype.hasAttribute = function (name) {
    return this.getAttribute(name) !== null;
};
FakeElement.prototype.removeAttribute = function (name) {
    delete this.attributes[String(name)];
};
FakeElement.prototype.addEventListener = function (type, fn) {
    (this._listeners[type] = this._listeners[type] || []).push(fn);
};
FakeElement.prototype.removeEventListener = function () {};
FakeElement.prototype.insertAdjacentHTML = function (position, html) {
    const value = String(html);
    if (this.ownerDocument && this.ownerDocument._writes) {
        this.ownerDocument._writes.push({
            kind: 'insertAdjacentHTML', position: String(position),
            tag: this.tagName, value: value,
        });
    }
};
FakeElement.prototype.scrollIntoView = function () {};
FakeElement.prototype.focus = function () {};
FakeElement.prototype.blur = function () {};
FakeElement.prototype.click = function () {};
FakeElement.prototype.getBoundingClientRect = function () {
    return { top: 0, bottom: 0, left: 0, right: 0, width: 0, height: 0 };
};
FakeElement.prototype.contains = function (node) {
    let current = node;
    while (current) {
        if (current === this) return true;
        current = current.parentNode;
    }
    return false;
};
FakeElement.prototype.matches = function (selector) {
    return matchesSelector(this, selector);
};
FakeElement.prototype.closest = function (selector) {
    let current = this;
    while (current && current.nodeType === 1) {
        if (matchesSelector(current, selector)) return current;
        current = current.parentNode;
    }
    return null;
};
FakeElement.prototype.querySelectorAll = function (selector) {
    const found = [];
    collectDescendants(this, found);
    return found.filter(function (el) { return matchesSelector(el, selector); });
};
FakeElement.prototype.querySelector = function (selector) {
    return this.querySelectorAll(selector)[0] || null;
};

function splitSelector(selector) {
    const parts = [];
    let current = '';
    let bracket = 0;
    let quote = '';
    for (const char of String(selector).trim()) {
        if (quote) {
            current += char;
            if (char === quote) quote = '';
            continue;
        }
        if (char === '"' || char === "'") {
            quote = char;
            current += char;
            continue;
        }
        if (char === '[') bracket += 1;
        if (char === ']') bracket -= 1;
        if (/\s/.test(char) && bracket === 0) {
            if (current) { parts.push(current); current = ''; }
            continue;
        }
        current += char;
    }
    if (current) parts.push(current);
    return parts;
}

function matchesSimple(el, part) {
    if (!part || part === '*') return true;
    let rest = part;
    const attrRe = /\[([^\]=]+)(?:=("[^"]*"|'[^']*'|[^\]]*))?\]/g;
    let match;
    while ((match = attrRe.exec(part)) !== null) {
        const name = match[1].trim();
        let value = match[2];
        if (value !== undefined) {
            value = value.replace(/^['"]|['"]$/g, '');
            if (String(el.getAttribute(name) == null ? '' : el.getAttribute(name)) !== value) return false;
        } else if (el.getAttribute(name) === null) {
            return false;
        }
    }
    rest = rest.replace(attrRe, '');
    const idMatch = rest.match(/#([\w-]+)/);
    if (idMatch && el.id !== idMatch[1]) return false;
    const classMatches = rest.match(/\.[\w-]+/g) || [];
    for (const cls of classMatches) {
        if (!el.classList.contains(cls.slice(1))) return false;
    }
    const tagMatch = rest.match(/^([a-zA-Z][\w-]*)/);
    if (tagMatch && el.tagName !== tagMatch[1].toUpperCase()) return false;
    return true;
}

function matchesSelector(el, selector) {
    const parts = splitSelector(selector);
    if (!parts.length) return false;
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

function collectDescendants(el, found) {
    for (const child of el.childNodes) {
        if (child.nodeType === 1) {
            found.push(child);
            collectDescendants(child, found);
        }
    }
}

function collectTextNodes(el, found) {
    for (const child of el.childNodes) {
        if (child.nodeType === 3) found.push(child);
        else if (child.nodeType === 1) collectTextNodes(child, found);
    }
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
        createDocumentFragment() { return new FakeElement('#fragment', doc); },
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
        createTreeWalker(root) {
            const nodes = [];
            if (root.nodeType === 3) nodes.push(root);
            else collectTextNodes(root, nodes);
            let index = 0;
            return { nextNode() { return index < nodes.length ? nodes[index++] : null; } };
        },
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

function allTags(doc) {
    return allElements(doc).map(function (el) { return el.tagName; });
}

function makeSandbox(doc, extra) {
    const sandbox = {
        document: doc,
        console: { log() {}, warn() {}, error() {}, debug() {}, info() {} },
        setTimeout() { return 0; },
        clearTimeout() {},
        setInterval() { return 0; },
        clearInterval() {},
        requestAnimationFrame() { return 0; },
        cancelAnimationFrame() {},
        Node: { TEXT_NODE: 3, ELEMENT_NODE: 1 },
        NodeFilter: { SHOW_TEXT: 4 },
        encodeURIComponent: encodeURIComponent,
        decodeURIComponent: decodeURIComponent,
        FormData: function () { this.append = function () {}; },
        FileReader: function () {},
        fetch: function () {
            return Promise.resolve({ json() { return Promise.resolve({}); } });
        },
        location: { href: 'http://localhost/', origin: 'http://localhost' },
        navigator: { userAgent: '' },
        KaziOverlay: { close() {} },
        WebSocket: { OPEN: 1, CLOSED: 3, CONNECTING: 0, CLOSING: 2 },
        MutationObserver: function () { this.observe = function () {}; },
        alert() {},
        confirm() { return false; },
        prompt() { return null; },
        getComputedStyle() { return { getPropertyValue() { return ''; } }; },
        URL: URL,
    };
    if (extra) Object.assign(sandbox, extra);
    sandbox.window = sandbox;
    sandbox.globalThis = sandbox;
    sandbox.self = sandbox;
    vm.createContext(sandbox);
    return sandbox;
}

function evaluateSource(sandbox, source, filename) {
    vm.runInContext(source, sandbox, { filename: filename || 'shipped.js' });
}

function setById(doc, tag, id) {
    const el = doc.createElement(tag);
    el.id = id;
    doc.body.appendChild(el);
    return el;
}

async function flush() {
    await Promise.resolve();
    await Promise.resolve();
    await new Promise(function (resolve) { setImmediate(resolve); });
}

async function runSearch() {
    const results = [];
    for (const item of input.cases) {
        const doc = createDocument();
        ['searchToggle', 'searchPanel', 'closeSearch', 'clearFilters',
         'prevMatch', 'nextMatch', 'searchCount', 'searchNavigation',
         'searchPosition'].forEach(function (id) { setById(doc, 'div', id); });
        const searchInput = setById(doc, 'input', 'messageSearchInput');
        searchInput.value = item.query;
        const dateFrom = setById(doc, 'input', 'searchDateFrom');
        dateFrom.value = '';
        const dateTo = setById(doc, 'input', 'searchDateTo');
        dateTo.value = '';
        const ul = doc.createElement('ul');
        ul.className = 'chat-message-list';
        doc.body.appendChild(ul);
        const li = doc.createElement('li');
        li.className = 'chat-message-item';
        ul.appendChild(li);
        const messageEl = doc.createElement('div');
        messageEl.className = 'message';
        li.appendChild(messageEl);
        messageEl.appendChild(doc.createTextNode(item.message));
        if (item.menu) {
            const menu = doc.createElement('div');
            menu.className = item.menuClass || 'message-actions-dropdown';
            menu.appendChild(doc.createTextNode(item.menu));
            messageEl.appendChild(menu);
        }
        const timeEl = doc.createElement('span');
        timeEl.className = 'time-label';
        timeEl.textContent = '12:00:00';
        li.appendChild(timeEl);
        const sandbox = makeSandbox(doc, { currentRoomId: null });
        evaluateSource(sandbox, input.source, 'search.js');
        (item.earlier || []).forEach(function (query) {
            searchInput.value = query;
            sandbox.window.chatSearch.performSearch();
        });
        searchInput.value = item.query;
        sandbox.window.chatSearch.performSearch();
        const afterSearch = {
            text: messageEl.textContent,
            shown: li.style.display !== 'none',
            highlights: doc.querySelectorAll('.search-highlight').map(function (h) {
                return { text: h.textContent, className: h.className };
            }),
            writes: doc._writes.map(function (w) { return w.value; }),
            tags: allTags(doc),
        };
        let afterClear = null;
        if (item.clear) {
            searchInput.value = '';
            sandbox.window.chatSearch.performSearch();
            afterClear = {
                text: messageEl.textContent,
                highlights: doc.querySelectorAll('.search-highlight').length,
            };
        }
        results.push({
            name: item.name,
            afterSearch: afterSearch,
            afterClear: afterClear,
        });
    }
    return { results: results };
}

function runVoice() {
    const doc = createDocument();
    const wrapper = doc.createElement('li');
    // createMessage in main.js gives the row this id.
    wrapper.id = 'message-' + (input.message_id || 'm1');
    const container = doc.createElement('div');
    wrapper.appendChild(container);
    doc.body.appendChild(wrapper);
    const sandbox = makeSandbox(doc, {
        usernameGlobal: input.current_user || 'alice',
    });
    evaluateSource(sandbox, input.source, 'main.js');
    sandbox.renderVoiceBubble(container, {
        id: input.message_id || 'm1',
        audio_url: '',
        voice_transcript: input.transcript,
        member: input.member,
    });
    const transcript = container.querySelector('.voice-transcript');
    const text = transcript ? transcript.textContent : null;
    const display = transcript ? (transcript.style.display || '') : null;
    if (input.update_source) {
        evaluateSource(sandbox, input.update_source, 'main.js');
    }
    if (input.update !== undefined) {
        if (typeof sandbox.applyVoiceUpdate === 'function') {
            sandbox.applyVoiceUpdate({
                command: 'voice_transcription_ready',
                message_id: input.message_id || 'm1',
                transcript: input.update,
            });
        }
    }
    const bubble = container.querySelector('.voice-bubble');
    const playBtn = container.querySelector('.voice-bubble .play-btn');
    const waveform = container.querySelector('.voice-bubble .voice-waveform');
    const duration = container.querySelector('.voice-bubble .voice-duration');
    const playIcon = playBtn ? playBtn.querySelector('i') : null;
    const updated = container.querySelector('.voice-transcript');
    return {
        writes: doc._writes.map(function (w) { return w.value; }),
        text: text,
        display: display,
        found: !!updated,
        updatedText: updated ? updated.textContent : null,
        updatedDisplay: updated ? (updated.style.display || '') : null,
        tags: allTags(doc),
        bubble: !!bubble,
        bubbleClass: bubble ? bubble.className : null,
        playId: playBtn ? playBtn.id : null,
        playClass: playBtn ? playBtn.className : null,
        playIconClass: playIcon ? playIcon.className : null,
        waveformId: waveform ? waveform.id : null,
        waveformClass: waveform ? waveform.className : null,
        durationId: duration ? duration.id : null,
        durationClass: duration ? duration.className : null,
        durationText: duration ? duration.textContent : null,
    };
}

async function runInvite() {
    const doc = createDocument();
    const email = setById(doc, 'input', 'inviteEmail');
    email.value = 'new@example.com';
    const msg = setById(doc, 'div', 'inviteMessage');
    const csrf = doc.createElement('input');
    csrf.setAttribute('name', 'csrfmiddlewaretoken');
    csrf.value = 'fake-token';
    doc.body.appendChild(csrf);
    const sandbox = makeSandbox(doc, {
        currentRoomId: 'room1',
        fetch() {
            return Promise.resolve({
                json() { return Promise.resolve(input.response); },
            });
        },
    });
    evaluateSource(sandbox, input.source, 'chatbase.html');
    sandbox.handleInviteUser({ preventDefault() {} });
    await flush();
    const span = msg.children[0] || null;
    const icon = span ? span.children.find(function (el) { return el.tagName === 'I'; }) : null;
    return {
        writes: doc._writes.map(function (w) { return w.value; }),
        text: msg.textContent,
        spanClass: span ? span.className : null,
        iconClass: icon ? icon.className : null,
        tags: allTags(doc),
    };
}

function runToast() {
    const doc = createDocument();
    const sandbox = makeSandbox(doc, {});
    const holder = vm.runInContext('({' + input.source + '})', sandbox);
    holder.showToast(input.message, input.type);
    const toast = doc.body.children[0] || null;
    const messageEl = toast ? toast.querySelector('.action-toast-message') : null;
    const icon = toast ? toast.querySelector('i') : null;
    return {
        writes: doc._writes.map(function (w) { return w.value; }),
        toastClass: toast ? toast.className : null,
        text: messageEl ? messageEl.textContent : null,
        iconClass: icon ? icon.className : null,
        tags: allTags(doc),
    };
}

function runUpload() {
    const doc = createDocument();
    const preview = setById(doc, 'div', 'uploadPreview');
    const sandbox = makeSandbox(doc, {});
    const holder = vm.runInContext('({' + input.source + '})', sandbox);
    holder.showUploadPreview({
        type: input.file_type,
        name: input.filename,
        size: input.size,
    });
    const nameEl = preview.querySelector('.upload-preview-name');
    const sizeEl = preview.querySelector('.upload-preview-size');
    const icon = preview.querySelector('.upload-preview-icon i');
    const bar = preview.querySelector('.upload-progress-bar');
    return {
        writes: doc._writes.map(function (w) { return w.value; }),
        text: preview.textContent,
        nameText: nameEl ? nameEl.textContent : null,
        sizeText: sizeEl ? sizeEl.textContent : null,
        iconClass: icon ? icon.className : null,
        barId: bar ? bar.id : null,
        display: preview.style.display || '',
        tags: allTags(doc),
    };
}

function runImage() {
    const doc = createDocument();
    setById(doc, 'button', 'upload');
    const fileInput = setById(doc, 'input', 'fileInput');
    const filePreview = doc.createElement('div');
    filePreview.className = 'file-preview';
    const previewContent = doc.createElement('div');
    previewContent.className = 'preview-content';
    const fileName = doc.createElement('div');
    fileName.className = 'file-name';
    const progressBar = doc.createElement('div');
    progressBar.className = 'upload-progress-bar';
    filePreview.appendChild(previewContent);
    filePreview.appendChild(fileName);
    filePreview.appendChild(progressBar);
    doc.body.appendChild(filePreview);
    function FileReaderStub() { this.onload = null; }
    FileReaderStub.prototype.readAsDataURL = function () {
        if (typeof this.onload === 'function') {
            this.onload({ target: { result: input.result } });
        }
    };
    const sandbox = makeSandbox(doc, {
        FileReader: FileReaderStub,
        getCookie() { return ''; },
        getCurrentSocket() { return null; },
        usernameGlobal: 'alice',
        currentRoomId: null,
    });
    sandbox.window.WebSocket = { OPEN: 1 };
    evaluateSource(sandbox, input.source, 'main.js');
    sandbox.initFileHandlers();
    const handler = (fileInput._listeners.change || [])[0];
    if (!handler) throw new Error('change handler not attached');
    handler({
        target: {
            files: [{ name: input.filename, type: input.file_type, size: input.size }],
        },
    });
    const img = previewContent.querySelector('img');
    return {
        writes: doc._writes.map(function (w) { return w.value; }),
        fileName: fileName.textContent,
        previewText: previewContent.textContent,
        imgSrc: img ? img.src : null,
        imgAlt: img ? img.alt : null,
        hasImg: !!img,
        tags: allTags(doc),
    };
}

function runModelMarkup() {
    const doc = createDocument();
    const sandbox = makeSandbox(doc, { KAZI_AVATAR_URL: '/static/kazi.png' });
    const menu = doc.createElement('ul');
    menu.className = 'model-selector-menu';
    doc.body.appendChild(menu);
    evaluateSource(sandbox, input.source, 'chatbase.html');
    return {
        badge: vm.runInContext('window.kaziBadgeHtml()', sandbox),
        avatar: vm.runInContext('modelAvatarHtml(models[0])', sandbox),
        menu: (vm.runInContext('renderMenus()', sandbox), menu.innerHTML),
    };
}

function runValue() {
    const sandbox = makeSandbox(createDocument(), {});
    try {
        evaluateSource(sandbox, input.source, 'chatbase.html');
    } catch (err) {
        return { scriptBroke: true };
    }
    return vm.runInContext(input.name, sandbox);
}

function runContextMethod() {
    const doc = createDocument();
    const sandbox = makeSandbox(doc, {});
    const holder = vm.runInContext('(' + input.source + ')', sandbox);
    holder.openTexts = new Set();
    const html = holder[input.method].apply(holder, input.args);
    return {
        html: html == null ? '' : String(html),
        writes: doc._writes.map(function (w) { return w.value; }),
    };
}

async function runCalendar() {
    const doc = createDocument();
    const upcoming = setById(doc, 'div', 'upcomingMeetings');
    const sandbox = makeSandbox(doc, {
        upcomingMeetings: upcoming,
        fetch() {
            return Promise.resolve({
                json() { return Promise.resolve({ events: input.events }); },
            });
        },
    });
    evaluateSource(sandbox, input.escape_source, 'calendar.js');
    evaluateSource(sandbox, input.load_source, 'calendar.js');
    await sandbox.loadEvents();
    return {
        writes: doc._writes.map(function (w) { return w.value; }),
        tags: allTags(doc),
    };
}

function runQuota() {
    const doc = createDocument();
    const container = setById(doc, 'div', 'quota-modal-body');
    const sandbox = makeSandbox(doc, {});
    evaluateSource(sandbox, input.source, 'chatbase.html');
    sandbox.updateQuotaUI(input.quotas);
    const card = container.children[0] || null;
    const top = card ? card.children[0] : null;
    const nameEl = top ? top.children[0] : null;
    const badge = top ? top.children[1] : null;
    const progress = card ? card.children[1] : null;
    const bar = progress ? progress.children[0] : null;
    const meta = card ? card.children[2] : null;
    const usedEl = meta ? meta.children[0] : null;
    const resetEl = meta ? meta.children[1] : null;
    return {
        writes: doc._writes.map(function (w) { return w.value; }),
        cardClass: card ? card.className : null,
        nameText: nameEl ? nameEl.textContent : null,
        badgeText: badge ? badge.textContent : null,
        badgeClass: badge ? badge.className : null,
        barClass: bar ? bar.className : null,
        barWidth: bar ? (bar.style.width || '') : null,
        usedText: usedEl ? usedEl.textContent : null,
        resetText: resetEl ? resetEl.textContent : null,
        tags: allTags(doc),
    };
}

async function main() {
    if (input.mode === 'search') out.result = await runSearch();
    else if (input.mode === 'voice') out.result = runVoice();
    else if (input.mode === 'invite') out.result = await runInvite();
    else if (input.mode === 'toast') out.result = runToast();
    else if (input.mode === 'upload') out.result = runUpload();
    else if (input.mode === 'image') out.result = runImage();
    else if (input.mode === 'context') out.result = runContextMethod();
    else if (input.mode === 'model') out.result = runModelMarkup();
    else if (input.mode === 'value') out.result = runValue();
    else if (input.mode === 'calendar') out.result = await runCalendar();
    else if (input.mode === 'quota') out.result = runQuota();
    else throw new Error('unknown mode ' + input.mode);
}

main().then(function () {
    process.stdout.write(JSON.stringify(out));
}, function (err) {
    process.stdout.write(JSON.stringify({ error: err && err.stack ? err.stack : String(err) }));
});
"""


def _run_node_case(node, payload):
    proc = run_node([node, "-e", _NODE_HARNESS], json.dumps(payload), 60)
    if proc.returncode != 0:
        raise AssertionError(
            "node exited %d: %s" % (proc.returncode, proc.stderr[-2000:]),
        )
    result = json.loads(proc.stdout)
    if "error" in result:
        raise AssertionError("node runner error: %s" % result["error"])
    return result["result"]


class TextSinkNodeTests(SimpleTestCase):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.node = _require_node()

    def test_search_highlight_builds_text_nodes_and_clears(self):
        cases = [
            {"name": "markup-message", "message": PAYLOAD, "query": "img"},
            {"name": "two-matches", "message": "Kazi and kazi", "query": "kazi"},
            {"name": "regex-chars", "message": "x a+b( y A+B( z", "query": "a+b("},
            {"name": "markup-query", "message": "see " + PAYLOAD + " here", "query": PAYLOAD},
            {"name": "search-clear", "message": "hello " + PAYLOAD, "query": "hello", "clear": True},
        ]
        payload = {
            "mode": "search",
            "source": SEARCH_JS.read_text(encoding="utf-8"),
            "cases": cases,
        }
        results = _run_node_case(self.node, payload)["results"]
        self.assertEqual([r["name"] for r in results], [c["name"] for c in cases])
        for case, result in zip(cases, results):
            with self.subTest(case=case["name"]):
                after = result["afterSearch"]
                self.assertEqual(after["writes"], [])
                self.assertEqual(after["text"], case["message"])
                self.assertNotIn("IMG", after["tags"])
                lowered = case["message"].lower()
                query = case["query"].lower()
                expected = []
                index = lowered.find(query)
                while index != -1:
                    expected.append(case["message"][index:index + len(query)])
                    index = lowered.find(query, index + len(query))
                self.assertEqual([h["text"] for h in after["highlights"]], expected)
                self.assertTrue(after["highlights"])
                for highlight in after["highlights"]:
                    self.assertIn("search-highlight", highlight["className"])
                if case.get("clear"):
                    self.assertEqual(result["afterClear"]["text"], case["message"])
                    self.assertEqual(result["afterClear"]["highlights"], 0)

    def _search_highlights(self, message, query, earlier=()):
        results = _run_node_case(self.node, {
            "mode": "search",
            "source": SEARCH_JS.read_text(encoding="utf-8"),
            "cases": [{
                "name": "one", "message": message, "query": query,
                "earlier": list(earlier),
            }],
        })["results"]
        self.assertEqual(results[0]["afterSearch"]["text"], message)
        return [h["text"] for h in results[0]["afterSearch"]["highlights"]]

    def test_search_marks_the_right_letters_after_a_letter_that_grows(self):
        # U+0130 is one character, but two once lowercased.
        self.assertEqual(
            self._search_highlights("\u0130stanbul \u0130 giraffe", "gir"), ["gir"],
        )

    def test_search_still_marks_a_word_typed_letter_by_letter(self):
        self.assertEqual(
            self._search_highlights("a giraffe here", "giraffe", ["gi", "gir"]),
            ["giraffe"],
        )

    def test_search_leaves_the_actions_menu_alone(self):
        results = _run_node_case(self.node, {
            "mode": "search",
            "source": SEARCH_JS.read_text(encoding="utf-8"),
            "cases": [
                {"name": "both", "message": "my notes", "menu": "Pin to Notes", "query": "notes"},
                {"name": "menu-only", "message": "hello", "menu": "Pin to Notes", "query": "pin"},
            ],
        })["results"]
        both, menu_only = (r["afterSearch"] for r in results)
        self.assertEqual([h["text"] for h in both["highlights"]], ["notes"])
        self.assertTrue(both["shown"])
        self.assertEqual(menu_only["highlights"], [])
        self.assertFalse(menu_only["shown"])

    def test_search_leaves_the_steps_of_a_reply_alone(self):
        results = _run_node_case(self.node, {
            "mode": "search",
            "source": SEARCH_JS.read_text(encoding="utf-8"),
            "cases": [{"name": query, "message": "all done", "menu": "1 step: run command", "menuClass": "kazi-tool-timeline",
                       "query": query} for query in ("done", "command")],
        })["results"]
        self.assertEqual([[h["text"] for h in r["afterSearch"]["highlights"]] for r in results], [["done"], []])

    def test_context_panel_values_stay_inside_their_attributes(self):
        source = _extract_methods(
            CONTEXT_PANEL_JS.read_text(encoding="utf-8"),
            ["renderNotes", "renderLong", "getNoteIcon", "formatNoteType",
             "renderReceipts", "formatTimestamp", "escapeHtml"],
        )
        row = {"type": QUOTES, "priority": QUOTES, "status": QUOTES, "content": "x"}
        for method, count in (("renderNotes", 4), ("renderReceipts", 2)):
            with self.subTest(method=method):
                html = _run_node_case(self.node, {
                    "mode": "context", "source": source, "method": method, "args": [[row]],
                })["html"]
                self.assertNotIn('" onmouseover', html)
                self.assertEqual(html.count(QUOTES_ESCAPED), count)

    def test_model_names_are_escaped_in_the_badge_avatar_and_menu(self):
        template = CHATBASE.read_text(encoding="utf-8")
        badge_at = template.index("window.kaziBadgeHtml = function (roomId) {")
        source = "\n".join([
            "window.currentRoomId = 'r1';",
            "var chosen = {r1: 'm1'};",
            "var models = " + json.dumps([{
                "id": "m1", "provider": "<b>", "label": PAYLOAD + QUOTES, "tier": "fast",
            }]) + ";",
            *(_extract_inline_function(template, name) for name in (
                "esc", "providerColor", "modelAvatarHtml", "currentModel",
                "tierBadge", "providerName", "renderMenus",
            )),
            _brace_block(template, badge_at, template.index("{", badge_at)),
        ])
        result = _run_node_case(self.node, {"mode": "model", "source": source})
        label = "&lt;img src=x onerror=boom()&gt;" + QUOTES_ESCAPED
        self.assertIn(label, result["badge"])
        self.assertIn(label, result["menu"])
        self.assertIn("&lt;b&gt;", result["menu"])
        self.assertTrue(result["menu"].endswith(
            "What you write, and what Kazi reads for you, goes to the company that runs the model. "
            "Kazi hides passwords and keys in what it reads, but not ones you type.</li>"), result["menu"][-300:])
        self.assertTrue(result["avatar"].endswith(">&lt;</span>"), result["avatar"])
        for html in result.values():
            self.assertNotIn(PAYLOAD, html)
            self.assertNotIn("<b>", html)

    def test_a_room_name_cannot_break_the_page_script(self):
        lines = [
            line for line in CHATBASE.read_text(encoding="utf-8").splitlines()
            if "window.otherUser = " in line
        ]
        self.assertEqual(len(lines), 1)
        for name in ("Amina\\", "two\nlines", "O'Neil </script>", ""):
            with self.subTest(name=name):
                script = Template(lines[0]).render(Context({"room_member": name}))
                self.assertNotIn("</script>", script)
                self.assertEqual(_run_node_case(self.node, {
                    "mode": "value", "source": script, "name": "window.otherUser",
                }), name)

    def test_voice_transcript_renders_as_text_and_stays_findable(self):
        main_source = MAIN_JS.read_text(encoding="utf-8")
        source = _extract_function(main_source, "renderVoiceBubble")
        update_source = _extract_voice_update_source(main_source)
        cases = [
            {"name": "payload", "transcript": PAYLOAD, "member": "kazi", "update": "done"},
            {"name": "empty", "transcript": "", "member": "kazi"},
            {"name": "sender-waiting", "transcript": None, "member": "alice"},
        ]
        for case in cases:
            with self.subTest(case=case["name"]):
                data = {
                    "mode": "voice",
                    "source": source,
                    "update_source": update_source,
                    "message_id": "m1",
                    "current_user": "alice",
                    "transcript": case["transcript"],
                    "member": case["member"],
                }
                if "update" in case:
                    data["update"] = case["update"]
                result = _run_node_case(self.node, data)
                expected = case["transcript"]
                if expected is None:
                    expected = "Transcribing..." if case["member"] == "alice" else ""
                self.assertEqual(result["writes"], [])
                self.assertEqual(result["bubbleClass"], "voice-bubble")
                self.assertEqual(result["playId"], "play-m1")
                self.assertEqual(result["playClass"], "play-btn")
                self.assertEqual(result["playIconClass"], "fas fa-play")
                self.assertEqual(result["waveformId"], "waveform-m1")
                self.assertEqual(result["waveformClass"], "voice-waveform")
                self.assertEqual(result["durationId"], "duration-m1")
                self.assertEqual(result["durationClass"], "voice-duration")
                self.assertEqual(result["durationText"], "0:00")
                self.assertEqual(result["text"], expected)
                self.assertTrue(result["found"])
                self.assertEqual(
                    result["updatedText"],
                    case.get("update", expected),
                )
                if "update" in case:
                    self.assertEqual(result["updatedDisplay"], "block")
                self.assertEqual(result["display"] == "none", expected == "")
                self.assertNotIn("IMG", result["tags"])

    def test_invite_result_keeps_icon_and_colour_as_text(self):
        source = _extract_inline_function(
            CHATBASE.read_text(encoding="utf-8"), "handleInviteUser",
        )
        cases = [
            {
                "name": "success",
                "response": {"status": "success", "message": "Invited " + PAYLOAD + " to the room"},
                "expected": "Invited " + PAYLOAD + " to the room",
                "span_class": "text-success",
                "icon_class": "fas fa-check me-1",
            },
            {
                "name": "failure",
                "response": {"status": "error", "message": "No user " + PAYLOAD},
                "expected": "No user " + PAYLOAD,
                "span_class": "text-danger",
                "icon_class": "fas fa-exclamation-circle me-1",
            },
        ]
        for case in cases:
            with self.subTest(case=case["name"]):
                result = _run_node_case(self.node, {
                    "mode": "invite",
                    "source": source,
                    "response": case["response"],
                })
                for written in result["writes"]:
                    self.assertNotIn("<img", written)
                    self.assertNotIn("onerror", written)
                self.assertEqual(result["text"], case["expected"])
                self.assertEqual(result["spanClass"], case["span_class"])
                self.assertEqual(result["iconClass"], case["icon_class"])
                self.assertNotIn("IMG", result["tags"])

    def test_toast_message_shows_server_error_as_text(self):
        source = _extract_method(
            MESSAGE_ACTIONS_JS.read_text(encoding="utf-8"), "showToast",
        )
        result = _run_node_case(self.node, {
            "mode": "toast",
            "source": source,
            "message": "Could not save " + PAYLOAD,
            "type": "error",
        })
        for written in result["writes"]:
            self.assertNotIn("<img", written)
            self.assertNotIn("onerror", written)
        self.assertEqual(result["text"], "Could not save " + PAYLOAD)
        self.assertEqual(result["toastClass"], "action-toast error")
        self.assertEqual(result["iconClass"], "fas fa-exclamation-circle")
        self.assertNotIn("IMG", result["tags"])

    def test_upload_preview_shows_file_name_as_text(self):
        source = _extract_method(
            MESSAGE_ACTIONS_JS.read_text(encoding="utf-8"), "showUploadPreview",
        )
        result = _run_node_case(self.node, {
            "mode": "upload",
            "source": source,
            "filename": PAYLOAD + ".pdf",
            "file_type": "application/pdf",
            "size": 2048,
        })
        for written in result["writes"]:
            self.assertNotIn("<img", written)
            self.assertNotIn("onerror", written)
        self.assertEqual(result["nameText"], PAYLOAD + ".pdf")
        self.assertEqual(result["sizeText"], "2.0 KB")
        self.assertEqual(result["iconClass"], "fas fa-file-pdf")
        self.assertEqual(result["barId"], "uploadProgressBar")
        self.assertEqual(result["display"], "block")
        self.assertNotIn("IMG", result["tags"])

    def test_image_preview_sets_src_as_a_property(self):
        script = MAIN_JS.read_text(encoding="utf-8")
        source = "const waitingPictures = new Map();\n" + "\n".join(_extract_function(script, name) for name in (
            "waitWithPicture", "showWaitingPicture", "initPictureDrop", "initFileHandlers"))
        result = _run_node_case(self.node, {
            "mode": "image",
            "source": source,
            "filename": PAYLOAD + ".png",
            "file_type": "image/png",
            "size": 123,
            "result": PAYLOAD,
        })
        for written in result["writes"]:
            self.assertNotIn("<img", written)
            self.assertNotIn("onerror", written)
            self.assertNotIn("src=x", written)
        self.assertEqual(result["fileName"], PAYLOAD + ".png")
        self.assertTrue(result["hasImg"])
        self.assertEqual(result["imgSrc"], PAYLOAD)
        self.assertEqual(result["imgAlt"], "preview")

    def test_context_panel_renders_note_fields_escaped(self):
        source = _extract_methods(
            CONTEXT_PANEL_JS.read_text(encoding="utf-8"),
            ["renderNotes", "renderLong", "getNoteIcon", "formatNoteType", "escapeHtml"],
        )
        result = _run_node_case(self.node, {
            "mode": "context",
            "source": source,
            "method": "renderNotes",
            "args": [[{
                "type": PAYLOAD,
                "priority": PAYLOAD,
                "content": PAYLOAD,
                "created_at": "2026-01-01T00:00:00Z",
                "is_private": True,
            }]],
        })
        self.assertNotIn(PAYLOAD, result["html"])
        self.assertIn("&lt;img", result["html"])
        self.assertIn("note-type-&lt;img", result["html"])

    def test_context_panel_says_how_an_action_ended_and_how_long_it_took(self):
        source = _extract_methods(
            CONTEXT_PANEL_JS.read_text(encoding="utf-8"),
            ["renderReceipts", "formatTimestamp", "escapeHtml"],
        )
        html = _run_node_case(self.node, {
            "mode": "context", "source": source, "method": "renderReceipts",
            "args": [[{"id": 7, "summary": "run command: npm test", "status": "error", "outcome": "Failed, exit code 7",
                       "duration_ms": 1200, "by_helper": True, "created_at": "2026-01-01T00:00:00Z"}]],
        })["html"]
        self.assertIn("Failed, exit code 7 \u00b7 1s \u00b7 by a helper \u00b7 ", html)
        self.assertIn("receipt-error", html)

    def test_context_panel_renders_receipt_status_escaped(self):
        source = _extract_methods(
            CONTEXT_PANEL_JS.read_text(encoding="utf-8"),
            ["renderReceipts", "formatTimestamp", "escapeHtml"],
        )
        result = _run_node_case(self.node, {
            "mode": "context",
            "source": source,
            "method": "renderReceipts",
            "args": [[{
                "summary": "Ran " + PAYLOAD,
                "action": "run",
                "status": PAYLOAD,
                "created_at": "2026-01-01T00:00:00Z",
                "reversible": False,
            }]],
        })
        self.assertNotIn(PAYLOAD, result["html"])
        self.assertIn("&lt;img", result["html"])
        self.assertIn("receipt-&lt;img", result["html"])

    def test_calendar_event_duration_is_escaped(self):
        calendar_source = CALENDAR_JS.read_text(encoding="utf-8")
        result = _run_node_case(self.node, {
            "mode": "calendar",
            "escape_source": _extract_function(calendar_source, "escapeHtml"),
            "load_source": _extract_function(calendar_source, "loadEvents"),
            "events": [{
                "title": "Meet",
                "start": "2026-01-01T00:00:00Z",
                "duration": PAYLOAD,
            }],
        })
        for written in result["writes"]:
            self.assertNotIn(PAYLOAD, written)
        self.assertTrue(
            any(
                "&lt;img src=x onerror=boom()&gt; min" in written
                for written in result["writes"]
            ),
        )
        self.assertNotIn("IMG", result["tags"])

    def test_quota_cards_show_server_text_as_text(self):
        source = _extract_inline_function(
            CHATBASE.read_text(encoding="utf-8"), "updateQuotaUI",
        )
        result = _run_node_case(self.node, {
            "mode": "quota",
            "source": source,
            "quotas": {
                "search": {
                    "name": "Search " + PAYLOAD,
                    "used": 3,
                    "limit": 10,
                    "unit": "per day " + PAYLOAD,
                    "status": "good",
                    "color": "green",
                    "reset": "Midnight " + PAYLOAD,
                },
            },
        })
        for written in result["writes"]:
            self.assertNotIn(PAYLOAD, written)
        self.assertEqual(result["cardClass"], "quota-card good")
        self.assertEqual(result["nameText"], "Search " + PAYLOAD)
        self.assertEqual(result["badgeText"], "GOOD")
        self.assertEqual(
            result["badgeClass"],
            "badge bg-success-subtle text-success border border-success-subtle",
        )
        self.assertEqual(result["barClass"], "quota-progress-bar bg-success")
        self.assertEqual(result["barWidth"], "30%")
        self.assertEqual(
            result["usedText"], "Used: 3 / 10 per day " + PAYLOAD,
        )
        self.assertEqual(result["resetText"], "Resets: Midnight " + PAYLOAD)
        self.assertNotIn("IMG", result["tags"])


def _mask_js(text):
    out = []
    i = 0
    length = len(text)
    last_significant = ""
    last_word = ""

    def emit_spaces(start, end):
        for index in range(start, end):
            out.append("\n" if text[index] == "\n" else " ")

    while i < length:
        char = text[i]
        pair = text[i:i + 2]
        if pair == "//":
            end = text.find("\n", i + 2)
            end = length if end == -1 else end
            emit_spaces(i, end)
            i = end
            continue
        if pair == "/*":
            end = text.find("*/", i + 2)
            end = length if end == -1 else end + 2
            emit_spaces(i, end)
            i = end
            continue
        if char in "'\"":
            end = _skip_string(text, i)
            content = text[i + 1:end - 1]
            if content in {"innerHTML", "outerHTML", "insertAdjacentHTML"}:
                out.append(text[i:end])
            else:
                emit_spaces(i, end)
            i = end
            last_significant = char
            last_word = ""
            continue
        if char == "`":
            end = _skip_template(text, i)
            emit_spaces(i, end)
            i = end
            last_significant = "`"
            last_word = ""
            continue
        if char == "/" and (
            last_significant == ""
            or last_significant in "([{:;,=!&|?+-*%^~<>"
            or last_word in {
                "return", "case", "throw", "typeof", "delete", "void",
                "in", "of", "new", "yield", "await",
            }
        ):
            j = i + 1
            in_class = False
            while j < length:
                if text[j] == "\\":
                    j += 2
                    continue
                if text[j] == "[":
                    in_class = True
                elif text[j] == "]":
                    in_class = False
                elif text[j] == "/" and not in_class:
                    j += 1
                    while j < length and text[j].isalpha():
                        j += 1
                    break
                elif text[j] == "\n":
                    break
                j += 1
            emit_spaces(i, j)
            i = j
            last_significant = "/"
            last_word = ""
            continue
        out.append(char)
        if not char.isspace():
            last_significant = char
            if char.isalnum() or char in "_$":
                last_word += char
            else:
                last_word = ""
        elif last_word:
            pass
        i += 1
    return "".join(out)


def _read_js_expression(text, i, stop_at_paren=False):
    start = i
    parens = brackets = braces = 0
    while i < len(text):
        char = text[i]
        pair = text[i:i + 2]
        if pair == "//":
            end = text.find("\n", i + 2)
            i = len(text) if end == -1 else end
            continue
        if pair == "/*":
            end = text.find("*/", i + 2)
            i = len(text) if end == -1 else end + 2
            continue
        if char in "'\"":
            i = _skip_string(text, i)
            continue
        if char == "`":
            i = _skip_template(text, i)
            continue
        if char in "\n\r" and parens == 0 and brackets == 0 and braces == 0:
            current = text[start:i].rstrip()
            if current:
                previous = current[-1]
                j = i + 1
                while j < len(text) and text[j].isspace():
                    j += 1
                following = text[j:j + 2]
                if previous not in "+-*/%&|?:,=([{.\\" and (
                    not following or following[0] not in "+-*/%&|?:."
                ):
                    break
        if char == "(":
            parens += 1
        elif char == ")":
            if parens == 0 and brackets == 0 and braces == 0:
                break
            parens -= 1
        elif char == "[":
            brackets += 1
        elif char == "]":
            if brackets == 0 and parens == 0 and braces == 0:
                break
            brackets -= 1
        elif char == "{":
            braces += 1
        elif char == "}":
            if braces == 0 and parens == 0 and brackets == 0:
                break
            braces -= 1
        elif char in ";," and parens == 0 and brackets == 0 and braces == 0:
            break
        i += 1
    return text[start:i], i


def _write_expressions(label, source):
    mask = _mask_js(source)
    expressions = []
    pattern = re.compile(
        r"(?:\.\s*(?:innerHTML|outerHTML)|"
        r"\[\s*['\"](?:innerHTML|outerHTML)['\"]\s*\])\s*\+?="
        r"|(?:(?<![\w$])insertAdjacentHTML|"
        r"\[\s*['\"]insertAdjacentHTML['\"]\s*\])\s*\("
    )
    for match in pattern.finditer(mask):
        token = match.group(0)
        if "insertAdjacentHTML" in token:
            i = match.end()
            while i < len(source) and source[i].isspace():
                i += 1
            _position, i = _read_js_expression(source, i)
            while i < len(source) and source[i] != ",":
                i += 1
            i += 1
            while i < len(source) and source[i].isspace():
                i += 1
            expr, _ = _read_js_expression(source, i)
            expressions.append(expr.strip())
        else:
            i = match.end()
            while i < len(source) and source[i].isspace():
                i += 1
            expr, _ = _read_js_expression(source, i)
            expressions.append(expr.strip())
    return expressions


def _strip_outer_parens(expr):
    expr = expr.strip()
    while expr.startswith("(") and expr.endswith(")"):
        depth = 0
        balanced = True
        for index, char in enumerate(expr):
            if char in "'\"`":
                if char == "`":
                    index = _skip_template(expr, index)
                else:
                    index = _skip_string(expr, index)
                continue
            if char == "(":
                depth += 1
            elif char == ")":
                depth -= 1
                if depth == 0 and index != len(expr) - 1:
                    balanced = False
                    break
        if not balanced:
            break
        expr = expr[1:-1].strip()
    return expr


def _split_top_level(expr, operators):
    parts = []
    start = 0
    i = 0
    parens = brackets = braces = 0
    while i < len(expr):
        char = expr[i]
        if char in "'\"":
            i = _skip_string(expr, i)
            continue
        if char == "`":
            i = _skip_template(expr, i)
            continue
        if char == "(":
            parens += 1
        elif char == ")":
            parens -= 1
        elif char == "[":
            brackets += 1
        elif char == "]":
            brackets -= 1
        elif char == "{":
            braces += 1
        elif char == "}":
            braces -= 1
        elif parens == 0 and brackets == 0 and braces == 0:
            matched = None
            for operator in operators:
                if expr.startswith(operator, i):
                    matched = operator
                    break
            if matched:
                parts.append(expr[start:i])
                i += len(matched)
                start = i
                continue
        i += 1
    if not parts:
        return [expr]
    parts.append(expr[start:])
    return parts


def _split_ternary(expr):
    parens = brackets = braces = 0
    question = None
    i = 0
    while i < len(expr):
        char = expr[i]
        if char in "'\"":
            i = _skip_string(expr, i)
            continue
        if char == "`":
            i = _skip_template(expr, i)
            continue
        if char == "(":
            parens += 1
        elif char == ")":
            parens -= 1
        elif char == "[":
            brackets += 1
        elif char == "]":
            brackets -= 1
        elif char == "{":
            braces += 1
        elif char == "}":
            braces -= 1
        elif parens == 0 and brackets == 0 and braces == 0:
            if char == "?" and question is None:
                if i + 1 < len(expr) and expr[i + 1] in ".?":
                    i += 2
                    continue
                question = i
            elif char == ":" and question is not None:
                return expr[question + 1:i], expr[i + 1:]
        i += 1
    return None


def _helper_body_escapes(body):
    # Every way out must be an escape: no early `return text;`.
    returned = re.findall(r"\breturn\b\s*([^;\n]*)", body)
    if not all(
        re.match(r"[A-Za-z_$][\w$]*\.innerHTML\b|String\(.*\)\.replace\(|\{", value)
        for value in returned
    ):
        return False
    dom_escape = (
        re.search(r"\.textContent\s*=", body) is not None
        and "&quot;" in body and "&#39;" in body
        and re.search(r"return\s+[A-Za-z_$][\w$]*\.innerHTML\b", body) is not None
    )
    entity_escape = all(
        token in body
        for token in ("&amp;", "&lt;", "&gt;", "&quot;", "&#39;")
    )
    return dom_escape or entity_escape


def _defined_escaping_helpers(source):
    helpers = set()
    for name in ("escapeHtml", "esc"):
        brace_patterns = (
            r"\bfunction\s+" + re.escape(name) + r"\s*\([^)]*\)\s*\{",
            r"(?m)^[ \t]*" + re.escape(name) + r"\s*\([^)]*\)\s*\{",
            r"\b(?:const|let|var)\s+" + re.escape(name)
            + r"\s*=\s*(?:async\s*)?(?:function\s*)?\([^)]*\)\s*=>\s*\{",
            r"\b(?:const|let|var)\s+" + re.escape(name)
            + r"\s*=\s*function\s*\([^)]*\)\s*\{",
        )
        found = False
        for pattern in brace_patterns:
            for match in re.finditer(pattern, source):
                open_index = source.rfind("{", match.start(), match.end())
                body = _brace_block(source, match.start(), open_index)
                if _helper_body_escapes(body):
                    found = True
        arrow_pattern = (
            r"\b(?:const|let|var)\s+" + re.escape(name)
            + r"\s*=\s*(?:async\s*)?(?:function\s*)?\([^)]*\)\s*=>\s*(?!\{)"
        )
        for match in re.finditer(arrow_pattern, source):
            end = source.find(";", match.end())
            body = source[match.end():end if end != -1 else len(source)]
            if _helper_body_escapes(body):
                found = True
        if found:
            helpers.add(name)
    return helpers


def _dynamic_tokens(expr, helpers=frozenset()):
    expr = _strip_outer_parens(expr)
    if not expr:
        return []
    if len(expr) >= 2 and expr[0] == expr[-1] and expr[0] in "'\"":
        if _skip_string(expr, 0) == len(expr):
            return []
    if expr[0] == "`":
        if _skip_template(expr, 0) == len(expr):
            tokens = []
            i = 1
            while i < len(expr) - 1:
                char = expr[i]
                if char == "`":
                    break
                if char == "\\":
                    i += 2
                    continue
                if char == "$" and i + 1 < len(expr) and expr[i + 1] == "{":
                    start = i + 2
                    end = _skip_template_expression(expr, start)
                    inner = expr[start:end - 1]
                    tokens.extend(_dynamic_tokens(inner, helpers))
                    i = end
                    continue
                i += 1
            return tokens
    if re.fullmatch(r"-?\d+(?:\.\d+)?|true|false|null|undefined", expr):
        return []
    helper = re.match(r"^(?:this\.)?(escapeHtml|esc)\s*\(", expr)
    if helper and helper.group(1) in helpers:
        depth = 0
        end = None
        i = helper.end() - 1
        while i < len(expr):
            char = expr[i]
            if char in "'\"":
                i = _skip_string(expr, i)
                continue
            if char == "`":
                i = _skip_template(expr, i)
                continue
            if char == "(":
                depth += 1
            elif char == ")":
                depth -= 1
                if depth == 0:
                    end = i + 1
                    break
            i += 1
        if end == len(expr):
            return []
    ternary = _split_ternary(expr)
    if ternary:
        return _dynamic_tokens(ternary[0], helpers) + _dynamic_tokens(
            ternary[1], helpers,
        )
    for operators in (("||", "??"), ("&&",)):
        parts = _split_top_level(expr, operators)
        if len(parts) > 1:
            tokens = []
            for part in parts:
                tokens.extend(_dynamic_tokens(part, helpers))
            return tokens
    parts = _split_top_level(expr, ("+",))
    if len(parts) > 1:
        tokens = []
        for part in parts:
            tokens.extend(_dynamic_tokens(part, helpers))
        return tokens
    normalized = re.sub(r"\s+", " ", expr).strip()
    return [normalized]


def _regex_starts(source, i):
    before = source[:i].rstrip()
    return (
        not before
        or before[-1] in "([{:;,=!&|?+-*%^~<>"
        or re.search(
            r"(?<![\w$.])(?:return|case|throw|typeof|delete|void|in|of|new|yield|await)$",
            before[-12:],
        ) is not None
    )


def _templates(source):
    """Every template literal and every ``${...}`` body, nested ones too."""
    literals = []
    bodies = []
    i = 0
    while i < len(source):
        pair = source[i:i + 2]
        if pair == "//":
            end = source.find("\n", i)
            i = len(source) if end == -1 else end
        elif pair == "/*":
            end = source.find("*/", i + 2)
            i = len(source) if end == -1 else end + 2
        elif source[i] in "'\"":
            i = _skip_string(source, i)
        elif source[i] == "/" and _regex_starts(source, i):
            i = _skip_regex(source, i)
        elif source[i] == "`":
            end = _skip_template(source, i)
            literal = source[i:end]
            literals.append(literal)
            j = 1
            while j < len(literal):
                if literal[j] == "\\":
                    j += 2
                elif literal.startswith("${", j):
                    stop = _skip_template_expression(literal, j + 2)
                    body = literal[j + 2:stop - 1]
                    inner_literals, inner_bodies = _templates(body)
                    literals.extend(inner_literals)
                    bodies.extend([body, *inner_bodies])
                    j = stop
                else:
                    j += 1
            i = end
        else:
            i += 1
    return literals, bodies


def _html_sink_tokens(label, source):
    """Unproven values in HTML writes and in templates that hold a tag.

    A helper such as renderNotes returns its HTML from a template far from the
    write, so checking the write alone would trust the helper by name.
    """
    helpers = _defined_escaping_helpers(source)
    literals, bodies = _templates(source)
    checked = [text for text in literals if re.search(r"<[a-zA-Z/]", text)]
    for code in [source, *bodies]:
        checked.extend(_write_expressions(label, code))
    tokens = []
    for expr in checked:
        for token in _dynamic_tokens(expr, helpers):
            tokens.append((label, token))
    return set(tokens)


def _unlisted_and_stale(sources, allowed):
    seen = set()
    for label, source in sources:
        seen |= _html_sink_tokens(label, source)
    return sorted(seen - set(allowed)), sorted(set(allowed) - seen)


def _sink_sources():
    sources = []
    for path in sorted(STATIC_JS.rglob("*.js")):
        label = "static/js/" + path.relative_to(STATIC_JS).as_posix()
        sources.append((label, path.read_text(encoding="utf-8")))
    for path in sorted(TEMPLATES.glob("*.html")):
        text = path.read_text(encoding="utf-8")
        label = "templates/chatbot/" + path.name
        for attrs, body in re.findall(
            r"<script\b([^>]*)>(.*?)</script\b[^>]*>", text, re.I | re.S,
        ):
            if re.search(r"\bsrc\s*=", attrs, re.I):
                continue
            sources.append((label, body))
    return sources


# Every dynamic value written through innerHTML/outerHTML/insertAdjacentHTML,
# or placed in a template literal that holds a tag, that is neither a constant literal nor wrapped by the file's escapeHtml/esc
# helper. Each reason must be true for every occurrence in that file.
SAFE_HTML_VALUES = {
    ("static/js/ai-assistant.js", "action.icon"): (
        "icon name from the hard-coded ACTIONS table in this file"
    ),
    ("static/js/ai-assistant.js", "action.label"): (
        "label from the hard-coded ACTIONS table in this file"
    ),
    ("static/js/ai-assistant.js", "fieldsHtml"): (
        "form fields built only from the hard-coded ACTIONS field definitions"
    ),
    ("static/js/ai-assistant.js", "kaziIconHtml()"): (
        "image markup built from the server-rendered static avatar URL, no message text"
    ),
    ("static/js/ai-assistant.js", "clockNow()"): (
        "browser-formatted clock time, not person, model or server text"
    ),
    ("static/js/ai-assistant.js", "status"): (
        "step status is one of the fixed literals running, thinking, success or error"
    ),
    ("static/js/ai-assistant.js", "this._getStepIcon('success')"): (
        "constant icon markup returned by _getStepIcon"
    ),
    ("static/js/ai-assistant.js", "this._getStepIcon(status)"): (
        "constant icon markup returned by _getStepIcon for a fixed status"
    ),
    ("static/js/ai-assistant.js", "window.kaziBadgeHtml()"): (
        "badge markup from chatbase.html escapes the model label and uses the static avatar URL"
    ),
    ("static/js/calendar.js", "originalHTML"): (
        "saved innerHTML of the connect or copy button, whose markup is a constant"
    ),
    ("static/js/context-panel.js", "html"): (
        "built in this file from templates whose values this guard checks"
    ),
    ("static/js/context-panel.js", "originalText"): (
        "saved innerHTML of the save button, whose markup is a constant"
    ),
    ("static/js/context-panel.js", "this._renderFewContacts(this._allContacts())"): (
        "contact names and details are escaped by this.escapeHtml; ids are server integers"
    ),
    ("static/js/context-panel.js", "this._renderContactsContent(contacts)"): (
        "contact names and details are escaped by this.escapeHtml; ids are server integers"
    ),
    ("static/js/context-panel.js", "this.renderNotes(notes)"): (
        "note content, type and priority are escaped by this.escapeHtml"
    ),
    ("static/js/context-panel.js", "this.renderReceipts([])"): (
        "the empty text, a constant"
    ),
    ("static/js/context-panel.js", "this.renderReceipts([step])"): (
        "action summary, outcome and status are escaped by this.escapeHtml"
    ),
    ("static/js/dashboard.js", "ICONS[item.kind]"): (
        "class name comes from the fixed ICONS map in this file, with a constant fallback"
    ),
    ("static/js/kazi-render.js", "clean"): (
        "output of DOMPurify.sanitize with the narrow allow-list and hooks in this file"
    ),
    ("static/js/main.js", "formatDateLabel(dateObj)"): (
        "returns Today, Yesterday or a locale date string, never message text"
    ),
    ("static/js/main.js", "icon"): (
        "image markup built from the server-rendered static avatar URL, no message text"
    ),
    ("static/js/main.js", "old"): (
        "saved innerHTML of the copy button, whose markup is a constant"
    ),
    ("static/js/main.js", "time"): (
        "clock string from Date.toLocaleTimeString inside a constant span"
    ),
    ("static/js/main.js", "window.kaziBadgeHtml"): (
        "truthiness check for the optional badge helper; only its call result is output"
    ),
    ("static/js/main.js", "window.kaziBadgeHtml(targetRoomId)"): (
        "badge markup from chatbase.html escapes the model label and uses the static avatar URL"
    ),
    ("static/js/message-actions.js", "menuId"): (
        "roomId-messageId string made of two server integers"
    ),
    ("static/js/message-actions.js", "messageId"): (
        "server message id, an integer"
    ),
    ("static/js/message-actions.js", "roomId"): (
        "current room id, an integer from the room route"
    ),
    ("static/js/notifications.js", "severityIcon(n.severity)"): (
        "class name comes from the fixed severity icon map, with a constant fallback"
    ),
    ("static/js/notifications.js", "timeAgo(n.created_at)"): (
        "computed relative time label or empty string, never notification text"
    ),
    ("templates/chatbot/chatbase.html", "avatarHtml"): (
        "model avatar markup escapes the initial and uses a fixed colour map"
    ),
    ("templates/chatbot/chatbase.html", "html"): (
        "model menu built with esc() for provider, id and label plus fixed markup helpers"
    ),
    ("static/js/ai-assistant.js", "f.default"): (
        "from the hard-coded ACTIONS field definitions"
    ),
    ("static/js/ai-assistant.js", "f.label"): (
        "from the hard-coded ACTIONS field definitions"
    ),
    ("static/js/ai-assistant.js", "f.name"): (
        "from the hard-coded ACTIONS field definitions"
    ),
    ("static/js/ai-assistant.js", "f.placeholder"): (
        "from the hard-coded ACTIONS field definitions"
    ),
    ("static/js/ai-assistant.js", "f.type"): (
        "from the hard-coded ACTIONS field definitions"
    ),
    ("static/js/ai-assistant.js", "o"): (
        "from the hard-coded ACTIONS field definitions"
    ),
    ("static/js/ai-assistant.js", "opts"): (
        "from the hard-coded ACTIONS field definitions"
    ),
    ("static/js/ai-assistant.js", "required"): (
        "from the hard-coded ACTIONS field definitions"
    ),
    ("static/js/context-panel.js", "badge"): (
        "count badge from _getSectionBadge, a number in fixed markup"
    ),
    ("static/js/context-panel.js", "c.id"): (
        "contact id, a server integer"
    ),
    ("static/js/context-panel.js", '''data.active_topics.map(t => `<span class="note-tag">${this.escapeHtml(t)}</span>`).join('')'''): (
        "topics are escaped by this.escapeHtml inside the map"
    ),
    ("static/js/context-panel.js", "globalIcon"): (
        "one of two constants"
    ),
    ("static/js/context-panel.js", "mark"): (
        "icon class from a fixed map in this file, with a constant fallback"
    ),
    ("static/js/context-panel.js", "new Date(note.created_at || Date.now()).toLocaleDateString()"): (
        "browser-formatted date"
    ),
    ("static/js/context-panel.js", "open"): (
        "true or false"
    ),
    ("static/js/context-panel.js", "word"): (
        "one of two constants"
    ),
    ("static/js/context-panel.js", "section.icon"): (
        "from the fixed section definitions in this file"
    ),
    ("static/js/context-panel.js", "section.id"): (
        "from the fixed section definitions in this file"
    ),
    ("static/js/context-panel.js", "section.label"): (
        "from the fixed section definitions in this file"
    ),
    ("static/js/context-panel.js", "this._renderContactList(contacts)"): (
        "contact names and details are escaped by this.escapeHtml; ids are server integers"
    ),
    ("static/js/context-panel.js", "className"): (
        "'context-summary-text' or 'note-content', both constants in this file"
    ),
    ("static/js/context-panel.js", "notes.length"): (
        "a number"
    ),
    ("static/js/context-panel.js", "this._contactCount()"): (
        "a number, with a plus sign when there may be more"
    ),
    ("static/js/context-panel.js", "this._renderFewContacts(contacts)"): (
        "contact names and details are escaped by this.escapeHtml; ids are server integers"
    ),
    ("static/js/context-panel.js", "this.allContacts"): (
        "true or false"
    ),
    ("static/js/context-panel.js", "this.contextData.notes_total"): (
        "a number the server counted"
    ),
    ("static/js/context-panel.js", "this.renderLong('note-content', note.content, note.id)"): (
        "the text is escaped by this.escapeHtml in renderLong"
    ),
    ("static/js/context-panel.js", "this.getNoteIcon(note.type)"): (
        "constant icon markup from a fixed map"
    ),
    ("static/js/main.js", "formattedTime"): (
        "clock string from Date.toLocaleTimeString"
    ),
}


class TextSinkGuardTests(SimpleTestCase):
    def test_every_html_write_is_constant_escaped_or_listed(self):
        unlisted, stale = _unlisted_and_stale(
            _sink_sources(), SAFE_HTML_VALUES,
        )
        self.assertEqual(unlisted, [])
        self.assertEqual(stale, [])
        for key, reason in SAFE_HTML_VALUES.items():
            self.assertTrue(str(reason).strip(), key)
        found, _ = _unlisted_and_stale([(
            "synthetic.js",
            "const row = (n) => `<b>${n.ok ? `<i>${n.type}</i>` : ''}</b>`;",
        )], {})
        self.assertEqual(found, [("synthetic.js", "n.type")])
        for before in (r"s.replace(/\"/g, '');", r"s.replace(/'/g, '');", "foo()// don't\n"):
            with self.subTest(before=before):
                found, _ = _unlisted_and_stale(
                    [("synthetic.js", before + "x = `<b title=\"x\">${payload}</b>`;")], {},
                )
                self.assertEqual(found, [("synthetic.js", "payload")])
        for source in (
            'document.getElementById("x").innerHTML = payload;',
            'const text = `${el.innerHTML = payload}`;',
            'document.getElementById("x")["innerHTML"] = payload;',
            'el.innerHTML += payload;',
            'el.outerHTML = payload;',
            "el.insertAdjacentHTML('afterbegin', payload);",
        ):
            with self.subTest(source=source):
                found, _ = _unlisted_and_stale(
                    [("synthetic.js", source)], {},
                )
                self.assertEqual(found, [("synthetic.js", "payload")])
        found, _ = _unlisted_and_stale(
            [("synthetic.js", 'el.innerHTML = escapeHtml(payload);')], {},
        )
        self.assertEqual(found, [("synthetic.js", "escapeHtml(payload)")])
        for helper in (
            "function escapeHtml(x) { return x; }",
            "function escapeHtml(x) { if (x) return x; const d = document.createElement('div'); "
            "d.textContent = x; "
            "return d.innerHTML.split('\"').join('&quot;').split(\"'\").join('&#39;'); }",
            "function escapeHtml(x) { const d = document.createElement('div'); "
            "d.textContent = x; return d.innerHTML; }",
            "function escapeHtml(x) { const d = document.createElement('div'); "
            "d.textContent = x; d.innerHTML; return x; }",
            "function escapeHtml(x) { return x.replace(/</g, '&lt;')"
            ".replace(/>/g, '&gt;'); }",
        ):
            with self.subTest(helper=helper):
                found, _ = _unlisted_and_stale(
                    [(
                        "synthetic.js",
                        helper + "\nel.innerHTML = escapeHtml(payload);",
                    )],
                    {},
                )
                self.assertEqual(found, [("synthetic.js", "escapeHtml(payload)")])
        found, stale = _unlisted_and_stale(
            [(
                "synthetic.js",
                'document.getElementById("x").innerHTML = "fixed";',
            )],
            {("synthetic.js", "oldValue"): "removed later"},
        )
        self.assertEqual(found, [])
        self.assertEqual(stale, [("synthetic.js", "oldValue")])
