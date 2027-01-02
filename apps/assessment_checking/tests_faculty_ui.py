"""Regression coverage for the authenticated ScanDesk faculty journey."""
from hashlib import sha256
import os
from pathlib import Path
from uuid import uuid4

from django.core.exceptions import ValidationError
from django.test import override_settings
from django.urls import reverse
from django.utils import timezone

from apps.academics.models import FacultyAssignment
from apps.academics.services import AcademicGovernanceService
from apps.core.services.settings import SystemSettingService
from apps.departmental_exams.exam_units import ExamCourseEquivalencyService
from apps.departmental_exams.models import (
    AnswerKeyRelease, CycleCourse, FacultyContribution, QuestionnairePrintRelease, _classification_service_scope,
)
from apps.departmental_exams.stage4_test_support import Stage4TestCase
from apps.departmental_exams.tests_answer_key_release import AnswerKeyReleaseFixture
from apps.departmental_exams.tests_stage6_generation import Stage6BGenerationFixtureMixin
from apps.grading.models import GradeActivity, GradingPeriodLock, GradingTemplate, GradingTemplateComponent, GradingTemplatePeriod
from apps.rbac.models import Permission, UserPermission

from . import review, services, tests as checking_fixtures, tests_scan_results as result_fixtures
from .models import CheckingAssessment, PostingReceipt, ScanDevice, ScanResult
from .scan_views import _digest


