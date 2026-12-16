from __future__ import annotations

from dataclasses import dataclass
from datetime import timedelta

from django.conf import settings
from django.contrib.auth import get_user_model
from django.core import signing
from django.core.exceptions import PermissionDenied, ValidationError
from django.core.mail import EmailMultiAlternatives
from django.core.validators import validate_email
from django.db import transaction
from django.db.models import Q
from django.template.loader import render_to_string
from django.urls import reverse
from django.utils import timezone

from apps.accounts.models import FacultyInvitation
from apps.accounts.login_obligations import lock_login_users, retry_login_write
from apps.accounts.user_administration import (
    ASSIGN_ROLES, DEACTIVATE_ROLES, AccountScope, account_audit_scope, assignment_scope, default_scope_is_covered, effective_scopes, replacement_default_assignments,
    default_scope, ensure_default_scope, is_protected_account,
    lock_account_mutation, require_account_mutation, require_role_mutation, role_target_accounts,
    visible_assignments,
)
from apps.core.services.audit import AuditService
from apps.core.services.email_assets import format_email_subject
from apps.core.services.permissions import PermissionService
from apps.core.services.scope import ScopeService
from apps.core.services.settings import SystemSettingService
from apps.rbac.models import Role, UserRole
from apps.tenants.models import Campus, Department, Tenant

User = get_user_model()


@dataclass(frozen=True)
class RoleAssignmentResult:
    assignment: UserRole
    created: bool
    reactivated: bool


@dataclass(frozen=True)
class FacultyProvisioningResult:
    user: User
    role_assignment: UserRole
    user_created: bool
    role_created: bool


@dataclass(frozen=True)
class FacultyInvitationDeliveryResult:
    invitation: FacultyInvitation
    sent: bool
    resent: bool
    error_code: str | None = None


