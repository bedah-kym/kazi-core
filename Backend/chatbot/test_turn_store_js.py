"""Parity and invariant tests for the JS frame adapter and turn store.

Runs ``chatbot/static/js/turn-store.js`` under plain Node and compares its
JSON state with ``chatbot.stream_reducer`` for every frame sequence in
``ReducerRuleTests`` and for every seeded chaos plan, after every step.
"""
from __future__ import annotations

import copy
import json
import os
import shutil
import tempfile
import unittest
import unittest.mock
from pathlib import Path

from chatbot import stream_reducer as reducer
from chatbot import test_stream_adversarial as adversarial
from tests.turn_store_node import run_node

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
        pendingText: mod.pendingText || mod.pending_text,
    };
    function applyOp(state, op) {
        if (op.op === 'empty') return api.emptyState();
        if (op.op === 'load') return op.state;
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
        const views = Object.create(null);
        Object.keys(turns).forEach(function (tid) {
            views[tid] = {
                parts: api.renderedParts(state, tid),
                answer: api.answerText(state, tid),
                narration: api.narrationText(state, tid),
                pending: api.pendingText(state, tid),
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


def _run_process(args, stdin_text, timeout):
    proc = run_node(args, stdin_text, timeout)
    return proc.returncode, proc.stdout, proc.stderr


def _ci_is_set(environ):
    value = environ.get("CI")
    if value is None:
        return False
    value = str(value).strip().lower()
    return bool(value) and value not in ("false", "0")


def _require_node(which=None, environ=None):
    which = which or shutil.which
    env = os.environ if environ is None else environ
    node = which("node")
    if node:
        return node
    if _ci_is_set(env):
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
            "pending": reducer.pending_text(state, tid),
        }
        for tid in turns
    }


_MISSING = object()


def _call_arg(args, kwargs, index, name):
    if len(args) > index:
        return args[index]
    return kwargs.get(name)


def _state_arg(args, kwargs):
    if args:
        return args[0]
    if "state" in kwargs:
        return kwargs["state"]
    return _MISSING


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
        state = _state_arg(args, kwargs)
        if state is _MISSING or self.current is None:
            raise AssertionError(
                "cannot match op input state for %s" % name,
            )
        if state != self.current["states"][-1]:
            try:
                loaded = copy.deepcopy(state)
                roundtrip = json.loads(json.dumps(loaded))
            except (TypeError, ValueError) as exc:
                raise AssertionError(
                    "op input state cannot be matched: %s" % exc,
                ) from None
            if roundtrip != state:
                raise AssertionError(
                    "op input state does not survive JSON matching",
                )
            self.current["ops"].append({"op": "load", "state": loaded})
            self.current["states"].append(loaded)
        if state != self.current["states"][-1]:
            raise AssertionError(
                "op input state cannot be matched to the recorded chain",
            )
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


def _python_run_ops(ops):
    state = None
    states = []
    for op in ops:
        kind = op["op"]
        if kind == "empty":
            state = reducer.empty_state()
        elif kind == "load":
            state = copy.deepcopy(op["state"])
        elif kind == "reduce":
            state = reducer.reduce(state, copy.deepcopy(op["frame"]))
        elif kind == "resync":
            state = reducer.apply_resync(
                state, copy.deepcopy(op["frame"]),
                persisted_text=op.get("persisted_text"),
            )
        elif kind == "replay":
            state = reducer.apply_replay(state, copy.deepcopy(op["frames"]))
        elif kind == "persisted_text":
            state = reducer.apply_persisted_text(
                state, op["turn_id"], op["text"],
            )
        elif kind == "disconnect":
            state = reducer.on_disconnect(state)
        else:
            raise AssertionError("unknown op %r" % kind)
        states.append(state)
    return states


def _edge_frame_corpus():
    started = {
        "v": 2, "type": "turn.started", "turn_id": "t1", "seq": 0,
        "request_message_id": 1, "model": "m", "user": "alice",
        "persona": None,
    }
    return [
        {
            "name": "v_not_2_is_ignored",
            "ops": [
                {"op": "empty"},
                {"op": "reduce", "frame": started},
                {"op": "reduce", "frame": {
                    "v": 3, "type": "notice", "turn_id": "t1", "seq": 1,
                    "kind": "info", "text": "ignored",
                }},
            ],
        },
        {
            "name": "non_integer_seq_is_ignored",
            "ops": [
                {"op": "empty"},
                {"op": "reduce", "frame": {
                    "v": 2, "type": "turn.started", "turn_id": "t-frac",
                    "seq": 1.5, "request_message_id": 1, "model": "m",
                    "user": "alice", "persona": None,
                }},
            ],
        },
        {
            "name": "negative_seq_is_ignored",
            "ops": [
                {"op": "empty"},
                {"op": "reduce", "frame": {
                    "v": 2, "type": "turn.started", "turn_id": "t-neg",
                    "seq": -1, "request_message_id": 1, "model": "m",
                    "user": "alice", "persona": None,
                }},
            ],
        },
        {
            "name": "queued_for_started_or_ended_turn_is_ignored",
            "ops": [
                {"op": "empty"},
                {"op": "reduce", "frame": started},
                {"op": "reduce", "frame": {
                    "v": 2, "type": "turn.queued", "turn_id": "t1",
                    "position": 1, "depth": 1, "request_message_id": 2,
                    "user": "alice",
                }},
                {"op": "reduce", "frame": {
                    "v": 2, "type": "turn.cancelled", "turn_id": "t1",
                    "seq": 1, "reason": "user_cancel", "partial": False,
                }},
                {"op": "reduce", "frame": {
                    "v": 2, "type": "turn.queued", "turn_id": "t1",
                    "position": 2, "depth": 2, "request_message_id": 3,
                    "user": "alice",
                }},
            ],
        },
        {
            "name": "empty_ids_are_ignored",
            "ops": [
                {"op": "empty"},
                {"op": "reduce", "frame": {
                    "v": 2, "type": "turn.started", "turn_id": "", "seq": 0,
                    "request_message_id": 1, "model": "m",
                    "user": "alice", "persona": None,
                }},
                {"op": "reduce", "frame": {
                    "v": 2, "type": "turn.queued", "turn_id": "",
                    "position": 1, "depth": 1, "request_message_id": 2,
                    "user": "alice",
                }},
                {"op": "reduce", "frame": {
                    "v": 2, "type": "turn.resync", "turn_id": "",
                    "state": "ended", "final_message_id": None,
                }},
            ],
        },
        {
            "name": "error_with_empty_turn_id_is_ignored",
            "ops": [
                {"op": "empty"},
                {"op": "reduce", "frame": {
                    "v": 2, "type": "error", "code": "resume_limited",
                    "message": "Too many resume requests.", "turn_id": "",
                }},
                {"op": "reduce", "frame": {
                    "v": 2, "type": "error", "code": "resume_unavailable",
                    "message": "That turn can't be replayed.",
                    "turn_id": "",
                }},
            ],
        },
        {
            "name": "resync_wrong_envelope_is_ignored",
            "ops": [
                {"op": "empty"},
                {"op": "resync", "frame": {
                    "v": 3, "type": "turn.resync", "turn_id": "t-r",
                    "state": "ended", "final_message_id": None,
                }, "persisted_text": None},
                {"op": "resync", "frame": {
                    "v": 2, "type": "turn.not_resync", "turn_id": "t-r",
                    "state": "ended", "final_message_id": None,
                }, "persisted_text": None},
            ],
        },
        {
            "name": "second_approval_resolved_does_not_overwrite_decision",
            "ops": [
                {"op": "empty"},
                {"op": "reduce", "frame": started},
                {"op": "reduce", "frame": {
                    "v": 2, "type": "approval.requested", "turn_id": "t1",
                    "seq": 1, "approval_id": "a1", "owner": "alice",
                    "prompt_text": "Approve?", "calls": [],
                    "effects": None, "tier": None, "expires_at": None,
                }},
                {"op": "reduce", "frame": {
                    "v": 2, "type": "approval.resolved", "turn_id": "t1",
                    "seq": 2, "approval_id": "a1", "decision": "approved",
                    "by": "alice",
                }},
                {"op": "reduce", "frame": {
                    "v": 2, "type": "approval.resolved", "turn_id": "t1",
                    "seq": 3, "approval_id": "a1", "decision": "declined",
                    "by": "bob",
                }},
            ],
        },
        {
            "name": "duplicate_part_started_is_ignored",
            "ops": [
                {"op": "empty"},
                {"op": "reduce", "frame": started},
                {"op": "reduce", "frame": {
                    "v": 2, "type": "part.started", "turn_id": "t1",
                    "seq": 1, "part_id": "p0", "channel": "answer",
                }},
                {"op": "reduce", "frame": {
                    "v": 2, "type": "text.delta", "turn_id": "t1",
                    "seq": 2, "part_id": "p0", "text": "keep",
                }},
                {"op": "reduce", "frame": {
                    "v": 2, "type": "part.started", "turn_id": "t1",
                    "seq": 3, "part_id": "p0", "channel": "answer",
                }},
            ],
        },
        {
            "name": "tool_results_keep_how_the_step_ended",
            "ops": [
                {"op": "empty"},
                {"op": "reduce", "frame": started},
                {"op": "reduce", "frame": {
                    "v": 2, "type": "tool.result", "turn_id": "t1",
                    "seq": 1, "call_id": "c1", "status": "error",
                    "duration_ms": 5, "exit_code": 7,
                }},
                {"op": "reduce", "frame": {
                    "v": 2, "type": "tool.result", "turn_id": "t1",
                    "seq": 2, "call_id": "c2", "status": "error",
                    "duration_ms": 5, "stopped_early": True, "no_receipt": True,
                }},
            ],
        },
        {
            "name": "tool_result_without_started_gets_defaults",
            "ops": [
                {"op": "empty"},
                {"op": "reduce", "frame": started},
                {"op": "reduce", "frame": {
                    "v": 2, "type": "tool.result", "turn_id": "t1",
                    "seq": 1, "call_id": "c1", "status": "ok",
                    "duration_ms": 5,
                }},
            ],
        },
        {
            "name": "ended_resync_without_persisted_text_awaits_reload",
            "ops": [
                {"op": "empty"},
                {"op": "resync", "frame": {
                    "v": 2, "type": "turn.resync", "turn_id": "t-r",
                    "state": "ended", "final_message_id": 7,
                }, "persisted_text": None},
            ],
        },
        {
            "name": "terminally_gapped_completion_is_incomplete",
            "ops": [
                {"op": "empty"},
                {"op": "reduce", "frame": started},
                {"op": "reduce", "frame": {
                    "v": 2, "type": "turn.completed", "turn_id": "t1",
                    "seq": 3, "final_message_id": None,
                    "end_reason": "reset",
                }},
            ],
        },
        {
            "name": "terminal_clears_socket_resume_state",
            "ops": [
                {"op": "empty"},
                {"op": "reduce", "frame": {
                    "v": 2, "type": "error", "code": "resume_limited",
                    "message": "Too many resume requests.",
                }},
                {"op": "reduce", "frame": {
                    "v": 2, "type": "turn.completed", "turn_id": "t1",
                    "seq": 0, "final_message_id": None,
                    "end_reason": "reset",
                }},
            ],
        },
        {
            "name": "live_frame_clears_socket_resume_state",
            "ops": [
                {"op": "empty"},
                {"op": "reduce", "frame": {
                    "v": 2, "type": "error", "code": "resume_limited",
                    "message": "Too many resume requests.",
                }},
                {"op": "reduce", "frame": started},
            ],
        },
    ]


def _malformed_identity_frames():
    """(label, frame) pairs whose type or identity field is not a string."""
    def frame(frame_type, **fields):
        return {"v": 2, "type": frame_type, "turn_id": "t1", "seq": 3, **fields}

    approval = {
        "owner": "alice", "prompt_text": "Approve?", "calls": [],
        "effects": None, "tier": None, "expires_at": None,
    }
    missing_type = frame("notice", kind="info", text="x")
    del missing_type["type"]
    return [
        ("type_list", frame(["turn.completed"])),
        ("type_missing", missing_type),
        ("channel_list", frame("part.started", part_id="p2", channel=["answer"])),
        ("part_id_list", frame("text.delta", part_id=["p1"], text="x")),
        ("part_id_dict", frame("part.ended", part_id={"p": 1})),
        ("ended_channel_number", frame("part.ended", part_id="p1", channel=7)),
        ("ended_channel_null", frame("part.ended", part_id="p1", channel=None)),
        ("code_dict", frame("error", code={"x": 1}, message="m")),
        ("requested_dict", frame("approval.requested", approval_id={"x": 1}, **approval)),
        ("requested_null", frame("approval.requested", approval_id=None, **approval)),
        ("resolved_list", frame(
            "approval.resolved", approval_id=["a1"], decision="approved", by="bob",
        )),
        ("paused_list", frame("turn.paused", pause_kind="approval", approval_id=["a1"])),
        ("paused_number", frame("turn.paused", pause_kind="approval", approval_id=7)),
    ]


class LongScriptTests(unittest.TestCase):
    def test_a_script_longer_than_one_argument_may_be_runs_and_leaves_no_file(self):
        # Linux takes 128 KB in one argument, Windows 32 KB for the whole line.
        script = "// " + "x" * 200_000 + (
            "\nconsole.log(JSON.stringify([process.argv.slice(1), require('fs').readFileSync(0, 'utf8')]));")
        with tempfile.TemporaryDirectory() as folder, unittest.mock.patch("tempfile.tempdir", folder):
            done = run_node([_require_node(), "-e", script, "one", "two"], "said", 30)
            left = os.listdir(folder)

        self.assertEqual((done.returncode, json.loads(done.stdout or "null")), (0, [["one", "two"], "said"]), done.stderr[-500:])
        self.assertEqual(left, [])


class NodeAvailabilityTests(unittest.TestCase):
    def test_missing_node_skips_locally_and_fails_clearly_in_ci(self):
        for env in (
            {}, {"CI": ""}, {"CI": "false"}, {"CI": "FALSE"}, {"CI": "0"},
        ):
            with self.subTest(ci=env.get("CI")):
                with self.assertRaises(unittest.SkipTest):
                    _require_node(which=lambda _name: None, environ=env)
        for env in ({"CI": "true"}, {"CI": "1"}):
            with self.subTest(ci=env["CI"]):
                with self.assertRaises(AssertionError) as caught:
                    _require_node(which=lambda _name: None, environ=env)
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
        results = result["jobs"]
        self.assertEqual(len(results), len(jobs), "node result count")
        for job, job_result in zip(jobs, results):
            self.assertEqual(
                job_result.get("name"), job["name"], "node result name",
            )
        return results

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
        views = job["views"][-1]
        self.assertIn("__proto__", views)
        self.assertEqual(views["__proto__"]["answer"], "x")

    def test_edge_frame_corpus_matches_python(self):
        sequences = _edge_frame_corpus()
        jobs = []
        recorded = []
        for seq in sequences:
            expected_states = _python_run_ops(seq["ops"])
            labels = ["op%d" % i for i in range(len(seq["ops"]))]
            jobs.append({
                "name": seq["name"],
                "ops": seq["ops"],
                "with_views": True,
            })
            recorded.append((seq, expected_states, labels))
        results = self._run_jobs(jobs)
        for (seq, expected_states, labels), job in zip(recorded, results):
            self._assert_job_matches(
                job, expected_states, labels, "edge=%s" % seq["name"],
            )

    def test_frames_with_non_string_identity_fields_are_dropped_like_python(self):
        before = [
            {"op": "empty"},
            {"op": "reduce", "frame": {
                "v": 2, "type": "turn.started", "turn_id": "t1", "seq": 0,
                "request_message_id": 1, "model": "m", "user": "alice",
                "persona": None,
            }},
            {"op": "reduce", "frame": {
                "v": 2, "type": "part.started", "turn_id": "t1", "seq": 1,
                "part_id": "p1", "channel": "answer",
            }},
            {"op": "reduce", "frame": {
                "v": 2, "type": "approval.requested", "turn_id": "t1", "seq": 2,
                "approval_id": "a1", "owner": "alice", "prompt_text": "Approve?",
                "calls": [], "effects": None, "tier": None, "expires_at": None,
            }},
        ]
        good = {"op": "reduce", "frame": {
            "v": 2, "type": "text.delta", "turn_id": "t1", "seq": 3,
            "part_id": "p1", "text": "kept",
        }}
        cases = _malformed_identity_frames()
        jobs = [
            {
                "name": label, "with_views": True,
                "ops": before + [{"op": "reduce", "frame": frame}, good],
            }
            for label, frame in cases
        ]
        for job, result in zip(jobs, self._run_jobs(jobs)):
            with self.subTest(frame=job["name"]):
                self.assertNotIn("error", result, result.get("error"))
                states = result["states"]
                self.assertEqual(states[-2], states[-3], "the bad frame changed state")
                self.assertEqual(
                    states[-1]["turns"]["t1"]["parts"]["p1"]["text"], "kept",
                )
                self._assert_job_matches(
                    result, _python_run_ops(job["ops"]),
                    ["op%d" % i for i in range(len(job["ops"]))],
                    "malformed=%s" % job["name"],
                )

    def test_an_identity_field_the_type_does_not_define_never_drops_the_frame(self):
        started = {"op": "reduce", "frame": {
            "v": 2, "type": "turn.started", "turn_id": "t1", "seq": 0,
            "request_message_id": 1, "model": "m", "user": "alice",
            "persona": None,
        }}
        jobs = []
        for field in ("channel", "code", "part_id", "approval_id"):
            for value in (None, 7, {"x": 1}):
                label = "%s=%r" % (field, value)
                jobs.append({"name": "notice " + label, "with_views": True, "ops": [
                    {"op": "empty"}, started,
                    {"op": "reduce", "frame": {
                        "v": 2, "type": "notice", "turn_id": "t1", "seq": 1,
                        "kind": "info", "text": "x", field: value,
                    }},
                ]})
                jobs.append({"name": "ending " + label, "with_views": True, "ops": [
                    {"op": "empty"}, started,
                    {"op": "reduce", "frame": {
                        "v": 2, "type": "turn.failed", "turn_id": "t1", "seq": 1,
                        "final_message_id": None, "end_reason": "error",
                        field: value,
                    }},
                ]})
        for job, result in zip(jobs, self._run_jobs(jobs)):
            with self.subTest(frame=job["name"]):
                self.assertNotIn("error", result, result.get("error"))
                expected = _python_run_ops(job["ops"])
                for side, states in (("python", expected), ("js", result["states"])):
                    turn = states[-1]["turns"]["t1"]
                    self.assertEqual(turn["last_seq"], 1, side)
                    if job["name"].startswith("ending"):
                        self.assertIs(turn["ended"], True, side)
                    else:
                        self.assertEqual(len(turn["notices"]), 1, side)
                self._assert_job_matches(
                    result, expected, ["empty", "started", "frame"],
                    "undefined_field=%s" % job["name"],
                )

    def test_reduce_does_not_alias_frames_or_mutate_input_state(self):
        probe = r"""
const assert = require('assert');
const mod = require(process.argv[1]);
const failures = [];
let checks = 0;
function check(name, fn) {
    checks += 1;
    try {
        fn();
    } catch (err) {
        failures.push(name + ': ' + (err && err.message ? err.message : String(err)));
    }
}
function started(tid) {
    return {
        v: 2, type: 'turn.started', turn_id: tid, seq: 0,
        request_message_id: 1, model: 'm', user: 'alice',
        persona: {name: 'Ops', nested: {n: 1}},
    };
}
check('persona', function () {
    const frame = started('t-persona');
    const state = mod.reduce(mod.empty_state(), frame);
    frame.persona.name = 'Changed';
    frame.persona.nested.n = 2;
    assert.deepStrictEqual(
        state.turns['t-persona'].persona, {name: 'Ops', nested: {n: 1}}
    );
});
check('notice', function () {
    let state = mod.reduce(mod.empty_state(), started('t-notice'));
    const frame = {
        v: 2, type: 'notice', turn_id: 't-notice', seq: 1,
        kind: 'info', text: 'one', meta: {n: 1},
    };
    state = mod.reduce(state, frame);
    frame.text = 'changed';
    frame.meta.n = 2;
    assert.strictEqual(state.turns['t-notice'].notices[0].text, 'one');
    assert.deepStrictEqual(state.turns['t-notice'].notices[0].meta, {n: 1});
});
check('card', function () {
    let state = mod.reduce(mod.empty_state(), started('t-card'));
    const frame = {
        v: 2, type: 'approval.requested', turn_id: 't-card', seq: 1,
        approval_id: 'a1', owner: 'alice', prompt_text: 'Approve?',
        calls: [{
            call_id: 'c1', name: 'run_command',
            input: {command: 'ls'}, effects: null,
        }],
        effects: null, tier: 'bounded', expires_at: null,
    };
    state = mod.reduce(state, frame);
    const card = state.turns['t-card'].approvals.a1.card;
    frame.prompt_text = 'changed';
    frame.calls[0].input.command = 'rm -rf';
    assert.strictEqual(card.prompt_text, 'Approve?');
    assert.strictEqual(card.calls[0].input.command, 'ls');
});
check('terminal', function () {
    let state = mod.reduce(mod.empty_state(), started('t-term'));
    const frame = {
        v: 2, type: 'turn.completed', turn_id: 't-term', seq: 1,
        final_message_id: 5, final_text: 'saved', end_reason: 'finished',
    };
    state = mod.reduce(state, frame);
    frame.final_text = 'changed';
    frame.end_reason = 'mutated';
    const turn = state.turns['t-term'];
    assert.strictEqual(turn.terminal.final_text, 'saved');
    assert.strictEqual(turn.terminal.end_reason, 'finished');
});
check('queued', function () {
    const frame = {
        v: 2, type: 'turn.queued', turn_id: 't-q', position: 1, depth: 1,
        request_message_id: 1, user: 'alice', meta: {n: 1},
    };
    const state = mod.reduce(mod.empty_state(), frame);
    frame.position = 2;
    frame.user = 'bob';
    frame.meta.n = 2;
    const queued = state.turns['t-q'].queued;
    assert.strictEqual(queued.position, 1);
    assert.strictEqual(queued.user, 'alice');
    assert.deepStrictEqual(queued.meta, {n: 1});
});
check('input-state', function () {
    let state = mod.reduce(mod.empty_state(), started('t-in'));
    state = mod.reduce(state, {
        v: 2, type: 'part.started', turn_id: 't-in', seq: 1,
        part_id: 'p0', channel: 'answer',
    });
    const snapshot = JSON.parse(JSON.stringify(state));
    mod.reduce(state, {
        v: 2, type: 'text.delta', turn_id: 't-in', seq: 2,
        part_id: 'p0', text: 'x',
    });
    assert.deepStrictEqual(state, snapshot);
    mod.reduce(state, {
        v: 2, type: 'turn.completed', turn_id: 't-in', seq: 3,
        final_message_id: null, final_text: 'done', end_reason: 'finished',
    });
    assert.deepStrictEqual(state, snapshot);
});
console.log(JSON.stringify({checks: checks, failures: failures}));
"""
        returncode, stdout, stderr = _run_process(
            [self.node, "-e", probe, str(NODE_MODULE)], "", 30,
        )
        self.assertEqual(returncode, 0, stderr)
        payload = json.loads(stdout)
        self.assertEqual(payload["checks"], 6)
        self.assertEqual(payload["failures"], [])

    def test_field_reads_only_own_properties(self):
        probe = r"""
const mod = require(process.argv[1]);
Object.prototype.final_text = 'polluted';
let state;
try {
    state = mod.reduce(mod.empty_state(), {
        v: 2, type: 'turn.completed', turn_id: 't1', seq: 0,
        final_message_id: null, end_reason: 'reset',
    });
} finally {
    delete Object.prototype.final_text;
}
const turn = state.turns.t1;
console.log(JSON.stringify({
    final_text: turn.final_text,
    final_text_source: turn.final_text_source,
    answer: mod.answer_text(state, 't1'),
}));
"""
        returncode, stdout, stderr = _run_process(
            [self.node, "-e", probe, str(NODE_MODULE)], "", 30,
        )
        self.assertEqual(returncode, 0, stderr)
        payload = json.loads(stdout)
        self.assertIsNone(payload["final_text"])
        self.assertIsNone(payload["final_text_source"])
        self.assertEqual(payload["answer"], "")

    def test_both_reducers_keep_how_a_step_ended(self):
        ops = next(s["ops"] for s in _edge_frame_corpus() if s["name"] == "tool_results_keep_how_the_step_ended")
        state = reducer.empty_state()
        for op in ops[1:]:
            state = reducer.reduce(state, op["frame"])
        endings = ("exit_code", "stopped_early", "no_receipt")
        for language, final in (("python", state), ("js", self._run_ops(ops)["states"][-1])):
            with self.subTest(language=language):
                self.assertEqual(
                    {call: {key: tool[key] for key in endings if key in tool} for call, tool in final["turns"]["t1"]["tools"].items()},
                    {"c1": {"exit_code": 7}, "c2": {"stopped_early": True, "no_receipt": True}},
                )

    def test_both_reducers_keep_what_the_record_said(self):
        said = {"receipt_id": 4, "effect": "missing", "target": "Rent is due"}
        frames = [{"v": 2, "type": "turn.started", "turn_id": "t1", "seq": 0, "request_message_id": 1,
                   "model": "m", "user": "u", "persona": None},
                  {"v": 2, "type": "tool.result", "turn_id": "t1", "seq": 1, "call_id": "c1", "status": "error", "duration_ms": 5, **said}]
        state = reducer.empty_state()
        for frame in frames:
            state = reducer.reduce(state, frame)
        js = self._run_ops([{"op": "empty"}, *({"op": "reduce", "frame": frame} for frame in frames)])["states"][-1]
        for final in (state, js):
            tool = final["turns"]["t1"]["tools"]["c1"]
            self.assertEqual({key: tool.get(key) for key in said}, said)

    def test_reducer_rule_sequences_match_python(self):
        sequences, names = _record_rule_sequences()
        self.assertTrue(sequences)
        no_ops = [
            name for name in names
            if name not in {seq["name"] for seq in sequences}
        ]
        self.assertEqual(no_ops, ["test_docstring_names_the_final_text_source_key"])
        load_ops = [
            op for seq in sequences for op in seq["ops"] if op["op"] == "load"
        ]
        self.assertGreaterEqual(len(load_ops), 1)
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
