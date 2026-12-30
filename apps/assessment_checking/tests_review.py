"""Focused coverage for faculty review, evidence and provisional scoring."""
from concurrent.futures import ThreadPoolExecutor
from threading import Event
from unittest.mock import patch
import uuid

from django.core.exceptions import PermissionDenied, ValidationError
from django.db import OperationalError, connection, connections
from django.test import Client, override_settings, skipUnlessDBFeature
from django.test.utils import CaptureQueriesContext
from django.urls import reverse

from apps.academics.models import FacultyAssignment
from apps.academics.services import AcademicGovernanceService
from apps.core.services.settings import SystemSettingService
from apps.departmental_exams.stage4_test_support import Stage4TestCase, Stage4TransactionTestCase
from apps.departmental_exams import tests_personalized_answer_sheets as sheet_fixtures
from apps.rbac.models import Permission, UserPermission

from . import review, services
from .models import ScanBatch, ScanDevice, ScanPage, ScanResult, ScanReviewRevision
from .scan_views import _digest
from . import tests_scan_results


class ReviewFixture:
    _student = sheet_fixtures.PersonalizedAnswerSheetTests._student

    def setUp(self):
        super().setUp()
        from django.utils import timezone
        from datetime import timedelta

        self.parent = self.make_course()
        self.offering = self.parent.offering_snapshots.get().offering
        AcademicGovernanceService.set_active_scope(tenant_id=self.tenant.pk, academic_year=self.year, term=self.term)
        for code in ("faculty_portal.access", services.FACULTY_PERMISSION):
            module, action = code.split(".")
            Permission.objects.get_or_create(code=code, defaults={"module": module, "action": action})
        self.faculty = self.make_user("review-faculty", self.department,
                                      ("faculty_portal.access", services.FACULTY_PERMISSION))
        FacultyAssignment.objects.create(tenant=self.tenant, campus=self.campus, offering=self.offering,
                                         faculty_user=self.faculty, response_status="ACCEPTED")
        SystemSettingService.set("FEATURE_ASSESSMENT_CHECKING_ENABLED", True, tenant_id=self.tenant.pk, value_type="BOOL")
        self.assessment = services.register(self.faculty, self.offering.pk, portal="FACULTY",
                                            title="Review examination", question_count=4, answers="ABCD")
        self.enrollment = self._student("REVIEW-001")
        self.issue = services.issue_sheet(self.faculty, self.assessment.sittings.get().pk, self.enrollment.pk, portal="FACULTY")
        self.device = ScanDevice.objects.create(
            assessment=self.assessment, operator=self.faculty, portal="FACULTY", label="Review fixture",
            credential_digest=_digest("s" * 43), account_stamp=_digest(self.faculty.get_session_auth_hash()),
            expires_at=timezone.now() + timedelta(hours=1), activated_at=timezone.now(),
        )
        self.bearer = f"Bearer {self.device.pk}." + "s" * 43
        self.batch = uuid.uuid4()
        self.client = Client()
        self.client.force_login(self.faculty)

    send = tests_scan_results.ScanResultTests.send

    def page(self, marks="AsBsCsDs", *, issue=None, prior=None, page_id=None):
        return dict(id=str(uuid.uuid4()), page=str(page_id or uuid.uuid4()), slot=1, prior=prior,
                    qr=services.qr_token(issue or self.issue), image_sha256="0"*64, bytes=4510, worker="1.4.2",
                    layout=services.LAYOUT_VERSION, count=4, marks=marks)

    def capture(self, data, **kwargs):
        response = self.send([data], **kwargs)
        self.assertEqual(response.status_code, 200, response.content)
        return ScanResult.objects.get(pk=data["id"])

    def url(self, name, result=None):
        return reverse(f"assessment_checking_faculty:{name}", args=[self.assessment.pk] + ([result.pk] if result else []))


