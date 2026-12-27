"""The fix-round gate: a PR's later rounds must never undo its earlier ones.

A PR in review rounds keeps an invariant ledger, ``scripts/ledgers/<pr>-<slug>.json``. Each entry is
one behaviour the PR promised, the test that proves it, and a one-line mutation that must make that
test fail. This gate runs, in order:

1. every ledger test (each must pass, and at least one test must really run);
2. every ledger mutation, one at a time: its test must FAIL. A mutation that only breaks an import
   or the syntax is "broken", not caught. The file is restored byte for byte afterwards. An anchor
   that is not found exactly once fails the gate: re-anchor it, never drop it. The test database is
   built once, from the unchanged code, and each of these tests starts from its own copy of it;
3. the ledgers' named suites (``--parallel 2``);
4. CI's blocking flake8 subset and bandit on ``Backend`` and ``scripts``.

It exits 1 on any failure, including a ledger or ``--only`` selection that checks nothing.

An entry whose behaviour was removed on purpose is retired in place, never deleted:
``"retired": {"pr": <number>, "ok": "<the maintainer's OK, quoted>"}``. A retired entry is neither
tested nor mutated, and it does not make its ledger touch a file. Its id, rule and test stay frozen,
and once merged its retirement record may only stay as it is or be removed (the entry comes back).

Usage (repo root, project venv, in a checkout with no env file):
    python scripts/gate.py scripts/ledgers/<pr>-<slug>.json [more ledgers ...]
    python scripts/gate.py --touching origin/main    # every ledger whose files this branch changes
    options: --only ID,ID  --no-mutations  --no-suites  --no-lint  --backend DIR  --shard I/N

Tests run with an allowlisted environment (no provider keys, no DATABASE_URL or REDIS_URL). Settings
load the repo's env file with override=True, so the gate refuses a checkout that has one.
Rules: docs/golden-principles/tests-and-evals.md, "Fix rounds never undo earlier rounds".
"""
import argparse
import json
import os
import re
import signal
import subprocess  # nosec B404 - list argv only, no shell
import sys
import tempfile
import time
from functools import partial
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
LEDGER_DIR = REPO / "scripts" / "ledgers"
BACKUP_SUFFIX = ".gate-orig"
# One test run (a ledger test, a mutation, or the suites) may take at most this long.
RUN_TIMEOUT_SECONDS = float(os.environ.get("GATE_RUN_TIMEOUT", "900"))
KEEP_ENV = {
    "PATH", "PATHEXT", "SYSTEMROOT", "SYSTEMDRIVE", "WINDIR", "COMSPEC", "TEMP", "TMP", "TMPDIR",
    "HOME", "USERPROFILE", "APPDATA", "LOCALAPPDATA", "PROGRAMDATA", "LANG", "LC_ALL", "LC_CTYPE",
    "VIRTUAL_ENV", "NUMBER_OF_PROCESSORS", "PROCESSOR_ARCHITECTURE",
}
TEST_ENV = {
    "DJANGO_SECRET_KEY": "ci-test-key-not-for-prod",  # nosec B105 - the public CI test key, not a secret
    "DJANGO_DEBUG": "true",
    "DJANGO_ALLOWED_HOSTS": "localhost,127.0.0.1",
    "ENCRYPTION_KEY": "I2m1pOTNatH-LkRdlnWXZXqZ9-8oQRm-JCwpwshx6dc=",
    "PYTHONIOENCODING": "utf-8",
    # A cached .pyc is trusted on size and mtime alone, so one mutation's bytecode could serve the next.
    "PYTHONDONTWRITEBYTECODE": "1",
}
# A mutation that only stops the code loading proves nothing about behaviour.
BROKEN = re.compile(
    r"^(SyntaxError|IndentationError|ImportError|ModuleNotFoundError)\b|Failed to import test module", re.M,
)

# Files that shape the test database: a mutation in one of them always gets a database of its own.
SHAPES_DATABASE = re.compile(r"(^|/)(migrations/|models(/|\.py$)|settings\.py$|apps\.py$|tests/runner\.py$)")
# The test that runs while the database is saved: it checks that every migration is applied.
SAVED_DATABASE_TEST = "tests.test_saved_database.EveryMigrationTests.test_every_migration_is_applied"


