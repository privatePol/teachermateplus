from types import SimpleNamespace

from django.urls import reverse

from apps.core.services.menu import MenuService
from apps.core.services.features import FeatureSettingsService
from apps.core.services.permissions import PermissionService
from apps.academics.services import AcademicGovernanceService
from apps.rbac.models import UserRole


_DEPARTMENTAL_EXAM_ACTIVE_ROUTES = {
    "FACULTY": {
        "DE_EXAM_FACULTY_RESOURCES": {
            "departmental_exams:resources",
            "departmental_exams:answer_sheet",
        },
        "DE_EXAM_MY_QUESTIONS": {
            "departmental_exams:my_questions",
            "departmental_exams:my_question_create",
            "departmental_exams:my_question_edit",
            "departmental_exams:my_historical_question_edit",
            "departmental_exams:my_case_create",
            "departmental_exams:my_case_edit",
            "departmental_exams:my_historical_case_edit",
            "departmental_exams:my_case_member_add",
            "departmental_exams:my_case_member_edit",
        },
        "DE_EXAM_FACULTY_CONTRIBUTIONS": {
            "departmental_exams:contribution_list",
            "departmental_exams:contribution_workspace",
            "departmental_exams:questionnaire_print",
            "departmental_exams:question_create",
            "departmental_exams:question_edit",
            "departmental_exams:question_delete",
            "departmental_exams:question_reorder",
            "departmental_exams:csv_template",
            "departmental_exams:csv_upload",
            "departmental_exams:csv_preview",
            "departmental_exams:csv_error_report",
            "departmental_exams:csv_confirm",
            "departmental_exams:contribution_submit",
        },
    },
    "ADMIN": {
        "DE_EXAM_CYCLES": {
            "departmental_exams:cycle_list",
            "departmental_exams:cycle_create",
            "departmental_exams:cycle_configuration",
            "departmental_exams:cycle_apply_defaults",
            "departmental_exams:cycle_open",
            "departmental_exams:cycle_close",
            "departmental_exams:cycle_course_list",
        },
        "DE_EXAM_ASSIGNED_COURSES": {
            "departmental_exams:assigned_course_examinations",
            "departmental_exams:cycle_course_administration",
            "departmental_exams:cycle_course_exempt",
            "departmental_exams:cycle_course_restore",
            "departmental_exams:course_configuration",
            "departmental_exams:course_remove_overrides",
            "departmental_exams:course_contribution_open",
            "departmental_exams:course_contribution_close",
            "departmental_exams:course_contribution_reopen",
            "departmental_exams:course_configuration_revert",
            "departmental_exams:blueprint_configuration",
            "departmental_exams:blueprint_review",
            "departmental_exams:question_placement",
            "departmental_exams:scenario_save",
            "departmental_exams:scenario_delete",
        },
        "DE_EXAM_CONTRIBUTOR_MONITORING": {
            "departmental_exams:contributor_monitoring",
            "departmental_exams:roster_action",
            "departmental_exams:blocked_contribution_resolve",
        },
        "DE_EXAM_PLANNING_READINESS": {
            "departmental_exams:planning_readiness",
            "departmental_exams:planning_readiness_print",
        },
        "DE_EXAM_QUESTIONNAIRE_PRINT_RELEASE": {
            "departmental_exams:questionnaire_print_release",
        },
    },
}


def _add_departmental_exam_resources_menu(menu):
    for group in menu:
        if group["group"].code != "DEPARTMENTAL_EXAMS":
            continue
        if any(
            node["item"].code == "DE_EXAM_FACULTY_RESOURCES"
            for node in group["items"]
        ):
            return
        group["items"].append(
            {
                "item": SimpleNamespace(
                    code="DE_EXAM_FACULTY_RESOURCES",
                    label="Resources",
                ),
                "url": reverse("departmental_exams:resources"),
                "children": [],
                "visible": True,
            }
        )
        return


