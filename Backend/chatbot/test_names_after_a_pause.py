"""#632: in a room with other people Kazi is told to use names. That holds for a turn that waited, too."""
import json

from asgiref.sync import sync_to_async

from chatbot.stream_v2_testkit import StreamV2TestCase, _response, _text, _tool
from orchestration.models import Turn
from orchestration.reply_addresses import NAMES_NOTE


class NamesAfterAPauseTests(StreamV2TestCase):
    def _told(self, *, joins):
        """How often the model reads the line about names: before the question, and after the yes."""
        self.llm.queue(
            _response([_tool("m", "send_email", {"to": "a@example.com", "subject": "Hi", "text": "Hello"})], stop_reason="tool_use"),
            _response([_text("Sent.")]))

        async def scenario():
            comm, _ = await self._connect(hello=True)
            for text, state in (("@kazi mail her", "paused"), ("@kazi yes", "completed")):
                await self._send(comm, text)
                self.assertTrue(await self._wait_for(Turn.objects.filter(state=state).exists))
                await self.runner.drain(timeout=15)
                if joins == state:
                    await sync_to_async(self.room.participants.add)(self.other_member)

        self._run(scenario())
        line = json.dumps(NAMES_NOTE)[1:-1]
        return [json.dumps(call["messages"]).count(line) for call in self.llm.calls]

    def test_someone_who_joins_while_kazi_waits_counts(self):
        self.assertEqual(self._told(joins="paused"), [0, 1])

    def test_a_turn_that_was_told_before_it_waited_is_not_told_again(self):
        self.room.participants.add(self.other_member)
        self.assertEqual(self._told(joins=None), [1, 1])

    def test_alone_with_kazi_there_is_no_such_line(self):
        self.assertEqual(self._told(joins=None), [0, 0])