def test_env():
    env = {k: v for k, v in os.environ.items() if k.upper() in KEEP_ENV}
    env.update(TEST_ENV)
    return env


def parse_result(returncode, out):
    """Classify a test run: 'pass', 'fail' (an assertion), 'error' (an exception) or 'broken'."""
    ran = re.search(r"^Ran (\d+) tests?", out, re.M)
    count = int(ran.group(1)) if ran else 0
    if returncode == 0 and count > 0 and not re.search(r"^FAILED \(", out, re.M):
        return "pass"
    if BROKEN.search(out) or count == 0:
        return "broken"
    if re.search(r"^FAIL: ", out, re.M):
        return "fail"
    return "error"


def run_tests(backend, labels, extra=(), timeout=None, env=None):
    """Run Django tests; return (result kind, summary line, full output).

    A run that outlives ``timeout`` is killed and reported as ``hung``: a test with an unbounded wait
    must fail, never hang (docs/golden-principles/tests-and-evals.md).
    """
    timeout = timeout or RUN_TIMEOUT_SECONDS
    argv = [sys.executable, "manage.py", "test", "--noinput", *extra, *labels]
    try:
        returncode, out = run_bounded(argv, str(backend), {**test_env(), **(env or {})}, timeout)
    except subprocess.TimeoutExpired:
        return "hung", f"killed after {timeout:.0f}s", ""
    tail = [ln for ln in out.splitlines() if ln.startswith(("Ran ", "OK", "FAILED", "NO TESTS"))]
    return parse_result(returncode, out), " / ".join(tail[-2:]), out


def kill_tree(proc):
    """Stop a run and every process it started (parallel test workers hold database connections)."""
    if os.name == "nt":
        subprocess.run(  # nosec B603 B607 - fixed argv; taskkill is a Windows system tool
            ["taskkill", "/F", "/T", "/PID", str(proc.pid)], capture_output=True,
        )
    else:
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
    proc.kill()


def run_bounded(argv, cwd, env, timeout):
    """Run ``argv``; return (returncode, combined output). On timeout, kill its whole tree and re-raise."""
    proc = subprocess.Popen(  # nosec B603 - list argv, no shell
        argv, cwd=cwd, env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
        encoding="utf-8", errors="replace", start_new_session=os.name != "nt",
    )
    try:
        out, _ = proc.communicate(timeout=timeout)
    except subprocess.TimeoutExpired:
        kill_tree(proc)
        proc.communicate()
        raise
    return proc.returncode, out


def first_failure(out):
    for line in out.splitlines():
        if line.startswith(("AssertionError", "FAIL:", "ERROR:")) or BROKEN.search(line):
            return line.strip()[:200]
    return ""


SKIP_DIRS = {".git", ".venv", "venv", "node_modules", "__pycache__"}


def _backups(root):
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = [d for d in dirnames if d not in SKIP_DIRS]
        for name in filenames:
            if name.endswith(BACKUP_SUFFIX):
                yield Path(dirpath) / name


def restore_leftovers(backend, log=print):
    """Put back any file a killed gate run left mutated (its pristine copy sits beside it).

    It looks through the whole checkout, since a mutation may name ``../scripts/...``;
    ``apply_mutation`` keeps every mutation inside the checkout.
    """
    restored = []
    for backup in sorted(_backups(Path(backend).resolve().parent)):
        target = backup.with_name(backup.name[: -len(BACKUP_SUFFIX)])
        target.write_bytes(backup.read_bytes())
        backup.unlink()
        restored.append(str(target))
        log(f"[restore] {target} was left mutated by an interrupted gate run; restored")
    return restored


