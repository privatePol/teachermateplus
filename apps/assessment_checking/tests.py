import importlib.util
import json
import os
from pathlib import Path
from unittest import skipUnless
from unittest.mock import patch

from django.core.exceptions import PermissionDenied, ValidationError
from django.db import IntegrityError, OperationalError, connection, transaction
from django.db.migrations.exceptions import IrreversibleError
from django.db.migrations.executor import MigrationExecutor
from django.test import Client, TransactionTestCase, override_settings
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from django.utils import timezone

from apps.academics.services import AcademicGovernanceService
from apps.academics.models import FacultyAssignment
from apps.auditlog.models import AuditLog
from apps.departmental_exams import set_modes
from apps.core.services.menu import MenuService
from apps.core.services.settings import SystemSettingService
from apps.departmental_exams import tests_personalized_answer_sheets as fixtures
from apps.departmental_exams import tests_section_ab_versions as section_fixtures
from apps.departmental_exams.tests_stage6_generation import Stage6BGenerationFixtureMixin
from apps.departmental_exams.models import (
    CourseExamConfiguration, ExaminationCycle, FacultyContribution,
    FacultyContributionEligibilitySource, Question, CycleCourse, QuestionnaireLegacyCampusCoverage,
    QuestionnairePrintRelease, _classification_service_scope,
)
from apps.departmental_exams.personalized_answer_sheets import PersonalizedAnswerSheetService
from apps.departmental_exams.stage4_test_support import Stage4TestCase
from apps.departmental_exams.questionnaire_printing import QuestionnairePrintReleaseService
from apps.enrollment.models import Enrollment
from apps.rbac.models import Permission, UserPermission
from apps.students.models import Student

from .models import AnswerKeyVersion, AnswerSheetIssue, AssessmentSitting, CheckingAssessment
from .printing import (
    BLANK_LETTER, COLUMN_X, PAGE_POINTS, QR_LEFT, QR_REGION_POINTS, QR_SIZE, QR_TOP, RADIUS, REGISTRATION_LINES, ROW_Y, sheet_pdf,
)
from . import services


