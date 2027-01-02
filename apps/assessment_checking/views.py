from django import forms
from django.core.exceptions import PermissionDenied, ValidationError
from django.db import transaction
from django.http import HttpResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_http_methods

from apps.academics.models import CourseOffering
from apps.academics.services import AcademicGovernanceService
from apps.core.services.features import FeatureSettingsService
from apps.departmental_exams.models import QuestionnairePrintRelease
from apps.enrollment.models import Enrollment

from . import services
from .models import CheckingAssessment, AssessmentSitting, AnswerSheetIssue
from .printing import sheet_pdf, sheets_pdf


class RegistrationForm(forms.Form):
    title = forms.CharField(max_length=160)
    release = forms.ModelChoiceField(queryset=QuestionnairePrintRelease.objects.none(), required=False,
                                    help_text="Choose an approved generated exam, or leave blank for standalone.")
    question_count = forms.IntegerField(min_value=1, max_value=75, required=False)
    answers = forms.CharField(required=False, max_length=150, help_text="Standalone only: enter A–D in item order.")


class ActionForm(forms.Form):
    action = forms.ChoiceField(choices=[(value, value) for value in ("special", "amend", "issue", "replace", "void")])
    sitting = forms.IntegerField(min_value=1, required=False)
    enrollment = forms.IntegerField(min_value=1, required=False)
    issue = forms.IntegerField(min_value=1, required=False)
    text = forms.CharField(max_length=250, required=False)


def _portal(request, portal):
    scope = request.scope
    tenant_id, campus_id = scope.get("tenant_id"), scope.get("campus_id")
    if (not request.user.is_authenticated or not request.user.is_active or not tenant_id or not campus_id
            or not FeatureSettingsService.is_assessment_checking_enabled(tenant_id=tenant_id)
            or not services.has_checking_permissions(request.user, portal, tenant_id, campus_id)):
        raise PermissionDenied("Assessment Checking is unavailable.")
    return tenant_id, campus_id


def _offering(request, portal, offering_id):
    tenant, campus = _portal(request, portal)
    return _scoped_offering(request, portal, offering_id, tenant, campus)


def _scoped_offering(request, portal, offering_id, tenant, campus):
    offerings = CourseOffering.objects.select_related(
        "tenant", "campus", "department", "academic_year", "term", "course", "section",
    )
    offering = get_object_or_404(offerings, pk=offering_id, tenant_id=tenant, campus_id=campus)
    services.require_access(request.user, offering, portal=portal)
    return offering


def _route(portal, name, **kwargs):
    return reverse(f"assessment_checking_{portal.lower()}:{name}", kwargs=kwargs)


def _render(request, template, portal, **context):
    return render(request, f"assessment_checking/{template}.html", {
        "portal": portal,
        "base_template": f"assessment_checking/{portal.lower()}_shell.html",
        "home_url": _route(portal, "index"),
        **context,
    })


def _guided_index(request, tenant, campus):
    from .faculty_dashboard import landing

    year, term = AcademicGovernanceService.resolve_active_scope(tenant_id=tenant)
    key = f"{request.user.pk}:{tenant}:{campus}:{year.pk if year else ''}:{term.pk if term else ''}"
    preferences = request.session.get("scandesk_filters", {})
    if request.GET.get("reset_filters") == "1":
        if key in preferences:
            del preferences[key]
            request.session["scandesk_filters"] = preferences
        return redirect(_route("FACULTY", "index"))
    saved = preferences.get(key, {}) if term else {}
    filters = {name: request.GET.get(name, saved.get(name)) for name in ("offering", "kind", "period")}
    context = landing(
        request.user, tenant, campus, filters["offering"], filters["kind"], request.scope["campus_ids"],
        filters["period"], (year, term),
    )
    selected = context["selected_offering"]
    valid = dict(offering=str(selected.pk) if selected else "", kind=context["kind"], period=context["selected_period"])
    if term and (saved or any(name in request.GET for name in filters)) and valid != saved:
        preferences.pop(key, None)
        preferences[key] = valid
        request.session["scandesk_filters"] = dict(list(preferences.items())[-12:])
    return _render(request, "guided", "FACULTY", **context)


@never_cache
@require_http_methods(["GET", "POST"])
def index(request, portal):
    tenant, campus = _portal(request, portal)
    if portal == "FACULTY" and request.method == "GET" and not request.GET.get("advanced"):
        return _guided_index(request, tenant, campus)
    offerings = []
    for offering in CourseOffering.objects.filter(tenant_id=tenant, campus_id=campus, is_active=True, status="OPEN"
                                                 ).select_related("course", "section"):
        try:
            services.require_access(request.user, offering, portal=portal)
        except PermissionDenied:
            continue
        offerings.append((offering, _route(portal, "offering", offering_id=offering.id)))
    resolved = None
    error = ""
    if request.method == "POST":
        try:
            resolved = services.resolve_qr(
                request.user, request.POST.get("qr", ""), portal=portal, tenant_id=tenant, campus_id=campus,
            )
        except PermissionDenied:
            resolved = None
            error = "Sheet identifier is invalid, retired, or unavailable in this scope."
    from .contestation import authorized
    return _render(request, "index", portal, can_contest=portal == "ADMIN" and authorized(request.user, tenant, campus),
                   offerings=offerings, resolved=resolved, error=error)


