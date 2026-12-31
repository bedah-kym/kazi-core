"""Request addresses stay out of logs and error texts (#220).

The real connectors, the HTTP library and its own logging run here. Telegram is a small server on this machine;
the other services answer below the HTTP client.
"""
from __future__ import annotations

import json
import logging
import threading
from contextlib import contextmanager, nullcontext
from http.server import BaseHTTPRequestHandler, HTTPServer
from unittest.mock import patch

import httpx
from asgiref.sync import async_to_sync
from django.test import SimpleTestCase, override_settings

from orchestration.connectors import telegram_bot_connector
from orchestration.connectors.telegram_bot_connector import TelegramBotConnector
from orchestration.tool_executor import execute_tool
from orchestration.tool_router import CurrencyConnector, GiphyConnector, WeatherConnector

KEY = "fake-key-heron-5512"  # nosec B105 - test fixture
MESSAGE = ("send_telegram_message", {"chat_id": "5", "message": "hi"})
ACCEPTED = (200, json.dumps({"ok": True, "result": {"message_id": 42, "username": "kazi_bot"}}))
REFUSED = (400, json.dumps({"ok": False, "error_code": 400, "description": "Bad Request: chat not found"}))
BY_ADDRESS = (
    (WeatherConnector, "get_weather", {"city": "Nairobi"}, {"name": "Nairobi", "main": {"temp": 20}}),
    (GiphyConnector, "search_gif", {"query": "cat"}, {"data": [{"title": "cat", "images": {}}]}),
    (CurrencyConnector, "convert_currency", {"amount": 1},
     {"result": "success", "conversion_rate": 129, "conversion_result": 129}),
)


@contextmanager
def _everything_logged(root_level, *own_levels):
    """All that would reach a log, with tracebacks, when the root logger and the named ones stand at these levels."""
    lines, form = [], logging.Formatter("%(name)s %(message)s")
    handler = logging.Handler()
    handler.emit = lambda record: lines.append(form.format(record))
    levels = [("", root_level), *own_levels]
    before = [(name, logging.getLogger(name).level) for name, _ in levels]
    logging.getLogger().addHandler(handler)
    for name, level in levels:
        logging.getLogger(name).setLevel(level)
    try:
        yield lines
    finally:
        logging.getLogger().removeHandler(handler)
        for name, level in before:
            logging.getLogger(name).setLevel(level)


