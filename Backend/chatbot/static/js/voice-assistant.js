/**
 * Kazi AI Voice Assistant
 * Handles recording, visualization, and uploading of voice notes.
 */

class VoiceAssistant {
    constructor() {
        this.mediaRecorder = null;
        this.note = null; // the latest recording: its room, its audio, whether Stop was pressed
        this.asking = null; // the note the microphone was last asked for
        this.isRecording = false;
        this.delivering = false; // Stop was pressed and the note is on its way out
        this.recordingTimer = null;
        this.startTime = 0;
        this.audioContext = null;
        this.analyser = null;
        this.waveformCanvas = null;
        this.waveformCtx = null;
        this.waveformAnim = null;

        // UI Elements
        this.recordBtn = document.getElementById('voice-record-btn');
        this.cancelBtn = document.getElementById('cancel-recording');
        this.overlay = document.getElementById('voice-recording-overlay');
        this.waveformContainer = document.getElementById('recording-waveform');
        // Tests and headless pages may have a minimal DOM without the overlay.
        this.timerDisplay = this.overlay ? this.overlay.querySelector('.recording-timer') : null;
        this.roomDisplay = this.overlay ? this.overlay.querySelector('.recording-room') : null;
        this.stateDisplay = this.overlay ? this.overlay.querySelector('.recording-state') : null;
        this.announcer = document.getElementById('recording-announce');
        this.blockedCard = document.getElementById('mic-blocked');

        this.init();
    }

    async init() {
        if (!this.recordBtn) return;

        this.recordBtn.addEventListener('click', () => this.toggleRecording());
        if (this.cancelBtn) {
            this.cancelBtn.addEventListener('click', () => this.cancelRecording());
        }
        document.getElementById('check-recording')?.addEventListener('click', () => this.stopRecording(true));
        document.addEventListener('kazi:room-changed', () => this.showStatus());
        document.addEventListener('keydown', (event) => this.onKey(event));
    }

    // Ctrl+M starts; while recording, Enter sends and Escape cancels. A focused button keeps its own Enter.
    onKey(event) {
        if (event.repeat || event.isComposing || event.defaultPrevented || event.target.closest('.modal, [role="dialog"], [role="menu"]') || window.KaziOverlay.covers()) return;
        const starts = event.ctrlKey && !event.altKey && !event.shiftKey && event.key.toLowerCase() === 'm';
        if (!this.isRecording) {
            if (!starts) return;
            this.toggleRecording();
        } else if (event.key === 'Escape') {
            // There is no undo, so an Escape meant for a search box or the open list of chats is left to them.
            if (event.target.closest('input, textarea, select') || document.body.classList.contains('people-open')) return;
            if (event.target.closest('#searchPanel')) return;
            this.cancelRecording();
        } else if (event.key === 'Enter' && !event.target.closest('button, a, input, textarea, select')) {
            this.stopRecording();
        } else {
            return;
        }
        event.preventDefault();
    }

    announce(text) {
        if (this.announcer) this.announcer.textContent = text;
    }

    // Says in the page why no recording started; false when this page has no place for it.
    showBlocked(err) {
        const card = this.blockedCard;
        if (!card || !card.isConnected) return false;
        const refused = Boolean(navigator.mediaDevices) && err.name === 'NotAllowedError';
        const text = refused ? "Kazi can't hear you. Allow the microphone for this site in your browser's settings, then tap the mic again."
            : navigator.mediaDevices ? "Kazi can't find a microphone that works. Check that one is connected, then tap the mic again."
                : 'Voice notes need a secure address, one that starts with https.';
        card.querySelector('p').textContent = text;
        card.querySelector('details').hidden = !refused;
        card.hidden = false;
        this.announce(text);
        return true;
    }

    async toggleRecording() {
        if (this.isRecording) {
            this.stopRecording();
        } else if (!this.delivering) { // the bar may be needed again for the note that is leaving
            await this.startRecording();
        }
    }

    async startRecording() {
        if (window.voiceCheck?.note) return; // a recording is still on the card
        // The room of the click: the reader may be in another one once the microphone is allowed, or at the end.
        const heading = document.querySelector('.chat-header h6');
        const note = { roomId: window.currentRoomId, roomName: heading ? heading.textContent.trim() : '', chunks: [], wanted: false, ended: false, unsent: false };
        this.asking = note;
        let stream = null;
        try {
            stream = await navigator.mediaDevices.getUserMedia({ audio: true });
            // Record was pressed again while the browser was asking: only the last press records.
            if (this.asking !== note) {
                stream.getTracks().forEach(track => track.stop());
                return;
            }
            this.mediaRecorder = new MediaRecorder(stream);
            // The last piece of audio comes after stop(), so a note is marked as wanted, not emptied when it is not.
            this.mediaRecorder.ondataavailable = (event) => note.chunks.push(event.data);
            this.mediaRecorder.onstop = () => this.handleRecordingStop(note);

            this.mediaRecorder.start();
            this.note = note;
            note.type = this.mediaRecorder.mimeType;
            this.isRecording = true;
            this.wasTyping = document.activeElement?.id === 'chat-message-input';
            this.showStatus();
            this.showOverlay();
            this.recordBtn.ariaLabel = 'Send voice message';
            this.recordBtn.focus(); // the text box is gone, and focus with it
            this.startTimer();
            this.startWaveform(stream);

            // Visual feedback
            this.recordBtn.classList.add('recording');
            if (this.blockedCard) this.blockedCard.hidden = true;
            this.announce('Recording');
        } catch (err) {
            if (stream) stream.getTracks().forEach(track => track.stop());
            if (this.asking !== note) return;
            console.error("Error accessing microphone:", err);
            if (this.showBlocked(err)) return;
            alert("Please allow microphone access to record voice notes.");
        }
    }

