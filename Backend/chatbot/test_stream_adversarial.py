"""Seeded adversarial tests for the reference reducer and frame schema (#218).

No Hypothesis: stdlib ``random`` with a fixed seed list. The fuzzer builds true
turns, delivers them through a chaos transport, and checks the five plan
invariants after every step. The broken reducer test proves invariant 1 bites.
"""
from __future__ import annotations

import random
import unittest

from chatbot import stream_reducer as reducer
from chatbot.stream_schema import SCHEMAS, assert_valid_frame, validate_frame

SEEDS = (0, 1, 2, 3, 7, 11, 23, 42)
TERMINAL_KINDS = ("completed", "failed", "cancelled", "superseded", "expired")
MAX_TURNS = 5
MAX_STEPS = 220


def _turn_id(index):
    return f"00000000-0000-4000-8000-{index:012d}"


def _split(rng, text):
    if len(text) < 12 or rng.random() < 0.35:
        return [text]
    cut = rng.randrange(4, len(text) - 4)
    return [text[:cut], text[cut:]]


class _TurnBuilder:
    def __init__(self, rng, index):
        self.rng = rng
        self.tid = _turn_id(index)
        self.token = f"tok{index}{rng.randrange(10 ** 4):04d}"
        self.frames = []
        self.parts = []
        self.seq = 0

    def add(self, frame_type, **fields):
        frame = {
            "v": 2, "type": frame_type, "turn_id": self.tid,
            "seq": self.seq, **fields,
        }
        self.seq += 1
        self.frames.append(frame)
        return frame

    def part(self, channel, index):
        part_id = f"p{index}"
        text = f"{channel}-{self.token}-{index}-{self.rng.randrange(10 ** 5):05d}"
        self.parts.append({
            "part_id": part_id, "channel": channel, "text": text,
        })
        self.add("part.started", part_id=part_id, channel=channel)
        for chunk in _split(self.rng, text):
            self.add("text.delta", part_id=part_id, text=chunk)
        self.add("part.ended", part_id=part_id)


