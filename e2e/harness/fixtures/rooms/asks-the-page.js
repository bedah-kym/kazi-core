KaziRooms.module({
    name: 'asks-the-page',
    samples: { make: {} },
    mount(room) {
        room.on('make', async () => { await room.fetch('documents/quota/'); document.querySelector('.room-part').append(room.el('p', '', 'done')); });
    },
});
