"""#424: ``docs/configuration.md`` lists every environment variable the code reads, with its real default."""
import ast
import re
from collections import defaultdict
from pathlib import Path

from django.test import SimpleTestCase

ROOT = Path(__file__).resolve().parents[2]
PAGE = ROOT / "docs/configuration.md"
NOT_OURS = {"tests", "migrations", "node_modules", "venv", ".venv", "site-packages", "staticfiles"}
SHELL = ("Dockerfile", "entrypoint.sh", "scripts/demo.sh", "scripts/railway/*.sh")
# Functions that look a name up in the environment for their caller.
HELPERS = {"get_credential", "_env_flag_enabled", "_env_setting"}
# Set by the operating system or the shell, not by the person who runs Kazi.
SYSTEM = {"APPDATA", "HOME", "PATH", "BASH_SOURCE"}
# Reads whose name is computed, and the names they can stand for. A new one must be added here on purpose.
COMPUTED = {
    ("Backend/Backend/settings.py", "_LAYER_KEYS_ENV"): {"CHANNEL_LAYER_ENCRYPTION_KEYS"},
    # The three below look up what their caller names; the scan sees the callers.
    ("Backend/orchestration/base_connector.py", "key"): set(),
    ("Backend/orchestration/connector_registry.py", "name"): set(),
    ("Backend/orchestration/connectors/tts_connector.py", "name"): set(),
    ("Backend/orchestration/connectors/tts_connector.py", "spec['credential']"): {"OPENAI_API_KEY"},
    # Passes the operating system's own PATH, HOME and the like on to a shell command.
    ("Backend/orchestration/shell_exec/backends.py", "name"): set(),
}
# Files that hand the whole environment to a function or a child process. The scan follows a parameter called
# ``environ`` or ``env``; use one of those names.
HANDED_ON = {"Backend/Backend/settings.py", "scripts/gate.py", "scripts/kazi.py"}
# The page shows a value that the code does not pass as the default of the read, but sets beside it.
SET_BESIDE = {
    "EMAIL_PORT", "EMAIL_USE_TLS", "KAZI_WEB_PORT", "KAZI_WEB_WORKERS", "KAZI_WORKER_SHUTDOWN_SECONDS", "SHELL_EXEC_ROOT",
}
TRUE = {"1", "true", "yes", "on"}
COMPUTED_DEFAULT = "(computed)"


def _source_files():
    paths = [*ROOT.glob("*.py")]
    for folder in ("Backend", "scripts", "examples"):
        paths += (ROOT / folder).rglob("*.py")
    for path in sorted(paths):
        ours = not NOT_OURS & set(path.relative_to(ROOT).parts)
        if ours and not path.name.startswith(("test", "local_", "manual_")) and "testkit" not in path.name:
            yield path


def _is_environ(node, names=("environ",)):
    return isinstance(node, (ast.Attribute, ast.Name)) and getattr(node, "attr", getattr(node, "id", "")) in names


def _is_setting(args):
    """``env`` is also a common name for other dictionaries; only a name in capitals is a variable."""
    return bool(args) and isinstance(args[0], ast.Constant) and bool(re.fullmatch(r"[A-Z][A-Z0-9_]+", str(args[0].value)))


def _default(args):
    """The value of a read's default: "" for none, and COMPUTED_DEFAULT when it is not a plain one."""
    def value(node):
        if isinstance(node, ast.Constant):
            return "" if node.value is None else node.value
        if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Mult):
            left, right = value(node.left), value(node.right)
            if isinstance(left, int) and isinstance(right, int):
                return left * right
        return COMPUTED_DEFAULT

    return value(args[1]) if len(args) > 1 else ""


def _call_read(node):
    called = getattr(node.func, "attr", getattr(node.func, "id", ""))
    holder = node.func.value if isinstance(node.func, ast.Attribute) else None
    lookup = called in ("get", "pop", "setdefault")
    if (lookup and _is_environ(holder)) or called == "getenv" or (called in HELPERS and node.args):
        # ``setdefault`` is a script choosing a value for itself, not what an unset variable means.
        default = COMPUTED_DEFAULT if called == "setdefault" else _default(node.args)
        yield node.args[0] if node.args else None, default, holder
    elif lookup and _is_environ(holder, ("env",)) and _is_setting(node.args):
        yield node.args[0], _default(node.args), None


def _reads(tree):
    """``(name node, default, environ node)`` for each read; the name is None when it cannot be seen."""
    for node in ast.walk(tree):
        if isinstance(node, ast.Call):
            yield from _call_read(node)
        elif isinstance(node, ast.ImportFrom) and node.module == "os":
            if any(each.name in ("environ", "getenv") and each.asname for each in node.names):
                yield None, "", None
        elif isinstance(node, ast.Subscript) and _is_environ(node.value):
            yield node.slice, "", node.value
        elif isinstance(node, ast.Compare):
            for side in filter(_is_environ, node.comparators):
                yield node.left, "", side


def scan(files):
    """``({name: {(file, default)}}, reads the test cannot follow)``."""
    found, unknown = defaultdict(set), []
    for path, text in files:
        tree, seen = ast.parse(text), set()
        for name, default, holder in _reads(tree):
            seen.add(id(holder))
            if name is None:
                unknown.append(f"{path}: a read without a plain name")
            elif isinstance(name, ast.Constant):
                found[name.value].add((path, default))
            elif (path, ast.unparse(name)) in COMPUTED:
                for each in COMPUTED[path, ast.unparse(name)]:
                    found[each].add((path, COMPUTED_DEFAULT))
            else:
                unknown.append(f"{path}: {ast.unparse(name)}")
        whole = [node for node in ast.walk(tree) if _is_environ(node) and id(node) not in seen]
        if path not in HANDED_ON and any(isinstance(node.ctx, ast.Load) for node in whole):
            unknown.append(f"{path}: the whole environment is handed on")
    return found, unknown


