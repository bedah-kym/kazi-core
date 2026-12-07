"""217a-2b-4 round 4: CodeRabbit's first pass.

The winner of a stop keeps its terminal's own send budget, an idless executed
sub-call keeps its row and speaks under that row's id, a failed row write sends
no child pair, a repeated result sends nothing, the provider summary is capped,
and the summary redacts before every cut with bounded work per value.
"""
from __future__ import annotations

import asyncio
from unittest.mock import patch

from asgiref.sync import sync_to_async
from channels.layers import get_channel_layer
from django.test import SimpleTestCase
from django.utils import timezone

from chatbot.stream_protocol import (
    TurnEvent,
    V2Adapter,
    delegated_pairs,
    provider_search_pair,
    tool_summary,
)
from chatbot.stream_v2_testkit import _response, _text, _tool
from chatbot.test_stream_v2_tool_ledger import ToolLedgerTestCase, _tool_frames
from orchestration import agent_loop as loop_mod
from orchestration.models import Turn
from orchestration.tool_calls import record_from_event

SECRET = "sk-ant-api03-" + "Q7x" * 12


class _StallLedgerLayer:
    """Stall only the group send that carries a tool.started frame."""

    def __init__(self, inner):
        self.inner = inner
        self.stalled = asyncio.Event()
        self.release = asyncio.Event()

    async def group_send(self, group, message):
        frames = message.get("frames") or message.get("v2") or []
        if any((frame or {}).get("type") == "tool.started" for frame in frames):
            self.stalled.set()
            await self.release.wait()
        return await self.inner.group_send(group, message)

    def __getattr__(self, name):
        return getattr(self.inner, name)


class WonStopBudgetTests(ToolLedgerTestCase):
    def test_a_stalled_ledger_line_keeps_the_won_terminal_in_its_bound(self):
        self.llm.queue(
            _response(
                [_tool("w1", "send_email", {"to": "a@b.c", "body": "hi"})],
                stop_reason="tool_use",
            ),
            _response([_text("second ok")]),
        )

        async def scenario():
            comm, _ = await self._connect(hello=True)
            layer = _StallLedgerLayer(get_channel_layer())
            real_persist = loop_mod._persist_pause_state

            async def persist_then_stop(context, *args, **kwargs):
                saved = await real_persist(context, *args, **kwargs)
                turn_id = context.get("turn_id")
                await sync_to_async(
                    lambda: Turn.objects.filter(pk=turn_id).update(
                        cancel_requested_at=timezone.now(),
                    )
                )()
                return saved

            with patch(
                "chatbot.turn_runner.get_channel_layer", return_value=layer,
            ), patch(
                "orchestration.agent_loop._persist_pause_state",
                new=persist_then_stop,
            ):
                await self._send(comm, "@kazi send it")
                await self._send(comm, "@kazi second")
                self.assertTrue(await asyncio.wait_for(
                    layer.stalled.wait(), timeout=8,
                ), "no stalled ledger send")
                stopped = await self._wait_for_socket(
                    comm,
                    lambda f: f.get("type") == "turn.cancelled",
                    timeout=4.0,
                )
                layer.release.set()
                self.assertTrue(await self._wait_for(
                    lambda: Turn.objects.filter(
                        state__in=("cancelled", "completed"),
                    ).count() >= 2,
                    timeout=15,
                ))
                await self.runner.drain(timeout=20)
                frames = await self._drain(comm)
            return stopped, frames

        stopped, frames = self._run(scenario())
        self.assertTrue(stopped, "the terminal did not arrive within its bound")
        self.assertEqual(
            len(self._turn_frames(frames, types={"turn.cancelled"})), 1,
        )
        self.assertEqual(
            sorted(Turn.objects.values_list("state", flat=True)),
            ["cancelled", "completed"],
        )


class DelegateRowTests(ToolLedgerTestCase):
    def test_a_delegate_sub_call_without_an_id_keeps_its_row_and_uses_its_id(self):
        turn = self._create_turn("running")
        data = {
            "id": "d1", "name": "delegate_task", "input": {"task": "x"},
            "result": {"status": "success", "summary": "done"},
            "iteration": 1,
            "delegated_calls": [
                {"call_id": "", "id": "", "name": "get_weather",
                 "input": {"city": "Oslo"}, "status": "success"},
                {"call_id": "s1", "name": "get_weather",
                 "input": {"city": "Paris"}, "status": "success"},
            ],
        }
        rows = record_from_event(str(turn.pk), self.room, data)
        delegated_rows = rows[:-1]
        self.assertEqual(len(delegated_rows), 2, rows)
        pairs = delegated_pairs(data, delegated_rows)
        self.assertEqual(
            [started["call_id"] for started, _result in pairs],
            [row.call_id for row in delegated_rows],
        )
        self.assertTrue(
            delegated_rows[0].call_id.startswith(f"turn-{turn.pk}-"),
            delegated_rows[0].call_id,
        )
        self.assertEqual(pairs[0][0]["summary"], "city: Oslo")
        self.assertEqual(pairs[0][0]["parent_call_id"], "d1")

    def test_a_failed_sub_call_row_write_sends_no_child_pair(self):
        self.llm.queue(
            _response(
                [_tool("d1", "delegate_task", {"task": "check the weather"})],
                stop_reason="tool_use",
            ),
            _response(
                [_tool("s1", "get_weather", {"city": "Oslo"})],
                stop_reason="tool_use",
            ),
            _response([_text("Oslo is cold.")]),
            _response([_text("It is cold in Oslo.")]),
        )

        async def scenario():
            comm, _ = await self._connect(hello=True)
            with patch(
                "orchestration.coordinator.record_from_event",
                side_effect=RuntimeError("rows down"),
            ):
                await self._send(comm, "@kazi go")
                self.assertTrue(await self._wait_for(
                    lambda: Turn.objects.filter(state="completed").exists(),
                ))
                await self.runner.drain(timeout=15)
                turn = await sync_to_async(
                    lambda: Turn.objects.filter(state="completed").get(),
                )()
                return turn, await self._drain(comm)

        turn, frames = self._run(scenario())
        tool = _tool_frames(frames, turn.pk)
        self.assertEqual(
            [f for f in tool if f.get("parent_call_id")], [],
        )
        parent = [f for f in tool if f.get("call_id") == "d1"]
        self.assertEqual(
            [f["type"] for f in parent], ["tool.started", "tool.result"],
        )
        self.assertEqual(turn.state, "completed")


