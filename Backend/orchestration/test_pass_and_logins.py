"""A password after the name "pass", and a login without its host, are hidden; ordinary words stay readable."""
from __future__ import annotations

import json
import random
import time

from django.test import SimpleTestCase

from orchestration.action_receipts import _sanitize_payload
from orchestration.reply_addresses import hide_secrets
from orchestration.secret_fields import is_secret_field
from orchestration.security_policy import redact_sensitive_text
from orchestration.stream_redaction import StreamRedactor
from orchestration.test_stream_redaction import _stream

HIDDEN = "[REDACTED SECRET]"
VALUE = "Zq7Rk2Vm9Xt4Lp8Wd3"  # made up, like every password here
NAMED = {
    f"pass: {VALUE}": f"pass: {HIDDEN}",
    f"pass:{VALUE}": f"pass:{HIDDEN}",
    "pass: hunter2": f"pass: {HIDDEN}",
    "Pass: blue!sky": f"Pass: {HIDDEN}",
    "pass: 771133": f"pass: {HIDDEN}",
    "pass:letmein": f"pass:{HIDDEN}",
    "pass=letmein": f"pass={HIDDEN}",
    "pass = letmein": f"pass = {HIDDEN}",
    "PASS=letmein": f"PASS={HIDDEN}",
    "DB_PASS = letmein": f"DB_PASS = {HIDDEN}",
    "DB_PASS=1234": f"DB_PASS={HIDDEN}",
    "SMTP_PASS: letmein": f"SMTP_PASS: {HIDDEN}",
    "smtp-pass: letmein": f"smtp-pass: {HIDDEN}",
    "dbPass: letmein": f"dbPass: {HIDDEN}",
    "const dbPass = 'let me in'": f"const dbPass = '{HIDDEN}'",
    '{"pass": "let me in", "a": 1}': '{"pass": "' + HIDDEN + '", "a": 1}',
    '{"db_pass": "letmein"}': '{"db_pass": "' + HIDDEN + '"}',
    'pass: "correct horse battery" ok': f'pass: "{HIDDEN}" ok',
    "**Pass:** hunter2": f"**Pass:** {HIDDEN}",
    "**Pass**: hunter2": f"**Pass**: {HIDDEN}",
    "pass: `hunter2`": f"pass: {HIDDEN}",
    "<pass>letmein</pass>": f"<pass>{HIDDEN}</pass>",
    "mysql --pass hunter2 -e x": f"mysql --pass {HIDDEN} -e x",
    "tool --db-pass 'let me in' -e x": f"tool --db-pass '{HIDDEN}' -e x",
    "user/pass: kim/hunter2": f"user/pass: {HIDDEN}",
    "User: kim, pass: letmein.": f"User: kim, pass: {HIDDEN}.",
    "username: kim\npass: letmein\nhost: db1": f"username: kim\npass: {HIDDEN}\nhost: db1",
    "- **User:** kim\n- **Pass:** letmein": f"- **User:** kim\n- **Pass:** {HIDDEN}",
    "login: kim and pass: letmein": f"login: kim and pass: {HIDDEN}",
    "User: kim, pass: 1234": f"User: kim, pass: {HIDDEN}",
    "wifi login: guest\npass: 48213.": f"wifi login: guest\npass: {HIDDEN}.",
    "router --pass 1234 -v": f"router --pass {HIDDEN} -v",
    "router --admin-pass '1234' -v": f"router --admin-pass '{HIDDEN}' -v",
    "<pass>1234</pass>": f"<pass>{HIDDEN}</pass>",
    "<pass>let me in</pass>": f"<pass>{HIDDEN}</pass>",
    "User: kim, pass: 12-34-56": f"User: kim, pass: {HIDDEN}",
    "USER/PASS: kim/hunter2": f"USER/PASS: {HIDDEN}",
    "PASS: Zq7/Rk2Vm9": f"PASS: {HIDDEN}",
    "SMOKE_PASS=letmein": f"SMOKE_PASS={HIDDEN}",
    'TEST_PASS="correct horse battery"': f'TEST_PASS="{HIDDEN}"',
    "DB_PASS=123": f"DB_PASS={HIDDEN}",
    "DB_PASS=ok": f"DB_PASS={HIDDEN}",
    "smtp_pass: 12345x": f"smtp_pass: {HIDDEN}",
    "DB_PASS=Kx9::Qm2Lp": f"DB_PASS={HIDDEN}",
    "pass: WIFI-Guest-24": f"pass: {HIDDEN}",
}
LOGINS = {
    "The part kazi:hunter2@... is the login": f"The part kazi:{HIDDEN}@... is the login",
    "kazi:letmein@\u2026": f"kazi:{HIDDEN}@\u2026",
    "Use `kazi:letmein@` in it": f"Use `kazi:{HIDDEN}@` in it",
    "kazi:letmein@<host>": f"kazi:{HIDDEN}@<host>",
    "kazi:letmein@localhost": f"kazi:{HIDDEN}@localhost",
    "kazi:letmein@db:5432/app": f"kazi:{HIDDEN}@db:5432/app",
    "kazi:letmein@db/app": f"kazi:{HIDDEN}@db/app",
    "//kazi:letmein@db/app": f"//kazi:{HIDDEN}@db/app",
    "kazi:hunter2@db and go on": f"kazi:{HIDDEN}@db and go on",
    "kazi:hunter2@ and go on": f"kazi:{HIDDEN}@ and go on",
    "portal:hunter2@db:5432/app": f"portal:{HIDDEN}@db:5432/app",
    "sftp:hunter2@localhost": f"sftp:{HIDDEN}@localhost",
    "postgres:p:w:letmein@[::1]:5432": f"postgres:{HIDDEN}@[::1]:5432",
}
# What a doctor, a lawyer, an engineer and somebody in a hurry write.
ORDINARY = (
    "the tests pass: 12", "The tests pass: 12 of 14, and 2 fail.", "pass: 12/14", "pass=12 fail=3", "PASS: 95%", "Pass: 3.5s",
    "pass: yes", '{"pass": 12, "fail": 3}', '{"pass": true}', '{"pass": "12/14"}', "tests_pass: 12", "first_pass = review",
    "low_pass=200 high-pass: 80Hz", "const lowPass = 200", "ffmpeg --two-pass 2 in.mp4", "<pass>12</pass>",
    "Boarding pass: attached", "Ski pass: KSh1,500 for a day, bus pass: $45.50", "Hall pass: 10:30am", "Day pass: 10am-4pm",
    "First pass: review the intro. Second pass: 2026-01-05.", "First pass: KAZI-639 is done", "**First pass:** done",
    "Her vision test was a pass: both eyes are fine.", "Second pass: HbA1c below 7, H1N1 negative.", "pass: A4 paper, gate B12",
    "Boarding pass: ann.mwangi@example.com", "Gate pass: +254712345678", "Mountain pass: https://example.com/a1b2c3",
    "--- PASS: TestParse2 (0.00s)", "PASS: tests/test_login.py::test_a1", "PASS: gcc.dg/pr12345.c", "PASS: test_login_2fa",
    "if x:\n    pass\nelse:\n    y = 1", "The bypass: 12 km. Compass: north123", "passes: 3, passing: abc123",
    "DB_PASS=$DB_PASS and SMTP_PASS=${SMTP_PASS}", "pass = os.environ['DB_PASS']", "pass: none", "User: kim, pass: yes",
    "Login: 09:00, pass: 12", "sox in.wav --low-pass 2000", "ffmpeg --two-pass 2048k", "User: kim, pass: 12/14", "--pass 95%",
    "tests pass: 1200", "pass: 1234", '{"pass": "1234"}', "Email: ann@example.com, pass: Gold",
)
ORDINARY += (
    "Day pass: $45-$60", "Day pass: $25/person", "Bus pass: KSh1,500/month", "Hall pass: 10:30am\u201311:15am", "First pass: 500mg/day",
    "First pass: 2000mg", "Second pass: SARS-CoV-2", "First pass: Smith&Jones", "First pass: agent_loop.py:120", "Second pass: v1.2.3",
    "--- PASS: FuzzParse2 (0.00s)", "pass=12,fail=3", "pass:12,fail:3", "pass: 12,fail: 3", "?pass=12&fail=3", "smoke_pass: 12",
    "e2e-pass: 14/14", "is_pass: yes", "unitTestsPass: 12", "bus-pass: $45", "myLowPass = 200", "isPass = score >= 50",
    "const renderPass = new RenderPass(scene, camera)", "RenderPass::new(&desc)", "Pass::run()", "Status::Pass => Color::Green,", "LOW_PASS=200",
    "TESTS_PASS=12", "PASS: src/A2.swift",
)
NO_LOGIN = (
    '"foo": "workspace:foo@*"', '"patch:react@npm:18.2.0"',
    "mailto:ann@localhost", "Email:ann99@... and cc:bob1234@...", "npm:react@latest", "docker pull postgres:16-alpine3@sha256:ab12",
    "Lunch:noon@Java", "Standup:10:30@zoom", "Meet at 10:30@cafe", "react@npm:18", "git@github.com:org/repo.git",
    "scp kim@web1:/srv/app .", "uses:checkout@v4", "ssh kim@db", "Ann:@kim", "<user>:<password>@db", "kim:$PASS1234@db:5432",
)
EVERY = {**NAMED, **LOGINS}
# Two fields that stand so close that one could be read as the value of the other.
TWO_FIELDS = (
    ("pass:letmein,passphrase: bluesky", ("letmein", "bluesky")), ('{user:"kim",pass:letmein,password:"let me in"}', ("letmein", "me in")),
    ('DB_PASS=abc;DB_PASSWORD="two words"', ("abc", "words")), ("pass:12,password:let9me", ("let9me",)),
    ("pass: password: bluebird7", ("bluebird7",)), ("**Pass:** **Password:** hunter2", ("hunter2",)),
    ("**User/Pass:** **API key:** Ab12Cd34Ef56", ("Ab12Cd34Ef56",)), ("**Pass**: **Password**: hunter2", ("hunter2",)),
    ("tool --pass P1|--password hunter2", ("P1", "hunter2")), ("tool --pass A1,--password hunter2 -v", ("A1", "hunter2")),
    ("tool --db-pass 12;--api-key hunter2", ("hunter2",)),
    ('tool --pass "--password "two words" -v', ("two", "words")), ("tool --db-pass '--api-key 'bluebird' -v", ("bluebird",)),
)
# Every way to write it here, beside every way that was known before, with each sign between them.
BEFORE = (
    "pass: {}", "pass:{}", "pass={}", '"pass": "{}"', "DB_PASS={}", "dbPass: {}", "--pass {}", "--db-pass {}", "--pass '{}'", "<pass>{}</pass>",
    "**Pass:** {}", "**Pass**: {}", "User: kim, pass: {}", "user: kim\npass: {}", "kim:{}@db:5432", "kim:{}@localhost", "kim:{}@...", "kim:{}@db",
)
BESIDE = (
    "password: {}", "password={}", '"password": "{}"', "DB_PASSWORD={}", "--password {}", "--password '{}'", "--api-key {}", "-u kim:{}",
    "--user kim:{}", "Authorization: Bearer {}", "Cookie: sid={}", "-H 'Cookie: sid={}'", "token={}", "api_key={}", "<password>{}</password>",
    "**Password:** {}", "**Password**: {}", "The password is {}", "postgres://kim:{}@db:5432/app", "Bearer {}",
)
BETWEEN = (" ", ",", ", ", ";", "|", "&", "/", "\n", ")", "}", "\"", "`")
FRAMES = ("{}", "Use {} for it.", "first\n{}\nlast", "- {}\n- b", "a, {}, b")