def scan_shell(files):
    """What the start-up scripts read: ``${NAME:-default}`` and ``$NAME``, but not what they set themselves."""
    found = defaultdict(set)
    for path, text in files:
        own = set(re.findall(r"\b([A-Z][A-Z0-9_]*)=", text))
        for name, default in re.findall(r"\$\{?([A-Z][A-Z0-9_]+)(?::-([^}]*)\})?", text):
            if name not in own:
                found[name].add((path, default))
    return found


def documented(text):
    """``{name: [default cell, ...]}`` from every table whose first column is ``Variable``."""
    rows, in_table = defaultdict(list), False
    for line in text.splitlines():
        cells = [cell.strip() for cell in line.strip().strip("|").split("|")]
        if not line.startswith("|"):
            in_table = False
        elif cells[0] == "Variable":
            in_table = True
        elif in_table and not cells[0].startswith("---"):
            names, defaults = re.findall(r"`([^`]+)`", cells[0]), cells[1].split(" / ")
            for index, name in enumerate(names):
                rows[name].append(defaults[index] if len(defaults) == len(names) else cells[1])
    return rows


def same_default(cell, value):
    """A cell may say more than the value, but the value must be in it. No default must not look like one."""
    if value == COMPUTED_DEFAULT:
        return True
    if value == "":
        return not re.fullmatch(r"`[^`]+`", cell)
    shown, wanted = {part.lower() for part in re.findall(r"`([^`]+)`", cell)}, str(value).lower()
    return wanted in shown or (wanted in TRUE and bool(shown & TRUE))


class ConfigurationPageTests(SimpleTestCase):
    maxDiff = None

    @classmethod
    def setUpClass(cls):
        super().setUpClass()

        def read(paths):
            return [(path.relative_to(ROOT).as_posix(), path.read_text(encoding="utf-8-sig")) for path in paths]

        cls.found, cls.unknown = scan(read(_source_files()))
        for name, uses in scan_shell(read(path for pattern in SHELL for path in sorted(ROOT.glob(pattern)))).items():
            cls.found[name] |= uses
        for name in SYSTEM:
            cls.found.pop(name, None)
        cls.rows = documented(PAGE.read_text(encoding="utf-8"))

    def test_the_page_lists_every_variable_the_code_reads(self):
        self.assertEqual(sorted(set(self.found) - set(self.rows)), [])

    def test_the_page_lists_nothing_the_code_does_not_read(self):
        self.assertEqual(sorted(set(self.rows) - set(self.found)), [])

    def test_no_variable_is_read_in_a_way_the_scan_cannot_follow(self):
        self.assertEqual(self.unknown, [])

    def test_each_variable_has_one_row_with_its_real_default(self):
        self.assertEqual(sorted(name for name, cells in self.rows.items() if len(cells) > 1), [])
        wrong = []
        for name, uses in sorted(self.found.items()):
            if name not in self.rows or name in SET_BESIDE:
                continue
            # A read without a default says nothing when another place has one.
            given = [use for use in uses if use[1] != ""] or uses
            wrong += [
                f"{name}: the page says {self.rows[name][0]}, {path} uses {value!r}"
                for path, value in sorted(given, key=str) if not same_default(self.rows[name][0], value)
            ]
        self.assertEqual(wrong, [])

    def test_the_scan_sees_every_way_of_reading(self):
        found, unknown = scan([("x.py", "\n".join((
            "a = os.environ.get('AA', 2 * 3)", "b = os.environ['BB']", "c = 'CC' in os.environ", "d = os.getenv('DD')",
            "e = environ.get('EE')", "f = self.get_credential('FF')", "g = os.environ.pop('GG', None)",
            "h = os.environ.setdefault('HH', 'x')", "i = env.get('II', '')", "j = settings.get('JJ')", "k = env.get('kk')",
        )))])
        self.assertEqual(sorted(found), ["AA", "BB", "CC", "DD", "EE", "FF", "GG", "HH", "II"])
        self.assertEqual((found["AA"], found["HH"]), ({("x.py", 6)}, {("x.py", COMPUTED_DEFAULT)}))
        self.assertEqual(unknown, [])
        for line in (
            "os.environ.get(prefix + 'A')", "from os import getenv as g", "from os import environ as e",
            "os.getenv(key='A')", "values = os.environ", "dict(os.environ)['A']", "load(os.environ)",
        ):
            with self.subTest(line=line):
                self.assertEqual(len(scan([("x.py", line)])[1]), 1)

    def test_the_scan_sees_what_a_shell_script_reads(self):
        found = scan_shell([("x.sh", 'OWN="${A_NAME:-demo}"\nif [ -n "$B_NAME" ]; then echo "$OWN ${A_NAME:-demo}"; fi\n')])
        self.assertEqual(found, {"A_NAME": {("x.sh", "demo")}, "B_NAME": {("x.sh", "")}})

    def test_a_default_that_differs_is_seen(self):
        for cell, value, same in (
            ("`600`", 600, True), ("`600`", 1200, False), ("`30` in lite", "30", True), ("`True`", "1", True),
            ("empty", "", True), ("`600`", "", False), ("falls back to `X`", "", True), ("empty", "x", False),
        ):
            with self.subTest(cell=cell, value=value):
                self.assertIs(same_default(cell, value), same)
        rows = documented("| Variable | Default |\n|---|---|\n| `A` / `B` | `1` / `2` |\n| `C` / `D` | empty |\n")
        self.assertEqual(rows, {"A": ["`1`"], "B": ["`2`"], "C": ["empty"], "D": ["empty"]})