class ScopedUserRoleAssignmentService:
    @staticmethod
    def _validate_scope(*, actor, tenant: Tenant | None, campus: Campus | None, department: Department | None):
        if campus and not tenant and not actor.is_superuser:
            raise PermissionDenied("Select the tenant for a campus-scoped role.")
        if campus and tenant and campus.tenant_id != tenant.id:
            raise ValidationError("Selected campus does not belong to the selected tenant.")
        if department and tenant and department.tenant_id != tenant.id:
            raise ValidationError("Selected department does not belong to the selected tenant.")
        if department and campus and department.campus_id != campus.id:
            raise ValidationError("Selected department does not belong to the selected campus.")
        if department and not campus:
            raise ValidationError("Select a campus when assigning a department-scoped role.")
        if tenant and not tenant.is_active:
            raise ValidationError("Selected tenant is inactive.")
        if campus and not campus.is_active:
            raise ValidationError("Selected campus is inactive.")
        if department and not department.is_active:
            raise ValidationError("Selected department is inactive.")

        if getattr(actor, "is_superuser", False):
            return
        if tenant and tenant.id not in ScopeService.get_accessible_tenant_ids(actor):
            raise PermissionDenied("Selected tenant is outside your scope.")
        if campus and campus.id not in ScopeService.get_accessible_campus_ids(actor, tenant_id=tenant.id if tenant else None):
            raise PermissionDenied("Selected campus is outside your scope.")
        if department and department.id not in ScopeService.get_accessible_department_ids(
            actor,
            tenant_id=tenant.id if tenant else None,
            campus_id=campus.id if campus else None,
        ):
            raise PermissionDenied("Selected department is outside your scope.")

    @classmethod
    @retry_login_write
    @transaction.atomic
    def assign(
        cls,
        *,
        actor,
        user,
        role: Role,
        tenant: Tenant | None,
        campus: Campus | None,
        department: Department | None,
        permission_code: str,
        request=None,
        import_batch_id=None,
        import_row_number=None,
    ) -> RoleAssignmentResult:
        users = lock_login_users([user.pk, actor.pk])
        actor, user = users.get(actor.pk), users.get(user.pk)
        if user is None:
            raise PermissionDenied("The account is no longer available.")
        return cls._assign_locked(
            actor=actor, user=user, role=role, tenant=tenant, campus=campus,
            department=department, permission_code=permission_code, request=request,
            import_batch_id=import_batch_id, import_row_number=import_row_number,
        )

    @classmethod
    def _assign_locked(
        cls, *, actor, user, role: Role, tenant: Tenant | None,
        campus: Campus | None, department: Department | None, permission_code: str,
        request=None, import_batch_id=None, import_row_number=None,
    ) -> RoleAssignmentResult:
        # Internal transaction body: the caller owns actor and target locks.
        # A target just INSERTed by provisioning is already exclusively owned.
        require_account_mutation(actor, user)
        role.refresh_from_db()
        cls._authorize_assignment(actor, role, tenant, campus, department, permission_code)
        if permission_code == ASSIGN_ROLES:
            authority = AccountScope(actor, permission_code)
            if not role_target_accounts(actor, authority).filter(pk=user.pk).exists():
                raise PermissionDenied("The account is outside your role administration scope.")
            if actor.pk == user.pk and not actor.is_superuser:
                raise PermissionDenied("You cannot grant yourself a role.")
            ensure_default_scope(user, adding=(tenant.pk if tenant else (campus.tenant_id if campus else None),
                                              campus.pk if campus else None, department.pk if department else None))

        assignments = UserRole.objects.filter(user=user, role=role, tenant=tenant, campus=campus, department=department)
        assignment = assignments.order_by("-is_active", "pk").first()
        if assignment is None:
            assignment = assignments.create(
                user=user, role=role, tenant=tenant, campus=campus, department=department,
            )
            cls._audit_assignment(actor, assignment, None, request, import_batch_id, import_row_number)
            return RoleAssignmentResult(assignment=assignment, created=True, reactivated=False)
        reactivated = not assignment.is_active
        if reactivated:
            assignment.is_active = True
            assignment.save(update_fields=["is_active"])
            cls._audit_assignment(actor, assignment, False, request, import_batch_id, import_row_number)
        return RoleAssignmentResult(assignment=assignment, created=False, reactivated=reactivated)

    @classmethod
    def _authorize_assignment(cls, actor, role, tenant, campus, department, permission_code):
        require_role_mutation(actor, role.code)
        cls._validate_scope(actor=actor, tenant=tenant, campus=campus, department=department)
        if not role.is_active:
            raise ValidationError("Selected role is inactive.")
        tenant_id = tenant.pk if tenant else (campus.tenant_id if campus else None)
        campus_id = campus.pk if campus else None
        if permission_code == ASSIGN_ROLES:
            from apps.rbac.role_administration import CRITICAL_PERMISSION_CODES

            scope = (tenant_id, campus_id, department.pk if department else None)
            critical = role.role_permissions.filter(permission__is_active=True,
                permission__code__in=CRITICAL_PERMISSION_CODES).values_list("permission__code", flat=True)
            if any(not AccountScope(actor, code).allows(*scope) for code in critical):
                raise PermissionDenied("You cannot delegate critical privileges outside your authority.")
            allowed = AccountScope(actor, permission_code).allows(
                tenant_id, campus_id, department.pk if department else None,
            )
        else:
            allowed = PermissionService.has_permission(actor, permission_code, tenant_id=tenant_id, campus_id=campus_id)
        if not allowed:
            raise PermissionDenied("You do not have permission to assign this role at the specified scope.")

    @classmethod
    @retry_login_write
    @transaction.atomic
    def set_active(cls, *, actor, user_id, assignment_id, active, replacement_id=None, request=None):
        actor, user = lock_account_mutation(actor, user_id)
        authority = AccountScope(actor, ASSIGN_ROLES if active else DEACTIVATE_ROLES)
        if not role_target_accounts(actor, authority).filter(pk=user.pk).exists():
            raise PermissionDenied("The account is outside your role administration scope.")
        assignment = visible_assignments(actor, user, authority=authority).filter(pk=assignment_id).first()
        if assignment is None:
            raise PermissionDenied("You do not have permission to change this role assignment.")
        require_role_mutation(actor, assignment.role.code)
        scope = assignment_scope(assignment)
        if not authority.allows(*scope):
            raise PermissionDenied("You do not have permission to change this role at the specified scope.")
        if assignment.is_active == active:
            return False
        if active:
            if actor.pk == user.pk and not actor.is_superuser:
                raise PermissionDenied("You cannot reactivate your own role.")
            tenant = assignment.tenant or (assignment.campus.tenant if assignment.campus_id else None)
            cls._authorize_assignment(actor, assignment.role, tenant, assignment.campus,
                                      assignment.department, ASSIGN_ROLES)
            ensure_default_scope(user, adding=scope)
        elif assignment.role.is_active:
            remaining = list(effective_scopes(user, excluding=assignment.pk))
            if not default_scope_is_covered(user, remaining):
                if not actor.is_superuser or not replacement_id:
                    ensure_default_scope(user, excluding=assignment.pk)
                replacement = replacement_default_assignments(user, excluding=assignment.pk).filter(pk=replacement_id).first()
                if replacement is None:
                    raise ValidationError("Select a valid remaining assignment for the replacement defaults.")
                new_scope = assignment_scope(replacement)
                if not AccountScope(actor, "users.update").allows(*new_scope) or not AccountScope(
                    actor, "users.update",
                ).allows(*default_scope(user, strict=True)):
                    raise PermissionDenied("You cannot change the account defaults.")
                before = account_audit_scope(user)
                user.default_tenant_id, user.default_campus_id, user.default_department_id = new_scope
                user.save(update_fields=["default_tenant", "default_campus", "default_department"])
                after = account_audit_scope(user)
                AuditService.log_event(
                    action="UPDATE", portal="ADMIN", entity_type="User", entity_id=user.pk, actor=actor,
                    **after.audit_kwargs(), before_data={"effective_scope": before.snapshot()},
                    after_data={"effective_scope": after.snapshot()}, request=request,
                )
            elif replacement_id:
                raise ValidationError("A replacement default is not required. Reload and try again.")
        assignment.is_active = active
        assignment.save(update_fields=["is_active"])
        cls._audit_assignment(actor, assignment, not active, request)
        return True

    @staticmethod
    def _audit_assignment(actor, assignment, was_active, request, import_batch_id=None, import_row_number=None):
        tenant_id, campus_id, department_id = assignment_scope(assignment)
        state = {
            "user_id": assignment.user_id,
            "role_code": assignment.role.code,
            "tenant_id": tenant_id,
            "campus_id": campus_id,
            "department_id": department_id,
        }
        created = was_active is None
        reactivated = was_active is False and assignment.is_active
        action = "CREATE" if created else "UPDATE"
        if assignment.role.code == "FACULTY" and assignment.is_active:
            action = "FACULTY_ROLE_ASSIGNED"
        AuditService.log_event(
            action=action, portal="ADMIN", entity_type="UserRole", entity_id=assignment.pk,
            actor=actor, tenant=tenant_id, campus=campus_id,
            before_data=None if created else {**state, "is_active": was_active},
            after_data={**state, "is_active": assignment.is_active, "created": created, "reactivated": reactivated},
            metadata={"import_batch_id": import_batch_id, "import_row_number": import_row_number},
            request=request,
        )


