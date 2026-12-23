"""Which templates are pages of ours with a theme. seed_pages.py stops when one of them was not opened."""
from __future__ import annotations

import re
from pathlib import Path

USES = re.compile(r"""{%\s*(?:extends|include)\s+['"]([^'"]+)""")
NAMED = re.compile(r"""['"]([\w./-]+\.html)['"]""")


def themed_pages(backend: Path) -> set[str]:
    """Templates our Python names, that load theme.js themselves or through what they extend or include."""
    sources = {
        file.as_posix().split("/templates/")[-1]: file.read_text(encoding="utf-8")
        for file in backend.glob("*/templates/**/*.html")
    }
    named = {
        name
        for file in backend.glob("*/**/*.py")
        if not re.match(r"tests?(_|\.|$)", file.name) and "tests" not in file.parts
        for name in NAMED.findall(file.read_text(encoding="utf-8"))
    }

    def themed(name: str, seen: tuple[str, ...] = ()) -> bool:
        if name not in sources or name in seen:
            return False
        return "js/theme.js" in sources[name] or any(themed(used, (*seen, name)) for used in USES.findall(sources[name]))

    return {name for name in named if themed(name)}
