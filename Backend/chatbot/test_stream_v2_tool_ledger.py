"""217a-2b-4: the tool ledger on v2, and ``turn.started`` before the first model call.

The consumer tests drive the real routing, consumer, runner, coordinator, agent
loop and Turn rows through ``WebsocketCommunicator``; only the model, the
executor and (where a test says so) the channel layer are replaced. The
adapter tests feed the v2 adapter the loop's own event shapes for sites a
socket test cannot reach cheaply (an expired pause, a restart).
"""
from __future__ import annotations

import asyncio
import json
from contextlib import nullcontext
from types import SimpleNamespace
from unittest.mock import patch

from asgiref.sync import sync_to_async
from channels.layers import get_channel_layer
from django.test import SimpleTestCase

from chatbot.models import Message
from chatbot.stream_protocol import TurnEvent, V2Adapter
from chatbot.stream_v2_testkit import (
    TERMINAL_TYPES,
    GatedLayer,
    StreamV2TestCase,
    _response,
    _text,
    _tool,
)
from chatbot import stream_reducer
from chatbot.message_steps import steps_for_messages
from orchestration import turn_leases
from orchestration.agent_loop import AgentEvent, _dispatch_event, _non_run_event
from orchestration.models import Turn, TurnToolCall

SECRET = "sk-ant-api03-" + "Q7x" * 12
OUTPUT_MARKER = "OUTPUT-BODY-MARKER-7f3a"
STARTED_KEYS = {"v", "type", "turn_id", "seq", "call_id", "name", "kind", "summary"}
RESULT_KEYS = {"v", "type", "turn_id", "seq", "call_id", "status", "duration_ms"}
PROVIDER_PAIR = (
    {"call_id": "server-1", "name": "web_search", "kind": "provider",
     "summary": "3 web search request(s) on the provider"},
    {"call_id": "server-1", "status": "ok", "duration_ms": None},
)


def _search_usage(count):
    return {
        "input_tokens": 10, "output_tokens": 5,
        "server_tool_use": {"web_search_requests": count},
    }


def _tool_frames(frames, turn_id):
    return [
        f for f in frames
        if f.get("turn_id") == str(turn_id)
        and f.get("type") in ("tool.started", "tool.result")
    ]


def assert_pairing(test, frames):
    """Every result follows exactly one started for its id; a started gets at most one result."""
    started = {}
    results = {}
    for frame in frames:
        call_id = frame.get("call_id")
        if frame["type"] == "tool.started":
            started[call_id] = started.get(call_id, 0) + 1
            test.assertEqual(started[call_id], 1, frames)
        elif frame["type"] == "tool.result":
            test.assertEqual(started.get(call_id), 1, frames)
            results[call_id] = results.get(call_id, 0) + 1
            test.assertEqual(results[call_id], 1, frames)


class ToolLedgerTestCase(StreamV2TestCase):
    async def _turn(self, comm, text="@kazi go", *, state="completed"):
        await self._send(comm, text)
        self.assertTrue(await self._wait_for(
            lambda: Turn.objects.filter(state=state).exists(),
        ))
        await self.runner.drain(timeout=15)
        turn = await sync_to_async(lambda: Turn.objects.filter(state=state).get())()
        frames = await self._drain(
            comm,
            done=lambda seen: bool(self._turn_frames(
                seen, turn_id=turn.pk, types=TERMINAL_TYPES | {"turn.paused"},
            )),
        )
        return turn, frames

    def _one_turn(self, *responses):
        self.llm.queue(*responses)

        async def scenario():
            comm, _ = await self._connect(hello=True)
            return await self._turn(comm)

        return self._run(scenario())


