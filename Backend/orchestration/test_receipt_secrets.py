"""A receipt can never be edited, so no secret may get into one."""
from __future__ import annotations

import json

from asgiref.sync import async_to_sync
from django.contrib.auth import get_user_model
from django.test import TestCase

from orchestration.action_receipts import record_action_receipt
from orchestration.models import ActionReceipt

HIDDEN = "[REDACTED SECRET]"
VALUE = "Zq7Rk2Vm9Xt4Lp8Wd3"  # made up


class ReceiptSecretTests(TestCase):
    def setUp(self):
        self.user = get_user_model().objects.create_user("receipts", "receipts@example.com", "fake-pass")

    def _stored(self, action="run_command", params=None, result=None, **more):
        async_to_sync(record_action_receipt)(
            user_id=self.user.id, room_id=None, action=action, service="shell",
            params=params or {}, result=result or {}, status="success", **more,
        )
        return ActionReceipt.objects.get(user_id=self.user.id)

    def test_a_secret_in_a_command_and_in_its_output_is_not_stored(self):
        row = self._stored(
            params={"command": f"DB_PASSWORD={VALUE} ./run"},
            result={"stdout": f"A=1\nAPI_KEY={VALUE}\nready", "exit_code": 0},
        )
        self.assertEqual(row.params, {"command": f"DB_PASSWORD={HIDDEN} ./run"})
        self.assertEqual(row.result, {"stdout": f"A=1\nAPI_KEY={HIDDEN}\nready", "exit_code": 0})

    def test_a_secret_is_hidden_before_the_text_is_cut(self):
        key = "gh" + "p_" + "Ab1Cd2Ef3Gh4Ij5Kl6Mn7Op8Qr9St0Uv1Wx2"
        row = self._stored(result={"stdout": "x" * 139 + " " + key})
        self.assertNotIn("Ab1Cd2", json.dumps(row.result))

    def test_a_secret_is_known_by_the_name_of_its_field_at_every_depth(self):
        env = {"port": 5432, "password": None, "secret": False}  # nosec B105 - no value at all
        row = self._stored(params={
            "env": {"db_password": "hunter2", **env},  # nosec B105 - made-up value
            "api_key": ["one", "two"], "steps": [{"password": "hunter3"}], "secret": {"new": "hunter4"},  # nosec B105 - made-up value
            "pwd": 771133, "token": 512,  # nosec B105 - made-up values
        })
        self.assertEqual(row.params["env"], {"db_password": HIDDEN, **env})
        self.assertEqual(row.params["api_key"], [HIDDEN, HIDDEN])
        self.assertEqual((row.params["pwd"], row.params["token"]), (HIDDEN, 512))
        self.assertNotIn("hunter", json.dumps(row.params))

    def test_a_secret_in_a_list_of_steps_is_known_by_its_name(self):
        steps = [
            {"password": ["hunter3"]}, {"secret": {"new": "hunter3"}}, {"db_password": "$hunter3"},  # nosec B105 - made-up
            {"headers": {"Authorization": "hunter3"}}, [{"pwd": ("hunter3",)}],  # nosec B105 - made-up
        ]
        *stored, plain = self._stored(params={"steps": [*steps, {"name": "build"}]}).params["steps"]
        for step, kept in zip(steps, stored, strict=True):
            with self.subTest(step=step):
                self.assertNotIn("hunter3", kept)
                self.assertIn(HIDDEN, kept)
        self.assertEqual(plain, "{'name': 'build'}")

    def test_any_text_in_a_token_field_is_hidden_and_a_count_stays(self):
        row = self._stored(params={"token": "482913", "bot_token": "hQzKpLmNvRtY", "max_token": 512})  # nosec B105 - made-up
        self.assertEqual(row.params, {"token": HIDDEN, "bot_token": HIDDEN, "max_token": 512})  # nosec B105 - a count

    def test_the_rest_of_a_command_with_a_cookie_stays(self):
        row = self._stored(params={"command": "curl -H Cookie:sid=abc https://a.example -o x && rm -rf data"})
        self.assertEqual(row.params["command"], f"curl -H Cookie:{HIDDEN} https://a.example -o x && rm -rf data")

    def test_an_unpacked_field_hides_any_value(self):
        row = self._stored(params={
            "headers": {"Authorization": "Basic dXNlcjpwYXNz", "Cookie": "sid=abc123", "Accept": "text/html"},
            "password": {"new": "hunter2", "old": ["hunter3"]}, "db_password": "$ecret99", "pwd": "<abc",  # nosec B105 - made-up
        })
        self.assertEqual(row.params, {
            "headers": {"Authorization": HIDDEN, "Cookie": HIDDEN, "Accept": "text/html"},
            "password": {"new": HIDDEN, "old": [HIDDEN]}, "db_password": HIDDEN, "pwd": HIDDEN,
        })

    def test_text_after_a_label_in_a_secret_field_is_hidden(self):
        row = self._stored(params={"password": f"{HIDDEN}hunter2", "pwd": HIDDEN, "steps": [{"password": f"{HIDDEN}hunter2"}]})
        self.assertEqual(row.params, {"password": HIDDEN, "pwd": HIDDEN, "steps": [str({"password": HIDDEN})]})

    def test_a_very_deep_list_still_gets_its_receipt(self):
        deep = "hunter2"
        for _ in range(2000):
            deep = [deep]
        row = self._stored(params={"command": "ls", "steps": [deep]})
        self.assertEqual(row.params, {"command": "ls", "steps": ["[" * 50 + "'...'" + "]" * 50]})

    def test_a_reason_that_is_no_text_is_stored_as_text(self):
        self.assertEqual(self._stored(reason={"code": 7}).reason, "{'code': 7}")

    def test_a_secret_in_the_reason_is_not_stored(self):
        self.assertEqual(self._stored(reason=f"login failed: password={VALUE}").reason, f"login failed: password={HIDDEN}")

    def test_who_it_was_for_stays(self):
        params = {"to": "jane@example.com", "phone_number": "+254712345678", "subject": "Lunch"}
        self.assertEqual(self._stored("send_email", params=params).params, params)
