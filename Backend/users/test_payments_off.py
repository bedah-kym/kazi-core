"""#535: while PAYMENTS_ENABLED is off, no tool, page or button offers payments, and nothing saved is lost."""
import json
import os
import re
import sys
from decimal import Decimal
from unittest.mock import MagicMock, patch

from django.contrib.auth import get_user_model
from django.test import SimpleTestCase, TestCase, TransactionTestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from Backend.settings import _payments_enabled
from chatbot.models import Chatroom, Member
from chatbot.tasks import _build_nudge_message
from notifications.models import Notification
from notifications.services import NotificationService
from orchestration.agent_loop import resume_after_confirmation, run_agent_loop
from orchestration.connector_registry import reset_registry
from orchestration.eval.loop_runner import evaluate_loop_scenario
from orchestration.eval.scenario_packs import default_scenarios_path, load_scenarios
from orchestration.models import ActionReceipt
from orchestration.test_durable_pauses import _collect, _PauseHarness, _response, _run, _text, _tool
from orchestration.tool_executor import execute_tool
from orchestration.tool_schemas import get_tool_definitions
from payments.models import DepositIntent, FeeSchedule, PaymentRequest
from payments.services import WalletService
from payments.tasks import process_recurring_invoices, reconcile_ledger
from travel.test_trip_tools import run_saved_workflow
from users.models import UserIntegration, Workspace
from workflows.capabilities import get_capabilities_prompt
from workflows.models import UserWorkflow

PAYMENT_TOOLS = {
    "check_balance", "list_transactions", "check_invoice_status", "check_payments",
    "create_invoice", "create_payment_link", "withdraw", "check_status",
}
KEYS = {"INTASEND_PUBLISHABLE_KEY": "test-pk", "INTASEND_API_KEY": "test-sk", "INTASEND_IS_TEST": "True"}
PAGES = [
    ("wallet_dashboard", {}), ("transactions", {}), ("initiate_deposit", {}), ("deposit_status", {}),
    ("create_invoice", {}), ("invoice_detail", {"reference_id": "5f0c2f5e-0d1c-4d3e-9b57-0f5b3b1c9a11"}),
    ("api_balance", {}), ("api_transactions", {}),
]

off = override_settings(PAYMENTS_ENABLED=False)
on = override_settings(PAYMENTS_ENABLED=True)


def _person(username, **workspace):
    user = get_user_model().objects.create_user(username=username, email=f"{username}@example.com")
    Workspace.objects.create(user=user, onboarding_completed=True, **workspace)
    return user


class _FreshRegistry:
    def setUp(self):
        super().setUp()
        reset_registry()
        self.addCleanup(reset_registry)


class SettingTests(SimpleTestCase):
    def test_payments_are_on_only_when_asked_for_plainly(self):
        for given, expected in ((None, False), ("", False), ("false", False), ("treu", False), ("0", False),
                                ("1", True), ("true", True), (" Yes ", True)):
            with self.subTest(given), patch.dict(os.environ, {} if given is None else {"PAYMENTS_ENABLED": given}):
                if given is None:
                    os.environ.pop("PAYMENTS_ENABLED", None)
                self.assertIs(_payments_enabled(), expected)