@override_settings(ALLOWED_HOSTS=["testserver"])
class FacultyReviewTests(ReviewFixture, Stage4TestCase):
    def test_exact_issued_key_and_active_questions(self):
        services.amend_key(self.faculty, self.assessment.pk, portal="FACULTY", answers="DDDD")
        result = self.capture(self.page())
        bound = review.review_results(self.assessment).get(pk=result.pk)
        self.assertEqual(review.summary(bound, self.assessment), ("ABCD", "ABCD", 0, 4))
        self.assertEqual(self.send([self.page(marks="As"*75)], batch=uuid.uuid4()).status_code, 422)
        response = self.client.get(self.url("review_result", result), secure=True)
        self.assertContains(response, "Provisional score 4 / 4")
        self.assertNotContains(response, "answer_5")

    def test_exception_resolution_history_and_stale_browser_post(self):
        result = self.capture(self.page("As_0M6?1"))
        response = self.client.get(self.url("review_result", result), secure=True)
        for label in ("Blank", "Multiple marks (B, C)", "Ambiguous (A)", "3 unresolved",
                      "Confirmed blank", "Confirmed multiple marks"):
            self.assertContains(response, label)
        self.assertContains(response, "Provisional score pending")
        self.assertContains(response, "Other responses")
        self.assertLess(response.content.index(b'name="answer_2"'), response.content.index(b'name="answer_1"'))
        form = dict(revision=0, reason="Checked physical sheet", verified="on", answer_1="A", answer_2="_",
                    answer_3="M", answer_4="-")
        url = self.url("review_result", result)
        self.assertEqual(self.client.post(url, dict(form, answer_1="", answer_2="A-"), secure=True).status_code, 422)
        self.assertEqual(self.client.post(url, form, secure=True).status_code, 302)
        self.assertEqual(self.client.post(url, form, secure=True).status_code, 409)
        partial = self.client.get(url, secure=True)
        self.assertContains(partial, "1 unresolved")
        self.assertContains(partial, "Provisional score pending")
        workspace = self.url("review_workspace")
        self.assertContains(self.client.get(workspace + "?status=pending", secure=True), "1 matching results")
        self.assertContains(self.client.get(workspace + "?status=reviewed", secure=True), "0 matching results")
        self.assertEqual(self.client.post(url, dict(form, revision=1, answer_4="?"), secure=True).status_code, 422)
        for number, (disposition, score) in enumerate((("_", 1), ("M", 1), ("A", 1), ("D", 2)), 1):
            with self.subTest(disposition=disposition):
                self.assertEqual(self.client.post(url, dict(form, revision=number, answer_4=disposition, confirm_capture="on"),
                                                  secure=True).status_code, 302)
                completed = self.client.get(url, secure=True)
                self.assertContains(completed, f"Provisional score {score} / 4")
                self.assertContains(completed, "0 unresolved")
                self.assertContains(self.client.get(workspace + "?status=reviewed", secure=True), "1 matching results")
        self.assertContains(self.client.get(workspace + "?status=pending", secure=True), "0 matching results")
        history = result.review_revisions.order_by("number")
        self.assertEqual(list(history.values_list("answers", flat=True)), ["A_M-", "A_M_", "A_MM", "A_MA", "A_MD"])
        self.assertEqual(list(history.values_list("unresolved_count", flat=True)), [1, 0, 0, 0, 0])
        for revision in history:
            self.assertEqual(revision.actor_id, self.faculty.pk)
            self.assertEqual(revision.reason, form["reason"])
            self.assertIsNotNone(revision.created_at)
        with self.assertRaises(ValidationError):
            history.update(answers="DDDD")
        result.refresh_from_db()
        self.assertEqual(result.payload["marks"], "As_0M6?1")

    def test_scope_direct_deny_and_ineligible_review(self):
        result = self.capture(self.page())
        outsider = self.make_user("review-outsider", self.other_department,
                                  ("faculty_portal.access", services.FACULTY_PERMISSION))
        self.client.force_login(outsider)
        self.assertIn(self.client.get(self.url("review_result", result), secure=True).status_code, (403, 404))
        self.client.force_login(self.faculty)
        denied = UserPermission.objects.create(user=self.faculty, permission=Permission.objects.get(code=services.FACULTY_PERMISSION),
                                               tenant=self.tenant, campus=self.campus, grant_type="DENY")
        with self.assertRaises(PermissionDenied):
            review.save_review(self.faculty,"FACULTY",self.assessment.pk,result.pk,0,"A_MD","Verified")
        self.assertFalse(result.review_revisions.exists())
        denied.delete()
        from apps.students.models import Student
        Student.objects.filter(pk=self.issue.student_id).update(is_active=False)
        with self.assertRaises(review.ReviewConflict):
            review.save_review(self.faculty,"FACULTY",self.assessment.pk,result.pk,0,"ABCD","Verified")

    def test_delegated_operator_within_scope(self):
        result = self.capture(self.page())
        delegate = self.make_user("review-delegate", self.department,
                                  ("admin_portal.access", services.ADMIN_PERMISSION))
        revision = review.save_review(delegate, "ADMIN", self.assessment.pk, result.pk, 0, "A_MD", "Delegated review")
        self.assertEqual(revision.unresolved_count, 0)
        self.assertEqual(revision.actor_id, delegate.pk)
        self.client.force_login(delegate)
        self.assertContains(self.client.get(reverse("assessment_checking_admin:review_result",
                                                    args=[self.assessment.pk, result.pk]), secure=True),
                            "Provisional score 2 / 4")

    def test_rerun_replacement_and_duplicate_capture_hold(self):
        first = self.capture(self.page())
        rerun = self.capture(self.page(page_id=first.page_id))
        with self.assertRaises(review.ReviewConflict):
            review.save_review(self.faculty,"FACULTY",self.assessment.pk,first.pk,0,"ABCD","Verified")
        replacement = self.capture(self.page(prior=str(first.page_id)))
        details = self.client.get(self.url("review_result", replacement), secure=True)
        for label in ("Original scan", "Recognition rerun", "Rescan", "Not recorded",
                      "Server-verified receipt time", "Asia/Manila"):
            self.assertContains(details, label)
        self.assertContains(details, "Server received", count=3)
        with self.assertRaises(review.ReviewConflict):
            review.save_review(self.faculty,"FACULTY",self.assessment.pk,rerun.pk,0,"ABCD","Verified")
        second = self.capture(self.page(),batch=uuid.uuid4())
        for result in (replacement, second):
            with self.assertRaises(review.ReviewConflict):
                review.save_review(self.faculty,"FACULTY",self.assessment.pk,result.pk,0,"ABCD","Verified")
        self.assertEqual(ScanReviewRevision.objects.count(),0)

    def test_workspace_paginates_with_constant_query_count(self):
        first = self.capture(self.page())
        url = self.url("review_workspace")
        with CaptureQueriesContext(connection) as before:
            self.assertContains(self.client.get(url,secure=True), "1 matching results")
        for index in range(26):
            batch = ScanBatch.objects.create(id=uuid.uuid4(), assessment=self.assessment, operator=self.faculty)
            page = ScanPage.objects.create(id=uuid.uuid4(), batch=batch, sequence=1, root_marker=1,
                                          sha256="0"*64, byte_count=4510)
            ScanResult.objects.create(id=uuid.uuid4(), page_id=page.pk, batch=batch, device=self.device,
                                      sequence=1, issue=self.issue, payload=first.payload, payload_sha256=first.payload_sha256,
                                      review_required=True)
        with CaptureQueriesContext(connection) as after:
            response = self.client.get(url,secure=True)
        self.assertContains(response,"27 matching results")
        self.assertEqual(len(response.context["rows"]),25)
        self.assertLessEqual(len(after), len(before))
        print(f"Gate 5D: workspace SQL {len(before)} at 1 row and {len(after)} at 25 rows",flush=True)

    def test_verified_private_evidence_and_manual_pdf_remain_available(self):
        import hashlib
        import tempfile
        from .tests_scandesk import png
        image = png()
        data = dict(self.page(),image_sha256=hashlib.sha256(image).hexdigest(),bytes=len(image))
        result = self.capture(data)
        url = self.url("review_evidence",result)
        self.assertEqual(self.client.get(url,secure=True).status_code,404)
        with tempfile.TemporaryDirectory() as storage, override_settings(ASSESSMENT_SCAN_PRIVATE_ROOT=storage):
            upload = self.client.post(reverse("scandesk_api:upload",args=[self.batch,result.page_id]),data=image,
                content_type="image/png",secure=True,HTTP_AUTHORIZATION=self.bearer,HTTP_X_SCAN_SEQUENCE="1",
                HTTP_X_SCAN_SHA256=data["image_sha256"])
            self.assertEqual(upload.status_code,201,upload.content)
            evidence = self.client.get(url,secure=True)
            self.assertEqual(evidence.content,image)
            self.assertIn("no-store",evidence.headers["Cache-Control"])
            details = self.client.get(self.url("review_result", result), secure=True)
            self.assertContains(details, "Image stored on server")
            self.assertContains(details, "Workstation-reported capture time")
            self.assertContains(details, "Not recorded")
        response = self.client.post(self.url("detail"),dict(action="replace",sitting=self.issue.sitting_id,
            enrollment=self.enrollment.pk,issue=self.issue.pk,text="Manual reprint"),secure=True)
        self.assertEqual(response.headers["Content-Type"],"application/pdf")
        self.assertTrue(response.content.startswith(b"%PDF-"))


