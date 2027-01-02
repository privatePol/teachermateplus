"""Authorized registration and issuance. All mutations share the offering lock."""
import base64
import binascii
import uuid
from contextlib import contextmanager

from django.conf import settings
from django.core.exceptions import PermissionDenied, ValidationError
from django.db import OperationalError, connection, transaction
from django.db.models import Exists, Max, OuterRef, Q
from django.utils import timezone
from django.utils.crypto import constant_time_compare, salted_hmac

from apps.academics.models import CourseOffering, FacultyAssignment
from apps.core.services.audit import AuditService
from apps.core.services.features import FeatureSettingsService
from apps.core.services.permissions import PermissionService
from apps.core.services.scope import ScopeService
from apps.core.services.settings import lock_active_scope
from apps.departmental_exams.models import (
    CycleCourse, ExaminationCycle, ExamGenerationRevision, PersonalizedAnswerSheetAssignment,
    QuestionnaireLegacyCampusCoverage, QuestionnairePrintRelease,
)
from apps.departmental_exams.personalized_answer_sheets import PersonalizedAnswerSheetService
from apps.enrollment.models import Enrollment
from apps.students.models import Student

from .models import CheckingAssessment, AssessmentSitting, AnswerKeyVersion, AnswerSheetIssue

FACULTY_PERMISSION = "assessment_checking.manage_own"
ADMIN_PERMISSION = "assessment_checking.delegate"
LAYOUT_VERSION = "ncba-tmp-letter-20261215-v1-qr2"
SCOPE_FIELDS = ("tenant_id", "campus_id", "academic_year_id", "term_id", "course_id", "section_id", "department_id")


def scope_snapshot(offering):
    return {field: getattr(offering, field) for field in SCOPE_FIELDS}


def has_checking_permissions(actor, portal, tenant_id, campus_id):
    """Require scoped checking assignment and effective portal access.

    For ordinary users, effective RBAC is assigned role/direct grants minus
    direct DENY. Superusers still need an explicit checking assignment.
    Fetch current scoped permissions at each authorization boundary.
    """
    if portal not in {"ADMIN", "FACULTY"} or not actor.is_authenticated or not actor.is_active:
        return False
    permission = ADMIN_PERMISSION if portal == "ADMIN" else FACULTY_PERMISSION
    portal_permission = "admin_portal.access" if portal == "ADMIN" else "faculty_portal.access"
    codes = PermissionService.get_effective_permission_codes(actor, tenant_id, campus_id)
    if permission not in codes or portal_permission not in codes:
        return False
    return not actor.is_superuser or PermissionService.has_assigned_permission(
        actor, permission, tenant_id, campus_id
    )


def require_department(actor, offering, permission):
    tenant_id, campus_id = offering.tenant_id, offering.campus_id
    if offering.department_id not in ScopeService.get_accessible_department_ids(actor, tenant_id, campus_id):
        raise PermissionDenied("The offering is outside the delegated department scope.")
    # Permission-bearing roles must cover the actual department. A different
    # role in a sibling department must not expand delegated checking authority.
    direct_allow = PermissionService._scoped_user_permissions(actor, tenant_id, campus_id).filter(
        permission__code=permission, grant_type="ALLOW",
    ).exists()
    if not direct_allow:
        grant_roles = PermissionService._scoped_user_roles(actor, tenant_id, campus_id).filter(
            role__role_permissions__permission__code=permission,
            role__role_permissions__permission__is_active=True,
        )
        department_ids = grant_roles.filter(
            department__tenant_id=tenant_id, department__campus_id=campus_id, department__is_active=True,
        ).values_list("department_id", flat=True)
        if not grant_roles.filter(department__isnull=True).exists() and offering.department_id not in (
            ScopeService.expand_department_ids(department_ids, tenant_id=tenant_id, campus_id=campus_id)
        ):
            raise PermissionDenied("The delegated checking grant does not cover this department.")


