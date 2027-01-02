"""Faculty-only transfer of reviewed raw scores into an existing Grade Book activity."""
from collections import Counter
from hashlib import sha256
import json
import uuid

from django.core import signing
from django.core.exceptions import PermissionDenied, ValidationError
from django.db import connection, transaction
from django.db.models import F, OuterRef, Q, Subquery

from apps.academics.models import FacultyAssignment
from apps.enrollment.models import Enrollment
from apps.faculty_portal.views import _faculty_offering_queryset, _period_edit_state
from apps.grading.models import (
    GradeActivity, GradeSubmission, GradingPeriodLock, ScoreInputMode, StudentActivityScore, lock_grading_terms,
)
from apps.grading.services import FacultyGradingService, GradeEncodingAccessService, GradingGovernanceService
from apps.students.models import Student

from . import review, services, evidence
from .models import CheckingAssessment, AssessmentSitting, GradePosting, PostingReceipt, ScanBatch, ScanReviewRevision
from .scan_views import _require_scope

SALT = "assessment-checking.post.v1"
UNDERTAKING_VERSION = "1"
UNDERTAKING = ("Automated recognition may contain errors. Please verify the recognized answers and scores "
               "against the original answer sheets before confirming and posting to the Grade Book.")
STALE = "The selection or Grade Book changed. Reload and verify the scores again."


def authority(actor, assessment, *, lock=False):
    offering = assessment.offering
    assignments = FacultyAssignment.objects.filter(
        faculty_user=actor, offering=offering, is_active=True, accepted_at__isnull=False,
        response_status=FacultyAssignment.ResponseStatus.ACCEPTED,
    ).filter(Q(tenant_id=offering.tenant_id) | Q(tenant=None), Q(campus_id=offering.campus_id) | Q(campus=None))
    if lock:
        assignments = assignments.select_for_update()
    if not assignments.exists() or not _faculty_offering_queryset(actor).filter(pk=offering.pk).exists():
        raise PermissionDenied
    _require_scope(actor, assessment, "FACULTY")


def activity_options(offering):
    template = FacultyGradingService.resolve_template_for_offering(offering)
    if template.tenant_id != offering.tenant_id or not template.is_active or not template.is_published:
        raise PermissionDenied
    return GradeActivity.objects.filter(
        offering=offering, tenant_id=offering.tenant_id, campus_id=offering.campus_id,
        is_active=True, template_period__template=template,
        template_period__is_active=True, template_component__is_active=True,
        template_component__template_period_id=F("template_period_id"),
    ).select_related("template_period", "template_component", "template_subcomponent", "template_detail")


def supports_paper(target):
    sub, detail = target.template_subcomponent, target.template_detail
    return (
        1 <= target.total_score <= 75 and target.total_score == int(target.total_score)
        and (not sub or (sub.is_active and sub.template_component_id == target.template_component_id))
        and (not detail or (detail.is_active and sub and detail.template_subcomponent_id == sub.pk))
        and FacultyGradingService.resolve_score_input_mode(
            template_component=target.template_component, template_subcomponent=sub, template_detail=detail,
        ) == ScoreInputMode.RAW_BASE50
    )


def activities(assessment, *, lock_id=None, lock_nowait=False):
    targets = activity_options(assessment.offering).filter(total_score=assessment.question_count)
    cycle = assessment.generation_revision.cycle_course.cycle if assessment.generation_revision_id else None
    bound = GradePosting.objects.filter(assessment=assessment).values("activity_id", "period_id").first()
    if assessment.grade_activity_id:
        targets = targets.filter(pk=assessment.grade_activity_id, template_period_id=assessment.grade_period_id)
    if bound:
        targets = targets.filter(pk=bound["activity_id"], template_period_id=bound["period_id"])
    targets = targets.exclude(pk__in=GradePosting.objects.exclude(assessment=assessment).values("activity_id"))
    targets = targets.exclude(pk__in=CheckingAssessment.objects.exclude(pk=assessment.pk).values("grade_activity_id")
                              .filter(grade_activity_id__isnull=False))
    if lock_id is not None:
        targets = targets.filter(pk=lock_id).select_for_update(nowait=lock_nowait)
    for target in targets.order_by("template_period__sequence_no", "title", "pk"):
        if cycle and GradingGovernanceService._normalize_period_key(target.template_period.code) != cycle.exam_period:
            continue
        if supports_paper(target):
            yield target


def target_snapshot(activity):
    return dict(activity=activity.pk, title=activity.title, period=activity.template_period_id,
                code=activity.template_period.code, maximum=str(activity.total_score),
                updated=activity.updated_at.isoformat(), component=activity.template_component_id,
                subcomponent=activity.template_subcomponent_id, detail=activity.template_detail_id)


