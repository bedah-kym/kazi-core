KaziRooms.module({
    name: 'answers-with-old-words',
    samples: { words: { text: 'hello' } },
    mount: (() => {
        let last = '';
        return (room) => {
            room.on('words', ({ text }) => {
                room.send({ command: 'new_message', message: last + text });
                last = text;
            });
        };
    })(),
});
