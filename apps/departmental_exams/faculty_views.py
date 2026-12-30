from __future__ import annotations

import csv
import json
from contextlib import nullcontext
from functools import wraps

from django.conf import settings
from django.contrib import messages
from django.core.exceptions import PermissionDenied, ValidationError
from django.core import signing
from django.db import transaction
from django.db.models import Q
from django.core.paginator import Paginator
from django.http import Http404, HttpResponse, JsonResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.template.loader import render_to_string
from django.urls import reverse

from apps.enrollment.models import Enrollment
from django.utils import timezone
from django.views.decorators.http import require_GET, require_http_methods, require_POST
from django.views.decorators.cache import never_cache

from apps.core.decorators import portal_required
from apps.core.services.features import FeatureSettingsService
from apps.tenants.models import Tenant

from .contribution_authorization import (
    ContributionAuthorizationService,
    ContributionConflict,
    ContributionExpired,
    ContributionQuotaReached,
)
from .answer_key_release import FacultyAnswerKeyReleaseService
from .contribution_forms import (
    ContributionSubmitForm,
    FacultyCaseDeleteForm,
    FacultyCaseForm,
    FacultyCaseMemberReorderForm,
    MyCaseBundleForm,
    MyCaseForm,
    MyQuestionForm,
    QuestionCSVConfirmForm,
    QuestionCSVUploadForm,
    QuestionDOCXRowForm,
    QuestionDOCXUploadForm,
    QuestionDeleteForm,
    QuestionForm,
    QuestionMoveForm,
    QuestionReorderForm,
    QuestionReuseForm,
)
from .contribution_selectors import ContributionSelector
from .contribution_services import (
    ContributionDifficultyDeficient,
    ContributionDifficultyDistributionService,
    ContributionSectionCountMismatch,
    ContributionSectionCountService,
    ContributionSectionMovePolicy,
    SectionMoveInvalid,
    QuestionMutationService,
)
from .faculty_case_services import FacultyCaseMutationService, FacultyCasePolicy
from .duplicate_contract import IncompatibleImportPlan, LegacyPoolConflict
from .csv_import import CSV_FILENAME, QuestionCSVImportService
from .docx_import import QuestionDOCXImportService
from .import_sections import ImportSectionError, import_section_choices
from .models import (
    ExamBlueprint,
    ExamScenario,
    ExamScenarioMember,
    FacultyContribution,
    Question,
    QuestionBlueprintPlacement,
    QuestionImportBatch,
    QuestionBankItem,
)
from .scenario_content import (
    canonicalize_scenario_content,
    render_scenario_content_for_editor,
)
from .question_content import (
    RICH_HTML_V1,
    TEXT_FIELDS as QUESTION_CONTENT_FIELDS,
    render_question_content_for_editor,
)
from .question_reuse import (ReuseCapacityError, catalogue as reuse_catalogue,
                             copy_selected as copy_previous_questions,
                             destination_sections as reuse_destination_sections,
                             require_destination as require_reuse_destination)
from .questionnaire_printing import (
    FacultyQuestionnairePrintService,
    _questionnaire_paper_context,
)
from .personalized_answer_sheets import PersonalizedAnswerSheetService
from .my_questions import (
    QUESTION_FIELDS as BANK_QUESTION_FIELDS,
    authoring_scopes,
    catalogue_entries as bank_catalogue_entries,
    create_case as create_bank_case,
    create_question as create_bank_question,
    current_revision as current_bank_revision,
    historical_question_owner as historical_bank_question_owner,
    require_owner as require_bank_owner,
    require_case_enabled,
    require_scope as require_bank_scope,
    revise_case as revise_bank_case,
    revise_historical_case,
    revise_question as revise_bank_question,
)


def _scope(request):
    scope = getattr(request, "scope", {})
    tenant_id = scope.get("tenant_id") or getattr(request.user, "default_tenant_id", None)
    return tenant_id, scope.get("campus_id")


def _error_response(request, exc=None, *, default_status=400):
    if isinstance(exc, ContributionQuotaReached):
        status = 409
    elif isinstance(exc, ContributionConflict):
        status = 409
    elif isinstance(exc, ContributionExpired):
        status = 410
    elif isinstance(exc, PermissionDenied):
        status = 403
    else:
        status = default_status
    if isinstance(exc, ContributionQuotaReached):
        page = (
            "Contribution quota reached",
            f"You have reached the required quota of {exc.quota} questions. No additional questions were added.",
            "Return to your contribution workspace to review, reorder, delete, or submit your questions.",
        )
    else:
        page = {
        400: (
            "Request could not be processed",
            "The submitted page state is missing or invalid. No changes were made.",
            "Reload the current workspace and try the action again.",
        ),
        403: (
            "Action unavailable",
            "This contribution or action is not currently available to your account.",
            "Return to your contribution list and review the current read-only or eligibility state.",
        ),
        409: (
            "Page state is out of date",
            "The contribution changed after this page or preview was loaded. No stale change was applied.",
            "Return to the contribution list, reopen the workspace, and try again from the latest state.",
        ),
        410: (
            "Confidential preview expired",
            "This confidential CSV preview is no longer available and its stored row payload cannot be reused.",
            "Return to the contribution workspace and upload the CSV again.",
        ),
        }.get(status)
    if page is None:
        page = (
            "Request unavailable",
            "The requested action could not be completed.",
            "Return to your contribution list and try again.",
        )
    title, explanation, next_action = page
    return render(
        request,
        "departmental_exams/faculty/error.html",
        {
            "error_title": title,
            "error_explanation": explanation,
            "error_next_action": next_action,
            "return_url": reverse("departmental_exams:contribution_list"),
        },
        status=status,
    )


def _faculty_error_page(view_func):
    @wraps(view_func)
    def wrapped(request, *args, **kwargs):
        try:
            return view_func(request, *args, **kwargs)
        except (PermissionDenied, ContributionQuotaReached) as exc:
            return _error_response(request, exc, default_status=403)

    return wrapped


def _owner_contribution(request, contribution_id):
    tenant_id, campus_id = _scope(request)
    contribution = get_object_or_404(
        ContributionSelector.owner_queryset(user=request.user, tenant_id=tenant_id),
        pk=contribution_id,
    )
    ContributionAuthorizationService.require_common_read_access(
        user=request.user,
        tenant=contribution.cycle_course.cycle.tenant,
        request_tenant_id=tenant_id,
        request_campus_id=campus_id,
    )
    return contribution


def _case_presentation(contribution, questions, case_context):
    """Owner-scoped display order only; never persist numbering or placements."""
    if case_context is None:
        return [], [], {}
    _blueprint, sections = case_context
    scenarios = list(
        contribution.faculty_scenarios.filter(active_marker=1).select_related("section")
        .prefetch_related("members__question").order_by("created_at", "id")
    )
    if contribution.supersedes_id:
        blueprint, _sections = case_context
        for candidate in ExamScenario.objects.filter(
            blueprint=blueprint, contribution__isnull=True,
            active_marker=1, supersedes__isnull=False,
        ).select_related("section").order_by("created_at", "id"):
            try:
                FacultyCasePolicy.correction_admin_case(
                    contribution=contribution, scenario_id=candidate.id,
                    tenant_id=contribution.cycle_course.cycle.tenant_id,
                )
            except Http404:
                continue
            candidate.is_correction_admin = True
            candidate.case_member_count = candidate.members.filter(active_marker=1).count()
            scenarios.append(candidate)
    by_id = {question.id: question for question in questions}
    linked_ids = set()
    for scenario in scenarios:
        scenario.ordered_members = sorted(
            (member for member in scenario.members.all() if member.question_id in by_id),
            key=lambda member: (member.position, member.id),
        )
        linked_ids.update(member.question_id for member in scenario.ordered_members)
    placements = dict(
        QuestionBlueprintPlacement.objects.filter(
            question_id__in=by_id, blueprint=_blueprint
        ).values_list("question_id", "section_id")
    )
    groups, numbers = [], {}
    for section in sections or (None,):
        first_group_number = len(numbers)
        section_id = section.id if section else None
        cases = [case for case in scenarios if case.section_id == section_id]
        standalone = [question for question in questions if question.id not in linked_ids
                      and placements.get(question.id) == section_id]
        for case in cases:
            for member in case.ordered_members:
                numbers[member.question_id] = len(numbers) + 1
                member.question.presentation_number = numbers[member.question_id]
        for question in standalone:
            numbers[question.id] = len(numbers) + 1
            question.presentation_number = numbers[question.id]
        groups.append({
            "section": section,
            "cases": cases,
            "questions": standalone,
            "saved_question_count": len(numbers) - first_group_number,
        })
    # CSV/legacy Draft questions may legitimately await an explicit placement.
    # Recover only absent placements, never reinterpret a foreign/invalid one.
    unplaced = [question for question in questions if sections
                and question.id not in linked_ids and question.id not in placements]
    if unplaced:
        foreign_placements = QuestionBlueprintPlacement.objects.filter(
            question_id__in=[question.id for question in unplaced]
        ).exists()
        if foreign_placements:
            raise ValidationError("Saved question belongs to a different exam structure.")
        for question in unplaced:
            numbers[question.id] = len(numbers) + 1
            question.presentation_number = numbers[question.id]
            question.section_assignment_required = True
        groups.append({"section": None, "cases": [], "questions": unplaced,
                       "assignment_required": True,
                       "saved_question_count": len(unplaced)})
    # Invalid structure must not silently hide saved questions or Cases.
    if set(numbers) != set(by_id) or sum(len(g["cases"]) for g in groups) != len(scenarios):
        raise ValidationError("Saved Case/question section context is invalid. Ask an administrator to inspect it.")
    return groups, scenarios, numbers


def _workspace_context(request, contribution):
    questions = list(
        contribution.questions.filter(
            Q(import_batch__isnull=True)
            | Q(import_batch__status=QuestionImportBatch.Status.CONFIRMED)
        ).order_by("position", "id")
    )
    saved_count = len(questions)
    quota = contribution.quota_snapshot
    configuration = contribution.cycle_course.configuration
    cycle = contribution.cycle_course.cycle
    tenant_id, campus_id = _scope(request)
    try:
        authority = ContributionAuthorizationService.require_mutable_locked(
            user=request.user,
            contribution=contribution,
            configuration=configuration,
            request_tenant_id=tenant_id,
            request_campus_id=campus_id,
        )
        live_eligibility_read_only = False
    except PermissionDenied as exc:
        authority = None
        live_eligibility_read_only = str(exc) == (
            "No current qualifying teaching assignment remains."
        )
    active_import = (
        contribution.question_import_batches.filter(
            uploading_user=contribution.faculty_user,
            status__in=QuestionImportBatch.active_statuses(),
        )
        .order_by("created_at", "id")
        .first()
    )
    is_mutable = authority is not None and active_import is None
    effective_contribution_deadline = configuration.active_contribution_deadline
    contribution_deadline_passed = bool(
        effective_contribution_deadline
        and timezone.now() >= effective_contribution_deadline
    )
    reopened_draft = bool(
        configuration.reopened_contribution_deadline
        and not contribution.supersedes_id
    )
    quota_reached = is_mutable and saved_count >= quota
    difficulty_distribution = ContributionDifficultyDistributionService.evaluate(
        questions=questions,
        quota=quota,
        configuration=configuration,
    )
    try:
        case_context = FacultyCasePolicy.context(
            contribution=contribution,
            tenant_id=tenant_id,
            required=False,
        )
    except (PermissionDenied, ValidationError):
        case_context = None
    try:
        move_context = ContributionSectionMovePolicy.context(contribution=contribution)
    except SectionMoveInvalid:
        move_context = None
    # Moving eligibility must not replace the existing flat/global reorder UI
    # where Case authoring (and its grouped presentation) is unavailable.
    presentation_context = case_context
    presentation_sections, scenarios, _numbers = _case_presentation(
        contribution, questions, presentation_context
    )
    linked_question_ids = set(ExamScenarioMember.objects.filter(
        question_id__in=[row.id for row in questions]).values_list("question_id", flat=True))
    for question in questions:
        question.move_linked = question.id in linked_question_ids
    for scenario in scenarios:
        scenario.move_selection = json.dumps(ContributionSectionMovePolicy.case_selection(
            scenario, scenario.ordered_members), separators=(",", ":"))
    return {
        "contribution": contribution,
        "questions": questions,
        "standalone_questions": (questions if presentation_context is None else
                                 [q for group in presentation_sections for q in group["questions"]]),
        "presentation_sections": presentation_sections,
        "faculty_cases": scenarios,
        "section_presentation_enabled": presentation_context is not None,
        "section_move_enabled": move_context is not None and is_mutable,
        "saved_count": saved_count,
        "quota": quota,
        "remaining": max(quota - saved_count, 0),
        "progress_percent": round((saved_count / quota) * 100) if quota else 0,
        "configuration": configuration,
        "offering_snapshots": contribution.cycle_course.offering_snapshots.all(),
        "is_mutable": is_mutable,
        "reopened_draft": reopened_draft,
        "effective_contribution_deadline": effective_contribution_deadline,
        "contribution_deadline_passed": contribution_deadline_passed,
        "live_eligibility_read_only": live_eligibility_read_only,
        "quota_reached": quota_reached,
        "difficulty_distribution": difficulty_distribution,
        "section_submission_counts": ContributionSectionCountService.evaluate(
            contribution=contribution, questions=questions,
        ),
        "active_import": active_import,
        "active_import_progress": (
            QuestionCSVImportService.status_payload(active_import)
            if active_import
            else None
        ),
        "active_import_form": (
            QuestionCSVConfirmForm(initial={"file_sha256": active_import.file_sha256})
            if active_import
            else None
        ),
        "docx_import_enabled": FeatureSettingsService.is_departmental_exam_docx_import_enabled(
            tenant_id=cycle.tenant_id, default=False
        ),
        "case_authoring_enabled": case_context is not None,
        "case_mutation_enabled": case_context is not None and is_mutable,
        "question_reuse_enabled": is_mutable and FeatureSettingsService.is_departmental_exam_question_reuse_enabled(
            tenant_id=cycle.tenant_id, default=False),
    }