@require_http_methods(["GET", "POST"])
def activity_view(request, offering_id, activity_id):
    from . import faculty_workflow, posting
    offering = _offering(request, "FACULTY", offering_id)
    faculty_workflow.require_active(offering)
    activity = get_object_or_404(posting.activity_options(offering), pk=activity_id)
    if not posting.supports_paper(activity):
        raise PermissionDenied
    existing = getattr(activity, "paper_checking", None)
    if request.method == "GET" and existing:
        faculty_workflow.require_activity(existing)
        return redirect(_route("FACULTY", "detail", assessment_id=existing.pk))
    error = ""
    if request.method == "POST":
        try:
            assessment = faculty_workflow.formative_context(request.user, offering, activity.pk, request.POST.get("answers", ""))
        except ValidationError as exc:
            error = " ".join(exc.messages)
        else:
            return redirect(_route("FACULTY", "detail", assessment_id=assessment.pk))
    count = int(activity.total_score)
    blocks = [dict(start=start, end=min(start + 14, count), questions=range(start, min(start + 14, count) + 1))
              for start in range(1, count + 1, 15)]
    return _render(request, "activity", "FACULTY", activity=activity, offering=offering, error=error,
                   question_blocks=blocks, entered_answers=request.POST.get("answers", "")[:150])


@require_http_methods(["POST"])
def examination_view(request, offering_id):
    from . import faculty_workflow
    offering = _offering(request, "FACULTY", offering_id)
    faculty_workflow.require_active(offering)
    choice = forms.IntegerField(min_value=1, max_value=2**63 - 1)
    try:
        release_id = choice.clean(request.POST.get("examination"))
        assessment = faculty_workflow.open_generated(request.user, offering, release_id)
    except ValidationError as exc:
        raise PermissionDenied("This exam is unavailable for this section. Refresh TMP ScanDesk.") from exc
    return redirect(_route("FACULTY", "detail", assessment_id=assessment.pk))


@require_http_methods(["GET", "POST"])
def offering_view(request, portal, offering_id):
    offering = _offering(request, portal, offering_id)
    form = RegistrationForm(request.POST or None)
    # Show only releases that satisfy the exact enrollment/offering and immutable-revision rules.
    releases = QuestionnairePrintRelease.objects.filter(
        cycle_course__cycle__tenant_id=offering.tenant_id, status="ACTIVE",
        generation_revision__status__in=["GENERATED", "LOCKED"],
    ).select_related("generation_revision__cycle_course__cycle")
    allowed = []
    for release in releases:
        try:
            services._generated_sets(release, offering)
        except (ValidationError, PermissionDenied):
            continue
        allowed.append(release.id)
    form.fields["release"].queryset = releases.filter(pk__in=allowed)
    form.fields["release"].label_from_instance = lambda release: (
        f"{release.cycle_course.course.code} | Revision {release.generation_revision.revision_number}"
    )
    if request.method == "POST" and form.is_valid():
        try:
            release = form.cleaned_data["release"]
            assessment = services.register(
                request.user, offering.id, portal=portal, title=form.cleaned_data["title"],
                question_count=form.cleaned_data["question_count"], answers=form.cleaned_data["answers"],
                release_id=release.id if release else None,
            )
            return redirect(_route(portal, "detail", assessment_id=assessment.id))
        except (ValidationError, PermissionDenied) as exc:
            form.add_error(None, exc if isinstance(exc, ValidationError) else "Access denied.")
    assessments = [(row, _route(portal, "detail", assessment_id=row.id))
                   for row in CheckingAssessment.objects.filter(offering=offering)]
    return _render(request, "offering", portal, offering=offering, form=form, assessments=assessments)


def paper_response(issues):
    response = HttpResponse(sheets_pdf(issues, personalized=True), content_type="application/pdf")
    response["Content-Disposition"] = 'inline; filename="personalized-letter-sheets.pdf"'
    response["Cache-Control"] = "private, no-store"
    return response


@require_http_methods(["GET", "POST"])
def activity_paper(request, assessment_id):
    from urllib.parse import urlencode
    from . import faculty_workflow
    tenant, campus = _portal(request, "FACULTY")
    assessment = get_object_or_404(
        CheckingAssessment, pk=assessment_id, grade_activity__isnull=False,
        offering__tenant_id=tenant, offering__campus_id=campus,
    )
    offering = _scoped_offering(request, "FACULTY", assessment.offering_id, tenant, campus)
    faculty_workflow.require_active(offering)
    if request.method == "POST":
        try:
            issues = faculty_workflow.issue_regular(request.user, assessment,
                services.eligible_enrollments(offering).values_list("pk", flat=True))
            if not issues:
                raise ValidationError("No eligible students are available.")
        except (ValidationError, Enrollment.DoesNotExist):
            return HttpResponse("Current answer sheets are unavailable. Check the roster and issuance history.", status=409)
        ticket = faculty_workflow.paper_ticket(request.user, assessment, issues)
        return redirect(request.path + "?" + urlencode({"issued": ticket}))
    return paper_response(faculty_workflow.issued_paper(
        request.user, offering, request.GET.get("issued", ""), assessment_id=assessment.pk,
    ))