@skipUnlessDBFeature("has_select_for_update_nowait")
@override_settings(ALLOWED_HOSTS=["testserver"])
class ReviewConcurrencyTests(ReviewFixture, Stage4TransactionTestCase):
    def test_overlapping_review_retry_and_stale_revision(self):
        if connection.vendor != "mysql" or not connection.mysql_is_mariadb:
            self.skipTest("Requires disposable MariaDB/InnoDB.")
        result = self.capture(self.page())
        inside, done = Event(), Event()
        original = services._audit

        def audit(*args, **kwargs):
            if args[3] == "AC_SCAN_REVIEW_SAVED":
                inside.set()
                self.assertTrue(done.wait(10))
            return original(*args, **kwargs)

        def first():
            try:
                return review.save_review(self.faculty,"FACULTY",self.assessment.pk,result.pk,0,"ABCD","First")
            finally:
                connections["default"].close()

        with patch.object(services,"_audit",side_effect=audit), ThreadPoolExecutor(max_workers=1) as pool:
            pending = pool.submit(first)
            try:
                self.assertTrue(inside.wait(10))
                with self.assertRaises(OperationalError) as exc:
                    review.save_review(self.faculty,"FACULTY",self.assessment.pk,result.pk,0,"ABCA","Second")
                self.assertIn(exc.exception.args[0],{1205,1213,3572})
            finally:
                done.set()
            self.assertEqual(pending.result(timeout=10).number,1)
        with self.assertRaises(review.ReviewConflict):
            review.save_review(self.faculty,"FACULTY",self.assessment.pk,result.pk,0,"ABCA","Stale")
        self.assertEqual(result.review_revisions.count(),1)


    def test_concurrent_revocation_preserves_evidence_and_requires_a_current_submitter(self):
        from concurrent.futures import TimeoutError
        from datetime import timedelta
        from django.db import transaction
        from django.utils import timezone
        from . import scan_results

        if not connection.features.has_select_for_update:
            self.skipTest("Requires two independent locking database connections.")
        now = timezone.now()
        origin = "https://testserver"
        self.device.activation_origin = origin
        self.device.activated_at = now - timedelta(hours=1)
        self.device.save(update_fields=["activation_origin", "activated_at"])
        current = ScanDevice.objects.create(
            assessment=self.assessment, operator=self.faculty, portal="FACULTY", label="Other authorized workstation",
            credential_digest=_digest("z" * 43), account_stamp=self.device.account_stamp,
            expires_at=self.device.expires_at, activated_at=now, activation_origin=origin,
        )
        held, allow_commit, intake_validated = Event(), Event(), Event()

        def revoke(device_id):
            try:
                with transaction.atomic():
                    source = ScanDevice.objects.select_for_update().get(pk=device_id)
                    source.revoked_at = timezone.now() - timedelta(seconds=1)
                    source.save(update_fields=["revoked_at"])
                    held.set()
                    if not allow_commit.wait(10):
                        raise TimeoutError("Revocation writer was not released.")
                return source.revoked_at
            finally:
                connection.close()

        def submit(page):
            try:
                return self.send([page], bearer=f"Bearer {current.pk}." + "z" * 43)
            finally:
                connection.close()

        validate = scan_results._validate_device
        def observed(*args, **kwargs):
            device = validate(*args, **kwargs)
            intake_validated.set()
            return device

        with patch.object(scan_results, "_validate_device", side_effect=observed), ThreadPoolExecutor(2) as pool:
            for device in (self.device, current):
                held.clear()
                allow_commit.clear()
                intake_validated.clear()
                writer = pool.submit(revoke, device.pk)
                try:
                    self.assertTrue(held.wait(10))
                    acquired = timezone.now()
                    page = tests_scan_results.signed_capture(self.page(), self.batch, self.device, acquired)
                    intake = pool.submit(submit, page)
                    self.assertTrue(intake_validated.wait(10))
                    with self.assertRaises(TimeoutError):
                        intake.result(timeout=0.3)
                finally:
                    allow_commit.set()
                self.assertLess(writer.result(timeout=10), acquired)
                received = intake.result(timeout=10)
                if device.pk == self.device.pk:
                    self.assertEqual(received.status_code, 200, received.content)
                    result = review.review_results(self.assessment).get(pk=page["id"])
                    self.assertIsNone(result.capture_recovery_confirmed)
                    self.assertEqual(self.send([page]).status_code, 401)
                else:
                    self.assertEqual(received.status_code, 401, received.content)
                    self.assertEqual(ScanResult.objects.count(), 1)

    def test_image_only_replacement_commits_before_review_revalidation(self):
        from django.db import transaction
        if connection.vendor != "mysql" or not connection.mysql_is_mariadb:
            self.skipTest("Requires disposable MariaDB/InnoDB.")
        result = self.capture(self.page())
        reserved, attempted, commit = Event(), Event(), Event()

        def replace():
            try:
                with transaction.atomic():
                    batch = ScanBatch.objects.select_for_update().get(pk=result.batch_id)
                    ScanPage.objects.create(id=uuid.uuid4(), batch=batch, sequence=1, replaces_id=result.page_id,
                                            sha256="1" * 64, byte_count=4510)
                    reserved.set()
                    self.assertTrue(commit.wait(10))
            finally:
                connections["default"].close()

        def review_on_connection():
            def signal_batch_lock(execute, sql, params, many, context):
                if "assessment_checking_scanbatch" in sql and "FOR UPDATE" in sql:
                    attempted.set()
                return execute(sql, params, many, context)

            try:
                with connection.execute_wrapper(signal_batch_lock):
                    review.save_review(self.faculty, "FACULTY", self.assessment.pk, result.pk, 0, "ABCD", "Stale capture")
            finally:
                connections["default"].close()

        with ThreadPoolExecutor(max_workers=2) as workers:
            replacement = workers.submit(replace)
            try:
                self.assertTrue(reserved.wait(10))
                stale = workers.submit(review_on_connection)
                self.assertTrue(attempted.wait(10))
            finally:
                commit.set()
            replacement.result(timeout=10)
            with self.assertRaises(review.ReviewConflict):
                stale.result(timeout=10)
        self.assertFalse(result.review_revisions.exists())