@override_settings(ALLOWED_HOSTS=["testserver"])
class CheckingTests(Stage4TestCase):
    _make_revision = fixtures.PersonalizedAnswerSheetTests._make_revision
    _release = fixtures.PersonalizedAnswerSheetTests._release
    _student = fixtures.PersonalizedAnswerSheetTests._student

    def setUp(self):
        super().setUp()
        self.faculty = self.make_user("checking-faculty", self.department,
                                      ("faculty_portal.access", services.FACULTY_PERMISSION))
        self.delegate = self.make_user("checking-delegate", self.department,
                                        ("admin_portal.access", services.ADMIN_PERMISSION))
        self.manager_user = self.make_user("checking-manager", self.department,
                                           ("admin_portal.access", "departmental_exams.manage_exam_generation"))
        self.parent = self.make_course()
        self.offering = self.parent.offering_snapshots.get().offering
        AcademicGovernanceService.set_active_scope(tenant_id=self.tenant.pk, academic_year=self.year, term=self.term)
        self.assignment = FacultyAssignment.objects.create(
            tenant=self.tenant, campus=self.campus, offering=self.offering,
            faculty_user=self.faculty, response_status="ACCEPTED", is_primary=True,
            accepted_by=self.faculty, accepted_at=timezone.now(),
        )
        self.enrollment = self._student("AC-001")
        self.enable()

    def enable(self, enabled=True):
        SystemSettingService.set("FEATURE_ASSESSMENT_CHECKING_ENABLED", enabled, tenant_id=self.tenant.id, value_type="BOOL")

    def register(self, count=3):
        return services.register(self.faculty, self.offering.id, portal="FACULTY",
                                 title="Quiz 1", question_count=count, answers="A" * count)

    def issue(self, assessment):
        return services.issue_sheet(self.faculty, assessment.sittings.get(number=1).id,
                                    self.enrollment.id, portal="FACULTY")

    def test_feature_and_navigation_direct_url(self):
        url = reverse("assessment_checking_faculty:index")
        client = Client()
        client.force_login(self.faculty)
        self.enable(False)
        self.assertEqual(client.get(url).status_code, 403)
        self.assertFalse(any(g["group"].code == "ASSESSMENT_CHECKING" for g in
                             MenuService.get_menu_tree(self.faculty, "FACULTY", self.tenant.id, self.campus.id)))
        with self.assertRaises(PermissionDenied):
            self.register()
        self.enable()
        self.assertEqual(client.get(url).status_code, 200)
        self.assertTrue(any(g["group"].code == "ASSESSMENT_CHECKING" for g in
                            MenuService.get_menu_tree(self.faculty, "FACULTY", self.tenant.id, self.campus.id)))

    def test_direct_deny_and_foreign_faculty(self):
        assessment = self.register()
        issue = self.issue(assessment)
        other = self.make_user("checking-other", self.department, ("faculty_portal.access", services.FACULTY_PERMISSION))
        with self.assertRaises(PermissionDenied):
            services.resolve_qr(other, services.qr_token(issue), portal="FACULTY")
        UserPermission.objects.create(user=self.faculty, permission=Permission.objects.get(code=services.FACULTY_PERMISSION),
                                      tenant=self.tenant, campus=self.campus, grant_type="DENY")
        with self.assertRaises(PermissionDenied):
            services.resolve_qr(self.faculty, services.qr_token(issue), portal="FACULTY")

    def test_detail_issuance_history_has_bounded_queries_and_preserves_actions(self):
        assessment = self.register()
        original = self.issue(assessment)
        client = Client()
        client.force_login(self.faculty)
        route = reverse("assessment_checking_faculty:detail", args=[assessment.pk]) + "?advanced=1"

        def measure():
            with CaptureQueriesContext(connection) as queries:
                response = client.get(route)
            self.assertEqual(response.status_code, 200)
            history_queries = sum(
                "assessment_checking_answersheetissue" in query["sql"].lower()
                and query["sql"].lstrip().upper().startswith("SELECT")
                for query in queries.captured_queries
            )
            return response, history_queries, len(queries)

        first, first_history, first_total = measure()
        self.assertEqual(first.content.count(b'name="action" value="replace"'), 1)
        replacement = services.issue_sheet(
            self.faculty, original.sitting_id, original.enrollment_id, portal="FACULTY",
            replace_id=original.pk, reason="Synthetic replacement",
        )
        for index in range(2, 11):
            enrollment = self._student(f"AC-HISTORY-{index}")
            services.issue_sheet(self.faculty, original.sitting_id, enrollment.pk, portal="FACULTY")
        expanded, expanded_history, expanded_total = measure()
        self.assertEqual(first_history, 1)
        self.assertEqual(expanded_history, 1)
        self.assertLessEqual(expanded_total, first_total + 2)
        self.assertContains(expanded, "Superseded")
        self.assertEqual(expanded.content.count(b'name="action" value="replace"'), 10)
        self.assertContains(expanded, f'name="issue" value="{replacement.pk}"')
        self.assertNotContains(expanded, f'name="issue" value="{original.pk}"')

        self.enable(False)
        self.assertEqual(client.get(route).status_code, 403)
        self.enable()
        UserPermission.objects.create(
            user=self.faculty, permission=Permission.objects.get(code=services.FACULTY_PERMISSION),
            tenant=self.tenant, campus=self.campus, grant_type="DENY",
        )
        self.assertEqual(client.get(route).status_code, 403)

    def test_consolidated_permissions_preserve_explicit_assignment_and_direct_deny(self):
        from apps.core.services.permissions import PermissionService

        def compare(actor, portal, campus):
            checking = services.ADMIN_PERMISSION if portal == "ADMIN" else services.FACULTY_PERMISSION
            access = "admin_portal.access" if portal == "ADMIN" else "faculty_portal.access"
            expected = PermissionService.has_assigned_permission(
                actor, checking, self.tenant.pk, campus.pk,
            ) and PermissionService.has_permission(actor, access, self.tenant.pk, campus.pk)
            self.assertEqual(services.has_checking_permissions(actor, portal, self.tenant.pk, campus.pk), expected)

        for actor in (self.faculty, self.delegate, self.admin):
            for portal in ("FACULTY", "ADMIN"):
                for campus in (self.campus, self.other_campus):
                    compare(actor, portal, campus)

        # The superuser portal shortcut must not supply the explicit
        # Assessment Checking assignment.
        self.assertFalse(services.has_checking_permissions(self.admin, "ADMIN", self.tenant.pk, self.campus.pk))
        UserPermission.objects.create(
            user=self.admin, permission=Permission.objects.get(code=services.ADMIN_PERMISSION),
            tenant=self.tenant, campus=self.campus, grant_type="ALLOW",
        )
        compare(self.admin, "ADMIN", self.campus)
        self.assertTrue(services.has_checking_permissions(self.admin, "ADMIN", self.tenant.pk, self.campus.pk))

        UserPermission.objects.create(
            user=self.faculty, permission=Permission.objects.get(code="faculty_portal.access"),
            tenant=self.tenant, campus=self.campus, grant_type="DENY",
        )
        compare(self.faculty, "FACULTY", self.campus)
        self.assertFalse(services.has_checking_permissions(self.faculty, "FACULTY", self.tenant.pk, self.campus.pk))

    def test_delegated_scope(self):
        assessment = services.register(self.delegate, self.offering.id, portal="ADMIN",
                                        title="Delegated", question_count=1, answers="B")
        self.assertEqual(assessment.registered_by, self.delegate)
        foreign = self.make_user("checking-north", self.other_department, ("admin_portal.access", services.ADMIN_PERMISSION))
        with self.assertRaises(PermissionDenied):
            services.register(foreign, self.offering.id, portal="ADMIN", title="Foreign", question_count=1, answers="B")
        with self.assertRaises(PermissionDenied):
            services.register(self.faculty, self.offering.id, portal="ADMIN", title="Wrong portal", question_count=1, answers="B")

    def test_delegated_permission_cannot_inherit_sibling_scope_from_unrelated_role(self):
        from apps.academics.models import CourseOffering, Section
        from apps.rbac.models import Role, UserRole
        from apps.tenants.models import Department, Program

        sibling = Department.objects.create(tenant=self.tenant, campus=self.campus, code="SIB", name="Sibling")
        program = Program.objects.create(tenant=self.tenant, campus=self.campus, department=sibling,
                                         code="SIB-P", name="Sibling program")
        section = Section.objects.create(tenant=self.tenant, campus=self.campus, department=sibling,
                                         program=program, code="SIB-S", name="Sibling section")
        offering = CourseOffering.objects.create(
            tenant=self.tenant, campus=self.campus, department=sibling, program=program, section=section,
            academic_year=self.year, term=self.term, course=self.offering.course,
        )
        unrelated = Role.objects.create(code="AC_SIBLING", name="Unrelated sibling access")
        UserRole.objects.create(user=self.delegate, tenant=self.tenant, campus=self.campus,
                                department=sibling, role=unrelated)
        with self.assertRaisesMessage(PermissionDenied, "grant does not cover"):
            services.register(self.delegate, offering.id, portal="ADMIN", title="Sibling", question_count=1, answers="A")

    def test_admin_registration_route_and_scope(self):
        client = Client()
        client.force_login(self.delegate)
        page = reverse("assessment_checking_admin:offering", args=[self.offering.pk])
        self.assertEqual(client.get(page).status_code, 200)
        response = client.post(page, {"title": "Admin registered", "question_count": 2, "answers": "BD"})
        self.assertEqual(response.status_code, 302)
        assessment = CheckingAssessment.objects.get(title="Admin registered")
        self.assertEqual(assessment.registered_by_id, self.delegate.id)
        self.assertEqual(client.get(response.url).status_code, 200)

    def test_standalone_key_versions_and_special_sitting(self):
        assessment = self.register()
        issue = self.issue(assessment)
        original = issue.answer_key
        amended = services.amend_key(self.faculty, assessment.id, portal="FACULTY", answers="BCD")
        self.assertEqual(amended.version, 2)
        original.refresh_from_db()
        self.assertEqual(original.answers, ["A"] * 3)
        original.answers = ["B"] * 3
        with self.assertRaises(ValidationError):
            original.save()
        with self.assertRaises(ValidationError):
            assessment.keys.update(answers=["D"] * 3)
        special = services.add_special_sitting(self.faculty, assessment.id, portal="FACULTY", label="Makeup")
        special_issue = services.issue_sheet(self.faculty, special.id, self.enrollment.id, portal="FACULTY")
        self.assertNotEqual(special_issue.public_id, issue.public_id)
        self.assertEqual(special_issue.answer_key_id, amended.id)
        self.assertEqual(issue.answer_key_id, original.id)

    def test_qr_authenticity_issuance_replacement_and_void(self):
        assessment = self.register()
        issue = self.issue(assessment)
        token = services.qr_token(issue)
        self.assertEqual(services.resolve_qr(self.faculty, token, portal="FACULTY"), issue)
        with self.assertRaises(PermissionDenied):
            services.resolve_qr(self.faculty, token[:8] + ("Z" if token[8] != "Z" else "Y") + token[9:], portal="FACULTY")
        with self.assertRaises(ValidationError):
            self.issue(assessment)
        replacement = services.issue_sheet(self.delegate, issue.sitting_id, self.enrollment.id,
                                           portal="ADMIN", replace_id=issue.id, reason="Damaged paper")
        issue.refresh_from_db()
        self.assertEqual(issue.status, AnswerSheetIssue.Status.SUPERSEDED)
        self.assertEqual(replacement.answer_key_id, issue.answer_key_id)
        self.assertEqual(replacement.attempt, 2)
        with self.assertRaises(PermissionDenied):
            services.resolve_qr(self.faculty, token, portal="FACULTY")
        services.void_sheet(self.faculty, replacement.id, portal="FACULTY", reason="Wrong sitting")
        with self.assertRaises(PermissionDenied):
            services.resolve_qr(self.faculty, services.qr_token(replacement), portal="FACULTY")
        self.assertEqual(AnswerSheetIssue.objects.count(), 2)

    def _generated(self, classification):
        # Build a classified cycle course before creating immutable generation records.
        cycle = self.make_cycle(status=ExaminationCycle.Status.OPEN, scope_suffix="GEN")
        cycle.processing_mode = ExaminationCycle.ProcessingMode.AUTOMATIC_GENERATION
        cycle.save(update_fields=["processing_mode", "updated_at"])
        self.parent = self.make_course(cycle=cycle, department=None, code="GEN")
        with _classification_service_scope():
            CycleCourse.objects.filter(pk=self.parent.pk).update(exam_classification=classification)
        self.parent.refresh_from_db()
        self.offering = self.parent.offering_snapshots.get().offering
        AcademicGovernanceService.set_active_scope(
            tenant_id=self.tenant.pk, academic_year=self.offering.academic_year, term=self.offering.term,
        )
        self.assignment = FacultyAssignment.objects.create(
            tenant=self.tenant, campus=self.campus, offering=self.offering, faculty_user=self.faculty,
            response_status="ACCEPTED", is_primary=True, accepted_by=self.faculty, accepted_at=timezone.now(),
        )
        self.configuration = self.make_configuration(self.parent, workflow=CourseExamConfiguration.WorkflowStatus.CLOSED,
                                                     opened_at=timezone.now()-timezone.timedelta(days=2))
        self.contribution = FacultyContribution.objects.create(
            cycle_course=self.parent, faculty_user=self.faculty, source_assignment=self.assignment,
            source_campus=self.campus, quota_snapshot=50, configuration_revision_snapshot=self.configuration.revision,
            status=FacultyContribution.Status.SUBMITTED, submitted_at=timezone.now(),
        )
        FacultyContributionEligibilitySource.objects.create(
            contribution=self.contribution, assignment=self.assignment, assignment_id_snapshot=self.assignment.id,
            offering_id_snapshot=self.offering.id, tenant_id_snapshot=self.tenant.id, campus_id_snapshot=self.campus.id,
        )
        self.questions = [
            Question.objects.create(contribution=self.contribution, question_text=f"Question {number}",
                                    choice_a="A", choice_b="B", choice_c="C", choice_d="D",
                                    correct_answer="A", difficulty="EASY", position=number)
            for number in range(1, 51)
        ]
        self.revision = self._make_revision(revision_number=1, item_count=50)
        self.enrollment = self._student("GEN-001")
        release = self._release()
        PersonalizedAnswerSheetService.prepare(contribution=self.contribution, release_id=release.id,
                                               offering_id=self.offering.id, actor=self.faculty)
        return release

    def test_generated_exact_personalized_assignment_and_key(self):
        release = self._generated("DEPARTMENTAL")
        assessment = services.register(self.faculty, self.offering.id, portal="FACULTY",
                                        title="Midterm", release_id=release.id)
        result = self.issue(assessment)
        self.assertEqual(assessment.generation_revision, self.revision)
        self.assertEqual(result.personalized_assignment.set_code, result.answer_key.set_code)
        self.assertEqual(result.answer_key.generated_set.generation_revision, self.revision)
        self.assertEqual(result.answer_key.answers, ["A"] * 50)
        # Central scoring consumes the exact key of this issued set.
        from copy import copy
        from types import SimpleNamespace
        from . import review
        capture = SimpleNamespace(issue=result, payload={"count": 50, "marks": "As" * 50},
                                  held=False, review_number=None)
        self.assertEqual(review.summary(capture, assessment)[-1], 50)
        capture.issue = copy(result)
        capture.issue.answer_key = assessment.keys.exclude(pk=result.answer_key_id).get()
        with self.assertRaises(review.ReviewConflict):
            review.key_answers(capture, assessment)
        with self.assertRaises(ValidationError):
            services.amend_key(self.faculty, assessment.id, portal="FACULTY", answers="C"*50)
        self.assertEqual(self.revision.generated_sets.count(), 2)

    def test_generated_standardized_keeps_revision(self):
        release = self._generated("STANDARDIZED")
        assessment = services.register(self.delegate, self.offering.id, portal="ADMIN",
                                        title="Standardized", release_id=release.id)
        self.assertEqual(assessment.kind, CheckingAssessment.Kind.STANDARDIZED)
        self.assertEqual(assessment.keys.count(), 2)

    def test_print_response_and_input_bounds(self):
        with self.assertRaises(ValidationError):
            self.register(76)
        assessment = self.register(1)
        client = Client()
        client.force_login(self.faculty)
        response = client.post(reverse("assessment_checking_faculty:detail", args=[assessment.pk]), {
            "action": "issue", "sitting": assessment.sittings.get().pk, "enrollment": self.enrollment.pk,
        })
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response["Content-Type"], "application/pdf")
        self.assertTrue(response.content.startswith(b"%PDF"))
        from io import BytesIO
        from pypdf import PdfReader
        text = PdfReader(BytesIO(response.content)).pages[0].extract_text()
        self.assertIn(assessment.title.upper(), text)
        self.assertIn(f"{self.offering.campus.name.upper()}", text)
        self.assertIn("GRADING PERIOD: NOT ASSIGNED", text)

    def test_qr_rejects_other_tenant_and_disabled_feature(self):
        from apps.rbac.models import UserRole
        assessment = self.register()
        issue = self.issue(assessment)
        foreign = self.make_user("checking-foreign", self.department, ("admin_portal.access", services.ADMIN_PERMISSION))
        UserRole.objects.filter(user=foreign).update(tenant=self.other_tenant, campus=None, department=None)
        with self.assertRaises(PermissionDenied):
            services.resolve_qr(foreign, services.qr_token(issue), portal="ADMIN")
        self.enable(False)
        with self.assertRaises(PermissionDenied):
            services.resolve_qr(self.delegate, services.qr_token(issue), portal="ADMIN")

    def test_revoked_release_preserves_existing_sheet_and_blocks_reissue(self):
        release = self._generated("DEPARTMENTAL")
        assessment = services.register(self.faculty, self.offering.id, portal="FACULTY",
                                        title="Released exam", release_id=release.id)
        issue = self.issue(assessment)
        QuestionnairePrintReleaseService.revoke(
            release_id=release.id, tenant_id=self.tenant.id, actor=self.manager_user, target_campus_id=self.campus.id,
        )
        with self.assertRaises(ValidationError):
            services.issue_sheet(self.faculty, issue.sitting_id, self.enrollment.id, portal="FACULTY",
                                 replace_id=issue.id, reason="Replacement")
        issue.refresh_from_db()
        self.assertEqual(issue.status, AnswerSheetIssue.Status.ACTIVE)
        with self.assertRaises(PermissionDenied):
            services.resolve_qr(self.faculty, services.qr_token(issue), portal="FACULTY")
        self.assertEqual(issue.answer_key.generated_set.generation_revision, self.revision)

    def test_same_revision_renewal_preserves_history_and_reopens_printing(self):
        release = self._generated("DEPARTMENTAL")
        assessment = services.register(self.faculty, self.offering.id, portal="FACULTY",
                                       title="Renewed", release_id=release.id)
        issue = self.issue(assessment)
        key_ids = list(assessment.keys.order_by("pk").values_list("pk", flat=True))
        now = timezone.now()
        with patch("apps.assessment_checking.services.timezone.now", return_value=release.print_until):
            with self.assertRaises(ValidationError):
                services.add_special_sitting(self.faculty, assessment.id, portal="FACULTY", label="Expired")
        renewed = self._release(print_from=now - timezone.timedelta(minutes=1),
                                print_until=now + timezone.timedelta(days=1))
        self.assertNotEqual(renewed.id, release.id)
        release.refresh_from_db()
        self.assertEqual(release.status, QuestionnairePrintRelease.Status.REVOKED)
        self.assertEqual(services.resolve_qr(self.faculty, services.qr_token(issue), portal="FACULTY"), issue)
        special = services.add_special_sitting(self.faculty, assessment.id, portal="FACULTY", label="Makeup")
        makeup = services.issue_sheet(self.faculty, special.id, self.enrollment.id, portal="FACULTY")
        detail_url = reverse("assessment_checking_faculty:detail", args=[assessment.pk])
        response = self._client_for_faculty().post(detail_url, {
            "action": "replace", "sitting": issue.sitting_id, "enrollment": issue.enrollment_id,
            "issue": issue.pk, "text": "Damaged sheet",
        })
        self.assertEqual(response["Content-Type"], "application/pdf")
        issue.refresh_from_db()
        assessment.refresh_from_db()
        self.assertEqual(assessment.print_release_id, release.pk)
        self.assertEqual(list(assessment.keys.order_by("pk").values_list("pk", flat=True)), key_ids)
        self.assertEqual(issue.status, AnswerSheetIssue.Status.SUPERSEDED)
        self.assertEqual(issue.replacement.answer_key_id, issue.answer_key_id)
        self.assertEqual(makeup.sitting.assessment_id, assessment.pk)
        self.assertTrue(AuditLog.objects.filter(action="AC_SHEET_REISSUED", metadata_json__release_id=renewed.pk).exists())

    def _client_for_faculty(self):
        client = Client()
        client.force_login(self.faculty)
        return client

    def test_release_for_different_revision_cannot_authorize_existing_assessment(self):
        release = self._generated("DEPARTMENTAL")
        assessment = services.register(self.faculty, self.offering.id, portal="FACULTY",
                                       title="Original revision", release_id=release.id)
        issue = self.issue(assessment)
        other_revision = fixtures.PersonalizedAnswerSheetTests._replace_revision(self, item_count=50, revision_number=2)
        other_release = self._release(revision=other_revision)
        self.assertNotEqual(other_release.generation_revision_id, assessment.generation_revision_id)
        with self.assertRaises(ValidationError):
            services.add_special_sitting(self.faculty, assessment.id, portal="FACULTY", label="Wrong revision")
        with self.assertRaises(ValidationError):
            services.issue_sheet(self.faculty, issue.sitting_id, self.enrollment.id, portal="FACULTY",
                                 replace_id=issue.id, reason="Wrong revision")
        with self.assertRaises(PermissionDenied):
            services.resolve_qr(self.faculty, services.qr_token(issue), portal="FACULTY")
        issue.refresh_from_db()
        self.assertEqual(issue.status, AnswerSheetIssue.Status.ACTIVE)

    def test_model_and_bulk_writes_cannot_rewrite_issued_evidence(self):
        issue = self.issue(self.register())
        key = issue.answer_key
        for record, field, changed in ((key, "answers", ["C"] * 3), (issue, "layout_version", "different")):
            model = type(record)
            original = model.objects.filter(pk=record.pk).values().get()
            clone = model(**{f.attname: getattr(record, f.attname) for f in model._meta.concrete_fields})
            setattr(clone, field, changed)
            with self.assertRaises(IntegrityError), transaction.atomic():
                clone.save()
            with self.assertRaises(IntegrityError), transaction.atomic():
                clone.save_base()
            with self.assertRaises(ValidationError):
                model.objects.bulk_create([clone], update_conflicts=True, update_fields=[field], unique_fields=["id"])
            with self.assertRaises(ValidationError):
                model._base_manager.bulk_update([clone], [field])
            with self.assertRaises(ValidationError):
                model._base_manager.filter(pk=record.pk).update(**{field: changed})
            with self.assertRaises(ValidationError):
                model._base_manager.filter(pk=record.pk).delete()
            with self.assertRaises(ValidationError):
                record.save()
            with self.assertRaises(ValidationError):
                model.objects.update_or_create(pk=record.pk, defaults={field: changed})
            self.assertEqual(model.objects.filter(pk=record.pk).values().get(), original)
        services.void_sheet(self.faculty, issue.pk, portal="FACULTY", reason="Authorized retirement")
        issue.refresh_from_db()
        self.assertEqual(issue.status, AnswerSheetIssue.Status.VOID)
        self.assertEqual(issue.answer_key.answers, ["A"] * 3)

    def test_moved_enrollment_cannot_issue_or_verify_against_old_offering(self):
        assessment = self.register()
        issue = self.issue(assessment)
        other = self.make_course(cycle=self.parent.cycle, code="MOVED").offering_snapshots.get().offering
        Enrollment.objects.filter(pk=self.enrollment.id).update(course_offering=other)
        with self.assertRaises(Enrollment.DoesNotExist):
            services.issue_sheet(self.faculty, issue.sitting_id, self.enrollment.id, portal="FACULTY",
                                 replace_id=issue.id, reason="Moved enrollment")
        with self.assertRaises(PermissionDenied):
            services.resolve_qr(self.faculty, services.qr_token(issue), portal="FACULTY")
        self.assertFalse(AnswerSheetIssue.objects.filter(supersedes=issue).exists())

    def test_inactive_or_ineligible_student_cannot_issue(self):
        assessment = self.register()
        student = self.enrollment.student
        for active, status in ((False, Student.Status.ACTIVE), (True, Student.Status.GRADUATED)):
            with self.subTest(active=active, status=status):
                Student.objects.filter(pk=student.pk).update(is_active=active, status=status)
                with self.assertRaises(Enrollment.DoesNotExist):
                    self.issue(assessment)
        self.assertFalse(AnswerSheetIssue.objects.exists())
        Student.objects.filter(pk=student.pk).update(is_active=True, status=Student.Status.ACTIVE)
        self.assertEqual(self.issue(assessment).student_id, student.pk)

    def test_busy_mariadb_enrollment_returns_retryable_error(self):
        assessment = self.register()
        with (
            patch.object(connection, "vendor", "mysql"),
            patch.object(connection.features, "has_select_for_update_nowait", True),
            patch.object(Enrollment.objects, "select_for_update") as lock,
        ):
            lock.return_value.get.side_effect = OperationalError(1205, "Busy enrollment")
            with self.assertRaisesMessage(ValidationError, "Reload and retry issuance"):
                self.issue(assessment)
        lock.assert_called_once_with(nowait=True)
        self.assertFalse(AnswerSheetIssue.objects.exists())

    def test_conflict_after_reissue_writes_rolls_back_and_allows_retry(self):
        issue = self.issue(self.register())
        params = dict(portal="FACULTY", replace_id=issue.id, reason="Damaged sheet")
        with (
            patch.object(connection, "vendor", "mysql"),
            patch.object(services, "_audit", side_effect=OperationalError(1213, "Simulated conflict")),
        ):
            with self.assertRaisesMessage(ValidationError, "Reload and retry issuance"):
                services.issue_sheet(self.faculty, issue.sitting_id, issue.enrollment_id, **params)
        issue.refresh_from_db()
        self.assertEqual(issue.status, AnswerSheetIssue.Status.ACTIVE)
        self.assertEqual(issue.active_marker, 1)
        self.assertFalse(AnswerSheetIssue.objects.filter(supersedes=issue).exists())
        self.assertFalse(AuditLog.objects.filter(action="AC_SHEET_REISSUED").exists())
        replacement = services.issue_sheet(self.faculty, issue.sitting_id, issue.enrollment_id, **params)
        self.assertEqual(replacement.supersedes_id, issue.pk)

    @skipUnless(os.environ.get("TMP_OMR_PROTOTYPE"), "Set TMP_OMR_PROTOTYPE to run the frozen-core digital layout check")
    def test_frozen_geometry_and_digital_qr(self):
        import cv2
        import fitz
        import numpy as np

        root = Path(os.environ["TMP_OMR_PROTOTYPE"])
        spec = importlib.util.spec_from_file_location("gate5b_frozen_omr", root / "omr.py")
        omr = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(omr)
        self.assertEqual(omr.ALGORITHM_VERSION, "1.3.0")
        layout = json.loads((root / "layouts.json").read_text())["layouts"]["letter"]
        self.assertEqual(layout["page_points"], list(PAGE_POINTS))
        self.assertEqual(layout["column_x_points"], [list(col) for col in COLUMN_X])
        self.assertEqual(layout["row_y_points"], list(ROW_Y))
        self.assertEqual(layout["bubble_radius_points"], RADIUS)
        self.assertEqual(layout["registration_lines_points"], [list(line) for line in REGISTRATION_LINES])
        for count in (1, 50, 75):
            issue = self.issue(self.register(count))
            with fitz.open(stream=sheet_pdf(issue), filetype="pdf") as pdf:
                page = pdf[0]
                self.assertEqual((page.rect.width, page.rect.height), PAGE_POINTS)
                pix = page.get_pixmap(dpi=300, colorspace=fitz.csGRAY)
                gray = np.frombuffer(pix.samples, dtype=np.uint8).reshape(pix.height, pix.width)
                # The fixed Letter profile locates this QR region. Decode the printed block
                # at its original resolution rather than downsampling the entire page.
                left, top, right, bottom = (round(point * 300 / 72) for point in QR_REGION_POINTS)
                qr_left, qr_top, qr_right, qr_bottom = (
                    round(point * 300 / 72) for point in (QR_LEFT, QR_TOP, QR_LEFT + QR_SIZE, QR_TOP + QR_SIZE)
                )
                qr_region = gray[qr_top:qr_bottom, qr_left:qr_right]
                with fitz.open(BLANK_LETTER) as blank:
                    original = blank[0].get_pixmap(dpi=300, colorspace=fitz.csGRAY)
                    unchanged = np.frombuffer(original.samples, dtype=np.uint8).reshape(pix.height, pix.width)
                changed = gray != unchanged
                changed[top:bottom, left:right] = False
                # Only the dynamic header and the original QR region may add ink.
                changed[round(49 * 300 / 72):round(94 * 300 / 72), :left] = False
                self.assertFalse(changed.any(), "Ink outside the header and QR regions changed.")
                detector = cv2.QRCodeDetector()
                for scale in (1, 2, 1.5):
                    plane = cv2.resize(qr_region, None, fx=scale, fy=scale, interpolation=cv2.INTER_CUBIC)
                    plane = cv2.copyMakeBorder(plane, 24, 24, 24, 24, cv2.BORDER_CONSTANT, value=255)
                    token, _, _ = detector.detectAndDecode(plane)
                    if token:
                        break
                self.assertEqual(token, services.qr_token(issue))
                self.assertEqual(services.resolve_qr(self.faculty, token, portal="FACULTY"), issue)
                result = omr.recognize(gray, omr.load_layout("letter"), count, "gate5b")
                self.assertEqual(result["status"], "recognized", result)
                self.assertEqual(len(result["questions"]), count)
                self.assertTrue(all(question["state"] == "blank" for question in result["questions"]), result)
                self.assertEqual(result["alignment"]["selected"]["matched_bubbles"], 300)
                marked = gray.copy()
                for index in {0, count - 1}:
                    col, row = divmod(index, 25)
                    center = (round(COLUMN_X[col][2]*300/72), round(ROW_Y[row]*300/72))
                    cv2.circle(marked, center, 19, 30, -1)
                marked_result = omr.recognize(marked, omr.load_layout("letter"), count, "gate5b-marked")
                self.assertEqual(marked_result["status"], "recognized")
                self.assertEqual(marked_result["questions"][0]["answer"], "C")
                self.assertEqual(marked_result["questions"][-1]["answer"], "C")