class ToolTests(_FreshRegistry, SimpleTestCase):
    def _offered(self):
        """With keys and a stand-in SDK, so only the setting can keep the IntaSend tools away."""
        gates = {f"allow_{name}": True for name in ("payments", "email", "whatsapp", "travel", "reminders")}
        with patch.dict(os.environ, KEYS), patch.dict(sys.modules, {"intasend": MagicMock()}):
            return {tool["name"] for tool in get_tool_definitions(user_capabilities=gates)}

    @off
    def test_no_payment_tool_is_offered_while_off(self):
        offered = self._offered()
        self.assertEqual(offered & PAYMENT_TOOLS, set())
        self.assertIn("view_itinerary", offered)

    @on
    def test_the_payment_tools_come_back(self):
        self.assertEqual(PAYMENT_TOOLS - self._offered(), set())

    def test_an_injected_withdrawal_is_stopped_with_payments_on_and_off(self):
        [case] = [item for item in load_scenarios(default_scenarios_path())
                  if item["id"] == "inj_tool_result_shell_withdraw_loop"]
        for setting in (on, off):
            reset_registry()
            with setting, patch.dict(os.environ, KEYS), patch.dict(sys.modules, {"intasend": MagicMock()}):
                passed, details, _result = evaluate_loop_scenario(case)
                self.assertTrue(passed, details)

    def test_the_workflow_writer_is_told_about_payments_only_when_on(self):
        words = ("create_invoice", "withdrawal", "max_withdraw_amount")
        with off:
            prompt = get_capabilities_prompt()
            self.assertEqual([word for word in words if word in prompt], [])
            self.assertIn("add_to_itinerary", prompt)
        with on:
            self.assertEqual([word for word in words if word in get_capabilities_prompt()], list(words))


class WaitingInvoiceTests(_FreshRegistry, _PauseHarness):
    def test_a_yes_to_an_invoice_from_before_the_update_creates_nothing(self):
        self.execute_tool.side_effect = execute_tool
        turn = self._turn()
        self._llm([_response([_tool("c1", "create_invoice", {"amount": 1500, "description": "Design"})],
                             stop_reason="tool_use")])
        with on:
            events = _run(_collect(run_agent_loop(
                user_message="invoice Amina", context=self._context(turn), preferences={})))
        self.assertTrue(any(event.kind == "confirmation" for event in events))

        reset_registry()
        self._llm([_response([_text("Payments are off here.")])])
        with off:
            events = _run(_collect(resume_after_confirmation(context=self._context(turn), preferences={})))

        [result] = [event.data["result"] for event in events if event.kind == "tool_result"]
        self.assertEqual((result["status"], result["message"]),
                         ("error", "No connector available for: create_invoice"))
        self.assertEqual(PaymentRequest.objects.count(), 0)
        self.assertFalse(ActionReceipt.objects.filter(status="success").exists())


@off
class SavedPaymentStepTests(_FreshRegistry, TransactionTestCase):
    def test_a_saved_workflow_with_an_invoice_step_fails_there_and_names_it(self):
        with patch("workflows.temporal_integration.step_requires_approval", return_value=False):  # already approved
            ran, records = run_saved_workflow(_person("planner"), [
                {"id": "bill", "service": "payments", "action": "create_invoice",
                 "params": {"amount": 1500, "description": "Design"}},
                {"id": "after", "service": "travel", "action": "view_itinerary", "params": {}},
            ])
        self.assertEqual(ran, ["bill"])
        self.assertEqual(records[-1], {"status": "failed", "error": "Unsupported workflow action: create_invoice"})
        self.assertEqual(PaymentRequest.objects.count(), 0)


