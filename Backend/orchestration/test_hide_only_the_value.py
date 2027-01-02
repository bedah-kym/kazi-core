"""Kazi reads the name of a secret and the lines after it, and never the value (#414)."""
from __future__ import annotations

import json

from django.test import SimpleTestCase

from orchestration.agent_loop import _sanitize_tool_result
from orchestration.security_policy import redact_sensitive_text
from orchestration.test_stream_redaction import _stream

HIDDEN = "[REDACTED SECRET]"
VALUE = "Zq7Rk2Vm9Xt4Lp8Wd3"  # made up
OTHER = "Hb5Nc8Ty1Gs6Kf4Jm9"  # made up
KEYS = ("api_key", "API-KEY", "apikey", "access_token", "auth-token", "refresh_token")
LOGINS = ("password", "Passwd", "pwd", "secret", "client_secret")
# As it is packed once and twice.
BREAKS = ("\\n", "\\r\\n", "\\t", "\\\\n", "\\\\r\\\\n", "\\\\t")
LINE_BREAKS = tuple(b for b in BREAKS if b.endswith("n"))


def _packed(text, depth):
    for _ in range(depth):
        text = json.dumps({"stdout": text})
    return text


class HideOnlyTheValueTests(SimpleTestCase):
    def _hides(self, text, expected):
        with self.subTest(text=text):
            self.assertEqual(redact_sensitive_text(text), expected)

    def test_the_name_of_a_key_stays(self):
        for name in KEYS:
            for sep in ("=", ": ", " = "):
                self._hides(f"Use {name}{sep}{VALUE} here", f"Use {name}{sep}{HIDDEN} here")

    def test_the_name_of_a_login_stays(self):
        for name in LOGINS:
            for sep in ("=", ": ", " = "):
                self._hides(f"Use {name}{sep}{VALUE} here", f"Use {name}{sep}{HIDDEN} here")

    def test_the_lines_after_a_secret_stay_in_packed_text(self):
        for first in ("", "A=1\n"):
            for name in ("API_KEY", "password"):
                for depth in range(3):
                    self._hides(
                        _packed(f"{first}{name}={VALUE}\nNAME=kazi\nPORT=80\tMODE=a b", depth),
                        _packed(f"{first}{name}={HIDDEN}\nNAME=kazi\nPORT=80\tMODE=a b", depth),
                    )

    def test_a_secret_on_the_next_line_is_hidden_too(self):
        for line in ("DB_PASSWORD=#", "secret: #", "Authorization: Bearer #", "https://joe:#@example.com/x", "mysql --password #"):
            for depth in range(3):
                text = _packed(f"API_KEY={VALUE}\n{line.replace('#', OTHER)}\nend", depth)
                with self.subTest(text=text):
                    self.assertIn(OTHER, text)
                    hidden = redact_sensitive_text(text)
                    self.assertNotIn(VALUE, hidden)
                    self.assertNotIn(OTHER, hidden)
                    self.assertIn("end", hidden)

    def test_a_value_alone_on_the_next_line_is_hidden(self):
        for name in ("password", "API_KEY"):
            for sep in (":", "=", ": "):
                for gap in (*BREAKS, "\\n\\n"):
                    for value in (VALUE, f"{VALUE}=", f"{VALUE}==", f"kim:{VALUE}", f"{VALUE}/{VALUE}"):
                        for end in (" ok", '"}', '\\"}'):
                            text = f"{name}{sep}{gap}{value}{end}"
                            with self.subTest(text=text):
                                hidden = redact_sensitive_text(text)
                                self.assertNotIn(VALUE, hidden)
                                self.assertTrue(hidden.startswith(f"{name}{sep}"), hidden)

    def test_signs_after_the_name_are_not_the_value(self):
        for head, sign in (("", "-"), ("", " -"), ("", " ---"), ("", " |"), ("", "="), ("", "_"), ("", " {},"), ("**", "**"), ("*", "*")):
            for name in ("Password", "API_KEY"):
                for gap in LINE_BREAKS:
                    for value in (VALUE, f"{VALUE}=", f"{VALUE}/{VALUE}"):
                        text = f"{head}{name}:{sign}{gap}{value}{gap}PORT=80"
                        with self.subTest(text=text):
                            hidden = redact_sensitive_text(text)
                            self.assertNotIn(VALUE, hidden)
                            self.assertTrue(hidden.startswith(f"{head}{name}:"), hidden)
                            self.assertTrue(hidden.endswith(f"{gap}{HIDDEN}{gap}PORT=80"), hidden)
                            self.assertEqual(redact_sensitive_text(hidden), hidden)
                    text = f"{head}{name}:{sign}{gap}NAME=kazi{gap}PORT=80"
                    with self.subTest(text=text):
                        hidden = redact_sensitive_text(text)
                        self.assertTrue(hidden.startswith(f"{head}{name}:"), hidden)
                        self.assertTrue(hidden.endswith(f"{gap}NAME=kazi{gap}PORT=80"), hidden)

    def test_a_sign_that_packing_writes_as_a_code_is_still_a_sign(self):
        for sign in (" \U0001F447", " \u2014", "\u00a0", "\u200b", "\x1b[0m", " \x1b[1;31m-\x1b[0m", "\u2014\u2014"):
            for depth in (1, 2):
                with self.subTest(sign=sign, depth=depth):
                    hidden = redact_sensitive_text(_packed(f"Password:{sign}\n{VALUE}\nPORT=80", depth))
                    self.assertNotIn(VALUE, hidden)
                    self.assertIn("Password:", hidden)
                    self.assertIn("PORT=80", hidden)
                    hidden = redact_sensitive_text(_packed(f"Password:{sign}\nNAME=kazi\nPORT=80", depth))
                    self.assertIn("NAME=kazi", hidden)

    def test_the_field_after_an_empty_one_stays(self):
        for name in ("password", "API_KEY"):
            for sep in (":", "=", ": "):
                for gap in LINE_BREAKS:
                    text = f"{name}{sep}{gap}NAME=kazi{gap}HOME=/srv/app{gap}PORT=80"
                    self._hides(text, text)

    def test_only_a_written_out_break_ends_a_value(self):
        for value in (f"abc({VALUE}\\T{OTHER}", f"<{VALUE}\\N{OTHER}", f"abc({VALUE}\\R{OTHER}", f"abc({VALUE}\\x{OTHER}"):
            for name in ("password", "API_KEY"):
                self._hides(f"{name}={value} ok", f"{name}={HIDDEN} ok")

    def test_a_secret_field_after_an_empty_one_keeps_its_name_however_often_it_is_hidden(self):
        for name in ("password", "API_KEY"):
            for gap in LINE_BREAKS:
                for field, value in (("DB_PASSWORD", VALUE), ("FOO", "sk-" + f"ant-{VALUE}{VALUE}")):
                    hidden = f"{name}={gap}{field}={HIDDEN}{gap}PORT=80"
                    self._hides(f"{name}={gap}{field}={value}{gap}PORT=80", hidden)
                    self._hides(hidden, hidden)

    def test_hiding_twice_changes_nothing_more(self):
        for name in ("password", "api_key", "dbPassword", "A=1\\npassword"):
            for gap in ("", *BREAKS, "\\"):
                for value in (VALUE, f"{VALUE}@example.com", "kim@example.com", f"https://joe:{VALUE}@example.com/x", HIDDEN, "0712 345 678"):
                    for end in ("", "\\nNAME=kazi", '"}'):
                        text = f"{name}={gap}{value}{end}"
                        once = redact_sensitive_text(text)
                        self._hides(once, once)

    def test_while_it_is_written_it_shows_what_the_saved_text_shows(self):
        for line in (
            f"API_KEY={VALUE}", f"password:\\n{VALUE}", f"password:\\r\\n{VALUE}==", "API_KEY=\\nNAME=kazi", f"secret=\\t{VALUE}@example.com",
            f"password=\\n\"{VALUE} {OTHER}\"", f"password\\t= \"{VALUE} {OTHER}\" ok",
        ):
            text = f"Here: {line}\\nPORT=80 and more.\nLast line."
            whole = redact_sensitive_text(text)
            self.assertNotIn(VALUE, whole)
            for pieces in (tuple(text), *((text[:at], text[at:]) for at in range(1, len(text)))):
                steps, final = _stream(pieces)
                for shown in steps:
                    if not whole.startswith(shown):
                        self.fail(f"released {shown!r}, which the whole reply hides: {whole!r}")
                self.assertEqual(final, whole, pieces)

    def test_kazi_reads_the_names_and_the_other_lines_of_a_commands_output(self):
        told = json.loads(_sanitize_tool_result(json.dumps(
            {"stdout": f"API_KEY={VALUE}\nNAME=kazi\nPORT=80\nDB_PASSWORD={OTHER}\nMODE=a b\n", "exit_code": 0})))
        self.assertEqual(told, {
            "stdout": f"API_KEY={HIDDEN}\nNAME=kazi\nPORT=80\nDB_PASSWORD={HIDDEN}\nMODE=a b\n", "exit_code": 0})
