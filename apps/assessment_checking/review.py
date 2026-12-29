"""Scoped review of immutable ScanDesk observations."""
from django.core.exceptions import PermissionDenied, ValidationError
from django.db import connection, transaction
from django.db.models import Exists, F, OuterRef, Q, Subquery

from apps.enrollment.models import Enrollment
from apps.students.models import Student

from . import services
from .models import AnswerSheetIssue, PostingReceipt, ScanBatch, ScanPage, ScanResult, ScanReviewRevision
from .scan_views import _require_scope

OPTIONS = "ABCD"
UNRESOLVED = "-"
REVIEW_CHOICES = (
    *((option, option) for option in OPTIONS),
    ("_", "Confirmed blank"),
    ("M", "Confirmed multiple marks"),
    (UNRESOLVED, "Unresolved"),
)
REVIEW_VALUES = frozenset(value for value, _ in REVIEW_CHOICES)
STATES = {
    "_": "Blank", "M": "Multiple marks", "?": "Ambiguous", "-": "No usable recognition",
}


class ReviewConflict(Exception):
    pass


def review_results(assessment):
    """Use correlated lookups on indexed result/page identities and revision history."""
    latest = ScanResult.objects.filter(page_id=OuterRef("page_id"), batch_id=OuterRef("batch_id"))
    child = ScanPage.objects.filter(replaces_id=OuterRef("page_id"))
    page = ScanPage.objects.filter(pk=OuterRef("page_id"), batch_id=OuterRef("batch_id"),
                                   sequence=OuterRef("sequence"))
    duplicates = ScanResult.objects.filter(issue_id=OuterRef("issue_id"), rerun_of__isnull=True)
    duplicates = duplicates.exclude(page_id=OuterRef("page_id")).alias(
        replaced_page=Exists(ScanPage.objects.filter(replaces_id=OuterRef("page_id"))),
    ).filter(replaced_page=False)
    revisions = ScanReviewRevision.objects.filter(result_id=OuterRef("pk")).order_by("-number")
    return ScanResult.objects.filter(
        batch__assessment=assessment, issue__sitting__assessment=assessment,
        issue__student__tenant_id=assessment.scope_snapshot["tenant_id"],
    ).select_related(
        "issue__student", "issue__sitting", "issue__answer_key__generated_set", "issue__personalized_assignment",
    ).annotate(
        latest_capture=Subquery(latest.order_by("-created_at", "-pk").values("pk")[:1]),
        replaced=Exists(child), page_bound=Exists(page), duplicate=Exists(duplicates),
        review_number=Subquery(revisions.values("number")[:1]),
        review_answers=Subquery(revisions.values("answers")[:1]),
        review_unresolved=Subquery(revisions.values("unresolved_count")[:1]),
        capture_recovery_confirmed=Subquery(revisions.values("capture_recovery_confirmed")[:1]),
    ).alias(
        eligible=Q(
            issue__student__is_active=True, issue__student__status="ACTIVE",
            issue__enrollment__is_active=True, issue__enrollment__enrollment_status="ACTIVE",
            issue__student_id=F("issue__enrollment__student_id"),
            issue__enrollment__course_offering_id=assessment.offering_id,
            issue__student__tenant_id=assessment.scope_snapshot["tenant_id"],
            issue__student__campus_id=assessment.scope_snapshot["campus_id"],
            **{f"issue__enrollment__{field}": assessment.scope_snapshot[field]
               for field in ("tenant_id", "campus_id", "academic_year_id", "term_id")},
        ),
    ).annotate(held=(
        ~Q(issue__status=AnswerSheetIssue.Status.ACTIVE, latest_capture=F("pk"), page_bound=True, eligible=True)
        | Q(replaced=True) | Q(duplicate=True)
    ))



def workspace_results(assessment):
    posted = PostingReceipt.objects.filter(assessment=assessment, student_id=OuterRef("issue__student_id"))
    return review_results(assessment).annotate(
        posted=Exists(posted.filter(result_id=OuterRef("pk"))), student_posted=Exists(posted),
    )


def workspace_state(result, unresolved):
    if result.posted:
        return "posted"
    if result.held or result.student_posted:
        return "held"
    if unresolved or (result.review_required and not result.review_number):
        return "pending"
    if result.capture_recovery_confirmed:
        return "reviewed"
    return "ready"

def observation(result, question_count):
    marks = result.payload.get("marks")
    if (not isinstance(marks, str) or len(marks) != 2 * question_count
            or result.payload.get("count") != question_count):
        return "-" * question_count
    return marks[::2]


def observed_label(result, state, index):
    label = STATES.get(state, state)
    if state not in "?M" or not result.payload.get("marks"):
        return label
    try:
        mask = int(result.payload["marks"][index * 2 + 1], 16)
    except (IndexError, ValueError):
        return label
    marked = ", ".join(option for bit, option in enumerate(OPTIONS) if mask & (1 << bit))
    return f"{label} ({marked})" if marked else label


def key_answers(result, assessment):
    key = result.issue.answer_key
    if (result.issue.sitting.assessment_id != assessment.pk or key.assessment_id != assessment.pk
            or not isinstance(key.answers, list) or len(key.answers) != assessment.question_count
            or any(answer not in ("A", "B", "C", "D") for answer in key.answers)):
        raise ReviewConflict("The answer-key binding is unavailable.")
    if assessment.generation_revision_id:
        generated = key.generated_set
        assignment = result.issue.personalized_assignment
        if (not generated or not assignment or generated.generation_revision_id != assessment.generation_revision_id
                or assignment.generation_revision_id != generated.generation_revision_id
                or assignment.course_offering_id != assessment.offering_id
                or assignment.enrollment_id != result.issue.enrollment_id
                or key.set_code != assignment.set_code or key.set_code != generated.set_code):
            raise ReviewConflict("The examination set binding is unavailable.")
    return key.answers


