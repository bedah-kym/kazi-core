KaziRooms.module({
    name: 'climbs-out-by-name',
    samples: { make: {} },
    mount(room) {
        room.on('make', () => room.root['parentElement']['parentElement'].append(room.el('p', '', 'done')));
    },
});
