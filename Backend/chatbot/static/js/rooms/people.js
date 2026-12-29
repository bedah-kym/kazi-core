// Who is in the room: the Who's here tab, and the name and picture the room has on the page. The server's list is read
// again after every connection, and when a line in the chat says that someone came or went.
KaziRooms.module({
    name: 'people',
    samples: {
        presence_snapshot: { presence: [{ user: 'sam', status: 'online' }, { user: 'kim', status: 'offline' }] },
        presence: { user: 'kim', status: 'online' },
        'message.created': { message: { about: 'people' } },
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
        let failed = false;
        let latest = 0;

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
            if (failed) {
                const again = room.el('button', 'pill-btn', 'Try again');
                again.type = 'button';
                again.addEventListener('click', read);
                room.aside.replaceChildren(room.el('p', 'people-failed', 'Could not check this room.'), again);
                return;
            }
            if (!people) return;
            const list = room.el('ul', 'people-rows');
            list.append(...people.map(rowOf));
            const add = room.el('button', 'pill-btn is-tinted', 'Add someone');
            add.type = 'button';
            add.setAttribute('data-dialog', 'inviteUserModal');
            room.aside.replaceChildren(room.el('h3', 'section-label', 'People'), list, add);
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
            failed = !answer;
            if (answer) {
                people = answer.people;
                room.face(answer.room);
            }
            draw();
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
        });
        room.on('message.created', ({ message }) => (message.about === 'people' ? read() : undefined));
    },
});