def summary(result, assessment):
    observed = observation(result, assessment.question_count)
    answers = result.review_answers if result.review_number else "".join(
        mark if mark in OPTIONS else UNRESOLVED for mark in observed
    )
    if len(answers) != assessment.question_count or any(answer not in REVIEW_VALUES for answer in answers):
        result.held = True
        answers = UNRESOLVED * assessment.question_count
    unresolved = answers.count(UNRESOLVED)
    score = None
    if not result.held:
        try:
            key = key_answers(result, assessment)
        except ReviewConflict:
            result.held = True
        else:
            if not unresolved:
                score = sum(answer == correct for answer, correct in zip(answers, key, strict=True))
    return observed, answers, unresolved, score


@transaction.atomic
def save_review(actor, portal, assessment_id, result_id, expected_revision, answers, reason, *, confirm_capture=False):
    # Result intake and issuance also lock the offering. Image-only intake locks
    # the batch, so lock it before checking the current physical page.
    assessment, offering, _ = services._lock_assessment(
        actor, assessment_id, portal, generated_lifecycle=False,
        nowait=connection.features.has_select_for_update_nowait,
    )
    _require_scope(actor, assessment, portal)
    batch_id = ScanResult.objects.filter(pk=result_id, batch__assessment=assessment).values_list("batch_id", flat=True).first()
    if batch_id is None:
        raise PermissionDenied
    ScanBatch.objects.select_for_update().get(pk=batch_id)
    result = review_results(assessment).filter(pk=result_id).first()
    if result is None:
        raise PermissionDenied
    if result.held:
        raise ReviewConflict("This capture is superseded, duplicated, or no longer eligible.")
    try:
        services._eligible_enrollment(offering, result.issue.enrollment_id)
    except Enrollment.DoesNotExist:
        raise ReviewConflict("Student or enrollment eligibility changed.") from None
    # The enrollment row is now locked, so recheck membership after the lock.
    if not Enrollment.objects.filter(pk=result.issue.enrollment_id, student_id=result.issue.student_id).exists():
        raise ReviewConflict("Student or enrollment eligibility changed.")
    number = result.review_number or 0
    if expected_revision != number:
        raise ReviewConflict("Another review was saved. Reload the current revision.")
    key_answers(result, assessment)
    if (len(answers) != assessment.question_count or any(mark not in REVIEW_VALUES for mark in answers)
            or not reason.strip() or len(reason.strip()) > 250):
        raise ValidationError("Provide valid answers for the active questions and a review reason.")
    unresolved = answers.count(UNRESOLVED)
    if confirm_capture and unresolved:
        raise ValidationError("Resolve every response against the original sheet before confirming the capture for use.")
    revision = ScanReviewRevision.objects.create(
        result=result, number=number + 1, answers="".join(answers), unresolved_count=unresolved,
        actor=actor, reason=reason.strip(), capture_recovery_confirmed=confirm_capture,
    )
    services._audit(actor, portal, offering, "AC_SCAN_REVIEW_SAVED", revision,
                    assessment_id=assessment.pk, result_id=str(result.pk), revision=revision.number,
                    capture_recovery_confirmed=revision.capture_recovery_confirmed)
    return revision


@transaction.atomic
def confirm_selected(actor, portal, assessment_id, selected, reason):
    """Append approvals for the exact displayed revisions still eligible under the locks."""
    if not selected or not reason.strip() or len(reason.strip()) > 250:
        raise ValidationError("Select results and describe the evidence you checked.")
    nowait = connection.features.has_select_for_update_nowait
    assessment, offering, _ = services._lock_assessment(
        actor, assessment_id, portal, generated_lifecycle=False, nowait=nowait,
    )
    candidates = workspace_results(assessment).filter(pk__in=selected)
    identities = list(candidates.values_list("batch_id", "issue__enrollment_id", "issue__student_id"))
    for index, model in enumerate((ScanBatch, Enrollment, Student)):
        ids = {identity[index] for identity in identities}
        # Image intake also uses the batch lock. Enrollment changes and student
        # deactivation are serialized in the existing offering-to-student order.
        list(model.objects.select_for_update(nowait=nowait).filter(pk__in=ids)
             .order_by("pk").values_list("pk", flat=True))
    _require_scope(actor, assessment, portal)

    confirmed, conflicts, excluded = [], [], len(selected) - len(identities)
    for result in candidates.order_by("pk"):
        _, answers, unresolved, _ = summary(result, assessment)
        state = workspace_state(result, unresolved)
        if state in {"posted", "held", "reviewed"}:
            excluded += 1
        elif (result.review_number or 0) != selected[result.pk]:
            conflicts.append(result)
        elif state != "ready":
            excluded += 1
        else:
            confirmed.append(ScanReviewRevision(
                result=result, number=selected[result.pk] + 1, actor=actor, reason=reason.strip(), answers=answers,
                unresolved_count=0, capture_recovery_confirmed=True,
            ))
    if confirmed:
        ScanReviewRevision.objects.bulk_create(confirmed)
        services._audit(actor, portal, offering, "AC_SCAN_REVIEWS_BULK_CONFIRMED", assessment,
                        confirmed=[{"result_id": str(row.result_id), "revision": row.number} for row in confirmed])
    return len(confirmed), conflicts, excluded
