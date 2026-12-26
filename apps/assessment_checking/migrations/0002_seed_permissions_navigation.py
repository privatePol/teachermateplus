from django.db import migrations


def seed(apps, schema_editor):
    Permission = apps.get_model("rbac", "Permission")
    MenuGroup = apps.get_model("navigation", "MenuGroup")
    MenuItem = apps.get_model("navigation", "MenuItem")
    MenuItemPermission = apps.get_model("navigation", "MenuItemPermission")
    for portal, action, label in (
        ("FACULTY", "manage_own", "Manage checking for accepted teaching assignments"),
        ("ADMIN", "delegate", "Perform scoped delegated assessment checking operations"),
    ):
        permission, _ = Permission.objects.get_or_create(
            code=f"assessment_checking.{action}",
            defaults={"module": "assessment_checking", "action": action, "description": label, "is_active": True},
        )
        group, _ = MenuGroup.objects.get_or_create(
            portal=portal, code="ASSESSMENT_CHECKING",
            defaults={"label": "Assessment Checking", "is_active": True, "sort_order": 65},
        )
        item, _ = MenuItem.objects.get_or_create(
            portal=portal, code="ASSESSMENT_CHECKING_HOME",
            defaults={"menu_group": group, "label": "Assessments",
                      "route_name": f"assessment_checking_{portal.lower()}:index", "is_active": True},
        )
        MenuItemPermission.objects.get_or_create(menu_item=item, permission=permission)


def unseed(apps, schema_editor):
    MenuGroup = apps.get_model("navigation", "MenuGroup")
    MenuItem = apps.get_model("navigation", "MenuItem")
    MenuItemPermission = apps.get_model("navigation", "MenuItemPermission")
    Permission = apps.get_model("rbac", "Permission")
    RolePermission = apps.get_model("rbac", "RolePermission")
    UserPermission = apps.get_model("rbac", "UserPermission")
    items = MenuItem.objects.filter(code="ASSESSMENT_CHECKING_HOME", menu_group__code="ASSESSMENT_CHECKING")
    MenuItemPermission.objects.filter(menu_item__in=items, permission__code__startswith="assessment_checking.").delete()
    items.filter(menuitempermission_set__isnull=True, children__isnull=True).delete()
    MenuGroup.objects.filter(code="ASSESSMENT_CHECKING", items__isnull=True).delete()
    for permission in Permission.objects.filter(code__in=["assessment_checking.manage_own", "assessment_checking.delegate"]):
        if not (RolePermission.objects.filter(permission=permission).exists()
                or UserPermission.objects.filter(permission=permission).exists()
                or MenuItemPermission.objects.filter(permission=permission).exists()):
            permission.delete()


class Migration(migrations.Migration):
    dependencies = [
        ("assessment_checking", "0001_initial"),
        ("rbac", "0038_seed_user_administration_privileges"),
        ("navigation", "0025_rename_faculty_question_bank_menu"),
    ]
    operations = [migrations.RunPython(seed, unseed)]
