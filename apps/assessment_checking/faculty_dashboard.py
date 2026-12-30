"""Read-only presentation of authorized assessments and current class progress."""
from collections import Counter

from django.core.exceptions import PermissionDenied, ValidationError
from django.db.models import Count, Exists, F, OuterRef
from django.urls import reverse

from apps.academics.services import AcademicGovernanceService
from apps.tenants.models import Campus

from . import faculty_workflow, posting, review, services
from .models import CheckingAssessment, GradePosting, PostingReceipt, ScanPage, ScanResult


def class_roster(offering):
    return services.eligible_enrollments(offering).select_related("student").order_by(
        "student__last_name", "student__first_name", "student__student_no",
    )


def synchronized_students(roster, results):
    """Count existing current results, including ones needing faculty attention."""
    eligible = {enrollment.pk for enrollment in roster}
    return {
        entry.issue.enrollment_id for entry in results
        if entry.issue.enrollment_id in eligible and entry.issue.status == "ACTIVE"
        and entry.issue.student_id == entry.issue.enrollment.student_id
        and entry.page_bound and not entry.replaced and entry.latest_capture == entry.pk
    }


def progress(assessment):
    roster = list(class_roster(assessment.offering))
    results = list(review.workspace_results(assessment).select_related("issue__enrollment"))
    received = synchronized_students(roster, results)
    attention = {entry.issue.enrollment_id for entry in results
                 if entry.issue.enrollment_id in received
                 and review.workspace_state(entry, review.summary(entry, assessment)[2]) == "pending"}
    return dict(students=len(roster), synchronized=len(received), missing=len(roster) - len(received),
                needs_review=len(attention), percent=round(100 * len(received) / len(roster), 1) if roster else 0)


def _detail(assessment):
    return reverse("assessment_checking_faculty:detail", args=[assessment.pk])


def _state(card, assessment, available, student_count):
    if assessment and assessment.posted_count and assessment.posted_count == student_count and assessment.posting_target:
        activity, period = assessment.posting_target
        return dict(status="Posted", badge="good", action="Open Grade Book",
                    url=reverse("faculty_portal:activity_scores", args=[assessment.offering_id, period, activity]))
    if not available:
        return dict(status="Answer key unavailable", badge="warn", action="View assessment" if assessment else "View print options",
                    url=_detail(assessment) if assessment else card.get("print_url"), post_url=None)
    if assessment and assessment.received_count:
        return dict(status="Results available", badge="good", action="Review results",
                    url=reverse("assessment_checking_faculty:review_workspace", args=[assessment.pk]))
    if assessment:
        return dict(status="In progress", badge="muted", action="Continue checking", url=_detail(assessment))
    return dict(status="Ready", badge="good", action="Start checking")


