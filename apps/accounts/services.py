from __future__ import annotations

import base64
import logging
import random
import time
from dataclasses import dataclass
from datetime import timedelta
import hashlib
from io import BytesIO
import os

from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from django.conf import settings
from django.contrib.auth import BACKEND_SESSION_KEY, HASH_SESSION_KEY, SESSION_KEY, get_user_model
from django.contrib.auth.hashers import check_password, make_password
from django.contrib.sessions.models import Session
from django.core.exceptions import PermissionDenied, ValidationError
from django.core.mail import EmailMultiAlternatives
from django.db import OperationalError, connection, transaction
from django.template.loader import render_to_string
from django.urls import reverse
from django.utils import timezone
from django.utils.crypto import constant_time_compare
from PIL import Image

from apps.accounts.login_obligations import lock_login_users, retry_login_write
from apps.accounts.user_administration import AccountScope, account_audit_scope, default_scope, is_protected_account, lock_account_mutation, with_protected_status
from apps.accounts.models import (
    ActivePortalSession,
    LoginOtpChallenge,
    PortalLoginLockoutState,
    UserDeactivationSchedule,
    UserSignatureCredential,
    UserSignatureUsageLog,
)
from apps.core.services.audit import AuditService
from apps.core.services.client_ip import resolve_client_ip
from apps.core.services.email_assets import attach_logo_for_src, build_email_logo_context, format_email_subject
from apps.core.services.features import FeatureSettingsService
from apps.rbac.models import UserRole
from apps.tenants.models import SystemSetting, Tenant

User = get_user_model()
logger = logging.getLogger("teachermateplus.system")


class ActivePortalSessionService:
    MONITOR_SESSION_KEY = "TeacherMate+_registered_session_key"

    @classmethod
    def reconcile_authenticated_session(cls, *, request, user) -> bool:
        """Repair only this authenticated DB session's monitoring registration.

        The session marker is a hint, never proof of registration. One indexed
        existence check handles healthy requests without a registry write. A gap
        locks user -> session before inserting, matching password invalidation's
        user lock; another initializer can then reuse the winner's unique row.
        Unlike login registration this never saves, rotates, or revokes sessions.
        """
        session = getattr(request, "session", None)
        if (session is None or not getattr(user, "is_authenticated", False)
                or not getattr(user, "is_active", False) or not session.session_key):
            return False
        key = session.session_key
        if (str(session.get(SESSION_KEY, "")) != str(user.pk)
                or session.get(BACKEND_SESSION_KEY) not in settings.AUTHENTICATION_BACKENDS
                or not constant_time_compare(session.get(HASH_SESSION_KEY, ""), user.get_session_auth_hash())):
            return False

        if (not ActivePortalSession.objects.filter(session_key=key, user_id=user.pk).exists()
                and not cls._reconcile_missing_session(key=key, user=user)):
            return False

        if session.get(cls.MONITOR_SESSION_KEY) != key:
            session[cls.MONITOR_SESSION_KEY] = key
        return True

    @classmethod
    def _reconcile_missing_session(cls, *, key, user) -> bool:
        # SQLite cannot lock the user row: two readers upgrading to writers can
        # conflict. Retry the entire rolled-back repair, never a partial write.
        for attempt in range(3):
            try:
                return cls._insert_authenticated_registration(key=key, user=user)
            except OperationalError as error:
                if connection.vendor != "sqlite" or "locked" not in str(error).lower() or attempt == 2:
                    raise
                time.sleep(0.01 * (attempt + 1))
        return False

    @staticmethod
    def _insert_authenticated_registration(*, key, user) -> bool:
        from apps.accounts.login_obligations import lock_login_users
        with transaction.atomic():
            persisted = lock_login_users([user.pk]).get(user.pk)
            if (persisted is None or not persisted.is_active or persisted.login_disabled
                    or persisted.password != user.password
                    or persisted.login_access_version != user.login_access_version):
                return False
            live = Session.objects.select_for_update().filter(
                session_key=key, expire_date__gt=timezone.now(),
            ).only("session_key").first()
            if live is None:
                return False
            registration, _ = ActivePortalSession.objects.get_or_create(
                session_key=key, defaults={"user_id": user.pk},
            )
            if registration.user_id != user.pk:
                return False  # Never transfer another account's registration.
            return True

    @staticmethod
    def _enforcement_tenant_ids(user) -> list[int]:
        tenant_ids = []
        default_tenant_id = getattr(user, "default_tenant_id", None)
        if default_tenant_id:
            tenant_ids.append(default_tenant_id)

        for tenant_id in (
            UserRole.objects.filter(
                user=user,
                is_active=True,
                role__is_active=True,
                tenant_id__isnull=False,
            )
            .values_list("tenant_id", flat=True)
            .distinct()
        ):
            if tenant_id not in tenant_ids:
                tenant_ids.append(tenant_id)

        if not tenant_ids:
            active_tenant_ids = list(Tenant.objects.filter(is_active=True).values_list("id", flat=True)[:2])
            if len(active_tenant_ids) == 1:
                tenant_ids.append(active_tenant_ids[0])
        return tenant_ids

    @classmethod
    def is_single_session_enforcement_enabled(cls, user) -> bool:
        if not getattr(settings, "ENFORCE_SINGLE_DEVICE_SESSION", True):
            return False

        tenant_ids = cls._enforcement_tenant_ids(user)
        if not tenant_ids:
            explicit_settings = SystemSetting.objects.filter(
                setting_key=FeatureSettingsService.SINGLE_DEVICE_SESSION_ENFORCEMENT_ENABLED_KEY,
                is_active=True,
            )
            for setting in explicit_settings:
                if str(setting.setting_value).strip().lower() in {"0", "false", "no", "off", ""}:
                    return False
            return FeatureSettingsService.is_single_device_session_enforcement_enabled(
                tenant_id=None,
                default=True,
            )
        return all(
            FeatureSettingsService.is_single_device_session_enforcement_enabled(
                tenant_id=tenant_id,
                default=True,
            )
            for tenant_id in tenant_ids
        )

    @staticmethod
    def _ensure_session_key(request) -> str:
        request.session.save()
        return str(request.session.session_key or "")

    @classmethod
    def register(cls, *, request, user, enforce_single_session: bool) -> int:
        current_key = cls._ensure_session_key(request)
        if not current_key:
            return 0

        with transaction.atomic():
            from django.core.exceptions import PermissionDenied
            from apps.accounts.login_control import LoginAccessService
            persisted_user = User.objects.select_for_update().get(id=user.id)
            if persisted_user.password != user.password:
                # Authentication may have raced a committed password change.
                # Do not advertise that stale session as currently logged in.
                return 0
            if persisted_user.login_access_version != user.login_access_version or not LoginAccessService.login_allowed(persisted_user):
                raise PermissionDenied("Login access changed. Please sign in again.")
            registered = list(
                ActivePortalSession.objects.select_for_update()
                .filter(user_id=user.id)
                .only("id", "session_key")
            )
            previous_keys = [row.session_key for row in registered if row.session_key != current_key]
            revoked_sessions = 0

            if enforce_single_session:
                if previous_keys:
                    revoked_sessions, _ = Session.objects.filter(session_key__in=previous_keys).delete()
                    ActivePortalSession.objects.filter(
                        user_id=user.id,
                        session_key__in=previous_keys,
                    ).delete()
            elif previous_keys:
                live_keys = set(
                    Session.objects.filter(
                        session_key__in=previous_keys,
                        expire_date__gte=timezone.now(),
                    ).values_list("session_key", flat=True)
                )
                stale_keys = set(previous_keys) - live_keys
                if stale_keys:
                    ActivePortalSession.objects.filter(
                        user_id=user.id,
                        session_key__in=stale_keys,
                    ).delete()

            ActivePortalSession.objects.update_or_create(
                session_key=current_key,
                defaults={"user_id": user.id},
            )
            request.session[cls.MONITOR_SESSION_KEY] = current_key
            return revoked_sessions

    @classmethod
    def unregister(cls, *, user, session_key: str | None) -> int:
        if not user or not session_key:
            return 0
        with transaction.atomic():
            User.objects.select_for_update().only("id").get(id=user.id)
            deleted, _ = ActivePortalSession.objects.filter(
                user_id=user.id,
                session_key=session_key,
            ).delete()
            return deleted

    @classmethod
    def revoke_all(cls, *, user) -> int:
        with transaction.atomic():
            User.objects.select_for_update().only("id").get(id=user.id)
            registered = ActivePortalSession.objects.select_for_update().filter(user_id=user.id)
            session_keys = list(registered.values_list("session_key", flat=True))
            deleted_sessions = 0
            if session_keys:
                deleted_sessions, _ = Session.objects.filter(session_key__in=session_keys).delete()
            registered.delete()
            return deleted_sessions