    // Says where the note will go when that is not the room on screen, and why it is still waiting.
    showStatus() {
        if (!this.roomDisplay || !this.stateDisplay || !this.note) return;
        const elsewhere = String(this.note.roomId) !== String(window.currentRoomId);
        this.roomDisplay.textContent = elsewhere ? `For ${this.note.roomName}` : '';
        // The styles then show a send button in place of Stop, and no timer or sound level.
        [this.overlay, this.recordBtn].forEach((el) => el.classList.toggle('unsent', this.note.unsent));
        this.stateDisplay.textContent = this.note.unsent ? 'Not sent, try again' : this.note.ended ? 'Mic stopped' : '';
    }

    // With `check`, the words are shown before anything is sent.
    stopRecording(check = false) {
        if (!this.isRecording) return;
        const note = this.note;
        note.wanted = true;
        note.check = check;
        note.length = this.timerDisplay?.textContent || '';
        this.delivering = true;
        this.endRecording();
        if (!check) this.announce('Sending the voice note');
        if (note.ended) this.sendNote(note); // the microphone had stopped before
    }

    cancelRecording() {
        if (!this.isRecording) return;
        this.endRecording();
        this.announce('Recording cancelled');
        this.note = null; // with the recorder, all that holds the audio
        this.mediaRecorder = null;
    }

    endRecording() {
        if (!this.note.ended) this.mediaRecorder.stop();
        this.mediaRecorder.stream.getTracks().forEach(track => track.stop());
        this.isRecording = false;
        const at = document.activeElement;
        const free = !at || [document.body, this.recordBtn, this.cancelBtn].includes(at);
        this.hideOverlay();
        this.stopTimer();
        this.stopWaveform();

        this.recordBtn.classList.remove('recording');
        this.recordBtn.setAttribute('aria-label', 'Record or stop voice message');
        // Last: the text box is out of sight, and cannot take the focus, until 'recording' is gone.
        if (free) (this.wasTyping ? document.getElementById('chat-message-input') : this.recordBtn)?.focus();
    }

    showOverlay() {
        if (this.overlay) {
            this.overlay.style.display = 'flex';
        }
        // Only disable the text input while recording so the record/stop button
        // remains clickable. Previously disabling the whole input group made
        // the stop button unresponsive which broke the UX.
        const textInput = document.getElementById('chat-message-input');
        if (textInput) textInput.disabled = true;
    }

    hideOverlay() {
        if (this.overlay) {
            this.overlay.style.display = 'none';
        }
        const textInput = document.getElementById('chat-message-input');
        if (textInput) textInput.disabled = false;
    }

    startWaveform(stream) {
        if (!this.waveformContainer || !(window.AudioContext || window.webkitAudioContext)) {
            return;
        }
        try {
            this.audioContext = new (window.AudioContext || window.webkitAudioContext)();
            this.analyser = this.audioContext.createAnalyser();
            this.analyser.fftSize = 2048;
            const source = this.audioContext.createMediaStreamSource(stream);
            source.connect(this.analyser);

            if (!this.waveformCanvas) {
                this.waveformCanvas = document.createElement('canvas');
                this.waveformCanvas.className = 'recording-canvas';
                this.waveformContainer.innerHTML = '';
                this.waveformContainer.appendChild(this.waveformCanvas);
                this.waveformCtx = this.waveformCanvas.getContext('2d');
            }

            const dataArray = new Uint8Array(this.analyser.fftSize);

            // One bar for each tenth of a second, the newest last; what is not recorded yet is a row of dots.
            const colors = getComputedStyle(this.waveformContainer);
            const heard = colors.color, ahead = colors.getPropertyValue('--line-strong').trim();
            let levels = [], last = 0;
            const draw = (now) => {
                this.waveformAnim = requestAnimationFrame(draw);
                if (!this.waveformCtx || !this.waveformCanvas || !this.analyser || now - last < 100) return;
                last = now;
                this.analyser.getByteTimeDomainData(dataArray);
                const loudest = dataArray.reduce((most, value) => Math.max(most, Math.abs(value - 128)), 0) / 128;
                // Measured each time: the bar gets its real width only after the first picture, and the window can change.
                const sharp = window.devicePixelRatio || 1;
                const width = this.waveformCanvas.width = this.waveformContainer.clientWidth * sharp;
                const height = this.waveformCanvas.height = this.waveformContainer.clientHeight * sharp;
                const room = Math.max(1, Math.floor(width / (6 * sharp)));
                levels = [...levels, Math.min(1, loudest * 1.6)].slice(-room);
                for (let i = 0; i < room; i++) {
                    const tall = Math.max(4 * sharp, (levels[i] || 0) * height);
                    this.waveformCtx.fillStyle = i < levels.length ? heard : ahead;
                    this.waveformCtx.beginPath();
                    (this.waveformCtx.roundRect || this.waveformCtx.rect).call(this.waveformCtx, i * 6 * sharp, (height - tall) / 2, 3 * sharp, tall, 1.5 * sharp);
                    this.waveformCtx.fill();
                }
            };
            this.waveformAnim = requestAnimationFrame(draw);
        } catch (err) {
            console.error('Waveform init failed:', err);
        }
    }

