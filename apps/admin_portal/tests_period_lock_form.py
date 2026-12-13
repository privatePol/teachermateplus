from datetime import UTC, date
from functools import partial
from urllib.parse import parse_qs
from unittest.mock import patch

from django.conf import settings
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from apps.academics.models import AcademicYear, Course, CourseOffering, Section, TenantTermGradingPeriod, Term
from apps.accounts.models import User
from apps.admin_portal.forms import GradingPeriodLockForm
from apps.auditlog.models import AuditLog
from apps.grading.models import CourseTemplateAssignment, GradingPeriodLock, GradingTemplate, GradingTemplatePeriod
from apps.rbac.models import Permission, Role, RolePermission, UserRole
from apps.tenants.models import Campus, Department, Program, Tenant


class GradingPeriodLockFormTests(TestCase):
    def setUp(self):
        self.tenant = Tenant.objects.create(code="NCBA", name="NCBA")
        self.campus = Campus.objects.create(tenant=self.tenant, code="NCBA-FAIRVIEW", name="Fairview")
        self.department = Department.objects.create(
            tenant=self.tenant,
            campus=self.campus,
            code="FVW_COLL_IS",
            name="Fairview Information Systems",
        )
        self.program = Program.objects.create(
            tenant=self.tenant,
            campus=self.campus,
            department=self.department,
            code="BSIT",
            name="BSIT",
        )
        self.academic_year = AcademicYear.objects.create(
            tenant=self.tenant,
            code="2025-2026",
            name="AY 2025-2026",
            start_date=date(2025, 6, 1),
            end_date=date(2026, 5, 31),
        )
        self.term = Term.objects.create(
            tenant=self.tenant,
            academic_year=self.academic_year,
            code="2ND",
            name="Second Term",
            sequence_no=2,
            start_date=date(2025, 11, 1),
            end_date=date(2026, 3, 31),
        )
        self.course = Course.objects.create(
            tenant=self.tenant,
            campus=self.campus,
            department=self.department,
            code="A132-ITAPPS",
            title="IT Application Tools",
        )
        self.section = Section.objects.create(
            tenant=self.tenant,
            campus=self.campus,
            department=self.department,
            program=self.program,
            code="BSIT-1A",
            name="BSIT 1A",
        )
        self.offering = CourseOffering.objects.create(
            tenant=self.tenant,
            campus=self.campus,
            department=self.department,
            program=self.program,
            academic_year=self.academic_year,
            term=self.term,
            course=self.course,
            section=self.section,
        )
        self.template = GradingTemplate.objects.create(
            tenant=self.tenant,
            code="GENED_V1",
            name="General Education",
            is_published=True,
            approval_status=GradingTemplate.ApprovalStatus.APPROVED,
        )
        self.period = GradingTemplatePeriod.objects.create(
            template=self.template,
            code="GENED_PRELIM",
            name="Prelim",
            sequence_no=1,
        )
        CourseTemplateAssignment.objects.create(
            course=self.course,
            grading_template=self.template,
            effective_from_term=self.term,
            is_active=True,
        )

    def test_period_lock_form_rejects_arbitrary_term_code(self):
        form = GradingPeriodLockForm(
            data={
                "tenant": self.tenant.id,
                "campus": self.campus.id,
                "academic_year": self.academic_year.id,
                "term": self.term.id,
                "period_code": "2526_2NDSEM",
                "scope_type": "CAMPUS",
                "course_offering": "",
                "deadline_at": "2026-04-24T00:00",
                "remarks": "",
                "is_active": "on",
            },
            tenant_queryset=Tenant.objects.filter(id=self.tenant.id),
            campus_queryset=Campus.objects.filter(id=self.campus.id),
            academic_year_queryset=AcademicYear.objects.filter(id=self.academic_year.id),
            term_queryset=Term.objects.filter(id=self.term.id),
            offering_queryset=CourseOffering.objects.filter(id=self.offering.id),
        )

        self.assertFalse(form.is_valid())
        self.assertIn("period_code", form.errors)

    def test_period_lock_form_accepts_template_period_code(self):
        form = GradingPeriodLockForm(
            data={
                "tenant": self.tenant.id,
                "campus": self.campus.id,
                "academic_year": self.academic_year.id,
                "term": self.term.id,
                "period_code": self.period.code,
                "scope_type": "CAMPUS",
                "course_offering": "",
                "deadline_at": "2026-04-24T00:00",
                "remarks": "",
                "is_active": "on",
            },
            tenant_queryset=Tenant.objects.filter(id=self.tenant.id),
            campus_queryset=Campus.objects.filter(id=self.campus.id),
            academic_year_queryset=AcademicYear.objects.filter(id=self.academic_year.id),
            term_queryset=Term.objects.filter(id=self.term.id),
            offering_queryset=CourseOffering.objects.filter(id=self.offering.id),
        )

        self.assertTrue(form.is_valid(), form.errors)

    def test_period_lock_form_falls_back_to_tenant_periods_when_course_assignment_lookup_is_empty(self):
        CourseTemplateAssignment.objects.all().delete()

        form = GradingPeriodLockForm(
            tenant_queryset=Tenant.objects.filter(id=self.tenant.id),
            campus_queryset=Campus.objects.filter(id=self.campus.id),
            academic_year_queryset=AcademicYear.objects.filter(id=self.academic_year.id),
            term_queryset=Term.objects.filter(id=self.term.id),
            offering_queryset=CourseOffering.objects.filter(id=self.offering.id),
        )

        choices = [value for value, _label in form.fields["period_code"].choices if value]
        self.assertIn(self.period.code, choices)

    def test_period_lock_form_renders_period_code_options_in_html(self):
        form = GradingPeriodLockForm(
            tenant_queryset=Tenant.objects.filter(id=self.tenant.id),
            campus_queryset=Campus.objects.filter(id=self.campus.id),
            academic_year_queryset=AcademicYear.objects.filter(id=self.academic_year.id),
            term_queryset=Term.objects.filter(id=self.term.id),
            offering_queryset=CourseOffering.objects.filter(id=self.offering.id),
        )

        rendered = str(form["period_code"])
        self.assertIn('value="GENED_PRELIM"', rendered)
        self.assertIn("Prelim (GENED_PRELIM)", rendered)

    def test_period_lock_form_explains_lock_scope_and_active_flags(self):
        form = GradingPeriodLockForm(
            tenant_queryset=Tenant.objects.filter(id=self.tenant.id),
            campus_queryset=Campus.objects.filter(id=self.campus.id),
            academic_year_queryset=AcademicYear.objects.filter(id=self.academic_year.id),
            term_queryset=Term.objects.filter(id=self.term.id),
            offering_queryset=CourseOffering.objects.filter(id=self.offering.id),
        )

        self.assertIn("faculty score, activity, and attendance editing is disabled", form.fields["is_locked"].help_text)
        self.assertIn("Campus to apply the same rule", form.fields["scope_type"].help_text)
        self.assertIn("ignored by faculty pages", form.fields["is_active"].help_text)

    def setup_logical_lock_list(self):
        role = Role.objects.create(code="LOCK_FILTER_ADMIN", name="Lock filter admin")
        for code in ("admin_portal.access", "grading_periods.read", "grading_periods.lock"):
            module, action = code.split(".")
            permission = Permission.objects.create(code=code, module=module, action=action)
            RolePermission.objects.create(role=role, permission=permission)
        admin = User.objects.create_user(
            username="lock-filter-admin", email="lock-filter@example.test",
            default_tenant=self.tenant, default_campus=self.campus,
            privacy_consent_version=getattr(settings, "PRIVACY_CONSENT_VERSION", "2026-03"),
            privacy_consent_at=timezone.now(),
        )
        UserRole.objects.create(user=admin, role=role, tenant=self.tenant, campus=self.campus)
        self.client.force_login(admin)
        historical_year = AcademicYear.objects.create(
            tenant=self.tenant, code="2024-2025", name="Historical",
            start_date=date(2024, 6, 1), end_date=date(2025, 5, 31),
        )
        historical = Term.objects.create(
            tenant=self.tenant, academic_year=historical_year, code=self.term.code,
            name="Historical second term", sequence_no=2,
        )
        Term.objects.create(
            tenant=self.tenant, academic_year=self.academic_year, code="1ST", name="First", sequence_no=1,
        )
        Term.objects.create(
            tenant=self.tenant, academic_year=self.academic_year, code="SUMMER", name="Summer", sequence_no=3,
        )
        locks = [
            GradingPeriodLock.objects.create(
                tenant=self.tenant, campus=self.campus, academic_year=term.academic_year, term=term,
                period_code=self.period.code, scope_type="CAMPUS", is_locked=False, remarks="Scoped filter marker",
            )
            for term in (self.term, historical)
        ]
        url = reverse("admin_portal:grading_period_lock_list")
        params = {
            "campus_id": str(self.campus.pk), "term_code": self.term.code,
            "scope_type": "CAMPUS", "is_locked": "0", "q": "Scoped filter marker",
        }
        return url, params, locks

    def test_logical_list_terms_preserve_filters_exact_forms_and_pagination(self):
        from apps.admin_portal.views import _active_inactive_pages

        url, params, locks = self.setup_logical_lock_list()
        response = self.client.get(url, params)
        self.assertEqual(response.context["lock_term_codes"], ["1ST", "2ND", "SUMMER"])
        self.assertContains(response, ">2ND</option>", count=1)
        self.assertEqual(response.context["lock_filters"], params)
        self.assertContains(response, 'value="Scoped filter marker"')
        self.assertContains(response, f'href="{url}">Reset</a>')
        self.assertEqual(set(response.context["active_page_obj"].object_list), set(locks))
        with patch("apps.admin_portal.views._active_inactive_pages", side_effect=partial(_active_inactive_pages, per_page=1)):
            page = self.client.get(url, {**params, "active_page": "2"}).context["active_page_obj"]
            self.assertEqual(page.number, 2)
            self.assertEqual(parse_qs(page.querystring), {key: [value] for key, value in params.items()})
        self.assertEqual(self.client.get(url).context["lock_filters"], dict.fromkeys(params, ""))
        legacy = self.client.get(url, {"term_id": locks[1].term_id})
        self.assertEqual(list(legacy.context["active_page_obj"].object_list), [locks[1]])

        create = self.client.get(reverse("admin_portal:grading_period_lock_create"))
        self.assertTrue({row.term_id for row in locks} <= set(create.context["form"].fields["term"].queryset.values_list("pk", flat=True)))
        for row in locks:
            edit = self.client.get(reverse("admin_portal:grading_period_lock_update", args=[row.pk]))
            self.assertEqual(edit.context["form"]["term"].value(), row.term_id)

    def test_lock_list_filters_fail_closed_for_unauthorized_and_invalid_values(self):
        url, params, locks = self.setup_logical_lock_list()
        other = Campus.objects.create(tenant=self.tenant, code="OTHER", name="Other campus")
        GradingPeriodLock.objects.create(
            tenant=self.tenant, campus=other, academic_year=self.academic_year, term=self.term,
            period_code=self.period.code, scope_type="CAMPUS", is_locked=False, remarks=params["q"],
        )
        foreign = Tenant.objects.create(code="FOREIGN", name="Foreign")
        foreign_campus = Campus.objects.create(tenant=foreign, code="FOREIGN", name="Foreign")
        year = AcademicYear.objects.create(
            tenant=foreign, code="2025-2026", name="Foreign", start_date=date(2025, 6, 1), end_date=date(2026, 5, 31),
        )
        term = Term.objects.create(tenant=foreign, academic_year=year, code="FOREIGN", name="Foreign")
        GradingPeriodLock.objects.create(
            tenant=foreign, campus=foreign_campus, academic_year=year, term=term,
            period_code=self.period.code, scope_type="CAMPUS", is_locked=False,
        )
        default = self.client.get(url)
        self.assertEqual(set(default.context["active_page_obj"].object_list), set(locks))
        self.assertNotIn(term.code, default.context["lock_term_codes"])
        for invalid in ({"campus_id": other.pk}, {"campus_id": "bad"}, {"term_code": term.code},
                        {"term_id": term.pk}, {"scope_type": "invalid"}, {"is_locked": "invalid"}):
            with self.subTest(invalid=invalid):
                response = self.client.get(url, invalid)
                self.assertContains(response, "Select valid filters")
                self.assertEqual(response.context["active_page_obj"].paginator.count, 0)

    def test_period_lock_list_separates_active_and_inactive_rules(self):
        Permission.objects.bulk_create(
            [
                Permission(code="admin_portal.access", module="admin_portal", action="access"),
                Permission(code="grading_periods.read", module="grading_periods", action="read"),
                Permission(code="grading_periods.lock", module="grading_periods", action="lock"),
                Permission(code="grading_periods.reopen", module="grading_periods", action="reopen"),
            ]
        )
        admin_user = User.objects.create_superuser(
            username="superadmin",
            email="superadmin@example.com",
            password="testpass123",
            default_tenant=self.tenant,
            default_campus=self.campus,
            privacy_consent_version=getattr(settings, "PRIVACY_CONSENT_VERSION", "2026-03"),
            privacy_consent_at=timezone.now(),
        )
        active_lock = GradingPeriodLock.objects.create(
            tenant=self.tenant,
            campus=self.campus,
            academic_year=self.academic_year,
            term=self.term,
            period_code=self.period.code,
            scope_type=GradingPeriodLock.ScopeType.CAMPUS,
            deadline_at=timezone.datetime(2026, 4, 24, 0, 0, tzinfo=UTC),
            is_locked=False,
            is_active=True,
        )
        inactive_lock = GradingPeriodLock.objects.create(
            tenant=self.tenant,
            campus=self.campus,
            academic_year=self.academic_year,
            term=self.term,
            period_code=self.period.code,
            scope_type=GradingPeriodLock.ScopeType.COURSE,
            course_offering=self.offering,
            deadline_at=timezone.datetime(2026, 4, 24, 0, 0, tzinfo=UTC),
            is_locked=True,
            is_active=False,
        )

        self.client.force_login(admin_user)
        response = self.client.get(reverse("admin_portal:grading_period_lock_list"))

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Active Grading Period Lock Rules")
        self.assertContains(response, "Inactive Grading Period Lock Rules")
        self.assertContains(response, "Rule State")
        self.assertContains(response, f"Edit</a>", count=2, html=False)
        self.assertContains(response, str(active_lock.period_code))
        self.assertContains(response, "Ignored")
        self.assertContains(response, f"/period-locks/{inactive_lock.id}/edit/")

    def test_active_grading_period_page_lists_inactive_catalog_rows_for_reactivation(self):
        Permission.objects.bulk_create(
            [
                Permission(code="admin_portal.access", module="admin_portal", action="access"),
                Permission(code="system_settings.update", module="system_settings", action="update"),
            ]
        )
        admin_user = User.objects.create_superuser(
            username="active_period_admin",
            email="active-period-admin@example.com",
            password="testpass123",
            default_tenant=self.tenant,
            default_campus=self.campus,
            privacy_consent_version=getattr(settings, "PRIVACY_CONSENT_VERSION", "2026-03"),
            privacy_consent_at=timezone.now(),
        )
        TenantTermGradingPeriod.objects.create(
            tenant=self.tenant,
            term=self.term,
            code="PRELIM",
            name="Prelim",
            sequence_no=1,
            is_active=False,
        )

        self.client.force_login(admin_user)
        response = self.client.get(
            reverse("admin_portal:active_grading_period_settings"),
            {"campus_id": self.campus.id, "term_id": self.term.id},
        )

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "PRELIM")
        self.assertContains(response, "Inactive")
        self.assertContains(response, "Activate")
        self.assertContains(response, "all of them are inactive")

    def test_broad_period_reopen_requires_reason_and_confirmation(self):
        Permission.objects.bulk_create(
            [
                Permission(code="admin_portal.access", module="admin_portal", action="access"),
                Permission(code="grading_periods.read", module="grading_periods", action="read"),
                Permission(code="grading_periods.reopen", module="grading_periods", action="reopen"),
            ]
        )
        admin_user = User.objects.create_superuser(
            username="period_admin",
            email="period_admin@example.com",
            password="testpass123",
            default_tenant=self.tenant,
            default_campus=self.campus,
            privacy_consent_version=getattr(settings, "PRIVACY_CONSENT_VERSION", "2026-03"),
            privacy_consent_at=timezone.now(),
        )
        lock = GradingPeriodLock.objects.create(
            tenant=self.tenant,
            campus=self.campus,
            academic_year=self.academic_year,
            term=self.term,
            period_code=self.period.code,
            scope_type=GradingPeriodLock.ScopeType.CAMPUS,
            deadline_at=timezone.datetime(2026, 4, 24, 0, 0, tzinfo=UTC),
            is_locked=True,
            is_active=True,
        )
        self.client.force_login(admin_user)

        response = self.client.post(
            reverse("admin_portal:grading_period_lock_reopen", args=[lock.id]),
            {"reopen_reason": "Resume encoding after schedule correction."},
        )

        self.assertEqual(response.status_code, 302)
        lock.refresh_from_db()
        self.assertTrue(lock.is_locked)

        response = self.client.post(
            reverse("admin_portal:grading_period_lock_reopen", args=[lock.id]),
            {
                "reopen_reason": "Resume encoding after schedule correction.",
                "confirmation_phrase": "REOPEN",
            },
        )

        self.assertEqual(response.status_code, 302)
        lock.refresh_from_db()
        self.assertFalse(lock.is_locked)
        log = AuditLog.objects.filter(entity_type="GradingPeriodLock", entity_id=str(lock.id), action="REOPEN").latest(
            "created_at"
        )
        self.assertTrue(log.metadata_json["critical_action"])
        self.assertEqual(log.metadata_json["reason"], "Resume encoding after schedule correction.")
