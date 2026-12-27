"""Workflow runtime helpers for approval, replay, and operator summaries."""
from __future__ import annotations

import hashlib
import json
from typing import Any, Dict, List, Optional, Tuple

from orchestration.action_catalog import get_action_definition, is_high_risk_action, resolve_action_alias
from orchestration.action_receipts import requires_confirmation

from .utils import can_read_condition, get_context_value, names_read_by, template_paths


APPROVAL_TIMEOUT_POLICIES = {"cancel", "continue", "fail"}

# What a run itself puts beside the results of its steps.
_RUN_NAMES = {"trigger", "workflow", "user_id", "room_id", "execution_id", "preferences"}


def get_step_id(step: Dict[str, Any], index: int = 0) -> str:
    return str(step.get("id") or step.get("action") or f"step_{index + 1}")


def _readable_step(step: Dict[str, Any], name: str) -> Dict[str, Any]:
    """The step as the run and its approval read it: details under ``params``, and the service of its action."""
    step = dict(step)
    if step.get("id") is not None:
        step["id"] = str(step["id"])  # results are looked up by text: {{1.title}}
    params, parameters = step.get("params"), step.pop("parameters", None)
    if parameters is None:
        parameters = params
    if params and parameters and params != parameters:
        raise ValueError(f"Step '{name}' has both 'params' and 'parameters'. Put all its details in 'params'.")
    if params is not None or parameters is not None:
        step["params"] = params or parameters
        if not isinstance(step["params"], dict):
            raise ValueError(f"The 'params' of step '{name}' must be an object.")
    service = (get_action_definition(step.get("action")) or {}).get("service")
    if service and not step.get("service"):
        step["service"] = service
    if step.get("condition") is not None and not can_read_condition(step["condition"]):
        raise ValueError(
            f"The 'condition' of step '{name}' cannot be read. "
            "Write it as text that only compares values, for example: weather.status == 'success'."
        )
    return step


def _refuse_results_that_are_not_there(steps: List[Dict[str, Any]]) -> None:
    places = {get_step_id(step, index): index for index, step in enumerate(steps)}
    for name, index in places.items():
        for wanted in sorted(names_read_by(steps[index]) - _RUN_NAMES):
            if wanted not in places:
                capital = " Write True and False with a capital letter." if wanted in ("true", "false") else ""
                raise ValueError(
                    f"Step '{name}' uses '{wanted}', but no step has that name. "
                    f"The steps are: {', '.join(list(places)[:20])}.{capital}"
                )
            if places.get(wanted, -1) >= index:
                raise ValueError(
                    f"Step '{name}' uses the result of '{wanted}', which has not run by then. "
                    f"Put the step it needs before '{name}', and give each step an 'id' of its own."
                )


def own_step_names(definition: Dict[str, Any]) -> Dict[str, Any]:
    """Make the steps of a new workflow ready to save, or raise ValueError with the reason.

    A step whose name is taken gets a number: results are kept by name, so the later one would replace the earlier.
    """
    steps = []
    for index, step in enumerate(definition.get("steps") or []):
        if not isinstance(step, dict):
            raise ValueError(f"Step {index + 1} must be an object with an 'action' and its 'params'.")
        steps.append(_readable_step(step, get_step_id(step, index)))
    names = [get_step_id(step, index) for index, step in enumerate(steps)]
    chosen = {name for step, name in zip(steps, names) if step.get("id")}
    taken, seen = set(names), set()
    for step, name in zip(steps, names):
        if name in seen or (name in chosen and not step.get("id")):
            number = 2
            while f"{name}_{number}" in taken:
                number += 1
            name = step["id"] = f"{name}_{number}"
            taken.add(name)
        seen.add(name)
    _refuse_results_that_are_not_there(steps)
    return {**definition, "steps": steps}


def step_requires_approval(step: Dict[str, Any]) -> bool:
    action = resolve_action_alias(step.get("action"))
    return bool(step.get("requires_approval")) or is_high_risk_action(action) or requires_confirmation(action)