def _question_structure_options(request, contribution, question=None, scenario=None):
    tenant_id, _campus_id = _scope(request)
    context = FacultyCasePolicy.context(
        contribution=contribution,
        tenant_id=tenant_id,
        required=False,
    )
    if context is None:
        return {"sections": None, "require_section": False, "section_id": None, "scenario_id": None}
    blueprint, sections = context
    fixed_section = scenario.section if scenario else None
    section_id = None
    if fixed_section:
        section_id = fixed_section.id
    elif question is not None:
        placement = getattr(question, "blueprint_placement", None)
        section_id = placement.section_id if placement else None
    return {
        "sections": sections if blueprint.mode == ExamBlueprint.Mode.USE_SECTIONS else None,
        "require_section": blueprint.mode == ExamBlueprint.Mode.USE_SECTIONS,
        "fixed_section": fixed_section,
        "section_id": section_id,
        "scenario_id": scenario.id if scenario else None,
    }


def _require_currently_mutable(request, contribution):
    tenant_id, campus_id = _scope(request)
    ContributionAuthorizationService.require_mutable_locked(
        user=request.user,
        contribution=contribution,
        configuration=contribution.cycle_course.configuration,
        request_tenant_id=tenant_id,
        request_campus_id=campus_id,
    )
    ContributionAuthorizationService.require_no_active_import(
        contribution=contribution,
    )


def _require_add_capacity(contribution):
    ContributionAuthorizationService.require_add_capacity(
        contribution=contribution,
        question_count=contribution.questions.filter(
            Q(import_batch__isnull=True)
            | Q(import_batch__status=QuestionImportBatch.Status.CONFIRMED)
        ).count(),
    )


def _require_faculty_builder_access(request):
    tenant_id, campus_id = _scope(request)
    tenant = get_object_or_404(Tenant, pk=tenant_id, is_active=True)
    ContributionAuthorizationService.require_common_read_access(
        user=request.user,
        tenant=tenant,
        request_tenant_id=tenant_id,
        request_campus_id=campus_id,
    )
    if not ContributionSelector.faculty_navigation_visible(
        user=request.user,
        tenant_id=tenant_id,
        campus_id=campus_id,
    ):
        raise PermissionDenied("Departmental Exam Builder access is unavailable.")


@_faculty_error_page
@portal_required("FACULTY")
@require_GET
def resources_view(request):
    _require_faculty_builder_access(request)
    return render(request, "departmental_exams/faculty/resources.html")


@_faculty_error_page
@portal_required("FACULTY")
@require_GET
def answer_sheet_view(request):
    _require_faculty_builder_access(request)
    return render(
        request,
        "departmental_exams/faculty/answer_sheet.html",
        {
            "answer_columns": (
                range(1, 26),
                range(26, 51),
                range(51, 76),
            ),
            **_questionnaire_paper_context(request.GET.get("paper")),
        },
    )


def _bank_question_initial(source=None, *, expected_revision=0):
    initial = {"expected_item_revision": expected_revision}
    if source is not None:
        initial.update({field: getattr(source, field) for field in BANK_QUESTION_FIELDS})
    return initial


def _bank_question_payload(form):
    return {field: form.cleaned_data[field] for field in BANK_QUESTION_FIELDS}


def _bank_scope_ids(request):
    tenant_id, campus_id = _scope(request)
    if not tenant_id or not campus_id:
        raise PermissionDenied("Select an exact campus before opening My Questions.")
    return tenant_id, campus_id


def _my_questions_page_url(
    request, page_number, *, catalogue_version, partial=False
):
    params = request.GET.copy()
    params.pop("page", None)
    params.pop("partial", None)
    params.pop("catalogue", None)
    params.pop("catalogue_changed", None)
    params["page"] = str(page_number)
    params["catalogue"] = catalogue_version
    if partial:
        params["partial"] = "1"
    return f"{request.path}?{params.urlencode()}"


def _my_questions_restart_url(request):
    params = request.GET.copy()
    for key in ("page", "partial", "catalogue", "catalogue_changed"):
        params.pop(key, None)
    params["catalogue_changed"] = "1"
    return f"{request.path}?{params.urlencode()}"


def _my_questions_changed_response(request, *, partial):
    restart_url = _my_questions_restart_url(request)
    message = "Your My Questions results changed. Restart to load the current list."
    if partial:
        return _no_store_json(
            {
                "catalogue_changed": True,
                "message": message,
                "restart_url": restart_url,
            },
            status=409,
        )
    return redirect(restart_url)


@_faculty_error_page
@never_cache
@portal_required("FACULTY")
@require_GET
def my_questions_view(request):
    tenant_id, campus_id = _bank_scope_ids(request)
    scopes = authoring_scopes(
        user=request.user, tenant_id=tenant_id, campus_id=campus_id
    )
    if not scopes:
        raise PermissionDenied("No retained accepted course assignment is available.")
    course_filter = request.GET.get("course", "")
    kind_filter = request.GET.get("content_type", "")
    search_value = request.GET.get("search", "") or ""
    query = search_value.strip().casefold()
    if len(query) > 200:
        raise ValidationError("Search may not exceed 200 characters.")
    if kind_filter not in ("", "question", "case"):
        raise ValidationError("Select a valid content type.")
    valid_courses = {str(scope.course_id) for scope in scopes}
    if course_filter and course_filter not in valid_courses:
        raise PermissionDenied("Selected course is unavailable.")
    course_id = int(course_filter) if course_filter else None
    partial = request.GET.get("partial") == "1"
    requested_version = request.GET.get("catalogue", "")
    for attempt in range(2):
        entries = bank_catalogue_entries(
            actor=request.user,
            tenant_id=tenant_id,
            campus_id=campus_id,
            course_id=course_id,
            kind=kind_filter,
            query=query,
        )
        version_before = entries.version()
        if requested_version and requested_version != version_before:
            return _my_questions_changed_response(request, partial=partial)
        page = Paginator(entries, 12).get_page(request.GET.get("page") or 1)
        version_after = entries.version()
        if version_before == version_after:
            catalogue_version = version_after
            break
        if requested_version or attempt == 1:
            return _my_questions_changed_response(request, partial=partial)
    drafts = []
    if FeatureSettingsService.is_departmental_exam_question_reuse_enabled(
        tenant_id=tenant_id
    ):
        drafts = list(
            ContributionSelector.owner_queryset(user=request.user, tenant_id=tenant_id)
            .filter(
                status=FacultyContribution.Status.DRAFT,
                active_marker=1,
                source_campus_id=campus_id,
                cycle_course__cycle__status="OPEN",
                cycle_course__configuration__workflow_status="OPEN",
            )
            .order_by("cycle_course__course__code", "id")
        )
    context = {
        "page": page,
        "scopes": scopes,
        "filters": {
            "course": course_filter,
            "content_type": kind_filter,
            "search": search_value,
        },
        "drafts": drafts,
        "case_authoring_enabled": FeatureSettingsService.is_departmental_exam_structured_lifecycle_enabled(
            tenant_id=tenant_id
        ),
        "catalogue_changed": request.GET.get("catalogue_changed") == "1",
        "next_batch_url": (
            _my_questions_page_url(
                request,
                page.next_page_number(),
                catalogue_version=catalogue_version,
                partial=True,
            )
            if page.has_next() else ""
        ),
        "previous_page_url": (
            _my_questions_page_url(
                request,
                page.previous_page_number(),
                catalogue_version=catalogue_version,
            )
            if page.has_previous() else ""
        ),
        "next_page_url": (
            _my_questions_page_url(
                request,
                page.next_page_number(),
                catalogue_version=catalogue_version,
            )
            if page.has_next() else ""
        ),
    }
    if partial:
        return _no_store_json({
            "html": render_to_string(
                "departmental_exams/faculty/_my_question_cards.html",
                context,
                request=request,
            ),
            "next_url": context["next_batch_url"] or None,
            "page": page.number,
        })
    return render(request, "departmental_exams/faculty/my_questions.html", context)


def _render_my_question_form(request, *, form, heading, cancel_url, course_id, status=200):
    tenant_id, campus_id = _bank_scope_ids(request)
    return render(
        request,
        "departmental_exams/faculty/my_question_form.html",
        {
            "form": form,
            "heading": heading,
            "cancel_url": cancel_url,
            "editor_fields": _bank_editor_fields(form),
            "preview_url": reverse(
                "departmental_exams:my_content_preview", args=[campus_id, course_id]
            ),
        },
        status=status,
    )


def _bank_editor_fields(form):
    content_format = (form["content_format"].value() or Question.ContentFormat.PLAIN_TEXT).strip().upper()
    labels = {"question_text": "Question stem", **{
        f"choice_{letter}": f"Choice {letter.upper()}" for letter in "abcd"
    }}
    fields = []
    for name in QUESTION_CONTENT_FIELDS:
        source = form[name].value() or ""
        unavailable = False
        try:
            display_html = render_question_content_for_editor(
                source, content_format=content_format, field=name
            )
        except ValidationError:
            display_html = ""
            unavailable = bool(source)
        fields.append({
            "name": name, "label": labels[name], "bound": form[name],
            "display_html": display_html,
            "source": source if unavailable else "", "unavailable": unavailable,
        })
    return fields


def _bank_case_editor_context(form):
    source = form["stimulus"].value() or ""
    unavailable = False
    try:
        display_html = render_scenario_content_for_editor(source)
    except ValidationError:
        display_html = ""
        unavailable = bool(source)
    return {
        "editor_display_html": display_html,
        "editor_display_unavailable": unavailable,
        "editor_recovery_source": source if unavailable else "",
    }


