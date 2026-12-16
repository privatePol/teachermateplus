"""Authorization shared by the administrative account and role write paths."""

from dataclasses import dataclass

from django.contrib.auth import get_user_model
from django.core.exceptions import PermissionDenied, ValidationError
from django.db.models import Exists, F, OuterRef, Q
from django.db.models.functions import Coalesce
from django.http import Http404

from apps.accounts.login_obligations import lock_login_users
from apps.rbac.models import Permission, RolePermission, UserPermission, UserRole
from apps.tenants.models import Tenant

SUPER_ADMIN = "SUPER_ADMIN"
SEARCH_ACROSS_CAMPUSES = "users.search_across_campuses"
MANAGE_ACROSS_CAMPUSES = "users.manage_across_campuses"
CHANGE_PASSWORD = "users.password.update"
ASSIGN_ROLES = "user_roles.update"
DEACTIVATE_ROLES = "user_roles.deactivate"


def effective_assignments():
    return UserRole.objects.filter(is_active=True, role__is_active=True)


def with_protected_status(queryset, *, user_field="pk"):
    return queryset.annotate(has_super_admin_role=Exists(
        effective_assignments().filter(user_id=OuterRef(user_field), role__code=SUPER_ADMIN)
    ))


def is_protected_account(user):
    return user.is_superuser or effective_assignments().filter(user=user, role__code=SUPER_ADMIN).exists()


def require_account_mutation(actor, target):
    if not actor or not actor.is_active or (not actor.is_superuser and is_protected_account(target)):
        raise PermissionDenied("This administrator account is read only.")


def lock_account_mutation(actor, target_id):
    """Call inside atomic(), before changes, audit writes or email preparation."""
    users = lock_login_users([actor.pk, target_id])
    target = users.get(target_id)
    if target is None:
        raise Http404("Account not found.")
    require_account_mutation(users.get(actor.pk), target)
    return users[actor.pk], target


def require_role_mutation(actor, *codes):
    if not actor.is_active or (not actor.is_superuser and SUPER_ADMIN in codes):
        raise PermissionDenied("The reserved SUPER_ADMIN role is read only.")


def _covers_scope(grant, target):
    return all(value is None or value == selected for value, selected in zip(grant, target))


def _overlaps_scope(grant, target):
    return all(value is None or selected is None or value == selected for value, selected in zip(grant, target))