def _cards(actor, offering, kind):
    roster = services.eligible_enrollments(offering)
    student_count = roster.count()
    results = ScanResult.objects.filter(
        batch__assessment__offering=offering, issue__sitting__assessment_id=F("batch__assessment_id"),
        issue__status="ACTIVE", issue__enrollment__in=roster, issue__student_id=F("issue__enrollment__student_id"),
    ).filter(Exists(ScanPage.objects.filter(pk=OuterRef("page_id"), batch_id=OuterRef("batch_id"),
                                          sequence=OuterRef("sequence"), replacement__isnull=True)))
    received = dict(results.order_by().values("batch__assessment_id").annotate(
        count=Count("issue__enrollment_id", distinct=True),
    ).values_list("batch__assessment_id", "count"))
    current = list(CheckingAssessment.objects.filter(offering=offering).select_related(
        "generation_revision__cycle_course__cycle", "print_release", "grade_period",
    ))
    posting_targets = {}
    for assessment_id, activity_id, period_id in GradePosting.objects.filter(assessment__in=current).order_by(
        "created_at", "pk",
    ).values_list("assessment_id", "activity_id", "period_id"):
        posting_targets.setdefault(assessment_id, (activity_id, period_id))
    linked_activities = {activity for activity, _ in posting_targets.values()}
    counts = Counter(PostingReceipt.objects.filter(
        assessment__in=current, student_id__in=roster.values("student_id"),
    ).values_list("assessment_id", flat=True))
    for assessment in current:
        assessment.posted_count = counts[assessment.pk]
        assessment.received_count = received.get(assessment.pk, 0)
        assessment.posting_target = posting_targets.get(assessment.pk)
    generated = {assessment.generation_revision_id: assessment for assessment in current
                 if assessment.generation_revision_id}
    formative = {assessment.grade_activity_id: assessment for assessment in current
                 if assessment.grade_activity_id}
    if kind != "activity":
        for contribution, release, codes in faculty_workflow.exams(actor, offering, include_codes=True):
            revision = release.generation_revision
            assessment = generated.pop(revision.pk, None)
            cycle = revision.cycle_course.cycle
            card = dict(title=assessment.title if assessment else f"{offering.course.code} {cycle.get_exam_period_display()}",
                        period=cycle.get_exam_period_display(), type="Examination",
                        questions=revision.final_item_count_snapshot, students=student_count,
                        post_url=reverse("assessment_checking_faculty:examination", args=[offering.pk]),
                        selection=f"{contribution.pk}:{release.pk}",
                        print_url=reverse("departmental_exams:personalized_answer_sheet_overview", args=[contribution.pk, release.pk]))
            try:
                faculty_workflow.require_key_for_offering(actor, offering, revision.pk, codes)
            except PermissionDenied:
                available = False
            else:
                available = True
            card.update(_state(card, assessment, available, student_count))
            if assessment:
                card.update(post_url=None, received=assessment.received_count)
            yield card
        for assessment in generated.values():
            release = services._effective_release(assessment, offering).first()
            if release is None:
                continue
            try:
                services._require_released_revision(release, offering)
                faculty_workflow.require_generated_key_release(actor, assessment)
            except (ValidationError, PermissionDenied):
                continue
            yield dict(title=assessment.title, period=assessment.generation_revision.cycle_course.cycle.get_exam_period_display(),
                       type="Examination", questions=assessment.question_count, students=student_count,
                       received=assessment.received_count,
                       **_state({}, assessment, True, student_count))
    if kind != "exam":
        try:
            targets = posting.activity_options(offering).order_by("template_period__sequence_no", "title", "pk")
        except (ValidationError, PermissionDenied):
            return
        for activity in targets:
            if not posting.supports_paper(activity) or (activity.pk in linked_activities and activity.pk not in formative):
                continue
            assessment = formative.get(activity.pk)
            card = dict(title=activity.title, period=activity.template_period.name, type="Grade Book activity",
                        questions=int(activity.total_score), students=student_count)
            if assessment is None:
                card.update(status="Answer key needed", badge="warn", action="Prepare answer key",
                            url=reverse("assessment_checking_faculty:activity", args=[offering.pk, activity.pk]))
            else:
                available = (assessment.grade_period_id == activity.template_period_id
                             and assessment.question_count == activity.total_score
                             and assessment.scope_snapshot == services.scope_snapshot(offering))
                card.update(_state(card, assessment, available, student_count), received=assessment.received_count)
                if not available:
                    card.update(status="Activity changed")
            yield card


def landing(actor, tenant, campus, offering_id, kind, campus_ids, period):
    offerings = faculty_workflow.active_offerings(actor, tenant, campus)
    selected = next((offering for offering in offerings if str(offering.pk) == offering_id), None)
    if len(offerings) == 1:
        selected = offerings[0]
    kind = kind if kind in {"exam", "activity"} else ""
    year, term = AcademicGovernanceService.resolve_active_scope(tenant_id=tenant)
    campuses = Campus.objects.filter(tenant_id=tenant, pk__in=campus_ids, is_active=True)
    allowed_campuses = [item for item in campuses if services.has_checking_permissions(actor, "FACULTY", tenant, item.pk)]
    groups = [(offering, list(_cards(actor, offering, kind))) for offering in ([selected] if selected else offerings)]
    periods = sorted({card["period"] for _, cards in groups for card in cards})
    period = period if period in periods else ""
    if period:
        groups = [(offering, [card for card in cards if card["period"] == period]) for offering, cards in groups]
    return dict(offerings=offerings, selected_offering=selected, kind=kind, allowed_campuses=allowed_campuses,
                current_campus=Campus.objects.get(pk=campus, tenant_id=tenant), academic_year=year, term=term,
                classes=groups, periods=periods, selected_period=period)