def _make_turn(rng, index, terminal_kind, other_ids):
    b = _TurnBuilder(rng, index)
    rng_persona = rng.choice([None, {"name": "Ops"}])
    b.add(
        "turn.started", request_message_id=rng.randrange(1, 500),
        model="test-model", user="alice", persona=rng_persona,
    )
    b.part("narration", 0)
    if rng.random() < 0.7:
        b.add("notice", kind="info", text=f"notice-{b.token}")
    approval = index % 2 == 0 or rng.random() < 0.25
    if approval:
        approval_id = f"{rng.randrange(16 ** 8):08x}"
        b.add(
            "approval.requested", approval_id=approval_id, owner="alice",
            prompt_text="Approve the command?",
            calls=[{
                "call_id": f"call-{index}-held", "name": "run_command",
                "input": {"command": "ls"}, "effects": None,
            }],
            effects=None, tier="bounded", expires_at="2026-12-16T00:00:00Z",
        )
        b.add(
            "turn.paused", pause_kind="approval",
            expires_at="2026-12-16T00:00:00Z", approval_id=approval_id,
        )
        b.add(
            "approval.resolved", approval_id=approval_id,
            decision="approved", by="alice",
        )
        b.add("turn.resumed", request_message_id=rng.randrange(1, 500))
    b.add(
        "tool.started", call_id=f"call-{index}-a", name="get_weather",
        kind="tool", summary="city: Paris",
    )
    b.add(
        "tool.result", call_id=f"call-{index}-a", status="ok",
        duration_ms=rng.randrange(1, 900), receipt_id=rng.randrange(1, 50),
    )
    b.part("narration", 1)
    b.part("answer", 2)
    b.add(
        "tool.started", call_id=f"call-{index}-b", name="run_shell",
        kind="shell", summary="command: echo hi",
    )
    b.add(
        "tool.result", call_id=f"call-{index}-b", status="ok",
        duration_ms=rng.randrange(1, 900),
    )
    b.part("answer", 3)
    answer_true = "".join(
        part["text"] for part in b.parts if part["channel"] == "answer"
    )
    final_message_id = None
    persisted_text = None
    include_final_text = True
    if terminal_kind == "completed":
        final_message_id = rng.randrange(1000, 99999)
        saved_notice = f" saved-notice-{b.token}" if rng.random() < 0.5 else ""
        persisted_text = answer_true + saved_notice
        include_final_text = rng.random() < 0.75
        fields = {
            "final_message_id": final_message_id, "end_reason": "finished",
        }
        if include_final_text:
            fields["final_text"] = persisted_text
    elif terminal_kind == "failed":
        fields = {
            "reason_code": rng.choice(["error", "shutdown", "budget"]),
            "partial": bool(rng.randrange(2)),
        }
        if rng.random() < 0.5:
            final_message_id = rng.randrange(1000, 99999)
            persisted_text = f"failed-notice-{b.token}"
            fields["final_message_id"] = final_message_id
    elif terminal_kind == "cancelled":
        fields = {
            "reason": rng.choice(["user_cancel", "declined", "reset"]),
            "partial": bool(rng.randrange(2)),
        }
    elif terminal_kind == "superseded":
        choices = [tid for tid in other_ids if tid != b.tid]
        fields = {"by_turn_id": rng.choice(choices)}
    else:
        fields = {"reason": rng.choice(["pause_expired", "restart"])}
    term_seq = b.seq
    if rng.random() < 0.25 and b.seq > 0:
        term_seq = b.seq - 1
    terminal = {
        "v": 2, "type": f"turn.{terminal_kind}", "turn_id": b.tid,
        "seq": term_seq, **fields,
    }
    b.frames.append(terminal)
    delivery = list(b.frames)
    if rng.random() < 0.4:
        queued = {
            "v": 2, "type": "turn.queued", "turn_id": b.tid, "position": 1,
            "depth": 1, "request_message_id": 1, "user": "alice",
        }
        delivery.insert(rng.randrange(0, len(delivery) + 1), queued)
    return {
        "turn_id": b.tid, "frames": b.frames, "delivery": delivery,
        "parts": b.parts, "token": b.token, "terminal_kind": terminal_kind,
        "terminal": terminal, "final_message_id": final_message_id,
        "final_text": fields.get("final_text"),
        "persisted_text": persisted_text, "include_final_text": include_final_text,
    }


def _make_truths(seed):
    rng = random.Random(seed)  # nosec B311 - deterministic seeded test fuzzer
    ids = [_turn_id(i) for i in range(MAX_TURNS)]
    kinds = list(TERMINAL_KINDS)
    rng.shuffle(kinds)
    return [
        _make_turn(rng, index, kinds[index], ids)
        for index in range(MAX_TURNS)
    ]


def _build_plan(rng, truths):
    per_turn = {}
    for index, truth in enumerate(truths):
        ops = []
        deferred = []
        delivery = truth["delivery"]
        for i, frame in enumerate(delivery):
            roll = rng.random()
            if i > 0 and roll < 0.12:
                pass
            elif roll < 0.28 and i < len(delivery) - 1:
                deferred.append(frame)
            else:
                ops.append(("deliver", frame))
                if rng.random() < 0.15:
                    ops.append(("deliver", frame))
            if deferred and rng.random() < 0.35:
                ops.append(("deliver", deferred.pop(0)))
        for frame in deferred:
            ops.append(("deliver", frame))
        if len(ops) > 2:
            cut = rng.randrange(1, len(ops))
            block = [("disconnect",)]
            if rng.random() < 0.4 or index == 0:
                block.append(("expire", truth["turn_id"]))
            block.append(("resume", truth["turn_id"]))
            ops = ops[:cut] + block + ops[cut:]
        if index == 0:
            ops.append(("expire", truth["turn_id"]))
        ops.append(("resume", truth["turn_id"]))
        per_turn[truth["turn_id"]] = ops
    ops = []
    while any(per_turn.values()):
        candidates = [tid for tid, items in per_turn.items() if items]
        tid = rng.choice(candidates)
        ops.append(per_turn[tid].pop(0))
    unknown = ("unknown", {
        "v": 2, "type": "future.frame", "turn_id": "nope", "seq": 0,
        "extra": {"ignored": True},
    })
    ops.insert(rng.randrange(0, len(ops) + 1), unknown)
    return ops


