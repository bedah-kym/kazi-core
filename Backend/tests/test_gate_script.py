"""Tests for scripts/gate.py, the fix-round gate (docs/golden-principles/tests-and-evals.md)."""
from __future__ import annotations

import importlib.util
import json
import shutil
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

REPO_ROOT = Path(__file__).resolve().parents[2]


def _load_gate():
    spec = importlib.util.spec_from_file_location("gate_under_test", REPO_ROOT / "scripts" / "gate.py")
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


G = _load_gate()

ORIGINAL = "def bounded():\n    return wait_for(send(), timeout=5)\n"


def _entry(id_="L1", old="timeout=5", new="timeout=None", file="pkg/mod.py", test="pkg.tests.T.test_bound"):
    return {"id": id_, "since": "r1", "rule": "sends are bounded", "test": test,
            "mutation": {"file": file, "old": old, "new": new}}


class GateTests(unittest.TestCase):
    def setUp(self):
        root = Path(tempfile.mkdtemp(prefix="gate-test-"))
        self.addCleanup(shutil.rmtree, root, True)
        self.backend = root / "Backend"
        self.backend.mkdir()
        (self.backend / "pkg").mkdir()
        self.target = self.backend / "pkg" / "mod.py"
        self.target.write_bytes(ORIGINAL.encode("utf-8"))
        self.calls = []

    def real_runner(self, backend, labels, extra=()):
        """A test that passes only while the guarded line is intact, like a real test."""
        self.calls.append(list(labels))
        intact = b"timeout=5" in self.target.read_bytes()
        return ("pass", "Ran 1 test", "") if intact else ("fail", "FAILED", "AssertionError: unbounded")

    def blind_runner(self, backend, labels, extra=()):
        """A test that can never fail: the kind the gate exists to expose."""
        self.calls.append(list(labels))
        return "pass", "Ran 1 test", ""

    def _gate(self, entries, runner, **kwargs):
        logs = []
        failures = G.gate([{"entries": entries}], str(self.backend), suites=False,
                          runner=runner, log=logs.append, **kwargs)
        return failures, logs

    def assert_pristine(self):
        self.assertEqual(self.target.read_bytes(), ORIGINAL.encode("utf-8"))
        self.assertEqual(list(self.backend.rglob("*" + G.BACKUP_SUFFIX)), [])

    def test_a_caught_mutation_passes_and_restores_the_file(self):
        failures, logs = self._gate([_entry()], self.real_runner)
        self.assertEqual(failures, [])
        self.assertIn("[mutation] L1: CAUGHT", logs)
        self.assert_pristine()

    def test_a_surviving_mutation_fails_the_gate(self):
        failures, _ = self._gate([_entry()], self.blind_runner)
        self.assertEqual(failures, ["L1 survived"])
        self.assert_pristine()

    def test_a_missing_anchor_fails_and_leaves_the_file_alone(self):
        failures, _ = self._gate([_entry(old="timeout=7")], self.real_runner)
        self.assertEqual(failures, ["L1 broken anchor: anchor found 0 times in pkg/mod.py"])
        self.assert_pristine()

    def test_an_anchor_found_twice_fails(self):
        self.target.write_bytes((ORIGINAL + "x = 'timeout=5'\n").encode("utf-8"))
        failures, _ = self._gate([_entry()], self.real_runner)
        self.assertEqual(failures, ["L1 broken anchor: anchor found 2 times in pkg/mod.py"])

    def test_a_mutation_that_changes_nothing_fails(self):
        failures, _ = self._gate([_entry(new="timeout=5")], self.real_runner)
        self.assertEqual(failures, ["L1 broken anchor: old and new are the same"])

    def test_an_entry_without_a_mutation_fails(self):
        entry = _entry()
        del entry["mutation"]
        failures, _ = self._gate([entry], self.real_runner)
        self.assertEqual(failures, ["L1 no mutation recorded"])

    def test_a_mutation_that_only_breaks_loading_is_not_caught(self):
        def loader_broken(backend, labels, extra=()):
            intact = b"timeout=5" in self.target.read_bytes()
            return ("pass", "", "") if intact else ("broken", "", "ImportError: cannot import name")

        failures, _ = self._gate([_entry()], loader_broken)
        self.assertEqual(failures, ["L1 broken mutation (an import or syntax error, or no test ran)"])

    def test_a_mutation_that_raises_in_the_code_under_test_is_caught(self):
        def raising(backend, labels, extra=()):
            intact = b"timeout=5" in self.target.read_bytes()
            return ("pass", "", "") if intact else ("error", "", "ERROR: test_bound\nTypeError: bad")

        failures, _ = self._gate([_entry()], raising)
        self.assertEqual(failures, [])

    def test_a_test_run_that_hangs_is_killed_and_reported(self):
        (self.backend / "manage.py").write_text("import time\ntime.sleep(30)\n")
        kind, tail, _ = G.run_tests(str(self.backend), ["pkg.tests"], timeout=0.5)
        self.assertEqual((kind, tail), ("hung", "killed after 0s"))

    def test_a_mutation_whose_test_hangs_fails_the_gate(self):
        def hanging(backend, labels, extra=()):
            intact = b"timeout=5" in self.target.read_bytes()
            return ("pass", "", "") if intact else ("hung", "killed after 900s", "")

        failures, _ = self._gate([_entry()], hanging)
        self.assertEqual(failures, ["L1 hung (the test has an unbounded wait: it must fail, not hang)"])
        self.assert_pristine()

    def test_a_failing_ledger_test_fails_the_gate(self):
        self.target.write_bytes(b"def bounded():\n    return wait_for(send(), timeout=6)\n")
        failures, _ = self._gate([_entry(old="timeout=6", new="timeout=None")], self.real_runner,
                                 mutations=False)
        self.assertEqual(failures, ["ledger tests"])

    def test_an_empty_ledger_checks_nothing_and_fails(self):
        failures, _ = self._gate([], self.real_runner)
        self.assertEqual(failures, ["the selection has no entries, so it checks nothing"])
        self.assertEqual(self.calls, [])

    def test_an_only_filter_naming_an_unknown_entry_fails(self):
        failures, _ = self._gate([_entry()], self.real_runner, only={"L9"})
        self.assertEqual(failures, ["--only names unknown entries: L9"])
        self.assertEqual(self.calls, [])

    def test_a_crlf_file_takes_an_lf_anchor_and_is_restored_byte_for_byte(self):
        crlf = "def bounded():\r\n    x = 1\r\n    return wait_for(send(), timeout=5)\r\n".encode("utf-8")
        self.target.write_bytes(crlf)
        entry = _entry(old="    x = 1\n    return wait_for(send(), timeout=5)",
                       new="    x = 1\n    return wait_for(send(), timeout=None)")
        failures, _ = self._gate([entry], self.real_runner)
        self.assertEqual(failures, [])
        self.assertEqual(self.target.read_bytes(), crlf)

    def test_the_file_is_restored_when_the_test_run_raises(self):
        def exploding(backend, labels, extra=()):
            if b"timeout=None" in self.target.read_bytes():
                raise KeyboardInterrupt
            return "pass", "", ""

        with self.assertRaises(KeyboardInterrupt):
            self._gate([_entry()], exploding)
        self.assert_pristine()

    def test_a_file_left_mutated_by_a_killed_run_is_restored_first(self):
        backup = self.target.with_name(self.target.name + G.BACKUP_SUFFIX)
        backup.write_bytes(ORIGINAL.encode("utf-8"))
        self.target.write_bytes(b"def bounded():\n    return wait_for(send(), timeout=None)\n")
        failures, logs = self._gate([_entry()], self.real_runner)
        self.assertEqual(failures, [])
        self.assertTrue(any(line.startswith("[restore]") for line in logs))
        self.assert_pristine()

    def test_each_mutation_runs_only_its_own_test(self):
        self._gate([_entry(), _entry(id_="L2", test="pkg.tests.T.test_other")], self.real_runner)
        self.assertEqual(self.calls[1:], [["pkg.tests.T.test_bound"], ["pkg.tests.T.test_other"]])

    def test_a_checkout_with_an_env_file_is_refused_before_any_test_runs(self):
        (self.backend.parent / ".env").write_text("DATABASE_URL=postgres://example.invalid/db\n")
        failures, _ = self._gate([_entry()], self.real_runner)
        self.assertEqual(failures, ["env file present"])
        self.assertEqual(self.calls, [])
        self.assert_pristine()

    def test_touching_selects_only_ledgers_whose_files_changed(self):
        ledgers = Path(tempfile.mkdtemp(prefix="gate-ledgers-"))
        self.addCleanup(shutil.rmtree, ledgers, True)
        (ledgers / "a.json").write_text(json.dumps({"entries": [_entry(file="chatbot\\consumers.py")]}))
        (ledgers / "b.json").write_text(json.dumps({"entries": [_entry(file="orchestration/turns.py")]}))
        with patch.object(G, "LEDGER_DIR", ledgers):
            found = G.touching_ledgers("origin/main", changed=["Backend/chatbot/consumers.py", "docs/x.md"])
        self.assertEqual([p.name for p in found], ["a.json"])

    def test_touching_with_no_covering_ledger_passes(self):
        with patch.object(G, "touching_ledgers", return_value=[]):
            self.assertEqual(G.main(["--touching", "origin/main", "--no-lint"]), 0)

    def test_main_without_any_ledger_fails(self):
        self.assertEqual(G.main(["--no-lint"]), 1)


