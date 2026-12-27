"""Tests for scripts/gate.py, the fix-round gate (docs/golden-principles/tests-and-evals.md)."""
from __future__ import annotations

import importlib.util
import json
import shutil
import subprocess  # nosec B404 - list argv only, no shell
import sys
import tempfile
import time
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


_DEFAULT = object()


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

    def test_a_hung_run_also_stops_the_workers_it_started(self):
        beat = self.backend / "beat.txt"
        worker = "import time\nwhile True:\n    open(r'%s', 'a').write('x')\n    time.sleep(0.05)\n" % beat
        (self.backend / "worker.py").write_text(worker)
        (self.backend / "manage.py").write_text(
            "import subprocess, sys, time\n"
            "subprocess.Popen([sys.executable, 'worker.py'], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)\n"
            "time.sleep(30)\n")
        kind, _, _ = G.run_tests(str(self.backend), ["pkg.tests"], timeout=3)
        self.assertEqual(kind, "hung")
        self.assertTrue(beat.exists(), "the worker never started, so this proves nothing")
        size = beat.stat().st_size
        time.sleep(0.5)  # the worker beats every 0.05s; half a second of silence means it is gone
        self.assertEqual(beat.stat().st_size, size, "a test worker outlived the hung run")

    def _two_walls(self):
        """A behaviour held by two guards: the test fails only when both are gone."""
        other = self.backend / "pkg" / "wall.py"
        other.write_bytes(b"GUARD_B = True\n")
        self.target.write_bytes(ORIGINAL.encode("utf-8") + b"GUARD_A = True\n")
        pristine = {self.target: self.target.read_bytes(), other: other.read_bytes()}

        def runner(backend, labels, extra=()):
            a = b"GUARD_A = True" in self.target.read_bytes()
            b = b"GUARD_B = True" in other.read_bytes()
            return ("pass", "", "") if (a or b) else ("fail", "", "AssertionError")

        wall_a = {"file": "pkg/mod.py", "old": "GUARD_A = True", "new": "GUARD_A = False"}
        wall_b = {"file": "pkg/wall.py", "old": "GUARD_B = True", "new": "GUARD_B = False"}
        return runner, wall_a, wall_b, pristine

    def assert_files(self, pristine):
        for path, raw in pristine.items():
            self.assertEqual(path.read_bytes(), raw, path)
        self.assertEqual(list(self.backend.rglob("*" + G.BACKUP_SUFFIX)), [])

    def test_one_wall_of_two_survives_but_both_together_are_caught(self):
        runner, wall_a, wall_b, pristine = self._two_walls()
        failures, _ = self._gate([_entry("L1"), dict(_entry("L2"), mutation=wall_a)], runner)
        self.assertEqual(failures, ["L1 survived", "L2 survived"])
        failures, logs = self._gate([dict(_entry("L3"), mutation=[wall_a, wall_b])], runner)
        self.assertEqual(failures, [])
        self.assertIn("[mutation] L3: CAUGHT", logs)
        self.assert_files(pristine)

    def test_two_sites_in_one_file_restore_the_pristine_file(self):
        self.target.write_bytes(b"GUARD_A = True\nGUARD_B = True\n")
        pristine = self.target.read_bytes()

        backups = []

        def runner(backend, labels, extra=()):
            text = self.target.read_bytes()
            backup = self.target.with_name(self.target.name + G.BACKUP_SUFFIX)
            if backup.exists():
                backups.append(backup.read_bytes())
            both_gone = b"GUARD_A = True" not in text and b"GUARD_B = True" not in text
            return ("fail", "", "AssertionError") if both_gone else ("pass", "", "")

        sites = [{"file": "pkg/mod.py", "old": "GUARD_A = True", "new": "GUARD_A = False"},
                 {"file": "pkg/mod.py", "old": "GUARD_B = True", "new": "GUARD_B = False"}]
        failures, _ = self._gate([dict(_entry("L1"), mutation=sites)], runner)
        self.assertEqual(failures, [])
        # A killed run restores from the backup, so mid-run it must hold the pristine file.
        self.assertEqual(backups, [pristine])
        self.assert_files({self.target: pristine})

    def test_a_bad_second_anchor_undoes_the_first_site(self):
        runner, wall_a, _, pristine = self._two_walls()
        bad = {"file": "pkg/wall.py", "old": "NOT THERE", "new": "x"}
        failures, _ = self._gate([dict(_entry("L1"), mutation=[wall_a, bad])], runner)
        self.assertEqual(failures, ["L1 broken anchor: anchor found 0 times in pkg/wall.py"])
        self.assert_files(pristine)

    def test_every_site_counts_as_a_ledger_file(self):
        _, wall_a, wall_b, _ = self._two_walls()
        ledger = {"entries": [dict(_entry("L1"), mutation=[wall_a, wall_b])]}
        # Mutation sites, plus every module the entry's test label could live in.
        self.assertEqual(G.ledger_files(ledger), {
            "pkg/mod.py", "pkg/wall.py",
            "pkg.py", "pkg/tests.py", "pkg/tests/T.py", "pkg/tests/T/test_bound.py",
            "pkg/__init__.py", "pkg/tests/__init__.py", "pkg/tests/T/__init__.py",
            "pkg/tests/T/test_bound/__init__.py",
        })

    def test_a_mutation_that_cannot_be_written_is_undone_and_reported(self):
        real_write = Path.write_bytes

        def failing_once(path, data):
            if path == self.target and b"timeout=None" in data:
                raise OSError("disk full")
            return real_write(path, data)

        with patch.object(Path, "write_bytes", failing_once):
            failures, _ = self._gate([_entry()], self.real_runner)
        self.assertEqual(failures, ["L1 could not write the mutation: disk full"])
        self.assert_pristine()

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

    def test_a_script_left_mutated_outside_backend_is_restored_first(self):
        # Ledgers mutate ../scripts files too; a killed run must not leave one mutated.
        scripts = self.backend.parent / "scripts"
        scripts.mkdir()
        tool = scripts / "tool.py"
        tool.write_text("mutated\n")
        (scripts / ("tool.py" + G.BACKUP_SUFFIX)).write_text("pristine\n")
        failures, logs = self._gate([_entry()], self.real_runner)
        self.assertEqual(failures, [])
        self.assertEqual(tool.read_text(), "pristine\n")
        self.assertEqual(list(self.backend.parent.rglob("*" + G.BACKUP_SUFFIX)), [])
        self.assertIn(f"[restore] {tool} was left mutated by an interrupted gate run; restored", logs)

    def test_a_mutation_outside_the_checkout_is_refused(self):
        failures, _ = self._gate([_entry(file="../../outside.py")], self.real_runner)
        self.assertEqual(failures, ["L1 broken anchor: ../../outside.py is outside the checkout"])
        self.assertEqual(self.calls, [["pkg.tests.T.test_bound"]])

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

    def test_touching_selects_a_ledger_whose_test_module_changed(self):
        ledgers = Path(tempfile.mkdtemp(prefix="gate-ledgers-"))
        self.addCleanup(shutil.rmtree, ledgers, True)
        (ledgers / "a.json").write_text(json.dumps({"entries": [
            _entry(file="chatbot/consumers.py", test="chatbot.test_frames.FrameTests.test_typed")]}))
        with patch.object(G, "LEDGER_DIR", ledgers):
            found = G.touching_ledgers("origin/main", changed=["Backend/chatbot/test_frames.py"])
        self.assertEqual([p.name for p in found], ["a.json"])

    def test_touching_selects_a_ledger_whose_test_package_init_changed(self):
        ledgers = Path(tempfile.mkdtemp(prefix="gate-ledgers-"))
        self.addCleanup(shutil.rmtree, ledgers, True)
        (ledgers / "a.json").write_text(json.dumps({"entries": [
            _entry(file="chatbot/consumers.py", test="chatbot.tests.FrameTests.test_typed")]}))
        with patch.object(G, "LEDGER_DIR", ledgers):
            found = G.touching_ledgers("origin/main", changed=["Backend/chatbot/tests/__init__.py"])
        self.assertEqual([p.name for p in found], ["a.json"])

    def _frozen(self, base, now):
        ledgers = Path(tempfile.mkdtemp(prefix="gate-ledgers-"))
        self.addCleanup(shutil.rmtree, ledgers, True)
        for name, data in now.items():
            (ledgers / name).write_text(json.dumps(data))
        with patch.object(G, "LEDGER_DIR", ledgers):
            return G.frozen_failures(base)

    def test_a_merged_ledger_that_is_unchanged_holds(self):
        base = {"328-a.json": {"entries": [_entry()]}}
        now = {"328-a.json": {"entries": [_entry(), _entry(id_="L2")]}}
        self.assertEqual(self._frozen(base, now), [])

    def test_a_deleted_or_renamed_merged_ledger_fails(self):
        base = {"328-a.json": {"entries": [_entry()]}}
        self.assertEqual(self._frozen(base, {"328-b.json": {"entries": [_entry()]}}),
                         ["328-a.json is gone (a merged ledger is never deleted or renamed)"])

    def test_a_merged_ledger_that_drops_an_entry_fails(self):
        base = {"328-a.json": {"entries": [_entry(), _entry(id_="L2")]}}
        self.assertEqual(self._frozen(base, {"328-a.json": {"entries": [_entry()]}}),
                         ["328-a.json L2 was removed"])

    def test_a_merged_entry_whose_rule_or_test_changed_fails(self):
        base = {"328-a.json": {"entries": [_entry(), _entry(id_="L2")]}}
        weaker = dict(_entry(), rule="sends are mostly bounded")
        other = _entry(id_="L2", test="pkg.tests.T.test_other")
        self.assertEqual(self._frozen(base, {"328-a.json": {"entries": [weaker, other]}}),
                         ["328-a.json L1 rule changed", "328-a.json L2 test changed"])

    def test_touching_fails_on_a_frozen_ledger_change_even_with_nothing_to_run(self):
        base = {"328-a.json": {"entries": [_entry()]}}
        empty = Path(tempfile.mkdtemp(prefix="gate-empty-"))
        self.addCleanup(shutil.rmtree, empty, True)
        with (
            patch.object(G, "touching_ledgers", return_value=[]),
            patch.object(G, "base_ledgers", return_value=base),
            patch.object(G, "LEDGER_DIR", empty),
        ):
            self.assertEqual(G.main(["--touching", "origin/main", "--no-lint"]), 1)

    def test_touching_with_no_covering_ledger_passes(self):
        # Its own empty ledger dir: the repo's real ledgers (a retired entry, say) are not this test's input.
        empty = Path(tempfile.mkdtemp(prefix="gate-empty-"))
        self.addCleanup(shutil.rmtree, empty, True)
        with (
            patch.object(G, "touching_ledgers", return_value=[]),
            patch.object(G, "base_ledgers", return_value={}),
            patch.object(G, "LEDGER_DIR", empty),
        ):
            self.assertEqual(G.main(["--touching", "origin/main", "--no-lint"]), 0)

    def test_main_without_any_ledger_fails(self):
        self.assertEqual(G.main(["--no-lint"]), 1)

    # --- shards: CI checks the mutations in N jobs side by side --------------------------------

    def _mutated_runs(self):
        """The test label of every run made while the guarded line was mutated."""
        mutated = []

        def runner(backend, labels, extra=()):
            intact = b"timeout=5" in self.target.read_bytes()
            self.calls.append((list(labels), intact, tuple(extra)))
            if not intact:
                mutated.extend(labels)
            return ("pass", "Ran 1 test", "") if intact else ("fail", "FAILED", "AssertionError")
        return runner, mutated

    def test_the_shards_check_every_mutation_exactly_once_between_them(self):
        entries = [_entry(id_=f"L{k}", test=f"pkg.tests.T.test_{k}") for k in range(1, 6)]
        per_shard = []
        for i in (1, 2, 3):
            runner, mutated = self._mutated_runs()
            failures, logs = self._gate(entries, runner, shard=(i, 3))
            self.assertEqual(failures, [])
            per_shard.append(mutated)
        self.assertEqual(per_shard, [
            ["pkg.tests.T.test_1", "pkg.tests.T.test_4"],
            ["pkg.tests.T.test_2", "pkg.tests.T.test_5"],
            ["pkg.tests.T.test_3"],
        ])
        self.assertIn("[shard] 3/3: 1 of 5 mutations", logs)
        self.assert_pristine()

    def test_only_the_first_shard_runs_the_ledger_tests_and_suites(self):
        entries = [_entry(id_="L1", test="pkg.tests.T.test_1"), _entry(id_="L2", test="pkg.tests.T.test_2")]
        ledgers = [{"entries": entries, "suites": ["pkg.tests"]}]
        runs = {}
        for i in (1, 2):
            self.calls = []
            runner, _ = self._mutated_runs()
            failures = G.gate(ledgers, str(self.backend), shard=(i, 2), runner=runner, log=lambda line: None)
            self.assertEqual(failures, [])
            runs[i] = [(labels, extra) for labels, intact, extra in self.calls if intact]
        self.assertEqual(runs[1], [
            (["pkg.tests.T.test_1", "pkg.tests.T.test_2"], ()),
            (["pkg.tests"], ("--parallel", "2")),
        ])
        self.assertEqual(runs[2], [])

    def test_a_shard_left_with_no_mutation_passes_and_says_so(self):
        runner, mutated = self._mutated_runs()
        failures, logs = self._gate([_entry()], runner, shard=(2, 2))
        self.assertEqual((failures, mutated), ([], []))
        self.assertIn("[shard] 2/2: 0 of 1 mutations", logs)

    def test_a_surviving_mutation_fails_only_the_shard_that_checks_it(self):
        entries = [_entry(id_="L1"), _entry(id_="L2")]
        self.assertEqual(self._gate(entries, self.blind_runner, shard=(1, 2))[0], ["L1 survived"])
        self.assertEqual(self._gate(entries, self.blind_runner, shard=(2, 2))[0], ["L2 survived"])

    def test_a_malformed_shard_is_refused(self):
        for value in ("0/4", "5/4", "2", "a/b", "1/0", "-1/4"):
            with self.subTest(value=value), patch("sys.stderr"):
                with self.assertRaises(SystemExit) as raised:
                    G.main(["--shard", value, "--no-lint"])
                self.assertEqual(raised.exception.code, 2)
        self.assertEqual(G.parse_shard("2/4"), (2, 4))

    def test_main_passes_the_shard_to_the_gate(self):
        ledger = self.backend.parent / "l.json"
        ledger.write_text(json.dumps({"entries": [_entry()]}), encoding="utf-8")
        with patch.object(G, "gate", return_value=[]) as gate:
            self.assertEqual(G.main([str(ledger), "--shard", "3/4", "--no-lint"]), 0)
        self.assertEqual(gate.call_args.kwargs["shard"], (3, 4))

    def test_a_sharded_result_line_says_it_is_not_a_full_run(self):
        # Gate output is pasted as round evidence: a partial run must not read like a full one.
        ledger = self.backend.parent / "l.json"
        ledger.write_text(json.dumps({"entries": [_entry()]}), encoding="utf-8")
        lines = {}
        for args in ([], ["--shard", "2/4"]):
            printed = []

            def capture(*parts, **_):
                printed.append(" ".join(str(part) for part in parts))
            with patch.object(G, "gate", return_value=[]), patch("builtins.print", capture):
                self.assertEqual(G.main([str(ledger), "--no-lint", *args]), 0)
            lines[bool(args)] = [line for line in printed if str(line).startswith("GATE:")]
        self.assertEqual(lines[False], ["GATE: PASS"])
        self.assertEqual(lines[True], ["GATE: PASS (shard 2/4 only: not a full run)"])

    def test_an_early_result_line_of_a_sharded_run_names_its_shard_too(self):
        empty = Path(tempfile.mkdtemp(prefix="gate-empty-"))
        self.addCleanup(shutil.rmtree, empty, True)
        printed = []

        def capture(*parts, **_):
            printed.append(" ".join(str(part) for part in parts))
        with (
            patch.object(G, "touching_ledgers", return_value=[]),
            patch.object(G, "base_ledgers", return_value={}),
            patch.object(G, "LEDGER_DIR", empty),
            patch("builtins.print", capture),
        ):
            self.assertEqual(G.main(["--touching", "origin/main", "--shard", "2/4", "--no-lint"]), 0)
            self.assertEqual(G.main(["--shard", "2/4", "--no-lint"]), 1)
        self.assertEqual(printed, [
            "GATE: PASS -> no ledger covers the files this branch changes (shard 2/4 only: not a full run)",
            "GATE: FAIL -> no ledger given (shard 2/4 only: not a full run)",
        ])

    # --- retired entries: a behaviour removed on purpose, with the maintainer's OK ---------------

    RETIRED = {"pr": 340, "ok": "Bedan, 2026-12-04: \"Add a retired marker\""}

    def _retired(self, id_="L2", retired=_DEFAULT, **kwargs):
        # Its anchor is gone, as when the code it guarded was removed: run, it would fail the gate.
        entry = _entry(id_=id_, old="code that was removed", test="pkg.tests.T.test_retired", **kwargs)
        entry["retired"] = dict(self.RETIRED) if retired is _DEFAULT else retired
        return entry

    def test_a_retired_entry_is_neither_tested_nor_mutated(self):
        failures, logs = self._gate([_entry(), self._retired()], self.real_runner)
        self.assertEqual(failures, [])
        self.assertNotIn("pkg.tests.T.test_retired", [label for call in self.calls for label in call])
        self.assertIn("[retired] L2 (PR 340): Bedan, 2026-12-04: \"Add a retired marker\"", logs)
        self.assert_pristine()

    def test_a_retirement_without_its_pr_and_quoted_ok_fails(self):
        for retired in ({"pr": 340, "ok": ""}, {"pr": 340}, {"ok": "yes"}, {"pr": "340", "ok": "yes"}, True, None, False):
            with self.subTest(retired=retired):
                self.calls = []
                failures, _ = self._gate([_entry(), self._retired(retired=retired)], self.real_runner)
                self.assertEqual(failures, [
                    "L2 retired without its PR number and the maintainer's quoted OK"])
                self.assertEqual(self.calls, [])

    def test_a_ledger_whose_entries_are_all_retired_runs_nothing_and_passes(self):
        failures, logs = self._gate([self._retired()], self.real_runner)
        self.assertEqual(failures, [])
        self.assertEqual(self.calls, [])
        self.assertIn("[ledger] every selected entry is retired: no ledger test or mutation to run", logs)

    def test_an_only_filter_naming_a_retired_entry_fails(self):
        failures, _ = self._gate([_entry(), self._retired()], self.real_runner, only={"L2"})
        self.assertEqual(failures, ["--only names retired entries: L2"])
        self.assertEqual(self.calls, [])

    def test_a_retired_entry_does_not_make_its_ledger_touch_a_file(self):
        ledgers = Path(tempfile.mkdtemp(prefix="gate-ledgers-"))
        self.addCleanup(shutil.rmtree, ledgers, True)
        (ledgers / "a.json").write_text(json.dumps({"entries": [
            _entry(file="orchestration/turns.py"), self._retired(file="chatbot/consumers.py")]}))
        with patch.object(G, "LEDGER_DIR", ledgers):
            found = G.touching_ledgers("origin/main", changed=["Backend/chatbot/consumers.py"])
        self.assertEqual(found, [])

    def test_a_merged_entry_may_be_retired_in_place(self):
        base = {"328-a.json": {"entries": [_entry(), _entry(id_="L2")]}}
        now = {"328-a.json": {"entries": [_entry(), dict(_entry(id_="L2"), retired=dict(self.RETIRED))]}}
        self.assertEqual(self._frozen(base, now), [])

    def test_a_merged_entry_retired_without_its_pr_and_quoted_ok_fails(self):
        base = {"328-a.json": {"entries": [_entry(), _entry(id_="L2")]}}
        now = {"328-a.json": {"entries": [_entry(), dict(_entry(id_="L2"), retired={"pr": 340, "ok": " "})]}}
        self.assertEqual(self._frozen(base, now), [
            "328-a.json L2 retired without its PR number and the maintainer's quoted OK"])

    def test_retiring_an_entry_that_was_never_merged_fails(self):
        base = {"328-a.json": {"entries": [_entry()]}}
        mine = dict(_entry(id_="L2"), retired=dict(self.RETIRED))
        now = {"328-a.json": {"entries": [_entry(), mine]},
               "345-b.json": {"entries": [_entry(), dict(_entry(id_="X5"), retired=dict(self.RETIRED))]}}
        self.assertEqual(self._frozen(base, now), [
            "328-a.json L2 is retired but was never merged (only a merged entry is retired)",
            "345-b.json X5 is retired but was never merged (only a merged entry is retired)",
        ])

    def test_a_merged_retirement_keeps_its_record_or_is_undone(self):
        retired = dict(_entry(id_="L2"), retired=dict(self.RETIRED))
        base = {"328-a.json": {"entries": [_entry(), retired]}}
        reworded = dict(_entry(id_="L2"), retired={"pr": 341, "ok": "someone else"})
        self.assertEqual(self._frozen(base, {"328-a.json": {"entries": [_entry(), reworded]}}),
                         ["328-a.json L2 retired changed"])
        reactivated = _entry(id_="L2")
        self.assertEqual(self._frozen(base, {"328-a.json": {"entries": [_entry(), reactivated]}}), [])
        self.assertEqual(self._frozen(base, {"328-a.json": {"entries": [_entry()]}}),
                         ["328-a.json L2 was removed"])

    def test_lint_runs_in_the_checkout_whose_backend_was_tested(self):
        ledger = self.backend.parent / "l.json"
        ledger.write_text(json.dumps({"entries": [_entry()]}), encoding="utf-8")
        with patch.object(G, "gate", return_value=[]), patch.object(G.subprocess, "run") as run:
            run.return_value.returncode = 0
            run.return_value.stdout = run.return_value.stderr = ""
            self.assertEqual(G.main([str(ledger), "--backend", str(self.backend)]), 0)
        cwds = {Path(c.kwargs["cwd"]).resolve() for c in run.call_args_list}
        self.assertEqual(cwds, {self.backend.parent.resolve()})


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

    def test_test_runs_write_no_bytecode(self):
        self.assertEqual(G.test_env().get("PYTHONDONTWRITEBYTECODE"), "1")