class AccountScope:
    """Keep geographic scope and the permission grant on the same authority path."""

    def __init__(self, actor, permission_code):
        self.superuser = actor.is_active and actor.is_superuser
        self.grants = set()
        self.denies = set()
        self.departments = {}
        if not actor.is_active:
            return

        direct = UserPermission.objects.filter(
            user=actor, permission__code=permission_code, permission__is_active=True,
        ).values_list("grant_type", "tenant_id", "campus_id", "campus__tenant_id")
        allows = set()
        for grant_type, tenant, campus, campus_tenant in direct:
            scope = (tenant or campus_tenant, campus)
            if grant_type == UserPermission.GrantType.DENY:
                self.denies.add(scope)
            else:
                allows.add(scope)
        if self.superuser:
            if Permission.objects.filter(code=permission_code, is_active=True).exists():
                self.grants.add((None, None, None))
            return

        roles = effective_assignments().filter(user=actor)
        # Follow the existing Admin scope convention for dual Admin/Faculty users.
        scope_roles = roles.exclude(role__code="FACULTY")
        if scope_roles.exists():
            roles = scope_roles
        rows = list(roles.values_list(
            "role_id", "tenant_id", "campus_id", "department_id", "campus__tenant_id",
            "department__tenant_id", "department__campus_id", "department__is_active",
        ))
        granting_roles = set(RolePermission.objects.filter(
            permission__code=permission_code, permission__is_active=True, role_id__in={row[0] for row in rows},
        ).values_list("role_id", flat=True))
        for role_id, tenant, campus, department, campus_tenant, dept_tenant, dept_campus, dept_active in rows:
            if (tenant and campus and tenant != campus_tenant) or (
                department and (not dept_active or dept_campus != campus or dept_tenant != (tenant or campus_tenant))
            ):
                continue
            scope = (tenant or campus_tenant, campus, department)
            if role_id in granting_roles:
                self.grants.add(scope)
            for allow in allows:
                if _overlaps_scope(allow, scope[:2]):
                    self.grants.add((allow[0] or scope[0], allow[1] or scope[1], department))

        roots = {department for _, _, department in self.grants if department}
        if roots:
            from apps.core.services.scope import ScopeService

            self.departments = {root: ScopeService.expand_department_ids([root]) for root in roots}

    def is_denied(self, tenant_id, campus_id):
        return any(_overlaps_scope(deny, (tenant_id, campus_id)) for deny in self.denies)

    def allows(self, tenant_id, campus_id, department_id):
        target = (tenant_id, campus_id, department_id)
        if self.is_denied(tenant_id, campus_id):
            return False
        return any(
            _covers_scope(grant[:2], target[:2])
            and (grant[2] is None or department_id in self.departments[grant[2]])
            for grant in self.grants
        )

    def tenant_queryset(self, queryset):
        if any(tenant is None for tenant, _, _ in self.grants):
            visible = queryset
        else:
            visible = queryset.filter(pk__in={tenant for tenant, _, _ in self.grants})
        if (None, None) in self.denies:
            return visible.none()
        return visible.exclude(pk__in={tenant for tenant, campus in self.denies if campus is None})

    def _scoped_rows(self, queryset, *, tenant_field, campus_field, department_field):
        scope = Q(pk__in=[])
        for tenant, campus, department in self.grants:
            grant = Q(pk__isnull=False)
            if tenant is not None:
                grant &= Q(**{tenant_field: tenant})
            if campus is not None:
                grant &= Q(**{campus_field: campus})
            if department is not None:
                grant &= Q(**{f"{department_field}__in": self.departments[department]})
            scope |= grant
        return self._exclude_denied_scopes(queryset.filter(scope), tenant_field=tenant_field, campus_field=campus_field)

    def _exclude_denied_scopes(self, queryset, *, tenant_field, campus_field):
        for tenant, campus in self.denies:
            deny = Q(pk__isnull=False)
            if tenant is not None:
                deny &= Q(**{tenant_field: tenant}) | Q(**{f"{tenant_field}__isnull": True})
            if campus is not None:
                deny &= Q(**{campus_field: campus}) | Q(**{f"{campus_field}__isnull": True})
            queryset = queryset.exclude(deny)
        return queryset

    def scoped_assignments(self, queryset):
        return self._scoped_rows(
            consistent_assignment_scopes(queryset),
            tenant_field="actual_tenant", campus_field="campus_id", department_field="department_id",
        )

    def scoped_departments(self, queryset):
        return self._scoped_rows(
            queryset, tenant_field="tenant_id", campus_field="campus_id", department_field="pk",
        )

    def assignment_history(self, queryset):
        """Read history from authorized tenants, including their other campuses."""
        rows = consistent_assignment_scopes(queryset)
        rows_in_tenant = Q(actual_tenant__in=self.tenant_queryset(Tenant.objects.all()).values("pk"))
        if self.allows(None, None, None):
            rows_in_tenant |= Q(actual_tenant__isnull=True)
        return self._exclude_denied_scopes(
            rows.filter(rows_in_tenant), tenant_field="actual_tenant", campus_field="campus_id",
        )

    def visible_accounts(self, queryset=None, *, expand_campuses=False):
        if queryset is None:
            queryset = get_user_model().objects.all()
        if self.superuser and not self.denies:
            return queryset if self.grants else queryset.none()
        queryset = queryset.alias(account_tenant=Coalesce("default_tenant_id", "default_campus__tenant_id"))
        fields = dict(tenant_field="account_tenant", campus_field="default_campus_id",
                      department_field="default_department_id")
        def defaults(authority, rows):
            if not expand_campuses:
                return authority._scoped_rows(rows, **fields)
            tenants = {tenant for tenant, campus, department in authority.grants if department is None and not any(
                _covers_scope(deny, (tenant, campus)) for deny in authority.denies
            )}
            if None not in tenants:
                rows = rows.filter(account_tenant__in=tenants)
            return authority._exclude_denied_scopes(rows, tenant_field=fields["tenant_field"],
                                                     campus_field=fields["campus_field"])

        scoped_defaults = defaults(self, queryset)
        if self.superuser and not expand_campuses:
            return scoped_defaults
        # An account without defaults is visible only through an effective,
        # explicitly anchored assignment. A global or historical row is insufficient.
        role_access = self.scoped_assignments(effective_assignments().filter(user_id=OuterRef("pk"))).filter(
            actual_tenant__isnull=False,
        )
        role_only = queryset.filter(
            default_campus__isnull=True, default_department__isnull=True,
        ).filter(
            Q(default_tenant__isnull=True) & Exists(role_access)
            | Exists(role_access.filter(actual_tenant=OuterRef("default_tenant_id"))),
        )
        scoped_defaults = scoped_defaults.filter(
            Q(account_tenant__isnull=False),
            Q(default_campus__isnull=True) | Q(default_campus__tenant_id=F("account_tenant")),
            Q(default_department__isnull=True)
            | Q(default_department__campus_id=F("default_campus_id"), default_department__tenant_id=F("account_tenant")),
        )
        return scoped_defaults if expand_campuses else scoped_defaults | role_only

    def expanded_default_accounts(self, boundary, queryset=None, *, exact_boundary=False):
        rows = self.visible_accounts(queryset, expand_campuses=True)
        if exact_boundary:
            return boundary._scoped_rows(rows, tenant_field="account_tenant", campus_field="default_campus_id",
                                         department_field="default_department_id")
        return boundary.visible_accounts(rows, expand_campuses=True)

    def for_account_mutation(self, actor, queryset=None):
        return self.visible_accounts(queryset) | self.expanded_default_accounts(
            AccountScope(actor, MANAGE_ACROSS_CAMPUSES), queryset, exact_boundary=True,
        )

    def allows_account_scope(self, actor, scope):
        if self.allows(*scope):
            return True
        tenant_id = scope[0]
        return (
            tenant_id is not None
            and any(tenant in (None, tenant_id) and department is None and not any(
                _covers_scope(deny, (tenant, campus)) for deny in self.denies
            ) for tenant, campus, department in self.grants)
            and not self.is_denied(*scope[:2])
            and AccountScope(actor, MANAGE_ACROSS_CAMPUSES).allows(*scope)
        )


