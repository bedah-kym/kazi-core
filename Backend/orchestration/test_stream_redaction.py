"""A reply redacted while it streams never shows what the whole reply hides (#217b-2)."""
from __future__ import annotations

import random
import time
from unittest.mock import patch

from django.test import SimpleTestCase

from orchestration import reply_addresses, security_policy, stream_redaction
from orchestration.reply_addresses import hide_secrets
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


def _stream(pieces, hide=redact_sensitive_text):
    """Everything released after each piece, then the last release."""
    redactor = StreamRedactor(hide)
    shown, steps = "", []
    for piece in pieces:
        redactor.feed(piece)
        shown += redactor.take()
        steps.append(shown)
    return steps, shown + redactor.finish()


class StreamRedactorTests(SimpleTestCase):
    hide = staticmethod(redact_sensitive_text)

    def assert_safe(self, text, pieces):
        whole = self.hide(text)
        steps, final = _stream(pieces, self.hide)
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
        redactor = StreamRedactor(self.hide)
        shown = ""
        for char in text:
            redactor.feed(char)
            shown += redactor.take()
            self.assertLessEqual(len(redactor._held), len("degrees, "))
        self.assertEqual(shown + redactor.finish(), text)

    def test_a_list_of_numbers_is_not_held_back(self):
        redactor = StreamRedactor(self.hide)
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

        redactor, text = StreamRedactor(self.hide), "pwd= " * 2400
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
            whole = self.hide(text)
            for at in range(1, len(text)):
                redactor = StreamRedactor(self.hide)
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
                redactor = StreamRedactor(self.hide)
                redactor.feed(text)
                self.assertEqual(redactor.pause(), shown)
                self.assertEqual(
                    shown + redactor.finish(), self.hide(text),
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
        # Only the word shown before makes this one a login.
        redactor = StreamRedactor()
        redactor.feed("Open postgres:")
        self.assertEqual(redactor.pause(), "Open postgres:")
        redactor.feed("//kazi:bluebird@warehouse now")
        self.assertEqual(
            redactor.finish(), "//kazi:[REDACTED SECRET]@warehouse now",
        )

    def test_text_after_a_long_hold_is_looked_at_again_after_a_pause(self):
        for settle in (StreamRedactor.pause, StreamRedactor.finish):
            with self.subTest(settle=settle.__name__):
                redactor = StreamRedactor(self.hide)
                redactor.feed("x" * 1100)
                redactor.take()
                settle(redactor)
                redactor.feed(" A short follow-up. ")
                self.assertTrue(redactor.take().endswith("A short follow-up. "))

    def test_an_open_private_key_is_held_until_it_ends(self):
        redactor = StreamRedactor(self.hide)
        redactor.feed("Key:\n-----BEGIN " + _PEM + "\nMIIE line one\nline two\n")
        self.assertEqual(redactor.take(), "Key:\n")
        redactor.feed("more lines here\n-----END " + _PEM + "\nDone now. ")
        self.assertEqual(redactor.take(), "[REDACTED SECRET]\nDone now. ")


class SecretsOnlyTests(StreamRedactorTests):
    """The same promises when addresses may be read: alone with Kazi (#632)."""
    hide = staticmethod(hide_secrets)
    # Today only the rule for email addresses hides these.
    LOGINS = (
        "admin:" + "Hunter2x" + "@db.example.com",
        "admin:" + "p@ss/w0rd" + "@db.example.com",
        "https://" + "abcdef123456" + "@git.example.com/kazi",
        "https://" + "me@work:hunter2x" + "@git.example.com/kazi",
        "ann:" + "p)w" + "@host.example.com",
        "admin%3A" + "hunter2x" + "@db.example.com",
        "scott/" + "tiger99" + "@db.example.com",
        "https://" + "abc/DEF123xyz" + "@git.example.com/kazi",
        "//" + "tok123abc" + "@git.example.com/kazi",
        "admin%3a" + "p)w" + "@db.example.com",
        "https://" + "me:p@ss" + "@git.example.com/kazi",
        "admin:" + "to:hunter2x" + "@db.example.com",
    )
    KEYED = ("DB_PASS=" + "Summer" + "@2024.pw", "MY_PW=" + "P!x" + "@ssw0rd.1", "DB_PASS=" + "a://b.c/d" + "@2024.pw", "https://example.com/?key=" + "abc" + "@d.example.com")
    LONG = (
        "https://" + _A * 8 + "@host.example.com/x",
        "ann:" + _A * 8 + "@host.example.com",
        "a" * 70 + ":" + "hunter2x" + "@host.example.com",
    )
    SHOWN = (
        "Sent to ann@example.com.", "Email:ann@example.com", "**To:**ann@example.com", "- **Email**:ann@example.com",
        "[Ann](mailto:ann@example.com)",
        "Call +254 712 345 678 or 0712 345 678 at 10:30.", '{"email":"ann@example.com"}', "https://example.com/a?b=c@d.example.com",
        '{"to":["ann@example.com","bo@example.com"],"cc":"cy@example.com"}', "ann@example.com,bo@example.com",
        "mailto:ann@example.com,mailto:bo@example.com", "Ann<ann@example.com>", "(ann@example.com)",
        "https://example.com/u/ann@example.com", "ADMIN_EMAIL=ann@example.com", "ann@example.com/bo@example.com",
        r"Time:10:30\nann@example.com\nbo@example.com\n", r"Site:https://example.com\r\n\tann@example.com",
        "https://c.example.com,info@c.example.com", "Clinic,https://c.example.com,info@c.example.com,0712 345 678",
    )

    def test_an_address_and_a_number_are_shown(self):
        for text in self.SHOWN:
            with self.subTest(text):
                self.assertEqual(hide_secrets(text), text)
                self.assert_safe(text, tuple(text))

    def test_a_login_is_hidden_at_every_split(self):
        for login in self.LOGINS:
            for context in CONTEXTS:
                text = context.format(login)
                with self.subTest(text):
                    self.assertNotIn("@", hide_secrets(text))
                    self.assertIn("[REDACTED SECRET]", hide_secrets(text))
                    for at in range(1, len(text)):
                        self.assert_safe(text, (text[:at], text[at:]))

    def test_a_password_after_its_key_is_hidden_when_it_reads_as_an_address(self):
        for text in self.KEYED:
            with self.subTest(text):
                self.assertEqual(hide_secrets(text), "[REDACTED SECRET]")
                self.assert_safe(text, tuple(text))

    def test_a_login_in_a_line_or_a_column_of_its_own_is_hidden_and_the_next_address_is_not(self):
        hidden, login = "[REDACTED SECRET]", "admin:" + "Hunter2x" + "@db.example.com"
        # After a web address the rule for a password in one finds it, and leaves the name and the host.
        in_a_site = f"admin:{hidden}@db.example.com"
        for before, left, after in (
            (r"Hosts:\n", hidden, r"\nann@example.com"), ("https://c.example.com,", in_a_site, ",https://c.example.com,ann@example.com"),
            ("Clinic,https://c.example.com,", in_a_site, r"\nann@example.com"),
        ):
            with self.subTest(before):
                self.assertEqual(hide_secrets(before + login + after), before + left + after)

    def test_a_login_of_any_length_is_hidden_at_every_split(self):
        for login in self.LONG:
            text = f"Use {login} now"
            with self.subTest(text[:30]):
                self.assertEqual(hide_secrets(text), f"Use [REDACTED SECRET]{'/x' if '/x' in text else ''} now")
                for at in range(1, len(text)):
                    self.assert_safe(text, (text[:at], text[at:]))

    def test_any_password_before_an_at_sign_is_hidden_whole(self):
        rng = random.Random(632)  # nosec B311 - deterministic seeded test
        letters = "abcXYZ019.+-_:/?#@!$%^&*()[]{}<>=,;~|\"'`\\"
        for name in ("admin:", "scott/", "https://abc/", "DB_PASS="):
            for _ in range(1500):
                password = "a" + "".join(rng.choice(letters) for _ in range(rng.randrange(0, 40))) + "z"
                if reply_addresses._NEXT_VALUE.search(password):
                    continue  # reads as the next value of JSON, the one form that is not covered
                hidden = hide_secrets(f"Use {name}{password}@db.example.com now")
                self.assertNotIn("z@", hidden, password)
                self.assertRegex(hidden, r"^Use .*\[REDACTED SECRET\](?:@db\.example\.com)? now$", password)

    def test_a_pause_inside_a_login_shows_no_part_of_the_password(self):
        for login in self.LOGINS + self.LONG:
            text = f"Use {login} now"
            whole = hide_secrets(text)
            for at in range(1, len(text)):
                redactor = StreamRedactor(hide_secrets)
                redactor.feed(text[:at])
                first = redactor.pause()
                redactor.feed(text[at:])
                if whole.startswith(first):
                    self.assertEqual(first + redactor.finish(), whole)
                else:  # the plain first word stays; the login after it is hidden
                    self.assertIn(first, ("Use ann:", "Use admin:", "Use https:", "Use " + "a" * 70 + ":"))
                    self.assertEqual(redactor.finish(), whole[4:])

    def test_a_secret_next_to_an_address_is_still_hidden(self):
        for sample in SECRET_SAMPLES:
            text = f"ann@example.com {sample} 0712 345 678"
            with self.subTest(sample[:12]):
                whole = hide_secrets(text)
                self.assertTrue(whole.startswith("ann@example.com ") and whole.endswith(" 0712 345 678"), whole)
                self.assertEqual(whole[16:-13], redact_sensitive_text(sample))
                self.assert_safe(text, tuple(text))

    def test_a_long_word_does_not_take_long(self):
        for text in ("a:" * 30000, "a@" * 30000, "https://" * 8000, "a:b@c.de," * 8000, "a/b@c.de/" * 8000, "a=" * 20000 + "b@c.de", "a" * 40000 + "!b@c.de", "ann@c.de," * 8000, "((" * 20000 + "a:b@c.de", '",["' * 15000 + "b@c.de"):
            began = time.monotonic()
            hide_secrets(text)
            self.assertLess(time.monotonic() - began, 2, text[:10])