@_faculty_error_page
@never_cache
@portal_required("FACULTY")
@require_POST
def my_content_preview_view(request, campus_id, course_id):
    tenant_id, selected_campus_id = _bank_scope_ids(request)
    if campus_id != selected_campus_id:
        raise PermissionDenied("The selected campus changed.")
    require_bank_scope(
        user=request.user, tenant_id=tenant_id,
        campus_id=campus_id, course_id=course_id,
    )
    if request.POST.get("input_format") == "html":
        require_case_enabled(tenant_id=tenant_id)
        try:
            canonical = canonicalize_scenario_content(
                request.POST.get("stimulus", ""), input_format="html"
            )
        except ValidationError as exc:
            return _no_store_json({"errors": exc.messages}, status=400)
        return _no_store_json({"html": canonical.html, "warnings": list(canonical.warnings)})
    payload = {field: request.POST.get(field, "") for field in QUESTION_CONTENT_FIELDS}
    payload.update({
        "correct_answer": request.POST.get("correct_answer", ""),
        "difficulty": request.POST.get("difficulty", ""),
        "content_format": RICH_HTML_V1,
    })
    try:
        cleaned = QuestionMutationService.validate_payload_for_preview(payload)
    except ValidationError as exc:
        return _no_store_json({"errors": _question_preview_error_payload(exc)}, status=400)
    return _no_store_json({"fields": {
        field: cleaned[field] for field in QUESTION_CONTENT_FIELDS
    }})


@_faculty_error_page
@never_cache
@portal_required("FACULTY")
@require_http_methods(["GET", "POST"])
def my_question_create_view(request, campus_id, course_id):
    tenant_id, selected_campus_id = _bank_scope_ids(request)
    if campus_id != selected_campus_id:
        raise PermissionDenied("The selected campus changed.")
    require_bank_scope(
        user=request.user,
        tenant_id=tenant_id,
        campus_id=campus_id,
        course_id=course_id,
    )
    form = MyQuestionForm(
        request.POST or None,
        initial={"expected_item_revision": 0},
        rich_editor=True,
    )
    if request.method == "POST" and form.is_valid():
        try:
            create_bank_question(
                actor=request.user,
                tenant_id=tenant_id,
                campus_id=campus_id,
                course_id=course_id,
                payload=_bank_question_payload(form),
            )
        except ValidationError as exc:
            _bind_question_validation_errors(form, exc)
        else:
            messages.success(request, "Question added to My Questions.")
            return redirect("departmental_exams:my_questions")
    return _render_my_question_form(
        request,
        form=form,
        heading="Add question",
        cancel_url=reverse("departmental_exams:my_questions"),
        course_id=course_id,
        status=400 if request.method == "POST" else 200,
    )


@_faculty_error_page
@never_cache
@portal_required("FACULTY")
@require_http_methods(["GET", "POST"])
def my_question_edit_view(request, item_id=None, historical_question_id=None):
    tenant_id, campus_id = _bank_scope_ids(request)
    item = None
    if item_id is not None:
        item = require_bank_owner(
            user=request.user,
            tenant_id=tenant_id,
            campus_id=campus_id,
            item_id=item_id,
        )
        if item.kind != QuestionBankItem.Kind.QUESTION:
            raise Http404
        source = current_bank_revision(item)
        expected_revision = item.current_revision
    else:
        source = historical_bank_question_owner(
            actor=request.user,
            tenant_id=tenant_id,
            campus_id=campus_id,
            question_id=historical_question_id,
        )
        expected_revision = 0
    form = MyQuestionForm(
        request.POST or None,
        initial=_bank_question_initial(source, expected_revision=expected_revision),
        rich_editor=True,
    )
    if request.method == "POST" and form.is_valid():
        try:
            revise_bank_question(
                actor=request.user,
                tenant_id=tenant_id,
                campus_id=campus_id,
                item_id=item_id,
                historical_question_id=historical_question_id,
                expected_revision=form.cleaned_data.get("expected_item_revision") or 0,
                payload=_bank_question_payload(form),
            )
        except ValidationError as exc:
            _bind_question_validation_errors(form, exc)
        else:
            messages.success(
                request,
                "A new revision is available for future Drafts. Existing exam records were not changed.",
            )
            return redirect("departmental_exams:my_questions")
    return _render_my_question_form(
        request,
        form=form,
        heading="Edit question",
        cancel_url=reverse("departmental_exams:my_questions"),
        course_id=item.course_id if item else source.contribution.cycle_course.course_id,
        status=400 if request.method == "POST" else 200,
    )


def _member_payload(form):
    return _bank_question_payload(form)


@_faculty_error_page
@never_cache
@portal_required("FACULTY")
@require_http_methods(["GET", "POST"])
def my_case_create_view(request, campus_id, course_id):
    tenant_id, selected_campus_id = _bank_scope_ids(request)
    require_case_enabled(tenant_id=tenant_id)
    if campus_id != selected_campus_id:
        raise PermissionDenied("The selected campus changed.")
    require_bank_scope(
        user=request.user, tenant_id=tenant_id, campus_id=campus_id, course_id=course_id
    )
    form = MyCaseBundleForm(request.POST or None)
    if request.method == "POST" and form.is_valid():
        try:
            create_bank_case(
                actor=request.user,
                tenant_id=tenant_id,
                campus_id=campus_id,
                course_id=course_id,
                case={"title": form.cleaned_data["title"], "stimulus": form.cleaned_data["stimulus"]},
                first_member=_member_payload(form),
            )
        except ValidationError as exc:
            _bind_question_validation_errors(form, exc)
        else:
            messages.success(request, "Whole Case added to My Questions.")
            return redirect("departmental_exams:my_questions")
    return render(
        request,
        "departmental_exams/faculty/my_case_bundle_form.html",
        {
            "form": form, "heading": "Create whole Case",
            "editor_fields": _bank_editor_fields(form),
            **_bank_case_editor_context(form),
            "preview_url": reverse(
                "departmental_exams:my_content_preview", args=[campus_id, course_id]
            ),
        },
        status=400 if request.method == "POST" else 200,
    )


@_faculty_error_page
@never_cache
@portal_required("FACULTY")
@require_http_methods(["GET", "POST"])
def my_case_edit_view(request, item_id=None, historical_scenario_id=None):
    tenant_id, campus_id = _bank_scope_ids(request)
    require_case_enabled(tenant_id=tenant_id)
    item = None
    if item_id is not None:
        item = require_bank_owner(
            user=request.user, tenant_id=tenant_id, campus_id=campus_id, item_id=item_id
        )
        if item.kind != QuestionBankItem.Kind.CASE:
            raise Http404
        revision = current_bank_revision(item)
        initial = {"expected_item_revision": item.current_revision, "title": revision.title, "stimulus": revision.stimulus}
    else:
        scenario = get_object_or_404(
            ExamScenario,
            pk=historical_scenario_id,
            contribution__faculty_user=request.user,
            contribution__status=FacultyContribution.Status.SUBMITTED,
            contribution__cycle_course__cycle__tenant_id=tenant_id,
            contribution__source_campus_id=campus_id,
        )
        require_bank_scope(
            user=request.user,
            tenant_id=tenant_id,
            campus_id=campus_id,
            course_id=scenario.contribution.cycle_course.course_id,
        )
        initial = {"expected_item_revision": 0, "title": scenario.title, "stimulus": scenario.stimulus}
    form = MyCaseForm(request.POST or None, initial=initial)
    if request.method == "POST" and form.is_valid():
        try:
            if item is None:
                revise_historical_case(
                    actor=request.user,
                    tenant_id=tenant_id,
                    campus_id=campus_id,
                    scenario_id=historical_scenario_id,
                    title=form.cleaned_data["title"],
                    stimulus=form.cleaned_data["stimulus"],
                )
            else:
                revise_bank_case(
                    actor=request.user,
                    tenant_id=tenant_id,
                    campus_id=campus_id,
                    item_id=item.id,
                    expected_revision=form.cleaned_data["expected_item_revision"],
                    case={"title": form.cleaned_data["title"], "stimulus": form.cleaned_data["stimulus"]},
                )
        except ValidationError as exc:
            form.add_error(None, exc)
        else:
            messages.success(request, "The whole Case has a new revision for future Drafts only.")
            return redirect("departmental_exams:my_questions")
    return render(
        request,
        "departmental_exams/faculty/my_case_form.html",
        {
            "form": form, "heading": "Edit whole Case",
            **_bank_case_editor_context(form),
            "preview_url": reverse(
                "departmental_exams:my_content_preview",
                args=[campus_id, item.course_id if item else scenario.contribution.cycle_course.course_id],
            ),
        },
        status=400 if request.method == "POST" else 200,
    )


@_faculty_error_page
@never_cache
@portal_required("FACULTY")
@require_http_methods(["GET", "POST"])
def my_case_member_view(request, item_id, position=None):
    tenant_id, campus_id = _bank_scope_ids(request)
    require_case_enabled(tenant_id=tenant_id)
    item = require_bank_owner(
        user=request.user, tenant_id=tenant_id, campus_id=campus_id, item_id=item_id
    )
    if item.kind != QuestionBankItem.Kind.CASE:
        raise Http404
    revision = current_bank_revision(item)
    source = None
    if position is not None:
        source = get_object_or_404(revision.members.all(), position=position)
    form = MyQuestionForm(
        request.POST or None,
        initial=_bank_question_initial(source, expected_revision=item.current_revision),
        rich_editor=True,
    )
    if request.method == "POST" and form.is_valid():
        try:
            revise_bank_case(
                actor=request.user,
                tenant_id=tenant_id,
                campus_id=campus_id,
                item_id=item.id,
                expected_revision=form.cleaned_data["expected_item_revision"],
                member_position=position,
                member_payload=_member_payload(form),
                append_member=position is None,
            )
        except ValidationError as exc:
            _bind_question_validation_errors(form, exc)
        else:
            messages.success(request, "The whole Case has a new revision for future Drafts only.")
            return redirect("departmental_exams:my_questions")
    return _render_my_question_form(
        request,
        form=form,
        heading="Add linked MCQ" if position is None else f"Edit linked MCQ {position}",
        cancel_url=reverse("departmental_exams:my_questions"),
        course_id=item.course_id,
        status=400 if request.method == "POST" else 200,
    )


@_faculty_error_page
@portal_required("FACULTY")
def contribution_list_view(request):
    tenant_id, campus_id = _scope(request)
    tenant = get_object_or_404(Tenant, pk=tenant_id, is_active=True)
    ContributionAuthorizationService.require_common_read_access(
        user=request.user,
        tenant=tenant,
        request_tenant_id=tenant_id,
        request_campus_id=campus_id,
    )
    if not ContributionSelector.faculty_navigation_visible(
        user=request.user,
        tenant_id=tenant_id,
        campus_id=campus_id,
    ):
        raise PermissionDenied("No readable or qualifying contribution is available.")
    contributions = list(
        ContributionSelector.owner_queryset(user=request.user, tenant_id=tenant_id)
    )
    from .cycle_visibility import filter_cycle_rows
    contributions = filter_cycle_rows(contributions, request.GET, cycle_of=lambda row: row.cycle_course.cycle, allow_draft=False)
    now = timezone.now()
    questionnaire_statuses = FacultyQuestionnairePrintService.card_statuses(
        contributions=contributions, now=now,
    )
    answer_key_statuses = FacultyAnswerKeyReleaseService.card_statuses(
        contributions=contributions, now=now,
    )
    for contribution in contributions:
        contribution.progress_percent = round(
            (contribution.saved_question_count / contribution.quota_snapshot) * 100
        )
        contribution.questionnaire_print = questionnaire_statuses[contribution.id]
        contribution.answer_key_releases = answer_key_statuses[contribution.id]
        configuration = contribution.cycle_course.configuration
        contribution.effective_contribution_deadline = (
            configuration.active_contribution_deadline
        )
        contribution.contribution_deadline_expired = bool(
            contribution.effective_contribution_deadline
            and now >= contribution.effective_contribution_deadline
        )
        contribution.is_reopened_draft = (
            ContributionAuthorizationService.has_authorized_reopened_existing_draft_authority(
                user=request.user,
                contribution=contribution,
                configuration=contribution.cycle_course.configuration,
                request_tenant_id=tenant_id,
                request_campus_id=campus_id,
            )
        )
    return render(
        request,
        "departmental_exams/faculty/contribution_list.html",
        {
            "contributions": contributions,
            "display_timezone": settings.TIME_ZONE,
        },
    )