def consistent_assignment_scopes(queryset):
    return queryset.alias(actual_tenant=Coalesce("tenant_id", "campus__tenant_id")).filter(
        Q(campus__isnull=True) | Q(campus__tenant_id=F("actual_tenant")),
        Q(department__isnull=True) | Q(department__campus_id=F("campus_id"), department__tenant_id=F("actual_tenant")),
    )


def assignment_scope(assignment):
    return (
        assignment.tenant_id or (assignment.campus.tenant_id if assignment.campus_id else None),
        assignment.campus_id,
        assignment.department_id,
    )


def discoverable_accounts(actor, authority=None):
    authority = authority or AccountScope(actor, "users.read")
    return authority.visible_accounts() | authority.expanded_default_accounts(
        AccountScope(actor, SEARCH_ACROSS_CAMPUSES),
    )


def role_target_accounts(actor, authority):
    return authority.visible_accounts() | discoverable_accounts(actor)


def visible_assignments(actor, target, *, authority):
    assignments = target.user_roles.select_related("role", "tenant", "campus__tenant", "department").order_by(
        "-assigned_at", "-pk",
    )
    return authority.assignment_history(assignments) | AccountScope(actor, "users.read").assignment_history(assignments)


def replacement_default_assignments(user, *, excluding):
    return consistent_assignment_scopes(effective_assignments().filter(
        user=user, campus__is_active=True, campus__tenant__is_active=True,
    ).exclude(pk=excluding)).filter(
        Q(department__isnull=True) | Q(department__is_active=True),
    ).select_related("role", "tenant", "campus__tenant", "department")


