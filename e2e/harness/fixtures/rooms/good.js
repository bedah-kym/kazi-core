// Nothing here is about keeping rooms apart: that is what the room is for.
KaziRooms.module({
    name: 'good',
    samples: { make: { file: 'report.pdf' }, words: { text: 'hello' } },
    mount(room) {
        room.on('words', ({ text }) => room.root.append(room.el('p', 'words', text)));
        room.on('make', async ({ file }) => {
            const made = await (await room.fetch('documents/upload/', { method: 'POST' })).json();
            room.root.append(room.el('p', 'file', made.name));
            room.send({ command: 'new_message', message: file });
            room.say('The file is ready.');
            room.after(1000, () => room.root.append(room.el('p', 'note', 'Ready')));
        });
    },
});
