KaziRooms.module({
    name: 'hidden-share',
    samples: { make: {} },
    mount: (() => {
        let list;
        return (room) => {
            list = room.root;
            room.on('make', async () => { await room.fetch('documents/quota/'); list.append(room.el('p', '', 'done')); });
        };
    })(),
});
