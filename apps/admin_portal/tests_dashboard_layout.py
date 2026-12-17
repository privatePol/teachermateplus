"""Pending queue/count/list parity and layout regression fixtures."""
import os
from datetime import date, timedelta
from pathlib import Path
from unittest.mock import patch

from django.contrib.sessions.models import Session
from django.db import connection
from django.db.models.query import QuerySet
from django.test import RequestFactory, TestCase, override_settings
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from django.utils import timezone

from apps.accounts.login_control import LoginAccessService
from apps.accounts.models import User
from apps.academics.models import AcademicYear, Course, CourseOffering, FacultyAssignment, Section, Term
from apps.academics.services import AcademicGovernanceService
from apps.core.services.features import FeatureSettingsService
from apps.core.services.scope import ScopeService
from apps.core.services.settings import SystemSettingService
from apps.enrollment.models import ClassListChangeRequest, ClassListChangeRequestItem
from apps.grading.models import (
    GradeCorrectionRequest, GradeCorrectionRequestItem, GradeCorrectionUnlockWindow,
    GradeSubmissionReopenRequest, GradingPeriodLock,
)
from apps.grading.services import GradingGovernanceService
from apps.rbac.models import Permission, Role, RolePermission, UserPermission, UserRole
from apps.tenants.models import Campus, Department, Program, Tenant
from .dashboard import monitoring_offering_ids, request_queues, selected_campus_cml_requests
from .services import AdminScopeService
from . import tests_reopen_requests as fixtures