class TurnStartedTimingTests(ToolLedgerTestCase):
    def test_turn_started_is_on_the_socket_while_the_first_model_call_is_held(self):
        entered = asyncio.Event()
        release = asyncio.Event()

        async def before(n):
            if n == 1:
                entered.set()
                await release.wait()

        self.llm.before_call = before
        self.llm.queue(_response([_text("Hello.")]))

        async def scenario():
            comm, _ = await self._connect(hello=True)
            await self._send(comm, "@kazi hello")
            await asyncio.wait_for(entered.wait(), timeout=8)
            seen = await self._wait_for_socket(
                comm, lambda f: f.get("type") == "turn.started",
            )
            held = await self._drain(comm)
            release.set()
            await self._wait_for(lambda: Turn.objects.filter(state="completed").exists())
            await self.runner.drain(timeout=15)
            rest = await self._drain(comm)
            return seen, held, held + rest

        seen, held, frames = self._run(scenario())
        self.assertTrue(seen, f"no turn.started while the model call was held: {held}")
        turn = Turn.objects.get(state="completed")
        held_turn = self._turn_frames(held, turn_id=turn.pk)
        self.assertEqual([f["type"] for f in held_turn], ["turn.started"], held)
        started = held_turn[0]
        self.assertEqual(started["seq"], 0)
        self.assertEqual(started["user"], self.user.username)
        self.assertIn("persona", started)
        self.assertIsNone(started["persona"])
        self.assertEqual(started["request_message_id"], Message.objects.get(
            turn_id=turn.pk, member=self.member,
        ).id)
        all_turn = self._turn_frames(frames, turn_id=turn.pk)
        self.assertEqual(
            [f["type"] for f in all_turn].count("turn.started"), 1, all_turn,
        )
        self._assert_contiguous(self, all_turn)

    def test_an_approval_reply_continuing_a_pause_sends_resumed_and_no_started(self):
        self.llm.queue(
            _response(
                [_tool("e1", "send_email", {"to": "a@example.com", "body": "hi"})],
                stop_reason="tool_use",
            ),
            _response([_text("Sent.")]),
        )

        async def scenario():
            comm, _ = await self._connect(hello=True)
            paused, _before = await self._turn(comm, "@kazi send it", state="paused")
            await self._send(comm, "@kazi yes")
            self.assertTrue(await self._wait_for(
                lambda: Turn.objects.filter(pk=paused.pk, state="completed").exists(),
            ))
            await self.runner.drain(timeout=15)
            after = await self._drain(
                comm,
                done=lambda seen: bool(self._turn_frames(
                    seen, turn_id=paused.pk, types=TERMINAL_TYPES,
                )),
            )
            return paused, after

        paused, after = self._run(scenario())
        # 217a-2b-5d (#358, ruling A): the adopted "yes" sends no frames of
        # its own, so every turn frame after it belongs to the paused turn.
        self.assertEqual(
            {f["turn_id"] for f in self._turn_frames(after)}, {str(paused.pk)},
            after,
        )
        self.assertEqual(
            self._turn_frames(after, types={"turn.started"}), [], after,
        )
        resumed = self._turn_frames(after, turn_id=paused.pk, types={"turn.resumed"})
        self.assertEqual(len(resumed), 1, after)


