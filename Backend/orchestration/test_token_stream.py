"""One model step read as the provider writes it (#217b-2)."""
from __future__ import annotations

import asyncio
import time
from types import SimpleNamespace

from django.conf import settings
from django.test import SimpleTestCase, override_settings

from chatbot import stream_protocol
from orchestration import token_stream
from orchestration.security_policy import redact_sensitive_text
from orchestration.token_stream import (
    ModelStep,
    ModelStreamEnded,
    model_failure_note,
    token_streaming_enabled,
)

DONE = {
    "type": "message_done", "content": [], "stop_reason": "end_turn", "usage": {},
}
SECRET = "sk-" + "ant-" + "Ab1Cd2Ef3Gh4Ij5Kl6Mn7Op8Qr9St0"


def _t(text):
    return {"type": "text", "text": text}


class ModelStepTests(SimpleTestCase):
    def _read(self, events, *, live=lambda: True, on_piece=None, fails=False):
        """Read a scripted stream; a number is a pause, an exception is raised."""
        seen = SimpleNamespace(
            pieces=[], at=[], closed=False, error=None, step=None, seconds=0.0,
        )

        async def provider():
            try:
                for event in events:
                    if isinstance(event, (int, float)):
                        await asyncio.sleep(event)
                    elif isinstance(event, Exception):
                        raise event
                    else:
                        yield event
            finally:
                seen.closed = True

        async def drive():
            seen.step = ModelStep(provider(), still_live=live)
            start = time.monotonic()
            try:
                async for piece in seen.step.pieces():
                    seen.pieces.append(piece)
                    seen.at.append(time.monotonic() - start)
                    if on_piece is not None:
                        on_piece(piece)
            except Exception as exc:  # noqa: BLE001 - the test asserts on it
                seen.error = exc
            seen.seconds = time.monotonic() - start

        asyncio.run(asyncio.wait_for(drive(), 15))
        if not fails:
            self.assertIsNone(seen.error)
        return seen

    def test_the_pieces_are_the_text_and_the_response_is_the_providers(self):
        seen = self._read([_t("It is "), _t("22C in "), _t("Paris."), DONE])
        self.assertEqual("".join(seen.pieces), "It is 22C in Paris.")
        self.assertIs(seen.step.response, DONE)
        self.assertTrue(seen.step.sent_text)
        self.assertFalse(seen.step.stopped)
        self.assertTrue(seen.closed)

    def test_two_seconds_of_text_go_out_at_most_once_per_window(self):
        events = [_t("Hello there, ")]
        for number in range(100):
            # Not shorter: a Windows event loop rounds 10 ms down to nothing.
            events += [0.02, _t(f"word{number} ")]
        seen = self._read(events + [DONE])
        self.assertLess(seen.at[0], 0.05, "the first text waited")
        self.assertGreaterEqual(seen.seconds, 2.0)
        self.assertLessEqual(len(seen.pieces), seen.seconds / 0.08 + 2)
        self.assertGreaterEqual(len(seen.pieces), 10, "the text came in lumps")
        for earlier, later in zip(seen.at[:-2], seen.at[1:-1]):
            self.assertGreater(later - earlier, 0.06)

    def test_text_the_window_held_goes_out_when_the_provider_goes_quiet(self):
        seen = self._read([_t("One two "), _t("three four "), 0.6, DONE])
        self.assertEqual(seen.pieces, ["One two ", "three four "])
        self.assertLess(seen.at[1], 0.3)

    def test_the_last_word_shows_before_the_tool_input_is_written(self):
        seen = self._read([
            _t("Let me check."),
            {"type": "tool_use_start", "id": "c1", "name": "get_weather"},
            0.6,
            {"type": "tool_use_input", "id": "c1", "partial_json": "{}"},
            DONE,
        ])
        self.assertEqual("".join(seen.pieces), "Let me check.")
        self.assertLess(seen.at[-1], 0.3)

    def test_a_secret_split_around_a_tool_call_is_never_shown(self):
        call = [
            {"type": "tool_use_start", "id": "c1", "name": "get_weather"},
            {"type": "tool_use_input", "id": "c1", "partial_json": "{}"},
            0.1,
        ]
        for before, after in (
            (SECRET[:12], SECRET[12:] + " ok"),
            ("password:", " hunter2"),
            ("Bearer abcdefgh.", "ijklmnopqrstuv ok"),
            ("postgres:", "//kazi:hunter2@db.example.com ok"),
        ):
            with self.subTest(before=before):
                text = "Use " + before + after
                seen = self._read([_t("Use " + before), *call, _t(after), DONE])
                self.assertEqual("".join(seen.pieces), redact_sensitive_text(text))

    def test_a_stop_wins_over_the_last_event_of_the_stream(self):
        live = {"now": True}

        def stop(_piece):
            live["now"] = False

        seen = self._read(
            [_t("Hello tail"), DONE], live=lambda: live["now"], on_piece=stop,
        )
        self.assertEqual(seen.pieces, ["Hello "])
        self.assertTrue(seen.step.stopped)
        self.assertIsNone(seen.step.response)

    def test_a_stop_ends_a_step_whose_provider_is_silent(self):
        live = {"now": True}

        def stop(_piece):
            live["now"] = False

        seen = self._read(
            [_t("Working on "), 30, DONE], live=lambda: live["now"], on_piece=stop,
        )
        self.assertTrue(seen.step.stopped)
        self.assertIsNone(seen.step.response)
        self.assertLess(seen.seconds, 1.0)
        self.assertTrue(seen.closed, "the provider's stream was left open")

    def test_a_stop_never_shows_the_text_still_held_back(self):
        live = {"now": True}

        def stop(_piece):
            live["now"] = False

        seen = self._read(
            [_t("The key is "), 0.1, _t(SECRET[:12]), 30, DONE],
            live=lambda: live["now"], on_piece=stop,
        )
        self.assertEqual(seen.pieces, ["The key is "])

    def test_a_provider_error_is_raised_after_the_text_already_shown(self):
        seen = self._read([_t("Half an "), 0.1, _t("ans"), RuntimeError("boom")], fails=True)
        self.assertIsInstance(seen.error, RuntimeError)
        self.assertEqual(seen.pieces, ["Half an "])
        self.assertTrue(seen.closed)

    def test_a_stream_with_no_result_is_an_error(self):
        seen = self._read([_t("Half an answer")], fails=True)
        self.assertIsInstance(seen.error, ModelStreamEnded)

    def test_the_estimate_counts_text_and_tool_input(self):
        seen = self._read([
            _t("x" * 40),
            {"type": "tool_use_start", "id": "c1", "name": "write"},
            {"type": "tool_use_input", "id": "c1", "partial_json": "y" * 360},
            RuntimeError("boom"),
        ], fails=True)
        self.assertEqual(seen.step.estimated_tokens, 100)

    def test_a_tool_the_provider_ran_is_counted_as_its_input_arrives(self):
        seen = self._read([
            {"type": "tool_use_input", "id": "srv1", "partial_json": '{"query": '},
            {"type": "tool_use_input", "id": "srv1", "partial_json": '"x"}'},
            _t("The page says "),
            RuntimeError("boom"),
        ], fails=True)
        self.assertEqual(seen.step.provider_tool_calls, 1)

    def test_a_tool_kazi_runs_is_not_counted_as_the_providers(self):
        for sent in ({"id": "c1"}, {}):  # with the call's id, and without
            with self.subTest(sent=sent):
                seen = self._read([
                    {"type": "tool_use_start", "id": "c1", "name": "write"},
                    {"type": "tool_use_input", "partial_json": "{}", **sent},
                    RuntimeError("boom"),
                ], fails=True)
                self.assertEqual(seen.step.provider_tool_calls, 0)

    def test_a_cancel_is_never_lost_to_an_event_that_lands_with_it(self):
        async def drive(ticks):
            gate = asyncio.Event()

            async def provider():
                yield _t("one two ")
                await gate.wait()
                yield _t("three four ")
                await asyncio.sleep(0.2)
                yield DONE

            async def reader():
                async for _piece in ModelStep(provider(), still_live=lambda: True).pieces():
                    pass

            task = asyncio.create_task(reader())
            await asyncio.sleep(0.05)
            gate.set()
            for _ in range(ticks):
                await asyncio.sleep(0)
            task.cancel()
            await asyncio.wait({task}, timeout=5)
            return task.cancelled()

        for ticks in range(8):
            with self.subTest(ticks=ticks):
                self.assertTrue(asyncio.run(drive(ticks)))

    def test_a_reader_that_leaves_closes_the_provider(self):
        closed = []

        async def provider():
            try:
                yield _t("One two ")
                await asyncio.sleep(30)
            finally:
                closed.append(True)

        async def drive():
            step = ModelStep(provider(), still_live=lambda: True)
            pieces = step.pieces()
            await pieces.__anext__()
            await pieces.aclose()

        asyncio.run(asyncio.wait_for(drive(), 5))
        self.assertEqual(closed, [True])


