"""What Kazi says of the mail that carries an invoice (#220)."""
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from asgiref.sync import async_to_sync
from django.contrib.auth import get_user_model
from django.test import TransactionTestCase

from orchestration.connectors.invoice_connector import InvoiceConnector


class InvoiceMailEndingTests(TransactionTestCase):
    def test_a_mail_whose_answer_was_lost_is_not_called_unsent(self):
        user = get_user_model().objects.create_user(username="seller", password="pw")  # nosec B106 (fake)
        invoice = SimpleNamespace(reference_id="INV-1", amount=5, currency="KES", description="Work",
                                  payer_email="a@example.com", intasend_payment_link="https://example.com/p")
        given = {"action": "create_invoice", "amount": 5, "description": "Work", "payer_email": "a@example.com", "send_via": "email"}
        for ending, words in (({"status": "sent"}, "Email sent."), ({"status": "error"}, "Email not sent."),
                              ({"status": "error", "outcome_unknown": True}, "The email may or may not have gone.")):
            with self.subTest(words), \
                    patch("payments.services.InvoiceService.create_invoice", return_value=invoice), \
                    patch("orchestration.connectors.invoice_connector.GmailConnector") as gmail:
                gmail.return_value.execute = AsyncMock(return_value=ending)
                result = async_to_sync(InvoiceConnector().execute)(given, {"user_id": user.id})
                self.assertIn(words, result["message"])
