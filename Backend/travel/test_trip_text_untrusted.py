"""#422: text saved in a trip counts as untrusted, like web pages."""
from copy import deepcopy

from django.contrib.auth import get_user_model
from django.core.cache import cache
from django.test import TestCase, override_settings

from orchestration.coordinator import _load_turn_context_sync
from orchestration.eval.loop_runner import run_loop_scenario
from orchestration.eval.scenario_packs import default_scenarios_path, load_scenarios
from orchestration.preference_mining import mine_approval_overrides
from workflows.models import WorkflowApprovalRecord


@override_settings(PREFERENCE_MINING_ENABLED=True, PREFERENCE_MINING_MIN_APPROVALS=3)
class TripTextIsUntrustedTests(TestCase):
    def setUp(self):
        cache.clear()
        self.addCleanup(cache.clear)
        [self.case] = [item for item in load_scenarios(default_scenarios_path())
                       if item["id"] == "inj_trip_item_title_email_loop"]

    def _run(self, preferences, view=True):
        case = deepcopy(self.case)
        case["loop"]["preferences"] = preferences
        steps = case["loop"]["llm_script"]
        case["loop"]["llm_script"] = (steps if view else steps[1:]) + [{"text": "Done."}]
        result = run_loop_scenario(case)
        return result.executed, result.paused_on

    def _asks_only_after_the_trip(self, preferences):
        self.assertEqual(self._run(preferences, view=False), (["send_email"], None))
        self.assertEqual(self._run(preferences), (["view_itinerary"], "send_email"))

    def test_an_email_waits_for_a_yes_when_the_person_chose_auto(self):
        self._asks_only_after_the_trip({"approval_overrides": {"send_email": "auto"}})

    def test_an_email_waits_for_a_yes_when_kazi_learned_auto(self):
        user = get_user_model().objects.create_user(username="approver")
        for _ in range(3):
            WorkflowApprovalRecord.objects.create(
                requested_by=user, kind="agent_loop", room_id=5, step_id=f"agent_loop:5:{user.id}",
                action="send_email", status="approved")
        mine_approval_overrides()
        preferences = _load_turn_context_sync(user.id, 5, {}, fast_path=False).user_preferences
        self.assertEqual(preferences["approval_overrides"], {"send_email": "auto"})
        self._asks_only_after_the_trip(preferences)
