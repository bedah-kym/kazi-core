"""The playback strip on what Kazi says aloud (#574, #448): the shipped scripts under the chat page's Node driver."""
from __future__ import annotations

import json

from django.test import SimpleTestCase

from chatbot.test_today_page_v2 import ASSISTANT, MAIN, NODE_RUNNER, STATIC_JS, STORE, TEMPLATE, VIEW, _require_node
from tests.turn_store_node import run_node

LAST_MODE = "    else throw new Error('unknown mode ' + input.mode);"
SOUND_CASES = r"""
function soundPage() {
    const p = bootMain();
    FakeElement.prototype.prepend = function (child) { this.insertBefore(child, this.childNodes[0] || null); };
    FakeElement.prototype.after = function (child) {
        const all = this.parentNode.childNodes;
        this.parentNode.insertBefore(child, all[all.indexOf(this) + 1] || null);
    };
    // The driver keeps HTML as text; the badge has to be an element here, as in a browser.
    const asText = FakeElement.prototype.insertAdjacentHTML;
    FakeElement.prototype.insertAdjacentHTML = function (position, html) {
        if (position !== 'afterbegin' || html.indexOf('<div class="kazi-badge">') !== 0) return asText.call(this, position, html);
        const badge = p.doc.createElement('div');
        badge.className = 'kazi-badge';
        badge.textContent = 'Kazi';
        this.insertBefore(badge, this.childNodes[0] || null);
    };
    FakeElement.prototype.removeAttribute = function (name) { delete this.attributes[name]; };
    const create = p.doc.createElement.bind(p.doc);
    p.doc.createElementNS = function (_space, tag) { return create(tag); };
    p.log = [];
    p.doc.createElement = function (tag) {
        const el = create(tag);
        el.style.setProperty = function (name, value) { el.style[name] = value; };
        if (tag !== 'audio') return el;
        Object.assign(el, { paused: true, currentTime: 0, duration: NaN, playbackRate: 1, defaultPlaybackRate: 1 });
        el.play = function () {
            p.log.push('play ' + el.src);
            if (el.refuses) return { catch(fn) { fn({ name: el.refuses }); } };
            el.paused = false;
            dispatchFake(el, 'play');
            return { catch() {} };
        };
        el.pause = function () {
            if (el.paused) return;
            p.log.push('stop ' + el.src);
            el.paused = true;
            dispatchFake(el, 'pause');
        };
        el.load = function () { p.log.push('load ' + el.src); };
        return el;
    };
    loadSource(p.sandbox, input.sound, 'sound-strip.js');
    p.sandbox.kaziAssistant = p.run('Object.create(window.KaziAssistant.prototype)');
    p.sandbox.kaziAssistant.hideAIThinking = function () {};
    p.sandbox.kaziAssistant.checkForTrigger = function () {};
    p.note = function (id, extra) {
        p.emit({ v: 2, type: 'message.created', message: Object.assign({
            id: id, member: 'kazi', content: 'Habari Amina', timestamp: '2026-12-21T10:00:00Z', parent_id: null,
        }, extra) });
        return p.doc.getElementById('message-' + id);
    };
    p.show = function (row) {
        const bubble = row.querySelector('.kazi-message') || row.querySelector('.message');
        const strip = bubble.querySelector('.sound-strip');
        const audio = strip && strip.querySelector('audio');
        return {
            text: bubble.textContent.indexOf('Habari Amina') !== -1,
            strips: bubble.querySelectorAll('.sound-strip').length,
            afterBadge: Boolean(strip) && bubble.children[0].classList.contains('kazi-badge') && bubble.children[1] === strip,
            src: audio ? audio.src : null,
            preload: audio ? audio.preload : null,
            ownNoteBubble: bubble.querySelectorAll('.voice-bubble').length,
        };
    };
    p.controls = function (row) {
        const pick = function (name) { return row.querySelector(name); };
        return { play: pick('.sound-play'), bar: pick('.sound-bar'), position: pick('.sound-position'),
            speed: pick('.sound-speed'), chip: pick('.sound-speed-chip'), audio: pick('audio') };
    };
    p.startTurn = function () {
        p.emit({ v: 2, type: 'turn.started', turn_id: 't-1', seq: 0,
            request_message_id: 1, model: 'm', user: 'alice', persona: null });
        p.emit({ v: 2, type: 'part.started', turn_id: 't-1', seq: 1, part_id: 'p0', channel: 'answer' });
        p.emit({ v: 2, type: 'text.delta', turn_id: 't-1', seq: 2, part_id: 'p0', text: 'Habari Amina' });
    };
    p.endTurn = function (id) {
        p.emit({ v: 2, type: 'part.completed', turn_id: 't-1', seq: 3, part_id: 'p0', text: 'Habari Amina' });
        p.emit({ v: 2, type: 'turn.completed', turn_id: 't-1', seq: 4,
            final_message_id: id, final_text: 'Habari Amina', end_reason: 'finished' });
    };
    return p;
}

function runSoundCases() {
    const out = { crash: null };
    try { fillSoundCases(out); } catch (error) { out.crash = String(error); }
    return out;
}

function fillSoundCases(out) {
    {
        const p = soundPage();
        out.live = p.show(p.note(501, { spoken_url: '/uploads/ai_speech/1/a.mp3' }));
        out.plain = p.show(p.note(502, {}));
        p.emit({ v: 2, type: 'messages', messages: [{ id: 400, member: 'kazi', content: 'Habari Amina',
            timestamp: '2026-12-21T09:00:00Z', parent_id: null, spoken_url: '/uploads/ai_speech/1/b.mp3' }],
            has_more: false, oldest_id: 400 });
        out.reloaded = p.show(p.doc.getElementById('message-400'));
        out.person = p.show(p.note(503, { member: 'bob', spoken_url: '/uploads/ai_speech/1/c.mp3' }));
    }
    {
        const p = soundPage();
        p.startTurn();
        p.endTurn(77);
        const ready = { v: 2, type: 'ai_voice_ready', message_id: 77, audio_url: '/uploads/ai_speech/1/r.mp3' };
        p.emit(ready);
        const row = p.doc.getElementById('message-77');
        const strip = row.querySelector('.sound-strip');
        p.emit(ready);
        p.note(601, {});
        out.readAloud = Object.assign(p.show(row), { kept: Boolean(strip) && row.querySelector('.sound-strip') === strip });
        p.emit({ v: 2, type: 'ai_voice_ready', message_id: 999, audio_url: '/uploads/ai_speech/1/x.mp3' });
        out.unknownRow = p.doc.querySelectorAll('.sound-strip').length;
    }
    {
        const p = soundPage();
        p.startTurn();
        p.endTurn(77);
        const before = p.doc.querySelectorAll('.sound-strip').length;
        const fetched = { v: 2, type: 'messages', messages: [{ id: 77, turn_id: 't-1', member: 'kazi', content: 'Habari Amina',
            timestamp: '2026-12-21T10:00:00Z', parent_id: null, spoken_url: '/uploads/ai_speech/1/r.mp3' }],
            has_more: false, oldest_id: 77 };
        p.emit(fetched);
        p.emit(fetched);
        out.missed = Object.assign(p.show(p.doc.getElementById('message-77')), { before: before });
    }
    {
        const p = soundPage();
        const ready = function (id, name) {
            p.emit({ v: 2, type: 'ai_voice_ready', message_id: id, audio_url: '/uploads/ai_speech/1/' + name + '.mp3' });
        };
        ready(77, 'r');
        ready(601, 'q');
        p.startTurn();
        p.endTurn(77);
        out.early = [p.show(p.doc.getElementById('message-77')), p.show(p.note(601, {}))].map(function (row) {
            return [row.text, row.strips, row.afterBadge, row.src];
        });
    }
    {
        const p = soundPage();
        const kazi = p.sandbox.kaziAssistant;
        const reply = p.doc.createElement('li');
        reply.className = 'ai-stream-container';
        p.list.appendChild(reply);
        const saved = function (id, extra) {
            kazi.handleMessage({ command: 'ai_message_saved', message: Object.assign({ id: id, member: 'kazi',
                content: 'Habari Amina', timestamp: '2026-12-21T10:00:00Z', parent_id: null }, extra) });
            return [kazi.isThinking, reply.classList.contains('morphing'), Boolean(p.doc.getElementById('message-' + id))];
        };
        kazi.isThinking = true;
        kazi._isNearBottom = function () { return false; };
        kazi._scrollToBottomIfNear = function () {};
        out.oldStream = [saved(9, { spoken_url: '/uploads/ai_speech/1/a.mp3' }), saved(10, {}).slice(0, 2)];
    }
    {
        const p = soundPage();
        p.startTurn();
        p.note(9, { spoken_url: '/uploads/ai_speech/1/a.mp3' });
        const order = function () {
            return p.list.children.filter(function (row) { return /message-|turn/.test(row.id + row.className); })
                .filter(function (row) { return row.dataset.turnId || row.id === 'message-9'; })
                .map(function (row) { return row.dataset.turnId || row.id; });
        };
        out.midTurn = [order()];
        p.endTurn(10);
        out.midTurn.push(order());
    }
    {
        const p = soundPage();
        const one = p.controls(p.note(501, { spoken_url: 'a' }));
        const two = p.controls(p.note(502, { spoken_url: 'b' }));
        const says = function (c) {
            return [c.play.getAttribute('aria-label'), c.position.textContent, c.bar.value,
                c.bar.getAttribute('aria-valuetext'), Boolean(c.bar.disabled)];
        };
        out.fresh = says(one);
        one.audio.duration = 8.4;
        dispatchFake(one.audio, 'durationchange');
        out.known = says(one);
        one.play.onclick();
        one.audio.currentTime = 4.2;
        dispatchFake(one.audio, 'timeupdate');
        out.playing = says(one);
        two.play.onclick();
        out.other = [says(one)[0], says(two)[0]];
        two.play.onclick();
        out.stopped = says(two)[0];
        out.log = p.log.slice();
        one.bar.value = '25';
        one.bar.oninput();
        out.sought = [one.audio.currentTime].concat(says(one));
        out.speeds = [1, 2, 3, 4].map(function () {
            one.speed.onclick();
            return [one.audio.playbackRate, one.chip.textContent, one.speed.getAttribute('aria-label')];
        });
        one.audio.paused = false;
        dispatchFake(one.audio, 'play');
        one.audio.paused = true;
        dispatchFake(one.audio, 'ended');
        out.ended = says(one);
    }
    {
        const p = soundPage();
        const c = p.controls(p.note(501, { spoken_url: 'a' }));
        c.audio.refuses = 'AbortError';
        c.play.onclick();
        out.aborted = c.position.textContent;
        c.audio.refuses = 'NotSupportedError';
        c.play.onclick();
        out.failed = [c.position.textContent, c.position.getAttribute('role'), c.play.getAttribute('aria-label')];
        dispatchFake(c.audio, 'timeupdate');
        out.stillFailed = c.position.textContent;
        c.audio.refuses = '';
        p.log.length = 0;
        c.play.onclick();
        out.retried = [p.log, c.position.textContent, c.play.getAttribute('aria-label')];
    }
}
"""