def require_access(actor, offering, *, portal):
    tenant_id, campus_id = offering.tenant_id, offering.campus_id
    if (
        portal not in {"ADMIN", "FACULTY"} or not actor.is_authenticated or not actor.is_active
        or not offering.is_active or offering.status != CourseOffering.Status.OPEN
        or not all(entity.is_active for entity in (
            offering.tenant, offering.campus, offering.department, offering.academic_year,
            offering.term, offering.course, offering.section,
        ))
        or offering.campus.tenant_id != tenant_id
        or offering.section.tenant_id != tenant_id or offering.section.campus_id != campus_id
        or offering.department.tenant_id != tenant_id or offering.department.campus_id != campus_id
        or offering.course.tenant_id != tenant_id or offering.academic_year.tenant_id != tenant_id
        or offering.term.tenant_id != tenant_id or offering.term.academic_year_id != offering.academic_year_id
        or not FeatureSettingsService.is_assessment_checking_enabled(tenant_id=tenant_id)
        or tenant_id not in ScopeService.get_accessible_tenant_ids(actor)
        or campus_id not in ScopeService.get_accessible_campus_ids(actor, tenant_id)
    ):
        raise PermissionDenied("Assessment Checking is unavailable for this offering.")
    if not has_checking_permissions(actor, portal, tenant_id, campus_id):
        raise PermissionDenied("Assessment Checking permission is required.")
    if portal == "ADMIN":
        require_department(actor, offering, ADMIN_PERMISSION)
    elif not FacultyAssignment.objects.filter(
        faculty_user=actor, offering=offering, is_active=True,
        response_status=FacultyAssignment.ResponseStatus.ACCEPTED,
    ).filter(
        Q(tenant_id=tenant_id) | Q(tenant_id__isnull=True),
        Q(campus_id=campus_id) | Q(campus_id__isnull=True),
    ).exists():
        raise PermissionDenied("An accepted faculty assignment is required.")


def locked_offering(actor, offering_id, portal, *, nowait=False):
    offering = CourseOffering.objects.select_for_update(nowait=nowait).get(pk=offering_id)
    require_access(actor, offering, portal=portal)
    return offering


def _audit(actor, portal, offering, action, obj, **metadata):
    AuditService.log_event(
        action=action, portal=portal, actor=actor, tenant=offering.tenant_id,
        campus=offering.campus_id, entity_type=type(obj).__name__, entity_id=obj.pk,
        metadata={"offering_id": offering.id, **metadata},
    )


def _required_label(value, limit):
    value = (value or "").strip()
    if not value or len(value) > limit:
        raise ValidationError(f"Enter text of 1 to {limit} characters.")
    return value


def _answers(value, count):
    if isinstance(value, str):
        value = list("".join(value.upper().split()))
    if not isinstance(value, list) or len(value) != count or any(a not in ("A", "B", "C", "D") for a in value):
        raise ValidationError("Enter exactly one A–D answer per active question.")
    return value


def _campus_releases(campus_id):
    scoped = QuestionnairePrintRelease.objects.filter(
        cycle_course_id=OuterRef("cycle_course_id"),
        scope_kind=QuestionnairePrintRelease.ScopeKind.SCOPED,
        target_campus_id=campus_id,
    )
    legacy_coverage = QuestionnaireLegacyCampusCoverage.objects.filter(
        release_id=OuterRef("pk"), campus_id=campus_id, retired_at__isnull=True,
    )
    return QuestionnairePrintRelease.objects.filter(
        status=QuestionnairePrintRelease.Status.ACTIVE, active_marker=1,
    ).filter(
        Q(scope_kind=QuestionnairePrintRelease.ScopeKind.SCOPED, target_campus_id=campus_id)
        | (Q(scope_kind=QuestionnairePrintRelease.ScopeKind.LEGACY_COURSE_WIDE)
           & Exists(legacy_coverage) & ~Exists(scoped))
    )


