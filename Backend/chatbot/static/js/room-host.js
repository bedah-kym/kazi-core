// The parts of a chat. Each part is a file in js/rooms/ holding one KaziRooms.module({ name, samples, mount(room) {} }).
// It is mounted once per room and gets that room, not the one on screen. Work that ends after another chat was opened
// still draws, sends and speaks in its own room, and stops when the server closes that room for this person (4001 and
// 4003; not while the line is down). `samples` are frames that make the part do something:
// chatbot/test_room_modules.py plays them in two rooms, with the room's own mark in every text. Name in `fixed` the
// fields that choose what the part does ({ status: 'ready' } -> fixed: ['status']): those stay as they are. `answers`
// are what the server says there to room.fetch, by path. With `first` its place in the chat is above
// the messages, not under them, and in the details panel it is under the other parts.
(function () {
    'use strict';

    const modules = [];
    const rooms = new Map(); // room id -> the open room, until access to it ends
    let onScreen = null;

    function mount(room, module) {
        const { signal } = room.ending;
        const root = document.createElement('div');
        root.className = `room-part part-${module.name}`;
        if (module.first) room.view.prepend(root);
        else room.view.append(root);
        const aside = document.createElement('div');
        aside.className = `room-part part-${module.name}`;
        if (module.first) room.aside.append(aside);
        else room.aside.prepend(aside);
        room.asides.set(module.name, aside);
        room.roots.push(root, aside);
        // One part that fails must not stop the others, or the frame it was told about.
        const run = (fn) => async (...args) => {
            if (signal.aborted) return;
            try { await fn(...args); } catch (error) { if (!signal.aborted) console.error(`Chat part ${module.name}:`, error); }
        };
        run(module.mount)(Object.freeze({
            id: room.id,
            me: window.usernameGlobal,
            root,
            aside, // its place in the details panel
            signal,
            el(tag, className = '', text = '') {
                const el = document.createElement(tag);
                el.className = className;
                el.textContent = text;
                return el;
            },
            icon: (name) => window.KaziOverlay.icon(name),
            // Whether the keyboard is on this element; with none given, whether it is on nothing at all.
            hasFocus: (el = document.body) => document.activeElement === el,
            // A list that may get long: the first few rows, "Show all", and a field to find a row by its name.
            // Put `find`, `none` and `more` around it, and tell `show` what is in it: [{ name, row }], and what to say beside "Show all".
            // Without `few` every row is always there, and only the field comes with a long one. A row with `kept` stays in sight.
            longList(list, { find: label, none: nothing, few = 0 }) {
                const MANY = 5; // up to here all rows are shown
                const find = this.el('label', 'search-field');
                const input = this.el('input');
                const none = this.el('p', 'list-none', nothing);
                const more = this.el('button', 'text-btn list-more');
                const inUse = () => list.contains(document.activeElement);
                let rows = [];
                let beside = '';
                let all = !few;
                const arrange = () => {
                    const long = rows.length > MANY;
                    const words = long && all ? input.value.trim().toLowerCase() : '';
                    rows.forEach(({ name, row, kept }, at) => { row.hidden = !(name.toLowerCase().includes(words) && (!long || all || at < few || kept)); });
                    find.hidden = !(long && all);
                    list.hidden = rows.every(({ row }) => row.hidden);
                    none.hidden = !words || !list.hidden;
                    more.hidden = !long || !few;
                    more.textContent = all ? 'Show fewer' : `Show all ${rows.length}`;
                    more.setAttribute('aria-label', [more.textContent, !all && beside].filter(Boolean).join(', '));
                    if (!all && beside) more.append(' ', this.el('span', 'list-note', beside));
                    more.setAttribute('aria-expanded', all);
                };
                const clear = () => {
                    input.value = '';
                    arrange();
                };
                input.type = 'search';
                input.autocomplete = 'off';
                input.placeholder = label;
                input.setAttribute('aria-label', label);
                input.addEventListener('input', arrange);
                find.append(this.icon('search'), input);
                none.setAttribute('role', 'status');
                more.type = 'button';
                more.addEventListener('click', () => {
                    all = !all;
                    clear();
                });
                arrange();
                // Nobody moves while someone is in the list: a menu may be open, and a row that is moved loses the keyboard.
                const inOrder = (found, order) => {
                    const place = ({ id }) => { const at = rows.findIndex((one) => one.id === id); return at < 0 ? rows.length : at; };
                    return found.sort(inUse() ? (a, b) => place(a) - place(b) : order);
                };
                return { find, none, more, clear, inOrder, show(next, note = '') {
                    rows = next;
                    beside = note;
                    arrange();
                } };
            },
            on(type, fn) {
                if (!room.heard.has(type)) room.heard.set(type, []);
                room.heard.get(type).push(run(fn));
            },
            // False when it did not go out.
            send(frame) { return !signal.aborted && room.send({ ...frame, chatid: room.id }); },
            // How the room shows on the page: what people_api.py says about it.
            face(shown) { if (!signal.aborted) room.face(shown); },
            // `path` is inside this room's own address: 'documents/quota/'.
            async fetch(path, options = {}) {
                const inside = new URL(`/chatbot/api/rooms/${room.id}/`, window.location.origin).href;
                const url = new URL(path, inside).href;
                if (!url.startsWith(inside)) throw new Error(`room.fetch takes a path inside this room, not ${path}`);
                const headers = new Headers(options.headers);
                headers.set('X-CSRFToken', getCookie('csrftoken'));
                return fetch(url, { ...options, headers, signal });
            },
            // A window of this room. A button opens it with data-dialog = its id; it hears `kazi:open`.
            dialog: (name, title) => window.KaziOverlay.make(`${name}-${room.id}`, title, 'is-sheet', root),
            // This person leaves, and the page goes on to their other chats. The server may close the room before it answers.
            async leave() {
                room.leaving += 1; // the window can be opened, and sent, again before the first answer
                try {
                    const response = await this.fetch('leave/', { method: 'POST' });
                    if (response.ok) room.left(onScreen === room.id);
                    return response;
                } finally {
                    if (!signal.aborted) room.leaving -= 1;
                }
            },
            // Gives back a function that calls it off.
            after(ms, fn) {
                const timer = setTimeout(run(fn), ms);
                return () => clearTimeout(timer);
            },
            // A notice; it names the chat when that is not the one on screen.
            say(text, kind) {
                if (!signal.aborted) window.messageActions?.showToast(onScreen === room.id ? text : `${room.name()}: ${text}`, kind);
            },
        }));
    }

    window.KaziRooms = {
        module(module) {
            if (modules.some((other) => other.name === module.name)) throw new Error(`Two chat parts are called ${module.name}`);
            modules.push(module);
            rooms.forEach((room) => mount(room, module));
        },
        // `page` is what main.js lends the room: { view, name(), send(frame), face(shown), left(shownNow), ended() }.
        open(id, page) {
            if (rooms.has(String(id))) return;
            const room = { ...page, id: String(id), aside: document.createElement('div'), asides: new Map(), ending: new AbortController(), heard: new Map(), roots: [], leaving: 0 };
            rooms.set(room.id, room);
            modules.forEach((module) => mount(room, module));
        },
        show(id) { onScreen = String(id); },
        // This room's place in the details panel, for context-panel.js to show. With the name of a part only that part's, for a second tab:
        // it is the same element, and goes back when the whole place is asked for.
        aside(id, part) {
            const room = rooms.get(String(id));
            if (!room || part) return room?.asides.get(part) || null;
            room.asides.forEach((aside) => { if (aside.parentElement !== room.aside) room.aside.append(aside); });
            return room.aside;
        },
        hear(id, type, frame) { rooms.get(String(id))?.heard.get(type)?.forEach((fn) => fn(frame)); },
        close(id) {
            const room = rooms.get(String(id));
            if (!room) return;
            rooms.delete(room.id);
            room.ending.abort();
            // A window that is taken away while it is open would keep the keys.
            room.roots.forEach((root) => root.querySelectorAll('dialog').forEach((dialog) => { if (dialog.open) dialog.close(); }));
            room.roots.forEach((root) => root.remove());
            room.ended?.();
            if (room.leaving) room.left(onScreen === room.id);
        },
    };
})();
