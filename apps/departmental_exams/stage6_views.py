from __future__ import annotations

import secrets
from types import SimpleNamespace
from urllib.parse import urlencode

from django.contrib import messages
from django.core.exceptions import PermissionDenied, ValidationError
from django.db.models import Prefetch
from django.http import Http404, JsonResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils import timezone
from django.views.decorators.http import require_GET, require_http_methods, require_POST

from apps.core.decorators import portal_required
from apps.core.services.features import FeatureSettingsService

from .blueprint_services import (
    BlockedContributionResolutionService,
    BlueprintMutationService,
    QuestionPlacementService,
    ScenarioMutationService,
    Stage6Conflict,
)
from .approval_services import ApprovalConflict, ExamApprovalLockService
from .automatic_generation_audit import AutomaticGenerationAuditService
from .automatic_workflow import (
    AutomaticContributionReopenService,
    AutomaticGenerationSummaryService,
)
from .answer_key_release import (
    AnswerKeyReleaseService,
    AnswerKeyViewerReportService,
)
from .generation_readiness import (
    Stage6ReadinessService,
    eligible_submitted_question_pool,
)
from .generation_services import (
    ExamGenerationService,
    GenerationConflict,
    GenerationLimitExceeded,
)
from .models import (
    AnswerKeyRelease,
    AutomaticGenerationAuditRun,
    CourseExamConfiguration,
    CycleCourse,
    CycleCourseOffering,
    ExamBlueprint,
    ExamCourseEquivalencyMembership,
    ExamScenario,
    ExamScenarioMember,
    GeneratedExamSet,
    ExamGenerationRevision,
    ExaminationCycle,
    FacultyContribution,
    QuestionnaireLegacyCampusCoverage,
    QuestionnairePrintRelease,
)
from .forms import (
    AnswerKeyReleaseForm,
    AutomaticContributionReopenForm,
    BulkAnswerKeyReleaseForm,
    BulkQuestionnairePrintReleaseForm,
    QuestionnairePrintReleaseForm,
)
from .exam_units import resolve_examination_unit
from .equivalency_views import authorized_membership_context
from .questionnaire_printing import QuestionnairePrintReleaseService
from .release_review import make_review, confirm_review
from .services import (
    CourseExamConfigurationService,
    CourseExamConfigurationConflict,
    DepartmentalExamAuthorizationService,
)
from .stage6_campus_codes import (
    Stage6CampusCodeAmbiguity,
    canonicalize_participating_campus_rows,
)
from .set_modes import active_policy
from .stage6_forms import (
    BlockedContributionResolutionForm,
    BlueprintForm,
    ExamSectionFormSet,
    QuestionPlacementForm,
    ScenarioDeleteForm,
    ScenarioForm,
    GenerationRequestForm,
    RegenerationRequestForm,
    AutomaticRegenerationRequestForm,
    ApproveAndLockForm,
)


def _tenant_id(request):
    return getattr(request, "scope", {}).get("tenant_id") or getattr(
        request.user, "default_tenant_id", None
    )


def _is_ajax_request(request):
    return request.headers.get("x-requested-with") == "XMLHttpRequest"


def _release_center_url(*, cycle_status, section, campus_id=None, from_review=False):
    from .cycle_visibility import selected_cycle_status

    params = {
        "cycle_status": selected_cycle_status({"cycle_status": cycle_status}),
        "section": section,
    }
    if campus_id is not None:
        try:
            params["target_campus_id"] = int(campus_id)
        except (TypeError, ValueError):
            pass
    if from_review and section == "answer-key-releases":
        # A distinct URL makes Back navigate away from the POST review document.
        params["from_review"] = "1"
    return (
        reverse("departmental_exams:questionnaire_print_release")
        + "?" + urlencode(params)
        + f"#{section}-pane"
    )


def _release_action_success(
    request, *, message, section, affected_course_ids
):
    refresh_url = _release_center_url(
        cycle_status=request.GET.get("cycle_status"),
        section=section,
        campus_id=(request.POST.get("target_campus_id") or request.GET.get("target_campus_id")),
    )
    if _is_ajax_request(request):
        return JsonResponse(
            {
                "success": True,
                "message": message,
                "section": section,
                "affected_course_ids": sorted(
                    {int(course_id) for course_id in affected_course_ids}
                ),
                "refresh_url": refresh_url,
            }
        )
    messages.success(request, message)
    return redirect(refresh_url)


def _release_form_errors(form):
    if form is None:
        return []
    return [str(error) for errors in form.errors.values() for error in errors]


def _answer_key_effective_status(*, release, expected_revision, campus, now):
    status = AnswerKeyReleaseService.operational_status(
        release=release,
        expected_revision=expected_revision,
        now=now,
    )
    if not campus.is_active and status in {
        "Scheduled", "Currently Released / Available",
    }:
        return "Inactive campus / Not Faculty Accessible"
    return status


def _course(tenant_id, cycle_course_id):
    return get_object_or_404(
        CycleCourse.objects.select_related(
            "cycle",
            "course",
            "responsible_department",
            "responsible_department__campus",
            "reviewer",
            "configuration",
        ).prefetch_related("offering_snapshots__campus"),
        pk=cycle_course_id,
        cycle__tenant_id=tenant_id,
    )


def _error(request, *, status, message):
    return render(
        request,
        "departmental_exams/admin/stage6_error.html",
        {"error_message": message},
        status=status,
    )


@portal_required("ADMIN")
@require_http_methods(["GET", "POST"])
def blueprint_configuration_view(request, cycle_course_id):
    tenant_id = _tenant_id(request)
    course = _course(tenant_id, cycle_course_id)
    structured_lifecycle_enabled = (
        (course.cycle.processing_mode == ExaminationCycle.ProcessingMode.AUTOMATIC_GENERATION
         and course.exam_classification != "UNCLASSIFIED_LEGACY") or
        FeatureSettingsService.is_departmental_exam_structured_lifecycle_enabled(
            tenant_id=tenant_id
        )
    )
    if structured_lifecycle_enabled:
        from .exam_units import resolve_examination_unit

        unit = resolve_examination_unit(course, validate=False)
        if unit.primary.id != course.id:
            course = _course(tenant_id, unit.primary.id)
    DepartmentalExamAuthorizationService.require_blueprint_structure_management(
        user=request.user, cycle_course=course
    )
    blueprint = ExamBlueprint.active_objects.filter(
        cycle_course=course,
    ).first()
    current_revision = ExamGenerationService.current_for_course(cycle_course=course)
    is_locked = bool(
        current_revision
        and current_revision.status == ExamGenerationRevision.Status.LOCKED
    )
    has_current_automatic_generation = bool(
        course.cycle.processing_mode
        == ExaminationCycle.ProcessingMode.AUTOMATIC_GENERATION
        and current_revision
        and current_revision.current_marker == 1
        and current_revision.status == ExamGenerationRevision.Status.GENERATED
    )
    existing_sections = list(
        blueprint.sections.order_by("display_order", "id") if blueprint else ()
    )
    initial_sections = [
        {
            "id": section.id,
            "title": section.title,
            "instructions": section.instructions,
            "display_order": section.display_order,
            "item_quota": section.item_quota,
        }
        for section in existing_sections
    ]
    form = BlueprintForm(
        request.POST or None,
        initial={
            "expected_revision": blueprint.revision if blueprint else 0,
            "mode": blueprint.mode if blueprint else ExamBlueprint.Mode.NO_SECTIONS,
        },
    )
    section_formset = ExamSectionFormSet(
        request.POST or None,
        initial=initial_sections,
        prefix="sections",
    )
    status = 200
    if request.method == "POST" and form.is_valid() and section_formset.is_valid():
        section_data = [
            row
            for row in section_formset.cleaned_data
            if row and not row.get("DELETE")
        ]
        if form.cleaned_data["mode"] == ExamBlueprint.Mode.NO_SECTIONS:
            # Empty extra forms are ignored; explicitly supplied section rows
            # still fail in the service.
            section_data = [row for row in section_data if row.get("title")]
        try:
            _blueprint, changed = BlueprintMutationService.save_structure(
                cycle_course_id=course.id,
                tenant_id=tenant_id,
                actor=request.user,
                expected_revision=form.cleaned_data["expected_revision"],
                mode=form.cleaned_data["mode"],
                sections=section_data,
                request=request,
            )
        except Stage6Conflict as exc:
            form.add_error(None, " ".join(exc.messages))
            status = 409
        except ValidationError as exc:
            form.add_error(None, exc)
            status = 400
        else:
            messages.success(
                request,
                (
                    "Exam structure saved."
                    if changed
                    else "Exam structure is unchanged."
                )
                if structured_lifecycle_enabled
                else (
                    "Stage 6 blueprint saved."
                    if changed
                    else "Stage 6 blueprint is unchanged."
                ),
            )
            return redirect(
                "departmental_exams:blueprint_configuration",
                cycle_course_id=course.id,
            )
    elif request.method == "POST":
        status = 400
    readiness = (
        None
        if structured_lifecycle_enabled
        else Stage6ReadinessService.evaluate(cycle_course=course)
    )
    return render(
        request,
        "departmental_exams/admin/blueprint_configuration.html",
        {
            "cycle_course": course,
            "configuration": getattr(course, "configuration", None),
            "blueprint": blueprint,
            "form": form,
            "section_formset": section_formset,
            "readiness": readiness,
            "locked_revision": current_revision if is_locked else None,
            "has_current_automatic_generation": has_current_automatic_generation,
            "structured_lifecycle_enabled": structured_lifecycle_enabled,
            "structure_frozen": bool(
                blueprint and blueprint.structure_frozen_at is not None
            ),
        },
        status=status,
    )


