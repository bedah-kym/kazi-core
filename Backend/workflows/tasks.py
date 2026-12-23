from typing import Dict, Tuple
from celery import shared_task
from django.conf import settings
from django.db import models
from datetime import timedelta
from django.utils import timezone
from django.db import transaction
from django.core.cache import cache
from asgiref.sync import async_to_sync
import logging
import os

from orchestration.security_policy import room_access_is_unknown, user_has_room_access

from .models import DeferredWorkflowExecution, WorkflowApprovalRecord, WorkflowExecution
from .runtime import build_failure_summary
from .temporal_integration import start_workflow_execution

logger = logging.getLogger(__name__)

MAX_ATTEMPTS = int(os.environ.get('WORKFLOW_REPLAY_MAX_ATTEMPTS', 6))
BASE_BACKOFF_SECONDS = int(os.environ.get('WORKFLOW_REPLAY_BACKOFF_BASE', 30))
MAX_BACKOFF_SECONDS = int(os.environ.get('WORKFLOW_REPLAY_BACKOFF_MAX', 10 * 60))
REPLAY_BATCH_LIMIT = int(os.environ.get('WORKFLOW_REPLAY_BATCH_LIMIT', 25))
TEMPORAL_GUARD_SECONDS = int(os.environ.get('WORKFLOW_REPLAY_GUARD_SECONDS', 120))
TEMPORAL_GUARD_KEY = 'temporal:unavailable'
APPROVAL_SWEEP_BATCH_LIMIT = int(os.environ.get('WORKFLOW_APPROVAL_SWEEP_BATCH_LIMIT', 100))
APPROVAL_MAX_PENDING_AGE_SECONDS = int(os.environ.get('WORKFLOW_APPROVAL_MAX_PENDING_AGE_SECONDS', 24 * 60 * 60))


def _compute_backoff(attempts: int) -> int:
    delay = BASE_BACKOFF_SECONDS * (2 ** max(attempts - 1, 0))
    return min(delay, MAX_BACKOFF_SECONDS)


def _temporal_guard_active() -> bool:
    return bool(cache.get(TEMPORAL_GUARD_KEY))


def _set_temporal_guard() -> None:
    if TEMPORAL_GUARD_SECONDS <= 0:
        return
    cache.set(TEMPORAL_GUARD_KEY, True, timeout=TEMPORAL_GUARD_SECONDS)


def _should_guard_temporal(exc: Exception) -> bool:
    if isinstance(exc, (ConnectionError, TimeoutError, OSError)):
        return True
    text = str(exc).lower()
    return any(
        token in text
        for token in (
            'temporal',
            'connection refused',
            'connection',
            'timeout',
            'unavailable',
            'grpc',
        )
    )


async def _room_access(user_id: int, room_id: int) -> Tuple[bool, bool]:
    """(allowed, unknown): unknown means the cache was down, not that the person left."""
    return await user_has_room_access(user_id, room_id), room_access_is_unknown()