@override_settings(ALLOWED_HOSTS=["testserver"])
class FacultyPortalJourneyTests(Stage6BGenerationFixtureMixin, Stage4TestCase):
    _section_exam = checking_fixtures.SectionCheckingTests._section_exam
    policy_course = checking_fixtures.SectionCheckingTests.policy_course
    generate = checking_fixtures.SectionCheckingTests.generate
    release = checking_fixtures.SectionCheckingTests.release
    enroll = checking_fixtures.SectionCheckingTests.enroll
    send = result_fixtures.ScanResultTests.send

    def page(self, filename, response, status=200):
        self.assertContains(response, 'id="faculty-sidebar"', status_code=status)
        self.assertContains(response, 'data-tour-id="faculty-header"', status_code=status)
        self.assertContains(response, 'data-menu-code="ASSESSMENT_CHECKING_HOME"', status_code=status)
        self.assertContains(response, "TMP ScanDesk", status_code=status)
        evidence = os.environ.get("TMP_GATE5HR2_ARTIFACTS")
        if evidence:
            Path(evidence, filename + ".html").write_bytes(response.content)
        return response

    def test_expired_generated_exam_registration_and_revoked_questionnaire(self):
        parent, offering, revision, release, _ = self._section_exam("DEPARTMENTAL", legacy_release=True)
        faculty = FacultyContribution.objects.get(cycle_course=parent, source_campus=self.campus).faculty_user
        permission = Permission.objects.get(code=services.FACULTY_PERMISSION)
        grant = UserPermission.objects.create(user=faculty, permission=permission, tenant=self.tenant,
                                              campus=self.campus, grant_type="ALLOW")
        self.client.force_login(faculty)
        landing = reverse("assessment_checking_faculty:index")
        entry = reverse("assessment_checking_faculty:examination", args=[offering.pk])
        selector = {"examination": release.pk}
        parent.cycle.status = "CLOSED"
        parent.cycle.save(update_fields=["status"])
        now = timezone.now()
        type(release).objects.filter(pk=release.pk).update(
            print_from=now-timezone.timedelta(hours=2), print_until=now-timezone.timedelta(hours=1),
        )
        self.assertEqual(self.client.post(entry, selector, secure=True).status_code, 403)
        self.page("r14-07-key-unavailable", self.client.get(landing, secure=True))
        AnswerKeyRelease.objects.create(
            cycle_course=parent, recipient_course=parent, generation_revision=revision, target_campus=self.campus,
            available_from=now-timezone.timedelta(hours=2), available_until=now-timezone.timedelta(hours=1),
            released_by=self.admin, attestation_version="Expired UI fixture",
        )
        with _classification_service_scope():
            CycleCourse.objects.filter(pk=parent.pk).update(exam_classification="UNCLASSIFIED_LEGACY")
        self.page("r14-08-classification-unconfirmed", self.client.get(landing, secure=True))
        self.assertContains(self.client.get(landing, secure=True), "confirm the examination classification")
        self.assertEqual(self.client.post(entry, selector, secure=True).status_code, 403)
        with _classification_service_scope():
            CycleCourse.objects.filter(pk=parent.pk).update(exam_classification="DEPARTMENTAL")
        self.assertContains(self.client.get(landing, secure=True), "Start checking")
        response = self.client.post(entry, selector, secure=True)
        self.assertEqual(response.status_code, 302)
        assessment = CheckingAssessment.objects.get(offering=offering, generation_revision=revision)
        self.assertEqual(set(assessment.keys.values_list("set_code", flat=True)), {"A", "B"})
        for key in assessment.keys.all():
            self.assertEqual(key.answers, list(key.generated_set.items.order_by("position")
                                               .values_list("correct_answer_snapshot", flat=True)))
        self.assertContains(self.client.get(response.url, secure=True), "Answer key ready")
        release.refresh_from_db()
        with self.assertRaisesMessage(ValidationError, "active questionnaire print window"):
            services._generated_sets(release, offering)
        grant.grant_type = "DENY"
        grant.save(update_fields=["grant_type"])
        self.assertEqual(self.client.post(entry, selector, secure=True).status_code, 403)
        grant.grant_type = "ALLOW"
        grant.save(update_fields=["grant_type"])
        type(release).objects.filter(pk=release.pk).update(
            status="REVOKED", active_marker=None, revoked_at=now, revoked_by=self.admin,
        )
        self.assertEqual(self.client.post(entry, selector, secure=True).status_code, 403)
        self.assertContains(self.client.get(response.url, secure=True), "Checking unavailable")

    def test_generated_exam_through_partial_posting(self):
        parent, offering, revision, release, _ = self._section_exam("STANDARDIZED")
        contribution = FacultyContribution.objects.get(cycle_course=parent, source_campus=self.campus)
        faculty = contribution.faculty_user
        UserPermission.objects.create(user=faculty, permission=Permission.objects.get(code=services.FACULTY_PERMISSION),
                                      tenant=self.tenant, campus=self.campus, grant_type="ALLOW")
        now = timezone.now()
        FacultyAssignment.objects.filter(offering=offering, faculty_user=faculty).update(accepted_at=now)
        AcademicGovernanceService.set_active_scope(
            tenant_id=self.tenant.pk, academic_year=offering.academic_year, term=offering.term,
        )
        key_release = AnswerKeyRelease.objects.create(
            cycle_course=parent, recipient_course=parent, generation_revision=revision, target_campus=self.campus,
            available_from=now-timezone.timedelta(minutes=1), available_until=now+timezone.timedelta(hours=1),
            released_by=self.admin, attestation_version="UI fixture",
        )
        template = GradingTemplate.objects.create(tenant=self.tenant, code="UI", name="Raw scores", is_published=True)
        period = GradingTemplatePeriod.objects.create(template=template, name="Midterm", code="MIDTERM")
        component = GradingTemplateComponent.objects.create(
            template_period=period, name="Written work", code="WRITTEN", weight_percentage=100,
        )
        activity = GradeActivity.objects.create(
            tenant=self.tenant, campus=self.campus, offering=offering, template_period=period,
            template_component=component, title="Midterm examination", total_score=revision.final_item_count_snapshot,
        )
        other = self.make_course(cycle=parent.cycle, code="MATH-204").offering_snapshots.get().offering
        other.course.title = "Applied Statistics for Business and Institutional Research"
        other.course.save(update_fields=["title"])
        FacultyAssignment.objects.create(tenant=self.tenant, campus=self.campus, offering=other,
                                         faculty_user=faculty, response_status="ACCEPTED", accepted_at=now)
        quiz = GradeActivity.objects.create(
            tenant=self.tenant, campus=self.campus, offering=other, template_period=period,
            template_component=component, title="Sampling Methods Quiz", total_score=30,
        )
        last_names = ("Alcantara", "Bautista", "Castro", "Dela Cruz", "Enriquez", "Flores", "Garcia", "Hernandez")
        first_names = ("Alex", "Bea", "Casey", "Dani")
        for index, (last, first) in enumerate(((last, first) for last in last_names for first in first_names), 1):
            enrollment = self.enroll(offering, f"2026-{3010+index}")
            enrollment.student.first_name, enrollment.student.last_name = first, last if index != 19 else "De la Cruz y Villanueva"
            enrollment.student.save(update_fields=["first_name", "last_name"])
        self.enroll(other, "STAT-101")
        self.client.force_login(faculty)

        landing = reverse("assessment_checking_faculty:index")
        page = self.page("01-landing", self.client.get(landing, secure=True))
        self.assertContains(page, "Start checking")
        self.assertContains(page, "Sampling Methods Quiz")
        self.assertContains(page, "32 students")
        filtered = self.client.get(landing, {"offering": other.pk, "kind": "activity"}, secure=True)
        self.assertNotContains(filtered, "Start checking")
        activity_filters = {"offering": other.pk, "kind": "activity", "period": "Midterm"}
        self.assertContains(self.client.get(landing, activity_filters, secure=True), 'id="assessment-period"')
        self.page("02-prepare-key", self.client.get(reverse("assessment_checking_faculty:activity",
                  args=[other.pk, quiz.pk]), secure=True))
        self.assertEqual(self.client.get(landing, secure=True).context["selected_offering"], other)
        self.assertEqual(self.client.get(landing, secure=True).context["selected_period"], "Midterm")

        filters = {"offering": str(offering.pk), "kind": "exam", "period": "Midterm"}
        self.page("r14-01-filters", self.client.get(landing, filters, secure=True))
        entry = reverse("assessment_checking_faculty:examination", args=[offering.pk])
        started = self.client.post(entry, {"examination": release.pk}, secure=True)
        self.assertEqual(started.status_code, 302)
        assessment = CheckingAssessment.objects.get(generation_revision=revision, offering=offering)
        printed = self.client.post(reverse("departmental_exams:personalized_answer_sheet_prepare",
            args=[contribution.pk, release.pk, offering.pk]), {"scan_print": "yes"}, secure=True)
        self.assertEqual(printed.status_code, 302)
        self.assertEqual(self.client.get(printed.url, secure=True)["Content-Type"], "application/pdf")
        self.assertEqual(self.client.get(started.url, secure=True).status_code, 200)
        restored = self.page("r14-02-restored", self.client.get(landing, secure=True))
        self.assertEqual(restored.context["selected_offering"], offering)
        self.assertEqual(restored.context["kind"], "exam")
        self.assertEqual(restored.context["selected_period"], "Midterm")

        # Close contribution and expire both material windows after authorized print.
        parent.cycle.status = "CLOSED"
        parent.cycle.save(update_fields=["status"])
        expired = now - timezone.timedelta(seconds=1)
        type(release).objects.filter(pk=release.pk).update(
            print_from=expired - timezone.timedelta(hours=1), print_until=expired,
        )
        AnswerKeyRelease.objects.filter(pk=key_release.pk).update(available_until=expired)
        key_url = reverse("departmental_exams:faculty_answer_key", args=[contribution.pk, key_release.pk,
                          assessment.keys.order_by("pk").first().set_code])
        self.assertIn(self.client.get(key_url, secure=True).status_code, (403, 404))
        self.assertIn(self.client.get(printed.url, secure=True).status_code, (403, 404))
        self.page("r14-03-expired-eligible", self.client.get(landing, secure=True))
        after_expiry = self.page("r14-04-key-ready", self.client.get(started.url, secure=True))
        self.assertContains(after_expiry, "Answer key ready")
        self.assertNotContains(after_expiry, "Personalized Answer Sheets")
        self.assertEqual(self.client.post(entry, {"examination": release.pk}, secure=True).url, started.url)

        device = ScanDevice.objects.create(assessment=assessment, operator=faculty, portal="FACULTY",
            label="Synthetic classroom workstation", credential_digest=_digest("s"*43),
            account_stamp=_digest(faculty.get_session_auth_hash()), activated_at=now,
            expires_at=now+timezone.timedelta(hours=2))
        self.bearer = f"Bearer {device.pk}." + "s"*43
        sitting = assessment.sittings.get()
        issues = list(sitting.issues.select_related("answer_key").order_by("pk"))
        self.assertEqual(len({issue.answer_key.set_code for issue in issues}), 2)
        captures = []
        for issue in issues:
            answers = issue.answer_key.answers
            marks = "".join(f"{answer}s" for answer in answers)
            if 18 <= len(captures) < 20:
                marks = "_0M6?1" + marks[6:]
            captures.append(dict(id=str(uuid4()), page=str(uuid4()), slot=len(captures)%10+1, prior=None,
                                 qr=services.qr_token(issue), image_sha256="0"*64, bytes=4510, worker="1.4.3",
                                 layout=services.LAYOUT_VERSION, count=assessment.question_count, marks=marks))
        from .tests_posting import original_fixture, store_original
        evidence = original_fixture(self)
        for page in captures:
            page.update(image_sha256=sha256(evidence).hexdigest(), bytes=len(evidence))
        folder = os.environ.get("TMP_GATE5HR2_ARTIFACTS")
        if folder:
            from pymupdf import csGRAY, open as open_pdf
            from .printing import sheets_pdf
            with open_pdf(stream=sheets_pdf([issues[18]], personalized=True), filetype="pdf") as pdf:
                evidence = pdf[0].get_pixmap(dpi=300, colorspace=csGRAY, alpha=False).tobytes("png")
        selected_capture = captures[18]
        selected_capture.update(image_sha256=sha256(evidence).hexdigest(), bytes=len(evidence))
        batch = uuid4()
        exceptions_batch = uuid4()
        self.assertEqual(self.send(captures[:10], batch=batch).status_code, 200)
        self.assertEqual(self.send(captures[10:20], batch=exceptions_batch).status_code, 200)
        rerun = dict(captures[0], id=str(uuid4()), worker="1.4.2")
        self.assertEqual(self.send([rerun], batch=batch).status_code, 200)

        for result in ScanResult.objects.filter(pk__in=[row["id"] for row in captures[:20] if row != selected_capture]):
            store_original(result, evidence)
        scan = self.page("03-scan-progress", self.client.get(started.url, secure=True))
        self.assertEqual(scan.context["progress"], dict(students=32, synchronized=20, missing=12, needs_review=3, percent=62.5))
        self.assertContains(scan, "Connection authorized")
        self.assertNotContains(scan, "Personalized Answer Sheets")
        self.page("10-advanced", self.client.get(started.url, {"advanced": 1}, secure=True))
        workspace = reverse("assessment_checking_faculty:review_workspace", args=[assessment.pk])
        results = self.page("04-class-results", self.client.get(workspace, secure=True))
        counts = {metric["code"]: metric["count"] for metric in results.context["progress"]}
        self.assertEqual((counts["ready"], counts["pending"], counts["missing"]), (17, 3, 12))
        missing = self.client.get(workspace, {"status": "missing"}, secure=True)
        self.assertContains(missing, 'aria-current="page"')
        self.assertEqual(len(missing.context["missing"]), 12)
        self.assertFalse(missing.context["ready"])
        self.page("11-empty-filter", self.client.get(workspace, {"student": "NO MATCH"}, secure=True))
        exception = reverse("assessment_checking_faculty:review_result", args=[assessment.pk, selected_capture["id"]])
        with self.subTest("Original preview"):
            upload = self.client.post(reverse("scandesk_api:upload", args=[exceptions_batch, selected_capture["page"]]),
                data=evidence, content_type="image/png", secure=True, HTTP_AUTHORIZATION=self.bearer,
                HTTP_X_SCAN_SEQUENCE=str(selected_capture["slot"]), HTTP_X_SCAN_SHA256=selected_capture["image_sha256"])
            self.assertEqual(upload.status_code, 201)
            exception_page = self.page("05-exception", self.client.get(exception, secure=True))
            self.assertContains(exception_page, "Save and next exception")
            preview = self.client.get(exception_page.context["evidence_url"], {"view": "inline"}, secure=True)
            self.assertEqual(preview["Content-Disposition"], 'inline; filename="scan-evidence.png"')
            self.assertEqual(preview.content, evidence)
            if folder:
                Path(folder, "sheet-preview.png").write_bytes(preview.content)
        form = results.context["form"]
        latest = [str(row["result"].pk) for row in results.context["ready"]]
        self.assertEqual(len(latest), 17)
        self.assertNotIn(rerun["id"], latest)
        self.assertNotIn(captures[0]["id"], latest)
        bulk = self.client.post(workspace, {"snapshot": form["snapshot"].value(), "selected": latest,
            "verified": "on", "reason": "Compared student identities and responses with the original sheets."}, secure=True)
        self.assertContains(bulk, "17 confirmed. 0 changed. 0 excluded.")
        self.page("06-bulk-verified", bulk)

        path = reverse("assessment_checking_faculty:post_scores", args=[assessment.pk])
        lock = GradingPeriodLock.objects.create(
            tenant=self.tenant, campus=self.campus, academic_year=offering.academic_year,
            term=offering.term, period_code=period.code, is_locked=True,
        )
        locked = self.page("r14-05-grade-book-locked", self.client.get(path, {"activity": activity.pk}, secure=True))
        self.assertContains(locked, "Posting unavailable")
        self.assertNotContains(locked, "Continue to posting")
        lock.delete()
        target = self.page("07-post-selection", self.client.get(path, {"activity": activity.pk}, secure=True))
        clean = [row for row in target.context["rows"] if not row["reason"]]
        self.assertEqual({row["result"].issue.answer_key.set_code for row in clean},
                         {issue.answer_key.set_code for issue in issues})
        self.assertEqual({row["score"] for row in clean}, {assessment.question_count})
        confirmation = self.page("08-post-confirmation", self.client.post(path, {"activity": activity.pk,
            "snapshot": target.context["snapshot"], "selected": latest}, secure=True))
        self.assertEqual(confirmation.context["selected_students"], 17)
        self.assertEqual(confirmation.context["excluded_students"], 3)
        posted = self.client.post(path, {"confirmation": confirmation.context["confirmation"], "verified": "yes"},
                                  secure=True)
        self.assertEqual(posted.status_code, 302)
        self.page("09-posted", self.client.get(posted.url, secure=True))
        self.assertEqual(PostingReceipt.objects.filter(assessment=assessment,
                         confirmed_score=assessment.question_count).count(), 17)
        updated = self.client.get(landing, secure=True)
        self.assertContains(updated, "Results available")
        self.assertNotContains(updated, "Midterm examination")
        self.page("12-posting-error", self.client.get(path, {"activity": 0}, secure=True), 409)

        for offset in (20, 30):
            self.assertEqual(self.send(captures[offset:offset + 10], batch=uuid4()).status_code, 200)
        for result in ScanResult.objects.filter(pk__in=[row["id"] for row in captures[20:]]):
            store_original(result, evidence)
        remaining = [rerun, *captures[18:]]
        remaining_clean = self.client.get(workspace, {"status": "ready"}, secure=True)
        batch_check = self.client.post(workspace + "?status=ready", {
            "snapshot": remaining_clean.context["form"]["snapshot"].value(),
            "selected": [capture["id"] for capture in captures[20:]], "verified": "on",
            "reason": "Compared the twelve additional synthetic sheets.",
        }, secure=True)
        self.assertContains(batch_check, "12 confirmed. 0 changed. 0 excluded.")
        for capture in [rerun, *captures[18:20]]:
            result = ScanResult.objects.select_related("issue__answer_key").get(pk=capture["id"])
            review.save_review(faculty, "FACULTY", assessment.pk, result.pk, 0,
                               result.issue.answer_key.answers, "Checked the synthetic original.", confirm_capture=True)
        target = self.client.get(path, secure=True)
        self.assertEqual(target.context["activity"].pk, activity.pk)
        self.assertFalse(target.context["choose_activity"])
        confirmation = self.client.post(path, {"activity": activity.pk, "snapshot": target.context["snapshot"],
            "selected": [capture["id"] for capture in remaining]}, secure=True)
        self.assertEqual(confirmation.status_code, 200)
        posted = self.client.post(path, {"confirmation": confirmation.context["confirmation"], "verified": "yes"},
                                  secure=True)
        self.assertEqual(posted.status_code, 302)
        receipt = self.page("13-posted-complete", self.client.get(posted.url, secure=True))
        self.assertEqual(receipt.context["remaining"], 0)
        self.assertEqual(PostingReceipt.objects.filter(assessment=assessment).count(), 32)
        self.assertContains(self.client.get(landing, secure=True), "Open Grade Book")
        self.assertEqual(self.client.get(landing, secure=True).context["selected_period"], "Midterm")
        invalid = self.client.get(landing, {"offering": "999999", "kind": "invalid", "period": "Obsolete"}, secure=True)
        self.assertIsNone(invalid.context["selected_offering"])
        self.assertEqual((invalid.context["kind"], invalid.context["selected_period"]), ("", ""))
        self.client.get(landing, filters, secure=True)
        self.assertEqual(self.client.get(landing, {"reset_filters": 1}, secure=True).url, landing)
        reset = self.page("r14-06-reset", self.client.get(landing, secure=True))
        self.assertIsNone(reset.context["selected_offering"])
        self.assertEqual(reset.context["selected_period"], "")
        self.assertEqual(reset.context["kind"], "")
        AnswerKeyRelease.objects.filter(pk=key_release.pk).update(
            status="REVOKED", active_marker=None, revoked_at=now, revoked_by=self.admin,
        )
        # Use a direct request to prove the release guard still runs after revocation.
        self.assertEqual(self.client.post(entry, {"examination": release.pk}, secure=True).status_code, 403)
        from .contestation import VIEW
        investigator = self.make_user("contest-exam", offering.department,
                                      ("admin_portal.access", services.ADMIN_PERMISSION, VIEW))
        self.client.force_login(investigator)
        posted_sheet = PostingReceipt.objects.get(result_id=selected_capture["id"])
        route = reverse("assessment_checking_admin:contest_original", args=[posted_sheet.pk])
        self.assertEqual(self.client.get(route + "?image=1", secure=True).content, evidence)