class ToolLedgerTests(ToolLedgerTestCase):
    def test_a_dispatched_call_renders_started_then_result_with_its_fields(self):
        entered = asyncio.Event()
        release = asyncio.Event()
        on_socket = {}

        async def executor(name, tool_input, context):
            entered.set()
            await release.wait()
            return {"status": "success", "temperature": 22}

        self.execute_tool.side_effect = executor
        self.llm.queue(
            _response([_tool("t1", "get_weather", {"city": "Paris"})], stop_reason="tool_use"),
            _response([_text("Sunny.")]),
        )

        async def scenario():
            comm, _ = await self._connect(hello=True)
            await self._send(comm, "@kazi go")
            await asyncio.wait_for(entered.wait(), timeout=8)
            on_socket["seen"] = await self._wait_for_socket(
                comm,
                lambda f: f.get("type") == "tool.started" and f.get("call_id") == "t1",
                timeout=1.0,
            )
            release.set()
            self.assertTrue(await self._wait_for(
                lambda: Turn.objects.filter(state="completed").exists(),
            ))
            await self.runner.drain(timeout=15)
            turn = await sync_to_async(
                lambda: Turn.objects.filter(state="completed").get(),
            )()
            frames = await self._drain(
                comm,
                done=lambda seen: bool(self._turn_frames(
                    seen, turn_id=turn.pk, types=TERMINAL_TYPES,
                )),
            )
            return turn, frames

        turn, frames = self._run(scenario())
        self.assertTrue(
            on_socket["seen"], "the executor ran before tool.started reached the socket",
        )
        tool = _tool_frames(frames, turn.pk)
        self.assertEqual([f["type"] for f in tool], ["tool.started", "tool.result"], frames)
        started, result = tool
        self.assertEqual(set(started), STARTED_KEYS, started)
        self.assertEqual(
            (started["call_id"], started["name"], started["kind"], started["summary"]),
            ("t1", "get_weather", "tool", "city: Paris"),
        )
        self.assertTrue(RESULT_KEYS <= set(result) <= RESULT_KEYS | {"receipt_id"}, result)
        self.assertEqual((result["call_id"], result["status"]), ("t1", "ok"))
        self.assertIsInstance(result["duration_ms"], int)
        row = TurnToolCall.objects.get(turn_id=turn.pk, call_id="t1")
        self.assertEqual(result["status"], row.status)
        self.assertEqual(result.get("receipt_id"), row.receipt_id)
        types = [f["type"] for f in self._turn_frames(frames, turn_id=turn.pk)]
        self.assertLess(types.index("tool.result"), types.index("part.started"))

    def test_a_secret_in_a_call_never_reaches_the_v2_stream_and_summary_is_capped(self):
        turn, frames = self._one_turn(
            _response([_tool("t1", "get_weather", {
                "city": "Paris",
                "note": f"use token {SECRET} please\nthen stop",
                "token": SECRET, "auth": SECRET, "detail": "x" * 600,
            })], stop_reason="tool_use"),
            _response([_text("Sunny.")]),
        )
        started = [f for f in _tool_frames(frames, turn.pk) if f["type"] == "tool.started"]
        self.assertTrue(started, frames)
        for frame in started:
            with self.subTest(frame=frame["type"]):
                self.assertLessEqual(len(frame["summary"]), 120)
                self.assertNotIn("\n", frame["summary"])
        wire = json.dumps(frames)
        self.assertNotIn(SECRET, wire)
        self.assertNotIn(SECRET[:24], wire)
        self.assertNotIn("x" * 200, wire)
        self.assertNotIn("token:", wire)
        self.assertNotIn("auth:", wire)
        self.assertIn("city: Paris", started[0]["summary"])
        from chatbot.stream_protocol import tool_summary

        summary = tool_summary({"command": f"echo {SECRET}\necho done"})
        self.assertEqual(summary, "command: echo [REDACTED SECRET] echo done")

    def test_a_tools_output_never_appears_in_any_v2_frame(self):
        self.execute_tool.return_value = {
            "status": "success", "data": {"report": OUTPUT_MARKER},
        }
        turn, frames = self._one_turn(
            _response([_tool("t1", "get_weather", {"city": "Paris"})], stop_reason="tool_use"),
            _response([_text("Done.")]),
        )
        self.assertEqual(
            [f["type"] for f in _tool_frames(frames, turn.pk)],
            ["tool.started", "tool.result"], frames,
        )
        self.assertNotIn(OUTPUT_MARKER, json.dumps(frames))

    def test_each_call_in_a_parallel_batch_reports_its_own_duration(self):
        async def executor(name, tool_input, context):
            await asyncio.sleep(0.5 if tool_input.get("city") == "Slow" else 0)
            return {"status": "success"}

        self.execute_tool.side_effect = executor
        turn, frames = self._one_turn(
            _response(
                [_tool("fast", "get_weather", {"city": "Fast"}),
                 _tool("slow", "get_weather", {"city": "Slow"})],
                stop_reason="tool_use",
            ),
            _response([_text("Done.")]),
        )
        durations = {
            f["call_id"]: f["duration_ms"]
            for f in _tool_frames(frames, turn.pk) if f["type"] == "tool.result"
        }
        self.assertEqual(set(durations), {"fast", "slow"}, frames)
        self.assertIsInstance(durations["fast"], int)
        self.assertIsInstance(durations["slow"], int)
        self.assertLess(durations["fast"], 200)
        self.assertGreaterEqual(durations["slow"] - durations["fast"], 300)

    def test_a_lease_lost_after_dispatch_gives_each_call_a_not_run_result(self):
        self.llm.queue(
            _response(
                [_tool("c1", "get_weather", {"city": "Paris"}),
                 _tool("c2", "get_weather", {"city": "Rome"})],
                stop_reason="tool_use",
            ),
            _response([_text("unused")]),
        )

        async def scenario():
            comm, _ = await self._connect(hello=True)
            layer = get_channel_layer()
            gated = GatedLayer(
                SimpleNamespace(group_send=layer.group_send),
            ).gate(contains_type="tool.started", nth=2, mode="block")
            with patch.object(layer, "group_send", gated.group_send):
                await self._send(comm, "@kazi weather")
                try:
                    # On a tree with no ledger frames the gate cannot fire;
                    # the ledger assertions below are then the failure.
                    await asyncio.wait_for(gated.started.wait(), timeout=5)
                except asyncio.TimeoutError:
                    pass
                turn = await sync_to_async(lambda: Turn.objects.get())()
                turn_leases._FENCED_TURNS.add(str(turn.pk))
                gated.release.set()
                frames = await self._drain(comm, timeout=8)
                await self.runner.drain(timeout=15)
                frames += await self._drain(comm)
            return turn, frames

        turn, frames = self._run(scenario())
        self.execute_tool.assert_not_awaited()
        tool = _tool_frames(frames, turn.pk)
        assert_pairing(self, tool)
        results = {f["call_id"]: f for f in tool if f["type"] == "tool.result"}
        self.assertEqual(set(results), {"c1", "c2"}, frames)
        for call_id, frame in results.items():
            with self.subTest(call_id=call_id):
                self.assertEqual(
                    frame.get("not_run_reason"), "the turn ended before this call started",
                )
                self.assertEqual(frame["status"], "skipped")
                self.assertIsNone(frame["duration_ms"])

    def test_an_approved_resume_sends_tool_started_before_the_executor_runs(self):
        entered = asyncio.Event()
        release = asyncio.Event()
        state = {}

        async def executor(name, tool_input, context):
            entered.set()
            await release.wait()
            return {"status": "success"}

        self.execute_tool.side_effect = executor
        self.llm.queue(
            _response(
                [_tool("e1", "send_email", {"to": "a@example.com", "body": "hi"})],
                stop_reason="tool_use",
            ),
            _response([_text("Sent.")]),
        )

        async def scenario():
            comm, _ = await self._connect(hello=True)
            paused, before = await self._turn(comm, "@kazi send it", state="paused")
            await self._send(comm, "@kazi yes")
            await asyncio.wait_for(entered.wait(), timeout=8)
            state["on_socket"] = await self._wait_for_socket(
                comm,
                lambda f: f.get("type") == "tool.started" and f.get("call_id") == "e1",
                timeout=1.0,
            )
            release.set()
            self.assertTrue(await self._wait_for(
                lambda: Turn.objects.filter(pk=paused.pk, state="completed").exists(),
            ))
            await self.runner.drain(timeout=15)
            after = await self._drain(comm)
            return paused, before, after

        paused, before, after = self._run(scenario())
        self.assertTrue(state["on_socket"], after)
        self.assertEqual(_tool_frames(before, paused.pk), [], before)
        tool = _tool_frames(after, paused.pk)
        self.assertEqual([f["type"] for f in tool], ["tool.started", "tool.result"], after)
        self.assertEqual(tool[0]["kind"], "tool")
        self.assertEqual(tool[1]["status"], "ok")
        row = TurnToolCall.objects.get(turn_id=paused.pk, call_id="e1")
        self.assertIsNotNone(row.receipt_id)
        self.assertEqual(tool[1].get("receipt_id"), row.receipt_id)
        self._assert_contiguous(self, self._turn_frames(before + after, turn_id=paused.pk))

    def test_a_provider_search_is_a_provider_pair_under_the_stored_rows_call_id(self):
        turn, frames = self._one_turn(
            _response([_text("Found it.")], usage=_search_usage(2)),
        )
        tool = _tool_frames(frames, turn.pk)
        self.assertEqual([f["type"] for f in tool], ["tool.started", "tool.result"], frames)
        started, result = tool
        row = TurnToolCall.objects.get(turn_id=turn.pk, provenance="provider")
        self.assertEqual(started["call_id"], row.call_id)
        self.assertEqual(result["call_id"], row.call_id)
        self.assertEqual((started["kind"], started["name"]), ("provider", "web_search"))
        self.assertIn("2", started["summary"])
        self.assertNotIn("parent_call_id", started)
        self.assertEqual(result["status"], row.status)

    def test_delegate_sub_calls_and_searches_render_pairs_under_the_delegate(self):
        self.llm.queue(
            _response(
                [_tool("d1", "delegate_task", {"task": "check the weather"})],
                stop_reason="tool_use",
            ),
            _response(
                [_tool("s1", "get_weather", {"city": "Oslo"})],
                stop_reason="tool_use", usage=_search_usage(1),
            ),
            _response([_text("Oslo is cold.")]),
            _response([_text("It is cold in Oslo.")]),
        )

        async def scenario():
            comm, _ = await self._connect(hello=True)
            return await self._turn(comm)

        turn, frames = self._run(scenario())
        tool = _tool_frames(frames, turn.pk)
        assert_pairing(self, tool)
        order = [(f["type"], f["call_id"]) for f in tool]
        self.assertTrue(order, frames)
        self.assertEqual(order[0], ("tool.started", "d1"), order)
        self.assertEqual(order[-1], ("tool.result", "d1"), order)
        inner = tool[1:-1]
        by_type = {}
        for frame in inner:
            by_type.setdefault(frame["type"], []).append(frame)
        sub = [f for f in by_type.get("tool.started", []) if f["call_id"] == "s1"]
        self.assertEqual(len(sub), 1, order)
        self.assertEqual(sub[0]["parent_call_id"], "d1")
        self.assertEqual(sub[0]["summary"], "city: Oslo")
        search = [f for f in by_type.get("tool.started", []) if f["kind"] == "provider"]
        self.assertEqual(len(search), 1, order)
        self.assertEqual(search[0]["parent_call_id"], "d1")
        rows = {
            row.call_id: row for row in TurnToolCall.objects.filter(turn_id=turn.pk)
        }
        self.assertIn(search[0]["call_id"], rows)
        self.assertEqual(rows[search[0]["call_id"]].parent_call_id, "d1")
        results = {f["call_id"]: f for f in by_type.get("tool.result", [])}
        self.assertEqual(results["s1"]["status"], rows["s1"].status)
        self.assertIsNone(results["s1"]["duration_ms"])

    def test_a_real_save_reads_the_same_live_and_reloaded_also_inside_a_helper(self):
        from orchestration.tool_executor import execute_tool

        # Long and indented: the record keeps a shorter text, and both sides must cut the same one.
        packing = "Packing list:\n" + "\n".join(" " * 20 + "- thing" for _ in range(12))
        with patch("orchestration.agent_loop.execute_tool", new=execute_tool):
            turn, frames = self._one_turn(
                _response([_tool("n1", "create_note", {"content": "Rent is due", "note_type": "insight"})], stop_reason="tool_use"),
                _response([_tool("d1", "delegate_task", {"task": "save another"})], stop_reason="tool_use"),
                _response([_tool("s1", "create_note", {"content": packing, "note_type": "insight"})], stop_reason="tool_use"),
                _response([_text("Saved it.")]),
                _response([_text("Both are saved.")]),
            )
        state = stream_reducer.empty_state()
        for frame in frames:
            state = stream_reducer.reduce(state, frame)
        live = state["turns"][str(turn.pk)]
        saved = steps_for_messages(turn.room, [live["final_message_id"]], self.user.id)[live["final_message_id"]]
        shown = {key: (tool.get("effect"), tool.get("target")) for key, tool in live["tools"].items()}
        self.assertEqual((shown["n1"], shown["d1"], shown["s1"][0]), (("verified", "Rent is due"), (None, None), "verified"))
        self.assertTrue(shown["s1"][1].startswith("Packing list: - thing"), shown["s1"])
        self.assertEqual({step["call_id"]: (step.get("effect"), step.get("target")) for step in saved}, shown)

    def test_a_saved_reply_has_the_same_steps_as_the_live_one(self):
        turn, frames = self._one_turn(
            _response([_tool("t1", "get_weather", {"city": "Paris"})], stop_reason="tool_use", usage=_search_usage(1)),
            _response([_tool("d1", "delegate_task", {"task": "check the weather"})], stop_reason="tool_use"),
            _response([_tool("s1", "get_weather", {"city": "Oslo"})], stop_reason="tool_use"),
            _response([_text("Half of the re")], stop_reason="max_tokens"),
            _response([_text("The helper stopped early.")]),
        )
        state = stream_reducer.empty_state()
        for frame in frames:
            state = stream_reducer.reduce(state, frame)
        live = state["turns"][str(turn.pk)]
        saved = steps_for_messages(turn.room, [live["final_message_id"]])[live["final_message_id"]]
        shown = ("name", "kind", "status", "parent_call_id", "exit_code", "stopped_early")
        self.assertEqual(
            [(step["call_id"], {key: step[key] for key in shown if step.get(key) is not None}) for step in saved],
            [(call_id, {key: tool[key] for key in shown if tool.get(key) is not None}) for call_id, tool in live["tools"].items()],
        )
        self.assertEqual({step["call_id"]: step.get("stopped_early") for step in saved if step["name"] == "delegate_task"}, {"d1": True})
        self.assertEqual(len(saved), 4, saved)

    def _history(self, broken=False, reader=None):
        self.llm.queue(
            _response([_tool("t1", "get_weather", {"city": "Paris"})], stop_reason="tool_use"), _response([_text("Sunny.")]),
        )

        async def scenario():
            comm, _ = await self._connect(hello=True)
            await self._turn(comm)
            if reader:
                comm, _ = await self._connect(reader, hello=True)
            with patch("chatbot.message_steps.steps_for_messages", side_effect=RuntimeError("down")) if broken else nullcontext():
                await comm.send_json_to({"command": "fetch_messages", "chatid": str(self.room.id)})
                await self._wait_for_socket(comm, lambda f: f.get("type") == "messages")
            return [f for f in await self._drain(comm) if f.get("type") == "messages"]

        pages = self._run(scenario())
        self.assertEqual(len(pages), 1)
        found = pages[0]
        self.assertNotIn("Paris", json.dumps(found))
        return {m["content"]: [step["name"] for step in m["steps"]] if "steps" in m else None
                for m in found["messages"] if m["content"] in ("@kazi go", "Sunny.")}

    def test_history_gives_a_reply_its_steps_and_nothing_else_any(self):
        self.assertEqual(self._history(), {"@kazi go": None, "Sunny.": ["get_weather"]})

    def test_another_member_reads_the_same_steps_and_nothing_the_tool_was_given(self):
        self.room.participants.add(self.other_member)
        self.assertEqual(self._history(reader=self.other), {"@kazi go": None, "Sunny.": ["get_weather"]})

    def test_history_still_comes_when_the_steps_cannot_be_read(self):
        with self.assertLogs("chatbot.message_steps", level="ERROR"):
            self.assertEqual(self._history(broken=True), {"@kazi go": None, "Sunny.": None})

    def test_pairing_holds_over_a_multi_tool_session_and_nothing_follows_the_terminal(self):
        self.llm.queue(
            _response(
                [_tool("a1", "get_weather", {"city": "Paris"}),
                 _tool("a2", "get_weather", {"city": "Rome"})],
                stop_reason="tool_use", usage=_search_usage(1),
            ),
            _response(
                [_text("One more."), _tool("b1", "request_more_budget", {"reason": "more"}),
                 _tool("b2", "get_weather", {"city": "Oslo"})],
                stop_reason="tool_use",
            ),
        )

        async def scenario():
            comm, _ = await self._connect(hello=True)
            return await self._turn(comm, state="paused")

        turn, frames = self._run(scenario())
        turn_frames = self._turn_frames(frames, turn_id=turn.pk)
        tool = _tool_frames(frames, turn.pk)
        assert_pairing(self, tool)
        started_ids = [f["call_id"] for f in tool if f["type"] == "tool.started"]
        result_ids = [f["call_id"] for f in tool if f["type"] == "tool.result"]
        self.assertEqual(sorted(started_ids), sorted(result_ids), tool)
        self.assertTrue({"a1", "a2", "b2"} <= set(result_ids), tool)
        skipped = next(f for f in tool if f["type"] == "tool.result" and f["call_id"] == "b2")
        self.assertEqual(skipped["status"], "budget_skipped")
        self.assertIn("budget", skipped["not_run_reason"])
        self._assert_contiguous(self, turn_frames)
        self.assertEqual(turn_frames[-1]["type"], "turn.paused")

    def test_seq_stays_contiguous_to_the_terminal_with_tool_frames(self):
        turn, frames = self._one_turn(
            _response(
                [_text("Checking."), _tool("t1", "get_weather", {"city": "Paris"})],
                stop_reason="tool_use", usage=_search_usage(1),
            ),
            _response([_text("Sunny.")]),
        )
        turn_frames = self._turn_frames(frames, turn_id=turn.pk)
        self.assertTrue(_tool_frames(frames, turn.pk))
        self._assert_contiguous(self, turn_frames)
        self.assertEqual(turn_frames[0]["type"], "turn.started")
        self.assertEqual(turn_frames[-1]["type"], "turn.completed")


