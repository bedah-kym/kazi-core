"""Seeded adversarial tests for the reference reducer and frame schema (#218).

No Hypothesis: stdlib ``random`` with a fixed seed list. The fuzzer builds true
turns, delivers them through a chaos transport, and checks the five plan
invariants after every step. The broken reducer test proves invariant 1 bites.
"""
from __future__ import annotations

import copy
import random
import unittest

from chatbot import stream_reducer as reducer
from chatbot.stream_schema import SCHEMAS, assert_valid_frame, validate_frame

SEEDS = (0, 1, 2, 3, 7, 11, 23, 42)
TERMINAL_KINDS = ("completed", "failed", "cancelled", "superseded", "expired")
MAX_TURNS = 8
MAX_STEPS = 220


def _turn_id(index):
    return f"00000000-0000-4000-8000-{index:012d}"


def _split(rng, text):
    if len(text) < 12 or rng.random() < 0.35:
        return [text]
    cut = rng.randrange(4, len(text) - 4)
    return [text[:cut], text[cut:]]


def _two_chunks(text):
    cut = max(2, len(text) // 2)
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

    def part_chunks(self, channel, index, chunks):
        part_id = f"p{index}"
        text = "".join(chunks)
        # A streamed part starts "pending" and its ending names the channel.
        # The choice has its own generator, so the rest of a seed's plan stays.
        streamed = random.Random(  # nosec B311 - seeded fuzzer
            f"{self.token}-{index}",
        ).random() < 0.6
        self.parts.append({
            "part_id": part_id, "channel": channel, "text": text,
            "streamed": streamed,
        })
        self.add(
            "part.started", part_id=part_id,
            channel="pending" if streamed else channel,
        )
        seqs = []
        for chunk in chunks:
            frame = self.add("text.delta", part_id=part_id, text=chunk)
            seqs.append(frame["seq"])
        ending = {"channel": channel} if streamed else {}
        self.add("part.ended", part_id=part_id, **ending)
        return seqs

    def part(self, channel, index):
        text = f"{channel}-{self.token}-{index}-{self.rng.randrange(10 ** 5):05d}"
        return self.part_chunks(channel, index, _split(self.rng, text))


def _part_offsets_through(frames, seq_limit):
    offsets = {}
    for frame in frames:
        seq = frame.get("seq")
        if not isinstance(seq, int) or seq > seq_limit:
            continue
        if frame.get("type") == "part.started":
            offsets.setdefault(frame["part_id"], 0)
        elif frame.get("type") == "text.delta":
            pid = frame["part_id"]
            offsets[pid] = offsets.get(pid, 0) + len(frame["text"])
    return offsets


def _make_turn(rng, index, terminal_kind, other_ids):
    b = _TurnBuilder(rng, index)
    rng_persona = rng.choice([None, {"name": "Ops"}])
    b.add(
        "turn.started", request_message_id=rng.randrange(1, 500),
        model="test-model", user="alice", persona=rng_persona,
    )
    final_message_id = None
    persisted_text = None
    if terminal_kind == "completed":
        b.part("narration", 0)
        b.add("notice", kind="info", text=f"notice-{b.token}")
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
            duration_ms=rng.randrange(1, 900),
            receipt_id=rng.randrange(1, 50),
        )
        b.part("narration", 1)
        b.add("turn.progress", pct=50)
        b.add(
            "tool.started", call_id=f"call-{index}-b", name="run_shell",
            kind="shell", summary="command: echo hi",
        )
        b.add(
            "tool.result", call_id=f"call-{index}-b", status="ok",
            duration_ms=rng.randrange(1, 900),
        )
        text2 = f"answer-{b.token}-2-{rng.randrange(10 ** 5):05d}"
        cut = max(2, len(text2) // 2)
        chunk_a, chunk_b = text2[:cut], text2[cut:]
        b.parts.append({
            "part_id": "p2", "channel": "answer", "text": text2,
        })
        b.add("part.started", part_id="p2", channel="answer")
        b.add("text.delta", part_id="p2", text=chunk_a)
        text3 = f"answer-{b.token}-3-{rng.randrange(10 ** 5):05d}"
        b.parts.append({
            "part_id": "p3", "channel": "answer", "text": text3,
        })
        b.add("part.started", part_id="p3", channel="answer")
        b.add("text.delta", part_id="p2", text=chunk_b)
        b.add("part.ended", part_id="p2")
        b.add("text.delta", part_id="p3", text=text3)
        b.add("part.ended", part_id="p3")
        answer_true = "".join(
            part["text"] for part in b.parts if part["channel"] == "answer"
        )
        final_message_id = rng.randrange(1000, 99999)
        persisted_text = f"{answer_true} saved-notice-{b.token}"
        terminal = b.add(
            "turn.completed", final_message_id=final_message_id,
            final_text=persisted_text, end_reason="finished",
        )
        truth = {"terminal": terminal}
    elif terminal_kind == "failed":
        text0 = f"narration-{b.token}-0-{rng.randrange(10 ** 5):05d}"
        b.part_chunks("narration", 0, _two_chunks(text0))
        b.add(
            "tool.started", call_id=f"call-{index}-a", name="get_weather",
            kind="tool", summary="city: Paris",
        )
        b.add(
            "tool.result", call_id=f"call-{index}-a", status="ok",
            duration_ms=rng.randrange(1, 900),
        )
        b.part("answer", 1)
        b.part("answer", 2)
        final_message_id = rng.randrange(1000, 99999)
        persisted_text = f"failed-notice-{b.token}"
        terminal = b.add(
            "turn.failed",
            reason_code=rng.choice(["error", "shutdown", "budget"]),
            partial=bool(rng.randrange(2)),
            final_message_id=final_message_id,
        )
        truth = {"terminal": terminal}
    elif terminal_kind == "cancelled":
        text0 = f"narration-{b.token}-0-{rng.randrange(10 ** 5):05d}"
        b.part_chunks("narration", 0, _two_chunks(text0))
        b.add(
            "tool.started", call_id=f"call-{index}-a", name="get_weather",
            kind="tool", summary="city: Paris",
        )
        b.add(
            "tool.result", call_id=f"call-{index}-a", status="ok",
            duration_ms=rng.randrange(1, 900),
        )
        b.part("answer", 1)
        terminal = b.add(
            "turn.cancelled",
            reason=rng.choice(["user_cancel", "declined", "reset"]),
            partial=bool(rng.randrange(2)),
        )
        truth = {"terminal": terminal}
    elif terminal_kind == "superseded":
        text0 = f"narration-{b.token}-0-{rng.randrange(10 ** 5):05d}"
        b.part_chunks("narration", 0, _two_chunks(text0))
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
            decision="superseded", by=None,
        )
        choices = [tid for tid in other_ids if tid != b.tid]
        terminal = b.add(
            "turn.superseded", by_turn_id=rng.choice(choices),
        )
        truth = {"terminal": terminal}
    else:
        text0 = f"narration-{b.token}-0-{rng.randrange(10 ** 5):05d}"
        b.part_chunks("narration", 0, _two_chunks(text0))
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
            decision="expired", by=None,
        )
        terminal = b.add(
            "turn.expired", reason=rng.choice(["pause_expired", "restart"]),
        )
        truth = {"terminal": terminal}
    return {
        **truth, "turn_id": b.tid, "frames": b.frames,
        "delivery": list(b.frames), "parts": b.parts, "token": b.token,
        "terminal_kind": terminal_kind, "final_message_id": final_message_id,
        "final_text": terminal.get("final_text"),
        "persisted_text": persisted_text,
    }