def _require_released_revision(release, offering):
    revision = release.generation_revision
    if (
        release.cycle_course_id != revision.cycle_course_id
        or revision.status not in {ExamGenerationRevision.Status.GENERATED, ExamGenerationRevision.Status.LOCKED}
        or (revision.cycle_course.cycle.processing_mode == ExaminationCycle.ProcessingMode.AUTOMATIC_GENERATION
            and revision.status != ExamGenerationRevision.Status.GENERATED)
        or revision.current_marker != 1
        or not FeatureSettingsService.is_departmental_exam_builder_enabled(tenant_id=offering.tenant_id)
    ):
        raise ValidationError("A current released examination revision is required.")
    PersonalizedAnswerSheetService._validate_offering_scope(release=release, offering=offering)


def _require_new_generated_policy(revision):
    if (revision.cycle_course.exam_classification == CheckingAssessment.Kind.DEPARTMENTAL
            and revision.set_policy_snapshot):
        raise ValidationError("Departmental Assessment Checking requires course-level Set A/B. "
                              "This revision has section sets.")


def _generated_sets(release, offering):
    now = timezone.now()
    if (not release.print_from <= now < release.print_until
            or not _campus_releases(offering.campus_id).filter(pk=release.id).exists()):
        raise ValidationError("An active questionnaire print window for this campus is required.")
    return _released_sets(release, offering)


def _released_sets(release, offering):
    _require_released_revision(release, offering)
    revision = release.generation_revision
    kind = revision.cycle_course.exam_classification
    if kind not in {CheckingAssessment.Kind.DEPARTMENTAL, CheckingAssessment.Kind.STANDARDIZED}:
        raise ValidationError("The examination classification must be confirmed.")
    PersonalizedAnswerSheetService._validate_generated_output(revision=revision)
    codes = PersonalizedAnswerSheetService._saved_section_codes(revision=revision, offering=offering) or ("A", "B")
    if (revision.set_policy_snapshot or {}).get("schema") == "section-sets-v1":
        if codes != (f"S{offering.pk}",):
            raise ValidationError("The exact historical section set is missing.")
    elif len(codes) != 2 or {code[-1] for code in codes} != {"A", "B"}:
        raise ValidationError("Checking requires a saved A/B set pair.")
    sets = list(revision.generated_sets.filter(set_code__in=codes).order_by("set_code"))
    if len(sets) != len(codes):
        raise ValidationError("The exact saved sets are missing.")
    return sets


def _lock_exam_course(cycle_id, course_id):
    # Match the cycle/course prefix used by the existing release and preparation services.
    ExaminationCycle.objects.select_for_update().get(pk=cycle_id)
    CycleCourse.objects.select_for_update().get(pk=course_id, cycle_id=cycle_id)


def _lock_release(release_id, tenant_id):
    candidate = QuestionnairePrintRelease.objects.filter(
        pk=release_id, cycle_course__cycle__tenant_id=tenant_id
    ).values("cycle_course_id", "cycle_course__cycle_id").first()
    if candidate is None:
        raise PermissionDenied("Questionnaire release is unavailable.")
    _lock_exam_course(candidate["cycle_course__cycle_id"], candidate["cycle_course_id"])
    release = QuestionnairePrintRelease.objects.select_for_update().get(pk=release_id)
    release.generation_revision = ExamGenerationRevision.objects.select_for_update().get(pk=release.generation_revision_id)
    return release


def _effective_release(assessment, offering):
    # The registration release remains historical evidence. Authorize only the
    # campus entitlement for the exact registered revision and examination course.
    return _campus_releases(offering.campus_id).filter(
        cycle_course_id=assessment.print_release.cycle_course_id,
        generation_revision_id=assessment.generation_revision_id,
        cycle_course__cycle__tenant_id=offering.tenant_id,
        print_from__lte=timezone.now(),
    ).order_by("-released_at", "-pk")


def _key_for_set(generated_set, count):
    rows = list(generated_set.items.order_by("position").values_list("position", "correct_answer_snapshot"))
    if [position for position, _ in rows] != list(range(1, count + 1)):
        raise ValidationError("The saved answer-key positions are incomplete.")
    return _answers([answer for _, answer in rows], count)


