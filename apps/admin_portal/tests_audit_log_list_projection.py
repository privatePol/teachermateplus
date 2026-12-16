from django.conf import settings
from django.contrib.auth.models import Permission as DjangoPermission
from django.db import connection
from django.test import TestCase
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from django.utils import timezone

from apps.accounts.models import User
from apps.admin_portal.tenant_data_export import TenantSQLiteExportService
from apps.auditlog.models import AuditLog
from apps.rbac.models import Permission, Role, RolePermission, UserPermission, UserRole
from apps.tenants.models import Campus, Tenant


class AuditLogListProjectionTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.tenant = Tenant.objects.create(code="AUDIT", name="Audit")
        cls.campus = Campus.objects.create(tenant=cls.tenant, code="MAIN", name="Main")
        cls.other_campus = Campus.objects.create(tenant=cls.tenant, code="OTHER", name="Other")
        cls.other_tenant = Tenant.objects.create(code="OUT", name="Outside")
        cls.user = User.objects.create_user(
            username="audit-reader", email="audit-reader@example.test", password="testpass123", default_tenant=cls.tenant,
            default_campus=cls.campus, must_change_password=False,
            privacy_consent_version=getattr(settings, "PRIVACY_CONSENT_VERSION", "2026-03"),
            privacy_consent_at=timezone.now(),
        )
        cls.role = Role.objects.create(code="AUDIT_READER", name="Audit reader")
        for code in ("admin_portal.access", "audit_logs.read"):
            module, action = code.split(".")
            permission, _ = Permission.objects.get_or_create(code=code, defaults={"module": module, "action": action})
            RolePermission.objects.create(role=cls.role, permission=permission)
        UserRole.objects.create(user=cls.user, role=cls.role, tenant=cls.tenant, campus=cls.campus)

    def setUp(self):
        self.client.force_login(self.user)

    def log(self, **kwargs):
        values = dict(actor_user=self.user, portal="ADMIN", action="UPDATE", entity_type="Grade",
                      entity_id="visible", tenant=self.tenant, campus=self.campus,
                      before_json={"nested": [{"password": "before-secret", "safe": "before-visible"}]},
                      after_json={"nested": [{"token": "after-secret", "safe": "after-visible"}]},
                      metadata_json={"nested": {"api_key": "meta-secret", "safe": "meta-visible"}})
        values.update(kwargs)
        return AuditLog.objects.create(**values)

    def audit_selects(self, queries):
        quote = connection.ops.quote_name
        return [q["sql"] for q in queries if q["sql"].lstrip().upper().startswith("SELECT")
                and f"FROM {quote('audit_logs')}" in q["sql"] and "COUNT(" not in q["sql"].upper()]

    def test_list_projection_render_pagination_and_scope_without_deferred_fetches(self):
        logs = [self.log(entity_id=f"item-{i:02}") for i in range(31)]
        self.log(entity_id="other-campus", campus=self.other_campus)
        self.log(entity_id="other-tenant", tenant=self.other_tenant, campus=None)
        global_log = self.log(entity_id="global-record", tenant=None, campus=None)
        with CaptureQueriesContext(connection) as queries:
            response = self.client.get(reverse("admin_portal:audit_log_list"))
        self.assertEqual(response.status_code, 200)
        page = response.context["page_obj"]
        self.assertEqual(page.paginator.per_page, 30)
        self.assertEqual(page.paginator.count, 32)
        self.assertEqual(len(page.object_list), 30)
        self.assertEqual(page.object_list[0].pk, global_log.pk)
        self.assertContains(response, "global-record")
        self.assertNotContains(response, "other-campus")
        self.assertNotContains(response, "other-tenant")
        selects = self.audit_selects(queries)
        self.assertEqual(len(selects), 1, selects)
        quote = connection.ops.quote_name
        # The database may filter on the confidentiality flag in metadata.
        # No JSON payload should appear in the SELECT projection.
        projection = selects[0].split(f" FROM {quote('audit_logs')}", 1)[0]
        for field in ("before_json", "after_json", "metadata_json"):
            self.assertNotIn(f"{quote('audit_logs')}.{quote(field)}", projection)
        self.assertEqual(page.object_list[0].get_deferred_fields(), {"before_json", "after_json", "metadata_json"})
        page2 = self.client.get(reverse("admin_portal:audit_log_list"), {"page": 2})
        self.assertEqual([row.pk for row in page2.context["page_obj"]], [logs[1].pk, logs[0].pk])

    def test_list_filters_portal_action_and_entity_actor_or_id(self):
        match = self.log(entity_id="needle-42", action="GRADE_UPDATE")
        self.log(entity_id="needle-42", action="DELETE")
        self.log(entity_id="needle-42", action="GRADE_UPDATE", portal="FACULTY")
        for q in ("needle", "Grade", "audit-reader"):
            response = self.client.get(reverse("admin_portal:audit_log_list"),
                                       {"portal": "ADMIN", "action": "grade_up", "q": q})
            self.assertEqual(response.status_code, 200)
            self.assertEqual([row.pk for row in response.context["page_obj"]], [match.pk])
            self.assertContains(response, "GRADE_UPDATE")

    def test_detail_selects_payloads_and_redacts_nested_values(self):
        log = self.log()
        with CaptureQueriesContext(connection) as queries:
            response = self.client.get(reverse("admin_portal:audit_log_detail", args=[log.pk]))
        self.assertEqual(response.status_code, 200)
        selects = self.audit_selects(queries)
        self.assertEqual(len(selects), 1, selects)
        quote = connection.ops.quote_name
        for field in ("before_json", "after_json", "metadata_json"):
            self.assertIn(f"{quote('audit_logs')}.{quote(field)}", selects[0])
        for visible in ("before-visible", "after-visible", "meta-visible", "[REDACTED]"):
            self.assertContains(response, visible)
        for secret in ("before-secret", "after-secret", "meta-secret"):
            self.assertNotContains(response, secret)
        self.assertFalse(response.context["log"].get_deferred_fields())
        out = self.log(tenant=self.other_tenant, campus=None)
        self.assertEqual(self.client.get(reverse("admin_portal:audit_log_detail", args=[out.pk])).status_code, 404)

    def test_direct_denies_override_role_grants_for_list_and_detail(self):
        log = self.log()
        for code in ("admin_portal.access", "audit_logs.read"):
            with self.subTest(code=code):
                deny = UserPermission.objects.create(user=self.user, permission=Permission.objects.get(code=code),
                                                     tenant=self.tenant, campus=self.campus, grant_type="DENY")
                self.assertEqual(self.client.get(reverse("admin_portal:audit_log_list")).status_code, 403)
                self.assertEqual(self.client.get(reverse("admin_portal:audit_log_detail", args=[log.pk])).status_code, 403)
                deny.delete()

    def enable_native_reader(self):
        self.user.is_staff = True
        self.user.save(update_fields=["is_staff"])
        self.user.user_permissions.add(DjangoPermission.objects.get(
            content_type__app_label="auditlog", codename="view_auditlog",
        ))

    def assert_interfaces_see(self, expected, denied=()):
        for namespace, list_name, detail_name in (
            ("admin_portal", "audit_log_list", "audit_log_detail"),
            ("admin", "auditlog_auditlog_changelist", "auditlog_auditlog_change"),
        ):
            with self.subTest(interface=namespace):
                response = self.client.get(reverse(f"{namespace}:{list_name}"))
                self.assertEqual(response.status_code, 200)
                rows = response.context["page_obj"] if namespace == "admin_portal" else response.context["cl"].result_list
                self.assertEqual({row.pk for row in rows}, {row.pk for row in expected})
                for row in expected:
                    self.assertEqual(self.client.get(reverse(f"{namespace}:{detail_name}", args=[row.pk])).status_code, 200)
                for row in denied:
                    self.assertEqual(self.client.get(reverse(f"{namespace}:{detail_name}", args=[row.pk])).status_code, 404)

    def test_portal_and_native_lists_and_details_share_tenant_campus_scope(self):
        self.enable_native_reader()
        own = self.log()
        legacy = self.log(tenant=None)
        tenant_only = self.log(campus=None)
        global_event = self.log(tenant=None, campus=None, metadata_json=None)
        other_campus = self.log(campus=self.other_campus)
        foreign_campus = Campus.objects.create(tenant=self.other_tenant, code="FOREIGN", name="Foreign")
        foreign = self.log(tenant=self.other_tenant, campus=foreign_campus)
        inconsistent = self.log(tenant=self.other_tenant, campus=self.campus)
        ambiguous = self.log(tenant=None, campus=None, metadata_json={"global_account_audit_only": True})
        # Broader portal access alone may not extend the audit grant.
        portal_only = Role.objects.create(code="PORTAL_ONLY", name="Portal only")
        RolePermission.objects.create(role=portal_only, permission=Permission.objects.get(code="admin_portal.access"))
        UserRole.objects.create(user=self.user, role=portal_only, tenant=self.tenant, campus=self.other_campus)
        self.assert_interfaces_see([own, legacy, tenant_only, global_event], [other_campus, foreign, inconsistent, ambiguous])

        UserRole.objects.create(user=self.user, role=self.role, tenant=self.tenant, campus=self.other_campus)
        self.assert_interfaces_see([own, legacy, tenant_only, global_event, other_campus], [foreign, inconsistent, ambiguous])
        for permission_code in ("audit_logs.read", "admin_portal.access"):
            deny = UserPermission.objects.create(
                user=self.user, tenant=self.tenant, campus=self.other_campus, grant_type="DENY",
                permission=Permission.objects.get(code=permission_code),
            )
            self.assert_interfaces_see([own, legacy, tenant_only, global_event], [other_campus, foreign, inconsistent, ambiguous])
            deny.delete()

    def test_django_model_permission_does_not_supply_tmp_audit_authority(self):
        own = self.log()
        native_list = reverse("admin:auditlog_auditlog_changelist")
        native_detail = reverse("admin:auditlog_auditlog_change", args=[own.pk])
        self.user.is_staff = True
        self.user.save(update_fields=["is_staff"])
        self.assertEqual(self.client.get(native_list).status_code, 403)
        self.enable_native_reader()
        RolePermission.objects.filter(role=self.role, permission__code="audit_logs.read").delete()
        self.assertEqual(self.client.get(reverse("admin_portal:audit_log_list")).status_code, 403)
        self.assertEqual(self.client.get(native_detail).status_code, 404)
        self.assertFalse(self.client.get(native_list).context["cl"].result_list)

        # Direct TMP permissions still allow genuinely unscoped events.
        UserRole.objects.filter(user=self.user).delete()
        for permission in Permission.objects.filter(code__in=["audit_logs.read", "admin_portal.access"]):
            UserPermission.objects.create(user=self.user, permission=permission, grant_type="ALLOW")
        unscoped = self.log(tenant=None, campus=None)
        self.assert_interfaces_see([unscoped], [own])

    def test_tenant_export_applies_audit_authority_and_direct_deny(self):
        own = self.log()
        same_tenant_other_campus = self.log(campus=self.other_campus)
        self.log(tenant=self.other_tenant, campus=None)
        self.log(tenant=None, campus=None, metadata_json={"global_account_audit_only": True})
        UserRole.objects.create(user=self.user, role=self.role, tenant=self.tenant, campus=None)
        UserPermission.objects.create(
            user=self.user, tenant=self.tenant, campus=self.other_campus, grant_type="DENY",
            permission=Permission.objects.get(code="audit_logs.read"),
        )

        def exported_ids():
            return {row.pk for row in TenantSQLiteExportService._collect_export_rows(
                tenant=self.tenant, requesting_user=self.user,
            )[AuditLog]}

        self.assertEqual(exported_ids(), {own.pk})
        UserPermission.objects.filter(user=self.user).delete()
        self.assertEqual(exported_ids(), {own.pk, same_tenant_other_campus.pk})
        RolePermission.objects.filter(role=self.role, permission__code="audit_logs.read").delete()
        self.assertFalse(exported_ids())