def _check_invariants(state, truths, first_terminals):
    for tid, turn in state["turns"].items():
        truth = truths.get(tid)
        if truth is None:
            raise AssertionError(f"unknown turn {tid!r} in state")
        true_parts = {part["part_id"]: part for part in truth["parts"]}
        for part_id, part in turn["parts"].items():
            true_part = true_parts.get(part_id)
            if true_part is None:
                raise AssertionError(f"invariant 1: unknown part {part_id!r}")
            if part["channel"] != true_part["channel"]:
                raise AssertionError(
                    f"invariant 2: part {part_id} channel {part['channel']!r}",
                )
            if not true_part["text"].startswith(part["text"]):
                raise AssertionError(
                    "invariant 1: part "
                    f"{part_id!r} rendered {part['text']!r} is not a prefix "
                    f"of {true_part['text']!r}",
                )
        preview = "".join(
            turn["parts"][pid]["text"] for pid in turn["part_order"]
            if pid in turn["parts"]
            and turn["parts"][pid]["channel"] == "answer"
        )
        answer = reducer.answer_text(state, tid)
        for true_part in truth["parts"]:
            if true_part["channel"] != "narration" or not true_part["text"]:
                continue
            if true_part["text"] in preview or true_part["text"] in answer:
                raise AssertionError(
                    f"invariant 2: narration {true_part['text']!r} in answer",
                )
        seqs = turn["applied_seqs"]
        if len(seqs) != len(set(seqs)):
            raise AssertionError(f"invariant 3: seq applied twice: {seqs!r}")
        terminal = turn["terminal"]
        if tid in first_terminals:
            if terminal != first_terminals[tid]:
                raise AssertionError(
                    "invariant 5: terminal state changed: "
                    f"{first_terminals[tid]!r} -> {terminal!r}",
                )
        elif terminal is not None:
            first_terminals[tid] = terminal
        if truth["persisted_text"] is not None and turn.get("ended"):
            if turn.get("final_text_source") in ("terminal", "resync", "message"):
                if answer != truth["persisted_text"]:
                    raise AssertionError(
                        "invariant 4: answer "
                        f"{answer!r} != persisted {truth['persisted_text']!r}",
                    )


def _apply_delivered(state, frame, truths, reduce_fn):
    state = reduce_fn(state, frame)
    tid = frame.get("turn_id")
    if (
        isinstance(tid, str)
        and tid in truths
        and frame.get("type") in reducer.TERMINAL_TYPES
        and frame.get("final_text") is None
        and frame.get("final_message_id") is not None
        and truths[tid]["persisted_text"] is not None
    ):
        state = reducer.apply_persisted_text(
            state, tid, truths[tid]["persisted_text"],
        )
    return state


def _apply_step(state, op, truths, reduce_fn, expired):
    kind = op[0]
    if kind == "deliver":
        return _apply_delivered(state, op[1], truths, reduce_fn)
    if kind == "disconnect":
        return reducer.on_disconnect(state)
    if kind == "expire":
        expired.add(op[1])
        return state
    if kind != "resume":
        return state
    tid = op[1]
    truth = truths[tid]
    turn = state["turns"].get(tid)
    last_seq = turn["last_seq"] if turn is not None else 0
    if tid in expired:
        resync = {
            "v": 2, "type": "turn.resync", "turn_id": tid,
            "state": "ended", "final_message_id": truth["final_message_id"],
        }
        persisted = (
            truth["persisted_text"]
            if truth["final_message_id"] is not None else None
        )
        return reducer.apply_resync(state, resync, persisted_text=persisted)
    replay = [
        frame for frame in truth["frames"]
        if frame.get("type") not in reducer.TERMINAL_TYPES
        and int(frame["seq"]) > last_seq
    ]
    replay.sort(key=lambda frame: int(frame["seq"]))
    replay.append(truth["terminal"])
    for frame in replay:
        state = _apply_delivered(state, frame, truths, reduce_fn)
    return state