class FacultyAccountProvisioningService:
    IMPORT_PERMISSION = "faculty_users.import"
    FACULTY_ROLE_CODE = "FACULTY"

    @staticmethod
    def normalize_username(username: str) -> str:
        return str(username or "").strip().lower()

    @staticmethod
    def normalize_email(email: str) -> str:
        return str(email or "").strip().lower()

    @staticmethod
    def allowed_email_domains(tenant_id: int | None) -> list[str]:
        raw_value = SystemSettingService.get(
            "USER_EMAIL_ALLOWED_DOMAINS",
            tenant_id=tenant_id,
            default="ncba.edu.ph",
        )
        if isinstance(raw_value, list):
            raw_value = ",".join(str(value) for value in raw_value)
        domains = [part.strip().lower() for part in str(raw_value or "").replace(";", ",").split(",")]
        return [domain for domain in domains if domain] or ["ncba.edu.ph"]

    @classmethod
    def validate_email_for_tenant(cls, email: str, tenant_id: int | None) -> str:
        normalized = cls.normalize_email(email)
        validate_email(normalized)
        domain = normalized.rsplit("@", 1)[-1]
        allowed = cls.allowed_email_domains(tenant_id)
        if domain not in allowed:
            raise ValidationError(
                f"Email domain '{domain}' is not allowed. Allowed domain(s): {', '.join(allowed)}."
            )
        return normalized

    @classmethod
    def resolve_active_faculty_role(cls) -> Role:
        role = Role.objects.filter(code=cls.FACULTY_ROLE_CODE, is_active=True).first()
        if not role:
            raise ValidationError("The active FACULTY role is not configured.")
        return role

    @classmethod
    @retry_login_write
    def provision(
        cls,
        *,
        actor,
        tenant: Tenant,
        campus: Campus,
        department: Department,
        first_name: str,
        middle_name: str,
        last_name: str,
        email: str,
        username: str,
        request=None,
        import_batch_id=None,
        import_row_number=None,
    ) -> FacultyProvisioningResult:
        if not PermissionService.has_permission(
            actor,
            cls.IMPORT_PERMISSION,
            tenant_id=tenant.id,
            campus_id=campus.id,
        ):
            raise PermissionDenied("You do not have permission to import faculty users in this scope.")
        ScopedUserRoleAssignmentService._validate_scope(
            actor=actor,
            tenant=tenant,
            campus=campus,
            department=department,
        )
        role = cls.resolve_active_faculty_role()
        normalized_email = cls.validate_email_for_tenant(email, tenant.id)
        normalized_username = cls.normalize_username(username)
        if not normalized_username:
            raise ValidationError("Username is required.")
        with transaction.atomic():
            # Own the audit actor before any INSERT can take a shared FK lock
            # on it. The new target row is owned by this same transaction;
            # existing-target assignment instead locks both accounts by ID.
            actor = lock_login_users([actor.pk])[actor.pk]
            if User.objects.filter(email__iexact=normalized_email).exists():
                raise ValidationError("Email is already assigned to another user.")
            if User.objects.filter(username__iexact=normalized_username).exists():
                raise ValidationError("Username is already assigned to another user.")
            user = User.objects.create_user(
                username=normalized_username,
                email=normalized_email,
                password=None,
                first_name=str(first_name or "").strip(),
                middle_name=str(middle_name or "").strip() or None,
                last_name=str(last_name or "").strip(),
                default_tenant=tenant,
                default_campus=campus,
                default_department=department,
                is_active=False,
                is_staff=False,
                must_change_password=False,
            )
            AuditService.log_event(
                action="FACULTY_USER_CREATED",
                portal="ADMIN",
                entity_type="User",
                entity_id=user.id,
                actor=actor,
                tenant=tenant,
                campus=campus,
                after_data={
                    "username": user.username,
                    "email": user.email,
                    "default_tenant_id": tenant.id,
                    "default_campus_id": campus.id,
                    "default_department_id": department.id,
                    "is_active": False,
                    "has_usable_password": False,
                },
                metadata={
                    "department_id": department.id,
                    "import_batch_id": import_batch_id,
                    "import_row_number": import_row_number,
                },
                request=request,
            )
            role_result = ScopedUserRoleAssignmentService._assign_locked(
                actor=actor,
                user=user,
                role=role,
                tenant=tenant,
                campus=campus,
                department=department,
                permission_code=cls.IMPORT_PERMISSION,
                request=request,
                import_batch_id=import_batch_id,
                import_row_number=import_row_number,
            )
        return FacultyProvisioningResult(
            user=user,
            role_assignment=role_result.assignment,
            user_created=True,
            role_created=role_result.created,
        )