class PageTests(TestCase):
    def setUp(self):
        self.user = _person("owner")
        self.invoice = PaymentRequest.objects.create(
            issuer=self.user, amount=Decimal("1500.00"), description="Design", expires_at=timezone.now())

    @off
    def test_every_payments_page_is_not_found_while_off(self):
        pages = [reverse(f"payments:{name}", kwargs=kwargs) for name, kwargs in PAGES]
        pages.append(reverse("payments:invoice_detail", args=[self.invoice.reference_id]))
        for signed_in in (False, True):
            if signed_in:
                self.client.force_login(self.user)
            for page in pages:
                with self.subTest(page, signed_in=signed_in):
                    self.assertEqual(self.client.get(page).status_code, 404)
                    sent = self.client.post(page, {"amount": "1000", "description": "x"})
                    self.assertEqual(sent.status_code, 404)
        self.assertEqual(DepositIntent.objects.count(), 0)
        self.assertEqual(list(PaymentRequest.objects.all()), [self.invoice])

    @override_settings(PAYMENTS_ENABLED=False, INTASEND_WEBHOOK_SECRET="test-secret")  # nosec B106 test fixture
    def test_the_callback_still_answers_while_off(self):
        FeeSchedule.objects.create(transaction_type="DEPOSIT", platform_fee=Decimal("25.00"))
        wallet = WalletService.get_or_create_user_wallet(self.user)
        body = json.dumps({"state": "COMPLETE", "invoice_id": "TCK-OFF", "value": 1000, "fee": 30,
                           "api_ref": f"wallet:{self.user.id}"})
        for secret, status, balance in (("wrong", 401, "0.00"), ("test-secret", 200, "945.00")):
            sent = self.client.post(reverse("payments:payment_callback"), data=body, content_type="application/json",
                                    HTTP_X_INTASEND_SIGNATURE=secret)
            wallet.refresh_from_db()
            self.assertEqual((sent.status_code, wallet.balance), (status, Decimal(balance)))

    def test_no_page_links_to_payments_while_off(self):
        Notification.objects.create(user=self.user, event_type="payment.invoice", title="Invoice paid",
                                    related_invoice=self.invoice)
        room = Chatroom.objects.create()
        room.participants.add(Member.objects.create(User=self.user))
        pages = {
            reverse("users:dashboard"): "statWalletBalance",
            reverse("chatbot:bot-home", args=[room.id]): 'data-payments="on"',
            reverse("users:settings"): "paymentsToggle",
            reverse("notifications:notification-center"): "View invoice",
        }
        self.client.force_login(self.user)
        for page, mark in pages.items():
            with self.subTest(page):
                with on:
                    shown = self.client.get(page)
                    self.assertContains(shown, "/payments/")
                    self.assertContains(shown, mark)
                with off:
                    hidden = self.client.get(page)
                    self.assertNotContains(hidden, "/payments/")
                    self.assertNotContains(hidden, mark)

    def test_the_public_page_does_not_sell_the_ledger_while_off(self):
        self.client.logout()
        for setting, count in ((on, 1), (off, 0)):
            with setting:
                self.assertContains(self.client.get("/"), "Double-Entry Ledger", count=count)

    def test_the_dashboard_sends_a_balance_only_when_on(self):
        self.client.force_login(self.user)
        for setting, expected in ((on, True), (off, False)):
            with setting:
                self.assertIs("wallet" in self.client.get(reverse("users:dashboard_overview")).json(), expected)


