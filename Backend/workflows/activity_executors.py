"""Activity executors for workflow steps.

Workflow steps execute through the same connector registry the agent loop
uses (`orchestration.connector_registry.discover_connectors`), so there is a
single source of truth for action -> connector resolution. Workflow-specific
concerns (idempotency, receipts, capability gates, dependency resolution,
withdraw policy, email summary) are layered on top.
"""
import json
from decimal import Decimal
from typing import Dict, Any, Optional
from django.conf import settings

from orchestration.llm_client import get_llm_client
from orchestration.action_receipts import attach_receipt_to_result, record_action_receipt, should_record_receipt
from orchestration.action_catalog import (
    get_action_definition,
    get_capability_gate,
    get_required_params,
    resolve_action_alias,
)
from orchestration.security_policy import SENSITIVE_CAPABILITY_GATES, should_block_action, sanitize_parameters

from .capability_manifest import capability_for_step
from .runtime import comes_from_a_step, missing_result_field, resolve_step_idempotency_key
from .utils import resolve_parameters

_AUTO_EMAIL_SUMMARY_TOKEN = "__AUTO_SUMMARY__"  # nosec B105 — sentinel marker, not a credential
_OPTION_PARAM_HINTS = ("item_id", "option", "selection")

# Actions that are connector-level tools (invoked via the router/agent loop,
# not through workflow steps). They don't need workflow executor mappings.
_CONNECTOR_ONLY_ACTIONS = {
    "send_telegram_message",
    "send_telegram_media",
    "send_telegram_keyboard",
    "edit_telegram_message",
    "delete_telegram_message",
    "telegram_health",
}


def _normalize_depends_on(value: Any) -> list:
    if isinstance(value, str):
        return [value.strip()] if value.strip() else []
    if isinstance(value, list):
        return [item.strip() for item in value if isinstance(item, str) and item.strip()]
    return []


def _dependency_ready(dep_id: str, context: Dict[str, Any]) -> bool:
    if dep_id not in context:
        return False
    result = context.get(dep_id)
    if isinstance(result, dict) and result.get("status") == "error":
        return False
    return True


def _has_prior_results(context: Dict[str, Any], allowed_steps: Optional[list] = None) -> bool:
    for key, value in context.items():
        if key in ("trigger", "workflow", "user_id"):
            continue
        if allowed_steps and key not in allowed_steps:
            continue
        if not isinstance(value, dict):
            continue
        results = value.get("results")
        if isinstance(results, list) and results:
            return True
    return False


def _needs_option_context(params: Any) -> bool:
    """Whether a step names an option by a number."""
    for key, value in (params if isinstance(params, dict) else {}).items():
        if key in _OPTION_PARAM_HINTS or key.endswith("_id"):
            if isinstance(value, int):
                return True
            if isinstance(value, str) and value.strip().isdigit():
                return True
    return False


def _format_result_item(item: Dict[str, Any]) -> str:
    if "flight_number" in item:
        return (
            f"{item.get('flight_number')} {item.get('departure_time')}→{item.get('arrival_time')} "
            f"KES {item.get('price_ksh')} ({item.get('stops', 0)} stops)"
        )
    if "name" in item and "price_ksh" in item:
        return f"{item.get('name')} KES {item.get('price_ksh')} rating {item.get('rating', 'N/A')}"
    if "company" in item and "departure_time" in item:
        return (
            f"{item.get('company')} {item.get('departure_time')}→{item.get('arrival_time')} "
            f"KES {item.get('price_ksh')}"
        )
    if "vehicle_type" in item:
        return (
            f"{item.get('vehicle_type')} {item.get('capacity', '')} seats "
            f"KES {item.get('price_ksh')}"
        )
    if "title" in item:
        return str(item.get("title"))
    return str(item)


def _collect_summary_payload(context: Dict[str, Any]) -> Dict[str, Any]:
    payload = {"steps": []}
    for key, value in context.items():
        if key in ("trigger", "workflow", "user_id"):
            continue
        if not isinstance(value, dict):
            continue
        results = value.get("results")
        metadata = value.get("metadata") or {}
        if isinstance(results, list):
            compact_results = results[:5]
            payload["steps"].append({
                "step": key,
                "metadata": metadata,
                "results": compact_results,
            })
        elif value.get("status") or value.get("message"):
            payload["steps"].append({
                "step": key,
                "status": value.get("status"),
                "message": value.get("message"),
            })
    return payload


def _fallback_summary_text(payload: Dict[str, Any]) -> str:
    lines = []
    for step in payload.get("steps", []):
        step_name = step.get("step", "step")
        lines.append(f"{step_name}:")
        results = step.get("results") or []
        if results:
            for item in results[:5]:
                if isinstance(item, dict):
                    lines.append(f"- {_format_result_item(item)}")
                else:
                    lines.append(f"- {item}")
        else:
            status = step.get("status") or "completed"
            message = step.get("message") or ""
            lines.append(f"- {status} {message}".strip())
    if not lines:
        return "Here are the results you requested. (No structured results were returned.)"
    return "\n".join(lines)


