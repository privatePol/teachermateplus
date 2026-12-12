from __future__ import annotations

from datetime import timedelta

from django.conf import settings
from django.contrib.sessions.models import Session
from django.http import HttpResponse, HttpResponseForbidden
from django.utils import timezone
from django.shortcuts import redirect
from django.urls import reverse
from django.utils.cache import patch_cache_control

from apps.core.services.features import FeatureSettingsService
from apps.core.services.permissions import PermissionService
from apps.core.services.scope import ScopeService


DASHBOARD_POLL_PATHS = {
    "/admin-portal/dashboard/queue-counts/",
    "/admin-portal/dashboard/reopen-card/",
    "/admin-portal/dashboard/assignment-acceptance/summary/",
    "/admin-portal/dashboard/assignment-acceptance/details/",
    "/admin-portal/dashboard/faculty-account-review/details/",
}


class ScopeResolutionMiddleware:
    def __init__(self, get_response):
        self.get_response = get_response

    @staticmethod
    def _protect_poll_session_cookie(response):
        """Keep late poll responses from replacing a newer browser session.

        SessionMiddleware is outside this middleware: its response processing
        runs later and can set/delete the cookie even when session.save is a
        no-op. Guard this response's cookie API as well as any existing cookie.
        HttpResponse.delete_cookie delegates to set_cookie, so expiry redirects
        are covered too. Other cookie names retain their normal implementation.
        """
        cookie_name = settings.SESSION_COOKIE_NAME
        response.cookies.pop(cookie_name, None)
        original_set_cookie = response.set_cookie

        def set_non_session_cookie(key, *args, **kwargs):
            if key != cookie_name:
                return original_set_cookie(key, *args, **kwargs)

        response.set_cookie = set_non_session_cookie
        return response

    def __call__(self, request):
        if (request.path_info in DASHBOARD_POLL_PATHS
                and {"scope_tenant_id", "scope_campus_id"} & request.GET.keys()):
            # Polls must observe the shared session selection, never select scope.
            # Leave rejection to the view so idle-deadline handling still runs.
            original_query = request.GET
            request.GET = original_query.copy()
            request.GET.pop("scope_tenant_id", None)
            request.GET.pop("scope_campus_id", None)
            try:
                ScopeService.attach_scope_to_request(request)
            finally:
                request.GET = original_query
        else:
            ScopeService.attach_scope_to_request(request)
        response = self.get_response(request)
        if request.path_info in DASHBOARD_POLL_PATHS:
            return self._protect_poll_session_cookie(response)
        return response


