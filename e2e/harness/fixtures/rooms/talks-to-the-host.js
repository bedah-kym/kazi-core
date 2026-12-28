KaziRooms.module({
    name: 'talks-to-the-host',
    samples: { make: {} },
    mount(room) {
        room.on('words', () => room.root.append(room.el('p', '', 'done')));
        room.on('make', () => KaziRooms.hear('2', 'words', {}));
    },
});
