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

    def test_an_automation_is_never_wider_than_the_page(self):
        self.assertIn("grid-template-columns: repeat(auto-fill, minmax(min(320px, 100%), 1fr))", _sheet("page-workflows.css")[".wf-grid"])

    def test_an_automations_buttons_go_to_a_second_line(self):
        self.assertIn("flex-wrap: wrap", _sheet("page-workflows.css")[".wf-actions"])

    def test_a_connected_platform_puts_its_state_under_its_name_on_a_small_phone(self):
        self.assertIn("flex-wrap: wrap", _sheet("page-settings.css", "max-width: 400px").get(".integration-header", ()))

    def test_a_connected_address_wraps_at_every_width(self):
        self.assertIn("overflow-wrap: anywhere", _sheet("page-settings.css")[".integration-header"])

    def test_the_persona_form_is_as_wide_as_the_page(self):
        form = _source(BACKEND / "users" / "templates" / "users" / "persona_edit.html")
        self.assertIn('style="display: grid; grid-template-columns: minmax(0, 1fr); gap: 12px;"', form)
        self.assertRegex(form, r'<input [^>]*type="file"[^>]*style="max-width: 100%;"')

    def test_a_long_address_wraps_among_the_trial_applications(self):
        page = _source(BACKEND / "users" / "templates" / "users" / "trial_applications_admin.html")
        self.assertRegex(page, r"\.app-card \{[^}]*overflow-wrap: anywhere;")
        self.assertEqual(page.count('<div class="d-flex flex-wrap align-items-center gap-2 mb-1">'), 2)
