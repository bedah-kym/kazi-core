// Who is in the room: the Who's here tab, the windows to leave and to remove someone, and the name and picture the room has on the page. The server's list is read
// when the room opens, again after every connection, and when a line in the chat says that someone came or went.
KaziRooms.module({
    name: 'people',
    samples: {
        presence_snapshot: { presence: [{ user: 'sam', status: 'online' }, { user: 'kim', status: 'offline' }] },
        presence: { user: 'kim', status: 'online' },
        'message.created': { message: { about: 'people' } },
        ai_message_saved: { message: { about: 'people' } }, // the same line on the older stream
    },
    fixed: ['status', 'about', 'owner', 'you'],
    answers: {
        'people/': {
            people: [{ id: 1, name: 'sam', initials: 'S', avatar: '', owner: true, you: true }, { id: 2, name: 'kim', initials: 'K', avatar: '', owner: false, you: false }],
            room: { name: 'sam, kim', can_leave: true },
        },
        'people/?leaving=1': { leaving: { working: true, approvals: 1, next_owner: 'kim' } },
        'people/?leaving=2': { leaving: { working: true, approvals: 1, next_owner: null } },
    },
    mount(room) {
        const online = new Set();
        let people = null;
        let latest = 0;
        let drawn = [];
        let chosen = null; // who the owner is about to remove

        // These stay, and only the rows are drawn again: someone may be on a button with the keyboard.
        const head = room.el('div', 'list-top');
        const title = room.el('h3', 'section-label', 'People');
        const said = room.el('p', 'people-said', 'Checking who is here...');
        const list = room.el('ul', 'people-rows');
        const add = room.el('button', 'pill-btn is-plain');
        const again = room.el('button', 'pill-btn', 'Try again');
        const number = room.el('span', 'list-count');
        const everyone = room.longList(list, { find: 'Find someone', none: 'Nobody with that name.', few: 4 });
        const leave = room.el('button', 'pill-btn is-danger', 'Leave room');
        said.setAttribute('role', 'status');
        add.type = 'button';
        add.hidden = true;
        add.append(room.icon('plus'), 'Add');
        add.setAttribute('aria-label', 'Add someone');
        add.setAttribute('data-dialog', 'inviteUserModal');
        again.type = 'button';
        again.hidden = true;
        again.addEventListener('click', read);
        leave.type = 'button';
        leave.hidden = true;
        number.hidden = true;
        title.append(number);
        head.append(title, add);
        room.aside.append(head, said, everyone.find, list, everyone.none, everyone.more, leave, again);

        function rowOf(person, mine) {
            const row = room.el('li', 'person-row');
            const face = room.el('span', 'avatar', person.avatar ? '' : person.initials);
            if (person.avatar) {
                const picture = room.el('img');
                picture.src = person.avatar;
                picture.alt = '';
                face.append(picture);
            }
            face.setAttribute('aria-hidden', 'true');
            row.append(face, room.el('span', 'person-name', person.you ? 'You' : person.name));
            if (person.owner) row.append(room.el('span', 'person-note', 'Owner'));
            const note = room.el('span');
            if (!person.you) row.append(note);
            if (mine && !person.you) row.append(...menuOf(person));
            return { row, note };
        }

        function menuOf(person) {
            const more = room.el('button', 'icon-btn person-more');
            const menu = room.el('ul', 'menu');
            const item = room.el('li');
            const remove = room.el('button', 'menu-item is-danger', 'Remove from room');
            more.type = 'button';
            more.append(room.icon('ellipsis-vertical'));
            menu.id = `person-${room.id}-${person.id}`;
            menu.setAttribute('popover', '');
            more.setAttribute('popovertarget', menu.id);
            more.setAttribute('aria-expanded', 'false');
            more.setAttribute('aria-label', `More about ${person.name}`);
            remove.type = 'button';
            remove.setAttribute('data-dialog', removing.id);
            remove.addEventListener('click', () => { chosen = person; });
            item.append(remove);
            menu.append(item);
            return [more, menu];
        }

        // A row stays while only its person comes and goes online: its menu may be open.
        function draw() {
            if (!people) return;
            const mine = people.some(({ owner, you }) => owner && you);
            const next = people.map((person) => {
                const key = JSON.stringify([person, mine]);
                return drawn.find((one) => one.key === key) || { key, id: person.id, name: person.name, ...rowOf(person, mine) };
            });
            next.forEach(({ name, note }) => {
                note.className = online.has(name) ? 'person-note is-online' : 'person-note';
                note.textContent = online.has(name) ? 'Online' : 'Away';
            });
            const kept = drawn.filter((one) => next.includes(one));
            if (kept.every((one, at) => next[at] === one)) {
                drawn.forEach((one) => { if (!kept.includes(one)) one.row.remove(); });
                list.append(...next.slice(kept.length).map(({ row }) => row));
            } else list.replaceChildren(...next.map(({ row }) => row));
            drawn = next;
            const here = people.filter(({ name, you }) => !you && online.has(name)).length;
            everyone.show(drawn, here ? `${here} online` : '');
            number.hidden = people.length < 2;
            number.textContent = number.hidden ? '' : ` ${people.length}`;
        }

        const inOrder = (found) => everyone.inOrder(found, (a, b) => b.owner - a.owner || b.you - a.you || online.has(b.name) - online.has(a.name) || a.name.localeCompare(b.name));

        const plural = (count) => `${count} waiting approval${count === 1 ? '' : 's'}`;
        const cancelled = (count) => `${plural(count)} ${count === 1 ? 'is' : 'are'} cancelled`;

        // A window that says what stops before its button works. `words` gets who goes and what stops, or null for what is not known; `go` does it.
        function ask(name, words, go) {
            const { dialog, heading, body } = room.dialog(name, words(null).title);
            const aloud = room.el('div'); // read out when the list in it changes
            const points = room.el('ul', 'what-stops');
            const after = room.el('p', 'what-stops-after');
            const problem = room.el('p', 'what-stops-problem');
            const actions = room.el('div', 'dialog-actions');
            const stay = room.el('button', 'pill-btn is-plain', words(null).stay);
            const sure = room.el('button', 'pill-btn is-danger', words(null).sure);
            let opened = 0;
            aloud.setAttribute('role', 'status');
            aloud.append(points);
            problem.setAttribute('role', 'alert');
            stay.type = 'button';
            stay.setAttribute('data-close', '');
            sure.type = 'button';
            sure.disabled = true;
            actions.append(stay, sure);
            body.append(aloud, after, problem, actions);

            dialog.addEventListener('kazi:open', async () => {
                opened += 1;
                const time = opened;
                const person = name === 'leave' ? people?.find(({ you }) => you) : chosen;
                sure.disabled = true;
                stay.disabled = false;
                problem.textContent = '';
                points.replaceChildren(room.el('li', '', 'Checking what stops...'));
                heading.textContent = words(person).title;
                sure.textContent = words(person).sure;
                after.textContent = words(person).after;
                let stops = null;
                try {
                    const response = await room.fetch(`people/?leaving=${person.id}`);
                    if (response.ok) stops = (await response.json()).leaving;
                } catch { /* said in general words below */ }
                if (time !== opened || room.signal.aborted) return;
                points.replaceChildren(...words(person, stops).points.filter(Boolean).map((text) => room.el('li', '', text)));
                sure.disabled = false;
            });
            sure.addEventListener('click', async () => {
                const time = opened;
                sure.disabled = true;
                stay.disabled = true;
                problem.textContent = '';
                let why = 'Could not check this room. Try again.';
                try {
                    const response = await go();
                    if (response.ok) why = '';
                    else why = (await response.json()).error || why;
                } catch { /* offline: said below */ }
                if (room.signal.aborted) return;
                if (time !== opened || !dialog.open) { // closed meanwhile: a line in the chat tells of the change
                    if (why) room.say(why, 'error');
                    return;
                }
                sure.disabled = false;
                stay.disabled = false;
                problem.textContent = why;
                if (why) return;
                dialog.close();
                if (name === 'leave') return;
                add.focus();
                await read();
            });
            return dialog;
        }

        const leaving = ask('leave', (person, stops) => ({
            title: 'Leave this room?',
            stay: 'Stay',
            sure: 'Leave room',
            after: 'To come back, someone in the room has to add you.',
            points: [
                !stops && 'Anything Kazi is doing for you here stops, and approvals that wait for you are cancelled.',
                stops?.working && 'Work Kazi is doing for you here stops.',
                stops?.approvals > 0 && `Your ${plural(stops.approvals)} here ${stops.approvals === 1 ? 'is' : 'are'} cancelled.`,
                'Your messages and shared notes stay, with your name.',
                stops?.next_owner && `${stops.next_owner} becomes the owner.`,
            ],
        }), () => room.leave());
        leave.setAttribute('data-dialog', leaving.id);

        const removing = ask('remove', (person, stops) => {
            const who = person?.name || 'this person';
            return {
                title: `Remove ${who}?`,
                stay: 'Cancel',
                sure: `Remove ${who}`,
                after: `Everyone in the room sees that you removed ${who}.`,
                points: [
                    `${who} can no longer open this room.`,
                    !stops && `Anything Kazi is doing for ${who} here stops, and approvals that wait for ${who} are cancelled.`,
                    stops?.working && `Work Kazi is doing for ${who} here stops${stops.approvals ? `, and ${cancelled(stops.approvals)}` : ''}.`,
                    stops?.approvals > 0 && !stops.working && `For ${who}, ${cancelled(stops.approvals)}.`,
                    `${who}'s messages and shared notes stay, with ${who}'s name.`,
                ],
            };
        }, () => room.fetch(`people/${chosen.id}/`, { method: 'DELETE' }));

        async function read() {
            latest += 1;
            const mine = latest;
            let answer = null;
            try {
                const response = await room.fetch('people/');
                if (response.ok) answer = await response.json();
            } catch { /* offline: said below */ }
            if (mine !== latest || room.signal.aborted) return;
            const onAgain = again.matches?.(':focus');
            people = answer ? inOrder(answer.people) : [];
            draw();
            said.textContent = answer ? '' : 'Could not check this room.';
            add.hidden = !answer;
            leave.hidden = !answer?.room?.can_leave;
            again.hidden = Boolean(answer);
            if (answer && onAgain) add.focus();
            if (answer) room.face(answer.room);
        }

        room.on('presence_snapshot', ({ presence }) => {
            online.clear();
            presence.forEach(({ user, status }) => { if (status === 'online') online.add(user); });
            draw();
            return read();
        });
        room.on('presence', ({ user, status, last_seen: seen }) => {
            const wasAway = !online.has(user);
            if (status === 'online') online.add(user);
            else online.delete(user);
            draw();
            // Away already, or without a time: someone on the list went, and no line in the chat could say so.
            if (status !== 'online' && (wasAway || seen === null) && people?.some(({ name }) => name === user)) return read();
            return !people?.some(({ name }) => name === user) ? read() : undefined; // someone new, or not read yet
        });
        // Who came online since the list was read moves up when the panel shows it, not while someone reads it.
        room.on('panel', () => {
            if (people) people = inOrder(people);
            draw();
        });
        const cameOrWent = ({ message }) => (message.about === 'people' ? read() : undefined);
        room.on('message.created', cameOrWent);
        room.on('ai_message_saved', cameOrWent);
        return read();
    },
});
