"""FE-3: untrusted text renders as text on the chat page, never as HTML."""
from __future__ import annotations

import json
import os
import re
import shutil
import unittest
from pathlib import Path

from django.test import SimpleTestCase

from tests.turn_store_node import run_node

HERE = Path(__file__).resolve().parent
STATIC_JS = HERE / "static" / "js"
TEMPLATES = HERE / "templates" / "chatbot"
MAIN_JS = STATIC_JS / "main.js"
SEARCH_JS = STATIC_JS / "search.js"
MESSAGE_ACTIONS_JS = STATIC_JS / "message-actions.js"
CHATBASE = TEMPLATES / "chatbase.html"

PAYLOAD = "<img src=x onerror=boom()>"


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


def _brace_block(text, start, open_index):
    depth = 0
    i = open_index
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
                return text[start:i + 1]
        i += 1
    raise AssertionError("unterminated brace block in source")


def _extract_function(source, name):
    match = re.search(r"\bfunction\s+" + re.escape(name) + r"\s*\(", source)
    if not match:
        raise AssertionError(f"function {name} not found")
    open_index = source.index("{", match.end())
    return _brace_block(source, match.start(), open_index)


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
        r"<script\b([^>]*)>(.*?)</script>", template, re.I | re.S,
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

Object.defineProperty(FakeElement.prototype, 'innerHTML', {
    get() { return this._innerHTML; },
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
        bootstrap: { Modal: { getInstance() { return null; } } },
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
        const timeEl = doc.createElement('span');
        timeEl.className = 'time-label';
        timeEl.textContent = '12:00:00';
        li.appendChild(timeEl);
        const sandbox = makeSandbox(doc, { currentRoomId: null });
        evaluateSource(sandbox, input.source, 'search.js');
        sandbox.window.chatSearch.performSearch();
        const afterSearch = {
            text: messageEl.textContent,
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
    wrapper.setAttribute('data-message-id', input.message_id || 'm1');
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
    const found = doc.querySelector(
        '[data-message-id="' + (input.message_id || 'm1') + '"] .voice-transcript'
    );
    if (found && input.update !== undefined) {
        found.textContent = input.update;
        found.style.display = 'block';
    }
    return {
        writes: doc._writes.map(function (w) { return w.value; }),
        text: text,
        display: display,
        found: !!found,
        updatedText: found ? found.textContent : null,
        tags: allTags(doc),
        bubble: !!container.querySelector('.voice-bubble'),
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

async function main() {
    if (input.mode === 'search') out.result = await runSearch();
    else if (input.mode === 'voice') out.result = runVoice();
    else if (input.mode === 'invite') out.result = await runInvite();
    else if (input.mode === 'toast') out.result = runToast();
    else if (input.mode === 'upload') out.result = runUpload();
    else if (input.mode === 'image') out.result = runImage();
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

    def test_voice_transcript_renders_as_text_and_stays_findable(self):
        source = _extract_function(MAIN_JS.read_text(encoding="utf-8"), "renderVoiceBubble")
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
                self.assertTrue(result["bubble"])
                self.assertEqual(result["text"], expected)
                self.assertTrue(result["found"])
                self.assertEqual(result["updatedText"], case.get("update", expected))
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
        source = _extract_function(MAIN_JS.read_text(encoding="utf-8"), "initFileHandlers")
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
    pattern = re.compile(r"\.(?:innerHTML|outerHTML)[ \t]*=|(?<![\w$])insertAdjacentHTML[ \t]*\(")
    for match in pattern.finditer(mask):
        token = match.group(0)
        if token.startswith("."):
            i = match.end()
            while i < len(source) and source[i].isspace():
                i += 1
            expr, _ = _read_js_expression(source, i)
            expressions.append(expr.strip())
        else:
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


def _dynamic_tokens(expr):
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
                    tokens.extend(_dynamic_tokens(inner))
                    i = end
                    continue
                i += 1
            return tokens
    if re.fullmatch(r"-?\d+(?:\.\d+)?|true|false|null|undefined", expr):
        return []
    helper = re.match(r"^(?:this\.)?(?:escapeHtml|esc)\s*\(", expr)
    if helper:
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
        return _dynamic_tokens(ternary[0]) + _dynamic_tokens(ternary[1])
    for operators in (("||", "??"), ("&&",)):
        parts = _split_top_level(expr, operators)
        if len(parts) > 1:
            tokens = []
            for part in parts:
                tokens.extend(_dynamic_tokens(part))
            return tokens
    parts = _split_top_level(expr, ("+",))
    if len(parts) > 1:
        tokens = []
        for part in parts:
            tokens.extend(_dynamic_tokens(part))
        return tokens
    normalized = re.sub(r"\s+", " ", expr).strip()
    return [normalized]


def _html_sink_tokens(label, source):
    tokens = []
    for expr in _write_expressions(label, source):
        for token in _dynamic_tokens(expr):
            tokens.append((label, token))
    return set(tokens)


def _sink_sources():
    sources = []
    for path in sorted(STATIC_JS.glob("*.js")):
        label = "static/js/" + path.name
        sources.append((label, path.read_text(encoding="utf-8")))
    for path in sorted(TEMPLATES.glob("*.html")):
        text = path.read_text(encoding="utf-8")
        label = "templates/chatbot/" + path.name
        for attrs, body in re.findall(r"<script\b([^>]*)>(.*?)</script>", text, re.I | re.S):
            if re.search(r"\bsrc\s*=", attrs, re.I):
                continue
            sources.append((label, body))
    return sources


# Every dynamic value written through innerHTML/outerHTML/insertAdjacentHTML
# that is neither a constant literal nor wrapped by the file's escapeHtml/esc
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
    ("static/js/ai-assistant.js", "new Date().toLocaleTimeString()"): (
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
    ("static/js/calendar.js", "event.duration"): (
        "event duration in minutes from the calendar API, shown inside literal text"
    ),
    ("static/js/calendar.js", "originalHTML"): (
        "saved innerHTML of the connect or copy button, whose markup is a constant"
    ),
    ("static/js/context-panel.js", "html"): (
        "section shell built only from fixed section definitions and numeric counts"
    ),
    ("static/js/context-panel.js", "originalText"): (
        "saved innerHTML of the save button, whose markup is a constant"
    ),
    ("static/js/context-panel.js", "this._renderContactList(data.contacts || [])"): (
        "contact names and details are escaped by this.escapeHtml; ids are server integers"
    ),
    ("static/js/context-panel.js", "this._renderContactsContent(contacts)"): (
        "contact names and details are escaped by this.escapeHtml; ids are server integers"
    ),
    ("static/js/context-panel.js", "this._renderLinkedRoomsContent(data)"): (
        "room names are escaped by this.escapeHtml; ids are server integers"
    ),
    ("static/js/context-panel.js", "this.renderNotes(notes)"): (
        "note content is escaped by this.escapeHtml; type and priority are model choice values"
    ),
    ("static/js/context-panel.js", "this.renderReceipts(receipts)"): (
        "receipt summary is escaped by this.escapeHtml; status is a model choice value"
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
    ("static/js/main.js", "window.kaziBadgeHtml()"): (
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
}


class TextSinkGuardTests(SimpleTestCase):
    def test_every_html_write_is_constant_escaped_or_listed(self):
        seen = set()
        for label, source in _sink_sources():
            seen |= _html_sink_tokens(label, source)
        allowed = set(SAFE_HTML_VALUES)
        self.assertEqual(sorted(seen - allowed), [])
        self.assertEqual(sorted(allowed - seen), [])
        for key, reason in SAFE_HTML_VALUES.items():
            self.assertTrue(str(reason).strip(), key)
        synthetic_new = _html_sink_tokens(
            "synthetic.js", 'document.getElementById("x").innerHTML = payload;',
        )
        self.assertEqual(synthetic_new, {("synthetic.js", "payload")})
        self.assertIn(("synthetic.js", "payload"), synthetic_new - allowed)
        self.assertIn(
            ("synthetic.js", "payload"),
            _html_sink_tokens("synthetic.js", "el.outerHTML = payload;"),
        )
        self.assertIn(
            ("synthetic.js", "payload"),
            _html_sink_tokens(
                "synthetic.js",
                "el.insertAdjacentHTML('afterbegin', payload);",
            ),
        )
        stale = {("synthetic.js", "oldValue"): "removed later"}
        synthetic_const = _html_sink_tokens(
            "synthetic.js", 'document.getElementById("x").innerHTML = "fixed";',
        )
        self.assertIn(("synthetic.js", "oldValue"), set(stale) - synthetic_const)
