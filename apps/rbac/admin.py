from django import forms
from django.contrib import admin
from django.core.exceptions import PermissionDenied
from django.db import transaction

from apps.accounts.user_administration import SuperuserSecurityAdminMixin, require_role_mutation, role_deletion_reason
from apps.core.services.audit import AuditService

from .role_administration import (
    CRITICAL_PERMISSION_CODES, CriticalRoleChangeFields, authorize_role_definition_change,
    authorize_role_targets, critical_role_audit, critical_role_errors, lock_role_definitions,
    role_permission_impact,
)

from .models import Permission, Role, RolePermission, UserPermission, UserRole


class NativeRoleForm(forms.ModelForm, CriticalRoleChangeFields):
    class Meta:
        model = Role
        fields = "__all__"


class NativeRolePermissionForm(forms.ModelForm, CriticalRoleChangeFields):
    class Meta:
        model = RolePermission
        fields = "__all__"


def _validate_native_critical_change(form, actor, impact):
    errors = critical_role_errors(actor, impact, form.cleaned_data)
    if errors:
        raise PermissionDenied(" ".join(errors.values()))


@admin.register(Role)
class RoleAdmin(SuperuserSecurityAdminMixin, admin.ModelAdmin):
    form = NativeRoleForm
    list_display = ("code", "name", "is_system", "is_active")
    search_fields = ("code", "name")
    list_filter = ("is_system", "is_active")

    @transaction.atomic
    def save_model(self, request, obj, form, change):
        if not change:
            return super().save_model(request, obj, form, change)
        actor, roles = lock_role_definitions(request.user, [obj.pk])
        original = roles[obj.pk]
        activating = obj.is_active and not original.is_active
        impact = authorize_role_definition_change(
            actor, obj, before_code=original.code, before_active=original.is_active,
        )
        if activating:
            _validate_native_critical_change(form, actor, impact)
        super().save_model(request, obj, form, change)
        if impact or original.code != obj.code:
            AuditService.log_event(
                action="UPDATE", portal="ADMIN", entity_type="Role", entity_id=obj.pk, actor=actor,
                tenant=None, campus=None,
                before_data={"code": original.code, "is_active": original.is_active},
                after_data={"code": obj.code, "is_active": obj.is_active},
                metadata=critical_role_audit(
                    form, impact, confirmation_required=activating and impact["has_critical_change"],
                ) if impact else None,
                request=request,
            )

    def has_delete_permission(self, request, obj=None):
        return super().has_delete_permission(request, obj) and (obj is None or not role_deletion_reason(obj))

    def delete_model(self, request, obj):
        self.delete_queryset(request, Role.objects.filter(pk=obj.pk))

    @transaction.atomic
    def delete_queryset(self, request, queryset):
        roles = list(queryset.order_by("pk").select_for_update())
        for role in roles:
            if not self.has_delete_permission(request, role):
                raise PermissionDenied(role_deletion_reason(role))
        super().delete_queryset(request, queryset.filter(pk__in=[role.pk for role in roles]))


@admin.register(Permission)
class PermissionAdmin(SuperuserSecurityAdminMixin, admin.ModelAdmin):
    list_display = ("code", "module", "action", "is_active")
    search_fields = ("code", "module", "action")
    list_filter = ("module", "action", "is_active")

    @transaction.atomic
    def save_model(self, request, obj, form, change):
        if change and {"code", "is_active"}.intersection(form.changed_data):
            # Permission catalog changes must not restore a critical grant
            # on an active role outside the guarded role editor.
            actor, roles = lock_role_definitions(
                request.user, Role.objects.filter(
                    is_active=True, role_permissions__permission_id=obj.pk,
                ).values_list("pk", flat=True),
            )
            original = Permission.objects.select_for_update().get(pk=obj.pk)
            if roles and (original.is_active or obj.is_active):
                for role in roles.values():
                    authorize_role_targets(actor, role)
                if {original.code, obj.code} & CRITICAL_PERMISSION_CODES:
                    raise PermissionDenied(
                        "Remove active role bindings in the Admin Portal before changing this critical permission."
                    )
        super().save_model(request, obj, form, change)


@admin.register(UserRole)
class UserRoleAdmin(SuperuserSecurityAdminMixin, admin.ModelAdmin):
    list_display = ("user", "role", "tenant", "campus", "department", "is_active", "assigned_at")
    search_fields = ("user__username", "role__code")
    list_filter = ("role", "tenant", "campus", "department", "is_active")

    def has_delete_permission(self, request, obj=None):
        return False


@admin.register(RolePermission)
class RolePermissionAdmin(SuperuserSecurityAdminMixin, admin.ModelAdmin):
    form = NativeRolePermissionForm
    list_display = ("role", "permission")
    search_fields = ("role__code", "permission__code")
    list_filter = ("role",)

    @transaction.atomic
    def save_model(self, request, obj, form, change):
        previous = RolePermission.objects.get(pk=obj.pk) if change else None
        if previous and (previous.role_id, previous.permission_id) == (obj.role_id, obj.permission_id):
            return super().save_model(request, obj, form, change)
        role_ids = {obj.role_id}
        if previous:
            role_ids.add(previous.role_id)
        actor, roles = lock_role_definitions(request.user, role_ids)
        if set(roles) != role_ids:
            raise PermissionDenied("One of the selected roles changed. Reload and try again.")
        # Recheck the existing binding after obtaining the same locks as
        # role reactivation and the portal permission editor.
        if previous and not RolePermission.objects.filter(
            pk=previous.pk, role_id=previous.role_id, permission_id=previous.permission_id,
        ).exists():
            raise PermissionDenied("This role permission changed. Reload and try again.")
        impacts = {}
        for role in roles.values():
            if role.is_active:
                authorize_role_targets(actor, role)
            else:
                require_role_mutation(actor, role.code)
            added = [obj.permission_id] if role.pk == obj.role_id else []
            removed = [previous.permission_id] if previous and role.pk == previous.role_id else []
            impact = role_permission_impact(role, added, removed)
            _validate_native_critical_change(form, actor, impact)
            impacts[role.pk] = impact
        super().save_model(request, obj, form, change)
        for role_id, impact in impacts.items():
            AuditService.log_event(
                action="UPDATE", portal="ADMIN", entity_type="RolePermission", entity_id=role_id, actor=actor,
                tenant=None, campus=None, metadata=critical_role_audit(form, impact), request=request,
            )

    def delete_model(self, request, obj):
        self.delete_queryset(request, RolePermission.objects.filter(pk=obj.pk))

    @transaction.atomic
    def delete_queryset(self, request, queryset):
        bindings = list(queryset.values_list("pk", "role_id", "permission_id"))
        actor, roles = lock_role_definitions(request.user, {role_id for _, role_id, _ in bindings})
        if not roles:
            return
        if set(queryset.values_list("pk", "role_id", "permission_id")) != set(bindings):
            raise PermissionDenied("These role permissions changed. Reload and try again.")
        if queryset.filter(permission__code__in=CRITICAL_PERMISSION_CODES).exists():
            raise PermissionDenied("Remove critical grants in the Admin Portal role permission editor.")
        for role in roles.values():
            if role.is_active:
                authorize_role_targets(actor, role)
        super().delete_queryset(request, queryset.filter(pk__in=[pk for pk, _, _ in bindings]))


@admin.register(UserPermission)
class UserPermissionAdmin(SuperuserSecurityAdminMixin, admin.ModelAdmin):
    list_display = ("user", "permission", "grant_type", "tenant", "campus", "created_at")
    search_fields = ("user__username", "permission__code")
    list_filter = ("grant_type", "tenant", "campus")