def _execute_ops(ops, truths, reduce_fn):
    state = reducer.empty_state()
    expired = set()
    first_terminals = {}
    for op in ops:
        state = _apply_step(state, op, truths, reduce_fn, expired)
        _check_invariants(state, truths, first_terminals)
    return state


def _shrink_steps(steps, reproduces):
    minimal = list(steps)
    changed = True
    while changed:
        changed = False
        for index in range(len(minimal)):
            candidate = minimal[:index] + minimal[index + 1:]
            if candidate and reproduces(candidate):
                minimal = candidate
                changed = True
                break
    return minimal


def _fails(ops, truths, reduce_fn):
    try:
        _execute_ops(ops, truths, reduce_fn)
    except AssertionError:
        return True
    return False


def _run_seed(seed, reduce_fn=reducer.reduce):
    truths_list = _make_truths(seed)
    truths = {truth["turn_id"]: truth for truth in truths_list}
    plan = _build_plan(
        random.Random(seed * 7919 + 17), truths_list,  # nosec B311 - seeded fuzzer
    )
    if len(plan) > MAX_STEPS:
        raise AssertionError(
            f"fuzzer plan too large for seed {seed}: {len(plan)} > {MAX_STEPS}",
        )
    state = reducer.empty_state()
    expired = set()
    first_terminals = {}
    steps = []
    for step, op in enumerate(plan):
        steps.append(op)
        state = _apply_step(state, op, truths, reduce_fn, expired)
        try:
            _check_invariants(state, truths, first_terminals)
        except AssertionError as exc:
            minimal = _shrink_steps(
                steps, lambda candidate: _fails(candidate, truths, reduce_fn),
            )
            raise AssertionError(
                f"seed={seed} step={step}\n"
                f"shortest failing step list ({len(minimal)} steps): {minimal!r}\n"
                f"{exc}",
            ) from None
    return state