def get_approval_timeout_minutes(step: Dict[str, Any], default: int = 60) -> int:
    value = step.get("approval_timeout_minutes", default)
    try:
        value = int(value)
    except (TypeError, ValueError):
        return default
    return max(1, value)


def get_timeout_policy(step: Dict[str, Any], default: str = "cancel") -> str:
    policy = str(step.get("on_timeout") or default).strip().lower()
    return policy if policy in APPROVAL_TIMEOUT_POLICIES else default


def get_step_timeout_seconds(step: Dict[str, Any], default: int = 300) -> int:
    value = step.get("timeout_seconds", default)
    try:
        value = int(value)
    except (TypeError, ValueError):
        return default
    return max(5, value)


def get_step_max_attempts(step: Dict[str, Any], default: int = 3) -> int:
    value = step.get("max_attempts", default)
    try:
        value = int(value)
    except (TypeError, ValueError):
        return default
    return max(1, value)


def comes_from_a_step(value: Any, context: Dict[str, Any]) -> bool:
    """Whether a param is written with results of earlier steps only, not with what the run itself knows."""
    names = {path.split(".")[0] for path in template_paths(value)}
    return bool(names) and all(name in context and name not in _RUN_NAMES for name in names)


def missing_result_field(params: Any, context: Dict[str, Any]) -> str:
    """Why a template would give nothing: the step it names ran well but gave back no such field. Else ""."""
    for path in sorted(template_paths(params)):
        name, *fields = path.split(".")
        result = context.get(name)
        if name in _RUN_NAMES or not isinstance(result, dict):
            continue
        never_ran = result.get("status") in ("rejected", "timed_out")  # its approval
        if never_ran or step_failure(result):
            continue
        value: Any = result
        for field in fields:
            if not isinstance(value, dict) or field not in value:
                known = ", ".join(sorted(str(key) for key in result)[:20])
                return f"Step '{name}' gave back no '{'.'.join(fields)}'. It gave back: {known}."
            value = value[field]
    return ""


def step_failure(result: Any) -> str:
    """The error a step returned, or "" when it did not fail. Receipts use the same rule."""
    if not isinstance(result, dict):
        return ""
    if result.get("status") in ("error", "failed") or result.get("error"):
        return str(result.get("error") or result.get("message") or "The step returned an error.")
    return ""


# Low risk, but someone sees the result each time: a test run or a replay must not put it in the chat again.
_SEEN_BY_PEOPLE = {"generate_speech"}


def is_step_safe_to_replay(step: Dict[str, Any]) -> bool:
    action = resolve_action_alias(step.get("action"))
    if action in _SEEN_BY_PEOPLE:
        return False
    # Honor explicit step-level overrides — both True AND False. The previous
    # `if bool(step.get("safe_to_replay")): return True` only honored True,
    # silently ignoring `safe_to_replay: false` (v0.4.1 Bug #2A).
    explicit = step.get("safe_to_replay")
    if explicit is not None:
        return bool(explicit)
    return not is_high_risk_action(action) and not requires_confirmation(action)


def get_replayable_slice(
    workflow_definition: Dict[str, Any],
    *,
    from_step_id: Optional[str] = None,
) -> Tuple[bool, Optional[str], List[Dict[str, Any]]]:
    steps = list(workflow_definition.get("steps") or [])
    if not steps:
        return False, "Workflow has no steps to replay.", []

    start_index = 0
    if from_step_id:
        for idx, step in enumerate(steps):
            if get_step_id(step, idx) == from_step_id:
                start_index = idx
                break
        else:
            return False, f"Unknown replay step '{from_step_id}'.", []

    replay_steps = steps[start_index:]
    unsafe = [get_step_id(step, idx + start_index) for idx, step in enumerate(replay_steps) if not is_step_safe_to_replay(step)]
    if unsafe:
        joined = ", ".join(unsafe[:3])
        return False, f"Replay is blocked because these steps are not safe to replay: {joined}.", []

    return True, None, replay_steps


