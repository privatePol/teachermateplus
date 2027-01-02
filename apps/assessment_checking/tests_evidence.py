from django.core.exceptions import ValidationError
from django.test import override_settings
from django.urls import reverse

from apps.auditlog.models import AuditLog
from apps.departmental_exams.stage4_test_support import Stage4TestCase, Stage4TransactionTestCase
from apps.grading.models import StudentActivityScore
from apps.grading.services import FacultyGradingService
from apps.rbac.models import Permission, UserPermission
from apps.tenants.models import Campus
from . import contestation, evidence, posting, services
from .models import EvidenceDisposition, PostingReceipt, ScanReceipt
from .scan_storage import private_root
from .tests_posting import PostingFixture, original_fixture
from .tests_review import ReviewFixture


@override_settings(ALLOWED_HOSTS=["testserver"], EMAIL_BACKEND="django.core.mail.backends.locmem.EmailBackend")
class EvidenceTests(PostingFixture, Stage4TestCase):
    def viewer(self, *extra):
        user = self.make_user("investigator", self.department,
                              ("admin_portal.access", services.ADMIN_PERMISSION, *extra))
        self.client.force_login(user)
        return user

    def posted(self):
        self.receipt = self.confirm(self.token()).receipts.get()
        return reverse("assessment_checking_admin:contest_original", args=[self.receipt.pk])

    def test_name_sort_and_exception_priority(self):
        import uuid
        first = self._student("FIRST", last_name="Zed")
        first.student.first_name = "Anna"
        first.student.save(update_fields=["first_name"])
        self.issue.student.last_name = "Zed"
        self.issue.student.first_name = "Ben"
        self.issue.student.save(update_fields=["last_name", "first_name"])
        issue = services.issue_sheet(self.faculty, self.issue.sitting_id, first.pk, portal="FACULTY")
        self.capture(self.page(issue=issue), batch=uuid.uuid4())
        url = self.url("review_workspace")
        self.assertEqual(self.client.get(url, secure=True).context["table_rows"][0]["student"], first.student)
        exception = self._student("LAST", last_name="Zulu")
        issue = services.issue_sheet(self.faculty, self.issue.sitting_id, exception.pk, portal="FACULTY")
        self.capture(self.page("As_0M6?1", issue=issue), batch=uuid.uuid4())
        rows = self.client.get(url, {"sort": "review"}, secure=True).context["table_rows"]
        self.assertEqual(rows[0]["student"], exception.student)

    def test_missing_receipt_allows_review_but_not_posting(self):
        rescan = ReviewFixture.capture(self, self.page(prior=str(self.result.page_id)))
        self.approve_capture(rescan)
        self.assertIn("Original pending", posting.rows_for(self.assessment, self.activity)[0]["reason"])
        self.assertFalse(PostingReceipt.objects.exists())

    def test_final_confirmation_rechecks_bytes_and_hash(self):
        token = self.token()
        original = ScanReceipt.objects.get()
        path = private_root() / f"{original.id.hex}.png"
        path.unlink()
        with self.assertRaises(ValidationError):
            self.confirm(token)
        path.write_bytes(bytes(len(self.image)))
        with self.assertRaises(ValidationError):
            self.confirm(token)
        self.assertFalse(StudentActivityScore.objects.exists())
        path.write_bytes(self.image)
        self.assertEqual(self.confirm(token).posted, 1)
        path.unlink()
        self.assertEqual(self.confirm(token).posted, 1)
        self.assertEqual(PostingReceipt.objects.count(), 1)

    def test_historical_admin_image_and_audit(self):
        path = self.posted()
        self.capture(self.page(prior=str(self.result.page_id)))
        type(self.enrollment).objects.filter(pk=self.enrollment.pk).update(is_active=False)
        type(self.offering).objects.filter(pk=self.offering.pk).update(is_active=False)
        actor = self.viewer(contestation.VIEW)
        lookup = self.client.post(reverse("assessment_checking_admin:contest"),
                                  {"assessment": self.assessment.pk, "student": self.issue.student.student_no}, secure=True)
        self.assertEqual(lookup.url, path)
        self.assertContains(self.client.get(path, secure=True), "Verified original")
        self.assertEqual(self.client.get(path + "?image=1", secure=True).content, self.image)
        self.assertTrue(AuditLog.objects.filter(actor_user=actor, action="AC_CONTEST_IMAGE").exists())
        stored = ScanReceipt.objects.get(pk=self.result.page_id)
        (private_root() / f"{stored.id.hex}.png").unlink()
        self.assertEqual(self.client.get(path + "?image=1", secure=True).status_code, 404)

    def test_scope_and_deny(self):
        path = self.posted()
        self.assertIn(self.client.get(path, secure=True).status_code, (403, 404))
        actor = self.viewer(contestation.VIEW)
        from apps.core.services.settings import SystemSettingService
        from apps.rbac.models import UserRole
        from django.test import RequestFactory
        role = UserRole.objects.get(user=actor).role
        for tenant in (self.tenant, self.other_tenant):
            campus = Campus.objects.create(tenant=tenant, code="OUT", name="Other")
            self.assertFalse(contestation.authorized(actor, tenant.pk, campus.pk))
            UserRole.objects.create(user=actor, tenant=tenant, campus=campus, role=role)
            SystemSettingService.set("FEATURE_ASSESSMENT_CHECKING_ENABLED", True, tenant_id=tenant.pk, value_type="BOOL")
            request = RequestFactory().get(path + "?image=1", secure=True)
            request.user = actor
            request.scope = dict(tenant_id=tenant.pk, campus_id=campus.pk)
            from django.http import Http404
            self.assertTrue(contestation.authorized(actor, tenant.pk, campus.pk))
            with self.assertRaises(Http404):
                contestation.contest(request, self.receipt.pk)
        self.assertEqual(self.client.get(path).status_code, 403)
        self.assertEqual(self.client.post(path, {"action":"hold","reason":"Test","last":0}, secure=True).status_code, 403)
        UserPermission.objects.create(user=actor, permission=Permission.objects.get(code=contestation.VIEW),
                                      tenant=self.tenant, campus=self.campus, grant_type="DENY")
        self.assertEqual(self.client.get(path + "?image=1", secure=True).status_code, 403)

    def test_no_implicit_delegate_access(self):
        path = self.posted()
        self.viewer()
        self.assertEqual(self.client.get(path, secure=True).status_code, 403)

    def test_hold_release_and_stale_action(self):
        path = self.posted()
        self.viewer(contestation.VIEW, contestation.HOLD)
        receipt = ScanReceipt.objects.get()
        self.assertEqual(evidence.retention(receipt, self.tenant.pk), (False, None))
        with override_settings(ASSESSMENT_EVIDENCE_REVIEW_DAYS={str(self.tenant.pk): 180}):
            self.assertIsNotNone(evidence.retention(receipt, self.tenant.pk)[1])
            data = dict(action="hold", reason="Contested grade", last=0)
            self.assertEqual(self.client.post(path, data, secure=True).status_code, 302)
            self.assertEqual(self.client.post(path, data, secure=True).status_code, 409)
            self.assertEqual(evidence.retention(receipt, self.tenant.pk), (True, None))
            event = EvidenceDisposition.objects.get()
            self.assertEqual(self.client.post(path, dict(action="release", reason="Resolved", last=event.pk),
                                              secure=True).status_code, 302)
            self.assertEqual(receipt.dispositions.count(), 2)
            self.assertFalse(evidence.retention(receipt, self.tenant.pk)[0])
            with self.assertRaises(ValidationError):
                event.delete()

    def test_absent_student_and_manual_zero(self):
        absent = self._student("NO-SCAN")
        zero = self._student("EXPLICIT-ZERO")
        FacultyGradingService.upsert_activity_scores(user=self.faculty, activity=self.activity,
            score_payload=[dict(student_id=zero.student_id, raw_score=0)])
        self.posted()
        scores = dict(StudentActivityScore.objects.filter(activity=self.activity).values_list("student_id", "raw_score"))
        self.assertEqual(scores, {zero.student_id: 0, self.issue.student_id: 4})
        self.assertNotIn(absent.student_id, scores)
        path = f"/faculty/my-courses/{self.offering.pk}/periods/{self.period.pk}/activities/{self.activity.pk}/scores/"
        response = self.client.get(path, secure=True)
        self.assertContains(response, f'name="raw_{absent.student_id}"')
        self.assertRegex(response.content.decode(), f'name="raw_{absent.student_id}"[^>]*value="0"')


