"""#424: ``docs/configuration.md`` lists every environment variable the code reads, with its real default."""
import ast
import re
from collections import defaultdict
from pathlib import Path

from django.test import SimpleTestCase

ROOT = Path(__file__).resolve().parents[2]
PAGE = ROOT / "docs/configuration.md"
# Functions that look a name up in the environment for their caller.
HELPERS = {"get_credential", "_env_flag_enabled", "_env_setting"}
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
TRUE = {"1", "true", "yes", "on"}


def _source_files():
    for folder in ("Backend", "scripts", "examples"):
        for path in sorted((ROOT / folder).rglob("*.py")):
            parts = path.relative_to(ROOT).parts
            if {"tests", "migrations", "node_modules"} & set(parts):
                continue
            if not path.name.startswith(("test", "local_", "manual_")) and "testkit" not in path.name:
                yield path


def _is_environ(node):
    return isinstance(node, (ast.Attribute, ast.Name)) and getattr(node, "attr", getattr(node, "id", "")) == "environ"


def _reads(tree):
    """Every place that names a variable: ``(name node, default node or None)``."""
    for node in ast.walk(tree):
        if isinstance(node, ast.Call) and node.args:
            called = getattr(node.func, "attr", getattr(node.func, "id", ""))
            on_environ = isinstance(node.func, ast.Attribute) and _is_environ(node.func.value)
            if (on_environ and called in ("get", "pop", "setdefault")) or called == "getenv" or called in HELPERS:
                yield node.args[0], node.args[1] if len(node.args) > 1 and called != "setdefault" else None
        elif isinstance(node, ast.Subscript) and _is_environ(node.value):
            yield node.slice, None
        elif isinstance(node, ast.Compare) and any(_is_environ(side) for side in node.comparators):
            yield node.left, None


def scan(files):
    """``({name: {(file, default)}}, computed reads that are not in COMPUTED)``."""
    found, unknown = defaultdict(set), []
    for path, text in files:
        for name, default in _reads(ast.parse(text)):
            if isinstance(name, ast.Constant):
                value = default.value if isinstance(default, ast.Constant) else None
                found[name.value].add((path, value))
            elif (path, ast.unparse(name)) in COMPUTED:
                for each in COMPUTED[path, ast.unparse(name)]:
                    found[each].add((path, None))
            else:
                unknown.append(f"{path}: {ast.unparse(name)}")
    return found, unknown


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
            for name in re.findall(r"`([^`]+)`", cells[0]):
                rows[name].append(cells[1])
    return rows


def same_default(cell, value):
    """A cell may say more than the value, but the value must be in it."""
    shown = {part.lower() for part in re.findall(r"`([^`]+)`", cell)}
    if value in ("", None):
        return True
    wanted = str(value).lower()
    return wanted in shown or (wanted in TRUE and bool(shown & TRUE))


class ConfigurationPageTests(SimpleTestCase):
    maxDiff = None

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.found, cls.unknown = scan(
            (path.relative_to(ROOT).as_posix(), path.read_text(encoding="utf-8-sig")) for path in _source_files()
        )
        cls.rows = documented(PAGE.read_text(encoding="utf-8"))

    def test_the_page_lists_every_variable_the_code_reads(self):
        self.assertEqual(sorted(set(self.found) - set(self.rows)), [])

    def test_the_page_lists_nothing_the_code_does_not_read(self):
        self.assertEqual(sorted(set(self.rows) - set(self.found)), [])

    def test_no_variable_is_read_by_a_name_the_scan_cannot_see(self):
        self.assertEqual(self.unknown, [])

    def test_each_variable_has_one_row_with_its_real_default(self):
        self.assertEqual(sorted(name for name, cells in self.rows.items() if len(cells) > 1), [])
        wrong = [
            f"{name}: the page says {self.rows[name][0]}, {path} uses {value!r}"
            for name, uses in sorted(self.found.items()) if name in self.rows
            for path, value in sorted(uses, key=str)
            if not path.startswith("scripts/") and not same_default(self.rows[name][0], value)
        ]
        self.assertEqual(wrong, [])

    def test_the_scan_sees_every_way_of_reading(self):
        found, unknown = scan([("x.py", "\n".join((
            "a = os.environ.get('A', 3)", "b = os.environ['B']", "c = 'C' in os.environ", "d = os.getenv('D')",
            "e = environ.get('E')", "f = self.get_credential('F')", "g = os.environ.pop('G', None)",
            "h = os.environ.setdefault('H', 'x')", "i = os.environ.get(prefix + 'I')", "j = settings.get('J')",
        )))])
        self.assertEqual(sorted(found), list("ABCDEFGH"))
        self.assertEqual(found["A"], {("x.py", 3)})
        self.assertEqual(unknown, ["x.py: prefix + 'I'"])
