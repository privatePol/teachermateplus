from django import forms
from django.core.exceptions import PermissionDenied, ValidationError
from django.db import transaction
from django.http import HttpResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.views.decorators.http import require_http_methods

from apps.academics.models import CourseOffering
from apps.core.services.features import FeatureSettingsService
from apps.departmental_exams.models import QuestionnairePrintRelease
from apps.enrollment.models import Enrollment

from . import services
from .models import CheckingAssessment, AssessmentSitting, AnswerSheetIssue
from .printing import sheet_pdf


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
        "base_template": "admin_portal/base.html" if portal == "ADMIN" else "faculty_portal/base.html",
        "home_url": _route(portal, "index"),
        **context,
    })


@require_http_methods(["GET", "POST"])
def index(request, portal):
    tenant, campus = _portal(request, portal)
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
    return _render(request, "index", portal, offerings=offerings, resolved=resolved, error=error)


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
                        response = HttpResponse(sheet_pdf(issue), content_type="application/pdf")
                        response["Content-Disposition"] = f'inline; filename="answer-sheet-{issue.public_id.hex}.pdf"'
                        response["Cache-Control"] = "private, no-store"
                        return response
                return redirect(_route(portal, "detail", assessment_id=assessment.id))
            except (ValidationError, PermissionDenied, Enrollment.DoesNotExist,
                    services.PersonalizedAnswerSheetAssignment.DoesNotExist) as exc:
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
    return _render(request, "detail", portal, launch_url=connection_url(request, assessment, portal), assessment=assessment, offering=offering,
                   enrollments=enrollments, sittings=sittings, issues=issues, error=error)
