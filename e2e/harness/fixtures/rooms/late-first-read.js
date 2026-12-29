let target; // the last room made wins, and only what is read when a room opens goes there
KaziRooms.module({
    name: 'late-first-read',
    samples: { made: { text: 'hello' } },
    mount(room) {
        target = room.root;
        room.fetch('people/').then((answer) => answer.json()).then(({ text }) => { target.textContent = text; });
        room.on('made', ({ text }) => room.root.append(room.el('p', '', text)));
    },
});
