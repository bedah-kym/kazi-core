KaziRooms.module({
    name: 'no-samples',
    mount(room) {
        room.on('make', () => room.root.append(room.el('p', '', 'done')));
    },
});