class UserDeactivationService:
    @staticmethod
    def _clear_user_sessions(*, user) -> int:
        return ActivePortalSessionService.revoke_all(user=user)

    @classmethod
    @retry_login_write
    @transaction.atomic
    def schedule(
        cls,
        *,
        user,
        scheduled_for,
        actor,
        reason: str | None = None,
        request=None,
    ) -> UserDeactivationSchedule:
        actor, user = lock_account_mutation(actor, user.pk)
        if is_protected_account(user):
            raise ValidationError("Protected administrator accounts cannot be scheduled for deactivation.")
        if not AccountScope(actor, "users.update").for_account_mutation(actor).filter(pk=user.pk).exists():
            raise PermissionDenied("You do not have permission to schedule deactivation for this account.")
        if not user.is_active:
            raise ValidationError("This account is already inactive.")
        if scheduled_for <= timezone.now():
            raise ValidationError("Choose a future deactivation date and time.")

        audit_scope = account_audit_scope(user)
        pending = UserDeactivationSchedule.objects.filter(
            user=user,
            status=UserDeactivationSchedule.Status.PENDING,
        )
        before_rows = [
            {
                "id": row.id,
                "scheduled_for": row.scheduled_for,
                "reason": row.reason,
            }
            for row in pending
        ]
        pending.update(
            status=UserDeactivationSchedule.Status.CANCELLED,
            cancelled_by_user=actor,
            cancelled_at=timezone.now(),
        )
        schedule = UserDeactivationSchedule.objects.create(
            user=user,
            scheduled_for=scheduled_for,
            reason=(reason or "").strip() or None,
            scheduled_by_user=actor,
            status=UserDeactivationSchedule.Status.PENDING,
        )
        AuditService.log_event(
            action="SCHEDULE_DEACTIVATION",
            portal="ADMIN",
            entity_type="UserDeactivationSchedule",
            entity_id=schedule.id,
            actor=actor,
            **audit_scope.audit_kwargs(),
            before_data={"cancelled_pending": before_rows},
            after_data={
                "user_id": user.id,
                "username": user.username,
                "scheduled_for": schedule.scheduled_for,
                "reason": schedule.reason,
            },
            request=request,
        )
        return schedule

    @classmethod
    @retry_login_write
    @transaction.atomic
    def cancel(cls, *, schedule: UserDeactivationSchedule, actor, request=None) -> UserDeactivationSchedule:
        actor, user = lock_account_mutation(actor, schedule.user_id)
        if not AccountScope(actor, "users.update").for_account_mutation(actor).filter(pk=user.pk).exists():
            raise PermissionDenied("You do not have permission to cancel deactivation for this account.")
        schedule = UserDeactivationSchedule.objects.get(pk=schedule.pk, user=user)
        if schedule.status != UserDeactivationSchedule.Status.PENDING:
            raise ValidationError("Only pending deactivation schedules can be cancelled.")
        before = {
            "status": schedule.status,
            "scheduled_for": schedule.scheduled_for,
            "reason": schedule.reason,
        }
        audit_scope = account_audit_scope(user)
        schedule.status = UserDeactivationSchedule.Status.CANCELLED
        schedule.cancelled_by_user = actor
        schedule.cancelled_at = timezone.now()
        schedule.save(update_fields=["status", "cancelled_by_user", "cancelled_at", "updated_at"])
        AuditService.log_event(
            action="CANCEL_DEACTIVATION",
            portal="ADMIN",
            entity_type="UserDeactivationSchedule",
            entity_id=schedule.id,
            actor=actor,
            **audit_scope.audit_kwargs(),
            before_data=before,
            after_data={
                "status": schedule.status,
                "cancelled_at": schedule.cancelled_at,
                "cancelled_by_user_id": getattr(actor, "id", None),
            },
            request=request,
        )
        return schedule

    @classmethod
    def apply_due(cls, *, at=None, actor=None, limit: int | None = None, dry_run: bool = False):
        now = at or timezone.now()
        due_qs = with_protected_status(
            UserDeactivationSchedule.objects.filter(
                status=UserDeactivationSchedule.Status.PENDING, scheduled_for__lte=now,
                user__is_active=True, user__is_superuser=False,
            ), user_field="user_id",
        ).filter(has_super_admin_role=False).select_related("user").order_by("scheduled_for", "id")
        if limit is not None:
            due_qs = due_qs[:limit]
        rows = []
        for schedule in due_qs:
            if dry_run:
                try:
                    default_scope(schedule.user, strict=True)
                except PermissionDenied:
                    continue
                row = cls._scheduled_row(schedule, dry_run=True)
            else:
                row = cls._apply_one(schedule, at=now, actor=actor)
            if row is not None:
                rows.append(row)
        return {"checked_at": now, "count": len(rows), "dry_run": dry_run, "rows": rows}

    @staticmethod
    def _scheduled_row(schedule, *, dry_run):
        return {
            "schedule_id": schedule.pk, "user_id": schedule.user_id, "username": schedule.user.username,
            "scheduled_for": schedule.scheduled_for, "dry_run": dry_run,
        }

    @classmethod
    @retry_login_write
    @transaction.atomic
    def _apply_one(cls, candidate, *, at, actor):
        users = lock_login_users([candidate.user_id, getattr(actor, "pk", None)])
        user = users.get(candidate.user_id)
        if user is None or not user.is_active or is_protected_account(user):
            return None
        actor = users.get(actor.pk) if actor is not None else None
        schedule = UserDeactivationSchedule.objects.select_for_update().filter(
            pk=candidate.pk, user=user, status=UserDeactivationSchedule.Status.PENDING, scheduled_for__lte=at,
        ).first()
        if schedule is None:
            return None
        try:
            audit_scope = account_audit_scope(user)
        except PermissionDenied:
            return None
        schedule.user = user
        row = cls._scheduled_row(schedule, dry_run=False)
        before_user = {"id": user.pk, "username": user.username, "is_active": user.is_active}
        user.is_active = False
        user.save(update_fields=["is_active", "updated_at"])
        session_count = cls._clear_user_sessions(user=user)
        schedule.status = UserDeactivationSchedule.Status.APPLIED
        schedule.applied_by_user = actor
        schedule.applied_at = at
        schedule.save(update_fields=["status", "applied_by_user", "applied_at", "updated_at"])
        row["cleared_session_count"] = session_count
        AuditService.log_event(
            action="APPLY_DEACTIVATION", portal="SYSTEM" if actor is None else "ADMIN",
            entity_type="User", entity_id=user.pk, actor=actor, **audit_scope.audit_kwargs(), before_data=before_user,
            after_data={
                **before_user, "is_active": False, "schedule_id": schedule.pk,
                "applied_at": at, "cleared_session_count": session_count,
            },
            metadata={"mode": "SCHEDULED_USER_DEACTIVATION"},
        )
        return row


