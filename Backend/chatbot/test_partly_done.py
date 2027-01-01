"""#221: the reply is there, but a save or a send of the turn did not land: the turn ends as partly done.

The real consumer, runner, coordinator, loop, tools, records and turn rows run here. Only the model is a fake, and
the HTTP call to the service that takes a message.
"""
import asyncio
from unittest.mock import AsyncMock, patch

import httpx
from asgiref.sync import sync_to_async
from django.db import DatabaseError

from chatbot import stream_reducer
from chatbot.history import decrypt_stored
from chatbot.kazi_messages import ORIGIN_TURN, persist_kazi_message
from chatbot.message_steps import steps_for_messages
from chatbot.models import Message
from chatbot.stream_v2_testkit import TERMINAL_TYPES, StreamV2TestCase, _response, _text, _tool
from chatbot.turn_runner import _turn_completed
from orchestration import turns
from orchestration.connectors.mailgun_connector import MailgunConnector
from orchestration.connectors.telegram_bot_connector import TelegramBotConnector
from orchestration.coordinator import LOOP_FAIL_REASONS, _end_unexpected_turn
from orchestration.endings import REASONS, OwnCalls
from orchestration.models import Turn, TurnToolCall
from orchestration.tasks import reap_lapsed_turns
from orchestration.tool_calls import record_tool_calls
from orchestration.tool_executor import execute_tool
from workflows.models import WorkflowTrigger
from workflows.test_handoff_step_details import set_up_here

ANN, BEN = ({"chat_id": chat, "message": "hi"} for chat in ("5", "6"))
MAIL = {"to": "a@example.com", "subject": "Hi", "text": "Hello"}
DAILY = {"description": "Morning weather", "steps": [{"id": "s1", "action": "get_weather", "params": {"city": "Nairobi"}}],
         "trigger_type": "schedule", "schedule": "0 9 * * *", "timezone": "Africa/Nairobi"}


def _say(text="All done."):
    return _response([_text(text)])


class PartlyDoneCase(StreamV2TestCase):
    validate_v2_frames = True

    def setUp(self):
        super().setUp()
        self.sent, self.answers = [], []
        mail = MailgunConnector()
        mail.api_key, mail.domain, mail.base_url = "fake-key", "example.com", "https://api.example.com/v3/example.com"
        tools = {"send_telegram_message": TelegramBotConnector(), "send_email": mail}

        async def post(client, url, **given):
            self.sent.append(url)
            answer = self.answers.pop(0) if self.answers else httpx.Response(200, json={
                "ok": True, "result": {"message_id": 42}, "id": "m1"})
            if isinstance(answer, Exception):
                raise answer
            answer.request = httpx.Request("POST", url)
            return answer

        self.execute_tool.side_effect = execute_tool
        for started in (patch("orchestration.tool_executor._get_connector_map", return_value=tools),
                        patch("orchestration.tool_schemas._configured_actions", return_value=set(tools)),
                        patch("orchestration.agent_loop._retry_backoff_seconds", return_value=0),
                        patch("orchestration.effects.READ_AT", (0, 0.01)),
                        patch.object(httpx.AsyncClient, "post", new=post)):
            started.start()
            self.addCleanup(started.stop)
        settings = self.settings(TELEGRAM_BOT_TOKEN="fake-token")  # nosec B106 - test fixture
        settings.enable()
        self.addCleanup(settings.disable)

    def _steps(self, *calls, reply="All done."):
        for call_id, name, given in calls:
            self.llm.queue(_response([_tool(call_id, name, given)], stop_reason="tool_use"))
        self.llm.queue(_say(reply))

    async def _until(self, comm, **found):
        self.assertTrue(await self._wait_for(Turn.objects.filter(**found).exists), await sync_to_async(
            lambda: list(Turn.objects.values_list("state", "end_reason")))())
        await self.runner.drain(timeout=15)
        return await self._drain(comm)

    def _talk(self, *said, ends=True):
        """Say each line once the turn of the one before it waits. Every frame, and the turn of the first line."""
        async def scenario():
            comm, _ = await self._connect(hello=True)
            frames = []
            for at, text in enumerate(said):
                await self._send(comm, text)
                last = at == len(said) - 1
                wanted = {"state": "paused"} if not last else {"state__in": ("completed", "failed", "cancelled")} if ends else {"state": "committing"}
                frames += await self._until(comm, **wanted)
            return frames

        frames = self._run(scenario())
        return frames, Turn.objects.order_by("created_at").first()

    def _terminals(self, frames, turn):
        return self._turn_frames(frames, turn_id=turn.pk, types=TERMINAL_TYPES)

    def _assert_partly_done(self, frames, turn, reason, reply="All done."):
        turn.refresh_from_db()
        self.assertEqual((turn.state, turn.end_reason, turn.partial), ("failed", reason, True))
        message = Message.objects.filter(turn=turn, member__User__username="kazi").latest("id")
        self.assertEqual(decrypt_stored(self.room, message)[0], reply)
        last, = self._terminals(frames, turn)
        self.assertEqual({key: last.get(key) for key in ("type", "reason_code", "partial", "final_message_id", "final_text")}, {
            "type": "turn.failed", "reason_code": reason, "partial": True, "final_message_id": message.id, "final_text": reply})
        self.assertEqual(self._kazi_texts()[-1], reply, "something was added after the reply")
        return message

    def _assert_done(self, frames, turn):
        turn.refresh_from_db()
        self.assertEqual((turn.state, turn.partial), ("completed", False))
        self.assertEqual([frame["type"] for frame in self._terminals(frames, turn)], ["turn.completed"])

    def _shown(self, frames, turn):
        """The steps as the open page has them, and as a reload gives them: call id, effect, made up for."""
        state = stream_reducer.empty_state()
        for frame in frames:
            state = stream_reducer.reduce(state, frame)
        live = [(key, tool.get("effect"), tool.get("settled")) for key, tool in state["turns"][str(turn.pk)]["tools"].items()]
        ids = list(Message.objects.filter(turn=turn).order_by("id").values_list("id", flat=True))
        found = steps_for_messages(self.room, ids, self.user.id)
        return live, [(step["call_id"], step.get("effect"), step.get("settled")) for key in ids for step in found.get(key, [])]


