"""A secret in a quoted field is hidden like a bare one, in the saved text and while it is written (#579)."""
from __future__ import annotations

import random
import time

from django.test import SimpleTestCase

from orchestration.security_policy import redact_sensitive_text
from orchestration.stream_redaction import StreamRedactor
from orchestration.test_stream_redaction import _stream

HIDDEN = "[REDACTED SECRET]"
QUOTED_KEY = {
    '{"password": "hunter2"}': '{"' + HIDDEN + "}",
    "{'api_key': 'abc'}": "{'" + HIDDEN + "}",
    '{"password":"hunter2","a":1}': '{"' + HIDDEN + ',"a":1}',
    '{"client_secret": "abc", "refresh_token": "ghi"}': '{"' + HIDDEN + ', "' + HIDDEN + "}",
    '{"password": 771133}': '{"' + HIDDEN,
}
SPACES = {
    '{"password": "correct horse battery", "a": 1}': '{"' + HIDDEN + ', "a": 1}',
    "{'api_key': 'abc def'}": "{'" + HIDDEN + "}",
    'password: "correct horse battery" ok': HIDDEN + " ok",
    r'{"secret": "ab\" cd"}': '{"' + HIDDEN + "}",
}
JSON_IN_JSON = {
    r'{"body": "{\"password\": \"hunter2 zebra\"}"}': r'{"body": "{\"' + HIDDEN + '}"}',
}
JOINED = {
    'password="abc"def next': HIDDEN + " next",
    "password='abc'\"def\" next": HIDDEN + " next",
    'password="x",pin=4417zz next': HIDDEN + " next",
}
NOT_SECRET = (
    'The "password" is a word here.',
    'Set "secret" to anything: it is only a name.',
    '{"passwords": 3, "note": "hunter2"}',
)
EVERY = {**QUOTED_KEY, **SPACES, **JSON_IN_JSON, **JOINED}


class QuotedSecretTests(SimpleTestCase):
    def _saved(self, cases):
        for text, hidden in cases.items():
            with self.subTest(text=text):
                self.assertEqual(redact_sensitive_text(text), hidden)

    def test_the_value_of_a_quoted_key_is_hidden_and_the_rest_stays(self):
        self._saved(QUOTED_KEY)

    def test_a_quoted_value_with_spaces_is_hidden_whole(self):
        self._saved(SPACES)

    def test_json_inside_json_is_hidden_whole(self):
        self._saved(JSON_IN_JSON)

    def test_text_joined_to_a_quoted_value_is_hidden_with_it(self):
        self._saved(JOINED)

    def test_a_quote_that_never_closes_hides_the_first_word_as_before(self):
        self._saved({'password="abc def': HIDDEN + " def"})

    def test_a_quoted_word_that_is_no_field_stays(self):
        self._saved({text: text for text in NOT_SECRET})

    def _assert_live(self, text, pieces):
        whole = redact_sensitive_text(text)
        steps, final = _stream(pieces)
        for shown in steps:
            if not whole.startswith(shown):
                self.fail(f"released {shown!r}, which the whole reply hides: {whole!r}")
        self.assertEqual(final, whole, pieces)

    def test_while_a_reply_is_written_nothing_shows_that_the_saved_text_hides(self):
        for sample in (*EVERY, 'password="abc def', *NOT_SECRET):
            for text in (sample, f"Here it is: {sample} and more.\nSecond line."):
                with self.subTest(text=text):
                    self._assert_live(text, tuple(text))
                    for at in range(1, len(text)):
                        self._assert_live(text, (text[:at], text[at:]))

    def test_a_pause_shows_no_part_of_a_quoted_secret(self):
        for sample in EVERY:
            text = f"Here it is: {sample} and that is all."
            whole = redact_sensitive_text(text)
            for at in range(1, len(text)):
                redactor = StreamRedactor()
                redactor.feed(text[:at])
                first = redactor.pause()
                redactor.feed(text[at:])
                if not whole.startswith(first):
                    self.fail(f"released {first!r}, which the whole reply hides: {whole!r}")
                self.assertEqual(first + redactor.take() + redactor.finish(), whole)

    def test_random_quoted_text_in_random_pieces_matches_the_saved_text(self):
        rng = random.Random(577)  # nosec B311 - deterministic seeded test
        words = (
            "password", "Secret", "pwd", "api_key", "access_token", "client_secret", "word", "note", "abc", "x",
            '"', '"', '"', "'", "'", '\\"', "\\'", "\\", "\\\\", ":", ":", "=", ": ", " ", " ", "\t", "\n",
            ",", "{", "}", "0712 345 678", "joe@example.com", "bearer ",
        )
        for _ in range(4000):
            text = "".join(rng.choice(words) for _ in range(rng.randrange(1, 18)))
            pieces, rest = [], text
            while rest:
                size = rng.randrange(1, 9)
                pieces.append(rest[:size])
                rest = rest[size:]
            self._assert_live(text, pieces)

    def test_the_rest_of_the_line_shows_once_the_line_ends(self):
        redactor = StreamRedactor()
        redactor.feed('Use password: "abc def" for it, ')
        self.assertEqual(redactor.take(), "Use ")
        redactor.feed("please.\nThen go on ")
        self.assertEqual(redactor.take(), f"{HIDDEN} for it, please.\nThen go on ")

    def test_long_odd_texts_cost_little(self):
        for name, text in {
            "never closed": 'password="' + "a b " * 100_000,
            "many keys": 'password="a ' * 40_000,
            "mixed quotes": "password='\"a " * 40_000,
            "escaped quotes": 'password\\": \\"a b ' * 25_000,
            "backslashes": "password=" + "\\" * 400_000,
            "backslashes after the key": "password" + "\\" * 100_000,
        }.items():
            with self.subTest(name):
                started = time.process_time()
                redact_sensitive_text(text)
                self.assertLess(time.process_time() - started, 5.0)

    def test_a_long_open_line_costs_little_while_it_is_written(self):
        redactor, text = StreamRedactor(), 'password="' + "a b " * 5_000
        started = time.process_time()
        for at in range(0, len(text), 48):
            redactor.feed(text[at:at + 48])
            redactor.take()
        self.assertLess(time.process_time() - started, 5.0)
        self.assertEqual(redactor.finish(), redact_sensitive_text(text))
