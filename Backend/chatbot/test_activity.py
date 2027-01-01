"""The Activity tab's data: what Kazi did, for the person who asked, told truthfully."""
import json
from unittest import mock

from asgiref.sync import async_to_sync
from django.contrib.auth import get_user_model
from django.core.cache import cache
from django.db import connection
from django.test import TestCase
from django.test.utils import CaptureQueriesContext
from django.utils import timezone

from chatbot.consumers import ChatConsumer
from chatbot.message_steps import steps_for_history, steps_for_messages
from chatbot.models import Chatroom, Member, Message
from orchestration.models import ActionReceipt, Turn, TurnToolCall
from orchestration.tool_calls import encrypt_body, record_tool_calls


class ActivityTests(TestCase):
    def setUp(self):
        cache.clear()
        self.addCleanup(cache.clear)
        users = get_user_model().objects
        self.user = users.create_user(username="activity-one", password="pw")  # nosec B106 (fake)
        self.other = users.create_user(username="activity-two", password="pw")  # nosec B106 (fake)
        self.room = Chatroom.objects.get(participants__User=self.user)
        self.turn = Turn.objects.create(room=self.room, user=self.user, state="completed")
        self.client.force_login(self.user)
        self.url = f"/chatbot/api/rooms/{self.room.id}/activity/"

    def _call(self, name="run_command", given=None, result=None, shown="", receipt=None, turn=None, **more):
        receipt_id = None
        if receipt is not None:
            receipt_id = ActionReceipt.objects.create(
                user=self.user, room=self.room, action=name, result=receipt, status="success").id
        record = {"call_id": "c", "name": name, "input": given or {"command": "ls"},
                  "result": result or {"status": "success"}, "shown": shown, "receipt_id": receipt_id, **more}
        return record_tool_calls((turn or self.turn).id, self.room, [record])[0]

    def _lines(self):
        response = self.client.get(self.url)
        self.assertEqual(response.status_code, 200)
        return [(a["summary"], a["status"], a["outcome"]) for a in response.json()["actions"]]

    def test_a_failed_command_says_so_whatever_it_printed(self):
        self._call(given={"command": "sh -c 'exit 7'"}, receipt={"exit_code": 7, "duration_ms": 1200},
                   shown='{"exit_code": 0, "status": "success"}')
        self.assertEqual(self._lines(), [("run command: sh -c 'exit 7'", "error", "Failed, exit code 7")])
        self.assertEqual(self.client.get(self.url).json()["actions"][0]["duration_ms"], 1200)

    def test_a_helper_that_stopped_early_is_not_one_that_failed(self):
        partial = {"status": "partial", "stopped_reason": "max_tool_calls", "summary": "half"}
        self._call(name="delegate_task", given={"task": "a"}, result=partial, shown=json.dumps(partial))
        failed = {"status": "error", "message": "no", "data": {"status": "partial"}}
        self._call(name="delegate_task", given={"task": "b"}, result=failed, shown=json.dumps(failed))
        self.assertEqual(self._lines(), [
            ("delegate task: b", "error", "Failed"), ("delegate task: a", "error", "Stopped early")])

    def test_the_steps_of_saved_replies_say_how_they_ended_and_nothing_the_tools_said(self):
        me = Member.objects.get(User=self.user)
        first, second = (Message.objects.create(member=me, content="x", timestamp=timezone.now()) for _ in range(2))
        self._call(result={"status": "error"}, receipt={"exit_code": 7, "duration_ms": 1200, "stdout": "MARKER"}, shown="MARKER",
                   given={"command": "MARKER"})
        self._call(name="run_shell", receipt={"exit_code": 0})
        self._call(name="create_note", receipt={"exit_code": 9}, result={"status": "declined"}, not_run=True)
        TurnToolCall.objects.filter(turn=self.turn).update(message=first)
        self._call(name="get_weather", turn=self.turn)
        with CaptureQueriesContext(connection) as queries:
            steps = steps_for_messages(self.room, [first.id, second.id, None])
        self.assertEqual(len(queries), 1)
        self.assertEqual(steps, {first.id: [
            {"call_id": "c", "name": "run_command", "kind": "shell", "status": "error", "exit_code": 7},
            {"call_id": "c", "name": "run_shell", "kind": "shell", "status": "ok", "exit_code": 0},
            {"call_id": "c", "name": "create_note", "kind": "tool", "status": "declined"},
        ]})
        self.assertEqual(steps_for_messages(self.room, []), {})

    def test_a_helpers_calls_come_below_it_and_none_is_lost_or_repeated(self):
        reply = Message.objects.create(member=Member.objects.get(User=self.user), content="x", timestamp=timezone.now())
        for call_id, parent in (("a", ""), ("same", "same"), ("s2", "same"), ("same", ""), ("same", ""), ("lost", "gone")):
            self._call(name="delegate_task" if call_id == "same" and not parent else "get_weather",
                       call_id=call_id, parent_call_id=parent)
        TurnToolCall.objects.filter(turn=self.turn).update(message=reply)
        steps = steps_for_messages(self.room, [reply.id])[reply.id]
        self.assertEqual([(step["call_id"], step.get("parent_call_id", "")) for step in steps], [
            ("a", ""), ("same", ""), ("same", "same"), ("s2", "same"), ("same", ""), ("lost", "gone")])

    def test_a_saved_step_is_only_as_sure_as_activity(self):
        reply = Message.objects.create(member=Member.objects.get(User=self.user), content="x", timestamp=timezone.now())
        self._call(name="set_reminder", given={"content": "a"})
        self._call(name="set_reminder", given={"content": "b"}, receipt={})
        self._call(name="run_shell", given={"command": "d"})
        self._call(name="get_weather", given={"city": "e"})
        partial = {"status": "partial", "summary": "half"}
        self._call(name="delegate_task", given={"task": "f"}, result=partial, shown=json.dumps(partial))
        TurnToolCall.objects.filter(turn=self.turn).update(message=reply)
        TurnToolCall.objects.filter(name="delegate_task").update(shown_enc="not readable")
        self.assertEqual([outcome for _, _, outcome in self._lines()][::-1], [
            "Ran, no receipt", "Done", "Ran, result not recorded", "Done", "Failed or stopped early"])
        plain = {"call_id", "name", "kind", "status"}
        self.assertEqual([{k: v for k, v in step.items() if k not in plain} for step in steps_for_messages(self.room, [reply.id])[reply.id]], [
            {"no_receipt": True}, {}, {}, {}, {"stopped_early": None}])

    def test_a_page_costs_one_query_for_all_its_steps_and_none_when_it_has_none(self):
        def page():
            return async_to_sync(ChatConsumer.get_paginated_messages)(self.room.id)["messages"]

        me = Member.objects.get(User=self.user)
        replies = [Message.objects.create(member=me, content="x", timestamp=timezone.now(), turn=self.turn) for _ in range(3)]
        self.room.chats.add(*replies)
        messages = page()
        with CaptureQueriesContext(connection) as queries:
            self.assertEqual(steps_for_history(self.room, messages), {})
        self.assertEqual(len(queries), 0)
        for reply in replies[:2]:
            call = self._call(name="get_weather")
            TurnToolCall.objects.filter(id=call.id).update(message=reply)
        messages = page()
        with CaptureQueriesContext(connection) as queries:
            steps = steps_for_history(self.room, messages)
        self.assertEqual(len(queries), 1)
        self.assertEqual({key: [step["name"] for step in found] for key, found in steps.items()},
                         {reply.id: ["get_weather"] for reply in replies[:2]})

    def test_a_stopped_helper_costs_a_reload_no_more_than_any_other_step(self):
        reply = Message.objects.create(member=Member.objects.get(User=self.user), content="x", timestamp=timezone.now(), turn=self.turn)
        self.room.chats.add(reply)
        partial = {"status": "partial", "summary": "half"}
        self._call(name="delegate_task", given={"task": "a"}, result=partial, shown=json.dumps(partial))
        TurnToolCall.objects.filter(turn=self.turn).update(message=reply)

        def reload():
            consumer = ChatConsumer()
            consumer.stream_protocol, consumer.room_name, consumer._room_row = 2, str(self.room.id), self.room
            consumer.send_message, consumer.scope = mock.AsyncMock(), {"user": self.user}
            with CaptureQueriesContext(connection) as queries:
                async_to_sync(consumer.fetch_messages)({"chatid": self.room.id})
            step, = consumer.send_message.await_args_list[0].args[0]["messages"][0]["steps"]
            return len(queries), step.get("stopped_early")

        reload()  # the first load also makes the person's read marker
        helper = reload()
        TurnToolCall.objects.filter(turn=self.turn).update(name="get_weather")
        self.assertEqual((helper[1], helper[0] - reload()[0]), (True, 0))

    def test_what_a_save_was_about_is_for_the_person_who_asked(self):
        reply = Message.objects.create(member=Member.objects.get(User=self.user), content="x", timestamp=timezone.now())
        self._call(name="create_note", given={"content": "Rent is due"}, result={"status": "success", "effect": "verified"})
        self._call(name="set_reminder", given={"content": "Call mum"}, result={"status": "success", "effect": "verified"}, receipt={})
        self._call(name="get_weather", given={"city": "Paris"}, result={"status": "success", "effect": "verified"})
        TurnToolCall.objects.filter(turn=self.turn).update(message=reply)
        receipt_id = ActionReceipt.objects.get(action="set_reminder").id
        found = {}
        for who, viewer in (("asked", self.user.id), ("other", self.other.id), ("nobody", None)):
            with CaptureQueriesContext(connection) as queries:
                steps = steps_for_messages(self.room, [reply.id], viewer)[reply.id]
            # One more for a save of your own: who else can read the room (#636).
            self.assertEqual(len(queries), 2 if who == "asked" else 1)
            found[who] = [{key: step[key] for key in ("effect", "target", "receipt_id") if key in step} for step in steps]
        self.assertEqual(found["asked"], [
            {"effect": "verified", "target": "Rent is due"},
            {"effect": "verified", "target": "Call mum", "receipt_id": receipt_id}, {}])
        self.assertEqual(found["other"], [{"effect": "verified"}, {"effect": "verified"}, {}])
        self.assertEqual(found["nobody"], found["other"])

    def test_a_reload_says_whose_save_it_was(self):
        reply = Message.objects.create(member=Member.objects.get(User=self.user), content="x", timestamp=timezone.now(), turn=self.turn)
        self.room.chats.add(reply)
        self._call(name="create_note", given={"content": "Rent is due"}, result={"status": "success", "effect": "verified"})
        TurnToolCall.objects.filter(turn=self.turn).update(message=reply)
        seen = []
        for viewer in (self.user, self.other):
            consumer = ChatConsumer()
            consumer.stream_protocol, consumer.room_name, consumer._room_row = 2, str(self.room.id), self.room
            consumer.send_message, consumer.scope = mock.AsyncMock(), {"user": viewer}
            async_to_sync(consumer.fetch_messages)({"chatid": self.room.id})
            step, = consumer.send_message.await_args_list[0].args[0]["messages"][0]["steps"]
            seen.append((step["effect"], step.get("target")))
        self.assertEqual(seen, [("verified", "Rent is due"), ("verified", None)])

    def test_the_steps_are_read_without_what_the_tools_were_given(self):
        reply = Message.objects.create(member=Member.objects.get(User=self.user), content="x", timestamp=timezone.now())
        self._call(receipt={"exit_code": 0})
        TurnToolCall.objects.filter(turn=self.turn).update(message=reply)
        with CaptureQueriesContext(connection) as queries:
            steps_for_messages(self.room, [reply.id])
        self.assertEqual([word for word in ("input_enc", '"params"', "undo_params") if word in queries[0]["sql"]], [])

    def test_an_opened_command_shows_its_own_words_and_not_the_wrapper(self):
        shown = {"status": "success", "message": "Command exited with code 7.",
                 "data": {"stdout": "one\n", "stderr": "bad", "exit_code": 7, "blocked_hosts": []}}
        row = self._call(given={"command": "sh x"}, receipt={"exit_code": 7}, shown=json.dumps(shown))
        body = self.client.get(f"{self.url}{row.id}/").json()
        self.assertEqual((body["input"], body["output"]), ("sh x", "Command exited with code 7.\none\nbad"))
        row = self._call(name="web_search", given={"query": "chairs", "limit": 3}, shown="cut {in the mid")
        body = self.client.get(f"{self.url}{row.id}/").json()
        self.assertEqual((body["input"], body["output"]), ("query: chairs\nlimit: 3", "cut {in the mid"))

    def test_a_failed_command_with_long_output_never_opens_as_a_success(self):
        shown = {"status": "success", "message": "Command exited with code 7.",
                 "data": {"stdout": 'first "line"\n' + "x" * 6000, "stderr": "the last words", "exit_code": 7, "duration_ms": 1}}
        row = self._call(receipt={"exit_code": 7}, shown=json.dumps(shown))
        self.assertTrue(row.truncated)
        body = self.client.get(f"{self.url}{row.id}/").json()
        self.assertTrue(body["cut"])
        self.assertTrue(body["output"].startswith('Command exited with code 7.\nfirst "line"\nxxx'), body["output"][:80])
        self.assertTrue(body["output"].endswith("x\nthe last words"), body["output"][-80:])
        self.assertNotIn("success", body["output"])

    def test_a_failed_command_called_by_another_name_is_not_done(self):
        self._call(name="run_shell", receipt={"exit_code": 7})
        self.assertEqual(self._lines(), [("run shell: ls", "error", "Failed, exit code 7")])

    def test_a_failed_step_keeps_its_reason(self):
        failed = {"status": "error"}
        self._call(result=failed, receipt={"exit_code": 7})
        self._call(result=failed, receipt={"message": "The shell sidecar is unreachable."})
        self._call(name="delegate_task", given={"task": "x"}, result={"status": "partial"})
        self.assertEqual([line[1:] for line in self._lines()], [
            ("error", "Failed or stopped early"), ("error", "Failed"), ("error", "Failed, exit code 7")])

    def test_an_action_without_a_receipt_is_not_done(self):
        self._call(name="set_reminder", given={"content": "x"}, result={"status": "needs_clarification"})
        self._call(name="set_reminder", given={"content": "x"}, receipt={"reminder_id": 1})
        self._call(name="get_weather", given={"city": "x"})
        self.assertEqual([line[1:] for line in self._lines()], [
            ("success", "Done"), ("success", "Done"), ("pending", "Ran, no receipt")])

    def test_a_long_summary_says_that_it_was_cut(self):
        self._call(given={"command": "a" * 119 + " b"})
        self.assertEqual(self._lines()[0][0], "run command: " + "a" * 119 + "…")

    def test_only_a_recorded_zero_is_done(self):
        self._call(receipt={"exit_code": 0})
        self._call(shown='{"exit_code": 0}')
        self.assertEqual([line[1:] for line in self._lines()],
                         [("pending", "Ran, result not recorded"), ("success", "Done")])

    def test_what_did_not_run_says_so(self):
        for status in ("denied", "declined", "expired", "superseded", "budget_skipped", "skipped"):
            self._call(result={"status": status}, not_run=True)
        self._call(result={"status": "success", "outcome_unknown": True})
        lines = self._lines()
        self.assertEqual(lines[0][1:], ("pending", "Outcome unknown"))
        self.assertEqual(len(lines), 7)
        for _summary, look, outcome in lines[1:]:
            self.assertEqual(look, "cancelled")
            self.assertRegex(outcome.lower(), "did not run")

    def test_a_helpers_step_claims_no_more_than_was_recorded(self):
        self._call(provenance="delegated")
        self._call(provenance="delegated", result={"status": "error"})
        self._call(provenance="delegated", name="web_search", given={"query": "x"})
        self.assertEqual([line[1:] for line in self._lines()], [
            ("success", "Done"), ("error", "Failed or did not run"), ("pending", "Ran, open it for the result")])

    def test_another_member_sees_only_their_own_and_an_outsider_nothing(self):
        row = self._call(receipt={"exit_code": 0})
        self.client.force_login(self.other)
        for url in (self.url, f"{self.url}{row.id}/"):
            response = self.client.get(url)
            self.assertEqual((response.status_code, "actions" in response.json()), (403, False))
        self.room.participants.add(Member.objects.get(User=self.other))
        self.assertEqual(self._lines(), [])
        self.assertEqual(self.client.get(f"{self.url}{row.id}/").status_code, 404)

    def test_an_error_gives_no_data(self):
        row = self._call(receipt={"exit_code": 0})
        for url in (self.url, f"{self.url}{row.id}/"):
            with self.subTest(url), mock.patch("chatbot.activity_api._room_for", side_effect=RuntimeError("down")):
                response = self.client.get(url)
                self.assertEqual((response.status_code, list(response.json())), (500, ["error"]))

    def test_secrets_are_removed_from_the_line_the_input_and_the_output(self):
        secret = "Authorization: Bearer abcdefghijklmnopqrstuvwxyz123456"  # nosec B105 (fake)
        row = self._call(given={"command": f"curl -H '{secret}' x"}, shown=f"sent {secret}", receipt={"exit_code": 0})
        # Saved without the redaction that recording does today, as an older row may be.
        row = TurnToolCall.objects.create(
            turn=self.turn, seq=row.seq + 1, call_id="old", name=row.name, status="ok", iteration=1,
            provenance="main", receipt=row.receipt, shown_enc=encrypt_body(
                self.room, f"sent {secret}", turn_id=self.turn.id, seq=row.seq + 1),
            input_enc=encrypt_body(
                self.room, {"command": f"curl -H '{secret}' x"}, turn_id=self.turn.id, seq=row.seq + 1))
        body = self.client.get(f"{self.url}{row.id}/").json()
        self.assertIn("sent", body["output"])
        self.assertIn("curl", body["input"])
        for text in (self._lines()[0][0], body["input"], body["output"]):
            self.assertNotIn("abcdefghijklmnopqrstuvwxyz123456", text)

    def test_the_list_and_each_text_are_bounded_and_say_so(self):
        row = self._call(shown="x" * 60000, receipt={"exit_code": 0})
        body = self.client.get(f"{self.url}{row.id}/").json()
        self.assertLessEqual(len(body["output"]), 4000)
        self.assertTrue(body["cut"])
        many = self._call(given={f"field{n}": "y" * 500 for n in range(40)}, receipt={"exit_code": 0})
        self.assertFalse(many.truncated)
        body = self.client.get(f"{self.url}{many.id}/").json()
        self.assertLessEqual(len(body["input"]), 4000)
        self.assertTrue(body["cut"])
        for _ in range(50):
            self._call()
        data = self.client.get(self.url).json()
        self.assertEqual((len(data["actions"]), data["more"]), (50, True))

    def _say(self, text, turn, user=None):
        member, _ = Member.objects.get_or_create(User=user or self.user)
        return Message.objects.create(member=member, content=text, timestamp=timezone.now(), turn=turn)

    def test_each_action_names_the_request_it_belongs_to_in_the_persons_first_words(self):
        later = Turn.objects.create(room=self.room, user=self.user, state="completed")
        self._say("Kazi wrote this", self.turn, self.other)
        self._say("Clean up  the\nproject folder password=hunter2", self.turn)
        self._say("yes", self.turn)
        self._say("w" * 200, later)
        self._call()
        self._call(turn=later)
        data = self.client.get(self.url).json()
        self.assertEqual([action["turn"] for action in data["actions"]], [str(later.id), str(self.turn.id)])
        self.assertEqual(data["requests"][str(later.id)]["asked"], "w" * 119 + "…")
        self.assertTrue(data["requests"][str(self.turn.id)]["asked"].startswith("Clean up the project folder "))
        self.assertNotIn("hunter2", json.dumps(data))

    def test_a_request_that_cannot_be_read_gives_no_text(self):
        self._say(json.dumps({"data": "AAAA", "nonce": "AAAA"}), self.turn)
        self._call()
        self.assertEqual(self.client.get(self.url).json()["requests"][str(self.turn.id)]["asked"], "")

    def test_the_words_asked_do_not_cost_a_query_each(self):
        def queries():
            with CaptureQueriesContext(connection) as seen:
                self.assertEqual(self.client.get(self.url).status_code, 200)
            return len(seen)
        self._say("one", self.turn)
        self._call()
        queries()  # the first one also fills the caches
        before = queries()
        for number in range(4):
            turn = Turn.objects.create(room=self.room, user=self.user, state="completed")
            self._say(f"more {number}", turn)
            self._call(turn=turn)
        self.assertEqual(queries(), before)

    def test_the_mark_of_a_result_cut_for_the_model_is_not_shown(self):
        text = json.dumps({"status": "success", "message": "Command exited with code 7.",
                           "data": {"stdout": "x" * 9000, "stderr": "bad", "exit_code": 7}})[:8000] + '..."}'
        row = self._call(receipt={"exit_code": 7}, shown=text)
        output = self.client.get(f"{self.url}{row.id}/").json()["output"]
        self.assertEqual(output[-3:], "xx…")
        row = self._call(name="web_search", given={"query": "x"}, shown='{"results": ["yy..."}')
        self.assertEqual(self.client.get(f"{self.url}{row.id}/").json()["output"], '{"results": ["yy…')

    def test_a_request_tells_its_state_and_how_many_steps_it_has_beyond_the_list(self):
        running = Turn.objects.create(room=self.room, user=self.user, state="running")
        self._call()
        self._call()
        for _ in range(49):
            self._call(turn=running)
        found = self.client.get(self.url).json()["requests"]
        self.assertEqual({key: (one["state"], one["steps"]) for key, one in found.items()},
                         {str(self.turn.id): ("completed", 2), str(running.id): ("running", 49)})

    def test_a_request_says_that_it_is_partly_done(self):
        found = {}
        for reason in ("effect_missing", "effect_unknown", "effect_failed", "error", "finished"):
            turn = Turn.objects.create(room=self.room, user=self.user, state="failed", end_reason=reason)
            self._call(turn=turn)
            found[str(turn.id)] = reason.startswith("effect_")
        requests = self.client.get(self.url).json()["requests"]
        self.assertEqual({key: one["partly_done"] for key, one in requests.items()}, found)

    def test_a_waiting_approval_is_told(self):
        self.assertFalse(self.client.get(self.url).json()["waiting"])
        Turn.objects.create(room=self.room, user=self.user, state="paused", pause_kind="approval")
        self.assertTrue(self.client.get(self.url).json()["waiting"])
