"""A secret is hidden by the name of its field, in the saved text and while it is written (#579)."""
from __future__ import annotations

import json
import random
import re
import time
import tracemalloc

from django.test import SimpleTestCase

from orchestration.security_policy import (
    _ALL_RULES,
    _pattern_finds,
    _PII_EMAIL_RE,
    _PII_PHONE_RE,
    _SECRET_PATTERNS,
    redact_secrets,
    redact_sensitive_text,
)
from orchestration.stream_redaction import StreamRedactor
from orchestration.test_stream_redaction import _stream

HIDDEN = "[REDACTED SECRET]"
VALUE = "Zq7Rk2Vm9Xt4Lp8Wd3"  # made up
QUOTED_KEY = {
    '{"password": "hunter2"}': '{"password": "' + HIDDEN + '"}',
    "{'api_key': 'abc'}": "{'api_key': '" + HIDDEN + "'}",
    '{"password":"hunter2","a":1}': '{"password":"' + HIDDEN + '","a":1}',
    '{"client_secret": "abc", "refresh_token": "ghi"}':
        '{"client_secret": "' + HIDDEN + '", "refresh_token": "' + HIDDEN + '"}',
    '{"password": 771133}': '{"password": ' + HIDDEN + "}",
}
SPACES = {
    '{"password": "correct horse battery", "a": 1}': '{"password": "' + HIDDEN + '", "a": 1}',
    "{'api_key': 'abc def'}": "{'api_key': '" + HIDDEN + "'}",
    'password: "correct horse battery" ok': "password: " + HIDDEN + '" ok',
    r'{"secret": "ab\" cd"}': '{"secret": "' + HIDDEN + '"}',
}
JSON_IN_JSON = {
    r'{"body": "{\"password\": \"hunter2 zebra\"}"}': r'{"body": "{\"password\": \"' + HIDDEN + r'\"}"}',
}
JOINED = {
    'password="abc"def next': "password=" + HIDDEN + " next",
    "password='abc'\"def\" next": "password=" + HIDDEN + " next",
    'password="x",pin=4417zz next': "password=" + HIDDEN + " next",
}
# What main hid and the first version of this change showed.
NEVER_LESS = {
    r'{"stdout": "{\"secret\": \"DB password=\\\"hunter2\\\" host=x\"}", "exit_code": 0}':
        r'{"stdout": "{\"secret\": \"' + HIDDEN + r'\"}", "exit_code": 0}',
    '{"password": "a secret="hunter2"}': '{"password": "' + HIDDEN + HIDDEN,
    '"password": "secret="hunter2': '"password": "' + HIDDEN + HIDDEN,
}
# A written-out tab or line break around and inside the value.
WRITTEN = {
    r'password\t= "abc\nfoo bar" ok': r"password\t= " + HIDDEN + '" ok',
    r'password=\t"abc\nfoo bar" ok': r"password=\t" + HIDDEN + '" ok',
    r'{"o": "password:\t\"a\\nb c\" d"}': r'{"o": "password:\t' + HIDDEN + r'\" d"}',
}
# A quoted value after a flag ends at its own quote; the other kind of quote belongs to it.
FLAGS = {
    "mysql --password \"'Blue42sky\" -e x": f'mysql --password "{HIDDEN}" -e x',
    "mysql --password \"correct'horse battery\" -e x": f'mysql --password "{HIDDEN}" -e x',
    "mysql --password 'correct \"horse\" battery' -e x": f"mysql --password '{HIDDEN}' -e x",
    "curl -u 'kim:correct horse battery' https://a.example": f"curl -u 'kim:{HIDDEN}' https://a.example",
    'curl --user "kim:it\'s mine" -v': f'curl --user "kim:{HIDDEN}" -v',
    r"curl -u 'kim:horse\battery one' -v": f"curl -u 'kim:{HIDDEN}' -v",
    "curl -u 'kim:kim is short' -v": f"curl -u 'kim:{HIDDEN}' -v",
    r"""{"out": "mysql --password \"correct'horse battery\" -e x"}""": r'{"out": "mysql --password \"' + HIDDEN + r'\" -e x"}',
}
# A quote that is escaped inside the value does not end it, also when the command is packed in JSON.
ESCAPED = {
    r'mysql --password "head\"tail42" -e x': f'mysql --password "{HIDDEN}" -e x',
    r'curl -u "kim:head\"tail 42" -v': f'curl -u "kim:{HIDDEN}" -v',
    r'curl --user="kim:\"tail42" -v': f'curl --user="kim:{HIDDEN}" -v',
    r'{"out": "mysql --password \"head\\\"tail42\" -e x"}': r'{"out": "mysql --password \"' + HIDDEN + r'\" -e x"}',
    r'{"out": "curl -u \"kim:head\\\"tail 42\" -v"}': r'{"out": "curl -u \"kim:' + HIDDEN + r'\" -v"}',
    r'{"out": "mysql --password \"head"}': r'{"out": "mysql --password \"' + HIDDEN + '"}',
}
# Without quotes the shell ends the cookie, however the flag is spaced.
COOKIE_FLAGS = {
    "curl -H  Cookie:sid=abc https://a.example -o x": f"curl -H  Cookie:{HIDDEN} https://a.example -o x",
    "curl -H\tCookie:sid=abc https://a.example -o x": f"curl -H\tCookie:{HIDDEN} https://a.example -o x",
    "curl --header   Cookie:sid=abc -v": f"curl --header   Cookie:{HIDDEN} -v",
    "curl -H Cookie:sid=abc https://a.example -o x": f"curl -H Cookie:{HIDDEN} https://a.example -o x",
    'curl -H Cookie:"sid=abc; day=Mon 1 May" -v': f'curl -H Cookie:"{HIDDEN}" -v',
}
NOT_SECRET = (
    'The "password" is a word here.',
    'Set "secret" to anything: it is only a name.',
    '{"passwords": 3, "note": "hunter2"}',
    '{"password":null,"a":1} next',
    "token: 512 of 4096, tokens: 3",
    "DB_PASSWORD=${DB_PASSWORD} and API_TOKEN=$TOKEN",
    'The token="next" part of the page',
    "docker run -u 1000:1000 image",
    "A cookie: sweet and small",
    "The password is wrong, and the password for the router is case-sensitive.",
    "The password is stored in user_password. The token is https://a.example/v2 now",
    "My password was changed on 12 May 2026.",
    "The token is 512-bit long. The password is 12-characters long, the password is sha256 hashed.",
    "The password is base64-encoded, and the api key is on page 12.",
    "Use --password when it asks",
    "Send Authorization: Bearer $TOKEN with it",
    "mysql --password $DB_PASSWORD --token <TOKEN> -u kim:$PASS",
    "rsync -u web:/srv/app . && docker run -u root:root image",
    "docker run --user \"1000:1000\" image && docker run -u 'root:root' image",
    'docker run -u "$USER" image && mysql --password "$DB_PASSWORD" -e x',
    '{"password": "${DB_PASSWORD}", "api_key": "<your key>", "secret": "***"}',
)
# Each holds VALUE.
SHAPES = tuple(shape.replace("@", VALUE) for shape in (
    'password="@ tail9q"', '"password": "@ tail9q"', "'api_key': '@'", "DB_PASSWORD=@", "POSTGRES_PASSWORD: @",
    "OPENAI_API_KEY=@", "AWS_SECRET_ACCESS_KEY=@", "DJANGO_SECRET_KEY=@", "GITHUB_TOKEN=@", "db_password = '@'",
    "dbPassword: @", '"accessToken": "@"', "token=@", "private_key: @", "passphrase: @", "PGPASSWORD=@ psql",
    "password => '@'", "password = f'@'", "Cookie: sid=@; b=2", "Authorization: Basic @", "https://a.example/x?token=@&b=1",
    "https://a.example/x?key=@&b=1", "https://a.example/x?b=1&X-Amz-Signature=@",
    "<password>@</password>", "mysql --password @", "mysql --password '@ tail9q'", "curl -u kim:@ https://a.example",
    "my password is @", "The password for the old blue router is now: `@`", "Our wifi passphrase was **@**",
    "the password for a b c is now @", "the token of a b c d is now: @", "the api key to it is @",
    "my password is: @", "the token was: @", "api key is: `@`",
    "API key: @", "my Private Key = '@'", "**API key:** @", "**Password:** @", "**Password**: `@`",
))
FRAMES = ("{}", "Use {} for it.", "first\n{}\nlast", "a\t{}\tb", "- {}\n- b", "({})", "a, {}, b", "`{}`", "A=1\n{}\nB=2")
EVERY = {**QUOTED_KEY, **SPACES, **JSON_IN_JSON, **JOINED, **NEVER_LESS, **WRITTEN, **FLAGS, **ESCAPED, **COOKIE_FLAGS}