def apply_mutation(backend, mutation):
    """Apply one mutation; return (path, original bytes, backup) or raise ValueError on a bad anchor.

    The anchor is matched as written, or with CRLF endings when the file uses them. A pristine copy
    is written beside the file first, so a killed run can be undone by ``restore_leftovers``.
    """
    path = Path(backend) / mutation["file"].replace("\\", "/")
    if not path.resolve().is_relative_to(Path(backend).resolve().parent):
        raise ValueError(f"{mutation['file']} is outside the checkout")
    try:
        raw = path.read_bytes()
    except OSError as exc:
        raise ValueError(f"cannot read {mutation['file']}: {exc}") from exc
    text = raw.decode("utf-8")
    old, new = mutation["old"], mutation["new"]
    if old == new:
        raise ValueError("old and new are the same")
    if text.count(old) != 1 and "\r\n" in text:
        old, new = old.replace("\n", "\r\n"), new.replace("\n", "\r\n")
    count = text.count(old)
    if count != 1:
        raise ValueError(f"anchor found {count} times in {mutation['file']}")
    backup = path.with_name(path.name + BACKUP_SUFFIX)
    if not backup.exists():  # a second site in the same file keeps the pristine copy
        backup.write_bytes(raw)
    try:
        path.write_bytes(text.replace(old, new, 1).encode("utf-8"))
    except OSError:
        # A failed restore propagates and stops the gate, leaving the backup for restore_leftovers.
        path.write_bytes(raw)
        backup.unlink(missing_ok=True)
        raise
    return path, raw, backup


def mutation_sites(mutation):
    """A mutation is one site, or a list of sites broken together (a behaviour with several walls)."""
    if not mutation:
        return []
    return list(mutation) if isinstance(mutation, list) else [mutation]


def save_database(backend, labels, folder, log):
    """Build the test database once, from the unchanged code; return a runner whose tests start from a copy.

    The checks' own tests (``labels``) must first pass from the copy with nothing mutated: one that fails there
    anyway would make every mutation look caught. Return None when the copy cannot be made or trusted: every
    check then builds its own, which is slow but as strict.
    """
    path = Path(folder) / "test-database.sqlite3"
    kind, tail, out = run_tests(backend, [SAVED_DATABASE_TEST], env={"KAZI_TEST_DB_SAVE": str(path)})
    if kind != "pass" or not path.exists():
        log(f"[database] not saved ({kind}), so every check builds its own | {first_failure(out) or tail}")
        return None
    copy_runner = partial(run_tests, env={"KAZI_TEST_DB_COPY": str(path)})
    kind, tail, out = copy_runner(backend, [SAVED_DATABASE_TEST, *labels])
    if kind != "pass":
        log(f"[database] unchanged code does not pass from the copy ({kind}), so every check builds its own"
            f" | {first_failure(out) or tail}")
        return None
    log(f"[database] built once; each check starts from a copy | {tail}")
    return copy_runner


def run_mutated(backend, entry, runner, copy_runner, log):
    """Run a mutated entry's test; return its result kind.

    Only a failing test counts from a copy. A pass there is never the verdict: the test runs again on a
    database built from the mutated code, so a copy can never hide what the mutation did to it.
    """
    started = time.monotonic()
    shapes = any(SHAPES_DATABASE.search(site["file"].replace("\\", "/")) for site in mutation_sites(entry["mutation"]))
    kind, database = None, "copy"
    if copy_runner is not None and not shapes:
        kind, _, _ = copy_runner(backend, [entry["test"]])
    if kind in (None, "pass", "broken"):
        database = "own" if kind is None else "copy, then own"
        kind, _, _ = runner(backend, [entry["test"]])
    log(f"[time] {entry['id']}: {time.monotonic() - started:.1f}s, {kind}, database: {database}")
    return kind


def check_mutation(backend, entry, runner=run_tests, copy_runner=None, log=print):
    """Return None when the mutation is caught, else a short reason."""
    sites = mutation_sites(entry.get("mutation"))
    if not sites:
        return "no mutation recorded"
    originals = {}  # path -> (pristine bytes, backup), first site per file

    def restore():
        for path, (raw, backup) in originals.items():
            path.write_bytes(raw)
            backup.unlink(missing_ok=True)

    for site in sites:
        try:
            path, raw, backup = apply_mutation(backend, site)
        except ValueError as exc:
            restore()
            return f"broken anchor: {exc}"
        except OSError as exc:
            restore()
            return f"could not write the mutation: {exc}"
        originals.setdefault(path, (raw, backup))
    try:
        kind = run_mutated(backend, entry, runner, copy_runner, log)
    finally:
        restore()
    if kind in ("fail", "error"):
        return None
    if kind == "broken":
        return "broken mutation (an import or syntax error, or no test ran)"
    if kind == "hung":
        return "hung (the test has an unbounded wait: it must fail, not hang)"
    return "survived"