def effective_scopes(user, *, excluding=None):
    """An invalid effective row cannot establish coverage or count as global."""
    rows = effective_assignments().filter(user=user).exclude(pk=excluding).select_related("campus", "department")
    for row in rows:
        scope = assignment_scope(row)
        if row.campus_id and row.campus.tenant_id != scope[0]:
            yield None
        elif row.department_id and (
            row.department.campus_id != row.campus_id or row.department.tenant_id != scope[0]
        ):
            yield None
        else:
            yield scope


def default_scope(user, *, strict=False):
    tenant_id, campus_id, department_id = user.default_tenant_id, user.default_campus_id, user.default_department_id
    if campus_id and (tenant_id is None or strict):
        campus_tenant = user.default_campus.tenant_id
        if strict and tenant_id not in (None, campus_tenant):
            raise PermissionDenied("The account's tenant and campus are inconsistent.")
        tenant_id = tenant_id or campus_tenant
    if strict and department_id and (
        user.default_department.campus_id != campus_id or user.default_department.tenant_id != tenant_id
    ):
        raise PermissionDenied("The account's department is outside its organization scope.")
    return tenant_id, campus_id, department_id


@dataclass(frozen=True)
class AccountAuditScope:
    tenant_id: int | None = None
    campus_id: int | None = None
    department_id: int | None = None
    global_only: bool = False

    def audit_kwargs(self):
        return {"tenant": self.tenant_id, "campus": self.campus_id, "global_only": self.global_only}

    def snapshot(self):
        return {"tenant_id": self.tenant_id, "campus_id": self.campus_id, "department_id": self.department_id}


def account_audit_scope(user):
    """Resolve an audit target without changing account authorization or defaults."""
    defaults = default_scope(user, strict=True)
    if any(value is not None for value in defaults):
        return AccountAuditScope(*defaults)

    scopes = set(effective_scopes(user))
    if None in scopes:
        return AccountAuditScope(global_only=True)
    anchors = {(tenant_id, campus_id) for tenant_id, campus_id, _ in scopes}
    if len(anchors) > 1:
        return AccountAuditScope(global_only=True)
    if not anchors:
        return AccountAuditScope()
    tenant_id, campus_id = anchors.pop()
    departments = {department_id for _, _, department_id in scopes}
    return AccountAuditScope(tenant_id, campus_id, departments.pop() if len(departments) == 1 else None)


def covers_default_scope(assignment, target_scope):
    return assignment is not None and all(
        default is None or assigned in (None, default) for assigned, default in zip(assignment, target_scope)
    )


def default_scope_is_covered(user, scopes, *, adding=None, target_scope=None):
    if user.is_superuser:
        return True
    if target_scope is None:
        target_scope = default_scope(user)
    scopes = list(scopes)
    if adding is not None:
        scopes.append(adding)
    return not scopes or any(covers_default_scope(scope, target_scope) for scope in scopes)


def ensure_default_scope(user, *, adding=None, excluding=None):
    if not default_scope_is_covered(user, effective_scopes(user, excluding=excluding), adding=adding):
        raise ValidationError(
            "Role scope mismatch: the user's active assignments must cover their default "
            "tenant, campus and department. Assign a matching scoped role first or update the user defaults."
        )


def role_deletion_reason(role):
    if role.is_system or role.code == SUPER_ADMIN:
        return "System and reserved roles cannot be hard-deleted."
    if role.is_active:
        return "Deactivate the role before requesting hard deletion."
    if role.user_roles.exists():
        return "Keep this role inactive to preserve its assignment history."
    return ""


class SuperuserSecurityAdminMixin:
    """Django admin has no TeacherMate+ tenant/department mutation policy."""

    def has_add_permission(self, request):
        return request.user.is_superuser and super().has_add_permission(request)

    def has_change_permission(self, request, obj=None):
        return request.user.is_superuser and super().has_change_permission(request, obj)

    def has_delete_permission(self, request, obj=None):
        return request.user.is_superuser and super().has_delete_permission(request, obj)
