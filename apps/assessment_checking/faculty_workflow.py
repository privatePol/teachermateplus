"""Faculty entry points for existing examination and Grade Book records."""

from django.core.exceptions import PermissionDenied, ValidationError
from django.db import connection, transaction
from django.http import Http404
from django.utils import timezone

from apps.academics.models import CourseOffering
from apps.academics.services import AcademicGovernanceService
from apps.departmental_exams.answer_key_release import FacultyAnswerKeyReleaseService
from apps.departmental_exams.exam_units import resolve_examination_unit
from apps.departmental_exams.models import AnswerKeyRelease, FacultyContribution
from apps.departmental_exams.personalized_answer_sheets import PersonalizedAnswerSheetService

from . import posting, services
from .models import AnswerSheetIssue, CheckingAssessment
from .services import issue_regular


def active_offerings(actor, tenant_id, campus_id):
    year, term = AcademicGovernanceService.resolve_active_scope(tenant_id=tenant_id)
    if not term:
        return []
    offerings = CourseOffering.objects.filter(
        tenant_id=tenant_id, campus_id=campus_id, academic_year=year, term=term,
        faculty_assignments__faculty_user=actor, faculty_assignments__is_active=True,
        faculty_assignments__response_status="ACCEPTED",
    ).select_related("tenant", "campus", "department", "academic_year", "term", "course", "section").distinct()
    allowed = []
    for offering in offerings.order_by("course__code", "section__code", "pk"):
        try:
            services.require_access(actor, offering, portal="FACULTY")
        except PermissionDenied:
            continue
        allowed.append(offering)
    return allowed


def require_active(offering):
    year, term = AcademicGovernanceService.resolve_active_scope(tenant_id=offering.tenant_id)
    if not term or (year.pk, term.pk) != (offering.academic_year_id, offering.term_id):
        raise PermissionDenied("This class is outside the current academic term.")


def contributions(actor, offering):
    return FacultyContribution.objects.filter(
        faculty_user=actor, active_marker=1, cycle_course__course_id=offering.course_id,
        cycle_course__cycle__tenant_id=offering.tenant_id,
        cycle_course__cycle__academic_year_id=offering.academic_year_id,
        cycle_course__cycle__term_id=offering.term_id,
    ).select_related("cycle_course__cycle", "cycle_course__course")


def exams(actor, offering, *, include_codes=False):
    now = timezone.now()
    releases = services._campus_releases(offering.campus_id).filter(
        cycle_course__cycle__tenant_id=offering.tenant_id,
        cycle_course__cycle__term_id=offering.term_id, print_from__lte=now, print_until__gt=now,
    ).select_related("generation_revision__cycle_course__cycle", "cycle_course__course")
    releases_by_primary = {}
    for release in releases:
        releases_by_primary.setdefault(release.cycle_course_id, []).append(release)
    for contribution in contributions(actor, offering):
        primary = resolve_examination_unit(contribution.cycle_course).primary
        for release in releases_by_primary.get(primary.pk, []):
            try:
                PersonalizedAnswerSheetService._release_context(contribution=contribution, release_id=release.pk)
                PersonalizedAnswerSheetService._require_authorized_offering(
                    contribution=contribution, release=release, offering=offering,
                )
                services._require_new_generated_policy(release.generation_revision)
                sets = services._generated_sets(release, offering)
            except (PermissionDenied, ValidationError, Http404):
                continue
            if include_codes:
                yield contribution, release, [saved_set.set_code for saved_set in sets]
            else:
                yield contribution, release


def require_generated_key_release(actor, assessment):
    """Preserve the Builder's recipient, campus, revision and set authorization."""
    if not assessment.generation_revision_id:
        return
    require_key_for_offering(actor, assessment.offering, assessment.generation_revision_id,
                             list(assessment.keys.values_list("set_code", flat=True)))


def require_key_for_offering(actor, offering, revision_id, codes):
    now = timezone.now()
    for contribution in contributions(actor, offering):
        release = AnswerKeyRelease.objects.filter(
            scope_kind=AnswerKeyRelease.ScopeKind.SCOPED,
            target_campus_id=offering.campus_id, recipient_course_id=contribution.cycle_course_id,
            generation_revision_id=revision_id, status=AnswerKeyRelease.Status.ACTIVE,
            active_marker=1, available_from__lte=now, available_until__gte=now,
        ).first()
        if release is None:
            continue
        if offering.pk not in PersonalizedAnswerSheetService._authorized_offering_ids(contribution=contribution):
            continue
        if not codes:
            break
        for code in codes:
            FacultyAnswerKeyReleaseService._authorized_release(
                contribution=contribution, release_id=release.pk, set_code=code, actor=actor, now=now,
            )
        return
    raise PermissionDenied("The exam answer key is not available for checking in this section.")