def _add_my_questions_menu(menu):
    for group in menu:
        if group["group"].code != "DEPARTMENTAL_EXAMS":
            continue
        if any(
            node["item"].code == "DE_EXAM_MY_QUESTIONS"
            for node in group["items"]
        ):
            return
        group["items"].append(
            {
                "item": SimpleNamespace(
                    code="DE_EXAM_MY_QUESTIONS",
                    label="My Questions",
                ),
                "url": reverse("departmental_exams:my_questions"),
                "children": [],
                "visible": True,
            }
        )
        return


def _mark_departmental_exam_active_menu(request, menu, portal):
    resolver_match = getattr(request, "resolver_match", None)
    current_route = getattr(resolver_match, "view_name", None)
    active_code = next(
        (
            code
            for code, route_names in _DEPARTMENTAL_EXAM_ACTIVE_ROUTES.get(
                portal, {}
            ).items()
            if current_route in route_names
        ),
        None,
    )
    departmental_codes = set(
        _DEPARTMENTAL_EXAM_ACTIVE_ROUTES.get(portal, {})
    )
    for group in menu:
        for node in group["items"]:
            if node["item"].code in departmental_codes:
                node["is_active"] = node["item"].code == active_code


def _admin_role_label(user, *, tenant_id=None, campus_id=None):
    if user.is_superuser:
        return "Superadmin"

    roles_qs = (
        UserRole.objects.filter(
            user=user,
            is_active=True,
            role__is_active=True,
            role__role_permissions__permission__code="admin_portal.access",
            role__role_permissions__permission__is_active=True,
        )
        .select_related("role")
        .order_by("role__name", "role__code")
    )
    if tenant_id is not None:
        roles_qs = roles_qs.filter(tenant_id__in=[tenant_id, None])
    if campus_id is not None:
        roles_qs = roles_qs.filter(campus_id__in=[campus_id, None])

    role_names = []
    for user_role in roles_qs:
        label = user_role.role.name or user_role.role.code
        if label not in role_names:
            role_names.append(label)

    if not role_names:
        return ""
    if len(role_names) > 3:
        return ", ".join(role_names[:3]) + f" +{len(role_names) - 3}"
    return ", ".join(role_names)


