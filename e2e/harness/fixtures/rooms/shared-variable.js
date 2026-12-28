let list; // one for all rooms: the last room made wins
KaziRooms.module({
    name: 'shared-variable',
    samples: { make: {} },
    mount(room) {
        list = room.root;
        room.on('make', async () => { await room.fetch('documents/quota/'); list.append(room.el('p', '', 'done')); });
    },
});