@require_http_methods(["GET", "POST"])
def detail(request, portal, assessment_id):
    from .scan_launch import connection_url
    tenant, campus = _portal(request, portal)
    assessment = get_object_or_404(CheckingAssessment, pk=assessment_id,
                                   offering__tenant_id=tenant, offering__campus_id=campus)
    offering = _scoped_offering(request, portal, assessment.offering_id, tenant, campus)
    if assessment.scope_snapshot != services.scope_snapshot(offering):
        raise PermissionDenied("The offering identity has changed.")
    error = ""
    status = 200
    if portal == "FACULTY" and request.method == "GET" and not request.GET.get("advanced"):
        from . import faculty_dashboard, faculty_workflow
        from .scan_views import _digest, _require_scope, scan_origin
        from .models import ScanDevice
        from django.utils import timezone

        progress = faculty_dashboard.progress(assessment)
        available = True
        try:
            _require_scope(request.user, assessment, portal)
        except PermissionDenied:
            available = False
        authorized = available and request.is_secure() and ScanDevice.objects.filter(
            assessment=assessment, operator=request.user, portal=portal, activated_at__isnull=False,
            revoked_at__isnull=True, expires_at__gt=timezone.now(),
            account_stamp=_digest(request.user.get_session_auth_hash()),
            activation_origin__in=[scan_origin(request), ""],
        ).exists()
        print_url = ""
        if assessment.generation_revision_id:
            for contribution, release in faculty_workflow.printable_exams(request.user, offering):
                if release.generation_revision_id == assessment.generation_revision_id:
                    print_url = reverse("departmental_exams:personalized_answer_sheet_overview", args=[contribution.pk, release.pk])
                    break
        return _render(request, "guided_assessment", portal, assessment=assessment, offering=offering,
                       progress=progress, available=available, authorized=authorized, print_url=print_url,
                       launch_url=connection_url(request, assessment, portal) if available else "")
    if request.method == "POST":
        form = ActionForm(request.POST)
        if form.is_valid():
            data = form.cleaned_data
            try:
                with transaction.atomic():
                    action = data["action"]
                    if action == "special":
                        services.add_special_sitting(request.user, assessment.id, portal=portal, label=data["text"])
                    elif action == "amend":
                        services.amend_key(request.user, assessment.id, portal=portal, answers=data["text"])
                    elif action == "void":
                        issue = get_object_or_404(AnswerSheetIssue, pk=data["issue"], sitting__assessment=assessment)
                        services.void_sheet(request.user, issue.id, portal=portal, reason=data["text"])
                    else:
                        sitting = get_object_or_404(AssessmentSitting, pk=data["sitting"], assessment=assessment)
                        issue = services.issue_sheet(
                            request.user, sitting.id, data["enrollment"], portal=portal,
                            replace_id=data["issue"] if action == "replace" else None, reason=data["text"],
                        )
                        if assessment.generation_revision_id or assessment.grade_activity_id:
                            return paper_response([issue])
                        response = HttpResponse(sheet_pdf(issue), content_type="application/pdf")
                        response["Content-Disposition"] = f'inline; filename="answer-sheet-{issue.public_id.hex}.pdf"'
                        response["Cache-Control"] = "private, no-store"
                        return response
                return redirect(_route(portal, "detail", assessment_id=assessment.id))
            except PermissionDenied:
                raise
            except (ValidationError, Enrollment.DoesNotExist, services.PersonalizedAnswerSheetAssignment.DoesNotExist) as exc:
                status = 409
                error = " ".join(exc.messages) if isinstance(exc, ValidationError) else "Enrollment or prepared assignment unavailable."
        else:
            error = "Select a valid action."
    enrollments = Enrollment.objects.filter(
        course_offering=offering, tenant_id=tenant, campus_id=campus,
        academic_year_id=offering.academic_year_id, term_id=offering.term_id,
        is_active=True, enrollment_status=Enrollment.Status.ACTIVE, student__tenant_id=tenant,
        student__is_active=True, student__status="ACTIVE",
    ).select_related("student")
    sittings = assessment.sittings.order_by("number")
    issues = AnswerSheetIssue.objects.filter(sitting__assessment=assessment, student__tenant_id=tenant).select_related(
        "sitting", "student", "answer_key", "replacement"
    ).order_by("sitting__number", "enrollment_id", "-attempt")
    response = _render(request, "detail", portal, launch_url=connection_url(request, assessment, portal), assessment=assessment,
                       offering=offering, enrollments=enrollments, sittings=sittings, issues=issues, error=error)
    response.status_code = status
    return response
