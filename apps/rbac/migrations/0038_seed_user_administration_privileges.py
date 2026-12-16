from django.db import migrations


def seed_privileges(apps, schema_editor):
    alias = schema_editor.connection.alias
    permissions = apps.get_model("rbac", "Permission").objects.using(alias)
    bindings = apps.get_model("rbac", "RolePermission").objects.using(alias)
    direct = apps.get_model("rbac", "UserPermission").objects.using(alias)
    roles = apps.get_model("rbac", "Role").objects.using(alias)

    def seed(module, action, description):
        return permissions.get_or_create(
            code=f"{module}.{action}",
            defaults={"module": module, "action": action, "description": description},
        )

    for module, action, source_code, description in (
        ("users", "password.update", "users.update", "Change user passwords at an authorized account scope."),
        ("user_roles", "deactivate", "user_roles.update", "Deactivate user roles at an authorized assignment scope."),
    ):
        permission, created = seed(module, action, description)
        source = permissions.filter(code=source_code).first()
        if not created or source is None:
            continue
        if source.is_active:
            for role_id in bindings.filter(permission_id=source.pk).values_list("role_id", flat=True):
                bindings.get_or_create(role_id=role_id, permission_id=permission.pk)
        for row in direct.filter(permission_id=source.pk).iterator():
            if source.is_active or row.grant_type == "DENY":
                direct.get_or_create(
                    user_id=row.user_id, permission_id=permission.pk, tenant_id=row.tenant_id,
                    campus_id=row.campus_id, grant_type=row.grant_type,
                )

    search, created = seed("users", "search_across_campuses", "Search users across campuses in an authorized tenant.")
    if created:
        for role_id in roles.filter(code__in=["CAMPUS_ADMIN", "TENANT_ADMIN", "SUPER_ADMIN"]).values_list("pk", flat=True):
            bindings.get_or_create(role_id=role_id, permission_id=search.pk)

    management, created = seed("users", "manage_across_campuses", "Extend an existing account action to an authorized default scope.")
    if created:
        for role_id in roles.filter(code__in=["TENANT_ADMIN", "SUPER_ADMIN"]).values_list("pk", flat=True):
            bindings.get_or_create(role_id=role_id, permission_id=management.pk)


class Migration(migrations.Migration):
    dependencies = [("rbac", "0037_seed_login_access_permission")]
    operations = [migrations.RunPython(seed_privileges, migrations.RunPython.noop)]