def portal_menu(request):
    portal = None
    if request.path.startswith("/admin-portal/"):
        portal = "ADMIN"
    elif request.path.startswith("/faculty/"):
        portal = "FACULTY"

    if not portal or not request.user.is_authenticated:
        return {"current_portal": portal, "portal_menu": [], "effective_permissions": set()}

    scope = getattr(request, "scope", {})
    dashboard_permissions = getattr(request, "_admin_dashboard_permissions", None)
    permission_key = (request.user.pk, scope.get("tenant_id"), scope.get("campus_id"))
    if portal == "ADMIN" and dashboard_permissions and dashboard_permissions[:3] == permission_key:
        permissions = dashboard_permissions[3]
    else:
        permissions = PermissionService.get_effective_permission_codes(
            request.user, tenant_id=scope.get("tenant_id"), campus_id=scope.get("campus_id"),
        )
    menu = MenuService.get_menu_tree(
        request.user,
        portal=portal,
        tenant_id=scope.get("tenant_id"),
        campus_id=scope.get("campus_id"),
        effective_codes=permissions,
    )
    if portal in {"ADMIN", "FACULTY"}:
        # Departmental Exam Stage 5 menu visibility has owner/source and
        # exact-responsibility requirements beyond a generic permission row.
        # This read-only filter keeps navigation aligned with direct routes.
        from apps.departmental_exams.contribution_selectors import (
            ContributionMonitoringSelector,
            ContributionSelector,
        )

        if portal == "FACULTY":
            from apps.departmental_exams.my_questions import authoring_scopes

            tenant_id = scope.get("tenant_id") or getattr(
                request.user, "default_tenant_id", None
            )
            campus_id = scope.get("campus_id")
            stage5_visible = ContributionSelector.faculty_navigation_visible(
                user=request.user,
                tenant_id=tenant_id,
                campus_id=campus_id,
            )
            stage5_code = "DE_EXAM_FACULTY_CONTRIBUTIONS"
            if tenant_id and campus_id and authoring_scopes(
                user=request.user,
                tenant_id=tenant_id,
                campus_id=campus_id,
            ):
                _add_my_questions_menu(menu)
            if stage5_visible:
                _add_departmental_exam_resources_menu(menu)
        else:
            stage5_visible = ContributionMonitoringSelector.navigation_visible(
                user=request.user,
                tenant_id=scope.get("tenant_id"),
            )
            stage5_code = "DE_EXAM_CONTRIBUTOR_MONITORING"
        if not stage5_visible:
            for group in menu:
                group["items"] = [
                    node for node in group["items"] if node["item"].code != stage5_code
                ]
            menu = [group for group in menu if group["items"]]
        if portal == "ADMIN":
            from apps.departmental_exams.planning_readiness import (
                PlanningReadinessAuthorizationService,
            )

            planning_visible = PlanningReadinessAuthorizationService.scope_for_permission(
                user=request.user,
                tenant_id=scope.get("tenant_id"),
                permission_code=PlanningReadinessAuthorizationService.VIEW_PERMISSION,
            ).allows_anything()
            if not planning_visible:
                for group in menu:
                    group["items"] = [
                        node
                        for node in group["items"]
                        if node["item"].code != "DE_EXAM_PLANNING_READINESS"
                    ]
                menu = [group for group in menu if group["items"]]
    if portal == "FACULTY":
        sequence = ("DEPARTMENTAL_EXAMS", "ASSESSMENT_CHECKING", "FACULTY_ATTENDANCE")
        positions = [index for index, entry in enumerate(menu) if entry["group"].code in sequence]
        ordered = sorted((menu[index] for index in positions), key=lambda entry: sequence.index(entry["group"].code))
        for index, entry in zip(positions, ordered, strict=True):
            menu[index] = entry
            if entry["group"].code == "DEPARTMENTAL_EXAMS":
                entry["group"].label = "Exam Builder"
            if entry["group"].code == "ASSESSMENT_CHECKING":
                for node in entry["items"]:
                    if node["item"].code == "ASSESSMENT_CHECKING_HOME":
                        node["item"].label = "TMP ScanDesk"
    _mark_departmental_exam_active_menu(request, menu, portal)
    admin_academic_performance_insights_enabled = False
    faculty_quick_tour_enabled = False
    faculty_grade_prediction_enabled = False
    faculty_at_risk_monitor_enabled = False
    faculty_academic_interventions_enabled = False
    exit_pulse_enabled = False
    faculty_portal_identity_warning = None
    if portal == "FACULTY":
        faculty_tenant_id = scope.get("tenant_id") or getattr(request.user, "default_tenant_id", None)
        faculty_quick_tour_enabled = FeatureSettingsService.is_faculty_quick_tour_enabled(
            tenant_id=faculty_tenant_id,
            default=True,
        )
        faculty_grade_prediction_enabled = FeatureSettingsService.can_user_access_grade_prediction(
            user=request.user,
            tenant_id=faculty_tenant_id,
        )
        faculty_at_risk_monitor_enabled = (
            faculty_grade_prediction_enabled
            and FeatureSettingsService.is_grade_prediction_at_risk_enabled(
                tenant_id=faculty_tenant_id,
                default=True,
            )
        )
        faculty_academic_interventions_enabled = (
            "academic_interventions.manage_own" in permissions
            and FeatureSettingsService.is_student_academic_intervention_tracking_enabled(
                tenant_id=faculty_tenant_id,
                default=False,
            )
        )
        exit_pulse_enabled = (
            "exit_pulse.use" in permissions
            and FeatureSettingsService.is_exit_pulse_enabled(
                tenant_id=faculty_tenant_id,
                default=True,
            )
        )
        has_faculty_role = UserRole.objects.filter(
            user=request.user,
            is_active=True,
            role__is_active=True,
            role__code="FACULTY",
        ).exists()
        if request.user.is_superuser or not has_faculty_role:
            faculty_portal_identity_warning = (
                "You are viewing the Faculty Portal using "
                f"{request.user.full_name or request.user.username}. "
                "Browser tabs share the same login session. Use an incognito window, separate browser, or separate "
                "browser profile when testing a different faculty account."
            )
    admin_active_academic_year = None
    admin_active_term = None
    admin_user_role_label = ""
    faculty_active_academic_year = None
    faculty_active_term = None
    if portal == "ADMIN" and scope.get("tenant_id"):
        dashboard_academic_scope = getattr(request, "_admin_dashboard_academic_scope", None)
        if dashboard_academic_scope and dashboard_academic_scope[0] == scope.get("tenant_id"):
            admin_active_academic_year, admin_active_term = dashboard_academic_scope[1:]
        else:
            admin_active_academic_year, admin_active_term = AcademicGovernanceService.resolve_active_scope(
                tenant_id=scope.get("tenant_id")
            )
        admin_academic_performance_insights_enabled = (
            FeatureSettingsService.is_academic_performance_insights_enabled(
                tenant_id=scope.get("tenant_id"),
                default=False,
            )
        )
        if not admin_academic_performance_insights_enabled:
            for group in menu:
                group["items"] = [
                    node
                    for node in group["items"]
                    if node["item"].code != "ACADEMIC_PERFORMANCE_INSIGHTS"
                ]
            menu = [group for group in menu if group["items"]]
        else:
            # Resolve existing authorized menu records without reseeding or
            # changing the legacy route used by reports and CSV exports.
            for group in menu:
                for node in group["items"]:
                    if node["item"].code == "ACADEMIC_PERFORMANCE_INSIGHTS":
                        node["url"] = reverse("admin_portal:unified_academic_insights_preview")
        if not FeatureSettingsService.is_student_academic_intervention_tracking_enabled(
            tenant_id=scope.get("tenant_id"), default=False
        ):
            for group in menu:
                group["items"] = [
                    node for node in group["items"] if node["item"].code != "ACADEMIC_INTERVENTION_TRACKING"
                ]
            menu = [group for group in menu if group["items"]]
        admin_orientation_feedback_enabled = FeatureSettingsService.is_orientation_feedback_enabled(
            tenant_id=scope.get("tenant_id"),
            default=True,
        )
        if not admin_orientation_feedback_enabled:
            for group in menu:
                group["items"] = [
                    node
                    for node in group["items"]
                    if node["item"].code != "ORIENTATION_FEEDBACK"
                ]
            menu = [group for group in menu if group["items"]]
    if portal == "ADMIN":
        admin_user_role_label = _admin_role_label(
            request.user,
            tenant_id=scope.get("tenant_id"),
            campus_id=scope.get("campus_id"),
        )
    if portal == "FACULTY":
        faculty_tenant_id = scope.get("tenant_id") or getattr(request.user, "default_tenant_id", None)
        if faculty_tenant_id:
            faculty_active_academic_year, faculty_active_term = AcademicGovernanceService.resolve_active_scope(
                tenant_id=faculty_tenant_id
            )

    return {
        "current_portal": portal,
        "portal_menu": menu,
        "effective_permissions": permissions,
        "faculty_quick_tour_enabled": faculty_quick_tour_enabled,
        "faculty_grade_prediction_enabled": faculty_grade_prediction_enabled,
        "faculty_at_risk_monitor_enabled": faculty_at_risk_monitor_enabled,
        "faculty_academic_interventions_enabled": faculty_academic_interventions_enabled,
        "exit_pulse_enabled": exit_pulse_enabled,
        "faculty_portal_identity_warning": faculty_portal_identity_warning,
        "admin_active_academic_year": admin_active_academic_year,
        "admin_active_term": admin_active_term,
        "admin_user_role_label": admin_user_role_label,
        "admin_academic_performance_insights_enabled": admin_academic_performance_insights_enabled,
        "faculty_active_academic_year": faculty_active_academic_year,
        "faculty_active_term": faculty_active_term,
    }
