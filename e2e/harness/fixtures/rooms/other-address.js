KaziRooms.module({
    name: 'other-address',
    samples: { make: {} },
    mount(room) {
        room.on('make', async () => { await room.fetch('../2/documents/quota/'); });
    },
});
