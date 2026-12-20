"""Malformed frames with unhashable identity fields are ignored (#409)."""
from __future__ import annotations

import unittest

from chatbot import stream_reducer as reducer


def _base_state():
    state = reducer.empty_state()
    state = reducer.reduce(state, {
        "v": 2, "type": "turn.started", "turn_id": "t1", "seq": 0,
        "request_message_id": 1, "model": "m", "user": "u", "persona": None,
    })
    state = reducer.reduce(state, {
        "v": 2, "type": "part.started", "turn_id": "t1", "seq": 1,
        "part_id": "p1", "channel": "answer",
    })
    state = reducer.reduce(state, {
        "v": 2, "type": "text.delta", "turn_id": "t1", "seq": 2,
        "part_id": "p1", "text": "hi",
    })
    return state


class MalformedIdentityFieldTest(unittest.TestCase):
    def test_non_string_fields_leave_state_unchanged(self):
        base = _base_state()
        malformed = [
            {"v": 2, "type": ["turn.completed"], "turn_id": "t1", "seq": 3},
            {"v": 2, "type": "part.started", "turn_id": "t1", "seq": 3,
             "part_id": "p2", "channel": ["answer"]},
            {"v": 2, "type": "text.delta", "turn_id": "t1", "seq": 3,
             "part_id": ["p1"], "text": "x"},
            {"v": 2, "type": "part.ended", "turn_id": "t1", "seq": 3,
             "part_id": {"p": 1}},
            {"v": 2, "type": "part.ended", "turn_id": "t1", "seq": 3,
             "part_id": "p1", "channel": ["answer"]},
            {"v": 2, "type": "error", "turn_id": "t1", "seq": 3,
             "code": {"x": 1}, "message": "m"},
            {"v": 2, "type": "approval.requested", "turn_id": "t1", "seq": 3,
             "approval_id": {"x": 1}, "owner": "o", "prompt_text": "?",
             "calls": [], "effects": [], "tier": "t"},
            {"v": 2, "type": "approval.resolved", "turn_id": "t1", "seq": 3,
             "approval_id": ["a"], "decision": "approved", "by": "b"},
            {"v": 2, "type": "turn.paused", "turn_id": "t1", "seq": 3,
             "paused": True, "pause_kind": "approval", "approval_id": ["a"]},
        ]
        for frame in malformed:
            with self.subTest(frame=frame):
                self.assertEqual(reducer.reduce(base, frame), base)


if __name__ == "__main__":
    unittest.main()