async def _build_email_summary(context: Dict[str, Any]) -> str:
    payload = _collect_summary_payload(context)
    if not payload.get("steps"):
        return "Here are the results you requested. (No structured results were returned.)"

    llm = get_llm_client()
    system_prompt = (
        "You are writing a short plain-text email to a user summarizing workflow results. "
        "Be concise, friendly, and keep it under 200 words. Use bullet points for results."
    )
    user_prompt = json.dumps(payload)
    try:
        summary = await llm.generate_text(
            system_prompt=system_prompt,
            user_prompt=user_prompt,
            temperature=0.3,
            max_tokens=300,
        )
        summary = (summary or "").strip()
        return summary or _fallback_summary_text(payload)
    except Exception:
        return _fallback_summary_text(payload)


def _enforce_withdraw_policy(params: Dict[str, Any], context: Dict[str, Any]) -> str:
    policy = (context.get('workflow') or {}).get('policy') or {}
    allowed_numbers = policy.get('allowed_phone_numbers') or []
    max_amount = policy.get('max_withdraw_amount')

    if not allowed_numbers or max_amount is None:
        return "Withdrawals require workflow policy with allowed_phone_numbers and max_withdraw_amount"

    try:
        amount = Decimal(str(params.get('amount')))
    except Exception:
        return "Invalid withdrawal amount"

    try:
        max_amount = Decimal(str(max_amount))
    except Exception:
        return "Invalid policy max_withdraw_amount"

    if amount > max_amount:
        return f"Withdrawal amount exceeds policy max ({max_amount})"

    if amount > settings.WORKFLOW_WITHDRAW_MAX:
        return f"Withdrawal amount exceeds system max ({settings.WORKFLOW_WITHDRAW_MAX})"

    phone_number = str(params.get('phone_number') or '')
    if phone_number not in allowed_numbers:
        return "Withdrawal phone number not in allowlist"

    return ""


def _wrong_service(action: str, service: str, action_def: Dict[str, Any]) -> str:
    """Guard against mismatched service/action pairs in user-provided workflow JSON."""
    canonical_service = str(action_def.get("service") or "").lower()
    service_aliases = {"mailgun": "gmail"}
    normalized_service = service_aliases.get(service, service)
    if normalized_service and canonical_service and normalized_service != canonical_service:
        return f"Action '{action}' is not valid for service '{service}'."
    return ""


def _is_set_up(action: str, connectors: Dict[str, Any]) -> bool:
    """Search and speech are listed on every install, and say only when called that nothing is behind them."""
    if action == "search_info":
        from orchestration.tool_router import search_backend_available

        return search_backend_available()
    if action == "generate_speech":
        return action in connectors and connectors[action].is_set_up()
    return action in connectors


def why_it_cannot_run(step: Dict[str, Any]) -> str:
    """Why this step cannot work on this install as it is written, or "". Told before a workflow is saved."""
    from orchestration.connector_registry import discover_connectors

    connectors = discover_connectors()  # first: loading them also completes the action catalog
    action = resolve_action_alias(step.get("action"))
    action_def = get_action_definition(action)
    if not action:
        return "it has no 'action'."
    if action in _CONNECTOR_ONLY_ACTIONS or not (action_def or action in connectors):
        return f"Action '{action}' is not available as a workflow step."
    if not _is_set_up(action, connectors):
        return f"Action '{action}' is not set up on this install."
    if not action_def:
        return ""
    params = step.get("params") or {}
    missing = [name for name in get_required_params(action)
               if params.get(name) is None or not str(params[name]).strip()]
    return _wrong_service(action, str(step.get("service") or "").lower(), action_def) or (
        f"its 'params' need {', '.join(missing)}." if missing else "")


def _a_question_is_no_success(result: Any) -> Any:
    """A step that asks something back did not work: nobody is here to answer."""
    if not isinstance(result, dict) or result.get("status") != "needs_clarification":
        return result
    asked = result.get("clarification_question") or result.get("message") or "The step needs more details."
    return {**result, "status": "error", "error": str(asked)}