class ReducerRuleTests(unittest.TestCase):
    def _started(self, tid="t1"):
        return {
            "v": 2, "type": "turn.started", "turn_id": tid, "seq": 0,
            "request_message_id": 1, "model": "m", "user": "alice",
            "persona": None,
        }

    def _delta(self, tid, seq, part_id, text):
        return {
            "v": 2, "type": "text.delta", "turn_id": tid, "seq": seq,
            "part_id": part_id, "text": text,
        }

    def _part(self, tid, seq, part_id, channel):
        return {
            "v": 2, "type": "part.started", "turn_id": tid, "seq": seq,
            "part_id": part_id, "channel": channel,
        }

    def test_each_seq_is_applied_at_most_once(self):
        state = reducer.empty_state()
        state = reducer.reduce(state, self._started())
        state = reducer.reduce(state, self._part("t1", 1, "p0", "answer"))
        delta = self._delta("t1", 2, "p0", "hello")
        state = reducer.reduce(state, delta)
        state = reducer.apply_resync(state, {
            "v": 2, "type": "turn.resync", "turn_id": "t1",
            "state": "running", "final_message_id": None,
        })
        state = reducer.reduce(state, delta)
        turn = state["turns"]["t1"]
        self.assertEqual(turn["applied_seqs"], [0, 1, 2])
        self.assertTrue(turn["resync_running"])

    def test_stale_frames_drop_without_marking_a_gap(self):
        state = reducer.empty_state()
        state = reducer.reduce(state, self._started())
        state = reducer.reduce(state, self._part("t1", 1, "p0", "answer"))
        state = reducer.reduce(state, self._delta("t1", 2, "p0", "hello"))
        state = reducer.apply_resync(state, {
            "v": 2, "type": "turn.resync", "turn_id": "t1",
            "state": "running", "final_message_id": None,
        })
        state = reducer.reduce(state, self._part("t1", 5, "p1", "answer"))
        stale = self._delta("t1", 3, "p1", "STALE")
        state = reducer.reduce(state, stale)
        turn = state["turns"]["t1"]
        self.assertNotIn(3, turn["applied_seqs"])
        self.assertFalse(turn["needs_resume"])
        self.assertFalse(turn["gap"])
        self.assertEqual(reducer.answer_text(state, "t1"), "")

    def test_a_gap_marks_resume_and_is_never_glued_over(self):
        state = reducer.empty_state()
        state = reducer.reduce(state, self._started())
        state = reducer.reduce(state, self._part("t1", 1, "p0", "answer"))
        state = reducer.reduce(state, self._delta("t1", 2, "p0", "abc"))
        ahead = self._delta("t1", 4, "p0", "XYZ")
        state = reducer.reduce(state, ahead)
        turn = state["turns"]["t1"]
        self.assertTrue(turn["needs_resume"])
        self.assertEqual(turn["last_seq"], 2)
        self.assertEqual(reducer.answer_text(state, "t1"), "abc")
        state = reducer.apply_replay(state, [
            self._delta("t1", 3, "p0", "DEF"), ahead,
        ])
        self.assertEqual(reducer.answer_text(state, "t1"), "abcDEFXYZ")
        self.assertFalse(state["turns"]["t1"]["needs_resume"])

    def test_unknown_frame_types_and_fields_are_ignored(self):
        state = reducer.empty_state()
        state = reducer.reduce(state, self._started())
        before = state
        state = reducer.reduce(state, {
            "v": 2, "type": "future.frame", "turn_id": "t1", "seq": 99,
            "mystery": True,
        })
        self.assertEqual(state, before)
        state = reducer.reduce(state, {
            **self._part("t1", 1, "p0", "answer"), "unknown_field": [1, 2],
        })
        delta = {**self._delta("t1", 2, "p0", "ok"), "extra": 1}
        state = reducer.reduce(state, delta)
        self.assertEqual(reducer.answer_text(state, "t1"), "ok")
        state = reducer.reduce(state, {"v": 1, "type": "text.delta"})
        self.assertEqual(reducer.answer_text(state, "t1"), "ok")

    def test_parts_are_kept_apart_on_both_channels(self):
        state = reducer.empty_state()
        state = reducer.reduce(state, self._started())
        state = reducer.reduce(state, self._part("t1", 1, "p0", "narration"))
        state = reducer.reduce(state, self._delta("t1", 2, "p0", "thinking"))
        state = reducer.reduce(state, self._part("t1", 3, "p1", "answer"))
        state = reducer.reduce(state, self._delta("t1", 4, "p1", "answer"))
        parts = reducer.rendered_parts(state, "t1")
        self.assertEqual(parts["p0"]["text"], "thinking")
        self.assertEqual(parts["p1"]["text"], "answer")
        self.assertEqual(reducer.narration_text(state, "t1"), "thinking")
        self.assertEqual(reducer.answer_text(state, "t1"), "answer")

    def test_persisted_final_text_replaces_live_previews(self):
        state = reducer.empty_state()
        state = reducer.reduce(state, self._started())
        state = reducer.reduce(state, self._part("t1", 1, "p0", "answer"))
        state = reducer.reduce(state, self._delta("t1", 2, "p0", "preview"))
        state = reducer.reduce(state, {
            "v": 2, "type": "turn.completed", "turn_id": "t1", "seq": 3,
            "final_message_id": 5, "final_text": "saved final",
            "end_reason": "finished",
        })
        self.assertEqual(reducer.answer_text(state, "t1"), "saved final")

    def test_there_is_never_more_than_one_terminal_state_per_turn(self):
        state = reducer.empty_state()
        state = reducer.reduce(state, self._started())
        state = reducer.reduce(state, {
            "v": 2, "type": "turn.cancelled", "turn_id": "t1", "seq": 1,
            "reason": "user_cancel", "partial": False,
        })
        state = reducer.reduce(state, {
            "v": 2, "type": "turn.completed", "turn_id": "t1", "seq": 2,
            "final_message_id": 9, "final_text": "late",
            "end_reason": "finished",
        })
        turn = state["turns"]["t1"]
        self.assertEqual(turn["terminal"]["type"], "turn.cancelled")
        self.assertEqual(reducer.answer_text(state, "t1"), "")

    def test_disconnect_is_not_cancel(self):
        state = reducer.empty_state()
        state = reducer.reduce(state, self._started())
        state = reducer.reduce(state, self._part("t1", 1, "p0", "answer"))
        state = reducer.reduce(state, self._delta("t1", 2, "p0", "kept"))
        state = reducer.on_disconnect(state)
        self.assertFalse(state["connected"])
        self.assertFalse(state["turns"]["t1"]["ended"])
        self.assertIsNone(state["turns"]["t1"]["terminal"])
        self.assertEqual(reducer.answer_text(state, "t1"), "kept")
        state = reducer.reduce(state, {
            "v": 2, "type": "turn.completed", "turn_id": "t1", "seq": 3,
            "final_message_id": 2, "final_text": "kept", "end_reason": "finished",
        })
        self.assertTrue(state["turns"]["t1"]["ended"])

    def test_resync_drops_the_preview_and_shows_persisted_text(self):
        state = reducer.empty_state()
        state = reducer.reduce(state, self._started())
        state = reducer.reduce(state, self._part("t1", 1, "p0", "answer"))
        state = reducer.reduce(state, self._delta("t1", 2, "p0", "preview"))
        resync = {
            "v": 2, "type": "turn.resync", "turn_id": "t1",
            "state": "ended", "final_message_id": 7,
        }
        state = reducer.apply_resync(state, resync, persisted_text="persisted")
        turn = state["turns"]["t1"]
        self.assertEqual(reducer.answer_text(state, "t1"), "persisted")
        self.assertEqual(turn["parts"], {})
        self.assertTrue(turn["ended"])
        self.assertEqual(turn["final_text_source"], "resync")

    def test_a_running_resync_accepts_the_next_live_frame(self):
        state = reducer.empty_state()
        state = reducer.reduce(state, self._started())
        state = reducer.reduce(state, self._part("t1", 1, "p0", "answer"))
        state = reducer.reduce(state, self._delta("t1", 2, "p0", "old"))
        state = reducer.apply_resync(state, {
            "v": 2, "type": "turn.resync", "turn_id": "t1",
            "state": "running", "final_message_id": None,
        })
        self.assertEqual(reducer.answer_text(state, "t1"), "")
        state = reducer.reduce(
            state, self._part("t1", 10, "p1", "answer"),
        )
        state = reducer.reduce(state, self._delta("t1", 11, "p1", "new"))
        self.assertEqual(reducer.answer_text(state, "t1"), "new")

    def test_a_running_resync_continues_an_in_flight_part_delta(self):
        state = reducer.empty_state()
        state = reducer.reduce(state, self._started())
        state = reducer.reduce(state, self._part("t1", 1, "p0", "answer"))
        state = reducer.reduce(state, self._delta("t1", 2, "p0", "old"))
        state = reducer.apply_resync(state, {
            "v": 2, "type": "turn.resync", "turn_id": "t1",
            "state": "running", "final_message_id": None,
        })
        state = reducer.reduce(state, self._delta("t1", 10, "p0", "new"))
        self.assertEqual(reducer.answer_text(state, "t1"), "new")
        self.assertEqual(
            reducer.rendered_parts(state, "t1")["p0"]["channel"], "answer",
        )

    def test_resync_drops_stale_tools_and_queued_state(self):
        state = reducer.empty_state()
        state = reducer.reduce(state, {
            "v": 2, "type": "turn.queued", "turn_id": "t1", "position": 1,
            "depth": 1, "request_message_id": 1, "user": "alice",
        })
        state = reducer.reduce(state, self._started())
        state = reducer.reduce(state, {
            "v": 2, "type": "tool.started", "turn_id": "t1", "seq": 1,
            "call_id": "c1", "name": "get_weather", "kind": "tool",
            "summary": "city: Paris",
        })
        state = reducer.reduce(state, {
            "v": 2, "type": "tool.result", "turn_id": "t1", "seq": 2,
            "call_id": "c1", "status": "ok", "duration_ms": 5,
        })
        state = reducer.apply_resync(state, {
            "v": 2, "type": "turn.resync", "turn_id": "t1",
            "state": "paused", "final_message_id": None,
        })
        turn = state["turns"]["t1"]
        self.assertEqual(turn["tools"], {})
        self.assertIsNone(turn["queued"])

    def test_docstring_names_the_final_text_source_key(self):
        self.assertIn("final_text_source", reducer.__doc__)

    def test_terminal_is_applied_whatever_its_seq(self):
        state = reducer.empty_state()
        state = reducer.reduce(state, self._started())
        state = reducer.reduce(state, self._part("t1", 1, "p0", "answer"))
        state = reducer.reduce(state, self._delta("t1", 2, "p0", "abc"))
        state = reducer.reduce(state, {
            "v": 2, "type": "turn.cancelled", "turn_id": "t1", "seq": 1,
            "reason": "user_cancel", "partial": True,
        })
        self.assertIsNotNone(state["turns"]["t1"]["terminal"])
        self.assertEqual(state["turns"]["t1"]["terminal"]["type"], "turn.cancelled")
        self.assertTrue(state["turns"]["t1"]["ended"])