@portal_required("ADMIN")
@require_GET
def blueprint_review_view(request, cycle_course_id):
    tenant_id = _tenant_id(request)
    course = _course(tenant_id, cycle_course_id)
    if course.cycle.processing_mode == ExaminationCycle.ProcessingMode.AUTOMATIC_GENERATION:
        from .exam_units import resolve_examination_unit
        unit = resolve_examination_unit(course, validate=False)
        if unit.primary.id != course.id:
            course = _course(tenant_id, unit.primary.id)
    DepartmentalExamAuthorizationService.require_generation_input_management(
        user=request.user, cycle_course=course
    )
    blueprint = ExamBlueprint.active_objects.filter(
        cycle_course=course,
    ).first()
    configuration = getattr(course, "configuration", None)
    current_revision = ExamGenerationService.current_for_course(cycle_course=course)
    is_locked = bool(
        current_revision
        and current_revision.status == ExamGenerationRevision.Status.LOCKED
    )
    can_edit = bool(
        blueprint
        and configuration
        and configuration.workflow_status == CourseExamConfiguration.WorkflowStatus.CLOSED
        and course.cycle.status == course.cycle.Status.OPEN
        and course.inclusion_status == CycleCourse.InclusionStatus.INCLUDED
        and not is_locked
        and not (
            course.cycle.processing_mode
            == ExaminationCycle.ProcessingMode.AUTOMATIC_GENERATION
            and current_revision
            and current_revision.current_marker == 1
        )
    )
    questions = []
    scenarios = []
    if can_edit:
        try:
            participating_codes = canonicalize_participating_campus_rows(
                course.offering_snapshots.order_by(
                    "campus__code", "campus_id"
                ).values_list("campus_id", "campus__code")
            )
        except Stage6CampusCodeAmbiguity as exc:
            return _error(request, status=409, message=str(exc))
        questions, _invalid_count = eligible_submitted_question_pool(
            cycle_course=course,
            participating_codes=participating_codes,
        )
        placement_by_question = {
            placement.question_id: placement
            for placement in blueprint.question_placements.select_related("section").filter(
                question_id__in=[question.id for question in questions]
            )
        }
        for question in questions:
            placement = placement_by_question.get(question.id)
            question.stage6_placement = placement
            question.placement_form = QuestionPlacementForm(
                blueprint=blueprint,
                initial={
                    "expected_placement_revision": placement.revision if placement else 0,
                    "section": placement.section_id if placement else None,
                },
            )
        scenarios = list(
            ExamScenario.objects.filter(
                blueprint=blueprint, contribution__isnull=True, active_marker=1
            )
            .select_related("section")
            .prefetch_related(
                Prefetch(
                    "members",
                    queryset=ExamScenarioMember.objects.filter(active_marker=1).select_related("question").order_by(
                        "position", "id"
                    ),
                )
            )
            .order_by("id")
        )
        for scenario in scenarios:
            scenario.edit_form = ScenarioForm(
                blueprint=blueprint,
                initial={
                    "scenario_id": scenario.id,
                    "expected_revision": scenario.revision,
                    "title": scenario.title,
                    "stimulus": scenario.stimulus,
                    "section": scenario.section_id,
                    "ordered_question_ids": ", ".join(
                        str(member.question_id) for member in scenario.members.all()
                    ),
                },
            )
    readiness = Stage6ReadinessService.evaluate(cycle_course=course)
    return render(
        request,
        "departmental_exams/admin/blueprint_review.html",
        {
            "cycle_course": course,
            "configuration": configuration,
            "blueprint": blueprint,
            "can_edit": can_edit,
            "questions": questions,
            "scenarios": scenarios,
            "scenario_form": ScenarioForm(
                blueprint=blueprint,
                initial={"expected_revision": 0},
            ) if blueprint else None,
            "readiness": readiness,
            "locked_revision": current_revision if is_locked else None,
        },
    )


@portal_required("ADMIN")
@require_POST
def blocked_contribution_resolve_view(request, contribution_id):
    form = BlockedContributionResolutionForm(request.POST)
    if not form.is_valid():
        return _error(request, status=400, message="The resolution request is malformed.")
    try:
        resolution = BlockedContributionResolutionService.resolve(
            contribution_id=contribution_id,
            tenant_id=_tenant_id(request),
            actor=request.user,
            expected_contribution_revision=form.cleaned_data["expected_contribution_revision"],
            expected_roster_revision=form.cleaned_data["expected_roster_revision"],
            reason=form.cleaned_data["reason"],
            request=request,
        )
    except Http404:
        raise
    except PermissionDenied:
        raise
    except Stage6Conflict as exc:
        return _error(request, status=409, message=" ".join(exc.messages))
    except ValidationError as exc:
        return _error(request, status=400, message=" ".join(exc.messages))
    messages.success(request, f"Blocked Draft resolution #{resolution.id} recorded.")
    monitoring_url = reverse("departmental_exams:contributor_monitoring")
    filter_query = urlencode(
        {
            key: request.POST.get(key)
            for key in ("cycle", "period", "course", "contributor")
            if request.POST.get(key)
        }
    )
    if filter_query:
        monitoring_url = f"{monitoring_url}?{filter_query}"
    return redirect(monitoring_url)


@portal_required("ADMIN")
@require_POST
def question_placement_view(request, question_id):
    tenant_id = _tenant_id(request)
    blueprint_id = request.POST.get("blueprint_id")
    blueprint = ExamBlueprint.active_objects.filter(
        pk=blueprint_id,
        cycle_course__cycle__tenant_id=tenant_id,
    ).first()
    if blueprint is None:
        raise Http404
    form = QuestionPlacementForm(request.POST, blueprint=blueprint)
    if not form.is_valid():
        return _error(request, status=400, message="The placement request is malformed.")
    try:
        _placement, changed = QuestionPlacementService.place(
            question_id=question_id,
            section_id=form.cleaned_data["section"].id,
            tenant_id=tenant_id,
            actor=request.user,
            expected_placement_revision=form.cleaned_data["expected_placement_revision"],
            request=request,
        )
    except (Http404, PermissionDenied):
        raise
    except Stage6Conflict as exc:
        return _error(request, status=409, message=" ".join(exc.messages))
    except ValidationError as exc:
        return _error(request, status=400, message=" ".join(exc.messages))
    messages.success(request, "Question classification updated." if changed else "Question classification is unchanged.")
    return redirect(
        "departmental_exams:blueprint_review",
        cycle_course_id=blueprint.cycle_course_id,
    )


@portal_required("ADMIN")
@require_POST
def scenario_save_view(request, cycle_course_id):
    tenant_id = _tenant_id(request)
    course = _course(tenant_id, cycle_course_id)
    if course.cycle.processing_mode == ExaminationCycle.ProcessingMode.AUTOMATIC_GENERATION:
        from .exam_units import resolve_examination_unit
        unit = resolve_examination_unit(course, validate=False)
        if unit.primary.id != course.id:
            course = _course(tenant_id, unit.primary.id)
    DepartmentalExamAuthorizationService.require_generation_input_management(
        user=request.user, cycle_course=course
    )
    blueprint = ExamBlueprint.active_objects.filter(cycle_course=course).first()
    if blueprint is None:
        return _error(request, status=409, message="Configure the examination blueprint first.")
    form = ScenarioForm(request.POST, blueprint=blueprint)
    if not form.is_valid():
        return _error(request, status=400, message="The scenario request is malformed.")
    try:
        ScenarioMutationService.save(
            cycle_course_id=course.id,
            tenant_id=tenant_id,
            actor=request.user,
            title=form.cleaned_data["title"],
            stimulus=form.cleaned_data["stimulus"],
            question_ids=form.cleaned_data["ordered_question_ids"],
            section_id=(form.cleaned_data["section"].id if form.cleaned_data["section"] else None),
            scenario_id=form.cleaned_data["scenario_id"],
            expected_revision=form.cleaned_data["expected_revision"],
            request=request,
        )
    except (Http404, PermissionDenied):
        raise
    except Stage6Conflict as exc:
        return _error(request, status=409, message=" ".join(exc.messages))
    except ValidationError as exc:
        return _error(request, status=400, message=" ".join(exc.messages))
    messages.success(request, "Scenario saved.")
    return redirect("departmental_exams:blueprint_review", cycle_course_id=course.id)


@portal_required("ADMIN")
@require_POST
def scenario_delete_view(request, scenario_id):
    form = ScenarioDeleteForm(request.POST)
    if not form.is_valid():
        return _error(request, status=400, message="The scenario delete request is malformed.")
    try:
        course_id = ScenarioMutationService.delete(
            scenario_id=scenario_id,
            tenant_id=_tenant_id(request),
            actor=request.user,
            expected_revision=form.cleaned_data["expected_revision"],
            request=request,
        )
    except (Http404, PermissionDenied):
        raise
    except Stage6Conflict as exc:
        return _error(request, status=409, message=" ".join(exc.messages))
    except ValidationError as exc:
        return _error(request, status=400, message=" ".join(exc.messages))
    messages.success(request, "Scenario deleted.")
    return redirect("departmental_exams:blueprint_review", cycle_course_id=course_id)


def _generation_form_initial(*, problem, current):
    return {
        "expected_current_revision": current.revision_number if current else 0,
        "input_fingerprint": problem.input_fingerprint if problem else "",
        "request_token": secrets.token_urlsafe(32),
    }


@portal_required("ADMIN")
@require_GET
def generation_workspace_view(request, cycle_course_id):
    tenant_id = _tenant_id(request)
    course = _course(tenant_id, cycle_course_id)
    automatic_mode = (
        course.cycle.processing_mode
        == ExaminationCycle.ProcessingMode.AUTOMATIC_GENERATION
    )
    if automatic_mode:
        DepartmentalExamAuthorizationService.require_generation_management(
            user=request.user,
            cycle_course=course,
        )
    else:
        DepartmentalExamAuthorizationService.require_course_responsibility(
            user=request.user,
            cycle_course=course,
        )
    problem, readiness = Stage6ReadinessService.build_problem(cycle_course=course)
    current = ExamGenerationService.current_for_course(cycle_course=course)
    is_locked = bool(
        current and current.status == ExamGenerationRevision.Status.LOCKED
    )
    initial = _generation_form_initial(problem=problem, current=current)
    return render(
        request,
        "departmental_exams/admin/generation_workspace.html",
        {
            "cycle_course": course,
            "readiness": readiness,
            "has_section_set_policy": bool(active_policy(course)),
            "problem": problem,
            "current_revision": current,
            "generation_form": (
                None if automatic_mode else GenerationRequestForm(initial=initial)
            ),
            "regeneration_form": (
                AutomaticRegenerationRequestForm(initial=initial)
                if automatic_mode
                else RegenerationRequestForm(initial=initial)
            ),
            "is_locked": is_locked,
            "automatic_mode": automatic_mode,
            "equivalency": authorized_membership_context(
                user=request.user, cycle_course=course,
                permissions=(DepartmentalExamAuthorizationService.MANAGE_GENERATION_PERMISSION,),
            ) if automatic_mode else None,
        },
    )


