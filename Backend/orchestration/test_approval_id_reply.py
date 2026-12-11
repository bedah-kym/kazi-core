"""217a-2b-5d: the reply parser's accept/reject examples for "yes <id>"."""
from __future__ import annotations

from django.test import SimpleTestCase

from orchestration.shell import chat_intents


class ApprovalIdReplyParserTests(SimpleTestCase):
    def _parse(self, text):
        # getattr keeps a base run failing at an assertion, not an import.
        parser = getattr(chat_intents, "approval_reply_with_id", None)
        self.assertTrue(callable(parser), "approval_reply_with_id is missing")
        return parser(text)

    def test_a_consent_reply_with_the_id_in_full_is_accepted(self):
        for text, expected in (
            ("yes 2926a107", ("yes", "2926a107")),
            ("Yes 2926A107 please", ("yes", "2926a107")),
            ("no 2926a107", ("no", "2926a107")),
            ("no 2926a107 thanks", ("no", "2926a107")),
            ("go ahead 2926a107", ("go ahead", "2926a107")),
            ("  yes   2926a107.  ", ("yes", "2926a107")),
        ):
            self.assertEqual(self._parse(text), expected, text)

    def test_extra_words_a_prefix_and_a_longer_id_are_rejected(self):
        for text in (
            "yes 2926a107 but use /data",
            "yes 2926a10",
            "yes 2926a1077",
            "yes 2926a107 2926a107",
            "yes 2926a107, use /data",
            "yes",
            "2926a107",
            "no idea 2926a107",
            "yes 2926a10g",
            "",
            None,
            "yes " + "!" * 5000,
        ):
            self.assertIsNone(self._parse(text), text)