@_faculty_error_page
@portal_required("FACULTY")
@require_GET
def questionnaire_print_view(
    request,
    contribution_id,
    release_id,
    set_code,
):
    contribution = _owner_contribution(request, contribution_id)
    context = FacultyQuestionnairePrintService.build_safe_context(
        contribution=contribution,
        release_id=release_id,
        set_code=set_code,
        actor=request.user,
        request=request,
        paper_size=request.GET.get("paper"),
    )
    response = render(
        request,
        "departmental_exams/faculty/questionnaire_print.html",
        context,
    )
    response["Cache-Control"] = "no-store, no-cache, private, max-age=0"
    response["Pragma"] = "no-cache"
    response["Expires"] = "0"
    return response


@_faculty_error_page
@portal_required("FACULTY")
@require_GET
def personalized_answer_sheet_overview_view(request, contribution_id, release_id):
    contribution = _owner_contribution(request, contribution_id)
    context = PersonalizedAnswerSheetService.overview_context(
        contribution=contribution,
        release_id=release_id,
    )
    from apps.assessment_checking import faculty_workflow, services as checking
    scope = request.scope
    for row in context["offering_rows"]:
        offering = row["offering"]
        if (offering.tenant_id, offering.campus_id) != (scope["tenant_id"], scope["campus_id"]):
            continue
        try:
            checking.require_access(request.user, offering, portal="FACULTY")
            faculty_workflow.require_active(offering)
        except PermissionDenied:
            continue
        row["scan_students"] = list(checking.eligible_enrollments(offering).select_related("student").order_by(
            "student__last_name", "student__student_no",
        ))
    response = render(
        request,
        "departmental_exams/faculty/personalized_answer_sheet_overview.html",
        context,
    )
    response["Cache-Control"] = "no-store, no-cache, private, max-age=0"
    response["Pragma"] = "no-cache"
    response["Expires"] = "0"
    return response


@_faculty_error_page
@portal_required("FACULTY")
@require_POST
@transaction.atomic
def personalized_answer_sheet_prepare_view(
    request,
    contribution_id,
    release_id,
    offering_id,
):
    scan_print = request.POST.get("scan_print") == "yes"
    preparation = nullcontext()
    if scan_print:
        from apps.assessment_checking.services import issuance_transaction

        # Take the scope lock before Exam Builder's locks. The outer transaction
        # retains it through preparation and issuance.
        preparation = issuance_transaction()
    try:
        with preparation:
            contribution = _owner_contribution(request, contribution_id)
            result = PersonalizedAnswerSheetService.prepare(
                contribution=contribution,
                release_id=release_id,
                offering_id=offering_id,
                actor=request.user,
                request=request,
            )
    except ValidationError as exc:
        if not scan_print:
            raise
        raise PermissionDenied("Current released sheets or their roster are unavailable.") from exc
    if scan_print:
        from urllib.parse import urlencode
        from apps.assessment_checking import faculty_workflow, services as checking
        from apps.assessment_checking.views import _offering

        offering = _offering(request, "FACULTY", offering_id)
        context = PersonalizedAnswerSheetService.print_context(
            contribution=contribution, release_id=release_id, offering_id=offering_id,
            set_filter="all", actor=request.user, request=request, paper_size="letter",
        )
        eligible = {str(pk): pk for pk in checking.eligible_enrollments(offering).values_list("pk", flat=True)}
        selected = request.POST.getlist("student") if request.POST.get("selection") == "selected" else []
        if (not eligible or any(pk not in eligible for pk in selected)
                or (not selected and request.POST.get("selection") == "selected")):
            raise PermissionDenied("Select eligible students for this section.")
        permitted = {row["enrollment_id"] for row in context["sheets"]}
        enrollment_ids = [eligible[pk] for pk in (selected or eligible) if eligible[pk] in permitted]
        if not enrollment_ids:
            raise PermissionDenied("No authorized sheets are available.")
        try:
            assessment = faculty_workflow.generated_context(request.user, offering, release_id)
            issues = faculty_workflow.issue_regular(request.user, assessment, enrollment_ids)
        except (ValidationError, Enrollment.DoesNotExist) as exc:
            raise PermissionDenied("Current released sheets or their roster are unavailable.") from exc
        ticket = faculty_workflow.paper_ticket(request.user, assessment, issues, release_id=release_id)
        return redirect(reverse("departmental_exams:personalized_answer_sheet_print",
                                args=[contribution.pk, release_id, offering_id, "all"]) + "?" + urlencode({"issued": ticket}))
    if result["created_count"]:
        messages.success(
            request,
            f"Prepared {result['created_count']} personalized answer sheet assignment(s).",
        )
    else:
        messages.info(request, "All active students already have persistent Set assignments.")
    return redirect(
        "departmental_exams:personalized_answer_sheet_overview",
        contribution_id=contribution.id,
        release_id=release_id,
    )


@_faculty_error_page
@portal_required("FACULTY")
@require_GET
def personalized_answer_sheet_print_view(
    request,
    contribution_id,
    release_id,
    offering_id,
    set_filter,
):
    contribution = _owner_contribution(request, contribution_id)
    context = PersonalizedAnswerSheetService.print_context(
        contribution=contribution,
        release_id=release_id,
        offering_id=offering_id,
        set_filter=set_filter,
        actor=request.user,
        request=request,
        paper_size=request.GET.get("paper"),
    )
    if "issued" in request.GET:
        from apps.assessment_checking.faculty_workflow import issued_paper
        from apps.assessment_checking.views import _offering, paper_response

        offering = _offering(request, "FACULTY", offering_id)
        issues = issued_paper(
            request.user, offering, request.GET["issued"], release_id=release_id,
            permitted_enrollments=[row["enrollment_id"] for row in context["sheets"]],
        )
        return paper_response(issues)
    response = render(
        request,
        "departmental_exams/faculty/personalized_answer_sheet_print.html",
        context,
    )
    response["Cache-Control"] = "no-store, no-cache, private, max-age=0"
    response["Pragma"] = "no-cache"
    response["Expires"] = "0"
    return response


def _answer_key_response(request, *, contribution_id, release_id, set_code, printable):
    contribution = _owner_contribution(request, contribution_id)
    context, audit_context = FacultyAnswerKeyReleaseService.build_safe_context(
        contribution=contribution,
        release_id=release_id,
        set_code=set_code,
        actor=request.user,
        printable=printable,
        request=request,
        include_audit_context=True,
    )
    response = render(
        request,
        (
            "departmental_exams/faculty/answer_key_print.html"
            if printable
            else "departmental_exams/faculty/answer_key.html"
        ),
        context,
    )
    FacultyAnswerKeyReleaseService.record_access(
        audit_context=audit_context,
        actor=request.user,
        printable=printable,
        request=request,
    )
    response["Cache-Control"] = "no-store, no-cache, private, max-age=0"
    response["Pragma"] = "no-cache"
    response["Expires"] = "0"
    return response


@_faculty_error_page
@portal_required("FACULTY")
@require_GET
def answer_key_view(request, contribution_id, release_id, set_code):
    return _answer_key_response(
        request,
        contribution_id=contribution_id,
        release_id=release_id,
        set_code=set_code,
        printable=False,
    )


@_faculty_error_page
@portal_required("FACULTY")
@require_GET
def answer_key_print_view(request, contribution_id, release_id, set_code):
    return _answer_key_response(
        request,
        contribution_id=contribution_id,
        release_id=release_id,
        set_code=set_code,
        printable=True,
    )


@_faculty_error_page
@portal_required("FACULTY")
@require_GET
def checking_master_print_view(request, contribution_id, release_id, set_code):
    contribution = _owner_contribution(request, contribution_id)
    context = FacultyAnswerKeyReleaseService.build_checking_master_context(
        contribution=contribution,
        release_id=release_id,
        set_code=set_code,
        actor=request.user,
        request=request,
    )
    context.update(_questionnaire_paper_context(request.GET.get("paper")))
    response = render(
        request,
        "departmental_exams/faculty/checking_master_print.html",
        context,
    )
    response["Cache-Control"] = "no-store, no-cache, private, max-age=0"
    response["Pragma"] = "no-cache"
    response["Expires"] = "0"
    return response


@_faculty_error_page
@never_cache
@portal_required("FACULTY")
def contribution_workspace_view(request, contribution_id):
    contribution = _owner_contribution(request, contribution_id)
    return render(
        request,
        "departmental_exams/faculty/contribution_workspace.html",
        _workspace_context(request, contribution),
    )


@_faculty_error_page
@never_cache
@portal_required("FACULTY")
@require_http_methods(["GET", "POST"])
def question_reuse_view(request, contribution_id):
    destination = _owner_contribution(request, contribution_id)
    require_reuse_destination(request=request, destination=destination)
    tenant_id, _campus_id = _scope(request)
    values = request.POST if request.method == "POST" else request.GET
    filters = {key: values.get(key, "") for key in (
        "academic_year", "semester", "exam_period", "difficulty",
        "content_type", "search", "page")}
    try:
        listing = reuse_catalogue(request=request, destination=destination, filters=filters)
        sections, sole_section = reuse_destination_sections(
            destination=destination, tenant_id=tenant_id)
    except ValidationError as exc:
        return _error_response(request, exc)
    if request.method == "GET" and request.GET.get("batch") == "1":
        # get_page() clamps out-of-range numbers to the last page; a lazy
        # request past the end must instead return no cards.
        try:
            requested_page = int(filters["page"])
        except (TypeError, ValueError):
            requested_page = 0
        page = listing["page"]
        if requested_page < 1 or requested_page > page.paginator.num_pages:
            return JsonResponse({"html": "", "next_page": None})
        html = render_to_string(
            "departmental_exams/faculty/_reuse_items.html",
            {"entries": page.object_list}, request=request)
        return JsonResponse({
            "html": html,
            "next_page": page.next_page_number() if page.has_next() else None,
        })
    item_choices = [(entry["token"], entry["token"])
                    for entry in listing["eligible_items"]]
    section_choices = [(str(section.id), section.title) for section in sections]
    form = QuestionReuseForm(
        request.POST if request.method == "POST" else None,
        item_choices=item_choices, section_choices=section_choices,
        sole_section=sole_section,
        initial={"expected_contribution_revision": destination.revision,
                 "target_section_id": str(sole_section.id) if sole_section else ""},
    )
    selection_error = ""
    status = 200
    if request.method == "POST":
        if form.is_valid():
            try:
                result = copy_previous_questions(
                    request=request, destination_id=destination.id,
                    expected_revision=form.cleaned_data["expected_contribution_revision"],
                    filters=filters,
                    selected_tokens=form.cleaned_data["selected_items"],
                    target_section_id=form.cleaned_data["target_section_id"],
                )
            except ReuseCapacityError as exc:
                selection_error, status = str(exc), 409
            except ContributionConflict:
                selection_error, status = "This page or its source changed. Reload and select again.", 409
            except ValidationError:
                selection_error, status = "The selected source cannot be copied safely. Review it and try again.", 400
            else:
                copied, skipped = result["copied_questions"], result["skipped_questions"]
                copied_cases, skipped_cases = result["copied_cases"], result["skipped_cases"]
                summary = (
                    f"{copied} {'question' if copied == 1 else 'questions'} copied "
                    f"({copied_cases} whole {'Case' if copied_cases == 1 else 'Cases'}); "
                    f"{skipped} duplicate {'question' if skipped == 1 else 'questions'} skipped "
                    f"({skipped_cases} whole {'Case' if skipped_cases == 1 else 'Cases'})."
                )
                if result["copied_questions"]:
                    messages.success(request, summary + " Review the copies before Final Submission.")
                else:
                    messages.info(request, summary)
                return redirect("departmental_exams:contribution_workspace", contribution_id=destination.id)
        else:
            selection_error, status = "The selection or destination section changed. Reload and select again.", 409
    selected = set(request.POST.getlist("selected_items")) if request.method == "POST" else set()
    for entry in listing["page"].object_list:
        entry["selected"] = entry["token"] in selected
    return render(request, "departmental_exams/faculty/question_reuse.html", {
        **listing, "destination": destination, "form": form,
        "sections": sections, "sole_section": sole_section,
        "remaining": max(0, destination.quota_snapshot - destination.saved_question_count),
        "selection_error": selection_error,
    }, status=status)