class DashboardQueueTests(TestCase):
    def setUp(self):
        fixtures.GradeSubmissionReopenRequestReviewTests.setUp(self)
        role = Role.objects.get(code="DEAN")
        for code in ("corrections.read", "class_list_change_requests.view", "users.read", "audit_logs.read", "grading_periods.lock"):
            module, action = code.split(".")
            permission, _ = Permission.objects.get_or_create(code=code, defaults={"module": module, "action": action})
            RolePermission.objects.get_or_create(role=role, permission=permission)
        AcademicGovernanceService.set_active_scope(tenant_id=self.tenant.pk, academic_year=self.academic_year, term=self.term)
        self.client.force_login(self.admin_user)

    def correction(self, status="PENDING", **kwargs):
        values = dict(tenant=self.tenant, campus=self.campus, offering=self.offering,
                      template_period=self.period, requested_by_user=self.faculty_user,
                      faculty_department=self.department, justification="Dashboard request", status=status)
        values.update(kwargs)
        return GradeCorrectionRequest.objects.create(**values)

    def test_dashboard_performance_evidence(self):
        import json
        from statistics import median
        from time import perf_counter
        self.correction()
        self.cml()
        self.dashboard()  # warm session registry and templates equally in both runs
        samples = []
        for _ in range(7):
            started = perf_counter()
            with CaptureQueriesContext(connection) as queries:
                self.dashboard()
            samples.append({"queries": len(queries), "ms": round((perf_counter()-started)*1000, 3)})
        result = {"samples": samples, "median_ms": median(row["ms"] for row in samples)}
        print("DASHBOARD_PERFORMANCE " + json.dumps(result))
        if os.environ.get("TMP_ADMIN_EVIDENCE"):
            Path(os.environ["TMP_ADMIN_EVIDENCE"], "performance-" + os.environ.get("TMP_PERF_PHASE", "candidate") + ".json").write_text(json.dumps(result), encoding="utf-8")

    def cml(self, status="PENDING", **kwargs):
        values = dict(tenant=self.tenant, campus=self.campus, offering=self.offering,
                      faculty_requester=self.faculty_user, request_type="ADD", status=status)
        values.update(kwargs)
        return ClassListChangeRequest.objects.create(**values)

    def dashboard(self):
        response = self.client.get(reverse("admin_portal:dashboard"))
        self.assertEqual(response.status_code, 200)
        return response

    def deny(self, code):
        UserPermission.objects.create(user=self.admin_user, permission=Permission.objects.get(code=code),
                                      tenant=self.tenant, campus=self.campus, grant_type="DENY")

    def counts(self):
        response = self.dashboard()
        return response.context["correction_queue"]["pending_count"], response.context["cml_queue"]["pending_count"]

    def clone_offering(self, **kwargs):
        values = {field.attname: getattr(self.offering, field.attname)
                  for field in CourseOffering._meta.fields if not field.primary_key}
        values.update(kwargs)
        return CourseOffering.objects.create(**values)

    def test_status_counts_are_requests_not_changed_items_or_students(self):
        correction = self.correction()
        cml = self.cml()
        for _ in range(4):
            GradeCorrectionRequestItem.objects.create(correction_request=correction, new_value="1")
            ClassListChangeRequestItem.objects.create(request=cml, reference_student_name="Reference")
        for status in ("APPROVED", "CLOSED", "LAPSED", "REJECTED"):
            self.correction(status)
        for status in ("APPROVED", "REJECTED", "CANCELLED"):
            self.cml(status)
        self.assertEqual(self.counts(), (1, 1))

    def test_approved_windows_do_not_trigger_validation_or_enter_pending_count(self):
        self.correction()
        now = timezone.now()
        variants = [dict(), dict(end_at=now-timedelta(seconds=1)), dict(start_at=now+timedelta(hours=1)),
                    dict(is_consumed=True), dict(is_active=False)]
        for values in variants:
            window = dict(start_at=now-timedelta(hours=1), end_at=now+timedelta(hours=2), is_active=True, is_consumed=False)
            window.update(values)
            GradeCorrectionUnlockWindow.objects.create(correction_request=self.correction("APPROVED"),
                                                       offering=self.offering, template_period=self.period, **window)
        before = list(GradeCorrectionUnlockWindow.objects.values())
        with patch.object(GradingGovernanceService, "get_approved_correction_governance_state", side_effect=AssertionError("approved validation")), patch.object(GradingGovernanceService, "auto_lapse_expired_correction_windows", side_effect=AssertionError("lapse write")), CaptureQueriesContext(connection) as queries:
            response = self.dashboard()
        self.assertEqual(response.context["correction_queue"]["pending_count"], 1)
        self.assertContains(response, "Pending Grade Corrections")
        self.assertNotContains(response, "Active approved windows")
        self.assertEqual(before, list(GradeCorrectionUnlockWindow.objects.values()))
        self.assertFalse(any("grade_correction_unlock_windows" in q["sql"] for q in queries))

    def test_dashboard_uses_sql_counts_without_loading_request_rows(self):
        self.correction()
        self.cml()
        original = QuerySet._fetch_all
        def no_listing(queryset):
            if queryset.model in (GradeCorrectionRequest, ClassListChangeRequest):
                raise AssertionError("request listing loaded on dashboard")
            return original(queryset)
        with patch.object(QuerySet, "_fetch_all", no_listing), CaptureQueriesContext(connection) as queries:
            self.assertEqual(self.counts(), (1, 1))
        queue_sql = [q["sql"] for q in queries if 'FROM "grade_correction_requests"' in q["sql"] or 'FROM "class_list_change_requests"' in q["sql"]]
        self.assertEqual(len(queue_sql), 2)
        self.assertTrue(all("COUNT(" in sql and "DISTINCT" in sql for sql in queue_sql))
        self.assertFalse(any('FROM "grade_correction_request_items"' in q["sql"] or 'FROM "class_list_change_request_items"' in q["sql"] for q in queries))

    def test_active_term_and_year_filter_match_both_destination_lists(self):
        correction, cml = self.correction(), self.cml()
        old_term = Term.objects.create(tenant=self.tenant, academic_year=self.academic_year,
                                      code="OLD", name="Old term", sequence_no=2,
                                      start_date=self.term.start_date, end_date=self.term.end_date)
        old_offering = self.clone_offering(term_id=old_term.pk)
        self.correction(offering=old_offering)
        self.cml(offering=old_offering)
        response = self.dashboard()
        for key, expected in (("correction_queue", correction), ("cml_queue", cml)):
            queue = response.context[key]
            self.assertEqual(queue["pending_count"], 1)
            listing = self.client.get(queue["url"])
            self.assertEqual(listing.status_code, 200)
            self.assertEqual(listing.context["page_obj"].paginator.count, queue["pending_count"])
            self.assertEqual([row.pk for row in listing.context["page_obj"]], [expected.pk])
            self.assertContains(listing, 'name="academic_scope"')
        # Existing general listing still exposes the authorized historical statuses.
        listing = self.client.get(reverse("admin_portal:class_list_change_request_list"), {"term_id": old_term.pk})
        self.assertEqual(listing.context["page_obj"].paginator.count, 1)

    def test_missing_active_configuration_is_unavailable_and_never_all_history(self):
        self.correction()
        self.cml()
        AcademicGovernanceService.set_active_scope(tenant_id=self.tenant.pk, academic_year=None, term=None)
        response = self.dashboard()
        for key in ("correction_queue", "cml_queue"):
            self.assertIsNone(response.context[key]["pending_count"])
            listing = self.client.get(response.context[key]["url"])
            self.assertEqual(listing.context["page_obj"].paginator.count, 0)
        self.assertContains(response, "Configure the active AY / term", count=2)

    def test_invalid_active_term_configuration_is_unavailable(self):
        SystemSettingService.set(AcademicGovernanceService.ACTIVE_TERM_KEY, "NONEXISTENT", tenant_id=self.tenant.pk, value_type="STRING")
        self.assertEqual(self.counts(), (None, None))

    def test_other_academic_year_with_same_term_code_is_excluded(self):
        self.correction()
        self.cml()
        year = AcademicYear.objects.create(tenant=self.tenant, code="OLD", name="Old year",
            start_date=self.academic_year.start_date, end_date=self.academic_year.end_date)
        term = Term.objects.create(tenant=self.tenant, academic_year=year, code=self.term.code,
            name="First term in old year", sequence_no=1, start_date=self.term.start_date, end_date=self.term.end_date)
        offering = self.clone_offering(academic_year_id=year.pk, term_id=term.pk)
        self.correction(offering=offering)
        self.cml(offering=offering)
        self.assertEqual(self.counts(), (1, 1))

    def test_cml_invalid_or_outside_term_filter_does_not_broaden_listing(self):
        self.cml()
        for term_id in ("invalid", "999999"):
            response = self.client.get(reverse("admin_portal:class_list_change_request_list"), {"term_id": term_id})
            self.assertEqual(response.status_code, 200)
            self.assertEqual(response.context["page_obj"].paginator.count, 0)

    def test_other_correction_statuses_remain_available_in_existing_listing(self):
        self.correction()
        self.correction("APPROVED")
        self.correction("CLOSED")
        listing = self.client.get(reverse("admin_portal:grade_correction_request_list"), {"status": "APPROVED"})
        self.assertEqual(listing.context["page_obj"].paginator.count, 1)
        self.assertEqual(listing.context["page_obj"][0].status, "APPROVED")
        self.assertContains(listing, 'value="CLOSED"')
        self.assertEqual(self.counts(), (1, 0))

    def test_direct_denies_hide_counts_buttons_skip_selectors_and_block_lists(self):
        self.correction()
        self.cml()
        for code in ("corrections.read", "class_list_change_requests.view"):
            self.deny(code)
        with patch("apps.admin_portal.services.AdminScopeService.scoped_grade_correction_requests", side_effect=AssertionError("unauthorized count")), patch("apps.admin_portal.services.AdminScopeService.scoped_class_list_change_requests", side_effect=AssertionError("unauthorized count")):
            response = self.dashboard()
        for key in ("correction_queue", "cml_queue"):
            self.assertIsNone(response.context[key])
        for label in ("View Grade Corrections", "View CML Requests", "Pending Grade Corrections", "CML Change Request"):
            self.assertNotContains(response, label)
        for route in ("grade_correction_request_list", "class_list_change_request_list"):
            self.assertEqual(self.client.get(reverse("admin_portal:"+route)).status_code, 403)

    def test_individual_deny_does_not_hide_other_authorized_queue(self):
        self.deny("corrections.read")
        response = self.dashboard()
        self.assertIsNone(response.context["correction_queue"])
        self.assertEqual(response.context["cml_queue"]["pending_count"], 0)
        self.assertContains(response, "View CML Requests")

    def test_listing_permissions_do_not_grant_review_authority(self):
        correction, cml = self.correction(), self.cml()
        response = self.dashboard()
        for key in ("correction_queue", "cml_queue"):
            listing = self.client.get(response.context[key]["url"])
            self.assertNotContains(listing, '>Review</a>')
        for route, pk in (("grade_correction_request_review", correction.pk), ("class_list_change_request_review", cml.pk)):
            self.assertEqual(self.client.get(reverse("admin_portal:"+route, args=[pk])).status_code, 403)

    def test_current_superuser_permission_semantics_are_preserved(self):
        self.correction()
        self.cml()
        self.admin_user.is_superuser = True
        self.admin_user.save(update_fields=["is_superuser"])
        self.deny("corrections.read")
        self.deny("class_list_change_requests.view")
        self.assertEqual(self.counts(), (1, 1))

    def test_correction_faculty_supervision_is_preserved(self):
        self.correction()
        outside = Department.objects.create(tenant=self.tenant, campus=self.campus, code="OUT", name="Outside")
        UserRole.objects.filter(user=self.faculty_user).update(department=outside)
        self.faculty_user.default_department = outside
        self.faculty_user.save(update_fields=["default_department"])
        response = self.dashboard()
        self.assertEqual(response.context["correction_queue"]["pending_count"], 0)
        listing = self.client.get(response.context["correction_queue"]["url"])
        self.assertEqual(listing.context["page_obj"].paginator.count, 0)

    def test_cml_department_and_program_scope_remain_in_existing_selector(self):
        self.cml()
        outside = Department.objects.create(tenant=self.tenant, campus=self.campus, code="OUT", name="Outside")
        outside_offering = self.clone_offering(department_id=outside.pk)
        self.cml(offering=outside_offering)
        outside_program = Program.objects.create(tenant=self.tenant, campus=self.campus,
            department=outside, code="OUT", name="Outside program")
        section = Section.objects.create(tenant=self.tenant, campus=self.campus, department=self.department,
            program=self.program, code="SECOND", name="Second section")
        self.cml(offering=self.clone_offering(program_id=outside_program.pk, section_id=section.pk))
        self.assertEqual(self.counts(), (0, 1))

    def test_cross_tenant_and_campus_rows_are_excluded(self):
        self.correction()
        self.cml()
        tenant = Tenant.objects.create(code="OTHER", name="Other")
        campus = Campus.objects.create(tenant=tenant, code="OTHER", name="Other")
        offering = self.clone_offering(tenant_id=tenant.pk, campus_id=campus.pk)
        self.correction(tenant=tenant, campus=campus, offering=offering)
        self.cml(tenant=tenant, campus=campus, offering=offering)
        campus2 = Campus.objects.create(tenant=self.tenant, code="SECOND", name="Second")
        offering2 = self.clone_offering(campus_id=campus2.pk)
        self.correction(campus=campus2, offering=offering2)
        self.cml(campus=campus2, offering=offering2)
        self.assertEqual(self.counts(), (1, 1))

    def test_pagination_and_filters_preserve_count_list_parity(self):
        for _ in range(23):
            self.correction()
            self.cml()
        response = self.dashboard()
        for key in ("correction_queue", "cml_queue"):
            queue = response.context[key]
            self.assertEqual(queue["pending_count"], 23)
            listing = self.client.get(queue["url"]+"&page=2")
            self.assertEqual(len(listing.context["page_obj"]), 3)
            self.assertEqual(listing.context["page_obj"].paginator.count, 23)
            self.assertIn("academic_scope=active", listing.context["page_obj"].querystring)
            self.assertIn("status=PENDING", listing.context["page_obj"].querystring)

    def test_no_tenant_selection_does_not_expand_queues(self):
        request = RequestFactory().get("/")
        request.user = self.admin_user
        request.scope = ScopeService.build_scope(self.admin_user)
        request.scope["tenant_id"] = None
        correction, cml = request_queues(request, permissions={"corrections.read", "class_list_change_requests.view"})
        self.assertIsNone(correction["pending_count"])
        self.assertIsNone(cml["pending_count"])

    def multi_campus_cml(self):
        """A legitimate tenant-wide role can select either campus."""
        UserRole.objects.filter(user=self.admin_user, role__code="DEAN").update(campus=None, department=None)
        campus = Campus.objects.create(tenant=self.tenant, code="SECOND", name="Second campus")
        department = Department.objects.create(tenant=self.tenant, campus=campus, code="B", name="B department")
        program = Program.objects.create(tenant=self.tenant, campus=campus, department=department, code="B", name="B program")
        course = Course.objects.create(tenant=self.tenant, campus=campus, department=department, code="B", title="B course")
        section = Section.objects.create(tenant=self.tenant, campus=campus, department=department, program=program, code="B", name="B section")
        offering = self.clone_offering(campus_id=campus.pk, department_id=department.pk,
            program_id=program.pk, course_id=course.pk, section_id=section.pk)
        faculty = User.objects.create_user(username="b_faculty", email="b_faculty@example.test", default_tenant=self.tenant,
            default_campus=campus, default_department=department)
        UserRole.objects.create(user=faculty, role=Role.objects.get(code="FACULTY"), tenant=self.tenant,
            campus=campus, department=department)
        FacultyAssignment.objects.create(tenant=self.tenant, campus=campus, offering=offering, faculty_user=faculty,
            response_status=FacultyAssignment.ResponseStatus.ACCEPTED, accepted_at=timezone.now(), accepted_by=faculty)
        return campus, self.cml(remarks="CML_A_ONLY"), self.cml(campus=campus, offering=offering,
            faculty_requester=faculty, remarks="CML_B_ONLY")

    def test_multi_campus_cml_selected_count_and_destination_are_exactly_one(self):
        campus, a, b = self.multi_campus_cml()
        response = self.dashboard()
        self.assertEqual(response.context["cml_queue"]["pending_count"], 1)
        listing = self.client.get(response.context["cml_queue"]["url"])
        self.assertEqual([row.pk for row in listing.context["page_obj"]], [a.pk])
        self.assertNotContains(listing, "CML_B_ONLY")

    def test_multi_campus_cml_direct_deny_for_other_campus_cannot_leak(self):
        campus, a, b = self.multi_campus_cml()
        UserPermission.objects.create(user=self.admin_user, permission=Permission.objects.get(code="class_list_change_requests.view"),
            tenant=self.tenant, campus=campus, grant_type="DENY")
        response = self.dashboard()
        self.assertEqual(response.context["cml_queue"]["pending_count"], 1)
        for filters in ({}, {"academic_scope": "active", "status": "PENDING"}, {"campus_id": campus.pk},
                        {"academic_scope": "", "term_id": self.term.pk, "campus_id": campus.pk}):
            listing = self.client.get(reverse("admin_portal:class_list_change_request_list"), filters)
            self.assertEqual(listing.status_code, 200)
            self.assertNotIn(b.pk, [row.pk for row in listing.context["page_obj"]])
        selected_b = self.client.get(reverse("admin_portal:class_list_change_request_list"),
            {"scope_tenant_id": self.tenant.pk, "scope_campus_id": campus.pk})
        self.assertEqual(selected_b.status_code, 403)
        dashboard_b = self.dashboard()
        self.assertIsNone(dashboard_b.context["cml_queue"])

    def test_cml_forged_and_invalid_page_filters_only_narrow_selected_campus(self):
        campus, a, b = self.multi_campus_cml()
        for campus_id in (str(campus.pk), "invalid", "999999", "9" * 5000):
            listing = self.client.get(reverse("admin_portal:class_list_change_request_list"), {"campus_id": campus_id})
            self.assertEqual(listing.status_code, 200)
            self.assertEqual(listing.context["page_obj"].paginator.count, 0)
        listing = self.client.get(reverse("admin_portal:class_list_change_request_list"))
        self.assertEqual([row.pk for row in listing.context["page_obj"]], [a.pk])

    def test_cml_authorized_topbar_selection_and_scope_bound_link_preserve_access(self):
        campus, a, b = self.multi_campus_cml()
        response = self.client.get(reverse("admin_portal:dashboard"),
            {"scope_tenant_id": self.tenant.pk, "scope_campus_id": campus.pk})
        self.assertEqual(response.context["cml_queue"]["pending_count"], 1)
        url = response.context["cml_queue"]["url"]
        self.assertIn(f"scope_campus_id={campus.pk}", url)
        self.client.get(reverse("admin_portal:dashboard"), {"scope_tenant_id": self.tenant.pk, "scope_campus_id": self.campus.pk})
        listing = self.client.get(url)
        self.assertEqual([row.pk for row in listing.context["page_obj"]], [b.pk])

    def test_cml_scope_bound_link_rechecks_new_campus_deny(self):
        campus, a, b = self.multi_campus_cml()
        response = self.client.get(reverse("admin_portal:dashboard"), {"scope_tenant_id": self.tenant.pk, "scope_campus_id": campus.pk})
        url = response.context["cml_queue"]["url"]
        UserPermission.objects.create(user=self.admin_user, permission=Permission.objects.get(code="class_list_change_requests.view"),
            tenant=self.tenant, campus=campus, grant_type="DENY")
        self.assertEqual(self.client.get(url).status_code, 403)

    def test_cml_missing_or_unauthorized_selected_scope_returns_no_records(self):
        campus, a, b = self.multi_campus_cml()
        request = RequestFactory().get("/")
        request.user = self.admin_user
        for selected in (None, 999999):
            request.scope = ScopeService.build_scope(self.admin_user)
            request.scope["campus_id"] = selected
            self.assertFalse(selected_campus_cml_requests(request).exists())

    def test_cml_review_route_cannot_disclose_another_selected_campus(self):
        campus, a, b = self.multi_campus_cml()
        permission, _ = Permission.objects.get_or_create(code="class_list_change_requests.review",
            defaults={"module": "class_list_change_requests", "action": "review"})
        RolePermission.objects.get_or_create(role=Role.objects.get(code="DEAN"), permission=permission)
        route = reverse("admin_portal:class_list_change_request_review", args=[b.pk])
        self.assertEqual(self.client.get(route).status_code, 404)
        self.assertEqual(self.client.post(route, {"decision": "APPROVE"}).status_code, 404)
        b.refresh_from_db()
        self.assertEqual(b.status, "PENDING")
        UserPermission.objects.create(user=self.admin_user, permission=permission, tenant=self.tenant, campus=campus, grant_type="DENY")
        self.assertEqual(self.client.get(route, {"scope_tenant_id": self.tenant.pk, "scope_campus_id": campus.pk}).status_code, 403)

    def test_dashboard_resolves_monitoring_scope_once_for_reopen_and_corrections(self):
        self.correction()
        with patch.object(AdminScopeService, "scoped_monitoring_course_offerings",
                          wraps=AdminScopeService.scoped_monitoring_course_offerings) as selector:
            response = self.dashboard()
        self.assertEqual(response.context["correction_queue"]["pending_count"], 1)
        self.assertEqual(selector.call_count, 1)

    def test_monitoring_scope_is_never_reused_across_dashboard_requests(self):
        with patch.object(AdminScopeService, "scoped_monitoring_course_offerings",
                          wraps=AdminScopeService.scoped_monitoring_course_offerings) as selector:
            self.dashboard()
            self.dashboard()
        self.assertEqual(selector.call_count, 2)

    def test_monitoring_scope_re_resolves_when_selection_changes_on_same_request(self):
        campus, a, b = self.multi_campus_cml()
        request = RequestFactory().get("/")
        request.user = self.admin_user
        request.scope = ScopeService.build_scope(self.admin_user, tenant_id=self.tenant.pk, campus_id=self.campus.pk)
        with patch.object(AdminScopeService, "scoped_monitoring_course_offerings",
                          wraps=AdminScopeService.scoped_monitoring_course_offerings) as selector:
            self.assertEqual(set(monitoring_offering_ids(request)), {self.offering.pk})
            request.scope = ScopeService.build_scope(self.admin_user, tenant_id=self.tenant.pk, campus_id=campus.pk)
            self.assertEqual(set(monitoring_offering_ids(request)), {b.offering_id})
        self.assertEqual(selector.call_count, 2)

    def test_monitoring_scope_resolves_only_for_authorized_cards(self):
        self.deny("reopen_requests.read")
        self.deny("reopen_requests.review")
        with patch.object(AdminScopeService, "scoped_monitoring_course_offerings",
                          wraps=AdminScopeService.scoped_monitoring_course_offerings) as selector:
            self.dashboard()
        self.assertEqual(selector.call_count, 1)
        self.deny("corrections.read")
        with patch.object(AdminScopeService, "scoped_monitoring_course_offerings",
                          wraps=AdminScopeService.scoped_monitoring_course_offerings) as selector:
            self.dashboard()
        self.assertEqual(selector.call_count, 0)

    def test_export_real_populated_layout_and_denied_navigation_for_chrome(self):
        from apps.navigation.models import MenuGroup, MenuItem, MenuItemPermission
        group = MenuGroup.objects.create(portal="ADMIN", code="LAYOUT_TEST", label="Administration")
        for code, label, route, permission in (
            ("DASH", "Dashboard", "dashboard", "dashboard.read"),
            ("USERS", "Users", "user_list", "users.read"),
            ("AUDIT", "Audit Logs", "audit_log_list", "audit_logs.read"),
        ):
            item = MenuItem.objects.create(portal="ADMIN", menu_group=group, code=code, label=label, route_name="admin_portal:"+route)
            MenuItemPermission.objects.create(menu_item=item, permission=Permission.objects.get(code=permission))
        # Exercise the busiest header layout, including all authorized settings actions.
        for code in ("system_settings.update", "faculty_assignments.read"):
            module, action = code.split(".")
            permission, _ = Permission.objects.get_or_create(code=code, defaults={"module": module, "action": action})
            RolePermission.objects.get_or_create(role=Role.objects.get(code="DEAN"), permission=permission)
        self.correction()
        self.cml()
        GradeSubmissionReopenRequest.objects.create(tenant=self.tenant, campus=self.campus, submission=self.submission,
            offering=self.offering, template_period=self.period, requested_by_user=self.faculty_user, justification="Browser fixture")
        GradingPeriodLock.objects.create(tenant=self.tenant, campus=self.campus, academic_year=self.academic_year,
            term=self.term, period_code="PRELIM", course_offering=self.offering, deadline_at=timezone.now()+timedelta(days=1))
        for variant in ("authorized", "denied"):
            if variant == "denied":
                for code in ("users.read", "audit_logs.read", "corrections.read", "class_list_change_requests.view", "system_settings.update", "faculty_assignments.read"):
                    self.deny(code)
            response = self.dashboard()
            self.assertNotContains(response, "Quick Actions")
            if os.environ.get("TMP_ADMIN_EVIDENCE"):
                Path(os.environ["TMP_ADMIN_EVIDENCE"], "layout-"+variant+".html").write_text(response.content.decode(), encoding="utf-8")

    def refresh_queues(self, token=None, **params):
        if token is None:
            token = self.dashboard().context['dashboard_scope_token']
        return self.client.get(reverse('admin_portal:dashboard_queue_counts'), {'scope_token': token, **params})

    def test_queue_refresh_counts_current_pending_requests_and_returns_no_rows(self):
        self.correction()
        self.cml()
        token = self.dashboard().context['dashboard_scope_token']
        self.correction()
        self.correction('APPROVED')
        self.cml('REJECTED')
        with patch.object(GradingGovernanceService, 'get_approved_correction_governance_state', side_effect=AssertionError('approved validation')), patch.object(GradingGovernanceService, 'auto_lapse_expired_correction_windows', side_effect=AssertionError('maintenance')):
            response = self.refresh_queues(token)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()['correction']['pending_count'], 2)
        self.assertEqual(response.json()['cml']['pending_count'], 1)
        self.assertEqual(response.json()['scope_token'], token)
        self.assertIn('no-store', response['Cache-Control'])
        self.assertEqual(set(response.json()), {'scope_token', 'correction', 'cml'})
        for name in ('correction', 'cml'):
            row = response.json()[name]
            listing = self.client.get(row['url'])
            self.assertEqual(listing.context['page_obj'].paginator.count, row['pending_count'])

    def test_queue_refresh_rechecks_permissions_without_reopen_access(self):
        self.correction()
        self.cml()
        token = self.dashboard().context['dashboard_scope_token']
        self.deny('reopen_requests.read')
        self.deny('reopen_requests.review')
        self.assertEqual(self.refresh_queues(token).status_code, 200)
        self.deny('corrections.read')
        response = self.refresh_queues(token)
        self.assertEqual(response.status_code, 200)
        self.assertIsNone(response.json()['correction'])
        self.assertEqual(response.json()['cml']['pending_count'], 1)
        self.deny('class_list_change_requests.view')
        self.assertEqual(self.refresh_queues(token).status_code, 403)

    def test_correction_only_refresh_and_dashboard_permission_revocation(self):
        self.deny('class_list_change_requests.view')
        response = self.refresh_queues()
        self.assertEqual(response.status_code, 200)
        self.assertIsNone(response.json()['cml'])
        token = response.json()['scope_token']
        self.deny('dashboard.read')
        self.assertEqual(self.refresh_queues(token).status_code, 403)

    def test_queue_refresh_is_get_only_and_rejects_invalid_or_expired_tokens(self):
        url = reverse('admin_portal:dashboard_queue_counts')
        self.assertEqual(self.client.post(url).status_code, 405)
        self.assertEqual(self.refresh_queues('forged').status_code, 409)
        token = self.dashboard().context['dashboard_scope_token']
        with patch('django.core.signing.time.time', return_value=timezone.now().timestamp()+86401):
            self.assertEqual(self.refresh_queues(token).status_code, 409)
        self.client.logout()
        self.assertIn(self.client.get(url).status_code, (302, 401))

    def test_queue_refresh_scope_selection_cannot_be_forged_or_restore_another_tab_scope(self):
        campus, a, b = self.multi_campus_cml()
        token = self.dashboard().context['dashboard_scope_token']
        self.assertEqual(self.refresh_queues(token).json()['cml']['pending_count'], 1)
        for endpoint in ('dashboard_queue_counts', 'dashboard_reopen_card'):
            response = self.client.get(reverse('admin_portal:'+endpoint), {'scope_token': token, 'scope_tenant_id': self.tenant.pk, 'scope_campus_id': campus.pk})
            self.assertEqual(response.status_code, 409)
            self.assertEqual(self.client.session[ScopeService.SESSION_CAMPUS_KEY], self.campus.pk)
        self.client.get(reverse('admin_portal:dashboard'), {'scope_tenant_id': self.tenant.pk, 'scope_campus_id': campus.pk})
        self.assertEqual(self.refresh_queues(token).status_code, 409)
        self.assertEqual(self.client.session[ScopeService.SESSION_CAMPUS_KEY], campus.pk)
        token_b = self.dashboard().context['dashboard_scope_token']
        UserPermission.objects.create(user=self.admin_user, permission=Permission.objects.get(code='class_list_change_requests.view'), tenant=self.tenant, campus=campus, grant_type='DENY')
        response = self.refresh_queues(token_b)
        self.assertEqual(response.status_code, 200)
        self.assertIsNone(response.json()['cml'])

    def test_queue_refresh_rejects_changed_academic_scope_and_departments(self):
        token = self.dashboard().context['dashboard_scope_token']
        AcademicGovernanceService.set_active_scope(tenant_id=self.tenant.pk, academic_year=None, term=None)
        self.assertEqual(self.refresh_queues(token).status_code, 409)
        response = self.refresh_queues()
        self.assertIsNone(response.json()['correction']['pending_count'])
        self.assertIsNone(response.json()['cml']['pending_count'])
        token = response.json()['scope_token']
        with patch.object(ScopeService, 'get_accessible_department_ids', return_value=[]):
            self.assertEqual(self.refresh_queues(token).status_code, 409)

    def test_queue_refresh_preserves_idle_expiry_with_save_every_request_and_denial(self):
        from django.contrib.sessions.models import Session
        token = self.dashboard().context['dashboard_scope_token']
        key = self.client.session.session_key
        deadline = timezone.now()+timedelta(seconds=90)
        Session.objects.filter(session_key=key).update(expire_date=deadline)
        with self.settings(SESSION_SAVE_EVERY_REQUEST=True):
            self.assertEqual(self.refresh_queues(token).status_code, 200)
            self.assertEqual(Session.objects.get(session_key=key).expire_date, deadline)
            self.assertEqual(self.refresh_queues(token, scope_campus_id=self.campus.pk).status_code, 409)
            self.assertEqual(Session.objects.get(session_key=key).expire_date, deadline)
            self.deny('corrections.read')
            self.deny('class_list_change_requests.view')
            self.assertEqual(self.refresh_queues(token).status_code, 403)
            self.assertEqual(Session.objects.get(session_key=key).expire_date, deadline)
        Session.objects.filter(session_key=key).update(expire_date=timezone.now()-timedelta(seconds=1))
        self.assertIn(self.refresh_queues(token).status_code, (302, 401))

    def test_queue_refresh_uses_count_sql_and_no_workflow_or_listings(self):
        import json
        from statistics import median
        from time import perf_counter
        self.correction()
        self.cml()
        token = self.dashboard().context['dashboard_scope_token']
        original = QuerySet._fetch_all
        def no_listing(queryset):
            if queryset.model in (GradeCorrectionRequest, ClassListChangeRequest):
                raise AssertionError('polling loaded request rows')
            return original(queryset)
        samples = []
        with patch.object(QuerySet, '_fetch_all', no_listing), patch.object(AdminScopeService, 'scoped_monitoring_course_offerings', wraps=AdminScopeService.scoped_monitoring_course_offerings) as selector:
            for _ in range(7):
                started = perf_counter()
                with CaptureQueriesContext(connection) as queries:
                    response = self.refresh_queues(token)
                self.assertEqual(response.status_code, 200)
                sql = [q['sql'] for q in queries if 'FROM "grade_correction_requests"' in q['sql'] or 'FROM "class_list_change_requests"' in q['sql']]
                self.assertEqual(len(sql), 2)
                self.assertTrue(all('COUNT(' in q and 'DISTINCT' in q for q in sql))
                samples.append({'queries': len(queries), 'ms': round((perf_counter()-started)*1000, 3)})
            self.assertEqual(selector.call_count, 7)
        result = {'samples': samples, 'median_ms': median(row['ms'] for row in samples)}
        print('QUEUE_PERFORMANCE ' + json.dumps(result))
        if os.environ.get('TMP_ADMIN_EVIDENCE'):
            Path(os.environ['TMP_ADMIN_EVIDENCE'], 'queue-performance.json').write_text(json.dumps(result), encoding='utf-8')

    def test_concurrent_scope_change_during_poll_is_rejected_and_never_overwritten(self):
        from django.contrib.sessions.backends.db import SessionStore
        from django.contrib.sessions.models import Session
        from . import dashboard as selectors
        campus, a, b = self.multi_campus_cml()
        token = self.dashboard().context['dashboard_scope_token']
        key = self.client.session.session_key
        deadline = timezone.now()+timedelta(minutes=20)
        original = selectors.request_queues
        def changed_in_another_tab(*args, **kwargs):
            result = original(*args, **kwargs)
            concurrent = SessionStore(session_key=key)
            concurrent[ScopeService.SESSION_CAMPUS_KEY] = campus.pk
            concurrent.set_expiry(deadline)
            concurrent.save()
            return result
        with self.settings(SESSION_SAVE_EVERY_REQUEST=True), patch.object(selectors, 'request_queues', side_effect=changed_in_another_tab):
            self.assertEqual(self.refresh_queues(token).status_code, 409)
        saved = Session.objects.get(session_key=key)
        self.assertEqual(saved.expire_date, deadline)
        self.assertEqual(saved.get_decoded()[ScopeService.SESSION_CAMPUS_KEY], campus.pk)

    def test_refresh_preserves_supervision_and_cross_tenant_isolation(self):
        self.test_cross_tenant_and_campus_rows_are_excluded()
        response = self.refresh_queues()
        self.assertEqual(response.json()['correction']['pending_count'], 1)
        self.assertEqual(response.json()['cml']['pending_count'], 1)
        outside = Department.objects.create(tenant=self.tenant, campus=self.campus, code='UNSUP', name='Unsupervised')
        UserRole.objects.filter(user=self.faculty_user).update(department=outside)
        self.faculty_user.default_department = outside
        self.faculty_user.save(update_fields=['default_department'])
        response = self.refresh_queues()
        self.assertEqual(response.json()['correction']['pending_count'], 0)

    def test_refresh_preserves_existing_superuser_semantics(self):
        self.test_current_superuser_permission_semantics_are_preserved()
        response = self.refresh_queues()
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()['correction']['pending_count'], 1)
        self.assertEqual(response.json()['cml']['pending_count'], 1)