@dataclass
class LoginLockoutStatus:
    enabled: bool
    is_locked: bool
    locked_until: object | None
    max_attempts: int
    window_minutes: int
    duration_minutes: int
    state: PortalLoginLockoutState | None = None
    just_locked: bool = False


class LoginLockoutService:
    @staticmethod
    def normalize_username(username: str | None) -> str:
        return str(username or "").strip().lower()

    @classmethod
    def _resolve_user(cls, username: str) -> User | None:
        normalized = cls.normalize_username(username)
        if not normalized:
            return None
        return User.objects.filter(username__iexact=normalized).first()

    @classmethod
    def _tenant_id_for_username(cls, username: str) -> int | None:
        user = cls._resolve_user(username)
        return getattr(user, "default_tenant_id", None) if user else None

    @classmethod
    def _policy(cls, username: str) -> tuple[bool, int, int, int]:
        tenant_id = cls._tenant_id_for_username(username)
        return (
            FeatureSettingsService.is_login_lockout_enabled(tenant_id=tenant_id, default=True),
            FeatureSettingsService.get_login_lockout_max_attempts(tenant_id=tenant_id, default=5),
            FeatureSettingsService.get_login_lockout_window_minutes(tenant_id=tenant_id, default=15),
            FeatureSettingsService.get_login_lockout_duration_minutes(tenant_id=tenant_id, default=15),
        )

    @classmethod
    def _get_state(cls, username: str, portal_code: str) -> PortalLoginLockoutState | None:
        normalized = cls.normalize_username(username)
        if not normalized:
            return None
        return PortalLoginLockoutState.objects.filter(
            username=normalized,
            portal_code=(portal_code or "").upper(),
        ).first()

    @classmethod
    def _reset_state_if_needed(
        cls,
        *,
        state: PortalLoginLockoutState | None,
        now,
        window_minutes: int,
    ) -> PortalLoginLockoutState | None:
        if state is None:
            return None
        fields_to_update: list[str] = []
        if state.locked_until and state.locked_until <= now:
            state.locked_until = None
            state.failed_attempt_count = 0
            state.window_started_at = None
            fields_to_update.extend(["locked_until", "failed_attempt_count", "window_started_at"])
        elif (
            state.window_started_at
            and not state.locked_until
            and state.window_started_at <= now - timedelta(minutes=window_minutes)
        ):
            state.failed_attempt_count = 0
            state.window_started_at = None
            state.last_failed_at = None
            fields_to_update.extend(["failed_attempt_count", "window_started_at", "last_failed_at"])
        if fields_to_update:
            state.save(update_fields=fields_to_update + ["updated_at"])
        return state

    @classmethod
    def get_status(cls, username: str, portal_code: str) -> LoginLockoutStatus:
        enabled, max_attempts, window_minutes, duration_minutes = cls._policy(username)
        if not enabled:
            return LoginLockoutStatus(
                enabled=False,
                is_locked=False,
                locked_until=None,
                max_attempts=max_attempts,
                window_minutes=window_minutes,
                duration_minutes=duration_minutes,
            )
        now = timezone.now()
        state = cls._reset_state_if_needed(
            state=cls._get_state(username, portal_code),
            now=now,
            window_minutes=window_minutes,
        )
        locked_until = state.locked_until if state else None
        return LoginLockoutStatus(
            enabled=True,
            is_locked=bool(locked_until and locked_until > now),
            locked_until=locked_until,
            max_attempts=max_attempts,
            window_minutes=window_minutes,
            duration_minutes=duration_minutes,
            state=state,
        )

    @classmethod
    def build_lockout_message(cls, locked_until) -> str:
        if locked_until is None:
            return "Too many failed login attempts. Please try again later."
        remaining_seconds = max(int((locked_until - timezone.now()).total_seconds()), 0)
        remaining_minutes = max(1, (remaining_seconds + 59) // 60)
        return (
            f"Too many failed login attempts. Try again in about {remaining_minutes} minute(s), "
            "or use the password reset option if available."
        )

    @classmethod
    def build_failed_login_message(cls, status: LoginLockoutStatus) -> str:
        """Describe the failed attempt without revealing whether the username exists."""
        if not status.enabled or status.state is None:
            return "Invalid username or password."

        failed_attempts = status.state.failed_attempt_count
        remaining_attempts = max(status.max_attempts - failed_attempts, 0)
        attempt_word = "attempt" if remaining_attempts == 1 else "attempts"
        message = (
            "Invalid username or password. "
            f"Failed login attempt {failed_attempts} of {status.max_attempts}. "
        )
        if status.is_locked:
            return (
                f"{message}No attempts remaining. "
                f"Login is temporarily locked for {status.duration_minutes} minute(s). "
                f"{cls.build_lockout_message(status.locked_until)}"
            )
        return (
            f"{message}{remaining_attempts} {attempt_word} remaining. "
            f"If the maximum is reached, login will be temporarily locked for "
            f"{status.duration_minutes} minute(s)."
        )

    @classmethod
    def register_failure(cls, *, username: str, portal_code: str, request=None) -> LoginLockoutStatus:
        normalized = cls.normalize_username(username)
        enabled, max_attempts, window_minutes, duration_minutes = cls._policy(normalized)
        if not enabled or not normalized:
            return LoginLockoutStatus(
                enabled=enabled,
                is_locked=False,
                locked_until=None,
                max_attempts=max_attempts,
                window_minutes=window_minutes,
                duration_minutes=duration_minutes,
            )

        now = timezone.now()
        state = cls._reset_state_if_needed(
            state=cls._get_state(normalized, portal_code),
            now=now,
            window_minutes=window_minutes,
        )
        if state is None:
            state = PortalLoginLockoutState(username=normalized, portal_code=(portal_code or "").upper())

        state.user = cls._resolve_user(normalized)
        if not state.window_started_at:
            state.window_started_at = now
        state.failed_attempt_count += 1
        state.last_failed_at = now
        state.last_ip = resolve_client_ip(request)

        just_locked = False
        if state.failed_attempt_count >= max_attempts:
            state.locked_until = now + timedelta(minutes=duration_minutes)
            just_locked = True

        state.save()

        if just_locked:
            AuditService.log_event(
                action="LOGIN_LOCKOUT_TRIGGERED",
                portal=(portal_code or "").upper(),
                entity_type="User",
                entity_id=state.user_id,
                actor=None,
                tenant=state.user.default_tenant_id if state.user_id else None,
                campus=state.user.default_campus_id if state.user_id else None,
                metadata={
                    "username": normalized,
                    "failed_attempt_count": state.failed_attempt_count,
                    "locked_until": state.locked_until.isoformat() if state.locked_until else None,
                },
                request=request,
            )

        return LoginLockoutStatus(
            enabled=True,
            is_locked=bool(state.locked_until and state.locked_until > now),
            locked_until=state.locked_until,
            max_attempts=max_attempts,
            window_minutes=window_minutes,
            duration_minutes=duration_minutes,
            state=state,
            just_locked=just_locked,
        )

    @classmethod
    def register_success(cls, *, username: str, portal_code: str) -> None:
        state = cls._get_state(username, portal_code)
        if state is None:
            return
        state.failed_attempt_count = 0
        state.window_started_at = None
        state.last_failed_at = None
        state.locked_until = None
        state.save(update_fields=["failed_attempt_count", "window_started_at", "last_failed_at", "locked_until", "updated_at"])

    @classmethod
    def log_blocked_attempt(cls, *, username: str, portal_code: str, request=None) -> None:
        normalized = cls.normalize_username(username)
        status = cls.get_status(normalized, portal_code)
        if not status.is_locked:
            return
        matched_user = cls._resolve_user(normalized)
        AuditService.log_event(
            action="LOGIN_LOCKOUT_BLOCKED",
            portal=(portal_code or "").upper(),
            entity_type="User",
            entity_id=matched_user.id if matched_user else None,
            actor=None,
            tenant=matched_user.default_tenant_id if matched_user else None,
            campus=matched_user.default_campus_id if matched_user else None,
            metadata={
                "username": normalized,
                "locked_until": status.locked_until.isoformat() if status.locked_until else None,
            },
            request=request,
        )


@dataclass
class LoginOtpResult:
    success: bool
    message: str = ""
    challenge: LoginOtpChallenge | None = None


class LoginOtpService:
    MAX_ATTEMPTS = 5

    @classmethod
    def is_enabled_for_user(cls, user) -> bool:
        return FeatureSettingsService.is_login_email_otp_enabled(
            tenant_id=getattr(user, "default_tenant_id", None),
            default=False,
        )

    @classmethod
    def _expiry_minutes_for_user(cls, user) -> int:
        return FeatureSettingsService.get_login_email_otp_expiry_minutes(
            tenant_id=getattr(user, "default_tenant_id", None),
            default=10,
        )

    @staticmethod
    def _generate_code() -> str:
        return f"{random.SystemRandom().randint(0, 999999):06d}"

    @staticmethod
    def _masked_email(email: str) -> str:
        local, _, domain = (email or "").partition("@")
        if not local or not domain:
            return email or ""
        if len(local) <= 2:
            masked_local = f"{local[:1]}*"
        else:
            masked_local = f"{local[:2]}{'*' * max(len(local) - 2, 2)}"
        return f"{masked_local}@{domain}"

    @classmethod
    def create_and_send(cls, *, request, user, portal_code: str) -> LoginOtpResult:
        email = (getattr(user, "email", "") or "").strip()
        if not email:
            return LoginOtpResult(
                success=False,
                message="Email verification is enabled, but this account has no registered email address. Please contact your administrator.",
            )

        code = cls._generate_code()
        challenge = LoginOtpChallenge.objects.create(
            user=user,
            portal_code=(portal_code or "").upper(),
            code_hash=make_password(code),
            sent_to_email=email,
            expires_at=timezone.now() + timedelta(minutes=cls._expiry_minutes_for_user(user)),
        )
        sent_count = cls._send_email(request=request, user=user, challenge=challenge, code=code)
        AuditService.log_event(
            action="LOGIN_OTP_SENT",
            portal=(portal_code or "").upper(),
            entity_type="LoginOtpChallenge",
            entity_id=challenge.id,
            actor=None,
            tenant=getattr(user, "default_tenant_id", None),
            campus=getattr(user, "default_campus_id", None),
            metadata={
                "username": user.username,
                "email": cls._masked_email(email),
                "sent": sent_count > 0,
                "expires_at": challenge.expires_at,
            },
            request=request,
        )
        if sent_count <= 0:
            return LoginOtpResult(
                success=False,
                message="TeacherMate+ could not send the verification code. Please try again or contact your administrator.",
                challenge=challenge,
            )
        return LoginOtpResult(success=True, challenge=challenge)

    @classmethod
    def _send_email(cls, *, request, user, challenge: LoginOtpChallenge, code: str) -> int:
        subject = format_email_subject("Login Verification")
        from_email = getattr(settings, "DEFAULT_FROM_EMAIL", "no-reply@teachermateplus.local")
        logo_context = build_email_logo_context(
            filename="ncba-logo.png",
            cid="ncba-logo",
            external_url=getattr(settings, "EMAIL_SCHOOL_LOGO_URL", ""),
            configured_path=getattr(settings, "EMAIL_SCHOOL_LOGO_PATH", ""),
        )
        context = {
            "user": user,
            "portal_name": "Admin Portal" if challenge.portal_code == "ADMIN" else "Faculty Portal",
            "otp_code": code,
            "expires_at": challenge.expires_at,
            "expires_in_minutes": max(1, int(((challenge.expires_at - timezone.now()).total_seconds() + 59) // 60)),
            **logo_context,
        }
        text_body = render_to_string("accounts/emails/login_otp.txt", context)
        html_body = render_to_string("accounts/emails/login_otp.html", context)
        message = EmailMultiAlternatives(subject=subject, body=text_body, from_email=from_email, to=[challenge.sent_to_email])
        attach_logo_for_src(
            message,
            src=logo_context["email_logo_src"],
            filename="ncba-logo.png",
            cid="ncba-logo",
            configured_path=getattr(settings, "EMAIL_SCHOOL_LOGO_PATH", ""),
        )
        message.attach_alternative(html_body, "text/html")
        return message.send(fail_silently=True)

    @classmethod
    def verify(cls, *, user, portal_code: str, code: str, request=None) -> LoginOtpResult:
        normalized_code = str(code or "").strip().replace(" ", "")
        challenge = (
            LoginOtpChallenge.objects.filter(
                user=user,
                portal_code=(portal_code or "").upper(),
                consumed_at__isnull=True,
            )
            .order_by("-created_at")
            .first()
        )
        if not challenge:
            return LoginOtpResult(success=False, message="No active verification code was found. Please sign in again.")
        if challenge.expires_at <= timezone.now():
            return LoginOtpResult(success=False, message="This verification code has expired. Please sign in again.", challenge=challenge)
        if challenge.attempt_count >= cls.MAX_ATTEMPTS:
            return LoginOtpResult(
                success=False,
                message="Too many incorrect verification attempts. Please sign in again to receive a new code.",
                challenge=challenge,
            )
        if not normalized_code or not check_password(normalized_code, challenge.code_hash):
            challenge.attempt_count += 1
            challenge.last_attempt_at = timezone.now()
            challenge.save(update_fields=["attempt_count", "last_attempt_at"])
            AuditService.log_event(
                action="LOGIN_OTP_FAILURE",
                portal=(portal_code or "").upper(),
                entity_type="LoginOtpChallenge",
                entity_id=challenge.id,
                actor=None,
                tenant=getattr(user, "default_tenant_id", None),
                campus=getattr(user, "default_campus_id", None),
                metadata={"username": user.username, "attempt_count": challenge.attempt_count},
                request=request,
            )
            return LoginOtpResult(success=False, message="The verification code is incorrect.", challenge=challenge)

        challenge.consumed_at = timezone.now()
        challenge.last_attempt_at = challenge.consumed_at
        challenge.save(update_fields=["consumed_at", "last_attempt_at"])
        AuditService.log_event(
            action="LOGIN_OTP_SUCCESS",
            portal=(portal_code or "").upper(),
            entity_type="LoginOtpChallenge",
            entity_id=challenge.id,
            actor=user,
            tenant=getattr(user, "default_tenant_id", None),
            campus=getattr(user, "default_campus_id", None),
            metadata={"username": user.username},
            request=request,
        )
        return LoginOtpResult(success=True, challenge=challenge)


class AdminPasswordResetOtpService:
    PORTAL_CODE = LoginOtpChallenge.PortalCode.ADMIN
    MAX_ATTEMPTS = LoginOtpService.MAX_ATTEMPTS

    @classmethod
    def create_and_send(cls, *, request, user) -> LoginOtpResult:
        email = (getattr(user, "email", "") or "").strip()
        if not email:
            return LoginOtpResult(success=False, message="This admin account has no registered email address.")

        code = LoginOtpService._generate_code()
        challenge = LoginOtpChallenge.objects.create(
            user=user,
            portal_code=cls.PORTAL_CODE,
            code_hash=make_password(code),
            sent_to_email=email,
            expires_at=timezone.now() + timedelta(minutes=LoginOtpService._expiry_minutes_for_user(user)),
        )
        delivery_error = None
        try:
            sent_count = cls._send_email(request=request, user=user, challenge=challenge, code=code)
        except Exception as exc:
            sent_count = 0
            delivery_error = exc
            logger.exception(
                "Admin password reset OTP email failed for user_id=%s recipient_domain=%s",
                user.id,
                email.rsplit("@", 1)[-1] if "@" in email else "invalid",
            )
        AuditService.log_event(
            action="PASSWORD_RESET_OTP_SENT",
            portal="ADMIN",
            entity_type="LoginOtpChallenge",
            entity_id=challenge.id,
            actor=None,
            tenant=getattr(user, "default_tenant_id", None),
            campus=getattr(user, "default_campus_id", None),
            metadata={
                "username": user.username,
                "email": LoginOtpService._masked_email(email),
                "sent": sent_count > 0,
                "expires_at": challenge.expires_at,
                "delivery_error_type": type(delivery_error).__name__ if delivery_error else None,
            },
            request=request,
        )
        if sent_count <= 0:
            challenge.delete()
            return LoginOtpResult(
                success=False,
                message="TeacherMate+ could not send the reset verification code. Please try again or contact your administrator.",
            )
        return LoginOtpResult(success=True, challenge=challenge)

    @classmethod
    def _send_email(cls, *, request, user, challenge: LoginOtpChallenge, code: str) -> int:
        subject = format_email_subject("Admin Password Reset Code")
        from_email = getattr(settings, "DEFAULT_FROM_EMAIL", "no-reply@teachermateplus.local")
        context = {
            "user": user,
            "otp_code": code,
            "expires_at": challenge.expires_at,
            "expires_in_minutes": max(1, int(((challenge.expires_at - timezone.now()).total_seconds() + 59) // 60)),
            "admin_reset_url": request.build_absolute_uri(reverse("accounts:admin_password_reset_otp")) if request else "",
        }
        text_body = render_to_string("accounts/emails/admin_password_reset_otp.txt", context)
        html_body = render_to_string("accounts/emails/admin_password_reset_otp.html", context)
        message = EmailMultiAlternatives(subject=subject, body=text_body, from_email=from_email, to=[challenge.sent_to_email])
        message.attach_alternative(html_body, "text/html")
        return message.send(fail_silently=False)

    @classmethod
    def verify(cls, *, user, code: str, challenge_id: int | None = None, request=None) -> LoginOtpResult:
        normalized_code = str(code or "").strip().replace(" ", "")
        challenges = LoginOtpChallenge.objects.filter(
            user=user,
            portal_code=cls.PORTAL_CODE,
            consumed_at__isnull=True,
        )
        if challenge_id is not None:
            challenges = challenges.filter(id=challenge_id)
        challenge = challenges.order_by("-created_at").first()
        if not challenge:
            return LoginOtpResult(success=False, message="No active reset code was found. Please request a new one.")
        if challenge.expires_at <= timezone.now():
            return LoginOtpResult(success=False, message="This reset code has expired. Please request a new one.", challenge=challenge)
        if challenge.attempt_count >= cls.MAX_ATTEMPTS:
            return LoginOtpResult(
                success=False,
                message="Too many incorrect verification attempts. Please request a new reset code.",
                challenge=challenge,
            )
        if not normalized_code or not check_password(normalized_code, challenge.code_hash):
            challenge.attempt_count += 1
            challenge.last_attempt_at = timezone.now()
            challenge.save(update_fields=["attempt_count", "last_attempt_at"])
            AuditService.log_event(
                action="PASSWORD_RESET_OTP_FAILURE",
                portal="ADMIN",
                entity_type="LoginOtpChallenge",
                entity_id=challenge.id,
                actor=None,
                tenant=getattr(user, "default_tenant_id", None),
                campus=getattr(user, "default_campus_id", None),
                metadata={"username": user.username, "attempt_count": challenge.attempt_count},
                request=request,
            )
            return LoginOtpResult(success=False, message="The reset verification code is incorrect.", challenge=challenge)

        challenge.consumed_at = timezone.now()
        challenge.last_attempt_at = challenge.consumed_at
        challenge.save(update_fields=["consumed_at", "last_attempt_at"])
        AuditService.log_event(
            action="PASSWORD_RESET_OTP_SUCCESS",
            portal="ADMIN",
            entity_type="LoginOtpChallenge",
            entity_id=challenge.id,
            actor=None,
            tenant=getattr(user, "default_tenant_id", None),
            campus=getattr(user, "default_campus_id", None),
            metadata={"username": user.username},
            request=request,
        )
        return LoginOtpResult(success=True, challenge=challenge)


@dataclass
class SignatureImagePayload:
    image_bytes: bytes
    mime_type: str
    image_format: str
    width: int
    height: int
    file_size_bytes: int
    content_sha256: str


class UserSignatureService:
    MAX_UPLOAD_BYTES = 2 * 1024 * 1024
    MAX_DRAW_DATA_URL_CHARS = 3 * 1024 * 1024
    MAX_SOURCE_WIDTH = 4096
    MAX_SOURCE_HEIGHT = 4096
    MAX_SOURCE_PIXELS = 8_000_000
    MAX_STORED_WIDTH = 1200
    MAX_STORED_HEIGHT = 400
    ALLOWED_FORMATS = {"PNG", "JPEG", "JPG"}

    @classmethod
    def _encryption_key(cls) -> bytes:
        raw = (os.getenv("SIGNATURE_ENCRYPTION_KEY") or "").strip()
        if raw:
            try:
                decoded = base64.urlsafe_b64decode(raw.encode("utf-8"))
            except Exception as exc:
                raise ValidationError("SIGNATURE_ENCRYPTION_KEY is not a valid base64 value.") from exc
            if len(decoded) != 32:
                raise ValidationError("SIGNATURE_ENCRYPTION_KEY must decode to exactly 32 bytes.")
            return decoded
        return hashlib.sha256((getattr(settings, "SECRET_KEY", "") or "TeacherMate+-signature-key").encode("utf-8")).digest()

    @classmethod
    def _normalize_image_bytes(
        cls,
        raw_bytes: bytes,
        *,
        allowed_formats: set[str] | None = None,
        reject_blank: bool = False,
    ) -> SignatureImagePayload:
        if not raw_bytes:
            raise ValidationError("Upload a signature image file first.")
        if len(raw_bytes) > cls.MAX_UPLOAD_BYTES:
            raise ValidationError("Signature image must be 2 MB or smaller.")

        try:
            image = Image.open(BytesIO(raw_bytes))
            if (
                image.width > cls.MAX_SOURCE_WIDTH
                or image.height > cls.MAX_SOURCE_HEIGHT
                or image.width * image.height > cls.MAX_SOURCE_PIXELS
            ):
                raise ValidationError("Signature image dimensions are too large.")
            image.load()
        except ValidationError:
            raise
        except Exception as exc:
            raise ValidationError("Uploaded file is not a valid image.") from exc

        image_format = (image.format or "").upper()
        if image_format not in (allowed_formats or cls.ALLOWED_FORMATS):
            raise ValidationError("Use PNG or JPG/JPEG for the signature image.")

        normalized = image.convert("RGBA")
        alpha_bbox = normalized.getchannel("A").getbbox()
        if reject_blank and alpha_bbox is None:
            raise ValidationError("Draw a signature before saving.")
        if alpha_bbox:
            normalized = normalized.crop(alpha_bbox)
        if normalized.width > cls.MAX_STORED_WIDTH or normalized.height > cls.MAX_STORED_HEIGHT:
            normalized.thumbnail(
                (cls.MAX_STORED_WIDTH, cls.MAX_STORED_HEIGHT),
                Image.Resampling.LANCZOS,
            )
        output = BytesIO()
        normalized.save(output, format="PNG")
        png_bytes = output.getvalue()
        if len(png_bytes) > cls.MAX_UPLOAD_BYTES:
            raise ValidationError("Normalized signature image must be 2 MB or smaller.")
        return SignatureImagePayload(
            image_bytes=png_bytes,
            mime_type="image/png",
            image_format="PNG",
            width=normalized.width,
            height=normalized.height,
            file_size_bytes=len(png_bytes),
            content_sha256=hashlib.sha256(png_bytes).hexdigest(),
        )

    @classmethod
    def _normalize_image(cls, uploaded_file) -> SignatureImagePayload:
        return cls._normalize_image_bytes(uploaded_file.read())

    @classmethod
    def _decode_drawn_png(cls, data_url: str) -> SignatureImagePayload:
        value = (data_url or "").strip()
        if not value:
            raise ValidationError("Draw a signature before saving.")
        if len(value) > cls.MAX_DRAW_DATA_URL_CHARS:
            raise ValidationError("Drawn signature payload is too large.")
        prefix = "data:image/png;base64,"
        if not value.startswith(prefix):
            raise ValidationError("Drawn signature must be a PNG image.")
        encoded = value[len(prefix) :]
        try:
            raw_bytes = base64.b64decode(encoded, validate=True)
        except (ValueError, TypeError) as exc:
            raise ValidationError("Drawn signature data is invalid.") from exc
        return cls._normalize_image_bytes(
            raw_bytes,
            allowed_formats={"PNG"},
            reject_blank=True,
        )

    @classmethod
    @transaction.atomic
    def _store_payload(cls, *, user, payload, actor, stored_filename: str):
        nonce = os.urandom(12)
        aesgcm = AESGCM(cls._encryption_key())
        encrypted_blob = aesgcm.encrypt(nonce, payload.image_bytes, None)
        credential = UserSignatureCredential.objects.select_for_update().filter(user=user).first()
        if credential is None:
            credential = UserSignatureCredential(user=user)
        credential.encrypted_blob = encrypted_blob
        credential.encryption_nonce = nonce
        credential.original_filename = stored_filename
        credential.mime_type = payload.mime_type
        credential.image_format = payload.image_format
        credential.image_width = payload.width
        credential.image_height = payload.height
        credential.file_size_bytes = payload.file_size_bytes
        credential.content_sha256 = payload.content_sha256
        credential.uploaded_at = timezone.now()
        credential.uploaded_by_user = actor
        credential.is_enabled = True
        credential.save()
        return credential

    @classmethod
    def store_signature(cls, *, user, uploaded_file, actor):
        payload = cls._normalize_image(uploaded_file)
        return cls._store_payload(
            user=user,
            payload=payload,
            actor=actor,
            stored_filename=str(getattr(uploaded_file, "name", "") or "signature.png"),
        )

    @classmethod
    def store_drawn_signature(cls, *, user, data_url: str, actor):
        payload = cls._decode_drawn_png(data_url)
        return cls._store_payload(
            user=user,
            payload=payload,
            actor=actor,
            stored_filename=f"drawn-signature-{user.pk}-{timezone.now():%Y%m%d%H%M%S}.png",
        )

    @classmethod
    @transaction.atomic
    def clear_signature(cls, *, user):
        credential, _created = UserSignatureCredential.objects.select_for_update().get_or_create(user=user)
        credential.encrypted_blob = None
        credential.encryption_nonce = None
        credential.original_filename = None
        credential.mime_type = None
        credential.image_format = None
        credential.image_width = None
        credential.image_height = None
        credential.file_size_bytes = 0
        credential.content_sha256 = None
        credential.is_enabled = False
        credential.save()
        return credential

    @classmethod
    def get_active_credential(cls, *, user):
        credential = getattr(user, "signature_credential", None)
        if credential and credential.has_signature:
            return credential
        return None

    @classmethod
    def decrypt_signature_bytes(cls, *, credential: UserSignatureCredential) -> bytes:
        if not credential or not credential.has_signature:
            raise ValidationError("No active signature is stored for this user.")
        aesgcm = AESGCM(cls._encryption_key())
        return aesgcm.decrypt(bytes(credential.encryption_nonce), bytes(credential.encrypted_blob), None)

    @classmethod
    def signature_image_bytes_for_user(cls, *, user):
        credential = cls.get_active_credential(user=user)
        if not credential:
            return None
        return cls.decrypt_signature_bytes(credential=credential)

    @classmethod
    def log_signature_usage(
        cls,
        *,
        user,
        document_type: str,
        document_reference: str,
        usage_role: str,
        actor,
        portal_code: str,
        metadata: dict | None = None,
        credential_sha256: str | None = None,
    ):
        credential = cls.get_active_credential(user=user)
        if credential and (credential_sha256 is None or credential.content_sha256 == credential_sha256):
            credential.last_used_at = timezone.now()
            credential.save(update_fields=["last_used_at", "updated_at"])
        return UserSignatureUsageLog.objects.create(
            user=user,
            document_type=document_type,
            document_reference=document_reference,
            usage_role=usage_role,
            actor=actor,
            portal_code=portal_code,
            metadata_json=metadata or {},
        )