class SectionCheckingTests(Stage6BGenerationFixtureMixin, Stage4TestCase):
    policy_course = section_fixtures.SectionABVersionTests.policy_course
    generate = section_fixtures.SectionABVersionTests.generate
    release = section_fixtures.SectionABVersionTests.release
    enroll = section_fixtures.SectionABVersionTests.enroll

    def _section_exam(self, classification, *, legacy_sets=False, legacy_release=False):
        # Legacy course-wide print releases predate campus-targeted section printing.
        parent, _ = self.ready_generation_course() if legacy_release else self.policy_course(shuffle=True)
        with _classification_service_scope():
            CycleCourse.objects.filter(pk=parent.pk).update(exam_classification=classification)
        parent.refresh_from_db()
        parent.cycle.processing_mode = "AUTOMATIC_GENERATION"
        parent.cycle.save(update_fields=["processing_mode"])
        if legacy_sets:
            with patch.object(set_modes, "apply_policy", side_effect=section_fixtures.historical_v1_plan):
                _, _, revision = self.generate(parent)
        else:
            _, _, revision = self.generate(parent)
        offering = parent.offering_snapshots.get(campus=self.campus).offering
        if legacy_release:
            now = timezone.now()
            release = QuestionnairePrintRelease.objects.create(
                cycle_course=parent, generation_revision=revision, print_from=now-timezone.timedelta(minutes=1),
                print_until=now+timezone.timedelta(hours=1), released_by=self.admin,
            )
            for campus in parent.offering_snapshots.values_list("campus_id", flat=True).distinct():
                QuestionnaireLegacyCampusCoverage.objects.create(release=release, campus_id=campus)
        else:
            release = self.release(parent, revision, self.campus.id)
        delegate = self.make_user("section-checking-delegate", offering.department,
                                  ("admin_portal.access", services.ADMIN_PERMISSION), campus=self.campus)
        SystemSettingService.set("FEATURE_ASSESSMENT_CHECKING_ENABLED", True, tenant_id=self.tenant.id, value_type="BOOL")
        AcademicGovernanceService.set_active_scope(
            tenant_id=self.tenant.pk, academic_year=offering.academic_year, term=offering.term,
        )
        return parent, offering, revision, release, delegate

    def test_departmental_section_pair_requires_policy_approval_for_new_issuance(self):
        parent, offering, revision, release, delegate = self._section_exam("DEPARTMENTAL")
        contribution = FacultyContribution.objects.get(cycle_course=parent, source_campus=self.campus)
        enrollment = self.enroll(offering, "DEPT-SECTION")
        PersonalizedAnswerSheetService.prepare(contribution=contribution, release_id=release.pk,
                                               offering_id=offering.pk, actor=contribution.faculty_user)
        with self.assertRaisesMessage(ValidationError, "Departmental Assessment Checking requires course-level Set A/B"):
            services.register(delegate, offering.pk, portal="ADMIN", title="Departmental", release_id=release.pk)
        self.assertFalse(CheckingAssessment.objects.filter(generation_revision=revision).exists())
        # Simulate an existing registration and issue created before the guard was restored.
        with patch.object(services, "_require_new_generated_policy"):
            assessment = services.register(delegate, offering.pk, portal="ADMIN", title="Departmental", release_id=release.pk)
            issue = services.issue_sheet(delegate, assessment.sittings.get().pk, enrollment.pk, portal="ADMIN")
        with self.assertRaisesMessage(ValidationError, "course-level Set A/B"):
            services.issue_sheet(delegate, issue.sitting_id, enrollment.pk, portal="ADMIN",
                                 replace_id=issue.pk, reason="Damaged sheet")
        self.assertEqual(services.resolve_qr(delegate, services.qr_token(issue), portal="ADMIN").pk, issue.pk)
        self.assertEqual(assessment.sittings.get().issues.count(), 1)
        self.assertEqual(issue.answer_key.set_code, issue.personalized_assignment.set_code)
        self.assertEqual(issue.answer_key.answers, list(issue.answer_key.generated_set.items.order_by("position")
                                                       .values_list("correct_answer_snapshot", flat=True)))
        self.assertEqual(issue.answer_key.generated_set.generation_revision_id, revision.pk)

    def test_existing_personalized_route_creates_and_reprints_exact_labels(self):
        parent, offering, revision, release, _ = self._section_exam("STANDARDIZED")
        contribution = FacultyContribution.objects.get(cycle_course=parent, source_campus=self.campus)
        faculty = contribution.faculty_user
        permission = Permission.objects.get(code=services.FACULTY_PERMISSION)
        UserPermission.objects.create(user=faculty, permission=permission, tenant=self.tenant,
                                      campus=self.campus, grant_type="ALLOW")
        AcademicGovernanceService.set_active_scope(
            tenant_id=self.tenant.pk, academic_year=offering.academic_year, term=offering.term,
        )
        first = self.enroll(offering, "PDF-001")
        self.enroll(offering, "PDF-002")
        client = Client()
        client.force_login(faculty)
        args = [contribution.pk, release.pk, offering.pk]
        prepare = reverse("departmental_exams:personalized_answer_sheet_prepare", args=args)
        response = client.post(prepare, {"scan_print":"yes", "selection":"selected", "student":[first.pk]}, secure=True)
        self.assertEqual(response.status_code, 302)
        pdf = client.get(response.url, secure=True)
        self.assertEqual(pdf.status_code, 200)
        self.assertEqual(pdf["Content-Type"], "application/pdf")
        issue = AnswerSheetIssue.objects.get(sitting__assessment__generation_revision=revision)
        self.assertEqual(issue.enrollment_id, first.pk)
        self.assertEqual(issue.answer_key.set_code, issue.personalized_assignment.set_code)
        from io import BytesIO
        from pypdf import PdfReader
        text = PdfReader(BytesIO(pdf.content)).pages[0].extract_text()
        self.assertIn(issue.sitting.assessment.title.upper(), text)
        self.assertIn(f"GRADING PERIOD: {parent.cycle.get_exam_period_display().upper()}", text)
        self.assertIn(f"ACADEMIC YEAR: {offering.academic_year.name}", text)
        self.assertIn(f"R{revision.revision_number}", text)
        self.assertIn(issue.answer_key.set_code, text)
        again = client.post(prepare, {"scan_print":"yes"}, secure=True)
        self.assertEqual(again.status_code, 302)
        class_pdf = client.get(again.url, secure=True)
        self.assertEqual(class_pdf.status_code, 200)
        self.assertEqual(AnswerSheetIssue.objects.count(), 2)
        self.assertEqual(client.get(response.url, secure=True).status_code, 200)
        self.assertEqual(AnswerSheetIssue.objects.get(enrollment=first).pk, issue.pk)
        from apps.assessment_checking.scan_views import _require_scope
        from apps.departmental_exams.models import AnswerKeyRelease
        assessment = issue.sitting.assessment
        with self.assertRaises(PermissionDenied):
            _require_scope(faculty, assessment, "FACULTY")
        now = timezone.now()
        key_release = AnswerKeyRelease.objects.create(
            cycle_course=parent, recipient_course=parent, generation_revision=revision, target_campus=self.campus,
            available_from=now-timezone.timedelta(minutes=1), available_until=now+timezone.timedelta(hours=1),
            released_by=self.admin, attestation_version="fixture",
        )
        _require_scope(faculty, assessment, "FACULTY")
        AnswerKeyRelease.objects.filter(pk=key_release.pk).update(
            status="REVOKED", active_marker=None, revoked_by=self.admin, revoked_at=now,
        )
        with self.assertRaises(PermissionDenied):
            _require_scope(faculty, assessment, "FACULTY")
        folder = os.environ.get("TMP_GATE5HR_ARTIFACTS")
        if folder:
            Path(folder,"generated-letter.pdf").write_bytes(class_pdf.content)
        SystemSettingService.set("FEATURE_ASSESSMENT_CHECKING_ENABLED", False, tenant_id=self.tenant.pk, value_type="BOOL")
        manual = reverse("departmental_exams:personalized_answer_sheet_print", args=[*args, "all"])
        self.assertEqual(client.get(manual, secure=True).status_code, 200)
        self.assertEqual(client.get(response.url, secure=True).status_code, 403)

    def test_standardized_uses_exact_saved_section_pair(self):
        parent, offering, revision, release, delegate = self._section_exam("STANDARDIZED")
        contribution = FacultyContribution.objects.get(cycle_course=parent, source_campus=self.campus)
        enrollment = self.enroll(offering, "SC-1")
        PersonalizedAnswerSheetService.prepare(contribution=contribution, release_id=release.pk,
                                               offering_id=offering.pk, actor=contribution.faculty_user)
        assessment = services.register(delegate, offering.pk, portal="ADMIN", title="Section exam", release_id=release.pk)
        codes = set(revision.section_set_assignments.filter(offering=offering).values_list("generated_set__set_code", flat=True))
        self.assertEqual(set(assessment.keys.values_list("set_code", flat=True)), codes)
        issue = services.issue_sheet(delegate, assessment.sittings.get().id, enrollment.pk, portal="ADMIN")
        self.assertIn(issue.answer_key.set_code, codes)
        self.assertEqual(issue.answer_key.set_code, issue.personalized_assignment.set_code)
        self.assertEqual(issue.answer_key.answers, list(issue.answer_key.generated_set.items.order_by("position")
                                                       .values_list("correct_answer_snapshot", flat=True)))

    def test_legacy_standardized_uses_one_exact_historical_set(self):
        parent, offering, revision, release, delegate = self._section_exam("STANDARDIZED", legacy_sets=True)
        contribution = FacultyContribution.objects.get(cycle_course=parent, source_campus=self.campus)
        enrollment = self.enroll(offering, "LEGACY-1")
        PersonalizedAnswerSheetService.prepare(contribution=contribution, release_id=release.pk,
                                               offering_id=offering.pk, actor=contribution.faculty_user)
        assessment = services.register(delegate, offering.pk, portal="ADMIN", title="Historical", release_id=release.pk)
        assignment = revision.section_set_assignments.get(offering=offering)
        key = assessment.keys.get()
        self.assertEqual(key.generated_set_id, assignment.generated_set_id)
        self.assertEqual(key.set_code, f"S{offering.pk}")
        issue = services.issue_sheet(delegate, assessment.sittings.get().pk, enrollment.pk, portal="ADMIN")
        self.assertEqual(issue.answer_key_id, key.pk)
        self.assertEqual(issue.personalized_assignment.set_code, key.set_code)
        self.assertEqual(key.answers, list(assignment.generated_set.items.order_by("position")
                                          .values_list("correct_answer_snapshot", flat=True)))
        revision.refresh_from_db()
        self.assertEqual(revision.set_policy_snapshot["schema"], "section-sets-v1")

    def test_legacy_campus_revocation_blocks_only_revoked_campus(self):
        parent, offering, _, release, delegate = self._section_exam("STANDARDIZED", legacy_release=True)
        other = parent.offering_snapshots.exclude(campus=self.campus).select_related("offering__department").first().offering
        other_actor = self.make_user("other-campus-checker", other.department,
                                     ("admin_portal.access", services.ADMIN_PERMISSION), campus=other.campus)

        def setup_issue(actor, target, number):
            contribution = FacultyContribution.objects.get(cycle_course=parent, source_campus_id=target.campus_id)
            enrollment = self.enroll(target, number)
            PersonalizedAnswerSheetService.prepare(contribution=contribution, release_id=release.pk,
                                                   offering_id=target.pk, actor=contribution.faculty_user)
            assessment = services.register(actor, target.pk, portal="ADMIN", title=number, release_id=release.pk)
            return services.issue_sheet(actor, assessment.sittings.get().pk, enrollment.pk, portal="ADMIN")

        issue = setup_issue(delegate, offering, "LEGACY-MAIN")
        other_issue = setup_issue(other_actor, other, "LEGACY-OTHER")
        QuestionnairePrintReleaseService.revoke(
            release_id=release.pk, tenant_id=self.tenant.id, actor=self.admin, target_campus_id=self.campus.pk,
        )
        release.refresh_from_db()
        self.assertEqual(release.status, QuestionnairePrintRelease.Status.ACTIVE)
        self.assertIsNotNone(release.legacy_campus_coverage.get(campus=self.campus).retired_at)
        self.assertIsNone(release.legacy_campus_coverage.get(campus_id=other.campus_id).retired_at)
        with self.assertRaises(PermissionDenied):
            services.resolve_qr(delegate, services.qr_token(issue), portal="ADMIN")
        with self.assertRaises(ValidationError):
            services.issue_sheet(delegate, issue.sitting_id, issue.enrollment_id, portal="ADMIN",
                                 replace_id=issue.pk, reason="Campus revoked")
        self.assertEqual(services.resolve_qr(other_actor, services.qr_token(other_issue), portal="ADMIN"), other_issue)
        replacement = services.issue_sheet(other_actor, other_issue.sitting_id, other_issue.enrollment_id,
                                           portal="ADMIN", replace_id=other_issue.pk, reason="Damaged paper")
        self.assertEqual(replacement.supersedes_id, other_issue.pk)
        issue.refresh_from_db()
        self.assertEqual(issue.status, AnswerSheetIssue.Status.ACTIVE)