def _generation_post(request, *, cycle_course_id, regeneration):
    tenant_id = _tenant_id(request)
    course = _course(tenant_id, cycle_course_id)
    automatic_mode = (
        course.cycle.processing_mode
        == ExaminationCycle.ProcessingMode.AUTOMATIC_GENERATION
    )
    if automatic_mode:
        DepartmentalExamAuthorizationService.require_generation_management(
            user=request.user,
            cycle_course=course,
        )
        if not regeneration:
            raise PermissionDenied(
                "Automatic-mode first generation is performed by deadline processing."
            )
    else:
        DepartmentalExamAuthorizationService.require_course_responsibility(
            user=request.user,
            cycle_course=course,
        )
    form_class = (
        AutomaticRegenerationRequestForm
        if automatic_mode and regeneration
        else RegenerationRequestForm
        if regeneration
        else GenerationRequestForm
    )
    form = form_class(request.POST)
    if not form.is_valid():
        return _error(
            request,
            status=400,
            message="The generation request is malformed. Refresh the workspace and try again.",
        )
    try:
        outcome = ExamGenerationService.generate(
            cycle_course_id=course.id,
            tenant_id=tenant_id,
            actor=request.user,
            expected_current_revision=form.cleaned_data["expected_current_revision"],
            expected_input_fingerprint=form.cleaned_data["input_fingerprint"],
            request_token=form.cleaned_data["request_token"],
            regeneration=regeneration,
            regeneration_reason=form.cleaned_data.get("reason", ""),
            request=request,
        )
    except (GenerationConflict, GenerationLimitExceeded) as exc:
        return _error(request, status=409, message=" ".join(exc.messages))
    except ValidationError as exc:
        return _error(request, status=400, message=" ".join(exc.messages))
    messages.success(
        request,
        (
            "The existing generation revision was reused for this request."
            if outcome.reused
            else ("Section sets were generated atomically." if outcome.revision.set_policy_snapshot else "Set A and Set B were generated atomically.")
        ),
    )
    return redirect(
        "departmental_exams:generated_revision_detail",
        revision_id=outcome.revision.id,
    )


@portal_required("ADMIN")
@require_POST
def generate_exam_view(request, cycle_course_id):
    return _generation_post(
        request,
        cycle_course_id=cycle_course_id,
        regeneration=False,
    )


@portal_required("ADMIN")
@require_POST
def regenerate_exam_view(request, cycle_course_id):
    return _generation_post(
        request,
        cycle_course_id=cycle_course_id,
        regeneration=True,
    )


@portal_required("ADMIN")
@require_GET
def generated_revision_detail_view(request, revision_id):
    tenant_id = _tenant_id(request)
    revision = ExamGenerationService.revision_for_tenant(
        revision_id=revision_id,
        tenant_id=tenant_id,
    )
    automatic_mode = (
        revision.cycle_course.cycle.processing_mode
        == ExaminationCycle.ProcessingMode.AUTOMATIC_GENERATION
    )
    can_manage_generation = False
    if automatic_mode:
        can_manage_generation = (
            DepartmentalExamAuthorizationService.has_automatic_course_permission(
                user=request.user,
                cycle_course=revision.cycle_course,
                permissions=(
                    DepartmentalExamAuthorizationService.MANAGE_GENERATION_PERMISSION,
                ),
            )
        )
        if not can_manage_generation:
            DepartmentalExamAuthorizationService.require_automatic_course_permission(
                user=request.user,
                cycle_course=revision.cycle_course,
                permissions=(
                    DepartmentalExamAuthorizationService.VIEW_GENERATED_PERMISSION,
                ),
            )
            if not (
                revision.current_marker == 1
                and revision.status == ExamGenerationRevision.Status.GENERATED
            ):
                raise PermissionDenied(
                    "Historical automatic generation revisions require management authority."
                )
    else:
        DepartmentalExamAuthorizationService.require_generated_exam_view(
            user=request.user,
            cycle_course=revision.cycle_course,
        )
    generated_sets = list(
        GeneratedExamSet.objects.filter(generation_revision=revision)
        .prefetch_related("items")
        .order_by("set_code")
    )
    if revision.set_policy_snapshot:
        from .set_modes import verify_policy_revision
        verify_policy_revision(revision)
    elif any(row.set_code not in {"A", "B"} for row in generated_sets):
        raise PermissionDenied("Section-set policy evidence is missing.")
    for generated_set in generated_sets:
        generated_set.ordered_items = sorted(
            generated_set.items.all(),
            key=lambda item: item.position,
        )
        from .structured_snapshots import verify_structured_set
        if not revision.set_policy_snapshot:
            verify_structured_set(generated_set, generated_set.ordered_items,
                                  algorithm_version=revision.algorithm_version)
    history = (
        list(
            ExamGenerationRevision.objects.filter(cycle_course=revision.cycle_course)
            .select_related("generated_by", "locked_by", "supersedes")
            .order_by("-revision_number")
        )
        if not automatic_mode or can_manage_generation
        else []
    )
    is_current_generated = bool(
        not automatic_mode
        and
        revision.current_marker == 1
        and revision.status == ExamGenerationRevision.Status.GENERATED
        and revision.cycle_course.cycle.status == revision.cycle_course.cycle.Status.OPEN
    )
    return render(
        request,
        "departmental_exams/admin/generated_revision_detail.html",
        {
            "revision": revision,
            "cycle_course": revision.cycle_course,
            "generated_sets": generated_sets,
            "section_set_overlap": revision.set_policy_snapshot.get("overlap", []),
            "section_set_assignments": revision.section_set_assignments.select_related("generated_set"),
            "revision_history": history,
            "approve_form": (
                ApproveAndLockForm(
                    initial={
                        "expected_revision_number": revision.revision_number,
                        "expected_source_input_fingerprint": revision.source_input_fingerprint,
                    }
                )
                if is_current_generated
                else None
            ),
            "automatic_mode": automatic_mode,
            "can_manage_generation": can_manage_generation,
            "equivalency": authorized_membership_context(
                user=request.user, cycle_course=revision.cycle_course,
                permissions=(
                    DepartmentalExamAuthorizationService.MANAGE_GENERATION_PERMISSION,
                    DepartmentalExamAuthorizationService.VIEW_GENERATED_PERMISSION,
                ),
            ) if automatic_mode else None,
            "can_regenerate": bool(
                revision.current_marker == 1
                and revision.status == ExamGenerationRevision.Status.GENERATED
                and (not automatic_mode or can_manage_generation)
            ),
        },
    )


@portal_required("ADMIN")
@require_POST
def approve_and_lock_view(request, revision_id):
    revision = ExamGenerationService.revision_for_tenant(
        revision_id=revision_id,
        tenant_id=_tenant_id(request),
    )
    if (
        revision.cycle_course.cycle.processing_mode
        == ExaminationCycle.ProcessingMode.AUTOMATIC_GENERATION
    ):
        raise PermissionDenied("Automatic-mode generations do not use Approve & Lock.")
    form = ApproveAndLockForm(request.POST)
    if not form.is_valid():
        return _error(
            request,
            status=400,
            message="Every approval acknowledgement is required.",
        )
    try:
        outcome = ExamApprovalLockService.approve_and_lock(
            revision_id=revision_id,
            tenant_id=_tenant_id(request),
            actor=request.user,
            expected_revision_number=form.cleaned_data["expected_revision_number"],
            expected_source_input_fingerprint=form.cleaned_data[
                "expected_source_input_fingerprint"
            ],
            request=request,
        )
    except (Http404, PermissionDenied):
        raise
    except ApprovalConflict as exc:
        return _error(request, status=409, message=" ".join(exc.messages))
    except ValidationError as exc:
        return _error(request, status=400, message=" ".join(exc.messages))
    messages.success(
        request,
        (
            "The already locked final examination was reused."
            if outcome.reused
            else "The final examination was approved and permanently locked."
        ),
    )
    return redirect(
        "departmental_exams:generated_revision_detail",
        revision_id=outcome.revision.id,
    )


@portal_required("ADMIN")
@require_GET
def automatic_generation_summary_view(request, cycle_id):
    tenant_id = _tenant_id(request)
    cycle = get_object_or_404(
        ExaminationCycle.objects.filter(tenant_id=tenant_id),
        pk=cycle_id,
        processing_mode=ExaminationCycle.ProcessingMode.AUTOMATIC_GENERATION,
    )
    courses = list(
        CycleCourse.objects.filter(
            cycle=cycle,
        ).select_related("cycle").prefetch_related("offering_snapshots")
    )
    if not courses:
        raise PermissionDenied("No applicable automatic course examinations exist.")
    included_courses = [
        course
        for course in courses
        if course.inclusion_status == CycleCourse.InclusionStatus.INCLUDED
    ]
    exempt_courses = [
        course
        for course in courses
        if course.inclusion_status == CycleCourse.InclusionStatus.EXEMPT
    ]
    permission_map = DepartmentalExamAuthorizationService.automatic_permission_map(
        user=request.user,
        courses=included_courses,
        permissions=(
            DepartmentalExamAuthorizationService.VIEW_GENERATED_PERMISSION,
            DepartmentalExamAuthorizationService.MANAGE_GENERATION_PERMISSION,
        ),
    )
    if included_courses and any(
        DepartmentalExamAuthorizationService.ANY_AUTOMATIC_PERMISSION
        not in permission_map[course.id]
        for course in included_courses
    ):
        raise PermissionDenied(
            "You do not have automatic examination authority for every participating campus."
        )
    inclusion_map = (
        DepartmentalExamAuthorizationService.automatic_inclusion_management_map(
            user=request.user,
            courses=exempt_courses,
        )
    )
    can_view_exempt = bool(exempt_courses) and all(
        DepartmentalExamAuthorizationService.MANAGE_GENERATION_PERMISSION
        in inclusion_map[course.id]
        for course in exempt_courses
    )
    if not included_courses and not can_view_exempt:
        raise PermissionDenied(
            "You do not have automatic examination authority for every participating campus."
        )
    visible_course_ids = [course.id for course in included_courses]
    if can_view_exempt:
        visible_course_ids.extend(course.id for course in exempt_courses)
    summary = AutomaticGenerationSummaryService.build(
        cycle=cycle,
        cycle_course_ids=visible_course_ids,
    )
    for item in summary["generated"]:
        item["equivalency"] = authorized_membership_context(
            user=request.user, cycle_course=item["course"],
            permissions=(
                DepartmentalExamAuthorizationService.VIEW_GENERATED_PERMISSION,
                DepartmentalExamAuthorizationService.MANAGE_GENERATION_PERMISSION,
            ),
        )
        item["can_manage_generation"] = (
            DepartmentalExamAuthorizationService.MANAGE_GENERATION_PERMISSION
            in permission_map[item["course"].id]
        )
        if (
            item["can_manage_generation"]
            and not item["revision"].set_policy_snapshot
            and item.get("regeneration_input_fingerprint")
        ):
            item["regeneration_form"] = AutomaticRegenerationRequestForm(
                initial={
                    "expected_current_revision": item["revision"].revision_number,
                    "input_fingerprint": item["regeneration_input_fingerprint"],
                    "request_token": secrets.token_urlsafe(32),
                }
            )
    for item in summary["not_generated"]:
        item["equivalency"] = authorized_membership_context(
            user=request.user, cycle_course=item["course"],
            permissions=(
                DepartmentalExamAuthorizationService.VIEW_GENERATED_PERMISSION,
                DepartmentalExamAuthorizationService.MANAGE_GENERATION_PERMISSION,
            ),
        )
        item["can_manage_generation"] = (
            DepartmentalExamAuthorizationService.MANAGE_GENERATION_PERMISSION
            in permission_map[item["course"].id]
        )
    return render(
        request,
        "departmental_exams/admin/automatic_generation_summary.html",
        {"cycle": cycle, **summary},
    )


