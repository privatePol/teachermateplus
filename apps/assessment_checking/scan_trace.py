"""Read immutable capture and server receipt times for scoped review results."""
from collections import defaultdict

from .models import ScanCapture, ScanPage, ScanReceipt, ScanResult


def _captures(page_ids):
    if not page_ids:
        return {}
    return {row.page_id: row for row in ScanCapture.objects.filter(page_id__in=page_ids)
            .select_related("page__batch__operator")}


def _operator(capture):
    if capture is None:
        return ""
    return capture.page.batch.operator.full_name


def summary(results):
    captures = _captures({row.page_id for row in results if row.page_bound})
    batches = defaultdict(list)
    operators = {}
    verified = 0
    acquired = []
    synchronized = []
    for result in results:
        capture = captures.get(result.page_id) if result.page_bound else None
        if capture and (capture.page.batch_id, capture.page.sequence) != (result.batch_id, result.sequence):
            capture = None
        operator = _operator(capture)
        batches[result.batch_id].append({"result": result, "operator": operator,
                                         "captured": capture.captured_at if capture else None})
        verified += bool(result.capture_recovery_confirmed and result.review_unresolved == 0 and not result.held)
        synchronized.append(result.created_at)
        if capture:
            operators[capture.page.batch.operator_id] = operator
            acquired.append(capture.captured_at)
    return {
        "batches": list(batches.values()),
        "sheet_count": len(results),
        "verified": verified,
        "operators": ", ".join(sorted(operators.values())),
        "capture_missing": len(results) - len(acquired),
        "captured_from": min(acquired, default=None),
        "captured_to": max(acquired, default=None),
        "synchronized_from": min(synchronized, default=None),
        "synchronized_to": max(synchronized, default=None),
    }


def history(result):
    """Return evidence and result events for the reviewed physical slot."""
    slot = {"batch_id": result.batch_id, "sequence": result.sequence}
    page_links = dict(ScanPage.objects.filter(**slot).values_list("pk", "replaces_id"))
    captures = _captures(page_links.keys()) if result.page_bound else {}
    issue = result.issue
    observations = ScanResult.objects.filter(
        **slot, issue__sitting_id=issue.sitting_id, issue__enrollment_id=issue.enrollment_id,
        issue__student_id=issue.student_id, issue__answer_key_id=issue.answer_key_id,
        issue__personalized_assignment_id=issue.personalized_assignment_id,
    ).order_by("created_at", "pk")
    events = []
    for row in observations.values("pk", "page_id", "replaces_id", "rerun_of_id", "created_at"):
        capture = captures.get(row["page_id"])
        events.append({
            "kind": "Recognition rerun" if row["rerun_of_id"] else (
                "Rescan" if page_links.get(row["page_id"]) or row["replaces_id"] else "Original scan"
            ),
            "captured": capture.captured_at if capture else None,
            "operator": _operator(capture),
            "synchronized": row["created_at"],
            "current": row["pk"] == result.pk,
        })
    # A selective image receipt records storage, independently of result intake.
    if result.page_bound:
        for page_id, stored_at in ScanReceipt.objects.filter(
            **slot, page_id__in=page_links, stored_at__isnull=False,
        ).values_list("page_id", "stored_at"):
            capture = captures.get(page_id)
            events.append({
                "kind": "Rescan image" if page_links[page_id] else "Original scan image",
                "stored": stored_at,
                "operator": _operator(capture),
                "captured": capture.captured_at if capture else None,
            })
    return sorted(events, key=lambda event: event.get("synchronized") or event["stored"])