def rows_for(assessment, activity):
    latest = ScanReviewRevision.objects.filter(result=OuterRef("pk")).order_by("-number")
    results = list(review.review_results(assessment).filter(latest_capture=F("pk"), replaced=False)
                   .annotate(revision_id=Subquery(latest.values("pk")[:1]))
                   .order_by("issue__student__student_no", "pk"))
    originals = evidence.receipts(results)
    counts = Counter(r.issue.student_id for r in results if r.issue.active_marker == 1)
    posted = set(PostingReceipt.objects.filter(assessment=assessment).values_list("student_id", flat=True))
    existing = dict(StudentActivityScore.objects.filter(activity=activity).values_list("student_id", "raw_score"))
    rows = []
    for result in results:
        student = result.issue.student_id
        observed, _, unresolved, score = review.summary(result, assessment)
        initial = None
        if not result.held and all(mark in review.OPTIONS for mark in observed):
            initial = sum(a == b for a, b in zip(observed, review.key_answers(result, assessment), strict=True))
        reason = ""
        if student in posted:
            reason = "Already posted. Use Grade Book corrections for changes."
        elif student in existing:
            reason = f"Existing Grade Book record ({existing[student]}). Resolve in Grade Book."
        elif counts[student] != 1 or result.issue.sitting.kind != AssessmentSitting.Kind.REGULAR:
            reason = "Multiple sittings or makeup. Obtain an academic decision."
        elif result.held or result.issue.student.campus_id != assessment.offering.campus_id:
            reason = "On hold. Check eligibility and capture identity."
        elif not result.capture_recovery_confirmed:
            reason = "Capture review required before posting."
        elif score is None:
            reason = "Review required."
        elif result.page_id not in originals:
            reason = "Original pending. Synchronize the saved batch in ScanDesk, then refresh."
        rows.append(dict(result=result, id=str(result.pk), score=score, initial=initial,
                         unresolved=unresolved, reason=reason, conflict=student in existing and student not in posted))
    return rows