class ModelFailureNoteTests(SimpleTestCase):
    def test_the_note_never_repeats_the_providers_words(self):
        note = model_failure_note(
            Exception('API error: 529 {"error": "internal-host-17 overloaded"}'),
        )
        self.assertIn("(HTTP 529)", note)
        self.assertNotIn("internal-host-17", note)

    def test_the_status_comes_from_the_response_when_there_is_one(self):
        exc = Exception("nope")
        exc.response = SimpleNamespace(status_code=401)
        self.assertIn("(HTTP 401)", model_failure_note(exc))

    def test_a_missing_key_says_so_instead_of_try_again(self):
        for text in (
            "Anthropic API key is not configured.",
            "No valid API keys configured for DeepSeek, Anthropic, Hugging Face, or OpenAI.",
        ):
            with self.subTest(text=text):
                note = model_failure_note(Exception(text))
                self.assertIn("no API key", note)
                self.assertNotIn("try again", note)

    def test_no_status_means_no_number(self):
        self.assertNotIn("HTTP", model_failure_note(Exception("took 4500 ms")))


class TokenStreamingSettingTests(SimpleTestCase):
    def test_streaming_is_on_unless_it_is_turned_off(self):
        with override_settings():
            del settings.KAZI_TOKEN_STREAMING
            self.assertTrue(token_streaming_enabled())
        with override_settings(KAZI_TOKEN_STREAMING=False):
            self.assertFalse(token_streaming_enabled())

    def test_the_window_is_the_one_the_frames_use(self):
        self.assertEqual(
            token_stream.STREAM_WINDOW_SECONDS, stream_protocol.V2_TEXT_WINDOW_SECONDS,
        )
