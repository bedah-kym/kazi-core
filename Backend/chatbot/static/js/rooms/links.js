// Which other rooms Kazi also reads here: the line at the top of a person's own chat, the cards in the details panel, and the window to add a room.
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
        const title = room.el('h3', 'section-label', 'Kazi also reads');
        const said = room.el('p', 'links-said', 'Checking which rooms Kazi reads...');
        const list = room.el('ul', 'link-cards');
        const add = room.el('button', 'pill-btn is-plain');
        const again = room.el('button', 'pill-btn', 'Try again');
        said.setAttribute('role', 'status');
        add.type = 'button';
        add.hidden = true;
        add.append(room.icon('plus'), 'Read another room');
        again.type = 'button';
        again.hidden = true;
        again.addEventListener('click', read);
        room.aside.append(title, said, list, add, again);

        const joined = (words) => (words.length < 2 ? words.join('') : `${words.slice(0, -1).join(', ')} and ${words[words.length - 1]}`);
        const count = (number, one) => number > 0 && `${number} ${one}${number === 1 ? '' : 's'}`;

        function dayOf(date) { // 2026-12-31, as the server counts days
            const [year, month, day] = date.split('-').map(Number);
            const now = new Date();
            if (year === now.getFullYear() && month === now.getMonth() + 1 && day === now.getDate()) return "today's summary";
            const name = new Date(year, month - 1, day).toLocaleDateString('en-GB', { day: 'numeric', month: 'long', ...(year !== now.getFullYear() && { year: 'numeric' }) });
            return `the summary of ${name}`;
        }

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

        function cardOf(id) {
            const card = room.el('li');
            const head = room.el('div', 'link-head');
            const name = room.el('span', 'link-name');
            const state = room.el('span');
            const words = room.el('p', 'link-words');
            const stop = room.el('button', 'pill-btn');
            head.append(room.icon('link'), name, state);
            stop.type = 'button';
            stop.addEventListener('click', async () => {
                stop.disabled = true;
                const why = await ask(`linked/${id}/`, { method: 'DELETE' });
                if (room.signal.aborted) return;
                stop.disabled = false;
                if (why) room.say(why, 'error');
                else await read(add);
            });
            card.append(head, words, stop);
            return { id, card, fill(link) {
                const quiet = link.state !== 'reading';
                card.className = quiet ? 'link-card is-quiet' : 'link-card';
                name.textContent = link.name;
                state.className = quiet ? 'state-pill' : 'state-pill is-done';
                state.textContent = quiet ? 'Quiet' : 'Reading';
                words.textContent = wordsOf(link);
                stop.textContent = quiet ? 'Unlink' : 'Stop reading';
                stop.setAttribute('aria-label', `${stop.textContent}: ${link.name}`);
            } };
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
                const one = drawn.find(({ id }) => id === link.id) || cardOf(link.id);
                one.fill(link);
                return one;
            });
            drawn.filter((one) => !next.includes(one)).forEach(({ card }) => card.remove());
            // A card that is in its place is not touched: taken out and put back it would lose the focus.
            next.forEach(({ card }, at) => { if (list.children[at] !== card) list.insertBefore(card, list.children[at] || null); });
            drawn = next;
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
        body.append(about, choices, problem);
        dialog.addEventListener('kazi:open', () => { problem.textContent = ''; });
        add.setAttribute('data-dialog', dialog.id);

        function choiceOf({ id, name }) {
            const row = room.el('li');
            const choose = room.el('button', 'link-choice', name);
            choose.type = 'button';
            choose.addEventListener('click', async () => {
                choose.disabled = true;
                problem.textContent = '';
                const why = await ask('linked/', { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ target_room_id: id }) });
                if (room.signal.aborted) return;
                choose.disabled = false;
                if (why && !dialog.open) room.say(why, 'error');
                problem.textContent = why;
                if (why) return;
                if (dialog.open) dialog.close();
                await read();
            });
            row.append(choose);
            return row;
        }

        let offered = '';
        function offer(rooms) {
            const key = JSON.stringify(rooms);
            if (key === offered) return;
            offered = key;
            choices.replaceChildren(...(rooms.length ? rooms.map(choiceOf) : [room.el('li', 'links-none', 'You have no other room that is not linked yet.')]));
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
            const onAgain = document.activeElement === again;
            const links = answer ? answer.linked : [];
            draw(links);
            drawTop(answer?.own ? links.filter(({ state }) => state === 'reading').map(({ name }) => name) : []);
            if (answer) offer(answer.linkable);
            said.textContent = !answer ? 'Could not check which rooms Kazi reads.' : links.length ? '' : 'No other room. Kazi reads only this chat.';
            add.hidden = !answer;
            again.hidden = Boolean(answer);
            if (answer && (onAgain || (then === add && document.activeElement === document.body))) add.focus();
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