def digest(data):
    return sha256(json.dumps(data, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def snapshot(actor, assessment, activity, rows):
    return dict(actor=actor.pk, assessment=assessment.pk, target=target_snapshot(activity),
                undertaking=UNDERTAKING_VERSION, undertaking_digest=digest(UNDERTAKING),
                rows=digest([(r["id"], r["result"].revision_id, r["score"], r["reason"]) for r in rows]))


def selection(rows, ids):
    requested = set(ids)
    selected = [r for r in rows if r["id"] in requested and not r["reason"]]
    if not ids or len(ids) != len(requested) or len(ids) != len(selected):
        raise ValidationError("Select eligible results only. Reload if the list has changed.")
    return selected


def preview(actor, assessment, activity, rows, token, ids):
    current = snapshot(actor, assessment, activity, rows)
    if signing.loads(token, salt=SALT, max_age=1800) != current:
        raise ValidationError(STALE)
    selected = selection(rows, ids)
    return selected, signing.dumps(dict(state=current, ids=ids, nonce=str(uuid.uuid4())), salt=SALT + ".confirm", compress=True)


def lock_scope(assessment, activity):
    offering = assessment.offering
    scope = dict(tenant_id=offering.tenant_id, academic_year_id=offering.academic_year_id, term_id=offering.term_id)
    for qs in (
        GradeSubmission.objects.filter(offering=offering, template_period=activity.template_period),
        GradingPeriodLock.objects.filter(**scope, campus_id=offering.campus_id).filter(
            Q(course_offering=None) | Q(course_offering=offering)),
        GradeEncodingAccessService.applicable_controls_queryset(
            offering=offering, template_period=activity.template_period),
        ScanBatch.objects.filter(assessment=assessment),
    ):
        list(qs.order_by("pk").select_for_update().values_list("pk", flat=True))


def assert_open(offering, period):
    state = _period_edit_state(offering, period)
    if not state["is_editable"] or state["is_correction_active"]:
        raise ValidationError("This period is closed or under correction. Use the Grade Book workflow.")
    GradingGovernanceService.assert_encoding_allowed(offering=offering, template_period=period)


@transaction.atomic
def confirm(actor, assessment_id, token, *, verified):
    if not verified:
        raise ValidationError("Explicit faculty verification is required.")
    data = signing.loads(token, salt=SALT + ".confirm", max_age=1800)
    state = data["state"]
    if state["actor"] != actor.pk or state["assessment"] != assessment_id:
        raise PermissionDenied
    if state.get("undertaking") != UNDERTAKING_VERSION or state.get("undertaking_digest") != digest(UNDERTAKING):
        raise ValidationError(STALE)
    nowait = connection.features.has_select_for_update_nowait
    term_id = CheckingAssessment.objects.values_list("offering__term_id", flat=True).get(pk=assessment_id)
    lock_grading_terms({term_id}, nowait=nowait)
    assessment, offering, _ = services._lock_assessment(
        actor, assessment_id, "FACULTY", generated_lifecycle=False, nowait=nowait,
    )
    if offering.term_id != term_id:
        raise ValidationError(STALE)
    assessment.offering = offering
    authority(actor, assessment, lock=True)
    prior = GradePosting.objects.filter(pk=data["nonce"], actor=actor, assessment=assessment).first()
    if prior:
        if prior.selection_digest != digest(data):
            raise ValidationError(STALE)
        return prior
    activity = next(activities(assessment, lock_id=state["target"]["activity"]), None)
    if not activity:
        raise ValidationError(STALE)
    FacultyGradingService._validate_activity_structure(
        template_period=activity.template_period, template_component=activity.template_component,
        template_subcomponent=activity.template_subcomponent, template_detail=activity.template_detail,
    )
    lock_scope(assessment, activity)
    assert_open(offering, activity.template_period)
    rows = rows_for(assessment, activity)
    if snapshot(actor, assessment, activity, rows) != state:
        raise ValidationError(STALE)
    selected = selection(rows, data["ids"])
    chosen = [row["result"] for row in selected]
    stored = evidence.receipts(chosen)
    for result in chosen:
        if not evidence.verified_bytes(stored.get(result.page_id)):
            raise ValidationError("Original missing or damaged. Ask IT to restore the verified original before posting.")
    members = {r["result"].issue.enrollment_id: r["result"].issue.student_id for r in selected}
    expected = {r["result"].issue.student_id: r["score"] for r in selected}
    enrolled = Enrollment.objects.select_for_update(nowait=nowait).filter(
        pk__in=members, course_offering=offering, tenant_id=offering.tenant_id, campus_id=offering.campus_id,
        term_id=offering.term_id, academic_year_id=offering.academic_year_id,
        is_active=True, enrollment_status=Enrollment.Status.ACTIVE,
    ).order_by("pk")
    students = Student.objects.select_for_update(nowait=nowait).filter(
        pk__in=expected, tenant_id=offering.tenant_id, campus_id=offering.campus_id, is_active=True, status=Student.Status.ACTIVE,
    ).order_by("pk")
    if (len(expected) != len(selected) or dict(enrolled.values_list("pk", "student_id")) != members
            or set(students.values_list("pk", flat=True)) != set(expected)):
        raise ValidationError(STALE)
    grades = StudentActivityScore.objects.select_for_update().filter(activity=activity, student_id__in=expected)
    if grades.exists():
        raise ValidationError(STALE)
    template = FacultyGradingService.resolve_template_for_offering(offering)
    if template.pk != activity.template_period.template_id:
        raise ValidationError(STALE)
    base = FacultyGradingService.resolve_base_value(offering, template)
    saved = FacultyGradingService.upsert_activity_scores(
        user=actor, activity=activity, score_payload=[dict(student_id=k, raw_score=v) for k, v in expected.items()],
        audit_reason="AC_POST",
    )
    written = {g.student_id: g for g in grades.filter(is_active=True, is_excused=False, encoded_by_user=actor)}
    if (saved != len(selected) or {k: g.raw_score for k, g in written.items()} != expected
            or any(g.computed_score != FacultyGradingService.compute_activity_score(
                raw_score=g.raw_score, total_score=activity.total_score, base_value=base,
                score_input_mode=ScoreInputMode.RAW_BASE50,
            ) for g in written.values())):
        raise ValidationError("Grade Book reconciliation failed. No selected scores were posted.")
    assert_open(offering, activity.template_period)
    authority(actor, assessment)
    posting = GradePosting.objects.create(
        id=uuid.UUID(data["nonce"]), actor=actor, assessment=assessment, activity=activity, period=activity.template_period,
        target_snapshot=state["target"], selection_digest=digest(data), posted=len(selected),
        undertaking_version=UNDERTAKING_VERSION, undertaking_text=UNDERTAKING,
        excluded=len(rows)-len(selected), conflicts=sum(r["conflict"] for r in rows),
    )
    PostingReceipt.objects.bulk_create([
        PostingReceipt(posting=posting, assessment=assessment, student_id=r["result"].issue.student_id,
                       result=r["result"], revision_id=r["result"].revision_id, initial_score=r["initial"],
                       confirmed_score=r["score"], grade=written[r["result"].issue.student_id],
                       computed_score=written[r["result"].issue.student_id].computed_score)
        for r in selected
    ])
    roster = set(services.eligible_enrollments(offering).values_list("student_id", flat=True))
    services._audit(actor, "FACULTY", offering, "AC_GRADE_POSTED", posting, posted=len(selected),
                    activity_id=activity.pk, class_wide=set(expected) == roster)
    from .posting_mail import enqueue
    transaction.on_commit(lambda: enqueue(posting), robust=True)
    return posting
