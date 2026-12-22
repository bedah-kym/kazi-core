// Gives each kind of content in a message its own look. Runs on the cleaned DOM, after the sanitizer has
// dropped every class the message text could bring, so only this file can mark a block as a callout or a file.
(function (global) {
    'use strict';

    var LANGUAGES = {
        js: 'JavaScript', javascript: 'JavaScript', jsx: 'JSX', ts: 'TypeScript', typescript: 'TypeScript', tsx: 'TSX',
        py: 'Python', python: 'Python', rb: 'Ruby', rs: 'Rust', go: 'Go', java: 'Java', kt: 'Kotlin', cs: 'C#', c: 'C',
        cpp: 'C++', csharp: 'C#', php: 'PHP', sql: 'SQL', json: 'JSON', yaml: 'YAML', yml: 'YAML', toml: 'TOML', xml: 'XML',
        html: 'HTML', css: 'CSS', md: 'Markdown', markdown: 'Markdown', dockerfile: 'Dockerfile', csv: 'CSV'
    };
    var SHELLS = ['bash', 'sh', 'shell', 'zsh', 'console', 'terminal', 'powershell', 'ps1', 'cmd', 'bat'];
    var UNCOLOURED = ['terminal', 'powershell', 'ps1', 'cmd', 'bat'];
    var OUTPUTS = { output: 'Output', log: 'Log', logs: 'Log' };
    var PLAIN = ['text', 'txt', 'plaintext']; // approval questions quote a tool's input this way: leave it as it is
    var CALLOUTS = {
        note: ['note', 'info'], info: ['note', 'info'], tip: ['tip', 'lightbulb'], success: ['tip', 'check'],
        important: ['warn', 'circle-alert'], warning: ['warn', 'triangle-alert'], 'heads up': ['warn', 'triangle-alert'],
        caution: ['danger', 'triangle-alert'], error: ['danger', 'circle-alert']
    };
    var MARKER = /^\s*\[!(note|tip|important|warning|caution)\][^\S\n]*\n?/i;
    var CALM = /^\s*(?:\u2139|\u2705|\ud83d\udca1|\ud83d\udcdd)\ufe0f?\s*$/;
    var ALARM = /^\s*(?:\u26a0|\u274c|\ud83d\udea8)\ufe0f?\s*$/;
    var NUMBER = /^[-+\u2212]?(?:[$\u20ac\u00a3]|[A-Z]{3} )?\d[\d,.\u00a0 ]*(?:%|[a-z]{1,3})?$/i;
    var ONLY_EMOJI = /^\s*(?:(?:\p{Regional_Indicator}{2}|(?:\p{Emoji_Presentation}|\p{Extended_Pictographic}\ufe0f)(?:\p{Emoji_Modifier}|\ufe0f|\u200d\p{Extended_Pictographic})*)\s*){1,3}$/u;

    function make(tag, className, text) {
        var el = global.document.createElement(tag);
        if (className) el.className = className;
        if (text) el.textContent = text;
        return el;
    }

    function icon(name) {
        var SVG = 'http://www.w3.org/2000/svg';
        var svg = global.document.createElementNS(SVG, 'svg');
        svg.setAttribute('class', 'icon');
        svg.setAttribute('aria-hidden', 'true');
        var use = global.document.createElementNS(SVG, 'use');
        use.setAttribute('href', (global.KAZI_ICONS_URL || '') + '#' + name);
        svg.appendChild(use);
        return svg;
    }

    function all(container, tag) {
        return Array.prototype.slice.call(container.getElementsByTagName(tag));
    }

    function isTag(node, tag) {
        return Boolean(node) && node.nodeType === 1 && node.tagName === tag;
    }

    function codeBlocks(container) {
        all(container, 'pre').forEach(function (pre) {
            var code = pre.firstChild;
            if (!isTag(code, 'CODE')) return;
            var match = /^language-([\w+#-]+)$/.exec(code.className || '');
            if (!match) return;
            var name = match[1].toLowerCase();
            if (PLAIN.indexOf(name) !== -1) return;
            if (name === 'c++' || name === 'c#') {
                name = name === 'c#' ? 'csharp' : 'cpp';
                code.className = 'language-' + name;
            }
            var shell = SHELLS.indexOf(name) !== -1;
            var output = Object.prototype.hasOwnProperty.call(OUTPUTS, name);
            var label = Object.prototype.hasOwnProperty.call(LANGUAGES, name) ? LANGUAGES[name] : 'Code';
            pre.dataset.kind = shell ? 'shell' : output ? 'output' : (name === 'diff' || name === 'patch') ? 'diff' : 'code';
            pre.dataset.label = shell ? 'Terminal' : output ? OUTPUTS[name] : pre.dataset.kind === 'diff' ? 'Changes' : label;
            // Names our copy of the highlighter doesn't know.
            if (output || UNCOLOURED.indexOf(name) !== -1) code.className = 'language-plaintext';
        });
    }

    function callout(block, word, title) {
        var kind = CALLOUTS[word];
        var box = make('div', 'callout callout-' + kind[0]);
        var body = make('div', 'callout-body');
        block.parentNode.replaceChild(box, block);
        box.appendChild(icon(kind[1]));
        body.appendChild(make('div', 'callout-title', title));
        if (isTag(block, 'BLOCKQUOTE')) {
            while (block.firstChild) body.appendChild(block.firstChild);
        } else {
            body.appendChild(block);
        }
        box.appendChild(body);
    }

    // "> [!WARNING]" as GitHub writes it.
    function markedCallout(quote) {
        var first = Array.prototype.filter.call(quote.childNodes, function (n) { return n.nodeType === 1; })[0];
        var text = first && first.firstChild;
        var match = text && text.nodeType === 3 && MARKER.exec(text.textContent);
        if (!isTag(first, 'P') || !match) return false;
        text.textContent = text.textContent.slice(match[0].length);
        if (!text.textContent) first.removeChild(text);
        if (isTag(first.firstChild, 'BR')) first.removeChild(first.firstChild);
        if (!first.textContent.trim() && !all(first, 'img').length) quote.removeChild(first);
        var word = match[1].toLowerCase();
        callout(quote, word, word.charAt(0).toUpperCase() + word.slice(1));
        return true;
    }

    // "**Warning:** the rest", as models usually write it.
    function labelledCallout(p, block) {
        var lead = p.firstChild;
        var emoji = lead && lead.nodeType === 3 && (CALM.test(lead.textContent) || ALARM.test(lead.textContent)) ? lead : null;
        var strong = emoji ? emoji.nextSibling : lead;
        if (!isTag(strong, 'STRONG')) return;
        var match = /^([a-z ]+?)\s*(:?)$/i.exec(strong.textContent.trim());
        var word = match && match[1].toLowerCase();
        var next = strong.nextSibling;
        var colonAfter = !(match && match[2]) && next && next.nodeType === 3 && /^\s*:/.test(next.textContent);
        if (!word || !Object.prototype.hasOwnProperty.call(CALLOUTS, word) || !(match[2] || colonAfter)) return;
        if (!next || !p.textContent.replace(/^[^:]*:/, '').trim()) return; // only a label, its text is elsewhere
        var alarming = /warn|danger/.test(CALLOUTS[word][0]);
        if (emoji && ALARM.test(emoji.textContent) !== alarming) return; // a cross before "Success" means it failed
        for (var node = next; node; node = node.nextSibling) {
            if (isTag(node, 'BR') && node !== next && isTag(node.nextSibling, 'STRONG')) return; // a list of labels
        }
        if (emoji) p.removeChild(emoji);
        p.removeChild(strong);
        if (next.nodeType === 3) next.textContent = next.textContent.replace(colonAfter ? /^\s*:\s*/ : /^\s+/, '');
        if (next.nodeType === 3 && !next.textContent) p.removeChild(next);
        if (isTag(p.firstChild, 'BR')) p.removeChild(p.firstChild);
        callout(block, word, match[1]);
    }

    function callouts(container) {
        Array.prototype.slice.call(container.childNodes).forEach(function (block) {
            if (isTag(block, 'BLOCKQUOTE')) {
                if (markedCallout(block)) return;
                var inside = Array.prototype.filter.call(block.childNodes, function (n) { return n.nodeType === 1; })[0];
                if (isTag(inside, 'P')) labelledCallout(inside, block);
            } else if (isTag(block, 'P')) {
                labelledCallout(block, block);
            }
        });
    }

    function tables(container) {
        all(container, 'table').forEach(function (table) {
            var rows = all(table, 'tr').map(function (row) {
                return Array.prototype.filter.call(row.childNodes, function (n) { return n.nodeType === 1; });
            });
            (rows[0] || []).forEach(function (_cell, column) {
                var cells = rows.slice(1).map(function (row) { return row[column]; }).filter(Boolean);
                var filled = cells.filter(function (cell) { return cell.textContent.trim(); });
                if (!filled.length || !filled.every(function (cell) { return NUMBER.test(cell.textContent.trim()); })) return;
                cells.concat(rows[0][column]).forEach(function (cell) { cell.classList.add('num'); });
            });
        });
    }

    // The renderer writes "- [x]" as a ticked or empty box character.
    function tasks(container) {
        all(container, 'li').forEach(function (li) {
            var holder = isTag(li.firstChild, 'P') ? li.firstChild : li;
            var text = holder.firstChild;
            var match = text && text.nodeType === 3 && /^\s*([\u2610\u2611])\s*/.exec(text.textContent);
            if (!match) return;
            var done = match[1] === '\u2611';
            text.textContent = text.textContent.slice(match[0].length);
            var box = make('b', 'task-box');
            box.setAttribute('role', 'img');
            box.setAttribute('aria-label', done ? 'Done' : 'To do');
            box.appendChild(make('i', 'task-mark', match[1] + ' ')); // unseen, so a copied list keeps its ticks
            if (done) box.appendChild(icon('check'));
            li.classList.add('task');
            if (done) li.classList.add('is-done');
            holder.insertBefore(box, text);
        });
    }

    function siteOf(address) {
        try {
            return new URL(address).hostname.replace(/^www\./, '');
        } catch (error) {
            return '';
        }
    }

    function extension(name) {
        var match = /\.([a-z0-9]{1,8})$/i.exec(name.trim());
        return match ? match[1].toLowerCase() : '';
    }

    function isAlone(a) {
        var around = a.parentNode.childNodes;
        return around.length < 6 && Array.prototype.every.call(around, function (node) {
            return node === a || !/[^\s.,;:!?]/.test(node.textContent);
        });
    }

    function links(container, isUpload) {
        all(container, 'a').forEach(function (a) {
            var href = a.getAttribute('href') || '';
            var words = a.textContent.trim();
            // Named as the file it is, so a chip can't be labelled like one of our buttons.
            if (isUpload && isUpload(href)) {
                if (!extension(words) || extension(words) !== extension(href.split(/[?#]/)[0])) return;
                var name = make('span', 'file-name');
                while (a.firstChild) name.appendChild(a.firstChild);
                a.classList.add('file-chip');
                a.appendChild(icon('file-text'));
                a.appendChild(name);
                return;
            }
            var site = /^https?:/i.test(href) ? siteOf(href) : '';
            if (!site) return;
            var named = /^(?:https?:\/\/)?(?:[\w-]+\.)+[a-z]{2,}(?:[/:?#]|$)/i.test(words)
                ? siteOf(/^https?:/i.test(words) ? words : 'https://' + words) : '';
            // Always when the words name another site; otherwise only where there is room for it.
            if (named ? named !== site : isAlone(a)) a.dataset.host = site;
        });
    }

    function dress(container, isUpload) {
        codeBlocks(container);
        callouts(container);
        tables(container);
        tasks(container);
        links(container, isUpload);
        var only = container.firstChild;
        var words = container.textContent.trim();
        // The length first: on a long run of skin tones the pattern alone would freeze the page.
        if (isTag(only, 'P') && words.length <= 100 && ONLY_EMOJI.test(words)) only.classList.add('only-emoji');
    }

    global.KaziFormat = { dress: dress };
})(window);
