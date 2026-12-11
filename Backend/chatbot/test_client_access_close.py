"""The tab refused for access stops reconnecting and says why (217a-3-0 r2)."""
from pathlib import Path

from django.test import SimpleTestCase

ROOT = Path(__file__).resolve().parent
TEMPLATE = ROOT / "templates" / "chatbot" / "chatbot.html"
CHATBASE = ROOT / "templates" / "chatbot" / "chatbase.html"
MAIN = ROOT / "static" / "js" / "main.js"
RECONNECTING = ROOT / "static" / "js" / "reconnecting-websocket.js"
ACCESS_CLOSE = ROOT / "static" / "js" / "access-close.js"


class ClientAccessCloseTests(SimpleTestCase):
    def _source(self, path):
        self.assertTrue(path.exists(), f"{path.name} is missing")
        return path.read_text(encoding="utf-8")

    def test_the_template_client_stops_reconnecting_on_4003(self):
        source = self._source(TEMPLATE)
        self.assertIn("window.KaziAccessClose.handleClose(e.code", source)
        self.assertIn("if (window.KaziAccessClose && window.KaziAccessClose.handleClose(e.code", source)
        self.assertIn("setTimeout(connectWebSocket, 3000);", source)

    def test_the_live_page_loads_the_handler_and_our_wrapper(self):
        source = self._source(CHATBASE)
        self.assertIn("js/access-close.js", source)
        self.assertIn("js/reconnecting-websocket.js", source)
        self.assertIn("js/main.js", source)
        self.assertNotIn("reconnecting-websocket.min.js", source)

    def test_the_main_client_stops_reconnecting_on_4003(self):
        source = self._source(MAIN)
        self.assertIn("window.KaziAccessClose.handleClose(e.code", source)
        self.assertIn(
            "if (window.KaziAccessClose && window.KaziAccessClose.handleClose(e.code",
            source,
        )

    def test_the_shared_handler_stops_only_on_4003(self):
        source = self._source(ACCESS_CLOSE)
        self.assertIn("const CLOSE_CODE = 4003;", source)
        self.assertIn("You no longer have access to this room.", source)
        self.assertIn("if (code !== CLOSE_CODE) return false;", source)

    def test_a_1006_close_still_reconnects(self):
        source = self._source(ACCESS_CLOSE)
        self.assertIn("if (code !== CLOSE_CODE) return false;", source)
        self.assertNotIn("if (code === 1006) return true;", source)

    def test_the_reconnecting_wrapper_passes_the_code_and_honours_a_forced_close(self):
        source = self._source(RECONNECTING)
        self.assertIn("if (forcedClose) return;", source)
        self.assertIn("closed.code = event.code;", source)
        self.assertIn("closeEvent.code = event.code;", source)
