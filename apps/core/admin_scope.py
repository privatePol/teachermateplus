"""Serialize Django admin mutations of academic scope inputs."""
from apps.core.services.settings import active_scope_write


class ActiveScopeAdminMixin:
    @active_scope_write
    def save_model(self, request, obj, form, change):
        super().save_model(request, obj, form, change)

    @active_scope_write
    def delete_model(self, request, obj):
        super().delete_model(request, obj)

    @active_scope_write
    def delete_queryset(self, request, queryset):
        super().delete_queryset(request, queryset)