def _packed(text, depth):
    for _ in range(depth):
        text = json.dumps({"stdout": text, "exit_code": 0})
    return text


def _by_patterns_alone(text):
    """What the patterns hide without the field rules: one after the other, each on what the last one left."""
    for pattern in _SECRET_PATTERNS:
        text = pattern.sub(HIDDEN, text)
    return _PII_PHONE_RE.sub("[REDACTED PHONE]", _PII_EMAIL_RE.sub("[REDACTED EMAIL]", text))


class QuotedSecretTests(SimpleTestCase):
    def _saved(self, cases):
        for text, hidden in cases.items():
            with self.subTest(text=text):
                self.assertEqual(redact_sensitive_text(text), hidden)

    def test_the_value_of_a_quoted_key_is_hidden_and_the_rest_stays(self):
        self._saved(QUOTED_KEY)

    def test_a_quoted_value_with_spaces_is_hidden_whole(self):
        self._saved(SPACES)

    def test_a_quoted_value_after_a_flag_is_hidden_up_to_its_own_quote(self):
        self._saved(FLAGS)

    def test_an_escaped_quote_does_not_end_a_quoted_value_after_a_flag(self):
        self._saved(ESCAPED)

    def test_a_cookie_after_a_flag_ends_with_its_word_however_it_is_spaced(self):
        self._saved(COOKIE_FLAGS)

    def test_a_command_with_a_cookie_is_written_as_it_is_saved(self):
        for text in COOKIE_FLAGS:
            with self.subTest(text=text):
                self._assert_live(text, tuple(text))
                self._assert_live(f"Run {text}\nthen wait.", tuple(f"Run {text}\nthen wait."))

    def test_json_inside_json_is_hidden_whole(self):
        self._saved(JSON_IN_JSON)

    def test_text_joined_to_a_quoted_value_is_hidden_with_it(self):
        self._saved(JOINED)

    def test_a_quote_that_never_closes_hides_its_line_and_no_more(self):
        self._saved({
            'password="abc def\nnext': "password=" + HIDDEN + "\nnext",
            r'{"out": "password=\"abc def\nnext"}': r'{"out": "password=' + HIDDEN + r'\nnext"}',
        })

    def test_a_word_that_is_no_secret_stays(self):
        self._saved({text: text for text in NOT_SECRET})

    def test_a_value_with_written_out_breaks_is_hidden_whole(self):
        self._saved(WRITTEN)

    def test_a_value_that_only_starts_like_a_variable_is_hidden(self):
        for value in ("$2b$12$abcdefgh", "<abc", "[abc", "{abc", "none-of-it", "abc(123", "\u043f\u0430\u0440\u043e\u043b\u044c"):
            self._saved({f'{{"password": "{value}"}}': f'{{"password": "{HIDDEN}"}}'})

    def test_redacting_twice_changes_nothing_more(self):
        for text in (*EVERY, *SHAPES, *NOT_SECRET, "mysql --password hunter2X -e x", "curl -u kim:pw1 -v"):
            for frame in FRAMES:
                once = redact_sensitive_text(frame.format(text) if "{}" != frame else text)
                with self.subTest(once=once):
                    self.assertEqual(redact_sensitive_text(once), once)

    def test_a_plain_phrase_is_hidden_by_what_stands_around_it(self):
        phrase = "mycatislazy_2026"
        for text in (
            f"password={phrase}", f"ROUTER_PASSWORD: {phrase}", f'{{"password": "{phrase}"}}', f"login --password {phrase} now",
            f"curl -u admin:{phrase} http://192.0.2.1/", f"My password is {phrase}.", f"**Password:** {phrase}",
            "password=my cat is lazy".replace("=", '="') + '"',
        ):
            with self.subTest(text=text):
                self.assertNotIn("lazy", redact_sensitive_text(text))
        self.assertEqual(redact_sensitive_text(f"Open {phrase}.txt"), f"Open {phrase}.txt")

    def test_the_nearest_value_in_a_sentence_is_hidden(self):
        self._saved({
            "The password for wifi is Blue42sky and it works": f"The password for wifi is {HIDDEN} and it works",
            "The password for wifi is Blue42sky and was changed": f"The password for wifi is {HIDDEN} and was changed",
        })
        self.assertNotIn("Blue42sky", redact_sensitive_text("The password for wifi is Blue42sky and was Red99fox."))

    def test_words_after_a_key_in_a_header_stay(self):
        self._saved({
            f"Authorization: Bearer {VALUE} is the header": f"Authorization: {HIDDEN} is the header",
            f"Authorization: Basic {VALUE} is the header": f"Authorization: {HIDDEN} is the header",
        })

    def test_what_follows_a_cookie_in_a_command_stays(self):
        self._saved({
            "curl -H Cookie:sid=abc https://a.example -o x && rm -rf data":
                f"curl -H Cookie:{HIDDEN} https://a.example -o x && rm -rf data",
            "curl -H 'Cookie: sid=abc; theme=dark' https://a.example": f"curl -H 'Cookie: {HIDDEN}' https://a.example",
            "curl -H 'Cookie: day=Mon 1 May; sid=abc' https://a.example": f"curl -H 'Cookie: {HIDDEN}' https://a.example",
            "curl --header=Cookie:sid=abc -v": f"curl --header=Cookie:{HIDDEN} -v",
            "> Cookie: day=Mon 1 May; sid=abc\nnext": f"> Cookie: {HIDDEN}\nnext",
            "curl -H Cookie:sid=abc; rm -rf data": f"curl -H Cookie:{HIDDEN}; rm -rf data",
        })

    def test_every_common_shape_is_hidden_wherever_it_stands(self):
        for shape in SHAPES:
            for frame in FRAMES:
                for depth in range(4):
                    text = _packed(frame.format(shape), depth)
                    with self.subTest(text=text):
                        self.assertIn(VALUE, text)
                        hidden = redact_sensitive_text(text)
                        self.assertNotIn(VALUE, hidden)
                        self.assertNotIn("tail9q", hidden)

    def test_the_second_line_of_packed_output_is_hidden(self):
        for line in (f"password={VALUE}", f"API_KEY={VALUE}", "sk-" + f"ant-{VALUE}{VALUE}", f"Bearer {VALUE}"):
            with self.subTest(line=line):
                self.assertNotIn(VALUE, redact_sensitive_text(_packed(f"A=1\n{line}", 1)))

    def test_what_was_hidden_before_stays_hidden(self):
        self._saved(NEVER_LESS)

    def test_a_secret_that_only_a_replaced_one_reveals_stays_hidden(self):
        text = "AI" + "za" + "Ab1Cd2Ef3Gh4Ij5Kl6Mn7Op8Qr9St0Uv1Wx" + "password=hunter2"
        self.assertNotIn("hunter2", _by_patterns_alone(text))
        self.assertNotIn("hunter2", redact_sensitive_text(text))

    def test_random_text_never_shows_what_the_patterns_alone_hide(self):
        rng = random.Random(579)  # nosec B311 - deterministic seeded test
        words = (
            "password", "Secret", "pwd", "api_key", "DB_PASSWORD", "token", "--password", "-u a:", "Cookie:",
            "Authorization: Basic ", "bearer ", '"', '"', '"', "'", '\\"', '\\"', '\\\\\\"', "\\", "\\n", "\\n",
            ":", "=", "=", ": ", "=>", " ", " ", "\t", "\n", ",", "{", "}", "<password>", "0712 345 678",
            "joe@example.com", "https://u:", "@h.example/", "AI" + "za" + "Ab1Cd2Ef3Gh4Ij5Kl6Mn7Op8Qr9St0Uv1Wx",
        )
        for _ in range(8000):
            parts = [
                f"w{index}x{rng.randrange(10, 99)}y" if rng.random() < .35 else rng.choice(words)
                for index in range(rng.randrange(2, 22))
            ]
            text = "".join(parts)
            before, after = _by_patterns_alone(text), redact_sensitive_text(text)
            for mark in re.findall(r"w\d+x\d\dy", text):
                for at in range(len(mark) - 3):
                    if mark[at:at + 4] in after and mark[at:at + 4] not in before:
                        self.fail(f"{text!r} shows {mark!r}: {after!r}")

    def test_the_memory_grows_with_what_is_found_and_not_with_the_text(self):
        text = "password=hunter2 " + "word " * 200_000
        tracemalloc.start()
        self.addCleanup(tracemalloc.stop)
        self.assertEqual(len(list(_pattern_finds(text, _ALL_RULES))), 1)
        self.assertLess(tracemalloc.get_traced_memory()[1], 6 * len(text))  # two copies of the text; a map of it took 80

    def test_a_find_that_cuts_a_label_keeps_its_place_in_the_text(self):
        rules = [(re.compile("b+"), "<LAB>"), (re.compile("a<L"), "[one two]"), (re.compile(r"two\]AB"), "#"), (re.compile(">c"), "!")]
        self.assertEqual(list(_pattern_finds("..abbbbc..", rules)), [(3, 7, "<LAB>"), (2, 7, "[one two]"), (2, 7, "#"), (3, 8, "!")])

    def test_secrets_only_keeps_the_people(self):
        text = f"password={VALUE} for joe@example.com, 0712 345 678"
        self.assertEqual(redact_secrets(text), f"password={HIDDEN} for joe@example.com, 0712 345 678")

    def _assert_live(self, text, pieces):
        whole = redact_sensitive_text(text)
        steps, final = _stream(pieces)
        for shown in steps:
            if not whole.startswith(shown):
                self.fail(f"released {shown!r}, which the whole reply hides: {whole!r}")
        self.assertEqual(final, whole, pieces)

    def test_while_a_reply_is_written_nothing_shows_that_the_saved_text_hides(self):
        for sample in (*EVERY, 'password="abc def', *NOT_SECRET, *SHAPES):
            for text in (sample, f"Here it is: {sample} and more.\nSecond line."):
                with self.subTest(text=text):
                    self._assert_live(text, tuple(text))
                    for at in range(1, len(text)):
                        self._assert_live(text, (text[:at], text[at:]))

    def test_every_way_to_say_it_is_held_until_the_value_is_complete(self):
        for name in ("password", "passcode", "pwd", "api key", "token"):
            for place in ("", " for wifi", " for the old blue router"):
                for verb in (" is", " was", " is now"):
                    for end in (" ", ": ", ":\t", ": **", " `"):
                        text = f"My {name}{place}{verb}{end}Blue42sky and it works"
                        with self.subTest(text=text):
                            self.assertNotIn("Blue42sky", redact_sensitive_text(text))
                            self._assert_live(text, tuple(text))

    def test_a_pause_shows_no_part_of_a_quoted_secret(self):
        for sample in (*EVERY, *SHAPES):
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

    def test_a_plain_word_after_a_name_is_held_at_a_pause(self):
        for name in ("password: ", "**Password:** "):
            text = f"Use {name}horse.battery for it."
            whole = redact_sensitive_text(text)
            self.assertNotIn("battery", whole)
            redactor = StreamRedactor()
            redactor.feed(f"Use {name}horse.")
            first = redactor.pause()
            redactor.feed("battery for it.")
            with self.subTest(name=name):
                self.assertEqual(first + redactor.take() + redactor.finish(), whole)

    def test_random_quoted_text_in_random_pieces_matches_the_saved_text(self):
        rng = random.Random(577)  # nosec B311 - deterministic seeded test
        words = (
            "password is ", "token for ", "api key ", "API key: ", "secret key is ", " and was ", " to it", " is ", " is: ", "token was: ", " now", "Password:** ", "a1b2c3d4",
            "password", "Secret", "pwd", "api_key", "access_token", "DB_PASSWORD", "dbPassword", "token", "word", "abc", "x",
            VALUE, VALUE, "Cookie: a=", "Authorization: Basic ", "Authorization: Bearer ", "--password ", "--db-token ", "-u a:", "--user ",
            "<password>", "</password>", "?token=", '"', '"', '"', "'", "'", '\\"', "\\'", "\\", "\\\\", "\\n", "\\t",
            ":", ":", "=", ": ", "=>", " ", " ", "\t", "\n", ",", "{", "}", "0712 345 678", "joe@example.com", "bearer ",
        )
        for _ in range(8000):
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
        self.assertEqual(redactor.take(), f'password: {HIDDEN}" for it, please.\nThen go on ')

    def test_long_odd_texts_cost_little(self):
        for name, text in {
            "never closed": 'password="' + "a b " * 100_000,
            "many keys": 'password="a ' * 40_000,
            "mixed quotes": "password='\"a " * 40_000,
            "escaped quotes": 'password\\": \\"a b ' * 25_000,
            "backslashes": "password=" + "\\" * 400_000,
            "backslashes in quotes": 'password="' + "\\" * 80_000,
            "backslashes after an escaped quote": 'password=\\"' + "\\" * 50_000,
            "backslashes after the key": "password" + "\\" * 100_000,
            "written line breaks": 'password=\\"' + "\\n" * 200_000,
            "flags": "--a-" * 100_000,
            "one long flag": "--" + "a-" * 200_000,
            "tags": "<password>" * 40_000,
            "cookies": "cookie: a=" * 40_000,
            "cookies without a value": "cookie:" * 50_000,
            "tokens in one word": "token=" * 60_000,
            "variables in one word": "password=$_" * 40_000,
            "prefixed variables in one word": "a_password={" * 40_000,
            "links in one word": "?key=" * 80_000,
            "users in one word": ".-u" * 120_000,
            "sentences": "password for a b c d " * 20_000,
            "bold names": "password:**" * 40_000,
        }.items():
            with self.subTest(name):
                started = time.process_time()
                redact_sensitive_text(text)
                self.assertLess(time.process_time() - started, 5.0)

    def test_a_long_word_full_of_names_costs_little_while_it_is_written(self):
        for name in ("token=", "password=", "password:**", ".-u"):
            with self.subTest(name=name):
                redactor = StreamRedactor()
                redactor.feed(name * 25_000 + " and ")
                started = time.process_time()
                redactor.take()
                self.assertLess(time.process_time() - started, 5.0)

    def test_a_long_open_line_costs_little_while_it_is_written(self):
        for text in ('password="' + "a b " * 5_000, "password='a " * 1_500, "--a-password x " * 1_500):
            with self.subTest(text=text[:14]):
                redactor = StreamRedactor()
                shown, started = "", time.process_time()
                for at in range(0, len(text), 48):
                    redactor.feed(text[at:at + 48])
                    shown += redactor.take()
                self.assertLess(time.process_time() - started, 5.0)
                self.assertEqual(shown + redactor.finish(), redact_sensitive_text(text))
