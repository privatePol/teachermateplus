"""Retain manual changes without revising confirmed scores or changing encoding policy."""
from .models import PostedScoreChange, PostingReceipt
from .services import _audit, eligible_enrollments


def record_changes(actor, activity, changes, reason, portal):
    receipts = list(PostingReceipt.objects.filter(grade_id__in=changes, posting__activity=activity))
    if not receipts:
        return
    PostedScoreChange.objects.bulk_create([
        PostedScoreChange(receipt=r, actor=actor, previous=changes[r.grade_id][1],
                          current=changes[r.grade_id][2], previous_computed=changes[r.grade_id][3],
                          current_computed=changes[r.grade_id][4], reason=(reason or "SCORE_WRITE")[:255])
        for r in receipts
    ])
    roster = set(eligible_enrollments(activity.offering).values_list("student_id", flat=True))
    _audit(actor, portal, activity.offering, "AC_GRADE_CHANGED", activity,
           class_wide=bool(roster) and roster.issubset({v[0] for v in changes.values()}),
           changed=len(changes), linked=len(receipts))