class FacultyInvitationService:
    TOKEN_SALT = "teachermateplus.faculty-invitation.v1"
    RESEND_THROTTLE = timedelta(minutes=5)

    @staticmethod
    def expiry_hours() -> int:
        return max(1, int(getattr(settings, "FACULTY_INVITATION_EXPIRY_HOURS", 24)))

    @classmethod
    def _token(cls, invitation: FacultyInvitation) -> str:
        return signing.dumps(
            {"invitation": invitation.public_id.hex, "version": invitation.version},
            salt=cls.TOKEN_SALT,
            compress=True,
        )

    @classmethod
    def _setup_url(cls, *, request, invitation: FacultyInvitation, token: str) -> str:
        path = reverse(
            "accounts:faculty_invitation_accept",
            kwargs={"public_id": invitation.public_id},
        )
        if request is not None:
            base_url = request.build_absolute_uri(path)
        else:
            base_url = f"{str(getattr(settings, 'SITE_URL', '') or '').rstrip('/')}{path}"
        # URL fragments are not sent in HTTP requests, so the signed token is absent
        # from normal application and reverse-proxy access logs.
        return f"{base_url}#{token}"

    @classmethod
    @retry_login_write
    @transaction.atomic
    def record_without_delivery(cls, *, user, actor, originating_import_row, status: str, failure_reason=None):
        actor, user = lock_account_mutation(actor, user.pk)
        if not cls.can_send(actor, user, "faculty_users.import"):
            raise PermissionDenied("You cannot manage invitation records for this account.")
        invitation, _ = FacultyInvitation.objects.get_or_create(
            user=user,
            defaults={
                "originating_import_row": originating_import_row,
                "status": status,
                "created_by_user": actor,
            },
        )
        if invitation.status != FacultyInvitation.Status.ACCEPTED:
            invitation.originating_import_row = originating_import_row or invitation.originating_import_row
            invitation.status = status
            invitation.failure_reason = failure_reason
            invitation.save(
                update_fields=["originating_import_row", "status", "failure_reason", "updated_at"]
            )
        return invitation

    @staticmethod
    def can_send(actor, user, permission_code="faculty_users.resend_invitation"):
        if not actor.is_active or (not actor.is_superuser and is_protected_account(user)):
            return False
        tenant_id, campus_id, department_id = default_scope(user)
        if not (tenant_id and campus_id) or not Campus.objects.filter(pk=campus_id, tenant_id=tenant_id, is_active=True, tenant__is_active=True).exists():
            return False
        if department_id and not Department.objects.filter(
            pk=department_id, tenant_id=tenant_id, campus_id=campus_id, is_active=True,
        ).exists():
            return False
        return AccountScope(actor, permission_code).allows_account_scope(actor, (tenant_id, campus_id, department_id))

    @classmethod
    def _authorize_delivery(cls, actor, user, permission_code):
        if not cls.can_send(actor, user, permission_code):
            raise PermissionDenied("You do not have permission to send this faculty invitation.")
        if user.is_active and user.has_usable_password():
            raise ValidationError("This faculty account is already login-ready.")
        tenant_id, campus_id, department_id = default_scope(user)
        if not UserRole.objects.filter(
            user=user, role__code="FACULTY", role__is_active=True, is_active=True, campus_id=campus_id,
            department_id=department_id,
        ).filter(Q(tenant_id=tenant_id) | Q(tenant__isnull=True, campus__tenant_id=tenant_id)).exists():
            raise ValidationError("The user does not have the required active scoped FACULTY role.")
        return tenant_id, campus_id, department_id

    @classmethod
    def _check_delivery_state(cls, invitation, now):
        if invitation.status == FacultyInvitation.Status.ACCEPTED:
            raise ValidationError("This invitation has already been accepted.")
        if invitation.last_attempted_at and now - invitation.last_attempted_at < cls.RESEND_THROTTLE:
            raise ValidationError("Wait at least five minutes before sending another invitation.")

    @classmethod
    def _prepare_message(cls, *, invitation, user, request):
        token = cls._token(invitation)
        context = {
            "user": user,
            "setup_url": cls._setup_url(request=request, invitation=invitation, token=token),
            "expiry_hours": cls.expiry_hours(),
        }
        message = EmailMultiAlternatives(
            subject=format_email_subject("Faculty Account Invitation"),
            body=render_to_string("accounts/emails/faculty_invitation.txt", context),
            from_email=getattr(settings, "DEFAULT_FROM_EMAIL", "no-reply@teachermateplus.local"),
            to=[user.email],
        )
        message.attach_alternative(render_to_string("accounts/emails/faculty_invitation.html", context), "text/html")
        return message

    @classmethod
    @retry_login_write
    @transaction.atomic
    def _claim_delivery(cls, *, actor, user, invitation, scope, previous_version, permission_code):
        actor, fresh_user = lock_account_mutation(actor, user.pk)
        if cls._authorize_delivery(actor, fresh_user, permission_code) != scope or fresh_user.email != user.email:
            raise PermissionDenied("The recipient or account scope changed during invitation preparation.")
        current = FacultyInvitation.objects.select_for_update().filter(user=fresh_user).first()
        if current is not None:
            cls._check_delivery_state(current, timezone.now())
        current_identity = (current.pk, current.version) if current else (None, None)
        if current_identity != (invitation.pk, previous_version):
            raise ValidationError("This invitation changed. Reload before sending again.")
        invitation.save()
        return actor

    @classmethod
    @retry_login_write
    @transaction.atomic
    def _finish_delivery(cls, *, actor, user, invitation, scope, permission_code, error_code, resent, request):
        actor, fresh_user = lock_account_mutation(actor, user.pk)
        if cls._authorize_delivery(actor, fresh_user, permission_code) != scope or fresh_user.email != user.email:
            raise PermissionDenied("The recipient or invitation authorization changed during delivery.")
        current = FacultyInvitation.objects.select_for_update().filter(
            pk=invitation.pk, version=invitation.version, status=FacultyInvitation.Status.NOT_REQUESTED,
        ).first()
        if current is None:
            raise ValidationError("This invitation changed during delivery. Reload its current status.")
        if error_code:
            current.status = FacultyInvitation.Status.FAILED
            current.failure_reason = error_code
            current.expires_at = None
            action = "FACULTY_INVITATION_FAILED"
        else:
            current.status = FacultyInvitation.Status.SENT
            current.failure_reason = None
            current.last_successfully_sent_at = timezone.now()
            current.expires_at = current.last_successfully_sent_at + timedelta(hours=cls.expiry_hours())
            action = "FACULTY_INVITATION_RESENT" if resent else "FACULTY_INVITATION_SENT"
        current.save(update_fields=[
            "status", "failure_reason", "expires_at", "last_successfully_sent_at", "updated_at",
        ])
        origin = invitation.originating_import_row
        metadata = {
            "user_id": user.pk,
            "attempt_count": current.attempt_count,
            "import_batch_id": getattr(origin, "batch_id", None),
            "import_row_number": getattr(origin, "row_number", None),
        }
        if error_code:
            metadata["error_type"] = error_code
        else:
            metadata["expires_at"] = current.expires_at
        AuditService.log_event(
            action=action, portal="ADMIN", entity_type="FacultyInvitation", entity_id=current.pk,
            actor=actor, tenant=scope[0], campus=scope[1], metadata=metadata, request=request,
        )
        return FacultyInvitationDeliveryResult(invitation=current, sent=not error_code, resent=resent, error_code=error_code)

    @classmethod
    def send_or_resend(
        cls, *, user, actor, originating_import_row=None, request=None, resend: bool,
    ) -> FacultyInvitationDeliveryResult:
        permission_code = "faculty_users.resend_invitation" if resend else "faculty_users.send_import_invitations"
        # Check authority even when delivery is disabled. Both portal entry
        # points rely on this service for their target authorization.
        scope = cls._authorize_delivery(actor, user, permission_code)
        if not getattr(settings, "FACULTY_IMPORT_EMAIL_ENABLED", False):
            raise ValidationError("Faculty invitation email is disabled for this environment.")

        now = timezone.now()
        invitation = FacultyInvitation.objects.filter(user=user).first()
        previous_version = invitation.version if invitation else None
        if invitation is None:
            invitation = FacultyInvitation(user=user, created_by_user=actor)
        cls._check_delivery_state(invitation, now)
        resent = invitation.attempt_count > 0
        if resent:
            invitation.superseded_at = now
        invitation.version += 1
        invitation.attempt_count += 1
        invitation.last_attempted_at = now
        invitation.originating_import_row = originating_import_row or invitation.originating_import_row
        invitation.last_resend_by_user = actor if (resend or resent) else None
        invitation.status = FacultyInvitation.Status.NOT_REQUESTED
        invitation.failure_reason = None
        message = cls._prepare_message(invitation=invitation, user=user, request=request)

        # The short claim transaction is the dispatch authorization boundary.
        # SMTP runs without account locks. A result is never published after a
        # promotion or a concurrent change invalidates the claimed invitation.
        actor = cls._claim_delivery(
            actor=actor, user=user, invitation=invitation, scope=scope,
            previous_version=previous_version, permission_code=permission_code,
        )
        error_code = None
        try:
            if message.send(fail_silently=False) <= 0:
                raise RuntimeError("smtp_accepted_zero_messages")
        except Exception as exc:
            error_code = type(exc).__name__[:255]
        return cls._finish_delivery(
            actor=actor, user=user, invitation=invitation, scope=scope, permission_code=permission_code,
            error_code=error_code, resent=resent, request=request,
        )

    @classmethod
    def resolve_valid(cls, *, public_id, token: str, for_update: bool = False) -> FacultyInvitation | None:
        try:
            payload = signing.loads(
                token,
                salt=cls.TOKEN_SALT,
            )
        except signing.BadSignature:
            return None
        queryset = FacultyInvitation.objects.filter(public_id=public_id)
        if for_update:
            ids = queryset.values_list("user_id", "created_by_user_id", "last_resend_by_user_id").first()
            if ids is None:
                return None
            users = lock_login_users(ids)
            invitation = queryset.select_for_update().filter(
                user_id=ids[0], created_by_user_id=ids[1], last_resend_by_user_id=ids[2],
            ).first()
            if invitation:
                invitation.user = users[ids[0]]
        else:
            invitation = queryset.select_related("user").first()
        if not invitation or not cls._issuer_can_invite(invitation):
            return None
        if payload.get("invitation") != invitation.public_id.hex or payload.get("version") != invitation.version:
            return None
        if invitation.status != FacultyInvitation.Status.SENT:
            return None
        if not invitation.last_successfully_sent_at or not invitation.expires_at:
            return None
        if invitation.expires_at <= timezone.now():
            invitation.status = FacultyInvitation.Status.EXPIRED
            invitation.save(update_fields=["status", "updated_at"])
            return None
        if invitation.user.is_active and invitation.user.has_usable_password():
            return None
        return invitation

    @classmethod
    def get_open_invitation(cls, *, public_id) -> FacultyInvitation | None:
        invitation = FacultyInvitation.objects.select_related("user").filter(public_id=public_id).first()
        if not invitation or invitation.status != FacultyInvitation.Status.SENT or not cls._issuer_can_invite(invitation):
            return None
        if not invitation.expires_at or invitation.expires_at <= timezone.now():
            invitation.status = FacultyInvitation.Status.EXPIRED
            invitation.save(update_fields=["status", "updated_at"])
            return None
        if invitation.user.is_active and invitation.user.has_usable_password():
            return None
        return invitation

    @staticmethod
    def _issuer_can_invite(invitation):
        if not is_protected_account(invitation.user):
            return True
        issuer = invitation.last_resend_by_user or invitation.created_by_user
        return bool(issuer and issuer.is_active and issuer.is_superuser)

    @classmethod
    def mark_accepted(cls, *, invitation: FacultyInvitation, request=None):
        now = timezone.now()
        user = invitation.user
        user.is_active = True
        user.must_change_password = False
        user.save(update_fields=["is_active", "must_change_password", "updated_at"])
        invitation.status = FacultyInvitation.Status.ACCEPTED
        invitation.accepted_at = now
        invitation.expires_at = None
        invitation.failure_reason = None
        invitation.save(
            update_fields=["status", "accepted_at", "expires_at", "failure_reason", "updated_at"]
        )
        AuditService.log_event(
            action="FACULTY_INVITATION_ACCEPTED",
            portal="FACULTY",
            entity_type="FacultyInvitation",
            entity_id=invitation.id,
            actor=None,
            tenant=user.default_tenant_id,
            campus=user.default_campus_id,
            metadata={"user_id": user.id, "department_id": user.default_department_id},
            request=request,
        )
        return user