def _make_truths(seed):
    rng = random.Random(seed)  # nosec B311 - deterministic seeded test fuzzer
    ids = [_turn_id(i) for i in range(MAX_TURNS)]
    kinds = (
        ["completed"] * 3 + ["failed"] * 2
        + ["cancelled", "superseded", "expired"]
    )
    rng.shuffle(kinds)
    return [
        _make_turn(rng, index, kinds[index], ids)
        for index in range(MAX_TURNS)
    ]


def _build_plan(rng, truths):
    per_turn = {}
    for truth in truths:
        tid = truth["turn_id"]
        frames = truth["frames"]
        ops = []
        deferred = []
        deltas_by_part = {}
        for frame in frames:
            if frame.get("type") == "text.delta":
                deltas_by_part.setdefault(frame["part_id"], []).append(frame)
        multi_parts = [
            deltas for deltas in deltas_by_part.values() if len(deltas) >= 2
        ]
        protect = set()
        force_drop = set()
        hooks = {}
        if multi_parts and rng.random() < 0.6:
            deltas = rng.choice(multi_parts)
            pid = deltas[0]["part_id"]
            for frame in frames:
                if (
                    frame.get("type") == "part.started"
                    and frame.get("part_id") == pid
                ):
                    protect.add(frame["seq"])
                    break
            first_delta, next_delta = deltas[0], deltas[1]
            protect.add(next_delta["seq"])
            force_drop.add(first_delta["seq"])
            hooks[first_delta["seq"]] = {
                "state": "running", "final_message_id": None,
                "part_offsets": _part_offsets_through(
                    frames, first_delta["seq"],
                ),
            }
        for frame in frames:
            if frame.get("type") == "turn.paused" and rng.random() < 0.75:
                hooks[frame["seq"]] = {
                    "state": "paused", "final_message_id": None,
                    "part_offsets": _part_offsets_through(
                        frames, frame["seq"],
                    ),
                }
        final_resync = rng.random() < 0.38
        if final_resync:
            force_drop.add(truth["terminal"]["seq"])
        for frame in frames:
            seq = frame.get("seq")
            hook = hooks.pop(seq, None)
            is_terminal = frame.get("type") in reducer.TERMINAL_TYPES
            delivered = False
            if seq in force_drop:
                pass
            elif seq in protect:
                ops.append(("deliver", frame))
                delivered = True
            else:
                roll = rng.random()
                if not is_terminal and roll < 0.15:
                    pass
                elif not is_terminal and roll < 0.32 and frame is not frames[-1]:
                    deferred.append(frame)
                else:
                    ops.append(("deliver", frame))
                    delivered = True
                    if rng.random() < 0.18:
                        ops.append(("deliver", frame))
                if deferred and rng.random() < 0.35:
                    ops.append(("deliver", deferred.pop(0)))
            if is_terminal and delivered:
                other = (
                    "turn.cancelled"
                    if truth["terminal"]["type"] != "turn.cancelled"
                    else "turn.failed"
                )
                conflict = {
                    "v": 2, "type": other, "turn_id": tid, "seq": seq + 5,
                }
                if other == "turn.cancelled":
                    conflict.update(reason="conflict", partial=False)
                else:
                    conflict.update(reason_code="conflict", partial=False)
                ops.append(("deliver", conflict))
            if hook is not None:
                for pending_frame in deferred:
                    ops.append(("deliver", pending_frame))
                deferred.clear()
                ops.append(("disconnect",))
                ops.append(("expire", tid, hook))
                ops.append(("resume", tid))
        for frame in deferred:
            ops.append(("deliver", frame))
        ops.append(("disconnect",))
        if final_resync:
            ops.append(("expire", tid, {
                "state": "ended",
                "final_message_id": truth["final_message_id"],
                "part_offsets": {},
            }))
        ops.append(("resume", tid))
        per_turn[tid] = ops
    ops = []
    while any(per_turn.values()):
        candidates = [tid for tid, items in per_turn.items() if items]
        tid = rng.choice(candidates)
        ops.append(per_turn[tid].pop(0))
    ops.insert(rng.randrange(0, len(ops) + 1), ("deliver", {
        "v": 2, "type": "future.frame", "mystery": {"ignored": True},
    }))
    return ops


def _text_len(state, tid):
    turn = state.get("turns", {}).get(tid)
    if not isinstance(turn, dict):
        return 0
    return sum(
        len(part.get("text", ""))
        for part in (turn.get("parts") or {}).values()
        if isinstance(part, dict)
    )