def _automatic_summary_permission_map(*, user, courses):
    return DepartmentalExamAuthorizationService.automatic_permission_map(
        user=user,
        courses=courses,
        permissions=(
            DepartmentalExamAuthorizationService.VIEW_GENERATED_PERMISSION,
            DepartmentalExamAuthorizationService.MANAGE_GENERATION_PERMISSION,
        ),
    )


def _has_automatic_summary_access(courses, permission_map):
    return bool(courses) and all(
        DepartmentalExamAuthorizationService.ANY_AUTOMATIC_PERMISSION
        in permission_map[course.id]
        for course in courses
    )


@portal_required("ADMIN")
@require_GET
def automatic_generation_summary_entry_view(request):
    from .cycle_visibility import selected_cycle_status
    tenant_id = _tenant_id(request)
    DepartmentalExamAuthorizationService.require_enabled(tenant_id=tenant_id)
    courses = list(
        CycleCourse.objects.filter(
            cycle__tenant_id=tenant_id,
            cycle__processing_mode=ExaminationCycle.ProcessingMode.AUTOMATIC_GENERATION,
            cycle__status=selected_cycle_status(request.GET),
            inclusion_status=CycleCourse.InclusionStatus.INCLUDED,
        )
        .select_related("cycle", "cycle__academic_year", "cycle__term")
        .prefetch_related("offering_snapshots")
        .order_by("-cycle__created_at", "-cycle_id", "course__code", "id")
    )
    permission_map = _automatic_summary_permission_map(
        user=request.user,
        courses=courses,
    )
    courses_by_cycle = {}
    for course in courses:
        courses_by_cycle.setdefault(course.cycle_id, []).append(course)
    cycles = tuple(
        cycle_courses[0].cycle
        for cycle_courses in courses_by_cycle.values()
        if _has_automatic_summary_access(cycle_courses, permission_map)
    )
    return render(
        request,
        "departmental_exams/admin/automatic_generation_summary_selector.html",
        {"cycles": cycles},
    )


