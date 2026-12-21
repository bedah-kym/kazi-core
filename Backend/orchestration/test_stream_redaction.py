"""A reply redacted while it streams never shows what the whole reply hides (#217b-2)."""
from __future__ import annotations

import random
import time
from unittest.mock import patch

from django.test import SimpleTestCase

from orchestration import security_policy, stream_redaction
from orchestration.security_policy import redact_sensitive_text
from orchestration.stream_redaction import StreamRedactor

_A = "Ab1Cd2Ef3Gh4Ij5Kl6Mn7Op8Qr9St0Uv1Wx2Yz3"
_PEM = "PRIVATE KEY-----"

# One sample per pattern, in the order of ``_SECRET_PATTERNS``. They are put
# together here so that no scanner reads this file as a leak.
SECRET_SAMPLES = (
    "postgres://kazi:" + "hunter2pass" + "@db.example.com/kazi",
    "sk-" + "ant-" + _A,
    "rk" + "_" + _A,
    "pk-" + "abcdefgh12345678",
    "AKIA" + "ABCDEFGH12345678",
    "gh" + "p_" + _A,
    "xox" + "b-1234567890-abcdef",
    "AI" + "za" + _A[:35],
    "ey" + "J" + "hbGciOiJI.eyJzdWIiOiIx.SflKxwRJSMeKKF2QT4",
    "-----BEGIN RSA " + _PEM + "\nMIIEow IBAAKC\nAQEA+/x7 88==\n-----END RSA " + _PEM,
    "Bearer  " + _A,
    "API_KEY  =  " + "plainvalue99",
    "client secret: " + "opensesame42",
)
PII_SAMPLES = (
    "jane.doe+kazi@mail.example.co.ke",
    "+254 712 345 678",
    "0712 345 678",
    "(020) 345 6789",
    "+254712345 678",
)
CONTEXTS = (
    "Here it is: {} and that is all of it.\nSecond line.",
    "{}",
    "Codes 0111 0222 0333 then\n{}\n\nnext, bearer of the secret news",
)


def _stream(pieces):
    """Everything released after each piece, then the last release."""
    redactor = StreamRedactor()
    shown, steps = "", []
    for piece in pieces:
        redactor.feed(piece)
        shown += redactor.take()
        steps.append(shown)
    return steps, shown + redactor.finish()