def load_ledgers(paths):
    ledgers = []
    for path in paths:
        data = json.loads(Path(path).read_text(encoding="utf-8"))
        data["_path"] = str(path)
        ledgers.append(data)
    return ledgers


def retired(entry):
    """Whether ``entry`` is retired. Any ``retired`` key counts, so a malformed one is never run."""
    return "retired" in entry


def retirement_ok(entry):
    """A retirement names the PR that removed the behaviour and quotes the maintainer's OK."""
    record = entry.get("retired")
    return (isinstance(record, dict) and type(record.get("pr")) is int
            and isinstance(record.get("ok"), str) and bool(record["ok"].strip()))


def test_files(label):
    """Every file a Django test label could live in: ``a.b.C.t`` -> ``a.py``, ``a/b.py``, ... and each
    prefix as a package (``a/__init__.py``, ``a/b/__init__.py``, ...)."""
    parts = label.split(".")
    prefixes = ["/".join(parts[:i]) for i in range(1, len(parts) + 1)]
    return {p + ".py" for p in prefixes} | {p + "/__init__.py" for p in prefixes}


def ledger_files(ledger):
    """The files a ledger covers: its mutation sites and its tests' modules (a weakened test counts)."""
    files = set()
    for e in ledger.get("entries", []):
        if retired(e):
            continue
        files |= {site["file"].replace("\\", "/") for site in mutation_sites(e.get("mutation"))}
        if e.get("test"):
            files |= test_files(e["test"])
    return files


def _git(*args):
    return subprocess.run(  # nosec B603 B607 - list argv; git comes from PATH
        ["git", *args], cwd=str(REPO), capture_output=True, text=True, check=True,
    ).stdout


def base_ledgers(ref):
    """Every ledger as it stands at this branch's merge base with ``ref``: {file name: data}."""
    base = _git("merge-base", ref, "HEAD").strip()
    rel = LEDGER_DIR.relative_to(REPO).as_posix()
    names = [n for n in _git("ls-tree", "--name-only", base, rel + "/").splitlines() if n.endswith(".json")]
    return {Path(n).name: json.loads(_git("show", f"{base}:{n}")) for n in names}


def frozen_failures(base):
    """A merged ledger is never deleted or renamed, and its entries keep their id, rule and test.

    An entry may be retired in place, and only a merged one: retiring an entry of an unmerged ledger
    would let a later round undo an earlier one. Within a PR a merged retirement keeps its record or is
    removed (the entry comes back)."""
    failures = []
    for path in sorted(LEDGER_DIR.glob("*.json")):
        merged = {e.get("id") for e in base.get(path.name, {}).get("entries", [])}
        failures += [f"{path.name} {e.get('id')} is retired but was never merged (only a merged entry is retired)"
                     for e in json.loads(path.read_text(encoding="utf-8")).get("entries", [])
                     if retired(e) and e.get("id") not in merged]
    for name, old in sorted(base.items()):
        path = LEDGER_DIR / name
        if not path.exists():
            failures.append(f"{name} is gone (a merged ledger is never deleted or renamed)")
            continue
        now = {e.get("id"): e for e in json.loads(path.read_text(encoding="utf-8")).get("entries", [])}
        for entry in old.get("entries", []):
            current = now.get(entry.get("id"))
            if current is None:
                failures.append(f"{name} {entry.get('id')} was removed")
                continue
            failures += [f"{name} {entry.get('id')} {key} changed" for key in ("rule", "test")
                         if current.get(key) != entry.get(key)]
            if retired(current) and not retirement_ok(current):
                failures.append(f"{name} {entry.get('id')} retired without its PR number and the maintainer's quoted OK")
            elif retired(entry) and retired(current) and current["retired"] != entry["retired"]:
                failures.append(f"{name} {entry.get('id')} retired changed")
    return failures


def changed_files(ref):
    """Files changed on this branch since its merge base with ``ref``, committed or not."""
    base = _git("merge-base", ref, "HEAD").strip()
    # --no-renames lists a renamed file under its old path too, which is the one ledgers name.
    tracked = _git("diff", "--name-only", "--no-renames", base).splitlines()
    untracked = _git("ls-files", "--others", "--exclude-standard").splitlines()
    return tracked + untracked