@portal_required("ADMIN")
@require_http_methods(["GET", "POST"])
def questionnaire_print_release_view(
    request, detail_course_id=None, answer_key_detail_target=None,
    answer_key_bound_form=None, answer_key_detail_status=200,
):
    from .cycle_visibility import selected_cycle_status

    tenant_id = _tenant_id(request)
    request_campus_ids = (getattr(request, "scope", {}) or {}).get("campus_ids")
    current_cycle_status = selected_cycle_status(request.GET)
    revision_queryset = ExamGenerationRevision.objects.order_by("-revision_number")
    print_release_queryset = QuestionnairePrintRelease.objects.select_related(
        "generation_revision", "released_by", "revoked_by"
    ).order_by("-released_at", "-id")
    detail_course_filter_id = detail_course_id
    if answer_key_detail_target is not None:
        detail_course_filter_id = answer_key_detail_target[0]
    if detail_course_id is not None:
        revision_queryset = revision_queryset.prefetch_related(
            Prefetch(
                "automatic_audit_runs",
                queryset=AutomaticGenerationAuditRun.objects.select_related("run_by").order_by(
                    "-run_at", "-id"
                ),
            )
        )
    else:
        print_release_queryset = print_release_queryset.filter(
            status=QuestionnairePrintRelease.Status.ACTIVE,
            active_marker=1,
        )
    course_queryset = (
        CycleCourse.objects.filter(
            cycle__tenant_id=tenant_id,
            inclusion_status=CycleCourse.InclusionStatus.INCLUDED,
            generation_revisions__isnull=False,
        )
        .select_related(
            "cycle",
            "cycle__academic_year",
            "cycle__term",
            "course",
            "course__exam_department",
            "course__exam_department__campus",
            "responsible_department",
            "responsible_department__campus",
            "reviewer",
        )
        .prefetch_related(
            Prefetch(
                "offering_snapshots",
                queryset=CycleCourseOffering.objects.select_related("campus").order_by(
                    "id"
                ),
            ),
            Prefetch(
                "generation_revisions",
                queryset=revision_queryset,
            ),
            Prefetch(
                "questionnaire_print_releases",
                queryset=print_release_queryset,
            ),
            Prefetch(
                "answer_key_releases",
                queryset=AnswerKeyRelease.objects.select_related(
                    "generation_revision",
                    "recipient_course__course",
                    "released_by",
                    "revoked_by",
                    "target_campus",
                ).order_by("-released_at", "-id"),
            ),
        )
        .distinct()
        .order_by(
            "-cycle__academic_year__start_date",
            "cycle__term__name",
            "course__code",
        )
    )
    if detail_course_filter_id is not None:
        course_queryset = course_queryset.filter(pk=detail_course_filter_id)
    courses = list(course_queryset)
    management_map = DepartmentalExamAuthorizationService.automatic_permission_map(
        user=request.user,
        courses=courses,
        permissions=(
            DepartmentalExamAuthorizationService.MANAGE_GENERATION_PERMISSION,
        ),
    )
    print_map = DepartmentalExamAuthorizationService.automatic_permission_map(
        user=request.user,
        courses=courses,
        permissions=(
            DepartmentalExamAuthorizationService.PRINT_GENERATED_PERMISSION,
        ),
    )
    audit_map = DepartmentalExamAuthorizationService.automatic_permission_map(
        user=request.user,
        courses=courses,
        permissions=(
            DepartmentalExamAuthorizationService.AUDIT_GENERATED_PERMISSION,
            DepartmentalExamAuthorizationService.MANAGE_GENERATION_PERMISSION,
        ),
    )
    answer_key_release_map = {
        course.id: DepartmentalExamAuthorizationService.can_release_answer_keys(
            user=request.user,
            cycle_course=course,
        )
        for course in courses
    }
    courses = [
        course
        for course in courses
        if (
            DepartmentalExamAuthorizationService.MANAGE_GENERATION_PERMISSION
            in management_map[course.id]
            or DepartmentalExamAuthorizationService.PRINT_GENERATED_PERMISSION
            in print_map[course.id]
            or DepartmentalExamAuthorizationService.ANY_AUTOMATIC_PERMISSION
            in audit_map[course.id]
            or answer_key_release_map[course.id]
        )
    ]
    if not courses:
        raise PermissionDenied(
            "No generated course examination is available within your output authority."
        )
    # Filter the operational list only; exact-release POST/direct routes keep
    # their existing independent authority and lifecycle checks.
    if request.method == "GET" and detail_course_id is None and answer_key_detail_target is None:
        from .cycle_visibility import filter_cycle_rows
        courses = filter_cycle_rows(courses, request.GET)
    units_by_course_id = {course.id: resolve_examination_unit(course) for course in courses}
    active_print_campuses_by_course_id = {}
    for course in courses:
        unit = units_by_course_id[course.id]
        course.print_release_campuses = QuestionnairePrintReleaseService.participating_campuses(
            unit=unit, active_only=False,
        )
        course.new_release_campuses = tuple(
            campus for campus in course.print_release_campuses if campus.is_active
        )
        active_print_campuses_by_course_id[course.id] = course.new_release_campuses
        if detail_course_id == course.id:
            from apps.tenants.models import Campus
            history_ids = set(QuestionnairePrintRelease.objects.filter(
                cycle_course=course, target_campus_id__isnull=False,
            ).values_list("target_campus_id", flat=True))
            history_ids.update(QuestionnaireLegacyCampusCoverage.objects.filter(
                release__cycle_course=course,
            ).values_list("campus_id", flat=True))
            all_ids = {campus.id for campus in course.print_release_campuses} | history_ids
            course.print_release_campuses = tuple(Campus.objects.filter(
                tenant_id=tenant_id, pk__in=all_ids,
            ).order_by("id"))
        if request_campus_ids is not None:
            course.print_release_campuses = tuple(
                campus for campus in course.print_release_campuses
                if campus.id in request_campus_ids
            )
            course.new_release_campuses = tuple(
                campus for campus in course.new_release_campuses
                if campus.id in request_campus_ids
            )

    course_by_id = {course.id: course for course in courses}
    revision_by_id = {
        revision.id: revision
        for course in courses
        for revision in course.generation_revisions.all()
    }
    equivalency_primary_by_course_id = dict(
        ExamCourseEquivalencyMembership.objects.filter(
            cycle_course_id__in=course_by_id,
            active_marker=1,
            group__is_active=True,
        ).values_list("cycle_course_id", "group__primary_cycle_course_id")
    )
    unit_courses_by_primary_id = {}
    for course in courses:
        primary_course_id = equivalency_primary_by_course_id.get(course.id, course.id)
        unit_courses_by_primary_id.setdefault(primary_course_id, []).append(course)
    now = timezone.now()
    local_now = timezone.localtime(now).replace(second=0, microsecond=0)
    for course in courses:
        course.answer_key_release_history = list(course.answer_key_releases.all())

    if answer_key_detail_target is not None:
        (
            answer_key_course_id,
            answer_key_recipient_id,
            answer_key_campus_id,
        ) = answer_key_detail_target
        course = next(
            (course for course in courses if course.id == answer_key_course_id),
            None,
        )
        if course is None or not answer_key_release_map.get(answer_key_course_id):
            raise PermissionDenied("The requested Answer Key release details are unavailable.")
        request_campus_ids = (getattr(request, "scope", {}) or {}).get("campus_ids")
        if (
            request_campus_ids is not None
            and answer_key_campus_id not in request_campus_ids
        ):
            raise PermissionDenied("The requested Answer Key release details are unavailable.")
        unit = resolve_examination_unit(course)
        if unit.primary.id != course.id:
            raise PermissionDenied("The requested Answer Key release details are unavailable.")
        recipient = next(
            (member for member in unit.members if member.id == answer_key_recipient_id),
            None,
        )
        if recipient is None:
            raise PermissionDenied("The requested Answer Key release details are unavailable.")
        DepartmentalExamAuthorizationService.require_answer_key_target(
            user=request.user,
            cycle_course=course,
            recipient_course=recipient,
            target_campus_id=answer_key_campus_id,
            require_active_campus=False,
        )
        campus = next(
            (
                snapshot.campus
                for snapshot in recipient.offering_snapshots.all()
                if snapshot.campus_id == answer_key_campus_id
            ),
            None,
        )
        if campus is None:
            raise PermissionDenied("The requested Answer Key release details are unavailable.")
        eligible_revisions = [
            revision
            for revision in course.generation_revisions.all()
            if AnswerKeyReleaseService.revision_is_eligible(revision)
        ]
        expected_revision = (
            eligible_revisions[0] if len(eligible_revisions) == 1 else None
        )
        target_history = [
            release
            for release in course.answer_key_release_history
            if (
                release.scope_kind == AnswerKeyRelease.ScopeKind.SCOPED
                and release.recipient_course_id == recipient.id
                and release.target_campus_id == campus.id
            )
        ]
        for release in target_history:
            release.operational_status = _answer_key_effective_status(
                release=release,
                expected_revision=expected_revision,
                campus=campus,
                now=now,
            )
        target_active_release = next(
            (
                release
                for release in target_history
                if (
                    release.status == AnswerKeyRelease.Status.ACTIVE
                    and release.active_marker == 1
                )
            ),
            None,
        )
        can_revoke_target = True
        try:
            DepartmentalExamAuthorizationService.require_answer_key_target(
                user=request.user,
                cycle_course=course,
                recipient_course=recipient,
                target_campus_id=campus.id,
            )
            can_manage_target = expected_revision is not None
        except PermissionDenied:
            can_manage_target = False
        detail_form = answer_key_bound_form
        if detail_form is None and can_manage_target:
            detail_form = AnswerKeyReleaseForm(
                cycle_course=course,
                auto_id=f"id_answer_key_detail_{recipient.id}_{campus.id}_%s",
                initial={
                    "cycle_course_id": course.id,
                    "generation_revision": expected_revision.id,
                    "recipient_course_id": recipient.id,
                    "target_campus_id": campus.id,
                    "available_from": (
                        target_active_release.available_from
                        if target_active_release
                        else local_now
                    ),
                    "available_until": (
                        target_active_release.available_until
                        if target_active_release
                        else local_now + timezone.timedelta(days=1)
                    ),
                },
            )
        answer_key_detail = {
            "course": course,
            "recipient": recipient,
            "campus": campus,
            "expected_revision": expected_revision,
            "history": target_history,
            "active_release": target_active_release,
            "status": _answer_key_effective_status(
                release=target_active_release,
                expected_revision=expected_revision,
                campus=campus,
                now=now,
            ),
            "can_manage_target": can_manage_target,
            "can_revoke_target": can_revoke_target,
            "form": detail_form,
            "failed_post": answer_key_bound_form is not None,
        }
        detail_template = (
            "departmental_exams/admin/_answer_key_release_details.html"
            if request.headers.get("X-Requested-With") == "XMLHttpRequest"
            else "departmental_exams/admin/questionnaire_print_release.html"
        )
        response = render(
            request,
            detail_template,
            {
                "answer_key_detail": answer_key_detail,
                "now": now,
                "answer_key_detail_mode": True,
                "release_center_return_url": _release_center_url(
                    cycle_status=course.cycle.status,
                    section="answer-key-releases",
                    campus_id=campus.id,
                ),
            },
            status=answer_key_detail_status,
        )
        response["Cache-Control"] = "no-store, no-cache, private, max-age=0"
        response["Pragma"] = "no-cache"
        response["Expires"] = "0"
        return response

    try:
        target_campus_id = int(
            request.POST.get("target_campus_id", "") if request.method == "POST"
            else request.GET.get("target_campus_id", "")
        )
    except (TypeError, ValueError):
        target_campus_id = None
    request_campus_ids = (getattr(request, "scope", {}) or {}).get("campus_ids")
    if detail_course_id is not None and target_campus_id not in (None, 0):
        detail_course = course_by_id.get(detail_course_id)
        if (detail_course is None
                or (request_campus_ids is not None
                    and target_campus_id not in request_campus_ids)
                or target_campus_id not in {
                    campus.id for campus in detail_course.print_release_campuses
                }):
            raise PermissionDenied("The requested Questionnaire campus details are unavailable.")
    questionnaire_campuses = {}
    for course in courses:
        if (equivalency_primary_by_course_id.get(course.id, course.id) != course.id
                or DepartmentalExamAuthorizationService.MANAGE_GENERATION_PERMISSION
                not in management_map[course.id]):
            continue
        for campus in active_print_campuses_by_course_id[course.id]:
            if request_campus_ids is None or campus.id in request_campus_ids:
                questionnaire_campuses[campus.id] = campus
    questionnaire_campus_options = tuple(sorted(
        questionnaire_campuses.values(), key=lambda campus: (campus.name, campus.id),
    ))
    can_bulk_release = any(
        DepartmentalExamAuthorizationService.MANAGE_GENERATION_PERMISSION
        in management_map[course.id]
        for course in courses
    )
    bulk_selection_rows = []
    for course in courses:
        if equivalency_primary_by_course_id.get(course.id, course.id) != course.id:
            continue
        if (
            DepartmentalExamAuthorizationService.MANAGE_GENERATION_PERMISSION
            not in management_map[course.id]
        ):
            continue
        participating_ids = {
            campus.id for campus in active_print_campuses_by_course_id[course.id]
        }
        if (target_campus_id is None or not participating_ids
                or (target_campus_id != 0 and target_campus_id not in participating_ids)
                or (request_campus_ids is not None and
                    not ({target_campus_id} if target_campus_id else participating_ids).issubset(request_campus_ids))):
            continue
        for revision in course.generation_revisions.all():
            if not (
                revision.current_marker == 1
                and revision.status == ExamGenerationRevision.Status.GENERATED
            ):
                continue
            value = f"{course.id}:{revision.id}"
            bulk_selection_rows.append(
                {
                    "value": value,
                    "course": course,
                    "revision": revision,
                }
            )
    bulk_selection_by_course_id = {
        row["course"].id: row for row in bulk_selection_rows
    }
    bulk_selection_choices = tuple(
        (
            row["value"],
            f"{row['course'].course.code} R{row['revision'].revision_number}",
        )
        for row in bulk_selection_rows
    )
    can_bulk_answer_key_release = any(
        answer_key_release_map[course.id]
        and equivalency_primary_by_course_id.get(course.id, course.id) == course.id
        for course in courses
    )
    bulk_answer_key_rows = []
    bulk_answer_key_departments = {}
    bulk_answer_key_campuses = {}
    eligible_answer_key_revisions_by_course_id = {}
    # The course-level release check above authorized the whole unit. Batch
    # its recipient campus evidence and check each distinct campus grant once.
    answer_key_member_ids = {
        course.id: set(units_by_course_id[course.id].member_ids)
        for course in courses if answer_key_release_map[course.id]
        and units_by_course_id[course.id].primary.id == course.id
    }
    valid_answer_key_targets = set(
        DepartmentalExamAuthorizationService.answer_key_target_offerings(
            CycleCourseOffering.objects.filter(
                cycle_course_id__in={pk for ids in answer_key_member_ids.values() for pk in ids},
                cycle_course__inclusion_status=CycleCourse.InclusionStatus.INCLUDED,
            ),
            require_active_campus=False,
        ).values_list("cycle_course_id", "campus_id")
    )
    answer_key_campus_permissions = {}

    def allows_answer_key_target(course_id, recipient_id, campus):
        if (
            recipient_id not in answer_key_member_ids.get(course_id, ())
            or (recipient_id, campus.id) not in valid_answer_key_targets
            or (request_campus_ids is not None and campus.id not in request_campus_ids)
        ):
            return False
        if campus.id not in answer_key_campus_permissions:
            answer_key_campus_permissions[campus.id] = (
                DepartmentalExamAuthorizationService.has_answer_key_campus_permission(
                    user=request.user, tenant_id=tenant_id, campus_id=campus.id,
                )
            )
        return answer_key_campus_permissions[campus.id]

    for course in courses:
        if course.id not in answer_key_member_ids:
            continue
        unit = units_by_course_id[course.id]
        eligible_revisions = [
            revision for revision in course.generation_revisions.all()
            if AnswerKeyReleaseService.revision_is_eligible(revision)
        ]
        eligible_answer_key_revisions_by_course_id[course.id] = eligible_revisions
        for recipient in unit.members:
            snapshots = (
                course.offering_snapshots.all() if recipient.id == course.id
                else recipient.offering_snapshots.select_related("campus").all()
            )
            recipient_campuses = {
                snapshot.campus_id: snapshot.campus
                for snapshot in snapshots
                if snapshot.campus.is_active
            }
            allowed_campuses = {
                campus.id: campus for campus in recipient_campuses.values()
                if allows_answer_key_target(course.id, recipient.id, campus)
            }
            if target_campus_id == 0 and recipient_campuses and len(eligible_revisions) == 1:
                if recipient_campuses.keys() == allowed_campuses.keys():
                    revision = eligible_revisions[0]
                    department = recipient.responsible_department or recipient.course.exam_department
                    if department:
                        bulk_answer_key_departments[department.id] = department
                    bulk_answer_key_rows.append({
                        "value": f"{course.id}:{revision.id}:{recipient.id}:0",
                        "course": course, "recipient": recipient,
                        "campus": SimpleNamespace(id=0, name="All Campuses", code="ALL"),
                        "detail_campus": next(iter(recipient_campuses.values())),
                        "revision": revision, "history": (),
                        "finalized_at": revision.locked_at or revision.generated_at,
                        "active_release": None, "target_active_release": None,
                        "displayed_release": None,
                        "search_text": f"{recipient.course.code} {recipient.course.title}",
                        "departments": (department,) if department else (),
                        "campuses": tuple(recipient_campuses.values()),
                        "release_status": "Review all campus states",
                        "filter_release_status": "Review all campus states",
                    })
            for campus in allowed_campuses.values():
                bulk_answer_key_campuses[campus.id] = campus
                if campus.id != target_campus_id or len(eligible_revisions) != 1:
                    continue
                revision = eligible_revisions[0]
                value = f"{course.id}:{revision.id}:{recipient.id}:{campus.id}"
                history = [
                    release for release in course.answer_key_release_history
                    if release.scope_kind == AnswerKeyRelease.ScopeKind.SCOPED
                    and release.recipient_course_id == recipient.id
                    and release.target_campus_id == campus.id
                ]
                current_release = next((r for r in history if r.generation_revision_id == revision.id), None)
                active = next((r for r in history if r.status == AnswerKeyRelease.Status.ACTIVE and r.active_marker == 1), None)
                for release in history:
                    release.operational_status = AnswerKeyReleaseService.operational_status(
                        release=release, expected_revision=revision, now=now,
                    )
                release_status = AnswerKeyReleaseService.operational_status(
                    release=current_release, expected_revision=revision, now=now,
                )
                department = recipient.responsible_department or recipient.course.exam_department
                if department:
                    bulk_answer_key_departments[department.id] = department
                bulk_answer_key_rows.append({
                    "value": value, "course": course, "recipient": recipient,
                    "campus": campus, "detail_campus": campus,
                    "revision": revision, "history": history,
                    "finalized_at": revision.locked_at or revision.generated_at,
                    "active_release": active if active and active.generation_revision_id == revision.id else None,
                    "target_active_release": active, "displayed_release": current_release,
                    "search_text": f"{recipient.course.code} {recipient.course.title}",
                    "departments": (department,) if department else (), "campuses": (campus,),
                    "release_status": release_status,
                    "filter_release_status": ("Superseded / No Longer Faculty Accessible"
                        if active and active.generation_revision_id != revision.id else release_status),
                })
    bulk_answer_key_department_options = tuple(sorted(bulk_answer_key_departments.values(), key=lambda d: (d.code, d.id)))
    bulk_answer_key_campus_options = tuple(sorted(bulk_answer_key_campuses.values(), key=lambda c: (c.name, c.id)))
    bulk_answer_key_choices = tuple(
        (
            row["value"],
            f"{row['campus'].name} / {row['recipient'].course.code} / {row['course'].course.code} R{row['revision'].revision_number}",
        )
        for row in bulk_answer_key_rows
    )
    bound_course_id = None
    bound_form = None
    bound_answer_key_course_id = None
    bound_answer_key_form = None
    status = 200
    bulk_form = BulkQuestionnairePrintReleaseForm(
        selection_choices=bulk_selection_choices,
        initial={
            "target_campus_id": target_campus_id,
            "print_from": local_now,
            "print_until": local_now + timezone.timedelta(days=1),
        },
    )
    bulk_answer_key_form = BulkAnswerKeyReleaseForm(
        selection_choices=bulk_answer_key_choices,
        initial={
            "target_campus_id": target_campus_id,
            "available_from": local_now,
            "available_until": local_now + timezone.timedelta(days=1),
        },
    )
    action = request.POST.get("action") if request.method == "POST" else ""
    answer_key_actions = {
        "bulk_answer_key_release",
        "answer_key_release",
        "answer_key_revoke",
    }
    release_section = (
        "answer-key-releases"
        if action in answer_key_actions
        or request.GET.get("section") == "answer-key-releases"
        else "questionnaire-releases"
    )
    ajax_error_message = ""
    if request.method == "POST":
        if request.POST.get("review") == "1" and action in {"bulk_release", "bulk_answer_key_release"}:
            review_form = (
                BulkQuestionnairePrintReleaseForm(request.POST, selection_choices=bulk_selection_choices)
                if action == "bulk_release"
                else BulkAnswerKeyReleaseForm(request.POST, selection_choices=bulk_answer_key_choices)
            )
            if review_form.is_valid():
                review_section = (
                    "questionnaire-releases" if action == "bulk_release"
                    else "answer-key-releases"
                )
                review_url = _release_center_url(
                    cycle_status=current_cycle_status,
                    section=review_section,
                    campus_id=review_form.cleaned_data.get("target_campus_id"),
                )
                kind = "questionnaire" if action == "bulk_release" else "answer_key"
                try:
                    review_token, payload = make_review(
                        kind=kind, bases=review_form.cleaned_data["selections"],
                        campus_id=review_form.cleaned_data["target_campus_id"],
                        tenant_id=tenant_id, actor=request.user, request=request,
                        window_from=review_form.cleaned_data[
                            "print_from" if kind == "questionnaire" else "available_from"
                        ],
                        window_until=review_form.cleaned_data[
                            "print_until" if kind == "questionnaire" else "available_until"
                        ],
                        attestation=review_form.cleaned_data.get("sessions_concluded", False),
                    )
                except (ValidationError, PermissionDenied) as exc:
                    review_form.add_error(None, exc)
                else:
                    from apps.tenants.models import Campus
                    campus_names = dict(Campus.objects.filter(
                        pk__in=[row[-1] for row in payload["targets"]],
                    ).values_list("id", "name"))
                    course_codes = dict(CycleCourse.objects.filter(
                        pk__in={row[0] for row in payload["targets"]}
                        | {row[2] for row in payload["targets"] if kind == "answer_key"}
                    ).values_list("id", "course__code"))
                    review_rows = []
                    model = (QuestionnairePrintRelease if kind == "questionnaire"
                             else AnswerKeyRelease)
                    for row, state in zip(payload["targets"], payload["states"]):
                        current = model.objects.filter(pk=state["active_id"]).first() if state["active_id"] else None
                        legacy = None
                        if (kind == "questionnaire" and not current
                                and state.get("coverage_id") and not state.get("coverage_retired")):
                            legacy = QuestionnaireLegacyCampusCoverage.objects.select_related(
                                "release__generation_revision",
                            ).filter(pk=state["coverage_id"]).first()
                        existing = (
                            f"Active R{current.generation_revision.revision_number}, "
                            f"{timezone.localtime(current.print_from if kind == 'questionnaire' else current.available_from):%b %d %Y %I:%M %p} to "
                            f"{timezone.localtime(current.print_until if kind == 'questionnaire' else current.available_until):%b %d %Y %I:%M %p}"
                            if current else (
                                f"Legacy coverage R{legacy.release.generation_revision.revision_number}, "
                                f"{timezone.localtime(legacy.release.print_from):%b %d %Y %I:%M %p} to "
                                f"{timezone.localtime(legacy.release.print_until):%b %d %Y %I:%M %p}"
                                if legacy else "Not currently released"
                            )
                        )
                        identity = (f"{course_codes[row[0]]} / {campus_names[row[-1]]}"
                                    if kind == "questionnaire" else
                                    f"{course_codes[row[0]]} / recipient {course_codes[row[2]]} / {campus_names[row[-1]]}")
                        revision = ExamGenerationRevision.objects.get(pk=row[1])
                        review_rows.append((str(row), f"{identity} / R{revision.revision_number} / {existing}"))
                    return render(request, "departmental_exams/admin/_release_selection_review.html", {
                        "review_section": "Questionnaire" if kind == "questionnaire" else "Answer Key",
                        "review_post_url": review_url,
                        "release_center_return_url": _release_center_url(
                            cycle_status=current_cycle_status, section=review_section,
                            campus_id=payload["campus_id"], from_review=True,
                        ),
                        "final_action": action,
                        "review_token": review_token,
                        "review_campus_id": payload["campus_id"],
                        "review_rows": tuple(review_rows),
                        "review_from": review_form.cleaned_data[
                            "print_from" if kind == "questionnaire" else "available_from"],
                        "review_until": review_form.cleaned_data[
                            "print_until" if kind == "questionnaire" else "available_until"],
                        "review_all_campuses": review_form.cleaned_data["target_campus_id"] == 0,
                    })
            review_campus_id = review_form.cleaned_data.get("target_campus_id")
            if review_campus_id != 0 and review_campus_id not in bulk_answer_key_campuses:
                review_campus_id = None
            return render(
                request,
                "departmental_exams/admin/_release_selection_review.html",
                {
                    "review_section": "Questionnaire" if action == "bulk_release" else "Answer Key",
                    "review_error": review_form.errors,
                    "release_center_return_url": _release_center_url(
                        cycle_status=current_cycle_status,
                        section=("questionnaire-releases" if action == "bulk_release" else "answer-key-releases"),
                        campus_id=review_campus_id,
                        from_review=True,
                    ),
                },
                status=400,
            )
        if action in {"bulk_release", "bulk_answer_key_release"}:
            if not request.POST.get("review_token"):
                return render(request, "departmental_exams/admin/_release_selection_review.html", {
                    "review_section": "Questionnaire" if action == "bulk_release" else "Answer Key",
                    "review_error": "Review the exact campus targets before confirming release.",
                    "release_center_return_url": _release_center_url(
                        cycle_status=current_cycle_status,
                        section=("questionnaire-releases" if action == "bulk_release" else "answer-key-releases"),
                        campus_id=target_campus_id,
                        from_review=True,
                    ),
                }, status=400)
            try:
                releases = confirm_review(
                    token=request.POST["review_token"],
                    expected_kind="questionnaire" if action == "bulk_release" else "answer_key",
                    tenant_id=tenant_id, actor=request.user, request=request,
                )
            except (ValidationError, PermissionDenied) as exc:
                return render(request, "departmental_exams/admin/_release_selection_review.html", {
                    "review_section": "Questionnaire" if action == "bulk_release" else "Answer Key",
                    "review_error": " ".join(getattr(exc, "messages", (str(exc),))),
                    "release_center_return_url": _release_center_url(
                        cycle_status=current_cycle_status,
                        section=("questionnaire-releases" if action == "bulk_release" else "answer-key-releases"),
                        campus_id=target_campus_id,
                        from_review=True,
                    ),
                }, status=400)
            return _release_action_success(
                request,
                message=f"Processed {len(releases)} exact campus releases with the reviewed common window.",
                section="questionnaire-releases" if action == "bulk_release" else "answer-key-releases",
                affected_course_ids=(release.cycle_course_id for release in releases),
            )
        if action == "revoke":
            try:
                release = QuestionnairePrintReleaseService.revoke(
                    release_id=int(request.POST.get("release_id") or 0),
                    target_campus_id=request.POST.get("target_campus_id"),
                    tenant_id=tenant_id,
                    actor=request.user,
                    request=request,
                )
            except (ValueError, ValidationError) as exc:
                ajax_error_message = " ".join(
                    getattr(exc, "messages", (str(exc),))
                )
                if not _is_ajax_request(request):
                    messages.error(request, ajax_error_message)
                status = 400
            else:
                return _release_action_success(
                    request,
                    message="Questionnaire access revoked for the selected campus.",
                    section="questionnaire-releases",
                    affected_course_ids=(release.cycle_course_id,),
                )
        elif action == "run_audit":
            try:
                revision_id = int(request.POST.get("revision_id") or 0)
            except (TypeError, ValueError):
                revision_id = 0
            if revision_id not in revision_by_id:
                raise PermissionDenied(
                    "The selected revision is outside your automatic-audit authority."
                )
            audit_run = AutomaticGenerationAuditService.run(
                revision_id=revision_id,
                tenant_id=tenant_id,
                actor=request.user,
                request=request,
            )
            messages.success(
                request,
                f"Automatic audit completed with status {audit_run.status}.",
            )
            return redirect(
                "departmental_exams:automatic_generation_audit_result",
                revision_id=revision_id,
                audit_run_id=audit_run.id,
            )
        elif action == "release":
            try:
                bound_course_id = int(request.POST.get("cycle_course_id") or 0)
            except (TypeError, ValueError):
                bound_course_id = 0
            course = course_by_id.get(bound_course_id)
            if course is None:
                raise PermissionDenied(
                    "The selected course examination is outside your management authority."
                )
            bound_form = QuestionnairePrintReleaseForm(
                request.POST,
                cycle_course=course,
                campus_choices=(
                    (campus.id, f"{campus.code} / {campus.name}")
                    for campus in course.new_release_campuses
                    if campus.is_active and (
                        request_campus_ids is None or campus.id in request_campus_ids
                    )
                ),
                auto_id=f"id_course_{course.id}_%s",
            )
            if bound_form.is_valid():
                if request.POST.get("review") != "1":
                    bound_form.add_error(None, "Review this exact campus target before release.")
                    status = 400
                else:
                    try:
                        token, payload = make_review(
                            kind="questionnaire",
                            bases=((course.id, bound_form.cleaned_data["generation_revision"].id),),
                            campus_id=bound_form.cleaned_data["target_campus_id"],
                            tenant_id=tenant_id, actor=request.user, request=request,
                            window_from=bound_form.cleaned_data["print_from"],
                            window_until=bound_form.cleaned_data["print_until"],
                        )
                    except (ValidationError, PermissionDenied) as exc:
                        bound_form.add_error(None, exc)
                        status = 400
                    else:
                        target = payload["targets"][0]
                        existing = payload["states"][0]
                        campus = next(c for c in course.print_release_campuses if c.id == target[2])
                        current = QuestionnairePrintRelease.objects.filter(
                            pk=existing["active_id"] or (
                                existing["coverage_id"] and not existing["coverage_retired"] and
                                QuestionnaireLegacyCampusCoverage.objects.filter(
                                    pk=existing["coverage_id"],
                                ).values_list("release_id", flat=True).first()
                            ),
                        ).first()
                        existing_text = (
                            f"Active R{current.generation_revision.revision_number}, "
                            f"{timezone.localtime(current.print_from):%b %d %Y %I:%M %p} to "
                            f"{timezone.localtime(current.print_until):%b %d %Y %I:%M %p}"
                            if current else "Not currently released"
                        )
                        return render(request, "departmental_exams/admin/_release_selection_review.html", {
                            "review_section": "Questionnaire",
                            "review_post_url": _release_center_url(
                                cycle_status=current_cycle_status,
                                section="questionnaire-releases", campus_id=campus.id,
                            ),
                            "release_center_return_url": _release_center_url(
                                cycle_status=current_cycle_status,
                                section="questionnaire-releases", campus_id=campus.id,
                            ),
                            "final_action": "bulk_release", "review_token": token,
                            "review_campus_id": campus.id,
                            "review_rows": ((str(target),
                                f"{course.course.code} / {campus.name} / R{bound_form.cleaned_data['generation_revision'].revision_number} / "
                                f"{existing_text}"),),
                            "review_from": bound_form.cleaned_data["print_from"],
                            "review_until": bound_form.cleaned_data["print_until"],
                        })
            else:
                status = 400
        elif action == "answer_key_release":
            try:
                bound_answer_key_course_id = int(
                    request.POST.get("cycle_course_id") or 0
                )
            except (TypeError, ValueError):
                bound_answer_key_course_id = 0
            course = course_by_id.get(bound_answer_key_course_id)
            if course is None or not answer_key_release_map.get(course.id):
                raise PermissionDenied(
                    "The selected course examination is outside your Answer Key release authority."
                )
            bound_answer_key_form = AnswerKeyReleaseForm(
                request.POST,
                cycle_course=course,
                auto_id=f"id_answer_key_course_{course.id}_%s",
            )
            if bound_answer_key_form.is_valid():
                try:
                    AnswerKeyReleaseService.release(
                        cycle_course_id=course.id,
                        target_campus_id=bound_answer_key_form.cleaned_data["target_campus_id"],
                        recipient_course_id=bound_answer_key_form.cleaned_data["recipient_course_id"],
                        revision_id=bound_answer_key_form.cleaned_data[
                            "generation_revision"
                        ].id,
                        tenant_id=tenant_id,
                        actor=request.user,
                        available_from=bound_answer_key_form.cleaned_data[
                            "available_from"
                        ],
                        available_until=bound_answer_key_form.cleaned_data[
                            "available_until"
                        ],
                        attestation_confirmed=bound_answer_key_form.cleaned_data[
                            "sessions_concluded"
                        ],
                        request=request,
                    )
                except ValidationError as exc:
                    if hasattr(exc, "message_dict"):
                        for field, errors in exc.message_dict.items():
                            target = (
                                field
                                if field in bound_answer_key_form.fields
                                else None
                            )
                            for error in errors:
                                bound_answer_key_form.add_error(target, error)
                    else:
                        bound_answer_key_form.add_error(None, exc)
                    status = 400
                else:
                    return _release_action_success(
                        request,
                        message="Exact Answer Key revision released to currently assigned faculty.",
                        section="answer-key-releases",
                        affected_course_ids=(course.id,),
                    )
            else:
                status = 400
            if status >= 400 and not _is_ajax_request(request):
                try:
                    recipient_id = int(request.POST.get("recipient_course_id"))
                    campus_id = int(request.POST.get("target_campus_id"))
                except (TypeError, ValueError):
                    raise PermissionDenied("The selected Answer Key target is unavailable.")
                request_campus_ids = (getattr(request, "scope", {}) or {}).get("campus_ids")
                if request_campus_ids is not None and campus_id not in request_campus_ids:
                    raise PermissionDenied("The selected Answer Key target is unavailable.")
                unit = resolve_examination_unit(course)
                recipient = next(
                    (member for member in unit.members if member.id == recipient_id), None
                )
                if unit.primary.id != course.id or recipient is None:
                    raise PermissionDenied("The selected Answer Key target is unavailable.")
                DepartmentalExamAuthorizationService.require_answer_key_target(
                    user=request.user, cycle_course=course,
                    recipient_course=recipient, target_campus_id=campus_id,
                )
                return questionnaire_print_release_view(
                    request,
                    answer_key_detail_target=(course.id, recipient_id, campus_id),
                    answer_key_bound_form=bound_answer_key_form,
                    answer_key_detail_status=status,
                )
        elif action == "answer_key_revoke":
            try:
                release = AnswerKeyReleaseService.revoke(
                    release_id=int(request.POST.get("release_id") or 0),
                    tenant_id=tenant_id,
                    actor=request.user,
                    request=request,
                )
            except (ValueError, ValidationError) as exc:
                ajax_error_message = " ".join(
                    getattr(exc, "messages", (str(exc),))
                )
                if not _is_ajax_request(request):
                    messages.error(request, ajax_error_message)
                status = 400
            else:
                return _release_action_success(
                    request,
                    message="Faculty Answer Key release revoked.",
                    section="answer-key-releases",
                    affected_course_ids=(release.cycle_course_id,),
                )
        else:
            raise Http404("Unknown questionnaire print release action.")

    for course in courses:
        course.can_manage_release = (
            DepartmentalExamAuthorizationService.MANAGE_GENERATION_PERMISSION
            in management_map[course.id]
        )
        course.can_manage_answer_key_release = answer_key_release_map[course.id]
        course.can_print_questionnaire = bool(
            course.can_manage_release
            or DepartmentalExamAuthorizationService.PRINT_GENERATED_PERMISSION
            in print_map[course.id]
        )
        course.can_run_automatic_audit = bool(
            DepartmentalExamAuthorizationService.ANY_AUTOMATIC_PERMISSION
            in audit_map[course.id]
        )
        course.available_revisions = list(course.generation_revisions.all())
        for revision in course.available_revisions:
            revision.can_admin_print = bool(
                course.can_manage_release
                or (
                    DepartmentalExamAuthorizationService.PRINT_GENERATED_PERMISSION
                    in print_map[course.id]
                    and revision.current_marker == 1
                    and revision.status == ExamGenerationRevision.Status.GENERATED
                )
            )
            revision.can_run_automatic_audit = course.can_run_automatic_audit
            revision.audit_history = (
                list(revision.automatic_audit_runs.all())
                if detail_course_id is not None
                else []
            )
            revision.latest_automatic_audit = (
                revision.audit_history[0] if revision.audit_history else None
            )
        course.release_history = [
            release for release in course.questionnaire_print_releases.all()
            if request_campus_ids is None
            or (release.scope_kind == QuestionnairePrintRelease.ScopeKind.SCOPED
                and release.target_campus_id in request_campus_ids)
            or (release.scope_kind == QuestionnairePrintRelease.ScopeKind.LEGACY_COURSE_WIDE
                and bool(set(release.legacy_campus_coverage.values_list(
                    "campus_id", flat=True,
                )).intersection(request_campus_ids)))
        ]
        for release in course.release_history:
            if release.scope_kind == QuestionnairePrintRelease.ScopeKind.LEGACY_COURSE_WIDE:
                release.visible_legacy_coverage = [
                    coverage for coverage in release.legacy_campus_coverage.select_related(
                        "campus", "retired_by",
                    ).all()
                    if request_campus_ids is None or coverage.campus_id in request_campus_ids
                ]
                if release.status == QuestionnairePrintRelease.Status.REVOKED:
                    release.visible_status_label = "Revoked legacy record"
                elif not release.visible_legacy_coverage:
                    release.visible_status_label = "No visible campus coverage"
                elif all(coverage.retired_at for coverage in release.visible_legacy_coverage):
                    release.visible_status_label = "Coverage retired for visible campuses"
                elif any(coverage.retired_at for coverage in release.visible_legacy_coverage):
                    release.visible_status_label = "Mixed visible campus coverage"
                else:
                    release.visible_status_label = "Coverage retained for visible campuses"
        course.selected_print_campus = next((
            campus for campus in course.print_release_campuses
            if campus.id == target_campus_id and (
                request_campus_ids is None or campus.id in request_campus_ids
            )
        ), None)
        course.campus_release_rows = []
        for campus in course.print_release_campuses:
            if request_campus_ids is not None and campus.id not in request_campus_ids:
                continue
            scoped_history = [release for release in course.release_history
                              if release.scope_kind == QuestionnairePrintRelease.ScopeKind.SCOPED
                              and release.target_campus_id == campus.id]
            scoped_active = next((release for release in scoped_history
                                  if release.status == QuestionnairePrintRelease.Status.ACTIVE
                                  and release.active_marker == 1), None)
            legacy = next((release for release in course.release_history
                           if release.scope_kind == QuestionnairePrintRelease.ScopeKind.LEGACY_COURSE_WIDE
                           and release.status == QuestionnairePrintRelease.Status.ACTIVE
                           and release.active_marker == 1 and not scoped_history
                           and release.legacy_campus_coverage.filter(
                               campus_id=campus.id, retired_at__isnull=True,
                           ).exists()), None)
            active_release = scoped_active or legacy
            status_label = (
                "Campus inactive" if not campus.is_active else
                "Not released" if active_release is None else
                "Scheduled" if now < active_release.print_from else
                "Window ended" if now > active_release.print_until else
                "Printable now"
            )
            course.campus_release_rows.append({
                "campus": campus, "active": active_release,
                "history": scoped_history, "status": status_label,
                "legacy": legacy is not None,
            })
        selected_row = next((row for row in course.campus_release_rows
                             if row["campus"].id == target_campus_id), None)
        course.active_print_release = selected_row["active"] if selected_row else None
        active = course.active_print_release
        course.print_window_status = (
            selected_row["status"] if selected_row else
            "Review per campus" if target_campus_id == 0 else "Select a campus"
        )
        course.newer_revision_exists = bool(
            active
            and any(
                revision.revision_number
                > active.generation_revision.revision_number
                for revision in course.available_revisions
            )
        )
        course.bulk_selection = bulk_selection_by_course_id.get(course.id)
        course.filter_search_text = f"{course.course.code} {course.course.title}"
        department = course.responsible_department or course.course.exam_department
        course.filter_department_id = department.id if department else ""
        course.filter_release_status = course.print_window_status
        for release in course.answer_key_release_history:
            eligible = [r for r in course.available_revisions if AnswerKeyReleaseService.revision_is_eligible(r)]
            release.operational_status = AnswerKeyReleaseService.operational_status(
                release=release, expected_revision=eligible[0] if len(eligible) == 1 else None, now=now,
            )
        if not course.can_manage_release or (
            detail_course_id is None and request.method == "GET"
        ):
            course.release_form = None
        elif bound_form is not None and course.id == bound_course_id:
            course.release_form = bound_form
        else:
            course.release_form = QuestionnairePrintReleaseForm(
                cycle_course=course,
                campus_choices=((campus.id, f"{campus.code} / {campus.name}")
                    for campus in course.new_release_campuses
                    if campus.is_active and (
                        request_campus_ids is None or campus.id in request_campus_ids
                    )),
                auto_id=f"id_course_{course.id}_%s",
                initial={
                    "cycle_course_id": course.id,
                    "target_campus_id": (
                        target_campus_id if course.selected_print_campus
                        and course.selected_print_campus.is_active else None
                    ),
                    "generation_revision": (
                        course.available_revisions[0]
                        if course.available_revisions
                        else None
                    ),
                    "print_from": active.print_from if active else local_now,
                    "print_until": (
                        active.print_until
                        if active
                        else local_now + timezone.timedelta(days=1)
                    ),
                },
            )
    scoped_answer_key_history = []
    historical_answer_key_campuses = {}
    for course in courses:
        if not answer_key_release_map[course.id]:
            continue
        history_eligible_revisions = eligible_answer_key_revisions_by_course_id.get(
            course.id, ()
        )
        history_expected_revision = (
            history_eligible_revisions[0] if len(history_eligible_revisions) == 1 else None
        )
        for release in course.answer_key_release_history:
            if release.scope_kind != AnswerKeyRelease.ScopeKind.SCOPED:
                continue
            if not allows_answer_key_target(course.id, release.recipient_course_id, release.target_campus):
                continue
            historical_answer_key_campuses[release.target_campus_id] = release.target_campus
            if release.target_campus_id == target_campus_id:
                release.operational_status = _answer_key_effective_status(
                    release=release,
                    expected_revision=history_expected_revision,
                    campus=release.target_campus,
                    now=now,
                )
                scoped_answer_key_history.append(release)
    historical_answer_key_campus_options = tuple(sorted(
        historical_answer_key_campuses.values(), key=lambda campus: (campus.name, campus.id)
    ))
    if request.method == "POST" and _is_ajax_request(request) and status >= 400:
        action_form = {
            "bulk_release": bulk_form,
            "release": bound_form,
            "bulk_answer_key_release": bulk_answer_key_form,
            "answer_key_release": bound_answer_key_form,
        }.get(action)
        errors = _release_form_errors(action_form)
        if ajax_error_message:
            errors.append(ajax_error_message)
        return JsonResponse(
            {
                "success": False,
                "message": errors[0] if errors else "The release action could not be completed.",
                "errors": errors,
                "section": release_section,
                "affected_course_ids": [],
            },
            status=status,
        )

    if detail_course_id is not None:
        if len(courses) != 1:
            raise PermissionDenied("The requested questionnaire release details are unavailable.")
        detail_template = (
            "departmental_exams/admin/_questionnaire_release_details.html"
            if request.headers.get("X-Requested-With") == "XMLHttpRequest"
            else "departmental_exams/admin/questionnaire_print_release.html"
        )
        response = render(
            request,
            detail_template,
            {
                "course": courses[0], "now": now, "detail_mode": True,
                "release_center_return_url": _release_center_url(
                    cycle_status=courses[0].cycle.status,
                    section="questionnaire-releases",
                    campus_id=target_campus_id,
                ),
            },
        )
        response["Cache-Control"] = "no-store, no-cache, private, max-age=0"
        return response

    return render(
        request,
        "departmental_exams/admin/questionnaire_print_release.html",
        {
            "courses": courses,
            "now": now,
            "bulk_form": bulk_form,
            "can_bulk_release": can_bulk_release,
            "bulk_selection_rows": bulk_selection_rows,
            "bulk_selection_row_count": len(bulk_selection_rows),
            "bulk_selected_values": set(bulk_form["selections"].value() or ()),
            "current_cycle_status": current_cycle_status,
            "questionnaire_action_url": _release_center_url(
                cycle_status=current_cycle_status,
                section="questionnaire-releases",
                campus_id=target_campus_id,
            ),
            "answer_key_action_url": _release_center_url(
                cycle_status=current_cycle_status,
                section="answer-key-releases",
                campus_id=target_campus_id,
            ),
            "target_campus_id": target_campus_id,
            "questionnaire_campus_options": questionnaire_campus_options,
            "scoped_answer_key_history": scoped_answer_key_history,
            "historical_answer_key_campus_options": historical_answer_key_campus_options,
            "selected_historical_only_campus": (
                target_campus_id in historical_answer_key_campuses
                and target_campus_id not in bulk_answer_key_campuses
            ),
            "bulk_answer_key_form": bulk_answer_key_form,
            "answer_key_release": bound_answer_key_form,
            "can_bulk_answer_key_release": can_bulk_answer_key_release,
            "bulk_answer_key_rows": bulk_answer_key_rows,
            "bulk_answer_key_row_count": len(bulk_answer_key_rows),
            "bulk_answer_key_department_options": (
                bulk_answer_key_department_options
            ),
            "bulk_answer_key_campus_options": bulk_answer_key_campus_options,
            "bulk_answer_key_selected_values": set(
                bulk_answer_key_form["selections"].value() or ()
            ),
            "initial_release_section": release_section,
            "questionnaire_department_options": tuple(
                sorted(
                    {
                        department.id: department
                        for course in courses
                        if (
                            department := course.responsible_department
                            or course.course.exam_department
                        )
                    }.values(),
                    key=lambda department: (department.code, department.id),
                )
            ),
        },
        status=status,
    )


