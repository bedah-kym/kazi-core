"""No page scrolls sideways on the smallest phone, 320 px (#506, #556).

Measured in a real browser by ``e2e/harness/contrast.js``. These keep the rules that make it so.
"""
from django.test import SimpleTestCase

from tests.test_css_tokens import BACKEND, CSS_DIR, _rule_blocks, _source


def _sheet(name, media=None):
    """Selector -> declarations, of the rules outside @media, or inside the one named."""
    blocks = _rule_blocks(_source(CSS_DIR / name))
    if media:
        blocks = [rule for prelude, body in blocks if prelude == f"@media ({media})" for rule in _rule_blocks(body)]
    rules = {}
    for prelude, body in blocks:
        for part in prelude.split(","):
            rules.setdefault(part.strip(), set()).update(" ".join(one.split()) for one in body.split(";") if one.strip())
    return rules


class PageWidthTests(SimpleTestCase):
    def test_a_long_result_cannot_widen_a_run(self):
        self.assertIn("grid-template-columns: minmax(0, 1fr)", _sheet("page-workflows.css", "max-width: 860px")[".detail-grid"])

    def test_a_long_word_wraps_in_a_runs_summary_and_failure(self):
        rules = _sheet("page-workflows.css")
        for text in (".panel-body p", ".failure-box"):
            with self.subTest(text):
                self.assertIn("overflow-wrap: anywhere", rules.get(text, ()))