def _check_invariants(state, ctx):
    truths = ctx["truths"]
    for tid, turn in state["turns"].items():
        truth = truths.get(tid)
        if truth is None:
            raise AssertionError(f"unknown turn {tid!r} in state")
        true_parts = {part["part_id"]: part for part in truth["parts"]}
        for part_id, part in turn["parts"].items():
            true_part = true_parts.get(part_id)
            if true_part is None:
                raise AssertionError(f"invariant 1: unknown part {part_id!r}")
            allowed = {true_part["channel"]}
            if true_part.get("streamed") and part_id not in ctx["model"][tid]["named"]:
                # Its ending never arrived, so the client cannot call it the
                # answer: it is still open, or it counts as narration.
                allowed = {"narration"} if part["ended"] else {"pending"}
            if part["channel"] not in allowed:
                raise AssertionError(
                    f"invariant 2: part {part_id} channel {part['channel']!r}",
                )
            base = ctx["bases"][tid].get(part_id, 0)
            expected = true_part["text"][base:]
            if not expected.startswith(part["text"]):
                raise AssertionError(
                    "invariant 1: part "
                    f"{part_id!r} rendered {part['text']!r} is not a prefix "
                    f"of {expected!r}",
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
        if truth["persisted_text"] is not None and tid in ctx["ended"]:
            if answer != truth["persisted_text"]:
                raise AssertionError(
                    "invariant 4: answer "
                    f"{answer!r} != persisted {truth['persisted_text']!r}",
                )
    for tid, model in ctx["model"].items():
        turn = state["turns"].get(tid)
        if turn is None:
            if model.get("expected_terminal") is not None:
                raise AssertionError(
                    "invariant 5: expected terminal record "
                    f"{model['expected_terminal']!r} is missing",
                )
            if model["expected_resync_ended"]:
                raise AssertionError("invariant 5: ended resync record missing")
            continue
        terminal = turn["terminal"]
        if model["expected_terminal"] is not None:
            if terminal is None:
                raise AssertionError(
                    "invariant 5: expected terminal record "
                    f"{model['expected_terminal']!r} is missing",
                )
            if terminal.get("type") != model["expected_terminal"]:
                raise AssertionError(
                    "invariant 5: terminal "
                    f"{terminal.get('type')!r} != {model['expected_terminal']!r}",
                )
            if ctx["terminal_seen"].get(tid, terminal.get("type")) != terminal.get("type"):
                raise AssertionError(
                    "invariant 5: terminal state changed: "
                    f"{ctx['terminal_seen'][tid]!r} -> {terminal.get('type')!r}",
                )
            ctx["terminal_seen"][tid] = terminal.get("type")
        elif model["expected_resync_ended"]:
            if terminal is not None:
                raise AssertionError(
                    "invariant 5: terminal record after ended resync",
                )
            if not turn.get("resync_ended"):
                raise AssertionError("invariant 5: ended resync record missing")
        elif terminal is not None:
            raise AssertionError("invariant 5: unexpected terminal record")
        if terminal is not None and turn.get("resync_ended"):
            raise AssertionError("invariant 5: two terminal states for one turn")


def _deliver(state, frame, ctx, reduce_fn, persisted_fn):
    truths = ctx["truths"]
    tid = None
    expected_len = 0
    is_terminal = False
    if isinstance(frame, dict) and frame.get("v") == 2:
        raw_tid = frame.get("turn_id")
        seq = frame.get("seq")
        if (
            isinstance(raw_tid, str) and raw_tid in truths
            and isinstance(seq, int) and not isinstance(seq, bool) and seq >= 0
        ):
            tid = raw_tid
            kind = frame.get("type")
            is_terminal = kind in reducer.TERMINAL_TYPES
            model = ctx["model"][tid]
            applied = False
            if model["ended"]:
                applied = False
            elif is_terminal:
                model.update(
                    ended=True, anchor=False,
                    last_seq=max(model["last_seq"], seq),
                    expected_terminal=kind,
                )
                applied = True
            elif seq in model["applied"]:
                applied = False
            elif model["anchor"]:
                model["anchor"] = False
                model["applied"].add(seq)
                model["last_seq"] = max(model["last_seq"], seq)
                applied = True
            elif seq <= model["last_seq"]:
                applied = False
            elif seq != model["last_seq"] + 1:
                applied = False
            else:
                model["applied"].add(seq)
                model["last_seq"] = seq
                applied = True
            if applied and kind == "part.started":
                model["channels"][frame.get("part_id")] = frame.get("channel")
            if applied and kind == "part.ended":
                model["named"].add(frame.get("part_id"))
            if applied and kind == "text.delta":
                text = frame.get("text")
                if model["channels"].get(frame.get("part_id")) in reducer.CHANNELS:
                    expected_len = len(text) if isinstance(text, str) else 0
                else:
                    expected_len = 0
    before = _text_len(state, tid) if tid is not None else 0
    state = reduce_fn(state, frame)
    if tid is not None and is_terminal and tid not in ctx["ended"]:
        if frame.get("final_text") is None and frame.get("final_message_id") is not None:
            persisted = truths[tid]["persisted_text"]
            if persisted is not None:
                state = persisted_fn(state, tid, persisted)
        ctx["ended"].add(tid)
    if tid is not None:
        growth = _text_len(state, tid) - before
        if growth != expected_len:
            raise AssertionError(
                f"invariant 3: seq effect grew {growth}, expected "
                f"{expected_len} for {frame!r}",
            )
    return state


def _apply_step(state, op, ctx, reduce_fn, resync_fn, persisted_fn):
    kind = op[0]
    if kind == "deliver":
        return _deliver(state, op[1], ctx, reduce_fn, persisted_fn)
    if kind == "disconnect":
        return reducer.on_disconnect(state)
    if kind == "expire":
        ctx["expired"][op[1]] = op[2]
        return state
    if kind != "resume":
        return state
    tid = op[1]
    truth = ctx["truths"][tid]
    if tid in ctx["expired"]:
        payload = ctx["expired"].pop(tid)
        resync = {
            "v": 2, "type": "turn.resync", "turn_id": tid,
            "state": payload["state"],
            "final_message_id": payload.get("final_message_id"),
        }
        persisted = (
            truth["persisted_text"]
            if payload.get("final_message_id") is not None else None
        )
        new_state = resync_fn(state, resync, persisted_text=persisted)
        if tid not in ctx["ended"]:
            model = ctx["model"][tid]
            if payload["state"] in ("running", "paused"):
                ctx["bases"][tid].update(payload.get("part_offsets") or {})
                model["anchor"] = True
            else:
                ctx["ended"].add(tid)
                model["ended"] = True
                model["anchor"] = False
                model["expected_resync_ended"] = True
        return new_state
    turn = state.get("turns", {}).get(tid)
    last_seq = turn["last_seq"] if isinstance(turn, dict) else 0
    replay = [
        frame for frame in truth["frames"]
        if frame.get("type") not in reducer.TERMINAL_TYPES
        and int(frame["seq"]) > last_seq
    ]
    replay.sort(key=lambda frame: int(frame["seq"]))
    replay.append(truth["terminal"])
    for frame in replay:
        state = _deliver(state, frame, ctx, reduce_fn, persisted_fn)
    return state


def _new_ctx(truths):
    return {
        "truths": truths,
        "bases": {tid: {} for tid in truths},
        "ended": set(),
        "expired": {},
        "terminal_seen": {},
        "model": {
            tid: {"last_seq": -1, "applied": set(), "ended": False,
                  "anchor": False, "expected_terminal": None,
                  "expected_resync_ended": False, "channels": {},
                  "named": set()}
            for tid in truths
        },
    }


def _execute_ops(ops, truths, reduce_fn, resync_fn, persisted_fn):
    state = reducer.empty_state()
    ctx = _new_ctx(truths)
    for op in ops:
        state = _apply_step(
            state, op, ctx, reduce_fn, resync_fn, persisted_fn,
        )
        _check_invariants(state, ctx)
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


def _invariant_tag(message):
    marker = "invariant "
    start = message.find(marker)
    if start < 0:
        return ""
    end = start + len(marker)
    while end < len(message) and message[end].isdigit():
        end += 1
    return message[start:end]


def _execute_diagnostic(ops, truths, reduce_fn, resync_fn, persisted_fn):
    try:
        _execute_ops(ops, truths, reduce_fn, resync_fn, persisted_fn)
    except AssertionError as exc:
        return str(exc)
    return ""


def _fails(ops, truths, reduce_fn, resync_fn, persisted_fn,
           expected_invariant=""):
    try:
        _execute_ops(ops, truths, reduce_fn, resync_fn, persisted_fn)
    except AssertionError as exc:
        if (
            expected_invariant
            and _invariant_tag(str(exc)) != expected_invariant
        ):
            return False
        return True
    return False


def _plan_for_seed(seed):
    truths_list = _make_truths(seed)
    truths = {truth["turn_id"]: truth for truth in truths_list}
    plan = _build_plan(
        random.Random(seed * 7919 + 17), truths_list,  # nosec B311 - seeded fuzzer
    )
    if len(plan) > MAX_STEPS:
        raise AssertionError(
            f"fuzzer plan too large for seed {seed}: {len(plan)} > {MAX_STEPS}",
        )
    return truths, plan


def _run_seed(seed, reduce_fn=reducer.reduce,
              resync_fn=reducer.apply_resync,
              persisted_fn=reducer.apply_persisted_text,
              shrink=True):
    truths, plan = _plan_for_seed(seed)
    state = reducer.empty_state()
    ctx = _new_ctx(truths)
    steps = []
    for step, op in enumerate(plan):
        steps.append(op)
        try:
            state = _apply_step(
                state, op, ctx, reduce_fn, resync_fn, persisted_fn,
            )
            _check_invariants(state, ctx)
        except AssertionError as exc:
            if not shrink:
                raise AssertionError(
                    f"seed={seed} step={step}\n{exc}",
                ) from None
            expected = _invariant_tag(str(exc))
            minimal = _shrink_steps(
                steps, lambda candidate: _fails(
                    candidate, truths, reduce_fn, resync_fn, persisted_fn,
                    expected,
                ),
            )
            diagnostic = _execute_diagnostic(
                minimal, truths, reduce_fn, resync_fn, persisted_fn,
            )
            raise AssertionError(
                f"seed={seed} step={step}\n"
                f"reduced trace ({len(minimal)} steps; greedy deletion, "
                f"not a globally shortest failing step list): {minimal!r}\n"
                f"{diagnostic or exc}",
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

    def _streamed(self):
        """A turn whose one part is being written and has no channel yet."""
        state = reducer.reduce(reducer.empty_state(), self._started())
        state = reducer.reduce(state, self._part("t1", 1, "p0", "pending"))
        return reducer.reduce(state, self._delta("t1", 2, "p0", "hello"))

    def _texts(self, state):
        return (
            reducer.pending_text(state, "t1"), reducer.narration_text(state, "t1"),
            reducer.answer_text(state, "t1"),
        )

    def test_streamed_text_is_neither_region_until_its_part_ends(self):
        state = self._streamed()
        self.assertEqual(self._texts(state), ("hello", "", ""))
        for channel, texts in (
            ("answer", ("", "", "hello")), ("narration", ("", "hello", "")),
        ):
            ended = reducer.reduce(state, {
                "v": 2, "type": "part.ended", "turn_id": "t1", "seq": 3,
                "part_id": "p0", "channel": channel,
            })
            self.assertEqual(self._texts(ended), texts)

    def test_streamed_text_nobody_named_is_never_the_answer(self):
        state = self._streamed()
        for frame in (
            {"v": 2, "type": "part.ended", "turn_id": "t1", "seq": 3, "part_id": "p0"},
            {"v": 2, "type": "part.ended", "turn_id": "t1", "seq": 3,
             "part_id": "p0", "channel": "unheard-of"},
            {"v": 2, "type": "turn.cancelled", "turn_id": "t1", "seq": 3,
             "reason": "user_cancel"},
        ):
            self.assertEqual(
                self._texts(reducer.reduce(state, frame)), ("", "hello", ""), frame,
            )

    def test_an_ending_never_renames_a_part_that_had_a_channel(self):
        state = reducer.reduce(reducer.empty_state(), self._started())
        state = reducer.reduce(state, self._part("t1", 1, "p0", "narration"))
        state = reducer.reduce(state, self._delta("t1", 2, "p0", "hello"))
        state = reducer.reduce(state, {
            "v": 2, "type": "part.ended", "turn_id": "t1", "seq": 3,
            "part_id": "p0", "channel": "answer",
        })
        self.assertEqual(self._texts(state), ("", "hello", ""))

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
            "v": 2, "type": "future.frame", "mystery": True,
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

    def test_an_unknown_numbered_frame_advances_seq_bookkeeping(self):
        state = reducer.empty_state()
        state = reducer.reduce(state, self._started())
        state = reducer.reduce(state, self._part("t1", 1, "p0", "answer"))
        state = reducer.reduce(state, self._delta("t1", 2, "p0", "hello"))
        state = reducer.reduce(state, {
            "v": 2, "type": "turn.progress", "turn_id": "t1", "seq": 3,
            "pct": 50,
        })
        state = reducer.reduce(state, self._delta("t1", 4, "p0", " world"))
        turn = state["turns"]["t1"]
        self.assertFalse(turn["needs_resume"])
        self.assertEqual(reducer.answer_text(state, "t1"), "hello world")
        self.assertEqual(turn["applied_seqs"], [0, 1, 2, 3, 4])

    def test_a_resync_after_the_terminal_is_ignored(self):
        state = reducer.empty_state()
        state = reducer.reduce(state, self._started())
        state = reducer.reduce(state, self._part("t1", 1, "p0", "answer"))
        state = reducer.reduce(state, self._delta("t1", 2, "p0", "live"))
        state = reducer.reduce(state, {
            "v": 2, "type": "turn.completed", "turn_id": "t1", "seq": 3,
            "final_message_id": 7, "final_text": "saved",
            "end_reason": "finished",
        })
        state = reducer.apply_resync(state, {
            "v": 2, "type": "turn.resync", "turn_id": "t1",
            "state": "ended", "final_message_id": 8,
        }, persisted_text="wiped")
        turn = state["turns"]["t1"]
        self.assertEqual(reducer.answer_text(state, "t1"), "saved")
        self.assertEqual(turn["terminal"]["type"], "turn.completed")
        self.assertEqual(turn["final_message_id"], 7)

    def test_a_paused_resync_anchors_on_the_next_live_frame(self):
        state = reducer.empty_state()
        state = reducer.reduce(state, self._started())
        state = reducer.reduce(state, self._part("t1", 1, "p0", "answer"))
        state = reducer.reduce(state, self._delta("t1", 2, "p0", "old"))
        state = reducer.reduce(state, {
            "v": 2, "type": "part.ended", "turn_id": "t1", "seq": 3,
            "part_id": "p0",
        })
        state = reducer.reduce(state, {
            "v": 2, "type": "turn.paused", "turn_id": "t1", "seq": 4,
            "pause_kind": "approval", "expires_at": None,
            "approval_id": "abcd1234",
        })
        state = reducer.apply_resync(state, {
            "v": 2, "type": "turn.resync", "turn_id": "t1",
            "state": "paused", "final_message_id": None,
        })
        state = reducer.reduce(state, {
            "v": 2, "type": "approval.resolved", "turn_id": "t1", "seq": 7,
            "approval_id": "abcd1234", "decision": "approved", "by": "alice",
        })
        state = reducer.reduce(state, {
            "v": 2, "type": "turn.resumed", "turn_id": "t1", "seq": 8,
        })
        state = reducer.reduce(state, self._part("t1", 9, "p1", "answer"))
        state = reducer.reduce(state, self._delta("t1", 10, "p1", "shown"))
        turn = state["turns"]["t1"]
        self.assertEqual(reducer.answer_text(state, "t1"), "shown")
        self.assertFalse(turn["needs_resume"])
        self.assertFalse(turn["gap"])

    def test_terminal_with_final_text_also_stores_final_message_id(self):
        state = reducer.empty_state()
        state = reducer.reduce(state, self._started())
        state = reducer.reduce(state, self._part("t1", 1, "p0", "answer"))
        state = reducer.reduce(state, {
            "v": 2, "type": "turn.completed", "turn_id": "t1", "seq": 2,
            "final_message_id": 42, "final_text": "done",
            "end_reason": "finished",
        })
        turn = state["turns"]["t1"]
        self.assertEqual(turn["final_message_id"], 42)
        self.assertEqual(turn["final_text"], "done")

    def test_terminal_closes_open_calls_and_approval_cards(self):
        state = reducer.empty_state()
        state = reducer.reduce(state, self._started())
        state = reducer.reduce(state, self._part("t1", 1, "p0", "answer"))
        state = reducer.reduce(state, self._delta("t1", 2, "p0", "live"))
        state = reducer.reduce(state, {
            "v": 2, "type": "tool.started", "turn_id": "t1", "seq": 3,
            "call_id": "c1", "name": "get_weather", "kind": "tool",
            "summary": "city: Paris",
        })
        state = reducer.reduce(state, {
            "v": 2, "type": "approval.requested", "turn_id": "t1",
            "seq": 4, "approval_id": "abcd1234", "owner": "alice",
            "prompt_text": "Approve?", "calls": [], "effects": None,
            "tier": None, "expires_at": None,
        })
        state = reducer.reduce(state, {
            "v": 2, "type": "turn.cancelled", "turn_id": "t1", "seq": 5,
            "reason": "user_cancel", "partial": True,
        })
        turn = state["turns"]["t1"]
        self.assertTrue(turn["tools"]["c1"].get("closed"))
        self.assertFalse(turn["approvals"]["abcd1234"].get("open", True))
        self.assertTrue(turn["parts"]["p0"]["ended"])

    def test_terminal_after_gap_with_only_final_id_awaits_reload(self):
        state = reducer.empty_state()
        state = reducer.reduce(state, self._started())
        state = reducer.reduce(state, self._part("t1", 1, "p0", "answer"))
        state = reducer.reduce(state, self._delta("t1", 2, "p0", "abc"))
        state = reducer.reduce(state, {
            "v": 2, "type": "turn.failed", "turn_id": "t1", "seq": 5,
            "reason_code": "error", "partial": True, "final_message_id": 9,
        })
        turn = state["turns"]["t1"]
        self.assertTrue(turn["awaiting_reload"])
        self.assertTrue(turn["incomplete"])
        self.assertEqual(turn["final_message_id"], 9)
        state = reducer.apply_persisted_text(state, "t1", "saved failure")
        self.assertEqual(reducer.answer_text(state, "t1"), "saved failure")
        self.assertFalse(state["turns"]["t1"]["awaiting_reload"])
        self.assertFalse(state["turns"]["t1"]["incomplete"])

    def test_error_frames_set_resume_actions(self):
        state = reducer.reduce(reducer.empty_state(), {
            "v": 2, "type": "error", "code": "resume_unavailable",
            "message": "That turn can't be replayed. Reload the messages.",
            "turn_id": "t1",
        })
        turn = state["turns"].get("t1")
        self.assertIsNotNone(turn)
        self.assertEqual(turn["resume_action"], "reload")
        state = reducer.reduce(reducer.empty_state(), {
            "v": 2, "type": "error", "code": "resume_limited",
            "message": "Too many resume requests.", "turn_id": "t1",
        })
        self.assertEqual(
            state["turns"]["t1"]["resume_action"], "wait_and_retry",
        )
        state = reducer.reduce(reducer.empty_state(), {
            "v": 2, "type": "error", "code": "server_error",
            "message": "Something went wrong on our side. Please try again.",
        })
        self.assertEqual(state["turns"], {})

    def test_a_delta_is_keyed_by_its_part_id_not_the_last_part(self):
        state = reducer.empty_state()
        state = reducer.reduce(state, self._started())
        state = reducer.reduce(state, self._part("t1", 1, "p0", "answer"))
        state = reducer.reduce(state, self._part("t1", 2, "p1", "answer"))
        state = reducer.reduce(state, self._delta("t1", 3, "p0", "a"))
        state = reducer.reduce(state, self._delta("t1", 4, "p1", "b"))
        parts = reducer.rendered_parts(state, "t1")
        self.assertEqual(parts["p0"]["text"], "a")
        self.assertEqual(parts["p1"]["text"], "b")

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

    def test_persona_payload_is_copied_on_start(self):
        persona = {"name": "Ops"}
        state = reducer.reduce(reducer.empty_state(), {
            "v": 2, "type": "turn.started", "turn_id": "t1", "seq": 0,
            "request_message_id": 1, "model": "m", "user": "alice",
            "persona": persona,
        })
        persona["name"] = "Changed"
        self.assertEqual(state["turns"]["t1"]["persona"], {"name": "Ops"})
        state = reducer.reduce(reducer.empty_state(), {
            "v": 2, "type": "turn.started", "turn_id": "t2", "seq": 0,
            "request_message_id": 1, "model": "m", "user": "alice",
            "persona": None,
        })
        self.assertIsNone(state["turns"]["t2"]["persona"])

    def test_terminal_clears_needs_resume_and_resume_error(self):
        state = reducer.empty_state()
        state = reducer.reduce(state, self._started())
        state = reducer.reduce(state, self._part("t1", 1, "p0", "answer"))
        state = reducer.reduce(state, self._delta("t1", 2, "p0", "abc"))
        state = reducer.reduce(state, self._delta("t1", 4, "p0", "gap"))
        self.assertTrue(state["turns"]["t1"]["needs_resume"])
        state = reducer.reduce(state, {
            "v": 2, "type": "error", "code": "resume_unavailable",
            "message": "That turn can't be replayed. Reload the messages.",
            "turn_id": "t1",
        })
        self.assertEqual(
            state["turns"]["t1"]["resume_action"], "reload",
        )
        state = reducer.reduce(state, {
            "v": 2, "type": "turn.completed", "turn_id": "t1", "seq": 5,
            "final_message_id": 1, "final_text": "done",
            "end_reason": "finished",
        })
        turn = state["turns"]["t1"]
        self.assertFalse(turn["needs_resume"])
        self.assertIsNone(turn["resume_action"])
        self.assertIsNone(turn["resume_error"])
        self.assertFalse(turn["awaiting_reload"])
        self.assertEqual(reducer.answer_text(state, "t1"), "done")

    def test_contiguous_empty_completion_is_not_incomplete(self):
        state = reducer.empty_state()
        state = reducer.reduce(state, self._started())
        state = reducer.reduce(state, {
            "v": 2, "type": "turn.completed", "turn_id": "t1", "seq": 1,
            "final_message_id": None, "end_reason": "reset",
        })
        turn = state["turns"]["t1"]
        self.assertTrue(turn["ended"])
        self.assertFalse(turn["incomplete"])
        self.assertFalse(turn["awaiting_reload"])
        self.assertEqual(reducer.answer_text(state, "t1"), "")

    def test_resume_limited_without_turn_id_sets_socket_action(self):
        state = reducer.reduce(reducer.empty_state(), {
            "v": 2, "type": "error", "code": "resume_limited",
            "message": "Too many resume requests.",
        })
        self.assertEqual(state["resume_action"], "wait_and_retry")
        self.assertEqual(state["resume_error"], "resume_limited")
        state2 = reducer.reduce(reducer.empty_state(), {
            "v": 2, "type": "error", "code": "resume_unavailable",
            "message": "That turn can't be replayed. Reload the messages.",
        })
        self.assertIsNone(state2["resume_action"])
        self.assertEqual(state2["turns"], {})
        state3 = reducer.reduce(reducer.empty_state(), {
            "v": 2, "type": "error", "code": "resume_unavailable",
            "message": "That turn can't be replayed. Reload the messages.",
            "turn_id": "t1",
        })
        self.assertEqual(
            state3["turns"]["t1"]["resume_action"], "reload",
        )
        state4 = reducer.reduce(state, self._started())
        self.assertIsNone(state4["resume_action"])

    def test_a_running_resync_anchors_on_the_active_part(self):
        for channel, text_of in (
            ("answer", reducer.answer_text),
            ("narration", reducer.narration_text),
            ("pending", reducer.pending_text),
        ):
            with self.subTest(channel=channel):
                state = reducer.reduce(
                    reducer.empty_state(), self._started(),
                )
                state = reducer.reduce(
                    state, self._part("t1", 1, "p0", "answer"),
                )
                state = reducer.reduce(
                    state, self._delta("t1", 2, "p0", "old"),
                )
                state = reducer.apply_resync(state, {
                    "v": 2, "type": "turn.resync", "turn_id": "t1",
                    "state": "running", "final_message_id": None,
                    "active_part": {
                        "part_id": "p2", "channel": channel,
                    },
                })
                state = reducer.reduce(
                    state, self._delta("t1", 8, "p2", "shown"),
                )
                self.assertEqual(text_of(state, "t1"), "shown")
                self.assertNotIn("p0", reducer.rendered_parts(state, "t1"))

    def test_resume_limited_is_tied_to_its_turn_id(self):
        state = reducer.reduce(reducer.empty_state(), self._started("t1"))
        state = reducer.reduce(state, self._started("t2"))
        state = reducer.reduce(state, {
            "v": 2, "type": "error", "code": "resume_limited",
            "message": "Too many resume requests.", "turn_id": "t1",
        })
        self.assertIsNone(state["resume_action"])
        self.assertIsNone(state["resume_error"])
        self.assertEqual(
            state["turns"]["t1"]["resume_action"], "wait_and_retry",
        )
        self.assertEqual(
            state["turns"]["t1"]["resume_error"], "resume_limited",
        )
        self.assertIsNone(state["turns"]["t2"]["resume_action"])
        self.assertIsNone(state["turns"]["t2"]["resume_error"])

    def test_an_error_after_the_turn_ended_changes_nothing(self):
        state = reducer.reduce(reducer.empty_state(), self._started())
        state = reducer.reduce(state, {
            "v": 2, "type": "turn.completed", "turn_id": "t1", "seq": 1,
            "final_message_id": 4, "final_text": "done",
            "end_reason": "finished",
        })
        after = reducer.reduce(state, {
            "v": 2, "type": "error", "code": "resume_unavailable",
            "message": "That turn can't be replayed. Reload the messages.",
            "turn_id": "t1",
        })
        turn = after["turns"]["t1"]
        self.assertIsNone(turn["resume_action"])
        self.assertIsNone(turn["resume_error"])
        self.assertIsNone(after["resume_action"])
        self.assertEqual(reducer.answer_text(after, "t1"), "done")

    def test_stale_frame_does_not_consume_resync_anchor(self):
        state = reducer.empty_state()
        state = reducer.reduce(state, self._started())
        state = reducer.reduce(state, self._part("t1", 1, "p0", "answer"))
        state = reducer.reduce(state, self._delta("t1", 2, "p0", "old"))
        state = reducer.apply_resync(state, {
            "v": 2, "type": "turn.resync", "turn_id": "t1",
            "state": "running", "final_message_id": None,
        })
        state = reducer.reduce(state, self._part("t1", 8, "p1", "answer"))
        state = reducer.apply_resync(state, {
            "v": 2, "type": "turn.resync", "turn_id": "t1",
            "state": "running", "final_message_id": None,
        })
        state = reducer.reduce(
            state, self._delta("t1", 5, "p0", "STALE"),
        )
        self.assertEqual(reducer.answer_text(state, "t1"), "")
        self.assertEqual(state["turns"]["t1"]["last_seq"], 8)
        self.assertTrue(state["turns"]["t1"]["resync_running"])
        state = reducer.reduce(
            state, self._delta("t1", 12, "p1", "new"),
        )
        self.assertEqual(reducer.answer_text(state, "t1"), "new")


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

    def test_validator_tightens_non_null_and_conditional_fields(self):
        started = {
            "v": 2, "type": "turn.started", "turn_id": "t1", "seq": 0,
            "request_message_id": 1, "model": "m", "user": "alice",
            "persona": None,
        }
        self.assertEqual(validate_frame(started), [])
        self.assertTrue(validate_frame({**started, "user": None}))
        self.assertTrue(
            validate_frame({**started, "request_message_id": None}),
        )
        paused = {
            "v": 2, "type": "turn.paused", "turn_id": "t1", "seq": 1,
            "pause_kind": "approval", "expires_at": None,
            "approval_id": "abcd1234",
        }
        self.assertEqual(validate_frame(paused), [])
        self.assertTrue(validate_frame({
            key: value for key, value in paused.items()
            if key != "approval_id"
        }))
        self.assertEqual(validate_frame({
            key: value for key, value in paused.items()
            if key != "approval_id"
        } | {"pause_kind": "budget"}), [])
        self.assertTrue(validate_frame({
            **paused, "pause_kind": "budget",
        }))
        result = {
            "v": 2, "type": "tool.result", "turn_id": "t1", "seq": 1,
            "call_id": "c1", "status": "ok", "duration_ms": None,
        }
        self.assertEqual(validate_frame(result), [])
        self.assertTrue(
            validate_frame({**result, "receipt_id": None}),
        )
        failed = {
            "v": 2, "type": "turn.failed", "turn_id": "t1", "seq": 1,
            "reason_code": "error", "partial": False,
        }
        self.assertEqual(validate_frame(failed), [])
        self.assertTrue(
            validate_frame({**failed, "final_message_id": None}),
        )
        card = {
            "v": 2, "type": "approval.requested", "turn_id": "t1", "seq": 1,
            "approval_id": "abcd1234", "owner": "alice", "prompt_text": "?",
            "calls": [], "effects": None, "tier": None, "expires_at": None,
        }
        self.assertEqual(validate_frame(card), [])
        self.assertTrue(validate_frame({**card, "owner": None}))

    def test_seq_is_forbidden_on_error_and_turn_resync(self):
        error = {
            "v": 2, "type": "error", "code": "resume_denied",
            "message": "That turn cannot be resumed.",
        }
        self.assertEqual(validate_frame(error), [])
        self.assertTrue(validate_frame({**error, "seq": 0}))
        resync = {
            "v": 2, "type": "turn.resync", "turn_id": "t1",
            "state": "running", "final_message_id": None,
            "active_part": {"part_id": "p0", "channel": "answer"},
        }
        self.assertEqual(validate_frame(resync), [])
        self.assertTrue(validate_frame({**resync, "seq": 0}))
        self.assertEqual(validate_frame({**resync, "active_part": None}), [])

    def test_a_turn_queued_frame_with_seq_is_rejected(self):
        queued = {
            "v": 2, "type": "turn.queued", "turn_id": "t1", "position": 1,
            "depth": 0, "request_message_id": 9, "user": "alice",
        }
        self.assertEqual(validate_frame(queued), [])
        self.assertTrue(validate_frame({**queued, "seq": 0}))

    def test_validator_rejects_non_string_type_and_negative_seq(self):
        errors = validate_frame({"v": 2, "type": []})
        self.assertTrue(errors)
        with self.assertRaises(AssertionError):
            assert_valid_frame({"v": 2, "type": []})
        delta = {
            "v": 2, "type": "text.delta", "turn_id": "t1", "seq": 0,
            "part_id": "p0", "text": "ok",
        }
        self.assertEqual(validate_frame(delta), [])
        self.assertTrue(validate_frame({**delta, "seq": -1}))
        queued = {
            "v": 2, "type": "turn.queued", "turn_id": "t1", "position": 1,
            "depth": 0, "request_message_id": 9, "user": "alice",
        }
        self.assertEqual(validate_frame(queued), [])
        self.assertTrue(validate_frame({**queued, "request_message_id": None}))
        self.assertTrue(validate_frame({**queued, "seq": 0}))


def _seeds_failing(reduce_fn=reducer.reduce,
                   resync_fn=reducer.apply_resync,
                   persisted_fn=reducer.apply_persisted_text,
                   expected_invariant=""):
    failed = 0
    for seed in SEEDS:
        try:
            _run_seed(
                seed, reduce_fn=reduce_fn, resync_fn=resync_fn,
                persisted_fn=persisted_fn, shrink=False,
            )
        except AssertionError as exc:
            if (
                expected_invariant
                and expected_invariant not in str(exc)
            ):
                continue
            failed += 1
    return failed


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
        self.assertIn("reduced trace", message)

    def test_fuzzer_bites_ignored_terminal_final_text(self):
        def broken(state, frame):
            if (
                isinstance(frame, dict)
                and frame.get("type") in reducer.TERMINAL_TYPES
                and "final_text" in frame
            ):
                frame = {
                    key: value for key, value in frame.items()
                    if key != "final_text"
                }
            return reducer.reduce(state, frame)

        self.assertGreater(_seeds_failing(reduce_fn=broken), 0)
        self.assertGreaterEqual(
            _seeds_failing(reduce_fn=broken, expected_invariant="invariant 4"),
            6,
        )

    def test_fuzzer_bites_noop_persisted_text(self):
        def noop(state, turn_id, text):
            return state

        self.assertGreater(
            _seeds_failing(persisted_fn=noop), 0,
        )
        self.assertGreaterEqual(
            _seeds_failing(
                persisted_fn=noop, expected_invariant="invariant 4",
            ),
            6,
        )

    def test_fuzzer_bites_dropped_resync_persisted_text(self):
        def drop_persisted(state, frame, persisted_text=None):
            return reducer.apply_resync(state, frame, persisted_text=None)

        self.assertGreater(
            _seeds_failing(resync_fn=drop_persisted), 0,
        )
        self.assertGreaterEqual(
            _seeds_failing(
                resync_fn=drop_persisted, expected_invariant="invariant 4",
            ),
            6,
        )

    def test_fuzzer_bites_glue_across_a_gap(self):
        def broken(state, frame):
            if (
                isinstance(frame, dict)
                and frame.get("type") == "text.delta"
                and isinstance(frame.get("seq"), int)
                and not isinstance(frame.get("seq"), bool)
                and isinstance(frame.get("turn_id"), str)
            ):
                tid = frame["turn_id"]
                turn = state.get("turns", {}).get(tid) if isinstance(state, dict) else None
                if (
                    isinstance(turn, dict)
                    and frame["seq"] not in turn.get("applied_seqs", [])
                    and frame["seq"] > turn.get("last_seq", -1) + 1
                    and not turn.get("resync_running")
                ):
                    state = copy.deepcopy(state)
                    state["turns"][tid]["last_seq"] = frame["seq"] - 1
            return reducer.reduce(state, frame)

        failed = _seeds_failing(
            reduce_fn=broken, expected_invariant="invariant 3",
        )
        self.assertGreaterEqual(failed, 6)

    def test_fuzzer_bites_dropped_terminal_guard(self):
        def broken(state, frame):
            if isinstance(frame, dict) and frame.get("type") in reducer.TERMINAL_TYPES:
                tid = frame.get("turn_id")
                turn = state.get("turns", {}).get(tid) if isinstance(state, dict) else None
                if isinstance(turn, dict) and turn.get("terminal") is not None:
                    state = copy.deepcopy(state)
                    state["turns"][tid]["terminal"] = None
            return reducer.reduce(state, frame)

        self.assertGreater(_seeds_failing(reduce_fn=broken), 0)
        self.assertGreater(
            _seeds_failing(
                reduce_fn=broken, expected_invariant="invariant 5",
            ),
            0,
        )

    def test_fuzzer_bites_delta_to_last_part(self):
        def broken(state, frame):
            if isinstance(frame, dict) and frame.get("type") == "text.delta":
                tid = frame.get("turn_id")
                turn = state.get("turns", {}).get(tid) if isinstance(state, dict) else None
                if isinstance(turn, dict) and turn.get("part_order"):
                    frame = {
                        **frame, "part_id": turn["part_order"][-1],
                    }
            return reducer.reduce(state, frame)

        self.assertGreater(_seeds_failing(reduce_fn=broken), 0)
        self.assertGreater(
            _seeds_failing(
                reduce_fn=broken, expected_invariant="invariant 1",
            ),
            0,
        )

    def test_fuzzer_bites_double_text_effect(self):
        def broken(state, frame):
            new_state = reducer.reduce(state, frame)
            if isinstance(frame, dict) and frame.get("type") == "text.delta":
                tid, pid = frame.get("turn_id"), frame.get("part_id")
                turn = new_state.get("turns", {}).get(tid)
                if isinstance(turn, dict) and pid in turn.get("parts", {}):
                    new_state = copy.deepcopy(new_state)
                    new_state["turns"][tid]["parts"][pid]["text"] += frame["text"]
            return new_state

        self.assertGreater(_seeds_failing(reduce_fn=broken), 0)
        self.assertGreater(
            _seeds_failing(
                reduce_fn=broken, expected_invariant="invariant 3",
            ),
            0,
        )

    def test_fuzzer_bites_unanchored_resync(self):
        def unanchored(state, frame, persisted_text=None):
            new_state = reducer.apply_resync(
                state, frame, persisted_text=persisted_text,
            )
            if isinstance(frame, dict) and frame.get("state") in ("running", "paused"):
                tid = frame.get("turn_id")
                turn = new_state.get("turns", {}).get(tid)
                if isinstance(turn, dict) and not turn.get("ended"):
                    new_state = copy.deepcopy(new_state)
                    new_state["turns"][tid]["resync_running"] = False
            return new_state

        self.assertGreater(_seeds_failing(resync_fn=unanchored), 0)
        self.assertGreater(
            _seeds_failing(
                resync_fn=unanchored, expected_invariant="invariant 3",
            ),
            0,
        )

    def test_fuzzer_bites_dropped_resync_part_continuation(self):
        def broken(state, frame):
            if isinstance(frame, dict) and frame.get("type") == "text.delta":
                tid, pid = frame.get("turn_id"), frame.get("part_id")
                turn = state.get("turns", {}).get(tid) if isinstance(state, dict) else None
                if (
                    isinstance(turn, dict)
                    and pid not in turn.get("parts", {})
                    and pid in turn.get("part_channels", {})
                ):
                    state = copy.deepcopy(state)
                    del state["turns"][tid]["part_channels"][pid]
            return reducer.reduce(state, frame)

        self.assertGreater(_seeds_failing(reduce_fn=broken), 0)
        self.assertGreater(
            _seeds_failing(
                reduce_fn=broken, expected_invariant="invariant 3",
            ),
            0,
        )

    def test_fuzzer_bites_missing_terminal_record(self):
        def broken(state, frame):
            new_state = reducer.reduce(state, frame)
            if isinstance(frame, dict) and frame.get("type") in reducer.TERMINAL_TYPES:
                tid = frame.get("turn_id")
                turn = new_state.get("turns", {}).get(tid)
                if isinstance(turn, dict) and turn.get("terminal") is not None:
                    new_state = copy.deepcopy(new_state)
                    new_state["turns"][tid]["terminal"] = None
            return new_state

        self.assertGreater(
            _seeds_failing(
                reduce_fn=broken, expected_invariant="invariant 5",
            ),
            0,
        )


if __name__ == "__main__":
    unittest.main()