@portal_required("ADMIN")
@require_GET
def questionnaire_print_release_details_view(request, cycle_course_id):
    return questionnaire_print_release_view(request, detail_course_id=cycle_course_id)


@portal_required("ADMIN")
@require_GET
def answer_key_release_details_view(
    request, cycle_course_id, recipient_course_id, campus_id
):
    return questionnaire_print_release_view(
        request,
        answer_key_detail_target=(cycle_course_id, recipient_course_id, campus_id),
    )


@portal_required("ADMIN")
@require_GET
def answer_key_viewers_view(request, release_id):
    release, viewer_rows = AnswerKeyViewerReportService.report(
        release_id=release_id,
        tenant_id=_tenant_id(request),
        actor=request.user,
        request=request,
    )
    response = render(
        request,
        "departmental_exams/admin/answer_key_viewers.html",
        {
            "release": release,
            "viewer_rows": viewer_rows,
        },
    )
    response["Cache-Control"] = "no-store, no-cache, private, max-age=0"
    response["Pragma"] = "no-cache"
    response["Expires"] = "0"
    return response


@portal_required("ADMIN")
@require_http_methods(["GET", "POST"])
def automatic_contribution_reopen_view(request, cycle_course_id):
    tenant_id = _tenant_id(request)
    course = _course(tenant_id, cycle_course_id)
    DepartmentalExamAuthorizationService.require_generation_management(
        user=request.user,
        cycle_course=course,
    )
    configuration = getattr(course, "configuration", None)
    if configuration is None:
        raise Http404("Course configuration does not exist.")
    unit = resolve_examination_unit(course)
    submitted = list(FacultyContribution.objects.filter(
        cycle_course_id__in=unit.member_ids, active_marker=1,
        status=FacultyContribution.Status.SUBMITTED,
    ).select_related("faculty_user", "cycle_course__course").order_by(
        "cycle_course__course__code", "faculty_user__last_name", "id"))
    state_token = AutomaticContributionReopenService.state_token(course)
    form = AutomaticContributionReopenForm(
        request.POST or None,
        contribution_choices=[
            (str(row.id), f"{row.cycle_course.course.code} · {row.faculty_user.full_name or row.faculty_user.username}")
            for row in submitted
        ],
        initial={"expected_revision": configuration.revision,
                 "expected_state_token": state_token,
                 "new_deadline": configuration.active_contribution_deadline},
    )
    status = 200
    can_reopen = True
    reopen_error = ""
    if course.cycle.processing_mode != ExaminationCycle.ProcessingMode.AUTOMATIC_GENERATION:
        reopen_error = "Only Automatic examination units use correction reopening."
        status = 400
        can_reopen = False
    if can_reopen and request.method == "POST" and form.is_valid():
        try:
            AutomaticContributionReopenService.reopen(
                cycle_course_id=course.id,
                tenant_id=tenant_id,
                actor=request.user,
                expected_revision=form.cleaned_data["expected_revision"],
                new_deadline=form.cleaned_data["new_deadline"],
                reason=form.cleaned_data["reason"],
                selected_contribution_ids=form.cleaned_data["selected_contributions"],
                expected_state_token=form.cleaned_data["expected_state_token"],
                request=request,
            )
        except CourseExamConfigurationConflict as exc:
            form.add_error(None, str(exc))
            status = 409
        except ValidationError as exc:
            form.add_error(None, exc)
            status = 400
        else:
            messages.success(
                request,
                "Contribution correction opened. Selected submissions have editable Draft copies; prior submissions remain in history.",
            )
            return redirect(
                "departmental_exams:automatic_generation_summary",
                cycle_id=course.cycle_id,
            )
    return render(
        request,
        "departmental_exams/admin/automatic_contribution_reopen.html",
        {"cycle_course": course, "configuration": configuration, "form": form,
         "can_reopen": can_reopen, "reopen_error": reopen_error},
        status=status,
    )