@override_settings(ALLOWED_HOSTS=["testserver"])
class ReviewMigrationTests(ReviewFixture, Stage4TransactionTestCase):
    def test_empty_reversal_and_populated_history_guard(self):
        from django.db.migrations.exceptions import IrreversibleError
        from django.db.migrations.executor import MigrationExecutor
        previous = [("assessment_checking", "0005_scan_page_identity")]
        current = [("assessment_checking", "0006_scan_review_revision")]
        try:
            MigrationExecutor(connection).migrate(previous)
            self.assertNotIn(ScanReviewRevision._meta.db_table, connection.introspection.table_names())
        finally:
            MigrationExecutor(connection).migrate([("assessment_checking", "0011_guided_activity_binding")])
        result = self.capture(self.page())
        revision = review.save_review(self.faculty, "FACULTY", self.assessment.pk, result.pk, 0, "ABCD", "Verified")
        try:
            MigrationExecutor(connection).migrate(current)
            with CaptureQueriesContext(connection) as queries:
                with self.assertRaises(IrreversibleError):
                    MigrationExecutor(connection).migrate(previous)
        finally:
            MigrationExecutor(connection).migrate([("assessment_checking", "0011_guided_activity_binding")])
        self.assertFalse(any(item["sql"].lstrip().upper().startswith(("DROP ", "ALTER ")) for item in queries))
        self.assertEqual(ScanReviewRevision.objects.get(pk=revision.pk).answers, "ABCD")


    def test_capture_migration_reversal_preserves_populated_history(self):
        from datetime import timedelta
        from django.db.migrations.exceptions import IrreversibleError
        from django.db.migrations.executor import MigrationExecutor
        from django.utils import timezone
        from .models import ScanCapture

        previous = [("assessment_checking", "0008_scandesk_launch_rendezvous")]
        current = [("assessment_checking", "0011_guided_activity_binding")]
        try:
            MigrationExecutor(connection).migrate(previous)
            self.assertNotIn(ScanCapture._meta.db_table, connection.introspection.table_names())
        finally:
            MigrationExecutor(connection).migrate(current)
        self.device.activated_at = timezone.now() - timedelta(hours=1)
        self.device.activation_origin = "https://testserver"
        self.device.save(update_fields=["activated_at", "activation_origin"])
        page = tests_scan_results.signed_capture(self.page(), self.batch, self.device,
                                                 timezone.now() - timedelta(minutes=30))
        self.capture(page)
        try:
            with self.assertRaises(IrreversibleError):
                MigrationExecutor(connection).migrate(previous)
        finally:
            MigrationExecutor(connection).migrate(current)
        self.assertEqual(ScanCapture.objects.count(), 1)

    def test_recovery_migration_preserves_confirmation_history(self):
        from django.db.migrations.exceptions import IrreversibleError
        from django.db.migrations.executor import MigrationExecutor

        previous = [("assessment_checking", "0009_scan_capture_provenance")]
        current = [("assessment_checking", "0011_guided_activity_binding")]
        result = self.capture(self.page())
        review.save_review(self.faculty, "FACULTY", self.assessment.pk, result.pk, 0, "ABCD", "Answer review")
        try:
            MigrationExecutor(connection).migrate(previous)
        finally:
            MigrationExecutor(connection).migrate(current)
        older = ScanReviewRevision.objects.get(result=result)
        self.assertFalse(older.capture_recovery_confirmed)
        confirmation = review.save_review(self.faculty, "FACULTY", self.assessment.pk, result.pk, 1,
                                          "ABCD", "Compared the original", confirm_capture=True)
        try:
            with self.assertRaises(IrreversibleError):
                MigrationExecutor(connection).migrate(previous)
        finally:
            MigrationExecutor(connection).migrate(current)
        self.assertTrue(ScanReviewRevision.objects.get(pk=confirmation.pk).capture_recovery_confirmed)