class ParseResultTests(unittest.TestCase):
    def test_a_passing_run(self):
        self.assertEqual(G.parse_result(0, "Ran 3 tests in 0.1s\n\nOK\n"), "pass")

    def test_an_assertion_failure(self):
        out = "FAIL: test_x (a.B.test_x)\nAssertionError: 1 != 2\nRan 1 test in 0.1s\n\nFAILED (failures=1)\n"
        self.assertEqual(G.parse_result(1, out), "fail")

    def test_an_exception_in_the_code_under_test(self):
        out = "ERROR: test_x (a.B.test_x)\nTypeError: bad\nRan 1 test in 0.1s\n\nFAILED (errors=1)\n"
        self.assertEqual(G.parse_result(1, out), "error")

    def test_an_import_failure_is_broken(self):
        out = ("ERROR: x (unittest.loader._FailedTest.x)\nImportError: Failed to import test module: x\n"
               "Ran 1 test in 0.0s\n\nFAILED (errors=1)\n")
        self.assertEqual(G.parse_result(1, out), "broken")

    def test_a_run_with_no_tests_is_broken_not_passing(self):
        self.assertEqual(G.parse_result(0, "Ran 0 tests in 0.000s\n\nNO TESTS RAN\n"), "broken")

    def test_log_noise_mentioning_importerror_mid_line_does_not_break_a_pass(self):
        out = "warning: optional ImportError for intasend\nRan 2 tests in 0.1s\n\nOK\n"
        self.assertEqual(G.parse_result(0, out), "pass")

    def test_log_noise_mentioning_importerror_mid_line_does_not_hide_a_real_failure(self):
        out = ("warning: optional ImportError for intasend\nFAIL: test_x (a.B.test_x)\n"
               "AssertionError: 1 != 2\nRan 1 test in 0.1s\n\nFAILED (failures=1)\n")
        self.assertEqual(G.parse_result(1, out), "fail")


class EnvTests(unittest.TestCase):
    def test_only_allowlisted_variables_reach_the_tests(self):
        fake = {"PATH": "/bin", "ANTHROPIC_API_KEY": "fake-token",  # nosec B105 - test fixture, fake credential
                "DATABASE_URL": "postgres://x", "REDIS_URL": "redis://x",
                "SHELL_EXEC_TOKEN": "fake-token"}  # nosec B105 - test fixture, fake credential
        with patch.dict(G.os.environ, fake, clear=True):
            env = G.test_env()
        self.assertEqual(env["PATH"], "/bin")
        for key in ("ANTHROPIC_API_KEY", "DATABASE_URL", "SHELL_EXEC_TOKEN", "REDIS_URL"):
            self.assertNotIn(key, env)
        self.assertEqual(env["DJANGO_DEBUG"], "true")


if __name__ == "__main__":
    unittest.main()