class SavedDatabaseGateTests(unittest.TestCase):
    """The test database is built once, and a copy may only ever show that a mutation is caught."""

    setUp, _gate = GateTests.setUp, GateTests._gate
    real_runner, assert_pristine = GateTests.real_runner, GateTests.assert_pristine

    def _runner(self, name, mutated_kind):
        def run(backend, labels, extra=()):
            intact = b"timeout=5" in self.target.read_bytes()
            self.calls.append((name, "intact" if intact else "mutated"))
            self.assertEqual((labels, extra), (["pkg.tests.T.test_bound"], ()))
            return ("pass" if intact else mutated_kind), "", ""
        return run

    def _checked(self, on_copy, on_own, entry=None, save=True):
        def make(backend, labels, folder, log):
            self.assertEqual((backend, labels), (str(self.backend), ["pkg.tests.T.test_bound"]))
            self.calls.append(("save", "intact" if b"timeout=5" in self.target.read_bytes() else "mutated"))
            return self._runner("copy", on_copy) if save else None

        self.calls = []
        failures, logs = self._gate([entry or _entry()], self._runner("own", on_own), save=make)
        self.assert_pristine()
        return failures, logs, [call for call in self.calls if call != ("own", "intact")]

    def test_a_mutation_caught_from_the_copy_builds_no_database(self):
        for kind in ("fail", "error"):
            with self.subTest(kind=kind):
                failures, logs, calls = self._checked(kind, "pass")
                self.assertEqual((failures, calls), ([], [("save", "intact"), ("copy", "mutated")]))
                self.assertRegex("\n".join(logs), rf"\[time\] L1: \d+\.\ds, {kind}, database: copy\n")

    def test_a_mutation_that_passes_from_the_copy_is_judged_on_its_own_database(self):
        calls = [("save", "intact"), ("copy", "mutated"), ("own", "mutated")]
        for on_copy in ("pass", "broken"):
            for on_own, expected in (("fail", []), ("pass", ["L1 survived"])):
                with self.subTest(on_copy=on_copy, on_own=on_own):
                    failures, _, made = self._checked(on_copy, on_own)
                    self.assertEqual((failures, made), (expected, calls))

    def test_a_hung_test_on_the_copy_is_not_tried_again(self):
        failures, _, calls = self._checked("hung", "fail")
        self.assertEqual(failures, ["L1 hung (the test has an unbounded wait: it must fail, not hang)"])
        self.assertEqual(calls, [("save", "intact"), ("copy", "mutated")])

    def test_a_mutation_that_shapes_the_database_never_uses_the_copy(self):
        for name in ("pkg/migrations/0001_initial.py", "pkg/models.py", "pkg/models/user.py", "pkg/apps.py",
                     "Backend/settings.py", "tests/runner.py"):
            with self.subTest(name=name):
                shaping = self.backend / name
                shaping.parent.mkdir(parents=True, exist_ok=True)
                shaping.write_bytes(b"x = 1\n")
                entry = _entry()
                entry["mutation"] = [entry["mutation"], {"file": name, "old": "x = 1", "new": "x = 2"}]
                failures, _, calls = self._checked("fail", "pass", entry)
                self.assertEqual((failures, calls), (["L1 survived"], [("save", "intact"), ("own", "mutated")]))

    def test_an_ordinary_file_with_a_similar_name_uses_the_copy(self):
        self.assertIsNone(G.SHAPES_DATABASE.search("chatbot/static/js/page-settings.js"))
        self.assertIsNone(G.SHAPES_DATABASE.search("orchestration/eval/loop_runner.py"))
        self.assertIsNone(G.SHAPES_DATABASE.search("chatbot/view_models.py"))

    def test_without_a_copy_every_check_builds_its_own_database(self):
        failures, _, calls = self._checked("fail", "fail", save=False)
        self.assertEqual((failures, calls), ([], [("save", "intact"), ("own", "mutated")]))

    def test_nothing_is_saved_when_no_mutation_runs(self):
        saved = []
        for kwargs in ({"mutations": False}, {"shard": (2, 2)}):
            with self.subTest(kwargs=kwargs):
                failures, _ = self._gate([_entry()], self.real_runner, save=lambda *a: saved.append(a), **kwargs)
                self.assertEqual((failures, saved), ([], []))

    def test_main_saves_the_database_and_prints_at_once(self):
        ledger = self.backend / "ledger.json"
        ledger.write_text(json.dumps({"entries": [_entry()]}), encoding="utf-8")
        with patch.object(G, "gate", return_value=[]) as gate:
            self.assertEqual(G.main([str(ledger), "--no-lint"]), 0)
        self.assertIs(gate.call_args.kwargs["save"], G.save_database)
        with patch("builtins.print") as printed:
            gate.call_args.kwargs["log"]("a line")
        printed.assert_called_once_with("a line", flush=True)

    def test_a_database_that_cannot_be_saved_or_copied_leaves_every_check_its_own(self):
        saved = self.backend / "test-database.sqlite3"

        def run(backend, labels, extra=(), timeout=None, env=None):
            if env == {"KAZI_TEST_DB_SAVE": str(saved)}:
                self.assertEqual(labels, [G.SAVED_DATABASE_TEST])
                if writes:
                    saved.write_bytes(b"")
                return first, "", ""
            self.assertEqual((labels, env), ([G.SAVED_DATABASE_TEST, "a.T.t"], {"KAZI_TEST_DB_COPY": str(saved)}))
            return second, "", ""

        cases = (("fail", True, "pass"), ("pass", False, "pass"), ("pass", True, "fail"), ("pass", True, "error"),
                 ("pass", True, "broken"))
        for first, writes, second in cases:
            with self.subTest(first=first, writes=writes, second=second), patch.object(G, "run_tests", run):
                saved.unlink(missing_ok=True)
                logs = []
                self.assertIsNone(G.save_database(str(self.backend), ["a.T.t"], str(self.backend), logs.append))
                self.assertIn("so every check builds its own", logs[0])

    def test_a_check_that_starts_from_the_copy_is_told_where_it_is(self):
        saved, runs = self.backend / "test-database.sqlite3", []

        def run(backend, labels, extra=(), timeout=None, env=None):
            runs.append((backend, labels, env))
            saved.touch()
            return "pass", "", ""

        with patch.object(G, "run_tests", run):
            copy_runner = G.save_database("backend", ["a.T.t"], str(self.backend), lambda line: None)
            copy_runner("backend", ["a.T.t"])
        copied = {"KAZI_TEST_DB_COPY": str(saved)}
        self.assertEqual(runs, [
            ("backend", [G.SAVED_DATABASE_TEST], {"KAZI_TEST_DB_SAVE": str(saved)}),
            ("backend", [G.SAVED_DATABASE_TEST, "a.T.t"], copied),
            ("backend", ["a.T.t"], copied),
        ])


class ChangedFilesTests(unittest.TestCase):
    def test_a_renamed_file_is_listed_under_its_old_path_too(self):
        repo = Path(tempfile.mkdtemp(prefix="gate-git-"))
        self.addCleanup(shutil.rmtree, repo, True)

        def git(*args):
            argv = ["git", "-c", "user.name=t", "-c", "user.email=t@example.com", *args]
            subprocess.run(argv, cwd=repo, check=True, capture_output=True)  # nosec B603 B607 - fixed git argv
        git("init", "-q", "-b", "main")
        (repo / "Backend").mkdir()
        (repo / "Backend" / "old.py").write_text("x = 1\n" * 50)
        git("add", ".")
        git("commit", "-q", "-m", "base")
        git("checkout", "-q", "-b", "feature")
        git("mv", "Backend/old.py", "Backend/new.py")
        git("commit", "-q", "-m", "rename")
        with patch.object(G, "REPO", repo):
            changed = set(G.changed_files("main"))
        self.assertIn("Backend/old.py", changed)
        self.assertIn("Backend/new.py", changed)


if __name__ == "__main__":
    unittest.main()