@shared_task(ignore_result=True)
def replay_deferred_workflows(limit: int = None) -> Dict[str, int]:
    """
    Attempt to start queued workflows when Temporal is back up.
    """
    now = timezone.now()
    processed = 0
    started = 0
    failed = 0
    skipped = 0
    batch_limit = limit or REPLAY_BATCH_LIMIT

    if _temporal_guard_active():
        logger.warning("Temporal guard active; skipping deferred workflow replay.")
        return {"processed": 0, "started": 0, "failed": 0, "skipped": 1}

    # Select due items in small batches to avoid long locks.
    due_ids = list(
        DeferredWorkflowExecution.objects.filter(
            status='queued',
        ).filter(
            models.Q(next_attempt_at__lte=now) | models.Q(next_attempt_at__isnull=True)
        ).order_by('next_attempt_at').values_list('id', flat=True)[:batch_limit]
    )

    if not due_ids:
        return {"processed": 0, "started": 0, "failed": 0, "skipped": 0}

    for deferred_id in due_ids:
        processed += 1
        with transaction.atomic():
            updated = DeferredWorkflowExecution.objects.filter(
                id=deferred_id,
                status='queued'
            ).update(
                status='processing',
                last_attempt_at=now
            )
            if not updated:
                continue

        deferred = DeferredWorkflowExecution.objects.filter(id=deferred_id).select_related('workflow').first()
        if not deferred:
            continue

        workflow_obj = deferred.workflow
        if not workflow_obj or workflow_obj.status != 'active':
            deferred.status = 'abandoned'
            deferred.last_error = 'Workflow missing or inactive'
            deferred.dead_letter_reason = 'workflow_inactive'
            deferred.recovery_hint = 'Reactivate or restore the workflow, then create a new run.'
            deferred.save(update_fields=['status', 'last_error', 'dead_letter_reason', 'recovery_hint', 'updated_at'])
            failed += 1
            continue

        try:
            # Reuse the run identity reserved at queue time so a replay
            # never starts a second Temporal workflow for the same request.
            run_id = None
            try:
                run_id = cache.get(f"workflow_deferred_run:{deferred_id}")
            except Exception:
                run_id = None
            # The person may have left the room while the workflow waited.
            if deferred.room_id:
                allowed, unknown = async_to_sync(_room_access)(deferred.user_id, deferred.room_id)
                if unknown:  # Not the workflow's fault: it waits without losing an attempt.
                    deferred.status = 'queued'
                    deferred.next_attempt_at = now + timedelta(seconds=BASE_BACKOFF_SECONDS)
                    deferred.save(update_fields=['status', 'next_attempt_at', 'updated_at'])
                    skipped += 1
                    break
                if not allowed:
                    raise RuntimeError("You are no longer in the room this workflow was started from.")
            execution = async_to_sync(start_workflow_execution)(
                workflow_obj,
                deferred.trigger_data or {},
                'manual',
                workflow_run_id=run_id,
            )
            deferred.status = 'started'
            deferred.execution = execution
            deferred.last_error = None
            deferred.recovery_hint = ''
            deferred.dead_letter_reason = ''
            deferred.save(update_fields=['status', 'execution', 'last_error', 'recovery_hint', 'dead_letter_reason', 'updated_at'])
            started += 1
        except Exception as exc:
            deferred.attempts += 1
            deferred.last_error = str(exc)
            summary, recovery = build_failure_summary(step_id=None, error_message=str(exc))
            deferred.recovery_hint = recovery
            if _should_guard_temporal(exc):
                _set_temporal_guard()
            if deferred.attempts >= MAX_ATTEMPTS:
                deferred.status = 'abandoned'
                deferred.dead_letter_reason = summary
            else:
                deferred.status = 'queued'
                backoff = _compute_backoff(deferred.attempts)
                deferred.next_attempt_at = now + timedelta(seconds=backoff)
            deferred.save(update_fields=[
                'status',
                'attempts',
                'last_error',
                'next_attempt_at',
                'recovery_hint',
                'dead_letter_reason',
                'updated_at'
            ])
            failed += 1
            if _should_guard_temporal(exc):
                skipped += 1
                break

    return {"processed": processed, "started": started, "failed": failed, "skipped": skipped}


@shared_task(ignore_result=True)
def mine_workflow_candidates(
    min_occurrences: int = None,
    min_success_rate: float = None,
) -> Dict[str, int]:
    """Queue repeated-tool-sequence promotion candidates from telemetry (W-B, #156).

    Mining never drafts or activates anything: it only writes
    ``WorkflowCandidate`` rows for a human to pick up.
    """
    from .promotion import mine_candidates, queue_candidates, read_telemetry_events

    events = read_telemetry_events()
    candidates = mine_candidates(
        events,
        min_occurrences=int(min_occurrences or getattr(settings, "PROMOTION_MIN_OCCURRENCES", 3)),
        min_success_rate=float(min_success_rate or getattr(settings, "PROMOTION_MIN_SUCCESS_RATE", 0.8)),
    )
    result = queue_candidates(candidates)
    result["mined"] = len(candidates)
    return result


@shared_task(ignore_result=True)
def check_routine_absence() -> Dict[str, int]:
    """Prompt idle owners once; pause unanswered routines (W-F, #204)."""
    from .routine import check_routine_absence as _check_routine_absence

    return _check_routine_absence()


@shared_task(ignore_result=True)
def sweep_expired_grants() -> Dict[str, int]:
    """Lapse standing grants past their expiry (W-E, #159)."""
    from .grants import sweep_expired_grants as _sweep

    return _sweep()


@shared_task(ignore_result=True)
def check_workflow_health() -> Dict[str, int]:
    """Failure-spike detection pauses workflows; recovery is manual (W-C, #157)."""
    from .health import check_workflow_health as _check

    return _check()


@shared_task(ignore_result=True)
def check_schedule_health() -> Dict[str, int]:
    """Alert on skipped Temporal schedule fires — the silent-skip gap."""
    from .health import check_schedule_health as _check

    return _check()


@shared_task(ignore_result=True)
def send_workflow_health_digest() -> Dict[str, int]:
    """Weekly healthy/degraded/paused digest (W-C, #157)."""
    from .health import send_workflow_health_digest as _send

    return _send()


@shared_task(ignore_result=True)
def run_workflow_reviewer(workflow_id: int = None) -> Dict[str, int]:
    """Weekly reviewer sweep: metric outcomes + shadow-gated suggestions (#158/#169)."""
    from .reviewer import run_workflow_reviewer as _run

    return _run(workflow_id=workflow_id)


