// The name and three dots under the messages while someone else types.
KaziRooms.module({
    name: 'typing-sign',
    samples: { typing: { from: 'sam' } },
    mount(room) {
        const sign = room.el('div', 'typing-indicator');
        const name = room.el('em', 'user-name');
        let keep = () => {};
        sign.style.display = 'none';
        sign.append(name, room.el('span'), room.el('span'), room.el('span'));
        room.root.append(sign);
        room.on('typing', ({ from }) => {
            if (from === room.me) return;
            name.textContent = from;
            sign.style.display = 'flex';
            keep();
            keep = room.after(3000, () => { sign.style.display = 'none'; });
        });
    },
});
