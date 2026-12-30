from __future__ import annotations

from collections import defaultdict
import csv
import json
import re
from datetime import timedelta
from decimal import Decimal, InvalidOperation
from functools import wraps
from types import SimpleNamespace
from urllib.parse import parse_qsl, urlencode

from django.contrib import messages
from django.conf import settings
from django.contrib.auth import get_user_model
from django.contrib.sessions.models import Session
from django import forms as django_forms
from django.core.mail import EmailMultiAlternatives
from django.core.exceptions import PermissionDenied, ValidationError
from django.core.paginator import Paginator
from django.db import models as django_models, transaction
from django.db.models import prefetch_related_objects
from django.db.models import Avg, Count, Exists, F, Max, OuterRef, Prefetch, Q, Sum, Value
from django.db.models.functions import Coalesce, Concat
from django.db.models.deletion import ProtectedError, RestrictedError
from io import BytesIO

from django.http import FileResponse, Http404, HttpResponse, HttpResponseForbidden, JsonResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.template.loader import render_to_string
from django.urls import reverse
from django.utils.dateparse import parse_date, parse_datetime
from django.utils.http import url_has_allowed_host_and_scheme
from django.utils import timezone
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_http_methods, require_GET

from apps.accounts.models import FacultyInvitation, PortalLoginLockoutState, UserDeactivationSchedule
from apps.accounts.faculty_provisioning import FacultyInvitationService, ScopedUserRoleAssignmentService
from apps.accounts.services import UserDeactivationService
from apps.accounts.login_obligations import lock_login_users, retry_login_write
from apps.accounts.user_administration import (
    ASSIGN_ROLES, CHANGE_PASSWORD, DEACTIVATE_ROLES, MANAGE_ACROSS_CAMPUSES, SEARCH_ACROSS_CAMPUSES,
    SUPER_ADMIN, AccountAuditScope, AccountScope, account_audit_scope, assignment_scope, covers_default_scope, default_scope,
    discoverable_accounts, effective_assignments, effective_scopes, is_protected_account,
    replacement_default_assignments, role_deletion_reason,
    lock_account_mutation, require_account_mutation, require_role_mutation, role_target_accounts,
    visible_assignments,
    with_protected_status,
)
from apps.admin_portal.forms import (
    ActiveAcademicTermSettingForm,
    ActiveGradingPeriodSettingForm,
    AcademicYearForm,
    CampusForm,
    ConfigurableFeatureSettingForm,
    CorrectionApprovalRouteRuleForm,
    CorrectionGovernanceSettingForm,
    CorrectionPetitionWindowPolicyForm,
    CourseForm,
    BulkExamDepartmentAssignmentForm,
    ExamDepartmentFilterForm,
    CourseOfferingForm,
    CourseBaseValueOverrideForm,
    BulkCourseTemplateAssignmentForm,
    CourseTemplateAssignmentForm,
    GradingTemplateTestingCalculatorForm,
    DocumentPrintSettingForm,
    DepartmentForm,
    EnrollmentAdjustmentForm,
    FacultyAssignmentForm,
    FacultyAssignmentReplacementForm,
    FacultyDeactivationScheduleForm,
    GradeCorrectionOnBehalfSetupForm,
    GradeCorrectionReviewForm,
    GradeEncodingControlForm,
    GradeSubmissionReopenRequestForm,
    GradeSubmissionReopenReviewForm,
    GradingTemplateComponentForm,
    GradingTemplateApprovalReviewForm,
    GradingTemplateApprovalSubmitForm,
    GradingTemplateDetailForm,
    GradingTemplateForm,
    GradingPeriodLockForm,
    GradingTemplatePeriodForm,
    GradingTemplateSubcomponentForm,
    MenuGroupForm,
    MenuItemForm,
    ProgramForm,
    RoleForm,
    RolePermissionsForm,
    SectionForm,
    StudentAccountLinkForm,
    StudentAccountProvisioningForm,
    StudentForm,
    TenantForm,
    TenantDataExportOtpForm,
    TenantDataExportStartForm,
    TenantTermGradingPeriodForm,
    TemplateGovernanceSettingForm,
    TemplateHotfixRequestForm,
    TemplateHotfixReviewForm,
    TenantGradingProfileForm,
    TermForm,
    UserCreateForm,
    UserChangePasswordForm,
    UserPrivacyConsentResetForm,
    UserRoleAssignmentForm,
    UserUpdateForm,
)
from apps.faculty_portal.forms import GradeCorrectionRequestForm
from apps.faculty_portal.feedback import feature_for_route
from apps.faculty_portal.models import FacultyFeedback
from apps.academics.services import (
    AcademicGovernanceService,
    FacultyAssignmentSafetyService,
    FacultyAssignmentWorkflowService,
    record_attendance_assignment_event,
)
from apps.admin_portal.data_reset import ActualDataResetService
from apps.admin_portal.academic_performance import AcademicPerformanceInsightService
from apps.admin_portal.midterm_exam_performance import MidtermExamPerformanceReportService
from apps.interventions.models import AcademicInterventionCase
from apps.interventions.services import (
    AcademicInterventionAuthorizationService,
    AcademicInterventionConfigurationService,
    AcademicInterventionMonitoringService,
)
from apps.admin_portal.services import AdminScopeService, model_before_after
from apps.admin_portal.course_exam_department import (
    BulkExamDepartmentAssignmentService,
    exam_department_label,
    order_exam_departments,
)
from apps.admin_portal.submission_readiness import GradeSubmissionReadinessService
from apps.admin_portal.tenant_data_export import TenantDataExportChallengeService, TenantSQLiteExportService
from apps.admin_portal.grade_distribution import GradeDistributionMonitorService
from apps.admin_portal.help_guide import build_admin_help_sections
from apps.academics.models import (
    AcademicYear,
    ActiveGradingPeriodSetting,
    Course,
    CourseOffering,
    FacultyAssignment,
    FacultyAssignmentReplacementLog,
    Section,
    TenantTermGradingPeriod,
    Term,
)
from apps.auditlog.models import AuditLog
from apps.core.decorators import permission_required, portal_required
from .dashboard import (
    active_term_requests as _dashboard_active_term_requests,
    assignment_acceptance_summary,
    assignment_acceptance_token,
    faculty_account_review_summary,
    academic_scope,
    authorized_dashboard_campuses,
    faculty_reporting_scope,
    logged_in_users as _dashboard_logged_in_users,
    request_queues as _dashboard_request_queues,
    selected_campus_cml_requests as _dashboard_cml_requests,
    reopen_monitor as _dashboard_reopen_monitor,
    scope_token as _dashboard_scope_token,
)
from apps.core.services.audit import AuditService
from apps.core.services.csv_safety import csv_safe
from apps.core.services.email_assets import attach_logo_for_src, build_email_logo_context, format_email_subject
from apps.core.services.features import FeatureSettingsService
from apps.core.services.permissions import PermissionService
from apps.core.services.scope import ScopeService
from apps.core.services.settings import SystemSettingService, active_scope_write, lock_active_scope
from apps.enrollment.forms import EnrollmentForm, ClassListChangeRequestReviewForm
from apps.enrollment.models import ClassListChangeRequest, Enrollment, EnrollmentAdjustmentLog
from apps.enrollment.services import ClassListChangeRequestService, EnrollmentAdjustmentService, EnrollmentService
from apps.faculty_portal.views import _build_summary_layout, _build_summary_row_values, _period_edit_state
from apps.grading.models import (
    lock_grading_terms,
    CorrectionApprovalRouteRule,
    CourseBaseValueOverride,
    CourseTemplateAssignment,
    DetailComputationMode,
    FacultyFinalClearanceReport,
    GradeEncodingControl,
    GradeActivity,
    GradeCorrectionAttachment,
    GradeCorrectionApprovalStep,
    GradeCorrectionRequest,
    GradeSubmission,
    GradeSubmissionReopenRequest,
    GradingPeriodLock,
    GradingTemplate,
    GradingTemplateComponent,
    GradingTemplateDetail,
    GradingTemplatePeriod,
    GradingTemplateSubcomponent,
    CorrectionPetitionWindowPolicy,
    StudentActivityScore,
    StudentFinalGrade,
    StudentPeriodGrade,
    TemplateHotfixRequest,
    TemplateHotfixWorkflowStep,
    TenantGradingProfile,
)
from apps.grading.correction_actions import AdminOnBehalfSubmissionService, CorrectionSignatureRequired, new_action_token
from apps.grading.duplication import GradingTemplateDuplicationService
from apps.grading.explanations import GradeExplanationService
from apps.grading.notifications import CorrectionNotificationService
from apps.grading.reporting import (
    ClassTabulationSheetPdfService,
    CompleteTabulationSheetDataService,
    CorrectionOfficialReportService,
    FacultyFinalClearanceReportService,
    TabulationSheetAuthorizationService,
)
from apps.grading.services import (
    CourseOfferingSafetyService,
    CourseTemplateAssignmentSafetyService,
    EnrollmentSafetyService,
    FacultyGradingService,
    GradingGovernanceService,
    GradingTemplateTestingCalculatorService,
    GradingTemplateService,
    TemplateGovernanceWorkflowService,
    TemplateHotfixService,
)
from apps.imports.models import ImportBatch
from apps.imports.services import BulkImportService
from apps.navigation.models import MenuGroup, MenuItem, MenuItemPermission
from apps.notifications.models import SubmissionNonComplianceNotice
from apps.predictions.services import PredictionAuditService, PredictionSnapshotService
from apps.rbac.role_administration import (
    CRITICAL_PERMISSION_CODES, CRITICAL_ROLE_CONFIRMATION, apply_critical_role_errors,
    authorize_role_definition_change, authorize_role_targets, critical_role_audit,
    lock_role_definitions, role_permission_impact,
)
from apps.rbac.models import Permission, Role, RolePermission, UserPermission, UserRole
from apps.students.models import Student
from apps.student_portal.models import StudentAccountLink
from apps.student_portal.services import StudentAccountProvisioningService
from apps.tenants.models import Campus, Department, Program, Tenant

User = get_user_model()
INACTIVE_RECORD_DELETE_PERMISSION = "inactive_records.delete"
HOTFIX_APPLY_CONFIRMATION = "APPLY HOTFIX"
BROAD_PERIOD_REOPEN_CONFIRMATION = "REOPEN"
CRITICAL_AUDIT_FILTER = (
    Q(metadata_json__critical_action=True)
    | Q(metadata_json__has_anomaly_flags=True)
    | (
        Q(portal="ADMIN")
        & (
            Q(entity_type__in=["ActualDataReset", "TemplateHotfixRequest", "GradingPeriodLock", "RolePermission"])
            | (Q(entity_type="GradeCorrectionRequest") & Q(action__in=["APPROVE", "REJECT"]))
            | (Q(entity_type="GradeSubmissionReopenRequest") & Q(action__in=["APPROVE", "REJECT"]))
        )
    )
)


def _official_correction_report_filename(correction_request: GradeCorrectionRequest) -> str:
    period_code = correction_request.template_period.code or "PERIOD"
    course_code = correction_request.offering.course.code or "COURSE"
    section_code = correction_request.offering.section.code or "SECTION"
    return f"official-correction-{correction_request.id}-{course_code}-{section_code}-{period_code}.pdf"


def _faculty_final_clearance_report_filename(report_obj: FacultyFinalClearanceReport) -> str:
    faculty_code = report_obj.faculty_user.username or f"faculty-{report_obj.faculty_user_id}"
    campus_code = report_obj.campus.code or "campus"
    term_code = report_obj.term.code or "term"
    return f"faculty-final-clearance-{campus_code}-{term_code}-{faculty_code}-{report_obj.id}.pdf"


def _template_hotfix_impact_preview(hotfix_request: TemplateHotfixRequest) -> dict:
    target_offerings = TemplateHotfixService._resolve_target_offerings(hotfix_request)
    submitted_count = 0
    near_or_after_deadline_count = 0
    campus_codes = set()
    term_codes = set()
    sample_offerings = []
    target_offering_ids = []
    near_deadline_cutoff = timezone.now() + timedelta(days=3)
    for offering in target_offerings:
        target_offering_ids.append(offering.id)
        if TemplateHotfixService._offering_has_submitted_grades(offering):
            submitted_count += 1
        if GradingPeriodLock.objects.filter(
            tenant_id=offering.tenant_id,
            campus_id=offering.campus_id,
            academic_year_id=offering.academic_year_id,
            term_id=offering.term_id,
            is_active=True,
            deadline_at__isnull=False,
            deadline_at__lte=near_deadline_cutoff,
        ).exists():
            near_or_after_deadline_count += 1
        campus_codes.add(offering.campus.code if offering.campus_id else "")
        term_codes.add(offering.term.code if offering.term_id else "")
        if len(sample_offerings) < 8:
            sample_offerings.append(
                {
                    "id": offering.id,
                    "label": f"{offering.course.title} ({offering.course.code}) / "
                    f"{offering.section.name or offering.section.code}",
                }
            )
    return {
        "template_code": hotfix_request.template.code,
        "apply_mode": hotfix_request.apply_mode,
        "target_offering_count": len(target_offerings),
        "submitted_or_reopened_offering_count": submitted_count,
        "near_or_after_deadline_offering_count": near_or_after_deadline_count,
        "campus_count": len([code for code in campus_codes if code]),
        "term_count": len([code for code in term_codes if code]),
        "target_offering_ids": target_offering_ids[:100],
        "sample_offerings": sample_offerings,
    }


def _is_hotfix_apply_step(hotfix_request: TemplateHotfixRequest, current_step) -> bool:
    if not current_step:
        return False
    return not hotfix_request.workflow_steps.filter(
        step_no__gt=current_step.step_no,
        status__in=[TemplateHotfixWorkflowStep.Status.QUEUED, TemplateHotfixWorkflowStep.Status.PENDING],
    ).exists()


def _period_lock_reopen_impact(row: GradingPeriodLock, request) -> dict:
    if row.scope_type == GradingPeriodLock.ScopeType.CAMPUS:
        target_count = AdminScopeService.scoped_course_offerings(request).filter(
            tenant_id=row.tenant_id,
            campus_id=row.campus_id,
            academic_year_id=row.academic_year_id,
            term_id=row.term_id,
            is_active=True,
        ).count()
        scope_label = "Campus-wide"
    else:
        target_count = 1 if row.course_offering_id else 0
        scope_label = "Single offering"
    return {
        "is_broad": row.scope_type == GradingPeriodLock.ScopeType.CAMPUS,
        "scope_type": row.scope_type,
        "scope_label": scope_label,
        "period_code": row.period_code,
        "target_offering_count": target_count,
        "course_offering_id": row.course_offering_id,
        "campus_code": row.campus.code if row.campus_id else "",
        "term_code": row.term.code if row.term_id else "",
        "deadline_at": row.deadline_at.isoformat() if row.deadline_at else None,
    }


def _critical_audit_reason(metadata: dict | None) -> str:
    metadata = metadata or {}
    return (
        metadata.get("reason")
        or metadata.get("review_reason")
        or metadata.get("reset_reason")
        or metadata.get("review_remarks")
        or ""
    )


def _critical_audit_impact_label(metadata: dict | None) -> str:
    metadata = metadata or {}
    impact = metadata.get("impact_summary") or {}
    if not impact:
        return ""
    if "target_offering_count" in impact:
        return f"{impact.get('target_offering_count', 0)} offering(s)"
    if "delete_total" in impact:
        return f"{impact.get('delete_total', 0)} row(s) targeted"
    if "affected_active_user_count" in impact:
        return f"{impact.get('affected_active_user_count', 0)} active user(s)"
    return ""


def _audit_anomaly_flags(metadata: dict | None) -> list:
    metadata = metadata or {}
    flags = metadata.get("anomaly_flags_json") or []
    return flags if isinstance(flags, list) else []


def _governance_alert_rows(request, limit=20):
    rows = list(
        _scoped_audit_queryset(request)
        .filter(metadata_json__has_anomaly_flags=True)
        .order_by("-created_at")[:limit]
    )
    for row in rows:
        flags = _audit_anomaly_flags(row.metadata_json)
        row.anomaly_flags = flags
        row.primary_anomaly = flags[0] if flags else {}
        row.max_anomaly_severity = (row.metadata_json or {}).get("max_anomaly_severity", "")
        row.safe_impact_label = _critical_audit_impact_label(row.metadata_json)
        row.scope_summary = f"{row.tenant.code if row.tenant_id else 'GLOBAL'} / {row.campus.code if row.campus_id else 'ALL'}"
    return rows


def _scope_context(request):
    tenant_ids = getattr(request, "scope", {}).get("tenant_ids", [])
    campus_ids = getattr(request, "scope", {}).get("campus_ids", [])
    current_tenant_id = getattr(request, "scope", {}).get("tenant_id")
    current_campus_id = getattr(request, "scope", {}).get("campus_id")

    scope_tenants = Tenant.objects.filter(id__in=tenant_ids, is_active=True).order_by("name")
    scope_campuses = Campus.objects.filter(id__in=campus_ids, is_active=True, tenant__is_active=True).order_by("name")

    return {
        "scope_tenants": scope_tenants,
        "scope_campuses": scope_campuses,
        "current_tenant_id": current_tenant_id,
        "current_campus_id": current_campus_id,
    }


def _admin_active_academic_scope_ids(request):
    tenant_id = getattr(request, "scope", {}).get("tenant_id")
    if not tenant_id:
        return None, None
    active_academic_year, active_term = AcademicGovernanceService.resolve_active_scope(tenant_id=tenant_id)
    if not active_academic_year or not active_term:
        return None, None
    return active_academic_year.id, active_term.id


def _filter_to_admin_active_academic_scope(request, queryset, *, prefix=""):
    active_academic_year_id, active_term_id = _admin_active_academic_scope_ids(request)
    if active_academic_year_id and active_term_id:
        return queryset.filter(
            **{
                f"{prefix}academic_year_id": active_academic_year_id,
                f"{prefix}term_id": active_term_id,
            }
        )
    return queryset


def _style_form(form):
    for field in form.fields.values():
        widget = field.widget
        widget_name = widget.__class__.__name__
        if isinstance(field, django_forms.DateField) and not isinstance(field, django_forms.DateTimeField):
            if getattr(widget, "input_type", None) != "date":
                field.widget = django_forms.DateInput(
                    attrs={**widget.attrs, "type": "date"},
                    format="%Y-%m-%d",
                )
                widget = field.widget
                widget_name = widget.__class__.__name__
        if widget_name in {"CheckboxSelectMultiple", "RadioSelect"}:
            # Do not apply single-input classes to grouped choice widgets.
            existing = widget.attrs.get("class", "")
            cleaned = " ".join(
                cls_name
                for cls_name in existing.split()
                if cls_name not in {"form-control", "form-check-input"}
            )
            if cleaned:
                widget.attrs["class"] = cleaned
            else:
                widget.attrs.pop("class", None)
            continue
        if getattr(widget, "input_type", None) == "checkbox":
            widget.attrs["class"] = "form-check-input"
        elif isinstance(widget, django_forms.Select):
            widget.attrs["class"] = "form-select"
        else:
            widget.attrs["class"] = "form-control"
    return form


def _get_page(request, queryset, per_page=20, page_param="page"):
    paginator = Paginator(queryset, per_page)
    page_obj = paginator.get_page(request.GET.get(page_param, 1))
    query_params = request.GET.copy()
    query_params.pop(page_param, None)
    page_obj.querystring = query_params.urlencode()
    page_obj.page_param = page_param
    return page_obj


def _audit_reason_from_metadata(log):
    metadata = log.metadata_json or {}
    return (
        metadata.get("reason")
        or metadata.get("review_remarks")
        or metadata.get("change_reason")
        or metadata.get("reset_reason")
        or ""
    )


def _critical_audit_summary(log):
    metadata = log.metadata_json or {}
    impact = metadata.get("impact_summary") or {}
    parts = []
    for key, label in (
        ("affected_offering_count", "Offerings"),
        ("affected_student_count", "Students"),
        ("affected_user_count", "Users"),
        ("added_critical_count", "Critical added"),
        ("removed_critical_count", "Critical removed"),
        ("audit_export_count", "Audit rows exported"),
    ):
        value = impact.get(key, metadata.get(key))
        if value not in (None, ""):
            parts.append(f"{label}: {value}")
    if metadata.get("confirmation_required"):
        parts.append("Confirmation required")
    if metadata.get("audit_export_path"):
        parts.append("Audit export created")
    return " | ".join(parts)


def _critical_permission_change_preview(*, role, to_add, to_remove):
    added = list(Permission.objects.filter(id__in=to_add).order_by("code"))
    removed = list(Permission.objects.filter(id__in=to_remove).order_by("code"))
    added_critical = [permission for permission in added if permission.code in CRITICAL_PERMISSION_CODES]
    removed_critical = [permission for permission in removed if permission.code in CRITICAL_PERMISSION_CODES]
    affected_user_count = role.user_roles.filter(is_active=True, user__is_active=True).values("user_id").distinct().count()
    return {
        "added": added,
        "removed": removed,
        "added_critical": added_critical,
        "removed_critical": removed_critical,
        "has_critical_change": bool(added_critical or removed_critical),
        "affected_user_count": affected_user_count,
    }


def _period_lock_reopen_preview_for_request(request, row):
    affected_offering_count = 1 if row.scope_type == GradingPeriodLock.ScopeType.COURSE and row.course_offering_id else 0
    if row.scope_type == GradingPeriodLock.ScopeType.CAMPUS:
        affected_offering_count = (
            AdminScopeService.scoped_course_offerings(request)
            .filter(
                tenant_id=row.tenant_id,
                campus_id=row.campus_id,
                academic_year_id=row.academic_year_id,
                term_id=row.term_id,
                is_active=True,
            )
            .count()
        )
    return {
        "scope_type": row.scope_type,
        "is_broad_scope": row.scope_type == GradingPeriodLock.ScopeType.CAMPUS,
        "campus": row.campus.code,
        "term": row.term.code,
        "period_code": row.period_code,
        "deadline_at": row.deadline_at,
        "course_offering_id": row.course_offering_id,
        "affected_offering_count": affected_offering_count,
    }


def _active_inactive_pages(request, queryset, per_page=20):
    active_page_obj = _get_page(request, queryset.filter(is_active=True), per_page=per_page, page_param="active_page")
    inactive_page_obj = _get_page(
        request,
        queryset.filter(is_active=False),
        per_page=per_page,
        page_param="inactive_page",
    )
    return {
        "page_obj": active_page_obj,
        "active_page_obj": active_page_obj,
        "inactive_page_obj": inactive_page_obj,
    }


def _enrollment_list_offering_options_queryset(scope_ids):
    tenant_ids, campus_ids, department_ids = scope_ids
    return (
        CourseOffering.objects.filter(
            is_active=True,
            tenant_id__in=tenant_ids,
            campus_id__in=campus_ids,
            department_id__in=department_ids,
            department__campus_id=F("campus_id"),
            department__tenant_id=F("tenant_id"),
            section__tenant_id=F("tenant_id"),
            section__campus_id=F("campus_id"),
            section__department_id__in=department_ids,
            section__program__department_id__in=department_ids,
            section__program__tenant_id=F("tenant_id"),
            section__program__campus_id=F("campus_id"),
        )
        .filter(
            tenant__is_active=True,
            campus__is_active=True,
            department__is_active=True,
            academic_year__is_active=True,
            term__is_active=True,
            term__academic_year__is_active=True,
            course__is_active=True,
            section__is_active=True,
            section__department__is_active=True,
            section__program__is_active=True,
            section__program__department__is_active=True,
        )
        .filter(Q(program__isnull=True) | Q(program__is_active=True))
        .filter(Q(course__department__isnull=True) | Q(course__department__is_active=True))
        .select_related(
            "course",
            "section",
            "term",
            "academic_year",
            "campus",
            "department",
        )
        .order_by("course__code", "section__code", "term__sequence_no")
    )


def _record_delete_confirmation_code(row) -> str:
    for attr in (
        "code",
        "profile_code",
        "student_no",
        "student_number",
        "username",
        "section_code",
        "period_code",
        "name",
        "title",
    ):
        value = getattr(row, attr, None)
        if value:
            return str(value)
    return str(row.pk)


def _inactive_record_dependency_rows(row):
    dependencies = []
    for relation in row._meta.related_objects:
        accessor_name = relation.get_accessor_name()
        if not accessor_name:
            continue
        try:
            related_accessor = getattr(row, accessor_name)
            if relation.one_to_one:
                count = 1 if related_accessor else 0
            else:
                count = related_accessor.count()
        except relation.related_model.DoesNotExist:
            count = 0
        except Exception:
            count = 1
        if count:
            dependencies.append(
                {
                    "label": " ".join(re.findall(r"[A-Z][a-z0-9]*", relation.related_model._meta.object_name))
                    or relation.related_model._meta.object_name,
                    "count": count,
                }
            )
    dependencies.sort(key=lambda item: item["label"])
    return dependencies


def _inactive_record_usage_label(dependencies):
    if not dependencies:
        return "Not assigned"
    visible_items = dependencies[:3]
    label = ", ".join(f"{item['label']} ({item['count']})" for item in visible_items)
    if len(dependencies) > len(visible_items):
        label += f", +{len(dependencies) - len(visible_items)} more"
    return label


def _can_permanently_delete_inactive_records(request, *, model_key: str) -> bool:
    config = _inactive_delete_configs().get(model_key)
    if not config:
        return False
    return request.user.is_superuser or PermissionService.has_permission(request.user, INACTIVE_RECORD_DELETE_PERMISSION)


def _attach_inactive_record_metadata(page_obj, *, model_key: str, allow_delete: bool):
    for row in page_obj:
        dependencies = _inactive_record_dependency_rows(row)
        locked_template = _template_for_structural_record(row)
        locked_by_governance = locked_template is not None and not GradingTemplateService.is_structurally_editable(
            locked_template
        )
        row.hard_delete_model_key = model_key
        row.hard_delete_confirmation_code = _record_delete_confirmation_code(row)
        row.inactive_usage_dependencies = dependencies
        row.inactive_usage_label = (
            GradingTemplateService.STRUCTURAL_LOCK_MESSAGE
            if locked_by_governance
            else _inactive_record_usage_label(dependencies)
        )
        row.can_show_hard_delete = allow_delete
        row.can_hard_delete = allow_delete and not dependencies and not locked_by_governance
    return page_obj


def _with_inactive_record_metadata(request, context, *, model_key: str):
    inactive_page_obj = context.get("inactive_page_obj")
    if inactive_page_obj:
        _attach_inactive_record_metadata(
            inactive_page_obj,
            model_key=model_key,
            allow_delete=_can_permanently_delete_inactive_records(request, model_key=model_key),
        )
    return context


def _user_dependency_count(user):
    dependencies = _inactive_record_dependency_rows(user)
    schedules = UserDeactivationSchedule.objects.filter(user=user).count()
    if schedules:
        dependencies.append({"label": "User Deactivation Schedules", "count": schedules})
    dependencies.sort(key=lambda item: item["label"])
    return dependencies


def _attach_inactive_user_metadata(request, users):
    allowed = set(_administrable_users(request, INACTIVE_RECORD_DELETE_PERMISSION).filter(
        pk__in=[user.pk for user in users],
    ).values_list("pk", flat=True))
    for row in users:
        allow_delete = row.pk in allowed
        dependencies = _user_dependency_count(row)
        row.hard_delete_model_key = "user"
        row.hard_delete_confirmation_code = _record_delete_confirmation_code(row)
        row.inactive_usage_dependencies = dependencies
        row.inactive_usage_label = _inactive_record_usage_label(dependencies)
        row.can_show_hard_delete = allow_delete
        row.can_hard_delete = allow_delete and not dependencies
    return users


def _safe_int(value):
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _maintenance_scope_tenant_ids(request):
    if request.user.is_superuser:
        return Tenant.objects.values_list("id", flat=True)
    return getattr(request, "scope", {}).get("tenant_ids", [])


def _maintenance_scope_campus_ids(request):
    if request.user.is_superuser:
        return Campus.objects.values_list("id", flat=True)
    campus_ids = getattr(request, "scope", {}).get("campus_ids", [])
    if campus_ids:
        return campus_ids
    return Campus.objects.filter(tenant_id__in=_maintenance_scope_tenant_ids(request)).values_list("id", flat=True)


def _maintenance_scope_department_ids(request):
    if request.user.is_superuser:
        return Department.objects.values_list("id", flat=True)
    department_ids = getattr(request, "scope", {}).get("department_ids", [])
    if department_ids:
        return department_ids
    return Department.objects.filter(
        tenant_id__in=_maintenance_scope_tenant_ids(request),
        campus_id__in=_maintenance_scope_campus_ids(request),
    ).values_list("id", flat=True)


def _maintenance_scoped_tenants_for_delete(request):
    return Tenant.objects.filter(id__in=_maintenance_scope_tenant_ids(request)).order_by("name")


def _maintenance_scoped_campuses_for_delete(request):
    return Campus.objects.filter(
        tenant_id__in=_maintenance_scope_tenant_ids(request),
        id__in=_maintenance_scope_campus_ids(request),
    ).select_related("tenant").order_by("tenant__name", "name")


def _maintenance_scoped_departments_for_delete(request):
    return Department.objects.filter(
        tenant_id__in=_maintenance_scope_tenant_ids(request),
        campus_id__in=_maintenance_scope_campus_ids(request),
        id__in=_maintenance_scope_department_ids(request),
    ).select_related("tenant", "campus", "parent").order_by("tenant__name", "campus__name", "name")


def _maintenance_scoped_programs_for_delete(request):
    return Program.objects.filter(
        tenant_id__in=_maintenance_scope_tenant_ids(request),
        campus_id__in=_maintenance_scope_campus_ids(request),
        department_id__in=_maintenance_scope_department_ids(request),
    ).select_related("tenant", "campus", "department").order_by("tenant__name", "campus__name", "name")


def _maintenance_scoped_academic_years_for_delete(request):
    return AcademicYear.objects.filter(tenant_id__in=_maintenance_scope_tenant_ids(request)).select_related("tenant")


def _maintenance_scoped_terms_for_delete(request):
    return Term.objects.filter(tenant_id__in=_maintenance_scope_tenant_ids(request)).select_related("tenant", "academic_year")


def _maintenance_scoped_courses_for_delete(request):
    return Course.objects.filter(
        tenant_id__in=_maintenance_scope_tenant_ids(request),
    ).filter(
        Q(campus_id__in=_maintenance_scope_campus_ids(request)) | Q(campus__isnull=True),
    ).select_related("tenant", "campus", "department")


def _maintenance_scoped_sections_for_delete(request):
    return Section.objects.filter(
        tenant_id__in=_maintenance_scope_tenant_ids(request),
        campus_id__in=_maintenance_scope_campus_ids(request),
    ).select_related("tenant", "campus", "department", "program")


def _maintenance_scoped_offerings_for_delete(request):
    return CourseOffering.objects.filter(
        tenant_id__in=_maintenance_scope_tenant_ids(request),
        campus_id__in=_maintenance_scope_campus_ids(request),
    ).select_related("tenant", "campus", "academic_year", "term", "course", "section")


def _maintenance_scoped_students_for_delete(request):
    return Student.objects.filter(
        tenant_id__in=_maintenance_scope_tenant_ids(request),
        campus_id__in=_maintenance_scope_campus_ids(request),
    ).select_related("tenant", "campus", "department", "program")


def _maintenance_scoped_enrollments_for_delete(request):
    return Enrollment.objects.filter(
        tenant_id__in=_maintenance_scope_tenant_ids(request),
        campus_id__in=_maintenance_scope_campus_ids(request),
    ).select_related("tenant", "campus", "student", "course_offering")


def _inactive_delete_configs():
    return {
        "tenant": {
            "queryset": _maintenance_scoped_tenants_for_delete,
            "permission": "tenants.update",
            "redirect": "admin_portal:tenant_list",
        },
        "campus": {
            "queryset": _maintenance_scoped_campuses_for_delete,
            "permission": "campuses.update",
            "redirect": "admin_portal:campus_list",
        },
        "department": {
            "queryset": _maintenance_scoped_departments_for_delete,
            "permission": "departments.update",
            "redirect": "admin_portal:department_list",
        },
        "program": {
            "queryset": _maintenance_scoped_programs_for_delete,
            "permission": "programs.update",
            "redirect": "admin_portal:program_list",
        },
        "academic_year": {
            "queryset": _maintenance_scoped_academic_years_for_delete,
            "permission": "academic_years.update",
            "redirect": "admin_portal:academic_year_list",
        },
        "term": {
            "queryset": _maintenance_scoped_terms_for_delete,
            "permission": "terms.update",
            "redirect": "admin_portal:term_list",
        },
        "course": {
            "queryset": _maintenance_scoped_courses_for_delete,
            "permission": "courses.update",
            "redirect": "admin_portal:course_list",
        },
        "section": {
            "queryset": _maintenance_scoped_sections_for_delete,
            "permission": "sections.update",
            "redirect": "admin_portal:section_list",
        },
        "offering": {
            "queryset": _maintenance_scoped_offerings_for_delete,
            "permission": "course_offerings.update",
            "redirect": "admin_portal:offering_list",
        },
        "student": {
            "queryset": _maintenance_scoped_students_for_delete,
            "permission": "students.update",
            "redirect": "admin_portal:student_list",
        },
        "enrollment": {
            "queryset": _maintenance_scoped_enrollments_for_delete,
            "permission": "enrollments.update",
            "redirect": "admin_portal:enrollment_list",
        },
        "grading_template": {
            "queryset": lambda request: AdminScopeService.maintenance_scoped_grading_templates(request),
            "permission": "grading_templates.update",
            "redirect": "admin_portal:grading_template_list",
        },
        "template_period": {
            "queryset": lambda request: AdminScopeService.maintenance_scoped_template_periods(request),
            "permission": "template_periods.update",
            "redirect": "admin_portal:template_period_list",
        },
        "template_component": {
            "queryset": lambda request: AdminScopeService.maintenance_scoped_template_components(request),
            "permission": "template_components.update",
            "redirect": "admin_portal:template_component_list",
        },
        "template_subcomponent": {
            "queryset": lambda request: AdminScopeService.maintenance_scoped_template_subcomponents(request),
            "permission": "template_subcomponents.update",
            "redirect": "admin_portal:template_subcomponent_list",
        },
        "template_detail": {
            "queryset": lambda request: AdminScopeService.maintenance_scoped_template_details(request),
            "permission": "template_details.update",
            "redirect": "admin_portal:template_detail_list",
        },
        "tenant_grading_profile": {
            "queryset": lambda request: AdminScopeService.maintenance_scoped_tenant_grading_profiles(request),
            "permission": "tenant_grading_profiles.update",
            "redirect": "admin_portal:tenant_grading_profile_list",
        },
        "course_template_assignment": {
            "queryset": lambda request: AdminScopeService.maintenance_scoped_course_template_assignments(request),
            "permission": "course_template_assignments.update",
            "redirect": "admin_portal:course_template_assignment_list",
        },
        "course_base_override": {
            "queryset": lambda request: AdminScopeService.maintenance_scoped_course_base_value_overrides(request),
            "permission": "course_base_overrides.update",
            "redirect": "admin_portal:course_base_override_list",
        },
        "period_lock": {
            "queryset": lambda request: AdminScopeService.maintenance_scoped_grading_period_locks(request),
            "permission": "grading_periods.lock",
            "redirect": "admin_portal:grading_period_lock_list",
        },
        "user": {
            "queryset": lambda request: _administrable_users(request, INACTIVE_RECORD_DELETE_PERMISSION),
            "permission": "users.update",
            "redirect": "admin_portal:user_list",
        },
    }


def _template_for_structural_record(row):
    if isinstance(row, GradingTemplatePeriod):
        return row.template
    if isinstance(row, GradingTemplateComponent):
        return row.template_period.template
    if isinstance(row, GradingTemplateSubcomponent):
        return row.template_component.template_period.template
    if isinstance(row, GradingTemplateDetail):
        return row.template_subcomponent.template_component.template_period.template
    return None


@portal_required("ADMIN")
@retry_login_write
@transaction.atomic
def inactive_record_delete_view(request, model_key: str, object_id: int):
    config = _inactive_delete_configs().get(model_key)
    if not config:
        raise Http404("Unsupported maintenance record type.")
    if request.method != "POST":
        return redirect(config["redirect"])
    if model_key != "user" and not request.user.is_superuser and not PermissionService.has_permission(
        request.user,
        INACTIVE_RECORD_DELETE_PERMISSION,
    ):
        raise PermissionDenied

    if model_key == "user":
        authority = AccountScope(request.user, INACTIVE_RECORD_DELETE_PERMISSION)
        if not authority.grants:
            raise PermissionDenied
        get_object_or_404(authority.visible_accounts().only("pk"), pk=object_id)
        actor, row = lock_account_mutation(request.user, object_id)
        if not AccountScope(actor, INACTIVE_RECORD_DELETE_PERMISSION).for_account_mutation(actor).filter(pk=row.pk).exists():
            raise Http404("Account not found.")
    else:
        if model_key in {"academic_year", "term"}:
            lock_active_scope(write=True)
        row = get_object_or_404(config["queryset"](request), id=object_id)
    if not hasattr(row, "is_active") or row.is_active:
        messages.error(request, "Only inactive records can be permanently deleted.")
        return redirect(config["redirect"])

    locked_template = _template_for_structural_record(row)
    if locked_template is not None:
        locked_response = _ensure_template_draft_access_or_forbidden(
            request,
            locked_template,
            back_route=config["redirect"],
        )
        if locked_response:
            return locked_response

    confirmation = (request.POST.get("confirmation_code") or "").strip()
    expected_confirmation = _record_delete_confirmation_code(row)
    if confirmation != expected_confirmation:
        messages.error(request, f"Record was not deleted. Type {expected_confirmation} exactly to confirm.")
        return redirect(config["redirect"])

    dependencies = _user_dependency_count(row) if model_key == "user" else _inactive_record_dependency_rows(row)
    if dependencies:
        messages.error(
            request,
            f"Record was not deleted because it is already assigned: {_inactive_record_usage_label(dependencies)}.",
        )
        return redirect(config["redirect"])

    before = model_before_after(row)
    audit_scope = {}
    if model_key == "user":
        before.pop("password", None)
        audit_scope = account_audit_scope(row).audit_kwargs()
    model_name = row.__class__.__name__
    record_label = expected_confirmation
    record_id = row.id
    try:
        with transaction.atomic():
            row.delete()
    except (ProtectedError, RestrictedError) as exc:
        protected_count = len(getattr(exc, "protected_objects", []) or [])
        restricted_count = len(getattr(exc, "restricted_objects", []) or [])
        blocked_count = protected_count + restricted_count
        message = "Record was not deleted because another table still references it."
        if blocked_count:
            message = f"{message} Blocking rows: {blocked_count}."
        messages.error(request, message)
        return redirect(config["redirect"])

    AuditService.log_event(
        action="DELETE",
        portal="ADMIN",
        entity_type=model_name,
        entity_id=record_id,
        actor=request.user,
        before_data=before,
        **audit_scope,
        metadata={
            "hard_delete": True,
            "model_key": model_key,
            "record_label": record_label,
        },
        request=request,
    )
    messages.success(request, f"Inactive record {record_label} was permanently deleted.")
    return redirect(config["redirect"])


def _format_decimal_display(value):
    if value in (None, ""):
        return ""
    decimal_value = Decimal(str(value))
    formatted = format(decimal_value.quantize(Decimal("0.01")), "f")
    if "." in formatted:
        formatted = formatted.rstrip("0").rstrip(".")
    return formatted


def _correction_activity_label(activity: GradeActivity):
    parts = []
    if activity.title:
        parts.append(activity.title)
    if activity.template_detail and activity.template_detail.name and activity.template_detail.name != activity.title:
        parts.append(activity.template_detail.name)
    elif activity.template_subcomponent and activity.template_subcomponent.name and activity.template_subcomponent.name != activity.title:
        parts.append(activity.template_subcomponent.name)
    elif activity.template_component and activity.template_component.name and activity.template_component.name != activity.title:
        parts.append(activity.template_component.name)
    return " - ".join(parts) if parts else "Grading Item"


def _redirect_back_or_default(request, fallback_route_name: str, **kwargs):
    next_url = (request.POST.get("next") or request.GET.get("next") or "").strip()
    if next_url and url_has_allowed_host_and_scheme(
        url=next_url,
        allowed_hosts={request.get_host()},
        require_https=request.is_secure(),
    ):
        return redirect(next_url)
    return redirect(fallback_route_name, **kwargs)


def _user_has_role_code(user, *role_codes):
    role_code_set = {code.upper() for code in role_codes}
    return UserRole.objects.filter(
        user=user,
        is_active=True,
        role__is_active=True,
        role__code__in=role_code_set,
    ).exists()


def _can_view_gradebook_student_identity(user, *, tenant_id=None, campus_id=None):
    if getattr(user, "is_superuser", False):
        return True
    return PermissionService.has_permission(
        user,
        "gradebook.view_student_identity",
        tenant_id=tenant_id,
        campus_id=campus_id,
    )


def _should_mask_gradebook_student_identity(user, *, tenant_id=None, campus_id=None):
    if _can_view_gradebook_student_identity(user, tenant_id=tenant_id, campus_id=campus_id):
        return False
    active_role_codes = {
        code.upper()
        for code in UserRole.objects.filter(
            user=user,
            is_active=True,
            role__is_active=True,
        ).values_list("role__code", flat=True)
    }
    return (
        "COLLEGE_DEAN" in active_role_codes
        or "DEAN" in active_role_codes
        or "CAO" in active_role_codes
        or "AC" in active_role_codes
        or any(code.endswith("_AC") for code in active_role_codes)
    )


def _mask_student_number(student_no: str | None) -> str:
    raw_value = str(student_no or "")
    if len(raw_value) <= 4:
        return "*" * len(raw_value)
    masked = []
    for index, char in enumerate(raw_value):
        if char == "-":
            masked.append("-")
        elif index < 2 or index >= len(raw_value) - 2:
            masked.append(char)
        elif index % 3 == 0:
            masked.append(char)
        else:
            masked.append("*")
    return "".join(masked)


def _mask_word(value: str) -> str:
    text = str(value or "").strip()
    if not text:
        return ""
    if len(text) <= 2:
        return text[0] + "*" * max(len(text) - 1, 0)
    return text[0] + "*" * (len(text) - 2) + text[-1]


def _mask_student_name(student) -> str:
    parts = [student.first_name, student.middle_name, student.last_name]
    masked_parts = [_mask_word(part) for part in parts if part]
    return " ".join(masked_parts)


def _format_metric_value(value):
    if value is None:
        return "-"
    if isinstance(value, Decimal):
        return format(GradingGovernanceService._round(value), ".2f")
    return str(value)


def _gradebook_metrics(rows, *, passing_threshold: Decimal):
    active_count = len(rows)
    graded_periods = [Decimal(row["period_grade"]) for row in rows if row.get("period_grade") is not None]
    class_standing_values = [Decimal(row["class_standing"]) for row in rows if row.get("class_standing") is not None]
    exam_values = [Decimal(row["exam_grade"]) for row in rows if row.get("exam_grade") is not None]
    graded_count = len(graded_periods)
    passed_count = len([value for value in graded_periods if value >= passing_threshold])
    failed_count = max(graded_count - passed_count, 0)
    coverage = round((graded_count / active_count) * 100, 1) if active_count else 0
    pass_rate = round((passed_count / graded_count) * 100, 1) if graded_count else 0

    def _average(values):
        if not values:
            return None
        return GradingGovernanceService._round(sum(values) / Decimal(len(values)))

    return [
        {
            "label": "Active Students",
            "value": active_count,
            "meta": "Students included in the selected class and period.",
        },
        {
            "label": "With Period Grade",
            "value": f"{graded_count}/{active_count}",
            "meta": f"Coverage {coverage:.1f}%",
        },
        {
            "label": "Class Standing Avg",
            "value": _format_metric_value(_average(class_standing_values)),
            "meta": "Average class standing for graded students.",
        },
        {
            "label": "Exam Avg",
            "value": _format_metric_value(_average(exam_values)),
            "meta": "Average exam score for graded students.",
        },
        {
            "label": "Period Avg",
            "value": _format_metric_value(_average(graded_periods)),
            "meta": f"Passing threshold {format(passing_threshold, '.2f')}",
        },
        {
            "label": "Pass Rate",
            "value": f"{pass_rate:.1f}%",
            "meta": f"{passed_count} passed / {failed_count} failed",
        },
    ]


def _assignment_counts(queryset, *, now=None):
    now = now or timezone.now()
    due_soon_cutoff = now + timedelta(days=1)
    assigned_count = queryset.count()
    accepted_count = queryset.filter(response_status=FacultyAssignment.ResponseStatus.ACCEPTED).count()
    pending_count = queryset.filter(response_status=FacultyAssignment.ResponseStatus.PENDING).count()
    clarification_count = queryset.filter(
        response_status=FacultyAssignment.ResponseStatus.CLARIFICATION_REQUESTED
    ).count()
    declined_count = queryset.filter(response_status=FacultyAssignment.ResponseStatus.DECLINED).count()
    expired_count = queryset.filter(response_status=FacultyAssignment.ResponseStatus.EXPIRED).count()
    due_soon_count = queryset.filter(
        response_status=FacultyAssignment.ResponseStatus.PENDING,
        response_due_at__isnull=False,
        response_due_at__gt=now,
        response_due_at__lte=due_soon_cutoff,
    ).count()
    acceptance_rate = round((accepted_count / assigned_count) * 100, 1) if assigned_count else 0
    return {
        "assigned_count": assigned_count,
        "accepted_count": accepted_count,
        "pending_acceptance_count": pending_count,
        "clarification_count": clarification_count,
        "declined_count": declined_count,
        "expired_count": expired_count,
        "due_soon_count": due_soon_count,
        "acceptance_rate": acceptance_rate,
    }


def _resolve_monitor_window(*, window_code: str, selected_term: Term | None, now=None):
    now = now or timezone.now()
    code = (window_code or "7d").strip().lower()
    start = now - timedelta(days=7)
    label = "Last 7 Days"
    note = "Weekly monitoring view."
    if code == "30d":
        start = now - timedelta(days=30)
        label = "Last 30 Days"
        note = "Monthly monitoring view."
    elif code == "term" and selected_term:
        if selected_term.start_date:
            start = timezone.make_aware(
                timezone.datetime.combine(selected_term.start_date, timezone.datetime.min.time()),
                timezone.get_current_timezone(),
            )
        label = f"Current Term: {selected_term.code}"
        note = "Term-to-date monitoring view."
        if selected_term.end_date:
            term_end = timezone.make_aware(
                timezone.datetime.combine(selected_term.end_date, timezone.datetime.max.time()),
                timezone.get_current_timezone(),
            )
            now = min(now, term_end)
    return {
        "code": code if code in {"7d", "30d", "term"} else "7d",
        "start": start,
        "end": now,
        "label": label,
        "note": note,
    }


def _faculty_activity_status(row, *, window_start):
    if row["assigned_classes"] <= 0:
        return {
            "label": "No Accepted Classes",
            "variant": "secondary",
            "note": "This faculty member has no accepted class in the selected scope.",
        }
    if not row["last_login_at"] or row["last_login_at"] < window_start:
        return {
            "label": "No Login",
            "variant": "danger",
            "note": "No faculty login was recorded during the selected monitoring window.",
        }
    if row["gradebook_update_events"] <= 0:
        return {
            "label": "No Gradebook Update",
            "variant": "danger",
            "note": "The faculty logged in but did not create activities, encode grades, or update the gradebook.",
        }
    if row["classes_with_no_activity"] > 0 or row["classes_with_no_scores"] > 0:
        return {
            "label": "Needs Follow-up",
            "variant": "warning",
            "note": "One or more assigned classes still have no activity or no encoded scores.",
        }
    if row["activities_created"] <= 0 and row["scores_saved"] <= 0:
        return {
            "label": "Low Activity",
            "variant": "secondary",
            "note": "The faculty has some system movement, but no new activity or score work in this window.",
        }
    return {
        "label": "Active",
        "variant": "success",
        "note": "Faculty is logging in and updating the gradebook in the selected monitoring window.",
    }


def _faculty_activity_flags(row, *, window_start):
    flags = []
    if row["assigned_classes"] <= 0:
        flags.append({"label": "No Accepted Classes", "variant": "secondary"})
        return flags
    if not row["last_login_at"] or row["last_login_at"] < window_start:
        flags.append({"label": "No Login", "variant": "danger"})
    if row["activities_created"] <= 0:
        flags.append({"label": "No Activity Created", "variant": "warning"})
    if row["scores_saved"] <= 0:
        flags.append({"label": "No Grade Encoding", "variant": "warning"})
    if row["gradebook_update_events"] <= 0:
        flags.append({"label": "No Gradebook Update", "variant": "danger"})
    if row.get("classes_with_no_activity", 0) > 0:
        flags.append({"label": "Classes Without Activity", "variant": "danger"})
    if row.get("classes_with_no_scores", 0) > 0:
        flags.append({"label": "Classes Without Scores", "variant": "warning"})
    return flags


def _build_activity_trend_buckets(*, logs, start, end, actor_user_id=None):
    bucket_count = 4
    total_seconds = max((end - start).total_seconds(), 1)
    bucket_seconds = total_seconds / bucket_count
    buckets = []
    for index in range(bucket_count):
        bucket_start = start + timedelta(seconds=bucket_seconds * index)
        bucket_end = end if index == bucket_count - 1 else start + timedelta(seconds=bucket_seconds * (index + 1))
        buckets.append(
            {
                "label": bucket_start.strftime("%b %d"),
                "range_label": f"{bucket_start.strftime('%b %d')} - {(bucket_end - timedelta(seconds=1)).strftime('%b %d')}",
                "login_count": 0,
                "activity_count": 0,
                "score_count": 0,
                "gradebook_events": 0,
            }
        )
    for log in logs:
        if actor_user_id and log.actor_user_id != actor_user_id:
            continue
        try:
            offset = int(((log.created_at - start).total_seconds()) / bucket_seconds)
        except ZeroDivisionError:
            offset = 0
        offset = max(0, min(bucket_count - 1, offset))
        bucket = buckets[offset]
        if log.action == "LOGIN_SUCCESS" and log.entity_type == "User":
            bucket["login_count"] += 1
            continue
        if log.entity_type == "GradeActivity":
            bucket["activity_count"] += 1
            bucket["gradebook_events"] += 1
        elif log.entity_type == "StudentActivityScore":
            saved_count = 1
            if isinstance(log.metadata_json, dict):
                try:
                    saved_count = int(log.metadata_json.get("saved_count") or 1)
                except (TypeError, ValueError):
                    saved_count = 1
            bucket["score_count"] += saved_count
            bucket["gradebook_events"] += 1
        elif log.entity_type in {"AttendanceSession", "AttendanceRecord", "GradeSubmission", "GradeCorrectionRequest", "Enrollment"}:
            bucket["gradebook_events"] += 1
    max_total = max(
        [
            max(bucket["login_count"], bucket["activity_count"], bucket["score_count"], bucket["gradebook_events"])
            for bucket in buckets
        ],
        default=0,
    )
    for bucket in buckets:
        bucket["login_width"] = round((bucket["login_count"] / max_total) * 100, 1) if max_total else 0
        bucket["activity_width"] = round((bucket["activity_count"] / max_total) * 100, 1) if max_total else 0
        bucket["score_width"] = round((bucket["score_count"] / max_total) * 100, 1) if max_total else 0
        bucket["gradebook_width"] = round((bucket["gradebook_events"] / max_total) * 100, 1) if max_total else 0
    return buckets


def _build_week_over_week_buckets(*, logs, end, actor_user_id=None, week_count=6):
    end = end or timezone.now()
    local_end = timezone.localtime(end)
    current_week_start_date = local_end.date() - timedelta(days=local_end.weekday())
    current_week_start = timezone.make_aware(
        timezone.datetime.combine(current_week_start_date, timezone.datetime.min.time()),
        timezone.get_current_timezone(),
    )
    series_start = current_week_start - timedelta(weeks=max(week_count - 1, 0))
    series_end = current_week_start + timedelta(weeks=1)

    buckets = []
    for index in range(week_count):
        bucket_start = series_start + timedelta(weeks=index)
        bucket_end = bucket_start + timedelta(weeks=1)
        buckets.append(
            {
                "label": bucket_start.strftime("%b %d"),
                "range_label": f"{bucket_start.strftime('%b %d')} - {(bucket_end - timedelta(seconds=1)).strftime('%b %d')}",
                "login_count": 0,
                "activity_count": 0,
                "score_count": 0,
                "gradebook_events": 0,
            }
        )

    for log in logs:
        if actor_user_id and log.actor_user_id != actor_user_id:
            continue
        if log.created_at < series_start or log.created_at >= series_end:
            continue
        offset = int((log.created_at - series_start).total_seconds() // (7 * 24 * 60 * 60))
        offset = max(0, min(week_count - 1, offset))
        bucket = buckets[offset]
        if log.action == "LOGIN_SUCCESS" and log.entity_type == "User":
            bucket["login_count"] += 1
            continue
        if log.entity_type == "GradeActivity":
            bucket["activity_count"] += 1
            bucket["gradebook_events"] += 1
        elif log.entity_type == "StudentActivityScore":
            saved_count = 1
            if isinstance(log.metadata_json, dict):
                try:
                    saved_count = int(log.metadata_json.get("saved_count") or 1)
                except (TypeError, ValueError):
                    saved_count = 1
            bucket["score_count"] += saved_count
            bucket["gradebook_events"] += 1
        elif log.entity_type in {"AttendanceSession", "AttendanceRecord", "GradeSubmission", "GradeCorrectionRequest", "Enrollment"}:
            bucket["gradebook_events"] += 1

    max_total = max(
        [
            max(bucket["login_count"], bucket["activity_count"], bucket["score_count"], bucket["gradebook_events"])
            for bucket in buckets
        ],
        default=0,
    )
    for bucket in buckets:
        bucket["login_width"] = round((bucket["login_count"] / max_total) * 100, 1) if max_total else 0
        bucket["activity_width"] = round((bucket["activity_count"] / max_total) * 100, 1) if max_total else 0
        bucket["score_width"] = round((bucket["score_count"] / max_total) * 100, 1) if max_total else 0
        bucket["gradebook_width"] = round((bucket["gradebook_events"] / max_total) * 100, 1) if max_total else 0
    return buckets


def _offering_monitor_label(offering):
    return f"{offering.course.code} | {offering.section.name or offering.section.code}"


def _scoped_login_lockout_queryset(request):
    queryset = PortalLoginLockoutState.objects.select_related(
        "user", "user__default_tenant", "user__default_campus", "user__default_department",
    ).order_by("-updated_at", "portal_code", "username")
    if request.user.is_superuser:
        return queryset
    read = AccountScope(request.user, "users.read")
    visible = read.visible_accounts() | read.expanded_default_accounts(
        AccountScope(request.user, MANAGE_ACROSS_CAMPUSES), exact_boundary=True,
    )
    known_accounts = User.objects.filter(username__iexact=OuterRef("username"))
    unscoped_matches = known_accounts.exclude(pk__in=visible.values("pk"))
    return queryset.filter(
        Q(user_id__in=visible.values("pk"))
        | (Q(user__isnull=True) & ~Exists(unscoped_matches))
    )


def _faculty_assignment_scope_snapshot(assignment, *, by_offering=False):
    if by_offering:
        campus, department = assignment.offering.campus, assignment.offering.department
    else:
        campus = assignment.faculty_user.default_campus or assignment.campus or assignment.offering.campus
        department = assignment.faculty_user.default_department or assignment.offering.department
    full_name = (getattr(assignment.faculty_user, "full_name", "") or "").strip()
    username = (getattr(assignment.faculty_user, "username", "") or "").strip()
    faculty_label = f"{full_name} ({username})" if full_name and full_name != username else (full_name or username)
    return {
        "campus": campus,
        "campus_id": getattr(campus, "id", None),
        "campus_label": getattr(campus, "code", None) or getattr(campus, "name", None) or "-",
        "department": department,
        "department_id": getattr(department, "id", None),
        "department_label": getattr(department, "name", None) or getattr(department, "code", None) or "-",
        "faculty_label": faculty_label or "-",
    }


def _send_new_user_credentials_email(request, user, temporary_password: str) -> int:
    teachermate_url = request.build_absolute_uri(reverse("accounts:public_index"))
    logo_context = build_email_logo_context(
        filename="ncba-logo.png",
        cid="ncba-logo",
        external_url=getattr(settings, "EMAIL_SCHOOL_LOGO_URL", ""),
        configured_path=getattr(settings, "EMAIL_SCHOOL_LOGO_PATH", ""),
    )
    context = {
        "user": user,
        "temporary_password": temporary_password,
        "teachermate_url": teachermate_url,
        **logo_context,
    }
    text_body = render_to_string("admin_portal/emails/new_user_credentials.txt", context)
    html_body = render_to_string("admin_portal/emails/new_user_credentials.html", context)
    message = EmailMultiAlternatives(
        subject=format_email_subject("Account Created"),
        body=text_body,
        from_email=getattr(settings, "DEFAULT_FROM_EMAIL", "no-reply@teachermateplus.local"),
        to=[user.email],
    )
    attach_logo_for_src(
        message,
        src=logo_context["email_logo_src"],
        filename="ncba-logo.png",
        cid="ncba-logo",
        configured_path=getattr(settings, "EMAIL_SCHOOL_LOGO_PATH", ""),
    )
    message.attach_alternative(html_body, "text/html")
    return message.send(fail_silently=False)


def _send_user_password_change_credentials_email(request, user, temporary_password: str) -> int:
    teachermate_url = request.build_absolute_uri(reverse("accounts:public_index"))
    logo_context = build_email_logo_context(
        filename="ncba-logo.png",
        cid="ncba-logo",
        external_url=getattr(settings, "EMAIL_SCHOOL_LOGO_URL", ""),
        configured_path=getattr(settings, "EMAIL_SCHOOL_LOGO_PATH", ""),
    )
    context = {
        "user": user,
        "temporary_password": temporary_password,
        "teachermate_url": teachermate_url,
        **logo_context,
    }
    text_body = render_to_string("admin_portal/emails/user_password_change_credentials.txt", context)
    html_body = render_to_string("admin_portal/emails/user_password_change_credentials.html", context)
    message = EmailMultiAlternatives(
        subject=format_email_subject("Password Updated"),
        body=text_body,
        from_email=getattr(settings, "DEFAULT_FROM_EMAIL", "no-reply@teachermateplus.local"),
        to=[user.email],
    )
    attach_logo_for_src(
        message,
        src=logo_context["email_logo_src"],
        filename="ncba-logo.png",
        cid="ncba-logo",
        configured_path=getattr(settings, "EMAIL_SCHOOL_LOGO_PATH", ""),
    )
    message.attach_alternative(html_body, "text/html")
    return message.send(fail_silently=False)


def admin_portal_root_view(request):
    if not request.user.is_authenticated:
        return redirect("accounts:admin_login")
    if not PermissionService.has_permission(
        request.user,
        "admin_portal.access",
        tenant_id=getattr(request, "scope", {}).get("tenant_id"),
        campus_id=getattr(request, "scope", {}).get("campus_id"),
    ):
        return HttpResponseForbidden("Admin portal access denied.")
    return redirect("admin_portal:dashboard")


@portal_required("ADMIN")
@permission_required("dashboard.read")
def dashboard_view(request):
    current_tenant_id = getattr(request, "scope", {}).get("tenant_id")
    current_campus_id = getattr(request, "scope", {}).get("campus_id")
    now = timezone.now()
    permissions = PermissionService.get_effective_permission_codes(
        request.user, tenant_id=current_tenant_id, campus_id=current_campus_id,
    )
    request._admin_dashboard_permissions = (request.user.pk, current_tenant_id, current_campus_id, permissions)
    has_import_read = "import_batches.read" in permissions
    has_users_read = "users.read" in permissions
    has_system_settings_update = "system_settings.update" in permissions
    has_faculty_assignments_read = "faculty_assignments.read" in permissions
    has_grading_period_lock = "grading_periods.lock" in permissions
    has_reopen_requests_read = "reopen_requests.read" in permissions
    has_reopen_requests_review = "reopen_requests.review" in permissions
    has_governance_alerts = "audit_logs.read" in permissions

    active_academic_year = None
    active_term = None
    active_grading_period = None
    active_grading_period_auto_advance = False
    if current_tenant_id:
        active_academic_year, active_term = AcademicGovernanceService.resolve_active_scope(
            tenant_id=current_tenant_id
        )
        if current_campus_id and active_term:
            active_grading_period = AcademicGovernanceService.resolve_active_grading_period(
                tenant_id=current_tenant_id,
                campus_id=current_campus_id,
                term_id=active_term.id,
                now=now,
            )
            active_grading_period_auto_advance = AcademicGovernanceService.is_active_grading_period_auto_advance_enabled(
                tenant_id=current_tenant_id,
                default=True,
            )

    # Count live registered users in SQL; session payloads and user details stay off this path.
    active_user_count = _dashboard_logged_in_users(request, now=now).count() if has_users_read else None

    lock_monitor = None
    if has_grading_period_lock:
        lock_qs = AdminScopeService.scoped_grading_period_locks(request)
        next_due_locks = list(
            lock_qs.filter(
                is_active=True,
                is_locked=False,
                deadline_at__isnull=False,
                deadline_at__gte=now,
            )
            .order_by("deadline_at", "id")[:5]
        )
        recently_auto_locked = list(
            lock_qs.filter(
                is_active=True,
                is_locked=True,
                locked_at__isnull=False,
                remarks__icontains="Auto-locked by deadline",
            )
            .order_by("-locked_at", "-id")[:5]
        )
        overdue_open_locks = lock_qs.filter(
            is_active=True,
            is_locked=False,
            deadline_at__isnull=False,
            deadline_at__lt=now,
        ).count()
        lock_monitor = {
            "checked_at": now,
            "upcoming_count": len(next_due_locks),
            "recent_auto_locked_count": len(recently_auto_locked),
            "overdue_open_count": overdue_open_locks,
            "next_due_locks": next_due_locks,
            "recently_auto_locked": recently_auto_locked,
        }

    request._admin_dashboard_academic_scope = (current_tenant_id, active_academic_year, active_term)
    reopen_request_monitor = _dashboard_reopen_monitor(request, permissions=permissions, now=now)
    correction_queue, cml_queue = _dashboard_request_queues(request, permissions=permissions)
    account_reporting = faculty_reporting_scope(
        request, account_review=True, selected_permissions=permissions, all_campuses=True,
    )
    acceptance_reporting = faculty_reporting_scope(request, selected_permissions=permissions, all_campuses=True)
    scoped_users = _scoped_users_queryset(request)
    user_campuses = authorized_dashboard_campuses(
        request, {"admin_portal.access", "dashboard.read", "users.read"}, selected_permissions=permissions,
    )
    for campus in user_campuses:
        campus["count"] = scoped_users.filter(
            Q(default_campus_id=campus["id"]) | Q(user_roles__campus_id=campus["id"]),
        ).order_by().values("pk").distinct().count()


    context = {
        "stats": {
            "tenants": AdminScopeService.active_scoped_tenants(request).count(),
            "campuses": AdminScopeService.active_scoped_campuses(request).count(),
            "user_campuses": user_campuses,
        },
        "has_import_read": has_import_read,
        "has_users_read": has_users_read,
        "has_system_settings_update": has_system_settings_update,
        "has_faculty_assignments_read": has_faculty_assignments_read,
        "active_user_count": active_user_count,
        "active_users_checked_at": now,
        "active_academic_year": active_academic_year,
        "active_term": active_term,
        "active_grading_period": active_grading_period,
        "active_grading_period_auto_advance": active_grading_period_auto_advance,
        "has_grading_period_lock": has_grading_period_lock,
        "lock_monitor": lock_monitor,
        "has_reopen_requests_read": has_reopen_requests_read,
        "has_reopen_requests_review": has_reopen_requests_review,
        "reopen_request_monitor": reopen_request_monitor,
        "correction_queue": correction_queue,
        "cml_queue": cml_queue,
        "has_governance_alerts": has_governance_alerts,
        "dashboard_scope_token": _dashboard_scope_token(request),
        "account_reporting": account_reporting,
        "faculty_account_review": faculty_account_review_summary(request, account_reporting) if account_reporting else None,
        "acceptance_reporting": acceptance_reporting,
        "assignment_acceptance": assignment_acceptance_summary(request, acceptance_reporting, now=now) if acceptance_reporting else None,
        "assignment_acceptance_token": assignment_acceptance_token(request, acceptance_reporting) if acceptance_reporting else "",

    }
    context.update(_scope_context(request))
    return render(request, "admin_portal/dashboard.html", context)


@portal_required("ADMIN")
@permission_required("faculty_activity_monitor.read")
def faculty_activity_monitor_view(request):
    now = timezone.now()
    is_print_mode = request.GET.get("print") == "1"
    term_options = AdminScopeService.active_scoped_terms(request).order_by("-academic_year__start_date", "sequence_no")
    campus_options = AdminScopeService.active_scoped_campuses(request).order_by("code")
    department_options = AdminScopeService.active_scoped_departments(request).order_by("name")

    selected_term_id = _safe_int(request.GET.get("term_id"))
    selected_campus_id = _safe_int(request.GET.get("campus_id"))
    selected_department_id = _safe_int(request.GET.get("department_id"))
    selected_faculty_id = _safe_int(request.GET.get("faculty_user_id"))
    faculty_q = (request.GET.get("faculty_q") or "").strip()
    window_code = (request.GET.get("window") or "7d").strip().lower()

    selected_term = term_options.filter(id=selected_term_id).first() if selected_term_id else None
    if selected_term is None:
        current_tenant_id = getattr(request, "scope", {}).get("tenant_id")
        active_term = None
        if current_tenant_id:
            _active_academic_year, active_term = AcademicGovernanceService.resolve_active_scope(tenant_id=current_tenant_id)
        selected_term = active_term if active_term and term_options.filter(id=active_term.id).exists() else term_options.first()
        selected_term_id = getattr(selected_term, "id", None)

    monitor_window = _resolve_monitor_window(window_code=window_code, selected_term=selected_term, now=now)

    assignments_qs = AdminScopeService.scoped_faculty_assignments(request).filter(
        is_active=True,
        response_status=FacultyAssignment.ResponseStatus.ACCEPTED,
    )
    if selected_term_id:
        assignments_qs = assignments_qs.filter(offering__term_id=selected_term_id)
    if selected_campus_id:
        assignments_qs = assignments_qs.filter(offering__campus_id=selected_campus_id)
    assignments = list(
        assignments_qs.select_related(
            "faculty_user",
            "faculty_user__default_campus",
            "faculty_user__default_department",
            "offering",
            "offering__course",
            "offering__section",
            "offering__term",
            "offering__academic_year",
            "offering__campus",
            "offering__department",
        ).order_by(
            "faculty_user__last_name",
            "faculty_user__first_name",
            "offering__course__code",
            "offering__section__code",
        )
    )
    if selected_department_id:
        selected_department_ids = AdminScopeService.expand_department_filter_ids(
            selected_department_id,
            campus_id=selected_campus_id,
        )
        assignments = [
            assignment
            for assignment in assignments
            if _faculty_assignment_scope_snapshot(assignment)["department_id"] in selected_department_ids
        ]

    faculty_ids = sorted({assignment.faculty_user_id for assignment in assignments})
    faculty_qs = User.objects.filter(id__in=faculty_ids, is_active=True).order_by("last_name", "first_name", "username")
    faculty_candidates = faculty_qs
    if faculty_q:
        faculty_candidates = faculty_candidates.filter(
            Q(username__icontains=faculty_q)
            | Q(email__icontains=faculty_q)
            | Q(first_name__icontains=faculty_q)
            | Q(last_name__icontains=faculty_q)
        )
    selected_faculty = faculty_qs.filter(id=selected_faculty_id).first() if selected_faculty_id else None

    offering_map = {assignment.offering_id: assignment.offering for assignment in assignments}
    faculty_assignment_map = defaultdict(list)
    for assignment in assignments:
        faculty_assignment_map[assignment.faculty_user_id].append(assignment)

    offering_ids = list(offering_map.keys())
    activity_counts = {}
    score_counts = {}
    submission_counts = {}
    activity_to_offering = {}
    if offering_ids:
        activity_counts = {
            row["offering_id"]: row
            for row in GradeActivity.objects.filter(offering_id__in=offering_ids, is_active=True)
            .values("offering_id")
            .annotate(total=Count("id"), last_activity_at=Max("updated_at"))
        }
        score_counts = {
            row["activity__offering_id"]: row
            for row in StudentActivityScore.objects.filter(
                activity__offering_id__in=offering_ids,
                activity__is_active=True,
                is_active=True,
            )
            .values("activity__offering_id")
            .annotate(total=Count("id"), last_score_at=Max("updated_at"))
        }
        submission_counts = {
            row["offering_id"]: row
            for row in GradeSubmission.objects.filter(offering_id__in=offering_ids)
            .values("offering_id")
            .annotate(
                submitted=Count("id", filter=Q(status=GradeSubmission.Status.SUBMITTED)),
                reopened=Count("id", filter=Q(status=GradeSubmission.Status.REOPENED)),
                last_submission_at=Max("updated_at"),
            )
        }
        activity_to_offering = {
            row["id"]: row["offering_id"]
            for row in GradeActivity.objects.filter(offering_id__in=offering_ids).values("id", "offering_id")
        }

    relevant_logs = list(
        AuditLog.objects.filter(
            actor_user_id__in=faculty_ids,
            portal=AuditLog.Portal.FACULTY,
            created_at__gte=monitor_window["start"],
            created_at__lte=monitor_window["end"],
        )
        .filter(
            Q(action="LOGIN_SUCCESS", entity_type="User")
            | Q(entity_type__in=[
                "GradeActivity",
                "StudentActivityScore",
                "AttendanceSession",
                "AttendanceRecord",
                "GradeSubmission",
                "GradeCorrectionRequest",
                "Enrollment",
            ])
        )
        .order_by("-created_at")
    )

    faculty_list = list(faculty_qs)
    visible_faculty_list = list(faculty_candidates)

    metrics_by_faculty = {}
    for faculty in faculty_list:
        metrics_by_faculty[faculty.id] = {
            "faculty": faculty,
            "assigned_classes": len(faculty_assignment_map.get(faculty.id, [])),
            "last_login_at": faculty.last_login,
            "login_count": 0,
            "activities_created": 0,
            "activity_updates": 0,
            "scores_saved": 0,
            "score_update_events": 0,
            "attendance_updates": 0,
            "submissions": 0,
            "reopens": 0,
            "corrections_filed": 0,
            "classlist_updates": 0,
            "gradebook_update_events": 0,
            "last_gradebook_update_at": None,
            "recent_logs": [],
        }

    def _resolve_log_offering(log):
        if log.entity_type == "GradeActivity":
            payload = log.after_json or log.before_json or {}
            return payload.get("offering_id")
        if log.entity_type == "StudentActivityScore":
            activity_id = None
            if isinstance(log.metadata_json, dict):
                activity_id = log.metadata_json.get("activity_id")
            if not activity_id:
                activity_id = log.entity_id
            try:
                return activity_to_offering.get(int(activity_id))
            except (TypeError, ValueError):
                return None
        if log.entity_type == "GradeSubmission":
            payload = log.after_json or log.before_json or {}
            return payload.get("offering_id")
        if log.entity_type == "Enrollment":
            payload = log.after_json or log.before_json or {}
            return payload.get("offering_id") or payload.get("course_offering_id")
        return None

    for log in relevant_logs:
        bucket = metrics_by_faculty.get(log.actor_user_id)
        if not bucket:
            continue
        if log.action == "LOGIN_SUCCESS" and log.entity_type == "User":
            bucket["login_count"] += 1
            continue

        if len(bucket["recent_logs"]) < 8:
            bucket["recent_logs"].append(log)
        if not bucket["last_gradebook_update_at"] or log.created_at > bucket["last_gradebook_update_at"]:
            bucket["last_gradebook_update_at"] = log.created_at

        if log.entity_type == "GradeActivity":
            if log.action == "CREATE":
                bucket["activities_created"] += 1
            else:
                bucket["activity_updates"] += 1
            bucket["gradebook_update_events"] += 1
        elif log.entity_type == "StudentActivityScore":
            saved_count = 1
            if isinstance(log.metadata_json, dict):
                try:
                    saved_count = int(log.metadata_json.get("saved_count") or 1)
                except (TypeError, ValueError):
                    saved_count = 1
            bucket["scores_saved"] += saved_count
            bucket["score_update_events"] += 1
            bucket["gradebook_update_events"] += 1
        elif log.entity_type in {"AttendanceSession", "AttendanceRecord"}:
            bucket["attendance_updates"] += 1
            bucket["gradebook_update_events"] += 1
        elif log.entity_type == "GradeSubmission":
            if log.action == "SUBMIT":
                bucket["submissions"] += 1
            elif log.action == "REOPEN":
                bucket["reopens"] += 1
            bucket["gradebook_update_events"] += 1
        elif log.entity_type == "GradeCorrectionRequest":
            if log.action == "CREATE":
                bucket["corrections_filed"] += 1
            bucket["gradebook_update_events"] += 1
        elif log.entity_type == "Enrollment":
            bucket["classlist_updates"] += 1
            bucket["gradebook_update_events"] += 1

    monitor_rows = []
    for faculty in visible_faculty_list:
        bucket = metrics_by_faculty[faculty.id]
        faculty_assignments = faculty_assignment_map.get(faculty.id, [])
        classes_with_no_activity = 0
        classes_with_no_scores = 0
        classes_with_recent_updates = 0
        for assignment in faculty_assignments:
            offering_id = assignment.offering_id
            offering_activity_total = int((activity_counts.get(offering_id) or {}).get("total") or 0)
            offering_score_total = int((score_counts.get(offering_id) or {}).get("total") or 0)
            if offering_activity_total <= 0:
                classes_with_no_activity += 1
            else:
                classes_with_recent_updates += 1
            if offering_score_total <= 0:
                classes_with_no_scores += 1
        bucket["classes_with_no_activity"] = classes_with_no_activity
        bucket["classes_with_no_scores"] = classes_with_no_scores
        bucket["classes_with_recent_updates"] = classes_with_recent_updates
        bucket["classes_without_recent_updates"] = max(bucket["assigned_classes"] - classes_with_recent_updates, 0)
        bucket["flags"] = _faculty_activity_flags(bucket, window_start=monitor_window["start"])
        bucket["status"] = _faculty_activity_status(bucket, window_start=monitor_window["start"])
        monitor_rows.append(bucket)

    monitor_rows.sort(
        key=lambda row: (
            {"danger": 0, "warning": 1, "secondary": 2, "success": 3}.get(row["status"]["variant"], 9),
            row["faculty"].last_name or "",
            row["faculty"].first_name or "",
            row["faculty"].username or "",
        )
    )

    summary_cards = [
        {
            "label": "Faculty Monitored",
            "value": len(monitor_rows),
            "meta": monitor_window["label"],
        },
        {
            "label": "Active in Window",
            "value": sum(1 for row in monitor_rows if row["status"]["label"] == "Active"),
            "meta": "Faculty logging in and updating gradebooks.",
        },
        {
            "label": "No Login",
            "value": sum(1 for row in monitor_rows if row["status"]["label"] == "No Login"),
            "meta": "No faculty login recorded in the selected window.",
        },
        {
            "label": "No Activity Created",
            "value": sum(1 for row in monitor_rows if row["activities_created"] <= 0),
            "meta": "No new grade activities created in the window.",
        },
        {
            "label": "No Grade Encoding",
            "value": sum(1 for row in monitor_rows if row["scores_saved"] <= 0),
            "meta": "No score-save action recorded in the window.",
        },
        {
            "label": "Needs Follow-up",
            "value": sum(
                1
                for row in monitor_rows
                if row["status"]["label"] in {"No Login", "No Gradebook Update", "Needs Follow-up"}
            ),
            "meta": "Faculty requiring AC/CAO follow-up.",
        },
        {
            "label": "Flagged Classes",
            "value": sum(row["classes_with_no_activity"] + row["classes_with_no_scores"] for row in monitor_rows),
            "meta": "Classes still missing activity or score maintenance.",
        },
    ]

    overall_trend_buckets = _build_activity_trend_buckets(
        logs=relevant_logs,
        start=monitor_window["start"],
        end=monitor_window["end"],
    )

    selected_faculty_detail = None
    if selected_faculty and selected_faculty.id in metrics_by_faculty:
        faculty_row = metrics_by_faculty[selected_faculty.id]
        class_rows = []
        for assignment in faculty_assignment_map.get(selected_faculty.id, []):
            offering = assignment.offering
            offering_id = offering.id
            activity_row = activity_counts.get(offering_id) or {}
            score_row = score_counts.get(offering_id) or {}
            submission_row = submission_counts.get(offering_id) or {}
            class_rows.append(
                {
                    "offering": offering,
                    "label": _offering_monitor_label(offering),
                    "activities": int(activity_row.get("total") or 0),
                    "scores": int(score_row.get("total") or 0),
                    "submitted_periods": int(submission_row.get("submitted") or 0),
                    "reopened_periods": int(submission_row.get("reopened") or 0),
                    "last_activity_at": activity_row.get("last_activity_at"),
                    "last_score_at": score_row.get("last_score_at"),
                    "last_submission_at": submission_row.get("last_submission_at"),
                    "no_activity": int(activity_row.get("total") or 0) <= 0,
                    "no_scores": int(score_row.get("total") or 0) <= 0,
                }
            )
        class_rows.sort(key=lambda row: (row["offering"].course.code, row["offering"].section.code))

        recent_actions = []
        for log in faculty_row["recent_logs"]:
            offering_id = _resolve_log_offering(log)
            offering = offering_map.get(offering_id)
            recent_actions.append(
                {
                    "when": log.created_at,
                    "action": log.action.replace("_", " ").title(),
                    "entity_type": log.entity_type,
                    "offering_label": _offering_monitor_label(offering) if offering else "Faculty Account",
                }
            )

        selected_faculty_detail = {
            "row": faculty_row,
            "class_rows": class_rows,
            "recent_actions": recent_actions,
            "trend_buckets": _build_activity_trend_buckets(
                logs=relevant_logs,
                start=monitor_window["start"],
                end=monitor_window["end"],
                actor_user_id=selected_faculty.id,
            ),
            "weekly_comparison_buckets": _build_week_over_week_buckets(
                logs=relevant_logs,
                end=monitor_window["end"],
                actor_user_id=selected_faculty.id,
                week_count=6,
            ),
        }

    context = {
        "title": "Faculty Activity Monitor",
        "term_options": term_options,
        "campus_options": campus_options,
        "department_options": department_options,
        "faculty_candidates": faculty_candidates,
        "selected_term_id": selected_term_id,
        "selected_term": selected_term,
        "selected_campus_id": selected_campus_id,
        "selected_department_id": selected_department_id,
        "selected_faculty_id": selected_faculty_id,
        "selected_faculty": selected_faculty,
        "faculty_q": faculty_q,
        "window_options": [
            {"code": "7d", "label": "Last 7 Days"},
            {"code": "30d", "label": "Last 30 Days"},
            {"code": "term", "label": "Current Term"},
        ],
        "selected_window_code": monitor_window["code"],
        "monitor_window": monitor_window,
        "summary_cards": summary_cards,
        "monitor_rows": monitor_rows,
        "overall_trend_buckets": overall_trend_buckets,
        "selected_faculty_detail": selected_faculty_detail,
        "grade_prediction_enabled": FeatureSettingsService.can_user_access_grade_prediction(
            user=request.user,
            tenant_id=getattr(request, "scope", {}).get("tenant_id"),
        ),
        "is_print_mode": is_print_mode,
    }
    context.update(_scope_context(request))
    return render(request, "admin_portal/academics/faculty_activity_monitor.html", context)


@portal_required("ADMIN")
@permission_required("faculty_activity_monitor.read")
def grade_submission_readiness_view(request):
    campus_value = (request.GET.get("campus_id") or "").strip().lower()
    all_campuses_selected = campus_value == "all"
    selected_campus_id = None if all_campuses_selected else _safe_int(request.GET.get("campus_id"))
    selected_ay_id = _safe_int(request.GET.get("academic_year_id"))
    selected_term_id = _safe_int(request.GET.get("term_id"))
    selected_period_code = (request.GET.get("period_code") or "").strip()[:50]
    selected_college_id = _safe_int(request.GET.get("college_id"))
    selected_department_id = _safe_int(request.GET.get("department_id"))
    selected_status = (request.GET.get("status") or "").strip().upper()
    selected_course_code = (request.GET.get("course_code") or "").strip()[:50]
    selected_section = (request.GET.get("section") or "").strip()[:80]

    campus_options = AdminScopeService.active_scoped_campuses(request).order_by("code", "name")
    academic_year_options = AdminScopeService.active_scoped_academic_years(request).order_by("-start_date", "code")
    term_options = AdminScopeService.active_scoped_terms(request).order_by(
        "-academic_year__start_date", "sequence_no", "code"
    )
    department_options = AdminScopeService.active_scoped_departments(request).order_by(
        "campus__code", "name"
    )
    college_parent_ids = Department.objects.filter(
        id__in=department_options.values_list("id", flat=True),
        children__is_active=True,
    ).values_list("id", flat=True)
    college_options = department_options.filter(id__in=college_parent_ids).distinct()

    if selected_term_id is None:
        tenant_id = getattr(request, "scope", {}).get("tenant_id")
        active_term = None
        if tenant_id:
            _active_ay, active_term = AcademicGovernanceService.resolve_active_scope(tenant_id=tenant_id)
        if active_term and term_options.filter(id=active_term.id).exists():
            selected_term_id = active_term.id
            selected_ay_id = active_term.academic_year_id
        else:
            default_term = term_options.first()
            selected_term_id = getattr(default_term, "id", None)
            selected_ay_id = selected_ay_id or getattr(default_term, "academic_year_id", None)

    if selected_campus_id is None and not all_campuses_selected:
        scope_campus_id = getattr(request, "scope", {}).get("campus_id")
        if scope_campus_id and campus_options.filter(id=scope_campus_id).exists():
            selected_campus_id = scope_campus_id

    assignments_qs = AdminScopeService.scoped_faculty_assignments(
        request,
        include_all_campuses=all_campuses_selected,
    ).filter(
        is_active=True,
        response_status=FacultyAssignment.ResponseStatus.ACCEPTED,
        faculty_user__is_active=True,
    )
    if selected_campus_id:
        assignments_qs = assignments_qs.filter(offering__campus_id=selected_campus_id)
    if selected_ay_id:
        assignments_qs = assignments_qs.filter(offering__academic_year_id=selected_ay_id)
    if selected_term_id:
        assignments_qs = assignments_qs.filter(offering__term_id=selected_term_id)

    filter_base_qs = assignments_qs
    course_options = list(
        filter_base_qs.values_list("offering__course__code", "offering__course__title")
        .order_by("offering__course__code")
        .distinct()
    )
    period_options = TenantTermGradingPeriod.objects.filter(is_active=True)
    if selected_term_id:
        period_options = period_options.filter(term_id=selected_term_id)
    else:
        period_options = period_options.none()
    period_options = period_options.order_by("sequence_no", "name", "id")

    if selected_college_id:
        college_department_ids = ScopeService.expand_department_ids(
            [selected_college_id],
            tenant_id=getattr(request, "scope", {}).get("tenant_id"),
            campus_id=selected_campus_id,
        )
        assignments_qs = assignments_qs.filter(offering__department_id__in=college_department_ids)
    if selected_department_id:
        department_ids = AdminScopeService.expand_department_filter_ids(
            selected_department_id,
            tenant_id=getattr(request, "scope", {}).get("tenant_id"),
            campus_id=selected_campus_id,
        )
        assignments_qs = assignments_qs.filter(offering__department_id__in=department_ids)
    if selected_course_code:
        assignments_qs = assignments_qs.filter(offering__course__code=selected_course_code)
    if selected_section:
        assignments_qs = assignments_qs.filter(
            Q(offering__section__code__icontains=selected_section)
            | Q(offering__section__name__icontains=selected_section)
        )

    assignments = list(
        assignments_qs.select_related(
            "faculty_user",
            "offering",
            "offering__tenant",
            "offering__campus",
            "offering__academic_year",
            "offering__term",
            "offering__course",
            "offering__section",
            "offering__section__program",
            "offering__department",
            "offering__program",
        ).order_by("faculty_user__last_name", "faculty_user__first_name", "id")
    )
    readiness_rows = GradeSubmissionReadinessService.calculate(
        assignments,
        selected_period_code=selected_period_code or None,
    )
    valid_statuses = set(GradeSubmissionReadinessService.STATUS_LABELS)
    if selected_status in valid_statuses:
        readiness_rows = [row for row in readiness_rows if row.status == selected_status]
    else:
        selected_status = ""
    readiness_rows.sort(key=GradeSubmissionReadinessService.sort_key)
    summary = GradeSubmissionReadinessService.summary(readiness_rows)

    grouped = {}
    for row in readiness_rows:
        faculty = row.assignment.faculty_user
        group = grouped.setdefault(
            faculty.id,
            {
                "faculty": faculty,
                "faculty_name": faculty.full_name or faculty.username,
                "rows": [],
            },
        )
        group["rows"].append(row)
    faculty_groups = list(grouped.values())
    for group in faculty_groups:
        group["rows"].sort(key=GradeSubmissionReadinessService.sort_key)
        group["priority_key"] = GradeSubmissionReadinessService.sort_key(group["rows"][0])
    faculty_groups.sort(key=lambda group: (group["priority_key"], group["faculty_name"].casefold()))

    paginator = Paginator(faculty_groups, 20)
    page_obj = paginator.get_page(request.GET.get("page"))
    query_params = request.GET.copy()
    query_params.pop("page", None)

    context = {
        "page_obj": page_obj,
        "faculty_groups": page_obj.object_list,
        "summary": summary,
        "campus_options": campus_options,
        "academic_year_options": academic_year_options,
        "term_options": term_options,
        "period_options": period_options,
        "college_options": college_options,
        "department_options": department_options,
        "course_options": course_options,
        "status_options": GradeSubmissionReadinessService.STATUS_LABELS.items(),
        "all_campuses_selected": all_campuses_selected,
        "selected_campus_id": selected_campus_id,
        "selected_ay_id": selected_ay_id,
        "selected_term_id": selected_term_id,
        "selected_period_code": selected_period_code,
        "selected_college_id": selected_college_id,
        "selected_department_id": selected_department_id,
        "selected_status": selected_status,
        "selected_course_code": selected_course_code,
        "selected_section": selected_section,
        "pagination_query": query_params.urlencode(),
    }
    context.update(_scope_context(request))
    return render(request, "admin_portal/grading/submission_readiness.html", context)


@portal_required("ADMIN")
@permission_required("faculty_activity_monitor.read")
def grade_submission_readiness_detail_view(request, offering_id):
    assignment = (
        AdminScopeService.scoped_faculty_assignments(request)
        .filter(
            is_active=True,
            response_status=FacultyAssignment.ResponseStatus.ACCEPTED,
            faculty_user__is_active=True,
            offering_id=offering_id,
        )
        .order_by("-is_primary", "id")
        .first()
    )
    if assignment is None:
        raise Http404("Class assignment not found in your authorized scope.")
    context = {"assignment": assignment}
    context.update(_scope_context(request))
    return render(request, "admin_portal/grading/submission_readiness_detail.html", context)


@portal_required("ADMIN")
@permission_required("grading_analytics.read")
def grading_analytics_view(request):
    campus_filter_value = (request.GET.get("campus_id") or "").strip().lower()
    all_campuses_selected = campus_filter_value == "all"
    selected_course_code = (request.GET.get("course_code") or "").strip()[:100]
    search_query = (request.GET.get("q") or "").strip()[:100]
    offerings_qs = AdminScopeService.scoped_monitoring_course_offerings(
        request,
        include_all_campuses=all_campuses_selected,
    )
    authorized_assignment_qs = AdminScopeService.scoped_faculty_assignments(
        request,
        include_all_campuses=all_campuses_selected,
    ).filter(
        is_active=True,
        response_status=FacultyAssignment.ResponseStatus.ACCEPTED,
        faculty_user__is_active=True,
    )
    campus_options = AdminScopeService.active_scoped_campuses(request).order_by("code")
    academic_year_options = AdminScopeService.active_scoped_academic_years(request).order_by("-start_date")
    term_options = AdminScopeService.active_scoped_terms(request).order_by("-academic_year__start_date", "sequence_no")

    scope_campus_id = getattr(request, "scope", {}).get("campus_id")
    selected_campus_id = None if all_campuses_selected else (_safe_int(request.GET.get("campus_id")) or scope_campus_id)
    selected_ay_id = _safe_int(request.GET.get("academic_year_id"))
    selected_term_id = _safe_int(request.GET.get("term_id"))

    if selected_campus_id:
        offerings_qs = offerings_qs.filter(campus_id=selected_campus_id)
    if selected_ay_id:
        offerings_qs = offerings_qs.filter(academic_year_id=selected_ay_id)
    if selected_term_id:
        offerings_qs = offerings_qs.filter(term_id=selected_term_id)

    course_option_rows = list(
        offerings_qs.values_list("course__code", "course__title")
        .order_by("course__code", "course__title")
        .distinct()
    )
    course_titles_by_code = defaultdict(list)
    for course_code, course_title in course_option_rows:
        course_titles_by_code[course_code]
        if course_title and course_title not in course_titles_by_code[course_code]:
            course_titles_by_code[course_code].append(course_title)
    course_options = [
        {
            "code": course_code,
            "title": " / ".join(course_titles_by_code[course_code]),
        }
        for course_code in sorted(course_titles_by_code, key=lambda value: value.casefold())
    ]

    if selected_course_code:
        offerings_qs = offerings_qs.filter(course__code=selected_course_code)
    if search_query:
        matching_faculty_offering_ids = (
            authorized_assignment_qs.annotate(
                analytics_first_last_name=Concat(
                    "faculty_user__first_name",
                    Value(" "),
                    "faculty_user__last_name",
                ),
                analytics_first_middle_last_name=Concat(
                    "faculty_user__first_name",
                    Value(" "),
                    Coalesce("faculty_user__middle_name", Value("")),
                    Value(" "),
                    "faculty_user__last_name",
                ),
            )
            .filter(
                Q(faculty_user__first_name__icontains=search_query)
                | Q(faculty_user__middle_name__icontains=search_query)
                | Q(faculty_user__last_name__icontains=search_query)
                | Q(faculty_user__username__icontains=search_query)
                | Q(analytics_first_last_name__icontains=search_query)
                | Q(analytics_first_middle_last_name__icontains=search_query)
            )
            .order_by()
            .values_list("offering_id", flat=True)
        )
        offerings_qs = offerings_qs.filter(
            Q(course__code__icontains=search_query)
            | Q(course__title__icontains=search_query)
            | Q(section__code__icontains=search_query)
            | Q(section__name__icontains=search_query)
            | Q(id__in=matching_faculty_offering_ids)
        )

    offerings = list(
        offerings_qs.select_related(
            "tenant",
            "campus",
            "department",
            "program",
            "course",
            "section",
            "academic_year",
            "term",
        ).distinct()
    )
    offering_ids = [offering.id for offering in offerings]
    offerings_by_id = {offering.id: offering for offering in offerings}

    submission_qs = AdminScopeService.scoped_grade_submissions(request).filter(offering_id__in=offering_ids)
    correction_qs = AdminScopeService.scoped_grade_correction_requests(request).filter(offering_id__in=offering_ids)
    reopen_qs = AdminScopeService.scoped_grade_submission_reopen_requests(request).filter(offering_id__in=offering_ids)
    active_enrollment_qs = Enrollment.objects.filter(
        course_offering_id__in=offering_ids,
        is_active=True,
        enrollment_status=Enrollment.Status.ACTIVE,
    )
    period_grade_qs = StudentPeriodGrade.objects.filter(offering_id__in=offering_ids, period_grade__isnull=False)
    period_grade_rows = list(period_grade_qs.select_related("template_period"))

    def _to_decimal(value, fallback=Decimal("75.00")):
        try:
            return Decimal(str(value))
        except (InvalidOperation, TypeError, ValueError):
            return fallback

    def _threshold_label(min_value: Decimal | None, max_value: Decimal | None):
        if min_value is None or max_value is None:
            return "-"
        if min_value == max_value:
            return f"{min_value:.2f}"
        return f"{min_value:.2f} - {max_value:.2f}"

    offering_threshold_map = {}
    offering_threshold_source_map = {}
    missing_template_offering_ids = set()
    tenant_threshold_cache = {}
    profile_threshold_offerings = 0
    template_threshold_offerings = 0
    tenant_threshold_offerings = 0

    def _tenant_passing_threshold(offering):
        if offering.tenant_id not in tenant_threshold_cache:
            tenant_raw = SystemSettingService.get(
                "PASSING_GRADE_THRESHOLD",
                tenant_id=offering.tenant_id,
                default="75",
            )
            tenant_threshold_cache[offering.tenant_id] = GradingGovernanceService._round(
                _to_decimal(tenant_raw, Decimal("75.00"))
            )
        return tenant_threshold_cache[offering.tenant_id]

    for offering in offerings:
        profile = FacultyGradingService.resolve_grading_profile_for_offering(offering)
        profile_threshold = None
        if profile and profile.passing_grade_threshold is not None:
            profile_threshold = GradingGovernanceService._round(Decimal(profile.passing_grade_threshold))
        try:
            template = FacultyGradingService.resolve_template_for_offering(offering)
        except ValidationError:
            template = None
            missing_template_offering_ids.add(offering.id)
        if profile_threshold is not None:
            offering_threshold_map[offering.id] = profile_threshold
            offering_threshold_source_map[offering.id] = f"Profile {profile.profile_code}"
            profile_threshold_offerings += 1
            continue
        template_threshold = None
        if template and template.passing_grade_threshold is not None:
            template_threshold = GradingGovernanceService._round(Decimal(template.passing_grade_threshold))
        if template_threshold is not None:
            offering_threshold_map[offering.id] = template_threshold
            offering_threshold_source_map[offering.id] = f"Template {template.code}"
            template_threshold_offerings += 1
            continue
        offering_threshold_map[offering.id] = _tenant_passing_threshold(offering)
        offering_threshold_source_map[offering.id] = "Tenant Default"
        tenant_threshold_offerings += 1

    graded_count = len(period_grade_rows)
    failed_count = 0
    total_period_grade = Decimal("0")
    for row in period_grade_rows:
        value = Decimal(row.period_grade)
        threshold = offering_threshold_map.get(row.offering_id, Decimal("75.00"))
        total_period_grade += value
        if value < threshold:
            failed_count += 1
    passed_count = max(graded_count - failed_count, 0)
    avg_period_grade = GradingGovernanceService._round(total_period_grade / Decimal(graded_count)) if graded_count else None

    def _pct(value, total):
        if not total:
            return 0
        return round((value / total) * 100, 1)

    summary = {
        "offerings": len(offering_ids),
        "active_students": active_enrollment_qs.count(),
        "submitted_periods": submission_qs.filter(status=GradeSubmission.Status.SUBMITTED).count(),
        "reopened_periods": submission_qs.filter(status=GradeSubmission.Status.REOPENED).count(),
        "pending_reopen_requests": reopen_qs.filter(status=GradeSubmissionReopenRequest.Status.PENDING).count(),
        "pending_corrections": correction_qs.filter(status=GradeCorrectionRequest.Status.PENDING).count(),
        "graded_rows": graded_count,
        "passed_rows": passed_count,
        "failed_rows": failed_count,
        "pass_rate": _pct(passed_count, graded_count),
        "fail_rate": _pct(failed_count, graded_count),
        "avg_period_grade": avg_period_grade,
        "profile_threshold_offerings": profile_threshold_offerings,
        "template_threshold_offerings": template_threshold_offerings,
        "tenant_threshold_offerings": tenant_threshold_offerings,
        "missing_template_offerings": len(missing_template_offering_ids),
        "threshold_policy": "Profile threshold -> Template threshold -> Tenant PASSING_GRADE_THRESHOLD -> 75.00",
    }

    submission_status_rows = list(
        submission_qs.values("status").annotate(total=Count("id")).order_by("-total", "status")
    )
    max_submission_total = max([row["total"] for row in submission_status_rows], default=0)
    submission_status_palette = {
        GradeSubmission.Status.SUBMITTED: "bg-success-subtle text-success-emphasis",
        GradeSubmission.Status.REOPENED: "bg-warning-subtle text-warning-emphasis",
        GradeSubmission.Status.DRAFT: "bg-secondary-subtle text-secondary-emphasis",
    }
    for row in submission_status_rows:
        row["width_pct"] = _pct(row["total"], max_submission_total) if max_submission_total else 0
        row["badge_class"] = submission_status_palette.get(row["status"], "bg-light text-dark")

    distribution_ranges = AcademicPerformanceInsightService.DISTRIBUTION_BANDS
    grade_distribution_rows = []
    max_distribution_count = 0
    for label, lower_offset, upper_offset in distribution_ranges:
        total = 0
        for row in period_grade_rows:
            value = Decimal(row.period_grade)
            threshold = offering_threshold_map.get(row.offering_id, Decimal("75.00"))
            lower = threshold + lower_offset if lower_offset is not None else None
            upper = threshold + upper_offset if upper_offset is not None else None
            if lower is not None and value < lower:
                continue
            if upper is not None and value >= upper:
                continue
            total += 1
        max_distribution_count = max(max_distribution_count, total)
        grade_distribution_rows.append(
            {
                "label": label,
                "count": total,
                "share_pct": _pct(total, graded_count),
            }
        )
    for row in grade_distribution_rows:
        row["width_pct"] = _pct(row["count"], max_distribution_count) if max_distribution_count else 0

    campus_offering_rows = list(
        offerings_qs.values("campus_id", "campus__code", "campus__name")
        .annotate(total_offerings=Count("id"))
        .order_by("campus__code")
    )
    campus_enrollment_map = {
        row["course_offering__campus_id"]: row["active_students"]
        for row in active_enrollment_qs.values("course_offering__campus_id").annotate(active_students=Count("id"))
    }
    campus_submission_map = {
        row["offering__campus_id"]: row
        for row in submission_qs.values("offering__campus_id").annotate(
            submitted=Count("id", filter=Q(status=GradeSubmission.Status.SUBMITTED)),
            reopened=Count("id", filter=Q(status=GradeSubmission.Status.REOPENED)),
            total=Count("id"),
        )
    }
    campus_grade_map = {}
    for row in period_grade_rows:
        offering = offerings_by_id.get(row.offering_id)
        if not offering:
            continue
        campus_id = offering.campus_id
        threshold = offering_threshold_map.get(row.offering_id, Decimal("75.00"))
        bucket = campus_grade_map.setdefault(
            campus_id,
            {
                "graded": 0,
                "failed": 0,
                "grade_sum": Decimal("0"),
            },
        )
        bucket["graded"] += 1
        bucket["grade_sum"] += Decimal(row.period_grade)
        if Decimal(row.period_grade) < threshold:
            bucket["failed"] += 1
    campus_rows = []
    for row in campus_offering_rows:
        campus_id = row["campus_id"]
        submission_row = campus_submission_map.get(campus_id, {})
        grade_row = campus_grade_map.get(campus_id, {})
        graded_rows = grade_row.get("graded", 0) or 0
        failed_rows = grade_row.get("failed", 0) or 0
        grade_sum = grade_row.get("grade_sum", Decimal("0"))
        avg_grade = GradingGovernanceService._round(grade_sum / Decimal(graded_rows)) if graded_rows else None
        campus_rows.append(
            {
                "campus_code": row["campus__code"],
                "campus_name": row["campus__name"],
                "offerings": row["total_offerings"],
                "active_students": campus_enrollment_map.get(campus_id, 0),
                "submitted": submission_row.get("submitted", 0),
                "reopened": submission_row.get("reopened", 0),
                "avg_grade": avg_grade,
                "pass_rate": _pct(max(graded_rows - failed_rows, 0), graded_rows),
            }
        )

    top_failing_map = {}
    for row in period_grade_rows:
        threshold = offering_threshold_map.get(row.offering_id, Decimal("75.00"))
        grade = Decimal(row.period_grade)
        if grade >= threshold:
            continue
        bucket = top_failing_map.setdefault(
            row.offering_id,
            {
                "failed_students": 0,
                "graded": 0,
                "grade_sum": Decimal("0"),
            },
        )
        bucket["failed_students"] += 1
    for row in period_grade_rows:
        bucket = top_failing_map.get(row.offering_id)
        if not bucket:
            continue
        bucket["graded"] += 1
        bucket["grade_sum"] += Decimal(row.period_grade)

    top_failing_offerings = []
    for offering_id, bucket in top_failing_map.items():
        offering = offerings_by_id.get(offering_id)
        if not offering:
            continue
        avg_grade = (
            GradingGovernanceService._round(bucket["grade_sum"] / Decimal(bucket["graded"]))
            if bucket["graded"]
            else None
        )
        top_failing_offerings.append(
            {
                "offering_id": offering.id,
                "offering__course__code": offering.course.code,
                "offering__course__title": offering.course.title,
                "offering__section__code": offering.section.code,
                "offering__term__code": offering.term.code,
                "offering__academic_year__code": offering.academic_year.code,
                "failed_students": bucket["failed_students"],
                "avg_grade": avg_grade,
                "threshold": offering_threshold_map.get(offering.id, Decimal("75.00")),
                "threshold_source": offering_threshold_source_map.get(offering.id, "Default"),
                "missing_template": offering.id in missing_template_offering_ids,
            }
        )
    top_failing_offerings.sort(
        key=lambda row: (-row["failed_students"], row["offering__course__code"], row["offering__section__code"])
    )
    top_failing_offerings = top_failing_offerings[:10]

    period_fail_map = {}
    for row in period_grade_rows:
        threshold = offering_threshold_map.get(row.offering_id, Decimal("75.00"))
        bucket = period_fail_map.setdefault(
            row.template_period_id,
            {
                "period_code": row.template_period.code,
                "period_name": row.template_period.name,
                "period_sequence": row.template_period.sequence_no,
                "graded": 0,
                "failed": 0,
                "threshold_min": None,
                "threshold_max": None,
            },
        )
        bucket["graded"] += 1
        if Decimal(row.period_grade) < threshold:
            bucket["failed"] += 1
        if bucket["threshold_min"] is None or threshold < bucket["threshold_min"]:
            bucket["threshold_min"] = threshold
        if bucket["threshold_max"] is None or threshold > bucket["threshold_max"]:
            bucket["threshold_max"] = threshold

    period_fail_rows = []
    for bucket in period_fail_map.values():
        graded = bucket["graded"]
        failed = bucket["failed"]
        period_fail_rows.append(
            {
                **bucket,
                "passed": max(graded - failed, 0),
                "fail_rate": _pct(failed, graded),
                "threshold_display": _threshold_label(bucket["threshold_min"], bucket["threshold_max"]),
            }
        )
    period_fail_rows.sort(key=lambda row: (row["period_sequence"], row["period_code"]))

    period_ids = {row.template_period_id for row in period_grade_rows}
    period_objs = list(
        GradingTemplatePeriod.objects.filter(id__in=period_ids).prefetch_related("components__subcomponents__details")
    )
    component_map = {}
    subcomponent_map = {}
    detail_map = {}
    for period in period_objs:
        active_components = [component for component in period.components.all() if component.is_active]
        active_components.sort(key=lambda component: (component.sort_order, component.id))
        component_map[period.id] = active_components
        for component in active_components:
            active_subcomponents = [sub for sub in component.subcomponents.all() if sub.is_active]
            active_subcomponents.sort(key=lambda sub: (sub.sort_order, sub.id))
            subcomponent_map[component.id] = active_subcomponents
            for sub in active_subcomponents:
                active_details = [detail for detail in sub.details.all() if detail.is_active]
                active_details.sort(key=lambda detail: (detail.sort_order, detail.id))
                detail_map[sub.id] = active_details

    score_lookup = {}
    if period_ids and offering_ids:
        score_rows = StudentActivityScore.objects.filter(
            activity__offering_id__in=offering_ids,
            activity__template_period_id__in=period_ids,
            activity__is_active=True,
            is_active=True,
        ).select_related("activity")
        for score in score_rows:
            activity = score.activity
            key = (
                activity.offering_id,
                activity.template_period_id,
                score.student_id,
                activity.template_component_id,
                activity.template_subcomponent_id,
                activity.template_detail_id,
            )
            score_lookup.setdefault(key, []).append(Decimal(score.computed_score or 0))

    def _score_avg(key):
        values = score_lookup.get(key, [])
        if not values:
            return None
        return GradingGovernanceService._round(sum(values) / Decimal(len(values)))

    student_period_keys = {(row.offering_id, row.template_period_id, row.student_id) for row in period_grade_rows}
    component_fail_map = {}
    detail_fail_map = {}
    period_meta = {period.id: period for period in period_objs}

    for offering_id, period_id, student_id in student_period_keys:
        threshold = offering_threshold_map.get(offering_id, Decimal("75.00"))
        period_obj = period_meta.get(period_id)
        components = component_map.get(period_id, [])
        for component in components:
            component_has_data = False
            component_value = None
            subcomponents = subcomponent_map.get(component.id, [])
            if subcomponents:
                sub_weight_total = sum(Decimal(sub.weight_percentage or 0) for sub in subcomponents)
                sub_denominator = sub_weight_total if sub_weight_total > 0 else Decimal("100")
                component_raw = Decimal("0")
                for sub in subcomponents:
                    details = detail_map.get(sub.id, [])
                    if details:
                        sub_has_data = False
                        detail_scores = []
                        for detail in details:
                            detail_key = (offering_id, period_id, student_id, component.id, sub.id, detail.id)
                            detail_value = _score_avg(detail_key)
                            detail_scores.append(
                                (
                                    Decimal(detail.weight_percentage or 0),
                                    score_lookup.get(detail_key, []) if sub.detail_computation_mode == DetailComputationMode.AVERAGE_ACTIVITIES else detail_value,
                                )
                            )
                            if detail_value is not None:
                                sub_has_data = True
                                detail_bucket = detail_fail_map.setdefault(
                                    (period_id, component.id, sub.id, detail.id),
                                    {
                                        "period_code": period_obj.code if period_obj else "",
                                        "period_sequence": period_obj.sequence_no if period_obj else 999,
                                        "component_name": component.name,
                                        "component_sort": component.sort_order,
                                        "subcomponent_name": sub.name,
                                        "subcomponent_sort": sub.sort_order,
                                        "detail_name": detail.name,
                                        "detail_weight": detail.weight_percentage,
                                        "detail_computation_mode": sub.detail_computation_mode,
                                        "detail_sort": detail.sort_order,
                                        "graded": 0,
                                        "failed": 0,
                                        "threshold_min": None,
                                        "threshold_max": None,
                                    },
                                )
                                detail_bucket["graded"] += 1
                                if detail_value < threshold:
                                    detail_bucket["failed"] += 1
                                if (
                                    detail_bucket["threshold_min"] is None
                                    or threshold < detail_bucket["threshold_min"]
                                ):
                                    detail_bucket["threshold_min"] = threshold
                                if (
                                    detail_bucket["threshold_max"] is None
                                    or threshold > detail_bucket["threshold_max"]
                                ):
                                    detail_bucket["threshold_max"] = threshold
                        sub_value = (
                            FacultyGradingService.aggregate_detail_scores(
                                subcomponent=sub,
                                detail_scores=detail_scores,
                            )
                            if sub_has_data
                            else None
                        )
                    else:
                        sub_value = _score_avg((offering_id, period_id, student_id, component.id, sub.id, None))

                    if sub_value is not None:
                        component_has_data = True
                    component_raw += (Decimal(sub.weight_percentage or 0) / sub_denominator) * (
                        sub_value or Decimal("0")
                    )
                component_value = GradingGovernanceService._round(component_raw) if component_has_data else None
            else:
                component_value = _score_avg((offering_id, period_id, student_id, component.id, None, None))
                component_has_data = component_value is not None

            if component_has_data and component_value is not None:
                component_bucket = component_fail_map.setdefault(
                    (period_id, component.id),
                    {
                        "period_code": period_obj.code if period_obj else "",
                        "period_sequence": period_obj.sequence_no if period_obj else 999,
                        "component_code": component.code,
                        "component_name": component.name,
                        "component_sort": component.sort_order,
                        "graded": 0,
                        "failed": 0,
                        "threshold_min": None,
                        "threshold_max": None,
                    },
                )
                component_bucket["graded"] += 1
                if component_value < threshold:
                    component_bucket["failed"] += 1
                if component_bucket["threshold_min"] is None or threshold < component_bucket["threshold_min"]:
                    component_bucket["threshold_min"] = threshold
                if component_bucket["threshold_max"] is None or threshold > component_bucket["threshold_max"]:
                    component_bucket["threshold_max"] = threshold

    component_fail_rows = []
    for bucket in component_fail_map.values():
        graded = bucket["graded"]
        failed = bucket["failed"]
        component_fail_rows.append(
            {
                **bucket,
                "passed": max(graded - failed, 0),
                "fail_rate": _pct(failed, graded),
                "threshold_display": _threshold_label(bucket["threshold_min"], bucket["threshold_max"]),
            }
        )
    component_fail_rows.sort(key=lambda row: (row["period_sequence"], row["component_sort"], row["component_code"]))

    detail_fail_rows = []
    for bucket in detail_fail_map.values():
        graded = bucket["graded"]
        failed = bucket["failed"]
        detail_fail_rows.append(
            {
                **bucket,
                "passed": max(graded - failed, 0),
                "fail_rate": _pct(failed, graded),
                "threshold_display": _threshold_label(bucket["threshold_min"], bucket["threshold_max"]),
            }
        )
    detail_fail_rows.sort(
        key=lambda row: (
            row["period_sequence"],
            row["component_sort"],
            row["subcomponent_sort"],
            row["detail_sort"],
            row["detail_name"],
        )
    )

    assignment_rows = (
        authorized_assignment_qs.filter(offering_id__in=offering_ids)
        .select_related("faculty_user")
        .order_by("offering_id", "-is_primary", "id")
    )
    offering_faculty_map = {}
    for assignment in assignment_rows:
        if assignment.offering_id not in offering_faculty_map:
            offering_faculty_map[assignment.offering_id] = assignment.faculty_user

    offering_rows = [
        {
            "id": offering.id,
            "campus_code": offering.campus.code,
            "course_code": offering.course.code,
            "course_title": offering.course.title,
            "section_code": offering.section.code,
            "academic_year_code": offering.academic_year.code,
            "term_code": offering.term.code,
            "faculty_name": (
                offering_faculty_map[offering.id].full_name
                if offering.id in offering_faculty_map
                else "Unassigned Faculty"
            ),
        }
        for offering in sorted(
            offerings,
            key=lambda item: (
                item.course.code.casefold(),
                item.section.code.casefold(),
                item.campus.code.casefold(),
                item.id,
            ),
        )
    ]

    context = {
        "summary": summary,
        "submission_status_rows": submission_status_rows,
        "grade_distribution_rows": grade_distribution_rows,
        "period_fail_rows": period_fail_rows,
        "component_fail_rows": component_fail_rows,
        "detail_fail_rows": detail_fail_rows,
        "offering_rows": offering_rows,
        "campus_rows": campus_rows,
        "top_failing_offerings": top_failing_offerings,
        "campus_options": campus_options,
        "academic_year_options": academic_year_options,
        "term_options": term_options,
        "course_options": course_options,
        "selected_campus_id": selected_campus_id,
        "all_campuses_selected": all_campuses_selected,
        "selected_ay_id": selected_ay_id,
        "selected_term_id": selected_term_id,
        "selected_course_code": selected_course_code,
        "search_query": search_query,
        "filters_active": bool(
            all_campuses_selected
            or request.GET.get("campus_id")
            or selected_ay_id
            or selected_term_id
            or selected_course_code
            or search_query
        ),
    }
    context.update(_scope_context(request))
    return render(request, "admin_portal/grading/analytics.html", context)


def _require_academic_performance_insights(request):
    tenant_id = getattr(request, "scope", {}).get("tenant_id")
    if not tenant_id or not FeatureSettingsService.is_academic_performance_insights_enabled(
        tenant_id=tenant_id,
        default=False,
    ):
        raise Http404("Academic Performance Insights is not enabled.")


@portal_required("ADMIN")
@permission_required("grading_analytics.read")
@require_GET
def midterm_exam_performance_view(request):
    _require_academic_performance_insights(request)
    cycle_options = MidtermExamPerformanceReportService.cycle_options(request)
    selected_cycle = MidtermExamPerformanceReportService.selected_cycle(
        request,
        cycle_options=cycle_options,
    )
    report = MidtermExamPerformanceReportService.build_report(request, selected_cycle)
    restart_url = request.path + "?" + urlencode({
        "cycle_id": selected_cycle.pk if selected_cycle else "",
        "exam_period": MidtermExamPerformanceReportService.selected_exam_period(request),
        "course_code": report["selected_course_code"],
    })
    if request.headers.get("X-Midterm-Fragment") == "1":
        response = JsonResponse({
            "html": render_to_string("admin_portal/grading/_midterm_course_groups.html", report, request=request),
            "next_url": report["next_url"], "restart_url": restart_url,
            "total_rows": report["total_rows"],
        }, status=409 if report["restart_required"] else 200)
        response["Cache-Control"] = "no-store"
        return response
    response = render(
        request,
        "admin_portal/grading/midterm_exam_performance.html",
        {
            "cycle_options": cycle_options,
            "selected_cycle": selected_cycle,
            "restart_url": restart_url,
            **report,
        },
        status=409 if report["restart_required"] else 200,
    )
    response["Cache-Control"] = "no-store"
    return response


@portal_required("ADMIN")
@permission_required("grading_analytics.read")
@require_GET
def periodical_exam_top_performers_view(request, course_id):
    _require_academic_performance_insights(request)
    cycle = MidtermExamPerformanceReportService.selected_cycle(request)
    result = MidtermExamPerformanceReportService.top_performers(request, cycle, course_id)
    response = JsonResponse(result)
    response["Cache-Control"] = "no-store"
    return response


@portal_required("ADMIN")
@permission_required("grading_analytics.read")
def academic_performance_insights_view(request):
    _require_academic_performance_insights(request)
    filters = AcademicPerformanceInsightService.selected_filters(request)
    filter_options = AcademicPerformanceInsightService.get_filter_options(request, filters)
    comparison = AcademicPerformanceInsightService.get_course_section_comparison(request, filters)
    rows = comparison["rows"]
    student_review = AcademicPerformanceInsightService.get_students_for_review(
        request,
        filters,
        comparison=comparison,
    )
    if request.GET.get("export") in {"sections", "students"}:
        response = HttpResponse(content_type="text/csv")
        export_kind = request.GET["export"]
        response["Content-Disposition"] = f'attachment; filename="academic_performance_{export_kind}.csv"'
        writer = csv.writer(response)
        csv_number = lambda value: value if value is not None else ""
        report_scope = (
            "Limited to the first 100 authorized classes; narrow filters for a complete export."
            if comparison["limited"]
            else "Complete within the selected authorized scope."
        )
        if export_kind == "sections":
            writer.writerow([
                "Campus", "Academic Year", "Term", "Course", "Section", "Faculty", "Grading Period",
                "Template/Profile", "Formula", "Passing Threshold", "Active Enrollment", "Usable Computed Grades",
                "No Usable Grade", "Grade Coverage %", "Passing Count", "Passing Rate %", "Below Threshold Count",
                "Below Threshold Rate %", "Average", "Median", "Highest", "Lowest", "Readiness State", "Comparison Status",
                "Report Completeness",
            ])
            for row in rows:
                coverage = row["coverage"]
                context = row["grading_context"]
                writer.writerow([
                    csv_safe(row["campus"].code), csv_safe(row["offering"].academic_year.code), csv_safe(row["offering"].term.code),
                    csv_safe(row["course_code"]), csv_safe(row["section"]), csv_safe(row["faculty_name"]), csv_safe(row["period"].name),
                    csv_safe(f'{context["template_label"]} / {context["profile_label"]}'), csv_safe(context["formula_mode"]),
                    csv_number(coverage["passing_threshold"]), csv_number(coverage["active_enrollment_count"]), csv_number(coverage["computed_grade_count"]),
                    csv_number(coverage["no_grade_count"]), csv_number(coverage["coverage_rate"]), csv_number(coverage["passing_count"]), csv_number(coverage["passing_rate"]),
                    csv_number(coverage["below_threshold_count"]), csv_number(coverage["below_threshold_rate"]), csv_number(coverage["average"]),
                    csv_number(coverage["median"]), csv_number(coverage["highest"]), csv_number(coverage["lowest"]),
                    csv_safe(coverage["state"]), csv_safe(row["comparison_status"]), csv_safe(report_scope),
                ])
        else:
            writer.writerow([
                "Campus", "Academic Year", "Term", "Course", "Section", "Grading Period", "Student", "Student No.",
                "Current Grade", "Usable Computed Grade", "Passing Threshold", "Missing Records", "Advisory Label", "Indicators",
                "Report Completeness",
            ])
            for row in student_review["rows"]:
                offering = row["offering"]
                can_view_identity = _can_view_gradebook_student_identity(
                    request.user,
                    tenant_id=offering.tenant_id,
                    campus_id=offering.campus_id,
                )
                student_name = (
                    f'{row["student"].first_name} {row["student"].last_name}'.strip()
                    if can_view_identity
                    else _mask_student_name(row["student"])
                )
                student_no = (
                    row["student"].student_no
                    if can_view_identity
                    else _mask_student_number(row["student"].student_no)
                )
                writer.writerow([
                    csv_safe(offering.campus.code), csv_safe(offering.academic_year.code), csv_safe(offering.term.code),
                    csv_safe(row["course_code"]), csv_safe(row["section"]), csv_safe(row["period"].name),
                    csv_safe(student_name), csv_safe(student_no), csv_number(row["current_grade"]),
                    "Yes" if row["usable_grade"] else "No", csv_number(row["passing_threshold"]), csv_number(row["missing_output_count"]),
                    csv_safe(row["advisory_label"]), csv_safe("; ".join(row["indicators"])), csv_safe(report_scope),
                ])
        return response
    grades = [Decimal(row["class_average"]) for row in rows if row["class_average"] is not None]
    summary = {
        "sections": len(rows),
        "overall_average": (
            GradingGovernanceService._round(sum(grades, Decimal("0")) / Decimal(len(grades)))
            if grades
            else None
        ),
        "at_risk_count": sum(row["at_risk_count"] for row in rows),
        "missing_output_count": sum(row["missing_output_count"] for row in rows),
        "active_enrollment_count": sum(row["coverage"]["active_enrollment_count"] for row in rows),
        "computed_grade_count": sum(row["coverage"]["computed_grade_count"] for row in rows),
        "no_grade_count": sum(row["coverage"]["no_grade_count"] for row in rows),
    }
    paginator = Paginator(rows, 25)
    page_obj = paginator.get_page(request.GET.get("page"))
    page_query = request.GET.copy()
    page_query.pop("page", None)
    context = {
        "filters": filters,
        "filter_options": filter_options,
        "required_filters_present": AcademicPerformanceInsightService.required_filters_present(filters),
        "summary": summary,
        "rows": page_obj.object_list,
        "page_obj": page_obj,
        "page_query": page_query.urlencode(),
        "interpretation": AcademicPerformanceInsightService.get_report_interpretation(rows),
        "attention_panel": AcademicPerformanceInsightService.get_attention_panel(rows),
        "campus_rows": (
            AcademicPerformanceInsightService.get_campus_risk_summary(rows)
            if filter_options["role_scope"]["can_compare_campuses"]
            else []
        ),
        "limited": comparison["limited"],
        "selected_all_campuses": (request.GET.get("campus_id") or "").strip().lower() == "all",
        "student_review": student_review["rows"],
        "student_review_limited": student_review["limited"],
        "export_query": request.GET.urlencode(),
    }
    context.update(_scope_context(request))
    return render(request, "admin_portal/grading/academic_performance_insights.html", context)


@portal_required("ADMIN")
@permission_required("grading_analytics.read")
def academic_activity_consistency_view(request):
    _require_academic_performance_insights(request)
    filters = AcademicPerformanceInsightService.selected_filters(request)
    filter_options = AcademicPerformanceInsightService.get_filter_options(request, filters)
    comparison = AcademicPerformanceInsightService.get_activity_consistency_comparison(request, filters)
    rows = comparison["rows"]
    if request.GET.get("export") == "csv":
        response = HttpResponse(content_type="text/csv")
        response["Content-Disposition"] = 'attachment; filename="academic_activity_consistency.csv"'
        writer = csv.writer(response)
        report_scope = (
            "Limited to the first 100 authorized classes; narrow filters for a complete export."
            if comparison["limited"]
            else "Complete within the selected authorized scope."
        )
        writer.writerow([
            "Campus", "Academic Year", "Term", "Course", "Section", "Faculty", "Grading Period",
            "Active Enrollment", "Activity Count", "Missing Categories", "No Score Categories",
            "Category Missing Score Rates", "Concentrated Categories", "Review Status", "Report Completeness",
        ])
        for row in rows:
            writer.writerow([
                csv_safe(row["campus"].code), csv_safe(row["offering"].academic_year.code), csv_safe(row["offering"].term.code),
                csv_safe(row["course_code"]), csv_safe(row["section"]), csv_safe(row["faculty_name"]), csv_safe(row["period"].name),
                row["active_student_count"], row["total_activities"], csv_safe("; ".join(row["missing_components"])),
                csv_safe("; ".join(row["no_score_categories"])),
                csv_safe("; ".join(f"{name}: {rate}%" for name, rate in row["category_missing_score_rates"].items())),
                csv_safe("; ".join(row["concentrated_categories"])), csv_safe(row["consistency_status"]), csv_safe(report_scope),
            ])
        return response
    paginator = Paginator(rows, 25)
    page_obj = paginator.get_page(request.GET.get("page"))
    page_query = request.GET.copy()
    page_query.pop("page", None)
    context = {
        "filters": filters,
        "filter_options": filter_options,
        "required_filters_present": AcademicPerformanceInsightService.required_filters_present(filters),
        "rows": page_obj.object_list,
        "page_obj": page_obj,
        "page_query": page_query.urlencode(),
        "interpretation": AcademicPerformanceInsightService.get_activity_interpretation(
            rows,
            has_unmatched_sections=comparison.get("has_unmatched_sections", False),
        ),
        "limited": comparison["limited"],
        "selected_all_campuses": (request.GET.get("campus_id") or "").strip().lower() == "all",
        "export_query": request.GET.urlencode(),
    }
    context.update(_scope_context(request))
    return render(request, "admin_portal/grading/academic_activity_consistency.html", context)


@portal_required("ADMIN")
@permission_required("grading_analytics.read")
def academic_performance_section_detail_view(request, offering_id, period_code):
    _require_academic_performance_insights(request)
    filters = AcademicPerformanceInsightService.selected_filters(request)
    filters["academic_year_id"] = None
    filters["term_id"] = None
    filters["period_code"] = period_code
    offering = get_object_or_404(
        AcademicPerformanceInsightService.get_scoped_offerings(
            request,
            filters,
            apply_required_filters=False,
        ),
        id=offering_id,
    )
    period = AcademicPerformanceInsightService._period_for_offering(offering, period_code)
    if not period:
        raise Http404("The grading period is not available for this class.")
    comparison_filters = {
        "academic_year_id": offering.academic_year_id,
        "term_id": offering.term_id,
        "period_code": period.code,
        "campus_id": offering.campus_id,
        "department_id": offering.department_id,
        "course_code": offering.course.code,
        "faculty_id": None,
    }
    comparison = AcademicPerformanceInsightService.get_course_section_comparison(
        request,
        comparison_filters,
    )
    context = AcademicPerformanceInsightService.get_section_detail(
        offering,
        period,
        comparison["rows"],
    )
    next_url = (request.GET.get("next") or "").strip()
    insights_url = reverse("admin_portal:academic_performance_insights")
    activity_consistency_base_url = reverse("admin_portal:academic_activity_consistency")
    allowed_return_paths = (insights_url, activity_consistency_base_url)
    if not (
        next_url
        and url_has_allowed_host_and_scheme(
            url=next_url,
            allowed_hosts={request.get_host()},
            require_https=request.is_secure(),
        )
        and next_url.startswith(allowed_return_paths)
    ):
        next_url = insights_url
    consistency_query = urlencode(
        {
            "academic_year_id": offering.academic_year_id,
            "term_id": offering.term_id,
            "period_code": period.code,
            "campus_id": offering.campus_id,
            "department_id": offering.department_id,
            "course_code": offering.course.code,
        }
    )
    context.update(
        {
            "back_url": next_url,
            "activity_consistency_url": (
                f"{activity_consistency_base_url}?{consistency_query}"
            ),
        }
    )
    context.update(_scope_context(request))
    return render(request, "admin_portal/grading/academic_performance_section_detail.html", context)


@portal_required("ADMIN")
@permission_required("academic_interventions.monitor")
@require_GET
def academic_intervention_monitor_view(request):
    cases = AcademicInterventionMonitoringService.filtered_cases(request)
    summary = AcademicInterventionMonitoringService.summary(cases)
    paginator = Paginator(cases, 30)
    page_obj = paginator.get_page(request.GET.get("page"))
    context = {
        "title": "Student Academic Intervention Tracking",
        "cases": page_obj,
        "summary": summary,
        "status_choices": AcademicInterventionCase.ReviewStatus.choices,
        "decision_choices": AcademicInterventionCase.Decision.choices,
    }
    context.update(_scope_context(request))
    return render(request, "admin_portal/interventions/monitor.html", context)


@portal_required("ADMIN")
@permission_required("academic_interventions.monitor")
@require_GET
def academic_intervention_monitor_detail_view(request, case_id):
    case = get_object_or_404(AcademicInterventionMonitoringService.filtered_cases(request), pk=case_id)
    AcademicInterventionAuthorizationService.require_admin_monitor(request=request, case=case)
    AuditService.log_event(
        action="ACADEMIC_INTERVENTION_ADMIN_VIEW",
        portal="ADMIN",
        entity_type="AcademicInterventionCase",
        entity_id=case.id,
        actor=request.user,
        tenant=case.tenant,
        campus=case.campus,
        request=request,
    )
    context = {
        "title": "Academic Intervention Record",
        "case": case,
        "actions": case.actions.all(),
        "follow_ups": case.follow_ups.select_related("action").all(),
        "decision_revisions": case.decision_revisions.select_related("decided_by", "supersedes").all(),
    }
    context.update(_scope_context(request))
    return render(request, "admin_portal/interventions/detail.html", context)


@never_cache
@portal_required("ADMIN")
@permission_required("grade_distribution_monitor.read")
@require_http_methods(["GET", "POST"])
def grade_distribution_monitor_view(request):
    # POST is explicit Apply. GET page/bookmark/refresh always renders the shell;
    # signed continuation endpoints may read an already applied selection.
    if request.method == "POST":
        request.GET = request.POST.copy()
    if request.GET.get("options") == "1":
        from apps.admin_portal.grade_distribution_selection import MonitorSelection
        selection = MonitorSelection(request)
        if selection.errors:
            return JsonResponse({"errors": selection.errors}, status=400)
        options = selection.options
        return JsonResponse({key: options[key] for key in ("faculty", "departments")} | {
            "terms": [{"id": t.id, "label": f"{t.academic_year.code} / {t.name}"} for t in options["terms"]]
        })
    exporting = request.GET.get("export") in ("xlsx", "csv")
    asynchronous = request.GET.get("results") == "1"
    from apps.admin_portal.grade_distribution_intent import consume_manual_intent, issue_manual_intent
    replayed = request.method == "POST" and not asynchronous and not consume_manual_intent(request)
    shell = replayed or not (request.method == "POST" or exporting or asynchronous)
    context = GradeDistributionMonitorService.build_context(request, shell=shell)
    if replayed:
        context["errors"].append("This form was already submitted or expired. Click Apply Filters again.")
    context["manual_intent"] = issue_manual_intent(request)
    campus_choices = {str(c.pk) for c in context["filter_options"]["campuses"]}
    if not campus_choices:
        raise PermissionDenied("An authorized monitor campus is required.")
    from django.utils.html import format_html_join
    from django.http import QueryDict
    from django.middleware.csrf import get_token
    context["csrf_token"] = get_token(request)
    context["continuation_inputs"] = format_html_join("", '<input type="hidden" name="{}" value="{}">',
        QueryDict(context["page_query"]).items())
    if request.GET.get("export") in ("xlsx", "csv"):
        if context["errors"] or not context["searched"]:
            return JsonResponse({"errors": context["errors"] or ["Apply Filters before exporting."]}, status=400)
        from apps.admin_portal.grade_distribution_export import grade_distribution_workbook
        try:
            workbook = grade_distribution_workbook(context["rows"], range_heading=context["range_label"])
        except ValidationError as exc:
            return JsonResponse({"errors": exc.messages}, status=400)
        response = HttpResponse(workbook,
            content_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")
        response["Content-Disposition"] = 'attachment; filename="grade_distribution_monitor.xlsx"'
        response["Cache-Control"] = "private, no-store"
        return response
    if asynchronous:
        query = context["page_query"]
        if query and context["page_obj"] and context["page_obj"].number > 1:
            query += "&page=" + str(context["page_obj"].number)
        return JsonResponse({
            "html": render_to_string("admin_portal/grading/_grade_distribution_results.html", context),
            "errors": context["errors"], "selected": context["selected"], "manual_intent": context["manual_intent"],
            "url": request.path + ("?" + query if query else ""),
        }, status=400 if context["errors"] else 200)
    context["default_campus_id"] = str(getattr(request, "scope", {}).get("campus_id") or "all")
    context.update(_scope_context(request))
    return render(request, "admin_portal/grading/grade_distribution_monitor.html", context)


@never_cache
@portal_required("ADMIN")
@permission_required("grade_distribution_monitor.read")
@require_GET
def grade_distribution_monitor_detail_view(request, offering_id, period_id):
    try:
        row = GradeDistributionMonitorService.detail(request, offering_id, period_id)
    except ValidationError as exc:
        return JsonResponse({"errors": exc.messages}, status=400)
    if row is None:
        return JsonResponse({"errors": ["Class or saved physical period is unavailable in this search."]}, status=404)
    return JsonResponse(row)


@portal_required("ADMIN")
def admin_guide_view(request):
    tenant_id = getattr(request, "scope", {}).get("tenant_id") or getattr(request.user, "default_tenant_id", None)
    requested_view = (request.GET.get("view") or "").strip().lower()
    use_role_based_guide = FeatureSettingsService.is_role_based_help_guide_enabled(
        tenant_id=tenant_id,
        default=True,
    )
    if requested_view == "full":
        use_role_based_guide = False
    elif requested_view == "practical":
        use_role_based_guide = True

    if not use_role_based_guide:
        context = {
            "title": "Full Admin Portal Guide",
            "show_production_incident_response": _user_has_role_code(request.user, "SUPER_ADMIN")
            or request.user.is_superuser,
        }
        context.update(_scope_context(request))
        return render(request, "admin_portal/guide.html", context)

    campus_id = getattr(request, "scope", {}).get("campus_id") or getattr(request.user, "default_campus_id", None)
    context = {
        "title": "Admin Portal Practical Guide",
        "help_sections": build_admin_help_sections(
            user=request.user,
            tenant_id=tenant_id,
            campus_id=campus_id,
        ),
    }
    context.update(_scope_context(request))
    return render(request, "admin_portal/guide_role_based.html", context)


def _csv_safe(value):
    return csv_safe(value)


def _faculty_feedback_scoped_queryset(request):
    tenant_ids = list(AdminScopeService.scoped_tenants(request).values_list("id", flat=True))
    campus_ids = list(AdminScopeService.scoped_campuses(request).values_list("id", flat=True))
    queryset = (
        FacultyFeedback.objects.select_related("faculty_user", "tenant", "campus")
        .filter(tenant_id__in=tenant_ids)
        .order_by("-created_at", "-id")
    )
    if not request.user.is_superuser:
        queryset = queryset.filter(Q(campus__isnull=True) | Q(campus_id__in=campus_ids))
    return queryset


def _faculty_feedback_filtered_queryset(request):
    queryset = _faculty_feedback_scoped_queryset(request)
    scoped_tenant_ids = set(AdminScopeService.scoped_tenants(request).values_list("id", flat=True))
    scoped_campus_ids = set(AdminScopeService.scoped_campuses(request).values_list("id", flat=True))

    tenant_id = request.GET.get("tenant_id")
    if tenant_id:
        try:
            tenant_id_int = int(tenant_id)
        except (TypeError, ValueError):
            tenant_id_int = None
        queryset = queryset.filter(tenant_id=tenant_id_int) if tenant_id_int in scoped_tenant_ids else queryset.none()

    campus_id = request.GET.get("campus_id")
    if campus_id:
        try:
            campus_id_int = int(campus_id)
        except (TypeError, ValueError):
            campus_id_int = None
        queryset = queryset.filter(campus_id=campus_id_int) if campus_id_int in scoped_campus_ids else queryset.none()

    rating = request.GET.get("rating")
    if rating in FacultyFeedback.Rating.values:
        queryset = queryset.filter(rating=rating)

    date_from = parse_date(request.GET.get("date_from") or "")
    if date_from:
        queryset = queryset.filter(created_at__date__gte=date_from)
    date_to = parse_date(request.GET.get("date_to") or "")
    if date_to:
        queryset = queryset.filter(created_at__date__lte=date_to)

    faculty_q = (request.GET.get("faculty_q") or "").strip()
    if faculty_q:
        queryset = queryset.filter(
            Q(faculty_user__username__icontains=faculty_q)
            | Q(faculty_user__email__icontains=faculty_q)
            | Q(faculty_user__first_name__icontains=faculty_q)
            | Q(faculty_user__last_name__icontains=faculty_q)
        )

    feature_code = (request.GET.get("feature_code") or "").strip()
    if feature_code:
        queryset = queryset.filter(feature_code=feature_code[:80])

    has_suggestion = request.GET.get("has_suggestion")
    if has_suggestion == "yes":
        queryset = queryset.exclude(suggestion="")
    elif has_suggestion == "no":
        queryset = queryset.filter(suggestion="")
    return queryset


def _faculty_feedback_summary(queryset):
    totals = queryset.aggregate(
        total=Count("id"),
        happy=Count("id", filter=Q(rating=FacultyFeedback.Rating.HAPPY)),
        neutral=Count("id", filter=Q(rating=FacultyFeedback.Rating.NEUTRAL)),
        sad=Count("id", filter=Q(rating=FacultyFeedback.Rating.SAD)),
        with_suggestion=Count("id", filter=~Q(suggestion="")),
    )
    total = totals["total"] or 0
    happy = totals["happy"] or 0
    totals["positive_percentage"] = round((happy / total) * 100, 1) if total else 0
    return totals


def _faculty_feedback_filter_summary(request):
    keys = ["tenant_id", "campus_id", "rating", "date_from", "date_to", "faculty_q", "feature_code", "has_suggestion"]
    return {key: request.GET.get(key) for key in keys if request.GET.get(key)}


def _faculty_feedback_export_response(request, queryset):
    AuditService.log_event(
        action="FACULTY_FEEDBACK_CSV_EXPORTED",
        portal="ADMIN",
        entity_type="FacultyFeedback",
        actor=request.user,
        metadata={"filters": _faculty_feedback_filter_summary(request), "row_count": queryset.count()},
        request=request,
    )
    response = HttpResponse(content_type="text/csv")
    response["Content-Disposition"] = 'attachment; filename="faculty_feedback.csv"'
    response["Cache-Control"] = "no-store, no-cache, must-revalidate, max-age=0"
    response["Pragma"] = "no-cache"
    writer = csv.writer(response)
    writer.writerow(
        [
            "submitted_at",
            "rating",
            "suggestion",
            "faculty_user_id",
            "faculty_name",
            "faculty_email",
            "tenant_code",
            "campus_code",
            "route_name",
            "page_path",
            "feature_code",
            "app_version",
        ]
    )
    for feedback in queryset:
        writer.writerow(
            [
                feedback.created_at.isoformat(),
                feedback.rating,
                _csv_safe(feedback.suggestion),
                feedback.faculty_user_id,
                _csv_safe(feedback.faculty_user.full_name),
                _csv_safe(feedback.faculty_user.email),
                _csv_safe(feedback.tenant.code),
                _csv_safe(feedback.campus.code if feedback.campus else ""),
                _csv_safe(feedback.route_name),
                _csv_safe(feedback.page_path),
                _csv_safe(feedback.feature_code),
                _csv_safe(feedback.app_version),
            ]
        )
    return response


@never_cache
@portal_required("ADMIN")
@permission_required("faculty_feedback.read")
def faculty_feedback_dashboard_view(request):
    queryset = _faculty_feedback_filtered_queryset(request)
    if request.GET.get("export") == "csv":
        if not PermissionService.has_permission(
            request.user,
            "faculty_feedback.export",
            tenant_id=getattr(request, "scope", {}).get("tenant_id"),
            campus_id=getattr(request, "scope", {}).get("campus_id"),
        ):
            return HttpResponseForbidden("You do not have permission to export faculty feedback.")
        return _faculty_feedback_export_response(request, queryset)

    if request.method == "GET":
        AuditService.log_event(
            action="FACULTY_FEEDBACK_DASHBOARD_ACCESSED",
            portal="ADMIN",
            entity_type="FacultyFeedback",
            actor=request.user,
            metadata={"filters": _faculty_feedback_filter_summary(request)},
            request=request,
        )

    feature_options = sorted(
        {
            (code, feature_for_route(feedback_route)[1] if feedback_route else code.replace("_", " ").title())
            for code, feedback_route in queryset.exclude(feature_code="")
            .values_list("feature_code", "route_name")
            .distinct()
        },
        key=lambda item: item[1],
    )
    page_obj = _get_page(request, queryset, per_page=25)
    context = {
        "summary": _faculty_feedback_summary(queryset),
        "page_obj": page_obj,
        "feedback_rows": page_obj.object_list,
        "rating_choices": FacultyFeedback.Rating.choices,
        "tenant_options": AdminScopeService.active_scoped_tenants(request),
        "campus_options": AdminScopeService.active_scoped_campuses(request),
        "feature_options": feature_options,
        "selected": {
            "tenant_id": request.GET.get("tenant_id", ""),
            "campus_id": request.GET.get("campus_id", ""),
            "rating": request.GET.get("rating", ""),
            "date_from": request.GET.get("date_from", ""),
            "date_to": request.GET.get("date_to", ""),
            "faculty_q": request.GET.get("faculty_q", ""),
            "feature_code": request.GET.get("feature_code", ""),
            "has_suggestion": request.GET.get("has_suggestion", ""),
        },
        "export_query": request.GET.copy(),
    }
    context["export_query"]["export"] = "csv"
    context.update(_scope_context(request))
    return render(request, "admin_portal/tools/faculty_feedback.html", context)


@never_cache
@portal_required("ADMIN")
@permission_required("tenant_data_export.execute")
def tenant_data_export_view(request):
    tenant_qs = AdminScopeService.active_scoped_tenants(request)
    start_form = TenantDataExportStartForm(
        request.POST if request.method == "POST" and request.POST.get("action") == "start" else None,
        tenant_queryset=tenant_qs,
    )
    otp_form = TenantDataExportOtpForm(
        request.POST if request.method == "POST" and request.POST.get("action") == "verify_otp" else None
    )
    active_challenge = None

    if request.method == "GET":
        AuditService.log_event(
            action="TENANT_EXPORT_PAGE_ACCESSED",
            portal="ADMIN",
            entity_type="TenantDataExport",
            actor=request.user,
            tenant=getattr(request, "scope", {}).get("tenant_id"),
            request=request,
        )

    if request.method == "POST":
        action = request.POST.get("action")
        if action == "start" and start_form.is_valid():
            tenant = start_form.cleaned_data["tenant"]
            if not tenant_qs.filter(id=tenant.id).exists():
                raise PermissionDenied("Selected tenant is outside your authorized scope.")
            result = TenantDataExportChallengeService.start_challenge(
                request=request,
                user=request.user,
                tenant=tenant,
                password=start_form.cleaned_data["password"],
            )
            if result.success:
                active_challenge = result.challenge
                otp_form = TenantDataExportOtpForm(initial={"challenge_token": active_challenge.token})
                messages.success(request, "Password verified. A verification code was sent to your account email.")
            else:
                messages.error(request, result.message)
        elif action == "resend":
            token = request.POST.get("challenge_token")
            try:
                result = TenantDataExportChallengeService.resend(request=request, user=request.user, token=token)
            except PermissionDenied as exc:
                raise PermissionDenied("Invalid export verification challenge.") from exc
            active_challenge = result.challenge
            if active_challenge:
                otp_form = TenantDataExportOtpForm(initial={"challenge_token": active_challenge.token})
            if result.success:
                messages.success(request, "A new verification code was sent. The previous code is no longer valid.")
            else:
                messages.error(request, result.message)
        elif action == "verify_otp" and otp_form.is_valid():
            token = otp_form.cleaned_data["challenge_token"]
            try:
                result = TenantDataExportChallengeService.verify_otp(
                    request=request,
                    user=request.user,
                    token=token,
                    code=otp_form.cleaned_data["otp_code"],
                )
            except PermissionDenied as exc:
                raise PermissionDenied("Invalid export verification challenge.") from exc
            if result.success:
                try:
                    return TenantSQLiteExportService.create_download_response(
                        request=request,
                        challenge=result.challenge,
                    )
                except ValidationError as exc:
                    messages.error(request, str(exc))
                    active_challenge = result.challenge
            else:
                active_challenge = result.challenge
                if active_challenge:
                    otp_form = TenantDataExportOtpForm(initial={"challenge_token": active_challenge.token})
                messages.error(request, result.message)

    if active_challenge is None:
        token = request.POST.get("challenge_token") if request.method == "POST" else None
        if token:
            try:
                active_challenge = TenantDataExportChallengeService.get_user_challenge(user=request.user, token=token)
                otp_form = TenantDataExportOtpForm(initial={"challenge_token": active_challenge.token})
            except PermissionDenied:
                active_challenge = None

    cooldown_seconds = 0
    if active_challenge and active_challenge.last_sent_at:
        cooldown_until = active_challenge.last_sent_at + timedelta(
            seconds=TenantDataExportChallengeService.RESEND_COOLDOWN_SECONDS
        )
        cooldown_seconds = max(0, int((cooldown_until - timezone.now()).total_seconds()))

    context = {
        "start_form": start_form,
        "otp_form": otp_form,
        "active_challenge": active_challenge,
        "masked_email": TenantDataExportChallengeService.masked_email(active_challenge.sent_to_email)
        if active_challenge
        else "",
        "cooldown_seconds": cooldown_seconds,
        "otp_expiry_minutes": TenantDataExportChallengeService.OTP_EXPIRY_MINUTES,
        "max_otp_attempts": TenantDataExportChallengeService.MAX_OTP_ATTEMPTS,
        "max_resends": TenantDataExportChallengeService.MAX_RESENDS,
    }
    context.update(_scope_context(request))
    return render(request, "admin_portal/tools/tenant_data_export.html", context)


@portal_required("ADMIN")
@permission_required("grading_templates.read")
def grading_setup_guide_view(request):
    context = {
        "title": "Grading Template Setup Guide",
    }
    context.update(_scope_context(request))
    return render(request, "admin_portal/grading/grading_setup_guide.html", context)


def _lock_academic_scope_on_post(view):
    """Validate and write the selected scope or its catalogue under one lock."""
    write = active_scope_write(view)

    @wraps(view)
    def wrapped(request, *args, **kwargs):
        handler = write if request.method == "POST" else view
        return handler(request, *args, **kwargs)

    return wrapped


@portal_required("ADMIN")
@permission_required("system_settings.update")
@_lock_academic_scope_on_post
def active_academic_term_settings_view(request):
    tenant_id = getattr(request, "scope", {}).get("tenant_id")
    if not tenant_id:
        messages.error(request, "Select a tenant scope first.")
        return _redirect_back_or_default(request, "admin_portal:dashboard")

    ay_queryset = AdminScopeService.scoped_academic_years(request).filter(tenant_id=tenant_id).order_by("-start_date")
    term_queryset = (
        AdminScopeService.scoped_terms(request)
        .filter(tenant_id=tenant_id)
        .select_related("academic_year")
        .order_by("-academic_year__start_date", "sequence_no")
    )
    active_ay, active_term = AcademicGovernanceService.resolve_active_scope(tenant_id=tenant_id)

    form = ActiveAcademicTermSettingForm(
        request.POST or None,
        academic_year_queryset=ay_queryset,
        term_queryset=term_queryset,
        initial={
            "active_academic_year": active_ay.id if active_ay else None,
            "active_term": active_term.id if active_term else None,
        },
    )
    _style_form(form)
    if request.method == "POST" and form.is_valid():
        before = {
            "active_academic_year_code": active_ay.code if active_ay else None,
            "active_term_code": active_term.code if active_term else None,
        }
        selected_ay = form.cleaned_data.get("active_academic_year")
        selected_term = form.cleaned_data.get("active_term")
        AcademicGovernanceService.set_active_scope(
            tenant_id=tenant_id,
            academic_year=selected_ay,
            term=selected_term,
        )
        after = {
            "active_academic_year_code": selected_ay.code if selected_ay else None,
            "active_term_code": selected_term.code if selected_term else None,
        }
        AuditService.log_event(
            action="UPDATE_SYSTEM_SETTING",
            portal="ADMIN",
            entity_type="SystemSetting",
            entity_id=f"tenant:{tenant_id}:active-academic-scope",
            actor=request.user,
            tenant=tenant_id,
            campus=getattr(request, "scope", {}).get("campus_id"),
            before_data=before,
            after_data=after,
            metadata={
                "setting_keys": [
                    AcademicGovernanceService.ACTIVE_AY_KEY,
                    AcademicGovernanceService.ACTIVE_TERM_KEY,
                ],
            },
            request=request,
        )
        if selected_ay and selected_term:
            messages.success(
                request,
                f"Active academic scope set to {selected_ay.code} / {selected_term.code}.",
            )
        else:
            messages.success(request, "Active academic scope cleared. Faculty view will not auto-archive by term.")
        return _redirect_back_or_default(request, "admin_portal:active_academic_term_settings")

    context = {
        "form": form,
        "title": "Active Academic Scope",
    }
    context.update(_scope_context(request))
    return render(request, "admin_portal/shared/form_page.html", context)


@portal_required("ADMIN")
@permission_required("system_settings.update")
def active_grading_period_settings_view(request):
    tenant_id = getattr(request, "scope", {}).get("tenant_id")
    if not tenant_id:
        messages.error(request, "Select a tenant scope first.")
        return _redirect_back_or_default(request, "admin_portal:dashboard")

    campus_queryset = AdminScopeService.scoped_campuses(request).filter(tenant_id=tenant_id).order_by("name")
    term_queryset = (
        AdminScopeService.scoped_terms(request)
        .filter(tenant_id=tenant_id)
        .select_related("academic_year")
        .order_by("-academic_year__start_date", "sequence_no", "name")
    )
    scope_campus_id = getattr(request, "scope", {}).get("campus_id")
    _active_ay, active_term = AcademicGovernanceService.resolve_active_scope(tenant_id=tenant_id)
    selected_campus_id = _safe_int(request.GET.get("campus_id")) or scope_campus_id
    selected_term_id = _safe_int(request.GET.get("term_id")) or (active_term.id if active_term else None)
    selected_campus = campus_queryset.filter(id=selected_campus_id).first()
    selected_term = term_queryset.filter(id=selected_term_id).first()

    period_queryset = TenantTermGradingPeriod.objects.none()
    period_catalog_queryset = TenantTermGradingPeriod.objects.none()
    if selected_term:
        period_queryset = AcademicGovernanceService.get_term_grading_periods(
            tenant_id=tenant_id,
            term_id=selected_term.id,
        )
        period_catalog_queryset = AcademicGovernanceService.get_term_grading_period_catalog(
            tenant_id=tenant_id,
            term_id=selected_term.id,
        )

    active_setting = None
    if selected_campus and selected_term:
        active_setting = AcademicGovernanceService.resolve_active_grading_period(
            tenant_id=tenant_id,
            campus_id=selected_campus.id,
            term_id=selected_term.id,
            now=timezone.now(),
        )

    auto_advance_enabled = AcademicGovernanceService.is_active_grading_period_auto_advance_enabled(
        tenant_id=tenant_id,
        default=True,
    )

    active_form = ActiveGradingPeriodSettingForm(
        prefix="active",
        campus_queryset=campus_queryset,
        term_queryset=term_queryset,
        period_queryset=period_queryset,
        initial={
            "campus": selected_campus.id if selected_campus else None,
            "term": selected_term.id if selected_term else None,
            "period": active_setting.period_id if active_setting else None,
            "remarks": active_setting.remarks if active_setting else None,
            "auto_advance_enabled": auto_advance_enabled,
        },
    )
    period_form = TenantTermGradingPeriodForm(prefix="period")
    _style_form(active_form)
    _style_form(period_form)

    if request.method == "POST":
        action = request.POST.get("form_action")
        if action == "save_active_period":
            active_form = ActiveGradingPeriodSettingForm(
                request.POST,
                prefix="active",
                campus_queryset=campus_queryset,
                term_queryset=term_queryset,
                period_queryset=AcademicGovernanceService.get_term_grading_periods(
                    tenant_id=tenant_id,
                    term_id=_safe_int(request.POST.get("active-term")),
                ),
            )
            _style_form(active_form)
            if active_form.is_valid():
                selected_campus = active_form.cleaned_data["campus"]
                selected_term = active_form.cleaned_data["term"]
                selected_period = active_form.cleaned_data.get("period")
                auto_advance_enabled = active_form.cleaned_data.get("auto_advance_enabled", False)
                with transaction.atomic():
                    lock_grading_terms({selected_term.pk})
                    current_setting = AcademicGovernanceService.resolve_active_grading_period(
                        tenant_id=tenant_id,
                        campus_id=selected_campus.id,
                        term_id=selected_term.id,
                        now=timezone.now(),
                    )
                    before = {
                        "campus_code": selected_campus.code,
                        "term_code": selected_term.code,
                        "active_period_code": current_setting.period.code if current_setting else None,
                        "auto_advance_enabled": AcademicGovernanceService.is_active_grading_period_auto_advance_enabled(
                            tenant_id=tenant_id,
                            default=True,
                        ),
                    }
                    AcademicGovernanceService.set_active_grading_period_auto_advance_enabled(
                        tenant_id=tenant_id,
                        enabled=auto_advance_enabled,
                    )
                    setting = AcademicGovernanceService.set_active_grading_period(
                        tenant_id=tenant_id,
                        campus=selected_campus,
                        term=selected_term,
                        period=selected_period,
                        actor=request.user,
                        remarks=active_form.cleaned_data.get("remarks"),
                        auto_advanced_from_deadline=False,
                    )
                    after = {
                        "campus_code": selected_campus.code,
                        "term_code": selected_term.code,
                        "active_period_code": setting.period.code if setting else None,
                        "auto_advance_enabled": auto_advance_enabled,
                    }
                    AuditService.log_event(
                        action="UPDATE_SYSTEM_SETTING",
                        portal="ADMIN",
                        entity_type="ActiveGradingPeriodSetting",
                        entity_id=f"tenant:{tenant_id}:campus:{selected_campus.id}:term:{selected_term.id}",
                        actor=request.user,
                        tenant=tenant_id,
                        campus=selected_campus.id,
                        before_data=before,
                        after_data=after,
                        metadata={
                            "setting_keys": [AcademicGovernanceService.ACTIVE_GRADING_PERIOD_AUTO_ADVANCE_KEY],
                        },
                        request=request,
                    )
                if setting:
                    messages.success(
                        request,
                        f"Active grading period set to {setting.period.name} ({setting.period.code}) for {selected_campus.code} / {selected_term.code}.",
                    )
                else:
                    messages.success(request, "Active grading period cleared for the selected campus and term.")
                return redirect(
                    f"{reverse('admin_portal:active_grading_period_settings')}?{urlencode({'campus_id': selected_campus.id, 'term_id': selected_term.id})}"
                )
        elif action == "add_period":
            period_form = TenantTermGradingPeriodForm(request.POST, prefix="period")
            _style_form(period_form)
            selected_term = term_queryset.filter(id=_safe_int(request.POST.get("selected_term_id"))).first()
            selected_campus = campus_queryset.filter(id=_safe_int(request.POST.get("selected_campus_id"))).first() or selected_campus
            if not selected_term:
                messages.error(request, "Select a term first before adding a grading period.")
            elif period_form.is_valid():
                period_row = period_form.save(commit=False)
                period_row.tenant_id = tenant_id
                period_row.term = selected_term
                with transaction.atomic():
                    lock_grading_terms({selected_term.pk})
                    duplicate_exists = TenantTermGradingPeriod.objects.filter(
                        tenant_id=tenant_id,
                        term=selected_term,
                        code__iexact=period_row.code,
                    ).exclude(id=period_row.id).exists()
                    if duplicate_exists:
                        period_form.add_error("code", "This period code already exists for the selected term.")
                    else:
                        period_row.save()
                        AuditService.log_event(
                            action="CREATE",
                            portal="ADMIN",
                            entity_type="TenantTermGradingPeriod",
                            entity_id=period_row.id,
                            actor=request.user,
                            tenant=tenant_id,
                            campus=selected_campus.id if selected_campus else None,
                            after_data=model_before_after(period_row),
                            request=request,
                        )
                        messages.success(
                            request,
                            f"Grading period {period_row.name} ({period_row.code}) added for {selected_term.code}.",
                        )
                        redirect_params = {"term_id": selected_term.id}
                        if selected_campus:
                            redirect_params["campus_id"] = selected_campus.id
                        return redirect(f"{reverse('admin_portal:active_grading_period_settings')}?{urlencode(redirect_params)}")
        elif action == "seed_standard_periods":
            selected_term = term_queryset.filter(id=_safe_int(request.POST.get("selected_term_id"))).first()
            selected_campus = campus_queryset.filter(id=_safe_int(request.POST.get("selected_campus_id"))).first() or selected_campus
            if not selected_term:
                messages.error(request, "Select a term first before loading the standard period set.")
            else:
                created_rows = AcademicGovernanceService.seed_standard_term_periods(
                    tenant_id=tenant_id,
                    term=selected_term,
                )
                if created_rows:
                    messages.success(
                        request,
                        f"Loaded {len(created_rows)} standard grading period(s) for {selected_term.code}.",
                    )
                else:
                    messages.info(request, "All standard grading periods already exist for the selected term.")
                redirect_params = {"term_id": selected_term.id}
                if selected_campus:
                    redirect_params["campus_id"] = selected_campus.id
                return redirect(f"{reverse('admin_portal:active_grading_period_settings')}?{urlencode(redirect_params)}")
        elif action == "toggle_period":
            period_row = get_object_or_404(
                TenantTermGradingPeriod,
                id=_safe_int(request.POST.get("period_id")),
                tenant_id=tenant_id,
            )
            with transaction.atomic():
                lock_grading_terms({period_row.term_id})
                period_row.refresh_from_db()
                before = model_before_after(period_row)
                period_row.is_active = not period_row.is_active
                period_row.save(update_fields=["is_active", "updated_at"])
                AuditService.log_event(
                    action="UPDATE",
                    portal="ADMIN",
                    entity_type="TenantTermGradingPeriod",
                    entity_id=period_row.id,
                    actor=request.user,
                    tenant=tenant_id,
                    campus=_safe_int(request.POST.get("selected_campus_id")),
                    before_data=before,
                    after_data=model_before_after(period_row),
                    request=request,
                )
            messages.success(
                request,
                f"Grading period {period_row.name} is now {'active' if period_row.is_active else 'inactive'}.",
            )
            redirect_params = {"term_id": period_row.term_id}
            selected_campus_id = _safe_int(request.POST.get("selected_campus_id"))
            if selected_campus_id:
                redirect_params["campus_id"] = selected_campus_id
            return redirect(f"{reverse('admin_portal:active_grading_period_settings')}?{urlencode(redirect_params)}")

    active_period_rows = list(period_catalog_queryset)
    active_period_count = sum(1 for row in active_period_rows if row.is_active)
    next_period = None
    if active_setting:
        next_period = (
            TenantTermGradingPeriod.objects.filter(
                tenant_id=tenant_id,
                term_id=selected_term.id,
                is_active=True,
                sequence_no__gt=active_setting.period.sequence_no,
            )
            .order_by("sequence_no", "id")
            .first()
        )

    context = {
        "title": "Active Grading Period",
        "active_form": active_form,
        "period_form": period_form,
        "campus_options": campus_queryset,
        "term_options": term_queryset,
        "selected_campus": selected_campus,
        "selected_term": selected_term,
        "active_setting": active_setting,
        "active_period_rows": active_period_rows,
        "active_period_count": active_period_count,
        "next_period": next_period,
        "auto_advance_enabled": auto_advance_enabled,
    }
    context.update(_scope_context(request))
    return render(request, "admin_portal/tools/active_grading_period.html", context)


@portal_required("ADMIN")
@permission_required("grading_governance_settings.update")
def correction_governance_settings_view(request):
    tenant_id = getattr(request, "scope", {}).get("tenant_id")
    if not tenant_id:
        messages.error(request, "Select a tenant scope first.")
        return _redirect_back_or_default(request, "admin_portal:dashboard")

    current_correction_mode = GradingGovernanceService.get_correction_mode(tenant_id=tenant_id)
    tenant_obj = Tenant.objects.filter(id=tenant_id).first()
    department_qs = AdminScopeService.active_scoped_departments(request).filter(tenant_id=tenant_id)
    role_qs = Role.objects.filter(is_active=True).order_by("name")
    campus_qs = AdminScopeService.active_scoped_campuses(request).filter(tenant_id=tenant_id)
    academic_year_qs = AdminScopeService.active_scoped_academic_years(request).filter(tenant_id=tenant_id)
    term_qs = AdminScopeService.active_scoped_terms(request).filter(tenant_id=tenant_id)
    grading_period_qs = GradingTemplatePeriod.objects.filter(
        id__in=[
            period.id
            for period in GradingGovernanceService.eligible_configurable_correction_periods(tenant_id=tenant_id)
        ]
    ).select_related("template")

    mode_form = CorrectionGovernanceSettingForm(
        initial={
            "correction_mode": current_correction_mode,
        },
        prefix="mode",
    )
    edit_route_id = request.GET.get("edit_route")
    edit_route = None
    if edit_route_id:
        edit_route = CorrectionApprovalRouteRule.objects.filter(id=edit_route_id, tenant_id=tenant_id).first()

    route_form = CorrectionApprovalRouteRuleForm(
        instance=edit_route,
        tenant=tenant_obj,
        department_queryset=department_qs,
        role_queryset=role_qs,
        prefix="route",
    )
    edit_policy_id = request.GET.get("edit_policy")
    edit_policy = None
    if edit_policy_id:
        edit_policy = CorrectionPetitionWindowPolicy.objects.filter(id=edit_policy_id, tenant_id=tenant_id).first()
    policy_form = CorrectionPetitionWindowPolicyForm(
        instance=edit_policy,
        tenant=tenant_obj,
        campus_queryset=campus_qs,
        academic_year_queryset=academic_year_qs,
        term_queryset=term_qs,
        grading_period_queryset=grading_period_qs,
        prefix="policy",
    )
    _style_form(mode_form)
    _style_form(route_form)
    _style_form(policy_form)

    if request.method == "POST":
        action = request.POST.get("form_action")
        if action == "save_mode":
            mode_form = CorrectionGovernanceSettingForm(
                request.POST,
                prefix="mode",
            )
            _style_form(mode_form)
            if mode_form.is_valid():
                selected_correction_mode = mode_form.cleaned_data["correction_mode"]
                SystemSettingService.set(
                    GradingGovernanceService.CORRECTION_MODE_KEY,
                    selected_correction_mode,
                    tenant_id=tenant_id,
                    value_type="STRING",
                    is_active=True,
                    description="Controls whether correction handling is manual-only or in-system request workflow.",
                )
                AuditService.log_event(
                    action="UPDATE_SYSTEM_SETTING",
                    portal="ADMIN",
                    entity_type="SystemSetting",
                    entity_id=f"tenant:{tenant_id}:correction-mode",
                    actor=request.user,
                    tenant=tenant_id,
                    campus=getattr(request, "scope", {}).get("campus_id"),
                    before_data={
                        "correction_mode": current_correction_mode,
                    },
                    after_data={
                        "correction_mode": selected_correction_mode,
                    },
                    metadata={
                        "setting_keys": [
                            GradingGovernanceService.CORRECTION_MODE_KEY,
                        ],
                    },
                    request=request,
                )
                messages.success(request, "Correction governance setting updated.")
                return _redirect_back_or_default(request, "admin_portal:correction_governance_settings")
        elif action == "save_route":
            route_id = request.POST.get("route_id")
            route_instance = None
            if route_id:
                route_instance = get_object_or_404(CorrectionApprovalRouteRule, id=route_id, tenant_id=tenant_id)
            route_form = CorrectionApprovalRouteRuleForm(
                request.POST,
                instance=route_instance,
                tenant=tenant_obj,
                department_queryset=department_qs,
                role_queryset=role_qs,
                prefix="route",
            )
            _style_form(route_form)
            if route_form.is_valid():
                before = model_before_after(route_instance) if route_instance else None
                route_row = route_form.save(commit=False)
                route_row.tenant_id = tenant_id
                route_row.save()
                route_form.save_ordered_steps(route_row)
                action_name = "UPDATE" if route_instance else "CREATE"
                AuditService.log_event(
                    action=action_name,
                    portal="ADMIN",
                    entity_type="CorrectionApprovalRouteRule",
                    entity_id=route_row.id,
                    actor=request.user,
                    tenant=tenant_id,
                    campus=getattr(request, "scope", {}).get("campus_id"),
                    before_data=before,
                    after_data=model_before_after(route_row),
                    request=request,
                )
                messages.success(request, "Correction approval route saved.")
                return _redirect_back_or_default(request, "admin_portal:correction_governance_settings")
        elif action == "save_policy":
            policy_id = request.POST.get("policy_id")
            policy_instance = None
            if policy_id:
                policy_instance = get_object_or_404(CorrectionPetitionWindowPolicy, id=policy_id, tenant_id=tenant_id)
            policy_form = CorrectionPetitionWindowPolicyForm(
                request.POST,
                instance=policy_instance,
                tenant=tenant_obj,
                campus_queryset=campus_qs,
                academic_year_queryset=academic_year_qs,
                term_queryset=term_qs,
                grading_period_queryset=grading_period_qs,
                prefix="policy",
            )
            _style_form(policy_form)
            if policy_form.is_valid():
                before = model_before_after(policy_instance) if policy_instance else None
                policy_row = policy_form.save(commit=False)
                policy_row.tenant_id = tenant_id
                policy_row.save()
                action_name = "UPDATE" if policy_instance else "CREATE"
                AuditService.log_event(
                    action=action_name,
                    portal="ADMIN",
                    entity_type="CorrectionPetitionWindowPolicy",
                    entity_id=policy_row.id,
                    actor=request.user,
                    tenant=tenant_id,
                    campus=getattr(request, "scope", {}).get("campus_id"),
                    before_data=before,
                    after_data=model_before_after(policy_row),
                    request=request,
                )
                messages.success(request, "Correction petition window policy saved.")
                return _redirect_back_or_default(request, "admin_portal:correction_governance_settings")
        elif action == "delete_route":
            route_id = request.POST.get("route_id")
            route_row = get_object_or_404(CorrectionApprovalRouteRule, id=route_id, tenant_id=tenant_id)
            before = model_before_after(route_row)
            route_row.delete()
            AuditService.log_event(
                action="DELETE",
                portal="ADMIN",
                entity_type="CorrectionApprovalRouteRule",
                entity_id=route_id,
                actor=request.user,
                tenant=tenant_id,
                campus=getattr(request, "scope", {}).get("campus_id"),
                before_data=before,
                request=request,
            )
            messages.success(request, "Correction approval route removed.")
            return _redirect_back_or_default(request, "admin_portal:correction_governance_settings")
        elif action == "delete_policy":
            policy_id = request.POST.get("policy_id")
            policy_row = get_object_or_404(CorrectionPetitionWindowPolicy, id=policy_id, tenant_id=tenant_id)
            before = model_before_after(policy_row)
            policy_row.delete()
            AuditService.log_event(
                action="DELETE",
                portal="ADMIN",
                entity_type="CorrectionPetitionWindowPolicy",
                entity_id=policy_id,
                actor=request.user,
                tenant=tenant_id,
                campus=getattr(request, "scope", {}).get("campus_id"),
                before_data=before,
                request=request,
            )
            messages.success(request, "Correction petition window policy removed.")
            return _redirect_back_or_default(request, "admin_portal:correction_governance_settings")

    routes = (
        CorrectionApprovalRouteRule.objects.filter(tenant_id=tenant_id)
        .select_related("faculty_department", "faculty_department__campus", "step1_role", "final_role")
        .prefetch_related("ordered_steps", "ordered_steps__approver_role")
        .order_by("faculty_department__name", "id")
    )
    policies = (
        CorrectionPetitionWindowPolicy.objects.filter(tenant_id=tenant_id)
        .select_related("campus", "academic_year", "term", "grading_period")
        .order_by("academic_year__code", "term__code", "grading_period__code", "campus__name", "id")
    )

    context = {
        "mode_form": mode_form,
        "route_form": route_form,
        "policy_form": policy_form,
        "routes": routes,
        "policies": policies,
        "edit_route": edit_route,
        "edit_policy": edit_policy,
        "title": "Correction Governance",
    }
    context.update(_scope_context(request))
    return render(request, "admin_portal/tools/correction_governance.html", context)


@portal_required("ADMIN")
@permission_required("system_settings.update")
def document_print_settings_view(request):
    tenant_id = getattr(request, "scope", {}).get("tenant_id")
    if not tenant_id:
        messages.error(request, "Select a tenant scope first.")
        return _redirect_back_or_default(request, "admin_portal:dashboard")

    current_school_name = SystemSettingService.get(
        "PRINT_HEADER_SCHOOL_NAME",
        tenant_id=tenant_id,
        default=Tenant.objects.filter(id=tenant_id).values_list("name", flat=True).first() or "",
    )
    current_school_address = SystemSettingService.get(
        "PRINT_HEADER_SCHOOL_ADDRESS",
        tenant_id=tenant_id,
        default="",
    )

    form = DocumentPrintSettingForm(
        request.POST or None,
        initial={
            "school_name": current_school_name,
            "school_address": current_school_address,
        },
    )
    _style_form(form)
    if request.method == "POST" and form.is_valid():
        selected_school_name = form.cleaned_data["school_name"].strip()
        selected_school_address = form.cleaned_data["school_address"].strip()
        SystemSettingService.set(
            "PRINT_HEADER_SCHOOL_NAME",
            selected_school_name,
            tenant_id=tenant_id,
            value_type="STRING",
            is_active=True,
        )
        SystemSettingService.set(
            "PRINT_HEADER_SCHOOL_ADDRESS",
            selected_school_address,
            tenant_id=tenant_id,
            value_type="STRING",
            is_active=True,
        )
        AuditService.log_event(
            action="UPDATE_SYSTEM_SETTING",
            portal="ADMIN",
            entity_type="SystemSetting",
            entity_id=f"tenant:{tenant_id}:document-print-header",
            actor=request.user,
            tenant=tenant_id,
            campus=getattr(request, "scope", {}).get("campus_id"),
            before_data={
                "school_name": current_school_name,
                "school_address": current_school_address,
            },
            after_data={
                "school_name": selected_school_name,
                "school_address": selected_school_address,
            },
            metadata={
                "setting_keys": [
                    "PRINT_HEADER_SCHOOL_NAME",
                    "PRINT_HEADER_SCHOOL_ADDRESS",
                ],
            },
            request=request,
        )
        messages.success(request, "Document print header settings updated.")
        return _redirect_back_or_default(request, "admin_portal:document_print_settings")

    context = {
        "form": form,
        "title": "Document Print Header",
    }
    context.update(_scope_context(request))
    return render(request, "admin_portal/shared/form_page.html", context)


@portal_required("ADMIN")
@permission_required("system_settings.update")
def configurable_features_settings_view(request):
    tenant_id = getattr(request, "scope", {}).get("tenant_id")
    current_campus_id = getattr(request, "scope", {}).get("campus_id")
    if not tenant_id:
        messages.error(request, "Select a tenant scope first.")
        return _redirect_back_or_default(request, "admin_portal:dashboard")
    can_configure_interventions = PermissionService.has_permission(
        request.user,
        "academic_interventions.configure",
        tenant_id=tenant_id,
        campus_id=current_campus_id,
    )

    campus_queryset = AdminScopeService.scoped_campuses(request).filter(tenant_id=tenant_id).order_by("code", "name")
    term_queryset = AdminScopeService.scoped_terms(request).filter(tenant_id=tenant_id).order_by(
        "-academic_year__start_date",
        "sequence_no",
    )
    faculty_queryset = (
        User.objects.filter(
            id__in=AdminScopeService.scoped_faculty_users(request),
            is_active=True,
        )
        .order_by("last_name", "first_name", "username")
    )
    _active_academic_year, active_term = AcademicGovernanceService.resolve_active_scope(tenant_id=tenant_id)
    selected_term_id = _safe_int(
        request.POST.get("class_master_list_term") if request.method == "POST" else request.GET.get("term_id")
    ) or (active_term.id if active_term else None)
    selected_term = term_queryset.filter(id=selected_term_id).first()
    selected_faculty_id = _safe_int(
        request.POST.get("class_master_list_faculty") if request.method == "POST" else request.GET.get("faculty_user_id")
    )
    selected_faculty = faculty_queryset.filter(id=selected_faculty_id).first()
    offering_queryset = AdminScopeService.scoped_course_offerings(request).filter(tenant_id=tenant_id)
    if current_campus_id:
        offering_queryset = offering_queryset.filter(campus_id=current_campus_id)
    if selected_term:
        offering_queryset = offering_queryset.filter(term_id=selected_term.id)
    else:
        offering_queryset = offering_queryset.none()
    if selected_faculty:
        offering_queryset = offering_queryset.filter(
            faculty_assignments__faculty_user_id=selected_faculty.id,
            faculty_assignments__is_active=True,
        )
    offering_queryset = offering_queryset.prefetch_related(
        Prefetch(
            "faculty_assignments",
            queryset=FacultyAssignment.objects.filter(is_active=True)
            .select_related("faculty_user")
            .order_by("faculty_user__last_name", "faculty_user__first_name"),
        )
    ).distinct()

    def _offering_with_faculty_label(obj):
        faculty_names = []
        faculty_assignment_manager = getattr(obj, "faculty_assignments", None)
        assignments = faculty_assignment_manager.all() if hasattr(faculty_assignment_manager, "all") else []
        for assignment in assignments:
            faculty_user = getattr(assignment, "faculty_user", None)
            if not faculty_user:
                continue
            faculty_name = (getattr(faculty_user, "full_name", "") or "").strip() or faculty_user.username
            if faculty_name and faculty_name not in faculty_names:
                faculty_names.append(faculty_name)
        faculty_suffix = f" ({', '.join(faculty_names)})" if faculty_names else ""
        return (
            f"{obj.course.title} ({obj.course.code}) | "
            f"{obj.section.name} ({obj.section.code})"
            f"{faculty_suffix}"
        )

    offering_labels = {offering.id: _offering_with_faculty_label(offering) for offering in offering_queryset}
    offering_queryset = offering_queryset.order_by(
        "course__code",
        "section__code",
        "id",
    )
    if request.method == "POST":
        selected_offering_ids = [
            offering_id
            for offering_id in request.POST.getlist("class_master_list_offering")
            if _safe_int(offering_id)
        ]
    else:
        selected_offering_ids = request.GET.getlist("offering_id")
    selected_offerings = offering_queryset.filter(id__in=selected_offering_ids)
    role_queryset = Role.objects.filter(is_active=True).order_by("name")

    current_faculty_attendance_enabled = FeatureSettingsService.is_faculty_attendance_enabled(
        tenant_id=tenant_id, default=False
    )
    current_faculty_attendance_faculty_visibility_enabled = (
        FeatureSettingsService.is_faculty_attendance_faculty_visibility_enabled(
            tenant_id=tenant_id, default=False
        )
    )

    current_report_enabled = FeatureSettingsService.is_correction_official_report_enabled(
        tenant_id=tenant_id,
        default=False,
    )
    current_user_signatures_enabled = FeatureSettingsService.is_user_signatures_enabled(
        tenant_id=tenant_id,
        default=False,
    )
    current_user_signatures_final_clearance_enabled = FeatureSettingsService.is_user_signature_final_clearance_enabled(
        tenant_id=tenant_id,
        default=False,
    )
    current_user_signatures_correction_report_enabled = FeatureSettingsService.is_user_signature_correction_report_enabled(
        tenant_id=tenant_id,
        default=False,
    )
    current_cml_email_enabled = FeatureSettingsService.is_cml_change_request_email_enabled(tenant_id=tenant_id)
    current_submission_email_enabled = FeatureSettingsService.is_correction_submission_approval_email_enabled(
        tenant_id=tenant_id,
        default=False,
    )
    current_submission_email_role_codes = FeatureSettingsService.get_correction_submission_approval_email_role_codes(
        tenant_id=tenant_id
    )
    current_auto_email_enabled = FeatureSettingsService.is_correction_registrar_auto_email_enabled(
        tenant_id=tenant_id,
        default=False,
    )
    current_role_codes = FeatureSettingsService.get_correction_registrar_auto_email_role_codes(tenant_id=tenant_id)
    current_default_recipients = FeatureSettingsService.get_correction_registrar_default_recipients(tenant_id=tenant_id)
    current_campus_recipients = FeatureSettingsService.get_correction_registrar_campus_recipients(tenant_id=tenant_id)
    reporting_settings = {
        "faculty_account_review_enabled": FeatureSettingsService.FACULTY_ACCOUNT_REVIEW_ENABLED_KEY,
        "faculty_assignment_acceptance_analytics_enabled": FeatureSettingsService.FACULTY_ASSIGNMENT_ACCEPTANCE_ANALYTICS_ENABLED_KEY,
    }
    current_reporting_settings = {
        field: bool(SystemSettingService.get(key, tenant_id=tenant_id, default=False))
        for field, key in reporting_settings.items()
    }
    current_assignment_reminders_enabled = FeatureSettingsService.is_faculty_assignment_reminders_enabled(
        tenant_id=tenant_id,
        default=True,
    )
    current_assignment_auto_expire_enabled = FeatureSettingsService.is_faculty_assignment_auto_expire_enabled(
        tenant_id=tenant_id,
        default=True,
    )
    current_assignment_primary_default_enabled = FeatureSettingsService.is_faculty_assignment_primary_default_enabled(
        tenant_id=tenant_id,
        default=True,
    )
    current_faculty_reminder_center_enabled = FeatureSettingsService.is_faculty_reminder_center_enabled(
        tenant_id=tenant_id,
        default=True,
    )
    current_faculty_reminder_email_enabled = FeatureSettingsService.is_faculty_reminder_email_enabled(
        tenant_id=tenant_id,
        default=False,
    )
    current_faculty_memo_center_enabled = FeatureSettingsService.is_faculty_memo_center_enabled(
        tenant_id=tenant_id,
        default=True,
    )
    current_faculty_quick_tour_enabled = FeatureSettingsService.is_faculty_quick_tour_enabled(
        tenant_id=tenant_id,
        default=True,
    )
    current_faculty_quick_score_encoding_enabled = (
        FeatureSettingsService.is_faculty_quick_score_encoding_enabled(
            tenant_id=tenant_id,
            default=False,
        )
    )
    current_quitizz_automatic_enabled = FeatureSettingsService.is_quitizz_automatic_enabled(tenant_id=tenant_id)
    current_quitizz_enabled = FeatureSettingsService.is_quitizz_enabled(tenant_id=tenant_id)
    current_exit_pulse_enabled = FeatureSettingsService.is_exit_pulse_enabled(
        tenant_id=tenant_id,
        default=True,
    )
    current_orientation_feedback_enabled = FeatureSettingsService.is_orientation_feedback_enabled(
        tenant_id=tenant_id,
        default=True,
    )
    current_submission_non_compliance_notice_enabled = (
        FeatureSettingsService.is_submission_non_compliance_notice_enabled(
            tenant_id=tenant_id,
            default=False,
        )
    )
    current_submission_readiness_email_policy = FeatureSettingsService.get_submission_readiness_email_policy(tenant_id=tenant_id)
    current_submission_non_compliance_notice_interval_days = (
        FeatureSettingsService.get_submission_non_compliance_notice_interval_days(
            tenant_id=tenant_id,
            default=1,
        )
    )
    current_submission_non_compliance_first_notice_after_days = (
        FeatureSettingsService.get_submission_non_compliance_first_notice_after_days(
            tenant_id=tenant_id,
            default=1,
        )
    )
    current_submission_non_compliance_level_interval_days = (
        FeatureSettingsService.get_submission_non_compliance_level_interval_days(
            tenant_id=tenant_id,
            default=1,
        )
    )
    current_submission_non_compliance_max_notice_count = (
        FeatureSettingsService.get_submission_non_compliance_max_notice_count(
            tenant_id=tenant_id,
            default=3,
        )
    )
    current_submission_non_compliance_head_role_codes = (
        FeatureSettingsService.get_submission_non_compliance_head_role_codes(tenant_id=tenant_id)
    )
    current_submission_non_compliance_hr_recipients = (
        FeatureSettingsService.get_submission_non_compliance_hr_recipients(tenant_id=tenant_id)
    )
    current_grade_deadline_enforcement_policy = FeatureSettingsService.get_grade_deadline_enforcement_policy(
        tenant_id=tenant_id,
    )
    current_enrollment_ownership_mode = EnrollmentService.get_enrollment_mode(tenant_id)
    current_enrollment_student_mode = BulkImportService.get_enrollment_student_mode(tenant_id)
    current_faculty_drp_allowed_through_period = EnrollmentService.get_faculty_drp_allowed_through_period(tenant_id)
    current_enrollment_override_map = EnrollmentService.get_enrollment_mode_overrides(tenant_id)
    selected_override_modes = {
        current_enrollment_override_map.get(str(offering.id), "") for offering in selected_offerings
    }
    if len(selected_override_modes) == 1:
        current_selected_offering_override_mode = selected_override_modes.pop()
    else:
        current_selected_offering_override_mode = ""
    current_login_lockout_enabled = FeatureSettingsService.is_login_lockout_enabled(
        tenant_id=tenant_id,
        default=True,
    )
    current_login_lockout_max_attempts = FeatureSettingsService.get_login_lockout_max_attempts(
        tenant_id=tenant_id,
        default=5,
    )
    current_login_lockout_window_minutes = FeatureSettingsService.get_login_lockout_window_minutes(
        tenant_id=tenant_id,
        default=15,
    )
    current_login_lockout_duration_minutes = FeatureSettingsService.get_login_lockout_duration_minutes(
        tenant_id=tenant_id,
        default=15,
    )
    current_login_email_otp_enabled = FeatureSettingsService.is_login_email_otp_enabled(
        tenant_id=tenant_id,
        default=False,
    )
    current_login_email_otp_expiry_minutes = FeatureSettingsService.get_login_email_otp_expiry_minutes(
        tenant_id=tenant_id,
        default=10,
    )
    current_single_device_session_enforcement_enabled = (
        FeatureSettingsService.is_single_device_session_enforcement_enabled(
            tenant_id=tenant_id,
            default=True,
        )
    )
    current_session_timeout_minutes = FeatureSettingsService.get_session_timeout_minutes(
        tenant_id=tenant_id,
        default=max((getattr(settings, "SESSION_COOKIE_AGE", 3600) or 3600) // 60, 1),
    )
    current_response_window_days = FeatureSettingsService.get_faculty_assignment_response_window_days(
        tenant_id=tenant_id,
        default=3,
    )
    current_first_reminder_days = FeatureSettingsService.get_faculty_assignment_first_reminder_days(
        tenant_id=tenant_id,
        default=1,
    )
    current_repeat_reminder_days = FeatureSettingsService.get_faculty_assignment_repeat_reminder_days(
        tenant_id=tenant_id,
        default=1,
    )
    current_grade_prediction_enabled = FeatureSettingsService.is_grade_prediction_enabled(
        tenant_id=tenant_id,
        default=False,
    )
    current_grade_prediction_role_codes = FeatureSettingsService.get_grade_prediction_role_codes(tenant_id=tenant_id)
    current_grade_prediction_what_if_enabled = FeatureSettingsService.is_grade_prediction_what_if_enabled(
        tenant_id=tenant_id,
        default=False,
    )
    current_grade_prediction_what_if_role_codes = FeatureSettingsService.get_grade_prediction_what_if_role_codes(
        tenant_id=tenant_id
    )
    current_grade_prediction_at_risk_enabled = FeatureSettingsService.is_grade_prediction_at_risk_enabled(
        tenant_id=tenant_id,
        default=True,
    )
    current_grade_prediction_show_best_case = FeatureSettingsService.show_grade_prediction_best_case(
        tenant_id=tenant_id,
        default=True,
    )
    current_grade_prediction_show_worst_case = FeatureSettingsService.show_grade_prediction_worst_case(
        tenant_id=tenant_id,
        default=True,
    )
    current_grade_prediction_show_target_needed = FeatureSettingsService.show_grade_prediction_target_needed(
        tenant_id=tenant_id,
        default=True,
    )
    current_grade_prediction_default_assumption = FeatureSettingsService.get_grade_prediction_default_assumption(
        tenant_id=tenant_id,
        default="IGNORE_MISSING",
    )
    current_faculty_official_period_grades_after_deadline = (
        FeatureSettingsService.show_faculty_official_period_grades_after_deadline(
            tenant_id=tenant_id,
            default=False,
        )
    )
    current_faculty_official_period_grades_after_submission = (
        FeatureSettingsService.show_faculty_official_period_grades_after_submission(
            tenant_id=tenant_id,
            default=False,
        )
    )
    current_faculty_official_final_grades_after_deadline = (
        FeatureSettingsService.show_faculty_official_final_grades_after_deadline(
            tenant_id=tenant_id,
            default=False,
        )
    )
    current_grade_distribution_settings = GradeDistributionMonitorService._threshold_settings(request)
    current_grade_distribution_audit_settings = {
        "high_grade_band_min": str(current_grade_distribution_settings["high_grade_band_min"]),
        "high_grade_band_max": str(current_grade_distribution_settings["high_grade_band_max"]),
        "high_grade_concentration_threshold_percent": str(
            current_grade_distribution_settings["high_grade_concentration_threshold_percent"]
        ),
        "exact_100_threshold_percent": str(current_grade_distribution_settings["exact_100_threshold_percent"]),
        "low_variation_threshold": str(current_grade_distribution_settings["low_variation_threshold"]),
        "minimum_student_count_for_flag": int(current_grade_distribution_settings["minimum_student_count_for_flag"]),
    }
    current_student_portal_enabled = FeatureSettingsService.is_student_portal_enabled(
        tenant_id=tenant_id,
        default=False,
    )
    current_student_portal_period_grades_after_submission = (
        FeatureSettingsService.show_student_portal_period_grades_after_submission(
            tenant_id=tenant_id,
            default=True,
        )
    )
    current_student_portal_final_grades_after_submission = (
        FeatureSettingsService.show_student_portal_final_grades_after_submission(
            tenant_id=tenant_id,
            default=True,
        )
    )
    current_student_portal_attendance_details_enabled = FeatureSettingsService.show_student_portal_attendance_details(
        tenant_id=tenant_id,
        default=True,
    )
    current_sis_periodic_grades_api_enabled = FeatureSettingsService.is_sis_periodic_grades_api_enabled(
        tenant_id=tenant_id,
        default=False,
    )
    current_role_based_help_guide_enabled = FeatureSettingsService.is_role_based_help_guide_enabled(
        tenant_id=tenant_id,
        default=True,
    )
    current_academic_performance_insights_enabled = (
        FeatureSettingsService.is_academic_performance_insights_enabled(
            tenant_id=tenant_id,
            default=False,
        )
    )
    current_student_academic_intervention_tracking_enabled = (
        FeatureSettingsService.is_student_academic_intervention_tracking_enabled(tenant_id=tenant_id, default=False)
    )
    current_assessment_checking_enabled = FeatureSettingsService.is_assessment_checking_enabled(tenant_id=tenant_id)
    current_departmental_exam_builder_enabled = FeatureSettingsService.is_departmental_exam_builder_enabled(
        tenant_id=tenant_id, default=False
    )
    current_contribution_deadline_reminder_enabled = (
        FeatureSettingsService.is_contribution_deadline_reminder_tenant_enabled(tenant_id=tenant_id)
    )
    current_departmental_exam_structured_lifecycle_enabled = (
        FeatureSettingsService.is_departmental_exam_structured_lifecycle_enabled(
            tenant_id=tenant_id, default=False
        )
    )
    current_departmental_exam_docx_import_enabled = (
        FeatureSettingsService.is_departmental_exam_docx_import_enabled(
            tenant_id=tenant_id, default=False
        )
    )
    current_departmental_exam_question_reuse_enabled = (
        FeatureSettingsService.is_departmental_exam_question_reuse_enabled(
            tenant_id=tenant_id, default=False
        )
    )

    form = ConfigurableFeatureSettingForm(
        request.POST or None,
        initial={
            "faculty_attendance_enabled": current_faculty_attendance_enabled,
            "faculty_attendance_faculty_visibility_enabled": current_faculty_attendance_faculty_visibility_enabled,
            "assessment_checking_enabled": current_assessment_checking_enabled,
            "departmental_exam_builder_enabled": current_departmental_exam_builder_enabled,
            "contribution_deadline_reminder_enabled": current_contribution_deadline_reminder_enabled,
            "departmental_exam_structured_lifecycle_enabled": (
                current_departmental_exam_structured_lifecycle_enabled
            ),
            "departmental_exam_docx_import_enabled": current_departmental_exam_docx_import_enabled,
            "departmental_exam_question_reuse_enabled": current_departmental_exam_question_reuse_enabled,
            "student_academic_intervention_tracking_enabled": current_student_academic_intervention_tracking_enabled,
            "academic_performance_insights_enabled": current_academic_performance_insights_enabled,
            "role_based_help_guide_enabled": current_role_based_help_guide_enabled,
            "student_portal_enabled": current_student_portal_enabled,
            "student_portal_period_grades_after_submission": current_student_portal_period_grades_after_submission,
            "student_portal_final_grades_after_submission": current_student_portal_final_grades_after_submission,
            "student_portal_attendance_details_enabled": current_student_portal_attendance_details_enabled,
            "sis_periodic_grades_api_enabled": current_sis_periodic_grades_api_enabled,
            "correction_official_report_enabled": current_report_enabled,
            "user_signatures_enabled": current_user_signatures_enabled,
            "user_signatures_final_clearance_enabled": current_user_signatures_final_clearance_enabled,
            "user_signatures_correction_report_enabled": current_user_signatures_correction_report_enabled,
            "cml_change_request_email_enabled": current_cml_email_enabled,
            "correction_submission_approval_email_enabled": current_submission_email_enabled,
            "correction_submission_approval_email_roles": role_queryset.filter(code__in=current_submission_email_role_codes),
            "correction_registrar_auto_email_enabled": current_auto_email_enabled,
            "correction_registrar_auto_email_roles": role_queryset.filter(code__in=current_role_codes),
            "correction_registrar_default_recipients": ", ".join(current_default_recipients),
            **current_reporting_settings,
            "faculty_assignment_reminders_enabled": current_assignment_reminders_enabled,
            "faculty_assignment_auto_expire_enabled": current_assignment_auto_expire_enabled,
            "faculty_assignment_primary_default_enabled": current_assignment_primary_default_enabled,
            "faculty_reminder_center_enabled": current_faculty_reminder_center_enabled,
            "faculty_reminder_email_enabled": current_faculty_reminder_email_enabled,
            "faculty_memo_center_enabled": current_faculty_memo_center_enabled,
            "faculty_quick_tour_enabled": current_faculty_quick_tour_enabled,
            "faculty_quick_score_encoding_enabled": current_faculty_quick_score_encoding_enabled,
            "quitizz_enabled": current_quitizz_enabled,
            "quitizz_automatic_enabled": current_quitizz_automatic_enabled,
            "exit_pulse_enabled": current_exit_pulse_enabled,
            "orientation_feedback_enabled": current_orientation_feedback_enabled,
            "submission_non_compliance_notice_enabled": current_submission_non_compliance_notice_enabled,
            "submission_readiness_email_enabled": current_submission_readiness_email_policy["enabled"],
            "submission_readiness_email_days_before": current_submission_readiness_email_policy["days_before"],
            "submission_readiness_email_threshold": current_submission_readiness_email_policy["threshold"],
            "submission_readiness_email_roles": current_submission_readiness_email_policy["role_codes"],
            "submission_readiness_email_send_empty": current_submission_readiness_email_policy["send_empty"],
            "submission_readiness_email_include_link": current_submission_readiness_email_policy["include_link"],
            "submission_readiness_email_repeat": current_submission_readiness_email_policy["repeat"],
            "submission_non_compliance_notice_interval_days": current_submission_non_compliance_notice_interval_days,
            "submission_non_compliance_first_notice_after_days": current_submission_non_compliance_first_notice_after_days,
            "submission_non_compliance_level_interval_days": current_submission_non_compliance_level_interval_days,
            "submission_non_compliance_max_notice_count": current_submission_non_compliance_max_notice_count,
            "submission_non_compliance_head_roles": role_queryset.filter(
                code__in=current_submission_non_compliance_head_role_codes
            ),
            "submission_non_compliance_hr_recipients": ", ".join(current_submission_non_compliance_hr_recipients),
            "grade_deadline_enforcement_policy": current_grade_deadline_enforcement_policy,
            "grade_distribution_high_grade_band_min": current_grade_distribution_settings["high_grade_band_min"],
            "grade_distribution_high_grade_band_max": current_grade_distribution_settings["high_grade_band_max"],
            "grade_distribution_high_grade_concentration_threshold_percent": current_grade_distribution_settings[
                "high_grade_concentration_threshold_percent"
            ],
            "grade_distribution_exact_100_threshold_percent": current_grade_distribution_settings[
                "exact_100_threshold_percent"
            ],
            "grade_distribution_low_variation_threshold": current_grade_distribution_settings["low_variation_threshold"],
            "grade_distribution_minimum_student_count_for_flag": current_grade_distribution_settings[
                "minimum_student_count_for_flag"
            ],
            "enrollment_ownership_mode": current_enrollment_ownership_mode,
            "enrollment_student_mode": current_enrollment_student_mode,
            "faculty_drp_allowed_through_period": current_faculty_drp_allowed_through_period,
            "class_master_list_term": selected_term.id if selected_term else None,
            "class_master_list_faculty": selected_faculty.id if selected_faculty else None,
            "class_master_list_offering": [offering.id for offering in selected_offerings],
            "class_master_list_override_mode": current_selected_offering_override_mode,
            "login_lockout_enabled": current_login_lockout_enabled,
            "login_lockout_max_attempts": current_login_lockout_max_attempts,
            "login_lockout_window_minutes": current_login_lockout_window_minutes,
            "login_lockout_duration_minutes": current_login_lockout_duration_minutes,
            "login_email_otp_enabled": current_login_email_otp_enabled,
            "login_email_otp_expiry_minutes": current_login_email_otp_expiry_minutes,
            "single_device_session_enforcement_enabled": current_single_device_session_enforcement_enabled,
            "session_timeout_minutes": current_session_timeout_minutes,
            "faculty_assignment_response_window_days": current_response_window_days,
            "faculty_assignment_first_reminder_days": current_first_reminder_days,
            "faculty_assignment_repeat_reminder_days": current_repeat_reminder_days,
            "grade_prediction_enabled": current_grade_prediction_enabled,
            "grade_prediction_roles": role_queryset.filter(code__in=current_grade_prediction_role_codes),
            "grade_prediction_what_if_enabled": current_grade_prediction_what_if_enabled,
            "grade_prediction_what_if_roles": role_queryset.filter(code__in=current_grade_prediction_what_if_role_codes),
            "grade_prediction_at_risk_enabled": current_grade_prediction_at_risk_enabled,
            "grade_prediction_show_best_case": current_grade_prediction_show_best_case,
            "grade_prediction_show_worst_case": current_grade_prediction_show_worst_case,
            "grade_prediction_show_target_needed": current_grade_prediction_show_target_needed,
            "grade_prediction_default_assumption": current_grade_prediction_default_assumption,
            "faculty_official_period_grades_after_deadline": current_faculty_official_period_grades_after_deadline,
            "faculty_official_period_grades_after_submission": current_faculty_official_period_grades_after_submission,
            "faculty_official_final_grades_after_deadline": current_faculty_official_final_grades_after_deadline,
        },
        role_queryset=role_queryset,
        campus_queryset=campus_queryset,
        campus_initial_map=current_campus_recipients,
        term_queryset=term_queryset,
        faculty_queryset=faculty_queryset,
        offering_queryset=offering_queryset,
    )
    _style_form(form)
    if not request.user.is_superuser:
        form.fields["academic_performance_insights_enabled"].disabled = True
    if not can_configure_interventions:
        form.fields["student_academic_intervention_tracking_enabled"].disabled = True
    form.fields["class_master_list_offering"].label_from_instance = lambda obj: offering_labels.get(obj.id, obj.course.code)

    if request.method == "POST" and form.is_valid():
        if not can_configure_interventions:
            form.cleaned_data[
                "student_academic_intervention_tracking_enabled"
            ] = current_student_academic_intervention_tracking_enabled
        selected_submission_email_role_codes = list(
            form.cleaned_data["correction_submission_approval_email_roles"].values_list("code", flat=True)
        )
        selected_role_codes = list(
            form.cleaned_data["correction_registrar_auto_email_roles"].values_list("code", flat=True)
        )
        selected_submission_non_compliance_head_role_codes = list(
            form.cleaned_data["submission_non_compliance_head_roles"].values_list("code", flat=True)
        )
        selected_grade_prediction_role_codes = list(
            form.cleaned_data["grade_prediction_roles"].values_list("code", flat=True)
        )
        selected_grade_prediction_what_if_role_codes = list(
            form.cleaned_data["grade_prediction_what_if_roles"].values_list("code", flat=True)
        )
        selected_default_recipients = form.cleaned_data["correction_registrar_default_recipient_list"]
        selected_campus_recipients = form.cleaned_data["correction_registrar_campus_recipient_map"]
        selected_submission_non_compliance_hr_recipients = form.cleaned_data[
            "submission_non_compliance_hr_recipient_list"
        ]
        selected_class_override_term = form.cleaned_data.get("class_master_list_term")
        selected_class_override_faculty = form.cleaned_data.get("class_master_list_faculty")
        selected_class_override_offerings = list(form.cleaned_data.get("class_master_list_offering") or [])
        selected_class_override_mode = form.cleaned_data.get("class_master_list_override_mode") or ""
        updated_enrollment_override_map = dict(current_enrollment_override_map)
        for selected_class_override_offering in selected_class_override_offerings:
            override_key = str(selected_class_override_offering.id)
            if selected_class_override_mode in {EnrollmentService.ADMIN_ONLY, EnrollmentService.FACULTY_ALLOWED}:
                updated_enrollment_override_map[override_key] = selected_class_override_mode
            else:
                updated_enrollment_override_map.pop(override_key, None)

        if can_configure_interventions:
            AcademicInterventionConfigurationService.set_enabled(
                user=request.user,
                tenant_id=tenant_id,
                campus_id=current_campus_id,
                enabled=bool(form.cleaned_data["student_academic_intervention_tracking_enabled"]),
                request=request,
            )
        SystemSettingService.set(
            FeatureSettingsService.FACULTY_ATTENDANCE_ENABLED_KEY,
            bool(form.cleaned_data["faculty_attendance_enabled"]),
            tenant_id=tenant_id,
            value_type="BOOL",
            is_active=True,
        )
        SystemSettingService.set(
            FeatureSettingsService.FACULTY_ATTENDANCE_FACULTY_VISIBILITY_ENABLED_KEY,
            bool(form.cleaned_data["faculty_attendance_faculty_visibility_enabled"]),
            tenant_id=tenant_id,
            value_type="BOOL",
            is_active=True,
        )
        SystemSettingService.set(
            FeatureSettingsService.ASSESSMENT_CHECKING_ENABLED_KEY,
            bool(form.cleaned_data["assessment_checking_enabled"]),
            tenant_id=tenant_id,
            value_type="BOOL",
            is_active=True,
        )
        SystemSettingService.set(
            FeatureSettingsService.DEPARTMENTAL_EXAM_BUILDER_ENABLED_KEY,
            bool(form.cleaned_data["departmental_exam_builder_enabled"]),
            tenant_id=tenant_id,
            value_type="BOOL",
            is_active=True,
        )
        SystemSettingService.set(
            FeatureSettingsService.CONTRIBUTION_DEADLINE_REMINDER_ENABLED_KEY,
            bool(form.cleaned_data["contribution_deadline_reminder_enabled"]),
            tenant_id=tenant_id,
            value_type="BOOL",
            is_active=True,
        )
        SystemSettingService.set(
            FeatureSettingsService.DEPARTMENTAL_EXAM_STRUCTURED_LIFECYCLE_ENABLED_KEY,
            bool(
                form.cleaned_data[
                    "departmental_exam_structured_lifecycle_enabled"
                ]
            ),
            tenant_id=tenant_id,
            value_type="BOOL",
            is_active=True,
        )
        SystemSettingService.set(
            FeatureSettingsService.DEPARTMENTAL_EXAM_DOCX_IMPORT_ENABLED_KEY,
            bool(form.cleaned_data["departmental_exam_docx_import_enabled"]),
            tenant_id=tenant_id,
            value_type="BOOL",
            is_active=True,
        )
        SystemSettingService.set(
            FeatureSettingsService.DEPARTMENTAL_EXAM_QUESTION_REUSE_ENABLED_KEY,
            bool(form.cleaned_data["departmental_exam_question_reuse_enabled"]),
            tenant_id=tenant_id, value_type="BOOL", is_active=True,
        )
        SystemSettingService.set(
            FeatureSettingsService.ACADEMIC_PERFORMANCE_INSIGHTS_ENABLED_KEY,
            bool(form.cleaned_data["academic_performance_insights_enabled"]),
            tenant_id=tenant_id,
            value_type="BOOL",
            is_active=True,
        )
        SystemSettingService.set(
            FeatureSettingsService.ROLE_BASED_HELP_GUIDE_ENABLED_KEY,
            bool(form.cleaned_data["role_based_help_guide_enabled"]),
            tenant_id=tenant_id,
            value_type="BOOL",
            is_active=True,
        )
        SystemSettingService.set(
            FeatureSettingsService.STUDENT_PORTAL_ENABLED_KEY,
            bool(form.cleaned_data["student_portal_enabled"]),
            tenant_id=tenant_id,
            value_type="BOOL",
            is_active=True,
        )
        SystemSettingService.set(
            FeatureSettingsService.STUDENT_PORTAL_PERIOD_GRADES_AFTER_SUBMISSION_KEY,
            bool(form.cleaned_data["student_portal_period_grades_after_submission"]),
            tenant_id=tenant_id,
            value_type="BOOL",
            is_active=True,
        )
        SystemSettingService.set(
            FeatureSettingsService.STUDENT_PORTAL_FINAL_GRADES_AFTER_SUBMISSION_KEY,
            bool(form.cleaned_data["student_portal_final_grades_after_submission"]),
            tenant_id=tenant_id,
            value_type="BOOL",
            is_active=True,
        )
        SystemSettingService.set(
            FeatureSettingsService.STUDENT_PORTAL_ATTENDANCE_DETAILS_ENABLED_KEY,
            bool(form.cleaned_data["student_portal_attendance_details_enabled"]),
            tenant_id=tenant_id,
            value_type="BOOL",
            is_active=True,
        )
        SystemSettingService.set(
            FeatureSettingsService.SIS_PERIODIC_GRADES_API_ENABLED_KEY,
            bool(form.cleaned_data["sis_periodic_grades_api_enabled"]),
            tenant_id=tenant_id,
            value_type="BOOL",
            is_active=True,
        )
        SystemSettingService.set(
            FeatureSettingsService.CORRECTION_OFFICIAL_REPORT_ENABLED_KEY,
            bool(form.cleaned_data["correction_official_report_enabled"]),
            tenant_id=tenant_id,
            value_type="BOOL",
            is_active=True,
        )
        SystemSettingService.set(
            FeatureSettingsService.USER_SIGNATURES_ENABLED_KEY,
            bool(form.cleaned_data["user_signatures_enabled"]),
            tenant_id=tenant_id,
            value_type="BOOL",
            is_active=True,
        )
        SystemSettingService.set(
            FeatureSettingsService.USER_SIGNATURES_FINAL_CLEARANCE_ENABLED_KEY,
            bool(form.cleaned_data["user_signatures_final_clearance_enabled"]),
            tenant_id=tenant_id,
            value_type="BOOL",
            is_active=True,
        )
        SystemSettingService.set(
            FeatureSettingsService.USER_SIGNATURES_CORRECTION_REPORT_ENABLED_KEY,
            bool(form.cleaned_data["user_signatures_correction_report_enabled"]),
            tenant_id=tenant_id,
            value_type="BOOL",
            is_active=True,
        )
        SystemSettingService.set(
            FeatureSettingsService.CML_CHANGE_REQUEST_EMAIL_ENABLED_KEY,
            bool(form.cleaned_data["cml_change_request_email_enabled"]),
            tenant_id=tenant_id, value_type="BOOL", is_active=True,
        )
        SystemSettingService.set(
            FeatureSettingsService.CORRECTION_SUBMISSION_APPROVAL_EMAIL_ENABLED_KEY,
            bool(form.cleaned_data["correction_submission_approval_email_enabled"]),
            tenant_id=tenant_id,
            value_type="BOOL",
            is_active=True,
        )
        SystemSettingService.set(
            FeatureSettingsService.CORRECTION_SUBMISSION_APPROVAL_EMAIL_ROLE_CODES_KEY,
            selected_submission_email_role_codes,
            tenant_id=tenant_id,
            value_type="JSON",
            is_active=True,
        )
        SystemSettingService.set(
            FeatureSettingsService.CORRECTION_REGISTRAR_AUTO_EMAIL_ENABLED_KEY,
            bool(form.cleaned_data["correction_registrar_auto_email_enabled"]),
            tenant_id=tenant_id,
            value_type="BOOL",
            is_active=True,
        )
        SystemSettingService.set(
            FeatureSettingsService.CORRECTION_REGISTRAR_AUTO_EMAIL_ROLE_CODES_KEY,
            selected_role_codes,
            tenant_id=tenant_id,
            value_type="JSON",
            is_active=True,
        )
        SystemSettingService.set(
            FeatureSettingsService.CORRECTION_REGISTRAR_DEFAULT_RECIPIENTS_KEY,
            selected_default_recipients,
            tenant_id=tenant_id,
            value_type="JSON",
            is_active=True,
        )
        SystemSettingService.set(
            FeatureSettingsService.CORRECTION_REGISTRAR_CAMPUS_RECIPIENTS_KEY,
            selected_campus_recipients,
            tenant_id=tenant_id,
            value_type="JSON",
            is_active=True,
        )
        for field, key in reporting_settings.items():
            SystemSettingService.set(key, form.cleaned_data[field], tenant_id=tenant_id, value_type="BOOL", is_active=True)
        SystemSettingService.set(
            FeatureSettingsService.FACULTY_ASSIGNMENT_REMINDERS_ENABLED_KEY,
            bool(form.cleaned_data["faculty_assignment_reminders_enabled"]),
            tenant_id=tenant_id,
            value_type="BOOL",
            is_active=True,
        )
        SystemSettingService.set(
            FeatureSettingsService.FACULTY_ASSIGNMENT_AUTO_EXPIRE_ENABLED_KEY,
            bool(form.cleaned_data["faculty_assignment_auto_expire_enabled"]),
            tenant_id=tenant_id,
            value_type="BOOL",
            is_active=True,
        )
        SystemSettingService.set(
            FeatureSettingsService.FACULTY_ASSIGNMENT_PRIMARY_DEFAULT_ENABLED_KEY,
            bool(form.cleaned_data["faculty_assignment_primary_default_enabled"]),
            tenant_id=tenant_id,
            value_type="BOOL",
            is_active=True,
        )
        SystemSettingService.set(
            FeatureSettingsService.FACULTY_REMINDER_CENTER_ENABLED_KEY,
            bool(form.cleaned_data["faculty_reminder_center_enabled"]),
            tenant_id=tenant_id,
            value_type="BOOL",
            is_active=True,
        )
        SystemSettingService.set(
            FeatureSettingsService.FACULTY_REMINDER_EMAIL_ENABLED_KEY,
            bool(form.cleaned_data["faculty_reminder_email_enabled"]),
            tenant_id=tenant_id,
            value_type="BOOL",
            is_active=True,
        )
        SystemSettingService.set(
            FeatureSettingsService.FACULTY_MEMO_CENTER_ENABLED_KEY,
            bool(form.cleaned_data["faculty_memo_center_enabled"]),
            tenant_id=tenant_id,
            value_type="BOOL",
            is_active=True,
        )
        SystemSettingService.set(
            FeatureSettingsService.FACULTY_QUICK_TOUR_ENABLED_KEY,
            bool(form.cleaned_data["faculty_quick_tour_enabled"]),
            tenant_id=tenant_id,
            value_type="BOOL",
            is_active=True,
        )
        SystemSettingService.set(
            FeatureSettingsService.FACULTY_QUICK_SCORE_ENCODING_KEY,
            bool(form.cleaned_data["faculty_quick_score_encoding_enabled"]),
            tenant_id=tenant_id,
            value_type="BOOL",
            is_active=True,
        )
        SystemSettingService.set(
            FeatureSettingsService.QUITIZZ_AUTOMATIC_ENABLED_KEY,
            bool(form.cleaned_data["quitizz_automatic_enabled"]), tenant_id=tenant_id, value_type="BOOL",
        )
        SystemSettingService.set(
            FeatureSettingsService.QUITIZZ_ENABLED_KEY,
            bool(form.cleaned_data["quitizz_enabled"]),
            tenant_id=tenant_id,
            value_type="BOOL",
            is_active=True,
        )
        if not form.cleaned_data["quitizz_enabled"] or not form.cleaned_data["quitizz_automatic_enabled"]:
            from apps.quitizz.automation import suspend_tenant
            suspend_tenant(tenant_id)
        SystemSettingService.set(
            FeatureSettingsService.EXIT_PULSE_ENABLED_KEY,
            bool(form.cleaned_data["exit_pulse_enabled"]),
            tenant_id=tenant_id,
            value_type="BOOL",
            is_active=True,
        )
        SystemSettingService.set(
            FeatureSettingsService.ORIENTATION_FEEDBACK_ENABLED_KEY,
            bool(form.cleaned_data["orientation_feedback_enabled"]),
            tenant_id=tenant_id,
            value_type="BOOL",
            is_active=True,
        )
        SystemSettingService.set(
            FeatureSettingsService.SUBMISSION_NON_COMPLIANCE_NOTICE_ENABLED_KEY,
            bool(form.cleaned_data["submission_non_compliance_notice_enabled"]),
            tenant_id=tenant_id,
            value_type="BOOL",
            is_active=True,
        )
        readiness_setting_values = (
            (FeatureSettingsService.SUBMISSION_READINESS_EMAIL_ENABLED_KEY, bool(form.cleaned_data["submission_readiness_email_enabled"]), "BOOL"),
            (FeatureSettingsService.SUBMISSION_READINESS_EMAIL_DAYS_BEFORE_KEY, int(form.cleaned_data["submission_readiness_email_days_before"]), "INT"),
            (FeatureSettingsService.SUBMISSION_READINESS_EMAIL_THRESHOLD_KEY, int(form.cleaned_data["submission_readiness_email_threshold"]), "INT"),
            (FeatureSettingsService.SUBMISSION_READINESS_EMAIL_ROLE_CODES_KEY, form.cleaned_data["submission_readiness_email_roles"], "JSON"),
            (FeatureSettingsService.SUBMISSION_READINESS_EMAIL_SEND_EMPTY_KEY, bool(form.cleaned_data["submission_readiness_email_send_empty"]), "BOOL"),
            (FeatureSettingsService.SUBMISSION_READINESS_EMAIL_INCLUDE_LINK_KEY, bool(form.cleaned_data["submission_readiness_email_include_link"]), "BOOL"),
            (FeatureSettingsService.SUBMISSION_READINESS_EMAIL_REPEAT_KEY, bool(form.cleaned_data["submission_readiness_email_repeat"]), "BOOL"),
        )
        for setting_key, setting_value, value_type in readiness_setting_values:
            SystemSettingService.set(setting_key, setting_value, tenant_id=tenant_id, value_type=value_type, is_active=True)
        SystemSettingService.set(
            FeatureSettingsService.SUBMISSION_NON_COMPLIANCE_NOTICE_INTERVAL_DAYS_KEY,
            int(form.cleaned_data["submission_non_compliance_notice_interval_days"]),
            tenant_id=tenant_id,
            value_type="INT",
            is_active=True,
        )
        SystemSettingService.set(
            FeatureSettingsService.SUBMISSION_NON_COMPLIANCE_FIRST_NOTICE_AFTER_DAYS_KEY,
            int(form.cleaned_data["submission_non_compliance_first_notice_after_days"]),
            tenant_id=tenant_id,
            value_type="INT",
            is_active=True,
        )
        SystemSettingService.set(
            FeatureSettingsService.SUBMISSION_NON_COMPLIANCE_LEVEL_INTERVAL_DAYS_KEY,
            int(form.cleaned_data["submission_non_compliance_level_interval_days"]),
            tenant_id=tenant_id,
            value_type="INT",
            is_active=True,
        )
        SystemSettingService.set(
            FeatureSettingsService.SUBMISSION_NON_COMPLIANCE_MAX_NOTICE_COUNT_KEY,
            int(form.cleaned_data["submission_non_compliance_max_notice_count"]),
            tenant_id=tenant_id,
            value_type="INT",
            is_active=True,
        )
        SystemSettingService.set(
            FeatureSettingsService.SUBMISSION_NON_COMPLIANCE_HEAD_ROLE_CODES_KEY,
            selected_submission_non_compliance_head_role_codes,
            tenant_id=tenant_id,
            value_type="JSON",
            is_active=True,
        )
        SystemSettingService.set(
            FeatureSettingsService.SUBMISSION_NON_COMPLIANCE_HR_RECIPIENTS_KEY,
            selected_submission_non_compliance_hr_recipients,
            tenant_id=tenant_id,
            value_type="JSON",
            is_active=True,
        )
        SystemSettingService.set(
            FeatureSettingsService.GRADE_DEADLINE_ENFORCEMENT_POLICY_KEY,
            str(form.cleaned_data["grade_deadline_enforcement_policy"]),
            tenant_id=tenant_id,
            value_type="STRING",
            is_active=True,
        )
        SystemSettingService.set(
            GradeDistributionMonitorService.SETTING_KEYS["high_grade_band_min"],
            str(form.cleaned_data["grade_distribution_high_grade_band_min"]),
            tenant_id=tenant_id,
            value_type="STRING",
            is_active=True,
        )
        SystemSettingService.set(
            GradeDistributionMonitorService.SETTING_KEYS["high_grade_band_max"],
            str(form.cleaned_data["grade_distribution_high_grade_band_max"]),
            tenant_id=tenant_id,
            value_type="STRING",
            is_active=True,
        )
        SystemSettingService.set(
            GradeDistributionMonitorService.SETTING_KEYS["high_grade_concentration_threshold_percent"],
            str(form.cleaned_data["grade_distribution_high_grade_concentration_threshold_percent"]),
            tenant_id=tenant_id,
            value_type="STRING",
            is_active=True,
        )
        SystemSettingService.set(
            GradeDistributionMonitorService.SETTING_KEYS["exact_100_threshold_percent"],
            str(form.cleaned_data["grade_distribution_exact_100_threshold_percent"]),
            tenant_id=tenant_id,
            value_type="STRING",
            is_active=True,
        )
        SystemSettingService.set(
            GradeDistributionMonitorService.SETTING_KEYS["low_variation_threshold"],
            str(form.cleaned_data["grade_distribution_low_variation_threshold"]),
            tenant_id=tenant_id,
            value_type="STRING",
            is_active=True,
        )
        SystemSettingService.set(
            GradeDistributionMonitorService.SETTING_KEYS["minimum_student_count_for_flag"],
            int(form.cleaned_data["grade_distribution_minimum_student_count_for_flag"]),
            tenant_id=tenant_id,
            value_type="INT",
            is_active=True,
        )
        SystemSettingService.set(
            EnrollmentService.MODE_KEY,
            str(form.cleaned_data["enrollment_ownership_mode"]),
            tenant_id=tenant_id,
            value_type="STRING",
            is_active=True,
        )
        SystemSettingService.set(
            BulkImportService.ENROLLMENT_STUDENT_MODE_KEY,
            str(form.cleaned_data["enrollment_student_mode"]),
            tenant_id=tenant_id,
            value_type="STRING",
            is_active=True,
        )
        SystemSettingService.set(
            EnrollmentService.FACULTY_DRP_ALLOWED_THROUGH_PERIOD_KEY,
            str(form.cleaned_data["faculty_drp_allowed_through_period"]),
            tenant_id=tenant_id,
            value_type="STRING",
            is_active=True,
        )
        SystemSettingService.set(
            EnrollmentService.MODE_OVERRIDE_MAP_KEY,
            updated_enrollment_override_map,
            tenant_id=tenant_id,
            value_type="JSON",
            is_active=True,
        )
        SystemSettingService.set(
            FeatureSettingsService.LOGIN_LOCKOUT_ENABLED_KEY,
            bool(form.cleaned_data["login_lockout_enabled"]),
            tenant_id=tenant_id,
            value_type="BOOL",
            is_active=True,
        )
        SystemSettingService.set(
            FeatureSettingsService.LOGIN_LOCKOUT_MAX_ATTEMPTS_KEY,
            int(form.cleaned_data["login_lockout_max_attempts"]),
            tenant_id=tenant_id,
            value_type="INT",
            is_active=True,
        )
        SystemSettingService.set(
            FeatureSettingsService.LOGIN_LOCKOUT_WINDOW_MINUTES_KEY,
            int(form.cleaned_data["login_lockout_window_minutes"]),
            tenant_id=tenant_id,
            value_type="INT",
            is_active=True,
        )
        SystemSettingService.set(
            FeatureSettingsService.LOGIN_LOCKOUT_DURATION_MINUTES_KEY,
            int(form.cleaned_data["login_lockout_duration_minutes"]),
            tenant_id=tenant_id,
            value_type="INT",
            is_active=True,
        )
        SystemSettingService.set(
            FeatureSettingsService.LOGIN_EMAIL_OTP_ENABLED_KEY,
            bool(form.cleaned_data["login_email_otp_enabled"]),
            tenant_id=tenant_id,
            value_type="BOOL",
            is_active=True,
        )
        SystemSettingService.set(
            FeatureSettingsService.LOGIN_EMAIL_OTP_EXPIRY_MINUTES_KEY,
            int(form.cleaned_data["login_email_otp_expiry_minutes"]),
            tenant_id=tenant_id,
            value_type="INT",
            is_active=True,
        )
        SystemSettingService.set(
            FeatureSettingsService.SINGLE_DEVICE_SESSION_ENFORCEMENT_ENABLED_KEY,
            bool(form.cleaned_data["single_device_session_enforcement_enabled"]),
            tenant_id=tenant_id,
            value_type="BOOL",
            is_active=True,
        )
        SystemSettingService.set(
            FeatureSettingsService.SESSION_TIMEOUT_MINUTES_KEY,
            int(form.cleaned_data["session_timeout_minutes"]),
            tenant_id=tenant_id,
            value_type="INT",
            is_active=True,
        )
        SystemSettingService.set(
            FeatureSettingsService.FACULTY_ASSIGNMENT_RESPONSE_WINDOW_DAYS_KEY,
            int(form.cleaned_data["faculty_assignment_response_window_days"]),
            tenant_id=tenant_id,
            value_type="INT",
            is_active=True,
        )
        SystemSettingService.set(
            FeatureSettingsService.FACULTY_ASSIGNMENT_FIRST_REMINDER_DAYS_KEY,
            int(form.cleaned_data["faculty_assignment_first_reminder_days"]),
            tenant_id=tenant_id,
            value_type="INT",
            is_active=True,
        )
        SystemSettingService.set(
            FeatureSettingsService.FACULTY_ASSIGNMENT_REPEAT_REMINDER_DAYS_KEY,
            int(form.cleaned_data["faculty_assignment_repeat_reminder_days"]),
            tenant_id=tenant_id,
            value_type="INT",
            is_active=True,
        )
        SystemSettingService.set(
            FeatureSettingsService.GRADE_PREDICTION_ENABLED_KEY,
            bool(form.cleaned_data["grade_prediction_enabled"]),
            tenant_id=tenant_id,
            value_type="BOOL",
            is_active=True,
        )
        SystemSettingService.set(
            FeatureSettingsService.GRADE_PREDICTION_ROLE_CODES_KEY,
            selected_grade_prediction_role_codes,
            tenant_id=tenant_id,
            value_type="JSON",
            is_active=True,
        )
        SystemSettingService.set(
            FeatureSettingsService.GRADE_PREDICTION_WHAT_IF_ENABLED_KEY,
            bool(form.cleaned_data["grade_prediction_what_if_enabled"]),
            tenant_id=tenant_id,
            value_type="BOOL",
            is_active=True,
        )
        SystemSettingService.set(
            FeatureSettingsService.GRADE_PREDICTION_WHAT_IF_ROLE_CODES_KEY,
            selected_grade_prediction_what_if_role_codes,
            tenant_id=tenant_id,
            value_type="JSON",
            is_active=True,
        )
        SystemSettingService.set(
            FeatureSettingsService.GRADE_PREDICTION_AT_RISK_ENABLED_KEY,
            bool(form.cleaned_data["grade_prediction_at_risk_enabled"]),
            tenant_id=tenant_id,
            value_type="BOOL",
            is_active=True,
        )
        SystemSettingService.set(
            FeatureSettingsService.GRADE_PREDICTION_SHOW_BEST_CASE_KEY,
            bool(form.cleaned_data["grade_prediction_show_best_case"]),
            tenant_id=tenant_id,
            value_type="BOOL",
            is_active=True,
        )
        SystemSettingService.set(
            FeatureSettingsService.GRADE_PREDICTION_SHOW_WORST_CASE_KEY,
            bool(form.cleaned_data["grade_prediction_show_worst_case"]),
            tenant_id=tenant_id,
            value_type="BOOL",
            is_active=True,
        )
        SystemSettingService.set(
            FeatureSettingsService.GRADE_PREDICTION_SHOW_TARGET_NEEDED_KEY,
            bool(form.cleaned_data["grade_prediction_show_target_needed"]),
            tenant_id=tenant_id,
            value_type="BOOL",
            is_active=True,
        )
        SystemSettingService.set(
            FeatureSettingsService.GRADE_PREDICTION_DEFAULT_ASSUMPTION_KEY,
            str(form.cleaned_data["grade_prediction_default_assumption"]),
            tenant_id=tenant_id,
            value_type="STRING",
            is_active=True,
        )
        SystemSettingService.set(
            FeatureSettingsService.FACULTY_OFFICIAL_PERIOD_GRADES_AFTER_DEADLINE_KEY,
            bool(form.cleaned_data["faculty_official_period_grades_after_deadline"]),
            tenant_id=tenant_id,
            value_type="BOOL",
            is_active=True,
        )
        SystemSettingService.set(
            FeatureSettingsService.FACULTY_OFFICIAL_PERIOD_GRADES_AFTER_SUBMISSION_KEY,
            bool(form.cleaned_data["faculty_official_period_grades_after_submission"]),
            tenant_id=tenant_id,
            value_type="BOOL",
            is_active=True,
        )
        SystemSettingService.set(
            FeatureSettingsService.FACULTY_OFFICIAL_FINAL_GRADES_AFTER_DEADLINE_KEY,
            bool(form.cleaned_data["faculty_official_final_grades_after_deadline"]),
            tenant_id=tenant_id,
            value_type="BOOL",
            is_active=True,
        )

        AuditService.log_event(
            action="UPDATE_SYSTEM_SETTING",
            portal="ADMIN",
            entity_type="SystemSetting",
            entity_id=f"tenant:{tenant_id}:configurable-features",
            actor=request.user,
            tenant=tenant_id,
            campus=getattr(request, "scope", {}).get("campus_id"),
            before_data={
                "assessment_checking_enabled": current_assessment_checking_enabled,
                "departmental_exam_builder_enabled": current_departmental_exam_builder_enabled,
                "contribution_deadline_reminder_enabled": current_contribution_deadline_reminder_enabled,
                "departmental_exam_structured_lifecycle_enabled": (
                    current_departmental_exam_structured_lifecycle_enabled
                ),
                "departmental_exam_docx_import_enabled": current_departmental_exam_docx_import_enabled,
                "departmental_exam_question_reuse_enabled": current_departmental_exam_question_reuse_enabled,
                "student_academic_intervention_tracking_enabled": current_student_academic_intervention_tracking_enabled,
                "academic_performance_insights_enabled": current_academic_performance_insights_enabled,
                "role_based_help_guide_enabled": current_role_based_help_guide_enabled,
                "correction_official_report_enabled": current_report_enabled,
                "user_signatures_enabled": current_user_signatures_enabled,
                "user_signatures_final_clearance_enabled": current_user_signatures_final_clearance_enabled,
                "user_signatures_correction_report_enabled": current_user_signatures_correction_report_enabled,
                "cml_change_request_email_enabled": current_cml_email_enabled,
                "correction_submission_approval_email_enabled": current_submission_email_enabled,
                "correction_submission_approval_email_role_codes": current_submission_email_role_codes,
                "correction_registrar_auto_email_enabled": current_auto_email_enabled,
                "correction_registrar_auto_email_role_codes": current_role_codes,
                "correction_registrar_default_recipients": current_default_recipients,
                "correction_registrar_campus_recipients": current_campus_recipients,
                **current_reporting_settings,
                "faculty_assignment_reminders_enabled": current_assignment_reminders_enabled,
                "faculty_assignment_auto_expire_enabled": current_assignment_auto_expire_enabled,
                "faculty_assignment_primary_default_enabled": current_assignment_primary_default_enabled,
                "faculty_reminder_center_enabled": current_faculty_reminder_center_enabled,
                "faculty_reminder_email_enabled": current_faculty_reminder_email_enabled,
                "faculty_memo_center_enabled": current_faculty_memo_center_enabled,
                "faculty_quick_tour_enabled": current_faculty_quick_tour_enabled,
                "faculty_quick_score_encoding_enabled": current_faculty_quick_score_encoding_enabled,
                "quitizz_enabled": current_quitizz_enabled,
                "quitizz_automatic_enabled": current_quitizz_automatic_enabled,
                "exit_pulse_enabled": current_exit_pulse_enabled,
                "orientation_feedback_enabled": current_orientation_feedback_enabled,
                "submission_non_compliance_notice_enabled": current_submission_non_compliance_notice_enabled,
                "submission_readiness_email_policy": current_submission_readiness_email_policy,
                "submission_non_compliance_notice_interval_days": current_submission_non_compliance_notice_interval_days,
                "submission_non_compliance_first_notice_after_days": current_submission_non_compliance_first_notice_after_days,
                "submission_non_compliance_level_interval_days": current_submission_non_compliance_level_interval_days,
                "submission_non_compliance_max_notice_count": current_submission_non_compliance_max_notice_count,
                "submission_non_compliance_head_role_codes": current_submission_non_compliance_head_role_codes,
                "submission_non_compliance_hr_recipients": current_submission_non_compliance_hr_recipients,
                "grade_deadline_enforcement_policy": current_grade_deadline_enforcement_policy,
                "grade_distribution_settings": current_grade_distribution_audit_settings,
                "enrollment_ownership_mode": current_enrollment_ownership_mode,
                "enrollment_student_mode": current_enrollment_student_mode,
                "faculty_drp_allowed_through_period": current_faculty_drp_allowed_through_period,
                "enrollment_ownership_mode_by_offering": current_enrollment_override_map,
                "login_lockout_enabled": current_login_lockout_enabled,
                "login_lockout_max_attempts": current_login_lockout_max_attempts,
                "login_lockout_window_minutes": current_login_lockout_window_minutes,
                "login_lockout_duration_minutes": current_login_lockout_duration_minutes,
                "login_email_otp_enabled": current_login_email_otp_enabled,
                "login_email_otp_expiry_minutes": current_login_email_otp_expiry_minutes,
                "single_device_session_enforcement_enabled": current_single_device_session_enforcement_enabled,
                "session_timeout_minutes": current_session_timeout_minutes,
                "faculty_assignment_response_window_days": current_response_window_days,
                "faculty_assignment_first_reminder_days": current_first_reminder_days,
                "faculty_assignment_repeat_reminder_days": current_repeat_reminder_days,
                "grade_prediction_enabled": current_grade_prediction_enabled,
                "grade_prediction_role_codes": current_grade_prediction_role_codes,
                "grade_prediction_what_if_enabled": current_grade_prediction_what_if_enabled,
                "grade_prediction_what_if_role_codes": current_grade_prediction_what_if_role_codes,
                "grade_prediction_at_risk_enabled": current_grade_prediction_at_risk_enabled,
                "grade_prediction_show_best_case": current_grade_prediction_show_best_case,
                "grade_prediction_show_worst_case": current_grade_prediction_show_worst_case,
                "grade_prediction_show_target_needed": current_grade_prediction_show_target_needed,
                "grade_prediction_default_assumption": current_grade_prediction_default_assumption,
                "faculty_official_period_grades_after_deadline": current_faculty_official_period_grades_after_deadline,
                "faculty_official_period_grades_after_submission": current_faculty_official_period_grades_after_submission,
                "faculty_official_final_grades_after_deadline": current_faculty_official_final_grades_after_deadline,
                "student_portal_enabled": current_student_portal_enabled,
                "student_portal_period_grades_after_submission": current_student_portal_period_grades_after_submission,
                "student_portal_final_grades_after_submission": current_student_portal_final_grades_after_submission,
                "student_portal_attendance_details_enabled": current_student_portal_attendance_details_enabled,
                "sis_periodic_grades_api_enabled": current_sis_periodic_grades_api_enabled,
            },
            after_data={
                "assessment_checking_enabled": bool(form.cleaned_data["assessment_checking_enabled"]),
                "departmental_exam_builder_enabled": bool(form.cleaned_data["departmental_exam_builder_enabled"]),
                "contribution_deadline_reminder_enabled": bool(form.cleaned_data["contribution_deadline_reminder_enabled"]),
                "departmental_exam_structured_lifecycle_enabled": bool(
                    form.cleaned_data[
                        "departmental_exam_structured_lifecycle_enabled"
                    ]
                ),
                "departmental_exam_docx_import_enabled": bool(
                    form.cleaned_data["departmental_exam_docx_import_enabled"]
                ),
                "departmental_exam_question_reuse_enabled": bool(
                    form.cleaned_data["departmental_exam_question_reuse_enabled"]
                ),
                "student_academic_intervention_tracking_enabled": bool(
                    form.cleaned_data["student_academic_intervention_tracking_enabled"]
                ),
                "academic_performance_insights_enabled": bool(
                    form.cleaned_data["academic_performance_insights_enabled"]
                ),
                "role_based_help_guide_enabled": bool(form.cleaned_data["role_based_help_guide_enabled"]),
                "student_portal_enabled": bool(form.cleaned_data["student_portal_enabled"]),
                "student_portal_period_grades_after_submission": bool(
                    form.cleaned_data["student_portal_period_grades_after_submission"]
                ),
                "student_portal_final_grades_after_submission": bool(
                    form.cleaned_data["student_portal_final_grades_after_submission"]
                ),
                "student_portal_attendance_details_enabled": bool(
                    form.cleaned_data["student_portal_attendance_details_enabled"]
                ),
                "sis_periodic_grades_api_enabled": bool(form.cleaned_data["sis_periodic_grades_api_enabled"]),
                "correction_official_report_enabled": bool(form.cleaned_data["correction_official_report_enabled"]),
                "user_signatures_enabled": bool(form.cleaned_data["user_signatures_enabled"]),
                "user_signatures_final_clearance_enabled": bool(
                    form.cleaned_data["user_signatures_final_clearance_enabled"]
                ),
                "user_signatures_correction_report_enabled": bool(
                    form.cleaned_data["user_signatures_correction_report_enabled"]
                ),
                "cml_change_request_email_enabled": bool(form.cleaned_data["cml_change_request_email_enabled"]),
                "correction_submission_approval_email_enabled": bool(
                    form.cleaned_data["correction_submission_approval_email_enabled"]
                ),
                "correction_submission_approval_email_role_codes": selected_submission_email_role_codes,
                "correction_registrar_auto_email_enabled": bool(form.cleaned_data["correction_registrar_auto_email_enabled"]),
                "correction_registrar_auto_email_role_codes": selected_role_codes,
                "correction_registrar_default_recipients": selected_default_recipients,
                "correction_registrar_campus_recipients": selected_campus_recipients,
                **{field: form.cleaned_data[field] for field in reporting_settings},
                "faculty_assignment_reminders_enabled": bool(form.cleaned_data["faculty_assignment_reminders_enabled"]),
                "faculty_assignment_auto_expire_enabled": bool(form.cleaned_data["faculty_assignment_auto_expire_enabled"]),
                "faculty_assignment_primary_default_enabled": bool(
                    form.cleaned_data["faculty_assignment_primary_default_enabled"]
                ),
                "faculty_reminder_center_enabled": bool(form.cleaned_data["faculty_reminder_center_enabled"]),
                "faculty_reminder_email_enabled": bool(form.cleaned_data["faculty_reminder_email_enabled"]),
                "faculty_memo_center_enabled": bool(form.cleaned_data["faculty_memo_center_enabled"]),
                "faculty_quick_tour_enabled": bool(form.cleaned_data["faculty_quick_tour_enabled"]),
                "faculty_quick_score_encoding_enabled": bool(
                    form.cleaned_data["faculty_quick_score_encoding_enabled"]
                ),
                "quitizz_enabled": bool(form.cleaned_data["quitizz_enabled"]),
                "quitizz_automatic_enabled": bool(form.cleaned_data["quitizz_automatic_enabled"]),
                "exit_pulse_enabled": bool(form.cleaned_data["exit_pulse_enabled"]),
                "orientation_feedback_enabled": bool(
                    form.cleaned_data["orientation_feedback_enabled"]
                ),
                "submission_non_compliance_notice_enabled": bool(
                    form.cleaned_data["submission_non_compliance_notice_enabled"]
                ),
                "submission_readiness_email_policy": {
                    "enabled": bool(form.cleaned_data["submission_readiness_email_enabled"]),
                    "days_before": int(form.cleaned_data["submission_readiness_email_days_before"]),
                    "threshold": int(form.cleaned_data["submission_readiness_email_threshold"]),
                    "role_codes": form.cleaned_data["submission_readiness_email_roles"],
                    "send_empty": bool(form.cleaned_data["submission_readiness_email_send_empty"]),
                    "include_link": bool(form.cleaned_data["submission_readiness_email_include_link"]),
                    "repeat": bool(form.cleaned_data["submission_readiness_email_repeat"]),
                },
                "submission_non_compliance_notice_interval_days": int(
                    form.cleaned_data["submission_non_compliance_notice_interval_days"]
                ),
                "submission_non_compliance_first_notice_after_days": int(
                    form.cleaned_data["submission_non_compliance_first_notice_after_days"]
                ),
                "submission_non_compliance_level_interval_days": int(
                    form.cleaned_data["submission_non_compliance_level_interval_days"]
                ),
                "submission_non_compliance_max_notice_count": int(
                    form.cleaned_data["submission_non_compliance_max_notice_count"]
                ),
                "submission_non_compliance_head_role_codes": selected_submission_non_compliance_head_role_codes,
                "submission_non_compliance_hr_recipients": selected_submission_non_compliance_hr_recipients,
                "grade_deadline_enforcement_policy": str(form.cleaned_data["grade_deadline_enforcement_policy"]),
                "grade_distribution_settings": {
                    "high_grade_band_min": str(form.cleaned_data["grade_distribution_high_grade_band_min"]),
                    "high_grade_band_max": str(form.cleaned_data["grade_distribution_high_grade_band_max"]),
                    "high_grade_concentration_threshold_percent": str(
                        form.cleaned_data["grade_distribution_high_grade_concentration_threshold_percent"]
                    ),
                    "exact_100_threshold_percent": str(
                        form.cleaned_data["grade_distribution_exact_100_threshold_percent"]
                    ),
                    "low_variation_threshold": str(form.cleaned_data["grade_distribution_low_variation_threshold"]),
                    "minimum_student_count_for_flag": int(
                        form.cleaned_data["grade_distribution_minimum_student_count_for_flag"]
                    ),
                },
                "enrollment_ownership_mode": str(form.cleaned_data["enrollment_ownership_mode"]),
                "enrollment_student_mode": str(form.cleaned_data["enrollment_student_mode"]),
                "faculty_drp_allowed_through_period": str(form.cleaned_data["faculty_drp_allowed_through_period"]),
                "enrollment_ownership_mode_by_offering": updated_enrollment_override_map,
                "selected_class_master_list_term": selected_class_override_term.code if selected_class_override_term else None,
                "selected_class_master_list_faculty": (
                    selected_class_override_faculty.full_name or selected_class_override_faculty.username
                    if selected_class_override_faculty
                    else None
                ),
                "selected_class_master_list_offerings": [
                    offering_labels.get(selected_class_override_offering.id, selected_class_override_offering.course.code)
                    for selected_class_override_offering in selected_class_override_offerings
                ],
                "selected_class_master_list_override_mode": selected_class_override_mode or "INHERIT_DEFAULT",
                "login_lockout_enabled": bool(form.cleaned_data["login_lockout_enabled"]),
                "login_lockout_max_attempts": int(form.cleaned_data["login_lockout_max_attempts"]),
                "login_lockout_window_minutes": int(form.cleaned_data["login_lockout_window_minutes"]),
                "login_lockout_duration_minutes": int(form.cleaned_data["login_lockout_duration_minutes"]),
                "login_email_otp_enabled": bool(form.cleaned_data["login_email_otp_enabled"]),
                "login_email_otp_expiry_minutes": int(form.cleaned_data["login_email_otp_expiry_minutes"]),
                "single_device_session_enforcement_enabled": bool(
                    form.cleaned_data["single_device_session_enforcement_enabled"]
                ),
                "session_timeout_minutes": int(form.cleaned_data["session_timeout_minutes"]),
                "faculty_assignment_response_window_days": int(form.cleaned_data["faculty_assignment_response_window_days"]),
                "faculty_assignment_first_reminder_days": int(form.cleaned_data["faculty_assignment_first_reminder_days"]),
                "faculty_assignment_repeat_reminder_days": int(form.cleaned_data["faculty_assignment_repeat_reminder_days"]),
                "grade_prediction_enabled": bool(form.cleaned_data["grade_prediction_enabled"]),
                "grade_prediction_role_codes": selected_grade_prediction_role_codes,
                "grade_prediction_what_if_enabled": bool(form.cleaned_data["grade_prediction_what_if_enabled"]),
                "grade_prediction_what_if_role_codes": selected_grade_prediction_what_if_role_codes,
                "grade_prediction_at_risk_enabled": bool(form.cleaned_data["grade_prediction_at_risk_enabled"]),
                "grade_prediction_show_best_case": bool(form.cleaned_data["grade_prediction_show_best_case"]),
                "grade_prediction_show_worst_case": bool(form.cleaned_data["grade_prediction_show_worst_case"]),
                "grade_prediction_show_target_needed": bool(form.cleaned_data["grade_prediction_show_target_needed"]),
                "grade_prediction_default_assumption": str(form.cleaned_data["grade_prediction_default_assumption"]),
                "faculty_official_period_grades_after_deadline": bool(
                    form.cleaned_data["faculty_official_period_grades_after_deadline"]
                ),
                "faculty_official_period_grades_after_submission": bool(
                    form.cleaned_data["faculty_official_period_grades_after_submission"]
                ),
                "faculty_official_final_grades_after_deadline": bool(
                    form.cleaned_data["faculty_official_final_grades_after_deadline"]
                ),
            },
            metadata={
                "setting_keys": [
                    FeatureSettingsService.CORRECTION_OFFICIAL_REPORT_ENABLED_KEY,
                    FeatureSettingsService.USER_SIGNATURES_ENABLED_KEY,
                    FeatureSettingsService.USER_SIGNATURES_FINAL_CLEARANCE_ENABLED_KEY,
                    FeatureSettingsService.USER_SIGNATURES_CORRECTION_REPORT_ENABLED_KEY,
                    FeatureSettingsService.CML_CHANGE_REQUEST_EMAIL_ENABLED_KEY,
                    FeatureSettingsService.CORRECTION_SUBMISSION_APPROVAL_EMAIL_ENABLED_KEY,
                    FeatureSettingsService.CORRECTION_SUBMISSION_APPROVAL_EMAIL_ROLE_CODES_KEY,
                    FeatureSettingsService.CORRECTION_REGISTRAR_AUTO_EMAIL_ENABLED_KEY,
                    FeatureSettingsService.CORRECTION_REGISTRAR_AUTO_EMAIL_ROLE_CODES_KEY,
                    FeatureSettingsService.CORRECTION_REGISTRAR_DEFAULT_RECIPIENTS_KEY,
                    FeatureSettingsService.CORRECTION_REGISTRAR_CAMPUS_RECIPIENTS_KEY,
                    *reporting_settings.values(),
                    FeatureSettingsService.FACULTY_ASSIGNMENT_REMINDERS_ENABLED_KEY,
                    FeatureSettingsService.FACULTY_ASSIGNMENT_AUTO_EXPIRE_ENABLED_KEY,
                    FeatureSettingsService.FACULTY_ASSIGNMENT_PRIMARY_DEFAULT_ENABLED_KEY,
                    FeatureSettingsService.FACULTY_REMINDER_CENTER_ENABLED_KEY,
                    FeatureSettingsService.FACULTY_REMINDER_EMAIL_ENABLED_KEY,
                    FeatureSettingsService.CONTRIBUTION_DEADLINE_REMINDER_ENABLED_KEY,
                    FeatureSettingsService.FACULTY_MEMO_CENTER_ENABLED_KEY,
                    FeatureSettingsService.FACULTY_QUICK_TOUR_ENABLED_KEY,
                    FeatureSettingsService.FACULTY_QUICK_SCORE_ENCODING_KEY,
                    FeatureSettingsService.EXIT_PULSE_ENABLED_KEY,
                    FeatureSettingsService.SUBMISSION_NON_COMPLIANCE_NOTICE_ENABLED_KEY,
                    FeatureSettingsService.SUBMISSION_NON_COMPLIANCE_NOTICE_INTERVAL_DAYS_KEY,
                    FeatureSettingsService.SUBMISSION_NON_COMPLIANCE_HEAD_ROLE_CODES_KEY,
                    FeatureSettingsService.SUBMISSION_NON_COMPLIANCE_HR_RECIPIENTS_KEY,
                    GradeDistributionMonitorService.SETTING_KEYS["high_grade_band_min"],
                    GradeDistributionMonitorService.SETTING_KEYS["high_grade_band_max"],
                    GradeDistributionMonitorService.SETTING_KEYS["high_grade_concentration_threshold_percent"],
                    GradeDistributionMonitorService.SETTING_KEYS["exact_100_threshold_percent"],
                    GradeDistributionMonitorService.SETTING_KEYS["low_variation_threshold"],
                    GradeDistributionMonitorService.SETTING_KEYS["minimum_student_count_for_flag"],
                    EnrollmentService.MODE_KEY,
                    BulkImportService.ENROLLMENT_STUDENT_MODE_KEY,
                    EnrollmentService.FACULTY_DRP_ALLOWED_THROUGH_PERIOD_KEY,
                    EnrollmentService.MODE_OVERRIDE_MAP_KEY,
                    FeatureSettingsService.LOGIN_LOCKOUT_ENABLED_KEY,
                    FeatureSettingsService.LOGIN_LOCKOUT_MAX_ATTEMPTS_KEY,
                    FeatureSettingsService.LOGIN_LOCKOUT_WINDOW_MINUTES_KEY,
                    FeatureSettingsService.LOGIN_LOCKOUT_DURATION_MINUTES_KEY,
                    FeatureSettingsService.LOGIN_EMAIL_OTP_ENABLED_KEY,
                    FeatureSettingsService.LOGIN_EMAIL_OTP_EXPIRY_MINUTES_KEY,
                    FeatureSettingsService.SINGLE_DEVICE_SESSION_ENFORCEMENT_ENABLED_KEY,
                    FeatureSettingsService.SESSION_TIMEOUT_MINUTES_KEY,
                    FeatureSettingsService.FACULTY_ASSIGNMENT_RESPONSE_WINDOW_DAYS_KEY,
                    FeatureSettingsService.FACULTY_ASSIGNMENT_FIRST_REMINDER_DAYS_KEY,
                    FeatureSettingsService.FACULTY_ASSIGNMENT_REPEAT_REMINDER_DAYS_KEY,
                    FeatureSettingsService.GRADE_PREDICTION_ENABLED_KEY,
                    FeatureSettingsService.GRADE_PREDICTION_ROLE_CODES_KEY,
                    FeatureSettingsService.GRADE_PREDICTION_WHAT_IF_ENABLED_KEY,
                    FeatureSettingsService.GRADE_PREDICTION_WHAT_IF_ROLE_CODES_KEY,
                    FeatureSettingsService.GRADE_PREDICTION_AT_RISK_ENABLED_KEY,
                    FeatureSettingsService.GRADE_PREDICTION_SHOW_BEST_CASE_KEY,
                    FeatureSettingsService.GRADE_PREDICTION_SHOW_WORST_CASE_KEY,
                    FeatureSettingsService.GRADE_PREDICTION_SHOW_TARGET_NEEDED_KEY,
                    FeatureSettingsService.GRADE_PREDICTION_DEFAULT_ASSUMPTION_KEY,
                    FeatureSettingsService.FACULTY_OFFICIAL_PERIOD_GRADES_AFTER_DEADLINE_KEY,
                    FeatureSettingsService.FACULTY_OFFICIAL_PERIOD_GRADES_AFTER_SUBMISSION_KEY,
                    FeatureSettingsService.FACULTY_OFFICIAL_FINAL_GRADES_AFTER_DEADLINE_KEY,
                    FeatureSettingsService.STUDENT_PORTAL_ENABLED_KEY,
                    FeatureSettingsService.STUDENT_PORTAL_PERIOD_GRADES_AFTER_SUBMISSION_KEY,
                    FeatureSettingsService.STUDENT_PORTAL_FINAL_GRADES_AFTER_SUBMISSION_KEY,
                    FeatureSettingsService.STUDENT_PORTAL_ATTENDANCE_DETAILS_ENABLED_KEY,
                    FeatureSettingsService.SIS_PERIODIC_GRADES_API_ENABLED_KEY,
                ],
            },
            request=request,
        )
        messages.success(request, "Configuration management updated.")
        redirect_url = reverse("admin_portal:configurable_features_settings")
        redirect_params = {}
        if selected_class_override_term:
            redirect_params["term_id"] = selected_class_override_term.id
        if selected_class_override_faculty:
            redirect_params["faculty_user_id"] = selected_class_override_faculty.id
        if selected_class_override_offerings:
            redirect_params["offering_id"] = [offering.id for offering in selected_class_override_offerings]
        if redirect_params:
            redirect_url = f"{redirect_url}?{urlencode(redirect_params, doseq=True)}"
        return redirect(redirect_url)

    from .correction_email_views import configuration_reminder_form

    context = {
        "title": "Configuration Management",
        "correction_reminder_form": configuration_reminder_form(request),
        "form": form,
        "campus_count": campus_queryset.count(),
        "campus_field_rows": [{"campus": campus, "field": form[field_name]} for field_name, campus in form.campus_fields],
        "selected_term": selected_term,
        "selected_faculty": selected_faculty,
        "class_master_list_offerings": list(offering_queryset),
        "selected_offerings": list(selected_offerings),
        "selected_offering_ids": [offering.id for offering in selected_offerings],
        "selected_offering_override_mode": current_selected_offering_override_mode or "INHERIT_DEFAULT",
        "current_enrollment_override_map_size": len(current_enrollment_override_map),
    }
    context.update(_scope_context(request))
    from apps.accounts.login_control import LoginAccessService
    from apps.admin_portal.login_control_views import ClearanceLoginPolicyForm
    context["clearance_login_policy_form"] = ClearanceLoginPolicyForm(auto_id="id_clearance_login_%s", initial={
        "enabled": LoginAccessService.automatic_enabled(tenant_id),
        "delay_days": LoginAccessService.automatic_delay_days(tenant_id),
    })
    return render(request, "admin_portal/tools/configurable_features.html", context)


@portal_required("ADMIN")
@permission_required("actual_data_reset.run")
def actual_data_reset_view(request):
    result = None
    production_safety_error = ActualDataResetService.production_safety_error(request.user)
    if request.method == "POST":
        reset_scope = request.POST.get("reset_scope") or ""
        include_enrollments = request.POST.get("include_enrollments") == "on"
        valid_reset_scopes = {"full", "faculty_grade_transactions"}
        confirmation = (request.POST.get("confirmation_phrase") or "").strip()
        reset_reason = (request.POST.get("reset_reason") or "").strip()
        understood = request.POST.get("understood") == "on"
        if production_safety_error:
            messages.error(request, production_safety_error)
        elif reset_scope not in valid_reset_scopes:
            messages.error(request, "Data reset was not run. Choose a valid reset scope.")
        elif not reset_reason:
            messages.error(request, "Data reset was not run. Enter the operational reason for audit accountability.")
        else:
            expected_phrase = (
                ActualDataResetService.TRANSACTIONAL_CONFIRMATION_PHRASE
                if reset_scope == "faculty_grade_transactions"
                else ActualDataResetService.CONFIRMATION_PHRASE
            )
            if confirmation != expected_phrase or not understood:
                messages.error(
                    request,
                    "Data reset was not run. Tick the acknowledgement and type the exact confirmation phrase.",
                )
            else:
                if reset_scope == "faculty_grade_transactions":
                    preview = ActualDataResetService.transactional_preview(include_enrollments=include_enrollments)
                    result = ActualDataResetService.reset_faculty_grade_transactions(
                        include_enrollments=include_enrollments
                    )
                    success_message = "Faculty assignments and grading transaction reset completed."
                else:
                    preview = ActualDataResetService.preview()
                    result = ActualDataResetService.reset(
                        preserve_session_key=getattr(request.session, "session_key", None)
                    )
                    success_message = "Actual data reset completed."
                AuditService.log_event(
                    action="RESET",
                    portal="ADMIN",
                    entity_type="ActualDataReset",
                    actor=request.user,
                    after_data={
                        "deleted_table_count": len(result.get("deleted") or []),
                        "removed_files": result.get("removed_files", 0),
                    },
                    metadata={
                        "critical_action": True,
                        "reason": reset_reason,
                        "reset_scope": reset_scope,
                        "include_enrollments": include_enrollments if reset_scope == "faculty_grade_transactions" else None,
                        "confirmation_required": True,
                        "confirmation_phrase": expected_phrase,
                        "impact_summary": {
                            "delete_total": preview.get("delete_total", 0),
                            "tenant_settings_count": preview.get("tenant_settings_count", 0),
                            "users_kept": preview.get("users_count", 0),
                        },
                        "audit_export_path": result.get("audit_export_path"),
                        "audit_export_count": result.get("audit_export_count", 0),
                        "backup_path": result.get("backup_path"),
                        "backup_validation": result.get("backup_validation"),
                        "audit_export_validation": result.get("audit_export_validation"),
                    },
                    request=None,
                )
                messages.success(request, success_message)

    context = {
        "preview": ActualDataResetService.preview(),
        "transactional_preview": ActualDataResetService.transactional_preview(),
        "transactional_preview_with_enrollments": ActualDataResetService.transactional_preview(include_enrollments=True),
        "result": result,
        "production_safety_error": production_safety_error,
    }
    context.update(_scope_context(request))
    return render(request, "admin_portal/tools/actual_data_reset.html", context)


@portal_required("ADMIN")
@permission_required("system_settings.update")
def template_governance_settings_view(request):
    tenant_id = getattr(request, "scope", {}).get("tenant_id")
    if not tenant_id:
        messages.error(request, "Select a tenant scope first.")
        return _redirect_back_or_default(request, "admin_portal:dashboard")

    role_queryset = Role.objects.filter(is_active=True).order_by("name")
    current_snapshot = TemplateGovernanceWorkflowService.get_workflow_snapshot(tenant_id=tenant_id)
    current_stage_map = {row["code"]: row["role_codes"] for row in current_snapshot["stages"]}

    form = TemplateGovernanceSettingForm(
        request.POST or None,
        initial={
            "draft_roles": role_queryset.filter(
                code__in=current_stage_map.get(TemplateGovernanceWorkflowService.STAGE_DRAFT, [])
            ),
            "submit_roles": role_queryset.filter(
                code__in=current_stage_map.get(TemplateGovernanceWorkflowService.STAGE_SUBMIT_FOR_APPROVAL, [])
            ),
            "approval_review_roles": role_queryset.filter(
                code__in=current_stage_map.get(TemplateGovernanceWorkflowService.STAGE_APPROVAL_REVIEW, [])
            ),
            "publish_roles": role_queryset.filter(
                code__in=current_stage_map.get(TemplateGovernanceWorkflowService.STAGE_PUBLISH, [])
            ),
            "hotfix_request_roles": role_queryset.filter(
                code__in=current_stage_map.get(TemplateGovernanceWorkflowService.STAGE_HOTFIX_REQUEST, [])
            ),
            "hotfix_review_apply_roles": role_queryset.filter(
                code__in=current_stage_map.get(TemplateGovernanceWorkflowService.STAGE_HOTFIX_REVIEW_APPLY, [])
            ),
            "sequential_approval_enabled": current_snapshot["sequential_template_approval_enabled"],
            "approval_review_step_roles": role_queryset.filter(
                code__in=(current_snapshot.get("approval_steps") or [{}])[0].get("role_codes", [])
            ),
            "approval_final_step_roles": role_queryset.filter(
                code__in=(current_snapshot.get("approval_steps") or [{}, {}])[1].get("role_codes", [])
                if len(current_snapshot.get("approval_steps", [])) > 1
                else []
            ),
            "sequential_hotfix_enabled": current_snapshot["sequential_hotfix_enabled"],
            "hotfix_review_step_roles": role_queryset.filter(
                code__in=(current_snapshot.get("hotfix_steps") or [{}])[0].get("role_codes", [])
            ),
            "hotfix_apply_step_roles": role_queryset.filter(
                code__in=(current_snapshot.get("hotfix_steps") or [{}, {}])[1].get("role_codes", [])
                if len(current_snapshot.get("hotfix_steps", [])) > 1
                else []
            ),
            "require_approval_before_publish": current_snapshot["require_approval_before_publish"],
            "allow_same_user_submit_review": current_snapshot["allow_same_user_submit_review"],
            "allow_same_user_review_approve": current_snapshot["allow_same_user_review_approve"],
            "allow_same_user_review_publish": current_snapshot["allow_same_user_review_publish"],
            "allow_same_user_hotfix_request_apply": current_snapshot["allow_same_user_hotfix_request_apply"],
            "allow_same_user_hotfix_review_apply": current_snapshot["allow_same_user_hotfix_review_apply"],
        },
        role_queryset=role_queryset,
    )
    _style_form(form)

    if request.method == "POST" and form.is_valid():
        selected_draft_roles = list(form.cleaned_data["draft_roles"].values_list("code", flat=True))
        selected_submit_roles = list(form.cleaned_data["submit_roles"].values_list("code", flat=True))
        selected_review_roles = list(form.cleaned_data["approval_review_roles"].values_list("code", flat=True))
        selected_publish_roles = list(form.cleaned_data["publish_roles"].values_list("code", flat=True))
        selected_hotfix_request_roles = list(form.cleaned_data["hotfix_request_roles"].values_list("code", flat=True))
        selected_hotfix_review_apply_roles = list(
            form.cleaned_data["hotfix_review_apply_roles"].values_list("code", flat=True)
        )
        selected_approval_review_step_roles = list(
            form.cleaned_data["approval_review_step_roles"].values_list("code", flat=True)
        )
        selected_approval_final_step_roles = list(
            form.cleaned_data["approval_final_step_roles"].values_list("code", flat=True)
        )
        selected_hotfix_review_step_roles = list(
            form.cleaned_data["hotfix_review_step_roles"].values_list("code", flat=True)
        )
        selected_hotfix_apply_step_roles = list(
            form.cleaned_data["hotfix_apply_step_roles"].values_list("code", flat=True)
        )

        SystemSettingService.set(
            TemplateGovernanceWorkflowService.STAGE_ROLE_KEYS[TemplateGovernanceWorkflowService.STAGE_DRAFT],
            selected_draft_roles,
            tenant_id=tenant_id,
            value_type="JSON",
            is_active=True,
        )
        SystemSettingService.set(
            TemplateGovernanceWorkflowService.STAGE_ROLE_KEYS[
                TemplateGovernanceWorkflowService.STAGE_SUBMIT_FOR_APPROVAL
            ],
            selected_submit_roles,
            tenant_id=tenant_id,
            value_type="JSON",
            is_active=True,
        )
        SystemSettingService.set(
            TemplateGovernanceWorkflowService.STAGE_ROLE_KEYS[
                TemplateGovernanceWorkflowService.STAGE_APPROVAL_REVIEW
            ],
            selected_review_roles,
            tenant_id=tenant_id,
            value_type="JSON",
            is_active=True,
        )
        SystemSettingService.set(
            TemplateGovernanceWorkflowService.STAGE_ROLE_KEYS[TemplateGovernanceWorkflowService.STAGE_PUBLISH],
            selected_publish_roles,
            tenant_id=tenant_id,
            value_type="JSON",
            is_active=True,
        )
        SystemSettingService.set(
            TemplateGovernanceWorkflowService.STAGE_ROLE_KEYS[
                TemplateGovernanceWorkflowService.STAGE_HOTFIX_REQUEST
            ],
            selected_hotfix_request_roles,
            tenant_id=tenant_id,
            value_type="JSON",
            is_active=True,
        )
        SystemSettingService.set(
            TemplateGovernanceWorkflowService.STAGE_ROLE_KEYS[
                TemplateGovernanceWorkflowService.STAGE_HOTFIX_REVIEW_APPLY
            ],
            selected_hotfix_review_apply_roles,
            tenant_id=tenant_id,
            value_type="JSON",
            is_active=True,
        )
        SystemSettingService.set(
            TemplateGovernanceWorkflowService.SEQUENTIAL_APPROVAL_ENABLED_KEY,
            bool(form.cleaned_data["sequential_approval_enabled"]),
            tenant_id=tenant_id,
            value_type="BOOL",
            is_active=True,
        )
        SystemSettingService.set(
            TemplateGovernanceWorkflowService.APPROVAL_REVIEW_STEP_ROLE_CODES_KEY,
            selected_approval_review_step_roles,
            tenant_id=tenant_id,
            value_type="JSON",
            is_active=True,
        )
        SystemSettingService.set(
            TemplateGovernanceWorkflowService.APPROVAL_FINAL_STEP_ROLE_CODES_KEY,
            selected_approval_final_step_roles,
            tenant_id=tenant_id,
            value_type="JSON",
            is_active=True,
        )
        SystemSettingService.set(
            TemplateGovernanceWorkflowService.SEQUENTIAL_HOTFIX_ENABLED_KEY,
            bool(form.cleaned_data["sequential_hotfix_enabled"]),
            tenant_id=tenant_id,
            value_type="BOOL",
            is_active=True,
        )
        SystemSettingService.set(
            TemplateGovernanceWorkflowService.HOTFIX_REVIEW_STEP_ROLE_CODES_KEY,
            selected_hotfix_review_step_roles,
            tenant_id=tenant_id,
            value_type="JSON",
            is_active=True,
        )
        SystemSettingService.set(
            TemplateGovernanceWorkflowService.HOTFIX_APPLY_STEP_ROLE_CODES_KEY,
            selected_hotfix_apply_step_roles,
            tenant_id=tenant_id,
            value_type="JSON",
            is_active=True,
        )
        SystemSettingService.set(
            TemplateGovernanceWorkflowService.REQUIRE_APPROVAL_BEFORE_PUBLISH_KEY,
            bool(form.cleaned_data["require_approval_before_publish"]),
            tenant_id=tenant_id,
            value_type="BOOL",
            is_active=True,
        )
        SystemSettingService.set(
            TemplateGovernanceWorkflowService.ALLOW_SAME_USER_SUBMIT_REVIEW_KEY,
            bool(form.cleaned_data["allow_same_user_submit_review"]),
            tenant_id=tenant_id,
            value_type="BOOL",
            is_active=True,
        )
        SystemSettingService.set(
            TemplateGovernanceWorkflowService.ALLOW_SAME_USER_REVIEW_APPROVE_KEY,
            bool(form.cleaned_data["allow_same_user_review_approve"]),
            tenant_id=tenant_id,
            value_type="BOOL",
            is_active=True,
        )
        SystemSettingService.set(
            TemplateGovernanceWorkflowService.ALLOW_SAME_USER_REVIEW_PUBLISH_KEY,
            bool(form.cleaned_data["allow_same_user_review_publish"]),
            tenant_id=tenant_id,
            value_type="BOOL",
            is_active=True,
        )
        SystemSettingService.set(
            TemplateGovernanceWorkflowService.ALLOW_SAME_USER_HOTFIX_REQUEST_APPLY_KEY,
            bool(form.cleaned_data["allow_same_user_hotfix_request_apply"]),
            tenant_id=tenant_id,
            value_type="BOOL",
            is_active=True,
        )
        SystemSettingService.set(
            TemplateGovernanceWorkflowService.ALLOW_SAME_USER_HOTFIX_REVIEW_APPLY_KEY,
            bool(form.cleaned_data["allow_same_user_hotfix_review_apply"]),
            tenant_id=tenant_id,
            value_type="BOOL",
            is_active=True,
        )

        AuditService.log_event(
            action="UPDATE_SYSTEM_SETTING",
            portal="ADMIN",
            entity_type="SystemSetting",
            entity_id=f"tenant:{tenant_id}:template-governance",
            actor=request.user,
            tenant=tenant_id,
            campus=getattr(request, "scope", {}).get("campus_id"),
            before_data=current_snapshot,
            after_data={
                "require_approval_before_publish": bool(form.cleaned_data["require_approval_before_publish"]),
                "sequential_template_approval_enabled": bool(form.cleaned_data["sequential_approval_enabled"]),
                "sequential_hotfix_enabled": bool(form.cleaned_data["sequential_hotfix_enabled"]),
                "allow_same_user_submit_review": bool(form.cleaned_data["allow_same_user_submit_review"]),
                "allow_same_user_review_approve": bool(form.cleaned_data["allow_same_user_review_approve"]),
                "allow_same_user_review_publish": bool(form.cleaned_data["allow_same_user_review_publish"]),
                "allow_same_user_hotfix_request_apply": bool(
                    form.cleaned_data["allow_same_user_hotfix_request_apply"]
                ),
                "allow_same_user_hotfix_review_apply": bool(
                    form.cleaned_data["allow_same_user_hotfix_review_apply"]
                ),
                "stages": [
                    {
                        "code": TemplateGovernanceWorkflowService.STAGE_DRAFT,
                        "label": TemplateGovernanceWorkflowService.stage_label(
                            TemplateGovernanceWorkflowService.STAGE_DRAFT
                        ),
                        "role_codes": selected_draft_roles,
                    },
                    {
                        "code": TemplateGovernanceWorkflowService.STAGE_SUBMIT_FOR_APPROVAL,
                        "label": TemplateGovernanceWorkflowService.stage_label(
                            TemplateGovernanceWorkflowService.STAGE_SUBMIT_FOR_APPROVAL
                        ),
                        "role_codes": selected_submit_roles,
                    },
                    {
                        "code": TemplateGovernanceWorkflowService.STAGE_APPROVAL_REVIEW,
                        "label": TemplateGovernanceWorkflowService.stage_label(
                            TemplateGovernanceWorkflowService.STAGE_APPROVAL_REVIEW
                        ),
                        "role_codes": selected_review_roles,
                    },
                    {
                        "code": TemplateGovernanceWorkflowService.STAGE_PUBLISH,
                        "label": TemplateGovernanceWorkflowService.stage_label(
                            TemplateGovernanceWorkflowService.STAGE_PUBLISH
                        ),
                        "role_codes": selected_publish_roles,
                    },
                    {
                        "code": TemplateGovernanceWorkflowService.STAGE_HOTFIX_REQUEST,
                        "label": TemplateGovernanceWorkflowService.stage_label(
                            TemplateGovernanceWorkflowService.STAGE_HOTFIX_REQUEST
                        ),
                        "role_codes": selected_hotfix_request_roles,
                    },
                    {
                        "code": TemplateGovernanceWorkflowService.STAGE_HOTFIX_REVIEW_APPLY,
                        "label": TemplateGovernanceWorkflowService.stage_label(
                            TemplateGovernanceWorkflowService.STAGE_HOTFIX_REVIEW_APPLY
                        ),
                        "role_codes": selected_hotfix_review_apply_roles,
                    },
                ],
                "approval_steps": [
                    {
                        "code": TemplateGovernanceWorkflowService.STEP_TEMPLATE_REVIEW,
                        "label": "Template Review",
                        "role_codes": selected_approval_review_step_roles,
                    },
                    {
                        "code": TemplateGovernanceWorkflowService.STEP_TEMPLATE_APPROVAL,
                        "label": "Final Approval",
                        "role_codes": selected_approval_final_step_roles,
                    },
                ],
                "hotfix_steps": [
                    {
                        "code": TemplateGovernanceWorkflowService.STEP_HOTFIX_REVIEW,
                        "label": "Hotfix Review",
                        "role_codes": selected_hotfix_review_step_roles,
                    },
                    {
                        "code": TemplateGovernanceWorkflowService.STEP_HOTFIX_APPLY,
                        "label": "Hotfix Final Apply",
                        "role_codes": selected_hotfix_apply_step_roles,
                    },
                ],
            },
            metadata={
                "setting_keys": [
                    *TemplateGovernanceWorkflowService.STAGE_ROLE_KEYS.values(),
                    TemplateGovernanceWorkflowService.SEQUENTIAL_APPROVAL_ENABLED_KEY,
                    TemplateGovernanceWorkflowService.APPROVAL_REVIEW_STEP_ROLE_CODES_KEY,
                    TemplateGovernanceWorkflowService.APPROVAL_FINAL_STEP_ROLE_CODES_KEY,
                    TemplateGovernanceWorkflowService.SEQUENTIAL_HOTFIX_ENABLED_KEY,
                    TemplateGovernanceWorkflowService.HOTFIX_REVIEW_STEP_ROLE_CODES_KEY,
                    TemplateGovernanceWorkflowService.HOTFIX_APPLY_STEP_ROLE_CODES_KEY,
                    TemplateGovernanceWorkflowService.REQUIRE_APPROVAL_BEFORE_PUBLISH_KEY,
                    TemplateGovernanceWorkflowService.ALLOW_SAME_USER_SUBMIT_REVIEW_KEY,
                    TemplateGovernanceWorkflowService.ALLOW_SAME_USER_REVIEW_APPROVE_KEY,
                    TemplateGovernanceWorkflowService.ALLOW_SAME_USER_REVIEW_PUBLISH_KEY,
                    TemplateGovernanceWorkflowService.ALLOW_SAME_USER_HOTFIX_REQUEST_APPLY_KEY,
                    TemplateGovernanceWorkflowService.ALLOW_SAME_USER_HOTFIX_REVIEW_APPLY_KEY,
                ],
            },
            request=request,
        )
        messages.success(request, "Template governance workflow updated.")
        return _redirect_back_or_default(request, "admin_portal:template_governance_settings")

    stage_cards = []
    for stage in current_snapshot["stages"]:
        stage_cards.append(
            {
                "label": stage["label"],
                "role_names": list(role_queryset.filter(code__in=stage["role_codes"]).values_list("name", flat=True)),
                "role_codes": stage["role_codes"],
            }
        )

    context = {
        "title": "Template Governance",
        "form": form,
        "stage_cards": stage_cards,
        "workflow_snapshot": current_snapshot,
    }
    context.update(_scope_context(request))
    return render(request, "admin_portal/tools/template_governance.html", context)


def _scoped_users_queryset(request):
    qs = User.objects.all().order_by("username")
    if request.user.is_superuser:
        return qs
    tenant_ids = getattr(request, "scope", {}).get("tenant_ids", [])
    campus_ids = getattr(request, "scope", {}).get("campus_ids", [])
    return (
        qs.filter(
            Q(default_tenant_id__in=tenant_ids)
            | Q(default_campus_id__in=campus_ids)
            | Q(user_roles__tenant_id__in=tenant_ids)
            | Q(user_roles__campus_id__in=campus_ids)
            | Q(user_roles__tenant__isnull=True)
        )
        .distinct()
        .order_by("username")
    )


def _scoped_audit_queryset(request):
    queryset = AuditLog.objects.select_related("actor_user", "tenant", "campus").order_by("-created_at")
    return AuditService.visible_to(queryset, request.user, scope=getattr(request, "scope", {}))



_SENSITIVE_AUDIT_KEY_PARTS = ("password", "otp", "token", "secret", "api_key")


def _is_sensitive_audit_key(key):
    normalized_key = str(key).strip().lower()
    return any(part in normalized_key for part in _SENSITIVE_AUDIT_KEY_PARTS)


def _safe_audit_payload(value):
    if isinstance(value, dict):
        return {
            str(key): (
                "[REDACTED]"
                if _is_sensitive_audit_key(key)
                else _safe_audit_payload(item)
            )
            for key, item in value.items()
        }
    if isinstance(value, list):
        return [_safe_audit_payload(item) for item in value]
    return value


def _audit_display_value(value):
    if value is None:
        return "-"
    if isinstance(value, (dict, list)):
        return json.dumps(value, indent=2, sort_keys=True, default=str)
    return str(value)


def _active_user_activity_rows(request, limit=25):
    now = timezone.now()
    tenant_id = getattr(request, "scope", {}).get("tenant_id")
    default_timeout_minutes = max((getattr(settings, "SESSION_COOKIE_AGE", 3600) or 3600) // 60, 1)
    session_timeout = timedelta(
        minutes=FeatureSettingsService.get_session_timeout_minutes(
            tenant_id=tenant_id,
            default=default_timeout_minutes,
        )
    )
    active_sessions = Session.objects.filter(expire_date__gte=now).order_by("-expire_date")[:500]

    active_user_ids = []
    session_map = {}
    for sess in active_sessions:
        try:
            decoded = sess.get_decoded()
        except Exception:
            continue
        raw_user_id = decoded.get("_auth_user_id")
        user_id = _safe_int(raw_user_id)
        if not user_id or user_id in session_map:
            continue
        session_map[user_id] = sess
        active_user_ids.append(user_id)

    if not active_user_ids:
        return []

    visible_users_qs = _scoped_users_queryset(request).filter(id__in=active_user_ids).select_related(
        "default_tenant", "default_campus"
    )
    visible_users = {u.id: u for u in visible_users_qs}
    if not visible_users:
        return []

    audit_map = {}
    for log in _scoped_audit_queryset(request).filter(actor_user_id__in=visible_users.keys()).order_by("-created_at"):
        if log.actor_user_id not in audit_map:
            audit_map[log.actor_user_id] = log
        if len(audit_map) == len(visible_users):
            break

    rows = []
    for user_id in active_user_ids:
        user = visible_users.get(user_id)
        if not user:
            continue
        session_obj = session_map.get(user_id)
        last_log = audit_map.get(user_id)
        activity_anchor = None
        if last_log and last_log.created_at:
            activity_anchor = last_log.created_at
        elif getattr(user, "last_login", None):
            activity_anchor = user.last_login

        effective_session_expires_at = session_obj.expire_date if session_obj else None
        if activity_anchor and session_timeout.total_seconds() > 0:
            policy_expires_at = activity_anchor + session_timeout
            if effective_session_expires_at is None or policy_expires_at < effective_session_expires_at:
                effective_session_expires_at = policy_expires_at

        if effective_session_expires_at and effective_session_expires_at <= now:
            continue

        activity_label = "No recent activity"
        if last_log:
            activity_label = last_log.route_name or f"{last_log.action} {last_log.entity_type}".strip()
        rows.append(
            {
                "user": user,
                "session_expires_at": effective_session_expires_at,
                "last_activity_at": last_log.created_at if last_log else None,
                "last_activity_label": activity_label,
                "last_activity_action": last_log.action if last_log else None,
                "last_activity_entity": last_log.entity_type if last_log else None,
            }
        )

    rows.sort(
        key=lambda item: (
            item["last_activity_at"] is not None,
            item["last_activity_at"] or now,
        ),
        reverse=True,
    )
    return rows[:limit]


def _administrable_users(request, permission_code):
    return AccountScope(request.user, permission_code).for_account_mutation(request.user)


def _users_page_filters(request, queryset, authority):
    tenant_id = _safe_int(request.GET.get("tenant_id"))
    campus_id = _safe_int(request.GET.get("campus_id"))
    staff = request.GET.get("is_staff", "").strip()
    scoped_roles = authority.scoped_assignments(UserRole.objects.filter(user_id=OuterRef("pk")))
    if tenant_id:
        queryset = queryset.filter(
            Q(default_tenant_id=tenant_id)
            | Q(default_tenant__isnull=True, default_campus__tenant_id=tenant_id)
            | Exists(scoped_roles.filter(actual_tenant=tenant_id)),
        )
    if campus_id:
        queryset = queryset.filter(Q(default_campus_id=campus_id) | Exists(scoped_roles.filter(campus_id=campus_id)))
    if staff in {"0", "1"}:
        queryset = queryset.filter(is_staff=staff == "1")
    return _search_accounts(queryset, request.GET.get("q", "").strip())


def _search_accounts(queryset, query):
    if not query:
        return queryset
    queryset = queryset.filter(Q(username__icontains=query) | Q(email__icontains=query)) | queryset.filter(
        *[Q(first_name__icontains=part) | Q(middle_name__icontains=part) | Q(last_name__icontains=part)
          for part in query.split()[:10]],
    )
    return queryset


def _user_list_query(request):
    return {key: request.GET[key] for key in ("tenant_id", "campus_id", "is_staff", "q") if request.GET.get(key)}


def _users_without_roles_context(request, queryset, authority):
    assignments = UserRole.objects.filter(user_id=OuterRef("pk"))
    history_is_complete = authority.superuser and not authority.denies
    history = assignments if history_is_complete else authority.assignment_history(assignments)
    rows = queryset.filter(~Exists(effective_assignments().filter(user_id=OuterRef("pk")))).annotate(
        has_role_history=Exists(history),
        has_disabled_role=Exists(history.filter(role__is_active=False)),
        has_inactive_role=Exists(history.filter(is_active=False)),
    ).select_related("default_tenant", "default_campus__tenant", "default_department")
    rows = _search_accounts(rows, request.GET.get("roles_q", "").strip())
    page = _get_page(request, rows.order_by("username", "pk"), page_param="roles_page")
    assign_scope = AccountScope(request.user, ASSIGN_ROLES)
    deactivate_scope = AccountScope(request.user, DEACTIVATE_ROLES)
    allowed = {user.pk for user in page} if assign_scope.grants or deactivate_scope.grants else set()
    for user in page:
        user.administration_read_only = user.is_superuser and not request.user.is_superuser
        user.can_manage_roles = user.pk in allowed and not user.administration_read_only
    list_filters = _user_list_query(request)
    drawer_query = {**list_filters, "roles_drawer": "1", "roles_q": request.GET.get("roles_q", "").strip()}
    return {
        "roles_page": page,
        "history_is_complete": history_is_complete,
        "roles_q": drawer_query["roles_q"],
        "drawer_query": urlencode(drawer_query),
        "list_filters": list_filters,
    }


@portal_required("ADMIN")
@permission_required("tenants.read")
def tenant_list_view(request):
    queryset = AdminScopeService.scoped_tenants(request)
    q = request.GET.get("q", "").strip()
    if q:
        queryset = queryset.filter(Q(code__icontains=q) | Q(name__icontains=q))
    context = {"q": q}
    context.update(_active_inactive_pages(request, queryset))
    _with_inactive_record_metadata(request, context, model_key="tenant")
    context.update(_scope_context(request))
    return render(request, "admin_portal/organization/tenant_list.html", context)


@portal_required("ADMIN")
@permission_required("tenants.create")
def tenant_create_view(request):
    form = TenantForm(request.POST or None)
    _style_form(form)
    if request.method == "POST" and form.is_valid():
        tenant = form.save()
        AuditService.log_event(
            action="CREATE",
            portal="ADMIN",
            entity_type="Tenant",
            entity_id=tenant.id,
            actor=request.user,
            after_data=model_before_after(tenant),
            request=request,
        )
        messages.success(request, "Tenant created.")
        return _redirect_back_or_default(request, "admin_portal:tenant_list")
    context = {"form": form, "title": "Create Tenant"}
    context.update(_scope_context(request))
    return render(request, "admin_portal/shared/form_page.html", context)


@portal_required("ADMIN")
@permission_required("tenants.update")
def tenant_update_view(request, tenant_id: int):
    tenant = get_object_or_404(AdminScopeService.scoped_tenants(request), id=tenant_id)
    before = model_before_after(tenant)
    form = TenantForm(request.POST or None, instance=tenant)
    _style_form(form)
    if request.method == "POST" and form.is_valid():
        tenant = form.save()
        AuditService.log_event(
            action="UPDATE",
            portal="ADMIN",
            entity_type="Tenant",
            entity_id=tenant.id,
            actor=request.user,
            before_data=before,
            after_data=model_before_after(tenant),
            request=request,
        )
        messages.success(request, "Tenant updated.")
        return _redirect_back_or_default(request, "admin_portal:tenant_list")
    context = {"form": form, "title": f"Edit Tenant: {tenant.code}"}
    context.update(_scope_context(request))
    return render(request, "admin_portal/shared/form_page.html", context)


@portal_required("ADMIN")
@permission_required("campuses.read")
def campus_list_view(request):
    queryset = AdminScopeService.scoped_campuses(request)
    if request.GET.get("tenant_id"):
        queryset = queryset.filter(tenant_id=request.GET.get("tenant_id"))
    q = request.GET.get("q", "").strip()
    if q:
        queryset = queryset.filter(Q(code__icontains=q) | Q(name__icontains=q))
    context = {"q": q}
    context.update(_active_inactive_pages(request, queryset))
    _with_inactive_record_metadata(request, context, model_key="campus")
    context.update(_scope_context(request))
    return render(request, "admin_portal/organization/campus_list.html", context)


@portal_required("ADMIN")
@permission_required("campuses.create")
def campus_create_view(request):
    form = CampusForm(request.POST or None, tenant_queryset=AdminScopeService.scoped_tenants(request))
    _style_form(form)
    if request.method == "POST" and form.is_valid():
        campus = form.save()
        AuditService.log_event(
            action="CREATE",
            portal="ADMIN",
            entity_type="Campus",
            entity_id=campus.id,
            actor=request.user,
            after_data=model_before_after(campus),
            request=request,
        )
        messages.success(request, "Campus created.")
        return _redirect_back_or_default(request, "admin_portal:campus_list")
    context = {"form": form, "title": "Create Campus"}
    context.update(_scope_context(request))
    return render(request, "admin_portal/shared/form_page.html", context)


@portal_required("ADMIN")
@permission_required("campuses.update")
def campus_update_view(request, campus_id: int):
    campus = get_object_or_404(AdminScopeService.scoped_campuses(request), id=campus_id)
    before = model_before_after(campus)
    form = CampusForm(
        request.POST or None,
        instance=campus,
        tenant_queryset=AdminScopeService.scoped_tenants(request),
    )
    _style_form(form)
    if request.method == "POST" and form.is_valid():
        campus = form.save()
        AuditService.log_event(
            action="UPDATE",
            portal="ADMIN",
            entity_type="Campus",
            entity_id=campus.id,
            actor=request.user,
            before_data=before,
            after_data=model_before_after(campus),
            request=request,
        )
        messages.success(request, "Campus updated.")
        return _redirect_back_or_default(request, "admin_portal:campus_list")
    context = {"form": form, "title": f"Edit Campus: {campus.code}"}
    context.update(_scope_context(request))
    return render(request, "admin_portal/shared/form_page.html", context)


@portal_required("ADMIN")
@permission_required("departments.read")
def department_list_view(request):
    queryset = AdminScopeService.scoped_departments(request)
    selected_tenant_id = _safe_int(request.GET.get("tenant_id"))
    selected_campus_id = _safe_int(request.GET.get("campus_id"))
    if selected_tenant_id:
        queryset = queryset.filter(tenant_id=selected_tenant_id)
    if selected_campus_id:
        queryset = queryset.filter(campus_id=selected_campus_id)
    if request.GET.get("parent_id"):
        parent_ids = AdminScopeService.expand_department_filter_ids(
            request.GET.get("parent_id"),
            campus_id=_safe_int(request.GET.get("campus_id")),
        )
        queryset = queryset.filter(Q(id__in=parent_ids) | Q(parent_id__in=parent_ids))
    if request.GET.get("operation_branch"):
        queryset = queryset.filter(operation_branch=request.GET.get("operation_branch"))
    if request.GET.get("unit_type"):
        queryset = queryset.filter(unit_type=request.GET.get("unit_type"))
    q = request.GET.get("q", "").strip()
    if q:
        queryset = queryset.filter(Q(code__icontains=q) | Q(name__icontains=q))
    parent_departments = AdminScopeService.scoped_departments(request).filter(parent__isnull=True)
    if selected_tenant_id:
        parent_departments = parent_departments.filter(tenant_id=selected_tenant_id)
    if selected_campus_id:
        parent_departments = parent_departments.filter(campus_id=selected_campus_id)

    context = {
        **_active_inactive_pages(request, queryset),
        "q": q,
        "operation_branch_choices": Department.OperationBranch.choices,
        "unit_type_choices": Department.UnitType.choices,
        "parent_departments": parent_departments.order_by("campus__code", "code"),
        "selected_campus_id": selected_campus_id,
    }
    _with_inactive_record_metadata(request, context, model_key="department")
    context.update(_scope_context(request))
    return render(request, "admin_portal/organization/department_list.html", context)


@portal_required("ADMIN")
@permission_required("departments.create")
def department_create_view(request):
    form = DepartmentForm(
        request.POST or None,
        tenant_queryset=AdminScopeService.scoped_tenants(request),
        campus_queryset=AdminScopeService.scoped_campuses(request),
        parent_queryset=AdminScopeService.scoped_departments(request),
    )
    _style_form(form)
    if request.method == "POST" and form.is_valid():
        department = form.save()
        AuditService.log_event(
            action="CREATE",
            portal="ADMIN",
            entity_type="Department",
            entity_id=department.id,
            actor=request.user,
            after_data=model_before_after(department),
            request=request,
        )
        messages.success(request, "Department created.")
        return _redirect_back_or_default(request, "admin_portal:department_list")
    context = {"form": form, "title": "Create Department"}
    context.update(_scope_context(request))
    return render(request, "admin_portal/shared/form_page.html", context)


@portal_required("ADMIN")
@permission_required("departments.update")
def department_update_view(request, department_id: int):
    department = get_object_or_404(AdminScopeService.scoped_departments(request), id=department_id)
    before = model_before_after(department)
    form = DepartmentForm(
        request.POST or None,
        instance=department,
        tenant_queryset=AdminScopeService.scoped_tenants(request),
        campus_queryset=AdminScopeService.scoped_campuses(request),
        parent_queryset=AdminScopeService.scoped_departments(request),
    )
    _style_form(form)
    if request.method == "POST" and form.is_valid():
        department = form.save()
        AuditService.log_event(
            action="UPDATE",
            portal="ADMIN",
            entity_type="Department",
            entity_id=department.id,
            actor=request.user,
            before_data=before,
            after_data=model_before_after(department),
            request=request,
        )
        messages.success(request, "Department updated.")
        return _redirect_back_or_default(request, "admin_portal:department_list")
    context = {"form": form, "title": f"Edit Department: {department.code}"}
    context.update(_scope_context(request))
    return render(request, "admin_portal/shared/form_page.html", context)


@portal_required("ADMIN")
@permission_required("programs.read")
def program_list_view(request):
    queryset = AdminScopeService.scoped_programs(request)
    if request.GET.get("tenant_id"):
        queryset = queryset.filter(tenant_id=request.GET.get("tenant_id"))
    if request.GET.get("campus_id"):
        queryset = queryset.filter(campus_id=request.GET.get("campus_id"))
    q = request.GET.get("q", "").strip()
    if q:
        queryset = queryset.filter(Q(code__icontains=q) | Q(name__icontains=q))
    context = {"q": q}
    context.update(_active_inactive_pages(request, queryset))
    _with_inactive_record_metadata(request, context, model_key="program")
    context.update(_scope_context(request))
    return render(request, "admin_portal/organization/program_list.html", context)


@portal_required("ADMIN")
@permission_required("programs.create")
def program_create_view(request):
    form = ProgramForm(
        request.POST or None,
        tenant_queryset=AdminScopeService.scoped_tenants(request),
        campus_queryset=AdminScopeService.scoped_campuses(request),
        department_queryset=AdminScopeService.active_scoped_departments(request),
    )
    _style_form(form)
    if request.method == "POST" and form.is_valid():
        program = form.save()
        AuditService.log_event(
            action="CREATE",
            portal="ADMIN",
            entity_type="Program",
            entity_id=program.id,
            actor=request.user,
            after_data=model_before_after(program),
            request=request,
        )
        messages.success(request, "Program created.")
        return _redirect_back_or_default(request, "admin_portal:program_list")
    context = {"form": form, "title": "Create Program"}
    context.update(_scope_context(request))
    return render(request, "admin_portal/shared/form_page.html", context)


@portal_required("ADMIN")
@permission_required("programs.update")
def program_update_view(request, program_id: int):
    program = get_object_or_404(AdminScopeService.scoped_programs(request), id=program_id)
    before = model_before_after(program)
    form = ProgramForm(
        request.POST or None,
        instance=program,
        tenant_queryset=AdminScopeService.scoped_tenants(request),
        campus_queryset=AdminScopeService.scoped_campuses(request),
        department_queryset=AdminScopeService.active_scoped_departments(request),
    )
    _style_form(form)
    if request.method == "POST" and form.is_valid():
        program = form.save()
        AuditService.log_event(
            action="UPDATE",
            portal="ADMIN",
            entity_type="Program",
            entity_id=program.id,
            actor=request.user,
            before_data=before,
            after_data=model_before_after(program),
            request=request,
        )
        messages.success(request, "Program updated.")
        return _redirect_back_or_default(request, "admin_portal:program_list")
    context = {"form": form, "title": f"Edit Program: {program.code}"}
    context.update(_scope_context(request))
    return render(request, "admin_portal/shared/form_page.html", context)


@portal_required("ADMIN")
@permission_required("users.read")
def user_list_view(request):
    authority = AccountScope(request.user, "users.read")
    queryset = _users_page_filters(request, discoverable_accounts(request.user, authority), authority)
    drawer_mode = request.GET.get("roles_drawer")
    if drawer_mode == "fragment":
        return render(request, "admin_portal/security/users_without_roles_results.html",
                      _users_without_roles_context(request, queryset, authority))
    list_filters = _user_list_query(request)
    drawer_context = {"list_filters": list_filters, "drawer_query": urlencode({**list_filters, "roles_drawer": "1"})}
    if drawer_mode == "1":
        drawer_context.update(_users_without_roles_context(request, queryset, authority))

    queryset = with_protected_status(queryset).select_related("default_tenant", "default_campus", "default_department")
    tenant_filter = request.GET.get("tenant_id", "").strip()
    campus_filter = request.GET.get("campus_id", "").strip()
    staff_filter = request.GET.get("is_staff", "").strip()
    q = request.GET.get("q", "").strip()
    inactive_users = list(queryset.filter(is_active=False).order_by("username"))
    _attach_inactive_user_metadata(request, inactive_users)
    from apps.accounts.login_control import LoginAccessService
    active_users = list(queryset.filter(is_active=True).order_by("username"))
    scope = getattr(request, "scope", {})
    LoginAccessService.decorate_users(active_users + inactive_users, actor=request.user, tenant_id=scope.get("tenant_id"), campus_id=scope.get("campus_id"))
    users = active_users + inactive_users
    writable_ids = set()
    if PermissionService.has_permission(request.user, "users.update", scope.get("tenant_id"), scope.get("campus_id")):
        writable_ids = set(_administrable_users(request, "users.update").filter(
            pk__in=[user.pk for user in users],
        ).values_list("pk", flat=True))
    password_ids = set(_administrable_users(request, CHANGE_PASSWORD).filter(
        pk__in=[user.pk for user in users],
    ).values_list("pk", flat=True)) if PermissionService.has_permission(
        request.user, CHANGE_PASSWORD, scope.get("tenant_id"), scope.get("campus_id"),
    ) else set()
    local_read_ids = set(authority.visible_accounts().filter(
        pk__in=[user.pk for user in users],
    ).values_list("pk", flat=True))
    for user in users:
        user.can_view_account_details = user.pk in local_read_ids
        user.can_change_password = user.pk in password_ids
        user.can_open_roles = True
        user.administration_read_only = not request.user.is_superuser and (user.is_superuser or user.has_super_admin_role)
        user.can_update_account = user.pk in writable_ids and not user.administration_read_only
    context = {
        **drawer_context,
        "open_roles_drawer": drawer_mode == "1",
        "active_users": active_users,
        "inactive_users": inactive_users,
        "q": q,
        "tenant_filter": tenant_filter,
        "campus_filter": campus_filter,
        "staff_filter": staff_filter,
        "privacy_consent_version": getattr(settings, "PRIVACY_CONSENT_VERSION", "2026-03"),
    }
    context.update(_scope_context(request))
    return render(request, "admin_portal/security/user_list.html", context)


@portal_required("ADMIN")
@permission_required("users.read")
def login_lockout_list_view(request):
    queryset = _scoped_login_lockout_queryset(request)
    portal_filter = request.GET.get("portal", "").strip().upper()
    status_filter = request.GET.get("status", "").strip().lower()
    q = request.GET.get("q", "").strip()
    now = timezone.now()

    if portal_filter in {"ADMIN", "FACULTY"}:
        queryset = queryset.filter(portal_code=portal_filter)
    if status_filter == "locked":
        queryset = queryset.filter(locked_until__gt=now)
    elif status_filter == "history":
        queryset = queryset.filter(Q(locked_until__isnull=True) | Q(locked_until__lte=now))
    if q:
        queryset = queryset.filter(
            Q(username__icontains=q)
            | Q(user__email__icontains=q)
            | Q(user__first_name__icontains=q)
            | Q(user__last_name__icontains=q)
        )

    base_queryset = _scoped_login_lockout_queryset(request)
    total_count = base_queryset.count()
    currently_locked_count = base_queryset.filter(locked_until__gt=now).count()
    admin_locked_count = base_queryset.filter(portal_code="ADMIN", locked_until__gt=now).count()
    faculty_locked_count = base_queryset.filter(portal_code="FACULTY", locked_until__gt=now).count()

    scope = getattr(request, "scope", {})
    can_update = PermissionService.has_permission(request.user, "users.update", scope.get("tenant_id"), scope.get("campus_id"))
    page = _get_page(request, queryset)
    rows = list(page)
    target_filter = Q(pk__in=[row.user_id for row in rows if row.user_id])
    for name in {row.username for row in rows if not row.user_id}:
        target_filter |= Q(username__iexact=name)
    known = with_protected_status(User.objects.filter(target_filter))
    targets = {target.pk: target for target in known}
    by_username = defaultdict(list)
    for target in targets.values():
        by_username[target.username.lower()].append(target)
    writable_ids = set(_administrable_users(request, "users.update").filter(
        pk__in=targets,
    ).values_list("pk", flat=True)) if can_update else set()
    for row in rows:
        if row.user_id:
            target = targets.get(row.user_id)
        else:
            matches = by_username[row.username.lower()]
            if len(matches) > 1:
                row.administration_read_only = True
                continue
            target = matches[0] if matches else None
        row.administration_read_only = bool(target and not request.user.is_superuser and (
            target.is_superuser or target.has_super_admin_role
        ))
        row.can_unlock = can_update and not row.administration_read_only and (
            target is None or target.pk in writable_ids
        )
    context = {
        "page_obj": page,
        "portal_filter": portal_filter,
        "status_filter": status_filter,
        "q": q,
        "metric_cards": [
            {
                "label": "Tracked Lockout Records",
                "value": total_count,
                "meta": "All portal lockout state rows in your visible scope.",
            },
            {
                "label": "Currently Locked",
                "value": currently_locked_count,
                "meta": "Accounts temporarily blocked right now.",
            },
            {
                "label": "Admin Portal Locked",
                "value": admin_locked_count,
                "meta": "Locked Admin Portal sign-ins.",
            },
            {
                "label": "Faculty Portal Locked",
                "value": faculty_locked_count,
                "meta": "Locked Faculty Portal sign-ins.",
            },
        ],
        "now": now,
    }
    context.update(_scope_context(request))
    return render(request, "admin_portal/security/login_lockout_list.html", context)


def _lockout_target_id(lockout_state):
    if lockout_state.user_id is not None:
        return lockout_state.user_id
    matches = list(User.objects.filter(username__iexact=lockout_state.username).order_by("pk").values_list("pk", flat=True)[:2])
    if len(matches) > 1:
        raise PermissionDenied("This lockout username matches multiple accounts.")
    return matches[0] if matches else None


@portal_required("ADMIN")
@permission_required("users.update")
@retry_login_write
@transaction.atomic
def login_lockout_unlock_view(request, lockout_id: int):
    if request.method != "POST":
        return redirect("admin_portal:login_lockout_list")
    lockout_state = get_object_or_404(_scoped_login_lockout_queryset(request), id=lockout_id)
    actor = request.user
    target_id = _lockout_target_id(lockout_state)
    audit_scope = AccountAuditScope()
    if target_id is not None:
        actor, target = lock_account_mutation(actor, target_id)
        if not AccountScope(actor, "users.update").for_account_mutation(actor).filter(pk=target.pk).exists():
            raise PermissionDenied("You do not have permission to clear this lockout.")
        audit_scope = account_audit_scope(target)
    lockout_state = get_object_or_404(
        PortalLoginLockoutState.objects.select_for_update(), pk=lockout_state.pk,
        user_id=lockout_state.user_id, username=lockout_state.username,
    )
    if _lockout_target_id(lockout_state) != target_id:
        raise PermissionDenied("The account linked to this lockout changed. Reload and try again.")
    before = {
        "failed_attempt_count": lockout_state.failed_attempt_count,
        "locked_until": lockout_state.locked_until.isoformat() if lockout_state.locked_until else None,
        "last_failed_at": lockout_state.last_failed_at.isoformat() if lockout_state.last_failed_at else None,
    }
    lockout_state.failed_attempt_count = 0
    lockout_state.window_started_at = None
    lockout_state.last_failed_at = None
    lockout_state.locked_until = None
    lockout_state.save(update_fields=["failed_attempt_count", "window_started_at", "last_failed_at", "locked_until", "updated_at"])
    AuditService.log_event(
        action="LOGIN_LOCKOUT_UNLOCK",
        portal="ADMIN",
        entity_type="PortalLoginLockoutState",
        entity_id=lockout_state.id,
        actor=actor,
        **audit_scope.audit_kwargs(),
        before_data=before,
        after_data={
            "failed_attempt_count": lockout_state.failed_attempt_count,
            "locked_until": None,
            "last_failed_at": None,
        },
        metadata={
            "target_user_id": target_id,
            "username": lockout_state.username,
            "portal_code": lockout_state.portal_code,
        },
        request=request,
    )
    messages.success(
        request,
        f"Login lockout cleared for {lockout_state.username} ({lockout_state.portal_code.title()} Portal).",
    )
    return _redirect_back_or_default(request, "admin_portal:login_lockout_list")


@portal_required("ADMIN")
@permission_required("users.update")
def faculty_deactivation_schedule_view(request):
    faculty_ids = _administrable_users(request, "users.update").filter(
        Exists(effective_assignments().filter(user_id=OuterRef("pk"), role__code="FACULTY")),
    ).values("pk")
    faculty_queryset = with_protected_status(
        User.objects.filter(id__in=faculty_ids, is_active=True, is_superuser=False),
    ).filter(has_super_admin_role=False).select_related(
        "default_tenant", "default_campus", "default_department",
    ).order_by("last_name", "first_name", "username")

    if request.method == "POST" and request.POST.get("action") == "cancel":
        schedule = get_object_or_404(
            UserDeactivationSchedule.objects.select_related("user"),
            id=_safe_int(request.POST.get("schedule_id")),
            status=UserDeactivationSchedule.Status.PENDING,
            user_id__in=faculty_ids,
        )
        try:
            UserDeactivationService.cancel(schedule=schedule, actor=request.user, request=request)
            messages.success(request, f"Scheduled deactivation cancelled for {schedule.user.username}.")
        except ValidationError as exc:
            messages.error(request, str(exc))
        return redirect("admin_portal:faculty_deactivation_schedule")

    if request.method == "POST":
        submitted_user = User.objects.filter(pk=_safe_int(request.POST.get("user")), pk__in=faculty_ids).first()
        if submitted_user is not None:
            require_account_mutation(request.user, submitted_user)

    form = FacultyDeactivationScheduleForm(
        request.POST or None,
        faculty_queryset=faculty_queryset,
    )
    _style_form(form)
    if request.method == "POST" and form.is_valid():
        try:
            schedule = UserDeactivationService.schedule(
                user=form.cleaned_data["user"], scheduled_for=form.cleaned_data["scheduled_for"],
                actor=request.user, reason=form.cleaned_data.get("reason"), request=request,
            )
        except ValidationError as exc:
            form.add_error(None, exc)
        else:
            messages.success(
                request,
                f"{schedule.user.username} will be deactivated on {timezone.localtime(schedule.scheduled_for):%Y-%m-%d %H:%M}.",
            )
            return redirect("admin_portal:faculty_deactivation_schedule")

    pending_schedules = with_protected_status(
        UserDeactivationSchedule.objects.select_related(
            "user",
            "user__default_tenant",
            "user__default_campus",
            "scheduled_by_user",
        )
        .filter(status=UserDeactivationSchedule.Status.PENDING, user_id__in=faculty_ids)
        .order_by("scheduled_for", "user__username"), user_field="user_id",
    )
    recent_schedules = (
        UserDeactivationSchedule.objects.select_related("user", "scheduled_by_user", "cancelled_by_user", "applied_by_user")
        .filter(user_id__in=faculty_ids)
        .exclude(status=UserDeactivationSchedule.Status.PENDING)
        .order_by("-updated_at")[:15]
    )
    context = {
        "form": form,
        "pending_schedules": pending_schedules,
        "recent_schedules": recent_schedules,
        "faculty_count": faculty_queryset.count(),
    }
    context.update(_scope_context(request))
    return render(request, "admin_portal/security/faculty_deactivation_schedule.html", context)


@portal_required("ADMIN")
@permission_required("users.create")
def user_create_view(request):
    tenant_qs = AdminScopeService.scoped_tenants(request)
    campus_qs = AdminScopeService.scoped_campuses(request)
    department_qs = AdminScopeService.active_scoped_departments(request)
    initial_scope = {}
    if request.method != "POST":
        scoped_tenant_id = getattr(request, "scope", {}).get("tenant_id")
        scoped_campus_id = getattr(request, "scope", {}).get("campus_id")
        if scoped_tenant_id and tenant_qs.filter(id=scoped_tenant_id).exists():
            initial_scope["default_tenant"] = scoped_tenant_id
        if scoped_campus_id and campus_qs.filter(id=scoped_campus_id).exists():
            initial_scope["default_campus"] = scoped_campus_id
    form = UserCreateForm(
        request.POST or None,
        initial=initial_scope,
        tenant_queryset=tenant_qs,
        campus_queryset=campus_qs,
        department_queryset=department_qs,
    )
    _style_form(form)
    if request.method == "POST" and form.is_valid():
        should_email_credentials = request.POST.get("credential_action") == "save_and_email"
        raw_password = form.cleaned_data["password"]
        user = form.save()
        tenant_id, campus_id, _ = default_scope(user)
        after = model_before_after(user)
        after.pop("password", None)
        AuditService.log_event(
            action="CREATE",
            portal="ADMIN",
            entity_type="User",
            entity_id=user.id,
            actor=request.user, tenant=tenant_id, campus=campus_id,
            after_data=after,
            request=request,
        )
        if not should_email_credentials:
            messages.success(
                request,
                "User created without emailing credentials/password.",
            )
            return _redirect_back_or_default(request, "admin_portal:user_list")

        try:
            sent_count = _send_new_user_credentials_email(request, user, raw_password)
            if sent_count:
                messages.success(
                    request,
                    f"User created and credentials/password were emailed to {user.email}.",
                )
                AuditService.log_event(
                    action="SEND_CREDENTIALS_EMAIL",
                    portal="ADMIN",
                    entity_type="User",
                    entity_id=user.id,
                    actor=request.user, tenant=tenant_id, campus=campus_id,
                    metadata={"recipient": user.email, "sent_count": sent_count},
                    request=request,
                )
            else:
                messages.warning(
                    request,
                    "User created, but credentials/password email was not sent (no message accepted by SMTP).",
                )
                AuditService.log_event(
                    action="SEND_CREDENTIALS_EMAIL_FAILED",
                    portal="ADMIN",
                    entity_type="User",
                    entity_id=user.id,
                    actor=request.user, tenant=tenant_id, campus=campus_id,
                    metadata={"recipient": user.email, "reason": "smtp_accepted_zero_messages"},
                    request=request,
                )
        except Exception as exc:
            messages.warning(
                request,
                f"User created, but credentials/password email failed: {exc}",
            )
            AuditService.log_event(
                action="SEND_CREDENTIALS_EMAIL_FAILED",
                portal="ADMIN",
                entity_type="User",
                entity_id=user.id,
                actor=request.user, tenant=tenant_id, campus=campus_id,
                metadata={"recipient": user.email, "error_type": type(exc).__name__},
                request=request,
            )
        return _redirect_back_or_default(request, "admin_portal:user_list")
    context = {"form": form, "title": "Create User"}
    context.update(_scope_context(request))
    return render(request, "admin_portal/security/user_create.html", context)


@portal_required("ADMIN")
@permission_required("users.update")
@retry_login_write
@transaction.atomic
def user_update_view(request, user_id: int):
    user = get_object_or_404(_administrable_users(request, "users.update"), id=user_id)
    actor = request.user
    if request.method == "POST":
        actor, user = lock_account_mutation(actor, user_id)
    authority = AccountScope(actor, "users.update")
    if not authority.for_account_mutation(actor).filter(pk=user_id).exists():
        raise PermissionDenied("You do not have permission to edit this account.")
    read_only = not actor.is_superuser and is_protected_account(user)
    before_scope = account_audit_scope(user) if request.method == "POST" else None
    before = model_before_after(user)
    before.pop("password", None)
    tenant_qs = authority.tenant_queryset(Tenant.objects.all()).order_by("name")
    campus_qs = Campus.objects.filter(tenant__in=tenant_qs)
    department_qs = authority.scoped_departments(Department.objects.filter(campus__in=campus_qs))
    management = AccountScope(actor, MANAGE_ACROSS_CAMPUSES)
    department_qs = department_qs | management.scoped_departments(Department.objects.filter(campus__in=campus_qs))
    writable_campuses = {
        pk for pk, tenant_id in campus_qs.values_list("pk", "tenant_id")
        if authority.allows_account_scope(actor, (tenant_id, pk, None))
    }
    writable_campuses.update(department_qs.values_list("campus_id", flat=True))
    campus_qs = campus_qs.filter(pk__in=writable_campuses)
    form = UserUpdateForm(
        request.POST or None,
        instance=user,
        tenant_queryset=tenant_qs,
        campus_queryset=campus_qs,
        department_queryset=department_qs,
    )
    _style_form(form)
    if read_only:
        for field in form.fields.values():
            field.disabled = True
    if request.method == "POST" and form.is_valid():
        if {"default_tenant", "default_campus", "default_department"}.intersection(form.changed_data):
            if not authority.allows_account_scope(actor, default_scope(form.instance, strict=True)):
                raise PermissionDenied("You do not have permission to move this account to the selected scope.")
        after_scope = account_audit_scope(form.instance)
        user = form.save()
        after = model_before_after(user)
        after.pop("password", None)
        AuditService.log_event(
            action="UPDATE",
            portal="ADMIN",
            entity_type="User",
            entity_id=user.id,
            actor=actor,
            tenant=after_scope.tenant_id, campus=after_scope.campus_id,
            global_only=before_scope.global_only or after_scope.global_only,
            before_data={**before, "effective_scope": before_scope.snapshot()},
            after_data={**after, "effective_scope": after_scope.snapshot()},
            request=request,
        )
        messages.success(request, "User updated.")
        return _redirect_back_or_default(request, "admin_portal:user_list")
    faculty_role_assignment = UserRole.objects.filter(
        user=user,
        role__code="FACULTY",
        role__is_active=True,
        is_active=True,
        tenant_id=user.default_tenant_id,
        campus_id=user.default_campus_id,
        department_id=user.default_department_id,
    ).first()
    invitation = FacultyInvitation.objects.filter(user=user).first() if faculty_role_assignment else None
    invitation_action_label = "Send Invitation"
    if invitation and (
        invitation.attempt_count > 0
        or invitation.effective_status
        in {
            FacultyInvitation.Status.SENT,
            FacultyInvitation.Status.FAILED,
            FacultyInvitation.Status.EXPIRED,
        }
    ):
        invitation_action_label = "Resend Invitation"
    invitation_action_allowed = bool(
        faculty_role_assignment
        and not (invitation and invitation.status == FacultyInvitation.Status.ACCEPTED)
        and not (user.is_active and user.has_usable_password())
    )
    context = {
        "form": form,
        "title": f"Edit User: {user.username}",
        "target_user": user,
        "read_only": read_only,
        "faculty_role_assignment": faculty_role_assignment,
        "faculty_invitation": invitation,
        "faculty_invitation_status_label": invitation.status_label if invitation else "Not sent",
        "faculty_invitation_action_label": invitation_action_label,
        "faculty_invitation_action_allowed": invitation_action_allowed,
        "faculty_invitation_email_enabled": bool(getattr(settings, "FACULTY_IMPORT_EMAIL_ENABLED", False)),
        "can_resend_faculty_invitation": FacultyInvitationService.can_send(request.user, user),
    }
    context.update(_scope_context(request))
    return render(request, "admin_portal/security/user_update.html", context)


@portal_required("ADMIN")
def faculty_user_invitation_send_view(request, user_id: int):
    if request.method != "POST":
        return HttpResponseForbidden("Invalid method.")
    user = get_object_or_404(
        _administrable_users(request, "faculty_users.resend_invitation").select_related(
            "default_tenant",
            "default_campus",
            "default_department",
        ),
        id=user_id,
    )
    try:
        result = FacultyInvitationService.send_or_resend(
            user=user,
            actor=request.user,
            request=request,
            resend=True,
        )
    except ValidationError as exc:
        messages.error(request, str(exc))
    else:
        if result.sent:
            messages.success(request, f"Invitation sent to {user.email}.")
        else:
            messages.warning(request, "Email delivery failed. The account remains available for resend.")
    return redirect("admin_portal:user_update", user_id=user.id)


@portal_required("ADMIN")
@permission_required("users.update")
@retry_login_write
@transaction.atomic
def user_privacy_consent_reset_view(request, user_id: int):
    user = get_object_or_404(_administrable_users(request, "users.update"), id=user_id, is_active=True)
    if request.method == "POST":
        actor, user = lock_account_mutation(request.user, user_id)
        if not user.is_active or not AccountScope(actor, "users.update").for_account_mutation(actor).filter(pk=user_id).exists():
            raise PermissionDenied("You do not have permission to reset consent for this account.")
    else:
        require_account_mutation(request.user, user)
    form = UserPrivacyConsentResetForm(request.POST or None)
    if request.method == "POST" and form.is_valid():
        before = {
            "privacy_consent_version": user.privacy_consent_version,
            "privacy_consent_at": user.privacy_consent_at.isoformat() if user.privacy_consent_at else None,
            "privacy_consent_ip": user.privacy_consent_ip,
        }
        if not user.privacy_consent_at and not user.privacy_consent_version and not user.privacy_consent_ip:
            messages.info(request, f"{user.username} is already pending privacy consent.")
            return _redirect_back_or_default(request, "admin_portal:user_list")
        audit_scope = account_audit_scope(user)
        user.privacy_consent_at = None
        user.privacy_consent_version = None
        user.privacy_consent_ip = None
        user.save(update_fields=["privacy_consent_at", "privacy_consent_version", "privacy_consent_ip", "updated_at"])
        AuditService.log_event(
            action="PRIVACY_CONSENT_RESET",
            portal="ADMIN",
            entity_type="User",
            entity_id=user.id,
            actor=actor,
            **audit_scope.audit_kwargs(),
            before_data=before,
            after_data={
                "privacy_consent_version": None,
                "privacy_consent_at": None,
                "privacy_consent_ip": None,
            },
            metadata={
                "username": user.username,
                "required_version": getattr(settings, "PRIVACY_CONSENT_VERSION", "2026-03"),
                "confirmation_phrase": UserPrivacyConsentResetForm.CONFIRMATION_PHRASE,
            },
            request=request,
        )
        messages.success(request, f"Privacy consent reset for {user.username}. The user will see the consent page at next portal access.")
        return _redirect_back_or_default(request, "admin_portal:user_list")

    before = {
        "privacy_consent_version": user.privacy_consent_version,
        "privacy_consent_at": user.privacy_consent_at,
        "privacy_consent_ip": user.privacy_consent_ip,
    }
    return render(
        request,
        "admin_portal/security/privacy_consent_reset.html",
        {
            "form": form,
            "target_user": user,
            "current_consent": before,
            "confirmation_phrase": UserPrivacyConsentResetForm.CONFIRMATION_PHRASE,
        },
    )


@portal_required("ADMIN")
@permission_required(CHANGE_PASSWORD)
def user_change_password_view(request, user_id: int):
    user = get_object_or_404(_administrable_users(request, CHANGE_PASSWORD), id=user_id)
    require_account_mutation(request.user, user)
    form = UserChangePasswordForm(request.POST or None, user=user)
    _style_form(form)

    if request.method == "POST" and form.is_valid():
        should_email_credentials = request.POST.get("credential_action") == "save_and_email"
        raw_password = form.cleaned_data["new_password1"]
        with transaction.atomic():
            actor, user = lock_account_mutation(request.user, user_id)
            if not AccountScope(actor, CHANGE_PASSWORD).for_account_mutation(actor).filter(pk=user_id).exists():
                raise PermissionDenied("You do not have permission to change this account's password.")
            audit_scope = account_audit_scope(user)
            before_requires_change = user.must_change_password
            user.set_password(raw_password)
            user.must_change_password = True
            user.save(update_fields=["password", "must_change_password"])
            AuditService.log_event(
                action="CHANGE_PASSWORD",
                portal="ADMIN",
                entity_type="User",
                entity_id=user.id,
                actor=actor,
                **audit_scope.audit_kwargs(),
                before_data={"must_change_password": before_requires_change},
                after_data={"must_change_password": True},
                metadata={"target_username": user.username, "department_id": audit_scope.department_id,
                          "credential_email_requested": should_email_credentials},
                request=request,
            )
        if not should_email_credentials:
            messages.success(
                request,
                f"Password updated for {user.username} without emailing credentials/password.",
            )
            return _redirect_back_or_default(request, "admin_portal:user_list")

        try:
            sent_count = _send_user_password_change_credentials_email(request, user, raw_password)
            if sent_count:
                messages.success(
                    request,
                    f"Password updated for {user.username} and credentials/password were emailed to {user.email}.",
                )
                AuditService.log_event(
                    action="SEND_PASSWORD_CHANGE_EMAIL",
                    portal="ADMIN",
                    entity_type="User",
                    entity_id=user.id,
                    actor=actor,
                    **audit_scope.audit_kwargs(),
                    metadata={"recipient": user.email, "sent_count": sent_count},
                    request=request,
                )
            else:
                messages.warning(
                    request,
                    f"Password updated for {user.username}, but credentials/password email was not sent (no message accepted by SMTP).",
                )
                AuditService.log_event(
                    action="SEND_PASSWORD_CHANGE_EMAIL_FAILED",
                    portal="ADMIN",
                    entity_type="User",
                    entity_id=user.id,
                    actor=actor,
                    **audit_scope.audit_kwargs(),
                    metadata={"recipient": user.email, "reason": "smtp_accepted_zero_messages"},
                    request=request,
                )
        except Exception as exc:
            messages.warning(
                request,
                f"Password updated for {user.username}, but credentials/password email failed.",
            )
            AuditService.log_event(
                action="SEND_PASSWORD_CHANGE_EMAIL_FAILED",
                portal="ADMIN",
                entity_type="User",
                entity_id=user.id,
                actor=actor,
                **audit_scope.audit_kwargs(),
                metadata={"recipient": user.email, "error_type": type(exc).__name__},
                request=request,
            )
        return _redirect_back_or_default(request, "admin_portal:user_list")

    context = {"form": form, "title": f"Change Password: {user.username}", "target_user": user}
    context.update(_scope_context(request))
    return render(request, "admin_portal/security/user_change_password.html", context)


@portal_required("ADMIN")
def user_roles_view(request, user_id: int):
    authority = AccountScope(request.user, ASSIGN_ROLES)
    deactivation = AccountScope(request.user, DEACTIVATE_ROLES)
    targets = role_target_accounts(request.user, authority) | deactivation.visible_accounts()
    user = get_object_or_404(targets, id=user_id)
    read_only = not request.user.is_superuser and is_protected_account(user)
    action = request.POST.get("action", "assign")

    if request.method == "POST":
        require_account_mutation(request.user, user)
        if action in {"activate", "deactivate"}:
            try:
                changed = ScopedUserRoleAssignmentService.set_active(
                    actor=request.user, user_id=user.pk, assignment_id=_safe_int(request.POST.get("assignment_id")),
                    active=action == "activate", request=request,
                    replacement_id=_safe_int(request.POST.get("replacement_default"))
                    if request.POST.get("confirm_default") == "yes" else None,
                )
            except ValidationError as exc:
                messages.error(request, " ".join(exc.messages))
            else:
                if changed:
                    messages.success(request, "Role assignment activated." if action == "activate" else "Role assignment deactivated.")
            return _redirect_back_or_default(request, "admin_portal:user_roles", user_id=user.id)
        if action == "assign" and (not authority.grants or (request.user.pk == user.pk and not request.user.is_superuser)):
            raise PermissionDenied("You do not have permission to assign this role.")
        if action != "assign":
            return HttpResponse("Unknown role assignment action.", status=400)
        if request.POST.get("role") and Role.objects.filter(pk=_safe_int(request.POST["role"]), code=SUPER_ADMIN).exists():
            require_role_mutation(request.user, SUPER_ADMIN)

    form = None
    if not read_only and authority.grants and (request.user.pk != user.pk or request.user.is_superuser):
        tenant_qs = authority.tenant_queryset(Tenant.objects.all()).order_by("name")
        campus_qs = Campus.objects.filter(tenant__in=tenant_qs)
        department_qs = Department.objects.filter(campus__in=campus_qs, is_active=True)
        if not request.user.is_superuser:
            department_ids = [
                pk for pk, tenant, campus in department_qs.values_list("pk", "tenant_id", "campus_id")
                if authority.allows(tenant, campus, pk)
            ]
            campus_ids = set(Department.objects.filter(pk__in=department_ids).values_list("campus_id", flat=True))
            campus_ids.update(
                pk for pk, tenant in campus_qs.values_list("pk", "tenant_id")
                if authority.allows(tenant, pk, None)
            )
            campus_qs = campus_qs.filter(pk__in=campus_ids)
            department_qs = department_qs.filter(pk__in=department_ids)
        form = UserRoleAssignmentForm(
            request.POST or None, tenant_queryset=tenant_qs, campus_queryset=campus_qs,
            department_queryset=department_qs, target_user=user, allow_reserved=request.user.is_superuser,
        )
        _style_form(form)

    if request.method == "POST" and form is not None and form.is_valid():
        try:
            ScopedUserRoleAssignmentService.assign(
                actor=request.user, user=user, role=form.cleaned_data["role"],
                tenant=form.cleaned_data["tenant"], campus=form.cleaned_data["campus"],
                department=form.cleaned_data["department"], permission_code="user_roles.update", request=request,
            )
        except ValidationError as exc:
            form.add_error(None, exc)
        else:
            messages.success(request, "Role assignment saved.")
            return _redirect_back_or_default(request, "admin_portal:user_roles", user_id=user.id)

    active_assignments, inactive_assignments = [], []
    # Count all effective scopes, including assignments outside the viewer's tenant.
    target_scope = default_scope(user)
    scopes = list(effective_scopes(user))
    default_coverage_count = sum(covers_default_scope(scope, target_scope) for scope in scopes)
    assignments = visible_assignments(request.user, user, authority=authority) | visible_assignments(
        request.user, user, authority=deactivation,
    )
    for assignment in assignments:
        assignment.read_only_reason = ""
        if read_only:
            assignment.read_only_reason = "Protected administrator account."
        elif not request.user.is_superuser and assignment.role.code == SUPER_ADMIN:
            assignment.read_only_reason = "Reserved administrator role."
        elif not (deactivation if assignment.is_active else authority).allows(*assignment_scope(assignment)):
            assignment.read_only_reason = "Assignment is outside your role update scope."
        elif not user.is_superuser and assignment.is_active and assignment.role.is_active and (
            len(scopes) > 1 and default_coverage_count <= covers_default_scope(assignment_scope(assignment), target_scope)
        ):
            if request.user.is_superuser:
                assignment.replacement_defaults = list(replacement_default_assignments(user, excluding=assignment.pk))
            if not getattr(assignment, "replacement_defaults", None):
                assignment.read_only_reason = "Another active assignment must cover the account's default scope."
        elif not assignment.is_active and request.user.pk == user.pk and not request.user.is_superuser:
            assignment.read_only_reason = "You cannot reactivate your own role."
        elif not assignment.is_active and (
            not assignment.role.is_active or any(
                item is not None and not item.is_active for item in (assignment.tenant or (assignment.campus.tenant if assignment.campus_id else None),
                                          assignment.campus, assignment.department)
            )
        ):
            assignment.read_only_reason = "The role or its organization scope is disabled."
        elif not user.is_superuser and not assignment.is_active and not default_coverage_count and not covers_default_scope(
            assignment_scope(assignment), target_scope,
        ):
            assignment.read_only_reason = "This assignment would leave the account's default scope uncovered."
        (active_assignments if assignment.is_active else inactive_assignments).append(assignment)

    context = {
        "target_user": user, "form": form, "active_assignments": active_assignments, "read_only": read_only,
        "inactive_assignments": inactive_assignments,
    }
    context.update(_scope_context(request))
    return render(request, "admin_portal/security/user_roles.html", context)


@portal_required("ADMIN")
@permission_required("roles.read")
def role_list_view(request):
    roles = (
        Role.objects.annotate(
            permission_count=Count("role_permissions", distinct=True),
            assignment_count=Count("user_roles", distinct=True),
        )
        .order_by("name")
    )
    context = {
        "active_roles": roles.filter(is_active=True),
        "inactive_roles": roles.filter(is_active=False),
    }
    context.update(_scope_context(request))
    return render(request, "admin_portal/security/role_list.html", context)


@portal_required("ADMIN")
@permission_required("roles.read")
def role_permission_compare_view(request):
    role_ids = []
    for raw_value in request.GET.getlist("role_ids"):
        parsed = _safe_int(raw_value)
        if parsed and parsed not in role_ids:
            role_ids.append(parsed)

    selected_roles = list(
        Role.objects.filter(id__in=role_ids)
        .annotate(permission_count=Count("role_permissions", distinct=True))
        .order_by("name", "code")
    )
    selected_role_ids = {role.id for role in selected_roles}
    missing_role_count = len([role_id for role_id in role_ids if role_id not in selected_role_ids])

    if len(selected_roles) < 2:
        messages.warning(request, "Select at least two roles to compare permissions.")
        return redirect("admin_portal:role_list")

    selected_role_permissions = {
        role.id: set(
            RolePermission.objects.filter(role=role, permission__is_active=True).values_list("permission_id", flat=True)
        )
        for role in selected_roles
    }
    module_groups = {}
    for permission in Permission.objects.filter(is_active=True).order_by("module", "action", "code"):
        module_groups.setdefault(permission.module, []).append(permission)

    def _compare_title(value):
        return str(value or "").replace("_", " ").replace(".", " ").title()

    permission_groups = []
    difference_count = 0
    for module_number, (module, permissions) in enumerate(module_groups.items(), start=1):
        rows = []
        for permission_number, permission in enumerate(permissions, start=1):
            granted_role_ids = [
                role.id for role in selected_roles if permission.id in selected_role_permissions.get(role.id, set())
            ]
            is_different = len(granted_role_ids) not in {0, len(selected_roles)}
            if is_different:
                difference_count += 1
            rows.append(
                {
                    "number": f"{module_number}.{permission_number}",
                    "permission": permission,
                    "granted_role_ids": set(granted_role_ids),
                    "is_different": is_different,
                }
            )
        permission_groups.append(
            {
                "number": module_number,
                "key": module,
                "label": _compare_title(module),
                "rows": rows,
                "total_count": len(rows),
            }
        )

    context = {
        "selected_roles": selected_roles,
        "permission_groups": permission_groups,
        "total_permission_count": Permission.objects.filter(is_active=True).count(),
        "permission_group_count": len(permission_groups),
        "difference_count": difference_count,
        "missing_role_count": missing_role_count,
    }
    context.update(_scope_context(request))
    return render(request, "admin_portal/security/role_permission_compare.html", context)


@portal_required("ADMIN")
@permission_required("roles.create")
@retry_login_write
@transaction.atomic
def role_create_view(request):
    actor = request.user
    if request.method == "POST":
        actor = lock_login_users([actor.pk])[actor.pk]
        source_code = Role.objects.filter(pk=_safe_int(request.POST.get("source_role"))).values_list("code", flat=True).first()
        require_role_mutation(actor, source_code, (request.POST.get("code") or "").strip().upper())
    role_queryset = Role.objects.filter(is_active=True).order_by("name")
    if not actor.is_superuser:
        role_queryset = role_queryset.exclude(code=SUPER_ADMIN)
    form = RoleForm(request.POST or None, role_queryset=role_queryset)
    _style_form(form)
    if request.method == "POST" and form.is_valid():
        source_role = form.cleaned_data.get("source_role")
        copied_ids = list(source_role.role_permissions.values_list("permission_id", flat=True)) if source_role else []
        impact = role_permission_impact(form.instance, copied_ids, ())
        apply_critical_role_errors(form, actor, impact)
        if not form.errors:
            role = form.save()
            RolePermission.objects.bulk_create(
                [RolePermission(role=role, permission_id=permission_id) for permission_id in copied_ids],
            )
            AuditService.log_event(
                action="CREATE", portal="ADMIN", entity_type="Role", entity_id=role.pk, actor=actor,
                before_data={"permission_ids": []},
                after_data={**model_before_after(role), "permission_ids": sorted(copied_ids)},
                metadata={
                    **critical_role_audit(form, impact),
                    "copied_from_role_id": source_role.pk if source_role else None,
                    "copied_permission_count": len(copied_ids),
                },
                request=request,
            )
            if source_role:
                messages.success(request, f"Role created. Copied {len(copied_ids)} permission(s) from {source_role.name}.")
            else:
                messages.success(request, "Role created.")
            return _redirect_back_or_default(request, "admin_portal:role_list")

    context = {"form": form, "title": "Create Role"}
    context.update(_scope_context(request))
    return render(request, "admin_portal/shared/form_page.html", context)


@portal_required("ADMIN")
@permission_required("roles.update")
@retry_login_write
@transaction.atomic
def role_update_view(request, role_id: int):
    actor = request.user
    if request.method == "POST":
        actor, roles = lock_role_definitions(actor, [role_id])
        if role_id not in roles:
            raise Http404("Role not found.")
        role = roles[role_id]
    else:
        role = get_object_or_404(Role, id=role_id)
    require_role_mutation(actor, role.code, (request.POST.get("code") or "").strip().upper())
    before = model_before_after(role)
    form = RoleForm(request.POST or None, instance=role, include_copy_option=False, include_critical_change=True)
    _style_form(form)
    if request.method == "POST" and form.is_valid():
        activating = not before["is_active"] and form.instance.is_active
        try:
            impact = authorize_role_definition_change(
                actor, role, before_code=before["code"], before_active=before["is_active"],
            )
            if activating:
                apply_critical_role_errors(form, actor, impact)
        except PermissionDenied as exc:
            return HttpResponseForbidden(str(exc))
        if not form.errors:
            role = form.save()
            AuditService.log_event(
                action="UPDATE", portal="ADMIN", entity_type="Role", entity_id=role.pk, actor=actor,
                before_data=before, after_data=model_before_after(role),
                metadata=critical_role_audit(
                    form, impact, confirmation_required=activating and impact["has_critical_change"],
                ) if impact else None,
                request=request,
            )
            messages.success(request, "Role updated." if role.is_active else "Role updated and deactivated.")
            return _redirect_back_or_default(request, "admin_portal:role_list")

    context = {"form": form, "title": f"Edit Role: {role.name}"}
    context.update(_scope_context(request))
    return render(request, "admin_portal/shared/form_page.html", context)


@portal_required("ADMIN")
@permission_required("roles.update")
@retry_login_write
@transaction.atomic
def role_delete_view(request, role_id: int):
    actor = request.user
    if request.method == "POST":
        actor = lock_login_users(User.objects.values_list("pk", flat=True))[actor.pk]
    if request.method != "POST":
        return redirect("admin_portal:role_list")
    role = get_object_or_404(Role.objects.select_for_update(), id=role_id)
    require_role_mutation(actor, role.code)
    reason = role_deletion_reason(role)
    if reason:
        messages.error(request, reason)
        return redirect("admin_portal:role_list")
    if (request.POST.get("confirmation_code") or "").strip() != role.code:
        messages.error(request, f"Role was not deleted. Type {role.code} exactly to confirm.")
        return redirect("admin_portal:role_list")

    before = model_before_after(role)
    permission_count = role.role_permissions.count()
    role_code = role.code
    role_id_for_audit = role.pk
    try:
        with transaction.atomic():
            role.role_permissions.all().delete()
            role.delete()
    except (ProtectedError, RestrictedError):
        messages.error(request, "The role has related records and must remain inactive to retain its history.")
        return redirect("admin_portal:role_list")

    AuditService.log_event(
        action="DELETE",
        portal="ADMIN",
        entity_type="Role",
        entity_id=role_id_for_audit,
        actor=request.user,
        before_data=before,
        metadata={
            "role_code": role_code,
            "deleted_role_permissions": permission_count,
            "deleted_user_role_assignments": 0,
            "hard_delete": True,
        },
        request=request,
    )
    messages.success(request, f"Inactive role {role_code} was hard-deleted.")
    return redirect("admin_portal:role_list")


@portal_required("ADMIN")
@permission_required("roles.update")
@retry_login_write
@transaction.atomic
def role_permissions_view(request, role_id: int):
    actor = request.user
    if request.method == "POST":
        actor, roles = lock_role_definitions(actor, [role_id])
        if role_id not in roles:
            raise Http404("Role not found.")
        role = roles[role_id]
    else:
        role = get_object_or_404(Role, id=role_id)
    require_role_mutation(actor, role.code)
    form = RolePermissionsForm(request.POST or None, role=role)
    _style_form(form)
    critical_permission_impact = None

    def _module_dom_id(module):
        return f"module_{str(module or '').replace('.', '_').replace('-', '_')}"

    def _module_card_dom_id(module):
        return f"card_{_module_dom_id(module)}"

    if request.method == "POST" and form.is_valid():
        module_to_save = (request.POST.get("save_module") or "").strip()
        before = list(role.role_permissions.values_list("permission_id", flat=True))
        selected_permissions = set(form.cleaned_data["permissions"].values_list("id", flat=True))
        current_permissions = set(before)
        update_label = "all"

        if module_to_save:
            module_permission_ids = set(
                Permission.objects.filter(is_active=True, module=module_to_save).values_list("id", flat=True)
            )
            if not module_permission_ids:
                messages.error(request, "Permission section was not found.")
                return redirect("admin_portal:role_permissions", role_id=role.id)
            selected_module_permissions = selected_permissions & module_permission_ids
            current_module_permissions = current_permissions & module_permission_ids
            to_add = selected_module_permissions - current_module_permissions
            to_remove = current_module_permissions - selected_module_permissions
            update_label = module_to_save
        else:
            to_add = selected_permissions - current_permissions
            to_remove = current_permissions - selected_permissions

        critical_permission_impact = role_permission_impact(role, to_add, to_remove)
        try:
            if role.is_active and (to_add or to_remove):
                authorize_role_targets(actor, role)
            apply_critical_role_errors(form, actor, critical_permission_impact)
        except PermissionDenied as exc:
            return HttpResponseForbidden(str(exc))

        if not form.errors:
            for permission_id in to_add:
                RolePermission.objects.get_or_create(role=role, permission_id=permission_id)
            if to_remove:
                RolePermission.objects.filter(role=role, permission_id__in=to_remove).delete()

            after = list(role.role_permissions.values_list("permission_id", flat=True))
            AuditService.log_event(
                action="UPDATE",
                portal="ADMIN",
                entity_type="RolePermission",
                entity_id=role.id,
                actor=request.user,
                before_data={"permission_ids": before},
                after_data={"permission_ids": after},
                metadata={
                    **critical_role_audit(form, critical_permission_impact),
                    "permission_section": update_label,
                    "added_permission_ids": sorted(to_add),
                    "removed_permission_ids": sorted(to_remove),
                },
                request=request,
            )
            if module_to_save:
                messages.success(
                    request,
                    f"{module_to_save.replace('_', ' ').replace('.', ' ').title()} permissions updated.",
                )
                query = urlencode({"saved_module": module_to_save})
                return redirect(
                    f"{reverse('admin_portal:role_permissions', args=[role.id])}?{query}#{_module_card_dom_id(module_to_save)}"
                )
            messages.success(request, "Role permissions updated.")
            query = urlencode({"saved": "all"})
            return redirect(f"{reverse('admin_portal:role_permissions', args=[role.id])}?{query}")

    def _title(value):
        return str(value or "").replace("_", " ").replace(".", " ").title()

    module_display_text = {
        "academic_years": {
            "label": "Academic Year Setup",
            "description": "Controls who can view, create, or edit the official academic year records used by terms, offerings, enrollments, and reports.",
        },
        "actual_data_reset": {
            "label": "Actual Data Reset",
            "description": "Controls access to reset live demo or operational data. Grant only to trusted users because this can remove transactions.",
        },
        "admin_portal": {
            "label": "Admin Portal Access",
            "description": "Allows users to enter the Admin Portal. Other permissions still decide which admin pages and actions they can use.",
        },
        "audit_logs": {
            "label": "Audit History",
            "description": "Controls who can review system audit trails, critical actions, and recorded governance activity.",
        },
        "bulk_imports": {
            "label": "Bulk Imports",
            "description": "Controls importing master data and operational records from approved spreadsheet or CSV templates.",
        },
        "campuses": {
            "label": "Campus Records",
            "description": "Controls maintenance of campus or branch records used for scope, assignments, reports, and access filtering.",
        },
        "configurable_features": {
            "label": "Configurable Features",
            "description": "Controls tenant feature switches such as portal modules, deadline behavior, notifications, and release rules.",
        },
        "corrections": {
            "label": "Grade Correction Petitions",
            "description": "Controls filing, reviewing, and processing official grade correction requests.",
        },
        "course_offerings": {
            "label": "Class / Course Offering Setup",
            "description": "Controls class offerings that connect campus, term, course, section, schedule, and assigned faculty.",
        },
        "course_template_assignments": {
            "label": "Course Grading Template Assignment",
            "description": "Controls which grading template applies to a course or offering for a term.",
        },
        "courses": {
            "label": "Course Master Records",
            "description": "Controls course records, titles, units, base values, departments, and syllabus links.",
        },
        "dashboard": {
            "label": "Dashboard",
            "description": "Controls access to dashboard summaries, alerts, and quick operational indicators.",
        },
        "departments": {
            "label": "Department / Area Records",
            "description": "Controls academic and administrative department records used for ownership, workflow routing, and scope.",
        },
        "enrollments": {
            "label": "Class Enrollment Records",
            "description": "Controls student enrollment rows in class offerings, including class-list status and enrollment maintenance.",
        },
        "faculty_assignments": {
            "label": "Faculty Load Assignments",
            "description": "Controls assigning faculty to classes and managing acceptance, reminders, and teaching-load records.",
        },
        "faculty_final_clearance": {
            "label": "Faculty Final Clearance",
            "description": "Controls review and printing of faculty final clearance status after class grading requirements are completed.",
        },
        "faculty_activity_monitor": {
            "label": "Faculty Activity Monitor",
            "description": "Controls access to faculty login, activity, score-entry, and gradebook activity monitoring reports.",
        },
        "faculty_gradebook_monitor": {
            "label": "Faculty Gradebook Monitor",
            "description": "Controls access to read-only faculty gradebook review pages for supervised faculty.",
        },
        "faculty_portal": {
            "label": "Faculty Portal Access",
            "description": "Allows users to enter the Faculty Portal. Faculty class access still depends on accepted assignments and scope.",
        },
        "grade_prediction_monitor": {
            "label": "Grade Prediction Monitor",
            "description": "Controls access to admin-side unofficial grade prediction monitoring reports.",
        },
        "grade_distribution_monitor": {
            "label": "Grade Distribution Monitor",
            "description": "Controls access to grade distribution and performance-monitoring reports for authorized academic reviewers.",
        },
        "grade_submissions": {
            "label": "Grade Submission Control",
            "description": "Controls submitted gradebook actions such as reopen, revert-before-deadline, and submission governance.",
        },
        "gradebook": {
            "label": "Gradebook Review Access",
            "description": "Controls special gradebook review capabilities, including whether student identities are visible to reviewers.",
        },
        "grading_analytics": {
            "label": "Grading Analytics",
            "description": "Controls access to grading analytics, trends, and academic performance summaries.",
        },
        "grading_period_locks": {
            "label": "Grading Period Deadlines and Locks",
            "description": "Controls period deadline, lock, auto-close, and reopen governance settings.",
        },
        "grading_periods": {
            "label": "Grading Period Governance",
            "description": "Controls actions that lock or reopen grading periods under academic governance.",
        },
        "grading_templates": {
            "label": "Grading Templates",
            "description": "Controls grading template setup, structure, approval, publishing, duplication, and testing tools.",
        },
        "inactive_records": {
            "label": "Inactive Record Cleanup",
            "description": "Controls permanent deletion of inactive records that are no longer used by related data.",
        },
        "menus": {
            "label": "Portal Menu Setup",
            "description": "Controls portal navigation menu configuration and visibility.",
        },
        "period_locks": {
            "label": "Period Lock Rules",
            "description": "Controls deadline and lock rules that determine when faculty can encode, submit, or request reopen.",
        },
        "programs": {
            "label": "Program Records",
            "description": "Controls program records used for student sections, academic scope, and reporting.",
        },
        "reopen_requests": {
            "label": "Gradebook Reopen Requests",
            "description": "Controls who can view and decide faculty requests to reopen grade encoding after a deadline or governed closure.",
        },
        "roles": {
            "label": "Security Roles",
            "description": "Controls role maintenance, including which permission sets can be created, edited, or deactivated.",
        },
        "user_roles": {
            "label": "User Role Assignments",
            "description": "Controls assigning and deactivating scoped role assignments on user accounts.",
        },
        "sections": {
            "label": "Section Records",
            "description": "Controls class section records used in offerings, enrollments, schedules, and reports.",
        },
        "students": {
            "label": "Student Records",
            "description": "Controls student master records, student status, official email details, and student maintenance pages.",
        },
        "student_account_links": {
            "label": "Student Portal Account Links",
            "description": "Controls linking student records to user accounts for Student Portal access.",
        },
        "student_enrollment_query": {
            "label": "Student Enrollment and Grade Query",
            "description": "Allows authorized admin users to search one student and view that student's enrollment and grade details for a selected academic year and term.",
        },
        "system_settings": {
            "label": "System Configuration",
            "description": "Controls tenant and system-level settings. Grant carefully because settings affect portal behavior.",
        },
        "template_hotfixes": {
            "label": "Template Hotfix Requests",
            "description": "Controls urgent grading-template change requests and their review or application workflow.",
        },
        "tenant_grading_profiles": {
            "label": "Tenant Grading Rules",
            "description": "Controls grading formulas, passing rules, period-grade methods, and final-grade rules for a tenant.",
        },
        "tenants": {
            "label": "Tenant / Institution Records",
            "description": "Controls institution-level tenant records that separate data across organizations.",
        },
        "users": {
            "label": "User Accounts",
            "description": "Controls user account maintenance, default scope, staff flags, account status, and privacy-consent reset actions.",
        },
    }

    def _module_display(module):
        fallback_label = _title(module)
        fallback_description = (
            f"Controls access to {fallback_label} pages and actions. Grant only when this role needs that responsibility."
        )
        configured = module_display_text.get(module, {})
        return {
            "label": configured.get("label", fallback_label),
            "description": configured.get("description", fallback_description),
        }

    def _permission_label(permission):
        account_labels = {
            "users.read": "View Users",
            SEARCH_ACROSS_CAMPUSES: "Search Users Across Campuses",
            "users.update": "Edit User",
            CHANGE_PASSWORD: "Change User Password",
            "users.login_access.update": "Manage User Login",
            ASSIGN_ROLES: "Assign User Roles",
            DEACTIVATE_ROLES: "Deactivate User Roles",
            MANAGE_ACROSS_CAMPUSES: "Manage Accounts Across Campuses",
        }
        if permission.code in account_labels:
            return account_labels[permission.code]
        action_labels = {
            "access": "Access",
            "approve": "Approve",
            "create": "Create",
            "delete": "Delete",
            "import": "Import",
            "lock": "Lock",
            "publish": "Publish",
            "read": "View",
            "reopen": "Reopen",
            "review": "Review",
            "submit_for_approval": "Submit for Approval",
            "update": "Edit",
            "view_student_identity": "View Student Identity",
            "revert_before_deadline": "Revert Before Deadline",
        }
        return action_labels.get(permission.action, _title(permission.action))

    def _permission_description(permission):
        module_label = _module_display(permission.module)["label"]
        specific = {
            "admin_portal.access": "Allows the user to sign in to the Admin Portal.",
            "faculty_portal.access": "Allows the user to sign in to the Faculty Portal.",
            "dashboard.read": "Allows viewing dashboard summaries and quick actions.",
            "grading_analytics.read": "Allows viewing admin grading analytics.",
            "grade_distribution_monitor.read": "Allows viewing faculty grade distribution monitoring reports.",
            "faculty_analytics.read": "Allows viewing faculty-side analytics.",
            "faculty_activity_monitor.read": "Allows viewing faculty activity monitoring reports for supervised faculty.",
            "faculty_final_clearance.read": "Allows previewing and verifying Faculty Final Clearance reports.",
            "faculty_gradebook_monitor.read": "Allows viewing read-only faculty gradebook monitoring pages for supervised faculty.",
            "grade_prediction_monitor.read": "Allows viewing admin grade prediction monitoring pages for supervised faculty.",
            "gradebook.view_student_identity": "Allows authorized gradebook reviewers to see unmasked student numbers and names within their allowed scope.",
            "system_settings.update": "Allows changing tenant/system configuration settings.",
            "menus.update": "Allows changing portal navigation menu setup.",
            "audit_logs.read": "Allows viewing audit trail records.",
            "corrections.create": "Allows faculty to file grade correction petitions.",
            "corrections.review": "Allows reviewing grade correction petitions.",
            "grade_submissions.reopen": "Allows reopening submitted grade records when policy permits.",
            "grade_submissions.revert_before_deadline": "Allows reverting a submission before the deadline.",
            "grading_periods.lock": "Allows closing or locking grading periods.",
            "grading_periods.reopen": "Allows reopening locked grading periods.",
            "template_hotfixes.review": "Allows reviewing grading template hotfix requests.",
            ASSIGN_ROLES: "Assigns or reactivates roles at an authorized assignment scope.",
            DEACTIVATE_ROLES: "Deactivates roles at an authorized assignment scope and retains history.",
            SEARCH_ACROSS_CAMPUSES: "Extends View Users to other campuses in the authorized tenant.",
            MANAGE_ACROSS_CAMPUSES: "Extends an existing account action only where this permission covers the target defaults.",
        }
        if permission.code in specific:
            return specific[permission.code]
        action_templates = {
            "access": f"Allows access to {module_label}.",
            "approve": f"Allows approving {module_label} records or workflows.",
            "create": f"Allows adding new {module_label} records.",
            "delete": f"Allows deleting or removing {module_label} records when available.",
            "import": f"Allows importing {module_label} records from a file.",
            "lock": f"Allows locking {module_label}.",
            "publish": f"Allows publishing {module_label}.",
            "read": f"Allows viewing {module_label} records and pages.",
            "reopen": f"Allows reopening {module_label} records when policy permits.",
            "review": f"Allows reviewing {module_label} requests or workflows.",
            "submit_for_approval": f"Allows submitting {module_label} for approval.",
            "update": f"Allows editing existing {module_label} records.",
            "revert_before_deadline": f"Allows reverting {module_label} before the configured deadline.",
        }
        return action_templates.get(permission.action, permission.description or f"Allows {_title(permission.action)} on {module_label}.")

    action_badge_classes = {
        "access": "text-bg-dark",
        "approve": "text-bg-primary",
        "create": "text-bg-success",
        "delete": "text-bg-danger",
        "import": "text-bg-info",
        "lock": "text-bg-warning",
        "publish": "text-bg-primary",
        "read": "text-bg-secondary",
        "reopen": "text-bg-warning",
        "review": "text-bg-info",
        "submit_for_approval": "text-bg-primary",
        "update": "text-bg-success",
        "revert_before_deadline": "text-bg-warning",
    }
    current_role_permission_ids = set(role.role_permissions.values_list("permission_id", flat=True))
    if request.method == "POST":
        selected_permission_ids = {int(value) for value in request.POST.getlist("permissions") if str(value).isdigit()}
    else:
        selected_permission_ids = set(current_role_permission_ids)

    permissions_by_module = []
    module_groups = {}
    saved_module = (request.GET.get("saved_module") or "").strip()
    for perm in Permission.objects.filter(is_active=True).order_by("module", "action", "code"):
        module_groups.setdefault(perm.module, []).append(perm)
    for module_number, (module, perms) in enumerate(module_groups.items(), start=1):
        module_display = _module_display(module)
        dom_id = _module_dom_id(module)
        permission_rows = []
        for permission_number, perm in enumerate(perms, start=1):
            permission_rows.append(
                {
                    "id": perm.id,
                    "number": f"{module_number}.{permission_number}",
                    "code": perm.code,
                    "action": perm.action,
                    "action_label": _permission_label(perm),
                    "badge_class": action_badge_classes.get(perm.action, "text-bg-light"),
                    "description": _permission_description(perm),
                    "is_selected": perm.id in selected_permission_ids,
                    "is_saved_selected": perm.id in current_role_permission_ids,
                    "is_critical": perm.code in CRITICAL_PERMISSION_CODES,
                }
            )
        permissions_by_module.append(
            {
                "key": module,
                "number": module_number,
                "dom_id": dom_id,
                "card_dom_id": _module_card_dom_id(module),
                "label": module_display["label"],
                "description": module_display["description"],
                "is_saved": module == saved_module,
                "permissions": permission_rows,
                "selected_count": sum(1 for item in permission_rows if item["is_selected"]),
                "assigned_count": sum(1 for item in permission_rows if item["is_saved_selected"]),
                "total_count": len(permission_rows),
            }
        )

    total_permission_count = Permission.objects.filter(is_active=True).count()
    role_assigned_permission_count = len(current_role_permission_ids)
    context = {
        "role": role,
        "form": form,
        "permissions_by_module": permissions_by_module,
        "selected_permission_count": len(selected_permission_ids),
        "role_assigned_permission_count": role_assigned_permission_count,
        "total_permission_count": total_permission_count,
        "permission_group_count": len(permissions_by_module),
        "critical_role_confirmation": CRITICAL_ROLE_CONFIRMATION,
        "critical_permission_codes": sorted(CRITICAL_PERMISSION_CODES),
        "critical_permission_impact": critical_permission_impact,
        "permissions_saved_all": request.GET.get("saved") == "all",
    }
    context.update(_scope_context(request))
    return render(request, "admin_portal/security/role_permissions.html", context)


@portal_required("ADMIN")
@permission_required("menus.read")
def menu_group_list_view(request):
    groups = MenuGroup.objects.all().order_by("portal", "sort_order", "label")
    if not request.user.is_superuser:
        groups = groups.filter(is_active=True)
    context = {"groups": groups}
    context.update(_scope_context(request))
    return render(request, "admin_portal/navigation/menu_group_list.html", context)


@portal_required("ADMIN")
@permission_required("menus.update")
def menu_group_create_view(request):
    form = MenuGroupForm(request.POST or None)
    _style_form(form)
    if request.method == "POST" and form.is_valid():
        group = form.save()
        AuditService.log_event(
            action="CREATE",
            portal="ADMIN",
            entity_type="MenuGroup",
            entity_id=group.id,
            actor=request.user,
            after_data=model_before_after(group),
            request=request,
        )
        messages.success(request, "Menu group created.")
        return _redirect_back_or_default(request, "admin_portal:menu_group_list")
    context = {"form": form, "title": "Create Menu Group"}
    context.update(_scope_context(request))
    return render(request, "admin_portal/shared/form_page.html", context)


@portal_required("ADMIN")
@permission_required("menus.update")
def menu_group_update_view(request, group_id: int):
    group = get_object_or_404(MenuGroup, id=group_id)
    before = model_before_after(group)
    form = MenuGroupForm(request.POST or None, instance=group)
    _style_form(form)
    if request.method == "POST" and form.is_valid():
        group = form.save()
        AuditService.log_event(
            action="UPDATE",
            portal="ADMIN",
            entity_type="MenuGroup",
            entity_id=group.id,
            actor=request.user,
            before_data=before,
            after_data=model_before_after(group),
            request=request,
        )
        messages.success(request, "Menu group updated.")
        return _redirect_back_or_default(request, "admin_portal:menu_group_list")
    context = {"form": form, "title": f"Edit Menu Group: {group.label}"}
    context.update(_scope_context(request))
    return render(request, "admin_portal/shared/form_page.html", context)


@portal_required("ADMIN")
@permission_required("menus.read")
def menu_item_list_view(request):
    items = MenuItem.objects.select_related("menu_group", "parent").all().order_by("portal", "menu_group__sort_order", "sort_order")
    if not request.user.is_superuser:
        items = items.filter(is_active=True)
    context = {"items": items}
    context.update(_scope_context(request))
    return render(request, "admin_portal/navigation/menu_item_list.html", context)


@portal_required("ADMIN")
@permission_required("menus.update")
def menu_item_create_view(request):
    form = MenuItemForm(request.POST or None)
    _style_form(form)
    if request.method == "POST" and form.is_valid():
        item = form.save()
        selected_permissions = form.cleaned_data.get("permissions")
        if selected_permissions:
            for permission in selected_permissions:
                MenuItemPermission.objects.get_or_create(menu_item=item, permission=permission)
        AuditService.log_event(
            action="CREATE",
            portal="ADMIN",
            entity_type="MenuItem",
            entity_id=item.id,
            actor=request.user,
            after_data=model_before_after(item),
            request=request,
        )
        messages.success(request, "Menu item created.")
        return _redirect_back_or_default(request, "admin_portal:menu_item_list")
    context = {"form": form, "title": "Create Menu Item"}
    context.update(_scope_context(request))
    return render(request, "admin_portal/shared/form_page.html", context)


@portal_required("ADMIN")
@permission_required("menus.update")
def menu_item_update_view(request, item_id: int):
    item = get_object_or_404(MenuItem, id=item_id)
    before = model_before_after(item)
    form = MenuItemForm(request.POST or None, instance=item)
    _style_form(form)
    if request.method == "POST" and form.is_valid():
        item = form.save()
        selected_permissions = set(form.cleaned_data.get("permissions").values_list("id", flat=True))
        MenuItemPermission.objects.filter(menu_item=item).exclude(permission_id__in=selected_permissions).delete()
        existing_permission_ids = set(
            MenuItemPermission.objects.filter(menu_item=item).values_list("permission_id", flat=True)
        )
        for permission_id in selected_permissions - existing_permission_ids:
            MenuItemPermission.objects.create(menu_item=item, permission_id=permission_id)

        AuditService.log_event(
            action="UPDATE",
            portal="ADMIN",
            entity_type="MenuItem",
            entity_id=item.id,
            actor=request.user,
            before_data=before,
            after_data=model_before_after(item),
            request=request,
        )
        messages.success(request, "Menu item updated.")
        return _redirect_back_or_default(request, "admin_portal:menu_item_list")
    context = {"form": form, "title": f"Edit Menu Item: {item.label}"}
    context.update(_scope_context(request))
    return render(request, "admin_portal/shared/form_page.html", context)


@portal_required("ADMIN")
@permission_required("audit_logs.read")
def audit_log_list_view(request):
    queryset = _scoped_audit_queryset(request).defer("before_json", "after_json", "metadata_json")
    portal = request.GET.get("portal", "").strip()
    action = request.GET.get("action", "").strip()
    q = request.GET.get("q", "").strip()
    if portal:
        queryset = queryset.filter(portal=portal)
    if action:
        queryset = queryset.filter(action__icontains=action)
    if q:
        queryset = queryset.filter(
            Q(entity_type__icontains=q) | Q(entity_id__icontains=q) | Q(actor_user__username__icontains=q)
        )

    context = {
        "page_obj": _get_page(request, queryset, per_page=30),
        "portal": portal,
        "action": action,
        "q": q,
    }
    context.update(_scope_context(request))
    return render(request, "admin_portal/audit/audit_log_list.html", context)


@portal_required("ADMIN")
@permission_required("audit_logs.read")
def audit_log_detail_view(request, log_id: int):
    log = get_object_or_404(_scoped_audit_queryset(request), id=log_id)
    before_data = _safe_audit_payload(log.before_json or {})
    after_data = _safe_audit_payload(log.after_json or {})
    metadata = _safe_audit_payload(log.metadata_json or {})
    changed_fields = []
    if isinstance(before_data, dict) and isinstance(after_data, dict):
        for field_name in sorted(set(before_data) | set(after_data)):
            before_value = before_data.get(field_name)
            after_value = after_data.get(field_name)
            if before_value != after_value:
                changed_fields.append(
                    {
                        "field": field_name,
                        "before": _audit_display_value(before_value),
                        "after": _audit_display_value(after_value),
                    }
                )

    context = {
        "log": log,
        "changed_fields": changed_fields,
        "before_json": json.dumps(before_data, indent=2, sort_keys=True, default=str),
        "after_json": json.dumps(after_data, indent=2, sort_keys=True, default=str),
        "metadata_json": json.dumps(metadata, indent=2, sort_keys=True, default=str),
    }
    context.update(_scope_context(request))
    return render(request, "admin_portal/audit/audit_log_detail.html", context)


@portal_required("ADMIN")
@permission_required("audit_logs.read")
def recent_critical_actions_view(request):
    queryset = _scoped_audit_queryset(request).filter(CRITICAL_AUDIT_FILTER)
    action = request.GET.get("action", "").strip()
    entity_type = request.GET.get("entity_type", "").strip()
    q = request.GET.get("q", "").strip()
    if action:
        queryset = queryset.filter(action__icontains=action)
    if entity_type:
        queryset = queryset.filter(entity_type__icontains=entity_type)
    if q:
        queryset = queryset.filter(
            Q(entity_type__icontains=q)
            | Q(entity_id__icontains=q)
            | Q(actor_user__username__icontains=q)
            | Q(metadata_json__reason__icontains=q)
        )
    page_obj = _get_page(request, queryset, per_page=30)
    for row in page_obj.object_list:
        row.safe_reason = _critical_audit_reason(row.metadata_json)
        row.safe_impact_label = _critical_audit_impact_label(row.metadata_json)
        row.confirmation_required = bool((row.metadata_json or {}).get("confirmation_required"))
        row.anomaly_flags = _audit_anomaly_flags(row.metadata_json)
        row.max_anomaly_severity = (row.metadata_json or {}).get("max_anomaly_severity", "")
    context = {
        "page_obj": page_obj,
        "action": action,
        "entity_type": entity_type,
        "q": q,
    }
    context.update(_scope_context(request))
    return render(request, "admin_portal/audit/recent_critical_actions.html", context)


@portal_required("ADMIN")
@permission_required("academic_years.read")
def academic_year_list_view(request):
    queryset = AdminScopeService.scoped_academic_years(request)
    if request.GET.get("tenant_id"):
        queryset = queryset.filter(tenant_id=request.GET.get("tenant_id"))
    q = request.GET.get("q", "").strip()
    if q:
        queryset = queryset.filter(Q(code__icontains=q) | Q(name__icontains=q))
    context = {"q": q}
    context.update(_active_inactive_pages(request, queryset))
    _with_inactive_record_metadata(request, context, model_key="academic_year")
    context.update(_scope_context(request))
    return render(request, "admin_portal/academics/academic_year_list.html", context)


@portal_required("ADMIN")
@permission_required("academic_years.create")
@_lock_academic_scope_on_post
def academic_year_create_view(request):
    form = AcademicYearForm(request.POST or None, tenant_queryset=AdminScopeService.scoped_tenants(request))
    _style_form(form)
    if request.method == "POST" and form.is_valid():
        row = form.save()
        AuditService.log_event(
            action="CREATE",
            portal="ADMIN",
            entity_type="AcademicYear",
            entity_id=row.id,
            actor=request.user,
            tenant=row.tenant,
            after_data=model_before_after(row),
            request=request,
        )
        messages.success(request, "Academic year created.")
        return _redirect_back_or_default(request, "admin_portal:academic_year_list")
    context = {"form": form, "title": "Create Academic Year"}
    context.update(_scope_context(request))
    return render(request, "admin_portal/shared/form_page.html", context)


@portal_required("ADMIN")
@permission_required("academic_years.update")
@_lock_academic_scope_on_post
def academic_year_update_view(request, ay_id: int):
    row = get_object_or_404(AdminScopeService.scoped_academic_years(request), id=ay_id)
    before = model_before_after(row)
    form = AcademicYearForm(
        request.POST or None,
        instance=row,
        tenant_queryset=AdminScopeService.scoped_tenants(request),
    )
    _style_form(form)
    if request.method == "POST" and form.is_valid():
        row = form.save()
        AuditService.log_event(
            action="UPDATE",
            portal="ADMIN",
            entity_type="AcademicYear",
            entity_id=row.id,
            actor=request.user,
            tenant=row.tenant,
            before_data=before,
            after_data=model_before_after(row),
            request=request,
        )
        messages.success(request, "Academic year updated.")
        return _redirect_back_or_default(request, "admin_portal:academic_year_list")
    context = {"form": form, "title": f"Edit Academic Year: {row.code}"}
    context.update(_scope_context(request))
    return render(request, "admin_portal/shared/form_page.html", context)


@portal_required("ADMIN")
@permission_required("terms.read")
def term_list_view(request):
    queryset = AdminScopeService.scoped_terms(request)
    if request.GET.get("tenant_id"):
        queryset = queryset.filter(tenant_id=request.GET.get("tenant_id"))
    if request.GET.get("academic_year_id"):
        queryset = queryset.filter(academic_year_id=request.GET.get("academic_year_id"))
    if request.GET.get("term_type"):
        queryset = queryset.filter(term_type=request.GET.get("term_type"))
    q = request.GET.get("q", "").strip()
    if q:
        queryset = queryset.filter(Q(code__icontains=q) | Q(name__icontains=q))
    context = {
        **_active_inactive_pages(request, queryset),
        "q": q,
        "term_type": request.GET.get("term_type", ""),
        "term_type_choices": Term.TermType.choices,
    }
    _with_inactive_record_metadata(request, context, model_key="term")
    context.update(_scope_context(request))
    context["academic_years"] = AdminScopeService.active_scoped_academic_years(request)
    return render(request, "admin_portal/academics/term_list.html", context)


@portal_required("ADMIN")
@permission_required("terms.create")
@_lock_academic_scope_on_post
def term_create_view(request):
    form = TermForm(
        request.POST or None,
        tenant_queryset=AdminScopeService.scoped_tenants(request),
        academic_year_queryset=AdminScopeService.scoped_academic_years(request),
    )
    _style_form(form)
    if request.method == "POST" and form.is_valid():
        row = form.save()
        AuditService.log_event(
            action="CREATE",
            portal="ADMIN",
            entity_type="Term",
            entity_id=row.id,
            actor=request.user,
            after_data=model_before_after(row),
            request=request,
        )
        messages.success(request, "Term created.")
        return _redirect_back_or_default(request, "admin_portal:term_list")
    context = {"form": form, "title": "Create Term"}
    context.update(_scope_context(request))
    return render(request, "admin_portal/shared/form_page.html", context)


@portal_required("ADMIN")
@permission_required("terms.update")
@_lock_academic_scope_on_post
def term_update_view(request, term_id: int):
    row = get_object_or_404(AdminScopeService.scoped_terms(request), id=term_id)
    before = model_before_after(row)
    form = TermForm(
        request.POST or None,
        instance=row,
        tenant_queryset=AdminScopeService.scoped_tenants(request),
        academic_year_queryset=AdminScopeService.scoped_academic_years(request),
    )
    _style_form(form)
    if request.method == "POST" and form.is_valid():
        row = form.save()
        AuditService.log_event(
            action="UPDATE",
            portal="ADMIN",
            entity_type="Term",
            entity_id=row.id,
            actor=request.user,
            before_data=before,
            after_data=model_before_after(row),
            request=request,
        )
        messages.success(request, "Term updated.")
        return _redirect_back_or_default(request, "admin_portal:term_list")
    context = {"form": form, "title": f"Edit Term: {row.code}"}
    context.update(_scope_context(request))
    return render(request, "admin_portal/shared/form_page.html", context)


@portal_required("ADMIN")
@permission_required("courses.read")
def course_list_view(request):
    queryset = AdminScopeService.scoped_courses(request)
    if request.GET.get("tenant_id"):
        queryset = queryset.filter(tenant_id=request.GET.get("tenant_id"))
    if request.GET.get("campus_id"):
        queryset = queryset.filter(campus_id=request.GET.get("campus_id"))
    if request.GET.get("department_id"):
        queryset = queryset.filter(
            department_id__in=AdminScopeService.expand_department_filter_ids(
                request.GET.get("department_id"),
                campus_id=_safe_int(request.GET.get("campus_id")),
            )
        )
    q = request.GET.get("q", "").strip()
    if q:
        queryset = queryset.filter(Q(code__icontains=q) | Q(title__icontains=q))
    context = {"q": q}
    context.update(_active_inactive_pages(request, queryset))
    _with_inactive_record_metadata(request, context, model_key="course")
    context.update(_scope_context(request))
    context["departments"] = AdminScopeService.active_scoped_departments(request)
    return render(request, "admin_portal/academics/course_list.html", context)


@portal_required("ADMIN")
@permission_required("courses.update")
def bulk_exam_department_assignment_view(request):
    tenant_id = getattr(request, "scope", {}).get("tenant_id")
    department_queryset = order_exam_departments(
        AdminScopeService.active_scoped_departments(request)
        .filter(tenant_id=tenant_id)
        .select_related("campus")
    )
    authorized_course_queryset = (
        AdminScopeService.active_scoped_courses(request)
        .filter(tenant_id=tenant_id)
        .order_by("code", "title", "id")
    )
    form = BulkExamDepartmentAssignmentForm(
        request.POST or None,
        department_queryset=department_queryset,
        course_queryset=authorized_course_queryset,
    )
    _style_form(form)

    q = (request.POST.get("q") if request.method == "POST" else request.GET.get("q", "")) or ""
    q = q.strip()[:200]
    assignment_status = (
        request.POST.get("assignment_status")
        if request.method == "POST"
        else request.GET.get("assignment_status", "unassigned")
    )
    if assignment_status not in {"unassigned", "assigned", "all"}:
        assignment_status = "unassigned"
    current_department_id = (
        request.POST.get("current_department_id")
        if request.method == "POST"
        else request.GET.get("current_department_id", "")
    ) or ""

    filtered_courses = authorized_course_queryset.select_related(
        "exam_department", "exam_department__campus"
    )
    if q:
        filtered_courses = filtered_courses.filter(
            Q(code__icontains=q) | Q(title__icontains=q)
        )
    if assignment_status == "unassigned":
        filtered_courses = filtered_courses.filter(exam_department__isnull=True)
    elif assignment_status == "assigned":
        filtered_courses = filtered_courses.filter(exam_department__isnull=False)

    selected_current_department = None
    try:
        parsed_current_department_id = int(current_department_id)
    except (TypeError, ValueError):
        parsed_current_department_id = None
    if parsed_current_department_id:
        try:
            selected_current_department = department_queryset.get(
                id=parsed_current_department_id
            )
        except Department.DoesNotExist:
            selected_current_department = None
    if selected_current_department:
        filtered_courses = filtered_courses.filter(
            exam_department_id=selected_current_department.id
        )
        current_department_id = str(selected_current_department.id)
    else:
        current_department_id = ""

    department_filter_form = ExamDepartmentFilterForm(
        department_queryset=department_queryset,
        initial={"current_department_id": current_department_id},
    )
    _style_form(department_filter_form)

    if request.method == "POST" and form.is_valid():
        try:
            result = BulkExamDepartmentAssignmentService.assign(
                request=request,
                department_id=form.cleaned_data["department"].id,
                course_ids=form.cleaned_data["course_ids"],
                replace_existing=form.cleaned_data["replace_existing"],
            )
        except ValidationError as exc:
            form.add_error(None, exc)
        else:
            messages.success(
                request,
                (
                    f"Responsible Exam Department: {exam_department_label(result.department)}. "
                    f"Updated: {result.updated_count}. "
                    f"Unchanged (already assigned to the same Department): {result.unchanged_same_count}. "
                    f"Skipped (replacement not authorized): {result.skipped_existing_count}. "
                    f"Total selected: {result.total_selected}."
                ),
            )
            query_params = {
                "assignment_status": assignment_status,
            }
            if q:
                query_params["q"] = q
            if current_department_id:
                query_params["current_department_id"] = current_department_id
            return redirect(
                f"{reverse('admin_portal:bulk_exam_department_assignment')}?{urlencode(query_params)}"
            )

    selected_course_ids = (
        set(request.POST.getlist("course_ids")) if request.method == "POST" else set()
    )
    course_rows = []
    for course in filtered_courses:
        course_rows.append(
            {
                "course": course,
                "current_department_label": (
                    exam_department_label(course.exam_department)
                    if course.exam_department_id
                    else "Unassigned"
                ),
                "assignment_state": (
                    "Assigned" if course.exam_department_id else "Unassigned"
                ),
                "selected": str(course.id) in selected_course_ids,
            }
        )

    context = {
        "form": form,
        "title": "Bulk Assign Exam Departments",
        "q": q,
        "assignment_status": assignment_status,
        "current_department_id": current_department_id,
        "department_options": department_queryset,
        "department_filter_form": department_filter_form,
        "course_rows": course_rows,
        "filtered_course_count": len(course_rows),
    }
    context.update(_scope_context(request))
    return render(
        request,
        "admin_portal/academics/bulk_exam_department_assignment.html",
        context,
    )


@portal_required("ADMIN")
@permission_required("courses.create")
def course_create_view(request):
    form = CourseForm(
        request.POST or None,
        tenant_queryset=AdminScopeService.scoped_tenants(request),
        campus_queryset=AdminScopeService.scoped_campuses(request),
        department_queryset=AdminScopeService.active_scoped_departments(request),
    )
    _style_form(form)
    if request.method == "POST" and form.is_valid():
        row = form.save()
        AuditService.log_event(
            action="CREATE",
            portal="ADMIN",
            entity_type="Course",
            entity_id=row.id,
            actor=request.user,
            after_data=model_before_after(row),
            request=request,
        )
        messages.success(request, "Course created.")
        return _redirect_back_or_default(request, "admin_portal:course_list")
    context = {"form": form, "title": "Create Course"}
    context.update(_scope_context(request))
    return render(request, "admin_portal/shared/form_page.html", context)


@portal_required("ADMIN")
@permission_required("courses.update")
def course_update_view(request, course_id: int):
    row = get_object_or_404(AdminScopeService.scoped_courses(request), id=course_id)
    before = model_before_after(row)
    form = CourseForm(
        request.POST or None,
        instance=row,
        tenant_queryset=AdminScopeService.scoped_tenants(request),
        campus_queryset=AdminScopeService.scoped_campuses(request),
        department_queryset=AdminScopeService.active_scoped_departments(request),
    )
    _style_form(form)
    if request.method == "POST" and form.is_valid():
        row = form.save()
        AuditService.log_event(
            action="UPDATE",
            portal="ADMIN",
            entity_type="Course",
            entity_id=row.id,
            actor=request.user,
            before_data=before,
            after_data=model_before_after(row),
            request=request,
        )
        messages.success(request, "Course updated.")
        return _redirect_back_or_default(request, "admin_portal:course_list")
    context = {"form": form, "title": f"Edit Course: {row.code}"}
    context.update(_scope_context(request))
    return render(request, "admin_portal/shared/form_page.html", context)


@portal_required("ADMIN")
@permission_required("sections.read")
def section_list_view(request):
    queryset = AdminScopeService.scoped_sections(request)
    if request.GET.get("tenant_id"):
        queryset = queryset.filter(tenant_id=request.GET.get("tenant_id"))
    if request.GET.get("campus_id"):
        queryset = queryset.filter(campus_id=request.GET.get("campus_id"))
    if request.GET.get("program_id"):
        queryset = queryset.filter(program_id=request.GET.get("program_id"))
    academic_year_filter = request.GET.get("academic_year_id")
    term_filter = request.GET.get("term_id")
    if academic_year_filter:
        queryset = queryset.filter(course_offerings__academic_year_id=academic_year_filter)
    if term_filter:
        queryset = queryset.filter(course_offerings__term_id=term_filter)
    q = request.GET.get("q", "").strip()
    if q:
        queryset = queryset.filter(Q(code__icontains=q) | Q(name__icontains=q))
    queryset = queryset.distinct()

    terms_queryset = AdminScopeService.active_scoped_terms(request)
    if academic_year_filter:
        terms_queryset = terms_queryset.filter(academic_year_id=academic_year_filter)

    context = {
        **_active_inactive_pages(request, queryset),
        "q": q,
        "academic_year_filter": academic_year_filter or "",
        "term_filter": term_filter or "",
    }
    _with_inactive_record_metadata(request, context, model_key="section")
    context.update(_scope_context(request))
    context["programs"] = AdminScopeService.active_scoped_programs(request)
    context["academic_years"] = AdminScopeService.active_scoped_academic_years(request)
    context["terms"] = terms_queryset
    return render(request, "admin_portal/academics/section_list.html", context)


@portal_required("ADMIN")
@permission_required("sections.create")
def section_create_view(request):
    form = SectionForm(
        request.POST or None,
        tenant_queryset=AdminScopeService.scoped_tenants(request),
        campus_queryset=AdminScopeService.scoped_campuses(request),
        department_queryset=AdminScopeService.active_scoped_departments(request),
        program_queryset=AdminScopeService.active_scoped_programs(request),
    )
    _style_form(form)
    if request.method == "POST" and form.is_valid():
        row = form.save()
        AuditService.log_event(
            action="CREATE",
            portal="ADMIN",
            entity_type="Section",
            entity_id=row.id,
            actor=request.user,
            after_data=model_before_after(row),
            request=request,
        )
        messages.success(request, "Section created.")
        return _redirect_back_or_default(request, "admin_portal:section_list")
    context = {"form": form, "title": "Create Section"}
    context.update(_scope_context(request))
    return render(request, "admin_portal/shared/form_page.html", context)


@portal_required("ADMIN")
@permission_required("sections.update")
def section_update_view(request, section_id: int):
    row = get_object_or_404(AdminScopeService.scoped_sections(request), id=section_id)
    before = model_before_after(row)
    form = SectionForm(
        request.POST or None,
        instance=row,
        tenant_queryset=AdminScopeService.scoped_tenants(request),
        campus_queryset=AdminScopeService.scoped_campuses(request),
        department_queryset=AdminScopeService.active_scoped_departments(request),
        program_queryset=AdminScopeService.active_scoped_programs(request),
    )
    _style_form(form)
    if request.method == "POST" and form.is_valid():
        row = form.save()
        AuditService.log_event(
            action="UPDATE",
            portal="ADMIN",
            entity_type="Section",
            entity_id=row.id,
            actor=request.user,
            before_data=before,
            after_data=model_before_after(row),
            request=request,
        )
        messages.success(request, "Section updated.")
        return _redirect_back_or_default(request, "admin_portal:section_list")
    context = {"form": form, "title": f"Edit Section: {row.code}"}
    context.update(_scope_context(request))
    return render(request, "admin_portal/shared/form_page.html", context)


_OFFERING_REPORT_FILTER_NAMES = (
    "campus_id",
    "academic_year_id",
    "term_id",
    "department_id",
    "q",
)


def _offering_list_filter_params(request):
    return {
        name: value
        for name in _OFFERING_REPORT_FILTER_NAMES
        if (value := (request.GET.get(name) or "").strip())
    }


def _url_with_query_params(url, params):
    return f"{url}?{urlencode(params)}" if params else url


def _offering_list_filter_id(request, parameter_name):
    raw_value = (request.GET.get(parameter_name) or "").strip()
    if not raw_value:
        return None, False
    parsed_value = _safe_int(raw_value)
    return parsed_value, not parsed_value or parsed_value < 0


def _list_academic_filters(request, *, applied, selected_tenant_only=False):
    options = _academic_filter_options(request, selected_tenant_only=selected_tenant_only)
    if applied:
        year_value = request.GET.get("academic_year_id", "").strip()
        term_value = request.GET.get("term_id", "").strip()
        error = _validate_academic_filters(options, year_value, term_value)
    else:
        year_id, term_id = _admin_active_academic_scope_ids(request)
        year_value, term_value = str(year_id or ""), str(term_id or "")
        error = ""
    return {**options, "academic_year_id": year_value, "term_id": term_value, "filter_error": error}


def _offering_display_assignments():
    return FacultyAssignment.objects.filter(is_active=True).filter(
        Q(tenant_id__isnull=True) | Q(tenant_id=F("offering__tenant_id")),
        Q(campus_id__isnull=True) | Q(campus_id=F("offering__campus_id")),
    )


def _offering_faculty_name_matches(query):
    # Match the names displayed by User.full_name, including its username fallback.
    names = ("faculty_user__first_name", "faculty_user__middle_name", "faculty_user__last_name")
    matches = _offering_display_assignments().filter(offering_id=OuterRef("pk")).annotate(
        search_name=Concat(
            names[0], Value(" "),
            django_models.Case(
                django_models.When(
                    Q(faculty_user__middle_name="") | Q(faculty_user__middle_name__isnull=True), then=Value(""),
                ),
                default=Concat(names[1], Value(" ")),
            ),
            names[2],
        ),
    )
    return Exists(matches.filter(
        Q(search_name__icontains=" ".join(query.split()))
        | Q(
            Q(faculty_user__middle_name="") | Q(faculty_user__middle_name__isnull=True),
            faculty_user__first_name="", faculty_user__last_name="", faculty_user__username__icontains=query,
        )
    ))


def _filter_offering_list_queryset(request, queryset):
    campus_id, invalid_campus_id = _offering_list_filter_id(request, "campus_id")
    academic_year_id, invalid_academic_year_id = _offering_list_filter_id(request, "academic_year_id")
    term_id, invalid_term_id = _offering_list_filter_id(request, "term_id")
    department_id, invalid_department_id = _offering_list_filter_id(request, "department_id")
    if any((invalid_campus_id, invalid_academic_year_id, invalid_term_id, invalid_department_id)):
        return queryset.none()

    if campus_id is not None:
        queryset = queryset.filter(campus_id=campus_id)
    if academic_year_id is not None:
        queryset = queryset.filter(academic_year_id=academic_year_id)
    if term_id is not None:
        queryset = queryset.filter(term_id=term_id)
    if department_id is not None:
        queryset = queryset.filter(
            department_id__in=AdminScopeService.expand_department_filter_ids(
                department_id,
                campus_id=campus_id,
            )
        )
    q = request.GET.get("q", "").strip()
    if q:
        queryset = queryset.filter(
            Q(course__code__icontains=q) | Q(section__code__icontains=q) | Q(schedule_text__icontains=q)
            | _offering_faculty_name_matches(q)
        )
    return queryset


def _report_scope_label(row):
    code = (getattr(row, "code", "") or "").strip()
    name = (getattr(row, "name", "") or "").strip()
    if code and name and code != name:
        return f"{code} - {name}"
    return code or name or "-"


def _report_print_header_name(request):
    tenant_id = getattr(request, "scope", {}).get("tenant_id")
    tenant = AdminScopeService.scoped_tenants(request).filter(id=tenant_id).first() if tenant_id else None
    return SystemSettingService.get(
        "PRINT_HEADER_SCHOOL_NAME",
        tenant_id=tenant_id,
        default=getattr(tenant, "name", "") or "TeacherMate+",
    )


def _offering_report_scope_context(request):
    campus_id = _safe_int(request.GET.get("campus_id"))
    academic_year_id = _safe_int(request.GET.get("academic_year_id"))
    term_id = _safe_int(request.GET.get("term_id"))
    selected_campus = (
        AdminScopeService.active_scoped_campuses(request).filter(id=campus_id).first() if campus_id else None
    )
    selected_academic_year = (
        AdminScopeService.active_scoped_academic_years(request).filter(id=academic_year_id).first()
        if academic_year_id
        else None
    )
    selected_term = AdminScopeService.active_scoped_terms(request).filter(id=term_id).first() if term_id else None
    return {
        "selected_campus_label": _report_scope_label(selected_campus)
        if selected_campus
        else "All authorized campuses",
        "selected_academic_year_label": _report_scope_label(selected_academic_year)
        if selected_academic_year
        else "All scoped academic years",
        "selected_term_label": _report_scope_label(selected_term) if selected_term else "All scoped terms",
    }


@portal_required("ADMIN")
@permission_required("offerings.read")
def offering_list_view(request):
    applied = request.GET.get("apply_filters") == "1"
    context = _list_academic_filters(request, applied=applied)
    unassigned = request.GET.get("unassigned") == "1"
    report_params = _offering_list_filter_params(request) if applied else {
        name: context[name] for name in ("academic_year_id", "term_id") if context[name]
    }
    if unassigned:
        report_params["unassigned"] = "1"
    context.update(_scope_context(request))
    context.update({
        "q": request.GET.get("q", "").strip(),
        "unassigned": unassigned,
        "filters_applied": applied,
        "unassigned_print_url": _url_with_query_params(reverse("admin_portal:offering_unassigned_print"), report_params),
        "departments": AdminScopeService.course_offering_list_departments(request),
    })
    for name in ("campus_id", "department_id"):
        if applied and _offering_list_filter_id(request, name)[1]:
            context["filter_error"] = "Select a valid campus and department."
    if applied and not context["filter_error"]:
        queryset = _filter_offering_list_queryset(request, AdminScopeService.scoped_course_offerings_for_list(request))
        if unassigned:
            queryset = queryset.filter(
                ~Exists(FacultyAssignment.objects.filter(offering_id=OuterRef("pk"), is_active=True)),
                Exists(Enrollment.objects.filter(
                    course_offering_id=OuterRef("pk"), is_active=True, enrollment_status=Enrollment.Status.ACTIVE,
                )),
            )
        queryset = queryset.order_by(
            "campus__name", "campus__code", "term__sequence_no", "term__name",
            "section__name", "section__code", "course__title", "course__code", "id",
        )
        context.update(_active_inactive_pages(request, queryset))
        # Materialize only the two existing page slices. Keep the paginator on the base queryset.
        pages = [context[key] for key in ("active_page_obj", "inactive_page_obj")]
        rows = [row for page in pages for row in page]
        if rows:
            counts = dict(
                Enrollment.objects.filter(
                    course_offering_id__in=[row.pk for row in rows],
                    is_active=True, enrollment_status=Enrollment.Status.ACTIVE,
                ).order_by().values("course_offering_id").annotate(total=Count("pk")).values_list("course_offering_id", "total")
            )
            prefetch_related_objects(rows, Prefetch(
                "faculty_assignments",
                queryset=_offering_display_assignments().select_related("faculty_user").order_by(
                    "-is_primary", "faculty_user__last_name", "faculty_user__first_name", "id",
                ),
                to_attr="offering_faculty_assignments",
            ))
            for row in rows:
                row.enrolled_count = counts.get(row.pk, 0)
        _with_inactive_record_metadata(request, context, model_key="offering")
    return render(request, "admin_portal/academics/offering_list.html", context)


@require_GET
@portal_required("ADMIN")
@permission_required("offerings.read")
def offering_unassigned_print_view(request):
    academic_filters = _list_academic_filters(request, applied=True)
    if academic_filters["filter_error"]:
        return HttpResponse(academic_filters["filter_error"], status=400)
    active_assignment_exists = FacultyAssignment.objects.filter(
        offering_id=OuterRef("pk"),
        is_active=True,
    )
    report_filters = {"has_active_faculty": False}
    if request.GET.get("unassigned") == "1":
        report_filters["enrolled_count__gt"] = 0
    report_rows = list(
        _filter_offering_list_queryset(
            request,
            AdminScopeService.scoped_course_offerings_for_list(request).filter(is_active=True),
        )
        .annotate(
            has_active_faculty=Exists(active_assignment_exists),
            enrolled_count=Count(
                "enrollments",
                filter=Q(
                    enrollments__is_active=True,
                    enrollments__enrollment_status=Enrollment.Status.ACTIVE,
                ),
                distinct=True,
            ),
        )
        .filter(**report_filters)
        .select_related("tenant", "campus", "academic_year", "term", "course", "section")
        .order_by("course__title", "course__code", "section__code", "id")
    )
    filter_params = {**_offering_list_filter_params(request), "apply_filters": "1"}
    if request.GET.get("unassigned") == "1":
        filter_params["unassigned"] = "1"
    context = {
        "title": "Unassigned Course Offerings",
        "print_header_name": _report_print_header_name(request),
        "report_rows": report_rows,
        "report_total": len(report_rows),
        "generated_at": timezone.localtime(),
        "source_url": _url_with_query_params(reverse("admin_portal:offering_list"), filter_params),
    }
    context.update(_offering_report_scope_context(request))
    return render(request, "admin_portal/academics/unassigned_offering_print.html", context)


@portal_required("ADMIN")
@permission_required("offerings.read")
def offering_complete_tabulation_sheet_view(request, offering_id: int):
    scoped_offerings = AdminScopeService.scoped_course_offerings_for_list(request)
    monitoring_offerings = AdminScopeService.scoped_monitoring_course_offerings(request)
    offering = scoped_offerings.filter(id=offering_id).first()
    if offering is None:
        offering = monitoring_offerings.filter(id=offering_id).first()
    if offering is None:
        raise Http404("Course offering not found.")
    faculty_user = TabulationSheetAuthorizationService.report_faculty_for_offering(offering=offering)
    report = CompleteTabulationSheetDataService.build_report(
        offering=offering,
        faculty_user=faculty_user,
        generated_by=request.user,
        portal_code="ADMIN",
    )
    pdf_bytes = ClassTabulationSheetPdfService.build_pdf_bytes(report=report)
    AuditService.log_event(
        action="GENERATE_COMPLETE_TABULATION_SHEET",
        portal="ADMIN",
        entity_type="CourseOffering",
        entity_id=offering.id,
        actor=request.user,
        tenant=offering.tenant,
        campus=offering.campus,
        metadata={"format": "PDF", "faculty_user_id": getattr(faculty_user, "id", None)},
        request=request,
    )
    filename = f"complete-tabulation-{offering.course.code}-{offering.section.code}.pdf"
    response = HttpResponse(pdf_bytes, content_type="application/pdf")
    response["Content-Disposition"] = f'inline; filename="{filename}"'
    return response


@portal_required("ADMIN")
@permission_required("offerings.create")
def offering_create_view(request):
    tenant_id = getattr(request, "scope", {}).get("tenant_id")
    campus_id = getattr(request, "scope", {}).get("campus_id")
    active_academic_year, active_term = AcademicGovernanceService.resolve_active_scope(tenant_id=tenant_id)
    form = CourseOfferingForm(
        request.POST or None,
        initial={
            "tenant": tenant_id,
            "campus": campus_id,
            "academic_year": active_academic_year.id if active_academic_year else None,
            "term": active_term.id if active_term else None,
        },
        tenant_queryset=AdminScopeService.scoped_tenants(request),
        campus_queryset=AdminScopeService.scoped_campuses(request),
        department_queryset=AdminScopeService.active_scoped_departments(request),
        program_queryset=AdminScopeService.active_scoped_programs(request),
        academic_year_queryset=AdminScopeService.active_scoped_academic_years(request),
        term_queryset=AdminScopeService.active_scoped_terms(request),
        course_queryset=AdminScopeService.active_scoped_courses(request),
        section_queryset=AdminScopeService.active_scoped_sections(request),
    )
    _style_form(form)
    if request.method == "POST" and form.is_valid():
        row = form.save()
        AuditService.log_event(
            action="CREATE",
            portal="ADMIN",
            entity_type="CourseOffering",
            entity_id=row.id,
            actor=request.user,
            after_data=model_before_after(row),
            request=request,
        )
        messages.success(request, "Course offering created.")
        return _redirect_back_or_default(request, "admin_portal:offering_list")
    context = {"form": form, "title": "Create Course Offering"}
    context.update(_scope_context(request))
    return render(request, "admin_portal/shared/form_page.html", context)


@portal_required("ADMIN")
@permission_required("offerings.update")
@transaction.atomic
def offering_update_view(request, offering_id: int):
    row = get_object_or_404(AdminScopeService.scoped_course_offerings(request), id=offering_id)
    before = model_before_after(row)
    attendance_tracking_enabled = FeatureSettingsService.is_faculty_attendance_enabled(tenant_id=row.tenant_id)
    form = CourseOfferingForm(
        request.POST or None,
        instance=row,
        tenant_queryset=AdminScopeService.scoped_tenants(request),
        campus_queryset=AdminScopeService.scoped_campuses(request),
        department_queryset=AdminScopeService.active_scoped_departments(request),
        program_queryset=AdminScopeService.active_scoped_programs(request),
        academic_year_queryset=AdminScopeService.active_scoped_academic_years(request),
        term_queryset=AdminScopeService.active_scoped_terms(request),
        course_queryset=AdminScopeService.active_scoped_courses(request),
        section_queryset=AdminScopeService.active_scoped_sections(request),
        track_attendance_source=attendance_tracking_enabled,
    )
    _style_form(form)
    if request.method == "POST" and form.is_valid():
        row = form.save()
        AuditService.log_event(
            action="UPDATE",
            portal="ADMIN",
            entity_type="CourseOffering",
            entity_id=row.id,
            actor=request.user,
            before_data=before,
            after_data=model_before_after(row),
            request=request,
        )
        if attendance_tracking_enabled and (
            before.get("schedule_text") != row.schedule_text or before.get("room") != row.room
        ):
            from apps.faculty_attendance.academic_integration import AcademicOfferingSourceIntegrationService

            AcademicOfferingSourceIntegrationService.record_change(
                actor=request.user,
                offering=row,
                old_schedule_text=before.get("schedule_text") or "",
                old_room=before.get("room") or "",
                effective_from=form.cleaned_data.get("attendance_effective_from"),
                reason=form.cleaned_data.get("attendance_change_reason") or "",
                synchronize=True,
            )
        messages.success(request, "Course offering updated.")
        return _redirect_back_or_default(request, "admin_portal:offering_list")
    context = {
        "form": form,
        "title": f"Edit Offering #{row.id}",
        "offering_usage_summary": CourseOfferingSafetyService.get_usage_summary(row),
    }
    context.update(_scope_context(request))
    return render(request, "admin_portal/shared/form_page.html", context)


def _faculty_assignment_dropdown_label(user):
    last_name = (getattr(user, "last_name", "") or "").strip()
    first_name = (getattr(user, "first_name", "") or "").strip()
    middle_name = (getattr(user, "middle_name", "") or "").strip()
    email = (getattr(user, "email", "") or "").strip()

    if last_name and first_name:
        label = f"{last_name}, {first_name}"
    else:
        label = last_name or first_name
    if middle_name and label:
        label = f"{label} {middle_name[0]}."
    if email:
        return f"{label} ({email})" if label else f"({email})"
    return label


def _faculty_assignments_with_valid_offering_department(request):
    # Retain supervised-faculty access, but don't attribute an offering to a
    # department that no longer belongs to its tenant and campus.
    return AdminScopeService.scoped_faculty_assignments(request).filter(
        offering__department__tenant_id=F("offering__tenant_id"),
        offering__department__campus_id=F("offering__campus_id"),
    )


@portal_required("ADMIN")
@permission_required("faculty_assignments.read")
def faculty_assignment_list_view(request):
    active_year, active_term = academic_scope(request)
    selected_academic_year_id, selected_term_id = (active_year.pk, active_term.pk) if active_year and active_term else (None, None)
    scope = getattr(request, "scope", {})
    detail_keys = {"campus_id", "academic_year_id", "term_id", "department_id"}
    detail_scope = detail_keys.intersection(request.GET)
    detail_campus_id = detail_department_id = None
    if detail_scope:
        detail_campus_id = _safe_int(request.GET.get("campus_id"))
        detail_department_id = _safe_int(request.GET.get("department_id"))
        if (
            not detail_campus_id or detail_campus_id != scope.get("campus_id")
            or not selected_academic_year_id or not selected_term_id
            or _safe_int(request.GET.get("academic_year_id")) != selected_academic_year_id
            or _safe_int(request.GET.get("term_id")) != selected_term_id
        ):
            raise Http404("Faculty assignment scope is unavailable. Refresh the assignment dashboard.")
        if "department_id" in detail_scope and not Department.objects.filter(
            pk=detail_department_id, campus_id=detail_campus_id, tenant_id=scope.get("tenant_id"), is_active=True,
        ).exists():
            raise Http404("Faculty assignment department is unavailable.")
    faculty_ids = AdminScopeService.scoped_faculty_users(request)
    all_faculty = (
        User.objects.filter(id__in=faculty_ids, is_active=True)
        .order_by("last_name", "first_name", "middle_name", "email", "id")
    )

    faculty_q = request.GET.get("faculty_q", "").strip()
    faculty_candidates = all_faculty
    if faculty_q:
        faculty_candidates = faculty_candidates.filter(
            Q(username__icontains=faculty_q)
            | Q(email__icontains=faculty_q)
            | Q(first_name__icontains=faculty_q)
            | Q(last_name__icontains=faculty_q)
        )
    faculty_candidates = list(faculty_candidates)
    for faculty in faculty_candidates:
        faculty.assignment_dropdown_label = _faculty_assignment_dropdown_label(faculty)

    selected_faculty_id = _safe_int(request.GET.get("faculty_user_id"))
    selected_faculty = all_faculty.filter(id=selected_faculty_id).first() if selected_faculty_id else None
    if detail_scope and selected_faculty is None:
        raise Http404("Faculty member not found in your authorized scope.")
    FacultyAssignmentWorkflowService.expire_overdue_assignments()
    show_assign_box = request.GET.get("assign") == "1" and selected_faculty is not None

    offering_q = request.GET.get("offering_q", "").strip()
    selected_section_id = _safe_int(request.GET.get("section_id"))
    assignment_note = (request.GET.get("assignment_note") or "").strip()
    sections = AdminScopeService.active_scoped_sections(request).order_by("code")
    assignable_offerings = (
        _filter_to_admin_active_academic_scope(
            request,
            AdminScopeService.scoped_course_offerings(request).filter(is_active=True),
        )
        .exclude(faculty_assignments__is_active=True)
    )
    if selected_section_id:
        assignable_offerings = assignable_offerings.filter(section_id=selected_section_id)
    if offering_q:
        assignable_offerings = assignable_offerings.filter(
            Q(course__code__icontains=offering_q) | Q(course__title__icontains=offering_q)
        )
    assignable_offerings = assignable_offerings.order_by(
        "academic_year__start_date", "term__sequence_no", "course__code", "section__code"
    )
    assignable_count = assignable_offerings.count()

    selected_faculty_assignments = None
    assigned_count = 0
    accepted_count = 0
    pending_acceptance_count = 0
    declined_count = 0
    clarification_count = 0
    expired_count = 0
    due_soon_count = 0
    assignment_metric_cards = []
    if selected_faculty:
        selected_faculty_assignments = (
            _faculty_assignments_with_valid_offering_department(request)
            .filter(
                faculty_user_id=selected_faculty.id,
                is_active=True,
            )
            .select_related(
                "accepted_by",
                "offering",
                "offering__course",
                "offering__section",
                "offering__term",
                "offering__academic_year",
            )
            .order_by("offering__academic_year__start_date", "offering__term__sequence_no", "offering__course__code")
        )
        if selected_term_id:
            selected_faculty_assignments = selected_faculty_assignments.filter(
                offering__tenant_id=scope["tenant_id"],
                offering__academic_year_id=selected_academic_year_id,
                offering__term_id=selected_term_id,
            ).exclude(offering__status=CourseOffering.Status.ARCHIVED)
        if detail_campus_id:
            selected_faculty_assignments = selected_faculty_assignments.filter(
                offering__campus_id=detail_campus_id,
            )
        if detail_department_id:
            selected_faculty_assignments = selected_faculty_assignments.filter(offering__department_id=detail_department_id)
        if selected_section_id:
            selected_faculty_assignments = selected_faculty_assignments.filter(offering__section_id=selected_section_id)
        count_snapshot = _assignment_counts(selected_faculty_assignments)
        assigned_count = count_snapshot["assigned_count"]
        accepted_count = count_snapshot["accepted_count"]
        pending_acceptance_count = count_snapshot["pending_acceptance_count"]
        declined_count = count_snapshot["declined_count"]
        clarification_count = count_snapshot["clarification_count"]
        expired_count = count_snapshot["expired_count"]
        due_soon_count = count_snapshot["due_soon_count"]
        acceptance_rate = count_snapshot["acceptance_rate"]
        assignment_metric_cards = [
            {
                "label": "Assigned Offerings",
                "value": assigned_count,
                "meta": "All active offerings currently assigned to this faculty.",
            },
            {
                "label": "Accepted",
                "value": accepted_count,
                "meta": f"{acceptance_rate:.1f}% accepted or administratively confirmed.",
            },
            {
                "label": "Pending Acceptance",
                "value": pending_acceptance_count,
                "meta": "Assignments awaiting faculty acceptance or authorized administrative confirmation.",
            },
            {
                "label": "Due Within 24 Hours",
                "value": due_soon_count,
                "meta": "Pending assignments that are nearing response expiry.",
            },
            {
                "label": "Expired",
                "value": expired_count,
                "meta": "Assignments that need admin follow-up or a renewed response window.",
            },
            {
                "label": "Clarification / Declined",
                "value": clarification_count + declined_count,
                "meta": f"{clarification_count} clarification, {declined_count} declined.",
            },
            {
                "label": "Primary Load",
                "value": selected_faculty_assignments.filter(is_primary=True).count(),
                "meta": "Offerings currently tagged as primary teaching load.",
            },
        ]

    context = {
        "faculty_q": faculty_q,
        "faculty_candidates": faculty_candidates,
        "selected_faculty": selected_faculty,
        "faculty_assignment_print_url": (
            _url_with_query_params(
                reverse("admin_portal:faculty_assignment_print"),
                {"faculty_user_id": selected_faculty.id},
            )
            if selected_faculty
            else None
        ),
        "show_assign_box": show_assign_box,
        "assignment_scope_label": f"{active_year.code} / {active_term.code}" if active_year and active_term else "",
        "offering_q": offering_q,
        "selected_academic_year_id": selected_academic_year_id,
        "selected_term_id": selected_term_id,
        "selected_section_id": selected_section_id,
        "assignment_note": assignment_note,
        "sections": sections,
        "assignable_offerings": assignable_offerings,
        "assignable_count": assignable_count,
        "selected_faculty_assignments": selected_faculty_assignments,
        "assigned_count": assigned_count,
        "accepted_count": accepted_count,
        "pending_acceptance_count": pending_acceptance_count,
        "declined_count": declined_count,
        "clarification_count": clarification_count,
        "expired_count": expired_count,
        "due_soon_count": due_soon_count,
        "assignment_metric_cards": assignment_metric_cards,
        "grade_prediction_enabled": FeatureSettingsService.can_user_access_grade_prediction(
            user=request.user,
            tenant_id=getattr(request, "scope", {}).get("tenant_id"),
        ),
        "faculty_attendance_enabled": FeatureSettingsService.is_faculty_attendance_enabled(
            tenant_id=getattr(request, "scope", {}).get("tenant_id")
        ),
    }
    context.update(_scope_context(request))
    return render(request, "admin_portal/academics/faculty_assignment_list.html", context)


@require_GET
@portal_required("ADMIN")
@permission_required("faculty_assignments.read")
def faculty_assignment_print_view(request):
    raw_faculty_user_id = (request.GET.get("faculty_user_id") or "").strip()
    if not raw_faculty_user_id:
        messages.warning(request, "Select a faculty member before printing assignments.")
        return redirect("admin_portal:faculty_assignment_list")

    faculty_user_id = _safe_int(raw_faculty_user_id)
    if faculty_user_id is None:
        raise Http404("Faculty member not found in your authorized scope.")

    selected_faculty = get_object_or_404(
        User.objects.filter(
            id__in=AdminScopeService.scoped_faculty_users(request),
            is_active=True,
        ),
        id=faculty_user_id,
    )
    tenant_id = getattr(request, "scope", {}).get("tenant_id")
    active_academic_year, active_term = (
        AcademicGovernanceService.resolve_active_scope(tenant_id=tenant_id) if tenant_id else (None, None)
    )
    if not active_academic_year or not active_term:
        messages.warning(request, "Configure the active academic year and term before printing faculty assignments.")
        return redirect("admin_portal:faculty_assignment_list")

    report_rows = list(
        AdminScopeService.scoped_faculty_assignments(request)
        .filter(
            faculty_user_id=selected_faculty.id,
            is_active=True,
            offering__academic_year_id=active_academic_year.id,
            offering__term_id=active_term.id,
        )
        .annotate(
            enrolled_count=Count(
                "offering__enrollments",
                filter=Q(
                    offering__enrollments__is_active=True,
                    offering__enrollments__enrollment_status=Enrollment.Status.ACTIVE,
                ),
                distinct=True,
            )
        )
        .select_related(
            "faculty_user",
            "offering",
            "offering__course",
            "offering__section",
            "offering__campus",
            "offering__academic_year",
            "offering__term",
        )
        .order_by(
            "offering__course__title",
            "offering__course__code",
            "offering__section__code",
            "offering_id",
            "id",
        )
    )
    current_campus_id = getattr(request, "scope", {}).get("campus_id")
    current_campus = (
        AdminScopeService.active_scoped_campuses(request).filter(id=current_campus_id).first()
        if current_campus_id
        else None
    )
    context = {
        "title": "Faculty Assignments",
        "print_header_name": _report_print_header_name(request),
        "selected_faculty": selected_faculty,
        "selected_faculty_label": _faculty_assignment_dropdown_label(selected_faculty),
        "selected_academic_year_label": _report_scope_label(active_academic_year),
        "selected_term_label": _report_scope_label(active_term),
        "selected_campus_label": _report_scope_label(current_campus)
        if current_campus
        else "All authorized campuses",
        "report_rows": report_rows,
        "report_total": len(report_rows),
        "generated_at": timezone.localtime(),
        "source_url": _url_with_query_params(
            reverse("admin_portal:faculty_assignment_list"),
            {"faculty_user_id": selected_faculty.id},
        ),
    }
    return render(request, "admin_portal/academics/faculty_assignment_print.html", context)


def _academic_filter_options(request, *, selected_tenant_only=False):
    years = AdminScopeService.active_scoped_academic_years(request)
    terms = AdminScopeService.active_scoped_terms(request).filter(tenant_id=F("academic_year__tenant_id"))
    if selected_tenant_only:
        tenant_id = getattr(request, "scope", {}).get("tenant_id")
        years = years.filter(tenant_id=tenant_id)
        terms = terms.filter(tenant_id=tenant_id)
    return {"academic_years": years, "terms": terms}


def _validate_academic_filters(options, year_value, term_value):
    year_id, term_id = _safe_int(year_value), _safe_int(term_value)
    if year_value and (not year_id or not options["academic_years"].filter(pk=year_id).exists()):
        return "Select an authorized academic year."
    if term_value:
        terms = options["terms"].filter(pk=term_id)
        if year_id:
            terms = terms.filter(academic_year_id=year_id)
        if not term_id or not terms.exists():
            return "Select a term within the authorized academic year."
    return ""


def _monitor_academic_scope(request):
    tenant_id = getattr(request, "scope", {}).get("tenant_id")
    options = _academic_filter_options(request, selected_tenant_only=True)
    year_value = request.GET.get("academic_year_id", "").strip()
    term_value = request.GET.get("term_id", "").strip()
    mode = request.GET.get("academic_scope")
    historical = mode == "historical" or (mode is None and bool(year_value or term_value))
    error = ""
    if historical:
        if not (year_value and term_value):
            error = "Select both an academic year and a term to view history."
        else:
            error = _validate_academic_filters(options, year_value, term_value)
        year_id, term_id = (None, None) if error else (int(year_value), int(term_value))
    elif mode in (None, "", "current") and not (year_value or term_value):
        year_id, term_id = _admin_active_academic_scope_ids(request)
        if not (year_id and term_id):
            error = "The current academic year and term are not configured. Select a historical scope to continue."
    else:
        year_id, term_id = None, None
        error = "Select a valid academic scope."
    params = {"academic_scope": "historical", "academic_year_id": year_id, "term_id": term_id} if historical else {
        "academic_scope": "current",
    }
    return {
        **options,
        "monitor_academic_error": error,
        "monitor_scope_params": params,
        "monitor_year_id": year_value,
        "monitor_term_id": term_value,
        "monitor_year": options["academic_years"].filter(pk=year_id).first() if year_id else None,
        "monitor_term": options["terms"].filter(pk=term_id).first() if term_id else None,
        "monitor_tenant_id": tenant_id,
    }


def _monitor_assignments(request, academic_scope, *, permission_code):
    year, term = academic_scope["monitor_year"], academic_scope["monitor_term"]
    if not (year and term):
        return FacultyAssignment.objects.none()
    tenant_id = academic_scope["monitor_tenant_id"]
    campuses = ScopeService.get_accessible_campus_ids(request.user, tenant_id)
    selected_campus = getattr(request, "scope", {}).get("campus_id")
    if selected_campus:
        campuses = [selected_campus] if selected_campus in campuses else []
    campuses = [
        campus_id for campus_id in campuses
        if PermissionService.has_permission(request.user, permission_code, tenant_id=tenant_id, campus_id=campus_id)
    ]
    return AdminScopeService.scoped_faculty_assignments(request).filter(
        is_active=True,
        offering__tenant_id=tenant_id,
        offering__campus_id__in=campuses,
        offering__academic_year_id=year.pk,
        offering__term_id=term.pk,
    )


def _monitor_offering_selection(request, assignments, *, allow_fallback=True):
    offering_map = {assignment.offering_id: assignment.offering for assignment in assignments}
    offering_id = _safe_int(request.GET.get("offering_id"))
    if offering_id in offering_map:
        return offering_map[offering_id], _safe_int(request.GET.get("period_id"))
    return (next(iter(offering_map.values()), None) if allow_fallback else None), None


def _monitor_masks_student_identity(user, offering):
    scope = {"tenant_id": offering.tenant_id, "campus_id": offering.campus_id}
    denied = UserPermission.objects.filter(
        user=user,
        permission__code="gradebook.view_student_identity",
        permission__is_active=True,
        grant_type=UserPermission.GrantType.DENY,
    ).filter(
        Q(tenant_id=offering.tenant_id) | Q(tenant_id__isnull=True),
        Q(campus_id=offering.campus_id) | Q(campus_id__isnull=True),
    ).exists()
    return denied or _should_mask_gradebook_student_identity(user, **scope)


def _monitor_student_matches(student, query, *, masked):
    if masked:
        searchable = (_mask_student_number(student.student_no), _mask_student_name(student))
    else:
        searchable = (student.student_no, student.last_name, student.first_name)
    return any(query in value.casefold() for value in searchable)


@portal_required("ADMIN")
@permission_required("faculty_gradebook_monitor.read")
def faculty_gradebook_monitor_view(request):
    academic_scope = _monitor_academic_scope(request)
    faculty_ids = AdminScopeService.scoped_faculty_users(request)
    all_faculty = User.objects.filter(id__in=faculty_ids, is_active=True).order_by("last_name", "first_name", "username")

    faculty_q = request.GET.get("faculty_q", "").strip()
    faculty_candidates = all_faculty
    if faculty_q:
        faculty_candidates = faculty_candidates.filter(
            Q(username__icontains=faculty_q)
            | Q(email__icontains=faculty_q)
            | Q(first_name__icontains=faculty_q)
            | Q(last_name__icontains=faculty_q)
        )

    selected_faculty_id = _safe_int(request.GET.get("faculty_user_id"))
    selected_faculty = all_faculty.filter(id=selected_faculty_id).first() if selected_faculty_id else None

    selected_offering = None
    selected_period = None
    periods = []
    metric_cards = []
    rows = []
    summary_layout = {"class_standing_blocks": [], "exam_components": []}
    visible_exam_components = []
    q = request.GET.get("q", "").strip()
    is_masked = True
    can_view_student_identity = False
    period_state = None
    submit_readiness = None
    selected_faculty_assignments = FacultyAssignment.objects.none()
    table_colspan = 6
    is_final_period_view = False

    if selected_faculty and not academic_scope["monitor_academic_error"]:
        selected_faculty_assignments = _monitor_assignments(
            request, academic_scope, permission_code="faculty_gradebook_monitor.read",
        ).filter(
            faculty_user_id=selected_faculty.id,
            response_status=FacultyAssignment.ResponseStatus.ACCEPTED,
            accepted_at__isnull=False,
        ).order_by("offering__course__code", "offering__section__code", "offering_id")
        selected_offering, selected_period_id = _monitor_offering_selection(request, selected_faculty_assignments)
        if selected_offering:
            is_masked = _monitor_masks_student_identity(request.user, selected_offering)
            can_view_student_identity = not is_masked
            try:
                template = FacultyGradingService.resolve_template_for_offering(selected_offering)
            except ValidationError as exc:
                messages.error(request, str(exc))
                template = None
            if template:
                periods = list(template.periods.filter(is_active=True).order_by("sequence_no", "id"))
                period_map = {period.id: period for period in periods}
                if selected_period_id in period_map:
                    selected_period = period_map[selected_period_id]
                elif periods:
                    selected_period = periods[0]

            if selected_period:
                explanation_params = {**academic_scope["monitor_scope_params"], "faculty_user_id": selected_faculty.pk}
                period_state = _period_edit_state(selected_offering, selected_period)
                period_rows = list(
                    Enrollment.objects.filter(course_offering_id=selected_offering.id, is_active=True)
                    .select_related("student")
                    .order_by("student__last_name", "student__first_name", "student__student_no")
                )
                grade_map = {
                    row.student_id: row
                    for row in StudentPeriodGrade.objects.filter(
                        offering_id=selected_offering.id,
                        template_period_id=selected_period.id,
                    )
                }
                base_rows = []
                for enrollment in period_rows:
                    grade_row = grade_map.get(enrollment.student_id)
                    base_rows.append(
                        {
                            "student": enrollment.student,
                            "enrollment_status": enrollment.enrollment_status,
                            "component_scores": {},
                            "class_standing": grade_row.class_standing_grade if grade_row else None,
                            "exam_grade": grade_row.exam_grade if grade_row else None,
                            "period_grade": grade_row.period_grade if grade_row else None,
                        }
                    )

                activities = list(
                    GradeActivity.objects.filter(
                        offering_id=selected_offering.id,
                        template_period_id=selected_period.id,
                        is_active=True,
                    )
                    .select_related("template_component", "template_subcomponent", "template_detail")
                    .order_by(
                        "template_component__sort_order",
                        "template_subcomponent__sort_order",
                        "template_detail__sort_order",
                        "activity_date",
                        "id",
                    )
                )
                summary_layout = _build_summary_layout(selected_period, activities)
                final_period = (
                    template.periods.filter(is_active=True).order_by("-sequence_no", "-id").first()
                    if template is not None
                    else None
                )
                is_final_period_view = bool(final_period is not None and selected_period.id == final_period.id)
                final_grade_map = {
                    row.student_id: row.final_grade
                    for row in StudentFinalGrade.objects.filter(offering_id=selected_offering.id)
                } if is_final_period_view else {}
                visible_exam_components = [] if is_final_period_view else summary_layout["exam_components"]
                score_by_activity = {
                    (score.student_id, score.activity_id): Decimal(score.computed_score)
                    for score in StudentActivityScore.objects.filter(
                        activity_id__in=[activity.id for activity in activities],
                        is_active=True,
                        activity__is_active=True,
                    )
                }
                filtered_rows = base_rows
                if q:
                    lowered_q = q.casefold()
                    filtered_rows = [
                        row for row in base_rows
                        if _monitor_student_matches(row["student"], lowered_q, masked=is_masked)
                    ]

                for row in filtered_rows:
                    summary_values = _build_summary_row_values(row, summary_layout, score_by_activity)
                    period_explain_url = None
                    final_explain_url = None
                    if row["period_grade"] is not None:
                        period_explain_url = reverse(
                            "admin_portal:faculty_gradebook_explanation",
                            kwargs={
                                "offering_id": selected_offering.id,
                                "period_id": selected_period.id,
                                "student_id": row["student"].id,
                                "grade_type": GradeExplanationService.GRADE_TYPE_PERIOD,
                            },
                        )
                        period_explain_url = _url_with_query_params(period_explain_url, explanation_params)
                    if is_final_period_view and final_grade_map.get(row["student"].id) is not None:
                        final_explain_url = reverse(
                            "admin_portal:faculty_gradebook_explanation",
                            kwargs={
                                "offering_id": selected_offering.id,
                                "period_id": selected_period.id,
                                "student_id": row["student"].id,
                                "grade_type": GradeExplanationService.GRADE_TYPE_FINAL,
                            },
                        )
                        final_explain_url = _url_with_query_params(final_explain_url, explanation_params)
                    rows.append(
                        {
                            "student": row["student"],
                            "display_student_no": _mask_student_number(row["student"].student_no) if is_masked else row["student"].student_no,
                            "display_student_name": _mask_student_name(row["student"]) if is_masked else f"{row['student'].last_name}, {row['student'].first_name}",
                            "enrollment_status": row["enrollment_status"],
                            "class_standing_blocks": summary_values["class_standing_blocks"],
                            "exam_values": [] if is_final_period_view else summary_values["exam_values"],
                            "period_grade": row["period_grade"],
                            "period_explain_url": period_explain_url,
                            "final_grade": final_grade_map.get(row["student"].id),
                            "final_explain_url": final_explain_url,
                            "print_grade_status": (
                                "PASSED"
                                if row["period_grade"] is not None
                                and Decimal(row["period_grade"]) >= FacultyGradingService.resolve_passing_threshold(selected_offering)
                                else "FAILED"
                                if row["period_grade"] is not None
                                else ""
                            ),
                        }
                    )

                passing_threshold = FacultyGradingService.resolve_passing_threshold(selected_offering)
                metric_cards = _gradebook_metrics(base_rows, passing_threshold=passing_threshold)
                submit_readiness = GradingGovernanceService.evaluate_submission_readiness(
                    offering=selected_offering,
                    template_period=selected_period,
                )
                table_colspan = (
                    4
                    + sum(block["colspan"] for block in summary_layout["class_standing_blocks"])
                    + len(visible_exam_components)
                    + 1
                    + (1 if is_final_period_view else 0)
                    + 1
                )
                AuditService.log_event(
                    action="READ",
                    portal="ADMIN",
                    entity_type="FacultyGradebookMonitor",
                    entity_id=f"{selected_faculty.id}:{selected_offering.id}:{selected_period.id}",
                    actor=request.user,
                    tenant=selected_offering.tenant,
                    campus=selected_offering.campus,
                    metadata={
                        "faculty_user_id": selected_faculty.id,
                        "offering_id": selected_offering.id,
                        "period_id": selected_period.id,
                        "masked_student_identity": is_masked,
                        "student_identity_visible": can_view_student_identity,
                        "student_identity_visibility_reason": (
                            "gradebook.view_student_identity" if can_view_student_identity else "masked_by_privacy_policy"
                        ),
                    },
                    request=request,
                )

    context = {
        **academic_scope,
        "monitor_scope_query": urlencode(academic_scope["monitor_scope_params"]),
        "faculty_q": faculty_q,
        "faculty_candidates": faculty_candidates,
        "selected_faculty": selected_faculty,
        "selected_faculty_assignments": selected_faculty_assignments,
        "selected_offering": selected_offering,
        "periods": periods,
        "selected_period": selected_period,
        "period_state": period_state,
        "metric_cards": metric_cards,
        "rows": rows,
        "summary_layout": summary_layout,
        "visible_exam_components": visible_exam_components,
        "submit_readiness": submit_readiness,
        "q": q,
        "is_masked": is_masked,
        "can_view_student_identity": can_view_student_identity,
        "is_final_period_view": is_final_period_view,
        "table_colspan": table_colspan,
        "grade_prediction_enabled": FeatureSettingsService.can_user_access_grade_prediction(
            user=request.user,
            tenant_id=getattr(request, "scope", {}).get("tenant_id"),
        ),
    }
    context.update(_scope_context(request))
    return render(request, "admin_portal/academics/faculty_gradebook_monitor.html", context)


@portal_required("ADMIN")
@permission_required("faculty_gradebook_monitor.read")
def faculty_gradebook_explanation_view(request, offering_id: int, period_id: int, student_id: int, grade_type: str):
    academic_scope = _monitor_academic_scope(request)
    assignments = _monitor_assignments(request, academic_scope, permission_code="faculty_gradebook_monitor.read").filter(
        offering_id=offering_id,
        response_status=FacultyAssignment.ResponseStatus.ACCEPTED,
        accepted_at__isnull=False,
    )
    if "faculty_user_id" in request.GET:
        assignments = assignments.filter(faculty_user_id=_safe_int(request.GET["faculty_user_id"]))
    scoped_assignment = assignments.first()
    if not scoped_assignment:
        raise Http404("Grade book row not found in your current scope.")
    offering = scoped_assignment.offering
    try:
        template = FacultyGradingService.resolve_template_for_offering(offering)
    except ValidationError as exc:
        return render(
            request,
            "grading/grade_explanation_detail.html",
            {"restricted_message": "; ".join(exc.messages)},
        )
    period = template.periods.filter(id=period_id, is_active=True).first()
    if period is None:
        raise Http404("Invalid grading period.")
    enrollment = get_object_or_404(
        Enrollment.objects.filter(
            course_offering=offering, is_active=True,
            tenant_id=offering.tenant_id, campus_id=offering.campus_id,
            academic_year_id=offering.academic_year_id, term_id=offering.term_id,
            student__tenant_id=offering.tenant_id,
        ).select_related("student"),
        student_id=student_id,
    )
    is_masked = _monitor_masks_student_identity(request.user, offering)
    normalized_grade_type = (grade_type or "").upper()
    try:
        explanation = GradeExplanationService.build(
            offering=offering,
            student=enrollment.student,
            template_period=period,
            grade_type=normalized_grade_type,
            mask_identity=is_masked,
        )
    except ValidationError as exc:
        return render(
            request,
            "grading/grade_explanation_detail.html",
            {"restricted_message": "; ".join(exc.messages)},
        )
    AuditService.log_event(
        action="READ",
        portal="ADMIN",
        entity_type="GradeExplanation",
        entity_id=f"{offering.id}:{period.id}:{student_id}:{normalized_grade_type}",
        actor=request.user,
        tenant=offering.tenant,
        campus=offering.campus,
        metadata={
            "offering_id": offering.id,
            "period_id": period.id,
            "student_id": student_id,
            "grade_type": normalized_grade_type,
            "student_identity_visible": not is_masked,
            "masked_student_identity": is_masked,
            "student_identity_visibility_reason": (
                "gradebook.view_student_identity" if not is_masked else "masked_by_privacy_policy"
            ),
        },
        request=request,
    )
    return render(request, "grading/grade_explanation_detail.html", {"explanation": explanation})


@portal_required("ADMIN")
@permission_required("grade_prediction_monitor.read")
def grade_prediction_monitor_view(request):
    tenant_id = getattr(request, "scope", {}).get("tenant_id")
    if tenant_id and not FeatureSettingsService.can_user_access_grade_prediction(user=request.user, tenant_id=tenant_id):
        messages.error(request, "Grade prediction is currently disabled for your role.")
        return _redirect_back_or_default(request, "admin_portal:dashboard")

    academic_scope = _monitor_academic_scope(request)
    faculty_ids = AdminScopeService.scoped_faculty_users(request)
    all_faculty = User.objects.filter(id__in=faculty_ids, is_active=True).order_by("last_name", "first_name", "username")

    faculty_q = request.GET.get("faculty_q", "").strip()
    faculty_candidates = all_faculty
    if faculty_q:
        faculty_candidates = faculty_candidates.filter(
            Q(username__icontains=faculty_q)
            | Q(email__icontains=faculty_q)
            | Q(first_name__icontains=faculty_q)
            | Q(last_name__icontains=faculty_q)
        )

    selected_faculty_id = _safe_int(request.GET.get("faculty_user_id"))
    selected_faculty = all_faculty.filter(id=selected_faculty_id).first() if selected_faculty_id else None
    selected_offering = None
    selected_period = None
    periods = []
    prediction_rows = []
    summary = None
    metric_cards = []
    selected_faculty_assignments = FacultyAssignment.objects.none()
    is_masked = True
    q = request.GET.get("q", "").strip()
    force_refresh = request.GET.get("refresh") == "1"

    if selected_faculty and not academic_scope["monitor_academic_error"]:
        selected_faculty_assignments = _monitor_assignments(
            request, academic_scope, permission_code="grade_prediction_monitor.read",
        ).filter(faculty_user_id=selected_faculty.id).order_by(
            "offering__course__code", "offering__section__code", "offering_id",
        )
        selected_offering, selected_period_id = _monitor_offering_selection(
            request, selected_faculty_assignments, allow_fallback=not force_refresh,
        )
        if selected_offering and (not force_refresh or selected_period_id):
            is_masked = _monitor_masks_student_identity(request.user, selected_offering)
            try:
                template = FacultyGradingService.resolve_template_for_offering(selected_offering)
            except ValidationError as exc:
                messages.error(request, str(exc))
                template = None
            if template:
                periods = list(template.periods.filter(is_active=True).order_by("sequence_no", "id"))
                period_map = {period.id: period for period in periods}
                if selected_period_id in period_map:
                    selected_period = period_map[selected_period_id]
                elif periods and not force_refresh:
                    selected_period = periods[0]

            if selected_period:
                prediction_data = PredictionSnapshotService.get_period_predictions(
                    offering=selected_offering,
                    template_period=selected_period,
                    user=request.user,
                    force_refresh=force_refresh,
                )
                PredictionAuditService.log_view(
                    user=request.user,
                    offering=selected_offering,
                    template_period=selected_period,
                    view_mode="CLASS_SUMMARY",
                )
                summary = prediction_data["summary"]
                prediction_rows = prediction_data["rows"]
                if q:
                    lowered_q = q.casefold()
                    prediction_rows = [
                        row for row in prediction_rows
                        if _monitor_student_matches(row.student, lowered_q, masked=is_masked)
                    ]
                for row in prediction_rows:
                    row.display_student_no = _mask_student_number(row.student.student_no) if is_masked else row.student.student_no
                    row.display_student_name = _mask_student_name(row.student) if is_masked else f"{row.student.last_name}, {row.student.first_name}"
                metric_cards = [
                    {"label": "Students", "value": summary.student_count, "meta": "Active students in this monitored class."},
                    {
                        "label": "With Projection",
                        "value": summary.students_with_projection,
                        "meta": f"{summary.avg_coverage_percent}% average coverage",
                    },
                    {"label": "At Risk", "value": summary.at_risk_count, "meta": "Projected below passing threshold."},
                    {
                        "label": "Average Projection",
                        "value": _format_decimal_display(summary.avg_projected_grade),
                        "meta": "Unofficial projected period grade.",
                    },
                    {
                        "label": "Best Case",
                        "value": _format_decimal_display(summary.avg_best_case_grade),
                        "meta": "If remaining items are completed at full score.",
                    },
                    {
                        "label": "Worst Case",
                        "value": _format_decimal_display(summary.avg_worst_case_grade),
                        "meta": "If remaining items get zero raw score.",
                    },
                ]

    refresh_rejected = force_refresh and selected_period is None
    if refresh_rejected:
        selected_offering = None
        if not academic_scope["monitor_academic_error"]:
            academic_scope["monitor_academic_error"] = (
                "This class or grading period is unavailable for refresh. Select the class and period again."
            )

    context = {
        **academic_scope,
        "monitor_scope_query": urlencode(academic_scope["monitor_scope_params"]),
        "faculty_q": faculty_q,
        "faculty_candidates": faculty_candidates,
        "selected_faculty": selected_faculty,
        "selected_faculty_assignments": selected_faculty_assignments,
        "selected_offering": selected_offering,
        "selected_period": selected_period,
        "periods": periods,
        "rows": prediction_rows,
        "summary": summary,
        "metric_cards": metric_cards,
        "is_masked": is_masked,
        "q": q,
        "at_risk_enabled": FeatureSettingsService.is_grade_prediction_at_risk_enabled(tenant_id=tenant_id, default=True),
        "show_best_case": FeatureSettingsService.show_grade_prediction_best_case(tenant_id=tenant_id, default=True),
        "show_worst_case": FeatureSettingsService.show_grade_prediction_worst_case(tenant_id=tenant_id, default=True),
        "show_target_needed": FeatureSettingsService.show_grade_prediction_target_needed(tenant_id=tenant_id, default=True),
    }
    context.update(_scope_context(request))
    return render(request, "admin_portal/academics/grade_prediction_monitor.html", context, status=400 if refresh_rejected else 200)


@portal_required("ADMIN")
@permission_required("faculty_final_clearance.read")
def faculty_final_clearance_view(request):
    current_tenant_id = getattr(request, "scope", {}).get("tenant_id")
    current_campus_id = getattr(request, "scope", {}).get("campus_id")
    if not current_tenant_id or not current_campus_id:
        messages.error(request, "Select the correct tenant and campus scope first.")
        return _redirect_back_or_default(request, "admin_portal:dashboard")

    term_queryset = AdminScopeService.active_scoped_terms(request).order_by("-academic_year__start_date", "sequence_no")
    selected_term = None
    selected_term_id = request.GET.get("term_id") or request.POST.get("term_id")
    if selected_term_id:
        selected_term = term_queryset.filter(id=selected_term_id).first()

    faculty_queryset = (
        User.objects.filter(
            faculty_assignments__is_active=True,
            faculty_assignments__offering__tenant_id=current_tenant_id,
            faculty_assignments__offering__campus_id=current_campus_id,
        )
        .distinct()
        .order_by("last_name", "first_name", "username")
    )
    if selected_term:
        faculty_queryset = faculty_queryset.filter(faculty_assignments__offering__term_id=selected_term.id).distinct()

    selected_faculty = None
    selected_faculty_id = request.GET.get("faculty_user_id") or request.POST.get("faculty_user_id")
    if selected_faculty_id:
        selected_faculty = faculty_queryset.filter(id=selected_faculty_id).first()

    lookup_reference_no = (request.GET.get("lookup_reference_no") or "").strip()
    lookup_verification_code = (request.GET.get("lookup_verification_code") or "").strip().upper()
    lookup_report = None
    lookup_error = ""
    if lookup_reference_no or lookup_verification_code:
        if not lookup_reference_no or not lookup_verification_code:
            lookup_error = "Enter both the Reference No. and Verification Code to verify a printed clearance."
        else:
            lookup_report = (
                FacultyFinalClearanceReport.objects.filter(
                    tenant_id=current_tenant_id,
                    campus_id=current_campus_id,
                    reference_no=lookup_reference_no,
                    verification_code=lookup_verification_code,
                )
                .select_related("faculty_user", "term", "academic_year", "generated_by_user")
                .first()
            )
            if not lookup_report:
                lookup_error = (
                    "No official NCBA faculty final clearance report matched the supplied Reference No. "
                    "and Verification Code for the current campus scope."
                )

    campus = get_object_or_404(AdminScopeService.scoped_campuses(request), id=current_campus_id)
    preview = None
    if selected_term and selected_faculty:
        preview = FacultyFinalClearanceReportService.evaluate_faculty_clearance(
            faculty_user=selected_faculty,
            term=selected_term,
            campus=campus,
        )

    if request.method == "POST":
        if not selected_term or not selected_faculty:
            messages.error(request, "Select a term and faculty member first.")
        else:
            messages.error(
                request,
                "Official Final Clearance generation is available only in the Faculty Portal. Admin may preview and verify reports here.",
            )
        query_string = urlencode(
            {
                key: value
                for key, value in {
                    "term_id": selected_term.id if selected_term else "",
                    "faculty_user_id": selected_faculty.id if selected_faculty else "",
                }.items()
                if value
            }
        )
        target_url = reverse("admin_portal:faculty_final_clearance")
        if query_string:
            target_url = f"{target_url}?{query_string}"
        return redirect(target_url)

    recent_reports = (
        FacultyFinalClearanceReport.objects.filter(
            tenant_id=current_tenant_id,
            campus_id=current_campus_id,
        )
        .select_related("faculty_user", "term", "academic_year", "generated_by_user")
        .order_by("-created_at")[:10]
    )

    context = {
        "title": "Faculty Final Clearance",
        "term_options": term_queryset,
        "faculty_options": faculty_queryset,
        "selected_term": selected_term,
        "selected_faculty": selected_faculty,
        "preview": preview,
        "lookup_reference_no": lookup_reference_no,
        "lookup_verification_code": lookup_verification_code,
        "lookup_report": lookup_report,
        "lookup_error": lookup_error,
        "recent_reports": recent_reports,
    }
    context.update(_scope_context(request))
    return render(request, "admin_portal/academics/faculty_final_clearance.html", context)


@portal_required("ADMIN")
@permission_required("faculty_final_clearance.read")
def faculty_final_clearance_verify_view(request, report_id: int):
    report_obj = get_object_or_404(
        FacultyFinalClearanceReport.objects.select_related(
            "tenant", "campus", "academic_year", "term", "faculty_user", "generated_by_user"
        ),
        id=report_id,
    )
    scope = getattr(request, "scope", {})
    if report_obj.tenant_id not in set(scope.get("tenant_ids", [])) or report_obj.campus_id not in set(scope.get("campus_ids", [])):
        raise PermissionDenied("You do not have access to this clearance report.")

    context = {
        "title": "Faculty Final Clearance Verification",
        "report_obj": report_obj,
        "rows": (report_obj.snapshot_json or {}).get("rows", []),
    }
    context.update(_scope_context(request))
    return render(request, "admin_portal/academics/faculty_final_clearance_verify.html", context)


@portal_required("ADMIN")
@permission_required("faculty_assignments.read")
def faculty_assignment_dashboard_view(request):
    FacultyAssignmentWorkflowService.expire_overdue_assignments()

    scope = getattr(request, "scope", {})
    active_year, active_term = academic_scope(request)
    selected_campus_id = _safe_int(request.GET.get("campus_id"))
    selected_department_id = _safe_int(request.GET.get("department_id"))
    faculty_q = (request.GET.get("faculty_q") or "").strip()

    campuses = authorized_dashboard_campuses(request, {"admin_portal.access", "faculty_assignments.read"})
    campus_options = [campus for campus in campuses if campus["id"] == scope.get("campus_id")]
    assignment_queryset = FacultyAssignment.objects.none()
    if active_year and active_term and campus_options:
        assignment_queryset = _faculty_assignments_with_valid_offering_department(request).filter(
            is_active=True,
            offering__tenant_id=scope["tenant_id"], offering__campus_id=campus_options[0]["id"],
            offering__academic_year_id=active_year.pk, offering__term_id=active_term.pk,
        ).exclude(offering__status=CourseOffering.Status.ARCHIVED)
    department_options = Department.objects.filter(
        pk__in=assignment_queryset.order_by().values("offering__department_id"),
    ).select_related("campus").order_by("campus__code", "name")

    assignment_rows = []
    lowered_faculty_q = faculty_q.lower()
    selected_department_ids = []
    if department_options.filter(pk=selected_department_id).exists():
        selected_department_ids = AdminScopeService.expand_department_filter_ids(
            selected_department_id,
            tenant_id=scope.get("tenant_id"),
            campus_id=scope.get("campus_id"),
        )
    for assignment in assignment_queryset:
        scope_snapshot = _faculty_assignment_scope_snapshot(assignment, by_offering=True)
        if request.GET.get("campus_id") and scope_snapshot["campus_id"] != selected_campus_id:
            continue
        if request.GET.get("department_id") and not selected_department_id:
            continue
        if selected_department_id and scope_snapshot["department_id"] not in selected_department_ids:
            continue
        if faculty_q:
            faculty_haystack = " ".join(
                [
                    scope_snapshot["faculty_label"],
                    assignment.faculty_user.username or "",
                    assignment.faculty_user.email or "",
                ]
            ).lower()
            if lowered_faculty_q not in faculty_haystack:
                continue
        assignment.scope_snapshot = scope_snapshot
        assignment_rows.append(assignment)

    now = timezone.now()
    due_soon_cutoff = now + timedelta(days=1)
    faculty_ids = {assignment.faculty_user_id for assignment in assignment_rows}
    overall_counts = {
        "assigned_count": 0,
        "accepted_count": 0,
        "pending_acceptance_count": 0,
        "clarification_count": 0,
        "declined_count": 0,
        "expired_count": 0,
        "due_soon_count": 0,
    }

    def _apply_bucket_counts(bucket, assignment):
        bucket["assigned_count"] += 1
        status = assignment.response_status
        if status == FacultyAssignment.ResponseStatus.ACCEPTED:
            bucket["accepted_count"] += 1
        elif status == FacultyAssignment.ResponseStatus.PENDING:
            bucket["pending_acceptance_count"] += 1
            if assignment.response_due_at and now < assignment.response_due_at <= due_soon_cutoff:
                bucket["due_soon_count"] += 1
        elif status == FacultyAssignment.ResponseStatus.CLARIFICATION_REQUESTED:
            bucket["clarification_count"] += 1
        elif status == FacultyAssignment.ResponseStatus.DECLINED:
            bucket["declined_count"] += 1
        elif status == FacultyAssignment.ResponseStatus.EXPIRED:
            bucket["expired_count"] += 1

    campus_buckets = {}
    department_buckets = {}
    faculty_buckets = {}
    for assignment in assignment_rows:
        _apply_bucket_counts(overall_counts, assignment)
        scope_snapshot = assignment.scope_snapshot
        campus_key = scope_snapshot["campus_id"] or f"campus:{scope_snapshot['campus_label']}"
        department_key = (
            scope_snapshot["campus_id"],
            scope_snapshot["department_id"] or f"department:{scope_snapshot['department_label']}",
        )
        faculty_key = (assignment.faculty_user_id, *department_key)

        campus_bucket = campus_buckets.setdefault(
            campus_key,
            {
                "campus_label": scope_snapshot["campus_label"],
                "faculty_ids": set(),
                "assigned_count": 0,
                "accepted_count": 0,
                "pending_acceptance_count": 0,
                "clarification_count": 0,
                "declined_count": 0,
                "expired_count": 0,
                "due_soon_count": 0,
            },
        )
        campus_bucket["faculty_ids"].add(assignment.faculty_user_id)
        _apply_bucket_counts(campus_bucket, assignment)

        department_bucket = department_buckets.setdefault(
            department_key,
            {
                "campus_label": scope_snapshot["campus_label"],
                "department_label": scope_snapshot["department_label"],
                "faculty_ids": set(),
                "assigned_count": 0,
                "accepted_count": 0,
                "pending_acceptance_count": 0,
                "clarification_count": 0,
                "declined_count": 0,
                "expired_count": 0,
                "due_soon_count": 0,
            },
        )
        department_bucket["faculty_ids"].add(assignment.faculty_user_id)
        _apply_bucket_counts(department_bucket, assignment)

        faculty_bucket = faculty_buckets.setdefault(
            faculty_key,
            {
                "faculty_user_id": assignment.faculty_user_id,
                "faculty_label": scope_snapshot["faculty_label"],
                "detail_url": _url_with_query_params(reverse("admin_portal:faculty_assignment_list"), {
                    "faculty_user_id": assignment.faculty_user_id,
                    "campus_id": scope_snapshot["campus_id"],
                    "department_id": scope_snapshot["department_id"],
                    "academic_year_id": active_year.pk,
                    "term_id": active_term.pk,
                }),
                "campus_label": scope_snapshot["campus_label"],
                "department_label": scope_snapshot["department_label"],
                "assigned_count": 0,
                "accepted_count": 0,
                "pending_acceptance_count": 0,
                "clarification_count": 0,
                "declined_count": 0,
                "expired_count": 0,
                "due_soon_count": 0,
            },
        )
        _apply_bucket_counts(faculty_bucket, assignment)

    def _decorate_rows(rows):
        decorated = []
        for row in rows:
            assigned = row["assigned_count"]
            row["acceptance_rate"] = round((row["accepted_count"] / assigned) * 100, 1) if assigned else None
            if "faculty_ids" in row:
                row["faculty_count"] = len(row["faculty_ids"])
            decorated.append(row)
        return decorated

    campus_rows = sorted(
        _decorate_rows(list(campus_buckets.values())),
        key=lambda item: (item["campus_label"], -item["assigned_count"]),
    )
    department_rows = sorted(
        _decorate_rows(list(department_buckets.values())),
        key=lambda item: (item["campus_label"], item["department_label"], -item["assigned_count"]),
    )
    faculty_rows = sorted(
        _decorate_rows(list(faculty_buckets.values())),
        key=lambda item: (-item["pending_acceptance_count"], -item["expired_count"], item["faculty_label"]),
    )

    metric_cards = [
        {
            "label": "Faculty In Scope",
            "value": len(faculty_ids),
            "meta": "Faculty members with at least one assignment in the current filter.",
        },
        {
            "label": "Assigned Loads",
            "value": overall_counts["assigned_count"],
            "meta": "Total active faculty assignments in scope.",
        },
        {
            "label": "Accepted",
            "value": overall_counts["accepted_count"],
            "meta": (
                f"{overall_counts['accepted_count'] / overall_counts['assigned_count']:.1%} accepted or administratively confirmed."
                if overall_counts["assigned_count"] else "No qualifying assignments."
            ),
        },
        {
            "label": "Pending Acceptance",
            "value": overall_counts["pending_acceptance_count"],
            "meta": "Loads still waiting for faculty response.",
        },
        {
            "label": "Due Within 24 Hours",
            "value": overall_counts["due_soon_count"],
            "meta": "Pending assignments that need immediate follow-up.",
        },
        {
            "label": "Expired",
            "value": overall_counts["expired_count"],
            "meta": "Loads that now require admin renewal.",
        },
    ]

    context = {
        "title": "Faculty Assignment Dashboard",
        "selected_campus_id": selected_campus_id,
        "selected_department_id": selected_department_id,
        "faculty_q": faculty_q,
        "campus_options": campus_options,
        "department_options": department_options,
        "metric_cards": metric_cards,
        "campus_rows": campus_rows,
        "department_rows": department_rows,
        "faculty_rows": faculty_rows,
        "overall_counts": overall_counts,
        "active_year": active_year,
        "active_term": active_term,
    }
    context.update(_scope_context(request))
    return render(request, "admin_portal/academics/faculty_assignment_dashboard.html", context)


@portal_required("ADMIN")
@permission_required("faculty_assignments.update")
def faculty_assignment_renew_window_view(request, assignment_id: int):
    if request.method != "POST":
        return HttpResponseForbidden("Invalid request method.")

    row = get_object_or_404(AdminScopeService.scoped_faculty_assignments(request), id=assignment_id, is_active=True)
    redirect_params = {}
    faculty_user_id = _safe_int(request.POST.get("faculty_user_id"))
    faculty_q = (request.POST.get("faculty_q") or "").strip()
    offering_q = (request.POST.get("offering_q") or "").strip()
    selected_section_id = _safe_int(request.POST.get("section_id"))
    if faculty_user_id:
        redirect_params["faculty_user_id"] = faculty_user_id
    if faculty_q:
        redirect_params["faculty_q"] = faculty_q
    if offering_q:
        redirect_params["offering_q"] = offering_q
    if selected_section_id:
        redirect_params["section_id"] = selected_section_id

    if row.response_status != FacultyAssignment.ResponseStatus.EXPIRED:
        messages.error(request, "Only expired faculty assignments can be renewed from this action.")
        return redirect(f"{reverse('admin_portal:faculty_assignment_list')}?{urlencode(redirect_params)}")

    before = model_before_after(row)
    FacultyAssignmentWorkflowService.reset_response_window(row, note=row.assignment_note)
    row.save(
        update_fields=[
            "assignment_note",
            "accepted_at",
            "accepted_by",
            "response_status",
            "faculty_response_note",
            "responded_at",
            "response_due_at",
            "last_reminded_at",
            "reminder_count",
            "updated_at",
        ]
    )
    AuditService.log_event(
        action="UPDATE",
        portal="ADMIN",
        entity_type="FacultyAssignment",
        entity_id=row.id,
        actor=request.user,
        before_data=before,
        after_data=model_before_after(row),
        metadata={"event": "renew_response_window"},
        request=request,
    )
    messages.success(
        request,
        f"Response window renewed for {row.offering.course.code} / {row.offering.section.code}.",
    )
    return redirect(f"{reverse('admin_portal:faculty_assignment_list')}?{urlencode(redirect_params)}")


@portal_required("ADMIN")
@permission_required("faculty_assignments.create")
@transaction.atomic
def faculty_assignment_assign_view(request):
    if request.method != "POST":
        return HttpResponseForbidden("Invalid request method.")

    faculty_user_id = _safe_int(request.POST.get("faculty_user_id"))
    selected_ids = []
    for raw in request.POST.getlist("offering_ids"):
        val = _safe_int(raw)
        if val:
            selected_ids.append(val)
    # Backward compatibility with older single-select post.
    single_offering_id = _safe_int(request.POST.get("offering_id"))
    if single_offering_id:
        selected_ids.append(single_offering_id)
    selected_ids = sorted(set(selected_ids))
    faculty_q = (request.POST.get("faculty_q") or "").strip()
    offering_q = (request.POST.get("offering_q") or "").strip()
    selected_section_id = _safe_int(request.POST.get("section_id"))
    assignment_note = (request.POST.get("assignment_note") or "").strip()
    try:
        attendance_effective_at = parse_datetime((request.POST.get("attendance_effective_at") or "").strip())
    except ValueError:
        attendance_effective_at = None
    if attendance_effective_at and timezone.is_naive(attendance_effective_at):
        attendance_effective_at = timezone.make_aware(attendance_effective_at)

    redirect_params = {"assign": "1"}
    if faculty_user_id:
        redirect_params["faculty_user_id"] = faculty_user_id
    if faculty_q:
        redirect_params["faculty_q"] = faculty_q
    if offering_q:
        redirect_params["offering_q"] = offering_q
    if selected_section_id:
        redirect_params["section_id"] = selected_section_id
    if assignment_note:
        redirect_params["assignment_note"] = assignment_note

    if not faculty_user_id or not selected_ids:
        messages.error(request, "Select faculty and at least one course offering before assigning.")
        return redirect(f"{reverse('admin_portal:faculty_assignment_list')}?{urlencode(redirect_params)}")

    faculty_ids = AdminScopeService.scoped_faculty_users(request)
    faculty_user = get_object_or_404(
        User.objects.filter(id__in=faculty_ids, is_active=True),
        id=faculty_user_id,
    )
    offerings_map = {
        row.id: row
        for row in _filter_to_admin_active_academic_scope(
            request,
            AdminScopeService.scoped_course_offerings(request),
        )
        .filter(is_active=True, id__in=selected_ids)
        .select_related("course", "section", "term")
    }

    created_count = 0
    reactivated_count = 0
    skipped_count = 0

    from apps.faculty_attendance.college_sync import validate_boundary
    for offering in offerings_map.values():
        if FeatureSettingsService.is_faculty_attendance_enabled(tenant_id=offering.tenant_id):
            try:
                validate_boundary(offering, attendance_effective_at)
            except ValidationError as exc:
                messages.error(request, "; ".join(exc.messages))
                return redirect(f"{reverse('admin_portal:faculty_assignment_list')}?{urlencode(redirect_params)}")

    for offering_id in selected_ids:
        offering = offerings_map.get(offering_id)
        if not offering:
            skipped_count += 1
            continue

        # Workflow rule: only assign offerings that are not yet assigned (active) to any faculty.
        if FacultyAssignment.objects.filter(offering=offering, is_active=True).exists():
            skipped_count += 1
            continue

        existing = FacultyAssignment.objects.filter(offering=offering, faculty_user=faculty_user).first()
        if existing and not existing.is_active:
            before = model_before_after(existing)
            existing.is_active = True
            existing.is_primary = FeatureSettingsService.is_faculty_assignment_primary_default_enabled(
                tenant_id=offering.tenant_id,
                default=True,
            )
            FacultyAssignmentWorkflowService.reset_response_window(existing, note=assignment_note or None)
            existing.save(
                update_fields=[
                    "is_active",
                    "is_primary",
                    "assignment_note",
                    "accepted_at",
                    "accepted_by",
                    "response_status",
                    "faculty_response_note",
                    "responded_at",
                    "response_due_at",
                    "last_reminded_at",
                    "reminder_count",
                    "updated_at",
                ]
            )
            AuditService.log_event(
                action="UPDATE",
                portal="ADMIN",
                entity_type="FacultyAssignment",
                entity_id=existing.id,
                actor=request.user,
                before_data=before,
                after_data=model_before_after(existing),
                request=request,
            )
            record_attendance_assignment_event(
                actor=request.user,
                assignment=existing,
                event_type="ASSIGNMENT_REACTIVATED",
                reason=assignment_note,
                effective_at=attendance_effective_at,
                academic_permission="faculty_assignments.create",
            )
            reactivated_count += 1
            continue

        if existing and existing.is_active:
            skipped_count += 1
            continue

        created = FacultyAssignment.objects.create(
            tenant_id=offering.tenant_id,
            campus_id=offering.campus_id,
            offering=offering,
            faculty_user=faculty_user,
            is_primary=FeatureSettingsService.is_faculty_assignment_primary_default_enabled(
                tenant_id=offering.tenant_id,
                default=True,
            ),
            is_active=True,
        )
        FacultyAssignmentWorkflowService.reset_response_window(created, note=assignment_note or None)
        created.save(
            update_fields=[
                "assignment_note",
                "accepted_at",
                "accepted_by",
                "response_status",
                "faculty_response_note",
                "responded_at",
                "response_due_at",
                "last_reminded_at",
                "reminder_count",
                "updated_at",
            ]
        )
        AuditService.log_event(
            action="CREATE",
            portal="ADMIN",
            entity_type="FacultyAssignment",
            entity_id=created.id,
            actor=request.user,
            after_data=model_before_after(created),
            request=request,
        )
        record_attendance_assignment_event(
            actor=request.user,
            assignment=created,
            event_type="ASSIGNMENT_CREATED",
            reason=assignment_note,
            effective_at=attendance_effective_at,
            academic_permission="faculty_assignments.create",
        )
        created_count += 1

    if created_count or reactivated_count:
        messages.success(
            request,
            f"Assignments completed. Created: {created_count}, Reactivated: {reactivated_count}, Skipped: {skipped_count}.",
        )
    else:
        messages.warning(request, "No offerings were assigned. They may already be assigned or out of scope.")

    return redirect(f"{reverse('admin_portal:faculty_assignment_list')}?{urlencode(redirect_params)}")


@portal_required("ADMIN")
@permission_required("faculty_assignments.update")
def faculty_assignment_unassign_view(request):
    if request.method != "POST":
        return HttpResponseForbidden("Invalid request method.")

    faculty_user_id = _safe_int(request.POST.get("faculty_user_id"))
    selected_ids = []
    for raw in request.POST.getlist("assignment_ids"):
        val = _safe_int(raw)
        if val:
            selected_ids.append(val)
    selected_ids = sorted(set(selected_ids))

    faculty_q = (request.POST.get("faculty_q") or "").strip()
    offering_q = (request.POST.get("offering_q") or "").strip()
    selected_section_id = _safe_int(request.POST.get("section_id"))

    redirect_params = {"assign": "1"}
    if faculty_user_id:
        redirect_params["faculty_user_id"] = faculty_user_id
    if faculty_q:
        redirect_params["faculty_q"] = faculty_q
    if offering_q:
        redirect_params["offering_q"] = offering_q
    if selected_section_id:
        redirect_params["section_id"] = selected_section_id

    if not faculty_user_id or not selected_ids:
        messages.error(request, "Select assigned offerings to unassign.")
        return redirect(f"{reverse('admin_portal:faculty_assignment_list')}?{urlencode(redirect_params)}")

    attendance_effective_at = None
    raw_attendance_effective_at = (request.POST.get("attendance_effective_at") or "").strip()
    if raw_attendance_effective_at:
        try:
            attendance_effective_at = parse_datetime(raw_attendance_effective_at)
        except ValueError:
            attendance_effective_at = None
        if attendance_effective_at is None:
            messages.error(request, "Attendance coverage effective date/time is invalid; no assignment was changed.")
            return redirect(f"{reverse('admin_portal:faculty_assignment_list')}?{urlencode(redirect_params)}")
        if timezone.is_naive(attendance_effective_at):
            attendance_effective_at = timezone.make_aware(
                attendance_effective_at,
                timezone.get_current_timezone(),
            )

    assignments = (
        AdminScopeService.scoped_faculty_assignments(request)
        .filter(id__in=selected_ids, faculty_user_id=faculty_user_id, is_active=True)
        .select_related("offering", "faculty_user")
    )

    unassigned_count = 0
    from apps.faculty_attendance.college_sync import validate_boundary
    for assignment in assignments:
        if FeatureSettingsService.is_faculty_attendance_enabled(tenant_id=assignment.offering.tenant_id):
            try:
                validate_boundary(assignment.offering, attendance_effective_at)
            except ValidationError as exc:
                messages.error(request, "; ".join(exc.messages))
                return redirect(f"{reverse('admin_portal:faculty_assignment_list')}?{urlencode(redirect_params)}")
    with transaction.atomic():
        for assignment in assignments.select_for_update():
            before = model_before_after(assignment)
            assignment.is_active = False
            assignment.is_primary = False
            assignment.save(update_fields=["is_active", "is_primary", "updated_at"])
            AuditService.log_event(
                action="UPDATE",
                portal="ADMIN",
                entity_type="FacultyAssignment",
                entity_id=assignment.id,
                actor=request.user,
                before_data=before,
                after_data=model_before_after(assignment),
                request=request,
            )
            record_attendance_assignment_event(
                actor=request.user,
                assignment=assignment,
                event_type="UNASSIGNMENT",
                reason="Faculty unassigned; attendance coverage requires an explicit effective boundary.",
                source_reference=f"assignment:{assignment.pk}:unassign:{assignment.updated_at.isoformat()}",
                prior_faculty=assignment.faculty_user,
                effective_at=attendance_effective_at,
                apply_when_authorized=True,
                clear_coverage=True,
                academic_permission="faculty_assignments.update",
            )
            unassigned_count += 1

    if unassigned_count:
        messages.success(request, f"Unassigned {unassigned_count} offering(s).")
    else:
        messages.warning(request, "No offerings were unassigned. They may already be inactive or out of scope.")

    return redirect(f"{reverse('admin_portal:faculty_assignment_list')}?{urlencode(redirect_params)}")


@portal_required("ADMIN")
@permission_required("faculty_replacement.view")
def faculty_assignment_replace_view(request):
    if request.method not in {"GET", "POST"}:
        return HttpResponseForbidden("Invalid request method.")

    selected_ids = []
    source = request.POST if request.method == "POST" else request.GET
    for raw in source.getlist("assignment_ids"):
        val = _safe_int(raw)
        if val:
            selected_ids.append(val)
    selected_ids = sorted(set(selected_ids))

    if not selected_ids:
        messages.error(request, "Select assigned offering(s) before opening Replace Faculty.")
        return redirect("admin_portal:faculty_assignment_list")

    assignment_queryset = (
        AdminScopeService.scoped_faculty_assignments(request)
        .filter(id__in=selected_ids, is_active=True)
        .select_related("faculty_user", "offering", "offering__course", "offering__section", "offering__term")
        .order_by("offering__course__code", "offering__section__code")
    )
    assignments = list(assignment_queryset)
    if len(assignments) != len(selected_ids):
        raise Http404("One or more selected assignments are not available in your scope.")

    faculty_queryset = User.objects.filter(id__in=AdminScopeService.scoped_faculty_users(request), is_active=True).order_by(
        "last_name", "first_name", "username"
    )
    can_process = PermissionService.has_permission(
        request.user,
        "faculty_replacement.process",
        tenant_id=getattr(request, "scope", {}).get("tenant_id"),
        campus_id=getattr(request, "scope", {}).get("campus_id"),
    )

    form_data = request.POST if request.method == "POST" and "replacement_faculty" in request.POST else None
    form = FacultyAssignmentReplacementForm(
        form_data,
        assignment_queryset=assignment_queryset,
        faculty_queryset=faculty_queryset,
        initial={"assignment_ids": [str(row.id) for row in assignments]},
    )
    _style_form(form)
    impact_rows = [
        {
            "assignment": assignment,
            "impact": FacultyAssignmentSafetyService.get_assignment_impact_summary(assignment),
        }
        for assignment in assignments
    ]
    has_academic_records = any(any(row["impact"].values()) for row in impact_rows)
    recent_logs = (
        FacultyAssignmentReplacementLog.objects.filter(old_assignment_id__in=selected_ids)
        .select_related("source_faculty", "replacement_faculty", "offering", "offering__course", "offering__section")
        .order_by("-processed_at")[:10]
    )

    if request.method == "POST" and "replacement_faculty" in request.POST and form.is_valid():
        if not can_process:
            raise PermissionDenied("You do not have permission to process faculty replacement.")
        action = request.POST.get("replacement_action")
        if action == "confirm":
            if request.POST.get("confirm_impact") != "on":
                form.add_error(None, "Please confirm that you reviewed the impact warning before processing.")
            else:
                logs = FacultyAssignmentSafetyService.process_replacement(
                    assignments=assignments,
                    replacement_faculty=form.cleaned_data["replacement_faculty"],
                    replacement_type=form.cleaned_data["replacement_type"],
                    reason_category=form.cleaned_data["reason_category"],
                    remarks=form.cleaned_data["remarks"],
                    processed_by_user=request.user,
                    request=request,
                    attendance_effective_at=form.cleaned_data.get("attendance_effective_at"),
                )
                messages.success(
                    request,
                    f"Faculty replacement processed for {len(logs)} offering(s). Batch reference: {logs[0].batch_reference}.",
                )
                first_faculty_id = assignments[0].faculty_user_id
                return redirect(f"{reverse('admin_portal:faculty_assignment_list')}?faculty_user_id={first_faculty_id}")
        elif action == "preview":
            messages.info(request, "Impact analysis refreshed. Review the warning and confirm when ready.")

    context = {
        "form": form,
        "assignments": assignments,
        "impact_rows": impact_rows,
        "has_academic_records": has_academic_records,
        "can_process": can_process,
        "recent_logs": recent_logs,
    }
    context.update(_scope_context(request))
    return render(request, "admin_portal/academics/faculty_assignment_replace.html", context)


@portal_required("ADMIN")
@permission_required("faculty_assignments.update")
def faculty_assignment_toggle_primary_view(request):
    if request.method != "POST":
        return HttpResponseForbidden("Invalid request method.")

    assignment_id = _safe_int(request.POST.get("assignment_id"))
    faculty_user_id = _safe_int(request.POST.get("faculty_user_id"))
    faculty_q = (request.POST.get("faculty_q") or "").strip()
    offering_q = (request.POST.get("offering_q") or "").strip()
    selected_section_id = _safe_int(request.POST.get("section_id"))

    redirect_params = {"assign": "1"}
    if faculty_user_id:
        redirect_params["faculty_user_id"] = faculty_user_id
    if faculty_q:
        redirect_params["faculty_q"] = faculty_q
    if offering_q:
        redirect_params["offering_q"] = offering_q
    if selected_section_id:
        redirect_params["section_id"] = selected_section_id

    if not assignment_id:
        messages.error(request, "Invalid assignment selection.")
        return redirect(f"{reverse('admin_portal:faculty_assignment_list')}?{urlencode(redirect_params)}")

    assignment = get_object_or_404(
        AdminScopeService.scoped_faculty_assignments(request).filter(is_active=True),
        id=assignment_id,
    )

    if faculty_user_id and assignment.faculty_user_id != faculty_user_id:
        messages.error(request, "Selected assignment does not match the selected faculty.")
        return redirect(f"{reverse('admin_portal:faculty_assignment_list')}?{urlencode(redirect_params)}")

    new_primary = not assignment.is_primary

    if new_primary:
        other_primary_assignments = (
            AdminScopeService.scoped_faculty_assignments(request)
            .filter(offering_id=assignment.offering_id, is_active=True, is_primary=True)
            .exclude(id=assignment.id)
        )
        for other in other_primary_assignments:
            other_before = model_before_after(other)
            other.is_primary = False
            other.save(update_fields=["is_primary", "updated_at"])
            AuditService.log_event(
                action="UPDATE",
                portal="ADMIN",
                entity_type="FacultyAssignment",
                entity_id=other.id,
                actor=request.user,
                before_data=other_before,
                after_data=model_before_after(other),
                request=request,
            )

    before = model_before_after(assignment)
    assignment.is_primary = new_primary
    assignment.save(update_fields=["is_primary", "updated_at"])
    AuditService.log_event(
        action="UPDATE",
        portal="ADMIN",
        entity_type="FacultyAssignment",
        entity_id=assignment.id,
        actor=request.user,
        before_data=before,
        after_data=model_before_after(assignment),
        request=request,
    )
    messages.success(
        request,
        "Primary faculty set for selected offering." if new_primary else "Primary faculty removed for selected offering.",
    )
    return redirect(f"{reverse('admin_portal:faculty_assignment_list')}?{urlencode(redirect_params)}")


@portal_required("ADMIN")
@permission_required("faculty_assignments.create")
@transaction.atomic
def faculty_assignment_create_view(request):
    faculty_ids = AdminScopeService.scoped_faculty_users(request)
    faculty_queryset = User.objects.filter(id__in=faculty_ids).order_by("username")
    default_primary_enabled = FeatureSettingsService.is_faculty_assignment_primary_default_enabled(
        tenant_id=getattr(request, "scope", {}).get("tenant_id"),
        default=True,
    )
    form = FacultyAssignmentForm(
        request.POST or None,
        offering_queryset=AdminScopeService.scoped_course_offerings(request),
        faculty_queryset=faculty_queryset,
        initial={"is_primary": default_primary_enabled} if request.method != "POST" else None,
    )
    _style_form(form)
    if request.method == "POST" and form.is_valid():
        row = form.save(commit=False)
        row.tenant_id = row.offering.tenant_id
        row.campus_id = row.offering.campus_id
        FacultyAssignmentWorkflowService.reset_response_window(row, note=row.assignment_note)
        row.save()
        AuditService.log_event(
            action="CREATE",
            portal="ADMIN",
            entity_type="FacultyAssignment",
            entity_id=row.id,
            actor=request.user,
            after_data=model_before_after(row),
            request=request,
        )
        record_attendance_assignment_event(
            actor=request.user,
            assignment=row,
            event_type="ASSIGNMENT_CREATED",
            reason=row.assignment_note or "",
            effective_at=form.cleaned_data.get("attendance_effective_at"),
            academic_permission="faculty_assignments.create",
        )
        messages.success(request, "Faculty assignment created.")
        return _redirect_back_or_default(request, "admin_portal:faculty_assignment_list")
    context = {"form": form, "title": "Create Faculty Assignment"}
    context.update(_scope_context(request))
    return render(request, "admin_portal/shared/form_page.html", context)


@portal_required("ADMIN")
@permission_required("faculty_assignments.update")
@transaction.atomic
def faculty_assignment_update_view(request, assignment_id: int):
    row = get_object_or_404(AdminScopeService.scoped_faculty_assignments(request), id=assignment_id)
    before = model_before_after(row)
    faculty_ids = AdminScopeService.scoped_faculty_users(request)
    faculty_queryset = User.objects.filter(id__in=faculty_ids).order_by("username")
    form = FacultyAssignmentForm(
        request.POST or None,
        instance=row,
        offering_queryset=AdminScopeService.scoped_course_offerings(request),
        faculty_queryset=faculty_queryset,
    )
    _style_form(form)
    if request.method == "POST" and form.is_valid():
        row = form.save(commit=False)
        row.tenant_id = row.offering.tenant_id
        row.campus_id = row.offering.campus_id
        should_reset_window = (
            before.get("offering") != row.offering_id
            or before.get("faculty_user") != row.faculty_user_id
            or (
                before.get("assignment_note") != row.assignment_note
                and row.response_status in {
                    FacultyAssignment.ResponseStatus.CLARIFICATION_REQUESTED,
                    FacultyAssignment.ResponseStatus.DECLINED,
                    FacultyAssignment.ResponseStatus.EXPIRED,
                }
            )
        )
        if should_reset_window:
            FacultyAssignmentWorkflowService.reset_response_window(row, note=row.assignment_note)
        row.save()
        AuditService.log_event(
            action="UPDATE",
            portal="ADMIN",
            entity_type="FacultyAssignment",
            entity_id=row.id,
            actor=request.user,
            before_data=before,
            after_data=model_before_after(row),
            request=request,
        )
        if (
            before.get("offering") != row.offering_id
            or before.get("faculty_user") != row.faculty_user_id
            or before.get("is_active") != row.is_active
            or form.cleaned_data.get("attendance_effective_at") is not None
        ):
            if row.is_active and not before.get("is_active"):
                event_type = "ASSIGNMENT_REACTIVATED"
            elif not row.is_active and before.get("is_active"):
                event_type = "UNASSIGNMENT"
            else:
                event_type = "DIRECT_UPDATE"
            record_attendance_assignment_event(
                actor=request.user,
                assignment=row,
                event_type=event_type,
                reason="Faculty assignment changed; attendance coverage requires explicit reconciliation.",
                source_reference=f"assignment:{row.pk}:direct-update:{row.updated_at.isoformat()}",
                clear_coverage=not row.is_active,
                effective_at=form.cleaned_data.get("attendance_effective_at"),
                academic_permission="faculty_assignments.update",
            )
        messages.success(request, "Faculty assignment updated.")
        return _redirect_back_or_default(request, "admin_portal:faculty_assignment_list")
    context = {"form": form, "title": f"Edit Faculty Assignment #{row.id}"}
    context.update(_scope_context(request))
    return render(request, "admin_portal/shared/form_page.html", context)


@portal_required("ADMIN")
@permission_required("students.read")
def student_list_view(request):
    queryset = AdminScopeService.scoped_students(request)
    if request.GET.get("campus_id"):
        queryset = queryset.filter(campus_id=request.GET.get("campus_id"))
    if request.GET.get("program_id"):
        queryset = queryset.filter(program_id=request.GET.get("program_id"))
    q = request.GET.get("q", "").strip()
    if q:
        queryset = queryset.filter(
            Q(student_no__icontains=q)
            | Q(last_name__icontains=q)
            | Q(first_name__icontains=q)
        )
    context = {"q": q}
    context.update(_active_inactive_pages(request, queryset))
    _with_inactive_record_metadata(request, context, model_key="student")
    context.update(_scope_context(request))
    context["programs"] = AdminScopeService.active_scoped_programs(request)
    return render(request, "admin_portal/students/student_list.html", context)


def _student_enrollment_query_score_label(score):
    activity = score.activity
    label_parts = []
    if activity.template_component:
        label_parts.append(activity.template_component.name)
    if activity.template_subcomponent:
        label_parts.append(activity.template_subcomponent.name)
    if activity.template_detail:
        label_parts.append(activity.template_detail.name)
    label_parts.append(activity.title)
    return " / ".join(str(part) for part in label_parts if part)


def _build_student_enrollment_query_rows(student, academic_year_id, term_id, request):
    tenant_ids = AdminScopeService.active_scoped_tenants(request).values_list("id", flat=True)
    campus_ids = AdminScopeService.active_scoped_campuses(request).values_list("id", flat=True)
    enrollments = (
        Enrollment.objects.filter(
            student=student,
            academic_year_id=academic_year_id,
            term_id=term_id,
            tenant_id__in=tenant_ids,
            campus_id__in=campus_ids,
        )
        .select_related(
            "tenant",
            "campus",
            "academic_year",
            "term",
            "student",
            "course_offering",
            "course_offering__course",
            "course_offering__section",
            "course_offering__campus",
            "course_offering__academic_year",
            "course_offering__term",
        )
        .order_by("course_offering__course__code", "course_offering__section__code")
    )
    enrollment_rows = list(enrollments)
    offering_ids = [row.course_offering_id for row in enrollment_rows]
    if not offering_ids:
        return []

    period_grades_by_offering = defaultdict(list)
    for grade in (
        StudentPeriodGrade.objects.filter(student=student, offering_id__in=offering_ids)
        .select_related("template_period", "computed_by_user")
        .order_by("template_period__sequence_no", "template_period__name")
    ):
        period_grades_by_offering[grade.offering_id].append(grade)

    submissions_by_offering_period = {
        (submission.offering_id, submission.template_period_id): submission
        for submission in GradeSubmission.objects.filter(offering_id__in=offering_ids).select_related(
            "template_period", "submitted_by_user", "reopened_by_user"
        )
    }

    final_grades_by_offering = {
        final.offering_id: final
        for final in StudentFinalGrade.objects.filter(student=student, offering_id__in=offering_ids).select_related(
            "computed_by_user"
        )
    }

    scores_by_offering_period = defaultdict(list)
    for score in (
        StudentActivityScore.objects.filter(student=student, activity__offering_id__in=offering_ids, is_active=True)
        .select_related(
            "activity",
            "activity__template_period",
            "activity__template_component",
            "activity__template_subcomponent",
            "activity__template_detail",
            "encoded_by_user",
        )
        .order_by(
            "activity__template_period__sequence_no",
            "activity__template_component__sort_order",
            "activity__template_subcomponent__sort_order",
            "activity__template_detail__sort_order",
            "activity__activity_date",
            "activity__title",
        )
    ):
        scores_by_offering_period[(score.activity.offering_id, score.activity.template_period_id)].append(
            {
                "label": _student_enrollment_query_score_label(score),
                "raw_score": score.raw_score,
                "computed_score": score.computed_score,
                "total_score": score.activity.total_score,
                "activity_date": score.activity.activity_date,
                "encoded_by": score.encoded_by_user,
                "updated_at": score.updated_at,
                "remarks": score.remarks,
            }
        )

    rows = []
    for enrollment in enrollment_rows:
        periods = []
        for grade in period_grades_by_offering.get(enrollment.course_offering_id, []):
            submission = submissions_by_offering_period.get((grade.offering_id, grade.template_period_id))
            periods.append(
                {
                    "period": grade.template_period,
                    "class_standing_grade": grade.class_standing_grade,
                    "exam_grade": grade.exam_grade,
                    "period_grade": grade.period_grade,
                    "is_finalized": grade.is_finalized,
                    "computed_at": grade.computed_at,
                    "computed_by": grade.computed_by_user,
                    "submission": submission,
                    "scores": scores_by_offering_period.get((grade.offering_id, grade.template_period_id), []),
                }
            )
        rows.append(
            {
                "enrollment": enrollment,
                "offering": enrollment.course_offering,
                "periods": periods,
                "final_grade": final_grades_by_offering.get(enrollment.course_offering_id),
            }
        )
    return rows


@portal_required("ADMIN")
@permission_required("student_enrollment_query.read")
def student_enrollment_query_view(request):
    q = request.GET.get("q", "").strip()
    selected_student_id = request.GET.get("student_id", "").strip()
    academic_year_id = request.GET.get("academic_year_id", "").strip()
    term_id = request.GET.get("term_id", "").strip()
    if selected_student_id and not selected_student_id.isdigit():
        selected_student_id = ""
    if academic_year_id and not academic_year_id.isdigit():
        academic_year_id = ""
    if term_id and not term_id.isdigit():
        term_id = ""

    student_queryset = AdminScopeService.scoped_students(request)
    student_matches = []
    if q:
        student_matches = list(
            student_queryset.filter(
                Q(student_no__icontains=q)
                | Q(last_name__icontains=q)
                | Q(first_name__icontains=q)
                | Q(middle_name__icontains=q)
            ).order_by("last_name", "first_name", "student_no")[:25]
        )

    selected_student = None
    if selected_student_id:
        selected_student = get_object_or_404(student_queryset, id=selected_student_id)

    academic_years = AdminScopeService.scoped_academic_years(request)
    terms = Term.objects.filter(
        academic_year_id__in=academic_years.values_list("id", flat=True),
        tenant_id__in=AdminScopeService.active_scoped_tenants(request).values_list("id", flat=True),
    ).select_related("academic_year", "tenant")
    if academic_year_id:
        terms = terms.filter(academic_year_id=academic_year_id)
    terms = terms.order_by("-academic_year__start_date", "sequence_no", "name")

    result_rows = []
    if selected_student and academic_year_id and term_id:
        result_rows = _build_student_enrollment_query_rows(selected_student, academic_year_id, term_id, request)
        AuditService.log_event(
            action="VIEW_STUDENT_ENROLLMENT_QUERY",
            portal="ADMIN",
            entity_type="Student",
            entity_id=selected_student.id,
            actor=request.user,
            tenant=selected_student.tenant_id,
            campus=selected_student.campus_id,
            metadata={
                "student_no": selected_student.student_no,
                "academic_year_id": academic_year_id,
                "term_id": term_id,
                "enrollment_count": len(result_rows),
            },
            request=request,
        )

    context = {
        "title": "Student Enrollment Query",
        "q": q,
        "student_matches": student_matches,
        "selected_student": selected_student,
        "academic_years": academic_years,
        "terms": terms,
        "academic_year_id": academic_year_id,
        "term_id": term_id,
        "result_rows": result_rows,
        "query_ready": bool(selected_student and academic_year_id and term_id),
    }
    context.update(_scope_context(request))
    return render(request, "admin_portal/students/student_enrollment_query.html", context)


@portal_required("ADMIN")
@permission_required("students.create")
def student_create_view(request):
    form = StudentForm(
        request.POST or None,
        tenant_queryset=AdminScopeService.scoped_tenants(request),
        campus_queryset=AdminScopeService.scoped_campuses(request),
        department_queryset=AdminScopeService.active_scoped_departments(request),
        program_queryset=AdminScopeService.active_scoped_programs(request),
    )
    _style_form(form)
    if request.method == "POST" and form.is_valid():
        row = form.save()
        AuditService.log_event(
            action="CREATE",
            portal="ADMIN",
            entity_type="Student",
            entity_id=row.id,
            actor=request.user,
            after_data=model_before_after(row),
            request=request,
        )
        messages.success(request, "Student created.")
        return _redirect_back_or_default(request, "admin_portal:student_list")
    context = {"form": form, "title": "Create Student"}
    context.update(_scope_context(request))
    return render(request, "admin_portal/shared/form_page.html", context)


@portal_required("ADMIN")
@permission_required("students.update")
def student_update_view(request, student_id: int):
    row = get_object_or_404(AdminScopeService.scoped_students(request), id=student_id)
    before = model_before_after(row)
    form = StudentForm(
        request.POST or None,
        instance=row,
        tenant_queryset=AdminScopeService.scoped_tenants(request),
        campus_queryset=AdminScopeService.scoped_campuses(request),
        department_queryset=AdminScopeService.active_scoped_departments(request),
        program_queryset=AdminScopeService.active_scoped_programs(request),
    )
    _style_form(form)
    if request.method == "POST" and form.is_valid():
        row = form.save()
        AuditService.log_event(
            action="UPDATE",
            portal="ADMIN",
            entity_type="Student",
            entity_id=row.id,
            actor=request.user,
            before_data=before,
            after_data=model_before_after(row),
            request=request,
        )
        messages.success(request, "Student updated.")
        return _redirect_back_or_default(request, "admin_portal:student_list")
    context = {"form": form, "title": f"Edit Student: {row.student_no}"}
    context.update(_scope_context(request))
    return render(request, "admin_portal/shared/form_page.html", context)


def _scoped_student_account_links(request):
    tenants = AdminScopeService.active_scoped_tenants(request).values_list("id", flat=True)
    campuses = AdminScopeService.active_scoped_campuses(request).values_list("id", flat=True)
    students = AdminScopeService.scoped_students(request).values_list("id", flat=True)
    return (
        StudentAccountLink.objects.filter(tenant_id__in=tenants, campus_id__in=campuses, student_id__in=students)
        .select_related("tenant", "campus", "student", "user", "linked_by_user")
        .order_by("-is_active", "campus__name", "student__last_name", "student__first_name")
    )


def _student_account_link_user_queryset(request):
    tenant_ids = list(AdminScopeService.active_scoped_tenants(request).values_list("id", flat=True))
    campus_ids = list(AdminScopeService.active_scoped_campuses(request).values_list("id", flat=True))
    return (
        User.objects.filter(is_active=True)
        .filter(Q(default_tenant_id__in=tenant_ids) | Q(default_tenant__isnull=True))
        .filter(Q(default_campus_id__in=campus_ids) | Q(default_campus__isnull=True))
        .order_by("last_name", "first_name", "username")
    )


@portal_required("ADMIN")
@permission_required("student_account_links.manage")
def student_account_link_list_view(request):
    queryset = _scoped_student_account_links(request)
    campus_id = request.GET.get("campus_id", "").strip()
    status = request.GET.get("status", "").strip().lower()
    q = request.GET.get("q", "").strip()
    if campus_id:
        queryset = queryset.filter(campus_id=campus_id)
    if status == "active":
        queryset = queryset.filter(is_active=True)
    elif status == "inactive":
        queryset = queryset.filter(is_active=False)
    if q:
        queryset = queryset.filter(
            Q(student__student_no__icontains=q)
            | Q(student__last_name__icontains=q)
            | Q(student__first_name__icontains=q)
            | Q(user__username__icontains=q)
            | Q(user__email__icontains=q)
        )
    paginator = Paginator(queryset, 25)
    page_obj = paginator.get_page(request.GET.get("page"))
    context = {
        "title": "Student Account Links",
        "page_obj": page_obj,
        "q": q,
        "status": status,
        "campus_id": campus_id,
    }
    context.update(_scope_context(request))
    return render(request, "admin_portal/students/student_account_link_list.html", context)


@portal_required("ADMIN")
@permission_required("student_account_links.manage")
def student_account_link_create_view(request):
    form = StudentAccountLinkForm(
        request.POST or None,
        tenant_queryset=AdminScopeService.active_scoped_tenants(request),
        campus_queryset=AdminScopeService.active_scoped_campuses(request),
        student_queryset=AdminScopeService.scoped_students(request).filter(is_active=True),
        user_queryset=_student_account_link_user_queryset(request),
    )
    _style_form(form)
    if request.method == "POST" and form.is_valid():
        row = form.save(commit=False)
        row.linked_by_user = request.user
        row.save()
        AuditService.log_event(
            action="CREATE",
            portal="ADMIN",
            entity_type="StudentAccountLink",
            entity_id=row.id,
            actor=request.user,
            tenant=row.tenant_id,
            campus=row.campus_id,
            after_data=model_before_after(row),
            request=request,
        )
        messages.success(request, "Student account link created.")
        return _redirect_back_or_default(request, "admin_portal:student_account_link_list")
    context = {"form": form, "title": "Create Student Account Link"}
    context.update(_scope_context(request))
    return render(request, "admin_portal/shared/form_page.html", context)


@portal_required("ADMIN")
@permission_required("student_account_links.manage")
def student_account_provision_view(request):
    form = StudentAccountProvisioningForm(
        request.POST or None,
        student_queryset=AdminScopeService.scoped_students(request).filter(is_active=True),
        user_queryset=_student_account_link_user_queryset(request),
    )
    _style_form(form)
    if request.method == "POST" and form.is_valid():
        student = form.cleaned_data["student"]
        before_payload = model_before_after(student)
        try:
            result = StudentAccountProvisioningService.provision(
                student=student,
                actor=request.user,
                existing_user=form.cleaned_data.get("existing_user"),
                verify_official_email=form.cleaned_data.get("verify_official_email"),
                notes=form.cleaned_data.get("notes", ""),
            )
        except ValidationError as exc:
            form.add_error(None, exc)
        else:
            user = result["user"]
            link = result["link"]
            AuditService.log_event(
                action="PROVISION_STUDENT_ACCOUNT",
                portal="ADMIN",
                entity_type="StudentAccountLink",
                entity_id=link.id,
                actor=request.user,
                tenant=link.tenant_id,
                campus=link.campus_id,
                before_data={"student": before_payload},
                after_data={
                    "student_account_link": model_before_after(link),
                    "user": model_before_after(user),
                    "created_user": result["created_user"],
                    "official_email": result["official_email"],
                },
                request=request,
            )
            if result["created_user"]:
                messages.success(
                    request,
                    f"Student account created for {student.student_no}. Username: {user.username}. "
                    f"Temporary password: {result['temporary_password']}",
                )
                messages.warning(
                    request,
                    "Give the temporary password only through the approved manual credential process. "
                    "Invitation email sending is still deferred.",
                )
            else:
                messages.success(
                    request,
                    f"Existing user {user.username} linked to student {student.student_no}.",
                )
            return _redirect_back_or_default(request, "admin_portal:student_account_link_list")
    context = {"form": form, "title": "Provision Student Portal Account"}
    context.update(_scope_context(request))
    return render(request, "admin_portal/shared/form_page.html", context)


@portal_required("ADMIN")
@permission_required("student_account_links.manage")
def student_account_link_deactivate_view(request, link_id: int):
    row = get_object_or_404(_scoped_student_account_links(request), id=link_id)
    if request.method != "POST":
        return redirect("admin_portal:student_account_link_list")
    if not row.is_active:
        messages.info(request, "Student account link is already inactive.")
        return _redirect_back_or_default(request, "admin_portal:student_account_link_list")
    before = model_before_after(row)
    row.is_active = False
    row.save(update_fields=["is_active", "updated_at"])
    AuditService.log_event(
        action="DEACTIVATE",
        portal="ADMIN",
        entity_type="StudentAccountLink",
        entity_id=row.id,
        actor=request.user,
        tenant=row.tenant_id,
        campus=row.campus_id,
        before_data=before,
        after_data=model_before_after(row),
        request=request,
    )
    messages.success(request, "Student account link deactivated.")
    return _redirect_back_or_default(request, "admin_portal:student_account_link_list")


_ENROLLMENT_LIST_IDS = ("campus_id", "academic_year_id", "term_id", "section_id", "course_id", "offering_id")


def _enrollment_filter_ids(request):
    return {name: request.GET.get(name, "").strip() for name in _ENROLLMENT_LIST_IDS}


def _enrollment_list_scope_ids(request, campus_id):
    tenant_id = getattr(request, "scope", {}).get("tenant_id")
    if not tenant_id:
        return [], [], []
    campuses = AdminScopeService.active_scoped_campuses(request).filter(tenant_id=tenant_id)
    if campus_id:
        campuses = campuses.filter(pk=campus_id)
    roles = UserRole.objects.filter(user=request.user, is_active=True, role__is_active=True)
    if not request.user.is_superuser and roles.exclude(role__code="FACULTY").exists():
        roles = roles.exclude(role__code="FACULTY")
    roles = roles.filter(Q(tenant_id=tenant_id) | Q(tenant_id__isnull=True))
    campus_ids = []
    department_ids = set()
    for campus in campuses.values_list("pk", flat=True):
        permissions = PermissionService.get_effective_permission_codes(
            request.user, tenant_id=tenant_id, campus_id=campus,
        )
        if not {"admin_portal.access", "enrollment.read"} <= permissions:
            continue
        campus_ids.append(campus)
        campus_roles = roles.filter(Q(campus_id=campus) | Q(campus_id__isnull=True))
        if request.user.is_superuser or campus_roles.filter(department__isnull=True).exists():
            department_ids.update(Department.objects.filter(
                tenant_id=tenant_id, campus_id=campus, is_active=True,
            ).values_list("pk", flat=True))
        else:
            department_ids.update(ScopeService.expand_department_ids(
                campus_roles.filter(department__is_active=True).values_list("department_id", flat=True),
                tenant_id=tenant_id, campus_id=campus,
            ))
    return [tenant_id], campus_ids, sorted(department_ids)


def _enrollment_filter_option_querysets(scope_ids, ids):
    tenant_ids, campus_ids, department_ids = scope_ids
    academic_filters = {name: ids[name] for name in ("academic_year_id", "term_id") if ids[name]}
    offerings = _enrollment_list_offering_options_queryset(scope_ids).filter(**academic_filters)
    sections = Section.objects.filter(
        is_active=True, tenant_id__in=tenant_ids, campus_id__in=campus_ids,
        department_id__in=department_ids, department__tenant_id=F("tenant_id"), department__campus_id=F("campus_id"),
        program__department_id__in=department_ids, program__tenant_id=F("tenant_id"), program__campus_id=F("campus_id"),
        department__is_active=True, program__is_active=True, program__department__is_active=True,
    )
    if ids["section_id"]:
        sections = sections.filter(pk=ids["section_id"])
    if ids["offering_id"]:
        offerings = offerings.filter(pk=ids["offering_id"])
    if academic_filters or ids["offering_id"]:
        sections = sections.filter(Exists(offerings.filter(section_id=OuterRef("pk"))))
    offerings = offerings.filter(**{name: ids[name] for name in ("section_id", "course_id") if ids[name]})
    return offerings, sections


@require_GET
@never_cache
@portal_required("ADMIN")
@permission_required("enrollment.read")
def enrollment_filter_options_view(request):
    ids = _enrollment_filter_ids(request)
    error = _validate_academic_filters(
        _academic_filter_options(request, selected_tenant_only=True), ids["academic_year_id"], ids["term_id"],
    )
    if error or any(value and (_safe_int(value) or 0) < 1 for value in ids.values()):
        return JsonResponse({"error": error or "Select valid enrollment filters."}, status=400)
    scope_ids = _enrollment_list_scope_ids(request, ids["campus_id"])
    offerings, sections = _enrollment_filter_option_querysets(scope_ids, ids)
    query = request.GET.get("search", "").strip()[:100]
    if request.GET.get("kind") == "section":
        rows = list(sections.filter(Q(code__icontains=query) | Q(name__icontains=query))
                    .select_related("campus").order_by("code", "pk")[:51])
        results = [{"id": row.pk, "label": f"{row.campus.code} / {row.code}"} for row in rows[:50]]
    else:
        rows = list(offerings.filter(
            Q(course__code__icontains=query) | Q(course__title__icontains=query)
            | Q(section__code__icontains=query) | Q(section__name__icontains=query),
        ).order_by("course__code", "section__code", "pk")[:51])
        results = [{"id": row.pk, "label": _enrollment_adjustment_offering_label(row)} for row in rows[:50]]
    return JsonResponse({"results": results, "more": len(rows) > 50})


@portal_required("ADMIN")
@permission_required("enrollment.read")
def enrollment_list_view(request):
    applied = request.GET.get("apply_filters") == "1"
    context = _list_academic_filters(request, applied=applied, selected_tenant_only=True)
    ids = _enrollment_filter_ids(request)
    ids.update({name: context[name] for name in ("academic_year_id", "term_id")})
    status = request.GET.get("status", "").strip().upper()
    if status == "DR":
        status = Enrollment.Status.DRP
    q = request.GET.get("q", "").strip()
    if applied and any(value and (_safe_int(value) or 0) < 1 for value in ids.values()) and not context["filter_error"]:
        context["filter_error"] = "Select valid enrollment filters."
    context.update(_scope_context(request))
    context.update(ids, q=q, status=status, filters_applied=applied,
                   courses=AdminScopeService.active_scoped_courses(request))
    if applied and not context["filter_error"]:
        scope_ids = _enrollment_list_scope_ids(request, ids["campus_id"])
        if ids["campus_id"] and not scope_ids[1]:
            context["filter_error"] = "Select a campus within your authorized filters."
        elif ids["offering_id"] or ids["section_id"]:
            offerings, sections = _enrollment_filter_option_querysets(scope_ids, ids)
            if ids["offering_id"]:
                selected_offering = offerings.filter(pk=ids["offering_id"]).first()
                if selected_offering:
                    context["selected_offering_label"] = _enrollment_adjustment_offering_label(selected_offering)
                else:
                    context["filter_error"] = "Select an offering within the authorized filters."
            if ids["section_id"]:
                selected_section = sections.filter(pk=ids["section_id"]).first()
                if selected_section:
                    context["selected_section_label"] = selected_section.code
                else:
                    context["filter_error"] = "Select a section within the authorized filters."
    if applied and not context["filter_error"]:
        queryset = AdminScopeService.scoped_enrollments(request, scope_ids=scope_ids)
        field_names = {"section_id": "course_offering__section_id", "course_id": "course_offering__course_id",
                       "offering_id": "course_offering_id"}
        queryset = queryset.filter(**{field_names.get(name, name): value for name, value in ids.items() if value})
        if q:
            queryset = queryset.filter(
                Q(student__student_no__icontains=q) | Q(student__last_name__icontains=q)
                | Q(student__first_name__icontains=q) | Q(course_offering__course__code__icontains=q)
                | Q(course_offering__section__code__icontains=q)
            )
        context["status_summary"] = queryset.filter(is_active=True).aggregate(
            active=Count("pk", filter=Q(enrollment_status=Enrollment.Status.ACTIVE)),
            drp=Count("pk", filter=Q(enrollment_status=Enrollment.Status.DRP)),
            w=Count("pk", filter=Q(enrollment_status=Enrollment.Status.W)),
            inc=Count("pk", filter=Q(enrollment_status=Enrollment.Status.INC)),
        )
        if status:
            queryset = queryset.filter(enrollment_status=status)
        context.update(_active_inactive_pages(request, queryset.order_by("student__last_name", "student__first_name", "pk")))
        _with_inactive_record_metadata(request, context, model_key="enrollment")
    return render(request, "admin_portal/enrollment/enrollment_list.html", context)


@portal_required("ADMIN")
@permission_required("enrollment.create")
def enrollment_create_view(request):
    offering_qs = AdminScopeService.scoped_course_offerings(request)
    student_qs = AdminScopeService.scoped_students(request)
    form = EnrollmentForm(request.POST or None, offering_queryset=offering_qs, student_queryset=student_qs)
    _style_form(form)
    if request.method == "POST" and form.is_valid():
        offering = form.cleaned_data["course_offering"]
        student = form.cleaned_data["student"]
        enrollment_status = form.cleaned_data["enrollment_status"]
        try:
            enrollment, created = EnrollmentService.create_enrollment(
                user=request.user,
                offering=offering,
                student=student,
                enrollment_status=enrollment_status,
                portal=Enrollment.SourcePortal.ADMIN,
            )
        except (PermissionDenied, ValidationError) as exc:
            form.add_error(None, str(exc))
            context = {"form": form, "title": "Create Enrollment"}
            context.update(_scope_context(request))
            return render(request, "admin_portal/shared/form_page.html", context)
        AuditService.log_event(
            action="CREATE" if created else "UPDATE",
            portal="ADMIN",
            entity_type="Enrollment",
            entity_id=enrollment.id,
            actor=request.user,
            after_data=model_before_after(enrollment),
            request=request,
        )
        messages.success(request, "Enrollment saved.")
        return _redirect_back_or_default(request, "admin_portal:enrollment_list")
    context = {"form": form, "title": "Create Enrollment"}
    context.update(_scope_context(request))
    return render(request, "admin_portal/shared/form_page.html", context)


@portal_required("ADMIN")
@permission_required("enrollment.update")
def enrollment_update_view(request, enrollment_id: int):
    enrollment = get_object_or_404(AdminScopeService.scoped_enrollments(request), id=enrollment_id)
    before = model_before_after(enrollment)
    offering_qs = AdminScopeService.scoped_course_offerings(request)
    student_qs = AdminScopeService.scoped_students(request)
    form = EnrollmentForm(
        request.POST or None,
        instance=enrollment,
        offering_queryset=offering_qs,
        student_queryset=student_qs,
    )
    _style_form(form)
    if request.method == "POST" and form.is_valid():
        enrollment.course_offering = form.cleaned_data["course_offering"]
        enrollment.student = form.cleaned_data["student"]
        enrollment.tenant_id = form.cleaned_data["course_offering"].tenant_id
        enrollment.campus_id = form.cleaned_data["course_offering"].campus_id
        enrollment.academic_year_id = form.cleaned_data["course_offering"].academic_year_id
        enrollment.term_id = form.cleaned_data["course_offering"].term_id
        try:
            enrollment = EnrollmentService.update_enrollment(
                user=request.user,
                enrollment=enrollment,
                enrollment_status=form.cleaned_data["enrollment_status"],
                is_active=form.cleaned_data["is_active"],
                portal=Enrollment.SourcePortal.ADMIN,
            )
        except (PermissionDenied, ValidationError) as exc:
            form.add_error(None, str(exc))
            context = {
                "form": form,
                "title": f"Edit Enrollment #{enrollment.id}",
                "enrollment_usage_summary": EnrollmentSafetyService.get_usage_summary(enrollment),
            }
            context.update(_scope_context(request))
            return render(request, "admin_portal/shared/form_page.html", context)
        enrollment.save(
            update_fields=[
                "course_offering",
                "student",
                "tenant",
                "campus",
                "academic_year",
                "term",
                "updated_at",
            ]
        )
        AuditService.log_event(
            action="UPDATE",
            portal="ADMIN",
            entity_type="Enrollment",
            entity_id=enrollment.id,
            actor=request.user,
            before_data=before,
            after_data=model_before_after(enrollment),
            request=request,
        )
        messages.success(request, "Enrollment updated.")
        return _redirect_back_or_default(request, "admin_portal:enrollment_list")
    context = {
        "form": form,
        "title": f"Edit Enrollment #{enrollment.id}",
        "enrollment_usage_summary": EnrollmentSafetyService.get_usage_summary(enrollment),
    }
    context.update(_scope_context(request))
    return render(request, "admin_portal/shared/form_page.html", context)


@portal_required("ADMIN")
@permission_required("class_list_change_requests.view")
def class_list_change_request_list_view(request):
    queryset = _dashboard_cml_requests(request)
    academic_scope_filter = request.GET.get("academic_scope", "")
    if academic_scope_filter == "active":
        queryset = _dashboard_active_term_requests(request, queryset)
    term_id = request.GET.get("term_id", "").strip()
    if term_id:
        queryset = queryset.filter(offering__term_id=term_id) if term_id.isdecimal() else queryset.none()
    campus_id = request.GET.get("campus_id", "").strip()
    status = request.GET.get("status", "").strip().upper()
    request_type = request.GET.get("request_type", "").strip().upper()
    q = request.GET.get("q", "").strip()
    if campus_id:
        parsed_campus_id = ScopeService._parse_int(campus_id)
        queryset = queryset.filter(campus_id=parsed_campus_id) if parsed_campus_id else queryset.none()
    if status:
        queryset = queryset.filter(status=status)
    if request_type:
        queryset = queryset.filter(request_type=request_type)
    if q:
        queryset = queryset.filter(
            Q(offering__course__code__icontains=q)
            | Q(offering__course__title__icontains=q)
            | Q(offering__section__code__icontains=q)
            | Q(faculty_requester__username__icontains=q)
            | Q(faculty_requester__first_name__icontains=q)
            | Q(faculty_requester__last_name__icontains=q)
            | Q(items__reference_student_no__icontains=q)
            | Q(items__reference_student_name__icontains=q)
            | Q(remarks__icontains=q)
            | Q(review_remarks__icontains=q)
        ).distinct()
    context = {
        "page_obj": _get_page(request, queryset),
        "q": q,
        "status": status,
        "request_type": request_type,
        "academic_scope_filter": academic_scope_filter,
        "term_id": term_id,
        "terms": AdminScopeService.active_scoped_terms(request).select_related("academic_year"),
        "campus_id": campus_id,
        "campuses": AdminScopeService.active_scoped_campuses(request).filter(
            tenant_id=request.scope.get("tenant_id"), id=request.scope.get("campus_id"),
        ),
        "status_choices": ClassListChangeRequest.Status.choices,
        "request_type_choices": ClassListChangeRequest.RequestType.choices,
    }
    context.update(_scope_context(request))
    return render(request, "admin_portal/enrollment/class_list_change_request_list.html", context)


@portal_required("ADMIN")
@permission_required("class_list_change_requests.review")
def class_list_change_request_review_view(request, request_id: int):
    request_obj = get_object_or_404(
        _dashboard_cml_requests(request),
        id=request_id,
    )
    can_review_request = (
        ClassListChangeRequestService.can_review_request(user=request.user, request_obj=request_obj)
        and request_obj.status == ClassListChangeRequest.Status.PENDING
    )
    student_qs = AdminScopeService.scoped_students(request).filter(campus_id=request_obj.campus_id)
    form = ClassListChangeRequestReviewForm(request.POST or None, student_queryset=student_qs)
    _style_form(form)
    if request.method == "POST":
        if not can_review_request:
            form.add_error(None, "You are not allowed to review this request.")
        elif form.is_valid():
            approved = form.cleaned_data["decision"] == ClassListChangeRequestReviewForm.Decision.APPROVE
            before = model_before_after(request_obj)
            try:
                updated = ClassListChangeRequestService.review_request(
                    user=request.user,
                    request_obj=request_obj,
                    approved=approved,
                    review_remarks=form.cleaned_data.get("review_remarks"),
                    resolved_student=form.cleaned_data.get("resolved_student"),
                )
            except ValidationError as exc:
                form.add_error(None, "; ".join(exc.messages))
            else:
                after = model_before_after(updated)
                after["item_count"] = updated.items.count()
                AuditService.log_event(
                    action="APPROVE" if approved else "REJECT",
                    portal="ADMIN",
                    entity_type="ClassListChangeRequest",
                    entity_id=updated.id,
                    actor=request.user,
                    tenant=updated.tenant,
                    campus=updated.campus,
                    before_data=before,
                    after_data=after,
                    metadata={
                        "critical_action": True,
                        "decision": "APPROVE" if approved else "REJECT",
                        "reason": (form.cleaned_data.get("review_remarks") or "").strip(),
                        "impact_summary": {
                            "offering_id": updated.offering_id,
                            "request_type": updated.request_type,
                            "item_count": updated.items.count(),
                            "student_ref": (
                                updated.items.first().reference_student_no if updated.items.exists() else ""
                            ),
                        },
                    },
                    request=request,
                )
                messages.success(
                    request,
                    "Class list change request approved." if approved else "Class list change request rejected.",
                )
                return redirect("admin_portal:class_list_change_request_list")
    context = {
        "title": f"Review Class List Change Request #{request_obj.id}",
        "form": form,
        "request_obj": request_obj,
        "can_review_request": can_review_request,
        "student_lookup_required": request_obj.request_type == ClassListChangeRequest.RequestType.ADD
        and not request_obj.items.filter(student__isnull=False).exists(),
    }
    context.update(_scope_context(request))
    return render(request, "admin_portal/enrollment/class_list_change_request_review.html", context)


def _enrollment_adjustment_offering_label(offering):
    course_title = (offering.course.title or "").strip()
    course_code = (offering.course.code or "").strip()
    section_name = (offering.section.name or "").strip()
    section_code = (offering.section.code or "").strip()
    course_label = f"{course_title} ({course_code})" if course_title and course_code else course_title or course_code
    section_label = f"{section_name} ({section_code})" if section_name and section_code and section_name != section_code else section_name or section_code
    return f"{course_label} / {section_label}" if section_label else course_label


def _enrollment_adjustment_offering_option(offering):
    return {
        "id": offering.id,
        "label": _enrollment_adjustment_offering_label(offering),
    }


def _enrollment_adjustment_offerings_queryset(request):
    return (
        AdminScopeService.scoped_course_offerings(request)
        .filter(is_active=True)
        .select_related(None)
        .select_related("course", "section")
        .only(
            "id",
            "tenant_id",
            "campus_id",
            "department_id",
            "program_id",
            "academic_year_id",
            "term_id",
            "course_id",
            "section_id",
            "course__id",
            "course__code",
            "course__title",
            "section__id",
            "section__code",
            "section__name",
        )
    )


def _enrollment_adjustment_selected_offering_queryset(
    base_queryset,
    *,
    offering_id,
    academic_year_id,
    term_id,
    campus_id,
):
    if not offering_id:
        return base_queryset.none()
    parsed_values = {}
    for field_name, value in (
        ("id", offering_id),
        ("academic_year_id", academic_year_id),
        ("term_id", term_id),
        ("campus_id", campus_id),
    ):
        if value in (None, ""):
            continue
        try:
            parsed_values[field_name] = int(value)
        except (TypeError, ValueError):
            return base_queryset.none()
    queryset = base_queryset.filter(**parsed_values)
    return queryset


def _enrollment_adjustment_form_context(request, *, data=None, initial=None):
    offering_qs = _enrollment_adjustment_offerings_queryset(request)
    academic_year_id = (data or initial or {}).get("academic_year") or (data or initial or {}).get("academic_year_id")
    term_id = (data or initial or {}).get("term") or (data or initial or {}).get("term_id")
    campus_id = (data or initial or {}).get("campus") or (data or initial or {}).get("campus_id")
    source_offering_id = (data or initial or {}).get("source_offering")
    destination_offering_id = (data or initial or {}).get("destination_offering")
    source_offering_qs = _enrollment_adjustment_selected_offering_queryset(
        offering_qs,
        offering_id=source_offering_id,
        academic_year_id=academic_year_id,
        term_id=term_id,
        campus_id=campus_id,
    )
    destination_offering_qs = _enrollment_adjustment_selected_offering_queryset(
        offering_qs,
        offering_id=destination_offering_id,
        academic_year_id=academic_year_id,
        term_id=term_id,
        campus_id=campus_id,
    )

    source_offering = None
    enrollment_qs = Enrollment.objects.none()
    if source_offering_id:
        source_offering = source_offering_qs.first()
        if source_offering is not None:
            enrollment_qs = EnrollmentAdjustmentService.get_active_source_enrollments(source_offering=source_offering)

    form = EnrollmentAdjustmentForm(
        data,
        initial=initial,
        academic_year_queryset=AdminScopeService.active_scoped_academic_years(request),
        term_queryset=AdminScopeService.active_scoped_terms(request),
        campus_queryset=AdminScopeService.active_scoped_campuses(request),
        source_offering_queryset=source_offering_qs,
        destination_offering_queryset=destination_offering_qs,
        enrollment_queryset=enrollment_qs,
    )
    form.fields["source_offering"].label_from_instance = _enrollment_adjustment_offering_label
    form.fields["destination_offering"].label_from_instance = _enrollment_adjustment_offering_label
    return form, source_offering, enrollment_qs


@never_cache
@require_GET
@portal_required("ADMIN")
@permission_required("enrollment_adjustment.view")
def enrollment_adjustment_offering_search_view(request):
    academic_year_id = request.GET.get("academic_year") or request.GET.get("academic_year_id")
    term_id = request.GET.get("term") or request.GET.get("term_id")
    campus_id = request.GET.get("campus") or request.GET.get("campus_id")
    if not academic_year_id or not term_id or not campus_id:
        return JsonResponse(
            {"results": [], "more": False, "error": "Select an academic year, term, and campus first."},
            status=400,
        )
    try:
        academic_year_id = int(academic_year_id)
        term_id = int(term_id)
        campus_id = int(campus_id)
    except (TypeError, ValueError):
        return JsonResponse({"results": [], "more": False, "error": "Invalid scope selection."}, status=400)

    queryset = _enrollment_adjustment_offerings_queryset(request).filter(
        academic_year_id=academic_year_id,
        term_id=term_id,
        campus_id=campus_id,
    )
    search_text = (request.GET.get("q") or "").strip()[:100]
    if search_text:
        queryset = queryset.filter(
            Q(course__code__icontains=search_text)
            | Q(course__title__icontains=search_text)
            | Q(section__code__icontains=search_text)
            | Q(section__name__icontains=search_text)
        )
    offerings = list(queryset.order_by("course__code", "section__code", "id")[:51])
    return JsonResponse(
        {
            "results": [_enrollment_adjustment_offering_option(offering) for offering in offerings[:50]],
            "more": len(offerings) > 50,
        }
    )


@portal_required("ADMIN")
@permission_required("enrollment_adjustment.view")
def enrollment_adjustments_view(request):
    selected_student_ids = []
    analysis = None
    process_result = None
    can_process = PermissionService.has_permission(
        request.user,
        "enrollment_adjustment.process",
        tenant_id=getattr(request, "scope", {}).get("tenant_id"),
        campus_id=getattr(request, "scope", {}).get("campus_id"),
    )

    if request.method == "POST":
        form, source_offering, enrollment_qs = _enrollment_adjustment_form_context(
            request,
            data=request.POST,
        )
        if form.is_valid():
            destination_offering = form.cleaned_data["destination_offering"]
            if form.cleaned_data.get("transfer_entire_class"):
                selected_student_ids = [str(row.student_id) for row in enrollment_qs]
            else:
                selected_student_ids = form.cleaned_data["selected_students"]
            if request.POST.get("action") == "process":
                if not can_process:
                    raise PermissionDenied("You are not allowed to process enrollment adjustments.")
                if not form.cleaned_data.get("reason"):
                    form.add_error("reason", "Enter the official reason before processing.")
                else:
                    try:
                        process_result = EnrollmentAdjustmentService.process(
                            user=request.user,
                            source_offering=source_offering,
                            destination_offering=destination_offering,
                            student_ids=selected_student_ids,
                            reason=form.cleaned_data["reason"],
                            confirm_warning=form.cleaned_data.get("confirm_warning", False),
                        )
                        messages.success(request, "Enrollment adjustment processing completed.")
                    except ValidationError as exc:
                        form.add_error(None, str(exc))
            if source_offering and destination_offering and not process_result:
                analysis = EnrollmentAdjustmentService.analyze(
                    source_offering=source_offering,
                    destination_offering=destination_offering,
                    student_ids=selected_student_ids,
                )
    else:
        initial = {
            "academic_year": request.GET.get("academic_year") or request.GET.get("academic_year_id"),
            "term": request.GET.get("term") or request.GET.get("term_id"),
            "campus": request.GET.get("campus") or request.GET.get("campus_id"),
            "source_offering": request.GET.get("source_offering"),
            "destination_offering": request.GET.get("destination_offering"),
        }
        form, source_offering, enrollment_qs = _enrollment_adjustment_form_context(
            request,
            initial=initial,
        )

    scoped_offering_ids = AdminScopeService.scoped_course_offerings(request).values_list("id", flat=True)
    history = (
        EnrollmentAdjustmentLog.objects.filter(
            Q(source_offering_id__in=scoped_offering_ids) | Q(destination_offering_id__in=scoped_offering_ids)
        )
        .select_related(
            "student",
            "source_offering",
            "source_offering__course",
            "source_offering__section",
            "destination_offering",
            "destination_offering__course",
            "destination_offering__section",
            "processed_by",
        )
        .order_by("-processed_at", "-id")[:50]
    )
    context = {
        "form": form,
        "source_offering": source_offering,
        "enrollments": list(enrollment_qs),
        "analysis": analysis,
        "process_result": process_result,
        "selected_student_ids": selected_student_ids,
        "can_process": can_process,
        "history": history,
        "offering_search_url": reverse("admin_portal:enrollment_adjustment_offering_search"),
    }
    context.update(_scope_context(request))
    return render(request, "admin_portal/enrollment/enrollment_adjustments.html", context)


@portal_required("ADMIN")
@permission_required("enrollment_adjustment.view")
def enrollment_adjustment_detail_view(request, log_id: int):
    scoped_offering_ids = AdminScopeService.scoped_course_offerings(request).values_list("id", flat=True)
    log = get_object_or_404(
        EnrollmentAdjustmentLog.objects.filter(
            Q(source_offering_id__in=scoped_offering_ids) | Q(destination_offering_id__in=scoped_offering_ids)
        ).select_related(
            "student",
            "source_offering",
            "source_offering__course",
            "source_offering__section",
            "destination_offering",
            "destination_offering__course",
            "destination_offering__section",
            "processed_by",
        ),
        id=log_id,
    )
    context = {"log": log}
    context.update(_scope_context(request))
    return render(request, "admin_portal/enrollment/enrollment_adjustment_detail.html", context)


def _ensure_template_editable_or_forbidden(request, template):
    try:
        GradingTemplateService.ensure_editable(template)
    except ValidationError as exc:
        messages.error(request, str(exc))
        return _redirect_back_or_default(request, "admin_portal:grading_template_list")
    return None


def _ensure_template_workflow_stage_or_forbidden(request, *, tenant_id: int, stage_code: str, back_route: str):
    try:
        TemplateGovernanceWorkflowService.ensure_user_can_perform_stage(
            user=request.user,
            stage_code=stage_code,
            tenant_id=tenant_id,
        )
    except ValidationError as exc:
        messages.error(request, str(exc))
        return _redirect_back_or_default(request, back_route)
    return None


def _ensure_template_draft_access_or_forbidden(request, template, back_route: str = "admin_portal:grading_template_list"):
    locked_response = _ensure_template_editable_or_forbidden(request, template)
    if locked_response:
        return locked_response
    return _ensure_template_workflow_stage_or_forbidden(
        request,
        tenant_id=template.tenant_id,
        stage_code=TemplateGovernanceWorkflowService.STAGE_DRAFT,
        back_route=back_route,
    )


@portal_required("ADMIN")
@permission_required("grading_templates.read")
def grading_template_list_view(request):
    queryset = AdminScopeService.maintenance_scoped_grading_templates(request).prefetch_related(
        Prefetch(
            "periods",
            queryset=GradingTemplatePeriod.objects.filter(is_active=True).order_by("sequence_no", "id"),
            to_attr="active_periods",
        )
    ).annotate(period_count=Count("periods", filter=Q(periods__is_active=True)))
    if request.GET.get("tenant_id"):
        queryset = queryset.filter(tenant_id=request.GET.get("tenant_id"))
    if request.GET.get("published") == "yes":
        queryset = queryset.filter(is_published=True)
    elif request.GET.get("published") == "no":
        queryset = queryset.filter(is_published=False)
    approval_status = request.GET.get("approval_status", "").strip()
    if approval_status:
        queryset = queryset.filter(approval_status=approval_status)
    q = request.GET.get("q", "").strip()
    if q:
        queryset = queryset.filter(Q(code__icontains=q) | Q(name__icontains=q))
    split_pages = _active_inactive_pages(request, queryset)
    current_campus_id = getattr(request, "scope", {}).get("campus_id")
    for page_obj in (split_pages["active_page_obj"], split_pages["inactive_page_obj"]):
        for row in page_obj:
            row.active_period_codes = [period.code for period in getattr(row, "active_periods", [])]
            current_approval_step = TemplateGovernanceWorkflowService.get_current_approval_step(template=row)
            row.current_approval_step = current_approval_step
            row.current_approval_step_label = current_approval_step.step_label if current_approval_step else ""
            row.can_submit = (
                PermissionService.has_permission(
                    request.user,
                    "grading_templates.submit_for_approval",
                    tenant_id=row.tenant_id,
                    campus_id=current_campus_id,
                )
                and not row.is_published
                and row.approval_status != GradingTemplate.ApprovalStatus.FOR_APPROVAL
                and TemplateGovernanceWorkflowService.user_has_stage_role(
                    user=request.user,
                    stage_code=TemplateGovernanceWorkflowService.STAGE_SUBMIT_FOR_APPROVAL,
                    tenant_id=row.tenant_id,
                )
            )
            row.can_review_approval = (
                PermissionService.has_permission(
                    request.user,
                    "grading_templates.approve",
                    tenant_id=row.tenant_id,
                    campus_id=current_campus_id,
                )
                and row.approval_status == GradingTemplate.ApprovalStatus.FOR_APPROVAL
                and TemplateGovernanceWorkflowService.user_can_take_approval_step(
                    template=row,
                    actor=request.user,
                )
            )
            row.can_publish_workflow = (
                PermissionService.has_permission(
                    request.user,
                    "grading_templates.publish",
                    tenant_id=row.tenant_id,
                    campus_id=current_campus_id,
                )
                and not row.is_published
                and (
                    row.approval_status == GradingTemplate.ApprovalStatus.APPROVED
                    or not TemplateGovernanceWorkflowService.require_approval_before_publish(tenant_id=row.tenant_id)
                )
                and row.approval_status != GradingTemplate.ApprovalStatus.FOR_APPROVAL
                and TemplateGovernanceWorkflowService.user_has_stage_role(
                    user=request.user,
                    stage_code=TemplateGovernanceWorkflowService.STAGE_PUBLISH,
                    tenant_id=row.tenant_id,
                )
                and (
                    TemplateGovernanceWorkflowService.allow_same_user_review_publish(tenant_id=row.tenant_id)
                    or row.approval_reviewed_by_id != request.user.id
                )
            )
            row.can_hotfix_request = (
                PermissionService.has_permission(
                    request.user,
                    "template_hotfixes.create",
                    tenant_id=row.tenant_id,
                    campus_id=current_campus_id,
                )
                and row.is_published
                and TemplateGovernanceWorkflowService.user_has_stage_role(
                    user=request.user,
                    stage_code=TemplateGovernanceWorkflowService.STAGE_HOTFIX_REQUEST,
                    tenant_id=row.tenant_id,
                )
            )
    context = {
        "q": q,
        "published": request.GET.get("published", ""),
        "approval_status": approval_status,
        "approval_status_choices": GradingTemplate.ApprovalStatus.choices,
        "involved_personalities": TemplateHotfixService.involved_personalities(),
    }
    context.update(split_pages)
    _with_inactive_record_metadata(request, context, model_key="grading_template")
    context.update(_scope_context(request))
    return render(request, "admin_portal/grading/template_list.html", context)


@portal_required("ADMIN")
@permission_required("grading_templates.read")
def grading_template_structure_view(request, template_id: int):
    template = get_object_or_404(AdminScopeService.scoped_grading_templates(request), id=template_id)
    template = (
        GradingTemplate.objects.filter(id=template.id)
        .select_related("tenant", "published_by")
        .prefetch_related(
            "visible_departments",
            Prefetch(
                "periods",
                queryset=GradingTemplatePeriod.objects.filter(is_active=True)
                .order_by("sequence_no", "id")
                .prefetch_related(
                    Prefetch(
                        "components",
                        queryset=GradingTemplateComponent.objects.filter(is_active=True)
                        .order_by("sort_order", "id")
                        .prefetch_related(
                            Prefetch(
                                "subcomponents",
                                queryset=GradingTemplateSubcomponent.objects.filter(is_active=True)
                                .order_by("sort_order", "id")
                                .prefetch_related(
                                    Prefetch(
                                        "details",
                                        queryset=GradingTemplateDetail.objects.filter(is_active=True).order_by(
                                            "sort_order", "id"
                                        ),
                                    )
                                ),
                            )
                        ),
                    )
                ),
            )
        )
        .first()
    )
    if not template:
        return _redirect_back_or_default(request, "admin_portal:grading_template_list")

    period_rows = []
    for period in template.periods.all():
        component_rows = []
        component_total = Decimal("0")
        for component in period.components.all():
            component_weight = Decimal(component.weight_percentage or 0)
            component_total += component_weight

            subcomponent_rows = []
            subcomponent_total = None
            subcomponents = list(component.subcomponents.all())
            if subcomponents:
                subcomponent_total = Decimal("0")
                for subcomponent in subcomponents:
                    sub_weight = Decimal(subcomponent.weight_percentage or 0)
                    subcomponent_total += sub_weight

                    detail_rows = []
                    detail_total = None
                    details = list(subcomponent.details.all())
                    if details:
                        detail_total = Decimal("0")
                        for detail in details:
                            detail_weight = Decimal(detail.weight_percentage or 0)
                            detail_total += detail_weight
                            detail_rows.append({"row": detail, "weight": detail_weight})

                    subcomponent_rows.append(
                        {
                            "row": subcomponent,
                            "weight": sub_weight,
                            "details": detail_rows,
                            "detail_total": detail_total,
                            "detail_total_ok": (
                                detail_total is None
                                or detail_total == Decimal("100")
                                or subcomponent.detail_computation_mode == DetailComputationMode.AVERAGE_ACTIVITIES
                            ),
                        }
                    )

            component_rows.append(
                {
                    "row": component,
                    "weight": component_weight,
                    "subcomponents": subcomponent_rows,
                    "subcomponent_total": subcomponent_total,
                    "subcomponent_total_ok": subcomponent_total is None or subcomponent_total == Decimal("100"),
                }
            )

        period_rows.append(
            {
                "row": period,
                "components": component_rows,
                "component_total": component_total,
                "component_total_ok": component_total == Decimal("100"),
            }
        )

    validation_errors = GradingTemplateService.validate_publishable(template)
    context = {
        "template_obj": template,
        "period_rows": period_rows,
        "validation_errors": validation_errors,
    }
    context.update(_scope_context(request))
    return render(request, "admin_portal/grading/template_structure_preview.html", context)


@portal_required("ADMIN")
@permission_required("grading_templates.read")
def grading_template_calculator_view(request):
    template_queryset = GradingTemplateTestingCalculatorService.prefetch_templates(
        AdminScopeService.scoped_grading_templates(request).filter(is_active=True).select_related("tenant")
    )
    bound_data = request.POST if request.method == "POST" else (request.GET if request.GET else None)
    form = GradingTemplateTestingCalculatorForm(bound_data, template_queryset=template_queryset)
    _style_form(form)

    selected_template = None
    calculation = None
    if form.is_bound and form.is_valid():
        selected_template = template_queryset.filter(id=form.cleaned_data["grading_template"].id).first()
        if selected_template:
            calculation = GradingTemplateTestingCalculatorService.build_calculation(
                template=selected_template,
                raw_inputs=request.POST if request.method == "POST" else None,
                default_sample=Decimal(form.cleaned_data["sample_value"]),
            )
            if calculation["input_errors"]:
                messages.warning(
                    request,
                    "Some sample rows had invalid percentages, so TeacherMate+ temporarily used the default sample value for those rows.",
                )

    context = {
        "title": "Grading Template Testing Calculator",
        "form": form,
        "selected_template": selected_template,
        "calculation": calculation,
        "usage_notes": [
            "This tool is read-only. It does not create grades, activities, or student records.",
            "Enter sample raw score and total score values at the lowest active level of the selected template.",
            "TeacherMate+ will first convert raw score to computed percentage, then roll the result upward into component, period, and final grades.",
            "Period grades follow the same current TeacherMate+ computation logic used by the official grading engine.",
            "The final-grade section uses the matched active tenant grading profile for this template. If no active profile matches, it shows the active-period average fallback.",
        ],
    }
    context.update(_scope_context(request))
    return render(request, "admin_portal/grading/template_testing_calculator.html", context)


@portal_required("ADMIN")
@permission_required("grading_templates.read")
def grading_template_builder_view(request, template_id: int):
    template = get_object_or_404(AdminScopeService.scoped_grading_templates(request), id=template_id)
    template = (
        GradingTemplate.objects.filter(id=template.id)
        .select_related("tenant", "published_by", "approval_requested_by", "approval_reviewed_by")
        .prefetch_related(
            "visible_departments",
            Prefetch(
                "periods",
                queryset=GradingTemplatePeriod.objects.order_by("sequence_no", "id").prefetch_related(
                    Prefetch(
                        "components",
                        queryset=GradingTemplateComponent.objects.filter(is_active=True).order_by("sort_order", "id").prefetch_related(
                            Prefetch(
                                "subcomponents",
                                queryset=GradingTemplateSubcomponent.objects.filter(is_active=True).order_by("sort_order", "id").prefetch_related(
                                    Prefetch(
                                        "details",
                                        queryset=GradingTemplateDetail.objects.filter(is_active=True).order_by("sort_order", "id"),
                                    )
                                ),
                            )
                        ),
                    )
                ),
            )
        )
        .first()
    )
    if not template:
        return _redirect_back_or_default(request, "admin_portal:grading_template_list")

    period_rows = []
    for period in template.periods.all():
        component_rows = []
        for component in period.components.all():
            subcomponent_rows = []
            for subcomponent in component.subcomponents.all():
                subcomponent_rows.append(
                    {
                        "row": subcomponent,
                        "details": list(subcomponent.details.all()),
                    }
                )
            component_rows.append(
                {
                    "row": component,
                    "subcomponents": subcomponent_rows,
                }
            )
        period_rows.append({"row": period, "components": component_rows})

    context = {
        "template_obj": template,
        "period_rows": period_rows,
        "is_structurally_editable": GradingTemplateService.is_structurally_editable(template),
        "structural_lock_message": GradingTemplateService.STRUCTURAL_LOCK_MESSAGE,
    }
    context.update(_scope_context(request))
    return render(request, "admin_portal/grading/template_builder.html", context)


@portal_required("ADMIN")
@permission_required("grading_templates.create")
def grading_template_create_view(request):
    form = GradingTemplateForm(
        request.POST or None,
        tenant_queryset=AdminScopeService.scoped_tenants(request),
        department_queryset=AdminScopeService.active_scoped_departments(request),
    )
    _style_form(form)
    if request.method == "POST" and form.is_valid():
        stage_response = _ensure_template_workflow_stage_or_forbidden(
            request,
            tenant_id=form.cleaned_data["tenant"].id,
            stage_code=TemplateGovernanceWorkflowService.STAGE_DRAFT,
            back_route="admin_portal:grading_template_list",
        )
        if stage_response:
            return stage_response
        row = form.save()
        AuditService.log_event(
            action="CREATE",
            portal="ADMIN",
            entity_type="GradingTemplate",
            entity_id=row.id,
            actor=request.user,
            after_data=model_before_after(row),
            request=request,
        )
        messages.success(request, "Grading template created.")
        return _redirect_back_or_default(request, "admin_portal:grading_template_list")
    context = {
        "form": form,
        "title": "Create Grading Template",
        "form_extra_template": "admin_portal/grading/template_period_code_reference.html",
        "template_obj": None,
        "template_periods": [],
    }
    context.update(_scope_context(request))
    return render(request, "admin_portal/shared/form_page.html", context)


@portal_required("ADMIN")
@permission_required("grading_templates.update")
def grading_template_update_view(request, template_id: int):
    row = get_object_or_404(AdminScopeService.scoped_grading_templates(request), id=template_id)
    locked_response = _ensure_template_draft_access_or_forbidden(request, row)
    if locked_response:
        return locked_response
    before = model_before_after(row)
    form = GradingTemplateForm(
        request.POST or None,
        instance=row,
        tenant_queryset=AdminScopeService.scoped_tenants(request),
        department_queryset=AdminScopeService.active_scoped_departments(request),
    )
    _style_form(form)
    if request.method == "POST" and form.is_valid():
        row = form.save()
        if not row.is_published and row.approval_status != GradingTemplate.ApprovalStatus.DRAFT:
            row.approval_status = GradingTemplate.ApprovalStatus.DRAFT
            row.approval_requested_by = None
            row.approval_requested_at = None
            row.approval_reviewed_by = None
            row.approval_reviewed_at = None
            row.approval_remarks = None
            row.save(
                update_fields=[
                    "approval_status",
                    "approval_requested_by",
                    "approval_requested_at",
                    "approval_reviewed_by",
                    "approval_reviewed_at",
                    "approval_remarks",
                    "updated_at",
                ]
            )
        AuditService.log_event(
            action="UPDATE",
            portal="ADMIN",
            entity_type="GradingTemplate",
            entity_id=row.id,
            actor=request.user,
            before_data=before,
            after_data=model_before_after(row),
            request=request,
        )
        if row.is_published:
            messages.warning(
                request,
                "Published template updated. Create a hotfix request so changes are applied with approval and scope control.",
            )
        else:
            messages.success(request, "Grading template updated.")
        return _redirect_back_or_default(request, "admin_portal:grading_template_list")
    context = {
        "form": form,
        "title": f"Edit Grading Template: {row.code}",
        "form_extra_template": "admin_portal/grading/template_period_code_reference.html",
        "template_obj": row,
        "template_periods": list(row.periods.order_by("sequence_no", "id")),
    }
    context.update(_scope_context(request))
    return render(request, "admin_portal/shared/form_page.html", context)


@portal_required("ADMIN")
@permission_required("grading_templates.create")
def grading_template_duplicate_view(request, template_id: int):
    if request.method != "POST":
        return HttpResponseForbidden("Invalid method.")
    source = get_object_or_404(AdminScopeService.maintenance_scoped_grading_templates(request), id=template_id)
    stage_response = _ensure_template_workflow_stage_or_forbidden(
        request,
        tenant_id=source.tenant_id,
        stage_code=TemplateGovernanceWorkflowService.STAGE_DRAFT,
        back_route="admin_portal:grading_template_list",
    )
    if stage_response:
        return stage_response

    duplicate, counts = GradingTemplateDuplicationService.duplicate_template(source=source)
    AuditService.log_event(
        action="DUPLICATE",
        portal="ADMIN",
        entity_type="GradingTemplate",
        entity_id=duplicate.id,
        actor=request.user,
        tenant=duplicate.tenant,
        after_data=model_before_after(duplicate),
        request=request,
        metadata={
            "source_template_id": source.id,
            "source_template_code": source.code,
            "duplicated_counts": counts,
            "duplicate_status": "DRAFT",
        },
    )
    messages.success(
        request,
        (
            f"Template {source.code} duplicated as {duplicate.code}. "
            "The copy is unpublished and in Draft status."
        ),
    )
    return redirect("admin_portal:grading_template_builder", template_id=duplicate.id)


@portal_required("ADMIN")
@permission_required("grading_templates.publish")
def grading_template_publish_view(request, template_id: int):
    if request.method != "POST":
        return HttpResponseForbidden("Invalid method.")
    row = get_object_or_404(AdminScopeService.scoped_grading_templates(request), id=template_id)
    before = model_before_after(row)
    try:
        TemplateGovernanceWorkflowService.ensure_can_publish_template(template=row, actor=request.user)
        GradingTemplateService.publish(template=row, actor=request.user)
    except ValidationError as exc:
        if hasattr(exc, "messages"):
            for msg in exc.messages:
                messages.error(request, msg)
        else:
            messages.error(request, str(exc))
        return _redirect_back_or_default(request, "admin_portal:grading_template_list")
    AuditService.log_event(
        action="PUBLISH",
        portal="ADMIN",
        entity_type="GradingTemplate",
        entity_id=row.id,
        actor=request.user,
        before_data=before,
        after_data=model_before_after(row),
        request=request,
    )
    messages.success(request, f"Template {row.code} published successfully.")
    return _redirect_back_or_default(request, "admin_portal:grading_template_list")


@portal_required("ADMIN")
@permission_required("grading_templates.submit_for_approval")
def grading_template_submit_for_approval_view(request, template_id: int):
    row = get_object_or_404(AdminScopeService.scoped_grading_templates(request), id=template_id)
    if row.is_published:
        messages.error(request, "Published templates are already active. Use hotfix workflow for changes.")
        return _redirect_back_or_default(request, "admin_portal:grading_template_list")

    form = GradingTemplateApprovalSubmitForm(request.POST or None)
    _style_form(form)
    if request.method == "POST" and form.is_valid():
        before = model_before_after(row)
        try:
            TemplateGovernanceWorkflowService.ensure_user_can_perform_stage(
                user=request.user,
                stage_code=TemplateGovernanceWorkflowService.STAGE_SUBMIT_FOR_APPROVAL,
                tenant_id=row.tenant_id,
            )
            GradingTemplateService.submit_for_approval(
                template=row,
                actor=request.user,
                remarks=form.cleaned_data.get("remarks"),
            )
        except ValidationError as exc:
            if hasattr(exc, "messages"):
                for msg in exc.messages:
                    messages.error(request, msg)
            else:
                messages.error(request, str(exc))
            return _redirect_back_or_default(request, "admin_portal:grading_template_list")

        AuditService.log_event(
            action="SUBMIT",
            portal="ADMIN",
            entity_type="GradingTemplateApproval",
            entity_id=row.id,
            actor=request.user,
            before_data=before,
            after_data=model_before_after(row),
            request=request,
            metadata={"workflow": "TEMPLATE_APPROVAL"},
        )
        messages.success(request, f"Template {row.code} submitted for approval.")
        return _redirect_back_or_default(request, "admin_portal:grading_template_list")

    context = {"form": form, "title": f"Submit Template For Approval: {row.code}"}
    context.update(_scope_context(request))
    return render(request, "admin_portal/shared/form_page.html", context)


@portal_required("ADMIN")
@permission_required("grading_templates.approve")
def grading_template_review_approval_view(request, template_id: int):
    row = get_object_or_404(AdminScopeService.scoped_grading_templates(request), id=template_id)
    form = GradingTemplateApprovalReviewForm(request.POST or None)
    _style_form(form)
    if request.method == "POST" and form.is_valid():
        before = model_before_after(row)
        decision = form.cleaned_data["decision"]
        approve = decision == GradingTemplateApprovalReviewForm.Decision.APPROVE
        try:
            TemplateGovernanceWorkflowService.ensure_can_review_template(template=row, actor=request.user)
            GradingTemplateService.review_approval(
                template=row,
                actor=request.user,
                approve=approve,
                remarks=form.cleaned_data.get("remarks"),
            )
        except ValidationError as exc:
            if hasattr(exc, "messages"):
                for msg in exc.messages:
                    messages.error(request, msg)
            else:
                messages.error(request, str(exc))
            return _redirect_back_or_default(request, "admin_portal:grading_template_list")

        AuditService.log_event(
            action="APPROVE" if approve else "REJECT",
            portal="ADMIN",
            entity_type="GradingTemplateApproval",
            entity_id=row.id,
            actor=request.user,
            before_data=before,
            after_data=model_before_after(row),
            request=request,
            metadata={"workflow": "TEMPLATE_APPROVAL"},
        )
        row.refresh_from_db()
        next_step = TemplateGovernanceWorkflowService.get_current_approval_step(template=row)
        if approve and row.approval_status == GradingTemplate.ApprovalStatus.FOR_APPROVAL and next_step:
            messages.success(
                request,
                f"Template {row.code} advanced to the next workflow step: {next_step.step_label}.",
            )
        else:
            messages.success(
                request,
                f"Template {row.code} {'approved' if approve else 'rejected'} successfully.",
            )
        return _redirect_back_or_default(request, "admin_portal:grading_template_list")

    approval_workflow = TemplateGovernanceWorkflowService.get_pending_approval_workflow(template=row)
    context = {
        "form": form,
        "title": f"Review Template Approval: {row.code}",
        "template_obj": row,
        "approval_workflow": approval_workflow,
        "approval_steps": list(approval_workflow.steps.order_by("step_no")) if approval_workflow else [],
        "current_step": TemplateGovernanceWorkflowService.get_current_approval_step(template=row),
        "involved_personalities": TemplateHotfixService.involved_personalities(),
    }
    context.update(_scope_context(request))
    return render(request, "admin_portal/grading/template_approval_review.html", context)


@portal_required("ADMIN")
@permission_required("template_hotfixes.read")
def template_hotfix_list_view(request):
    queryset = AdminScopeService.scoped_template_hotfix_requests(request)
    if request.GET.get("template_id"):
        queryset = queryset.filter(template_id=request.GET.get("template_id"))
    if request.GET.get("status"):
        queryset = queryset.filter(status=request.GET.get("status"))
    q = request.GET.get("q", "").strip()
    if q:
        queryset = queryset.filter(
            Q(template__code__icontains=q)
            | Q(template__name__icontains=q)
            | Q(requested_by_user__username__icontains=q)
        )
    page_obj = _get_page(request, queryset)
    current_campus_id = getattr(request, "scope", {}).get("campus_id")
    for row in page_obj:
        current_hotfix_step = TemplateGovernanceWorkflowService.get_current_hotfix_step(hotfix_request=row)
        row.current_hotfix_step = current_hotfix_step
        row.current_hotfix_step_label = current_hotfix_step.step_label if current_hotfix_step else ""
        row.can_review_workflow = (
            PermissionService.has_permission(
                request.user,
                "template_hotfixes.review",
                tenant_id=row.tenant_id,
                campus_id=current_campus_id,
            )
            and row.status == TemplateHotfixRequest.Status.PENDING
            and TemplateGovernanceWorkflowService.user_can_take_hotfix_step(
                hotfix_request=row,
                actor=request.user,
            )
        )
    context = {
        "page_obj": page_obj,
        "templates": AdminScopeService.scoped_grading_templates(request),
        "q": q,
        "status": request.GET.get("status", ""),
        "involved_personalities": TemplateHotfixService.involved_personalities(),
    }
    context.update(_scope_context(request))
    return render(request, "admin_portal/grading/template_hotfix_list.html", context)


@portal_required("ADMIN")
@permission_required("template_hotfixes.create")
def template_hotfix_create_view(request, template_id: int):
    template = get_object_or_404(AdminScopeService.scoped_grading_templates(request), id=template_id)
    if not template.is_published:
        messages.error(request, "Only published templates can use the hotfix workflow.")
        return _redirect_back_or_default(request, "admin_portal:grading_template_list")

    scoped_offerings = AdminScopeService.scoped_course_offerings(request).filter(
        tenant_id=template.tenant_id,
        status=CourseOffering.Status.OPEN,
        is_active=True,
    ).select_related(
        "course",
        "section",
        "academic_year",
        "term",
        "campus",
    ).order_by(
        "course__title",
        "course__code",
        "section__code",
        "academic_year__code",
        "term__sequence_no",
        "id",
    )
    form = TemplateHotfixRequestForm(request.POST or None, offering_queryset=scoped_offerings)
    _style_form(form)
    if request.method == "POST" and form.is_valid():
        selected_offerings = [row.id for row in form.cleaned_data.get("selected_offerings", [])]
        try:
            TemplateGovernanceWorkflowService.ensure_user_can_perform_stage(
                user=request.user,
                stage_code=TemplateGovernanceWorkflowService.STAGE_HOTFIX_REQUEST,
                tenant_id=template.tenant_id,
            )
            hotfix = TemplateHotfixService.create_request(
                template=template,
                requested_by=request.user,
                apply_mode=form.cleaned_data["apply_mode"],
                justification=form.cleaned_data["justification"],
                selected_offering_ids=selected_offerings,
            )
        except ValidationError as exc:
            if hasattr(exc, "messages"):
                for msg in exc.messages:
                    messages.error(request, msg)
            else:
                messages.error(request, str(exc))
            return _redirect_back_or_default(request, "admin_portal:grading_template_list")

        AuditService.log_event(
            action="CREATE",
            portal="ADMIN",
            entity_type="TemplateHotfixRequest",
            entity_id=hotfix.id,
            actor=request.user,
            tenant=template.tenant,
            after_data=model_before_after(hotfix),
            request=request,
            metadata={"workflow": "TEMPLATE_HOTFIX"},
        )
        messages.success(request, f"Hotfix request created for template {template.code}.")
        return _redirect_back_or_default(request, "admin_portal:template_hotfix_list")

    selected_ids = {
        str(value)
        for value in (
            request.POST.getlist("selected_offerings")
            if request.method == "POST"
            else form.initial.get("selected_offerings", [])
        )
    }
    offering_cards = [
        {
            "id": row.id,
            "title": row.course.title,
            "course_code": row.course.code,
            "section_code": row.section.code,
            "academic_year_code": row.academic_year.code,
            "term_code": row.term.code,
            "campus_code": row.campus.code if row.campus_id else "",
            "checked": str(row.id) in selected_ids,
        }
        for row in scoped_offerings
    ]
    context = {
        "form": form,
        "title": f"Create Hotfix Request: {template.code}",
        "template_obj": template,
        "offering_cards": offering_cards,
    }
    context.update(_scope_context(request))
    return render(request, "admin_portal/grading/template_hotfix_create.html", context)


@portal_required("ADMIN")
@permission_required("template_hotfixes.review")
def template_hotfix_review_view(request, hotfix_id: int):
    hotfix = get_object_or_404(AdminScopeService.scoped_template_hotfix_requests(request), id=hotfix_id)
    current_step = TemplateGovernanceWorkflowService.get_current_hotfix_step(hotfix_request=hotfix)
    is_apply_step = _is_hotfix_apply_step(hotfix, current_step)
    impact_preview = _template_hotfix_impact_preview(hotfix)
    form = TemplateHotfixReviewForm(request.POST or None)
    _style_form(form)
    if request.method == "POST" and form.is_valid():
        before = model_before_after(hotfix)
        approve = form.cleaned_data["decision"] == TemplateHotfixReviewForm.Decision.APPROVE
        if approve and is_apply_step and (form.cleaned_data.get("confirmation_phrase") or "").strip() != HOTFIX_APPLY_CONFIRMATION:
            form.add_error("confirmation_phrase", f"Type {HOTFIX_APPLY_CONFIRMATION} to apply this hotfix.")
        if form.errors:
            context = {
                "form": form,
                "title": f"Review Hotfix Request #{hotfix.id} ({hotfix.template.code})",
                "hotfix": hotfix,
                "workflow_steps": list(hotfix.workflow_steps.order_by("step_no")) if hotfix.workflow_steps.exists() else [],
                "current_step": current_step,
                "is_apply_step": is_apply_step,
                "hotfix_apply_confirmation": HOTFIX_APPLY_CONFIRMATION,
                "impact_preview": impact_preview,
                "involved_personalities": TemplateHotfixService.involved_personalities(),
            }
            context.update(_scope_context(request))
            return render(request, "admin_portal/grading/template_hotfix_review.html", context)
        try:
            TemplateGovernanceWorkflowService.ensure_can_apply_hotfix(
                hotfix_request=hotfix,
                actor=request.user,
            )
            TemplateHotfixService.review_and_apply(
                hotfix_request=hotfix,
                reviewer=request.user,
                approve=approve,
                review_remarks=form.cleaned_data.get("review_remarks"),
            )
        except ValidationError as exc:
            messages.error(request, str(exc))
            return _redirect_back_or_default(request, "admin_portal:template_hotfix_list")

        AuditService.log_event(
            action="APPROVE" if approve else "REJECT",
            portal="ADMIN",
            entity_type="TemplateHotfixRequest",
            entity_id=hotfix.id,
            actor=request.user,
            before_data=before,
            after_data=model_before_after(hotfix),
            request=request,
            metadata={
                "critical_action": approve and is_apply_step,
                "workflow": "TEMPLATE_HOTFIX",
                "reason": (form.cleaned_data.get("review_remarks") or "").strip(),
                "confirmation_required": approve and is_apply_step,
                "confirmation_phrase": HOTFIX_APPLY_CONFIRMATION if approve and is_apply_step else "",
                "apply_mode": hotfix.apply_mode,
                "status": hotfix.status,
                "impact_summary": impact_preview,
            },
        )
        hotfix.refresh_from_db()
        next_step = TemplateGovernanceWorkflowService.get_current_hotfix_step(hotfix_request=hotfix)
        if approve and hotfix.status == TemplateHotfixRequest.Status.PENDING and next_step:
            messages.success(
                request,
                f"Hotfix request #{hotfix.id} advanced to the next workflow step: {next_step.step_label}.",
            )
        else:
            messages.success(
                request,
                f"Hotfix request #{hotfix.id} {'approved and applied' if approve else 'rejected'}.",
            )
        return _redirect_back_or_default(request, "admin_portal:template_hotfix_list")

    context = {
        "form": form,
        "title": f"Review Hotfix Request #{hotfix.id} ({hotfix.template.code})",
        "hotfix": hotfix,
        "workflow_steps": list(hotfix.workflow_steps.order_by("step_no")) if hotfix.workflow_steps.exists() else [],
        "current_step": current_step,
        "is_apply_step": is_apply_step,
        "hotfix_apply_confirmation": HOTFIX_APPLY_CONFIRMATION,
        "impact_preview": impact_preview,
        "involved_personalities": TemplateHotfixService.involved_personalities(),
    }
    context.update(_scope_context(request))
    return render(request, "admin_portal/grading/template_hotfix_review.html", context)


@portal_required("ADMIN")
@permission_required("template_periods.read")
def template_period_list_view(request):
    queryset = AdminScopeService.maintenance_scoped_template_periods(request)
    selected_template_id = request.GET.get("template_id", "").strip()
    selected_template_id_int = _safe_int(selected_template_id)
    if selected_template_id_int:
        queryset = queryset.filter(template_id=selected_template_id_int)
    q = request.GET.get("q", "").strip()
    if q:
        queryset = queryset.filter(Q(code__icontains=q) | Q(name__icontains=q) | Q(template__name__icontains=q))
    context = {
        "q": q,
        "selected_template_id": selected_template_id,
    }
    context.update(_active_inactive_pages(request, queryset))
    _with_inactive_record_metadata(request, context, model_key="template_period")
    context.update(_scope_context(request))
    context["templates"] = AdminScopeService.maintenance_scoped_grading_templates(request)
    return render(request, "admin_portal/grading/period_list.html", context)


@portal_required("ADMIN")
@permission_required("template_periods.create")
def template_period_create_view(request):
    template_qs = AdminScopeService.scoped_grading_templates(request)
    requested_template_id = _safe_int(request.GET.get("template_id"))
    selected_template = None
    if requested_template_id:
        selected_template = template_qs.filter(id=requested_template_id).first()
        if selected_template:
            locked_response = _ensure_template_draft_access_or_forbidden(request, selected_template)
            if locked_response:
                return locked_response
            template_qs = template_qs.filter(id=selected_template.id)
    form = GradingTemplatePeriodForm(request.POST or None, template_queryset=template_qs)
    if selected_template and request.method == "GET":
        form.fields["template"].initial = selected_template.id
    _style_form(form)
    if request.method == "POST" and form.is_valid():
        parent_template = form.cleaned_data["template"]
        locked_response = _ensure_template_draft_access_or_forbidden(request, parent_template)
        if locked_response:
            return locked_response
        row = form.save()
        AuditService.log_event(
            action="CREATE",
            portal="ADMIN",
            entity_type="GradingTemplatePeriod",
            entity_id=row.id,
            actor=request.user,
            tenant=row.template.tenant,
            after_data=model_before_after(row),
            request=request,
        )
        messages.success(request, "Template period created.")
        return redirect(f"{reverse('admin_portal:template_period_list')}?template_id={row.template_id}")
    context = {
        "form": form,
        "title": f"Create Template Period{' - ' + (selected_template.name or selected_template.code) if selected_template else ''}",
    }
    context.update(_scope_context(request))
    return render(request, "admin_portal/shared/form_page.html", context)


@portal_required("ADMIN")
@permission_required("template_periods.update")
def template_period_update_view(request, period_id: int):
    row = get_object_or_404(AdminScopeService.scoped_template_periods(request), id=period_id)
    locked_response = _ensure_template_draft_access_or_forbidden(request, row.template)
    if locked_response:
        return locked_response
    before = model_before_after(row)
    form = GradingTemplatePeriodForm(
        request.POST or None,
        instance=row,
        template_queryset=AdminScopeService.scoped_grading_templates(request),
    )
    _style_form(form)
    if request.method == "POST" and form.is_valid():
        selected_template = form.cleaned_data["template"]
        locked_response = _ensure_template_draft_access_or_forbidden(request, selected_template)
        if locked_response:
            return locked_response
        row = form.save()
        AuditService.log_event(
            action="UPDATE",
            portal="ADMIN",
            entity_type="GradingTemplatePeriod",
            entity_id=row.id,
            actor=request.user,
            tenant=row.template.tenant,
            before_data=before,
            after_data=model_before_after(row),
            request=request,
        )
        messages.success(request, "Template period updated.")
        return _redirect_back_or_default(request, "admin_portal:template_period_list")
    context = {"form": form, "title": f"Edit Template Period: {row.name or row.code}"}
    context.update(_scope_context(request))
    return render(request, "admin_portal/shared/form_page.html", context)


@portal_required("ADMIN")
@permission_required("template_components.read")
def template_component_list_view(request):
    queryset = AdminScopeService.maintenance_scoped_template_components(request)
    selected_template_id = _safe_int(request.GET.get("template_id"))
    selected_period_id = _safe_int(request.GET.get("period_id"))
    if selected_template_id:
        queryset = queryset.filter(template_period__template_id=selected_template_id)
    if selected_period_id:
        queryset = queryset.filter(template_period_id=selected_period_id)
    q = request.GET.get("q", "").strip()
    if q:
        queryset = queryset.filter(
            Q(code__icontains=q)
            | Q(name__icontains=q)
            | Q(template_period__code__icontains=q)
            | Q(template_period__template__name__icontains=q)
        )
    context = {
        "q": q,
        "selected_template_id": str(selected_template_id or ""),
        "selected_period_id": str(selected_period_id or ""),
    }
    builder_template_id = selected_template_id
    if not builder_template_id and selected_period_id:
        builder_template_id = (
            AdminScopeService.maintenance_scoped_template_periods(request)
            .filter(id=selected_period_id)
            .values_list("template_id", flat=True)
            .first()
        )
    context["builder_template_id"] = str(builder_template_id or "")
    context.update(_active_inactive_pages(request, queryset))
    _with_inactive_record_metadata(request, context, model_key="template_component")
    context.update(_scope_context(request))
    period_qs = AdminScopeService.maintenance_scoped_template_periods(request)
    if selected_template_id:
        period_qs = period_qs.filter(template_id=selected_template_id)
    context["periods"] = period_qs
    context["templates"] = AdminScopeService.maintenance_scoped_grading_templates(request)
    return render(request, "admin_portal/grading/component_list.html", context)


@portal_required("ADMIN")
@permission_required("template_components.create")
def template_component_create_view(request):
    period_qs = AdminScopeService.scoped_template_periods(request)
    requested_template_id = _safe_int(request.GET.get("template_id"))
    requested_period_id = _safe_int(request.GET.get("period_id"))
    selected_period = None
    if requested_template_id:
        period_qs = period_qs.filter(template_id=requested_template_id)
    if requested_period_id:
        selected_period = period_qs.filter(id=requested_period_id).first()
        if selected_period:
            locked_response = _ensure_template_draft_access_or_forbidden(request, selected_period.template)
            if locked_response:
                return locked_response
            period_qs = period_qs.filter(id=selected_period.id)
    form = GradingTemplateComponentForm(request.POST or None, period_queryset=period_qs)
    if selected_period and request.method == "GET":
        form.fields["template_period"].initial = selected_period.id
    _style_form(form)
    if request.method == "POST" and form.is_valid():
        parent_template = form.cleaned_data["template_period"].template
        locked_response = _ensure_template_draft_access_or_forbidden(request, parent_template)
        if locked_response:
            return locked_response
        row = form.save()
        AuditService.log_event(
            action="CREATE",
            portal="ADMIN",
            entity_type="GradingTemplateComponent",
            entity_id=row.id,
            actor=request.user,
            tenant=parent_template.tenant,
            after_data=model_before_after(row),
            request=request,
        )
        messages.success(request, "Template component created.")
        return redirect(
            f"{reverse('admin_portal:template_component_list')}?template_id={row.template_period.template_id}&period_id={row.template_period_id}"
        )
    title_suffix = ""
    if selected_period:
        title_suffix = f" - {(selected_period.template.name or selected_period.template.code)} / {(selected_period.name or selected_period.code)}"
    context = {"form": form, "title": f"Create Template Component{title_suffix}"}
    context.update(_scope_context(request))
    return render(request, "admin_portal/shared/form_page.html", context)


@portal_required("ADMIN")
@permission_required("template_components.update")
def template_component_update_view(request, component_id: int):
    row = get_object_or_404(AdminScopeService.scoped_template_components(request), id=component_id)
    locked_response = _ensure_template_draft_access_or_forbidden(request, row.template_period.template)
    if locked_response:
        return locked_response
    before = model_before_after(row)
    form = GradingTemplateComponentForm(
        request.POST or None,
        instance=row,
        period_queryset=AdminScopeService.scoped_template_periods(request),
    )
    _style_form(form)
    if request.method == "POST" and form.is_valid():
        selected_template = form.cleaned_data["template_period"].template
        locked_response = _ensure_template_draft_access_or_forbidden(request, selected_template)
        if locked_response:
            return locked_response
        row = form.save()
        AuditService.log_event(
            action="UPDATE",
            portal="ADMIN",
            entity_type="GradingTemplateComponent",
            entity_id=row.id,
            actor=request.user,
            tenant=selected_template.tenant,
            before_data=before,
            after_data=model_before_after(row),
            request=request,
        )
        messages.success(request, "Template component updated.")
        return _redirect_back_or_default(request, "admin_portal:template_component_list")
    context = {"form": form, "title": f"Edit Template Component: {row.name or row.code}"}
    context.update(_scope_context(request))
    return render(request, "admin_portal/shared/form_page.html", context)


@portal_required("ADMIN")
@permission_required("template_components.update")
def template_component_delete_view(request, component_id: int):
    if request.method != "POST":
        return HttpResponseForbidden("Invalid method.")
    row = get_object_or_404(AdminScopeService.scoped_template_components(request), id=component_id)
    locked_response = _ensure_template_draft_access_or_forbidden(request, row.template_period.template)
    if locked_response:
        return locked_response

    before = model_before_after(row)
    if not row.is_active:
        messages.info(request, f"Component {row.name or row.code} is already inactive.")
        return _redirect_back_or_default(request, "admin_portal:template_component_list")

    row.is_active = False
    row.save(update_fields=["is_active", "updated_at"])
    row.subcomponents.filter(is_active=True).update(is_active=False, updated_at=timezone.now())
    GradingTemplateDetail.objects.filter(
        template_subcomponent__template_component=row,
        is_active=True,
    ).update(is_active=False, updated_at=timezone.now())

    AuditService.log_event(
        action="DELETE",
        portal="ADMIN",
        entity_type="GradingTemplateComponent",
        entity_id=row.id,
        actor=request.user,
        tenant=row.template_period.template.tenant,
        before_data=before,
        after_data=model_before_after(row),
        metadata={
            "delete_mode": "SOFT_DELETE",
            "deactivated_subcomponents": row.subcomponents.count(),
        },
        request=request,
    )
    messages.success(request, f"Component {row.name or row.code} deleted (soft delete).")
    return _redirect_back_or_default(request, "admin_portal:template_component_list")


@portal_required("ADMIN")
@permission_required("template_subcomponents.read")
def template_subcomponent_list_view(request):
    queryset = AdminScopeService.maintenance_scoped_template_subcomponents(request)
    selected_component_id = _safe_int(request.GET.get("component_id"))
    selected_period_id = _safe_int(request.GET.get("period_id"))
    selected_template_id = _safe_int(request.GET.get("template_id"))
    if selected_template_id:
        queryset = queryset.filter(template_component__template_period__template_id=selected_template_id)
    if selected_period_id:
        queryset = queryset.filter(template_component__template_period_id=selected_period_id)
    if selected_component_id:
        queryset = queryset.filter(template_component_id=selected_component_id)
    q = request.GET.get("q", "").strip()
    if q:
        queryset = queryset.filter(
            Q(code__icontains=q)
            | Q(name__icontains=q)
            | Q(template_component__code__icontains=q)
            | Q(template_component__template_period__template__name__icontains=q)
        )
    context = {
        "q": q,
        "selected_component_id": str(selected_component_id or ""),
        "selected_period_id": str(selected_period_id or ""),
        "selected_template_id": str(selected_template_id or ""),
    }
    builder_template_id = selected_template_id
    if not builder_template_id and selected_period_id:
        builder_template_id = (
            AdminScopeService.maintenance_scoped_template_periods(request)
            .filter(id=selected_period_id)
            .values_list("template_id", flat=True)
            .first()
        )
    if not builder_template_id and selected_component_id:
        builder_template_id = (
            AdminScopeService.maintenance_scoped_template_components(request)
            .filter(id=selected_component_id)
            .values_list("template_period__template_id", flat=True)
            .first()
        )
    context["builder_template_id"] = str(builder_template_id or "")
    context.update(_active_inactive_pages(request, queryset))
    _with_inactive_record_metadata(request, context, model_key="template_subcomponent")
    context.update(_scope_context(request))
    component_qs = AdminScopeService.maintenance_scoped_template_components(request)
    if selected_template_id:
        component_qs = component_qs.filter(template_period__template_id=selected_template_id)
    if selected_period_id:
        component_qs = component_qs.filter(template_period_id=selected_period_id)
    context["components"] = component_qs
    return render(request, "admin_portal/grading/subcomponent_list.html", context)


@portal_required("ADMIN")
@permission_required("template_subcomponents.create")
def template_subcomponent_create_view(request):
    component_qs = AdminScopeService.scoped_template_components(request)
    requested_component_id = _safe_int(request.GET.get("component_id"))
    requested_period_id = _safe_int(request.GET.get("period_id"))
    requested_template_id = _safe_int(request.GET.get("template_id"))
    if requested_template_id:
        component_qs = component_qs.filter(template_period__template_id=requested_template_id)
    if requested_period_id:
        component_qs = component_qs.filter(template_period_id=requested_period_id)
    selected_component = None
    if requested_component_id:
        selected_component = component_qs.filter(id=requested_component_id).first()
        if selected_component:
            locked_response = _ensure_template_draft_access_or_forbidden(
                request,
                selected_component.template_period.template,
            )
            if locked_response:
                return locked_response
            component_qs = component_qs.filter(id=selected_component.id)
    form = GradingTemplateSubcomponentForm(request.POST or None, component_queryset=component_qs)
    if selected_component and request.method == "GET":
        form.fields["template_component"].initial = selected_component.id
    _style_form(form)
    if request.method == "POST" and form.is_valid():
        parent_template = form.cleaned_data["template_component"].template_period.template
        locked_response = _ensure_template_draft_access_or_forbidden(request, parent_template)
        if locked_response:
            return locked_response
        row = form.save()
        AuditService.log_event(
            action="CREATE",
            portal="ADMIN",
            entity_type="GradingTemplateSubcomponent",
            entity_id=row.id,
            actor=request.user,
            tenant=parent_template.tenant,
            after_data=model_before_after(row),
            request=request,
        )
        messages.success(request, "Template subcomponent created.")
        return redirect(
            f"{reverse('admin_portal:template_subcomponent_list')}?template_id={row.template_component.template_period.template_id}&period_id={row.template_component.template_period_id}&component_id={row.template_component_id}"
        )
    title_suffix = ""
    if selected_component:
        title_suffix = (
            f" - {(selected_component.template_period.template.name or selected_component.template_period.template.code)}"
            f" / {(selected_component.template_period.name or selected_component.template_period.code)}"
            f" / {(selected_component.name or selected_component.code)}"
        )
    context = {"form": form, "title": f"Create Template Subcomponent{title_suffix}"}
    context.update(_scope_context(request))
    return render(request, "admin_portal/shared/form_page.html", context)


@portal_required("ADMIN")
@permission_required("template_subcomponents.update")
def template_subcomponent_update_view(request, subcomponent_id: int):
    row = get_object_or_404(AdminScopeService.scoped_template_subcomponents(request), id=subcomponent_id)
    locked_response = _ensure_template_draft_access_or_forbidden(request, row.template_component.template_period.template)
    if locked_response:
        return locked_response
    before = model_before_after(row)
    form = GradingTemplateSubcomponentForm(
        request.POST or None,
        instance=row,
        component_queryset=AdminScopeService.scoped_template_components(request),
    )
    _style_form(form)
    if request.method == "POST" and form.is_valid():
        selected_template = form.cleaned_data["template_component"].template_period.template
        locked_response = _ensure_template_draft_access_or_forbidden(request, selected_template)
        if locked_response:
            return locked_response
        row = form.save()
        AuditService.log_event(
            action="UPDATE",
            portal="ADMIN",
            entity_type="GradingTemplateSubcomponent",
            entity_id=row.id,
            actor=request.user,
            tenant=selected_template.tenant,
            before_data=before,
            after_data=model_before_after(row),
            request=request,
        )
        messages.success(request, "Template subcomponent updated.")
        return _redirect_back_or_default(request, "admin_portal:template_subcomponent_list")
    context = {"form": form, "title": f"Edit Template Subcomponent: {row.name or row.code}"}
    context.update(_scope_context(request))
    return render(request, "admin_portal/shared/form_page.html", context)


@portal_required("ADMIN")
@permission_required("template_details.read")
def template_detail_list_view(request):
    queryset = AdminScopeService.maintenance_scoped_template_details(request)
    selected_subcomponent_id = _safe_int(request.GET.get("subcomponent_id"))
    selected_component_id = _safe_int(request.GET.get("component_id"))
    selected_period_id = _safe_int(request.GET.get("period_id"))
    selected_template_id = _safe_int(request.GET.get("template_id"))
    if selected_template_id:
        queryset = queryset.filter(template_subcomponent__template_component__template_period__template_id=selected_template_id)
    if selected_period_id:
        queryset = queryset.filter(template_subcomponent__template_component__template_period_id=selected_period_id)
    if selected_component_id:
        queryset = queryset.filter(template_subcomponent__template_component_id=selected_component_id)
    if selected_subcomponent_id:
        queryset = queryset.filter(template_subcomponent_id=selected_subcomponent_id)
    q = request.GET.get("q", "").strip()
    if q:
        queryset = queryset.filter(
            Q(code__icontains=q)
            | Q(name__icontains=q)
            | Q(template_subcomponent__code__icontains=q)
            | Q(template_subcomponent__template_component__code__icontains=q)
            | Q(template_subcomponent__template_component__template_period__template__name__icontains=q)
        )
    context = {
        "q": q,
        "selected_subcomponent_id": str(selected_subcomponent_id or ""),
        "selected_component_id": str(selected_component_id or ""),
        "selected_period_id": str(selected_period_id or ""),
        "selected_template_id": str(selected_template_id or ""),
    }
    builder_template_id = selected_template_id
    if not builder_template_id and selected_period_id:
        builder_template_id = (
            AdminScopeService.maintenance_scoped_template_periods(request)
            .filter(id=selected_period_id)
            .values_list("template_id", flat=True)
            .first()
        )
    if not builder_template_id and selected_component_id:
        builder_template_id = (
            AdminScopeService.maintenance_scoped_template_components(request)
            .filter(id=selected_component_id)
            .values_list("template_period__template_id", flat=True)
            .first()
        )
    if not builder_template_id and selected_subcomponent_id:
        builder_template_id = (
            AdminScopeService.maintenance_scoped_template_subcomponents(request)
            .filter(id=selected_subcomponent_id)
            .values_list("template_component__template_period__template_id", flat=True)
            .first()
        )
    context["builder_template_id"] = str(builder_template_id or "")
    context.update(_active_inactive_pages(request, queryset))
    _with_inactive_record_metadata(request, context, model_key="template_detail")
    context.update(_scope_context(request))
    subcomponent_qs = AdminScopeService.maintenance_scoped_template_subcomponents(request)
    if selected_template_id:
        subcomponent_qs = subcomponent_qs.filter(template_component__template_period__template_id=selected_template_id)
    if selected_period_id:
        subcomponent_qs = subcomponent_qs.filter(template_component__template_period_id=selected_period_id)
    if selected_component_id:
        subcomponent_qs = subcomponent_qs.filter(template_component_id=selected_component_id)
    context["subcomponents"] = subcomponent_qs
    return render(request, "admin_portal/grading/detail_list.html", context)


@portal_required("ADMIN")
@permission_required("template_details.create")
def template_detail_create_view(request):
    subcomponent_qs = AdminScopeService.scoped_template_subcomponents(request)
    requested_subcomponent_id = _safe_int(request.GET.get("subcomponent_id"))
    requested_component_id = _safe_int(request.GET.get("component_id"))
    requested_period_id = _safe_int(request.GET.get("period_id"))
    requested_template_id = _safe_int(request.GET.get("template_id"))
    if requested_template_id:
        subcomponent_qs = subcomponent_qs.filter(template_component__template_period__template_id=requested_template_id)
    if requested_period_id:
        subcomponent_qs = subcomponent_qs.filter(template_component__template_period_id=requested_period_id)
    if requested_component_id:
        subcomponent_qs = subcomponent_qs.filter(template_component_id=requested_component_id)
    selected_subcomponent = None
    if requested_subcomponent_id:
        selected_subcomponent = subcomponent_qs.filter(id=requested_subcomponent_id).first()
        if selected_subcomponent:
            locked_response = _ensure_template_draft_access_or_forbidden(
                request,
                selected_subcomponent.template_component.template_period.template,
            )
            if locked_response:
                return locked_response
            subcomponent_qs = subcomponent_qs.filter(id=selected_subcomponent.id)
    form = GradingTemplateDetailForm(request.POST or None, subcomponent_queryset=subcomponent_qs)
    if selected_subcomponent and request.method == "GET":
        form.fields["template_subcomponent"].initial = selected_subcomponent.id
    _style_form(form)
    if request.method == "POST" and form.is_valid():
        parent_template = form.cleaned_data["template_subcomponent"].template_component.template_period.template
        locked_response = _ensure_template_draft_access_or_forbidden(request, parent_template)
        if locked_response:
            return locked_response
        row = form.save()
        AuditService.log_event(
            action="CREATE",
            portal="ADMIN",
            entity_type="GradingTemplateDetail",
            entity_id=row.id,
            actor=request.user,
            tenant=parent_template.tenant,
            after_data=model_before_after(row),
            request=request,
        )
        messages.success(request, "Template detail created.")
        return redirect(
            f"{reverse('admin_portal:template_detail_list')}?template_id={row.template_subcomponent.template_component.template_period.template_id}&period_id={row.template_subcomponent.template_component.template_period_id}&component_id={row.template_subcomponent.template_component_id}&subcomponent_id={row.template_subcomponent_id}"
        )
    title_suffix = ""
    if selected_subcomponent:
        comp = selected_subcomponent.template_component
        period = comp.template_period
        title_suffix = (
            f" - {(period.template.name or period.template.code)}"
            f" / {(period.name or period.code)}"
            f" / {(comp.name or comp.code)}"
            f" / {(selected_subcomponent.name or selected_subcomponent.code)}"
        )
    context = {"form": form, "title": f"Create Template Detail{title_suffix}"}
    context.update(_scope_context(request))
    return render(request, "admin_portal/shared/form_page.html", context)


@portal_required("ADMIN")
@permission_required("template_details.update")
def template_detail_update_view(request, detail_id: int):
    row = get_object_or_404(AdminScopeService.scoped_template_details(request), id=detail_id)
    locked_response = _ensure_template_draft_access_or_forbidden(
        request,
        row.template_subcomponent.template_component.template_period.template,
    )
    if locked_response:
        return locked_response
    before = model_before_after(row)
    form = GradingTemplateDetailForm(
        request.POST or None,
        instance=row,
        subcomponent_queryset=AdminScopeService.scoped_template_subcomponents(request),
    )
    _style_form(form)
    if request.method == "POST" and form.is_valid():
        selected_template = form.cleaned_data["template_subcomponent"].template_component.template_period.template
        locked_response = _ensure_template_draft_access_or_forbidden(request, selected_template)
        if locked_response:
            return locked_response
        row = form.save()
        AuditService.log_event(
            action="UPDATE",
            portal="ADMIN",
            entity_type="GradingTemplateDetail",
            entity_id=row.id,
            actor=request.user,
            tenant=selected_template.tenant,
            before_data=before,
            after_data=model_before_after(row),
            request=request,
        )
        messages.success(request, "Template detail updated.")
        return _redirect_back_or_default(request, "admin_portal:template_detail_list")
    context = {"form": form, "title": f"Edit Template Detail: {row.name or row.code}"}
    context.update(_scope_context(request))
    return render(request, "admin_portal/shared/form_page.html", context)


@portal_required("ADMIN")
@permission_required("tenant_grading_profiles.read")
def tenant_grading_profile_list_view(request):
    queryset = AdminScopeService.maintenance_scoped_tenant_grading_profiles(request)
    if request.GET.get("tenant_id"):
        queryset = queryset.filter(tenant_id=request.GET.get("tenant_id"))
    if request.GET.get("campus_id"):
        queryset = queryset.filter(campus_id=request.GET.get("campus_id"))
    if request.GET.get("term_type"):
        queryset = queryset.filter(term_type=request.GET.get("term_type"))
    q = request.GET.get("q", "").strip()
    if q:
        queryset = queryset.filter(
            Q(profile_code__icontains=q)
            | Q(profile_name__icontains=q)
            | Q(course__code__icontains=q)
            | Q(course_type__icontains=q)
            | Q(grading_template__code__icontains=q)
            | Q(grading_template__name__icontains=q)
        )
    context = {
        "q": q,
        "term_type": request.GET.get("term_type", ""),
        "term_type_choices": TenantGradingProfile.TermType.choices,
    }
    context.update(_active_inactive_pages(request, queryset))
    _with_inactive_record_metadata(request, context, model_key="tenant_grading_profile")
    context.update(_scope_context(request))
    return render(request, "admin_portal/grading/tenant_grading_profile_list.html", context)


@portal_required("ADMIN")
@permission_required("tenant_grading_profiles.create")
def tenant_grading_profile_create_view(request):
    form = TenantGradingProfileForm(
        request.POST or None,
        tenant_queryset=AdminScopeService.scoped_tenants(request),
        campus_queryset=AdminScopeService.scoped_campuses(request),
        department_queryset=AdminScopeService.active_scoped_departments(request),
        program_queryset=AdminScopeService.active_scoped_programs(request),
        course_queryset=AdminScopeService.active_scoped_courses(request),
        template_queryset=AdminScopeService.scoped_grading_templates(request).filter(is_published=True, is_active=True),
        term_queryset=AdminScopeService.active_scoped_terms(request),
    )
    _style_form(form)
    if request.method == "POST" and form.is_valid():
        row = form.save()
        AuditService.log_event(
            action="CREATE",
            portal="ADMIN",
            entity_type="TenantGradingProfile",
            entity_id=row.id,
            actor=request.user,
            tenant=row.tenant,
            campus=row.campus,
            after_data=model_before_after(row),
            request=request,
        )
        messages.success(request, "Tenant grading profile created.")
        return _redirect_back_or_default(request, "admin_portal:tenant_grading_profile_list")
    context = {"form": form, "title": "Create Tenant Grading Profile"}
    context.update(_scope_context(request))
    return render(request, "admin_portal/shared/form_page.html", context)


@portal_required("ADMIN")
@permission_required("tenant_grading_profiles.update")
def tenant_grading_profile_update_view(request, profile_id: int):
    row = get_object_or_404(AdminScopeService.maintenance_scoped_tenant_grading_profiles(request), id=profile_id)
    before = model_before_after(row)
    template_queryset = AdminScopeService.scoped_grading_templates(request).filter(
        Q(is_published=True, is_active=True) | Q(id=row.grading_template_id)
    )
    form = TenantGradingProfileForm(
        request.POST or None,
        instance=row,
        tenant_queryset=AdminScopeService.scoped_tenants(request),
        campus_queryset=AdminScopeService.scoped_campuses(request),
        department_queryset=AdminScopeService.active_scoped_departments(request),
        program_queryset=AdminScopeService.active_scoped_programs(request),
        course_queryset=AdminScopeService.active_scoped_courses(request),
        template_queryset=template_queryset,
        term_queryset=AdminScopeService.active_scoped_terms(request),
    )
    _style_form(form)
    if request.method == "POST" and form.is_valid():
        row = form.save()
        AuditService.log_event(
            action="UPDATE",
            portal="ADMIN",
            entity_type="TenantGradingProfile",
            entity_id=row.id,
            actor=request.user,
            tenant=row.tenant,
            campus=row.campus,
            before_data=before,
            after_data=model_before_after(row),
            request=request,
        )
        messages.success(request, "Tenant grading profile updated.")
        return _redirect_back_or_default(request, "admin_portal:tenant_grading_profile_list")
    context = {"form": form, "title": f"Edit Tenant Grading Profile: {row.profile_code}"}
    context.update(_scope_context(request))
    return render(request, "admin_portal/shared/form_page.html", context)


@portal_required("ADMIN")
@permission_required("tenant_grading_profiles.create")
def tenant_grading_profile_duplicate_view(request, profile_id: int):
    if request.method != "POST":
        return HttpResponseForbidden("Invalid method.")
    source = get_object_or_404(AdminScopeService.maintenance_scoped_tenant_grading_profiles(request), id=profile_id)
    duplicate = GradingTemplateDuplicationService.duplicate_profile(source=source)
    AuditService.log_event(
        action="DUPLICATE",
        portal="ADMIN",
        entity_type="TenantGradingProfile",
        entity_id=duplicate.id,
        actor=request.user,
        tenant=duplicate.tenant,
        campus=duplicate.campus,
        after_data=model_before_after(duplicate),
        request=request,
        metadata={
            "source_profile_id": source.id,
            "source_profile_code": source.profile_code,
            "duplicate_status": "INACTIVE",
        },
    )
    messages.success(
        request,
        (
            f"Tenant grading profile {source.profile_code} duplicated as {duplicate.profile_code}. "
            "The copy is inactive and not marked as default until reviewed."
        ),
    )
    return redirect("admin_portal:tenant_grading_profile_update", profile_id=duplicate.id)


@portal_required("ADMIN")
@permission_required("course_template_assignments.read")
def course_template_assignment_list_view(request):
    courses_qs = (
        AdminScopeService.active_scoped_courses(request)
        .select_related("tenant", "campus", "department")
        .order_by("title", "code", "id")
    )
    assignments_qs = AdminScopeService.maintenance_scoped_course_template_assignments(
        request
    ).order_by(
        "course__title",
        "course__code",
        "effective_from_term__academic_year__start_date",
        "effective_from_term__sequence_no",
        "grading_template__name",
        "id",
    )
    visible_template_ids = list(
        AdminScopeService.maintenance_scoped_grading_templates(request).values_list("id", flat=True)
    )
    tenant_id = request.GET.get("tenant_id")
    course_id = request.GET.get("course_id")
    term_id = request.GET.get("term_id")
    without_template = request.GET.get("without_template") == "1"
    offerings_without_template = request.GET.get("offerings_without_template") == "1"
    if tenant_id:
        courses_qs = courses_qs.filter(tenant_id=tenant_id)
        assignments_qs = assignments_qs.filter(course__tenant_id=tenant_id)
    if course_id:
        courses_qs = courses_qs.filter(id=course_id)
        assignments_qs = assignments_qs.filter(course_id=course_id)
    offerings_qs = (
        AdminScopeService.scoped_course_offerings(request)
        .filter(is_active=True)
        .exclude(status=CourseOffering.Status.ARCHIVED)
        .order_by(
            "course__title",
            "course__code",
            "section__code",
            "academic_year__start_date",
            "term__sequence_no",
            "id",
        )
    )
    if tenant_id:
        offerings_qs = offerings_qs.filter(tenant_id=tenant_id)
    if course_id:
        offerings_qs = offerings_qs.filter(course_id=course_id)
    if term_id:
        offerings_qs = offerings_qs.filter(term_id=term_id)
    else:
        active_scope_term_ids = []
        for tenant in AdminScopeService.active_scoped_tenants(request):
            _active_ay, active_term = AcademicGovernanceService.resolve_active_scope(tenant_id=tenant.id)
            if active_term:
                active_scope_term_ids.append(active_term.id)
        if active_scope_term_ids:
            offerings_qs = offerings_qs.filter(term_id__in=active_scope_term_ids)
    q = request.GET.get("q", "").strip()
    if q:
        assignments_qs = assignments_qs.filter(
            Q(course__code__icontains=q)
            | Q(course__title__icontains=q)
            | Q(grading_template__code__icontains=q)
            | Q(grading_template__name__icontains=q)
        )
        courses_qs = courses_qs.filter(Q(code__icontains=q) | Q(title__icontains=q))
        offerings_qs = offerings_qs.filter(
            Q(course__code__icontains=q)
            | Q(course__title__icontains=q)
            | Q(section__code__icontains=q)
            | Q(section__name__icontains=q)
        )

    active_assignment_course_ids = set(
        AdminScopeService.maintenance_scoped_course_template_assignments(request)
        .filter(is_active=True, grading_template__is_active=True)
        .values_list("course_id", flat=True)
        .distinct()
    )
    filtered_active_course_ids = set(
        assignments_qs.filter(is_active=True, grading_template__is_active=True)
        .values_list("course_id", flat=True)
        .distinct()
    )
    filtered_course_ids = set(courses_qs.values_list("id", flat=True))
    courses_without_assignment_count = len(filtered_course_ids - filtered_active_course_ids)

    total_scoped_courses = AdminScopeService.active_scoped_courses(request).count()
    courses_with_template_count = len(active_assignment_course_ids)
    courses_without_template_total = max(total_scoped_courses - courses_with_template_count, 0)
    active_assignment_rows = AdminScopeService.maintenance_scoped_course_template_assignments(request).filter(
        is_active=True,
        grading_template__is_active=True,
    ).count()
    applicable_assignment_qs = CourseTemplateAssignment.objects.filter(
        course_id=OuterRef("course_id"),
        grading_template_id__in=visible_template_ids,
        grading_template__tenant_id=OuterRef("tenant_id"),
        is_active=True,
        grading_template__is_active=True,
        grading_template__is_published=True,
    ).filter(
        Q(effective_from_term_id=OuterRef("term_id")) | Q(effective_from_term__isnull=True)
    )
    offerings_without_template_qs = offerings_qs.filter(~Exists(applicable_assignment_qs))

    offering_page_obj = None
    if offerings_without_template:
        offerings_without_template_qs = offerings_without_template_qs.prefetch_related(
            Prefetch(
                "faculty_assignments",
                queryset=FacultyAssignment.objects.filter(is_active=True)
                .select_related("faculty_user")
                .order_by("faculty_user__last_name", "faculty_user__first_name", "faculty_user__username"),
                to_attr="active_faculty_assignments",
            )
        )
        offering_page_obj = _get_page(request, offerings_without_template_qs)
        offering_page_obj.object_list = [
            SimpleNamespace(
                offering=offering,
                faculty_names=", ".join(
                    assignment.faculty_user.full_name or assignment.faculty_user.username
                    for assignment in offering.active_faculty_assignments
                )
                or "-",
                issue="No active published course-template assignment for this offering term.",
            )
            for offering in offering_page_obj.object_list
        ]
        offerings_without_template_count = offering_page_obj.paginator.count
    else:
        offerings_without_template_count = offerings_without_template_qs.count()

    if without_template:
        rows = [
            SimpleNamespace(
                row_type="course_without_template",
                course=course,
                grading_template=None,
                effective_from_term=None,
                is_active=False,
            )
            for course in courses_qs
            if course.id not in active_assignment_course_ids
        ]
    else:
        rows = None

    context = {
        "q": q,
        "without_template": without_template,
        "offerings_without_template": offerings_without_template,
        "metric_cards": [
            {
                "label": "Courses Without Grading Template",
                "value": courses_without_template_total,
                "meta": "Courses in the current scope with no active template assignment yet.",
            },
            {
                "label": "Offerings Without Course-Template Assignment",
                "value": offerings_without_template_count,
                "meta": "Current course offerings with no active published exact-term or default assignment.",
            },
            {
                "label": "Courses With Template",
                "value": courses_with_template_count,
                "meta": "Courses already covered by an active grading template assignment.",
            },
            {
                "label": "Active Assignment Rows",
                "value": active_assignment_rows,
                "meta": "Active course-template assignment rows in the current scope.",
            },
        ],
        "filtered_without_template_count": courses_without_assignment_count,
        "offerings_without_template_count": offerings_without_template_count,
    }
    if offerings_without_template:
        context["offering_page_obj"] = offering_page_obj
    elif without_template:
        context["page_obj"] = _get_page(request, rows)
    else:
        context.update(_active_inactive_pages(request, assignments_qs))
        _with_inactive_record_metadata(request, context, model_key="course_template_assignment")
    context.update(_scope_context(request))
    context["courses"] = AdminScopeService.active_scoped_courses(request).order_by(
        "title",
        "code",
        "id",
    )
    context["terms"] = AdminScopeService.active_scoped_terms(request)
    return render(request, "admin_portal/grading/course_template_assignment_list.html", context)


@portal_required("ADMIN")
@permission_required("course_template_assignments.create")
def course_template_assignment_create_view(request):
    visible_template_ids = set(
        AdminScopeService.scoped_grading_templates(request).values_list("id", flat=True)
    )
    course_queryset = AdminScopeService.active_scoped_courses(request)
    form = BulkCourseTemplateAssignmentForm(
        request.POST or None,
        course_queryset=course_queryset,
        template_queryset=GradingTemplate.objects.filter(
            id__in=visible_template_ids,
            is_published=True,
            is_active=True,
        ),
        term_queryset=AdminScopeService.active_scoped_terms(request),
    )
    _style_form(form)
    if request.method == "POST" and form.is_valid():
        courses = list(form.cleaned_data["courses"])
        grading_template = form.cleaned_data["grading_template"]
        effective_from_term = form.cleaned_data["effective_from_term"]
        is_active = bool(form.cleaned_data["is_active"])

        created_rows = []
        reactivated_rows = []
        skipped_courses = []
        term_scope_label = effective_from_term.name if effective_from_term else "General / no term"

        for course in courses:
            prior_assignment = CourseTemplateAssignment.objects.filter(
                course=course,
                effective_from_term=effective_from_term,
            ).select_related("grading_template").order_by("-is_active", "-created_at").first()
            if prior_assignment:
                if prior_assignment.grading_template_id == grading_template.id:
                    if not prior_assignment.is_active and is_active:
                        try:
                            CourseTemplateAssignmentSafetyService.validate_assignment_activation_allowed(
                                assignment=prior_assignment,
                                course=course,
                                grading_template=grading_template,
                                effective_from_term=effective_from_term,
                                is_active=True,
                            )
                        except ValidationError as exc:
                            skipped_courses.append(
                                f"{course.title} ({course.code}) was not reactivated: {'; '.join(exc.messages)}"
                            )
                            continue
                        before = model_before_after(prior_assignment)
                        prior_assignment.is_active = True
                        prior_assignment.save(update_fields=["is_active", "updated_at"])
                        reactivated_rows.append(prior_assignment)
                        AuditService.log_event(
                            action="UPDATE",
                            portal="ADMIN",
                            entity_type="CourseTemplateAssignment",
                            entity_id=prior_assignment.id,
                            actor=request.user,
                            tenant=course.tenant,
                            campus=course.campus,
                            before_data=before,
                            after_data=model_before_after(prior_assignment),
                            request=request,
                        )
                    else:
                        skipped_courses.append(
                            f"{course.title} ({course.code}) already uses {prior_assignment.grading_template.name} for {term_scope_label}."
                        )
                    continue

                skipped_courses.append(
                    (
                        f"{course.title} ({course.code}) already has prior assignment "
                        f"{prior_assignment.grading_template.name} for {term_scope_label}."
                        if prior_assignment.grading_template_id in visible_template_ids
                        else (
                            f"{course.title} ({course.code}) already has a prior grading template assignment "
                            f"for {term_scope_label}."
                        )
                    )
                )
                continue

            try:
                CourseTemplateAssignmentSafetyService.validate_assignment_activation_allowed(
                    assignment=None,
                    course=course,
                    grading_template=grading_template,
                    effective_from_term=effective_from_term,
                    is_active=is_active,
                )
            except ValidationError as exc:
                skipped_courses.append(
                    f"{course.title} ({course.code}) was not assigned: {'; '.join(exc.messages)}"
                )
                continue

            row = CourseTemplateAssignment.objects.create(
                course=course,
                grading_template=grading_template,
                effective_from_term=effective_from_term,
                is_active=is_active,
            )
            created_rows.append(row)
            AuditService.log_event(
                action="CREATE",
                portal="ADMIN",
                entity_type="CourseTemplateAssignment",
                entity_id=row.id,
                actor=request.user,
                tenant=row.course.tenant,
                campus=row.course.campus,
                after_data=model_before_after(row),
                request=request,
            )

        if created_rows:
            messages.success(
                request,
                f"Assigned {grading_template.name} to {len(created_rows)} course(s).",
            )
        if reactivated_rows:
            messages.success(
                request,
                f"Reactivated {len(reactivated_rows)} existing assignment(s) for {grading_template.name}.",
            )
        if skipped_courses:
            preview = "; ".join(skipped_courses[:3])
            extra = "" if len(skipped_courses) <= 3 else f" Plus {len(skipped_courses) - 3} more."
            messages.warning(
                request,
                f"Skipped {len(skipped_courses)} course(s) with prior assignment in the same term scope. {preview}{extra}",
            )
        if not created_rows and not reactivated_rows and not skipped_courses:
            messages.info(request, "No course assignments were changed.")
        return _redirect_back_or_default(request, "admin_portal:course_template_assignment_list")
    course_rows = []
    course_list = list(form.fields["courses"].queryset)
    course_ids = [course.id for course in course_list]
    active_assignment_map = defaultdict(list)
    if course_ids:
        active_assignments = (
            CourseTemplateAssignment.objects.filter(
                course_id__in=course_ids,
                grading_template_id__in=visible_template_ids,
                grading_template__isnull=False,
                grading_template__is_active=True,
                is_active=True,
            )
            .select_related("grading_template")
            .order_by("course_id", "grading_template__name", "grading_template__code", "id")
        )
        for assignment in active_assignments:
            active_assignment_map[assignment.course_id].append(
                assignment.grading_template.name or assignment.grading_template.code
            )
    selected_course_ids = set(request.POST.getlist("courses")) if request.method == "POST" else set()
    for course in course_list:
        template_names = active_assignment_map.get(course.id, [])
        course_rows.append(
            {
                "id": course.id,
                "label": f"{course.title} ({course.code})" if course.title and course.code else course.title or course.code,
                "badges": template_names[:5],
                "more_count": max(len(template_names) - 5, 0),
                "selected": str(course.id) in selected_course_ids,
            }
        )
    context = {
        "form": form,
        "title": "Bulk Assign Course Templates",
        "term_scope_help": "TeacherMate+ will skip courses that already have a prior assignment in the same term scope.",
        "course_rows": course_rows,
    }
    context.update(_scope_context(request))
    return render(request, "admin_portal/grading/course_template_assignment_bulk_form.html", context)


@portal_required("ADMIN")
@permission_required("course_template_assignments.update")
def course_template_assignment_update_view(request, assignment_id: int):
    row = get_object_or_404(AdminScopeService.scoped_course_template_assignments(request), id=assignment_id)
    before = model_before_after(row)
    usage_summary = CourseTemplateAssignmentSafetyService.get_usage_summary(row)
    template_queryset = AdminScopeService.scoped_grading_templates(request).filter(
        Q(is_published=True, is_active=True) | Q(id=row.grading_template_id)
    )
    form = CourseTemplateAssignmentForm(
        request.POST or None,
        instance=row,
        course_queryset=AdminScopeService.active_scoped_courses(request),
        template_queryset=template_queryset,
        term_queryset=AdminScopeService.active_scoped_terms(request),
    )
    _style_form(form)
    if request.method == "POST" and form.is_valid():
        row = form.save()
        AuditService.log_event(
            action="UPDATE",
            portal="ADMIN",
            entity_type="CourseTemplateAssignment",
            entity_id=row.id,
            actor=request.user,
            tenant=row.course.tenant,
            campus=row.course.campus,
            before_data=before,
            after_data=model_before_after(row),
            request=request,
        )
        messages.success(request, "Course template assignment updated.")
        return _redirect_back_or_default(request, "admin_portal:course_template_assignment_list")
    context = {
        "form": form,
        "title": f"Edit Course Template Assignment #{row.id}",
        "assignment_usage_summary": usage_summary,
        "course_template_assignment_help": (
            "This page edits one assignment record. A course may have a blank/default template plus exact-term "
            "overrides; an exact-term assignment overrides the default only for that term. For summer terms, do not "
            "replace an in-use regular-term template. Create a separate summer grading template and assign it to the "
            "summer term using Effective from term."
        ),
    }
    context.update(_scope_context(request))
    return render(request, "admin_portal/shared/form_page.html", context)


@portal_required("ADMIN")
@permission_required("course_base_overrides.read")
def course_base_override_list_view(request):
    queryset = AdminScopeService.maintenance_scoped_course_base_value_overrides(request)
    if request.GET.get("tenant_id"):
        queryset = queryset.filter(course__tenant_id=request.GET.get("tenant_id"))
    if request.GET.get("course_id"):
        queryset = queryset.filter(course_id=request.GET.get("course_id"))
    q = request.GET.get("q", "").strip()
    if q:
        queryset = queryset.filter(Q(course__code__icontains=q))
    context = {"q": q}
    context.update(_active_inactive_pages(request, queryset))
    _with_inactive_record_metadata(request, context, model_key="course_base_override")
    context.update(_scope_context(request))
    context["courses"] = AdminScopeService.active_scoped_courses(request)
    return render(request, "admin_portal/grading/course_base_override_list.html", context)


@portal_required("ADMIN")
@permission_required("course_base_overrides.create")
def course_base_override_create_view(request):
    form = CourseBaseValueOverrideForm(
        request.POST or None,
        course_queryset=AdminScopeService.active_scoped_courses(request),
        term_queryset=AdminScopeService.active_scoped_terms(request),
    )
    _style_form(form)
    if request.method == "POST" and form.is_valid():
        row = form.save()
        AuditService.log_event(
            action="CREATE",
            portal="ADMIN",
            entity_type="CourseBaseValueOverride",
            entity_id=row.id,
            actor=request.user,
            tenant=row.course.tenant,
            campus=row.course.campus,
            after_data=model_before_after(row),
            request=request,
        )
        messages.success(request, "Course base value override created.")
        return _redirect_back_or_default(request, "admin_portal:course_base_override_list")
    context = {"form": form, "title": "Create Course Base Value Override"}
    context.update(_scope_context(request))
    return render(request, "admin_portal/shared/form_page.html", context)


@portal_required("ADMIN")
@permission_required("course_base_overrides.update")
def course_base_override_update_view(request, override_id: int):
    row = get_object_or_404(AdminScopeService.scoped_course_base_value_overrides(request), id=override_id)
    before = model_before_after(row)
    form = CourseBaseValueOverrideForm(
        request.POST or None,
        instance=row,
        course_queryset=AdminScopeService.active_scoped_courses(request),
        term_queryset=AdminScopeService.active_scoped_terms(request),
    )
    _style_form(form)
    if request.method == "POST" and form.is_valid():
        row = form.save()
        AuditService.log_event(
            action="UPDATE",
            portal="ADMIN",
            entity_type="CourseBaseValueOverride",
            entity_id=row.id,
            actor=request.user,
            tenant=row.course.tenant,
            campus=row.course.campus,
            before_data=before,
            after_data=model_before_after(row),
            request=request,
        )
        messages.success(request, "Course base value override updated.")
        return _redirect_back_or_default(request, "admin_portal:course_base_override_list")
    context = {"form": form, "title": f"Edit Course Base Override #{row.id}"}
    context.update(_scope_context(request))
    return render(request, "admin_portal/shared/form_page.html", context)


_PERIOD_LOCK_FILTER_PARAMS = ("campus_id", "term_code", "scope_type", "is_locked", "q")
_PERIOD_LOCK_RETURN_PARAMS = (*_PERIOD_LOCK_FILTER_PARAMS, "term_id", "active_page", "inactive_page")


def _period_lock_list_url(params):
    return _url_with_query_params(
        reverse("admin_portal:grading_period_lock_list"),
        {name: params[name] for name in _PERIOD_LOCK_RETURN_PARAMS if name in params},
    )


def _redirect_to_period_lock_list(request):
    next_url = request.POST.get("next") or request.GET.get("next") or ""
    path, _, query = next_url.partition("?")
    params = {}
    # Only the list and its filters can be carried through a mutation.
    if path == reverse("admin_portal:grading_period_lock_list"):
        try:
            params = dict(parse_qsl(query, keep_blank_values=True, max_num_fields=32))
        except ValueError:
            pass
    return redirect(_period_lock_list_url(params))


@portal_required("ADMIN")
@permission_required("grading_periods.read")
def grading_period_lock_list_view(request):
    queryset = AdminScopeService.maintenance_scoped_grading_period_locks(request)
    campuses = list(AdminScopeService.active_scoped_campuses(request))
    campus_ids = {str(campus.pk): campus.pk for campus in campuses}
    scoped_terms = AdminScopeService.active_scoped_terms(request).order_by("sequence_no", "code", "pk")
    terms_by_id = {str(pk): code for pk, code in scoped_terms.values_list("pk", "code")}
    term_codes = list(dict.fromkeys(terms_by_id.values()))
    filters = {
        name: request.GET.get(name, "")
        for name in _PERIOD_LOCK_FILTER_PARAMS
    }
    # Keep previously shared exact-term links working. New submissions use the logical code.
    legacy_term_id = request.GET.get("term_id", "") if "term_code" not in request.GET else ""
    if legacy_term_id:
        filters["term_code"] = terms_by_id.get(legacy_term_id, "")
    invalid = (
        (filters["campus_id"] and filters["campus_id"] not in campus_ids)
        or (filters["term_code"] and filters["term_code"] not in term_codes)
        or (legacy_term_id and legacy_term_id not in terms_by_id)
        or filters["scope_type"] not in {"", *GradingPeriodLock.ScopeType.values}
        or filters["is_locked"] not in {"", "0", "1"}
    )
    if invalid:
        queryset = queryset.none()
    else:
        if filters["campus_id"]:
            queryset = queryset.filter(campus_id=campus_ids[filters["campus_id"]])
        if legacy_term_id:
            queryset = queryset.filter(term_id=int(legacy_term_id))
        elif filters["term_code"]:
            queryset = queryset.filter(term__code=filters["term_code"])
        if filters["scope_type"]:
            queryset = queryset.filter(scope_type=filters["scope_type"])
        if filters["is_locked"]:
            queryset = queryset.filter(is_locked=filters["is_locked"] == "1")
    q = filters["q"].strip()
    if q:
        queryset = queryset.filter(
            Q(period_code__icontains=q)
            | Q(course_offering__course__code__icontains=q)
            | Q(course_offering__section__code__icontains=q)
            | Q(remarks__icontains=q)
        )

    context = {
        "lock_filters": filters,
        "lock_list_return_url": _period_lock_list_url(request.GET),
        "lock_filter_campuses": campuses,
        "lock_term_codes": term_codes,
        "lock_filter_error": "Select valid filters for your authorized scope." if invalid else "",
        "broad_period_reopen_confirmation": BROAD_PERIOD_REOPEN_CONFIRMATION,
    }
    context.update(_active_inactive_pages(request, queryset))
    for page_key in ("active_page_obj", "inactive_page_obj"):
        page_obj = context.get(page_key)
        if not page_obj:
            continue
        for lock_row in page_obj.object_list:
            lock_row.reopen_impact = _period_lock_reopen_impact(lock_row, request)
    _with_inactive_record_metadata(request, context, model_key="period_lock")
    context.update(_scope_context(request))
    return render(request, "admin_portal/grading/period_lock_list.html", context)


@portal_required("ADMIN")
@permission_required("grading_periods.lock")
def grading_period_lock_create_view(request):
    form = GradingPeriodLockForm(
        request.POST or None,
        tenant_queryset=AdminScopeService.scoped_tenants(request),
        campus_queryset=AdminScopeService.scoped_campuses(request),
        academic_year_queryset=AdminScopeService.active_scoped_academic_years(request),
        term_queryset=AdminScopeService.active_scoped_terms(request),
        offering_queryset=AdminScopeService.scoped_course_offerings(request),
    )
    _style_form(form)
    if request.method == "POST" and form.is_valid():
        row = form.save(commit=False)
        if row.is_locked:
            row.locked_by_user = request.user
            row.locked_at = timezone.now()
        row.save()
        AuditService.log_event(
            action="LOCK" if row.is_locked else "UPDATE",
            portal="ADMIN",
            entity_type="GradingPeriodLock",
            entity_id=row.id,
            actor=request.user,
            tenant=row.tenant,
            campus=row.campus,
            after_data=model_before_after(row),
            request=request,
        )
        messages.success(request, "Period lock configuration saved.")
        return _redirect_back_or_default(request, "admin_portal:grading_period_lock_list")
    context = {"form": form, "title": "Create Period Lock"}
    context.update(_scope_context(request))
    return render(request, "admin_portal/shared/form_page.html", context)


@portal_required("ADMIN")
@permission_required("grading_periods.lock")
def grading_period_lock_update_view(request, lock_id: int):
    row = get_object_or_404(AdminScopeService.scoped_grading_period_locks(request), id=lock_id)
    before = model_before_after(row)
    form = GradingPeriodLockForm(
        request.POST or None,
        instance=row,
        tenant_queryset=AdminScopeService.scoped_tenants(request),
        campus_queryset=AdminScopeService.scoped_campuses(request),
        academic_year_queryset=AdminScopeService.active_scoped_academic_years(request),
        term_queryset=AdminScopeService.active_scoped_terms(request),
        offering_queryset=AdminScopeService.scoped_course_offerings(request),
    )
    _style_form(form)
    if request.method == "POST" and form.is_valid():
        row = form.save(commit=False)
        if row.is_locked and not before.get("is_locked"):
            row.locked_by_user = request.user
            row.locked_at = timezone.now()
        row.save()
        AuditService.log_event(
            action="LOCK" if row.is_locked else "UPDATE",
            portal="ADMIN",
            entity_type="GradingPeriodLock",
            entity_id=row.id,
            actor=request.user,
            tenant=row.tenant,
            campus=row.campus,
            before_data=before,
            after_data=model_before_after(row),
            request=request,
        )
        messages.success(request, "Period lock updated.")
        return _redirect_back_or_default(request, "admin_portal:grading_period_lock_list")
    context = {"form": form, "title": f"Edit Period Lock #{row.id}"}
    context.update(_scope_context(request))
    return render(request, "admin_portal/shared/form_page.html", context)


@portal_required("ADMIN")
@permission_required("grading_periods.lock")
def grading_period_lock_close_view(request, lock_id: int):
    if request.method != "POST":
        return HttpResponseForbidden("Invalid method.")
    row = get_object_or_404(AdminScopeService.scoped_grading_period_locks(request), id=lock_id)
    before = model_before_after(row)
    row.is_locked = True
    row.locked_by_user = request.user
    row.locked_at = timezone.now()
    row.save(update_fields=["is_locked", "locked_by_user", "locked_at", "updated_at"])
    AuditService.log_event(
        action="LOCK",
        portal="ADMIN",
        entity_type="GradingPeriodLock",
        entity_id=row.id,
        actor=request.user,
        tenant=row.tenant,
        campus=row.campus,
        before_data=before,
        after_data=model_before_after(row),
        request=request,
    )
    messages.success(request, "Period locked.")
    return _redirect_to_period_lock_list(request)


@portal_required("ADMIN")
@permission_required("grading_periods.reopen")
def grading_period_lock_reopen_view(request, lock_id: int):
    if request.method != "POST":
        return HttpResponseForbidden("Invalid method.")
    row = get_object_or_404(AdminScopeService.scoped_grading_period_locks(request), id=lock_id)
    reason = (request.POST.get("reopen_reason") or "").strip()
    confirmation = (request.POST.get("confirmation_phrase") or "").strip()
    impact_preview = _period_lock_reopen_impact(row, request)
    if not reason:
        messages.error(request, "Period was not reopened. Enter the operational reason.")
        return _redirect_to_period_lock_list(request)
    if impact_preview["is_broad"] and confirmation != BROAD_PERIOD_REOPEN_CONFIRMATION:
        messages.error(request, f"Campus-wide reopen was not run. Type {BROAD_PERIOD_REOPEN_CONFIRMATION} to confirm.")
        return _redirect_to_period_lock_list(request)
    before = model_before_after(row)
    row.is_locked = False
    row.reopened_by_user = request.user
    row.reopened_at = timezone.now()
    row.save(update_fields=["is_locked", "reopened_by_user", "reopened_at", "updated_at"])
    AuditService.log_event(
        action="REOPEN",
        portal="ADMIN",
        entity_type="GradingPeriodLock",
        entity_id=row.id,
        actor=request.user,
        tenant=row.tenant,
        campus=row.campus,
        before_data=before,
        after_data=model_before_after(row),
        metadata={
            "critical_action": True,
            "reason": reason,
            "confirmation_required": impact_preview["is_broad"],
            "confirmation_phrase": BROAD_PERIOD_REOPEN_CONFIRMATION if impact_preview["is_broad"] else "",
            "impact_summary": impact_preview,
        },
        request=request,
    )
    messages.success(request, "Period reopened.")
    return _redirect_to_period_lock_list(request)


@portal_required("ADMIN")
@permission_required("grading_encoding_control.manage")
def grade_encoding_control_list_view(request):
    queryset = AdminScopeService.maintenance_scoped_grade_encoding_controls(request)
    if request.GET.get("campus_id"):
        queryset = queryset.filter(campus_id=request.GET.get("campus_id"))
    if request.GET.get("term_id"):
        queryset = queryset.filter(term_id=request.GET.get("term_id"))
    if request.GET.get("status"):
        queryset = queryset.filter(status=request.GET.get("status"))
    if request.GET.get("period_code"):
        queryset = queryset.filter(period_code__iexact=request.GET.get("period_code"))
    q = request.GET.get("q", "").strip()
    if q:
        queryset = queryset.filter(
            Q(period_code__icontains=q)
            | Q(course_offering__course__code__icontains=q)
            | Q(course_offering__course__title__icontains=q)
            | Q(course_offering__section__code__icontains=q)
            | Q(reason__icontains=q)
            | Q(notice_to_faculty__icontains=q)
        )
    context = {
        "q": q,
        "terms": AdminScopeService.active_scoped_terms(request),
        "campuses": AdminScopeService.active_scoped_campuses(request),
        "status_choices": GradeEncodingControl.Status.choices,
    }
    context.update(_active_inactive_pages(request, queryset))
    context.update(_scope_context(request))
    return render(request, "admin_portal/grading/grade_encoding_control_list.html", context)


@portal_required("ADMIN")
@permission_required("grading_encoding_control.manage")
def grade_encoding_control_create_view(request):
    form = GradeEncodingControlForm(
        request.POST or None,
        tenant_queryset=AdminScopeService.scoped_tenants(request),
        campus_queryset=AdminScopeService.scoped_campuses(request),
        academic_year_queryset=AdminScopeService.active_scoped_academic_years(request),
        term_queryset=AdminScopeService.active_scoped_terms(request),
        offering_queryset=AdminScopeService.scoped_course_offerings(request),
    )
    _style_form(form)
    if request.method == "POST" and form.is_valid():
        row = form.save(commit=False)
        row.created_by = request.user
        row.updated_by = request.user
        row.full_clean()
        row.save()
        AuditService.log_event(
            action="CLOSE" if row.status == GradeEncodingControl.Status.CLOSED else "OPEN",
            portal="ADMIN",
            entity_type="GradeEncodingControl",
            entity_id=row.id,
            actor=request.user,
            tenant=row.tenant,
            campus=row.campus,
            after_data=model_before_after(row),
            request=request,
        )
        messages.success(request, "Grade encoding access control saved.")
        return _redirect_back_or_default(request, "admin_portal:grade_encoding_control_list")
    context = {"form": form, "title": "Create Grade Encoding Access Control"}
    context.update(_scope_context(request))
    return render(request, "admin_portal/shared/form_page.html", context)


@portal_required("ADMIN")
@permission_required("grading_encoding_control.manage")
def grade_encoding_control_update_view(request, control_id: int):
    row = get_object_or_404(AdminScopeService.scoped_grade_encoding_controls(request), id=control_id)
    before = model_before_after(row)
    form = GradeEncodingControlForm(
        request.POST or None,
        instance=row,
        tenant_queryset=AdminScopeService.scoped_tenants(request),
        campus_queryset=AdminScopeService.scoped_campuses(request),
        academic_year_queryset=AdminScopeService.active_scoped_academic_years(request),
        term_queryset=AdminScopeService.active_scoped_terms(request),
        offering_queryset=AdminScopeService.scoped_course_offerings(request),
    )
    _style_form(form)
    if request.method == "POST" and form.is_valid():
        row = form.save(commit=False)
        row.updated_by = request.user
        row.full_clean()
        row.save()
        AuditService.log_event(
            action="CLOSE" if row.status == GradeEncodingControl.Status.CLOSED else "OPEN",
            portal="ADMIN",
            entity_type="GradeEncodingControl",
            entity_id=row.id,
            actor=request.user,
            tenant=row.tenant,
            campus=row.campus,
            before_data=before,
            after_data=model_before_after(row),
            request=request,
        )
        messages.success(request, "Grade encoding access control updated.")
        return _redirect_back_or_default(request, "admin_portal:grade_encoding_control_list")
    context = {"form": form, "title": f"Edit Grade Encoding Access Control #{row.id}"}
    context.update(_scope_context(request))
    return render(request, "admin_portal/shared/form_page.html", context)


@portal_required("ADMIN")
@permission_required("grading_encoding_control.manage")
def grade_encoding_control_open_view(request, control_id: int):
    if request.method != "POST":
        return HttpResponseForbidden("Invalid method.")
    row = get_object_or_404(AdminScopeService.scoped_grade_encoding_controls(request), id=control_id)
    before = model_before_after(row)
    row.status = GradeEncodingControl.Status.OPEN
    row.updated_by = request.user
    row.save(update_fields=["status", "updated_by", "updated_at"])
    AuditService.log_event(
        action="OPEN",
        portal="ADMIN",
        entity_type="GradeEncodingControl",
        entity_id=row.id,
        actor=request.user,
        tenant=row.tenant,
        campus=row.campus,
        before_data=before,
        after_data=model_before_after(row),
        request=request,
    )
    messages.success(request, "Grade encoding opened for the selected scope.")
    return _redirect_back_or_default(request, "admin_portal:grade_encoding_control_list")


@portal_required("ADMIN")
@permission_required("grading_encoding_control.manage")
def grade_encoding_control_close_view(request, control_id: int):
    if request.method != "POST":
        return HttpResponseForbidden("Invalid method.")
    row = get_object_or_404(AdminScopeService.scoped_grade_encoding_controls(request), id=control_id)
    if not (row.reason or "").strip() or not (row.notice_to_faculty or "").strip():
        messages.error(request, "Enter a reason and faculty notice before closing this control.")
        return _redirect_back_or_default(request, "admin_portal:grade_encoding_control_list")
    before = model_before_after(row)
    row.status = GradeEncodingControl.Status.CLOSED
    row.updated_by = request.user
    row.save(update_fields=["status", "updated_by", "updated_at"])
    AuditService.log_event(
        action="CLOSE",
        portal="ADMIN",
        entity_type="GradeEncodingControl",
        entity_id=row.id,
        actor=request.user,
        tenant=row.tenant,
        campus=row.campus,
        before_data=before,
        after_data=model_before_after(row),
        request=request,
    )
    messages.success(request, "Grade encoding closed for the selected scope.")
    return _redirect_back_or_default(request, "admin_portal:grade_encoding_control_list")


@portal_required("ADMIN")
@permission_required("grade_submissions.read")
def overdue_unsubmitted_report_view(request):
    now = timezone.now()
    accepted_assignment_filter = {
        "faculty_assignments__is_active": True,
        "faculty_assignments__response_status": FacultyAssignment.ResponseStatus.ACCEPTED,
        "faculty_assignments__accepted_at__isnull": False,
        "faculty_assignments__faculty_user__is_active": True,
    }
    locks_qs = AdminScopeService.scoped_grading_period_locks(request).filter(
        is_active=True,
        deadline_at__isnull=False,
        deadline_at__lt=now,
    )
    if request.GET.get("campus_id"):
        locks_qs = locks_qs.filter(campus_id=request.GET.get("campus_id"))
    if request.GET.get("academic_year_id"):
        locks_qs = locks_qs.filter(academic_year_id=request.GET.get("academic_year_id"))
    if request.GET.get("term_id"):
        locks_qs = locks_qs.filter(term_id=request.GET.get("term_id"))
    if request.GET.get("period_code"):
        locks_qs = locks_qs.filter(period_code__iexact=request.GET.get("period_code"))

    overdue_locks = list(locks_qs)
    offerings_by_scope = {}
    lock_targets = {}

    def _pick_lock(previous, new_lock):
        if previous is None:
            return new_lock
        if (
            previous.scope_type == GradingPeriodLock.ScopeType.CAMPUS
            and new_lock.scope_type == GradingPeriodLock.ScopeType.COURSE
        ):
            return new_lock
        if previous.scope_type == new_lock.scope_type and new_lock.updated_at > previous.updated_at:
            return new_lock
        return previous

    for lock in overdue_locks:
        period_key = GradingGovernanceService._normalize_period_key(lock.period_code)
        if lock.scope_type == GradingPeriodLock.ScopeType.COURSE and lock.course_offering_id:
            target_key = (lock.course_offering_id, period_key)
            lock_targets[target_key] = _pick_lock(lock_targets.get(target_key), lock)
            continue

        scope_key = (
            lock.tenant_id,
            lock.campus_id,
            lock.academic_year_id,
            lock.term_id,
        )
        if scope_key not in offerings_by_scope:
            offerings_by_scope[scope_key] = list(
                AdminScopeService.scoped_monitoring_course_offerings(request).filter(
                    tenant_id=lock.tenant_id,
                    campus_id=lock.campus_id,
                    academic_year_id=lock.academic_year_id,
                    term_id=lock.term_id,
                    is_active=True,
                    **accepted_assignment_filter,
                ).distinct()
            )
        for offering in offerings_by_scope[scope_key]:
            target_key = (offering.id, period_key)
            lock_targets[target_key] = _pick_lock(lock_targets.get(target_key), lock)

    if lock_targets:
        offering_ids = {offering_id for offering_id, _ in lock_targets.keys()}
        offerings = list(
            AdminScopeService.scoped_monitoring_course_offerings(request)
            .filter(id__in=offering_ids, **accepted_assignment_filter)
            .select_related("tenant", "campus", "academic_year", "term", "course", "section")
            .distinct()
        )
        offerings_map = {row.id: row for row in offerings}
    else:
        offerings_map = {}

    assignment_rows = (
        FacultyAssignment.objects.filter(
            offering_id__in=list(offerings_map.keys()),
            is_active=True,
            response_status=FacultyAssignment.ResponseStatus.ACCEPTED,
            accepted_at__isnull=False,
            faculty_user__is_active=True,
        )
        .select_related("faculty_user")
        .order_by("offering_id", "-is_primary", "id")
    )
    offering_faculty = {}
    for assignment in assignment_rows:
        if assignment.offering_id not in offering_faculty:
            offering_faculty[assignment.offering_id] = assignment.faculty_user

    q = (request.GET.get("q") or "").strip().lower()
    report_rows = []
    for (offering_id, period_key), lock in lock_targets.items():
        offering = offerings_map.get(offering_id)
        if not offering:
            continue

        template_period = None
        submission = None
        submission_status = "NO_RECORD"
        skip_reason = None
        try:
            template = FacultyGradingService.resolve_template_for_offering(offering)
            for period in template.periods.filter(is_active=True):
                if GradingGovernanceService._normalize_period_key(period.code) == period_key:
                    template_period = period
                    break
            if not template_period:
                skip_reason = "Template period not found"
                submission_status = "NO_PERIOD"
            else:
                submission = GradeSubmission.objects.filter(
                    offering_id=offering.id,
                    template_period_id=template_period.id,
                ).first()
                if submission:
                    submission_status = submission.status
        except ValidationError:
            skip_reason = "No template assignment"
            submission_status = "NO_TEMPLATE"

        if submission_status == GradeSubmission.Status.SUBMITTED:
            continue

        faculty_user = offering_faculty.get(offering.id)
        faculty_name = faculty_user.full_name if faculty_user else "-"
        row_text = " ".join(
            [
                offering.campus.code or "",
                offering.academic_year.code or "",
                offering.term.code or "",
                lock.period_code or "",
                offering.course.code or "",
                offering.course.title or "",
                offering.section.code or "",
                faculty_name or "",
                submission_status,
            ]
        ).lower()
        if q and q not in row_text:
            continue

        delta = now - lock.deadline_at if lock.deadline_at else None
        overdue_hours = int(delta.total_seconds() // 3600) if delta else 0
        report_rows.append(
            {
                "lock_id": lock.id,
                "tenant_code": offering.tenant.code,
                "campus_code": offering.campus.code,
                "academic_year_code": offering.academic_year.code,
                "term_code": offering.term.code,
                "period_code": lock.period_code,
                "course_code": offering.course.code,
                "course_title": offering.course.title,
                "section_code": offering.section.code,
                "faculty_name": faculty_name,
                "deadline_at": lock.deadline_at,
                "lock_state": "LOCKED" if lock.is_locked else "OPEN_OVERDUE",
                "submission_status": submission_status,
                "submitted_at": submission.submitted_at if submission else None,
                "skip_reason": skip_reason,
                "overdue_hours": overdue_hours,
                "missing_records": None,
                "compliance_stage": "NON_COMPLIANT",
                "offering_id": offering.id,
                "template_period_id": template_period.id if template_period else None,
                "latest_notice_level": None,
                "latest_notice_title": "",
                "latest_notice_issued_at": None,
                "latest_notice_status": None,
            }
        )

    notice_map = {}
    notice_offering_ids = {row["offering_id"] for row in report_rows if row.get("template_period_id")}
    notice_period_ids = {row["template_period_id"] for row in report_rows if row.get("template_period_id")}
    if notice_offering_ids and notice_period_ids:
        notice_rows = SubmissionNonComplianceNotice.objects.filter(
            offering_id__in=notice_offering_ids,
            template_period_id__in=notice_period_ids,
        ).order_by("offering_id", "template_period_id", "-issued_at", "-id")
        for notice in notice_rows:
            key = (notice.offering_id, notice.template_period_id)
            if key not in notice_map:
                notice_map[key] = notice

    for row in report_rows:
        template_period_id = row.get("template_period_id")
        if not template_period_id:
            continue
        latest_notice = notice_map.get((row["offering_id"], template_period_id))
        if latest_notice is None:
            continue
        row["latest_notice_level"] = latest_notice.notice_level
        row["latest_notice_title"] = latest_notice.title
        row["latest_notice_issued_at"] = latest_notice.issued_at
        row["latest_notice_status"] = latest_notice.status

    report_rows.sort(
        key=lambda row: (
            row["deadline_at"] or now,
            row["campus_code"],
            row["course_code"],
            row["section_code"],
            row["period_code"],
        )
    )

    summary = {
        "total_overdue_unsubmitted": len(report_rows),
        "locked_unsubmitted": sum(1 for row in report_rows if row["lock_state"] == "LOCKED"),
        "open_overdue_unsubmitted": sum(1 for row in report_rows if row["lock_state"] == "OPEN_OVERDUE"),
        "non_compliant": sum(1 for row in report_rows if row["compliance_stage"] == "NON_COMPLIANT"),
    }
    page_obj = _get_page(request, report_rows, per_page=30)
    page_offering_ids = {row["offering_id"] for row in page_obj.object_list if row.get("template_period_id")}
    page_period_ids = {row["template_period_id"] for row in page_obj.object_list if row.get("template_period_id")}
    page_offerings = {
        offering.id: offering
        for offering in AdminScopeService.scoped_monitoring_course_offerings(request)
        .filter(id__in=page_offering_ids)
        .select_related("tenant", "campus", "academic_year", "term", "course", "section")
    }
    page_periods = GradingTemplatePeriod.objects.in_bulk(page_period_ids)
    for row in page_obj.object_list:
        template_period_id = row.get("template_period_id")
        offering = page_offerings.get(row["offering_id"])
        template_period = page_periods.get(template_period_id)
        if not offering or not template_period:
            continue
        readiness = GradingGovernanceService.evaluate_submission_readiness(
            offering=offering,
            template_period=template_period,
        )
        row["missing_records"] = readiness["students_missing_any_grade"]

    context = {
        "page_obj": page_obj,
        "summary": summary,
        "q": request.GET.get("q", ""),
        "period_code": request.GET.get("period_code", ""),
        "campus_options": AdminScopeService.active_scoped_campuses(request).order_by("code"),
        "academic_year_options": AdminScopeService.active_scoped_academic_years(request).order_by("-start_date"),
        "term_options": AdminScopeService.active_scoped_terms(request).order_by("-academic_year__start_date", "sequence_no"),
    }
    context.update(_scope_context(request))
    return render(request, "admin_portal/grading/overdue_unsubmitted_report.html", context)


@portal_required("ADMIN")
@permission_required("grade_submissions.read")
def grade_submission_list_view(request):
    queryset = AdminScopeService.scoped_grade_submissions(request)
    if request.GET.get("term_id"):
        queryset = queryset.filter(offering__term_id=request.GET.get("term_id"))
    if request.GET.get("status"):
        queryset = queryset.filter(status=request.GET.get("status"))
    q = request.GET.get("q", "").strip()
    if q:
        queryset = queryset.filter(
            Q(offering__course__code__icontains=q)
            | Q(offering__section__code__icontains=q)
            | Q(template_period__code__icontains=q)
            | Q(offering__faculty_assignments__faculty_user__first_name__icontains=q)
            | Q(offering__faculty_assignments__faculty_user__last_name__icontains=q)
            | Q(offering__faculty_assignments__faculty_user__username__icontains=q)
        )
    queryset = queryset.distinct()
    now = timezone.now()
    tenant_id = getattr(request, "scope", {}).get("tenant_id")
    campus_id = getattr(request, "scope", {}).get("campus_id")
    can_force_reopen = PermissionService.has_permission(
        request.user,
        "grade_submissions.reopen",
        tenant_id=tenant_id,
        campus_id=campus_id,
    )
    can_revert_before_deadline = PermissionService.has_permission(
        request.user,
        "grade_submissions.revert_before_deadline",
        tenant_id=tenant_id,
        campus_id=campus_id,
    )
    can_create_reopen_request = PermissionService.has_permission(
        request.user,
        "reopen_requests.create",
        tenant_id=tenant_id,
        campus_id=campus_id,
    )
    page_obj = _get_page(request, queryset)
    page_offering_ids = {row.offering_id for row in page_obj.object_list}
    assignment_rows = (
        FacultyAssignment.objects.filter(
            offering_id__in=page_offering_ids,
            is_active=True,
            response_status=FacultyAssignment.ResponseStatus.ACCEPTED,
            accepted_at__isnull=False,
            faculty_user__is_active=True,
        )
        .select_related("faculty_user")
        .order_by("offering_id", "-is_primary", "faculty_user__last_name", "faculty_user__first_name", "id")
    )
    faculty_names_by_offering = {}
    for assignment in assignment_rows:
        faculty_names_by_offering.setdefault(assignment.offering_id, []).append(
            assignment.faculty_user.full_name or assignment.faculty_user.username
        )
    for row in page_obj.object_list:
        lock = GradingGovernanceService.resolve_lock(
            offering=row.offering,
            template_period=row.template_period,
        )
        row.revert_deadline_at = lock.deadline_at if lock else None
        row.revert_deadline_passed = bool(row.revert_deadline_at and now > row.revert_deadline_at)
        row.pending_reopen_request = row.reopen_requests.filter(
            status=GradeSubmissionReopenRequest.Status.PENDING
        ).first()
        row.can_request_reopen = (
            can_create_reopen_request
            and row.status == GradeSubmission.Status.SUBMITTED
            and row.pending_reopen_request is None
            and GradingGovernanceService.can_request_submitted_reopen_before_deadline(submission=row)
        )
        row.requires_correction_after_deadline = (
            row.status == GradeSubmission.Status.SUBMITTED
            and bool(row.revert_deadline_at and row.revert_deadline_passed)
        )
        row.faculty_names = faculty_names_by_offering.get(row.offering_id, [])

    context = {
        "page_obj": page_obj,
        "q": q,
        "status": request.GET.get("status", ""),
        "terms": AdminScopeService.active_scoped_terms(request),
        "can_create_reopen_request": can_create_reopen_request,
        "can_force_reopen": can_force_reopen,
        "can_revert_before_deadline": can_revert_before_deadline,
    }
    context.update(_scope_context(request))
    return render(request, "admin_portal/grading/submission_list.html", context)


@portal_required("ADMIN")
@permission_required("reopen_requests.create")
def grade_submission_reopen_view(request, submission_id: int):
    submission = get_object_or_404(AdminScopeService.scoped_grade_submissions(request), id=submission_id)
    if submission.status != GradeSubmission.Status.SUBMITTED:
        messages.error(request, "Only submitted grading periods can be reopened by request.")
        return _redirect_back_or_default(request, "admin_portal:grade_submission_list")
    if not GradingGovernanceService.can_request_submitted_reopen_before_deadline(submission=submission):
        messages.error(
            request,
            "Submitted gradebooks can be reopened by request only before the deadline. "
            "After the deadline, use the Correction of Grades workflow.",
        )
        return _redirect_back_or_default(request, "admin_portal:grade_submission_list")
    if GradeSubmissionReopenRequest.objects.filter(
        submission=submission,
        status=GradeSubmissionReopenRequest.Status.PENDING,
    ).exists():
        messages.error(request, "A pending reopen request already exists for this submission.")
        return _redirect_back_or_default(request, "admin_portal:grade_submission_list")

    form = GradeSubmissionReopenRequestForm(request.POST or None)
    _style_form(form)
    if request.method == "POST" and form.is_valid():
        reopen_request = GradingGovernanceService.create_reopen_request(
            user=request.user,
            submission=submission,
            justification=form.cleaned_data["justification"],
        )
        AuditService.log_event(
            action="CREATE",
            portal="ADMIN",
            entity_type="GradeSubmissionReopenRequest",
            entity_id=reopen_request.id,
            actor=request.user,
            tenant=submission.tenant,
            campus=submission.campus,
            before_data=None,
            after_data=model_before_after(reopen_request),
            request=request,
        )
        messages.success(request, "Reopen request submitted for approval.")
        return _redirect_back_or_default(request, "admin_portal:grade_submission_list")
    context = {
        "form": form,
        "title": f"Request Reopen: {submission.offering.course.code} / {submission.template_period.code}",
    }
    context.update(_scope_context(request))
    return render(request, "admin_portal/shared/form_page.html", context)


@portal_required("ADMIN")
@permission_required("reopen_requests.read")
def grade_submission_reopen_request_list_view(request):
    queryset = AdminScopeService.scoped_grade_submission_reopen_requests(request)
    if request.GET.get("term_id"):
        queryset = queryset.filter(offering__term_id=request.GET.get("term_id"))
    if request.GET.get("status"):
        queryset = queryset.filter(status=request.GET.get("status"))
    q = request.GET.get("q", "").strip()
    if q:
        queryset = queryset.filter(
            Q(offering__course__code__icontains=q)
            | Q(offering__course__title__icontains=q)
            | Q(offering__section__code__icontains=q)
            | Q(requested_by_user__username__icontains=q)
            | Q(justification__icontains=q)
        )
    context = {
        "page_obj": _get_page(request, queryset),
        "q": q,
        "status": request.GET.get("status", ""),
        "terms": AdminScopeService.active_scoped_terms(request),
        "status_choices": GradeSubmissionReopenRequest.Status.choices,
    }
    context.update(_scope_context(request))
    return render(request, "admin_portal/grading/reopen_request_list.html", context)


@portal_required("ADMIN")
@permission_required("reopen_requests.review")
def grade_submission_reopen_request_review_view(request, request_id: int):
    reopen_request = get_object_or_404(
        AdminScopeService.scoped_grade_submission_reopen_requests(request),
        id=request_id,
    )
    if not GradingGovernanceService.is_assigned_reopen_reviewer(
        user=request.user,
        tenant_id=reopen_request.tenant_id,
        campus_id=reopen_request.campus_id,
    ):
        raise PermissionDenied(
            "Only a user explicitly assigned to review reopen requests for this campus can access this request."
        )
    can_review_request = reopen_request.status == GradeSubmissionReopenRequest.Status.PENDING
    if request.method == "POST" and not can_review_request:
        messages.error(request, "Only pending reopen requests can be reviewed.")
        return _redirect_back_or_default(request, "admin_portal:grade_submission_reopen_request_list")

    form = GradeSubmissionReopenReviewForm(request.POST or None)
    _style_form(form)
    if can_review_request and request.method == "POST" and form.is_valid():
        approved = form.cleaned_data["decision"] == GradeSubmissionReopenReviewForm.Decision.APPROVE
        lock = GradingGovernanceService.resolve_lock(
            offering=reopen_request.offering,
            template_period=reopen_request.template_period,
        )
        is_deadline_auto_close_request = reopen_request.submission.status in {
            GradeSubmission.Status.DRAFT,
            GradeSubmission.Status.REOPENED,
        }
        if approved and not is_deadline_auto_close_request:
            if not lock or not lock.deadline_at:
                form.add_error(
                    None,
                    "Cannot approve reopen request because no submission deadline is configured for this period scope.",
                )
            elif timezone.now() > lock.deadline_at:
                form.add_error(
                    None,
                    f"Cannot approve reopen request because the deadline passed on {lock.deadline_at:%Y-%m-%d %H:%M}.",
                )
        if not form.non_field_errors():
            before_request = model_before_after(reopen_request)
            before_submission = model_before_after(reopen_request.submission)
            try:
                updated = GradingGovernanceService.review_reopen_request(
                    request_obj=reopen_request,
                    reviewer=request.user,
                    approved=approved,
                    review_remarks=form.cleaned_data.get("review_remarks"),
                )
            except ValidationError as exc:
                form.add_error(None, "; ".join(exc.messages))
            else:
                AuditService.log_event(
                    action="APPROVE" if approved else "REJECT",
                    portal="ADMIN",
                    entity_type="GradeSubmissionReopenRequest",
                    entity_id=updated.id,
                    actor=request.user,
                    tenant=updated.tenant,
                    campus=updated.campus,
                    before_data=before_request,
                    after_data=model_before_after(updated),
                    metadata={
                        "critical_action": True,
                        "reason": (form.cleaned_data.get("review_remarks") or "").strip(),
                        "impact_summary": {
                            "offering_id": updated.offering_id,
                            "period_code": updated.template_period.code if updated.template_period_id else "",
                            "decision": "APPROVE" if approved else "REJECT",
                        },
                    },
                    request=request,
                )
                if approved:
                    refreshed_submission = GradeSubmission.objects.get(id=updated.submission_id)
                    AuditService.log_event(
                        action="REOPEN",
                        portal="ADMIN",
                        entity_type="GradeSubmission",
                        entity_id=refreshed_submission.id,
                        actor=request.user,
                        tenant=refreshed_submission.tenant,
                        campus=refreshed_submission.campus,
                        before_data=before_submission,
                        after_data=model_before_after(refreshed_submission),
                        metadata={
                            "critical_action": True,
                            "reason": (form.cleaned_data.get("review_remarks") or "").strip(),
                            "impact_summary": {
                                "offering_id": refreshed_submission.offering_id,
                                "period_id": refreshed_submission.template_period_id,
                            },
                        },
                        request=request,
                    )
                messages.success(
                    request,
                    (
                        "Reopen request approved. Faculty encoding is available for 24 hours and will lock again if not submitted."
                        if is_deadline_auto_close_request
                        else "Reopen request approved and submission reopened for 24 hours."
                    )
                    if approved
                    else "Reopen request rejected.",
                )
                return _redirect_back_or_default(request, "admin_portal:grade_submission_reopen_request_list")
    context = {
        "title": f"Review Reopen Request #{reopen_request.id}",
        "form": form,
        "reopen_request": reopen_request,
        "can_review_request": can_review_request,
    }
    context.update(_scope_context(request))
    return render(request, "admin_portal/grading/reopen_request_review.html", context)


@portal_required("ADMIN")
@permission_required("corrections.read")
def grade_correction_request_list_view(request):
    GradingGovernanceService.auto_lapse_expired_correction_windows()
    queryset = AdminScopeService.scoped_grade_correction_requests(request)
    academic_scope_filter = request.GET.get("academic_scope", "")
    if academic_scope_filter == "active":
        queryset = _dashboard_active_term_requests(request, queryset)
    if request.GET.get("term_id"):
        queryset = queryset.filter(offering__term_id=request.GET.get("term_id"))
    if request.GET.get("status"):
        queryset = queryset.filter(status=request.GET.get("status"))
    q = request.GET.get("q", "").strip()
    if q:
        queryset = queryset.filter(
            Q(offering__course__code__icontains=q)
            | Q(offering__section__code__icontains=q)
            | Q(requested_by_user__username__icontains=q)
            | Q(justification__icontains=q)
        )
    page_obj = _get_page(request, queryset)
    for row in page_obj.object_list:
        pending_step = GradingGovernanceService.get_pending_correction_step(request_obj=row)
        row.current_approval_step = pending_step
        row.current_approver_label = pending_step.approver_label if pending_step else None
        row.progress = GradingGovernanceService.correction_progress(request_obj=row)

    context = {
        "page_obj": page_obj,
        "q": q,
        "status": request.GET.get("status", ""),
        "academic_scope_filter": academic_scope_filter,
        "terms": AdminScopeService.active_scoped_terms(request),
        "status_choices": GradeCorrectionRequest.Status.choices,
    }
    context.update(_scope_context(request))
    return render(request, "admin_portal/grading/correction_request_list.html", context)


@portal_required("ADMIN")
@permission_required("corrections.create_on_behalf")
def grade_correction_request_create_on_behalf_view(request):
    GradingGovernanceService.auto_lapse_expired_correction_windows()
    tenant_id = getattr(request, "scope", {}).get("tenant_id")
    current_campus_id = getattr(request, "scope", {}).get("campus_id")
    request_data = request.POST if request.method == "POST" else request.GET

    campus_queryset = AdminScopeService.active_scoped_campuses(request).order_by("code", "name")
    selected_campus_id = _safe_int(request_data.get("campus")) or current_campus_id
    selected_campus = campus_queryset.filter(id=selected_campus_id).first() if selected_campus_id else campus_queryset.first()
    selected_campus_id = selected_campus.id if selected_campus else None

    academic_year_queryset = AdminScopeService.active_scoped_academic_years(request).order_by("-start_date", "code")
    selected_academic_year_id = _safe_int(request_data.get("academic_year"))
    selected_academic_year = (
        academic_year_queryset.filter(id=selected_academic_year_id).first()
        if selected_academic_year_id
        else academic_year_queryset.first()
    )
    selected_academic_year_id = selected_academic_year.id if selected_academic_year else None

    term_queryset = AdminScopeService.active_scoped_terms(request).select_related("academic_year")
    if selected_academic_year_id:
        term_queryset = term_queryset.filter(academic_year_id=selected_academic_year_id)
    term_queryset = term_queryset.order_by("sequence_no", "code")
    selected_term_id = _safe_int(request_data.get("term"))
    selected_term = term_queryset.filter(id=selected_term_id).first() if selected_term_id else term_queryset.first()
    selected_term_id = selected_term.id if selected_term else None

    selected_scope = ScopeService.build_scope(
        request.user,
        tenant_id=tenant_id,
        campus_id=selected_campus_id,
    )
    selected_department_ids = selected_scope.get("department_ids", [])
    base_offering_queryset = (
        CourseOffering.objects.filter(
            tenant_id=tenant_id,
            campus_id=selected_campus_id,
            academic_year_id=selected_academic_year_id,
            term_id=selected_term_id,
            is_active=True,
            academic_year__is_active=True,
            term__is_active=True,
            campus__is_active=True,
            tenant__is_active=True,
            department__is_active=True,
            program__is_active=True,
            program__department__is_active=True,
            course__is_active=True,
            section__is_active=True,
            section__department__is_active=True,
            section__program__is_active=True,
            section__program__department__is_active=True,
        )
        .filter(Q(course__department__isnull=True) | Q(course__department__is_active=True))
        .filter(
            Q(department_id__in=selected_department_ids)
            | Q(faculty_assignments__faculty_user__default_department_id__in=selected_department_ids)
        )
        .select_related("course", "section", "term", "academic_year", "campus")
        .distinct()
        .order_by("-academic_year__start_date", "term__sequence_no", "course__code", "section__code")
    )

    assignment_queryset = FacultyAssignment.objects.filter(
        offering__in=base_offering_queryset,
        is_active=True,
    ).select_related("faculty_user", "offering", "offering__section", "offering__course")
    faculty_ids = assignment_queryset.values_list("faculty_user_id", flat=True).distinct()
    faculty_queryset = User.objects.filter(id__in=faculty_ids).order_by("last_name", "first_name", "username")
    selected_faculty_id = _safe_int(request_data.get("faculty_user"))
    selected_faculty = faculty_queryset.filter(id=selected_faculty_id).first() if selected_faculty_id else None

    scoped_assignment_queryset = assignment_queryset
    if selected_faculty:
        scoped_assignment_queryset = scoped_assignment_queryset.filter(faculty_user_id=selected_faculty.id)

    section_ids = scoped_assignment_queryset.values_list("offering__section_id", flat=True).distinct()
    section_queryset = Section.objects.filter(id__in=section_ids).order_by("code", "name")
    selected_section_id = _safe_int(request_data.get("section"))
    selected_section = section_queryset.filter(id=selected_section_id).first() if selected_section_id else None

    if selected_section:
        scoped_assignment_queryset = scoped_assignment_queryset.filter(offering__section_id=selected_section.id)

    course_ids = scoped_assignment_queryset.values_list("offering__course_id", flat=True).distinct()
    course_queryset = Course.objects.filter(id__in=course_ids).order_by("code", "title")
    selected_course_id = _safe_int(request_data.get("course"))
    selected_course = course_queryset.filter(id=selected_course_id).first() if selected_course_id else None

    selected_offering = None
    if selected_faculty and selected_section and selected_course:
        selected_offering = (
            base_offering_queryset.filter(
                faculty_assignments__faculty_user_id=selected_faculty.id,
                faculty_assignments__is_active=True,
                section_id=selected_section.id,
                course_id=selected_course.id,
            )
            .distinct()
            .first()
        )

    period_queryset = GradingTemplatePeriod.objects.none()
    if selected_offering:
        try:
            eligible_periods = GradingGovernanceService.eligible_correction_periods_for_offering(
                offering=selected_offering
            )
            period_queryset = GradingTemplatePeriod.objects.filter(
                id__in=[period.id for period in eligible_periods]
            ).order_by("sequence_no", "id")
        except ValidationError:
            template = None
    else:
        template = None

    selected_period_id = _safe_int(request_data.get("template_period"))
    selected_period = period_queryset.filter(id=selected_period_id).first() if selected_period_id else None

    setup_data = request_data.copy()
    if selected_campus_id and not setup_data.get("campus"):
        setup_data["campus"] = str(selected_campus_id)
    if selected_academic_year_id and not setup_data.get("academic_year"):
        setup_data["academic_year"] = str(selected_academic_year_id)
    if selected_term_id and not setup_data.get("term"):
        setup_data["term"] = str(selected_term_id)
    setup_form = GradeCorrectionOnBehalfSetupForm(
        setup_data or None,
        campus_queryset=campus_queryset,
        academic_year_queryset=academic_year_queryset,
        term_queryset=term_queryset,
        faculty_queryset=faculty_queryset,
        section_queryset=section_queryset,
        course_queryset=course_queryset,
        period_queryset=period_queryset,
    )
    _style_form(setup_form)

    enrollments = []
    student_qs = Student.objects.none()
    activity_qs = GradeActivity.objects.none()
    score_lookup = {}
    correction_form = None

    can_select_correction = bool(selected_offering and selected_period and selected_faculty)
    recovery_error = None
    if can_select_correction:
        AdminOnBehalfSubmissionService.authorize(request.user, selected_offering)
        submission_token = (request.POST.get("submission_token", "") if request.method == "POST" else
            new_action_token(kind="ON_BEHALF", user=request.user, offering=selected_offering, period=selected_period))
        if request.method == "POST":
            try:
                recovered = AdminOnBehalfSubmissionService.recover(token=submission_token,
                    payload=AdminOnBehalfSubmissionService.payload(request.POST, request.FILES),
                    user=request.user, offering=selected_offering, period=selected_period)
            except ValidationError as exc:
                recovery_error = exc
            else:
                if recovered:
                    messages.success(request, f"Application CGR-{recovered.pk:06d} was already submitted. No new application was created.")
                    return redirect("admin_portal:grade_correction_request_review", request_id=recovered.pk)
    else:
        submission_token = ""
    correction_filing_state = (
        GradingGovernanceService.get_correction_request_filing_state(
            offering=selected_offering,
            template_period=selected_period,
        )
        if can_select_correction
        else None
    )
    can_file = bool(can_select_correction and correction_filing_state["is_allowed"])
    if can_file:
        enrollments = list(FacultyGradingService.get_active_enrollments(selected_offering))
        student_ids = [row.student_id for row in enrollments]
        student_qs = Student.objects.filter(id__in=student_ids).order_by("last_name", "first_name", "student_no")
        activity_qs = (
            GradeActivity.objects.filter(
                offering_id=selected_offering.id,
                template_period_id=selected_period.id,
                is_active=True,
            )
            .select_related("template_component", "template_subcomponent", "template_detail")
            .order_by(
                "template_component__sort_order",
                "template_subcomponent__sort_order",
                "template_detail__sort_order",
                "activity_date",
                "id",
            )
        )
        activity_ids = list(activity_qs.values_list("id", flat=True))
        score_lookup = {
            (row.student_id, row.activity_id): _format_decimal_display(row.raw_score)
            for row in StudentActivityScore.objects.filter(
                activity_id__in=activity_ids,
                student_id__in=student_ids,
                is_active=True,
            )
        }
        correction_form = GradeCorrectionRequestForm(
            request.POST or None,
            request.FILES or None,
            student_queryset=student_qs,
            activity_queryset=activity_qs,
            score_lookup=score_lookup,
            initial={"submission_token": submission_token},
        )
        _style_form(correction_form)

    if request.method == "POST":
        if not setup_form.is_valid():
            messages.error(request, "Review the petition setup fields before submitting.")
        elif not can_file:
            if can_select_correction and correction_filing_state:
                messages.error(request, correction_filing_state["message"])
            else:
                messages.error(request, "Select a valid offering, grading period, and original faculty member.")
        elif not GradingGovernanceService.is_system_correction_enabled(tenant_id=selected_offering.tenant_id):
            messages.error(request, "Correction requests are disabled by tenant policy (MANUAL_ONLY).")
        elif correction_form and correction_form.is_valid():
            try:
                if recovery_error:
                    raise recovery_error
                correction, created = AdminOnBehalfSubmissionService.submit(
                    token=submission_token,
                    payload=AdminOnBehalfSubmissionService.payload(request.POST, request.FILES),
                    user=request.user, faculty=selected_faculty,
                    on_behalf_reason=setup_form.cleaned_data["on_behalf_reason"],
                    offering=selected_offering, period=selected_period,
                    form=correction_form, request=request,
                )
            except ValidationError as exc:
                correction_form.add_error(None, "; ".join(exc.messages))
                correction_form.signature_required = isinstance(exc, CorrectionSignatureRequired)
            except OSError:
                correction_form.add_error(None, "The attachment could not be saved. Select it again and retry this submission.")
            else:
                messages.success(request, f"On-behalf correction petition CGR-{correction.pk:06d} submitted for review." if created
                    else f"Application CGR-{correction.pk:06d} was already submitted. No new application was created.")
                return redirect("admin_portal:grade_correction_request_review", request_id=correction.pk)

    context = {
        "title": "Create Correction Petition On Behalf",
        "setup_form": setup_form,
        "form": correction_form,
        "signature_required": getattr(correction_form, "signature_required", False),
        "selected_campus": selected_campus,
        "selected_academic_year": selected_academic_year,
        "selected_term": selected_term,
        "offering_count": base_offering_queryset.count(),
        "faculty_count": faculty_queryset.count(),
        "selected_offering": selected_offering,
        "selected_period": selected_period,
        "selected_faculty": selected_faculty,
        "selected_section": selected_section,
        "selected_course": selected_course,
        "can_file": can_file,
        "correction_filing_state": correction_filing_state,
        "is_submitted": (
            GradingGovernanceService.is_submitted(offering=selected_offering, template_period=selected_period)
            if selected_offering and selected_period
            else False
        ),
        "correction_students": [
            {
                "id": enrollment.student_id,
                "label": f"{enrollment.student.student_no} - {enrollment.student.last_name}, {enrollment.student.first_name}",
                "student_no": enrollment.student.student_no,
                "name": f"{enrollment.student.last_name}, {enrollment.student.first_name}",
                "status": enrollment.enrollment_status,
            }
            for enrollment in enrollments
        ],
        "correction_activities": [
            {
                "id": activity.id,
                "label": _correction_activity_label(activity),
                "title": activity.title,
                "component_name": activity.template_component.name,
                "subcomponent_name": activity.template_subcomponent.name if activity.template_subcomponent else "-",
                "detail_name": activity.template_detail.name if activity.template_detail else "-",
                "detail_weight": (
                    _format_decimal_display(activity.template_detail.weight_percentage)
                    if activity.template_detail
                    else "-"
                ),
                "detail_weight_reference_only": bool(
                    activity.template_detail
                    and activity.template_subcomponent
                    and activity.template_subcomponent.detail_computation_mode
                    == DetailComputationMode.AVERAGE_ACTIVITIES
                ),
                "entry_method_label": FacultyGradingService.score_input_mode_label(
                    FacultyGradingService.resolve_score_input_mode(
                        template_component=activity.template_component,
                        template_subcomponent=activity.template_subcomponent,
                        template_detail=activity.template_detail,
                    )
                ),
                "score_input_mode": FacultyGradingService.resolve_score_input_mode(
                    template_component=activity.template_component,
                    template_subcomponent=activity.template_subcomponent,
                    template_detail=activity.template_detail,
                ),
                "score_input_max": _format_decimal_display(
                    Decimal("100")
                    if FacultyGradingService.resolve_score_input_mode(
                        template_component=activity.template_component,
                        template_subcomponent=activity.template_subcomponent,
                        template_detail=activity.template_detail,
                    )
                    == "DIRECT_PERCENTAGE"
                    else activity.total_score
                ),
                "total_score": _format_decimal_display(activity.total_score),
            }
            for activity in activity_qs
        ],
        "correction_score_map": {
            f"{student_id}:{activity_id}": value for (student_id, activity_id), value in score_lookup.items()
        },
        "selected_grade_activity_ids": set(correction_form.data.getlist("grade_activities")) if correction_form and correction_form.is_bound else set(),
    }
    context.update(_scope_context(request))
    return render(request, "admin_portal/grading/correction_request_create_on_behalf.html", context)


@portal_required("ADMIN")
@permission_required("corrections.review")
def grade_correction_request_review_view(request, request_id: int):
    GradingGovernanceService.auto_lapse_expired_correction_windows()
    correction_request = get_object_or_404(
        AdminScopeService.scoped_grade_correction_requests(request),
        id=request_id,
    )
    GradingGovernanceService.reconcile_pending_correction_route(request_obj=correction_request)
    correction_request.refresh_from_db()
    pending_step = GradingGovernanceService.get_pending_correction_step(request_obj=correction_request)
    can_review, _, review_guard_message = GradingGovernanceService.can_user_review_correction_request(
        request_obj=correction_request,
        user=request.user,
    )
    is_final_step = GradingGovernanceService.is_final_correction_step(
        request_obj=correction_request,
        step=pending_step,
    )
    auto_apply_on_final_approval = GradingGovernanceService.is_auto_apply_score_correction_request(
        request_obj=correction_request
    )
    official_report_enabled = FeatureSettingsService.is_correction_official_report_enabled(
        tenant_id=correction_request.tenant_id
    )
    form = GradeCorrectionReviewForm(
        request.POST or None,
        require_window=False,
        initial={"expected_step_id": pending_step.pk if pending_step else None,
                 "action_token": new_action_token(kind="REVIEW", user=request.user, offering=correction_request.offering,
                    period=correction_request.template_period, request_id=correction_request.pk,
                    step_id=pending_step.pk if pending_step else None)},
    )
    _style_form(form)
    if request.method == "POST" and form.is_valid():
        if not form.cleaned_data.get("action_token") or not form.cleaned_data.get("expected_step_id"):
            form.add_error(None, "Reload this review form to obtain its approval step identity.")
        else:
            return _process_bound_correction_review(request, correction_request, pending_step, is_final_step, form)

    return _render_bound_correction_review(request, correction_request, pending_step, is_final_step, form)


def _process_bound_correction_review(request, correction_request, pending_step, is_final_step, form):
    auto_apply_on_final_approval = GradingGovernanceService.is_auto_apply_score_correction_request(
        request_obj=correction_request
    )
    before = model_before_after(correction_request)
    decision = form.cleaned_data["decision"]
    approved = decision == GradeCorrectionReviewForm.Decision.APPROVE

    try:
        updated = GradingGovernanceService.review_correction_request(
            request_obj=correction_request,
            reviewer=request.user,
            approved=approved,
            review_remarks=form.cleaned_data.get("review_remarks"),
            window_start=form.cleaned_data.get("window_start"),
            window_end=form.cleaned_data.get("window_end"),
            action_token=form.cleaned_data["action_token"], expected_step_id=form.cleaned_data["expected_step_id"],
            dispatch_notifications=False,
        )
    except ValidationError as exc:
        form.signature_required = isinstance(exc, CorrectionSignatureRequired)
        form.add_error(None, " ".join(exc.messages))
    else:
        if getattr(updated, "action_replayed", False):
            messages.success(request, "This exact review decision was already recorded.")
            return _redirect_back_or_default(request, "admin_portal:grade_correction_request_list")
        after = model_before_after(updated)
        unlock_window = getattr(updated, "unlock_window", None)
        if unlock_window:
            after["unlock_window"] = {
                "start_at": unlock_window.start_at.isoformat() if unlock_window.start_at else None,
                "end_at": unlock_window.end_at.isoformat() if unlock_window.end_at else None,
                "is_active": unlock_window.is_active,
                "is_consumed": unlock_window.is_consumed,
            }
        AuditService.log_event(
            action="APPROVE" if approved else "REJECT",
            portal="ADMIN",
            entity_type="GradeCorrectionRequest",
            entity_id=updated.id,
            actor=request.user,
            tenant=updated.tenant,
            campus=updated.campus,
            before_data=before,
            after_data=after,
            metadata={
                "critical_action": True,
                "reason": (form.cleaned_data.get("review_remarks") or "").strip(),
                "impact_summary": {
                    "offering_id": updated.offering_id,
                    "period_id": updated.template_period_id,
                    "is_final_step": is_final_step,
                    "auto_apply_on_final_approval": auto_apply_on_final_approval,
                    "decision": "APPROVE" if approved else "REJECT",
                },
            },
            request=request,
        )
        registrar_email_result = None
        handoff_email_result = None
        faculty_decision_email_result = None
        if approved and is_final_step and updated.status in {
            GradeCorrectionRequest.Status.APPROVED,
            GradeCorrectionRequest.Status.CLOSED,
        }:
            registrar_email_result = CorrectionNotificationService.send_registrar_official_report_email(
                request_obj=updated,
                trigger_role_code=pending_step.approver_role.code if pending_step and pending_step.approver_role_id else None,
            )
            faculty_decision_email_result = CorrectionNotificationService.send_correction_faculty_decision_notification(
                request_obj=updated
            )
        elif approved and not is_final_step:
            handoff_email_result = {"attempted": 0, "sent": 0, "errors": [], "reason": "queued_after_commit"}
        elif not approved:
            faculty_decision_email_result = CorrectionNotificationService.send_correction_faculty_decision_notification(
                request_obj=updated
            )
        messages.success(
            request,
            (
                "Correction request approved, applied to the gradebook, and recomputed."
                if approved and is_final_step and updated.status == GradeCorrectionRequest.Status.CLOSED
                else "Correction request approved and unlock window opened."
                if approved and is_final_step
                else "Correction request step approved. Waiting for final approver."
            )
            if approved
            else "Correction request rejected.",
        )
        if registrar_email_result:
            if registrar_email_result["errors"]:
                messages.warning(
                    request,
                    "Correction request was approved, but the registrar email could not be sent. "
                    "Please verify SMTP and registrar recipient configuration.",
                )
            elif (
                FeatureSettingsService.is_correction_registrar_auto_email_enabled(tenant_id=updated.tenant_id)
                and registrar_email_result["attempted"] == 0
            ):
                messages.warning(
                    request,
                    "Correction request was approved, but no registrar email recipient matched the current configuration "
                    "for this campus or trigger role.",
                )
        if handoff_email_result and handoff_email_result["errors"]:
            messages.warning(request, "Step approved, but the next approver notification email could not be sent.")
        elif (
            handoff_email_result
            and FeatureSettingsService.is_correction_submission_approval_email_enabled(tenant_id=updated.tenant_id)
            and handoff_email_result["attempted"] == 0
            and handoff_email_result.get("reason") != "queued_after_commit"
        ):
            messages.warning(
                request,
                "Step approved, but no email recipient matched the next approver step. "
                "Please verify role assignments and email addresses.",
            )
        if faculty_decision_email_result and faculty_decision_email_result["errors"]:
            messages.warning(request, "Decision saved, but the faculty decision notification email could not be sent.")
        elif (
            faculty_decision_email_result
            and FeatureSettingsService.is_correction_submission_approval_email_enabled(tenant_id=updated.tenant_id)
            and faculty_decision_email_result["attempted"] == 0
        ):
            messages.warning(
                request,
                "Decision saved, but the faculty decision notification email was not sent because no faculty email address is available.",
            )
        return _redirect_back_or_default(request, "admin_portal:grade_correction_request_list")

    return _render_bound_correction_review(request, correction_request, pending_step, is_final_step, form)


def _render_bound_correction_review(request, correction_request, pending_step, is_final_step, form):
    can_review, _, review_guard_message = GradingGovernanceService.can_user_review_correction_request(
        request_obj=correction_request, user=request.user)
    auto_apply_on_final_approval = GradingGovernanceService.is_auto_apply_score_correction_request(request_obj=correction_request)
    official_report_enabled = FeatureSettingsService.is_correction_official_report_enabled(tenant_id=correction_request.tenant_id)
    context = {
        "title": f"Review Correction Request #{correction_request.id}",
        "form": form,
        "signature_required": getattr(form, "signature_required", False),
        "correction_request": correction_request,
        "pending_step": pending_step,
        "is_final_step": is_final_step,
        "auto_apply_on_final_approval": auto_apply_on_final_approval,
        "official_report_enabled": official_report_enabled,
        "correction_window_hours": GradingGovernanceService.CORRECTION_WINDOW_HOURS,
        "review_guard_message": review_guard_message,
        "can_review": can_review,
        "progress": GradingGovernanceService.correction_progress(request_obj=correction_request),
    }
    context.update(_scope_context(request))
    return render(request, "admin_portal/grading/correction_request_review.html", context)


@portal_required("ADMIN")
@permission_required("corrections.review")
def grade_correction_request_official_report_view(request, request_id: int):
    correction_request = get_object_or_404(
        AdminScopeService.scoped_grade_correction_requests(request),
        id=request_id,
    )
    if not FeatureSettingsService.is_correction_official_report_enabled(tenant_id=correction_request.tenant_id):
        raise PermissionDenied("Official correction report generation is disabled.")
    if correction_request.status not in {
        GradeCorrectionRequest.Status.APPROVED,
        GradeCorrectionRequest.Status.CLOSED,
    }:
        raise PermissionDenied("Official correction report is available only after final approval.")

    pdf_bytes = CorrectionOfficialReportService.build_pdf_bytes(request_obj=correction_request, generated_by_user=request.user)
    filename = _official_correction_report_filename(correction_request)
    AuditService.log_event(
        action="DOWNLOAD_CORRECTION_OFFICIAL_REPORT",
        portal="ADMIN",
        entity_type="GradeCorrectionRequest",
        entity_id=correction_request.id,
        actor=request.user,
        tenant=correction_request.tenant,
        campus=correction_request.campus,
        metadata={
            "filename": filename,
            "content_type": "application/pdf",
            "status": correction_request.status,
        },
        request=request,
    )
    return FileResponse(
        BytesIO(pdf_bytes),
        as_attachment=False,
        filename=filename,
        content_type="application/pdf",
    )


@portal_required("ADMIN")
@permission_required("corrections.review")
def grade_correction_attachment_download_view(request, request_id: int, attachment_id: int):
    correction_request = get_object_or_404(
        AdminScopeService.scoped_grade_correction_requests(request),
        id=request_id,
    )
    attachment = get_object_or_404(
        GradeCorrectionAttachment.objects.filter(correction_request=correction_request),
        id=attachment_id,
    )
    try:
        file_handle = attachment.file.open("rb")
    except FileNotFoundError as exc:
        raise Http404("Attachment file was not found.") from exc

    AuditService.log_event(
        action="DOWNLOAD_CORRECTION_ATTACHMENT",
        portal="ADMIN",
        entity_type="GradeCorrectionAttachment",
        entity_id=attachment.id,
        actor=request.user,
        tenant=correction_request.tenant,
        campus=correction_request.campus,
        metadata={
            "correction_request_id": correction_request.id,
            "original_filename": attachment.original_filename,
            "stored_filename": attachment.file.name,
            "content_type": attachment.content_type,
            "file_size_bytes": attachment.file_size_bytes,
        },
        request=request,
    )
    return FileResponse(
        file_handle,
        as_attachment=True,
        filename=attachment.original_filename or "correction-attachment",
        content_type=attachment.content_type or "application/octet-stream",
    )