@override_settings(ALLOWED_HOSTS=["testserver"])
class EvidenceWorkerTests(ReviewFixture, Stage4TransactionTestCase):
    def test_hold_prevents_destructive_rollback(self):
        from django.db import connection
        from django.db.migrations.exceptions import IrreversibleError
        from django.db.migrations.executor import MigrationExecutor
        from hashlib import sha256
        from .tests_posting import store_original
        image = original_fixture(self)
        result = self.capture(dict(self.page(), image_sha256=sha256(image).hexdigest(), bytes=len(image)))
        store_original(result, image)
        EvidenceDisposition.objects.create(receipt=ScanReceipt.objects.get(), actor=self.faculty,
                                           held=True, reason="Synthetic hold")
        with self.assertRaises(IrreversibleError):
            MigrationExecutor(connection).migrate([("assessment_checking", "0011_guided_activity_binding")])
        self.assertTrue(EvidenceDisposition.objects.get().held)

    def test_two_intake_workers(self):
        from concurrent.futures import ThreadPoolExecutor
        from threading import Barrier
        from hashlib import sha256
        from time import perf_counter
        from django.db import connection, connections
        from django.test import Client
        if connection.vendor != "mysql":
            self.skipTest("Requires independent InnoDB connections")
        data = original_fixture(self)
        page = dict(self.page(), image_sha256=sha256(data).hexdigest(), bytes=len(data))
        result = self.capture(page)
        route = reverse("scandesk_api:upload", args=[self.batch, result.page_id])
        def replay():
            start = perf_counter()
            response = self.send([page])
            self.assertEqual(response.status_code, 200)
            return (perf_counter() - start) * 1000

        baseline = replay()
        barrier = Barrier(2, timeout=10)

        def upload():
            try:
                barrier.wait()
                start = perf_counter()
                response = Client().post(route, data=data, content_type="image/png", secure=True,
                    HTTP_AUTHORIZATION=self.bearer, HTTP_X_SCAN_SEQUENCE="1", HTTP_X_SCAN_SHA256=page["image_sha256"])
                return response.status_code, response.json()["receipt"], (perf_counter() - start) * 1000
            finally:
                connections.close_all()

        with ThreadPoolExecutor(max_workers=1) as pool:
            future = pool.submit(upload)
            barrier.wait()
            concurrent = replay()
            code, stored, elapsed = future.result()
            self.assertEqual(code, 201)
            future = pool.submit(upload)
            barrier.wait()
            self.assertEqual(future.result()[:2], (200, stored))
        self.assertEqual(ScanReceipt.objects.count(), 1)
        self.assertEqual(len(list(private_root().glob("*.png"))), 1)
        self.assertEqual(result.batch.scanresult_set.count(), 1)
        print(f"Two Django workers: replay alone {baseline:.1f} ms, alongside upload {concurrent:.1f} ms, upload {elapsed:.1f} ms")