def touching_ledgers(ref, changed=None):
    """Every ledger in scripts/ledgers that covers a Backend file changed since ``ref``."""
    if changed is None:
        changed = changed_files(ref)
    backend_changed = {p[len("Backend/"):] for p in changed if p.startswith("Backend/")}
    found = []
    for path in sorted(LEDGER_DIR.glob("*.json")):
        if ledger_files(load_ledgers([path])[0]) & backend_changed:
            found.append(path)
    return found


def env_file_present(backend):
    """Settings override the process env from the repo's env file, so tests would leave the sandbox."""
    return (Path(backend).resolve().parent / ".env").exists()


def select_entries(ledgers, only):
    entries = [e for ledger in ledgers for e in ledger.get("entries", [])]
    malformed = [e["id"] for e in entries if retired(e) and not retirement_ok(e)]
    if malformed:
        raise ValueError(f"{', '.join(malformed)} retired without its PR number and the maintainer's quoted OK")
    if only is not None:
        unknown = sorted(only - {e["id"] for e in entries})
        if unknown:
            raise ValueError(f"--only names unknown entries: {', '.join(unknown)}")
        named_retired = sorted(e["id"] for e in entries if e["id"] in only and retired(e))
        if named_retired:
            raise ValueError(f"--only names retired entries: {', '.join(named_retired)}")
        entries = [e for e in entries if e["id"] in only]
    if not entries:
        raise ValueError("the selection has no entries, so it checks nothing")
    return [e for e in entries if not retired(e)]


def run_ledger_tests(backend, entries, runner, log):
    """Every live entry's test must pass; nothing runs when every selected entry is retired."""
    labels = sorted({e["test"] for e in entries})
    if not labels:
        return []
    kind, tail, out = runner(backend, labels)
    log(f"[tests] {len(labels)} ledger tests: {kind.upper()} | {tail}")
    if kind != "pass":
        log("   " + first_failure(out))
        return ["ledger tests"]
    return []


def log_retired(ledgers, only, log):
    """Name each retired entry and its quoted OK once per full run, so the log shows what is not checked."""
    if only is not None:
        return
    for entry in (e for ledger in ledgers for e in ledger.get("entries", []) if retired(e)):
        log(f"[retired] {entry['id']} (PR {entry['retired']['pr']}): {entry['retired']['ok']}")


def shard_entries(entries, shard):
    """Shard ``(i, n)`` takes every n-th entry from the i-th (1-based), so n shards check each once."""
    if shard is None:
        return entries
    i, n = shard
    return entries[i - 1::n]


def parse_shard(value):
    try:
        i, n = (int(part) for part in value.split("/"))
    except ValueError:
        raise argparse.ArgumentTypeError(f"--shard takes I/N, such as 2/4: {value!r}") from None
    if not 1 <= i <= n:
        raise argparse.ArgumentTypeError(f"--shard needs 1 <= I <= N: {value!r}")
    return i, n


def run_mutations(backend, entries, runner, save, log):
    """Check every entry's mutation; return the failures. ``save`` makes the copy runner, before any mutation."""
    failures = []
    with tempfile.TemporaryDirectory(prefix="gate-database-") as folder:
        labels = sorted({e["test"] for e in entries})
        copy_runner = save(backend, labels, folder, log) if save and labels else None
        for entry in entries:
            reason = check_mutation(backend, entry, runner, copy_runner, log)
            log(f"[mutation] {entry['id']}: {'CAUGHT' if reason is None else reason.upper()}")
            if reason is not None:
                failures.append(f"{entry['id']} {reason}")
    return failures


def say(line):
    """Print at once: a CI log then shows when each check ended."""
    print(line, flush=True)