class RoundFourAdapterTests(SimpleTestCase):
    def setUp(self):
        from orchestration.stream_seq import reset_run_seqs

        reset_run_seqs()
        self.addCleanup(reset_run_seqs)
        self.adapter = V2Adapter()
        self.adapter.set_turn("t-1")

    def _render(self, kind, data=None):
        return self.adapter.render(TurnEvent(kind=kind, data=data or {}))

    def test_a_repeated_tool_result_sends_nothing_the_second_time(self):
        data = {
            "id": "p1", "name": "delegate_task", "input": {"task": "x"},
            "result": {"status": "success"}, "duration_ms": 3,
            "delegated_calls": [
                {"call_id": "s1", "name": "get_weather",
                 "input": {"city": "Paris"}, "status": "success"},
            ],
        }
        first = self._render("tool_result", {
            **data, "ledger_pairs": [(
                {"call_id": "s1", "name": "get_weather", "kind": "tool",
                 "summary": "city: Paris", "parent_call_id": "p1"},
                {"call_id": "s1", "status": "ok", "duration_ms": None},
            )],
        })
        types = [f["type"] for f in first]
        self.assertEqual(
            types,
            ["turn.started", "tool.started", "tool.result",
             "tool.started", "tool.result"],
        )
        second = self._render("tool_result", {
            **data, "ledger_pairs": [(
                {"call_id": "s1", "name": "get_weather", "kind": "tool",
                 "summary": "city: Paris", "parent_call_id": "p1"},
                {"call_id": "s1", "status": "ok", "duration_ms": None},
            )],
        })
        self.assertEqual(second, [])

    def test_a_provider_summary_is_capped_with_a_long_name(self):
        name = "n" * 100
        started, result = provider_search_pair("server-1", 2, name=name)
        self.assertEqual(started["name"], name)
        self.assertLessEqual(len(started["summary"]), 120, started["summary"])
        self.assertTrue(started["summary"].startswith("2 n"))

    def test_a_secret_straddling_the_preview_cut_is_redacted_before_the_cut(self):
        # A key is joined unredacted until the final line pass, so a secret key
        # sitting across the 120-character cut is the case to prove.
        summary = tool_summary({"cmd": "a" * 105, SECRET: "v"})
        expected = "cmd: " + "a" * 105 + ", [REDACT"
        self.assertEqual(summary, expected + "\u2026")
        self.assertNotIn("sk-", summary)

    def test_a_secret_straddling_the_key_budget_shows_no_fragment(self):
        # Cut at 64 characters, this key keeps "sk-ant-ap": too short for any
        # redaction pattern, so a cut key would put it on the wire.
        summary = tool_summary({" " * 55 + SECRET: "v"})
        self.assertEqual(summary, "…: v")
        self.assertNotIn("sk-", summary)

    def test_a_huge_value_is_formatted_within_a_budget(self):
        from orchestration import security_policy

        seen = []
        real = security_policy.redact_sensitive_text

        def recording(text):
            seen.append(len(text or ""))
            return real(text)

        with patch(
            "orchestration.security_policy.redact_sensitive_text",
            new=recording,
        ):
            summary = tool_summary({
                "cmd": "x" * 100000,
                "nested": {"k": "y" * 100000},
            })
        self.assertLessEqual(len(summary), 120)
        self.assertTrue(summary.startswith("cmd: \u2026"), summary)
        self.assertTrue(seen)
        self.assertLessEqual(max(seen), 240, seen)


class TurnStartedOrderTests(ToolLedgerTestCase):
    def test_turn_started_is_delivered_before_the_model_call_starts(self):
        order = []

        async def before(n):
            if n == 1:
                order.append("model")

        self.llm.before_call = before
        self.llm.queue(_response([_text("Hi.")]))

        async def scenario():
            comm, _ = await self._connect(hello=True)
            layer = get_channel_layer()
            real = layer.group_send

            async def recording(group, message):
                frames = list(message.get("frames") or [])
                frames += list(message.get("v2") or [])
                if any(
                    (frame or {}).get("type") == "turn.started"
                    for frame in frames
                ):
                    order.append("started")
                return await real(group, message)

            with patch.object(layer, "group_send", recording):
                await self._send(comm, "@kazi hello")
                self.assertTrue(await self._wait_for(
                    lambda: Turn.objects.filter(state="completed").exists(),
                ))
                await self.runner.drain(timeout=15)
                return await self._drain(comm)

        self._run(scenario())
        self.assertEqual(order, ["started", "model"])
