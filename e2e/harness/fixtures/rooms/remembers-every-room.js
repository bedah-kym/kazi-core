const seen = []; // one for all rooms: the next room shows what this one heard
KaziRooms.module({
    name: 'remembers-every-room',
    samples: { words: { text: 'hello' } },
    mount(room) {
        const line = room.el('p');
        room.root.append(line);
        room.on('words', ({ text }) => { seen.push(text); line.textContent = seen.join(', '); });
    },
});