class PartlyDoneTests(PartlyDoneCase):
    def test_a_workflow_that_was_never_scheduled_is_not_all_done(self):
        set_up_here(self, "get_weather")
        self._steps(("w1", "handoff_to_workflow", DAILY), reply="It runs every morning.")
        with patch("workflows.creation.create_schedule_for_trigger", new=AsyncMock()):
            frames, turn = self._talk("@kazi every morning", "@kazi yes")

        self.assertFalse(WorkflowTrigger.objects.exclude(temporal_schedule_id="").exclude(temporal_schedule_id=None).exists())
        self._assert_partly_done(frames, turn, "effect_missing", "It runs every morning.")

    def test_a_message_that_fails_and_then_lands_is_done(self):
        self.answers = [httpx.ConnectError("no route")]
        self._steps(("a", "send_telegram_message", ANN), ("b", "send_telegram_message", ANN))
        frames, turn = self._talk("@kazi tell Ann")

        self.assertEqual(len(self.sent), 2)
        self._assert_done(frames, turn)
        live, saved = self._shown(frames, turn)
        self.assertEqual(live, [("a", "failed", True), ("b", "accepted", None)])
        self.assertEqual(saved, live)

    def test_a_message_to_someone_else_or_with_other_words_does_not_make_up_for_it(self):
        for other in (BEN, {**ANN, "message": "hi again"}):
            with self.subTest(other):
                Turn.objects.all().delete()
                self.answers = [httpx.Response(400, json={"ok": False, "description": "Bad Request: chat not found"})]
                self._steps(("a", "send_telegram_message", ANN), ("b", "send_telegram_message", other))
                frames, turn = self._talk("@kazi tell them")
                self._assert_partly_done(frames, turn, "effect_failed")
                live, saved = self._shown(frames, turn)
                self.assertEqual(live, [("a", "failed", None), ("b", "accepted", None)])
                self.assertEqual(saved, live)

    def test_a_send_without_a_clear_answer_is_told_as_such(self):
        self.answers = [httpx.ReadTimeout("late")]
        self._steps(("a", "send_telegram_message", ANN))
        frames, turn = self._talk("@kazi tell Ann")
        self._assert_partly_done(frames, turn, "effect_unknown")

    def test_a_send_that_failed_is_told_also_when_kazi_said_nothing(self):
        self.answers = [httpx.ConnectError("no route")]
        self._steps(("a", "send_telegram_message", ANN), reply="")
        before = self._kazi_texts()
        frames, turn = self._talk("@kazi tell Ann")
        self.assertEqual((turn.state, turn.end_reason, turn.partial), ("failed", "effect_failed", True))
        self.assertEqual(self._kazi_texts(), before)
        last, = self._terminals(frames, turn)
        self.assertEqual({key: value for key, value in last.items() if key not in ("v", "turn_id", "seq")}, {
            "type": "turn.failed", "reason_code": "effect_failed", "partial": True, "final_text": ""})

    def test_a_run_knows_its_own_calls_also_when_the_record_is_down(self):
        self.answers = [httpx.ConnectError("no route")]
        self._steps(("a", "send_telegram_message", ANN))
        with patch("orchestration.coordinator.record_from_event", side_effect=DatabaseError("down")), \
                patch("orchestration.endings._from_rows", side_effect=DatabaseError("down")):
            frames, turn = self._talk("@kazi tell Ann")
            self._assert_partly_done(frames, turn, "effect_failed")
            Turn.objects.all().delete()
            self._steps(("b", "send_telegram_message", ANN))
            self._assert_done(*self._talk("@kazi tell Ann"))
        self.assertFalse(TurnToolCall.objects.exists())

    def test_an_ending_that_fails_once_is_written_with_what_the_run_still_knows(self):
        self.answers = [httpx.ConnectError("no route")]
        self._steps(("a", "send_telegram_message", ANN))
        with patch("orchestration.coordinator.record_from_event", side_effect=DatabaseError("down")), \
                patch("orchestration.coordinator.afinalize_turn", side_effect=DatabaseError("down")):
            frames, turn = self._talk("@kazi tell Ann")
        turn.refresh_from_db()
        self.assertEqual((turn.state, turn.end_reason, turn.partial), ("failed", "effect_failed", True))
        self.assertEqual([frame["reason_code"] for frame in self._terminals(frames, turn)], ["effect_failed"])

    def test_a_call_that_could_not_be_noted_leaves_the_ending_to_the_record(self):
        self.answers = [httpx.ConnectError("no route")]
        self._steps(("a", "send_telegram_message", ANN))
        with patch("orchestration.endings.effect_of", side_effect=RuntimeError("broken")):
            frames, turn = self._talk("@kazi tell Ann")
        self._assert_partly_done(frames, turn, "effect_failed")

    def _asks_in_between(self, *more):
        """A message to Ann fails, an email asks first and goes out after the yes."""
        self.answers = [httpx.ConnectError("no route")]
        self._steps(("a", "send_telegram_message", ANN), ("m", "send_email", MAIL), *more)

    def test_what_failed_before_a_question_still_counts_after_the_yes(self):
        self._asks_in_between()
        frames, turn = self._talk("@kazi tell Ann and mail her", "@kazi yes")
        self.assertEqual(len(self.sent), 2)
        self._assert_partly_done(frames, turn, "effect_failed")

    def test_what_failed_before_a_question_can_be_made_up_for_after_the_yes(self):
        self._asks_in_between(("b", "send_telegram_message", ANN))
        frames, turn = self._talk("@kazi tell Ann and mail her", "@kazi yes")
        self._assert_done(frames, turn)
        live, saved = self._shown(frames, turn)
        self.assertEqual(live, [("a", "failed", True), ("m", "accepted", None), ("b", "accepted", None)])
        self.assertEqual(saved, live)

    def test_a_no_ends_the_turn_as_stopped_and_the_line_about_the_send_stays(self):
        self.answers = [httpx.ReadTimeout("late")]
        self._steps(("a", "send_telegram_message", ANN), ("m", "send_email", MAIL))
        frames, turn = self._talk("@kazi tell Ann and mail her", "@kazi no")
        self.assertEqual(len(self.sent), 1)
        self.assertEqual(turn.state, "cancelled")
        self.assertEqual([frame["type"] for frame in self._terminals(frames, turn)], ["turn.cancelled"])
        for steps in self._shown(frames, turn):
            self.assertIn(("a", "unknown", None), steps)

    def test_a_resumed_turn_whose_record_cannot_be_read_waits_for_the_cleanup(self):
        self._asks_in_between()
        with patch("orchestration.endings._from_rows", side_effect=DatabaseError("down")):
            frames, turn = self._talk("@kazi tell Ann and mail her", "@kazi yes", ends=False)
            self.assertEqual(self._terminals(frames, turn), [])
            self.assertFalse(turns.reap_turn(turn, require_lapsed=False))
        turn.refresh_from_db()
        self.assertEqual(turn.state, "committing")
        self.assertTrue(turns.reap_turn(turn, require_lapsed=False))
        turn.refresh_from_db()
        self.assertEqual((turn.state, turn.end_reason), ("failed", "effect_failed"))
        self.assertEqual(self._kazi_texts()[-1], "All done.")

    def test_reading_and_a_command_that_fails_end_as_before(self):
        self._steps(("a", "get_weather", {"city": "Paris"}), ("c", "run_command", {"command": "false"}))
        self.execute_tool.side_effect = None
        self.execute_tool.return_value = {"status": "error", "message": "no"}
        frames, turn = self._talk("@kazi look")
        self._assert_done(frames, turn)
        self.assertEqual(self._shown(frames, turn)[0], [("a", None, None), ("c", None, None)])

    def test_nothing_runs_a_partly_done_turn_again(self):
        self.answers = [httpx.ConnectError("no route")]
        self._steps(("a", "send_telegram_message", ANN))
        _, turn = self._talk("@kazi tell Ann")
        sent, asked, said = len(self.sent), len(self.llm.calls), len(self._kazi_texts())

        async def scenario():
            await sync_to_async(reap_lapsed_turns)()
            await self.runner.submit(self.room.id, self.user.id)
            await self.runner.drain(timeout=15)

        self._run(scenario())
        self.assertEqual((len(self.sent), len(self.llm.calls), len(self._kazi_texts())), (sent, asked, said))
        turn.refresh_from_db()
        self.assertEqual((Turn.objects.count(), turn.state, turn.end_reason), (1, "failed", "effect_failed"))

    def test_only_an_ending_with_its_reply_releases_a_waiting_stop_notice(self):
        found = {}
        for reason in (*sorted(REASONS), "error", "shutdown", "reply_not_saved"):
            turn = self._create_turn("failed", end_reason=reason, partial=True)
            found[reason] = _turn_completed(str(turn.pk))
        self.assertEqual(found, {"effect_failed": True, "effect_missing": True, "effect_unknown": True,
                                 "error": False, "shutdown": False, "reply_not_saved": False})
        self.assertFalse(REASONS & set(LOOP_FAIL_REASONS))


