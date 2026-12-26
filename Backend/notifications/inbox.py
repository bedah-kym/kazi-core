"""What waits in a user's inbox: approvals to decide and alerts to read."""
from __future__ import annotations

from workflows.models import WorkflowApprovalRecord

from .models import Notification


def inbox_counts(user) -> dict:
    """An approval also sends an alert; it is counted once, as the approval."""
    approvals = WorkflowApprovalRecord.objects.filter(workflow__user=user, status="pending").count()
    alerts = Notification.objects.filter(
        user=user, is_read=False, is_dismissed=False
    ).exclude(event_type="workflow.approval").count()
    return {"approvals": approvals, "alerts": alerts, "total": approvals + alerts}
