from __future__ import annotations

from django.urls import NoReverseMatch, reverse

from apps.core.services.permissions import PermissionService
from django.db.models import Prefetch

from apps.navigation.models import MenuGroup, MenuItem
from apps.core.services.features import FeatureSettingsService


class MenuService:
    @staticmethod
    def _item_url(route_name: str | None) -> str:
        if not route_name:
            return "#"
        try:
            return reverse(route_name)
        except NoReverseMatch:
            return "#"

    @classmethod
    def get_menu_tree(
        cls,
        user,
        portal: str,
        tenant_id: int | None = None,
        campus_id: int | None = None,
        effective_codes=None,
    ):
        item_queryset = (
            MenuItem.objects.filter(is_active=True)
            .select_related("parent")
            .prefetch_related("menuitempermission_set__permission")
            .order_by("sort_order", "id")
        )
        groups = (
            MenuGroup.objects.filter(portal=portal, is_active=True)
            .order_by("sort_order", "id")
            .prefetch_related(Prefetch("items", queryset=item_queryset, to_attr="active_items"))
        )
        if effective_codes is None:
            effective_codes = PermissionService.get_effective_permission_codes(
                user, tenant_id=tenant_id, campus_id=campus_id
            )

        quitizz_caps = None
        output = []
        for group in groups:
            if group.code == "ASSESSMENT_CHECKING":
                permission = "assessment_checking.delegate" if portal == "ADMIN" else "assessment_checking.manage_own"
                if not campus_id or not FeatureSettingsService.is_assessment_checking_enabled(tenant_id=tenant_id) or not PermissionService.has_assigned_permission(
                    user, permission, tenant_id=tenant_id, campus_id=campus_id
                ):
                    continue
            if group.code == "DEPARTMENTAL_EXAMS" and not FeatureSettingsService.is_departmental_exam_builder_enabled(tenant_id=tenant_id):
                continue
            if group.code == "FACULTY_ATTENDANCE":
                if not FeatureSettingsService.is_faculty_attendance_enabled(tenant_id=tenant_id):
                    continue
                if portal == "FACULTY" and not FeatureSettingsService.is_faculty_attendance_faculty_visibility_enabled(
                    tenant_id=tenant_id
                ):
                    continue
            if group.code == "QUITIZZ":
                if portal != "FACULTY":
                    continue
                from apps.quitizz.access import capabilities

                quitizz_caps = capabilities(user, tenant_id, campus_id)
                if not any(quitizz_caps.values()):
                    continue
            items = list(getattr(group, "active_items", []))
            item_map = {}
            for item in items:
                required_codes = {
                    item_permission.permission.code
                    for item_permission in item.menuitempermission_set.all()
                }
                is_visible = not required_codes or bool(required_codes & effective_codes)
                if group.code == "QUITIZZ":
                    # Use the same assigned-permission checks as direct routes;
                    # generic effective_codes includes a superuser shortcut.
                    allowed = {"quitizz.manage"} if quitizz_caps["manage"] else set()
                    if quitizz_caps["host"]:
                        allowed.add("quitizz.host")
                    is_visible = bool(required_codes & allowed)
                item_map[item.id] = {
                    "item": item,
                    "url": cls._item_url(item.route_name),
                    "children": [],
                    "visible": is_visible,
                }

            for item in items:
                if item.parent_id and item.parent_id in item_map:
                    item_map[item.parent_id]["children"].append(item_map[item.id])

            roots = [node for node in item_map.values() if not node["item"].parent_id and node["visible"]]
            # Keep parents with at least one visible child.
            for node in roots:
                node["children"] = [child for child in node["children"] if child["visible"]]
                if not node["visible"] and not node["children"]:
                    continue
                node["visible"] = node["visible"] or bool(node["children"])

            roots = [node for node in roots if node["visible"]]
            if roots:
                output.append({"group": group, "items": roots})
        return output