@transaction.atomic
def register(actor, offering_id, *, portal, title, question_count=None, answers=None, release_id=None, grade_activity=None):
    offering = CourseOffering.objects.get(pk=offering_id)
    require_access(actor, offering, portal=portal)
    release = _lock_release(release_id, offering.tenant_id) if release_id else None
    offering = locked_offering(actor, offering_id, portal)
    title = _required_label(title, 160)
    if grade_activity and (release or grade_activity.offering_id != offering.pk or grade_activity.total_score != question_count):
        raise ValidationError("The Grade Book activity does not match this assessment.")
    if release:
        _require_new_generated_policy(release.generation_revision)
        sets = _generated_sets(release, offering)
        revision = release.generation_revision
        kind = revision.cycle_course.exam_classification
        if CheckingAssessment.objects.filter(offering=offering, generation_revision=revision).exists():
            raise ValidationError("This generated revision is already registered for the offering.")
        question_count = revision.final_item_count_snapshot
    else:
        if type(question_count) is not int or not 1 <= question_count <= 75:
            raise ValidationError("Question count must be between 1 and 75.")
        kind = CheckingAssessment.Kind.STANDALONE
        answers = _answers(answers, question_count)
    return _create_assessment(actor, offering, portal=portal, title=title, kind=kind, question_count=question_count,
                              answers=answers, release=release, sets=sets if release else (), grade_activity=grade_activity)


def _create_assessment(actor, offering, *, portal, title, kind, question_count, answers=None, release=None,
                       sets=(), grade_activity=None):
    assessment = CheckingAssessment.objects.create(
        offering=offering, scope_snapshot=scope_snapshot(offering), title=title, kind=kind,
        question_count=question_count, generation_revision=release.generation_revision if release else None,
        print_release=release, registered_by=actor, grade_activity=grade_activity,
        grade_period_id=grade_activity.template_period_id if grade_activity else None,
    )
    AssessmentSitting.objects.create(
        assessment=assessment, kind=AssessmentSitting.Kind.REGULAR, number=1, label="Regular", created_by=actor,
    )
    if release:
        for generated_set in sets:
            AnswerKeyVersion.objects.create(
                assessment=assessment, set_code=generated_set.set_code, version=1,
                answers=_key_for_set(generated_set, question_count), generated_set=generated_set, created_by=actor,
            )
    else:
        AnswerKeyVersion.objects.create(assessment=assessment, version=1, answers=answers, created_by=actor)
    _audit(actor, portal, offering, "AC_REGISTERED", assessment, kind=kind, count=question_count)
    return assessment


def _lock_assessment(actor, assessment_id, portal, *, generated_lifecycle=True, nowait=False):
    assessment = CheckingAssessment.objects.select_related("offering").get(pk=assessment_id)
    require_access(actor, assessment.offering, portal=portal)
    release = None
    if assessment.print_release_id and generated_lifecycle:
        course = assessment.print_release.cycle_course
        _lock_exam_course(course.cycle_id, course.id)
        release = _effective_release(assessment, assessment.offering).select_for_update().first()
        if release is None:
            raise ValidationError("No effective questionnaire release for this campus and registered revision.")
        release.generation_revision = ExamGenerationRevision.objects.select_for_update().get(
            pk=assessment.generation_revision_id
        )
    offering = locked_offering(actor, assessment.offering_id, portal, nowait=nowait)
    if assessment.scope_snapshot != scope_snapshot(offering):
        raise PermissionDenied("The assessment offering identity has changed.")
    if release:
        _generated_sets(release, offering)
    return assessment, offering, release


