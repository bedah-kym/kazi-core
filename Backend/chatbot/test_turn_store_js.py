"""Parity and invariant tests for the JS frame adapter and turn store.

Runs ``chatbot/static/js/turn-store.js`` under plain Node and compares its
JSON state with ``chatbot.stream_reducer`` for every frame sequence in
``ReducerRuleTests`` and for every seeded chaos plan, after every step.
"""
from __future__ import annotations

import asyncio
import copy
import json
import os
import shutil
import sys
import unittest
from pathlib import Path

from chatbot import stream_reducer as reducer
from chatbot import test_stream_adversarial as adversarial

NODE_MODULE = Path(__file__).resolve().parent / "static" / "js" / "turn-store.js"
NODE_RUNNER = r"""
const fs = require('fs');
const input = JSON.parse(fs.readFileSync(0, 'utf8'));
const out = {jobs: []};
try {
    const mod = require(input.module);
    const api = {
        emptyState: mod.emptyState || mod.empty_state,
        reduce: mod.reduce,
        applyResync: mod.applyResync || mod.apply_resync,
        applyReplay: mod.applyReplay || mod.apply_replay,
        applyPersistedText: mod.applyPersistedText || mod.apply_persisted_text,
        onDisconnect: mod.onDisconnect || mod.on_disconnect,
        renderedParts: mod.renderedParts || mod.rendered_parts,
        answerText: mod.answerText || mod.answer_text,
        narrationText: mod.narrationText || mod.narration_text,
    };
    function applyOp(state, op) {
        if (op.op === 'empty') return api.emptyState();
        if (op.op === 'reduce') return api.reduce(state, op.frame);
        if (op.op === 'resync') {
            return api.applyResync(
                state, op.frame,
                op.persisted_text === undefined ? null : op.persisted_text
            );
        }
        if (op.op === 'replay') return api.applyReplay(state, op.frames);
        if (op.op === 'persisted_text') {
            return api.applyPersistedText(state, op.turn_id, op.text);
        }
        if (op.op === 'disconnect') return api.onDisconnect(state);
        throw new Error('unknown op ' + op.op);
    }
    function viewsOf(state) {
        const turns = state && state.turns && typeof state.turns === 'object'
            ? state.turns : {};
        const views = {};
        Object.keys(turns).forEach(function (tid) {
            views[tid] = {
                parts: api.renderedParts(state, tid),
                answer: api.answerText(state, tid),
                narration: api.narrationText(state, tid),
            };
        });
        return views;
    }
    out.jobs = input.jobs.map(function (job) {
        let state = null;
        const states = [];
        const views = [];
        for (let i = 0; i < job.ops.length; i += 1) {
            try {
                state = applyOp(state, job.ops[i]);
            } catch (err) {
                return {
                    name: job.name,
                    error: 'op ' + i + ': ' + (err && err.stack ? err.stack : String(err)),
                };
            }
            states.push(state);
            if (job.with_views) views.push(viewsOf(state));
        }
        return {name: job.name, states: states, views: views};
    });
} catch (err) {
    out.error = err && err.stack ? err.stack : String(err);
}
process.stdout.write(JSON.stringify(out));
"""


def _run_async(coroutine):
    if sys.platform == "win32":
        loop = asyncio.ProactorEventLoop()
        try:
            return loop.run_until_complete(coroutine)
        finally:
            loop.close()
    return asyncio.run(coroutine)