def _bind_question_validation_errors(form, exc):
    from .duplicate_contract import DUPLICATE_MESSAGE, LEGACY_POOL_MESSAGE, IMPORT_PLAN_VERSION_MESSAGE
    # Only publish known author-facing messages, never arbitrary model diagnostics.
    public_messages = {
        DUPLICATE_MESSAGE,
        LEGACY_POOL_MESSAGE,
        IMPORT_PLAN_VERSION_MESSAGE,
        "Control and bidirectional formatting characters are not allowed.",
        "Question text is required.",
        "Question text may not exceed 5,000 characters.",
        "This choice is required.",
        "Each choice may not exceed 1,000 characters.",
        "Choices must be distinct after text normalization.",
        "Correct answer must be A, B, C, or D.",
        "Difficulty must be Easy, Moderate, or Difficult.",
        "Select a valid frozen Exam Section.",
        "Linked Questions must use the Case Exam Section.",
        "A question may belong to at most one Case.",
        "Unsupported question content format.",
        "Rich question content cannot be downgraded automatically.",
    }
    errors = exc.message_dict if hasattr(exc, "error_dict") else {None: exc.messages}
    needs_fallback = False
    for field, messages_for_field in errors.items():
        for message in messages_for_field:
            # Rich-content diagnostics must never repeat submitted markup.  The
            # server records no content in an error response and the page keeps
            # the rejected field source locally for correction.
            if field in QUESTION_CONTENT_FIELDS and message not in public_messages:
                form.add_error(
                    field,
                    "This rich-text field contains unsupported content or exceeds a supported limit.",
                )
                continue
            if field == "__all__" and message not in public_messages:
                form.add_error(
                    None,
                    "The combined rich-text content exceeds a supported limit.",
                )
                continue
            if message not in public_messages:
                needs_fallback = True
                continue
            target = field if field in form.fields else None
            form.add_error(target, message)
    if needs_fallback:
        form.add_error(None, "The question could not be saved. Review the form and try again.")


def _question_initial(question, contribution):
    initial = {
        "expected_contribution_revision": contribution.revision,
        "expected_question_revision": question.revision if question else None,
    }
    if question:
        initial.update(
            {
                field: getattr(question, field)
                for field in (
                    "question_text",
                    "choice_a",
                    "choice_b",
                    "choice_c",
                    "choice_d",
                    "correct_answer",
                    "difficulty",
                    "content_format",
                    "choices_fixed_order",
                )
            }
        )
    return initial


def _render_question_form(request, *, contribution, form, mode, scenario=None, question=None, status=200):
    content_format = (form["content_format"].value() or Question.ContentFormat.PLAIN_TEXT).strip().upper()
    editor_fields = []
    labels = {
        "question_text": "Question stem",
        "choice_a": "Choice A",
        "choice_b": "Choice B",
        "choice_c": "Choice C",
        "choice_d": "Choice D",
    }
    for name in QUESTION_CONTENT_FIELDS:
        source = form[name].value() or ""
        unavailable = False
        try:
            display_html = render_question_content_for_editor(
                source,
                content_format=content_format,
                field=name,
            )
        except ValidationError:
            display_html = ""
            unavailable = bool(source)
        editor_fields.append(
            {
                "name": name,
                "label": labels[name],
                "bound": form[name],
                "display_html": display_html,
                "source": source if unavailable else "",
                "unavailable": unavailable,
            }
        )
    return render(
        request,
        "departmental_exams/faculty/question_form.html",
        {
            "form": form,
            "contribution": contribution,
            "mode": mode,
            "scenario": scenario,
            "question": question,
            "editor_fields": editor_fields,
            "preview_url": reverse("departmental_exams:question_preview", args=[contribution.id]),
        },
        status=status,
    )


def _question_preview_error_payload(exc):
    errors = exc.message_dict if hasattr(exc, "error_dict") else {"__all__": exc.messages}
    public = {}
    for field, messages in errors.items():
        target = field if field in QUESTION_CONTENT_FIELDS else "__all__"
        if target in QUESTION_CONTENT_FIELDS:
            public[target] = [
                "This rich-text field contains unsupported content or exceeds a supported limit."
            ]
        else:
            public[target] = ["The question could not be previewed. Review the indicated fields."]
    return public


def _no_store_json(payload, *, status=200):
    response = JsonResponse(payload, status=status)
    response["Cache-Control"] = "no-store, no-cache, private, max-age=0"
    response["Pragma"] = "no-cache"
    response["Expires"] = "0"
    return response


@_faculty_error_page
@never_cache
@portal_required("FACULTY")
@require_POST
def question_preview_view(request, contribution_id):
    """Permission-scoped, non-persistent rich-question preview."""
    contribution = _owner_contribution(request, contribution_id)
    _require_currently_mutable(request, contribution)
    payload = {field: request.POST.get(field, "") for field in QUESTION_CONTENT_FIELDS}
    payload.update(
        {
            "correct_answer": request.POST.get("correct_answer", ""),
            "difficulty": request.POST.get("difficulty", ""),
            "content_format": RICH_HTML_V1,
        }
    )
    try:
        cleaned = QuestionMutationService.validate_payload_for_preview(payload)
    except ValidationError as exc:
        return _no_store_json({"errors": _question_preview_error_payload(exc)}, status=400)
    return _no_store_json(
        {"fields": {field: cleaned[field] for field in QUESTION_CONTENT_FIELDS}}
    )


@_faculty_error_page
@never_cache
@portal_required("FACULTY")
@require_http_methods(["GET", "POST"])
def question_create_view(request, contribution_id, scenario_id=None):
    contribution = _owner_contribution(request, contribution_id)
    _require_currently_mutable(request, contribution)
    _require_add_capacity(contribution)
    scenario = None
    if scenario_id is not None:
        scenario = ExamScenario.objects.filter(
            pk=scenario_id, contribution=contribution, active_marker=1,
        ).select_related("section").first()
        if scenario is None:
            tenant_id, _campus_id = _scope(request)
            scenario = FacultyCasePolicy.correction_admin_case(
                contribution=contribution, scenario_id=scenario_id,
                tenant_id=tenant_id,
            )
            scenario.is_correction_admin = True
    structure = _question_structure_options(
        request, contribution, scenario=scenario
    )
    initial = _question_initial(None, contribution)
    if structure["section_id"]:
        initial["section_id"] = structure["section_id"]
    if scenario and scenario.contribution_id is None:
        initial["expected_scenario_revision"] = scenario.revision
        initial["insert_position"] = scenario.members.filter(active_marker=1).count() + 1
    form = QuestionForm(
        request.POST or None,
        initial=initial,
        sections=structure["sections"],
        require_section=structure["require_section"],
        fixed_section=structure.get("fixed_section"),
        scenario_id=structure["scenario_id"],
        scenario_positions=(scenario.members.filter(active_marker=1).count() + 1
                            if scenario and scenario.contribution_id is None else None),
        rich_editor=True,
    )
    if request.method == "POST" and form.is_valid():
        tenant_id, campus_id = _scope(request)
        try:
            question = QuestionMutationService.create(
                contribution_id=contribution.id,
                user=request.user,
                tenant_id=tenant_id,
                campus_id=campus_id,
                expected_contribution_revision=form.cleaned_data["expected_contribution_revision"],
                payload=form.cleaned_data,
                section_id=form.cleaned_data.get("section_id"),
                scenario_id=scenario.id if scenario else None,
                expected_scenario_revision=form.cleaned_data.get("expected_scenario_revision"),
                insert_position=form.cleaned_data.get("insert_position"),
                request=request,
            )
        except ContributionConflict as exc:
            return _error_response(request, exc)
        except ValidationError as exc:
            _bind_question_validation_errors(form, exc)
        else:
            if getattr(question, "duplicate_warning", False):
                messages.warning(request, "This question resembles another question you have saved. It was saved; this is a similarity warning.")
            messages.success(request, "Linked Question added." if scenario else "Question added.")
            if scenario:
                if scenario.contribution_id is None:
                    return redirect("departmental_exams:contribution_workspace", contribution_id=contribution.id)
                return redirect(
                    "departmental_exams:faculty_case_detail",
                    contribution_id=contribution.id,
                    scenario_id=scenario.id,
                )
            return redirect("departmental_exams:contribution_workspace", contribution_id=contribution.id)
    return _render_question_form(
        request,
        contribution=contribution,
        form=form,
        mode="create",
        scenario=scenario,
        status=400 if request.method == "POST" else 200,
    )


@_faculty_error_page
@never_cache
@portal_required("FACULTY")
@require_http_methods(["GET", "POST"])
def question_edit_view(request, contribution_id, question_id):
    contribution = _owner_contribution(request, contribution_id)
    question = get_object_or_404(
        Question,
        pk=question_id,
        contribution=contribution,
        contribution__faculty_user=request.user,
    )
    _require_currently_mutable(request, contribution)
    membership = getattr(question, "exam_scenario_membership", None)
    scenario = membership.scenario if membership else None
    if scenario is not None and scenario.contribution_id is None:
        tenant_id, _campus_id = _scope(request)
        FacultyCasePolicy.correction_admin_case(
            contribution=contribution, scenario_id=scenario.id,
            tenant_id=tenant_id,
        )
    structure = _question_structure_options(
        request, contribution, question=question, scenario=scenario
    )
    initial = _question_initial(question, contribution)
    if structure["section_id"]:
        initial["section_id"] = structure["section_id"]
    if scenario and scenario.contribution_id is None:
        initial["expected_scenario_revision"] = scenario.revision
    form = QuestionForm(
        request.POST or None,
        initial=initial,
        sections=structure["sections"],
        require_section=structure["require_section"],
        fixed_section=structure.get("fixed_section"),
        scenario_id=structure["scenario_id"],
        rich_editor=True,
    )
    if request.method == "POST" and form.is_valid():
        tenant_id, campus_id = _scope(request)
        try:
            updated_question, changed = QuestionMutationService.update(
                contribution_id=contribution.id,
                question_id=question.id,
                user=request.user,
                tenant_id=tenant_id,
                campus_id=campus_id,
                expected_contribution_revision=form.cleaned_data["expected_contribution_revision"],
                expected_question_revision=form.cleaned_data["expected_question_revision"],
                payload=form.cleaned_data,
                section_id=form.cleaned_data.get("section_id"),
                scenario_id=scenario.id if scenario else None,
                expected_scenario_revision=form.cleaned_data.get("expected_scenario_revision"),
                request=request,
            )
        except ContributionConflict as exc:
            return _error_response(request, exc)
        except ValidationError as exc:
            _bind_question_validation_errors(form, exc)
        else:
            if getattr(updated_question, "duplicate_warning", False):
                messages.warning(request, "This question resembles another question you have saved. It remains saved; this is a similarity warning.")
            messages.success(request, "Question updated." if changed else "No question changes were needed.")
            return redirect("departmental_exams:contribution_workspace", contribution_id=contribution.id)
    return _render_question_form(
        request,
        contribution=contribution,
        form=form,
        mode="edit",
        scenario=scenario,
        question=question,
        status=400 if request.method == "POST" else 200,
    )


