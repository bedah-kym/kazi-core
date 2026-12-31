// Who is in the room: the Who's here tab, and the name and picture the room has on the page. The server's list is read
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
            people: [{ name: 'sam', initials: 'S', avatar: '', owner: true, you: false }, { name: 'kim', initials: 'K', avatar: '', owner: false, you: true }],
            room: { name: 'sam, kim' },
        },
    },
    mount(room) {
        const online = new Set();
        let people = null;
        let latest = 0;

        // These stay, and only the rows are drawn again: someone may be on a button with the keyboard.
        const title = room.el('h3', 'section-label', 'People');
        const said = room.el('p', 'people-said', 'Checking who is here...');
        const list = room.el('ul', 'people-rows');
        const add = room.el('button', 'pill-btn is-tinted', 'Add someone');
        const again = room.el('button', 'pill-btn', 'Try again');
        said.setAttribute('role', 'status');
        add.type = 'button';
        add.hidden = true;
        add.setAttribute('data-dialog', 'inviteUserModal');
        again.type = 'button';
        again.hidden = true;
        again.addEventListener('click', read);
        room.aside.append(title, said, list, add, again);

        function rowOf(person) {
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
            if (!person.you) {
                const here = online.has(person.name);
                row.append(room.el('span', here ? 'person-note is-online' : 'person-note', here ? 'Online' : 'Away'));
            }
            return row;
        }

        function draw() {
            if (people) list.replaceChildren(...people.map(rowOf));
        }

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
            people = answer ? answer.people : [];
            draw();
            said.textContent = answer ? '' : 'Could not check this room.';
            add.hidden = !answer;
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
        room.on('presence', ({ user, status }) => {
            if (status === 'online') online.add(user);
            else online.delete(user);
            draw();
            return !people?.some(({ name }) => name === user) ? read() : undefined; // someone new, or not read yet
        });
        const cameOrWent = ({ message }) => (message.about === 'people' ? read() : undefined);
        room.on('message.created', cameOrWent);
        room.on('ai_message_saved', cameOrWent);
        return read();
    },
});
