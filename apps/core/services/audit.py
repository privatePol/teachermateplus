from __future__ import annotations

from datetime import date, datetime, time
from decimal import Decimal
from uuid import UUID

from django.db.models import F, Q
from django.db.models.functions import Coalesce
from django.urls import resolve

from apps.auditlog.models import AuditLog
from apps.core.services.client_ip import resolve_client_ip

_SCOPE_UNSET = object()
_GLOBAL_ONLY_KEY = "global_account_audit_only"


class AuditService:
    @classmethod
    def _json_safe(cls, value):
        if value is None or isinstance(value, (str, int, float, bool)):
            return value
        if isinstance(value, Decimal):
            return str(value)
        if isinstance(value, (datetime, date, time)):
            return value.isoformat()
        if isinstance(value, UUID):
            return str(value)
        if isinstance(value, dict):
            return {str(key): cls._json_safe(val) for key, val in value.items()}
        if isinstance(value, (list, tuple, set)):
            return [cls._json_safe(item) for item in value]
        if hasattr(value, "pk"):
            return value.pk
        return str(value)

    @staticmethod
    def _request_metadata(request):
        route_name = None
        if request:
            try:
                route_name = resolve(request.path_info).view_name
            except Exception:
                route_name = None
        return {
            "route_name": route_name,
            "http_method": request.method if request else None,
            "ip_address": resolve_client_ip(request),
            "user_agent": request.META.get("HTTP_USER_AGENT", "")[:512] if request else None,
        }

    @staticmethod
    def visible_to(queryset, actor, *, scope):
        from apps.accounts.user_administration import AccountScope
        from apps.core.services.permissions import PermissionService

        permission_codes = PermissionService.get_effective_permission_codes(
            actor, tenant_id=scope.get("tenant_id"), campus_id=scope.get("campus_id"),
        )
        if not {"admin_portal.access", "audit_logs.read"} <= permission_codes:
            return queryset.none()

        authority = AccountScope(actor, "audit_logs.read")
        queryset = queryset.alias(audit_tenant_id=Coalesce("tenant_id", "campus__tenant_id")).filter(
            Q(campus__isnull=True) | Q(tenant__isnull=True) | Q(tenant_id=F("campus__tenant_id")),
        )
        unscoped = Q(tenant__isnull=True, campus__isnull=True)
        if not authority.superuser:
            # Preserve the portal's organization selection and bind each
            # audit grant to the tenant/campus on that same role or direct grant.
            geographic_scope = (
                Q(campus__isnull=True, tenant_id__in=scope.get("tenant_ids", []))
                | Q(campus_id__in=scope.get("campus_ids", []), campus__tenant_id__in=scope.get("tenant_ids", []))
            )
            permission_scope = Q(pk__in=[])
            for tenant_id, campus_id, _ in authority.grants:
                grant = Q(pk__isnull=False)
                if tenant_id is not None:
                    grant &= Q(audit_tenant_id=tenant_id)
                if campus_id is not None:
                    grant &= Q(campus_id=campus_id) | Q(campus__isnull=True)
                permission_scope |= grant
            queryset = queryset.filter(unscoped | (geographic_scope & permission_scope))

        portal_denies = AccountScope(actor, "admin_portal.access").denies
        for tenant_id, campus_id in authority.denies | portal_denies:
            denied = Q(pk__isnull=False)
            if tenant_id is not None:
                denied &= Q(audit_tenant_id__isnull=False, audit_tenant_id=tenant_id)
            if campus_id is not None:
                denied &= Q(campus_id=campus_id)
            queryset = queryset.exclude(denied)

        if authority.allows(None, None, None) and not portal_denies:
            return queryset
        # A missing JSON key is SQL NULL. Preserve genuine unscoped events
        # while excluding records explicitly restricted to global readers.
        return queryset.filter(
            ~unscoped
            | Q(**{f"metadata_json__{_GLOBAL_ONLY_KEY}__isnull": True})
            | ~Q(**{f"metadata_json__{_GLOBAL_ONLY_KEY}": True})
        )

    @classmethod
    def log_event(
        cls,
        *,
        action: str,
        portal: str,
        entity_type: str,
        entity_id=None,
        actor=None,
        tenant=_SCOPE_UNSET,
        campus=_SCOPE_UNSET,
        before_data=None,
        after_data=None,
        metadata=None,
        request=None,
        global_only=False,
    ):
        req_meta = cls._request_metadata(request)
        actor_user = actor if getattr(actor, "is_authenticated", False) else None
        scope = getattr(request, "scope", {})
        tenant_obj = scope.get("tenant_id") if tenant is _SCOPE_UNSET else tenant
        campus_obj = scope.get("campus_id") if campus is _SCOPE_UNSET else campus
        metadata_payload = dict(metadata or {})
        if global_only:
            tenant_obj = campus_obj = None
            metadata_payload[_GLOBAL_ONLY_KEY] = True
        try:
            from apps.core.services.governance_anomalies import GovernanceAnomalyService

            anomaly_flags = GovernanceAnomalyService.evaluate_event(
                action=action,
                portal=portal,
                entity_type=entity_type,
                entity_id=entity_id,
                actor=actor_user,
                tenant=tenant_obj,
                campus=campus_obj,
                before_data=before_data,
                after_data=after_data,
                metadata=metadata_payload,
            )
            if anomaly_flags:
                metadata_payload["anomaly_flags_json"] = anomaly_flags
                metadata_payload["has_anomaly_flags"] = True
                metadata_payload["max_anomaly_severity"] = GovernanceAnomalyService.max_severity(anomaly_flags)
        except Exception:
            # Audit logging must never block the operational action being audited.
            pass

        return AuditLog.objects.create(
            actor_user=actor_user,
            portal=portal,
            action=action,
            entity_type=entity_type,
            entity_id=str(entity_id) if entity_id is not None else None,
            tenant_id=tenant_obj.id if hasattr(tenant_obj, "id") else tenant_obj,
            campus_id=campus_obj.id if hasattr(campus_obj, "id") else campus_obj,
            route_name=req_meta["route_name"],
            http_method=req_meta["http_method"],
            ip_address=req_meta["ip_address"],
            user_agent=req_meta["user_agent"],
            before_json=cls._json_safe(before_data),
            after_json=cls._json_safe(after_data),
            metadata_json=cls._json_safe(metadata_payload),
        )

    @classmethod
    def log_login_success(cls, request, user, portal: str):
        return cls.log_event(
            action="LOGIN_SUCCESS",
            portal=portal,
            entity_type="User",
            entity_id=user.id,
            actor=user,
            metadata={"username": user.username},
            request=request,
        )

    @classmethod
    def log_login_failure(cls, request, username: str, portal: str):
        return cls.log_event(
            action="LOGIN_FAILURE",
            portal=portal,
            entity_type="User",
            entity_id=None,
            actor=None,
            metadata={"username": username},
            request=request,
        )