@override_settings(TELEGRAM_BOT_TOKEN=KEY, OPENWEATHER_API_KEY=KEY, GIPHY_API_KEY=KEY, EXCHANGE_RATE_API_KEY=KEY)
class RequestAddressTests(SimpleTestCase):
    LEVELS = ((logging.INFO,), (logging.DEBUG,), (logging.DEBUG, ("httpx", logging.DEBUG)))

    def setUp(self):
        test = self
        self.answer, self.paths = ACCEPTED, []

        class Telegram(BaseHTTPRequestHandler):
            def do_POST(self):
                self.rfile.read(int(self.headers["Content-Length"]))
                test.paths.append(self.path)
                status, body = test.answer
                self.send_response(status)
                self.end_headers()
                self.wfile.write(body.encode())

            def log_message(self, *args):
                pass

        server = HTTPServer(("127.0.0.1", 0), Telegram)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(thread.join, 5)
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        self._telegram_at(f"http://127.0.0.1:{server.server_port}")

    def _telegram_at(self, address):
        moved = patch.object(telegram_bot_connector, "TELEGRAM_API", address)
        moved.start()
        self.addCleanup(moved.stop)

    def _ask(self, connector, name, given):
        with patch("orchestration.tool_executor._get_connector_map", return_value={name: connector}):
            return async_to_sync(execute_tool)(name, given, {"user_id": 1, "room_id": 1})

    def _clean(self, lines, result):
        self.assertNotIn(KEY, "\n".join(lines))
        self.assertNotIn(KEY, json.dumps(result, default=str))

    def test_telegram(self):
        answers = ((ACCEPTED, "success"), (REFUSED, "error"), ((404, "<html>"), "error"), ((502, "<html>"), "error"))
        for levels in self.LEVELS:
            for answer, status in answers:
                for name, given in (MESSAGE, ("telegram_health", {})):
                    with self.subTest(levels=levels, answer=answer[0], action=name):
                        self.answer = answer
                        with _everything_logged(*levels) as lines:
                            result = self._ask(TelegramBotConnector(), name, given)
                        self.assertIn(KEY, self.paths[-1])
                        self.assertEqual(result["status"], status)
                        self._clean(lines, result)

    def test_a_refusal_still_says_why(self):
        self.answer = REFUSED
        self.assertEqual(self._ask(TelegramBotConnector(), *MESSAGE)["message"], "Bad Request: chat not found")

    def test_a_message_without_a_clear_answer_may_have_gone(self):
        def ask(case, answer=None, late=None):
            self.answer = answer
            post = patch.object(httpx.AsyncClient, "post", side_effect=late) if late else nullcontext()
            with self.subTest(case), post, _everything_logged(logging.DEBUG) as lines:
                result = self._ask(TelegramBotConnector(), *MESSAGE)
                self.assertEqual(result["status"], "error")
                self.assertIn("may or may not have gone", result["message"])
                self._clean(lines, result)

        for answer in ((502, "<html>"), (500, REFUSED[1]), (200, "<html>"), (200, "{}"), (200, "[]")):
            ask(answer, answer=answer)
        for late in (httpx.ReadTimeout("late"), httpx.ReadError("cut")):
            ask(repr(late), late=late)

    def test_a_refusal_without_words_gives_its_number(self):
        self.answer = (404, "<html>")
        self.assertIn("HTTP 404", self._ask(TelegramBotConnector(), *MESSAGE)["message"])

    def test_a_message_id_that_is_no_number_is_named(self):
        for name, given in (("edit_telegram_message", {"text": "new"}), ("delete_telegram_message", {})):
            with self.subTest(name):
                result = self._ask(TelegramBotConnector(), name, {"chat_id": "5", "message_id": "abc", **given})
                self.assertEqual((result["status"], self.paths), ("error", []))
                self.assertIn("message_id must be a number", result["message"])

    def test_a_telegram_that_cannot_be_reached_is_named_without_its_address(self):
        self._telegram_at("http://127.0.0.1:1")
        for name, given in (MESSAGE, ("telegram_health", {})):
            with self.subTest(name), _everything_logged(logging.DEBUG) as lines:
                result = self._ask(TelegramBotConnector(), name, given)
                self.assertEqual(result["status"], "error")
                self.assertIn("Telegram could not be reached", result["message"])
                self._clean(lines, result)

    def test_an_unexpected_error_is_named_without_its_text(self):
        for name, given in (MESSAGE, ("telegram_health", {})):
            broken = patch.object(httpx.AsyncClient, "post", side_effect=RuntimeError(f"no route to /bot{KEY}/x"))
            with self.subTest(name), broken, _everything_logged(logging.DEBUG) as lines:
                result = self._ask(TelegramBotConnector(), name, given)
                self.assertEqual(result["status"], "error")
                self.assertRegex(result["message"], r"^The Telegram (action|check) failed \(RuntimeError\)\.$")
                self._clean(lines, result)
                self.assertIn("RuntimeError", "\n".join(lines))

    def test_the_other_services_too(self):
        for connector, name, given, body in BY_ADDRESS:
            answers = ((httpx.Response(200, json=body), "success"), (httpx.Response(401, text="no"), "error"),
                       (httpx.ReadTimeout("late"), "error"))
            for levels in self.LEVELS:
                for answer, status in answers:
                    asked = []

                    async def reply(transport, request, answer=answer, asked=asked):
                        asked.append(str(request.url))
                        if isinstance(answer, Exception):
                            raise answer
                        return answer

                    with self.subTest(name, levels=levels, answer=repr(answer)), \
                            patch.object(httpx.AsyncHTTPTransport, "handle_async_request", new=reply), \
                            _everything_logged(*levels) as lines:
                        result = self._ask(connector(), name, given)
                        self.assertIn(KEY, asked[0])
                        self.assertEqual(result["status"], status)
                        self._clean(lines, result)
