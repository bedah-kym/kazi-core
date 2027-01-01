// Which other rooms Kazi also reads here: the line at the top of a person's own chat, the list in the details panel, and the window to add a room.
// The server says what is read. The list is asked for when the room opens, after every connection, when a line in the chat is about people or
// links, when the chat is opened again, and when the panel shows it.
KaziRooms.module({
    name: 'links',
    first: true, // above the messages; in the panel under Who's here
    samples: {
        presence_snapshot: { presence: [] },
        'message.created': { message: { about: 'links' } },
        ai_message_saved: { message: { about: 'links' } }, // the same line on the older stream
        shown: {},
        panel: {},
    },
    fixed: ['about', 'state', 'why', 'summary_date', 'own'],
    answers: {
        'linked/': {
            own: true,
            linked: [
                { id: 8, name: 'sam, kim', state: 'reading', why: null, notes: 5, summary_date: '2026-01-02', contacts: 1, cannot_see: ['sam'], only_you: false, reads_this: true },
                { id: 9, name: 'lee', state: 'quiet', why: 'not everyone', notes: 0, summary_date: null, contacts: 0, cannot_see: [], only_you: false, reads_this: false },
            ],
            linkable: [{ id: 10, name: 'ann' }],
        },
    },
    mount(room) {
        let latest = 0;
        let waiting = false; // for the latest answer
        let connected = false;
        let drawn = [];

        const top = room.el('p', 'also-reads');
        top.hidden = true;
        room.root.append(top);

        // These stay, and so does the card of a room that is still linked: someone may be on a button with the keyboard.
        const head = room.el('div', 'list-top');
        const title = room.el('h3', 'section-label', 'Kazi also reads');
        const number = room.el('span', 'list-count');
        const said = room.el('p', 'links-said', 'Checking which rooms Kazi reads...');
        const list = room.el('ul', 'link-cards');
        const BY_NAME = { find: 'Find a room', none: 'No room with that name.' };
        const rooms = room.longList(list, { ...BY_NAME, few: 4 });
        const add = room.el('button', 'pill-btn is-plain');
        const again = room.el('button', 'pill-btn', 'Try again');
        said.setAttribute('role', 'status');
        add.type = 'button';
        add.hidden = true;
        add.append(room.icon('plus'), 'Add');
        add.setAttribute('aria-label', 'Add: read another room');
        number.hidden = true;
        again.type = 'button';
        again.hidden = true;
        again.addEventListener('click', read);
        title.append(number);
        head.append(title, add);
        room.aside.append(head, said, rooms.find, list, rooms.none, rooms.more, again);

        const joined = (words) => (words.length < 2 ? words.join('') : `${words.slice(0, -1).join(', ')} and ${words[words.length - 1]}`);
        const count = (number, one) => number > 0 && `${number} ${one}${number === 1 ? '' : 's'}`;

        function dayOf(date) { // 2026-12-31, as the server counts days
            const [year, month, day] = date.split('-').map(Number);
            const now = new Date();
            if (year === now.getFullYear() && month === now.getMonth() + 1 && day === now.getDate()) return "today's summary";
            const name = new Date(year, month - 1, day).toLocaleDateString('en-GB', { day: 'numeric', month: 'long', ...(year !== now.getFullYear() && { year: 'numeric' }) });
            return `the summary of ${name}`;
        }

        const opened = new Map(); // what the person chose, also for a line that is made again
        let added = null; // the room that was added last: it is shown, also when the list is long
        const isQuiet = ({ state }) => state !== 'reading';

        function wordsOf(link) {
            if (link.why === 'not everyone') return `Quiet: not everyone here is in ${link.name}. It works again when they are.`;
            if (link.why === 'no space') return 'Quiet: Kazi has no space left for it. This chat and its other linked rooms fill it.';
            const held = joined([count(link.notes, 'note'), count(link.contacts, 'contact'), link.summary_date && dayOf(link.summary_date)].filter(Boolean));
            return [
                held ? `${held[0].toUpperCase()}${held.slice(1)}.` : 'Nothing to read there yet.',
                link.only_you && 'Only you are in that room.',
                link.cannot_see.length > 0 && `${joined(link.cannot_see)} cannot see this room.`,
                link.reads_this && 'In that room Kazi reads this one too.',
            ].filter(Boolean).join(' ');
        }

        // The most there is, for the line of a room that is closed.
        const shortOf = (link) => count(link.notes, 'note') || count(link.contacts, 'contact') || (link.summary_date ? 'Summary' : 'Nothing yet');

        function cardOf(id, open) {
            const card = room.el('li');
            const line = room.el('button', 'link-head');
            const name = room.el('span', 'link-name');
            const state = room.el('span');
            const inside = room.el('div', 'link-more');
            const words = room.el('p', 'link-words');
            const stop = room.el('button', 'pill-btn');
            const turn = (now) => {
                inside.hidden = !now;
                line.setAttribute('aria-expanded', now);
            };
            inside.id = `link-${room.id}-${id}`;
            line.type = 'button';
            line.setAttribute('aria-controls', inside.id);
            line.addEventListener('click', () => {
                turn(inside.hidden);
                opened.set(id, !inside.hidden);
            });
            line.append(name, ' ', state, room.icon('chevron-down'));
            turn(opened.get(id) ?? open);
            stop.type = 'button';
            stop.addEventListener('click', async () => {
                stop.disabled = true;
                const why = await ask(`linked/${id}/`, { method: 'DELETE' });
                if (room.signal.aborted) return;
                stop.disabled = false;
                if (why) room.say(why, 'error');
                else await read(add);
            });
            inside.append(words, stop);
            card.append(line, inside);
            const one = { id, row: card, fill(link) {
                const quiet = isQuiet(link);
                one.name = link.name;
                one.kept = id === added;
                card.className = quiet ? 'link-card is-quiet' : 'link-card';
                name.textContent = link.name;
                state.className = quiet ? 'state-pill' : 'list-note';
                state.textContent = quiet ? 'Quiet' : shortOf(link);
                words.textContent = wordsOf(link);
                stop.textContent = quiet ? 'Unlink' : 'Stop reading';
                stop.setAttribute('aria-label', `${stop.textContent}: ${link.name}`);
            } };
            return one;
        }

        // Why it did not work, or nothing.
        async function ask(path, options) {
            try {
                const response = await room.fetch(path, options);
                return response.ok ? '' : (await response.json()).error || 'That did not work. Try again.';
            } catch {
                return 'That did not work. Try again.';
            }
        }

        function draw(links) {
            const next = links.map((link) => {
                const one = drawn.find(({ id }) => id === link.id) || cardOf(link.id, links.length < 3); // one or two rooms: nothing to look for
                one.fill(link);
                return one;
            });
            drawn.filter((one) => !next.includes(one)).forEach(({ row }) => row.remove());
            // A card that is in its place is not touched: taken out and put back it would lose the focus.
            next.forEach(({ row }, at) => { if (list.children[at] !== row) list.insertBefore(row, list.children[at] || null); });
            drawn = next;
            const quiet = links.filter(isQuiet).length;
            rooms.show(drawn, quiet ? `${quiet} quiet` : '');
            number.hidden = links.length === quiet;
            number.textContent = number.hidden ? '' : ` ${links.length - quiet}`;
        }

        function drawTop(names) {
            const some = names.length > 3 ? names.slice(0, 2) : names;
            const words = room.el('span', '', 'Kazi also reads ');
            some.forEach((name, at) => {
                if (at) words.append(at === some.length - 1 && some === names ? ' and ' : ', ');
                words.append(room.el('strong', '', name));
            });
            if (some !== names) words.append(` and ${names.length - some.length} more`);
            top.replaceChildren(room.icon('link'), words);
            top.hidden = !names.length;
        }

        const { dialog, body } = room.dialog('links', 'Read another room');
        const about = room.el('p', 'links-about', 'Kazi also reads the notes, summaries and contacts of the room you choose, while everyone here is in it. It works both ways: there, Kazi reads this chat while everyone in that room is here.');
        const choices = room.el('ul', 'link-choices');
        const problem = room.el('p', 'links-problem');
        problem.setAttribute('role', 'alert');
        const others = room.longList(choices, BY_NAME);
        body.append(about, others.find, choices, others.none, problem);
        let opening = 0;
        dialog.addEventListener('kazi:open', () => {
            opening += 1;
            problem.textContent = '';
            others.clear();
        });
        add.setAttribute('data-dialog', dialog.id);

        function choiceOf({ id, name }) {
            const row = room.el('li');
            const choose = room.el('button', 'link-choice', name);
            choose.type = 'button';
            choose.addEventListener('click', async () => {
                const time = opening;
                choose.disabled = true;
                problem.textContent = '';
                const why = await ask('linked/', { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ target_room_id: id }) });
                if (room.signal.aborted) return;
                choose.disabled = false;
                const here = dialog.open && time === opening; // not closed, or opened again, meanwhile
                if (why && here) problem.textContent = why;
                else if (why) room.say(why, 'error');
                if (why) return;
                if (here) dialog.close();
                added = id;
                await read();
            });
            row.append(choose);
            return row;
        }

        let offered = '';
        function offer(linkable) {
            const key = JSON.stringify(linkable);
            if (key === offered) return;
            offered = key;
            const rows = linkable.length ? linkable.map((one) => ({ name: one.name, row: choiceOf(one) }))
                : [{ name: '', row: room.el('li', 'list-none', 'You have no other room that is not linked yet.') }];
            choices.replaceChildren(...rows.map(({ row }) => row));
            others.show(rows);
        }

        // `then` gets the focus when the button that had it is gone, and nothing else has it by now.
        async function read(then) {
            latest += 1;
            const mine = latest;
            waiting = true;
            let answer = null;
            try {
                const response = await room.fetch('linked/');
                if (response.ok) answer = await response.json();
            } catch { /* offline: said below */ }
            if (mine !== latest || room.signal.aborted) return;
            waiting = false;
            const onAgain = room.hasFocus(again);
            const links = rooms.inOrder(answer ? answer.linked : [], (a, b) => isQuiet(a) - isQuiet(b) || a.name.localeCompare(b.name));
            draw(links);
            drawTop(answer?.own ? links.filter((link) => !isQuiet(link)).map(({ name }) => name) : []);
            if (answer) offer(answer.linkable);
            said.textContent = !answer ? 'Could not check which rooms Kazi reads.' : links.length ? '' : 'No other room. Kazi reads only this chat.';
            add.hidden = !answer;
            again.hidden = Boolean(answer);
            if (answer && (onAgain || (then === add && room.hasFocus()))) add.focus();
        }

        const changed = ({ message }) => (['people', 'links'].includes(message.about) ? read() : undefined);
        // Several of these come together when a chat opens. A connection that is back may have missed news, so then it always asks.
        const look = () => (waiting ? undefined : read());
        room.on('presence_snapshot', () => {
            const back = connected;
            connected = true;
            return back ? read() : look();
        });
        room.on('message.created', changed);
        room.on('ai_message_saved', changed);
        room.on('shown', look); // the chat is on screen again
        room.on('panel', look); // the details panel shows it, or was loaded again
        return read();
    },
});