class SessionTimeoutMiddleware:
    def __init__(self, get_response):
        self.get_response = get_response

    @staticmethod
    def _default_timeout_minutes() -> int:
        try:
            seconds = int(getattr(settings, "SESSION_COOKIE_AGE", 3600) or 3600)
        except (TypeError, ValueError):
            seconds = 3600
        return max(seconds // 60, 1)

    def __call__(self, request):
        from apps.accounts.services import ActivePortalSessionService

        user = getattr(request, "user", None)
        session = getattr(request, "session", None)
        background_monitor = request.method == "GET" and request.path_info in DASHBOARD_POLL_PATHS
        if session is not None and getattr(user, "is_authenticated", False):
            tenant_id = getattr(request, "scope", {}).get("tenant_id")
            timeout_minutes = FeatureSettingsService.get_session_timeout_minutes(
                tenant_id=tenant_id,
                default=self._default_timeout_minutes(),
            )
            if background_monitor:
                # Background monitoring is not human activity. Scope middleware and
                # SESSION_SAVE_EVERY_REQUEST may still save the session, so retain
                # its absolute persisted deadline rather than renewing idle expiry.
                now = timezone.now()
                deadline = Session.objects.filter(
                    session_key=session.session_key, expire_date__gt=now,
                ).values_list("expire_date", flat=True).first()
                if deadline is None:
                    session.flush()
                    return HttpResponse("Sign-in expired.", status=401)
                session.set_expiry(min(deadline, now + timedelta(minutes=timeout_minutes)))
            else:
                session.set_expiry(timeout_minutes * 60)
            ActivePortalSessionService.reconcile_authenticated_session(request=request, user=user)
        response = self.get_response(request)
        current_user = getattr(request, "user", None)
        if (session is not None and getattr(current_user, "is_authenticated", False) and session.session_key
                and session.get(ActivePortalSessionService.MONITOR_SESSION_KEY) != session.session_key):
            # Password-change and auth-hash key rotations keep their existing
            # authentication behavior; repair only the monitoring projection.
            ActivePortalSessionService.reconcile_authenticated_session(request=request, user=current_user)
        if background_monitor and session is not None and getattr(current_user, "is_authenticated", False):
            # SessionMiddleware runs after us and may SAVE_EVERY_REQUEST. A poll
            # must not write its old session snapshot over a concurrent tab's
            # new scope or interactive idle deadline. This store is request-local;
            # reconciliation above still repairs the independent registry.
            session.modified = False
            session.save = lambda *args, **kwargs: None
        return response


class PortalCacheControlMiddleware:
    PORTAL_PREFIXES = (
        "/admin-portal/",
        "/faculty/",
        "/student/",
    )

    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        response = self.get_response(request)
        if request.path.startswith(self.PORTAL_PREFIXES):
            patch_cache_control(
                response,
                private=True,
                no_cache=True,
                no_store=True,
                must_revalidate=True,
                max_age=0,
            )
            response["Pragma"] = "no-cache"
            response["Expires"] = "0"
        return response


class PortalAccessMiddleware:
    ADMIN_PREFIX = "/admin-portal/"
    FACULTY_PREFIX = "/faculty/"
    STUDENT_PREFIX = "/student/"
    ADMIN_LOGIN_PATH = "/admin-portal/login/"
    ADMIN_LOGIN_OTP_PATH = "/admin-portal/login/otp/"
    ADMIN_PUBLIC_PATHS = {
        "/admin-portal/login/",
        "/admin-portal/login/otp/",
        "/admin-portal/forgot-password/",
        "/admin-portal/forgot-password/sent/",
        "/admin-portal/reset/verify/",
        "/admin-portal/reset/confirm/",
        "/admin-portal/reset/done/",
    }
    FACULTY_PUBLIC_PATHS = {
        "/faculty/",
        "/faculty/index/",
        "/faculty/login/",
        "/faculty/login/otp/",
        "/faculty/forgot-password/",
        "/faculty/forgot-password/sent/",
        "/faculty/reset/done/",
    }
    FACULTY_PUBLIC_PREFIXES = (
        "/faculty/reset/",
        "/faculty/invitation/",
    )

    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        path = request.path
        scope = getattr(request, "scope", {})
        tenant_id = scope.get("tenant_id")
        campus_id = scope.get("campus_id")

        if path.startswith(self.ADMIN_PREFIX) and path not in self.ADMIN_PUBLIC_PATHS:
            if not request.user.is_authenticated:
                return redirect(reverse("accounts:admin_login"))
            if not PermissionService.has_permission(
                request.user, "admin_portal.access", tenant_id=tenant_id, campus_id=campus_id
            ):
                return HttpResponseForbidden("Admin portal access denied.")

        is_faculty_public_prefix = any(path.startswith(prefix) for prefix in self.FACULTY_PUBLIC_PREFIXES)
        if (
            path.startswith(self.FACULTY_PREFIX)
            and path not in self.FACULTY_PUBLIC_PATHS
            and not is_faculty_public_prefix
        ):
            if not request.user.is_authenticated:
                return redirect(reverse("faculty_portal:public_index"))
            if not PermissionService.has_permission(
                request.user, "faculty_portal.access", tenant_id=tenant_id, campus_id=campus_id
            ):
                return HttpResponseForbidden("Faculty portal access denied.")

        if path.startswith(self.STUDENT_PREFIX):
            if not request.user.is_authenticated:
                return redirect(reverse("accounts:admin_login"))

        return self.get_response(request)


class PostLoginSecurityMiddleware:
    ADMIN_PREFIX = "/admin-portal/"
    FACULTY_PREFIX = "/faculty/"
    STUDENT_PREFIX = "/student/"
    ADMIN_ALLOWED_PATHS = {
        "/admin-portal/login/",
        "/admin-portal/login/otp/",
        "/admin-portal/forgot-password/",
        "/admin-portal/forgot-password/sent/",
        "/admin-portal/reset/verify/",
        "/admin-portal/reset/confirm/",
        "/admin-portal/reset/done/",
        "/admin-portal/logout/",
        "/admin-portal/change-password/",
        "/admin-portal/privacy-consent/",
    }
    FACULTY_ALLOWED_PATHS = {
        "/faculty/",
        "/faculty/index/",
        "/faculty/login/",
        "/faculty/login/otp/",
        "/faculty/logout/",
        "/faculty/forgot-password/",
        "/faculty/forgot-password/sent/",
        "/faculty/reset/done/",
        "/faculty/change-password/",
        "/faculty/privacy-consent/",
    }
    FACULTY_ALLOWED_PREFIXES = ("/faculty/reset/", "/faculty/invitation/")

    def __init__(self, get_response):
        self.get_response = get_response

    @staticmethod
    def _requires_privacy_consent(user):
        required_version = getattr(settings, "PRIVACY_CONSENT_VERSION", "2026-03")
        return (
            not getattr(user, "privacy_consent_at", None)
            or (getattr(user, "privacy_consent_version", None) or "") != required_version
        )

    def __call__(self, request):
        path = request.path
        user = request.user
        if not getattr(user, "is_authenticated", False):
            return self.get_response(request)

        if path.startswith(self.ADMIN_PREFIX) and path not in self.ADMIN_ALLOWED_PATHS:
            if getattr(user, "must_change_password", False):
                return redirect(reverse("accounts:admin_change_password"))
            if self._requires_privacy_consent(user):
                return redirect(reverse("accounts:admin_privacy_consent"))

        is_faculty_allowed_prefix = any(path.startswith(prefix) for prefix in self.FACULTY_ALLOWED_PREFIXES)
        if (
            path.startswith(self.FACULTY_PREFIX)
            and path not in self.FACULTY_ALLOWED_PATHS
            and not is_faculty_allowed_prefix
        ):
            if getattr(user, "must_change_password", False):
                return redirect(reverse("accounts:faculty_change_password"))
            if self._requires_privacy_consent(user):
                return redirect(reverse("accounts:faculty_privacy_consent"))

        return self.get_response(request)