@transaction.atomic
def amend_key(actor, assessment_id, *, portal, answers):
    assessment, offering, _ = _lock_assessment(actor, assessment_id, portal, generated_lifecycle=False)
    if assessment.kind != CheckingAssessment.Kind.STANDALONE:
        raise ValidationError("Generated answer keys are bound to the immutable generated revision.")
    answers = _answers(answers, assessment.question_count)
    version = assessment.keys.aggregate(last=Max("version"))["last"] + 1
    key = AnswerKeyVersion.objects.create(
        assessment=assessment, version=version, answers=answers, created_by=actor,
    )
    _audit(actor, portal, offering, "AC_KEY_VERSION_CREATED", key, assessment_id=assessment.id, version=version)
    return key


@transaction.atomic
def add_special_sitting(actor, assessment_id, *, portal, label):
    assessment, offering, release = _lock_assessment(actor, assessment_id, portal)
    number = assessment.sittings.aggregate(last=Max("number"))["last"] + 1
    sitting = AssessmentSitting.objects.create(
        assessment=assessment, kind=AssessmentSitting.Kind.SPECIAL, number=number,
        label=_required_label(label, 100), created_by=actor,
    )
    _audit(actor, portal, offering, "AC_SITTING_CREATED", sitting, assessment_id=assessment.id,
           release_id=release.id if release else None)
    return sitting


def eligible_enrollments(offering):
    return Enrollment.objects.filter(
        course_offering=offering, tenant_id=offering.tenant_id, campus_id=offering.campus_id,
        academic_year_id=offering.academic_year_id, term_id=offering.term_id,
        is_active=True, enrollment_status=Enrollment.Status.ACTIVE,
        student__tenant_id=offering.tenant_id, student__campus_id=offering.campus_id,
        student__is_active=True, student__status=Student.Status.ACTIVE,
    )


def _eligible_enrollment(offering, enrollment_id):
    # Lock in offering -> enrollment -> student order. Separate point reads
    # avoid optimizer-dependent lock order from an enrollment/student join.
    # A class-list move may already hold enrollment/student locks and need an
    # offering FK lock. NOWAIT lets issuance release its locks and retry.
    nowait = connection.features.has_select_for_update_nowait
    enrollment = Enrollment.objects.select_for_update(nowait=nowait).get(
        pk=enrollment_id, course_offering=offering, tenant_id=offering.tenant_id,
        campus_id=offering.campus_id, academic_year_id=offering.academic_year_id,
        term_id=offering.term_id, is_active=True, enrollment_status=Enrollment.Status.ACTIVE,
    )
    try:
        student = Student.objects.select_for_update(nowait=nowait).get(
            pk=enrollment.student_id, tenant_id=offering.tenant_id, campus_id=offering.campus_id,
        )
    except Student.DoesNotExist as exc:
        raise Enrollment.DoesNotExist from exc
    if not student.is_active or student.status != Student.Status.ACTIVE:
        raise Enrollment.DoesNotExist
    return enrollment


def _assignment_key(assessment, enrollment):
    if assessment.generation_revision_id:
        try:
            assignment = PersonalizedAnswerSheetAssignment.objects.get(
                generation_revision_id=assessment.generation_revision_id,
                course_offering_id=assessment.offering_id, enrollment=enrollment,
            )
            key = assessment.keys.get(set_code=assignment.set_code, version=1)
        except (PersonalizedAnswerSheetAssignment.DoesNotExist, AnswerKeyVersion.DoesNotExist):
            raise ValidationError("Prepare the exact personalized set assignment before issuance.") from None
        if (
            not key.generated_set_id
            or key.generated_set.generation_revision_id != assessment.generation_revision_id
            or key.generated_set.set_code != assignment.set_code
            or key.answers != _key_for_set(key.generated_set, assessment.question_count)
        ):
            raise ValidationError("The personalized selection does not match the frozen generated key.")
        return assignment, key
    return None, assessment.keys.order_by("-version").first()


def _retire(issue, actor, status, reason):
    if not AnswerSheetIssue.objects.all()._retire_active(
        issue_id=issue.pk, status=status, actor=actor, timestamp=timezone.now(), reason=reason,
    ):
        raise ValidationError("Only an active sheet can be retired.")