class SchemaTests(unittest.TestCase):
    def test_every_v2_turn_frame_type_has_a_schema(self):
        expected = reducer.TURN_FRAME_TYPES | {
            "turn.queued", "turn.resync", "error", "session.ready",
            "message.created", "ai_message_saved", "presence_snapshot",
            "presence", "typing", "user_quotas", "messages",
            "ai_voice_ready", "voice_transcription_ready",
        }
        self.assertTrue(expected <= set(SCHEMAS), expected - set(SCHEMAS))

    def test_validator_rejects_a_missing_required_field(self):
        frame = {
            "v": 2, "type": "text.delta", "turn_id": "t1", "seq": 1,
            "part_id": "p0",
        }
        errors = validate_frame(frame)
        self.assertTrue(any("text" in error for error in errors), errors)
        with self.assertRaises(AssertionError):
            assert_valid_frame(frame)
        assert_valid_frame({**frame, "text": "ok"})

    def test_validator_checks_enums_consts_and_types(self):
        bad = {
            "v": 2, "type": "part.started", "turn_id": "t1", "seq": 1,
            "part_id": "p0", "channel": "other",
        }
        self.assertTrue(validate_frame(bad))
        bad_const = {"v": 3, "type": "typing", "from": "alice"}
        self.assertTrue(validate_frame(bad_const))
        self.assertTrue(validate_frame({"v": 2, "type": "future.frame"}))


