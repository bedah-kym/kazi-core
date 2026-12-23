/**
 * The words of a recording, read and corrected before they are sent (#538).
 * Until Send, the recording is only here: no message exists, and the room sees nothing.
 */
class VoiceCheck {
    constructor() {
        this.card = document.getElementById('voice-check');
        this.note = null; // the recording on the card; nothing else holds its sound
        this.asking = null; // the request for its words
        this.sending = false; // until the note is in the chat, or refused
        this.waiting = null;
        this.trying = null; // the sent note that is being tried again
        this.player = null;
        if (!this.card) return;
        const part = (name) => document.getElementById(`voice-check-${name}`);
        [this.words, this.hint, this.problem, this.said, this.playBtn, this.sendBtn] = ['words', 'hint', 'problem', 'said', 'play', 'send'].map(part);
        const on = (name, act) => part(name).addEventListener('click', act);
        on('play', () => this.play());
        on('discard', () => this.discard());
        on('send', () => this.send(this.words.value.trim()));
        on('again', () => this.ask());
        on('type', () => this.typeInstead());
        on('as-is', () => this.send());
        this.words.addEventListener('input', () => this.look());
        document.addEventListener('kazi:room-changed', () => this.nameRoom());
    }

    open(note) {
        this.note = note;
        this.words.value = '';
        this.nameRoom();
        this.ask();
    }

    nameRoom() {
        if (!this.note) return;
        const elsewhere = String(this.note.roomId) !== String(window.currentRoomId);
        this.said.textContent = `You said ${this.note.length}${elsewhere ? `, for ${this.note.roomName}` : ''}`;
    }

    // One of: listening, ready, failed. The styles show what belongs to it.
    show(state, tell) {
        this.card.dataset.state = state;
        this.card.hidden = false;
        this.hint.textContent = '';
        this.look();
        if (state === 'listening') this.card.focus(); // the button that was pressed is gone
        window.voiceAssistant.announce(tell);
    }

    async ask() {
        if (this.asking || !this.note) return;
        const asking = this.asking = new AbortController();
        const late = setTimeout(() => asking.abort(), 100000); // the server gives up before this
        this.show('listening', 'Writing down what you said');
        let text = '', problem = 'The speech service did not answer.';
        try {
            const form = new FormData();
            form.append('audio', this.sound(), 'voice.webm');
            const answer = await fetch(`/chatbot/api/rooms/${this.note.roomId}/voice/words/`, {
                method: 'POST', body: form, signal: asking.signal,
                headers: { 'X-CSRFToken': window.voiceAssistant.getCookie('csrftoken') },
            });
            const said = await answer.json();
            text = said.text || '';
            problem = said.error || problem;
        } catch (err) {
            console.error('Recording not written down:', err);
        }
        clearTimeout(late);
        if (this.asking !== asking) return; // discarded in the meantime
        this.asking = null;
        if (text) {
            this.words.value = text;
            this.show('ready', 'Check the words, then send');
        } else {
            this.problem.textContent = `${problem} Your recording is safe.`;
            this.show('failed', `Couldn't turn that into text. ${this.problem.textContent}`);
        }
    }

    sound() {
        return new Blob(this.note.chunks, { type: this.note.type || 'audio/webm' });
    }

    look() {
        const over = [...this.words.value.trim()].length - 5000; // as for a typed message; an emoji is one
        if (over > 0) this.hint.textContent = `Too long by ${over} characters`;
        else if (this.hint.textContent.startsWith('Too long')) this.hint.textContent = '';
        this.sendBtn.disabled = over > 0 || !this.words.value.trim();
    }

    // With words, they are the message and nobody listens again; without, it goes as any voice note.
    async send(text) {
        if (this.sending || !this.note || text === '') return;
        this.sending = true;
        let sent = false;
        try {
            sent = await window.voiceAssistant.uploadVoiceNote(this.sound(), this.note.roomId, text);
        } catch (err) {
            console.error('Voice note not sent:', err);
        }
        if (!sent) return this.notSent('Not sent. Check your connection, then try again.');
        // The server can still refuse it, so the card stays until the note is in the chat.
        this.hint.textContent = 'Sending…';
        window.voiceAssistant.announce('Sending the voice note');
        this.waiting = setTimeout(() => this.notSent('No answer came back. Look in the chat before you send it again.'), 20000);
    }

    notSent(why) {
        clearTimeout(this.waiting);
        this.sending = false;
        this.hint.textContent = why;
        window.voiceAssistant.announce(why);
    }

    // A new message in a room: the note that was sent, or an older connection's refusal.
    answered(roomId, message) {
        if (message.member === 'security system') return this.refused(roomId, message.content);
        if (!this.sending || !message.is_voice || message.member !== window.usernameGlobal || String(roomId) !== String(this.note.roomId)) return;
        this.sending = false;
        this.close();
    }

    refused(roomId, why) {
        if (this.sending && String(roomId) === String(this.note.roomId)) return this.notSent(`Not sent. ${why}`);
        if (String(this.trying?.roomId) !== String(roomId)) return;
        this.trying.button.textContent = 'Not possible now, try again later';
        window.voiceAssistant.announce(why);
        this.trying = null;
    }

    typeInstead() {
        if (this.sending) return;
        const { roomId, roomName } = this.note;
        if (String(roomId) !== String(window.currentRoomId)) switchRoom({ preventDefault() {} }, roomId, roomName);
        this.discard('chat-message-input');
    }

    discard(next) {
        if (this.sending) return; // it is on its way
        window.voiceAssistant.announce('Recording discarded');
        this.close(next);
    }

    close(next = 'voice-record-btn') {
        this.asking?.abort();
        this.asking = null;
        clearTimeout(this.waiting);
        this.stopPlaying();
        this.note = null;
        this.words.value = '';
        this.card.hidden = true;
        document.getElementById(next)?.focus();
    }

    play() {
        if (this.player) return this.stopPlaying();
        this.player = new Audio(URL.createObjectURL(this.sound()));
        this.player.onended = () => this.stopPlaying();
        this.playBtn.classList.add('playing');
        this.playBtn.setAttribute('aria-label', 'Stop playing');
        this.player.play().catch(() => this.stopPlaying());
    }

    stopPlaying() {
        if (!this.player) return;
        this.player.pause();
        URL.revokeObjectURL(this.player.src);
        this.player = null;
        this.playBtn.classList.remove('playing');
        this.playBtn.setAttribute('aria-label', 'Play what you said');
    }
}

// A sent note that could not be written down: the same recording once more. The server lets one try run at a time.
function tryVoiceNoteAgain(button, messageId) {
    const roomId = window.currentRoomId;
    const socket = activeRooms[roomId]?.socket;
    const sent = socket && socket.readyState === WebSocket.OPEN && socket.send(JSON.stringify({
        command: 'voice_again', from: window.usernameGlobal, chatid: roomId, message_id: Number(messageId),
    })) !== false;
    button.textContent = sent ? 'Try again' : 'No connection, try again';
    const trying = window.voiceCheck.trying = sent ? { roomId, button } : null;
    setTimeout(() => { if (window.voiceCheck.trying === trying) window.voiceCheck.trying = null; }, 10000); // a later refusal is about something else
}

document.addEventListener('DOMContentLoaded', () => {
    window.voiceCheck = new VoiceCheck();
});