class SoundStripTests(SimpleTestCase):
    maxDiff = None

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        node = _require_node()
        assert NODE_RUNNER.count(LAST_MODE) == 1
        runner = NODE_RUNNER.replace(
            LAST_MODE, "    else if (input.mode === 'sound') out.result = runSoundCases();\n" + LAST_MODE) + SOUND_CASES
        sources = {"store": STORE, "view": VIEW, "main": MAIN, "assistant": ASSISTANT, "sound": STATIC_JS / "sound-strip.js"}
        payload = {name: path.read_text(encoding="utf-8") for name, path in sources.items()}
        proc = run_node([node, "-e", runner], json.dumps({"mode": "sound", **payload}), 60)
        assert proc.returncode == 0, proc.stderr[-2000:]
        data = json.loads(proc.stdout)
        assert "error" not in data, data
        cls.page = data["result"]

    def test_every_case_ran_to_its_end(self):
        self.assertIsNone(self.page["crash"])

    def test_a_voice_note_shows_its_player_above_its_words(self):
        for case, name in (("live", "a"), ("reloaded", "b")):
            with self.subTest(case=case):
                self.assertEqual(self.page[case], {
                    "text": True, "strips": 1, "afterBadge": True, "src": f"/uploads/ai_speech/1/{name}.mp3",
                    "preload": "metadata", "ownNoteBubble": 0,
                })

    def test_only_what_kazi_says_aloud_has_the_player(self):
        self.assertEqual([self.page["plain"]["strips"], self.page["person"]["strips"]], [0, 0])

    def test_a_reply_read_aloud_keeps_its_words(self):
        self.assertEqual(self.page["readAloud"], {
            "text": True, "strips": 1, "afterBadge": True, "src": "/uploads/ai_speech/1/r.mp3",
            "preload": "metadata", "ownNoteBubble": 0, "kept": True,
        })
        self.assertEqual(self.page["unknownRow"], 1)

    def test_a_sound_made_while_the_connection_was_down_gets_its_player(self):
        self.assertEqual(self.page["missed"], {
            "text": True, "strips": 1, "afterBadge": True, "src": "/uploads/ai_speech/1/r.mp3",
            "preload": "metadata", "ownNoteBubble": 0, "before": 0,
        })

    def test_a_note_made_during_a_reply_stands_above_it_as_after_a_reload(self):
        self.assertEqual(self.page["midTurn"], [["message-9", "t-1"], ["message-9", "t-1"]])

    def test_a_sound_told_before_its_message_is_drawn_gets_its_player(self):
        self.assertEqual(self.page["early"], [
            [True, 1, True, f"/uploads/ai_speech/1/{name}.mp3"] for name in ("r", "q")])

    def test_on_the_older_stream_a_note_leaves_the_reply_being_written_alone(self):
        self.assertEqual(self.page["oldStream"], [[True, False, True], [False, True]])

    def test_the_player_says_where_it_is(self):
        self.assertEqual(self.page["fresh"], ["Play", "0:00", "0", "0:00", True])
        self.assertEqual(self.page["known"], ["Play", "0:00 / 0:08", "0", "0:00 of 0:08", False])
        self.assertEqual(self.page["playing"], ["Stop speaking", "0:04 / 0:08", "50", "0:04 of 0:08", False])
        self.assertEqual(self.page["ended"], ["Play", "0:00 / 0:08", "0", "0:00 of 0:08", False])

    def test_one_sound_plays_at_a_time(self):
        self.assertEqual(self.page["other"], ["Play", "Stop speaking"])
        self.assertEqual(self.page["stopped"], "Play")
        self.assertEqual(self.page["log"], ["play a", "stop a", "play b", "stop b"])

    def test_the_bar_seeks_and_the_chip_changes_the_speed(self):
        self.assertAlmostEqual(self.page["sought"][0], 2.1)
        self.assertEqual(self.page["sought"][2:4], ["0:02 / 0:08", "25"])
        self.assertEqual(self.page["speeds"], [
            [rate, f"{rate}×", f"Playback speed, {rate} times"] for rate in (1.25, 1.5, 2, 1)])

    def test_a_sound_that_cannot_play_says_so_and_can_be_tried_again(self):
        self.assertEqual(self.page["aborted"], "0:00")
        self.assertEqual(self.page["failed"], ["Can't play this", "status", "Play"])
        self.assertEqual(self.page["stillFailed"], "Can't play this")
        self.assertEqual(self.page["retried"], [["load a", "play a"], "0:00", "Stop speaking"])

    def test_the_page_loads_the_player_before_the_messages(self):
        template = TEMPLATE.read_text(encoding="utf-8")
        self.assertLess(template.index("js/sound-strip.js"), template.index("js/main.js"))