class FuzzerTests(unittest.TestCase):
    def test_seeded_chaos_converges_for_every_seed(self):
        for seed in SEEDS:
            with self.subTest(seed=seed):
                _run_seed(seed)

    def test_fuzzer_size_is_capped(self):
        for seed in SEEDS:
            truths = _make_truths(seed)
            plan = _build_plan(
                random.Random(seed * 7919 + 17), truths,  # nosec B311 - seeded fuzzer
            )
            self.assertLessEqual(len(truths), MAX_TURNS)
            self.assertLessEqual(len(plan), MAX_STEPS)

    def test_failure_shrinks_to_a_short_step_list(self):
        def reproduces(candidate):
            return "needed" in candidate

        minimal = _shrink_steps(
            ["noise-a", "needed", "noise-b"], reproduces,
        )
        self.assertEqual(minimal, ["needed"])

    def test_a_broken_reducer_that_appends_across_parts_fails_invariant_1(self):
        def broken_reduce(state, frame):
            if isinstance(frame, dict) and frame.get("type") == "text.delta":
                tid = frame.get("turn_id")
                turn = state.get("turns", {}).get(tid)
                if turn and turn.get("part_order"):
                    first = turn["part_order"][0]
                    frame = {**frame, "part_id": first}
            return reducer.reduce(state, frame)

        with self.assertRaises(AssertionError) as caught:
            for seed in SEEDS:
                _run_seed(seed, reduce_fn=broken_reduce)
        message = str(caught.exception)
        self.assertIn("invariant 1", message)
        self.assertIn("seed=", message)
        self.assertIn("shortest failing step list", message)


if __name__ == "__main__":
    unittest.main()