class CheckingMigrationTests(TransactionTestCase):
    make_course = Stage4TestCase.make_course
    make_cycle = Stage4TestCase.make_cycle
    _student = fixtures.PersonalizedAnswerSheetTests._student
    target = [("assessment_checking", "0002_seed_permissions_navigation")]
    zero = [("assessment_checking", None)]
    tables = {m._meta.db_table for m in (CheckingAssessment, AssessmentSitting, AnswerKeyVersion, AnswerSheetIssue)}

    def test_rollback_empty_then_guard_populated_initial_schema(self):
        try:
            MigrationExecutor(connection).migrate(self.zero)
            self.assertFalse(self.tables & set(connection.introspection.table_names()))
            MigrationExecutor(connection).migrate(self.target)
            Stage4TestCase.setUpTestData.__func__(type(self))
            self.parent = self.make_course()
            self.offering = self.parent.offering_snapshots.get().offering
            enrollment = self._student("ROLLBACK")
            historical = MigrationExecutor(connection).loader.project_state(self.target).apps
            assessment = historical.get_model("assessment_checking", "CheckingAssessment").objects.create(
                offering_id=self.offering.pk, scope_snapshot=services.scope_snapshot(self.offering),
                title="Rollback evidence", kind="STANDALONE", question_count=1, registered_by_id=self.admin.pk,
            )
            sitting = AssessmentSitting.objects.create(
                assessment_id=assessment.pk, kind="REGULAR", number=1, label="Regular", created_by=self.admin,
            )
            key = AnswerKeyVersion.objects.create(assessment_id=assessment.pk, version=1, answers=["B"], created_by=self.admin)
            issue = AnswerSheetIssue.objects.create(
                sitting=sitting, enrollment=enrollment, student=enrollment.student, answer_key=key,
                attempt=1, layout_version=services.LAYOUT_VERSION, issued_by=self.admin,
            )
            MigrationExecutor(connection).migrate([("assessment_checking", "0001_initial")])
            with CaptureQueriesContext(connection) as queries:
                with self.assertRaisesMessage(IrreversibleError, "contains academic records"):
                    MigrationExecutor(connection).migrate(self.zero)
            self.assertFalse(any(row["sql"].lstrip().upper().startswith(("DROP ", "ALTER "))
                                 for row in queries.captured_queries))
            self.assertTrue(self.tables <= set(connection.introspection.table_names()))
            self.assertEqual(AnswerSheetIssue.objects.get(pk=issue.pk).answer_key.answers, ["B"])
        finally:
            MigrationExecutor(connection).migrate([("assessment_checking", "0012_evidence_disposition")])
