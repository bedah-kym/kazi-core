/* The playback strip on a message Kazi says aloud: a voice note it made, or a reply read aloud. */
(function (host) {
    'use strict';

    var SPEEDS = [1, 1.25, 1.5, 2];
    var SVG = 'http://www.w3.org/2000/svg';
    var ICONS = {
        play: 'M8 5v14l11-7z',
        stop: 'M8 6h8a2 2 0 012 2v8a2 2 0 01-2 2H8a2 2 0 01-2-2V8a2 2 0 012-2z'
    };
    var playing = null;
    var early = {}; // sounds told before their message was drawn, by message id

    function clock(seconds) {
        var whole = Number.isFinite(seconds) ? Math.floor(seconds) : 0;
        return Math.floor(whole / 60) + ':' + String(whole % 60).padStart(2, '0');
    }

    function make(tag, className) {
        var node = document.createElement(tag);
        node.className = className;
        if (tag === 'button') node.type = 'button';
        return node;
    }

    function strip(url) {
        var box = make('div', 'sound-strip');
        var button = make('button', 'sound-play');
        var bar = make('input', 'sound-bar');
        var position = make('span', 'sound-position');
        var speed = make('button', 'sound-speed');
        var chip = make('span', 'sound-speed-chip');
        var icon = document.createElementNS(SVG, 'svg');
        var shape = document.createElementNS(SVG, 'path');
        var audio = document.createElement('audio');
        var broken = false;

        [['viewBox', '0 0 24 24'], ['width', '14'], ['height', '14'], ['fill', 'currentColor'], ['aria-hidden', 'true']]
            .forEach(function (pair) { icon.setAttribute(pair[0], pair[1]); });
        icon.appendChild(shape);
        button.appendChild(icon);
        audio.preload = 'metadata';
        audio.src = url;
        bar.type = 'range';
        bar.min = '0';
        bar.max = '100';
        bar.step = '1';
        bar.value = '0';
        bar.setAttribute('aria-label', 'Playback');
        position.setAttribute('aria-hidden', 'true'); // the bar says it

        function showPlaying(on) {
            shape.setAttribute('d', ICONS[on ? 'stop' : 'play']);
            button.setAttribute('aria-label', on ? 'Stop speaking' : 'Play');
        }

        function showPosition() {
            var known = Number.isFinite(audio.duration) && audio.duration > 0;
            var share = known ? Math.min(100, audio.currentTime / audio.duration * 100) : 0;
            bar.disabled = !known;
            bar.value = String(Math.round(share));
            bar.style.setProperty('--played', share + '%');
            bar.setAttribute('aria-valuetext', clock(audio.currentTime) + (known ? ' of ' + clock(audio.duration) : ''));
            position.textContent = clock(audio.currentTime) + (known ? ' / ' + clock(audio.duration) : '');
        }

        function showSpeed(rate) {
            chip.textContent = rate + '×';
            speed.setAttribute('aria-label', 'Playback speed, ' + rate + ' times');
        }

        function fail() {
            broken = true;
            showPlaying(false);
            bar.disabled = true;
            position.removeAttribute('aria-hidden');
            position.setAttribute('role', 'status');
            position.textContent = "Can't play this";
        }

        button.onclick = function () {
            if (!audio.paused) {
                audio.pause();
                return;
            }
            if (broken) {
                broken = false;
                position.removeAttribute('role');
                position.setAttribute('aria-hidden', 'true');
                audio.load();
                showPosition();
            }
            if (playing && playing !== audio) playing.pause();
            playing = audio;
            var started = audio.play();
            if (started && started.catch) {
                started.catch(function (error) {
                    if (error.name !== 'AbortError') fail(); // pressed stop before it began
                });
            }
        };
        bar.oninput = function () {
            audio.currentTime = Number(bar.value) / 100 * audio.duration;
            showPosition();
        };
        speed.onclick = function () {
            audio.playbackRate = SPEEDS[(SPEEDS.indexOf(audio.playbackRate) + 1) % SPEEDS.length];
            audio.defaultPlaybackRate = audio.playbackRate; // a reload of the sound keeps it
            showSpeed(audio.playbackRate);
        };
        audio.addEventListener('play', function () { showPlaying(true); });
        audio.addEventListener('pause', function () { showPlaying(false); });
        audio.addEventListener('ended', function () {
            audio.currentTime = 0;
            showPlaying(false);
            showPosition();
        });
        audio.addEventListener('timeupdate', function () { if (!broken) showPosition(); });
        audio.addEventListener('durationchange', function () { if (!broken) showPosition(); });
        audio.addEventListener('error', fail);

        showPlaying(false);
        showPosition();
        showSpeed(1);
        speed.appendChild(chip);
        [button, bar, position, speed, audio].forEach(function (part) { box.appendChild(part); });
        return box;
    }

    // Puts the strip on top of the words, which stay as they are.
    function attach(bubble, url) {
        if (!bubble || !url) return;
        var old = bubble.querySelector('.sound-strip');
        if (old) {
            if (old.dataset.url === url) return;
            old.querySelector('audio').pause();
            old.remove();
        }
        var box = strip(url);
        box.dataset.url = url;
        var badge = bubble.querySelector('.kazi-badge');
        if (badge && badge.parentNode === bubble) badge.after(box);
        else bubble.prepend(box);
    }

    function keep(messageId, url) {
        early[messageId] = url;
    }

    function drawn(row) {
        var id = row.id.replace('message-', '');
        if (!early[id]) return;
        attach(row.querySelector('.kazi-message'), early[id]);
        delete early[id];
    }

    host.KaziSound = { attach: attach, keep: keep, drawn: drawn };
})(window);
