import json
import os
from pathlib import Path
import uuid
from concurrent.futures import ThreadPoolExecutor
from threading import Event
from time import perf_counter
from unittest.mock import patch

from django.conf import settings
from django.contrib.auth import get_user_model
from django.core.exceptions import ValidationError
from django.db import OperationalError, connection, connections
from django.test import override_settings, skipUnlessDBFeature
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from django.utils import timezone

from apps.auditlog.models import AuditLog
from apps.departmental_exams.stage4_test_support import Stage4TestCase, Stage4TransactionTestCase
from apps.rbac.models import Permission, UserPermission, UserRole
from apps.tenants.models import Campus

from . import posting, review, services
from .models import AnswerSheetIssue, ScanPage, ScanResult, ScanReviewRevision
from .tests_posting import PostingFixture
from .tests_review import ReviewFixture

REASON = "Compared the original sheets, student identity and responses."
AUDIT = "AC_SCAN_REVIEWS_BULK_CONFIRMED"


@override_settings(ALLOWED_HOSTS=["testserver"])
class BulkReviewTests(PostingFixture, Stage4TestCase):
    approve_fixture_capture = False

    def add_captures(self, count):
        """Seed valid immutable result records without timing fixture creation."""
        pages, results = [], []
        for slot in range(2, count + 2):
            enrollment = self._student(f"BULK-{slot:03}")
            issue = AnswerSheetIssue.objects.create(
                sitting=self.issue.sitting, enrollment=enrollment, student=enrollment.student,
                answer_key=self.issue.answer_key, attempt=1, layout_version=services.LAYOUT_VERSION,
                issued_by=self.faculty,
            )
            data = dict(self.page(issue=issue), slot=slot)
            pages.append(ScanPage(id=data["page"], batch_id=self.batch, sequence=slot,
                                  sha256=data["image_sha256"], byte_count=data["bytes"], root_marker=1))
            results.append(ScanResult(
                id=uuid.UUID(data["id"]), batch_id=self.batch, page_id=data["page"], sequence=slot,
                device=self.device, issue=issue, payload=data, payload_sha256=posting.digest(data),
                review_required=False,
            ))
        ScanPage.objects.bulk_create(pages)
        ScanResult.objects.bulk_create(results)
        from .tests_posting import store_original
        for result in results:
            store_original(result, self.image)
        return results

    def workspace(self, url=None):
        return self.client.get(url or self.url("review_workspace"), secure=True)

    def confirmation(self, response, ids):
        return dict(snapshot=response.context["form"]["snapshot"].value(),
                    selected_results=json.dumps([str(pk) for pk in ids]), reason=REASON, verified="on")

    def check_class(self, size):
        results = [self.result, *self.add_captures(size - 1)]
        before = self.workspace()
        self.assertContains(before, f"Ready to verify {size}")
        self.assertEqual(len(before.context["ready"]), size)
        evidence = os.environ.get("TMP_GATE5HR2_ARTIFACTS")
        if evidence and size == 100:
            Path(evidence, "14-large-class.html").write_bytes(before.content)
        self.assertFalse(before.context["form"]["verified"].value())
        data = self.confirmation(before, [result.pk for result in results])
        start = perf_counter()
        with CaptureQueriesContext(connection) as queries:
            response = self.client.post(self.url("review_workspace"), data, secure=True)
        elapsed = (perf_counter() - start) * 1000
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.context["outcome"], dict(confirmed=size, excluded=0, conflicts=[]))
        revisions = list(ScanReviewRevision.objects.all())
        self.assertEqual(len(revisions), size)
        self.assertEqual({(row.actor_id, row.reason, row.number, row.answers, row.capture_recovery_confirmed)
                          for row in revisions}, {(self.faculty.pk, REASON, 1, "ABCD", True)})
        self.assertTrue(all(row.created_at for row in revisions))
        self.assertEqual({row.result_id for row in revisions}, {result.pk for result in results})
        audit = AuditLog.objects.get(action=AUDIT)
        self.assertEqual(audit.actor_user_id, self.faculty.pk)
        self.assertEqual(audit.tenant_id, self.tenant.pk)
        self.assertEqual({(entry["result_id"], entry["revision"]) for entry in audit.metadata_json["confirmed"]},
                         {(str(row.result_id), row.number) for row in revisions})
        self.assertEqual(sum(not row["reason"] for row in posting.rows_for(self.assessment, self.activity)), size)
        self.assertFalse(posting.PostingReceipt.objects.exists())
        self.assertLessEqual(len(queries), 185)
        print(f"Bulk {size}: one POST, {elapsed:.1f} ms, {len(queries)} SQL statements.", flush=True)
        if size == 50:
            retry = self.client.post(self.url("review_workspace"), data, secure=True)
            self.assertEqual(retry.status_code, 409)
            self.assertEqual(retry.context["outcome"], dict(confirmed=0, excluded=size, conflicts=[]))
            self.assertEqual(ScanReviewRevision.objects.count(), size)
            self.assertEqual(AuditLog.objects.filter(action=AUDIT).count(), 1)

    def test_fifty_in_one_submission(self):
        self.check_class(50)

    def test_hundred_in_one_submission(self):
        self.check_class(100)

    def test_mixed_results_stale_revisions_and_explicit_subset(self):
        stale, held, unselected = self.add_captures(3)
        enrollment = self._student("EXCEPTION")
        issue = services.issue_sheet(self.faculty, self.issue.sitting_id, enrollment.pk, portal="FACULTY")
        exception = self.capture(self.page("As_0M6?1", issue=issue), batch=uuid.uuid4())
        ready = self.workspace()
        self.assertContains(ready, "Needs review 1")
        self.assertEqual(ready.context["rows"][0]["result"].pk, exception.pk)
        self.assertEqual({row["result"].pk for row in ready.context["ready"]},
                         {self.result.pk, stale.pk, held.pk, unselected.pk})
        review.save_review(self.faculty, "FACULTY", self.assessment.pk, stale.pk, 0, "ABCA", "Fresh correction")
        type(self.enrollment).objects.filter(pk=held.issue.enrollment_id).update(is_active=False)
        # The signed selection still refers to the old revisions displayed at review time.
        data = self.confirmation(ready, [self.result.pk, stale.pk, held.pk])
        response = self.client.post(self.url("review_workspace"), data, secure=True)
        self.assertEqual(response.context["outcome"]["confirmed"], 1)
        self.assertEqual(response.context["outcome"]["excluded"], 1)
        self.assertEqual(len(response.context["outcome"]["conflicts"]), 1)
        self.assertContains(response, "On hold 1")
        self.assertFalse(held.review_revisions.exists())
        self.assertFalse(unselected.review_revisions.exists())
        self.assertFalse(exception.review_revisions.exists())
        self.assertFalse(stale.review_revisions.get().capture_recovery_confirmed)

        # Ordinary form submission and final posting still use their own declarations.
        reported = self.client.post(self.url("review_workspace"), self.confirmation(response, [exception.pk]), secure=True)
        self.assertEqual(reported.status_code, 422)
        rows = posting.rows_for(self.assessment, self.activity)
        state = posting.snapshot(self.faculty, self.assessment, self.activity, rows)
        from django.core import signing
        _, token = posting.preview(self.faculty, self.assessment, self.activity, rows,
                                   signing.dumps(state, salt=posting.SALT), [str(self.result.pk)])
        with self.assertRaises(ValidationError):
            posting.confirm(self.faculty, self.assessment.pk, token, verified=False)
        self.confirm(token)
        self.assertContains(self.workspace(), "Posted 1")

    def test_scope_declaration_and_lifecycle_fail_closed(self):
        before = self.workspace()
        data = self.confirmation(before, [self.result.pk])
        url = self.url("review_workspace")
        for declaration in ("", "no"):
            self.assertEqual(self.client.post(url, dict(data, verified=declaration), secure=True).status_code, 422)
        self.assertEqual(self.client.post(url, dict(data, selected_results=json.dumps([str(uuid.uuid4())])),
                                          secure=True).status_code, 422)
        other = services.register(self.faculty, self.offering.pk, portal="FACULTY", title="Other",
                                  question_count=4, answers="ABCD")
        other_url = reverse("assessment_checking_faculty:review_workspace", args=[other.pk])
        self.assertEqual(self.client.post(other_url, data, secure=True).status_code, 422)

        outsider_campus = self.make_user("bulk-campus", self.other_department,
                                         ("faculty_portal.access", services.FACULTY_PERMISSION))
        ownerless = self.make_user("bulk-unassigned", self.department,
                                   ("faculty_portal.access", services.FACULTY_PERMISSION))
        campus = Campus.objects.create(tenant=self.other_tenant, code="BULK", name="Other tenant")
        outsider_tenant = get_user_model().objects.create_user(
            "bulk-tenant", "bulk-tenant@example.org", "Pass123!", default_tenant=self.other_tenant,
            default_campus=campus, privacy_consent_version=settings.PRIVACY_CONSENT_VERSION,
            privacy_consent_at=timezone.now(),
        )
        role = UserRole.objects.get(user=self.faculty, tenant=self.tenant).role
        UserRole.objects.create(user=outsider_tenant, role=role, tenant=self.other_tenant, campus=campus)
        for actor in (outsider_campus, ownerless, outsider_tenant):
            self.client.force_login(actor)
            self.assertIn(self.client.post(url, data, secure=True).status_code, (403, 404))
        self.client.force_login(self.faculty)
        denied = UserPermission.objects.create(
            user=self.faculty, permission=Permission.objects.get(code=services.FACULTY_PERMISSION),
            tenant=self.tenant, campus=self.campus, grant_type="DENY",
        )
        self.assertEqual(self.client.post(url, data, secure=True).status_code, 403)
        denied.delete()
        type(self.offering).objects.filter(pk=self.offering.pk).update(is_active=False)
        self.assertEqual(self.client.post(url, data, secure=True).status_code, 403)
        self.assertFalse(ScanReviewRevision.objects.exists())