@override_settings(ALLOWED_HOSTS=["testserver"])
class EquivalentCheckingTests(AnswerKeyReleaseFixture):
    def test_exact_equivalent_recipient_and_campus(self):
        cycle = self.make_cycle(scope_suffix="checking-equivalent", status="OPEN")
        cycle.processing_mode = "AUTOMATIC_GENERATION"
        cycle.save(update_fields=["processing_mode"])
        primary = self.make_course(cycle=cycle, department=None, code="CHECK-PRIMARY")
        recipient = self.make_course(cycle=cycle, department=None, code="CHECK-RECIPIENT")
        now = timezone.now()
        with _classification_service_scope():
            CycleCourse.objects.filter(pk__in=[primary.pk, recipient.pk]).update(exam_classification="DEPARTMENTAL")
        for member in (primary, recipient):
            self.make_configuration(member, deadline=now+timezone.timedelta(days=1))
            FacultyAssignment.objects.create(
                tenant=self.tenant, campus=self.campus, offering=member.offering_snapshots.get().offering,
                faculty_user=self.faculty, response_status="ACCEPTED", accepted_at=now,
            )
        ExamCourseEquivalencyService.create_group(
            cycle_id=cycle.pk, primary_cycle_course_id=primary.pk, member_ids=[primary.pk, recipient.pk],
            name="Checking equivalency", actor=self.admin,
        )
        revision = self._make_revision(1, cycle_course=primary, item_count=50)
        window = dict(available_from=now-timezone.timedelta(hours=2), available_until=now-timezone.timedelta(hours=1))
        release = QuestionnairePrintRelease.objects.create(
            scope_kind="SCOPED", target_campus=self.campus, scope_key=self.campus.pk,
            cycle_course=primary, generation_revision=revision,
            print_from=window["available_from"], print_until=window["available_until"], released_by=self.admin,
        )
        AnswerKeyRelease.objects.create(
            cycle_course=primary, recipient_course=recipient, generation_revision=revision, target_campus=self.campus,
            released_by=self.admin, attestation_version="Equivalent checking fixture", **window,
        )
        SystemSettingService.set("FEATURE_ASSESSMENT_CHECKING_ENABLED", True, tenant_id=self.tenant.pk, value_type="BOOL")
        AcademicGovernanceService.set_active_scope(tenant_id=self.tenant.pk, academic_year=cycle.academic_year, term=cycle.term)
        UserPermission.objects.create(
            user=self.faculty, permission=Permission.objects.get(code=services.FACULTY_PERMISSION),
            tenant=self.tenant, campus=self.campus, grant_type="ALLOW",
        )
        self.client.force_login(self.faculty)
        entry = "assessment_checking_faculty:examination"
        primary_offering = primary.offering_snapshots.get().offering
        recipient_offering = recipient.offering_snapshots.get().offering
        selection = {"examination": release.pk}
        self.assertEqual(self.client.post(reverse(entry, args=[primary_offering.pk]), selection, secure=True).status_code, 403)
        opened = self.client.post(reverse(entry, args=[recipient_offering.pk]), selection, secure=True)
        self.assertEqual(opened.status_code, 302)
        assessment = CheckingAssessment.objects.get(offering=recipient_offering, generation_revision=revision)
        self.assertEqual(assessment.keys.get(set_code="A").answers, list(("ABCD" * 13)[:50]))
        self.assertEqual(assessment.keys.get(set_code="B").answers, list(("DCBA" * 13)[:50]))