class AfterARestartTests(PartlyDoneCase):
    """The reply is saved, then the process goes. Whoever ends the turn says what the normal ending would have said."""

    PATHS = ("finalize", "reap", "runner", "coordinator")

    def _saved_turn(self, *effects):
        Turn.objects.all().delete()  # a person has one turn at work in a room
        turn = self._create_turn("committing")
        record_tool_calls(turn.pk, self.room, [
            {"call_id": f"c{at}", "name": "send_telegram_message", "input": {**ANN, "message": f"hi {at}"},
             "result": {"status": "success" if word == "accepted" else "error", "effect": word}}
            for at, word in enumerate(effects)])
        reply = persist_kazi_message(self.room, content="All done.", origin=ORIGIN_TURN, turn=turn.pk, broadcast=False)
        return turn, reply

    async def _end(self, path, turn):
        ref = turns.TurnRef(id=str(turn.pk), version=turn.version, state="committing")
        if path == "finalize":
            return await turns.afinalize_turn(ref.id, ref.version, reply_saved=True)
        if path == "reap":
            return await sync_to_async(turns.reap_turn)(turn, require_lapsed=False)
        if path == "runner":
            return await self.runner._end_still_running(ref, end_reason="shutdown", partial=True, room_id=self.room.id)
        return await _end_unexpected_turn({"ref": ref, "settled": False}, {}, "cancelled", room_id=self.room.id)

    def _ended(self, path, *effects, broken=False):
        """The row, its last frames and everything Kazi said, after one path ended a turn with these calls."""
        turn, reply = self._saved_turn(*effects)
        before = len(self._kazi_texts())

        async def scenario():
            comm, _ = await self._connect(hello=True)
            await self._end(path, turn)
            return await self._drain(comm)

        if broken:
            with patch("orchestration.endings._from_rows", side_effect=DatabaseError("down")):
                frames = self._run(scenario())
        else:
            frames = self._run(scenario())
        turn.refresh_from_db()
        self.assertEqual(len(self._kazi_texts()), before, "a notice was added to a reply that is there")
        told = [(f["type"], f.get("reason_code"), f.get("partial"), f["final_message_id"] == reply.id)
                for f in self._terminals(frames, turn)]
        return (turn.state, turn.end_reason if turn.state == "failed" else "", bool(turn.partial)), told

    def test_each_path_ends_the_turn_as_its_calls_say(self):
        for path in self.PATHS:
            for effects, reason in ((("failed", "unknown"), "effect_unknown"), (("missing", "accepted"), "effect_missing"),
                                    (("accepted",), ""), ((), "")):
                with self.subTest(path, effects=effects):
                    row, told = self._ended(path, *effects)
                    self.assertEqual(row, ("failed", reason, True) if reason else ("completed", "", False))
                    if path != "finalize":  # its caller sends the frame
                        self.assertEqual(told, [("turn.failed", reason, True, True)] if reason
                                         else [("turn.completed", None, None, True)])

    def test_no_path_ends_a_turn_whose_calls_it_cannot_read(self):
        for path in self.PATHS:
            with self.subTest(path):
                row, told = self._ended(path, "failed", broken=True)
                self.assertEqual((row[0], told), ("committing", []))

    def test_a_shutdown_tells_what_the_run_still_knows(self):
        turn, _ = self._saved_turn()
        own = OwnCalls()
        own.add(self.room, {"id": "a", "name": "send_telegram_message", "input": ANN,
                            "result": {"status": "error", "effect": "failed"}}, [])
        ref = turns.TurnRef(id=str(turn.pk), version=turn.version, state="committing")
        self._run(_end_unexpected_turn({"ref": ref, "settled": False}, {"own_calls": own}, "cancelled", room_id=self.room.id))
        turn.refresh_from_db()
        self.assertEqual((turn.state, turn.end_reason), ("failed", "effect_failed"))

    def _late(self, interrupt):
        """The runner's write is held until it gave up waiting, or was told to stop. Then it lands."""
        turn, reply = self._saved_turn("failed")
        real = turns.afinalize_turn

        async def scenario():
            held, reached = asyncio.Event(), asyncio.Event()

            async def slow(*args, **kwargs):
                reached.set()
                await held.wait()
                return await real(*args, **kwargs)

            comm, _ = await self._connect(hello=True)
            self.runner._shutdown_deadline = None if interrupt else asyncio.get_running_loop().time() + 0.05
            with patch("orchestration.turns.afinalize_turn", new=slow):
                ending = asyncio.ensure_future(self._end("runner", turn))
                await asyncio.wait_for(reached.wait(), 5)
                if interrupt:
                    ending.cancel()
                    await asyncio.sleep(0)
                    held.set()
                    with self.assertRaises(asyncio.CancelledError):
                        await ending
                else:
                    self.assertFalse(await ending)
                    held.set()
                frames = await self._drain(comm, done=lambda seen: bool(self._terminals(seen, turn)), timeout=3)
            self.runner._shutdown_deadline = None
            return frames

        last, = self._terminals(self._run(scenario()), turn)
        self.assertEqual((last["type"], last.get("reason_code"), last["final_message_id"]), ("turn.failed", "effect_failed", reply.id))

    def test_a_write_that_lands_late_still_tells_how_the_turn_ended(self):
        self._late(interrupt=False)

    def test_a_write_that_lands_after_a_stop_still_tells_how_the_turn_ended(self):
        self._late(interrupt=True)