def gate(ledgers, backend, *, mutations=True, suites=True, only=None, shard=None, runner=run_tests, save=None,
         log=print):
    """Run the gate; return the list of failures (empty means PASS).

    With ``shard=(i, n)`` only that share of the mutations runs; shard 1 also runs the ledger tests
    and suites. A run passes only when every one of the n shards passes.
    """
    if env_file_present(backend):
        log("[env] REFUSED: this checkout has an env file that settings load with override=True;"
            " run the gate in a worktree without one")
        return ["env file present"]
    restore_leftovers(backend, log)
    try:
        entries = select_entries(ledgers, only)
    except ValueError as exc:
        log(f"[ledger] {exc}")
        return [str(exc)]
    log_retired(ledgers, only, log)
    if not entries:
        log("[ledger] every selected entry is retired: no ledger test or mutation to run")
        mutations = False
    first = shard is None or shard[0] == 1
    failures = []
    if first:
        failures += run_ledger_tests(backend, entries, runner, log)
    if mutations:
        mine = shard_entries(entries, shard)
        if shard is not None:
            log(f"[shard] {shard[0]}/{shard[1]}: {len(mine)} of {len(entries)} mutations")
        failures += run_mutations(backend, mine, runner, save, log)
    suite_labels = sorted({s for ledger in ledgers for s in ledger.get("suites", [])})
    if suites and suite_labels and first:
        kind, tail, out = runner(backend, suite_labels, ("--parallel", "2"))
        log(f"[suites] {kind.upper()} | {tail}")
        if kind != "pass":
            failures.append("suites")
            log("   " + first_failure(out))
    return failures


def lint(root=REPO, log=print):
    """CI's blocking lint, run in ``root``: the checkout whose Backend the gate tested."""
    failures = []
    flake = ["--count", "--select=E,W,F", "--ignore=E501,E402,W503",
             "--max-line-length=127", "--max-complexity=10"]
    checks = [
        ("flake8 Backend", [sys.executable, "-m", "flake8", "Backend", *flake]),
        ("flake8 scripts", [sys.executable, "-m", "flake8", "scripts", *flake]),
        ("bandit Backend", [sys.executable, "-m", "bandit", "-q", "-r", "Backend", "--skip", "B101,B110"]),
        ("bandit scripts", [sys.executable, "-m", "bandit", "-q", "-r", "scripts", "--skip", "B101,B110"]),
    ]
    for name, argv in checks:
        proc = subprocess.run(  # nosec B603 - list argv, no shell
            argv, cwd=str(root), capture_output=True, text=True, encoding="utf-8", errors="replace",
        )
        log(f"[{name}] {'PASS' if proc.returncode == 0 else 'FAIL'}")
        if proc.returncode != 0:
            failures.append(name)
            for line in (proc.stdout + proc.stderr).strip().splitlines()[-10:]:
                log("   " + line)
    return failures


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("ledgers", nargs="*", help="ledger JSON files")
    parser.add_argument("--touching", metavar="REF", help="also run every ledger whose files changed since REF")
    parser.add_argument("--backend", default=str(REPO / "Backend"))
    parser.add_argument("--only", help="comma-separated entry ids")
    parser.add_argument("--no-mutations", action="store_true")
    parser.add_argument("--no-suites", action="store_true")
    parser.add_argument("--no-lint", action="store_true")
    parser.add_argument("--shard", type=parse_shard, metavar="I/N",
                        help="run only this share of the mutations (CI runs N shards side by side)")
    args = parser.parse_args(argv)
    scope = f" (shard {args.shard[0]}/{args.shard[1]} only: not a full run)" if args.shard else ""

    paths = [Path(p) for p in args.ledgers]
    if args.touching:
        frozen = frozen_failures(base_ledgers(args.touching))
        if frozen:
            print("GATE: FAIL -> " + ", ".join(frozen) + scope)
            return 1
        for path in touching_ledgers(args.touching):
            if path.resolve() not in {p.resolve() for p in paths}:
                paths.append(path)
        if not paths:
            print(f"GATE: PASS -> no ledger covers the files this branch changes{scope}")
            return 0
    if not paths:
        print(f"GATE: FAIL -> no ledger given{scope}")
        return 1
    print("ledgers:", ", ".join(str(p) for p in paths))
    only = set(args.only.split(",")) if args.only else None
    failures = gate(
        load_ledgers(paths), args.backend,
        mutations=not args.no_mutations, suites=not args.no_suites, only=only, shard=args.shard,
        save=save_database, log=say,
    )
    if not args.no_lint and "env file present" not in failures:
        failures += lint(Path(args.backend).resolve().parent)
    print(f"GATE: {'PASS' if not failures else 'FAIL -> ' + ', '.join(failures)}{scope}")
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())
