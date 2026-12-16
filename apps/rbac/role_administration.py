"""Authorization for shared role definitions edited through either admin portal."""

from django import forms
from django.contrib.auth import get_user_model
from django.core.exceptions import PermissionDenied
from django.db.models import Q

from apps.accounts.login_obligations import lock_login_users
from apps.accounts.user_administration import (
    AccountScope, assignment_scope, consistent_assignment_scopes, require_role_mutation, with_protected_status,
)
from apps.rbac.models import Permission, Role, UserRole


CRITICAL_ROLE_CONFIRMATION = "CHANGE PERMISSIONS"
CRITICAL_PERMISSION_CODES = {
    "actual_data_reset.run",
    "admin_portal.access",
    "audit_logs.read",
    "corrections.create_on_behalf",
    "corrections.review",
    "grade_submissions.reopen",
    "grade_submissions.revert_before_deadline",
    "gradebook.view_student_identity",
    "grading_periods.lock",
    "grading_periods.reopen",
    "inactive_records.delete",
    "roles.update",
    "system_settings.update",
    "template_hotfixes.create",
    "template_hotfixes.review",
    "user_roles.update",
    "user_roles.deactivate",
    "users.login_access.update",
    "users.manage_across_campuses",
    "users.password.update",
    "users.search_across_campuses",
    "users.update",
}


class CriticalRoleChangeFields(forms.Form):
    change_reason = forms.CharField(
        required=False,
        widget=forms.Textarea(attrs={"rows": 2}),
        label="Reason for critical permission change",
        help_text="Required only when critical access is added or removed.",
    )
    confirmation_phrase = forms.CharField(
        required=False,
        label="Typed confirmation",
        help_text=f"For a critical change, type {CRITICAL_ROLE_CONFIRMATION}.",
    )


def _permission_codes_for_ids(permission_ids) -> list[str]:
    if not permission_ids:
        return []
    return list(
        Permission.objects.filter(id__in=permission_ids)
        .order_by("module", "action", "code")
        .values_list("code", flat=True)
    )


def role_permission_impact(role: Role, to_add, to_remove) -> dict:
    added_codes = _permission_codes_for_ids(to_add)
    removed_codes = _permission_codes_for_ids(to_remove)
    critical_added = [code for code in added_codes if code in CRITICAL_PERMISSION_CODES]
    critical_removed = [code for code in removed_codes if code in CRITICAL_PERMISSION_CODES]
    affected_users = (
        UserRole.objects.filter(role=role, is_active=True, user__is_active=True)
        .values("user_id")
        .distinct()
        .count() if role.pk else 0
    )
    return {
        "role_code": role.code,
        "added_permission_count": len(added_codes),
        "removed_permission_count": len(removed_codes),
        "added_permission_codes": added_codes,
        "removed_permission_codes": removed_codes,
        "critical_added_permission_codes": critical_added,
        "critical_removed_permission_codes": critical_removed,
        "critical_permission_count": len(critical_added) + len(critical_removed),
        "has_critical_change": bool(critical_added or critical_removed),
        "affected_active_user_count": affected_users,
    }


def critical_role_errors(actor, impact, values):
    if not impact["has_critical_change"]:
        return {}
    # A critical grant in a shared definition must be delegable without
    # scope restrictions. A matching direct DENY takes precedence.
    added = impact["critical_added_permission_codes"]
    if added and (
        not AccountScope(actor, "roles.update").allows(None, None, None)
        or any(not AccountScope(actor, code).allows(None, None, None) for code in added)
    ):
        raise PermissionDenied("You cannot delegate these critical permissions to a role definition.")
    errors = {}
    if not (values.get("change_reason") or "").strip():
        errors["change_reason"] = "Enter the reason for changing critical role access."
    if (values.get("confirmation_phrase") or "").strip() != CRITICAL_ROLE_CONFIRMATION:
        errors["confirmation_phrase"] = f"Type {CRITICAL_ROLE_CONFIRMATION} to confirm this critical access change."
    return errors


def apply_critical_role_errors(form, actor, impact):
    for field, error in critical_role_errors(actor, impact, form.cleaned_data).items():
        form.add_error(field, error)


def critical_role_audit(form, impact, *, confirmation_required=None):
    critical = impact["has_critical_change"]
    if confirmation_required is None:
        confirmation_required = critical
    return {
        "critical_action": critical,
        "reason": (form.cleaned_data.get("change_reason") or "").strip(),
        "confirmation_required": confirmation_required,
        "confirmation_phrase": CRITICAL_ROLE_CONFIRMATION if confirmation_required else "",
        "added_permission_codes": impact["added_permission_codes"],
        "removed_permission_codes": impact["removed_permission_codes"],
        "impact_summary": impact,
    }


def lock_role_definitions(actor, role_ids):
    """Within the write transaction, lock accounts before role definitions."""
    users = get_user_model().objects.all()
    actor = lock_login_users(users.values_list("pk", flat=True)).get(actor.pk)
    if actor is None or not actor.is_active:
        raise PermissionDenied("You cannot modify role definitions.")
    roles = Role.objects.select_for_update().filter(pk__in=role_ids).order_by("pk")
    return actor, {role.pk: role for role in roles}


def authorize_role_targets(actor, role):
    """Check active assignments, including those that would resume on activation."""
    require_role_mutation(actor, role.code)
    authority = AccountScope(actor, "roles.update")
    if not authority.grants or (None, None) in authority.denies:
        raise PermissionDenied("You cannot modify this role definition.")
    assignments = role.user_roles.filter(is_active=True)
    # The catalogue lock protects the role itself. Lock existing assignment
    # rows before relying on their scope, including edits that only change FKs.
    assignment_ids = list(assignments.order_by("pk").select_for_update().values_list("pk", flat=True))
    assignments = assignments.filter(pk__in=assignment_ids)
    if assignments.exclude(pk__in=consistent_assignment_scopes(assignments).values("pk")).exists():
        raise PermissionDenied("This role has an assignment with an inconsistent organization scope.")
    in_scope_accounts = set(authority.visible_accounts().filter(
        pk__in=assignments.values("user_id"),
    ).values_list("pk", flat=True))
    for assignment in assignments.select_related("campus", "user"):
        tenant, campus, department = assignment_scope(assignment)
        if not authority.allows(tenant, campus, department):
            raise PermissionDenied("This role affects an assignment outside your authorized scope.")
        user = assignment.user
        # A role can supply the campus anchor for a legacy account with
        # missing defaults, including when this role is currently inactive.
        role_supplies_scope = (
            tenant is not None and user.default_campus_id is None and user.default_department_id is None
            and user.default_tenant_id in (None, tenant)
        )
        if user.pk not in in_scope_accounts and not role_supplies_scope:
            raise PermissionDenied("This role affects an account outside your authorized scope.")

    if not actor.is_superuser and with_protected_status(assignments, user_field="user_id").filter(
        Q(user__is_superuser=True) | Q(has_super_admin_role=True)
    ).exists():
        raise PermissionDenied("This role affects a protected administrator account.")


def authorize_role_definition_change(actor, role, *, before_code, before_active):
    """Authorize changed role identity or state and return the effective permission impact."""
    require_role_mutation(actor, before_code, role.code)
    if before_active == role.is_active and before_code == role.code:
        return None
    if before_active or role.is_active:
        authorize_role_targets(actor, role)
    if before_active == role.is_active:
        return None
    permission_ids = list(role.role_permissions.filter(permission__is_active=True).values_list("permission_id", flat=True))
    return role_permission_impact(
        role, permission_ids if role.is_active else (), permission_ids if before_active else (),
    )