class StreamRedactorTests(SimpleTestCase):
    def assert_safe(self, text, pieces):
        whole = redact_sensitive_text(text)
        steps, final = _stream(pieces)
        for shown in steps:
            if not whole.startswith(shown):
                self.fail(f"released {shown!r}, which the whole reply hides: {whole!r}")
        self.assertEqual(final, whole, pieces)

    def test_every_pattern_has_a_sample_that_it_redacts(self):
        self.assertEqual(len(SECRET_SAMPLES), len(security_policy._SECRET_PATTERNS))
        for pattern, sample in zip(security_policy._SECRET_PATTERNS, SECRET_SAMPLES):
            self.assertNotEqual(pattern.sub("*", sample), sample, sample[:12])
        for sample in PII_SAMPLES:
            self.assertNotEqual(redact_sensitive_text(sample), sample)

    def test_a_split_at_every_offset_shows_nothing_the_whole_reply_hides(self):
        for sample in SECRET_SAMPLES + PII_SAMPLES:
            for context in CONTEXTS:
                text = context.format(sample)
                for at in range(1, len(text)):
                    self.assert_safe(text, (text[:at], text[at:]))

    def test_one_character_at_a_time_shows_nothing_the_whole_reply_hides(self):
        for sample in SECRET_SAMPLES + PII_SAMPLES:
            for context in CONTEXTS:
                text = context.format(sample)
                self.assert_safe(text, tuple(text))

    def test_random_text_in_random_pieces_matches_the_whole_redaction(self):
        rng = random.Random(217)  # nosec B311 - deterministic seeded test
        words = SECRET_SAMPLES + PII_SAMPLES + (
            "password", "Secret", "pwd", "api-key", "bearer", "Bearer", ":", "=",
            " ", " ", " ", "\n", "\t", "\u00a0", "0712", "0", "345", "678", "+254", "+1",
            "(020)", "(", ")", "-", ".", "@", "://", "word", "the", "foo@",
            "-----BEGIN ", "-----END ", _PEM, "eyJ", "sk-", _A[:20], "12", "\n\n",
        )
        for _ in range(1500):
            text = "".join(rng.choice(words) for _ in range(rng.randrange(1, 14)))
            pieces, rest = [], text
            while rest:
                size = rng.randrange(1, 9)
                pieces.append(rest[:size])
                rest = rest[size:]
            self.assert_safe(text, pieces)

    def test_half_a_word_that_looks_like_an_email_releases_no_phone_digits(self):
        # Until the token after the @ is complete, "678.@eyJ..." reads as an
        # email address and hides that "0712 345 678" is a phone number.
        token = SECRET_SAMPLES[8]
        self.assert_safe(f"0712 345 678.@{token} ok", tuple(f"0712 345 678.@{token} ok"))
        key = SECRET_SAMPLES[9]
        self.assert_safe(f"{key}kazi@{token} ok", tuple(f"{key}kazi@{token} ok"))

    def test_a_word_that_is_redacted_later_frees_no_digits_before_it(self):
        # While "API_KEY" has no value yet, the word before it reads as an email
        # address and hides the last three digits of the phone number.
        text = f"+254712345 678foo@example.com.API_KEY  =  {_A}postgres ok"
        self.assert_safe(text, tuple(text))

    def test_plain_text_is_held_by_at_most_one_word(self):
        text = "Nairobi is warm today, about 24 degrees, with rain after 6 pm.\n" * 5
        redactor = StreamRedactor()
        shown = ""
        for char in text:
            redactor.feed(char)
            shown += redactor.take()
            self.assertLessEqual(len(redactor._held), len("degrees, "))
        self.assertEqual(shown + redactor.finish(), text)

    def test_a_list_of_numbers_is_not_held_back(self):
        redactor = StreamRedactor()
        for number in range(200):
            redactor.feed(f"0{number % 900 + 100} ")
            redactor.take()
            self.assertLessEqual(len(redactor._held), 24)

    def test_a_reply_that_keeps_everything_open_costs_little(self):
        # Every word here may still be a password's value, so nothing settles.
        looked_at = []
        real = stream_redaction._safe_cut

        def counted(text):
            looked_at.append(len(text))
            return real(text)

        redactor, text = StreamRedactor(), "pwd= " * 2400
        with patch.object(stream_redaction, "_safe_cut", counted):
            started = time.process_time()
            for at in range(0, len(text), 48):
                redactor.feed(text[at:at + 48])
                redactor.take()
            spent = time.process_time() - started
        self.assertEqual(len(redactor._held), len(text))
        self.assertLess(sum(looked_at), 20 * len(text))
        self.assertLess(spent, 2.0)

    def test_a_pause_at_every_offset_shows_no_part_of_a_secret(self):
        for sample in SECRET_SAMPLES + PII_SAMPLES:
            text = f"Here it is: {sample} and that is all."
            whole = redact_sensitive_text(text)
            for at in range(1, len(text)):
                redactor = StreamRedactor()
                redactor.feed(text[:at])
                first = redactor.pause()
                self.assertEqual(redactor.pause(), "", "a second tool repeated the text")
                redactor.feed(text[at:])
                if first.endswith("jane."):
                    continue  # a plain word; the test after the next covers it
                if not whole.startswith(first):
                    self.fail(f"released {first!r}, which the whole reply hides: {whole!r}")
                self.assertEqual(first + redactor.take() + redactor.finish(), whole)

    def test_a_pause_shows_a_plain_last_word_and_holds_any_other(self):
        for text, shown in (
            ("Let me check.", "Let me check."),
            ("I'll look at these files:", "I'll look at these files:"),
            ("Searching **now**", "Searching "),
            ("Wait for sk-ant", "Wait for "),
            ("The password:", "The "),
            ("The password: opensesame.", "The "),
            ("Call 0712 345", "Call "),
            # Letters and a full stop, yet a key: never shown, and marked once.
            ("Use AIza" + "A" * 35 + ".", "Use "),
        ):
            with self.subTest(text=text):
                redactor = StreamRedactor()
                redactor.feed(text)
                self.assertEqual(redactor.pause(), shown)
                self.assertEqual(
                    shown + redactor.finish(), redact_sensitive_text(text),
                )

    def test_only_a_plain_word_can_be_shown_before_it_turns_out_to_be_private(self):
        redactor = StreamRedactor()
        redactor.feed("Write to john.")
        self.assertEqual(redactor.pause(), "Write to john.")
        redactor.feed("doe@example.com today")
        self.assertEqual(redactor.finish(), "[REDACTED EMAIL] today")
        redactor = StreamRedactor()
        redactor.feed("Open postgres:")
        self.assertEqual(redactor.pause(), "Open postgres:")
        redactor.feed("//kazi:hunter2pass@localhost now")
        self.assertEqual(
            redactor.finish(), "//kazi:[REDACTED SECRET]@localhost now",
        )

    def test_text_after_a_long_hold_is_looked_at_again_after_a_pause(self):
        for settle in (StreamRedactor.pause, StreamRedactor.finish):
            with self.subTest(settle=settle.__name__):
                redactor = StreamRedactor()
                redactor.feed("x" * 1100)
                redactor.take()
                settle(redactor)
                redactor.feed(" A short follow-up. ")
                self.assertTrue(redactor.take().endswith("A short follow-up. "))

    def test_an_open_private_key_is_held_until_it_ends(self):
        redactor = StreamRedactor()
        redactor.feed("Key:\n-----BEGIN " + _PEM + "\nMIIE line one\nline two\n")
        self.assertEqual(redactor.take(), "Key:\n")
        redactor.feed("more lines here\n-----END " + _PEM + "\nDone now. ")
        self.assertEqual(redactor.take(), "[REDACTED SECRET]\nDone now. ")