@_faculty_error_page
@portal_required("FACULTY")
@require_http_methods(["GET", "POST"])
def question_delete_view(request, contribution_id, question_id):
    contribution = _owner_contribution(request, contribution_id)
    question = get_object_or_404(
        Question,
        pk=question_id,
        contribution=contribution,
        contribution__faculty_user=request.user,
    )
    _require_currently_mutable(request, contribution)
    form = QuestionDeleteForm(
        request.POST or None,
        initial={
            "expected_contribution_revision": contribution.revision,
            "expected_question_revision": question.revision,
        },
    )
    if request.method == "POST" and form.is_valid():
        tenant_id, campus_id = _scope(request)
        try:
            QuestionMutationService.delete(
                contribution_id=contribution.id,
                question_id=question.id,
                user=request.user,
                tenant_id=tenant_id,
                campus_id=campus_id,
                expected_contribution_revision=form.cleaned_data["expected_contribution_revision"],
                expected_question_revision=form.cleaned_data["expected_question_revision"],
                request=request,
            )
        except (ContributionConflict, ValidationError) as exc:
            return _error_response(request, exc)
        messages.success(request, "Question deleted.")
        return redirect("departmental_exams:contribution_workspace", contribution_id=contribution.id)
    return render(
        request,
        "departmental_exams/faculty/question_delete.html",
        {"form": form, "contribution": contribution, "question": question},
        status=400 if request.method == "POST" else 200,
    )


@_faculty_error_page
@portal_required("FACULTY")
@require_POST
def question_bulk_delete_view(request, contribution_id):
    contribution = _owner_contribution(request, contribution_id)
    _require_currently_mutable(request, contribution)
    try:
        expected_revision = int(request.POST.get("expected_contribution_revision", ""))
        raw = request.POST.getlist("selected_questions")
        if not raw:
            raise ContributionConflict("Select at least one visible question and retry.")
        selected = []
        for value in raw:
            question_id, question_revision = value.split(":", 1)
            selected.append((int(question_id), int(question_revision)))
        tenant_id, campus_id = _scope(request)
        count = QuestionMutationService.delete_many(
            contribution_id=contribution.id, selected_questions=selected,
            user=request.user, tenant_id=tenant_id, campus_id=campus_id,
            expected_contribution_revision=expected_revision, request=request,
        )
    except (ValueError, ContributionConflict, ValidationError) as exc:
        return _error_response(request, exc if isinstance(exc, ValidationError) else
                               ContributionConflict("Selection changed. Refresh and retry."))
    messages.success(request, f"Deleted {count} selected question(s). Linked Cases remain in place. If a reviewer Case is incomplete, add replacements within it before submission.")
    return redirect("departmental_exams:contribution_workspace", contribution_id=contribution.id)


@never_cache
@_faculty_error_page
@portal_required("FACULTY")
@require_POST
def question_move_view(request, contribution_id):
    contribution = _owner_contribution(request, contribution_id)
    _require_currently_mutable(request, contribution)
    tenant_id, campus_id = _scope(request)
    try:
        _blueprint, sections = ContributionSectionMovePolicy.context(contribution=contribution)
    except SectionMoveInvalid as exc:
        return render(request, "departmental_exams/faculty/question_move.html",
                      {"contribution": contribution, "move_error": " ".join(exc.messages)}, status=400)
    phase = request.POST.get("phase", "start")
    if phase not in ("start", "review", "confirm"):
        return _error_response(request, ContributionConflict("Invalid move state."))
    data = request.POST.copy()
    if phase == "start":
        try:
            pairs = [value.split(":") for value in request.POST.getlist("selected_questions")]
            cases = [json.loads(value) for value in request.POST.getlist("selected_cases")]
        except ValueError:
            return _error_response(request, ContributionConflict("Invalid selection."))
        data["selected_questions"] = json.dumps(pairs)
        data["selected_cases"] = json.dumps(cases)
        data["destination_section_id"] = str(sections[0].id)
    # Rejected confirmations return an editable destination form for recovery.
    form = QuestionMoveForm(data, sections=sections)
    context = {"contribution": contribution, "form": form}
    if not form.is_valid():
        if "expected_contribution_revision" in form.errors:
            return _error_response(request)
        return render(request, "departmental_exams/faculty/question_move.html", context, status=400)
    payload = {name: form.cleaned_data[name] for name in (
        "selected_questions", "selected_cases", "destination_section_id", "expected_contribution_revision")}
    identity = {"contribution_id": contribution.id, "actor_id": request.user.id,
                "tenant_id": tenant_id, "campus_id": campus_id}
    if phase == "confirm":
        try:
            approved = signing.loads(form.cleaned_data["confirmation_token"],
                                     salt="faculty-section-move", max_age=1800)
            if approved != {**identity, **payload}:
                raise signing.BadSignature("Move confirmation changed.")
        except signing.SignatureExpired:
            return render(request, "departmental_exams/faculty/question_move.html",
                          {"contribution": contribution,
                           "move_error": "Move confirmation expired. Return to the workspace, select again, and review a new move."},
                          status=409)
        except signing.BadSignature:
            return _error_response(request, ContributionConflict("Move confirmation changed or expired."))
    kwargs = {"contribution_id": contribution.id, "user": request.user,
              "tenant_id": tenant_id, "campus_id": campus_id,
              "expected_contribution_revision": payload["expected_contribution_revision"],
              "selected_questions": payload["selected_questions"], "selected_cases": payload["selected_cases"],
              "destination_section_id": payload["destination_section_id"]}
    try:
        if phase == "confirm":
            result = QuestionMutationService.move_many(**kwargs, request=request)
            if result["moved_count"]:
                messages.success(request, f"Moved {result['moved_count']} question(s), including {result['case_count']} whole Case(s), to {result['destination_title']}. {result['unchanged_count']} selected question(s) were already there.")
            else:
                messages.info(request, f"All {result['unchanged_count']} selected question(s) were already in {result['destination_title']}. No changes were made.")
            return redirect("departmental_exams:contribution_workspace", contribution_id=contribution.id)
        summary = QuestionMutationService.preview_move(**kwargs)
    except ContributionConflict as exc:
        return _error_response(request, exc)
    except (SectionMoveInvalid, IncompatibleImportPlan, LegacyPoolConflict) as exc:
        form.add_error(None, " ".join(exc.messages))
        return render(request, "departmental_exams/faculty/question_move.html", context, status=400)
    except ValidationError:
        # Unknown service diagnostics retain the existing safe page response.
        return _error_response(request)
    initial = {**payload, "selected_questions": json.dumps(payload["selected_questions"]),
               "selected_cases": json.dumps(payload["selected_cases"])}
    if phase == "start":
        initial["destination_section_id"] = ""
    else:
        initial["confirmation_token"] = signing.dumps({**identity, **payload}, salt="faculty-section-move", compress=True)
        context["confirmation"] = True
    context["form"] = QuestionMoveForm(initial=initial, sections=sections, confirmation=phase == "review")
    context["summary"] = summary
    return render(request, "departmental_exams/faculty/question_move.html", context)


@_faculty_error_page
@portal_required("FACULTY")
@require_POST
def question_reorder_view(request, contribution_id):
    contribution = _owner_contribution(request, contribution_id)
    form = QuestionReorderForm(request.POST)
    if not form.is_valid():
        return _error_response(request, default_status=400)
    tenant_id, campus_id = _scope(request)
    try:
        QuestionMutationService.reorder(
            contribution_id=contribution.id,
            ordered_question_ids=form.cleaned_data["ordered_question_ids"],
            user=request.user,
            tenant_id=tenant_id,
            campus_id=campus_id,
            expected_contribution_revision=form.cleaned_data["expected_contribution_revision"],
            request=request,
        )
    except (ContributionConflict, ValidationError) as exc:
        return _error_response(request, exc)
    messages.success(request, "Question order saved.")
    return redirect("departmental_exams:contribution_workspace", contribution_id=contribution.id)


def _owner_case(request, contribution, scenario_id):
    scenario = get_object_or_404(
        ExamScenario.objects.filter(active_marker=1).select_related("section", "blueprint"),
        pk=scenario_id,
        contribution=contribution,
        contribution__faculty_user=request.user,
    )
    tenant_id, _campus_id = _scope(request)
    FacultyCasePolicy.context(
        contribution=contribution,
        tenant_id=tenant_id,
    )
    return scenario


def _case_form(request, contribution, scenario=None):
    tenant_id, _campus_id = _scope(request)
    blueprint, sections = FacultyCasePolicy.context(
        contribution=contribution,
        tenant_id=tenant_id,
    )
    initial = {
        "expected_contribution_revision": contribution.revision,
        "expected_scenario_revision": scenario.revision if scenario else 0,
        "title": scenario.title if scenario else "",
        "stimulus": scenario.stimulus if scenario else "",
    }
    if scenario and scenario.section_id:
        initial["section_id"] = scenario.section_id
    return FacultyCaseForm(
        request.POST or None,
        initial=initial,
        sections=sections,
        require_section=blueprint.mode == ExamBlueprint.Mode.USE_SECTIONS,
    )


def _render_case_form(request, *, contribution, form, scenario=None, status=200):
    editor_source = form["stimulus"].value() or ""
    editor_display_unavailable = False
    try:
        editor_display_html = render_scenario_content_for_editor(editor_source)
    except ValidationError:
        editor_display_html = ""
        editor_display_unavailable = bool(editor_source)
    return render(
        request,
        "departmental_exams/faculty/case_form.html",
        {
            "contribution": contribution,
            "scenario": scenario,
            "form": form,
            "editor_display_html": editor_display_html,
            "editor_display_unavailable": editor_display_unavailable,
            "editor_recovery_source": editor_source if editor_display_unavailable else "",
            "preview_url": reverse(
                "departmental_exams:faculty_case_preview",
                args=[contribution.id],
            ),
        },
        status=status,
    )


@_faculty_error_page
@never_cache
@portal_required("FACULTY")
@require_POST
def faculty_case_preview_view(request, contribution_id):
    contribution = _owner_contribution(request, contribution_id)
    _require_currently_mutable(request, contribution)
    tenant_id, _campus_id = _scope(request)
    FacultyCasePolicy.context(contribution=contribution, tenant_id=tenant_id)
    try:
        canonical = canonicalize_scenario_content(
            request.POST.get("stimulus", ""),
            input_format=request.POST.get("input_format", "html"),
        )
    except ValidationError as exc:
        return JsonResponse({"errors": exc.messages}, status=400)
    return JsonResponse(
        {"html": canonical.html, "warnings": list(canonical.warnings)}
    )


@_faculty_error_page
@never_cache
@portal_required("FACULTY")
@require_http_methods(["GET", "POST"])
def faculty_case_create_view(request, contribution_id):
    contribution = _owner_contribution(request, contribution_id)
    _require_currently_mutable(request, contribution)
    form = _case_form(request, contribution)
    if request.method == "POST" and form.is_valid():
        tenant_id, campus_id = _scope(request)
        try:
            scenario, _creating = FacultyCaseMutationService.save(
                contribution_id=contribution.id,
                user=request.user,
                tenant_id=tenant_id,
                campus_id=campus_id,
                expected_contribution_revision=form.cleaned_data["expected_contribution_revision"],
                expected_scenario_revision=form.cleaned_data.get("expected_scenario_revision") or 0,
                title=form.cleaned_data["title"],
                raw_content=form.cleaned_data["stimulus"],
                section_id=form.cleaned_data.get("section_id"),
                request=request,
            )
        except (ContributionConflict, ValidationError) as exc:
            form.add_error(None, exc)
        else:
            for warning in getattr(scenario, "content_warnings", ()):
                messages.warning(request, warning)
            messages.success(request, "Case saved. You can now add Linked Questions.")
            return redirect(
                "departmental_exams:faculty_case_detail",
                contribution_id=contribution.id,
                scenario_id=scenario.id,
            )
    return _render_case_form(
        request,
        contribution=contribution,
        form=form,
        status=400 if request.method == "POST" else 200,
    )