@skipUnlessDBFeature("has_select_for_update_nowait")
@override_settings(ALLOWED_HOSTS=["testserver"])
class BulkReviewRaceTests(ReviewFixture, Stage4TransactionTestCase):
    def test_concurrent_correction_has_priority_over_stale_bulk_selection(self):
        result = self.capture(self.page())
        entered, release = Event(), Event()
        audit = services._audit

        def paused(*args, **kwargs):
            if args[3] == "AC_SCAN_REVIEW_SAVED":
                entered.set()
                self.assertTrue(release.wait(10))
            return audit(*args, **kwargs)

        def correct():
            try:
                return review.save_review(self.faculty, "FACULTY", self.assessment.pk, result.pk, 0, "ABCA", "Changed")
            finally:
                connections["default"].close()

        with patch.object(services, "_audit", side_effect=paused), ThreadPoolExecutor(max_workers=1) as pool:
            writer = pool.submit(correct)
            try:
                self.assertTrue(entered.wait(10))
                with self.assertRaises(OperationalError) as error:
                    review.confirm_selected(self.faculty, "FACULTY", self.assessment.pk, {result.pk: 0}, REASON)
                self.assertIn(error.exception.args[0], {1205, 1213, 3572})
            finally:
                release.set()
            self.assertEqual(writer.result(timeout=10).number, 1)
        confirmed, conflicts, excluded = review.confirm_selected(
            self.faculty, "FACULTY", self.assessment.pk, {result.pk: 0}, REASON,
        )
        self.assertEqual((confirmed, [row.pk for row in conflicts], excluded), (0, [result.pk], 0))
        self.assertEqual(result.review_revisions.get().answers, "ABCA")