def _run_process(args, stdin_text, timeout):
    async def run():
        process = await asyncio.create_subprocess_exec(  # nosec B603,B607 - fixed argv, no shell
            *args,
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        try:
            stdout, stderr = await asyncio.wait_for(
                process.communicate(stdin_text.encode("utf-8")),
                timeout=timeout,
            )
        except asyncio.TimeoutError:
            process.kill()
            await process.wait()
            raise AssertionError("process timed out after %ss" % timeout) from None
        return (
            process.returncode,
            stdout.decode("utf-8", errors="replace"),
            stderr.decode("utf-8", errors="replace"),
        )

    return _run_async(run())


def _require_node(which=None, environ=None):
    which = which or shutil.which
    env = os.environ if environ is None else environ
    node = which("node")
    if node:
        return node
    if "CI" in env:
        raise AssertionError(
            "node is required to run the turn store JS tests when CI is set; "
            "GitHub's ubuntu-latest runner provides Node 20+."
        )
    raise unittest.SkipTest("node is not installed and CI is not set")


def _first_dict_difference(expected, actual, path):
    for key in sorted(set(expected) | set(actual)):
        child = "%s.%s" % (path, key) if path else str(key)
        if key not in expected:
            return child, "<missing>", actual[key]
        if key not in actual:
            return child, expected[key], "<missing>"
        diff = _first_difference(expected[key], actual[key], child)
        if diff is not None:
            return diff
    return None


def _first_list_difference(expected, actual, path):
    if len(expected) != len(actual):
        return (
            path or "<root>",
            "length %d" % len(expected),
            "length %d" % len(actual),
        )
    for index, (left, right) in enumerate(zip(expected, actual)):
        diff = _first_difference(left, right, "%s[%d]" % (path, index))
        if diff is not None:
            return diff
    return None


def _first_difference(expected, actual, path=""):
    if isinstance(expected, dict) and isinstance(actual, dict):
        return _first_dict_difference(expected, actual, path)
    if isinstance(expected, list) and isinstance(actual, list):
        return _first_list_difference(expected, actual, path)
    if type(expected) is not type(actual) or expected != actual:
        return path or "<root>", expected, actual
    return None


def _expected_views(state):
    if not isinstance(state, dict):
        return {}
    turns = state.get("turns", {})
    if not isinstance(turns, dict):
        return {}
    return {
        str(tid): {
            "parts": reducer.rendered_parts(state, tid),
            "answer": reducer.answer_text(state, tid),
            "narration": reducer.narration_text(state, tid),
        }
        for tid in turns
    }


def _call_arg(args, kwargs, index, name):
    if len(args) > index:
        return args[index]
    return kwargs.get(name)


def _op_reduce(args, kwargs):
    return {
        "op": "reduce",
        "frame": copy.deepcopy(_call_arg(args, kwargs, 1, "frame")),
    }


def _op_resync(args, kwargs):
    return {
        "op": "resync",
        "frame": copy.deepcopy(_call_arg(args, kwargs, 1, "frame")),
        "persisted_text": copy.deepcopy(
            _call_arg(args, kwargs, 2, "persisted_text"),
        ),
    }


def _op_replay(args, kwargs):
    return {
        "op": "replay",
        "frames": copy.deepcopy(_call_arg(args, kwargs, 1, "frames")),
    }


def _op_persisted_text(args, kwargs):
    return {
        "op": "persisted_text",
        "turn_id": copy.deepcopy(_call_arg(args, kwargs, 1, "turn_id")),
        "text": copy.deepcopy(_call_arg(args, kwargs, 2, "text")),
    }


def _op_disconnect(args, kwargs):
    return {"op": "disconnect"}


_OP_BUILDERS = {
    "reduce": _op_reduce,
    "apply_resync": _op_resync,
    "apply_replay": _op_replay,
    "apply_persisted_text": _op_persisted_text,
    "on_disconnect": _op_disconnect,
}


class _RuleRecorder:
    def __init__(self):
        self.originals = {
            name: getattr(reducer, name)
            for name in ("empty_state",) + tuple(_OP_BUILDERS)
        }
        self.sequences = []
        self.depth = 0
        self.current = None

    def _start(self, out):
        seq = {"name": None, "ops": [{"op": "empty"}], "states": [out]}
        self.sequences.append(seq)
        self.current = seq

    def empty_state(self, *args, **kwargs):
        if self.depth:
            return self.originals["empty_state"](*args, **kwargs)
        out = self.originals["empty_state"]()
        self._start(out)
        return out

    def _record(self, name, args, kwargs):
        if self.depth:
            return self.originals[name](*args, **kwargs)
        op = _OP_BUILDERS[name](args, kwargs)
        self.depth += 1
        try:
            out = self.originals[name](*args, **kwargs)
        finally:
            self.depth -= 1
        self.current["ops"].append(op)
        self.current["states"].append(out)
        return out

    def _bind(self, name):
        def wrapper(*args, **kwargs):
            return self._record(name, args, kwargs)

        return wrapper

    def install(self):
        reducer.empty_state = self.empty_state
        for name in _OP_BUILDERS:
            setattr(reducer, name, self._bind(name))

    def restore(self):
        for name, original in self.originals.items():
            setattr(reducer, name, original)


def _record_rule_sequences():
    recorder = _RuleRecorder()
    recorder.install()
    names = [
        name for name in dir(adversarial.ReducerRuleTests)
        if name.startswith("test_")
    ]
    try:
        for name in sorted(names):
            before = len(recorder.sequences)
            test = adversarial.ReducerRuleTests(name)
            getattr(test, name)()
            for seq in recorder.sequences[before:]:
                seq["name"] = name
    finally:
        recorder.restore()
    return recorder.sequences, names


def _record_seed_ops(seed):
    originals = {
        name: getattr(reducer, name)
        for name in (
            "empty_state", "reduce", "apply_resync", "apply_persisted_text",
            "on_disconnect",
        )
    }
    truths, plan = adversarial._plan_for_seed(seed)
    ctx = adversarial._new_ctx(truths)
    ops = [{"op": "empty", "step": -1}]
    states = [originals["empty_state"]()]
    step_box = [-1]

    def append(op, out):
        op["step"] = step_box[0]
        ops.append(op)
        states.append(out)
        return out

    def reduce_fn(state, frame):
        out = originals["reduce"](state, frame)
        return append({"op": "reduce", "frame": copy.deepcopy(frame)}, out)

    def resync_fn(state, frame, persisted_text=None):
        out = originals["apply_resync"](
            state, frame, persisted_text=persisted_text,
        )
        return append({
            "op": "resync",
            "frame": copy.deepcopy(frame),
            "persisted_text": copy.deepcopy(persisted_text),
        }, out)

    def persisted_fn(state, turn_id, text):
        out = originals["apply_persisted_text"](state, turn_id, text)
        return append({
            "op": "persisted_text",
            "turn_id": copy.deepcopy(turn_id),
            "text": copy.deepcopy(text),
        }, out)

    def disconnect_fn(state):
        out = originals["on_disconnect"](state)
        return append({"op": "disconnect"}, out)

    reducer.on_disconnect = disconnect_fn
    try:
        state = states[0]
        for step, op in enumerate(plan):
            step_box[0] = step
            state = adversarial._apply_step(
                state, op, ctx, reduce_fn, resync_fn, persisted_fn,
            )
    finally:
        reducer.on_disconnect = originals["on_disconnect"]
    return ops, states, plan


class NodeAvailabilityTests(unittest.TestCase):
    def test_missing_node_skips_locally_and_fails_clearly_in_ci(self):
        with self.assertRaises(unittest.SkipTest):
            _require_node(which=lambda _name: None, environ={})
        with self.assertRaises(AssertionError) as caught:
            _require_node(
                which=lambda _name: None, environ={"CI": "true"},
            )
        self.assertIn("node", str(caught.exception).lower())


class TurnStoreJsTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.node = _require_node()

    def _run_jobs(self, jobs):
        payload = {
            "module": str(NODE_MODULE),
            "jobs": jobs,
        }
        returncode, stdout, stderr = _run_process(
            [self.node, "-e", NODE_RUNNER], json.dumps(payload), 60,
        )
        if returncode != 0:
            raise AssertionError(
                "node exited %d: %s" % (returncode, stderr[-2000:]),
            )
        try:
            result = json.loads(stdout)
        except ValueError as exc:
            raise AssertionError(
                "node output was not JSON: %s" % exc,
            ) from None
        if "error" in result:
            raise AssertionError("node runner error: %s" % result["error"])
        return result["jobs"]

    def _run_ops(self, ops):
        job = self._run_jobs([
            {"name": "ops", "ops": ops, "with_views": True},
        ])[0]
        self.assertNotIn("error", job, job.get("error"))
        self.assertEqual(len(job["states"]), len(ops))
        return job

    def _assert_job_matches(self, job, expected_states, labels, prefix):
        self.assertNotIn("error", job, "%s: %s" % (prefix, job.get("error")))
        actual_states = job["states"]
        self.assertEqual(len(actual_states), len(expected_states), prefix)
        for index, (expected, actual) in enumerate(
            zip(expected_states, actual_states),
        ):
            diff = _first_difference(expected, actual)
            if diff is not None:
                key, expected_value, actual_value = diff
                raise AssertionError(
                    "%s step=%s op=%d first differing key=%s "
                    "expected=%r actual=%r" % (
                        prefix, labels[index], index, key,
                        expected_value, actual_value,
                    ),
                )
            expected_views = _expected_views(expected)
            diff = _first_difference(expected_views, job["views"][index])
            if diff is not None:
                key, expected_value, actual_value = diff
                raise AssertionError(
                    "%s step=%s op=%d first differing key=views.%s "
                    "expected=%r actual=%r" % (
                        prefix, labels[index], index, key,
                        expected_value, actual_value,
                    ),
                )

    def test_node_loads_the_module_with_the_public_api(self):
        probe = (
            "const mod = require(process.argv[1]);"
            "console.log(JSON.stringify(Object.keys(mod).sort()));"
        )
        returncode, stdout, stderr = _run_process(
            [self.node, "-e", probe, str(NODE_MODULE)], "", 30,
        )
        self.assertEqual(returncode, 0, stderr)
        keys = set(json.loads(stdout))
        required = {
            "empty_state", "reduce", "apply_resync", "apply_replay",
            "apply_persisted_text", "on_disconnect", "rendered_parts",
            "answer_text", "narration_text",
        }
        self.assertTrue(required <= keys, required - keys)

    def test_browser_window_global_exposes_kazi_turns(self):
        probe = r"""
const fs = require('fs');
const vm = require('vm');
const source = fs.readFileSync(process.argv[1], 'utf8');
const window = {};
vm.runInNewContext(source, {window: window});
const api = window.KaziTurns || {};
const state = api.empty_state ? api.reduce(api.empty_state(), {
    v: 2, type: 'turn.started', turn_id: 't1', seq: 0,
    request_message_id: 1, model: 'm', user: 'alice', persona: null
}) : null;
console.log(JSON.stringify({
    keys: Object.keys(api).sort(),
    started: Boolean(state && state.turns && state.turns.t1 && state.turns.t1.started)
}));
"""
        returncode, stdout, stderr = _run_process(
            [self.node, "-e", probe, str(NODE_MODULE)], "", 30,
        )
        self.assertEqual(returncode, 0, stderr)
        payload = json.loads(stdout)
        required = {
            "empty_state", "reduce", "apply_resync", "apply_replay",
            "apply_persisted_text", "on_disconnect", "rendered_parts",
            "answer_text", "narration_text",
        }
        self.assertTrue(required <= set(payload["keys"]), payload["keys"])
        self.assertTrue(payload["started"])

    def test_proto_keys_are_stored_as_own_json_keys(self):
        ops = [
            {"op": "empty"},
            {"op": "reduce", "frame": {
                "v": 2, "type": "turn.started", "turn_id": "__proto__",
                "seq": 0, "request_message_id": 1, "model": "m",
                "user": "alice", "persona": None,
            }},
            {"op": "reduce", "frame": {
                "v": 2, "type": "part.started", "turn_id": "__proto__",
                "seq": 1, "part_id": "__proto__", "channel": "answer",
            }},
            {"op": "reduce", "frame": {
                "v": 2, "type": "text.delta", "turn_id": "__proto__",
                "seq": 2, "part_id": "__proto__", "text": "x",
            }},
        ]
        job = self._run_ops(ops)
        state = job["states"][-1]
        self.assertIn("__proto__", state["turns"])
        turn = state["turns"]["__proto__"]
        self.assertTrue(turn["started"])
        self.assertIn("__proto__", turn["parts"])
        self.assertEqual(turn["parts"]["__proto__"]["text"], "x")
        self.assertEqual(turn["part_order"], ["__proto__"])

    def test_reducer_rule_sequences_match_python(self):
        sequences, names = _record_rule_sequences()
        self.assertTrue(sequences)
        no_ops = [
            name for name in names
            if name not in {seq["name"] for seq in sequences}
        ]
        self.assertEqual(no_ops, ["test_docstring_names_the_final_text_source_key"])
        jobs = [
            {
                "name": seq["name"],
                "ops": seq["ops"],
                "with_views": True,
            }
            for seq in sequences
        ]
        results = self._run_jobs(jobs)
        for seq, job in zip(sequences, results):
            labels = ["op%d" % i for i in range(len(seq["ops"]))]
            self._assert_job_matches(
                job, seq["states"], labels,
                "rule=%s" % seq["name"],
            )

    def test_seeded_chaos_plans_match_python_for_every_seed(self):
        jobs = []
        recorded = []
        for seed in adversarial.SEEDS:
            ops, states, plan = _record_seed_ops(seed)
            labels = ["plan%d" % op["step"] for op in ops]
            recorded.append((seed, ops, states, labels, plan))
            jobs.append({
                "name": "seed=%d" % seed,
                "ops": ops,
                "with_views": True,
            })
        results = self._run_jobs(jobs)
        for (seed, _ops, states, labels, plan), job in zip(recorded, results):
            self.assertTrue(plan)
            self._assert_job_matches(
                job, states, labels, "seed=%d" % seed,
            )

    def test_one_terminal_state_per_turn(self):
        ops = [
            {"op": "empty"},
            {"op": "reduce", "frame": {
                "v": 2, "type": "turn.started", "turn_id": "t1", "seq": 0,
                "request_message_id": 1, "model": "m", "user": "alice",
                "persona": None,
            }},
            {"op": "reduce", "frame": {
                "v": 2, "type": "turn.cancelled", "turn_id": "t1", "seq": 1,
                "reason": "user_cancel", "partial": False,
            }},
            {"op": "reduce", "frame": {
                "v": 2, "type": "turn.completed", "turn_id": "t1", "seq": 2,
                "final_message_id": 9, "final_text": "late",
                "end_reason": "finished",
            }},
        ]
        job = self._run_ops(ops)
        final = job["states"][-1]["turns"]["t1"]
        self.assertEqual(final["terminal"]["type"], "turn.cancelled")
        self.assertEqual(job["views"][-1]["t1"]["answer"], "")

    def test_each_seq_is_applied_at_most_once(self):
        ops = [
            {"op": "empty"},
            {"op": "reduce", "frame": {
                "v": 2, "type": "turn.started", "turn_id": "t1", "seq": 0,
                "request_message_id": 1, "model": "m", "user": "alice",
                "persona": None,
            }},
            {"op": "reduce", "frame": {
                "v": 2, "type": "part.started", "turn_id": "t1", "seq": 1,
                "part_id": "p0", "channel": "answer",
            }},
            {"op": "reduce", "frame": {
                "v": 2, "type": "text.delta", "turn_id": "t1", "seq": 2,
                "part_id": "p0", "text": "hi",
            }},
            {"op": "resync", "frame": {
                "v": 2, "type": "turn.resync", "turn_id": "t1",
                "state": "running", "final_message_id": None,
            }, "persisted_text": None},
            {"op": "reduce", "frame": {
                "v": 2, "type": "text.delta", "turn_id": "t1", "seq": 2,
                "part_id": "p0", "text": "hi",
            }},
        ]
        job = self._run_ops(ops)
        turn = job["states"][-1]["turns"]["t1"]
        self.assertEqual(turn["applied_seqs"], [0, 1, 2])
        self.assertTrue(turn["resync_running"])
        self.assertEqual(job["views"][-1]["t1"]["answer"], "")

    def test_a_gap_marks_resume_and_is_never_glued_over(self):
        ops = [
            {"op": "empty"},
            {"op": "reduce", "frame": {
                "v": 2, "type": "turn.started", "turn_id": "t1", "seq": 0,
                "request_message_id": 1, "model": "m", "user": "alice",
                "persona": None,
            }},
            {"op": "reduce", "frame": {
                "v": 2, "type": "part.started", "turn_id": "t1", "seq": 1,
                "part_id": "p0", "channel": "answer",
            }},
            {"op": "reduce", "frame": {
                "v": 2, "type": "text.delta", "turn_id": "t1", "seq": 2,
                "part_id": "p0", "text": "abc",
            }},
            {"op": "reduce", "frame": {
                "v": 2, "type": "text.delta", "turn_id": "t1", "seq": 4,
                "part_id": "p0", "text": "XYZ",
            }},
        ]
        job = self._run_ops(ops)
        turn = job["states"][-1]["turns"]["t1"]
        self.assertTrue(turn["needs_resume"])
        self.assertTrue(turn["gap"])
        self.assertEqual(turn["last_seq"], 2)
        self.assertEqual(turn["applied_seqs"], [0, 1, 2])
        self.assertEqual(job["views"][-1]["t1"]["answer"], "abc")

    def test_parts_are_never_merged_across_part_id(self):
        ops = [
            {"op": "empty"},
            {"op": "reduce", "frame": {
                "v": 2, "type": "turn.started", "turn_id": "t1", "seq": 0,
                "request_message_id": 1, "model": "m", "user": "alice",
                "persona": None,
            }},
            {"op": "reduce", "frame": {
                "v": 2, "type": "part.started", "turn_id": "t1", "seq": 1,
                "part_id": "p0", "channel": "answer",
            }},
            {"op": "reduce", "frame": {
                "v": 2, "type": "part.started", "turn_id": "t1", "seq": 2,
                "part_id": "p1", "channel": "answer",
            }},
            {"op": "reduce", "frame": {
                "v": 2, "type": "text.delta", "turn_id": "t1", "seq": 3,
                "part_id": "p0", "text": "a",
            }},
            {"op": "reduce", "frame": {
                "v": 2, "type": "text.delta", "turn_id": "t1", "seq": 4,
                "part_id": "p1", "text": "b",
            }},
        ]
        job = self._run_ops(ops)
        parts = job["views"][-1]["t1"]["parts"]
        self.assertEqual(parts["p0"]["text"], "a")
        self.assertEqual(parts["p1"]["text"], "b")
        self.assertEqual(job["views"][-1]["t1"]["answer"], "ab")

    def test_disconnect_is_not_cancel(self):
        ops = [
            {"op": "empty"},
            {"op": "reduce", "frame": {
                "v": 2, "type": "turn.started", "turn_id": "t1", "seq": 0,
                "request_message_id": 1, "model": "m", "user": "alice",
                "persona": None,
            }},
            {"op": "reduce", "frame": {
                "v": 2, "type": "part.started", "turn_id": "t1", "seq": 1,
                "part_id": "p0", "channel": "answer",
            }},
            {"op": "reduce", "frame": {
                "v": 2, "type": "text.delta", "turn_id": "t1", "seq": 2,
                "part_id": "p0", "text": "kept",
            }},
            {"op": "disconnect"},
        ]
        job = self._run_ops(ops)
        state = job["states"][-1]
        self.assertFalse(state["connected"])
        self.assertFalse(state["turns"]["t1"]["ended"])
        self.assertIsNone(state["turns"]["t1"]["terminal"])
        self.assertEqual(job["views"][-1]["t1"]["answer"], "kept")

    def test_persisted_final_text_replaces_previews(self):
        ops = [
            {"op": "empty"},
            {"op": "reduce", "frame": {
                "v": 2, "type": "turn.started", "turn_id": "t1", "seq": 0,
                "request_message_id": 1, "model": "m", "user": "alice",
                "persona": None,
            }},
            {"op": "reduce", "frame": {
                "v": 2, "type": "part.started", "turn_id": "t1", "seq": 1,
                "part_id": "p0", "channel": "answer",
            }},
            {"op": "reduce", "frame": {
                "v": 2, "type": "text.delta", "turn_id": "t1", "seq": 2,
                "part_id": "p0", "text": "preview",
            }},
            {"op": "reduce", "frame": {
                "v": 2, "type": "turn.completed", "turn_id": "t1", "seq": 3,
                "final_message_id": 5, "final_text": "saved final",
                "end_reason": "finished",
            }},
        ]
        job = self._run_ops(ops)
        turn = job["states"][-1]["turns"]["t1"]
        self.assertEqual(turn["final_text"], "saved final")
        self.assertEqual(turn["final_text_source"], "terminal")
        self.assertEqual(job["views"][-1]["t1"]["answer"], "saved final")

    def test_rendered_parts_and_region_text_separate_channels(self):
        ops = [
            {"op": "empty"},
            {"op": "reduce", "frame": {
                "v": 2, "type": "turn.started", "turn_id": "t1", "seq": 0,
                "request_message_id": 1, "model": "m", "user": "alice",
                "persona": None,
            }},
            {"op": "reduce", "frame": {
                "v": 2, "type": "part.started", "turn_id": "t1", "seq": 1,
                "part_id": "p0", "channel": "narration",
            }},
            {"op": "reduce", "frame": {
                "v": 2, "type": "text.delta", "turn_id": "t1", "seq": 2,
                "part_id": "p0", "text": "thinking",
            }},
            {"op": "reduce", "frame": {
                "v": 2, "type": "part.started", "turn_id": "t1", "seq": 3,
                "part_id": "p1", "channel": "answer",
            }},
            {"op": "reduce", "frame": {
                "v": 2, "type": "text.delta", "turn_id": "t1", "seq": 4,
                "part_id": "p1", "text": "answer",
            }},
        ]
        views = self._run_ops(ops)["views"][-1]["t1"]
        self.assertEqual(views["parts"]["p0"]["channel"], "narration")
        self.assertEqual(views["parts"]["p0"]["text"], "thinking")
        self.assertEqual(views["parts"]["p1"]["channel"], "answer")
        self.assertEqual(views["parts"]["p1"]["text"], "answer")
        self.assertEqual(views["narration"], "thinking")
        self.assertEqual(views["answer"], "answer")


if __name__ == "__main__":
    unittest.main()