@_faculty_error_page
@never_cache
@portal_required("FACULTY")
def faculty_case_detail_view(request, contribution_id, scenario_id):
    contribution = _owner_contribution(request, contribution_id)
    scenario = _owner_case(request, contribution, scenario_id)
    members = list(
        scenario.members.select_related("question").order_by("position", "id")
    )
    tenant_id, campus_id = _scope(request)
    questions = list(contribution.questions.filter(
        Q(import_batch__isnull=True) | Q(import_batch__status=QuestionImportBatch.Status.CONFIRMED)
    ).order_by("position", "id"))
    _groups, _cases, numbers = _case_presentation(
        contribution, questions,
        FacultyCasePolicy.context(contribution=contribution, tenant_id=tenant_id),
    )
    for member in members:
        member.question.presentation_number = numbers[member.question_id]
    try:
        mutable = bool(
            ContributionAuthorizationService.require_mutable_locked(
                user=request.user,
                contribution=contribution,
                configuration=contribution.cycle_course.configuration,
                request_tenant_id=tenant_id,
                request_campus_id=campus_id,
            )
        )
    except PermissionDenied:
        mutable = False
    return render(
        request,
        "departmental_exams/faculty/case_detail.html",
        {
            "contribution": contribution,
            "scenario": scenario,
            "members": members,
            "is_mutable": mutable,
        },
    )


@_faculty_error_page
@never_cache
@portal_required("FACULTY")
@require_http_methods(["GET", "POST"])
def faculty_case_edit_view(request, contribution_id, scenario_id):
    contribution = _owner_contribution(request, contribution_id)
    scenario = _owner_case(request, contribution, scenario_id)
    _require_currently_mutable(request, contribution)
    form = _case_form(request, contribution, scenario)
    if request.method == "POST" and form.is_valid():
        tenant_id, campus_id = _scope(request)
        try:
            updated, _creating = FacultyCaseMutationService.save(
                contribution_id=contribution.id,
                scenario_id=scenario.id,
                user=request.user,
                tenant_id=tenant_id,
                campus_id=campus_id,
                expected_contribution_revision=form.cleaned_data["expected_contribution_revision"],
                expected_scenario_revision=form.cleaned_data["expected_scenario_revision"],
                title=form.cleaned_data["title"],
                raw_content=form.cleaned_data["stimulus"],
                section_id=form.cleaned_data.get("section_id"),
                request=request,
            )
        except (ContributionConflict, ValidationError) as exc:
            form.add_error(None, exc)
        else:
            for warning in getattr(updated, "content_warnings", ()):
                messages.warning(request, warning)
            messages.success(request, "Case updated.")
            return redirect(
                "departmental_exams:faculty_case_detail",
                contribution_id=contribution.id,
                scenario_id=scenario.id,
            )
    return _render_case_form(
        request,
        contribution=contribution,
        form=form,
        scenario=scenario,
        status=400 if request.method == "POST" else 200,
    )


@_faculty_error_page
@never_cache
@portal_required("FACULTY")
@require_http_methods(["GET", "POST"])
def faculty_case_delete_view(request, contribution_id, scenario_id):
    contribution = _owner_contribution(request, contribution_id)
    scenario = _owner_case(request, contribution, scenario_id)
    _require_currently_mutable(request, contribution)
    form = FacultyCaseDeleteForm(
        request.POST or None,
        initial={
            "expected_contribution_revision": contribution.revision,
            "expected_scenario_revision": scenario.revision,
        },
    )
    if request.method == "POST" and form.is_valid():
        tenant_id, campus_id = _scope(request)
        try:
            FacultyCaseMutationService.delete(
                contribution_id=contribution.id,
                scenario_id=scenario.id,
                user=request.user,
                tenant_id=tenant_id,
                campus_id=campus_id,
                expected_contribution_revision=form.cleaned_data["expected_contribution_revision"],
                expected_scenario_revision=form.cleaned_data["expected_scenario_revision"],
                request=request,
            )
        except (ContributionConflict, ValidationError) as exc:
            form.add_error(None, exc)
        else:
            messages.success(request, "Case deleted.")
            return redirect(
                "departmental_exams:contribution_workspace",
                contribution_id=contribution.id,
            )
    return render(
        request,
        "departmental_exams/faculty/case_delete.html",
        {"contribution": contribution, "scenario": scenario, "form": form},
        status=400 if request.method == "POST" else 200,
    )


@_faculty_error_page
@portal_required("FACULTY")
@require_POST
def faculty_case_reorder_view(request, contribution_id, scenario_id):
    contribution = _owner_contribution(request, contribution_id)
    scenario = _owner_case(request, contribution, scenario_id)
    form = FacultyCaseMemberReorderForm(request.POST)
    if not form.is_valid():
        return _error_response(request, default_status=400)
    tenant_id, campus_id = _scope(request)
    try:
        FacultyCaseMutationService.reorder_members(
            contribution_id=contribution.id,
            scenario_id=scenario.id,
            ordered_question_ids=form.cleaned_data["ordered_question_ids"],
            user=request.user,
            tenant_id=tenant_id,
            campus_id=campus_id,
            expected_contribution_revision=form.cleaned_data["expected_contribution_revision"],
            expected_scenario_revision=form.cleaned_data["expected_scenario_revision"],
            request=request,
        )
    except (ContributionConflict, ValidationError) as exc:
        return _error_response(request, exc)
    messages.success(request, "Linked Question order saved.")
    return redirect(
        "departmental_exams:faculty_case_detail",
        contribution_id=contribution.id,
        scenario_id=scenario.id,
    )


@_faculty_error_page
@portal_required("FACULTY")
def csv_template_view(request, contribution_id):
    _owner_contribution(request, contribution_id)
    response = HttpResponse(
        QuestionCSVImportService.template_bytes(),
        content_type="text/csv; charset=utf-8",
    )
    response["Content-Disposition"] = f'attachment; filename="{CSV_FILENAME}"'
    return response


@_faculty_error_page
@portal_required("FACULTY")
@require_http_methods(["GET", "POST"])
def csv_upload_view(request, contribution_id):
    contribution = _owner_contribution(request, contribution_id)
    _require_currently_mutable(request, contribution)
    saved_count = contribution.questions.filter(
        Q(import_batch__isnull=True)
        | Q(import_batch__status=QuestionImportBatch.Status.CONFIRMED)
    ).count()
    form = QuestionCSVUploadForm(
        request.POST or None,
        request.FILES or None,
        initial={"expected_contribution_revision": contribution.revision},
        sections=import_section_choices(contribution=contribution, tenant_id=_scope(request)[0]),
    )
    if request.method == "POST" and form.is_valid():
        tenant_id, campus_id = _scope(request)
        try:
            batch = QuestionCSVImportService.create_preview(
                contribution_id=contribution.id,
                uploaded_file=form.cleaned_data["csv_file"],
                user=request.user,
                tenant_id=tenant_id,
                campus_id=campus_id,
                expected_contribution_revision=form.cleaned_data["expected_contribution_revision"],
                target_section_id=form.cleaned_data.get("target_section_id"),
            )
        except (ContributionConflict, ValidationError) as exc:
            return _error_response(request, exc)
        return redirect("departmental_exams:csv_preview", token=batch.token)
    return render(
        request,
        "departmental_exams/faculty/csv_upload.html",
        {
            "form": form,
            "contribution": contribution,
            "saved_count": saved_count,
            "remaining": max(contribution.quota_snapshot - saved_count, 0),
        },
        status=400 if request.method == "POST" else 200,
    )


@_faculty_error_page
@portal_required("FACULTY")
def csv_preview_view(request, token):
    tenant_id, campus_id = _scope(request)
    try:
        batch = QuestionCSVImportService.owner_batch(
            token=token, user=request.user, tenant_id=tenant_id
        )
    except ContributionExpired as exc:
        return _error_response(request, exc)
    if batch.source_format != QuestionImportBatch.SourceFormat.CSV:
        raise Http404
    ContributionAuthorizationService.require_common_read_access(
        user=request.user,
        tenant=batch.contribution.cycle_course.cycle.tenant,
        request_tenant_id=tenant_id,
        request_campus_id=campus_id,
    )
    existing_count = batch.contribution.questions.filter(
        Q(import_batch__isnull=True)
        | Q(import_batch__status=QuestionImportBatch.Status.CONFIRMED)
    ).count()
    can_confirm = (
        batch.status in QuestionImportBatch.resumable_statuses() and not batch.error_count
    )
    if can_confirm:
        try:
            ContributionAuthorizationService.require_mutable_locked(
                user=request.user,
                contribution=batch.contribution,
                configuration=batch.contribution.cycle_course.configuration,
                request_tenant_id=tenant_id,
                request_campus_id=campus_id,
            )
        except PermissionDenied:
            can_confirm = False
    return render(
        request,
        "departmental_exams/faculty/csv_preview.html",
        {
            "batch": batch,
            "rows": list(batch.rows.all()),
            "existing_count": existing_count,
            "remaining": max(batch.contribution.quota_snapshot - existing_count, 0),
            "can_confirm": can_confirm,
            "confirm_form": QuestionCSVConfirmForm(initial={"file_sha256": batch.file_sha256}),
            "import_progress": QuestionCSVImportService.status_payload(batch),
        },
    )


@_faculty_error_page
@portal_required("FACULTY")
def csv_error_report_view(request, token):
    tenant_id, campus_id = _scope(request)
    try:
        batch = QuestionCSVImportService.owner_batch(
            token=token, user=request.user, tenant_id=tenant_id
        )
    except ContributionExpired as exc:
        return _error_response(request, exc)
    if batch.source_format != QuestionImportBatch.SourceFormat.CSV:
        raise Http404
    ContributionAuthorizationService.require_common_read_access(
        user=request.user,
        tenant=batch.contribution.cycle_course.cycle.tenant,
        request_tenant_id=tenant_id,
        request_campus_id=campus_id,
    )
    response = HttpResponse(content_type="text/csv; charset=utf-8")
    response["Content-Disposition"] = 'attachment; filename="TeacherMatePlus_Question_Import_Errors.csv"'
    writer = csv.writer(response)
    writer.writerow(["row_number", "field", "error"])
    for row in batch.rows.all():
        for error in row.errors:
            writer.writerow([row.row_number, error.get("field", "row"), error.get("message", "Invalid row.")])
    return response


@_faculty_error_page
@portal_required("FACULTY")
@require_POST
def csv_confirm_view(request, token):
    form = QuestionCSVConfirmForm(request.POST)
    if not form.is_valid():
        return _error_response(request, default_status=400)
    tenant_id, campus_id = _scope(request)
    source_format = QuestionImportBatch.objects.filter(
        token=token,
        tenant_id=tenant_id,
        uploading_user=request.user,
        contribution__faculty_user=request.user,
    ).values_list("source_format", flat=True).first()
    if source_format != QuestionImportBatch.SourceFormat.CSV:
        raise Http404
    is_async = request.headers.get("x-requested-with") == "XMLHttpRequest"
    try:
        if is_async:
            batch, _created = QuestionCSVImportService.process_next_chunk(
                token=token,
                expected_file_sha256=form.cleaned_data["file_sha256"],
                user=request.user,
                tenant_id=tenant_id,
                campus_id=campus_id,
                request=request,
            )
            payload = QuestionCSVImportService.status_payload(batch)
            if batch.status == batch.Status.CONFIRMED:
                messages.success(request, f"{batch.accepted_rows} questions accepted; {batch.skipped_rows} duplicates skipped.")
            payload.update({
                "status_url": reverse("departmental_exams:csv_status", args=[batch.token]),
                "resume_url": reverse("departmental_exams:csv_confirm", args=[batch.token]),
                "workspace_url": reverse(
                    "departmental_exams:contribution_workspace",
                    args=[batch.contribution_id],
                ),
            })
            return JsonResponse(payload)
        batch, changed = QuestionCSVImportService.confirm(
            token=token,
            expected_file_sha256=form.cleaned_data["file_sha256"],
            user=request.user,
            tenant_id=tenant_id,
            campus_id=campus_id,
            request=request,
        )
    except (PermissionDenied, ContributionConflict, ContributionExpired, ValidationError) as exc:
        if is_async:
            status = (
                403
                if isinstance(exc, PermissionDenied)
                else 410
                if isinstance(exc, ContributionExpired)
                else 409
                if isinstance(exc, ContributionConflict)
                else 400
            )
            try:
                failed_batch = QuestionCSVImportService.owner_batch(
                    token=token,
                    user=request.user,
                    tenant_id=tenant_id,
                )
                payload = QuestionCSVImportService.status_payload(failed_batch)
            except (Http404, ContributionExpired):
                payload = {
                    "status": "UNAVAILABLE",
                    "committed_rows": 0,
                    "total_rows": 0,
                    "percentage": 0,
                    "can_resume": False,
                    "completed": False,
                    "failure_code": "UNAVAILABLE",
                    "failure_message": "The import is no longer available.",
                }
            payload["error"] = payload.get("failure_message") or "The import could not continue safely."
            return JsonResponse(payload, status=status)
        return _error_response(request, exc)
    messages.success(request, f"{batch.accepted_rows} questions accepted; {batch.skipped_rows} duplicates skipped." if changed else "This CSV was already imported.")
    return redirect(
        "departmental_exams:contribution_workspace",
        contribution_id=batch.contribution_id,
    )