@contextmanager
def issuance_transaction():
    try:
        with transaction.atomic():
            lock_active_scope()
            yield
    except OperationalError as exc:
        # Translate known contention only after the issuance transaction rolls back.
        if connection.vendor == "mysql" and exc.args and exc.args[0] in {1205, 1213, 3572}:
            raise ValidationError("Another update is in progress. Reload and retry issuance.") from exc
        raise


def _lock_issuance(actor, assessment_id, portal):
    from . import faculty_workflow

    nowait = connection.features.has_select_for_update_nowait
    assessment, offering, release = _lock_assessment(actor, assessment_id, portal, nowait=nowait)
    assessment.offering = offering
    faculty_workflow.require_active(offering)
    faculty_workflow.require_activity(assessment, lock=True)
    return assessment, offering, release


@issuance_transaction()
def issue_sheet(actor, sitting_id, enrollment_id, *, portal, replace_id=None, reason=""):
    sitting = AssessmentSitting.objects.get(pk=sitting_id)
    assessment, offering, release = _lock_issuance(actor, sitting.assessment_id, portal)
    enrollment = _eligible_enrollment(offering, enrollment_id)
    return _issue_locked_sheet(actor, assessment, offering, release, sitting, enrollment,
                               portal=portal, replace_id=replace_id, reason=reason)


def _issue_locked_sheet(actor, assessment, offering, release, sitting, enrollment, *,
                        portal, replace_id=None, reason=""):
    if release:
        _require_new_generated_policy(release.generation_revision)
    history = AnswerSheetIssue.objects.filter(sitting=sitting, enrollment=enrollment)
    prior = history.order_by("-attempt").first()
    if prior:
        if replace_id != prior.pk:
            raise ValidationError("This student already has an issuance. Select the latest sheet to reissue.")
        reason = _required_label(reason, 250)
        if prior.student_id != enrollment.student_id:
            raise ValidationError("Historical sheet student identity differs from the enrollment.")
        if prior.status == AnswerSheetIssue.Status.ACTIVE:
            _retire(prior, actor, AnswerSheetIssue.Status.SUPERSEDED, reason)
        assignment, key = prior.personalized_assignment, prior.answer_key
    else:
        if replace_id:
            raise ValidationError("No previous sheet exists for this sitting and enrollment.")
        assignment, key = _assignment_key(assessment, enrollment)
    issue = AnswerSheetIssue.objects.create(
        sitting=sitting, enrollment=enrollment, student_id=enrollment.student_id, personalized_assignment=assignment, answer_key=key,
        attempt=prior.attempt + 1 if prior else 1, layout_version=LAYOUT_VERSION, issued_by=actor,
        supersedes=prior, issuance_reason=reason,
    )
    _audit(actor, portal, offering, "AC_SHEET_REISSUED" if prior else "AC_SHEET_ISSUED", issue,
           sitting_id=sitting.id, enrollment_id=enrollment.id, key_id=key.id,
           supersedes_id=prior.id if prior else None, release_id=release.id if release else None, reason=reason)
    return issue


@issuance_transaction()
def issue_regular(actor, assessment, enrollment_ids):
    """Retrieve active labels or assign the first issuance; never replace implicitly."""
    assessment, offering, release = _lock_issuance(actor, assessment.pk, "FACULTY")
    sitting = assessment.sittings.get(number=1)
    requested = tuple(dict.fromkeys(enrollment_ids))
    issues = {}
    for enrollment_id in sorted(requested):
        enrollment = _eligible_enrollment(offering, enrollment_id)
        active = AnswerSheetIssue.objects.filter(sitting=sitting, enrollment=enrollment, active_marker=1).first()
        if active:
            if active.student_id != enrollment.student_id:
                raise ValidationError("The current enrollment does not match the issued label.")
            issues[enrollment_id] = active
        else:
            issues[enrollment_id] = _issue_locked_sheet(
                actor, assessment, offering, release, sitting, enrollment, portal="FACULTY",
            )
    return [issues[pk] for pk in requested]