def resolve_step_idempotency_key(step: Dict[str, Any], context: Dict[str, Any]) -> Optional[str]:
    source = str(step.get("idempotency_key_source") or "").strip()
    if not source:
        return None

    if source in {"workflow", "workflow.id"}:
        raw_value = get_context_value("workflow.id", context)
    elif source == "trigger":
        raw_value = context.get("trigger")
    elif source == "execution":
        raw_value = context.get("execution_id")
    else:
        raw_value = get_context_value(source, context)

    if raw_value is None:
        return None

    payload = {
        "step_id": get_step_id(step),
        "source": source,
        "value": raw_value,
    }
    digest = hashlib.sha256(json.dumps(payload, sort_keys=True, default=str).encode("utf-8")).hexdigest()
    return digest[:32]


def collect_receipt_ids(result: Optional[Dict[str, Any]]) -> List[int]:
    if not isinstance(result, dict):
        return []
    receipt = result.get("receipt") or {}
    receipt_id = receipt.get("id")
    if isinstance(receipt_id, int):
        return [receipt_id]
    return []


def build_result_summary(result: Optional[Dict[str, Any]], max_steps: int = 4) -> str:
    if not isinstance(result, dict):
        return "No workflow output was recorded."

    lines: List[str] = []
    for key, value in result.items():
        if key in {"trigger", "workflow", "user_id", "preferences", "execution_id"}:
            continue
        if not isinstance(value, dict):
            continue
        status = value.get("status")
        if isinstance(value.get("results"), list):
            count = len(value.get("results") or [])
            lines.append(f"{key}: returned {count} result(s)")
        elif status == "success":
            message = value.get("message") or "completed successfully"
            lines.append(f"{key}: {message}")
        elif status in {"error", "failed", "timed_out", "rejected"}:
            message = value.get("error") or value.get("message") or status
            lines.append(f"{key}: {message}")
        elif status:
            lines.append(f"{key}: {status}")
        if len(lines) >= max_steps:
            break

    return "\n".join(lines) if lines else "Workflow completed without structured step output."


def build_failure_summary(
    *,
    step_id: Optional[str],
    error_message: str,
    waiting_on: str = "",
) -> Tuple[str, str]:
    label = step_id or "workflow"
    error_message = (error_message or "").strip() or "Unknown failure"
    summary = f"{label} failed: {error_message}"
    if waiting_on == "approval":
        return summary, "Review the approval request, then rerun from the blocked step if the step is replay-safe."
    lowered = error_message.lower()
    if "timeout" in lowered:
        return summary, "Increase the step timeout or rerun from the failed step after confirming the external service is healthy."
    if "blocked" in lowered or "policy" in lowered:
        return summary, "Update the workflow policy or step parameters before rerunning."
    if "option" in lowered or "search first" in lowered:
        return summary, "Add a discovery step before this action so the workflow has the required context."
    return summary, "Inspect the execution detail, adjust the step parameters, and rerun if the step is replay-safe."


def build_suggestions_for_step(step: Dict[str, Any], outcome: str) -> List[Dict[str, Any]]:
    action = resolve_action_alias(step.get("action"))
    step_id = get_step_id(step)
    suggestions: List[Dict[str, Any]] = []

    if action == "withdraw" and not bool(step.get("requires_approval")):
        suggestions.append({
            "suggestion_type": "approval_rule",
            "title": "Always ask before withdraw",
            "summary": "Require a durable human approval before this withdrawal step runs.",
            "proposed_changes": {"step_id": step_id, "requires_approval": True},
        })

    if action == "send_email":
        suggestions.append({
            "suggestion_type": "summary_before_email",
            "title": "Send summary before email",
            "summary": "Add or reuse a summary step so emails contain clearer operator-facing context.",
            "proposed_changes": {"step_id": step_id, "hint": "prepend_summary"},
        })

    if outcome in {"rejected", "failed"}:
        suggestions.append({
            "suggestion_type": "skip_step",
            "title": "Skip this step next time",
            "summary": "Convert this step to a conditional or remove it from future workflow revisions.",
            "proposed_changes": {"step_id": step_id, "hint": "review_or_remove"},
        })

    return suggestions