@_faculty_error_page
@portal_required("FACULTY")
@require_GET
def csv_status_view(request, token):
    tenant_id, campus_id = _scope(request)
    try:
        batch = QuestionCSVImportService.owner_batch(
            token=token,
            user=request.user,
            tenant_id=tenant_id,
        )
    except ContributionExpired as exc:
        return _error_response(request, exc)
    if batch.source_format != QuestionImportBatch.SourceFormat.CSV:
        raise Http404
    ContributionAuthorizationService.require_common_read_access(
        user=request.user,
        tenant=batch.contribution.cycle_course.cycle.tenant,
        request_tenant_id=tenant_id,
        request_campus_id=campus_id,
    )
    payload = QuestionCSVImportService.status_payload(batch)
    payload.update({
        "status_url": reverse("departmental_exams:csv_status", args=[batch.token]),
        "resume_url": reverse("departmental_exams:csv_confirm", args=[batch.token]),
        "workspace_url": reverse(
            "departmental_exams:contribution_workspace",
            args=[batch.contribution_id],
        ),
    })
    return JsonResponse(payload)


@_faculty_error_page
@portal_required("FACULTY")
@require_http_methods(["GET", "POST"])
def docx_upload_view(request, contribution_id):
    contribution = _owner_contribution(request, contribution_id)
    _require_currently_mutable(request, contribution)
    tenant_id, campus_id = _scope(request)
    QuestionDOCXImportService.require_feature(tenant_id=tenant_id)
    saved_count = contribution.questions.filter(
        Q(import_batch__isnull=True) | Q(import_batch__status=QuestionImportBatch.Status.CONFIRMED)
    ).count()
    form = QuestionDOCXUploadForm(
        request.POST or None, request.FILES or None,
        initial={"expected_contribution_revision": contribution.revision},
        sections=import_section_choices(contribution=contribution, tenant_id=_scope(request)[0]),
    )
    if request.method == "POST" and form.is_valid():
        try:
            batch = QuestionDOCXImportService.create_preview(
                contribution_id=contribution.id,
                uploaded_file=form.cleaned_data["docx_file"],
                user=request.user,
                tenant_id=tenant_id,
                campus_id=campus_id,
                expected_contribution_revision=form.cleaned_data["expected_contribution_revision"],
                target_section_id=form.cleaned_data.get("target_section_id"),
            )
        except (ContributionConflict, ValidationError) as exc:
            return _error_response(request, exc)
        return redirect("departmental_exams:docx_preview", token=batch.token)
    return render(request, "departmental_exams/faculty/docx_upload.html", {
        "form": form, "contribution": contribution, "saved_count": saved_count,
        "remaining": max(contribution.quota_snapshot - saved_count, 0),
    }, status=400 if request.method == "POST" else 200)


def _docx_owner_batch(request, token):
    tenant_id, campus_id = _scope(request)
    batch = QuestionDOCXImportService.owner_batch(
        token=token, user=request.user, tenant_id=tenant_id
    )
    if batch.source_format != QuestionImportBatch.SourceFormat.DOCX:
        raise Http404
    QuestionDOCXImportService.require_feature(tenant_id=tenant_id)
    ContributionAuthorizationService.require_common_read_access(
        user=request.user,
        tenant=batch.contribution.cycle_course.cycle.tenant,
        request_tenant_id=tenant_id,
        request_campus_id=campus_id,
    )
    return batch


@_faculty_error_page
@portal_required("FACULTY")
@require_GET
def docx_preview_view(request, token):
    try:
        batch = _docx_owner_batch(request, token)
    except ContributionExpired as exc:
        return _error_response(request, exc)
    tenant_id, campus_id = _scope(request)
    existing_count = batch.contribution.questions.filter(
        Q(import_batch__isnull=True) | Q(import_batch__status=QuestionImportBatch.Status.CONFIRMED)
    ).count()
    can_confirm = batch.status in QuestionImportBatch.resumable_statuses() and not batch.error_count
    if can_confirm:
        try:
            ContributionAuthorizationService.require_mutable_locked(
                user=request.user,
                contribution=batch.contribution,
                configuration=batch.contribution.cycle_course.configuration,
                request_tenant_id=tenant_id,
                request_campus_id=campus_id,
            )
        except PermissionDenied:
            can_confirm = False
    return render(request, "departmental_exams/faculty/docx_preview.html", {
        "batch": batch, "rows": list(batch.rows.all()), "existing_count": existing_count,
        "remaining": max(batch.contribution.quota_snapshot - existing_count, 0),
        "can_confirm": can_confirm,
        "confirm_form": QuestionCSVConfirmForm(initial={"file_sha256": batch.file_sha256}),
        "import_progress": QuestionDOCXImportService.status_payload(batch),
    })


@_faculty_error_page
@portal_required("FACULTY")
@require_http_methods(["GET", "POST"])
def docx_row_edit_view(request, token, row_number):
    try:
        batch = _docx_owner_batch(request, token)
    except ContributionExpired as exc:
        return _error_response(request, exc)
    row = get_object_or_404(batch.rows, row_number=row_number)
    initial = dict(row.payload)
    initial["expected_contribution_revision"] = batch.contribution_revision_snapshot
    form = QuestionDOCXRowForm(request.POST or None, initial=initial)
    if request.method == "POST" and form.is_valid():
        tenant_id, campus_id = _scope(request)
        try:
            QuestionDOCXImportService.update_staged_row(
                token=token, row_number=row_number, payload=form.cleaned_data,
                user=request.user, tenant_id=tenant_id, campus_id=campus_id,
                expected_contribution_revision=form.cleaned_data["expected_contribution_revision"],
            )
        except ImportSectionError as exc:
            return render(request, "departmental_exams/faculty/error.html", {
                "error_title": "Import target section unavailable",
                "error_explanation": "No staged content was changed.",
                "error_next_action": exc.messages[0],
                "return_url": reverse("departmental_exams:contribution_workspace", args=[batch.contribution_id]),
            }, status=400)
        except (ContributionConflict, ContributionExpired, ValidationError) as exc:
            return _error_response(request, exc)
        messages.success(request, f"Word question {row_number - 1} was revalidated and staged.")
        return redirect("departmental_exams:docx_preview", token=token)
    return render(request, "departmental_exams/faculty/docx_row_edit.html", {
        "batch": batch, "row": row, "form": form,
    }, status=400 if request.method == "POST" else 200)


@_faculty_error_page
@portal_required("FACULTY")
@require_POST
def docx_confirm_view(request, token):
    form = QuestionCSVConfirmForm(request.POST)
    if not form.is_valid():
        return _error_response(request, default_status=400)
    tenant_id, campus_id = _scope(request)
    source_format = QuestionImportBatch.objects.filter(
        token=token,
        tenant_id=tenant_id,
        uploading_user=request.user,
        contribution__faculty_user=request.user,
    ).values_list("source_format", flat=True).first()
    if source_format != QuestionImportBatch.SourceFormat.DOCX:
        raise Http404
    is_async = request.headers.get("x-requested-with") == "XMLHttpRequest"
    try:
        method = QuestionDOCXImportService.process_next_chunk if is_async else QuestionDOCXImportService.confirm
        batch, changed = method(
            token=token, expected_file_sha256=form.cleaned_data["file_sha256"],
            user=request.user, tenant_id=tenant_id, campus_id=campus_id, request=request,
        )
        if batch.source_format != QuestionImportBatch.SourceFormat.DOCX:
            raise Http404
        if is_async:
            payload = QuestionDOCXImportService.status_payload(batch)
            if batch.status == batch.Status.CONFIRMED:
                messages.success(request, f"{batch.accepted_rows} questions accepted; {batch.skipped_rows} duplicates skipped.")
            payload.update({
                "status_url": reverse("departmental_exams:docx_status", args=[batch.token]),
                "resume_url": reverse("departmental_exams:docx_confirm", args=[batch.token]),
                "workspace_url": reverse("departmental_exams:contribution_workspace", args=[batch.contribution_id]),
            })
            return JsonResponse(payload)
    except (PermissionDenied, ContributionConflict, ContributionExpired, ValidationError) as exc:
        if not is_async:
            return _error_response(request, exc)
        status = 403 if isinstance(exc, PermissionDenied) else 410 if isinstance(exc, ContributionExpired) else 409 if isinstance(exc, ContributionConflict) else 400
        return JsonResponse({"error": str(exc), "failure_message": str(exc), "completed": False, "can_resume": False, "committed_rows": 0, "total_rows": 0, "percentage": 0}, status=status)
    messages.success(request, f"{batch.accepted_rows} questions accepted; {batch.skipped_rows} duplicates skipped." if changed else "This Word preview was already imported.")
    return redirect("departmental_exams:contribution_workspace", contribution_id=batch.contribution_id)


@_faculty_error_page
@portal_required("FACULTY")
@require_GET
def docx_status_view(request, token):
    try:
        batch = _docx_owner_batch(request, token)
    except ContributionExpired as exc:
        return _error_response(request, exc)
    payload = QuestionDOCXImportService.status_payload(batch)
    payload.update({
        "status_url": reverse("departmental_exams:docx_status", args=[batch.token]),
        "resume_url": reverse("departmental_exams:docx_confirm", args=[batch.token]),
        "workspace_url": reverse("departmental_exams:contribution_workspace", args=[batch.contribution_id]),
    })
    return JsonResponse(payload)


@_faculty_error_page
@portal_required("FACULTY")
@require_http_methods(["GET", "POST"])
def contribution_submit_view(request, contribution_id):
    contribution = _owner_contribution(request, contribution_id)
    if request.method == "GET" and contribution.status == FacultyContribution.Status.SUBMITTED:
        return redirect("departmental_exams:contribution_workspace", contribution_id=contribution.id)
    if contribution.status != FacultyContribution.Status.SUBMITTED:
        _require_currently_mutable(request, contribution)
    form = ContributionSubmitForm(
        request.POST or None,
        initial={"expected_contribution_revision": contribution.revision},
    )
    if request.method == "POST" and form.is_valid():
        tenant_id, campus_id = _scope(request)
        try:
            _contribution, changed = QuestionMutationService.submit(
                contribution_id=contribution.id,
                user=request.user,
                tenant_id=tenant_id,
                campus_id=campus_id,
                expected_contribution_revision=form.cleaned_data["expected_contribution_revision"],
                request=request,
            )
        except (ContributionDifficultyDeficient, ContributionSectionCountMismatch) as exc:
            form.add_error(None, exc.messages[0])
        except (ContributionConflict, ValidationError) as exc:
            return _error_response(request, exc)
        else:
            messages.success(request, "Contribution submitted." if changed else "Contribution was already submitted.")
            return redirect("departmental_exams:contribution_workspace", contribution_id=contribution.id)
    return render(
        request,
        "departmental_exams/faculty/contribution_submit.html",
        {
            "form": form,
            "contribution": contribution,
            "section_submission_counts": ContributionSectionCountService.evaluate(contribution=contribution),
            "difficulty_distribution": ContributionDifficultyDistributionService.evaluate(
                questions=contribution.questions.filter(
                    Q(import_batch__isnull=True)
                    | Q(import_batch__status=QuestionImportBatch.Status.CONFIRMED)
                ),
                quota=contribution.quota_snapshot,
                configuration=contribution.cycle_course.configuration,
            ),
        },
        status=400 if request.method == "POST" else 200,
    )
