from django.contrib import admin
from django.http import Http404

from apps.core.services.audit import AuditService

from .models import AuditLog


@admin.register(AuditLog)
class AuditLogAdmin(admin.ModelAdmin):
    list_display = ("created_at", "portal", "action", "entity_type", "entity_id", "actor_user", "tenant", "campus")
    search_fields = ("action", "entity_type", "entity_id", "actor_user__username", "route_name")
    list_filter = (
        "portal", "action", ("tenant", admin.RelatedOnlyFieldListFilter),
        ("campus", admin.RelatedOnlyFieldListFilter), "created_at",
    )
    readonly_fields = (
        "created_at",
        "actor_user",
        "portal",
        "action",
        "entity_type",
        "entity_id",
        "tenant",
        "campus",
        "route_name",
        "http_method",
        "ip_address",
        "user_agent",
        "before_json",
        "after_json",
        "metadata_json",
    )

    def get_queryset(self, request):
        return AuditService.visible_to(
            super().get_queryset(request), request.user, scope=getattr(request, "scope", {}),
        )

    def get_object(self, request, object_id, from_field=None):
        obj = super().get_object(request, object_id, from_field)
        if obj is None and self.has_view_or_change_permission(request):
            raise Http404("Audit record not found.")
        return obj
