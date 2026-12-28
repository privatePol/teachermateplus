from datetime import UTC, date
from functools import partial
from urllib.parse import parse_qs, urlencode, urlsplit
from unittest.mock import patch

from django.conf import settings
from django.test import Client, TestCase
from django.urls import reverse
from django.utils import timezone

from apps.academics.models import AcademicYear, ActiveGradingPeriodSetting, Course, CourseOffering, Section, TenantTermGradingPeriod, Term
from apps.accounts.models import User
from apps.admin_portal.forms import GradingPeriodLockForm
from apps.auditlog.models import AuditLog
from apps.grading.models import CourseTemplateAssignment, GradingPeriodLock, GradingTemplate, GradingTemplatePeriod
from apps.rbac.models import Permission, Role, RolePermission, UserPermission, UserRole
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

    def setup_period_lock_actions(self):
        url, params, locks = self.setup_logical_lock_list()
        reopen = Permission.objects.create(code="grading_periods.reopen", module="grading_periods", action="reopen")
        RolePermission.objects.create(role=Role.objects.get(code="LOCK_FILTER_ADMIN"), permission=reopen)
        return url, params, locks

    def test_lock_and_reopen_return_to_filters_and_clamp_removed_page(self):
        from apps.admin_portal.views import _active_inactive_pages

        url, params, locks = self.setup_period_lock_actions()
        with patch("apps.admin_portal.views._active_inactive_pages", side_effect=partial(_active_inactive_pages, per_page=1)):
            page_params = {**params, "active_page": "2", "inactive_page": "1"}
            next_url = f"{url}?{urlencode(page_params)}"
            original = self.client.get(next_url)
            lock = original.context["active_page_obj"].object_list[0]
            close = reverse("admin_portal:grading_period_lock_close", args=[lock.pk])
            self.assertContains(original, f'action="{close}"')
            self.assertContains(original, f'<input type="hidden" name="next" value="{next_url.replace("&", "&amp;")}">', html=True)

            response = self.client.post(close, {"next": next_url}, follow=True)
            self.assertEqual(response.redirect_chain, [(next_url, 302)])
            self.assertEqual(response.context["lock_filters"], params)
            self.assertEqual(response.context["active_page_obj"].number, 1)
            self.assertEqual(set(response.context["active_page_obj"].object_list), set(locks) - {lock})
            self.assertContains(response, "Period locked.")
            lock.refresh_from_db()
            self.assertTrue(lock.is_locked)

            locked_params = {**params, "is_locked": "1"}
            locked_url = f"{url}?{urlencode(locked_params)}"
            reopen = reverse("admin_portal:grading_period_lock_reopen", args=[lock.pk])
            locked = self.client.get(locked_url)
            self.assertContains(locked, f'action="{reopen}"')
            self.assertContains(locked, f'<input type="hidden" name="next" value="{locked_url.replace("&", "&amp;")}">', html=True)
            response = self.client.post(reopen, {
                "next": locked_url, "reopen_reason": "Fixture change", "confirmation_phrase": "REOPEN",
            }, follow=True)
            self.assertEqual(response.redirect_chain, [(locked_url, 302)])
            self.assertEqual(response.context["lock_filters"], locked_params)
            self.assertEqual(response.context["active_page_obj"].paginator.count, 0)
            self.assertContains(response, "Period reopened.")
            lock.refresh_from_db()
            self.assertFalse(lock.is_locked)

    def test_reopen_errors_preserve_filters_and_do_not_change_lock(self):
        url, params, locks = self.setup_period_lock_actions()
        lock = locks[0]
        lock.is_locked = True
        lock.save(update_fields=["is_locked"])
        params["is_locked"] = "1"
        next_url = f"{url}?{urlencode(params)}"
        reopen = reverse("admin_portal:grading_period_lock_reopen", args=[lock.pk])
        for reason, confirmation, message in (
            ("", "REOPEN", "Enter the operational reason"),
            ("Fixture change", "INVALID", "Type REOPEN to confirm"),
        ):
            with self.subTest(reason=reason):
                response = self.client.post(reopen, {
                    "next": next_url, "reopen_reason": reason, "confirmation_phrase": confirmation,
                }, follow=True)
                self.assertEqual(response.redirect_chain, [(next_url, 302)])
                self.assertEqual(response.context["lock_filters"], params)
                self.assertContains(response, message)
                lock.refresh_from_db()
                self.assertTrue(lock.is_locked)

    def test_lock_actions_restrict_return_to_the_list_and_ignore_scope_overrides(self):
        url, params, locks = self.setup_period_lock_actions()
        close = reverse("admin_portal:grading_period_lock_close", args=[locks[0].pk])
        reopen = reverse("admin_portal:grading_period_lock_reopen", args=[locks[0].pk])
        for action in (close, reopen):
            for unsafe in ("https://example.test/", "//example.test/", "/admin-portal/users/"):
                with self.subTest(action=action, unsafe=unsafe):
                    response = self.client.post(action, {"next": unsafe})
                    self.assertRedirects(response, url, fetch_redirect_response=False)
            query = {**params, "scope_campus_id": "999", "next": "//example.test/"}
            response = self.client.post(action, {"next": f"{url}?{urlencode(query)}"})
            self.assertEqual(urlsplit(response.url).path, url)
            self.assertEqual(parse_qs(urlsplit(response.url).query), {key: [value] for key, value in params.items()})

    def test_lock_actions_still_enforce_permissions_scope_post_and_csrf(self):
        url, _, locks = self.setup_period_lock_actions()
        other = Campus.objects.create(tenant=self.tenant, code="OUTSIDE", name="Outside")
        outside = GradingPeriodLock.objects.create(
            tenant=self.tenant, campus=other, academic_year=self.academic_year, term=self.term,
            period_code=self.period.code, is_locked=True,
        )
        admin = User.objects.get(username="lock-filter-admin")
        csrf_client = Client(enforce_csrf_checks=True)
        csrf_client.force_login(admin)
        for action, permission in (("close", "lock"), ("reopen", "reopen")):
            route = f"admin_portal:grading_period_lock_{action}"
            target = reverse(route, args=[locks[0].pk])
            with self.subTest(action=action):
                self.assertEqual(self.client.get(target).status_code, 403)
                self.assertEqual(csrf_client.post(target, {"next": url}).status_code, 403)
                self.assertEqual(self.client.post(reverse(route, args=[outside.pk]), {"next": url}).status_code, 404)
                UserPermission.objects.create(
                    user=admin, permission=Permission.objects.get(code=f"grading_periods.{permission}"),
                    tenant=self.tenant, campus=self.campus, grant_type="DENY",
                )
                self.assertEqual(self.client.post(target, {"next": url}).status_code, 403)
        self.assertFalse(GradingPeriodLock.objects.get(pk=locks[0].pk).is_locked)
        self.assertTrue(GradingPeriodLock.objects.get(pk=outside.pk).is_locked)

    def test_edit_preserves_existing_next_round_trip(self):
        url, params, locks = self.setup_period_lock_actions()
        lock = locks[0]
        next_url = f"{url}?{urlencode(params)}"
        edit = reverse("admin_portal:grading_period_lock_update", args=[lock.pk])
        response = self.client.get(edit, {"next": next_url})
        self.assertContains(response, f'<input type="hidden" name="next" value="{next_url.replace("&", "&amp;")}">', html=True)
        response = self.client.post(edit, {
            "next": next_url, "tenant": self.tenant.pk, "campus": self.campus.pk,
            "academic_year": self.academic_year.pk, "term": self.term.pk, "period_code": self.period.code,
            "scope_type": "CAMPUS", "deadline_at": "2026-04-24T00:00",
            "remarks": params["q"], "is_active": "on",
        }, follow=True)
        self.assertEqual(response.redirect_chain, [(next_url, 302)])
        self.assertEqual(response.context["lock_filters"], params)
        self.assertContains(response, "Period lock updated.")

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

        url = reverse("admin_portal:active_grading_period_settings")
        prelim = TenantTermGradingPeriod.objects.get(tenant=self.tenant, term=self.term, code="PRELIM")
        scope = {"selected_campus_id": self.campus.pk, "selected_term_id": self.term.pk}
        response = self.client.post(url, {**scope, "form_action": "toggle_period", "period_id": prelim.pk})
        self.assertEqual(response.status_code, 302)
        prelim.refresh_from_db()
        self.assertTrue(prelim.is_active)
        response = self.client.post(url, {
            **scope, "form_action": "add_period", "period-code": "MIDTERM",
            "period-name": "Midterm", "period-sequence_no": 2, "period-is_active": "on",
        })
        self.assertEqual(response.status_code, 302)
        midterm = TenantTermGradingPeriod.objects.get(tenant=self.tenant, term=self.term, code="MIDTERM")
        for period in (midterm, prelim, None):
            response = self.client.post(url, {
                "form_action": "save_active_period", "active-campus": self.campus.pk,
                "active-term": self.term.pk, "active-period": period.pk if period else "",
            })
            self.assertEqual(response.status_code, 302)
            setting = ActiveGradingPeriodSetting.objects.filter(
                tenant=self.tenant, campus=self.campus, term=self.term,
            ).first()
            self.assertEqual(setting.period_id if setting else None, period.pk if period else None)
        self.assertEqual(AuditLog.objects.filter(entity_type="ActiveGradingPeriodSetting").count(), 3)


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
