from datetime import timedelta
from unittest.mock import patch

from django.conf import settings
from django.contrib.auth.models import Permission as DjangoPermission
from django.contrib.sessions.models import Session
from django.core import mail
from django.db import connection, transaction
from django.test import Client, RequestFactory, TestCase, override_settings
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from django.utils import timezone

from apps.accounts.faculty_provisioning import FacultyInvitationService
from apps.accounts.login_control import LoginAccessService
from apps.accounts.models import ActivePortalSession, FacultyInvitation, PortalLoginLockoutState, User, UserDeactivationSchedule
from apps.accounts.services import UserDeactivationService
from apps.auditlog.models import AuditLog
from apps.core.services.audit import AuditService
from apps.rbac.models import Permission, Role, RolePermission, UserPermission, UserRole
from apps.tenants.models import Campus, Department, Tenant


@override_settings(
    PASSWORD_HASHERS=["django.contrib.auth.hashers.MD5PasswordHasher"],
    EMAIL_BACKEND="django.core.mail.backends.locmem.EmailBackend",
    FACULTY_IMPORT_EMAIL_ENABLED=True,
)
class UserAdministrationTests(TestCase):
    permission_codes = (
        "admin_portal.access", "users.read", "users.create", "users.update",
        "user_roles.update", "user_roles.deactivate", "users.password.update", "roles.read", "roles.create", "roles.update",
        "inactive_records.delete", "faculty_users.resend_invitation", "users.login_access.update", "audit_logs.read",
    )

    @classmethod
    def setUpTestData(cls):
        cls.tenant = Tenant.objects.create(code="UA", name="User Administration")
        cls.other_tenant = Tenant.objects.create(code="UA-OTHER", name="Other College")
        cls.fairview = Campus.objects.create(tenant=cls.tenant, code="UA-FV", name="Fairview")
        cls.cubao = Campus.objects.create(tenant=cls.tenant, code="UA-CB", name="Cubao")
        cls.external = Campus.objects.create(tenant=cls.other_tenant, code="UA-OTHER", name="Other Campus")
        cls.dept = Department.objects.create(tenant=cls.tenant, campus=cls.fairview, code="UA-SCI", name="Science")
        cls.sibling = Department.objects.create(tenant=cls.tenant, campus=cls.fairview, code="UA-ART", name="Arts")
        cls.operator_role = Role.objects.create(code="UA_OPERATOR", name="User Administrator")
        cls.viewer_role = Role.objects.create(code="UA_VIEWER", name="User Viewer")
        cls.faculty, _ = Role.objects.get_or_create(code="FACULTY", defaults={"name": "Faculty"})
        cls.protected_role, _ = Role.objects.get_or_create(code="SUPER_ADMIN", defaults={"name": "Renamed Display"})
        cls.local_role = Role.objects.create(code="UA_LOCAL", name="Local Role")
        cls.remote_role = Role.objects.create(code="UA_REMOTE", name="Remote Role")
        cls.external_role = Role.objects.create(code="UA_EXTERNAL", name="External Role")
        cls.disabled_role = Role.objects.create(code="UA_DISABLED", name="Disabled Role", is_active=False)
        cls.perms = {}
        for code in cls.permission_codes:
            module, action = code.rsplit(".", 1)
            permission, _ = Permission.objects.get_or_create(code=code, defaults={"module": module, "action": action})
            cls.perms[code] = permission
            RolePermission.objects.create(role=cls.operator_role, permission=permission)
            if code in {"admin_portal.access", "users.read"}:
                RolePermission.objects.create(role=cls.viewer_role, permission=permission)
        cls.operator = cls.account("ua-operator")
        cls.root = cls.account("ua-root", is_superuser=True, is_staff=True)
        cls.role(cls.operator, cls.operator_role)
        cls.target = cls.account("ua-target", default_department=cls.dept)

    @classmethod
    def account(cls, username, **fields):
        defaults = {
            "email": f"{username}@ncba.edu.ph",
            "default_tenant": cls.tenant, "default_campus": cls.fairview,
            "privacy_consent_at": timezone.now(), "privacy_consent_version": settings.PRIVACY_CONSENT_VERSION,
        }
        return User.objects.create_user(username=username, password="Original#7pass", **(defaults | fields))

    @classmethod
    def role(cls, user, role, **fields):
        defaults = {"tenant": cls.tenant, "campus": cls.fairview}
        return UserRole.objects.create(user=user, role=role, **(defaults | fields))

    def setUp(self):
        self.client.force_login(self.operator)

    def user_url(self, route, user=None):
        return reverse(f"admin_portal:{route}", args=[(user or self.target).pk])

    def role_action(self, assignment, action):
        return self.client.post(self.user_url("user_roles", assignment.user), {
            "action": action, "assignment_id": assignment.pk,
        })

    def deny_role_management(self, *, campus=None):
        for code in ("user_roles.update", "user_roles.deactivate"):
            UserPermission.objects.create(
                user=self.operator, permission=self.perms[code],
                tenant=self.tenant, campus=campus, grant_type=UserPermission.GrantType.DENY,
            )

    def test_roles_display_across_campuses_in_same_tenant_with_read_only_controls(self):
        self.role(self.target, self.local_role, department=self.dept)
        self.role(self.target, self.remote_role, campus=self.cubao)
        self.role(self.target, self.disabled_role, campus=self.cubao, is_active=False)
        self.role(self.target, self.external_role, tenant=self.other_tenant, campus=self.external)
        page = self.client.get(self.user_url("user_roles"))
        self.assertContains(page, self.remote_role.code)
        self.assertContains(page, "Inactive Assignments")
        self.assertContains(page, "Role disabled")
        self.assertContains(page, "Assignment is outside your role update scope.")
        self.assertNotContains(page, self.external.code)
        self.assertNotIn(self.external_role.pk, {row.role_id for row in page.context["active_assignments"]})

    def test_only_the_actual_assignment_scope_controls_mutation_and_audit(self):
        self.role(self.target, self.local_role, department=self.dept)
        remote = self.role(self.target, self.remote_role, campus=self.cubao)
        self.assertEqual(self.role_action(remote, "deactivate").status_code, 403)
        self.assertFalse(AuditLog.objects.filter(entity_type="UserRole", entity_id=remote.pk).exists())
        self.role(self.operator, self.operator_role, campus=self.cubao)
        self.deny_role_management(campus=self.fairview)
        self.assertEqual(self.role_action(remote, "deactivate").status_code, 302)
        remote.refresh_from_db()
        self.assertFalse(remote.is_active)
        event = AuditLog.objects.get(entity_type="UserRole", entity_id=remote.pk)
        self.assertEqual((event.tenant_id, event.campus_id), (self.tenant.pk, self.cubao.pk))
        self.assertTrue(event.before_json["is_active"])
        self.assertFalse(event.after_json["is_active"])
        self.assertIsNone(event.after_json["department_id"])

    def test_direct_deny_overrides_cross_campus_grant(self):
        self.role(self.operator, self.operator_role, campus=self.cubao)
        self.deny_role_management(campus=self.cubao)
        remote = self.role(self.target, self.remote_role, campus=self.cubao)
        self.assertEqual(self.role_action(remote, "deactivate").status_code, 403)
        remote.refresh_from_db()
        self.assertTrue(remote.is_active)

    def test_department_grant_cannot_be_combined_with_unrelated_campus_wide_role(self):
        UserRole.objects.filter(user=self.operator).update(department=self.dept)
        self.role(self.operator, self.viewer_role)
        sibling = self.role(self.target, self.remote_role, department=self.sibling)
        self.assertEqual(self.role_action(sibling, "deactivate").status_code, 403)
        campus_wide = self.role(self.target, self.local_role)
        self.assertEqual(self.role_action(campus_wide, "deactivate").status_code, 403)
        sibling.refresh_from_db()
        self.assertTrue(sibling.is_active)

    def test_scope_blanks_cannot_delegate_wider_permissions(self):
        for fields in ({}, {"tenant": self.tenant.pk}, {"campus": self.fairview.pk}):
            with self.subTest(fields=fields):
                response = self.client.post(self.user_url("user_roles"), {"role": self.local_role.pk, **fields})
                self.assertEqual(response.status_code, 403)
        self.assertFalse(self.target.user_roles.exists())

    def test_tenant_wide_grant_requires_tenant_wide_authority(self):
        UserRole.objects.filter(user=self.operator).update(campus=None)
        response = self.client.post(self.user_url("user_roles"), {
            "role": self.local_role.pk, "tenant": self.tenant.pk,
        })
        self.assertEqual(response.status_code, 302)
        assignment = self.target.user_roles.get()
        event = AuditLog.objects.get(entity_type="UserRole", entity_id=assignment.pk)
        self.assertEqual(event.tenant_id, self.tenant.pk)
        self.assertIsNone(event.campus_id)
        self.assertTrue(event.after_json["is_active"])

    def test_reactivation_preserves_history_and_default_scope(self):
        local = self.role(self.target, self.local_role, department=self.dept)
        remote = self.role(self.target, self.remote_role, campus=self.cubao)
        retained = self.role(self.target, self.faculty, department=self.dept, is_active=False)
        self.assertEqual(self.role_action(local, "deactivate").status_code, 302)
        local.refresh_from_db()
        self.assertTrue(local.is_active)
        self.assertFalse(AuditLog.objects.filter(entity_type="UserRole", entity_id=local.pk).exists())
        self.assertEqual(self.role_action(retained, "activate").status_code, 302)
        retained.refresh_from_db()
        self.assertTrue(retained.is_active)
        self.assertEqual(self.role_action(local, "deactivate").status_code, 302)
        local.refresh_from_db()
        remote.refresh_from_db()
        self.assertFalse(local.is_active)
        self.assertTrue(remote.is_active)
        self.assertEqual(self.target.user_roles.count(), 3)
        event = AuditLog.objects.get(action="FACULTY_ROLE_ASSIGNED", entity_type="UserRole", entity_id=retained.pk)
        self.assertFalse(event.before_json["is_active"])
        self.assertTrue(event.after_json["is_active"])
        self.assertTrue(event.after_json["reactivated"])
        self.assertEqual(event.after_json["department_id"], self.dept.pk)

    def exercise_protected_account(self, target):
        self.role(target, self.faculty)
        local = self.role(target, self.local_role, is_active=False)
        lockout = PortalLoginLockoutState.objects.create(
            user=target, username=target.username, portal_code="ADMIN", failed_attempt_count=5,
            locked_until=timezone.now() + timedelta(minutes=10),
        )
        due = timezone.now() + timedelta(days=1)
        schedule = UserDeactivationSchedule.objects.create(user=target, scheduled_for=due, scheduled_by_user=self.operator)
        initial_audit_count = AuditLog.objects.count()
        for route, payload in [
            ("user_update", {"is_active": "0", "email": "replacement@ncba.edu.ph"}),
            ("user_change_password", {
                "new_password1": "Replaced#Password72", "new_password2": "Replaced#Password72",
                "credential_action": "save_and_email",
            }),
            ("user_privacy_consent_reset", {"confirmation_phrase": "RESET PRIVACY CONSENT"}),
            ("faculty_user_invitation_send", {}),
            ("user_roles", {"role": self.remote_role.pk, "tenant": self.tenant.pk, "campus": self.fairview.pk}),
            ("user_login_control", {"operation": "disable", "version": target.login_access_version, "confirmed": "yes"}),
        ]:
            with self.subTest(route=route):
                self.assertEqual(self.client.post(self.user_url(route, target), payload).status_code, 403)
        for action, assignment in (("activate", local), ("deactivate", target.user_roles.get(role=self.faculty))):
            self.assertEqual(self.role_action(assignment, action).status_code, 403)
        schedule_url = reverse("admin_portal:faculty_deactivation_schedule")
        self.assertEqual(self.client.post(schedule_url, {"user": target.pk, "scheduled_for": due.isoformat()}).status_code, 403)
        self.assertEqual(self.client.post(schedule_url, {"action": "cancel", "schedule_id": schedule.pk}).status_code, 403)
        self.assertEqual(self.client.post(reverse("admin_portal:login_lockout_unlock", args=[lockout.pk])).status_code, 403)
        self.assertContains(self.client.get(self.user_url("user_update", target)), "Read only")
        self.assertContains(self.client.get(self.user_url("user_roles", target)), "Protected administrator account")
        self.assertContains(self.client.get(reverse("admin_portal:login_lockout_list")), "Read only")
        target.refresh_from_db()
        local.refresh_from_db()
        lockout.refresh_from_db()
        schedule.refresh_from_db()
        self.assertTrue(target.is_active)
        self.assertFalse(target.login_disabled)
        self.assertEqual(target.email, f"{target.username}@ncba.edu.ph")
        self.assertTrue(target.check_password("Original#7pass"))
        self.assertIsNotNone(target.privacy_consent_at)
        self.assertFalse(local.is_active)
        self.assertEqual(lockout.failed_attempt_count, 5)
        self.assertEqual(schedule.status, UserDeactivationSchedule.Status.PENDING)
        self.assertFalse(FacultyInvitation.objects.filter(user=target).exists())
        self.assertEqual(AuditLog.objects.count(), initial_audit_count)
        self.assertEqual(len(mail.outbox), 0)

    def test_django_superuser_without_reserved_role_is_protected(self):
        self.exercise_protected_account(self.root)

    def test_effective_reserved_role_without_django_superuser_is_protected(self):
        self.role(self.target, self.protected_role)
        self.exercise_protected_account(self.target)

    def test_protected_inactive_account_cannot_be_deleted_or_reactivated_by_operator(self):
        target = self.account("ua-inactive-superuser", is_active=False, is_superuser=True)
        url = reverse("admin_portal:inactive_record_delete", args=["user", target.pk])
        self.assertEqual(self.client.post(url, {"confirmation_code": target.username}).status_code, 403)
        self.assertEqual(self.client.post(self.user_url("user_update", target), {"is_active": "on"}).status_code, 403)
        target.refresh_from_db()
        self.assertFalse(target.is_active)

    def test_reserved_role_grant_reactivation_definition_and_copy_are_protected(self):
        old = self.role(self.target, self.protected_role, is_active=False)
        self.assertEqual(self.role_action(old, "activate").status_code, 403)
        self.assertEqual(self.client.post(self.user_url("user_roles"), {
            "role": self.protected_role.pk, "tenant": self.tenant.pk, "campus": self.fairview.pk,
        }).status_code, 403)
        for prefix, form in (
            ("role_update", {"code": "UA_NEW", "name": "Changed"}),
            ("role_delete", {"confirmation_code": self.protected_role.code}),
            ("role_permissions", {"permissions": []}),
        ):
            with self.subTest(route=prefix):
                url = reverse(f"admin_portal:{prefix}", args=[self.protected_role.pk])
                self.assertEqual(self.client.post(url, form).status_code, 403)
        create_url = reverse("admin_portal:role_create")
        self.assertEqual(self.client.post(create_url, {
            "code": "UA_COPY", "name": "Copy", "source_role": self.protected_role.pk, "is_active": "on",
        }).status_code, 403)
        self.assertEqual(self.client.post(reverse("admin_portal:role_update", args=[self.local_role.pk]), {
            "code": "super_admin", "name": "Renamed",
        }).status_code, 403)
        old.refresh_from_db()
        self.assertFalse(old.is_active)
        self.assertFalse(Role.objects.filter(code="UA_COPY").exists())
        self.assertFalse(AuditLog.objects.filter(entity_type__in=["Role", "RolePermission", "UserRole"]).exists())

    def test_native_django_security_admin_requires_superuser_for_writes(self):
        self.operator.is_staff = True
        self.operator.save(update_fields=["is_staff"])
        self.operator.user_permissions.add(*DjangoPermission.objects.filter(
            codename__in=["change_user", "change_role"], content_type__app_label__in=["accounts", "rbac"],
        ))
        for route, target in (("admin:accounts_user_change", self.root), ("admin:rbac_role_change", self.protected_role)):
            self.assertEqual(self.client.post(reverse(route, args=[target.pk]), {"name": "Changed"}).status_code, 403)
        self.client.force_login(self.root)
        self.assertEqual(self.client.get(reverse("admin:rbac_role_change", args=[self.protected_role.pk])).status_code, 200)

    def test_django_superuser_can_edit_and_activate_a_reserved_assignment(self):
        self.client.force_login(self.root)
        assignment = self.role(self.target, self.protected_role, is_active=False, department=self.dept)
        self.assertEqual(self.role_action(assignment, "activate").status_code, 302)
        self.assertEqual(self.client.post(self.user_url("user_update"), {
            "email": "new@ncba.edu.ph", "default_tenant": self.tenant.pk, "default_campus": self.fairview.pk,
            "default_department": self.dept.pk, "is_active": "on",
        }).status_code, 302)
        self.target.refresh_from_db()
        assignment.refresh_from_db()
        self.assertTrue(assignment.is_active)
        self.assertEqual(self.target.email, "new@ncba.edu.ph")

    def test_due_worker_keeps_accounts_promoted_before_candidate_scan(self):
        target = self.account("ua-promoted")
        at = timezone.now() + timedelta(seconds=5)
        schedule = UserDeactivationService.schedule(user=target, scheduled_for=at, actor=self.operator)
        self.role(target, self.protected_role)
        self.assertEqual(UserDeactivationService.apply_due(at=at)["count"], 0)
        target.refresh_from_db()
        schedule.refresh_from_db()
        self.assertTrue(target.is_active)
        self.assertEqual(schedule.status, UserDeactivationSchedule.Status.PENDING)
        self.assertFalse(AuditLog.objects.filter(action="APPLY_DEACTIVATION").exists())

    def test_due_worker_rechecks_promotion_after_candidate_scan(self):
        target = self.account("ua-late-promotion")
        regular = self.account("ua-due-ordinary")
        at = timezone.now() + timedelta(seconds=5)
        schedule = UserDeactivationService.schedule(user=target, scheduled_for=at, actor=self.operator)
        regular_schedule = UserDeactivationService.schedule(user=regular, scheduled_for=at, actor=self.operator)
        apply_one = UserDeactivationService._apply_one

        def promote_then_apply(candidate, **kwargs):
            if candidate.pk == schedule.pk:
                User.objects.filter(pk=target.pk).update(is_superuser=True)
            return apply_one(candidate, **kwargs)

        with patch.object(UserDeactivationService, "_apply_one", side_effect=promote_then_apply):
            result = UserDeactivationService.apply_due(at=at)
        self.assertEqual([row["schedule_id"] for row in result["rows"]], [regular_schedule.pk])
        target.refresh_from_db()
        regular.refresh_from_db()
        self.assertTrue(target.is_active)
        self.assertFalse(regular.is_active)
        self.assertEqual(AuditLog.objects.filter(action="APPLY_DEACTIVATION").count(), 1)

    def test_invitation_pending_at_promotion_cannot_reset_the_protected_account(self):
        target = self.account("ua-pending-invite", is_active=False)
        now = timezone.now()
        invitation = FacultyInvitation.objects.create(
            user=target, created_by_user=self.operator, status=FacultyInvitation.Status.SENT,
            expires_at=now + timedelta(hours=1), last_successfully_sent_at=now,
        )
        self.role(target, self.protected_role)
        from apps.accounts.faculty_provisioning import FacultyInvitationService

        self.assertIsNone(FacultyInvitationService.get_open_invitation(public_id=invitation.public_id))
        with transaction.atomic():
            self.assertIsNone(FacultyInvitationService.resolve_valid(
                public_id=invitation.public_id, token=FacultyInvitationService._token(invitation), for_update=True,
            ))
        invitation.refresh_from_db()
        self.assertEqual(invitation.status, FacultyInvitation.Status.SENT)
        target.refresh_from_db()
        self.assertFalse(target.is_active)

    def drawer(self, **filters):
        return self.client.get(reverse("admin_portal:user_list"), {"roles_drawer": "fragment", **filters})

    def test_drawer_effective_roles_and_fail_closed_visibility(self):
        never = self.account("ua-never-assigned", is_active=False)
        inactive = self.account("ua-inactive-role")
        disabled = self.account("ua-disabled-role")
        self.role(inactive, self.local_role, is_active=False)
        self.role(disabled, self.disabled_role)
        self.role(self.target, self.remote_role, campus=self.cubao)
        for username, overrides in (
            ("ua-other-campus", {"default_campus": self.cubao}),
            ("ua-other-tenant", {"default_tenant": self.other_tenant, "default_campus": self.external}),
            ("ua-unscoped", {"default_tenant": None, "default_campus": None}),
        ):
            self.account(username, **overrides)
        self.account("ua-tenant-only", default_campus=None)
        response = self.drawer()
        accounts = {row.pk: row for row in response.context["roles_page"]}
        self.assertEqual(set(accounts), {never.pk, inactive.pk, disabled.pk, self.root.pk})
        self.assertFalse(accounts[never.pk].has_role_history)
        self.assertTrue(accounts[inactive.pk].has_inactive_role)
        self.assertTrue(accounts[disabled.pk].has_disabled_role)
        self.assertContains(response, "No visible assignment history")
        self.assertContains(response, "Inactive assignments only")
        self.assertContains(response, "Disabled role definitions")
        self.assertNotContains(response, self.user_url("user_roles", self.root))
        self.client.force_login(self.root)
        self.assertContains(self.drawer(roles_q="ua-unscoped"), "ua-unscoped")

    def test_drawer_search_pagination_filters_and_bounded_queries(self):
        self.account("ua-one-match", first_name="Morgan", last_name="Reyes", is_staff=True)
        self.account("ua-hidden-by-staff", first_name="Morgan", last_name="Reyes")
        params = {"roles_q": "Morgan Reyes", "is_staff": "1", "tenant_id": self.tenant.pk, "campus_id": self.fairview.pk}
        self.drawer(**params)
        with CaptureQueriesContext(connection) as small:
            page = self.drawer(**params)
        self.assertEqual(page.context["roles_page"].paginator.count, 1)
        for index in range(24):
            self.account(f"ua-staff-{index:02d}", first_name="Morgan", last_name="Reyes", is_staff=True)
        with CaptureQueriesContext(connection) as large:
            page = self.drawer(**params)
        self.assertLessEqual(len(large), len(small), "Drawer queries must not grow with the number of results")
        self.assertEqual(len(page.context["roles_page"]), 20)
        self.assertContains(page, "roles_page=2")
        self.assertContains(page, "is_staff=1")
        self.assertContains(page, "roles_q=Morgan+Reyes")
        page = self.drawer(roles_page=2, **params)
        self.assertEqual(len(page.context["roles_page"]), 5)
        self.assertContains(self.drawer(roles_q="ua-one-match@ncba.edu.ph"), "1 matching account")
        self.assertContains(self.drawer(roles_q="no-such-address"), "No accounts without effective roles")

    def test_drawer_manage_link_needs_assignment_permission_and_direct_access_needs_users_read(self):
        viewer = self.account("ua-viewer")
        self.role(viewer, self.viewer_role)
        self.client.force_login(viewer)
        response = self.drawer(roles_q=self.target.username)
        self.assertContains(response, self.target.username)
        self.assertNotContains(response, "Manage Roles")
        RolePermission.objects.filter(role=self.viewer_role, permission=self.perms["users.read"]).delete()
        self.assertEqual(self.drawer().status_code, 403)

    def test_hard_delete_preserves_assignment_history_for_every_account(self):
        inactive = Role.objects.create(code="HISTORICAL", name="Historical", is_active=False)
        outside = self.account("ua-outside", default_tenant=self.other_tenant, default_campus=self.external)
        assignments = [
            self.role(self.root, inactive, is_active=False),
            self.role(outside, inactive, tenant=self.other_tenant, campus=self.external, is_active=False),
        ]
        grant = RolePermission.objects.create(role=inactive, permission=self.perms["users.read"])
        url = reverse("admin_portal:role_delete", args=[inactive.pk])
        for actor in (self.operator, self.root):
            self.client.force_login(actor)
            response = self.client.post(url, {"confirmation_code": inactive.code})
            self.assertRedirects(response, reverse("admin_portal:role_list"))
            self.assertContains(self.client.get(reverse("admin_portal:role_list")), "Retain inactive role")
            self.assertTrue(Role.objects.filter(pk=inactive.pk).exists())
            self.assertTrue(RolePermission.objects.filter(pk=grant.pk).exists())
            self.assertEqual(list(inactive.user_roles.order_by("pk").values_list("pk", flat=True)), [a.pk for a in assignments])
            self.assertFalse(AuditLog.objects.filter(action="DELETE", entity_type="Role", entity_id=inactive.pk).exists())

        native_role_url = reverse("admin:rbac_role_delete", args=[inactive.pk])
        native_assignment_url = reverse("admin:rbac_userrole_delete", args=[assignments[0].pk])
        self.assertEqual(self.client.post(native_role_url, {"post": "yes"}).status_code, 403)
        self.assertEqual(self.client.post(native_assignment_url, {"post": "yes"}).status_code, 403)
        self.assertEqual(inactive.user_roles.count(), 2)
        unused = Role.objects.create(code="NATIVE_UNUSED", name="Unused", is_active=False)
        self.assertEqual(self.client.post(reverse("admin:rbac_role_delete", args=[unused.pk]), {"post": "yes"}).status_code, 302)
        self.assertFalse(Role.objects.filter(pk=unused.pk).exists())

    def test_role_copy_rejects_critical_delegation_even_with_confirmation_and_copies_ordinary_role(self):
        copy = reverse("admin_portal:role_create")
        RolePermission.objects.create(role=self.local_role, permission=self.perms["users.read"])
        RolePermission.objects.create(role=self.remote_role, permission=self.perms["users.update"])
        data = {"code": "CANDIDATE", "name": "Candidate", "is_active": "on"}
        self.assertEqual(self.client.post(copy, {
            **data, "source_role": self.remote_role.pk, "change_reason": "Authorized onboarding",
            "confirmation_phrase": "CHANGE PERMISSIONS",
        }).status_code, 403)
        self.assertFalse(Role.objects.filter(code="CANDIDATE").exists())
        self.assertFalse(AuditLog.objects.filter(action="CREATE", entity_type="Role").exists())
        RolePermission.objects.filter(role=self.operator_role, permission=self.perms["roles.update"]).delete()
        self.assertEqual(self.client.post(copy, {**data, "source_role": self.local_role.pk}).status_code, 302)
        self.assertEqual(list(Role.objects.get(code="CANDIDATE").role_permissions.values_list(
            "permission__code", flat=True,
        )), ["users.read"])

    def test_global_critical_role_copy_requires_reason_confirmation_and_audits_entire_copy(self):
        UserRole.objects.filter(user=self.operator).update(tenant=None, campus=None)
        grant = self.perms["users.update"]
        RolePermission.objects.create(role=self.remote_role, permission=grant)
        copy = reverse("admin_portal:role_create")
        data = {"code": "CRITICAL_COPY", "name": "Critical copy", "source_role": self.remote_role.pk}
        self.assertContains(self.client.post(copy, data), "Enter the reason for changing critical role access.")
        self.assertFalse(Role.objects.filter(code=data["code"]).exists())
        confirmed = {**data, "change_reason": "Approved duties", "confirmation_phrase": "CHANGE PERMISSIONS"}
        deny = UserPermission.objects.create(user=self.operator, permission=grant, tenant=self.tenant,
                                             campus=self.fairview, grant_type="DENY")
        self.assertEqual(self.client.post(copy, confirmed).status_code, 403)
        deny.delete()
        self.assertEqual(self.client.post(copy, confirmed).status_code, 302)
        role = Role.objects.get(code=data["code"])
        event = AuditLog.objects.get(action="CREATE", entity_type="Role", entity_id=role.pk)
        self.assertEqual(event.metadata_json["reason"], "Approved duties")
        self.assertTrue(event.metadata_json["critical_action"])
        self.assertEqual(event.metadata_json["added_permission_codes"], ["users.update"])
        self.assertEqual(event.before_json["permission_ids"], [])
        self.assertEqual(event.after_json["permission_ids"], [grant.pk])

    def test_legacy_campus_only_assignment_reactivates_in_place_for_matching_tenant(self):
        target = self.account("ua-tenant-default", default_campus=None)
        legacy = self.role(target, self.local_role, tenant=None, is_active=False)
        UserRole.objects.filter(user=self.operator).update(campus=None)
        self.assertEqual(self.role_action(legacy, "activate").status_code, 302)
        legacy.refresh_from_db()
        self.assertIsNone(legacy.tenant_id)
        self.assertTrue(legacy.is_active)
        self.assertEqual(target.user_roles.count(), 1)
        event = AuditLog.objects.get(entity_type="UserRole", entity_id=legacy.pk)
        self.assertEqual((event.tenant_id, event.campus_id), (self.tenant.pk, self.fairview.pk))

    def test_legacy_foreign_campus_does_not_cover_tenant_default_or_allow_reactivation(self):
        target = self.account("ua-legacy-foreign", default_campus=None)
        UserRole.objects.filter(user=self.operator).update(campus=None)
        aligned = self.role(target, self.local_role, campus=None)
        foreign = self.role(target, self.remote_role, tenant=None, campus=self.external)
        self.assertEqual(self.role_action(aligned, "deactivate").status_code, 302)
        aligned.refresh_from_db()
        self.assertTrue(aligned.is_active)
        foreign.is_active = False
        foreign.save(update_fields=["is_active"])
        self.assertEqual(self.role_action(foreign, "activate").status_code, 403)
        foreign.refresh_from_db()
        self.assertFalse(foreign.is_active)
        malformed = self.role(target, self.remote_role, tenant=self.tenant, campus=self.external)
        self.assertEqual(self.role_action(malformed, "deactivate").status_code, 403)
        self.assertEqual(self.role_action(aligned, "deactivate").status_code, 302)
        aligned.refresh_from_db()
        self.assertTrue(aligned.is_active)
        global_assignment = self.role(target, self.external_role, tenant=None, campus=None)
        self.assertEqual(self.role_action(aligned, "deactivate").status_code, 302)
        aligned.refresh_from_db()
        self.assertFalse(aligned.is_active)
        self.assertTrue(global_assignment.is_active)

    def test_drawer_does_not_disclose_foreign_history_and_excludes_foreign_effective_roles(self):
        no_visible_history = self.account("ua-no-visible-history")
        visible_history = self.account("ua-visible-history")
        foreign_effective = self.account("ua-elsewhere-active")
        self.role(no_visible_history, self.disabled_role, tenant=self.other_tenant, campus=self.external, is_active=False)
        self.role(visible_history, self.local_role, is_active=False)
        self.role(foreign_effective, self.remote_role, tenant=self.other_tenant, campus=self.external)
        result = self.drawer()
        self.assertContains(result, "No visible assignment history")
        self.assertContains(result, "Inactive assignments only in visible history")
        self.assertNotContains(result, "Never assigned")
        self.assertNotContains(result, self.other_tenant.code)
        self.assertNotContains(result, self.external.code)
        self.assertNotContains(result, "ua-elsewhere-active")
        rows = {row.pk: row for row in result.context["roles_page"]}
        self.assertFalse(rows[no_visible_history.pk].has_role_history)
        self.assertFalse(rows[no_visible_history.pk].has_disabled_role)
        self.assertFalse(rows[no_visible_history.pk].has_inactive_role)

    def invitation_target(self, username, **defaults):
        user = self.account(username, is_active=False, **defaults)
        self.role(user, self.faculty, tenant=user.default_tenant, campus=user.default_campus,
                  department=user.default_department)
        invitation = FacultyInvitation.objects.create(user=user, created_by_user=self.operator)
        return user, invitation

    def invitation_routes(self, user, invitation):
        return (
            self.user_url("faculty_user_invitation_send", user),
            reverse("admin_portal:faculty_invitation_resend", args=[invitation.pk]),
        )

    def test_both_invitation_routes_enforce_exact_scope_and_direct_deny(self):
        UserRole.objects.filter(user=self.operator).update(department=self.dept)
        sibling = self.invitation_target("ua-sibling-invite", default_department=self.sibling)
        other_campus = self.invitation_target("ua-cubao-invite", default_campus=self.cubao)
        foreign = self.invitation_target("ua-external-invite", default_tenant=self.other_tenant, default_campus=self.external)
        protected = self.invitation_target("ua-protected-invite", default_department=self.dept, is_superuser=True)
        for user, invitation in (sibling, other_campus, foreign, protected):
            for url in self.invitation_routes(user, invitation):
                self.assertIn(self.client.post(url).status_code, (403, 404))
            invitation.refresh_from_db()
            self.assertEqual(invitation.attempt_count, 0)
        for i in range(2):
            user, invitation = self.invitation_target(f"ua-department-invite-{i}", default_department=self.dept)
            response = self.client.post(self.invitation_routes(user, invitation)[i])
            self.assertEqual(response.status_code, 302)
            invitation.refresh_from_db()
            self.assertEqual(invitation.status, FacultyInvitation.Status.SENT)
        user, invitation = self.invitation_target("ua-direct-deny-invite", default_department=self.dept)
        UserPermission.objects.create(user=self.operator, permission=self.perms["faculty_users.resend_invitation"],
                                      tenant=self.tenant, campus=self.fairview, grant_type="DENY")
        for url in self.invitation_routes(user, invitation):
            self.assertIn(self.client.post(url).status_code, (403, 404))
        self.assertEqual(len(mail.outbox), 2)
        self.assertEqual(AuditLog.objects.filter(action="FACULTY_INVITATION_SENT").count(), 2)

    def test_promotion_before_dispatch_leaves_invitation_untouched(self):
        user, invitation = self.invitation_target("ua-promotion-before-send")
        prepare = FacultyInvitationService._prepare_message

        def promote_while_rendering(**kwargs):
            self.role(user, self.protected_role)
            return prepare(**kwargs)

        with patch.object(FacultyInvitationService, "_prepare_message", side_effect=promote_while_rendering):
            response = self.client.post(self.invitation_routes(user, invitation)[1])
        self.assertEqual(response.status_code, 403)
        invitation.refresh_from_db()
        self.assertEqual(invitation.version, 0)
        self.assertEqual(invitation.attempt_count, 0)
        self.assertEqual(len(mail.outbox), 0)
        self.assertFalse(AuditLog.objects.filter(entity_type="FacultyInvitation").exists())

    def test_promotion_during_transport_prevents_redeemable_link_and_success_audit(self):
        user, invitation = self.invitation_target("ua-promoted-during-send")

        def promote_while_sending(**kwargs):
            self.role(user, self.protected_role)
            return 1

        with patch("apps.accounts.faculty_provisioning.EmailMultiAlternatives.send", side_effect=promote_while_sending) as send:
            response = self.client.post(self.invitation_routes(user, invitation)[0])
        send.assert_called_once()
        self.assertEqual(response.status_code, 403)
        invitation.refresh_from_db()
        self.assertEqual(invitation.version, 1)
        self.assertEqual(invitation.status, FacultyInvitation.Status.NOT_REQUESTED)
        self.assertIsNone(FacultyInvitationService.resolve_valid(
            public_id=invitation.public_id, token=FacultyInvitationService._token(invitation),
        ))
        self.assertFalse(AuditLog.objects.filter(entity_type="FacultyInvitation").exists())

    def test_account_update_and_password_audits_use_target_scope_and_redact_credentials(self):
        self.role(self.operator, self.operator_role, campus=self.cubao)
        target = self.account("ua-audit-other-campus", default_campus=self.cubao)
        update = {"first_name": "Before move", "email": target.email, "default_tenant": self.tenant.pk,
                  "default_campus": self.cubao.pk, "is_active": "on"}
        self.assertEqual(self.client.post(self.user_url("user_update", target), update).status_code, 302)
        event = AuditLog.objects.get(action="UPDATE", entity_type="User", entity_id=target.pk)
        self.assertEqual((event.actor_user_id, event.tenant_id, event.campus_id),
                         (self.operator.pk, self.tenant.pk, self.cubao.pk))
        self.assertNotIn("password", event.after_json)
        password = "New#ScopedCredential75"
        password_data = {"new_password1": password, "new_password2": password, "credential_action": "save_and_email"}
        with patch("apps.admin_portal.views._send_user_password_change_credentials_email",
                   side_effect=RuntimeError(password)):
            self.assertEqual(self.client.post(self.user_url("user_change_password", target), password_data).status_code, 302)
        for action in ("CHANGE_PASSWORD", "SEND_PASSWORD_CHANGE_EMAIL_FAILED"):
            audit = AuditLog.objects.get(action=action, entity_id=target.pk)
            self.assertEqual(audit.campus_id, self.cubao.pk)
            self.assertNotIn(password, str(audit.metadata_json))
        self.assertEqual(self.client.post(self.user_url("user_update", target), {
            **update, "default_campus": self.fairview.pk,
        }).status_code, 302)
        event = AuditLog.objects.filter(action="UPDATE", entity_type="User", entity_id=target.pk).latest("pk")
        self.assertEqual(event.campus_id, self.fairview.pk)
        self.assertEqual(event.before_json["effective_scope"]["campus_id"], self.cubao.pk)
        self.assertEqual(event.after_json["effective_scope"]["campus_id"], self.fairview.pk)

    def test_audit_distinguishes_omitted_scope_from_explicit_null(self):
        request = RequestFactory().get(reverse("admin_portal:user_list"))
        request.scope = {"tenant_id": self.tenant.pk, "campus_id": self.fairview.pk}
        event = {"action": "VIEW", "portal": "ADMIN", "entity_type": "ScopeTest", "request": request}
        inherited = AuditService.log_event(**event)
        mixed = AuditService.log_event(**event, campus=None)
        self.assertEqual((inherited.tenant_id, inherited.campus_id), (self.tenant.pk, self.fairview.pk))
        self.assertEqual((mixed.tenant_id, mixed.campus_id), (self.tenant.pk, None))
        self.client.force_login(self.root)
        global_user = self.account("ua-global-audit", default_tenant=None, default_campus=None)
        self.assertEqual(self.client.post(self.user_url("user_change_password", global_user), {
            "new_password1": "Global#ScopedPass65", "new_password2": "Global#ScopedPass65",
        }).status_code, 302)
        changed = AuditLog.objects.get(action="CHANGE_PASSWORD", entity_id=global_user.pk)
        self.assertEqual((changed.tenant_id, changed.campus_id), (None, None))

    def update_role(self, role, *, active, native=False, **fields):
        route = "admin:rbac_role_change" if native else "admin_portal:role_update"
        payload = {"code": role.code, "name": role.name, **fields}
        if active:
            payload["is_active"] = "on"
        return self.client.post(reverse(route, args=[role.pk]), payload)

    def test_shared_role_state_rejects_protected_accounts_even_with_local_assignments(self):
        self.role(self.root, self.local_role)
        protected = self.account("ua-protected-role-target")
        self.role(protected, self.protected_role)
        self.role(protected, self.remote_role)
        for role in (self.local_role, self.remote_role):
            response = self.update_role(role, active=False)
            self.assertContains(response, "protected administrator account", status_code=403)
            role.refresh_from_db()
            self.assertTrue(role.is_active)
        self.assertEqual(UserRole.objects.filter(role__in=[self.local_role, self.remote_role], is_active=True).count(), 2)
        self.assertFalse(AuditLog.objects.filter(action="UPDATE", entity_type="Role").exists())

    def test_shared_role_state_checks_assignment_and_account_scope_with_direct_deny(self):
        elsewhere = self.account("ua-state-elsewhere", default_campus=self.cubao)
        self.role(elsewhere, self.local_role, campus=self.cubao)
        self.role(elsewhere, self.remote_role)
        self.assertContains(self.update_role(self.local_role, active=False), "assignment outside", status_code=403)
        self.assertContains(self.update_role(self.remote_role, active=False), "account outside", status_code=403)
        self.role(self.operator, self.operator_role, campus=self.cubao)
        deny = UserPermission.objects.create(
            user=self.operator, permission=self.perms["roles.update"], tenant=self.tenant, campus=self.cubao,
            grant_type=UserPermission.GrantType.DENY,
        )
        self.assertEqual(self.update_role(self.local_role, active=False).status_code, 403)
        deny.delete()
        self.client.force_login(self.operator)
        self.assertEqual(self.update_role(self.local_role, active=False).status_code, 302)
        self.assertEqual(self.update_role(self.local_role, active=True).status_code, 302)
        entries = list(AuditLog.objects.filter(entity_type="Role", entity_id=self.local_role.pk).order_by("pk"))
        self.assertEqual([(a.before_json["is_active"], a.after_json["is_active"]) for a in entries],
                         [(True, False), (False, True)])
        self.assertTrue(self.local_role.user_roles.get().is_active)

    def test_role_reactivation_requires_critical_delegation_and_typed_confirmation(self):
        assignment = self.role(self.target, self.disabled_role)
        RolePermission.objects.create(role=self.disabled_role, permission=self.perms["users.update"])
        confirmed = {"change_reason": "Approved return to duty", "confirmation_phrase": "CHANGE PERMISSIONS"}
        self.assertContains(self.update_role(self.disabled_role, active=True, **confirmed),
                            "cannot delegate", status_code=403)

        UserRole.objects.filter(user=self.operator).update(tenant=None, campus=None)
        missing = self.update_role(self.disabled_role, active=True)
        self.assertContains(missing, "Enter the reason for changing critical role access.")
        self.assertContains(missing, "Type CHANGE PERMISSIONS to confirm")
        deny = UserPermission.objects.create(
            user=self.operator, permission=self.perms["users.update"], tenant=self.tenant, campus=self.cubao,
            grant_type=UserPermission.GrantType.DENY,
        )
        self.assertEqual(self.update_role(self.disabled_role, active=True, **confirmed).status_code, 403)
        self.assertFalse(AuditLog.objects.filter(entity_type="Role", entity_id=self.disabled_role.pk).exists())
        deny.delete()
        self.assertEqual(self.update_role(self.disabled_role, active=True, **confirmed).status_code, 302)
        entry = AuditLog.objects.get(action="UPDATE", entity_type="Role", entity_id=self.disabled_role.pk)
        self.assertTrue(entry.metadata_json["critical_action"])
        self.assertEqual(entry.metadata_json["reason"], confirmed["change_reason"])
        self.assertIn("users.update", entry.metadata_json["added_permission_codes"])
        assignment.refresh_from_db()
        self.assertTrue(assignment.is_active)

    def test_role_rename_and_effective_permission_edits_respect_affected_accounts(self):
        outside = self.account("ua-role-foreign", default_tenant=self.other_tenant, default_campus=self.external)
        self.role(outside, self.local_role, tenant=self.other_tenant, campus=self.external)
        self.assertEqual(self.update_role(self.local_role, active=True, name="Display text only").status_code, 302)
        self.assertEqual(self.update_role(self.local_role, active=True, code="CHANGED_CODE").status_code, 403)
        self.assertEqual(self.client.post(reverse("admin_portal:role_permissions", args=[self.local_role.pk]), {
            "permissions": [self.perms["users.read"].pk],
        }).status_code, 403)
        self.local_role.refresh_from_db()
        self.assertEqual(self.local_role.code, "UA_LOCAL")
        self.assertFalse(self.local_role.role_permissions.exists())

    def test_django_admin_role_reactivation_uses_the_same_critical_gate(self):
        self.role(self.target, self.disabled_role)
        RolePermission.objects.create(role=self.disabled_role, permission=self.perms["users.update"])
        self.client.force_login(self.root)
        self.assertEqual(self.update_role(self.disabled_role, active=True, native=True).status_code, 403)
        deny = UserPermission.objects.create(
            user=self.root, permission=self.perms["roles.update"], tenant=self.tenant, campus=self.fairview,
            grant_type=UserPermission.GrantType.DENY,
        )
        confirmed = {"change_reason": "Approved native administration", "confirmation_phrase": "CHANGE PERMISSIONS"}
        self.assertEqual(self.update_role(self.disabled_role, active=True, native=True, **confirmed).status_code, 403)
        deny.delete()
        self.assertEqual(self.update_role(self.disabled_role, active=True, native=True, **confirmed).status_code, 302)
        self.disabled_role.refresh_from_db()
        self.assertTrue(self.disabled_role.is_active)
        event = AuditLog.objects.get(entity_type="Role", entity_id=self.disabled_role.pk)
        self.assertTrue(event.metadata_json["critical_action"])

    def test_native_role_binding_and_catalog_edits_cannot_restore_critical_access_without_review(self):
        self.client.force_login(self.root)
        self.role(self.target, self.local_role)
        self.assertEqual(self.client.post(reverse("admin:rbac_rolepermission_add"), {
            "role": self.local_role.pk, "permission": self.perms["users.update"].pk,
        }).status_code, 403)
        self.assertFalse(self.local_role.role_permissions.exists())
        permission = self.perms["users.update"]
        permission.is_active = False
        permission.save(update_fields=["is_active"])
        RolePermission.objects.create(role=self.local_role, permission=permission)
        self.assertEqual(self.client.post(reverse("admin:rbac_permission_change", args=[permission.pk]), {
            "code": permission.code, "module": permission.module, "action": permission.action, "is_active": "on",
        }).status_code, 403)
        permission.refresh_from_db()
        self.assertFalse(permission.is_active)

    def test_drawer_campus_deny_hides_legacy_history_but_keeps_authorized_cross_campus_history(self):
        legacy = self.account("ua-legacy-cubao-history")
        local = self.account("ua-local-visible-history")
        effective = self.account("ua-remote-effective")
        self.role(legacy, self.disabled_role, tenant=None, campus=self.cubao, is_active=False)
        self.role(local, self.local_role, is_active=False)
        self.role(effective, self.remote_role, campus=self.cubao)
        self.assertContains(self.drawer(roles_q=legacy.username), "Disabled role definitions")
        UserPermission.objects.create(
            user=self.operator, permission=self.perms["users.read"], tenant=self.tenant, campus=self.cubao,
            grant_type=UserPermission.GrantType.DENY,
        )
        visible = self.drawer()
        by_id = {row.pk: row for row in visible.context["roles_page"]}
        self.assertFalse(by_id[legacy.pk].has_role_history)
        self.assertFalse(by_id[legacy.pk].has_disabled_role)
        self.assertFalse(by_id[legacy.pk].has_inactive_role)
        self.assertTrue(by_id[local.pk].has_inactive_role)
        self.assertNotIn(effective.pk, by_id)
        self.assertNotContains(visible, "Disabled role definitions")
        self.assertContains(visible, "No visible assignment history")

    def test_drawer_tenant_deny_hides_history_despite_a_tenant_grant(self):
        target = self.account("ua-history-abroad")
        self.role(target, self.disabled_role, tenant=self.other_tenant, campus=self.external)
        self.role(self.operator, self.operator_role, tenant=self.other_tenant, campus=self.external)
        self.assertContains(self.drawer(roles_q=target.username), "Disabled role definitions")
        UserPermission.objects.create(
            user=self.operator, permission=self.perms["users.read"], tenant=self.other_tenant, grant_type="DENY",
        )
        response = self.drawer(roles_q=target.username)
        self.assertFalse(response.context["roles_page"][0].has_role_history)
        self.assertNotContains(response, "Disabled role definitions")

    def test_campus_only_privacy_and_username_lockout_audits_are_visible_only_in_target_scope(self):
        target = self.account("ua-legacy-audit-target", default_tenant=None, default_campus=self.cubao)
        self.role(self.operator, self.operator_role, campus=self.cubao)
        self.assertEqual(self.client.post(self.user_url("user_privacy_consent_reset", target), {
            "confirmation_phrase": "RESET PRIVACY CONSENT",
        }).status_code, 302)
        state = PortalLoginLockoutState.objects.create(
            username=target.username.upper(), portal_code="ADMIN", failed_attempt_count=4,
        )
        url = reverse("admin_portal:login_lockout_unlock", args=[state.pk])
        self.assertEqual(self.client.post(url).status_code, 302)
        state.refresh_from_db()
        self.assertEqual(state.failed_attempt_count, 0)
        self.assertIsNone(state.user_id)
        reset = AuditLog.objects.get(action="PRIVACY_CONSENT_RESET", entity_id=target.pk)
        unlocked = AuditLog.objects.get(action="LOGIN_LOCKOUT_UNLOCK", entity_id=state.pk)
        self.assertEqual(unlocked.metadata_json["target_user_id"], target.pk)
        for event in (reset, unlocked):
            self.assertEqual((event.tenant_id, event.campus_id), (self.tenant.pk, self.cubao.pk))
            self.assertEqual(event.actor_user_id, self.operator.pk)
            self.assertEqual(self.client.get(reverse("admin_portal:audit_log_detail", args=[event.pk])).status_code, 200)

        for tenant, campus, label in ((self.tenant, self.fairview, "fairview"), (self.other_tenant, self.external, "outside")):
            viewer = self.account(f"ua-audit-{label}", default_tenant=tenant, default_campus=campus)
            self.role(viewer, self.operator_role, tenant=tenant, campus=campus)
            self.client.force_login(viewer)
            for event in (reset, unlocked):
                self.assertEqual(self.client.get(reverse("admin_portal:audit_log_detail", args=[event.pk])).status_code, 404)

    def test_lockout_attribution_fails_closed_when_ambiguous_or_inconsistent_and_preserves_unscoped(self):
        self.client.force_login(self.root)
        inconsistent = self.account("ua-inconsistent", default_tenant=self.other_tenant, default_campus=self.fairview)
        state = PortalLoginLockoutState.objects.create(username=inconsistent.username, portal_code="ADMIN", failed_attempt_count=4)
        self.assertEqual(self.client.post(reverse("admin_portal:login_lockout_unlock", args=[state.pk])).status_code, 403)
        self.assertEqual(self.client.post(self.user_url("user_privacy_consent_reset", inconsistent), {
            "confirmation_phrase": "RESET PRIVACY CONSENT",
        }).status_code, 403)
        state.refresh_from_db()
        self.assertEqual(state.failed_attempt_count, 4)
        self.assertFalse(AuditLog.objects.filter(action__in=["LOGIN_LOCKOUT_UNLOCK", "PRIVACY_CONSENT_RESET"]).exists())

        if connection.vendor == "sqlite":
            self.account("ua-ambiguous")
            legacy = self.account("ua-mixed-case-legacy")
            # Current account creation normalizes usernames. Simulate a
            # historical mixed-case account stored on case-sensitive SQLite.
            User.objects.filter(pk=legacy.pk).update(username="UA-AMBIGUOUS")
            ambiguous = PortalLoginLockoutState.objects.create(username="ua-ambiguous", portal_code="ADMIN", failed_attempt_count=3)
            self.assertEqual(self.client.post(reverse("admin_portal:login_lockout_unlock", args=[ambiguous.pk])).status_code, 403)
            ambiguous.refresh_from_db()
            self.assertEqual(ambiguous.failed_attempt_count, 3)

        unknown = PortalLoginLockoutState.objects.create(username="ua-unknown", portal_code="ADMIN", failed_attempt_count=2)
        self.assertEqual(self.client.post(reverse("admin_portal:login_lockout_unlock", args=[unknown.pk])).status_code, 302)
        event = AuditLog.objects.get(action="LOGIN_LOCKOUT_UNLOCK", entity_id=unknown.pk)
        self.assertEqual((event.tenant_id, event.campus_id, event.metadata_json["target_user_id"]), (None, None, None))

    def test_deactivation_audits_resolve_legacy_campus_tenant(self):
        target = self.account("ua-legacy-schedule", default_tenant=None)
        due_at = timezone.now() + timedelta(hours=1)
        schedule = UserDeactivationService.schedule(actor=self.operator, user=target, scheduled_for=due_at)
        UserDeactivationService.cancel(actor=self.operator, schedule=schedule)
        UserDeactivationService.schedule(actor=self.operator, user=target, scheduled_for=due_at)
        self.assertEqual(UserDeactivationService.apply_due(at=due_at)["count"], 1)
        events = list(AuditLog.objects.filter(action__in=["SCHEDULE_DEACTIVATION", "CANCEL_DEACTIVATION", "APPLY_DEACTIVATION"]))
        self.assertEqual(len(events), 4)
        self.assertTrue(all((event.tenant_id, event.campus_id) == (self.tenant.pk, self.fairview.pk) for event in events))

    def test_role_only_account_audits_use_effective_scope_without_changing_defaults(self):
        target = self.account("ua-role-only-audit", default_tenant=None, default_campus=None)
        # Active campus-only assignments resolve through the campus tenant.
        self.role(target, self.local_role, tenant=None)
        self.role(target, self.remote_role, tenant=self.other_tenant, campus=self.external, is_active=False)
        self.role(target, self.disabled_role, tenant=self.other_tenant, campus=self.external)
        self.assertEqual(self.client.post(self.user_url("user_privacy_consent_reset", target), {
            "confirmation_phrase": "RESET PRIVACY CONSENT",
        }).status_code, 302)
        target.refresh_from_db()
        self.assertEqual((target.default_tenant_id, target.default_campus_id), (None, None))
        self.assertIsNone(target.privacy_consent_at)

        state = PortalLoginLockoutState.objects.create(
            username=target.username, portal_code="ADMIN", failed_attempt_count=4,
        )
        self.assertEqual(self.client.post(reverse("admin_portal:login_lockout_unlock", args=[state.pk])).status_code, 302)
        self.assertEqual(self.client.post(self.user_url("user_change_password", target), {
            "new_password1": "Scoped#Replacement91", "new_password2": "Scoped#Replacement91",
        }).status_code, 302)
        self.assertEqual(self.client.post(self.user_url("user_update", target), {
            "first_name": "Role only", "email": target.email, "is_active": "on",
        }).status_code, 302)
        due_at = timezone.now() + timedelta(hours=1)
        schedule = UserDeactivationService.schedule(actor=self.operator, user=target, scheduled_for=due_at)
        UserDeactivationService.cancel(actor=self.operator, schedule=schedule)
        UserDeactivationService.schedule(actor=self.operator, user=target, scheduled_for=due_at)
        self.assertEqual(UserDeactivationService.apply_due(at=due_at)["count"], 1)
        LoginAccessService.set_manual(
            actor=self.root, target_id=target.pk, disabled=True, expected_version=target.login_access_version,
            tenant_id=self.tenant.pk, campus_id=self.cubao.pk,
        )

        actions = ["PRIVACY_CONSENT_RESET", "LOGIN_LOCKOUT_UNLOCK", "CHANGE_PASSWORD", "UPDATE", "DISABLE_LOGIN",
                   "SCHEDULE_DEACTIVATION", "CANCEL_DEACTIVATION", "APPLY_DEACTIVATION"]
        events = list(AuditLog.objects.filter(action__in=actions))
        self.assertEqual({event.action for event in events}, set(actions))
        for event in events:
            self.assertEqual((event.tenant_id, event.campus_id), (self.tenant.pk, self.fairview.pk))
            self.assertNotIn("global_account_audit_only", event.metadata_json)
            self.assertEqual(self.client.get(reverse("admin_portal:audit_log_detail", args=[event.pk])).status_code, 200)

        outside = self.account(
            "ua-audit-foreign-viewer", default_tenant=self.other_tenant, default_campus=self.external,
            is_staff=True,
        )
        outside.user_permissions.add(DjangoPermission.objects.get(
            content_type__app_label="auditlog", codename="view_auditlog",
        ))
        self.role(outside, self.operator_role, tenant=self.other_tenant, campus=self.external)
        self.client.force_login(outside)
        response = self.client.get(reverse("admin_portal:audit_log_list"))
        self.assertFalse({event.pk for event in events} & {entry.pk for entry in response.context["page_obj"]})
        native_list = self.client.get(reverse("admin:auditlog_auditlog_changelist"))
        for event in events:
            with self.subTest(action=event.action):
                self.assertEqual(self.client.get(reverse("admin_portal:audit_log_detail", args=[event.pk])).status_code, 404)
                native_url = reverse("admin:auditlog_auditlog_change", args=[event.pk])
                self.assertEqual(self.client.get(native_url).status_code, 404)
                self.assertNotContains(native_list, native_url)

    def test_role_only_tenant_attribution_and_genuine_global_events_are_distinct(self):
        tenant_only = self.account("ua-audit-role-tenant", default_tenant=None, default_campus=None)
        self.role(tenant_only, self.local_role, campus=None)
        global_account = self.account("ua-audit-unscoped", default_tenant=None, default_campus=None)
        self.client.force_login(self.root)
        for target in (tenant_only, global_account):
            self.assertEqual(self.client.post(self.user_url("user_privacy_consent_reset", target), {
                "confirmation_phrase": "RESET PRIVACY CONSENT",
            }).status_code, 302)
        scoped = AuditLog.objects.get(action="PRIVACY_CONSENT_RESET", entity_id=tenant_only.pk)
        unscoped = AuditLog.objects.get(action="PRIVACY_CONSENT_RESET", entity_id=global_account.pk)
        self.assertEqual((scoped.tenant_id, scoped.campus_id), (self.tenant.pk, None))
        self.assertEqual((unscoped.tenant_id, unscoped.campus_id), (None, None))
        self.assertNotIn("global_account_audit_only", unscoped.metadata_json)
        outside = self.account("ua-unscoped-audit-viewer", default_tenant=self.other_tenant, default_campus=self.external)
        self.role(outside, self.operator_role, tenant=self.other_tenant, campus=self.external)
        self.client.force_login(outside)
        self.assertEqual(self.client.get(reverse("admin_portal:audit_log_detail", args=[scoped.pk])).status_code, 404)
        self.assertEqual(self.client.get(reverse("admin_portal:audit_log_detail", args=[unscoped.pk])).status_code, 200)

    def test_ambiguous_account_audit_is_restricted_to_global_audit_authority(self):
        target = self.account("ua-audit-multiple-tenants", default_tenant=None, default_campus=None)
        self.role(target, self.local_role)
        self.role(target, self.remote_role, tenant=self.other_tenant, campus=self.external)
        self.assertEqual(self.client.post(self.user_url("user_privacy_consent_reset", target), {
            "confirmation_phrase": "RESET PRIVACY CONSENT",
        }).status_code, 302)
        event = AuditLog.objects.get(action="PRIVACY_CONSENT_RESET", entity_id=target.pk)
        self.assertEqual((event.tenant_id, event.campus_id), (None, None))
        self.assertIs(event.metadata_json["global_account_audit_only"], True)
        detail_url = reverse("admin_portal:audit_log_detail", args=[event.pk])
        list_url = reverse("admin_portal:audit_log_list")
        native_url = reverse("admin:auditlog_auditlog_change", args=[event.pk])

        outside = self.account("ua-ambiguous-audit-viewer", default_tenant=self.other_tenant, default_campus=self.external,
                               is_staff=True)
        self.role(outside, self.operator_role, tenant=self.other_tenant, campus=self.external)
        outside.user_permissions.add(DjangoPermission.objects.get(
            content_type__app_label="auditlog", codename="view_auditlog",
        ))
        for viewer in (self.operator, outside):
            self.client.force_login(viewer)
            self.assertEqual(self.client.get(detail_url).status_code, 404)
            listing = self.client.get(list_url, {"action": event.action})
            self.assertEqual(listing.context["page_obj"].paginator.count, 0)
        native_listing = self.client.get(reverse("admin:auditlog_auditlog_changelist"))
        self.assertNotContains(native_listing, native_url)

        self.client.force_login(self.root)
        self.assertEqual(self.client.get(detail_url).status_code, 200)
        self.assertEqual(self.client.get(native_url).status_code, 200)

        self.role(outside, self.operator_role, tenant=None, campus=None)
        self.client.force_login(outside)
        self.assertEqual(self.client.get(detail_url).status_code, 200)
        self.assertEqual(self.client.get(native_url).status_code, 200)
        UserPermission.objects.create(
            user=outside, permission=self.perms["audit_logs.read"], tenant=self.tenant, campus=self.fairview,
            grant_type=UserPermission.GrantType.DENY,
        )
        self.assertEqual(self.client.get(detail_url).status_code, 404)
        native_listing = self.client.get(reverse("admin:auditlog_auditlog_changelist"))
        self.assertNotContains(native_listing, native_url)

    def test_explicit_default_audit_scope_wins_over_other_effective_roles(self):
        target = self.account("ua-audit-explicit-default")
        self.role(target, self.remote_role, tenant=self.other_tenant, campus=self.external)
        self.assertEqual(self.client.post(self.user_url("user_privacy_consent_reset", target), {
            "confirmation_phrase": "RESET PRIVACY CONSENT",
        }).status_code, 302)
        event = AuditLog.objects.get(action="PRIVACY_CONSENT_RESET", entity_id=target.pk)
        self.assertEqual((event.tenant_id, event.campus_id), (self.tenant.pk, self.fairview.pk))
        self.assertNotIn("global_account_audit_only", event.metadata_json)

    def test_edit_with_ambiguous_before_scope_remains_globally_restricted(self):
        target = self.account("ua-audit-move-ambiguous", default_tenant=None, default_campus=None)
        self.role(target, self.local_role)
        self.role(target, self.remote_role, tenant=self.other_tenant, campus=self.external)
        self.assertEqual(self.client.post(self.user_url("user_update", target), {
            "email": target.email, "default_tenant": self.tenant.pk, "default_campus": self.fairview.pk,
            "is_active": "on",
        }).status_code, 302)
        event = AuditLog.objects.get(action="UPDATE", entity_id=target.pk)
        self.assertEqual((event.tenant_id, event.campus_id), (None, None))
        self.assertIs(event.metadata_json["global_account_audit_only"], True)
        self.assertEqual(event.after_json["effective_scope"]["tenant_id"], self.tenant.pk)
        self.assertEqual(self.client.get(reverse("admin_portal:audit_log_detail", args=[event.pk])).status_code, 404)

    def test_cross_campus_discovery_and_role_mutation_do_not_grant_account_ownership(self):
        from apps.accounts.user_administration import SEARCH_ACROSS_CAMPUSES

        permission = Permission.objects.get(code=SEARCH_ACROSS_CAMPUSES)
        RolePermission.objects.create(role=self.operator_role, permission=permission)
        UserRole.objects.filter(user=self.operator).update(campus=self.cubao)
        self.operator.default_campus = self.cubao
        self.operator.save(update_fields=["default_campus"])
        fairview_role = self.role(self.target, self.local_role, department=self.dept)
        outside = self.account("ua-other-picasso", default_tenant=self.other_tenant, default_campus=self.external)
        list_url = reverse("admin_portal:user_list")
        self.assertContains(self.client.get(list_url, {"q": self.target.username}), f"<td>{self.target.username}</td>")
        self.assertNotContains(self.client.get(list_url, {"q": outside.username}), f"<td>{outside.username}</td>")
        self.assertEqual(self.client.get(self.user_url("user_roles", outside)).status_code, 404)
        role_url = self.user_url("user_roles")
        self.assertContains(self.client.get(role_url), self.local_role.code)
        self.assertEqual(self.client.post(role_url, {
            "role": self.remote_role.pk, "tenant": self.tenant.pk, "campus": self.cubao.pk,
        }).status_code, 302)
        cubao_role = self.target.user_roles.get(campus=self.cubao)
        self.assertContains(self.client.get(role_url), self.remote_role.code)
        for route in ("user_update", "user_change_password"):
            self.assertNotContains(self.client.get(list_url), self.user_url(route))
            self.assertEqual(self.client.get(self.user_url(route)).status_code, 404)
            self.assertEqual(self.client.post(self.user_url(route), {"email": "forged@ncba.edu.ph"}).status_code, 404)
        self.assertEqual(self.client.post(self.user_url("user_login_control"), {
            "operation": "disable", "version": 0, "confirmed": "yes",
        }).status_code, 403)
        self.assertEqual(self.role_action(fairview_role, "deactivate").status_code, 403)
        self.assertEqual(self.role_action(cubao_role, "deactivate").status_code, 302)
        RolePermission.objects.filter(role=self.operator_role, permission=self.perms["user_roles.deactivate"]).delete()
        self.assertEqual(self.role_action(cubao_role, "activate").status_code, 302)
        self.assertEqual(self.role_action(cubao_role, "deactivate").status_code, 403)
        UserPermission.objects.create(
            user=self.operator, permission=permission, tenant=self.tenant, campus=self.fairview,
            grant_type=UserPermission.GrantType.DENY,
        )
        self.assertNotContains(self.client.get(list_url), self.target.username)
        self.assertEqual(self.client.get(role_url).status_code, 404)

    def test_explicit_cross_campus_management_still_requires_the_action_permission(self):
        from apps.accounts.user_administration import MANAGE_ACROSS_CAMPUSES

        target = self.account("ua-remote-owner", default_campus=self.cubao)
        self.role(target, self.remote_role, campus=self.cubao)
        manager = Role.objects.create(code="UA_CROSS_MANAGER", name="Scoped management")
        RolePermission.objects.create(role=manager, permission=Permission.objects.get(code=MANAGE_ACROSS_CAMPUSES))
        self.role(self.operator, manager, campus=self.cubao)
        password_url = self.user_url("user_change_password", target)
        self.assertEqual(self.client.get(password_url).status_code, 200)
        self.assertEqual(self.client.post(self.user_url("user_login_control", target), {
            "operation": "disable", "version": 0, "confirmed": "yes",
        }).status_code, 302)
        target.refresh_from_db()
        self.assertTrue(target.login_disabled)
        UserPermission.objects.create(
            user=self.operator, permission=self.perms["users.password.update"], tenant=self.tenant,
            campus=self.cubao, grant_type=UserPermission.GrantType.DENY,
        )
        self.assertEqual(self.client.get(password_url).status_code, 404)
        RolePermission.objects.filter(role=self.operator_role, permission=self.perms["users.update"]).delete()
        self.assertEqual(self.client.get(self.user_url("user_update", target)).status_code, 403)

    def test_superuser_replaces_defaults_and_deactivates_in_one_audited_operation(self):
        local = self.role(self.target, self.local_role, department=self.dept)
        replacement = self.role(self.target, self.remote_role, campus=self.cubao)
        url = self.user_url("user_roles")
        payload = {"action": "deactivate", "assignment_id": local.pk, "replacement_default": replacement.pk}
        self.client.force_login(self.root)
        self.assertContains(self.client.get(url), "Replacement default scope")
        self.assertEqual(self.client.post(url, payload).status_code, 302)
        local.refresh_from_db()
        self.assertTrue(local.is_active)
        self.assertEqual(self.client.post(url, {**payload, "confirm_default": "yes"}).status_code, 302)
        self.target.refresh_from_db()
        local.refresh_from_db()
        self.assertFalse(local.is_active)
        self.assertEqual(self.target.default_campus, self.cubao)
        self.assertIsNone(self.target.default_department)
        self.assertTrue(AuditLog.objects.filter(entity_type="UserRole", entity_id=local.pk, campus=self.fairview).exists())
        event = AuditLog.objects.get(entity_type="User", entity_id=self.target.pk, action="UPDATE")
        self.assertEqual(event.before_json["effective_scope"]["campus_id"], self.fairview.pk)
        self.assertEqual(event.after_json["effective_scope"]["campus_id"], self.cubao.pk)


    def test_login_control_denies_sibling_department_and_preserves_account_and_sessions(self):
        UserRole.objects.filter(user=self.operator, role=self.operator_role).update(department=self.dept)
        self.role(self.target, self.local_role, department=self.dept)
        self.role(self.target, self.remote_role, department=self.sibling)
        self.assertFalse(LoginAccessService.can_manage(
            actor=self.operator, target=self.target, tenant_id=self.tenant.pk, campus_id=self.fairview.pk,
        ))

        target_client = Client()
        target_client.force_login(self.target)
        session_key = target_client.session.session_key
        ActivePortalSession.objects.get_or_create(user=self.target, session_key=session_key)
        for disabled in (False, True):
            with self.subTest(disabled=disabled):
                User.objects.filter(pk=self.target.pk).update(login_disabled=disabled)
                users_page = self.client.get(reverse("admin_portal:user_list"))
                row = next(user for user in users_page.context["active_users"] if user.pk == self.target.pk)
                self.assertFalse(row.can_control_login)
                response = self.client.post(self.user_url("user_login_control"), {
                    "operation": "enable" if disabled else "disable", "version": 0, "confirmed": "yes",
                })
                self.assertEqual(response.status_code, 403)
                self.target.refresh_from_db()
                self.assertEqual((self.target.login_disabled, self.target.login_access_version), (disabled, 0))
                self.assertTrue(Session.objects.filter(session_key=session_key).exists())
                self.assertTrue(ActivePortalSession.objects.filter(user=self.target, session_key=session_key).exists())
                self.assertFalse(AuditLog.objects.filter(
                    action__in=("ENABLE_LOGIN", "DISABLE_LOGIN"), entity_type="User", entity_id=self.target.pk,
                ).exists())


    def test_login_control_requires_campus_authority_for_broad_assignments(self):
        UserRole.objects.filter(user=self.operator, role=self.operator_role).update(department=self.dept)
        local = self.role(self.target, self.local_role, department=self.dept)
        scope = {"tenant_id": self.tenant.pk, "campus_id": self.fairview.pk}

        def can_manage():
            return LoginAccessService.can_manage(actor=self.operator, target=self.target, **scope)

        self.assertTrue(can_manage())
        broad = self.role(self.target, self.remote_role, tenant=None)
        self.assertFalse(can_manage())
        broad.is_active = False
        broad.save(update_fields=["is_active"])
        self.assertTrue(can_manage())
        local.role.is_active = False
        local.role.save(update_fields=["is_active"])
        self.assertTrue(can_manage())

    def test_login_control_campus_admin_and_superuser_can_manage_both_departments(self):
        self.role(self.target, self.local_role, department=self.dept)
        self.role(self.target, self.remote_role, department=self.sibling)
        url = self.user_url("user_login_control")
        for actor in (self.operator, self.root):
            self.client.force_login(actor)
            for disabled in (True, False):
                with self.subTest(actor=actor.username, disabled=disabled):
                    page = self.client.get(reverse("admin_portal:user_list"))
                    row = next(user for user in page.context["active_users"] if user.pk == self.target.pk)
                    self.assertTrue(row.can_control_login)
                    version = self.target.login_access_version
                    audit_action = "DISABLE_LOGIN" if disabled else "ENABLE_LOGIN"
                    self.assertEqual(self.client.post(url, {
                        "operation": "disable" if disabled else "enable", "version": version, "confirmed": "yes",
                    }).status_code, 302)
                    self.target.refresh_from_db()
                    self.assertEqual(self.target.login_disabled, disabled)
                    self.assertEqual(self.target.login_access_version, version + 1)
                    self.assertTrue(AuditLog.objects.filter(
                        action=audit_action, actor_user=actor, entity_type="User", entity_id=self.target.pk,
                    ).exists())

    def test_login_control_direct_deny_covers_affected_department_outside_selected_campus(self):
        remote_department = Department.objects.create(
            tenant=self.tenant, campus=self.cubao, code="UA-REM", name="Remote department",
        )
        self.role(self.target, self.local_role, department=self.dept)
        self.role(self.target, self.remote_role, campus=self.cubao, department=remote_department)
        self.role(self.operator, self.operator_role, campus=self.cubao)
        scope = {"tenant_id": self.tenant.pk, "campus_id": self.fairview.pk}
        self.assertTrue(LoginAccessService.can_manage(actor=self.operator, target=self.target, **scope))
        deny = UserPermission.objects.create(
            user=self.operator, permission=self.perms[LoginAccessService.PERMISSION], tenant=self.tenant,
            campus=self.cubao, grant_type=UserPermission.GrantType.DENY,
        )
        self.assertFalse(LoginAccessService.can_manage(actor=self.operator, target=self.target, **scope))
        self.assertEqual(self.client.post(self.user_url("user_login_control"), {
            "operation": "disable", "version": 0, "confirmed": "yes",
        }).status_code, 403)
        self.target.refresh_from_db()
        self.assertEqual((self.target.login_disabled, self.target.login_access_version), (False, 0))
        self.assertFalse(AuditLog.objects.filter(
            action="DISABLE_LOGIN", entity_type="User", entity_id=self.target.pk,
        ).exists())
        deny.delete()
        self.assertTrue(LoginAccessService.can_manage(actor=self.operator, target=self.target, **scope))