async def execute_workflow_step(step: Dict[str, Any], context: Dict[str, Any]) -> Dict[str, Any]:
    service = (step.get('service') or '').lower()
    action = resolve_action_alias(step.get('action'))

    workflow_context = context.get("workflow") if isinstance(context.get("workflow"), dict) else {}
    if "capabilities" in workflow_context:
        allowed = set(workflow_context.get("capabilities") or [])
        capability = capability_for_step(step)
        if capability and capability not in allowed:
            return {
                "status": "error",
                "error": (
                    f"Step '{step.get('id') or action}' calls {capability}, which is not in "
                    "this workflow's capability manifest."
                ),
            }

    params = sanitize_parameters(resolve_parameters(step.get('params', {}), context))
    idempotency_key = resolve_step_idempotency_key(step, context)
    if idempotency_key and "idempotency_key" not in params:
        params["idempotency_key"] = idempotency_key

    async def _effective_preferences() -> Dict[str, Any]:
        prefs = context.get("preferences")
        # Reuse what the caller loaded only when it carries every sensitive gate.
        # An empty or partial dict is "not loaded", never "allowed".
        if isinstance(prefs, dict) and all(gate in prefs for gate in SENSITIVE_CAPABILITY_GATES):
            return prefs
        from orchestration.user_preferences import (
            conservative_default_preferences,
            load_preferences_fail_closed,
        )

        user_id = context.get("user_id")
        if user_id:
            from asgiref.sync import sync_to_async

            prefs = await sync_to_async(load_preferences_fail_closed)(user_id)
        else:
            # A workflow step always has an owner; a missing one is a failed lookup.
            prefs = conservative_default_preferences()
        context["preferences"] = prefs
        return prefs

    missing_field = missing_result_field(step.get("params"), context)
    if missing_field:
        return {"status": "error", "error": missing_field}

    action_def = get_action_definition(action)
    if not action_def:
        # Fallback: registry-only connectors (e.g. example connectors loaded
        # via KAZI_DEMO_MODE) are intentionally absent from the global
        # action_catalog (PR #47) so they don't trip the executor's startup
        # validator. Try the connector registry before failing — this lets
        # the v0.4 demo workflow pack actually execute echo steps end-to-end
        # (v0.4.1 Bug #1).
        # Return the raw result; the `_record_and_return` closure is defined
        # later in this function and isn't reachable from this early-exit
        # branch, but registry-only actions aren't in the action_catalog so
        # `should_record_receipt(action)` returns False for them anyway —
        # no receipt would be persisted regardless.
        from orchestration.connector_registry import discover_connectors
        registry = discover_connectors()
        registry_connector = registry.get(action)
        if registry_connector is not None:
            params["action"] = action
            return _a_question_is_no_success(await registry_connector.execute(params, context))
        return {"status": "error", "error": f"Unsupported workflow action: {action}"}

    wrong_service = _wrong_service(action, service, action_def)
    if wrong_service:
        return {"status": "error", "error": wrong_service}

    preferences = await _effective_preferences()
    capability_gate = get_capability_gate(action)
    # A sensitive gate that is missing is denied; the other gates default to allowed.
    gate_default = capability_gate not in SENSITIVE_CAPABILITY_GATES
    if capability_gate and not preferences.get(capability_gate, gate_default):
        return {
            "status": "error",
            "error": (
                f"This workflow step is blocked because '{capability_gate}' is disabled "
                "in your settings."
            ),
        }

    if should_block_action(params, action):
        return {
            "status": "error",
            "error": "This workflow step was blocked by the safety policy.",
        }

    depends_on = _normalize_depends_on(step.get("depends_on"))
    if depends_on:
        missing = [dep for dep in depends_on if not _dependency_ready(dep, context)]
        if missing:
            joined = ", ".join(missing[:3])
            return {
                "status": "error",
                "error": f"I need results from {joined} before I can continue.",
            }

    # An id that an earlier step gave back is not an option number; any other number is.
    written = step.get("params")
    if isinstance(written, dict):
        step = {**step, "params": {
            key: value if comes_from_a_step(value, context) else params.get(key) for key, value in written.items()}}
    if _needs_option_context(step.get("params")) and not _has_prior_results(context, allowed_steps=depends_on or None):
        return {
            "status": "error",
            "error": (
                "I need a recent list of options before I can pick an option number. "
                "Please run a search first."
            ),
        }

    async def _record_and_return(result: Dict[str, Any]) -> Dict[str, Any]:
        result = _a_question_is_no_success(result)
        if should_record_receipt(action):
            status = "success"
            receipt = None
            if isinstance(result, dict):
                if result.get("status") in ("error", "failed"):
                    status = "error"
                elif result.get("error"):
                    status = "error"
            try:
                receipt = await record_action_receipt(
                    user_id=context.get("user_id"),
                    room_id=context.get("room_id"),
                    action=action or "",
                    service=service or "",
                    params=params,
                    result=result if isinstance(result, dict) else {"result": result},
                    status=status,
                    reason=result.get("error") if isinstance(result, dict) else "",
                )
            except Exception:
                receipt = None
            if isinstance(result, dict):
                result = attach_receipt_to_result(result, receipt)
        return result

    if service == 'payments' and action == 'withdraw':
        error = _enforce_withdraw_policy(params, context)
        if error:
            return await _record_and_return({"status": "error", "error": error})

    if service in ('gmail', 'mailgun') and params.get('text') == _AUTO_EMAIL_SUMMARY_TOKEN:
        params['text'] = await _build_email_summary(context)

    if action in _CONNECTOR_ONLY_ACTIONS:
        return await _record_and_return({
            "status": "error",
            "error": f"Action '{action}' is not available as a workflow step.",
        })

    # Unified dispatch: resolve the connector through the same registry the
    # agent loop uses — the single source of truth for action -> connector.
    from orchestration.connector_registry import discover_connectors

    connector = discover_connectors().get(action)
    if connector is None:
        return await _record_and_return({"status": "error", "error": f"Unsupported workflow action: {action}"})

    params["action"] = action  # the one the step names, whatever its details say
    return await _record_and_return(await connector.execute(params, context))