@transaction.atomic
def void_sheet(actor, issue_id, *, portal, reason):
    issue = AnswerSheetIssue.objects.select_related("sitting").get(pk=issue_id)
    _, offering, _ = _lock_assessment(actor, issue.sitting.assessment_id, portal, generated_lifecycle=False)
    issue.refresh_from_db()
    if issue.status != AnswerSheetIssue.Status.ACTIVE:
        raise ValidationError("Only an active sheet can be voided.")
    reason = _required_label(reason, 250)
    _retire(issue, actor, AnswerSheetIssue.Status.VOID, reason)
    _audit(actor, portal, offering, "AC_SHEET_VOIDED", issue, reason=reason)


def _tag(public_id, secret=None):
    return salted_hmac("assessment-checking.sheet.v1", public_id.hex, secret=secret, algorithm="sha256").digest()[:16]


def qr_token(issue):
    payload = issue.public_id.bytes + _tag(issue.public_id)
    return "AC1." + base64.urlsafe_b64encode(payload).decode("ascii").rstrip("=")


def _qr_public_id(token):
    try:
        if not isinstance(token, str) or not token.startswith("AC1.") or len(token) != 47:
            raise ValueError
        payload = base64.b64decode(token[4:] + "=", altchars=b"-_", validate=True)
        if len(payload) != 32:
            raise ValueError
        public_id = uuid.UUID(bytes=payload[:16])
        if not any(constant_time_compare(payload[16:], _tag(public_id, secret))
                   for secret in [settings.SECRET_KEY, *settings.SECRET_KEY_FALLBACKS]):
            raise ValueError
        if not constant_time_compare(token[4:], base64.urlsafe_b64encode(payload).decode("ascii").rstrip("=")):
            raise ValueError
        return public_id
    except (ValueError, binascii.Error):
        raise ValueError("Invalid sheet identifier.") from None


def resolve_qr(actor, token, *, portal, tenant_id=None, campus_id=None):
    try:
        issue = AnswerSheetIssue.objects.select_related("sitting__assessment__offering").get(
            public_id=_qr_public_id(token),
        )
    except (ValueError, AnswerSheetIssue.DoesNotExist):
        raise PermissionDenied("Invalid sheet identifier.") from None
    assessment = issue.sitting.assessment
    require_access(actor, assessment.offering, portal=portal)
    if ((tenant_id is not None and assessment.offering.tenant_id != tenant_id)
            or (campus_id is not None and assessment.offering.campus_id != campus_id)):
        raise PermissionDenied("This sheet is outside the selected scope.")
    if (issue.status != AnswerSheetIssue.Status.ACTIVE or
            issue.student_id != issue.enrollment.student_id or
            issue.student.tenant_id != assessment.offering.tenant_id or
            not issue.student.is_active or issue.student.status != "ACTIVE" or
            issue.enrollment.course_offering_id != assessment.offering_id or
            not issue.enrollment.is_active or issue.enrollment.enrollment_status != Enrollment.Status.ACTIVE or
            any(getattr(issue.enrollment, field) != assessment.scope_snapshot[field]
                for field in ("tenant_id", "campus_id", "academic_year_id", "term_id")) or
            assessment.scope_snapshot != scope_snapshot(assessment.offering)):
        raise PermissionDenied("This sheet is no longer eligible.")
    release = None
    if assessment.generation_revision_id:
        release = _effective_release(assessment, assessment.offering).first()
        if release is None:
            raise PermissionDenied("The generated examination is no longer eligible.")
        try:
            _require_released_revision(release, assessment.offering)
        except ValidationError as exc:
            raise PermissionDenied("The generated examination is no longer eligible.") from exc
    _audit(actor, portal, assessment.offering, "AC_QR_VERIFIED", issue,
           sitting_id=issue.sitting_id, release_id=release.id if release else None)
    return issue