@shared_task(ignore_result=True)
def sweep_stuck_approvals(limit: int = None) -> Dict[str, int]:
    """
    Time out approvals stuck in ``pending`` past their expiry.

    Covers rows orphaned when the agent loop or a Temporal worker dies before
    the workflow's own wait-condition timeout can fire. Pending rows without
    an ``expires_at`` are swept once they exceed APPROVAL_MAX_PENDING_AGE_SECONDS.
    Workflow-kind sweeps also fail executions still parked in ``waiting``.
    """
    now = timezone.now()
    batch_limit = limit or APPROVAL_SWEEP_BATCH_LIMIT
    age_cutoff = now - timedelta(seconds=APPROVAL_MAX_PENDING_AGE_SECONDS)

    # D7: the same sweep expires paused Turns past their one TTL.
    from orchestration import turns as turns_mod

    expired_turns = 0
    # Sends are deferred until every pass has moved its rows: a stalled
    # channel layer must not hold the approval-row or execution passes. The
    # finally sends them even when a later step raises, the Turn loop included.
    terminals = []
    swept = 0
    failed_executions = 0
    try:
        paused = list(
            turns_mod.Turn.objects.filter(
                state='paused', pause_expires_at__lte=now,
            ).values_list(
                'id', 'version', 'room_id', 'pause_kind', 'paused_state_enc',
            )[:batch_limit]
        )
        for turn_id, version, room_id, pause_kind, state_enc in paused:
            # Read the approval id before the CAS; an approval exit also clears its
            # card. A budget or quota pause has none.
            short_id = ""
            if pause_kind == 'approval' and state_enc:
                state = turns_mod.decrypt_paused_state(
                    room_id, state_enc, turn_id=turn_id,
                )
                if isinstance(state, dict):
                    short_id = str(state.get('approval_short_id') or "")
            if turns_mod.transition(
                str(turn_id), version, 'expired',
                from_state='paused', end_reason='pause_expired',
            ):
                expired_turns += 1
                before = []
                if short_id:
                    before = [{
                        "type": "approval.resolved",
                        "approval_id": short_id,
                        "decision": "expired",
                        "by": None,
                    }]
                terminals.append((turn_id, room_id, before))

        # An expired pause keeps its body only long enough for a late reply; a
        # superseded one is never executable. Clear both after the reply window.
        reply_window = timedelta(seconds=3600)
        turns_mod.Turn.objects.filter(
            state__in=('expired', 'superseded'),
            ended_at__lte=now - reply_window,
            paused_state_enc__isnull=False,
        ).update(paused_state_enc=None)

        stuck_ids = list(
            WorkflowApprovalRecord.objects.filter(status='pending').filter(
                models.Q(expires_at__lte=now)
                | models.Q(expires_at__isnull=True, created_at__lt=age_cutoff)
            ).order_by('expires_at', 'created_at').values_list('id', flat=True)[:batch_limit]
        )
        if stuck_ids:
            swept = WorkflowApprovalRecord.objects.filter(
                id__in=stuck_ids,
                status='pending',
            ).update(
                status='timed_out',
                reviewed_at=now,
                review_comment='Swept: approval expired with no reviewer.',
            )

            execution_ids = list(
                WorkflowApprovalRecord.objects.filter(
                    id__in=stuck_ids,
                    kind='workflow',
                    execution_id__isnull=False,
                ).values_list('execution_id', flat=True)
            )

            if execution_ids:
                summary, recovery = build_failure_summary(
                    step_id=None,
                    error_message='Approval expired while the run was waiting on a human review.',
                    waiting_on='approval',
                )
                failed_executions = WorkflowExecution.objects.filter(
                    id__in=execution_ids,
                    status='waiting',
                ).update(
                    status='failed',
                    waiting_on='',
                    error_message='Stuck approval swept: pending approval timed out with no reviewer.',
                    failure_summary=summary,
                    recovery_suggestion=recovery,
                )
                WorkflowExecution.objects.filter(
                    id__in=execution_ids,
                    pending_approval_id__in=stuck_ids,
                ).update(pending_approval=None)
    finally:
        # Every pass has moved its rows; now each won Turn's frames go out, in the
        # order the Turns were processed. This also runs on the no-stuck-rows path,
        # and when a pass raised: those Turns are already expired, and no later
        # sweep finds them again.
        for turn_id, room_id, before in terminals:
            turns_mod.emit_terminal(
                turn_id, room_id, "turn.expired", before=before,
                reason="pause_expired",
            )

    return {
        "swept": swept,
        "failed_executions": failed_executions,
        "expired_turns": expired_turns,
    }