class ToolLedgerV1GuardTests(ToolLedgerTestCase):
    def test_v1_frames_of_a_tool_turn_are_unchanged(self):
        self.llm.queue(
            _response(
                [_tool("d1", "delegate_task", {"task": "check the weather"})],
                stop_reason="tool_use", usage=_search_usage(1),
            ),
            _response(
                [_tool("s1", "get_weather", {"city": "Oslo"})],
                stop_reason="tool_use", usage=_search_usage(1),
            ),
            _response([_text("Oslo is cold.")]),
            _response([_text("It is cold.")]),
        )

        async def scenario():
            comm, _ = await self._connect()
            await self._send(comm, "@kazi go")
            self.assertTrue(await self._wait_for(
                lambda: Turn.objects.filter(state="completed").exists(),
            ))
            await self.runner.drain(timeout=15)
            return await self._drain(comm)

        frames = self._run(scenario())
        shapes = [
            (f.get("command"), (f.get("event") or {}).get("phase"),
             (f.get("event") or {}).get("state"), (f.get("event") or {}).get("message"),
             f.get("chunk"))
            for f in frames
            if f.get("command") in ("ai_stream", "orchestration_step")
        ]
        self.assertTrue(all("v" not in f for f in frames), frames)
        self.assertEqual(shapes, [
            ("orchestration_step", "planning", "started", "Thinking\u2026", None),
            ("orchestration_step", "thinking", "started", "Reasoning\u2026", None),
            ("orchestration_step", "executing", "started", "Running delegate task\u2026", None),
            ("orchestration_step", "executing", "completed", "delegate task: success", None),
            ("orchestration_step", "thinking", "started", "Reasoning\u2026", None),
            ("ai_stream", None, None, None, "It is cold."),
            ("orchestration_step", "done", "completed", "Request complete.", None),
            ("ai_stream", None, None, None, ""),
        ])