@transaction.atomic
def generated_context(actor, offering, release_id):
    require_active(offering)
    services.require_access(actor, offering, portal="FACULTY")
    release = services._lock_release(release_id, offering.tenant_id)
    offering = services.locked_offering(actor, offering.pk, "FACULTY")
    require_active(offering)
    services._generated_sets(release, offering)
    assessment = CheckingAssessment.objects.filter(offering=offering, generation_revision=release.generation_revision).first()
    if assessment:
        if assessment.scope_snapshot != services.scope_snapshot(offering):
            raise PermissionDenied("The class scope changed.")
        return assessment
    cycle = release.cycle_course.cycle
    return services.register(
        actor, offering.pk, portal="FACULTY", release_id=release.pk,
        title=f"{offering.course.code} {cycle.get_exam_period_display()}",
    )


@transaction.atomic
def formative_context(actor, offering, activity_id, answers):
    offering = services.locked_offering(actor, offering.pk, "FACULTY")
    require_active(offering)
    activity = posting.activity_options(offering).filter(pk=activity_id).select_for_update().first()
    if activity is None or not posting.supports_paper(activity):
        raise PermissionDenied("This Grade Book activity is unavailable for paper checking.")
    if posting.GradePosting.objects.filter(activity=activity).exclude(assessment__grade_activity=activity).exists():
        raise ValidationError("This activity already has a posting history from another assessment.")
    if hasattr(activity, "paper_checking"):
        existing = activity.paper_checking
        if (existing.scope_snapshot != services.scope_snapshot(offering) or existing.question_count != activity.total_score
                or existing.grade_period_id != activity.template_period_id):
            raise ValidationError("The activity no longer matches its paper assessment.")
        return existing
    return services.register(
        actor, offering.pk, portal="FACULTY", title=activity.title,
        question_count=int(activity.total_score), answers=answers, grade_activity=activity,
    )


def require_activity(assessment, *, lock=False):
    activity_id = assessment.grade_activity_id
    if activity_id is None and lock:
        activity_id = posting.GradePosting.objects.filter(assessment=assessment).values_list("activity_id", flat=True).first()
    if activity_id is None:
        return
    try:
        eligible = next(posting.activities(
            assessment, lock_id=activity_id if lock else None,
            lock_nowait=lock and connection.features.has_select_for_update_nowait,
        ), None)
    except ValidationError as exc:
        raise PermissionDenied("The Grade Book activity is unavailable for checking.") from exc
    if eligible is None:
        raise PermissionDenied("The activity no longer matches the issued paper assessment.")


PAPER_SALT = "assessment-checking.issued-paper.v1"


def paper_ticket(actor, assessment, issues, *, release_id=None):
    from django.core import signing
    return signing.dumps(
        {"actor": actor.pk, "assessment": assessment.pk, "release": release_id,
         "issues": [issue.pk for issue in issues]},
        salt=PAPER_SALT, compress=True,
    )


def issued_paper(actor, offering, ticket, *, release_id=None, permitted_enrollments=None, assessment_id=None):
    from django.core import signing
    try:
        claim = signing.loads(ticket, salt=PAPER_SALT)
    except signing.BadSignature:
        raise PermissionDenied("This print selection is unavailable.") from None
    if (claim["actor"] != actor.pk or claim["release"] != release_id
            or (assessment_id is not None and assessment_id != claim["assessment"])):
        raise PermissionDenied("This print selection is outside your scope.")
    services.require_access(actor, offering, portal="FACULTY")
    require_active(offering)
    assessment = CheckingAssessment.objects.filter(pk=claim["assessment"], offering=offering).first()
    if assessment is None or assessment.scope_snapshot != services.scope_snapshot(offering):
        raise PermissionDenied("The class scope changed.")
    if release_id:
        release = services._effective_release(assessment, offering).filter(pk=release_id).first()
        if release is None:
            raise PermissionDenied("This examination release is unavailable.")
        services._generated_sets(release, offering)
    elif not assessment.grade_activity_id:
        raise PermissionDenied("This activity has no paper assessment.")
    else:
        require_activity(assessment)
    eligible = services.eligible_enrollments(offering)
    if permitted_enrollments is not None:
        eligible = eligible.filter(pk__in=permitted_enrollments)
    issues = AnswerSheetIssue.objects.filter(
        pk__in=claim["issues"], sitting__assessment=assessment, sitting__number=1,
        enrollment__in=eligible, active_marker=1,
    ).select_related("student", "enrollment", "answer_key", "sitting")
    by_id = {issue.pk: issue for issue in issues if issue.student_id == issue.enrollment.student_id}
    if not by_id or len(by_id) != len(claim["issues"]):
        raise PermissionDenied("A sheet was replaced, retired or is no longer eligible. Select the current roster again.")
    for issue in by_id.values():
        issue.sitting.assessment = assessment
    return [by_id[pk] for pk in claim["issues"]]