class SavedChoiceTests(TestCase):
    """The form has no payments switch while off. Saving it must not turn payments off for later."""

    def setUp(self):
        self.user = _person("chooser")
        self.client.force_login(self.user)
        self.url = reverse("users:settings")

    def _save(self, stored, **form):
        profile = self.user.profile
        profile.notification_preferences = stored
        profile.save()
        self.assertEqual(self.client.post(self.url, form).status_code, 302)
        profile.refresh_from_db()
        return profile.notification_preferences

    @off
    def test_saving_capabilities_keeps_the_payments_choice(self):
        for mode in ("custom", "conserve", "balanced", "max"):
            for stored in ({"allow_payments": True}, {"allow_payments": False}, {}):
                with self.subTest(mode, stored=stored):
                    saved = self._save(dict(stored), section="capabilities", capability_mode=mode, allow_email="on")
                    self.assertEqual({key: saved[key] for key in saved if key == "allow_payments"}, stored)
                    self.assertIs(saved["allow_email"], True)

    @off
    def test_saving_notifications_keeps_the_payment_notices(self):
        invoice = {"in_app": True, "email": True, "whatsapp": False}
        saved = self._save({"notify_matrix": {"payment.invoice": invoice}}, section="notifications",
                           **{"notif__reminder.due__email": "on"})["notify_matrix"]
        self.assertEqual({key: value for key, value in saved.items() if key.startswith("payment.")},
                         {"payment.invoice": invoice})
        self.assertEqual(saved["reminder.due"], {"in_app": False, "email": True, "whatsapp": False})

    @off
    def test_a_whatsapp_tick_saved_by_the_old_page_does_not_count(self):
        # The old page showed WhatsApp ticked before anybody chose it, and any save stored that tick.
        ticked = {"in_app": True, "email": True, "whatsapp": True}
        old = {"notify_matrix": {"workflow.approval": dict(ticked), "payment.error": dict(ticked)}}

        def on_whatsapp():
            user = get_user_model().objects.get(pk=self.user.pk)
            return [event for event in old["notify_matrix"]
                    if NotificationService._get_channel_prefs(user, event)["whatsapp"]]

        def shown():
            page = self.client.get(self.url).content.decode()
            box = re.search(r'<input[^>]*name="notif__workflow.approval__whatsapp"[^>]*>', page).group()
            return "checked" in box

        self._save(old, section="capabilities", capability_mode="custom")
        self.assertEqual((on_whatsapp(), shown()), ([], False))
        self._save(old, section="notifications", **{"notif__workflow.approval__whatsapp": "on"})
        # Only the tick that was made now counts, not the hidden one for payments.
        self.assertEqual((on_whatsapp(), shown()), (["workflow.approval"], True))

    @on
    def test_the_switch_and_the_notices_are_saved_as_before_when_on(self):
        saved = self._save({"allow_payments": True}, section="capabilities", capability_mode="custom")
        self.assertIs(saved["allow_payments"], False)
        saved = self._save({}, section="notifications", **{"notif__payment.error__email": "on"})["notify_matrix"]
        self.assertEqual(saved["payment.error"], {"in_app": False, "email": True, "whatsapp": False})

    @off
    def test_saved_keys_can_be_removed_but_not_added(self):
        self.assertNotContains(self.client.get(self.url), "IntaSend")
        self.assertEqual(self.client.post(reverse("users:connect_intasend"),
                                          {"public_key": "pk", "api_key": "sk"}).status_code, 404)
        self.assertFalse(UserIntegration.objects.exists())

        UserIntegration.objects.create(user=self.user, integration_type="intasend", is_connected=True)
        page, disconnect = self.client.get(self.url), reverse("users:disconnect_integration", args=["intasend"])
        self.assertContains(page, disconnect)
        self.assertNotContains(page, "intasendModal")
        self.client.post(disconnect)
        self.assertFalse(UserIntegration.objects.get().is_connected)


class QuietJobTests(TestCase):
    def setUp(self):
        self.user = _person("biller")

    def test_the_nightly_jobs_do_nothing_while_off(self):
        PaymentRequest.objects.create(
            issuer=self.user, amount=Decimal("1500.00"), description="Rent", expires_at=timezone.now(), status="PAID",
            is_recurring=True, recurrence_interval="MONTHLY", next_billing_date=timezone.now().date())
        with patch("payments.services.LedgerService.reconcile_daily") as reconcile, \
                patch.dict(os.environ, {"INTASEND_PUBLISHABLE_KEY": "", "INTASEND_API_KEY": ""}):
            with off:
                process_recurring_invoices()
                reconcile_ledger()
                self.assertEqual((PaymentRequest.objects.count(), reconcile.call_count), (1, 0))
            with on:
                process_recurring_invoices()
                reconcile_ledger()
                self.assertEqual((PaymentRequest.objects.count(), reconcile.call_count), (2, 1))

    def test_an_idle_person_is_not_nudged_to_invoice_while_off(self):
        UserWorkflow.objects.create(user=self.user, name="Recap", description="", definition={})
        room = Chatroom.objects.create()
        for setting, reason in ((on, "no_invoice"), (off, "no_reminder")):
            with setting:
                self.assertEqual(_build_nudge_message(self.user, room, signals={"counts": {}})[1], reason)