class ToolLedgerAdapterTests(SimpleTestCase):
    def setUp(self):
        from orchestration.stream_seq import reset_run_seqs

        reset_run_seqs()
        self.addCleanup(reset_run_seqs)
        self.adapter = V2Adapter()
        self.adapter.set_turn("t-1")

    def _render(self, kind, data=None, **fields):
        return self.adapter.render(TurnEvent(kind=kind, data=data or {}, **fields))

    def test_kind_is_right_for_each_of_the_five_kinds(self):
        cases = [
            ("get_weather", "tool"),
            ("run_command", "shell"),
            ("delegate_task", "delegate"),
            ("handoff_to_workflow", "handoff"),
        ]
        for index, (name, kind) in enumerate(cases):
            with self.subTest(name=name):
                event = _dispatch_event({"id": f"k{index}", "name": name, "input": {}}, 1)
                frames = [
                    f for f in self._render("tool_dispatch", event.data)
                    if f["type"] == "tool.started"
                ]
                self.assertEqual([f["kind"] for f in frames], [kind])
        with self.subTest(name="provider"):
            frames = self._render(
                "tool_ledger", {"ledger_pairs": [PROVIDER_PAIR]},
            )
            started = [f for f in frames if f["type"] == "tool.started"]
            self.assertEqual(
                [(f["kind"], f["name"]) for f in started], [("provider", "web_search")],
            )

    def test_every_no_dispatch_not_run_site_renders_a_started_and_result_pair(self):
        from orchestration.agent_loop import PERSONA_LOOKUP_DENIED_REASON
        from orchestration.tool_calls import status_for_result

        call = {"id": "n1", "name": "send_email", "input": {"to": "a@example.com"}}
        sites = {
            "denied": _non_run_event(call, "denied", "Refused: not in scope", 1).data,
            "budget_skipped": _non_run_event(
                call, "budget_skipped", "the model asked for more budget first", 1,
            ).data,
            "expired": _non_run_event(call, "expired", "the approval expired", 1).data,
            "outcome_unknown": AgentEvent("tool_result", {
                **call, "result": {
                    "status": "error", "outcome_unknown": True,
                    "message": "outcome_unknown: this call was dispatched before a restart, so it was not run again.",
                },
                "receipt_id": None, "duration_ms": None, "not_run": False,
            }).data,
            "persona_unavailable": AgentEvent("tool_result", {
                **call, "result": {"status": "error", "message": PERSONA_LOOKUP_DENIED_REASON},
                "receipt_id": None, "duration_ms": None, "not_run": False,
            }).data,
        }
        for site, data in sites.items():
            with self.subTest(site=site):
                adapter = V2Adapter()
                adapter.set_turn(f"t-{site}", started=True)
                frames = adapter.render(TurnEvent(kind="tool_result", data=data))
                tool = [f for f in frames if f["type"].startswith("tool.")]
                self.assertEqual(
                    [(f["type"], f["call_id"]) for f in tool],
                    [("tool.started", "n1"), ("tool.result", "n1")],
                )
                self.assertEqual(tool[1]["seq"], tool[0]["seq"] + 1)
                self.assertEqual(
                    tool[1]["status"],
                    status_for_result(data["result"], not_run=data.get("not_run") is True),
                )
                self.assertTrue(tool[1].get("not_run_reason"))
                self.assertIsNone(tool[1]["duration_ms"])

    def _result_frame(self, name, result, **data):
        adapter = V2Adapter()
        adapter.set_turn("t-end", started=True)
        call = {"id": "n1", "name": name, "input": {}}
        dispatch = [] if data.get("not_run") else adapter.render(
            TurnEvent(kind="tool_dispatch", data=_dispatch_event(call, 1).data),
        )
        frames = dispatch + adapter.render(TurnEvent(kind="tool_result", data={
            **call, "result": result, "receipt_id": None, "duration_ms": 5, "not_run": False, **data,
        }))
        return [f for f in frames if f["type"] == "tool.result"][0]

    def test_a_save_carries_what_the_record_said_and_nothing_else_does(self):
        def said(*given, **data):
            frame = self._result_frame(*given, **data)
            return {key: frame[key] for key in ("effect", "target") if key in frame}

        note, checked = {"input": {"content": "Rent is due"}}, {"status": "success", "effect": "verified"}
        self.assertEqual(said("create_note", checked, **note), {"effect": "verified", "target": "Rent is due"})
        self.assertEqual(said("create_note", {"status": "error", "effect": "failed"}, **note), {"effect": "failed", "target": "Rent is due"})
        self.assertEqual(said("get_weather", checked), {})
        self.assertEqual(said("send_message", checked), {})
        mail = {"to": "ann@example.com", "subject": "Rent", "text": "Hello"}
        self.assertEqual(said("send_email", {"status": "success", "effect": "accepted"}, input=mail),
                         {"effect": "accepted", "target": "Rent"})
        self.assertEqual(said("create_note", {**checked, "repeated": True}, **note), {})
        self.assertEqual(said("create_note", {**checked, "effect": "<b>"}, **note), {})
        self.assertEqual(said("create_note", {"status": "declined", "effect": "verified"}, not_run=True, **note), {})

    def test_a_command_that_ran_carries_its_exit_code_and_nothing_else_does(self):
        ended = {"status": "error", "message": "Command failed", "data": {"exit_code": 7, "stdout": OUTPUT_MARKER}}
        frame = self._result_frame("run_command", ended)
        self.assertEqual((frame["status"], frame.get("exit_code")), ("error", 7))
        self.assertNotIn(OUTPUT_MARKER, json.dumps(frame))
        worked = {"status": "success", "data": {"exit_code": 0}}
        self.assertEqual(self._result_frame("run_command", worked).get("exit_code"), 0)
        for name, result, data in (
            ("get_weather", ended, {}),
            ("run_command", {"status": "error", "data": {"exit_code": None}}, {}),
            ("run_command", {"status": "error", "data": {"exit_code": True}}, {}),
            ("run_command", {"status": "error", "data": {"exit_code": "7 " + OUTPUT_MARKER}}, {}),
            ("run_command", {**ended, "status": "denied"}, {"not_run": True}),
        ):
            with self.subTest(name=name, result=result):
                self.assertNotIn("exit_code", self._result_frame(name, result, **data))

    def test_a_helper_that_stopped_early_says_so_and_nothing_else_does(self):
        partial = {"status": "partial", "stopped_reason": "max_tool_calls", "summary": OUTPUT_MARKER}
        frame = self._result_frame("delegate_task", partial)
        self.assertEqual((frame["status"], frame.get("stopped_early")), ("error", True))
        self.assertNotIn(OUTPUT_MARKER, json.dumps(frame))
        for name, result in (
            ("delegate_task", {"status": "success", "stopped_reason": None}),
            ("delegate_task", {"status": "error", "message": "It could not start."}),
            ("get_weather", partial),
        ):
            with self.subTest(name=name, result=result):
                self.assertNotIn("stopped_early", self._result_frame(name, result))

    def test_an_action_that_left_no_receipt_says_so_and_nothing_else_does(self):
        asked = {"status": "needs_clarification", "message": OUTPUT_MARKER}
        frame = self._result_frame("set_reminder", asked)
        self.assertEqual((frame["status"], frame.get("no_receipt")), ("ok", True))
        self.assertNotIn(OUTPUT_MARKER, json.dumps(frame))
        for name, result, data in (
            ("set_reminder", {"status": "success"}, {"receipt_id": 4}),
            ("set_reminder", {"status": "error"}, {}),
            ("set_reminder", {"status": "declined"}, {"not_run": True}),
            ("get_weather", {"status": "success"}, {}),
            ("run_command", {"status": "success", "data": {"exit_code": 0}}, {}),
        ):
            with self.subTest(name=name, result=result):
                self.assertNotIn("no_receipt", self._result_frame(name, result, **data))

    def test_a_secret_in_a_not_run_reason_is_redacted(self):
        data = _non_run_event(
            {"id": "n1", "name": "run_command", "input": {"command": "ls"}},
            "denied", f"Refused: this command carries {SECRET}", 1,
        ).data
        self.adapter.set_turn("t-reason", started=True)
        frames = self.adapter.render(TurnEvent(kind="tool_result", data=data))
        result = [f for f in frames if f["type"] == "tool.result"]
        self.assertEqual(len(result), 1, frames)
        self.assertNotIn(SECRET, json.dumps(frames))
        self.assertIn("[REDACTED SECRET]", result[0]["not_run_reason"])

    def test_a_duplicate_result_for_a_closed_call_renders_nothing(self):
        dispatch = _dispatch_event(
            {"id": "d1", "name": "get_weather", "input": {"city": "Paris"}}, 1,
        )
        result = {"id": "d1", "name": "get_weather", "input": {"city": "Paris"},
                  "result": {"status": "success"}, "duration_ms": 4}
        frames = self._render("tool_dispatch", dispatch.data)
        frames += self._render("tool_result", result)
        again = self._render("tool_result", result)
        self.assertEqual(again, [])
        assert_pairing(self, [f for f in frames if f["type"].startswith("tool.")])
        self.assertEqual(
            [f["type"] for f in frames if f["type"].startswith("tool.")],
            ["tool.started", "tool.result"], frames,
        )

    def test_a_terminal_closes_an_open_call_and_nothing_renders_after_it(self):
        dispatch = _dispatch_event({"id": "o1", "name": "get_weather", "input": {}}, 1)
        result = {"id": "o1", "name": "get_weather", "input": {},
                  "result": {"status": "success"}, "duration_ms": 4}
        frames = self._render("tool_dispatch", dispatch.data)
        frames += self._render("tool_result", result)
        frames += self._render("tool_result", result)
        assert_pairing(self, [f for f in frames if f["type"].startswith("tool.")])
        frames += self._render("tool_dispatch", {**dispatch.data, "call_id": "o2"})
        terminal = self._render("terminal", {
            "turn_id": "t-1", "frame": "turn.failed",
            "fields": {"reason_code": "error", "partial": True},
        })
        self.assertEqual([f["type"] for f in terminal], ["turn.failed"])
        after = self._render("tool_result", {**result, "id": "o2"})
        after += self._render("tool_ledger", {"ledger_pairs": [PROVIDER_PAIR]})
        self.assertEqual(after, [])
        o2 = [f for f in frames if f.get("call_id") == "o2"]
        self.assertEqual([f["type"] for f in o2], ["tool.started"])