class FacultyDashboardReportingTests(TestCase):
    clone_offering = DashboardQueueTests.clone_offering
    cml = DashboardQueueTests.cml
    multi_campus_cml = DashboardQueueTests.multi_campus_cml

    def setUp(self):
        DashboardQueueTests.setUp(self)
        permission, _ = Permission.objects.get_or_create(
            code="faculty_assignments.read", defaults={"module": "faculty_assignments", "action": "read"},
        )
        RolePermission.objects.get_or_create(role=Role.objects.get(code="DEAN"), permission=permission)
        self.flags = (
            FeatureSettingsService.FACULTY_ACCOUNT_REVIEW_ENABLED_KEY,
            FeatureSettingsService.FACULTY_ASSIGNMENT_ACCEPTANCE_ANALYTICS_ENABLED_KEY,
        )
        for key in self.flags:
            SystemSettingService.set(key, True, tenant_id=self.tenant.pk, value_type="BOOL")

    def faculty(self, username, *, campus=None, legacy=False, active=True):
        campus = campus or self.campus
        user = User.objects.create_user(
            username=username, email=f"{username}@example.test", first_name=username, is_active=active,
            default_tenant=self.tenant, default_campus=campus, default_department=self.department,
        )
        UserRole.objects.create(
            user=user, role=Role.objects.get(code="FACULTY"),
            tenant=None if legacy else self.tenant, campus=None if legacy else campus,
            department=None if legacy else self.department,
        )
        return user

    def dashboard(self, **params):
        response = self.client.get(reverse("admin_portal:dashboard"), params)
        self.assertEqual(response.status_code, 200)
        return response

    def outstanding_offering(self, suffix, **kwargs):
        section = Section.objects.create(
            tenant=self.tenant, campus=self.campus, department=self.department, program=self.program,
            code=suffix, name=suffix,
        )
        return self.clone_offering(section_id=section.pk, **kwargs)

    def poll(self, token, *, details=False, **params):
        name = "assignment_acceptance_details" if details else "assignment_acceptance_summary"
        query = {"scope_token": token, "campus_scope": "authorized"}
        if details:
            query["campus_id"] = self.campus.pk
        return self.client.get(reverse("admin_portal:" + name), {**query, **params})

    def test_dashboard_defaults_to_authorized_campus_cards_and_counts_users_once(self):
        second, _, _ = self.multi_campus_cml()
        foreign_tenant = Tenant.objects.create(code="DASH-FOREIGN", name="Foreign")
        foreign = Campus.objects.create(tenant=foreign_tenant, code="FOREIGN", name="Foreign campus")
        before = self.dashboard()
        counts = {row["id"]: row["count"] for row in before.context["stats"]["user_campuses"]}
        self.assertEqual(set(counts), {self.campus.pk, second.pk})
        self.assertNotIn("users", before.context["stats"])
        for section in ("faculty_account_review", "assignment_acceptance"):
            self.assertEqual({row["id"] for row in before.context[section]["campuses"]}, set(counts))

        shared = self.faculty("dashboard-campus-membership")
        second_role = Role.objects.create(code="DASH-COUNT", name="Dashboard count fixture")
        UserRole.objects.create(user=shared, role=second_role, tenant=self.tenant, campus=self.campus)
        UserRole.objects.create(user=shared, role=second_role, tenant=self.tenant, campus=second)
        User.objects.create_user(
            username="foreign-campus-account", email="foreign-campus@example.test",
            default_tenant=foreign_tenant, default_campus=foreign,
        )
        counts_after = {row["id"]: row["count"] for row in self.dashboard().context["stats"]["user_campuses"]}
        self.assertEqual(counts_after, {campus_id: count + 1 for campus_id, count in counts.items()})
        self.assertEqual(self.client.session[ScopeService.SESSION_CAMPUS_KEY], self.campus.pk)

        UserPermission.objects.create(
            user=self.admin_user, permission=Permission.objects.get(code="users.read"),
            tenant=self.tenant, campus=second, grant_type="DENY",
        )
        denied = self.dashboard()
        self.assertEqual([row["id"] for row in denied.context["stats"]["user_campuses"]], [self.campus.pk])
        self.assertEqual([row["id"] for row in denied.context["faculty_account_review"]["campuses"]], [self.campus.pk])

    def test_empty_campus_drawers_and_failed_scope_requests_return_explicit_responses(self):
        self.multi_campus_cml()
        empty = Campus.objects.create(tenant=self.tenant, code="EMPTY", name="Empty campus")
        response = self.dashboard()
        token = response.context["assignment_acceptance_token"]
        account = self.client.get(reverse("admin_portal:faculty_account_review_details"), {
            "campus_id": empty.pk, "campus_scope": "authorized",
        })
        self.assertContains(account, "Empty campus")
        self.assertContains(account, "No faculty accounts qualify for review")
        acceptance = self.poll(token, details=True, campus_id=empty.pk)
        self.assertContains(acceptance, "Empty campus")
        self.assertContains(acceptance, "No eligible faculty assignments")
        failed = self.poll("invalid-token", details=True, campus_id=empty.pk)
        self.assertEqual(failed.status_code, 409)
        self.assertEqual(failed.json(), {"error": "scope_changed"})
        self.assertEqual(self.poll(token, details=True, campus_id="").status_code, 403)

    def test_accounts_require_no_current_load_and_protect_other_responsibilities(self):
        campus, _, other = self.multi_campus_cml()
        reviewer = self.faculty("Eligible reviewer", legacy=True)
        UserRole.objects.create(user=reviewer, role=Role.objects.get(code="FACULTY"),
                                tenant=self.tenant, campus=self.campus)
        UserRole.objects.create(user=reviewer, role=Role.objects.get(code="FACULTY"),
                                tenant=self.tenant, campus=campus)
        pending = self.faculty("Protected by pending")
        FacultyAssignment.objects.create(offering=self.offering, faculty_user=pending)
        elsewhere = self.faculty("Protected elsewhere")
        FacultyAssignment.objects.create(offering=other.offering, faculty_user=elsewhere)
        other_role = self.faculty("Protected institutional role")
        UserRole.objects.create(user=other_role, role=Role.objects.get(code="DEAN"), tenant=self.tenant, campus=self.campus)
        staff = self.faculty("Protected staff")
        staff.is_staff = True
        staff.save(update_fields=["is_staff"])
        self.faculty("Inactive faculty", active=False)
        User.objects.create_user(username="nonfaculty", email="nonfaculty@example.test")
        response = self.dashboard(campus_scope="authorized")
        counts = response.context["faculty_account_review"]
        self.assertEqual(counts["total"], 1)
        self.assertEqual([row["count"] for row in counts["campuses"]], [1, 1])
        report = self.client.get(reverse("admin_portal:faculty_account_review"), {"campus_scope": "authorized"})
        self.assertEqual(report.status_code, 200)
        self.assertContains(report, reviewer.email, count=2)
        for user in (pending, elsewhere, other_role, staff):
            self.assertNotContains(report, user.email)

    def test_account_drawer_matches_campus_counts_and_paginates(self):
        campus, _, _ = self.multi_campus_cml()
        for index in range(26):
            self.faculty(f"drawer-{index:02d}", campus=campus)
        other = self.faculty("other-campus-account")
        dashboard = self.dashboard(campus_scope="authorized")
        summary = {row["id"]: row["count"] for row in dashboard.context["faculty_account_review"]["campuses"]}
        self.assertEqual(summary[campus.pk], 26)
        self.assertContains(dashboard, f'data-campus-id="{campus.pk}"')
        self.assertNotContains(dashboard, "drawer-00@example.test")
        url = reverse("admin_portal:faculty_account_review_details")
        params = {"campus_scope": "authorized", "campus_id": campus.pk}
        first = self.client.get(url, params)
        self.assertContains(first, "26 accounts for IT/MIS review")
        self.assertContains(first, 'data-details-page="2"')
        self.assertEqual(len(first.context["page_obj"]), 25)
        self.assertNotContains(first, other.email)
        self.assertIn("no-store", first.headers["Cache-Control"])
        second = self.client.get(url, {**params, "page": 2})
        self.assertContains(second, "drawer-25@example.test")
        self.assertEqual(len(second.context["page_obj"]), 1)

    def test_account_drawer_rejects_scope_overrides_and_revoked_access(self):
        campus, _, _ = self.multi_campus_cml()
        other_tenant = type(self.tenant).objects.create(code="OTHER", name="Other tenant")
        external = Campus.objects.create(tenant=other_tenant, code="OTHER", name="Other campus")
        url = reverse("admin_portal:faculty_account_review_details")
        params = {"campus_scope": "authorized", "campus_id": campus.pk}
        self.dashboard(campus_scope="authorized")
        for restricted in (
            {"campus_id": campus.pk},
            {**params, "campus_id": external.pk},
            {**params, "campus_id": "invalid"},
            {"campus_scope": "authorized"},
            {**params, "scope_tenant_id": other_tenant.pk, "scope_campus_id": external.pk},
        ):
            with self.subTest(params=restricted):
                self.assertEqual(self.client.get(url, restricted).status_code, 403)
        self.assertEqual(self.client.session[ScopeService.SESSION_CAMPUS_KEY], self.campus.pk)
        self.assertEqual(self.client.get(url, params).status_code, 200)
        UserPermission.objects.create(
            user=self.admin_user, permission=Permission.objects.get(code="users.read"),
            tenant=self.tenant, campus=campus, grant_type="DENY",
        )
        self.assertEqual(self.client.get(url, params).status_code, 403)
        allowed = {**params, "campus_id": self.campus.pk}
        self.assertEqual(self.client.get(url, allowed).status_code, 200)
        SystemSettingService.set(self.flags[0], False, tenant_id=self.tenant.pk, value_type="BOOL")
        self.assertEqual(self.client.get(url, allowed).status_code, 403)

    def test_dean_with_inactive_scope_cannot_fall_back_to_unrelated_area_chairs(self):
        outside = Department.objects.create(tenant=self.tenant, campus=self.campus, code="UNSUP", name="Unsupervised")
        outside_program = Program.objects.create(
            tenant=self.tenant, campus=self.campus, department=outside, code="UNSUP", name="Unsupervised",
        )
        outside_section = Section.objects.create(
            tenant=self.tenant, campus=self.campus, department=outside, program=outside_program,
            code="UNSUP", name="Unsupervised",
        )
        outside_course = Course.objects.create(
            tenant=self.tenant, campus=self.campus, department=outside, code="UNSUP", title="Unsupervised course",
        )
        outside_offering = self.clone_offering(
            department_id=outside.pk, program_id=outside_program.pk,
            section_id=outside_section.pk, course_id=outside_course.pk,
        )
        pending = self.faculty("outside-dean-load")
        unassigned = self.faculty("outside-dean-account")
        UserRole.objects.filter(user__in=[pending, unassigned]).update(department=outside)
        FacultyAssignment.objects.create(offering=outside_offering, faculty_user=pending)
        inside_account = self.faculty("inside-dean-account")
        chair = User.objects.create_user(username="remediation-area-chair", email="chair-remediation@example.test")
        chair_role = Role.objects.create(code="REMEDIATION_AC", name="Fixture Area Chair")
        for department in (self.department, outside):
            UserRole.objects.create(
                user=chair, role=chair_role, tenant=self.tenant, campus=self.campus, department=department,
            )
        dean, _ = Role.objects.get_or_create(code="COLLEGE_DEAN", defaults={"name": "College Dean"})
        for permission_id in RolePermission.objects.filter(role__code="DEAN").values_list("permission_id", flat=True):
            RolePermission.objects.get_or_create(role=dean, permission_id=permission_id)
        UserRole.objects.filter(user=self.admin_user, role__code="DEAN").update(role=dean)
        active = self.dashboard()
        self.assertEqual(active.context["faculty_account_review"]["total"], 1)
        self.assertEqual(active.context["assignment_acceptance"]["campuses"][0]["total"], 1)
        report_url = reverse("admin_portal:faculty_account_review")
        self.assertContains(self.client.get(report_url), inside_account.email)
        self.assertNotContains(self.client.get(report_url), unassigned.email)
        drawer_url = reverse("admin_portal:faculty_account_review_details")
        drawer_params = {"campus_id": self.campus.pk}
        self.assertContains(self.client.get(drawer_url, drawer_params), inside_account.email)
        self.assertNotContains(self.client.get(drawer_url, drawer_params), unassigned.email)

        analytics_url = reverse("admin_portal:faculty_assignment_dashboard")
        analytics = self.client.get(analytics_url)
        self.assertEqual(analytics.context["overall_counts"]["assigned_count"], 1)
        self.assertNotContains(analytics, pending.first_name)
        Department.objects.filter(pk=self.department.pk).update(is_active=False)
        self.assertEqual(self.client.get(analytics_url).context["overall_counts"]["assigned_count"], 0)
        for params in ({}, {"campus_scope": "authorized"}):
            with self.subTest(mode=params):
                response = self.dashboard(**params)
                token = response.context["assignment_acceptance_token"]
                self.assertEqual(response.context["faculty_account_review"]["total"], 0)
                self.assertEqual([row["total"] for row in response.context["assignment_acceptance"]["campuses"]], [0])
                self.assertEqual([row["total"] for row in self.poll(token, **params).json()["campuses"]], [0])
                self.assertNotContains(self.poll(token, details=True, **params), pending.first_name)
                self.assertNotContains(self.client.get(report_url, params), unassigned.email)
                self.assertNotContains(self.client.get(drawer_url, {**params, **drawer_params}), inside_account.email)

        UserRole.objects.filter(user=self.admin_user, role=dean).update(campus=None, department=None)
        unrestricted_dean = self.dashboard(campus_scope="authorized")
        self.assertEqual(unrestricted_dean.context["assignment_acceptance"]["campuses"][0]["total"], 1)
        self.assertContains(self.client.get(report_url, {"campus_scope": "authorized"}), unassigned.email)

    def configure_december_review_scope(self):
        # The Staging evidence establishes the previous term end. The remaining
        # calendar boundaries are synthetic and internally consistent.
        self.campus.code = "NCBA-TAYTAY"
        self.campus.save(update_fields=["code"])
        AcademicYear.objects.filter(pk=self.academic_year.pk).update(
            code="AY2627", start_date=date(2026, 6, 1), end_date=date(2027, 5, 31),
        )
        Term.objects.filter(pk=self.term.pk).update(
            code="2ND-SEM", sequence_no=2, start_date=date(2026, 11, 3), end_date=date(2027, 4, 30),
        )
        self.academic_year.refresh_from_db()
        self.term.refresh_from_db()
        AcademicGovernanceService.set_active_scope(
            tenant_id=self.tenant.pk, academic_year=self.academic_year, term=self.term,
        )

    def historical_open_faculty(self):
        self.configure_december_review_scope()
        previous = Term.objects.create(
            tenant=self.tenant, academic_year=self.academic_year, code="1ST-SEM", name="First Semester",
            sequence_no=1, start_date=date(2026, 6, 1), end_date=date(2026, 10, 30),
        )
        faculty = self.faculty("historical-only-faculty")
        for index in range(5):
            offering = self.outstanding_offering(f"HISTORICAL-{index}", term_id=previous.pk, status="OPEN")
            FacultyAssignment.objects.create(
                faculty_user=faculty, offering=offering, is_primary=True, response_status="ACCEPTED",
                accepted_at=timezone.now(), accepted_by=faculty,
            )
        return faculty

    @patch("apps.admin_portal.dashboard.timezone.localdate", return_value=date(2026, 12, 17))
    def test_previous_open_loads_are_advisory_only_and_do_not_count_in_current_analytics(self, _review_date):
        faculty = self.historical_open_faculty()
        analytics = self.client.get(reverse("admin_portal:faculty_assignment_dashboard"), {"faculty_q": faculty.username})
        self.assertEqual(analytics.context["overall_counts"]["assigned_count"], 0)
        self.assertEqual(analytics.context["overall_counts"]["accepted_count"], 0)
        self.assertNotContains(analytics, "0.0% accepted")
        self.assertEqual(self.dashboard().context["faculty_account_review"]["total"], 1)
        drawer = self.client.get(reverse("admin_portal:faculty_account_review_details"), {
            "campus_scope": "authorized", "campus_id": self.campus.pk,
        })
        row, = drawer.context["page_obj"]
        self.assertEqual((row["pk"], row["current_load_count"], row["historical_open_count"]), (faculty.pk, 0, 5))
        self.assertContains(drawer, "Review outstanding academic obligations before deactivation.")
        self.assertTrue(LoginAccessService.exception_reason(faculty, self.campus.pk, self.term.pk))
        self.assertEqual(LoginAccessService.continuing_assignments(faculty.pk).count(), 5)
        faculty.refresh_from_db()
        self.assertFalse(faculty.login_disabled)

    @patch("apps.admin_portal.dashboard.timezone.localdate", return_value=date(2026, 12, 17))
    def test_advisory_keeps_ambiguous_and_current_obligations_and_limits_historical_counts(self, _review_date):
        campus, _, other = self.multi_campus_cml()
        faculty = self.historical_open_faculty()
        faculty_role = Role.objects.get(code="FACULTY")
        UserRole.objects.create(user=faculty, role=faculty_role, tenant=self.tenant, campus=campus)
        historical = Term.objects.get(tenant=self.tenant, code="1ST-SEM")
        remote_history = self.clone_offering(
            campus_id=campus.pk, department_id=other.offering.department_id,
            program_id=other.offering.program_id, course_id=other.offering.course_id,
            section_id=other.offering.section_id, term_id=historical.pk, status="OPEN",
        )
        FacultyAssignment.objects.create(faculty_user=faculty, offering=remote_history)
        ambiguous_term = Term.objects.create(
            tenant=self.tenant, academic_year=self.academic_year, code="AMBIGUOUS", name="No end",
            sequence_no=1,
        )
        ambiguous = self.faculty("ambiguous-load")
        FacultyAssignment.objects.create(
            faculty_user=ambiguous, offering=self.outstanding_offering("AMBIG", term_id=ambiguous_term.pk, status="OPEN"),
        )
        current = self.faculty("current-elsewhere")
        UserRole.objects.create(user=current, role=faculty_role, tenant=self.tenant, campus=campus)
        FacultyAssignment.objects.create(faculty_user=current, offering=other.offering)
        drawer_url = reverse("admin_portal:faculty_account_review_details")
        visible = self.dashboard().context["faculty_account_review"]
        self.assertEqual(visible["total"], 1)
        for campus_id, count in ((self.campus.pk, 5), (campus.pk, 1)):
            drawer = self.client.get(drawer_url, {"campus_scope": "authorized", "campus_id": campus_id})
            row, = drawer.context["page_obj"]
            self.assertEqual((row["pk"], row["historical_open_count"]), (faculty.pk, count))
            self.assertNotContains(drawer, current.email)
            self.assertNotContains(drawer, ambiguous.email)
        DashboardQueueTests.deny(self, "users.read")
        self.assertEqual(self.client.get(drawer_url, {"campus_id": self.campus.pk}).status_code, 403)

    @patch("apps.admin_portal.dashboard.timezone.localdate", return_value=date(2026, 12, 17))
    def test_advisory_counts_ended_prior_academic_year_without_releasing_other_tenant_protection(self, _review_date):
        self.configure_december_review_scope()
        faculty = self.faculty("prior-year-faculty")
        year = AcademicYear.objects.create(
            tenant=self.tenant, code="OLDER", name="Older calendar",
            start_date=self.academic_year.start_date - timedelta(days=365),
            end_date=self.academic_year.start_date - timedelta(days=1),
        )
        term = Term.objects.create(
            tenant=self.tenant, academic_year=year, code="OLDER", name="Older",
            start_date=year.start_date, end_date=year.end_date,
        )
        historical = self.outstanding_offering("OLDER", academic_year_id=year.pk, term_id=term.pk, status="OPEN")
        FacultyAssignment.objects.create(faculty_user=faculty, offering=historical)
        drawer_url = reverse("admin_portal:faculty_account_review_details")
        params = {"campus_id": self.campus.pk}
        drawer = self.client.get(drawer_url, params)
        row, = drawer.context["page_obj"]
        self.assertEqual((row["pk"], row["historical_open_count"]), (faculty.pk, 1))

        foreign = Tenant.objects.create(code="OBLIGATION", name="Other tenant")
        foreign_campus = Campus.objects.create(tenant=foreign, code="OTHER", name="Other campus")
        # Legacy foreign offering references must still protect the account.
        obligation = self.clone_offering(
            tenant_id=foreign.pk, campus_id=foreign_campus.pk, section_id=historical.section_id,
            academic_year_id=year.pk, term_id=term.pk, status="CLOSED",
        )
        FacultyAssignment.objects.create(faculty_user=faculty, offering=obligation)
        self.assertEqual(self.dashboard().context["faculty_account_review"]["total"], 0)
        self.assertNotContains(self.client.get(drawer_url, params), faculty.email)

    @patch("apps.admin_portal.dashboard.timezone.localdate", return_value=date(2026, 12, 17))
    def test_advisory_waives_only_authorized_faculty_campus_obligations(self, _review_date):
        campus, _, remote = self.multi_campus_cml()
        self.configure_december_review_scope()
        faculty = self.faculty("only-remote-history")
        previous = Term.objects.create(
            tenant=self.tenant, academic_year=self.academic_year, code="1ST-SEM", name="First Semester",
            sequence_no=1, start_date=date(2026, 6, 1), end_date=date(2026, 10, 30),
        )
        reference = remote.offering
        historical = self.clone_offering(
            campus_id=campus.pk, section_id=reference.section_id, program_id=reference.program_id,
            course_id=reference.course_id, department_id=reference.department_id, term_id=previous.pk, status="OPEN",
        )
        FacultyAssignment.objects.create(faculty_user=faculty, offering=historical)
        admin_scope = UserRole.objects.filter(user=self.admin_user, role__code="DEAN")
        faculty_role = Role.objects.get(code="FACULTY")
        remote_role = UserRole.objects.create(user=faculty, role=faculty_role, tenant=self.tenant, campus=campus)
        url = reverse("admin_portal:faculty_account_review_details")
        params = {"campus_scope": "authorized", "campus_id": self.campus.pk}

        admin_scope.update(campus=self.campus)
        self.assertEqual(self.dashboard().context["faculty_account_review"]["total"], 0)
        self.assertNotContains(self.client.get(url, params), faculty.email)
        self.assertEqual(self.client.get(url, {**params, "campus_id": campus.pk}).status_code, 403)

        admin_scope.update(campus=None)
        remote_role.is_active = False
        remote_role.save(update_fields=["is_active"])
        self.assertEqual(self.dashboard().context["faculty_account_review"]["total"], 0)
        self.assertNotContains(self.client.get(url, params), faculty.email)

        remote_role.is_active = True
        remote_role.save(update_fields=["is_active"])
        summary = self.dashboard().context["faculty_account_review"]
        self.assertEqual((summary["total"], [row["count"] for row in summary["campuses"]]), (1, [1, 1]))
        for campus_id, count in ((self.campus.pk, 0), (campus.pk, 1)):
            drawer = self.client.get(url, {**params, "campus_id": campus_id})
            row, = drawer.context["page_obj"]
            self.assertEqual((row["pk"], row["historical_open_count"]), (faculty.pk, count))
            self.assertContains(drawer, "Review outstanding academic obligations before deactivation.")

        UserPermission.objects.create(
            user=self.admin_user, permission=Permission.objects.get(code="users.read"),
            tenant=self.tenant, campus=campus, grant_type="DENY",
        )
        self.assertEqual(self.dashboard().context["faculty_account_review"]["total"], 0)
        self.assertNotContains(self.client.get(url, params), faculty.email)

    @patch("apps.admin_portal.dashboard.timezone.localdate", return_value=date(2026, 12, 17))
    def test_advisory_protects_incoherent_or_overlapping_calendars(self, _review_date):
        faculty = self.historical_open_faculty()
        previous = Term.objects.get(tenant=self.tenant, code="1ST-SEM")
        url = reverse("admin_portal:faculty_account_review_details")
        params = {"campus_scope": "authorized", "campus_id": self.campus.pk}

        def assert_protected():
            self.assertEqual(self.dashboard().context["faculty_account_review"]["total"], 0)
            self.assertNotContains(self.client.get(url, params), faculty.email)

        self.assertEqual(self.dashboard().context["faculty_account_review"]["total"], 1)
        for model, pk, field, value in (
            (Term, self.term.pk, "start_date", None),
            (Term, self.term.pk, "end_date", None),
            (Term, self.term.pk, "end_date", date(2027, 6, 1)),
            (Term, self.term.pk, "start_date", date(2027, 5, 1)),
            (Term, previous.pk, "start_date", None),
            (Term, previous.pk, "start_date", date(2026, 5, 31)),
            (Term, previous.pk, "end_date", date(2026, 11, 3)),
            (Term, previous.pk, "end_date", date(2026, 5, 31)),
            (Term, previous.pk, "sequence_no", 3),
        ):
            with self.subTest(term=pk, field=field, value=value):
                rows = model.objects.filter(pk=pk)
                original = rows.values_list(field, flat=True).get()
                rows.update(**{field: value})
                assert_protected()
                rows.update(**{field: original})

        prior_year = AcademicYear.objects.create(
            tenant=self.tenant, code="OVERLAP", name="Overlapping prior year",
            start_date=date(2025, 6, 1), end_date=date(2026, 12, 15),
        )
        prior = Term.objects.create(
            tenant=self.tenant, academic_year=prior_year, code="OVERLAP", name="Overlap",
            start_date=date(2026, 10, 1), end_date=date(2026, 11, 15),
        )
        offering = self.outstanding_offering("OVERLAP", academic_year_id=prior_year.pk, term_id=prior.pk, status="OPEN")
        FacultyAssignment.objects.create(faculty_user=faculty, offering=offering)
        assert_protected()

    def test_account_review_shares_login_protection_for_admin_grants_and_continuing_loads(self):
        direct_admin = self.faculty("direct-admin-protected")
        next_load = self.faculty("next-term-protected")
        negative_only = self.faculty("deny-only-review")
        revoked = self.faculty("revoked-grant-review")
        retired = self.faculty("retired-load-review")
        eligible = self.faculty("unassigned-review")
        permission = Permission.objects.get(code="admin_portal.access")
        for user, grant in ((direct_admin, "ALLOW"), (direct_admin, "DENY"), (negative_only, "DENY")):
            UserPermission.objects.create(
                user=user, permission=permission, grant_type=grant, tenant=self.tenant, campus=self.campus,
            )
        revoked_grant = UserPermission.objects.create(user=revoked, permission=permission, grant_type="ALLOW")
        revoked_grant.delete()
        next_term = Term.objects.create(
            tenant=self.tenant, academic_year=self.academic_year, code="NEXT", name="Next term",
            start_date=timezone.localdate() + timedelta(days=90),
        )
        continuing = self.outstanding_offering("OPEN-NEXT", term_id=next_term.pk, status=CourseOffering.Status.OPEN)
        FacultyAssignment.objects.create(offering=continuing, faculty_user=next_load)
        FacultyAssignment.objects.create(offering=continuing, faculty_user=retired, is_active=False)
        closed = self.outstanding_offering("CLOSED-NEXT", term_id=next_term.pk, status=CourseOffering.Status.CLOSED)
        FacultyAssignment.objects.create(offering=closed, faculty_user=retired)
        historical_term = Term.objects.create(
            tenant=self.tenant, academic_year=self.academic_year, code="RETIRED", name="Retired term",
            end_date=timezone.localdate() - timedelta(days=365),
        )
        archived = self.outstanding_offering("ARCHIVED-LOAD", term_id=historical_term.pk, status=CourseOffering.Status.ARCHIVED)
        FacultyAssignment.objects.create(offering=archived, faculty_user=retired)
        protected = (direct_admin, next_load)
        candidates = (negative_only, revoked, retired, eligible)
        for user in protected + candidates:
            self.assertEqual(bool(LoginAccessService.exception_reason(user, self.campus.pk, self.term.pk)), user in protected)
        dashboard = self.dashboard()
        self.assertEqual(dashboard.context["faculty_account_review"]["total"], len(candidates))
        report = self.client.get(reverse("admin_portal:faculty_account_review"))
        self.assertEqual({row["email"] for row in report.context["page_obj"]}, {user.email for user in candidates})
        for user in protected:
            user.refresh_from_db()
            self.assertFalse(user.login_disabled)
            self.assertNotContains(report, user.email)

    def test_acceptance_summary_and_details_include_only_eligible_null_program_offerings(self):
        campus, _, _ = self.multi_campus_cml()
        unprogrammed = self.outstanding_offering("NO-PROGRAM", program_id=None)
        pending = self.faculty("null-program-pending")
        completed = self.faculty("null-program-accepted")
        FacultyAssignment.objects.create(offering=unprogrammed, faculty_user=pending)
        FacultyAssignment.objects.create(offering=unprogrammed, faculty_user=self.faculty_user)
        FacultyAssignment.objects.create(
            offering=unprogrammed, faculty_user=completed, response_status="ACCEPTED", accepted_at=timezone.now(),
        )
        inactive_program = Program.objects.create(
            tenant=self.tenant, campus=self.campus, department=self.department,
            code="RETIRED-PROGRAM", name="Retired program", is_active=False,
        )
        rotated_program = Program.objects.get(tenant=self.tenant, campus=campus)
        for suffix, program in (("INACTIVE-PROGRAM", inactive_program), ("OTHER-CAMPUS-PROGRAM", rotated_program)):
            assignment = self.outstanding_offering(suffix, program_id=program.pk)
            FacultyAssignment.objects.create(offering=assignment, faculty_user=self.faculty(suffix))
        # A malformed foreign-tenant record carrying this term must still be outside the report.
        foreign_tenant = Tenant.objects.create(code="ACCEPTANCE-FOREIGN", name="Foreign")
        foreign_campus = Campus.objects.create(tenant=foreign_tenant, code="FOREIGN", name="Foreign campus")
        foreign_offering = self.clone_offering(tenant_id=foreign_tenant.pk, campus_id=foreign_campus.pk, program_id=None)
        FacultyAssignment.objects.create(offering=foreign_offering, faculty_user=pending)

        params = {"campus_scope": "authorized"}
        dashboard = self.dashboard(**params)
        token = dashboard.context["assignment_acceptance_token"]
        expected = [(self.campus.pk, 1, 3), (campus.pk, 1, 1)]
        self.assertEqual(
            [(row["id"], row["complete"], row["total"]) for row in dashboard.context["assignment_acceptance"]["campuses"]],
            expected,
        )
        refreshed = self.poll(token, **params)
        self.assertEqual([(row["id"], row["complete"], row["total"]) for row in refreshed.json()["campuses"]], expected)
        drawer = self.poll(token, details=True, **params)
        self.assertEqual(
            {row["faculty_user_id"]: (row["accepted"], row["outstanding"]) for row in drawer.context["page_obj"]},
            {pending.pk: (0, 1), self.faculty_user.pk: (1, 1), completed.pk: (1, 0)},
        )
        request = dashboard.wsgi_request
        self.assertFalse(AdminScopeService.scoped_faculty_assignments(request).filter(offering=unprogrammed).exists())

    def test_acceptance_metrics_and_drawer_agree_without_expiring_assignments(self):
        partial = self.faculty("Partially accepted faculty")
        closed = self.outstanding_offering("CLOSED", status=CourseOffering.Status.CLOSED)
        archived = self.outstanding_offering("ARCHIVED", status=CourseOffering.Status.ARCHIVED)
        accepted = FacultyAssignment.ResponseStatus.ACCEPTED
        FacultyAssignment.objects.create(
            offering=self.offering, faculty_user=partial, accepted_at=timezone.now(),
            accepted_by=self.admin_user, response_status=accepted,
        )
        pending = FacultyAssignment.objects.create(
            offering=closed, faculty_user=partial, response_due_at=timezone.now() - timedelta(days=1),
        )
        FacultyAssignment.objects.create(offering=archived, faculty_user=self.faculty("Archived only"))
        FacultyAssignment.objects.create(
            offering=closed, faculty_user=self.faculty("Former active load"), is_active=False,
        )
        malformed = self.faculty("Missing acceptance timestamp")
        FacultyAssignment.objects.create(offering=closed, faculty_user=malformed, response_status=accepted)
        for status in (FacultyAssignment.ResponseStatus.EXPIRED, FacultyAssignment.ResponseStatus.DECLINED,
                       FacultyAssignment.ResponseStatus.CLARIFICATION_REQUESTED):
            FacultyAssignment.objects.create(offering=closed, faculty_user=self.faculty(status), response_status=status)
        response = self.dashboard()
        self.assertNotContains(response, partial.first_name)
        summary = response.context["assignment_acceptance"]
        self.assertEqual((summary["campuses"][0]["complete"], summary["campuses"][0]["total"]), (1, 6))
        token = response.context["assignment_acceptance_token"]
        poll = self.poll(token)
        self.assertEqual(poll.status_code, 200)
        self.assertEqual(poll.json()["campuses"], summary["campuses"])
        self.assertIn("no-store", poll.headers["Cache-Control"])
        self.assertIn("PST", poll.json()["checked_at"])
        detail = self.poll(token, details=True)
        self.assertEqual(detail.status_code, 200)
        rows = list(detail.context["page_obj"])
        self.assertEqual(len(rows), 6)
        self.assertEqual(sum(row["outstanding"] == 0 for row in rows), summary["campuses"][0]["complete"])
        for column in ("Faculty Member", "Accepted", "Not Yet Accepted"):
            self.assertContains(detail, f'<th scope="col">{column}</th>', html=True)
        row = next(row for row in rows if row["faculty_user_id"] == partial.pk)
        self.assertEqual((row["accepted"], row["outstanding"]), (1, 1))
        pending.refresh_from_db()
        self.assertEqual(pending.response_status, FacultyAssignment.ResponseStatus.PENDING)

    def test_same_faculty_is_assessed_independently_at_each_authorized_campus(self):
        campus, _, other = self.multi_campus_cml()
        UserRole.objects.create(user=self.faculty_user, role=Role.objects.get(code="FACULTY"),
                                tenant=self.tenant, campus=campus)
        FacultyAssignment.objects.create(offering=other.offering, faculty_user=self.faculty_user)
        response = self.dashboard(campus_scope="authorized")
        summary = response.context["assignment_acceptance"]
        self.assertEqual([(row["code"], row["complete"], row["total"]) for row in summary["campuses"]],
                         [(self.campus.code, 1, 1), (campus.code, 1, 2)])
        token = response.context["assignment_acceptance_token"]
        details = self.poll(token, details=True, campus_scope="authorized", campus_id=campus.pk)
        self.assertEqual(details.context["campus"]["id"], campus.pk)
        self.assertEqual(
            {row["faculty_user_id"]: row["outstanding"] for row in details.context["page_obj"]},
            {other.faculty_requester_id: 0, self.faculty_user.id: 1},
        )
        selected = self.poll(token, details=True, campus_id=self.campus.pk)
        self.assertEqual(
            [(row["faculty_user_id"], row["outstanding"]) for row in selected.context["page_obj"]],
            [(self.faculty_user.id, 0)],
        )
        self.assertEqual(self.poll(token, details=True, campus_scope="authorized", campus_id="invalid").status_code, 403)

    @override_settings(SESSION_SAVE_EVERY_REQUEST=True)
    def test_poll_direct_deny_scope_change_and_idle_deadline(self):
        campus, _, _ = self.multi_campus_cml()
        response = self.dashboard(campus_scope="authorized")
        token = response.context["assignment_acceptance_token"]
        session_key = self.client.session.session_key
        deadline = Session.objects.get(session_key=session_key).expire_date
        response = self.poll(token, campus_scope="authorized")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(Session.objects.get(session_key=session_key).expire_date, deadline)
        self.assertFalse(response.cookies)
        self.assertEqual(self.poll(token, campus_scope="authorized", scope_campus_id=campus.pk).status_code, 409)
        self.assertEqual(self.client.session[ScopeService.SESSION_CAMPUS_KEY], self.campus.pk)
        UserPermission.objects.create(
            user=self.admin_user, permission=Permission.objects.get(code="faculty_assignments.read"),
            tenant=self.tenant, campus=campus, grant_type="DENY",
        )
        self.assertEqual(self.poll(token, campus_scope="authorized", details=True).status_code, 409)
        filtered = self.dashboard(campus_scope="authorized")
        self.assertEqual([row["id"] for row in filtered.context["assignment_acceptance"]["campuses"]], [self.campus.pk])
        token = filtered.context["assignment_acceptance_token"]
        DashboardQueueTests.deny(self, "faculty_assignments.read")
        self.assertEqual(self.poll(token, campus_scope="authorized").status_code, 403)
        self.assertEqual(self.client.get(reverse("admin_portal:faculty_account_review")).status_code, 403)

    def test_disabled_and_missing_configuration_states(self):
        AcademicGovernanceService.set_active_scope(tenant_id=self.tenant.pk, academic_year=None, term=None)
        response = self.dashboard()
        self.assertFalse(response.context["faculty_account_review"]["configured"])
        self.assertFalse(response.context["assignment_acceptance"]["configured"])
        for key in self.flags:
            SystemSettingService.set(key, False, tenant_id=self.tenant.pk, value_type="BOOL")
        response = self.dashboard()
        self.assertNotContains(response, 'id="faculty-account-review"')
        self.assertNotContains(response, 'id="assignment-acceptance"')
        self.assertEqual(self.poll("invalid").status_code, 403)

    def test_report_query_count_is_bounded_as_faculty_rows_grow(self):
        token = self.dashboard().context["assignment_acceptance_token"]
        report = reverse("admin_portal:faculty_account_review")
        def measure():
            with CaptureQueriesContext(connection) as queries:
                response = self.poll(token, details=True)
                self.assertEqual(response.status_code, 200)
            with CaptureQueriesContext(connection) as account_queries:
                self.assertEqual(self.client.get(report).status_code, 200)
            with CaptureQueriesContext(connection) as summary_queries:
                self.assertEqual(self.poll(token).status_code, 200)
            return len(queries), len(account_queries), len(summary_queries)
        FacultyAssignment.objects.create(offering=self.offering, faculty_user=self.faculty("first-outstanding"))
        self.faculty("first-review")
        before = measure()
        for index in range(28):
            FacultyAssignment.objects.create(offering=self.offering, faculty_user=self.faculty(f"outstanding-{index}"))
            self.faculty(f"review-{index}")
        after = measure()
        self.assertEqual(after, before)
        if os.environ.get("TMP_ADMIN_REMEDIATION_EVIDENCE"):
            print(f"REPORT_SQL (drawer, account report, acceptance summary) before={before} after={after}")