def _packed(text, depth):
    for _ in range(depth):
        text = json.dumps({"stdout": text, "exit_code": 0})
    return text


class PassAndLoginTests(SimpleTestCase):
    def _read(self, text):
        """What is saved and shown, with the addresses hidden and with them shown. Secrets have to be the same in both."""
        return {redact_sensitive_text(text), hide_secrets(text)}

    def _live(self, text, pieces, hide):
        whole = hide(text)
        steps, final = _stream(pieces, hide)
        for shown in steps:
            if not whole.startswith(shown):
                self.fail(f"released {shown!r}, which the whole reply hides: {whole!r}")
        self.assertEqual(final, whole, pieces)

    def _each(self, cases):
        for text, expected in cases.items():
            with self.subTest(text=text):
                self.assertEqual(self._read(text), {expected})

    def test_what_stands_after_the_name_pass_is_hidden(self):
        self._each(NAMED)

    def test_a_login_without_a_full_host_is_hidden(self):
        self._each(LOGINS)

    def test_a_field_beside_it_keeps_its_own_value_hidden(self):
        for text, secrets in TWO_FIELDS:
            for shown in self._read(text):
                for secret in secrets:
                    with self.subTest(text=text, secret=secret):
                        self.assertNotIn(secret, shown)

    def test_no_pair_of_fields_shows_the_secret_of_the_other_one(self):
        """The fields beside it are hidden when they stand alone, so none may be taken for a part of its value."""
        secret = "Qm4Tz8Lk2WpVd6NsYb3Hc"  # nosec B105 (made up)
        shown = []
        for one in BEFORE:
            for value in ("P1", "12", "letmein", VALUE):
                for two in BESIDE:
                    for sign in BETWEEN:
                        pair = one.format(value), two.format(secret)
                        shown += [text for text in (sign.join(pair), sign.join(reversed(pair))) if secret in hide_secrets(text)]
        self.assertEqual(shown, [])

    def test_ordinary_sentences_stay_as_they_are(self):
        for text in (*ORDINARY, *NO_LOGIN):
            with self.subTest(text=text):
                shown = hide_secrets(text)
                self.assertEqual(shown, text)
                self.assertNotIn(HIDDEN, redact_sensitive_text(text))

    def test_it_is_hidden_wherever_it_stands_and_in_packed_output(self):
        for shape in ("pass: @", "pass:@", "pass=@", "DB_PASS = @", "dbPass: @", '"pass": "@"', "--pass @", "kim:@@...", "kim:@@db:5432"):
            for frame in FRAMES:
                for depth in range(3):
                    text = _packed(frame.format(shape.replace("@", VALUE, 1)), depth)
                    with self.subTest(text=text):
                        self.assertIn(VALUE, text)
                        for shown in self._read(text):
                            self.assertNotIn(VALUE, shown)

    def test_while_a_reply_is_written_nothing_shows_that_the_saved_text_hides(self):
        for hide in (redact_sensitive_text, hide_secrets):
            for sample in (*EVERY, *ORDINARY, *NO_LOGIN, *(text for text, _ in TWO_FIELDS)):
                for text in (sample, f"Here it is: {sample} and more.\nSecond line."):
                    with self.subTest(text=text, hide=hide.__name__):
                        self._live(text, tuple(text), hide)
                        for at in range(1, len(text)):
                            self._live(text, (text[:at], text[at:]), hide)

    def test_a_pause_shows_no_part_of_it(self):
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

    def test_random_text_in_random_pieces_matches_the_saved_text(self):
        rng = random.Random(642)  # nosec B311 - deterministic seeded test
        words = (
            "pass", "Pass", "PASS", "DB_PASS", "dbPass", "first_pass", "user: kim", "User", "login", "name", "pass: ", "pass=", "**Pass:** ",
            "--pass ", "<pass>", "</pass>", "kim:", "@db", "@...", "@", "//", ":", "=", ": ", " ", " ", "\n", "\\n", "\t", ",", ", ", "and ",
            '"', "'", "`", "hunter2", "letmein", "12", "95%", "yes", "test_a1", "/", "**", "- ", VALUE, "joe@example.com", "0712 345 678",
        )
        for _ in range(6000):
            text = "".join(rng.choice(words) for _ in range(rng.randrange(1, 16)))
            pieces, rest = [], text
            while rest:
                size = rng.randrange(1, 9)
                pieces.append(rest[:size])
                rest = rest[size:]
            self._live(text, pieces, redact_sensitive_text)

    def test_hiding_twice_changes_nothing_more(self):
        for text in (*EVERY, *ORDINARY, *NO_LOGIN):
            for frame in FRAMES:
                once = redact_sensitive_text(frame.format(text))
                with self.subTest(once=once):
                    self.assertEqual(redact_sensitive_text(once), once)

    def test_an_unpacked_field_is_hidden_by_its_name(self):
        for name, value, secret in (
            ("pass", "let me in", True), ("db_pass", "1234", True), ("dbPass", "letmein", True), ("pass", 771133, True),
            ("pass", 12, False), ("pass", "12/14", False), ("pass", "yes", False), ("first_pass", "yes", False), ("bypass", "abc", False),
            ("visitor_pass", "Ann", False), ("visitor_pass", 45, False), ("smtp_pass", "12-34-56", True),
        ):
            with self.subTest(name=name, value=value):
                self.assertEqual(is_secret_field(name, value), secret)

    def test_a_receipt_keeps_the_count_and_not_the_password(self):
        given = {"config": {"pass": "let me in", "smtp_pass": "letmein"}, "report": {"pass": 12, "fail": 3}}  # nosec B105 (made up)
        kept = {"config": {"pass": HIDDEN, "smtp_pass": HIDDEN}, "report": {"pass": 12, "fail": 3}}  # nosec B105 (a count)
        self.assertEqual(_sanitize_payload(given), kept)

    def test_long_odd_texts_cost_little(self):
        for name, text in {
            "pass in one word": "pass=" * 60_000, "pass names": "a_pass={" * 40_000, "pass words": "pass: a1b2c3d " * 20_000,
            "logins": "a:" * 100_000, "long login": "a:" + "b" * 300_000, "users": "user: k, " * 30_000, "user marks": "user:" + "," * 200_000,
            "counts": "pass: " + "1.1" * 100_000, "ats": "a:bcd@" * 50_000, "starts": "a:," * 100_000,
            "user names": "user:k" + "," * 200_000, "counts in a tag": "<pass>" + "1.1" * 100_000 + "</pass>",
            "test names": "PASS:/" * 50_000, "fields in one word": "pass:1,pass:x," * 20_000,
        }.items():
            with self.subTest(name):
                started = time.process_time()
                redact_sensitive_text(text)
                self.assertLess(time.process_time() - started, 5.0)