    stopWaveform() {
        if (this.waveformAnim) {
            cancelAnimationFrame(this.waveformAnim);
            this.waveformAnim = null;
        }
        if (this.waveformCtx && this.waveformCanvas) {
            this.waveformCtx.clearRect(0, 0, this.waveformCanvas.width, this.waveformCanvas.height);
        }
        if (this.audioContext) {
            this.audioContext.close().catch(() => {});
            this.audioContext = null;
            this.analyser = null;
        }
    }

    startTimer() {
        this.startTime = Date.now();
        this.recordingTimer = setInterval(() => {
            const elapsed = Math.floor((Date.now() - this.startTime) / 1000);
            const mins = Math.floor(elapsed / 60);
            const secs = elapsed % 60;
            if (this.timerDisplay) {
                this.timerDisplay.textContent = `${mins}:${secs.toString().padStart(2, '0')}`;
            }
        }, 1000);
    }

    stopTimer() {
        clearInterval(this.recordingTimer);
        if (this.timerDisplay) this.timerDisplay.textContent = '0:00';
    }

    // Also runs when the microphone is unplugged or refused halfway: the note then waits for Stop or Cancel.
    handleRecordingStop(note) {
        note.ended = true;
        if (note.wanted) return this.sendNote(note);
        if (this.isRecording && this.note === note) {
            clearInterval(this.recordingTimer);
            this.stopWaveform();
            this.showStatus();
        }
    }

    async sendNote(note) {
        if (note.check && note.chunks.length) {
            this.delivering = false;
            this.note = null; // the card alone holds the audio now, and lets it go on Discard
            this.mediaRecorder = null;
            window.voiceCheck.open(note);
            return;
        }
        const audioBlob = new Blob(note.chunks, { type: 'audio/webm' });
        let sent = note.chunks.length === 0; // nothing was recorded, so there is nothing to keep
        try {
            if (!sent) sent = await this.uploadVoiceNote(audioBlob, note.roomId);
        } catch (err) {
            console.error('Voice note not sent:', err);
        }
        this.delivering = false;
        if (!sent) this.keepUnsent(note);
    }

    // The note's room has no connection: the bar comes back, Stop tries again and Cancel lets the note go.
    keepUnsent(note) {
        note.wanted = false;
        note.unsent = true;
        this.isRecording = true;
        this.recordBtn.classList.add('recording');
        this.recordBtn.setAttribute('aria-label', 'Send voice message');
        this.showOverlay();
        this.showStatus();
    }

    // Answers whether the note was handed to its room's connection.
    async uploadVoiceNote(blob, roomId, text) {
        const arrayBuffer = await blob.arrayBuffer();
        const base64 = this.arrayBufferToBase64(arrayBuffer);

        // Asked last: the connection can drop while the audio is read.
        const socket = activeRooms[roomId]?.socket;
        if (!socket || socket.readyState !== WebSocket.OPEN) {
            console.error('Socket not ready for voice upload');
            return false;
        }

        // Route through the WebSocket voice_message path (the working one):
        // it validates, encrypts, persists and echoes the new voice message
        // back so it appears in the chat instantly.
        const handedOver = socket.send(JSON.stringify({
            command: 'voice_message',
            from: window.usernameGlobal,
            chatid: roomId,
            file_data: base64,
            text, // the words, when they were checked first
            file_name: 'voice_' + Date.now() + '.webm'
        }));
        return handedOver !== false;
    }

    arrayBufferToBase64(buffer) {
        const bytes = new Uint8Array(buffer);
        let binary = '';
        const chunk = 0x8000;
        for (let i = 0; i < bytes.length; i += chunk) {
            binary += String.fromCharCode.apply(null, bytes.subarray(i, i + chunk));
        }
        return btoa(binary);
    }

    getCookie(name) {
        let cookieValue = null;
        if (document.cookie && document.cookie !== '') {
            const cookies = document.cookie.split(';');
            for (let i = 0; i < cookies.length; i++) {
                const cookie = cookies[i].trim();
                if (cookie.substring(0, name.length + 1) === (name + '=')) {
                    cookieValue = decodeURIComponent(cookie.substring(name.length + 1));
                    break;
                }
            }
        }
        return cookieValue;
    }
}

// Initialize on DOMContentLoaded
document.addEventListener('DOMContentLoaded', () => {
    window.voiceAssistant = new VoiceAssistant();
});
