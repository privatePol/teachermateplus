from concurrent.futures import ThreadPoolExecutor
import os
from pathlib import Path
from datetime import datetime, timedelta, timezone as utc_timezone
from threading import Event
from time import monotonic, sleep
from unittest.mock import patch
import uuid

from django.core import mail, signing
from django.core.exceptions import PermissionDenied, ValidationError
from django.db import OperationalError, connection, connections, models, transaction
from django.test import override_settings, skipUnlessDBFeature
from django.urls import reverse
from django.utils import timezone

from apps.academics.models import FacultyAssignment, TenantTermGradingPeriod, Term
from apps.academics.services import AcademicGovernanceService
from apps.auditlog.models import AuditLog
from apps.departmental_exams.stage4_test_support import Stage4TestCase, Stage4TransactionTestCase
from apps.grading.models import (
    GradeActivity, GradeEncodingControl, GradingPeriodLock, GradingTemplate, GradingTemplateComponent, GradingTemplatePeriod,
    GradingTemplateSubcomponent, StudentActivityScore,
)
from apps.grading.services import FacultyGradingService
from apps.notifications.models import NotificationQueue
from apps.rbac.models import Permission, UserPermission

from . import posting, posting_mail, review, services
from .models import GradePosting, PostedScoreChange, PostingReceipt, ScanCapture, ScanDevice, ScanResult, ScanReviewRevision
from .tests_review import ReviewFixture


def original_fixture(case):
    from tempfile import TemporaryDirectory
    from .tests_scandesk import png
    case.enterContext(override_settings(ASSESSMENT_SCAN_PRIVATE_ROOT=case.enterContext(TemporaryDirectory())))
    return png()


def store_original(result, data):
    from .models import ScanReceipt
    from .scan_storage import persist, private_root
    receipt = ScanReceipt.objects.create(page_id=uuid.UUID(str(result.page_id)), batch_id=result.batch_id,
                                         sequence=result.sequence, device=result.device,
                                         sha256=result.payload["image_sha256"], byte_count=len(data))
    persist(private_root(), receipt, data)
    receipt._finalize_storage()


class PostingFixture(ReviewFixture):
    def page(self, *args, **kwargs):
        from hashlib import sha256
        return dict(super().page(*args, **kwargs), image_sha256=sha256(self.image).hexdigest(), bytes=len(self.image))

    def capture(self, *args, **kwargs):
        result = super().capture(*args, **kwargs)
        store_original(result, self.image)
        return result

    approve_fixture_capture = True

    def setUp(self):
        super().setUp()
        FacultyAssignment.objects.filter(offering=self.offering).update(accepted_at=timezone.now())
        self.faculty.email = "test@example.org"
        self.faculty.save(update_fields=["email"])
        template = GradingTemplate.objects.create(tenant=self.tenant, code="POST", name="Raw", is_published=True)
        self.period = GradingTemplatePeriod.objects.create(template=template, name="Midterm", code="MIDTERM")
        self.component = GradingTemplateComponent.objects.create(
            template_period=self.period, name="Exam", code="EXAM", weight_percentage=100,
        )
        self.activity = GradeActivity.objects.create(
            tenant=self.tenant, campus=self.campus, offering=self.offering, template_period=self.period,
            template_component=self.component, title="Exam", total_score=4,
        )
        self.activity.refresh_from_db()
        self.image = original_fixture(self)
        self.result = self.capture(self.page())
        self.path = self.url("post_scores")
        if self.approve_fixture_capture:
            self.approve_capture(self.result)

    def approve_capture(self, result, answers="ABCD"):
        return review.save_review(self.faculty, "FACULTY", self.assessment.pk, result.pk, 0, answers,
                                  "Compared with synthetic original", confirm_capture=True)

    def token(self):
        rows = posting.rows_for(self.assessment, self.activity)
        state = posting.snapshot(self.faculty, self.assessment, self.activity, rows)
        return posting.preview(self.faculty, self.assessment, self.activity, rows,
                               signing.dumps(state, salt=posting.SALT), [r["id"] for r in rows])[1]

    def confirm(self, token):
        return posting.confirm(self.faculty, self.assessment.pk, token, verified=True)


@override_settings(ALLOWED_HOSTS=["testserver"], EMAIL_BACKEND="django.core.mail.backends.locmem.EmailBackend",
                   FACULTY_PORTAL_BASE_URL="https://faculty.example.org")
class PostingTests(PostingFixture, Stage4TestCase):
    def confirmation_preview(self, activity, results):
        response = self.client.get(self.path, {"activity": activity.pk}, secure=True)
        return self.client.post(self.path, {
            "activity": activity.pk, "snapshot": response.context["snapshot"],
            "selected": [str(result.pk) for result in results],
        }, secure=True)

    def assign_written_subcomponent(self):
        subcomponent = GradingTemplateSubcomponent.objects.create(
            template_component=self.component, code="WRITTEN", name="Written examinations", weight_percentage=100,
        )
        self.activity.template_subcomponent = subcomponent
        self.activity.save(update_fields=["template_subcomponent"])
        return subcomponent

    def test_identical_activity_titles_keep_distinct_posting_targets(self):
        subcomponent = self.assign_written_subcomponent()
        other = GradeActivity.objects.create(
            tenant=self.tenant, campus=self.campus, offering=self.offering, template_period=self.period,
            template_component=self.component, template_subcomponent=subcomponent,
            title=self.activity.title, total_score=self.activity.total_score,
        )
        selector = self.client.get(self.path, secure=True)
        for activity in (self.activity, other):
            label = f"#{activity.pk} · Exam · Midterm · Exam / Written examinations · 4.00 points"
            self.assertContains(selector, f'<option value="{activity.pk}">{label}</option>', html=True)
        for activity in (self.activity, other):
            with self.subTest(activity=activity.pk):
                confirmation = self.confirmation_preview(activity, [self.result])
                self.assertContains(confirmation, f"Activity #{activity.pk}")
                self.assertContains(confirmation, "Written examinations")
                self.assertContains(confirmation, "Maximum points")
                state = signing.loads(confirmation.context["confirmation"], salt=posting.SALT + ".confirm")
                self.assertEqual(state["state"]["target"]["activity"], activity.pk)
        self.assertFalse(GradePosting.objects.exists())

    def test_posting_trace_uses_server_receipt_range_and_explicit_missing_capture(self):
        self.assign_written_subcomponent()
        enrollment = self._student("REVIEW-002")
        issue = services.issue_sheet(self.faculty, self.assessment.sittings.get().pk,
                                     enrollment.pk, portal="FACULTY")
        second = self.capture(self.page(issue=issue), batch=uuid.uuid4())
        self.approve_capture(second)
        # Seed only the immutable server timestamps in this disposable fixture.
        for result, hour, minute in ((self.result, 1, 15), (second, 5, 45)):
            models.QuerySet.update(ScanResult.objects.filter(pk=result.pk),
                                   created_at=datetime(2026, 12, 29, hour, minute, tzinfo=utc_timezone.utc))
        with timezone.override("UTC"):
            confirmation = self.confirmation_preview(self.activity, [self.result, second])
        self.assertContains(confirmation, "Dec 29, 2026, 9:15 AM to Dec 29, 2026, 1:45 PM")
        self.assertContains(confirmation, "2 across 2 batches")
        self.assertContains(confirmation, "2 of 2 sheets with completed reviews saved")
        self.assertContains(confirmation, "Synchronization times by batch and sheet")
        self.assertContains(confirmation, "Batch 1")
        self.assertContains(confirmation, "Batch 2")
        self.assertContains(confirmation, "Written examinations")
        for label in ("Device-associated operator", "Workstation-reported capture time"):
            self.assertContains(confirmation, f'<div class="col-sm-6"><dt>{label}</dt>'
                                              '<dd class="mb-0">Not recorded</dd></div>', html=True)
        self.assertFalse(GradePosting.objects.exists())

    def test_posting_trace_distinguishes_operator_capture_ranges_and_receipt_times(self):
        from .tests_scan_results import signed_capture
        from .scan_views import _digest

        origin = "https://testserver"
        scanned = datetime(2026, 12, 27, 1, 30, tzinfo=utc_timezone.utc)
        self.faculty.first_name = "First Scanner"
        self.faculty.save(update_fields=["first_name"])
        ScanDevice.objects.filter(pk=self.device.pk).update(
            activation_origin=origin, activated_at=scanned.replace(hour=0),
        )
        self.device.refresh_from_db()
        delegate = self.make_user("capture-delegate", self.department, ("admin_portal.access", services.ADMIN_PERMISSION))
        delegate.first_name = "Second Scanner"
        delegate.save(update_fields=["first_name"])
        delegated_device = ScanDevice.objects.create(
            assessment=self.assessment, operator=delegate, portal="ADMIN", label="Delegated scanner",
            activation_origin=origin, activated_at=scanned.replace(hour=0), expires_at=self.device.expires_at,
            credential_digest=_digest("d" * 43), account_stamp=_digest(delegate.get_session_auth_hash()),
        )
        self.assign_written_subcomponent()
        results = [self.result]
        for index, operator_device in enumerate((self.device, delegated_device), start=2):
            enrollment = self._student(f"CAPTURE-{index}")
            issue = services.issue_sheet(self.faculty, self.assessment.sittings.get().pk,
                                         enrollment.pk, portal="FACULTY")
            batch = uuid.uuid4()
            page = signed_capture(self.page(issue=issue), batch, operator_device, scanned.replace(hour=index - 1))
            token = "s" if operator_device == self.device else "d"
            results.append(self.capture(page, batch=batch, bearer=f"Bearer {operator_device.pk}." + token * 43))
        for result in results[1:]:
            self.approve_capture(result)
        for result in results:
            models.QuerySet.update(ScanResult.objects.filter(pk=result.pk),
                                   created_at=datetime(2026, 12, 28, 4, 45, tzinfo=utc_timezone.utc))
        with timezone.override("UTC"):
            confirmation = self.confirmation_preview(self.activity, results)
            details = self.client.get(self.url("review_result", results[-1]), secure=True)
        self.assertContains(confirmation, "Dec 27, 2026, 9:30 AM to Dec 27, 2026, 10:30 AM")
        self.assertContains(confirmation, "Dec 28, 2026, 12:45 PM")
        self.assertContains(confirmation, "Not recorded for 1 sheet")
        self.assertContains(confirmation, "First Scanner, Second Scanner")
        self.assertContains(confirmation, "3 across 3 batches")
        self.assertContains(details, "Second Scanner")
        self.assertContains(details, "Dec 27, 2026, 10:30 AM")
        self.assertFalse(GradePosting.objects.exists())

    def test_cross_tenant_cannot_read_posting_target_or_scan_trace(self):
        from django.conf import settings
        from django.contrib.auth import get_user_model
        from apps.rbac.models import UserRole
        from apps.tenants.models import Campus

        campus = Campus.objects.create(tenant=self.other_tenant, code="OUT", name="Other campus")
        actor = get_user_model().objects.create_user(
            "posting-outside", "outside@example.org", "Pass123!", default_tenant=self.other_tenant,
            default_campus=campus, privacy_consent_version=settings.PRIVACY_CONSENT_VERSION,
            privacy_consent_at=timezone.now(),
        )
        role = UserRole.objects.get(user=self.faculty, tenant=self.tenant).role
        UserRole.objects.create(user=actor, role=role, tenant=self.other_tenant, campus=campus)
        self.client.force_login(actor)
        for path in (self.path, self.url("review_result", self.result)):
            response = self.client.get(path, {"activity": self.activity.pk}, secure=True)
            self.assertIn(response.status_code, (403, 404))
            self.assertNotContains(response, "Scan traceability", status_code=response.status_code)
        self.assertFalse(GradePosting.objects.exists())

    def test_receipts_distinguish_partial_and_cumulative_class_posting(self):
        def capture_for(index):
            enrollment = roster[index]
            issue = services.issue_sheet(self.faculty, self.issue.sitting_id, enrollment.pk, portal="FACULTY")
            return self.capture(self.page(issue=issue), batch=uuid.uuid4())

        roster = [self.enrollment, *(self._student(f"CLOSEOUT-{n:02}") for n in range(2, 33))]
        received = [self.result, *(capture_for(n) for n in range(1, 20))]
        review.confirm_selected(self.faculty, "FACULTY", self.assessment.pk,
                                {result.pk: 0 for result in received[1:]}, "Checked synthetic originals.")

        def post(results):
            preview = self.confirmation_preview(self.activity, results)
            posted = self.client.post(self.path, {"confirmation": preview.context["confirmation"], "verified": "yes"},
                                      secure=True)
            self.assertEqual(posted.status_code, 302)
            return posted.url, self.client.get(posted.url, secure=True)

        partial_url, partial = post(received[:17])
        self.assertEqual([partial.context[key] for key in ("previously_posted", "class_total", "remaining", "not_received")],
                         [0, "17/32", 15, 12])
        self.assertEqual(partial.context["receipt"].excluded, 3)
        self.assertContains(partial, "Newly posted 17")

        rest = [capture_for(n) for n in range(20, 32)]
        review.confirm_selected(self.faculty, "FACULTY", self.assessment.pk, {result.pk: 0 for result in rest},
                                "Checked synthetic originals.")
        _, complete = post([*received[17:], *rest])
        self.assertEqual([complete.context[key] for key in ("previously_posted", "class_total", "remaining")],
                         [17, "32/32", 0])
        self.assertEqual(complete.context["receipt"].excluded, 17)
        self.assertContains(complete, "Newly posted 15")
        self.assertEqual(PostingReceipt.objects.filter(assessment=self.assessment).count(), 32)
        old = self.client.get(partial_url, secure=True)
        self.assertEqual(old.context["class_total"], "32/32")
        self.assertEqual(old.context["posted_later"], 15)
        self.assertNotContains(complete, 'id="faculty-tour-card"')
        self.assertContains(complete, 'id="faculty-quick-guide-link"')
        folder = os.environ.get("TMP_GATE5HR4_ARTIFACTS")
        if folder:
            Path(folder, "partial.html").write_bytes(partial.content)
            Path(folder, "complete.html").write_bytes(complete.content)
            guide = self.client.get(reverse("faculty_portal:guide"), secure=True)
            self.assertEqual(guide.status_code, 200)
            Path(folder, "manual-guide.html").write_bytes(guide.content)

    def test_receipt_preserves_genuine_existing_score_conflicts(self):
        enrollment = self._student("CLOSEOUT-CONFLICT")
        issue = services.issue_sheet(self.faculty, self.issue.sitting_id, enrollment.pk, portal="FACULTY")
        conflicted = self.capture(self.page(issue=issue), batch=uuid.uuid4())
        self.approve_capture(conflicted)
        FacultyGradingService.upsert_activity_scores(
            user=self.faculty, activity=self.activity,
            score_payload=[dict(student_id=enrollment.student_id, raw_score=1)],
        )
        preview = self.confirmation_preview(self.activity, [self.result])
        posted = self.client.post(self.path, {"confirmation": preview.context["confirmation"], "verified": "yes"}, secure=True)
        self.assertEqual(posted.status_code, 302)
        result = self.client.get(posted.url, secure=True)
        self.assertEqual(result.context["receipt"].conflicts, 1)
        self.assertEqual(result.context["remaining"], 1)
        self.assertEqual(result.context["class_total"], "1/2")
        self.assertContains(result, "1 existing-score conflict in this posting")
        self.assertEqual(StudentActivityScore.objects.get(activity=self.activity, student=enrollment.student).raw_score, 1)

    def test_ready_to_post_preview_keeps_faculty_undertaking_unchecked(self):
        response = self.client.get(self.path, {"activity": self.activity.pk}, secure=True)
        self.assertContains(response, "Ready to post")
        preview = self.client.post(self.path, dict(activity=self.activity.pk,
            snapshot=response.context["snapshot"], selected=[str(self.result.pk)]), secure=True)
        self.assertContains(preview, posting.UNDERTAKING)
        self.assertContains(preview, 'name="verified" value="yes" required')
        self.assertNotContains(preview, 'name="verified" value="yes" required checked')
        self.assertFalse(GradePosting.objects.exists())

    def test_faculty_confirmation_and_history(self):
        review.save_review(self.faculty, "FACULTY", self.assessment.pk, self.result.pk, 1, "A_MD", "Verified", confirm_capture=True)
        response = self.client.get(self.path, {"activity": self.activity.pk}, secure=True)
        self.assertContains(response, "2 / 4")
        form = dict(activity=self.activity.pk, snapshot=response.context["snapshot"], selected=[str(self.result.pk)])
        preview = self.client.post(self.path, form, secure=True)
        self.assertContains(preview, "Automated recognition may contain errors.")
        form = dict(confirmation=preview.context["confirmation"])
        self.assertEqual(self.client.post(self.path, form, secure=True).status_code, 409)
        self.assertFalse(StudentActivityScore.objects.exists())
        form["verified"] = "yes"
        with self.captureOnCommitCallbacks(execute=True):
            response = self.client.post(self.path, form, secure=True)
            self.assertEqual(response.status_code, 302, response.content[:200])
            self.assertEqual(self.client.post(self.path, form, secure=True).url, response.url)
        self.assertContains(self.client.get(response.url, secure=True), "Newly posted 1")
        item = PostingReceipt.objects.get()
        self.assertEqual((item.initial_score, item.confirmed_score, item.grade.raw_score), (4, 2, 2))
        self.assertEqual(item.revision.number, 2)
        self.assertEqual(item.posting.actor, self.faculty)
        self.assertEqual(NotificationQueue.objects.filter(reference_type=posting_mail.REFERENCE).count(), 1)
        posting_mail.process()
        posting_mail.process()
        self.assertEqual(len(mail.outbox), 1)
        self.assertIn(response.url, mail.outbox[0].body)
        self.assertNotIn(self.issue.student.student_no, mail.outbox[0].body)
        with self.assertRaises(ValidationError):
            PostingReceipt.objects.update(confirmed_score=0)
        review.save_review(self.faculty, "FACULTY", self.assessment.pk, self.result.pk, 2, "ABCD", "Rechecked")
        item.grade.refresh_from_db()
        self.assertEqual(item.grade.raw_score, 2)
        self.assertTrue(posting.rows_for(self.assessment, self.activity)[0]["reason"])
        self.manual(3)
        change = PostedScoreChange.objects.get()
        self.assertEqual((change.previous, change.current, change.actor), (2, 3, self.faculty))
        for action in ("AC_GRADE_POSTED", "AC_GRADE_CHANGED"):
            self.assertTrue(AuditLog.objects.get(action=action).metadata_json["has_anomaly_flags"])

    def manual(self, score):
        return FacultyGradingService.upsert_activity_scores(
            user=self.faculty, activity=self.activity,
            score_payload=[dict(student_id=self.issue.student_id, raw_score=score)],
        )

    def test_recalculation_and_clear_preserve_posted_history(self):
        receipt = self.confirm(self.token()).receipts.get()
        FacultyGradingService.update_activity(
            user=self.faculty, activity=self.activity, template_period=self.period, template_component=self.component,
            template_subcomponent=None, template_detail=None, title="Exam", total_score=8, activity_date=None,
        )
        change = PostedScoreChange.objects.get()
        self.assertEqual(change.previous_computed, receipt.computed_score)
        self.assertNotEqual(change.current_computed, receipt.computed_score)
        FacultyGradingService.upsert_activity_scores(
            user=self.faculty, activity=self.activity, score_payload=[dict(student_id=self.issue.student_id, clear=True)],
        )
        self.assertIsNone(PostedScoreChange.objects.latest("pk").current)
        self.assertEqual(PostingReceipt.objects.get().confirmed_score, 4)

    def test_wrong_signature_selection_and_direct_percentage(self):
        rows = posting.rows_for(self.assessment, self.activity)
        token = signing.dumps(posting.snapshot(self.faculty, self.assessment, self.activity, rows), salt=posting.SALT)
        with self.assertRaises(signing.BadSignature):
            self.confirm(token)
        with self.assertRaises(ValidationError):
            posting.preview(self.faculty, self.assessment, self.activity, rows, token, [rows[0]["id"]]*2)
        token = self.token()
        GradingTemplateComponent.objects.filter(pk=self.component.pk).update(score_input_mode="DIRECT_PERCENTAGE")
        with self.assertRaises(ValidationError):
            self.confirm(token)
        self.assertFalse(StudentActivityScore.objects.exists())

    def test_undertaking_version_and_immutable_acceptance(self):
        token = self.token()
        with patch.object(posting, "UNDERTAKING_VERSION", "2"):
            with self.assertRaises(ValidationError):
                self.confirm(token)
        self.assertFalse(GradePosting.objects.exists())
        batch = self.confirm(token)
        self.assertEqual(batch.undertaking_version, posting.UNDERTAKING_VERSION)
        self.assertEqual(batch.undertaking_text, posting.UNDERTAKING)
        batch.undertaking_version = "2"
        with self.assertRaises(ValidationError):
            batch.save()

    def test_eligible_roster_and_archive_history(self):
        for status in ("DRP", "W", "INC"):
            enrollment = self._student("POST-" + status)
            type(enrollment).objects.filter(pk=enrollment.pk).update(enrollment_status=status)
        batch = self.confirm(self.token())
        self.assertTrue(AuditLog.objects.get(action="AC_GRADE_POSTED").metadata_json["has_anomaly_flags"])
        self.manual(3)
        FacultyGradingService.archive_activity(user=self.faculty, activity=self.activity)
        FacultyGradingService.archive_activity(user=self.faculty, activity=self.activity)
        changes = list(PostedScoreChange.objects.order_by("pk"))
        self.assertEqual([(r.previous, r.current) for r in changes], [(4, 3), (3, None)])
        self.assertEqual(changes[-1].reason, "ACTIVITY_ARCHIVE")
        self.assertEqual(changes[-1].receipt_id, batch.receipts.get().pk)
        self.assertEqual(batch.receipts.get().confirmed_score, 4)
        self.assertEqual(AuditLog.objects.filter(action="AC_GRADE_CHANGED").count(), 2)
        for event in AuditLog.objects.filter(action="AC_GRADE_CHANGED"):
            self.assertTrue(event.metadata_json["has_anomaly_flags"])
        with self.assertRaises(ValidationError):
            PostedScoreChange.objects.update(reason="Changed")

    def test_existing_manual_record_and_lock(self):
        token = self.token()
        lock = GradingPeriodLock.objects.create(
            tenant=self.tenant, campus=self.campus, academic_year=self.offering.academic_year,
            term=self.offering.term, period_code=self.period.code, is_locked=True,
        )
        with self.assertRaises(ValidationError):
            self.confirm(token)
        lock.delete()
        self.assertEqual(self.manual(3), 1)
        with self.assertRaises(ValidationError):
            self.confirm(token)
        self.assertTrue(posting.rows_for(self.assessment, self.activity)[0]["conflict"])
        self.assertEqual(StudentActivityScore.objects.get().raw_score, 3)
        self.assertFalse(GradePosting.objects.exists())

    def test_ownership_delegation_and_direct_deny(self):
        token = self.token()
        delegate = self.make_user("delegate", self.department, ("admin_portal.access", services.ADMIN_PERMISSION))
        review.save_review(delegate, "ADMIN", self.assessment.pk, self.result.pk, 1, "ABCD", "Checked", confirm_capture=True)
        for user in (delegate, self.make_user("other", self.department,
                                              ("faculty_portal.access", services.FACULTY_PERMISSION))):
            self.client.force_login(user)
            self.assertIn(self.client.get(self.path, secure=True).status_code, (403, 404))
            with self.assertRaises(PermissionDenied):
                posting.confirm(user, self.assessment.pk, token, verified=True)
        UserPermission.objects.create(user=self.faculty, permission=Permission.objects.get(code=services.FACULTY_PERMISSION),
                                      tenant=self.tenant, campus=self.campus, grant_type="DENY")
        with self.assertRaises(PermissionDenied):
            self.confirm(token)
        self.assertFalse(GradePosting.objects.exists())

    def test_stale_capture_revision_membership_and_target(self):
        token = self.token()
        review.save_review(self.faculty, "FACULTY", self.assessment.pk, self.result.pk, 1, "ABCD", "Checked", confirm_capture=True)
        with self.assertRaises(ValidationError):
            self.confirm(token)
        token = self.token()
        rescan = self.capture(self.page(prior=str(self.result.page_id)))
        with self.assertRaises(ValidationError):
            self.confirm(token)
        self.assertIn("Capture review required", posting.rows_for(self.assessment, self.activity)[0]["reason"])
        self.approve_capture(rescan)
        token = self.token()
        GradeActivity.objects.filter(pk=self.activity.pk).update(total_score=8)
        with self.assertRaises(ValidationError):
            self.confirm(token)
        GradeActivity.objects.filter(pk=self.activity.pk).update(total_score=4)
        type(self.enrollment).objects.filter(pk=self.enrollment.pk).update(is_active=False)
        with self.assertRaises(ValidationError):
            self.confirm(token)
        self.assertFalse(StudentActivityScore.objects.exists())

    def test_unresolved_and_makeup_held(self):
        review.save_review(self.faculty, "FACULTY", self.assessment.pk, self.result.pk, 1, "ABC-", "Uncertain")
        with self.assertRaises(ValidationError):
            self.token()
        sitting = services.add_special_sitting(self.faculty, self.assessment.pk, portal="FACULTY", label="Makeup")
        issue = services.issue_sheet(self.faculty, sitting.pk, self.enrollment.pk, portal="FACULTY")
        self.capture(self.page(issue=issue), batch=uuid.uuid4())
        rows = posting.rows_for(self.assessment, self.activity)
        self.assertEqual(len(rows), 2)
        self.assertTrue(all("academic decision" in row["reason"] for row in rows))

    def test_bulk_reconciliation_rollback_even_if_service_reports_success(self):
        second = self._student("POST-002")
        issue = services.issue_sheet(self.faculty, self.assessment.sittings.get().pk, second.pk, portal="FACULTY")
        second_result = self.capture(self.page("BsAsDsCs", issue=issue), batch=uuid.uuid4())
        self.approve_capture(second_result, answers="BADC")
        token = self.token()
        service = FacultyGradingService.upsert_activity_scores

        def omit(**kwargs):
            kwargs["score_payload"].pop()
            service(**kwargs)
            return 2

        with patch.object(FacultyGradingService, "upsert_activity_scores", side_effect=omit):
            with self.assertRaisesMessage(ValidationError, "reconciliation"):
                self.confirm(token)
        self.assertFalse(StudentActivityScore.objects.exists())
        self.assertFalse(PostingReceipt.objects.exists())
        batch = self.confirm(token)
        self.assertEqual(dict(batch.receipts.values_list("student_id", "grade__raw_score")),
                         {self.issue.student_id: 4, issue.student_id: 0})

    def test_outbox_recovery_retry_and_uncertain_transport(self):
        batch = self.confirm(self.token())
        with override_settings(FACULTY_PORTAL_BASE_URL="", SITE_URL=""):
            posting_mail.process()
        row = NotificationQueue.objects.get(reference_id=batch.pk.hex)
        self.assertEqual(row.metadata_json["state"], "FAILED_PRE_SEND")
        with patch.object(posting_mail.EmailMessage, "send", side_effect=TimeoutError) as send:
            posting_mail.process()
            posting_mail.process()
            self.assertEqual(send.call_count, 1)
        row.refresh_from_db()
        self.assertEqual(row.metadata_json["state"], "UNCERTAIN")
        self.assertEqual(StudentActivityScore.objects.get().raw_score, 4)


@override_settings(ALLOWED_HOSTS=["testserver"], EMAIL_BACKEND="django.core.mail.backends.locmem.EmailBackend")
class CaptureRecoveryPostingTests(PostingFixture, Stage4TestCase):
    approve_fixture_capture = False

    def submit_review(self, result, revision, *, confirm_capture=False, assessment=None, answers="ABCD"):
        path = self.url("review_result", result) if assessment is None else reverse(
            "assessment_checking_faculty:review_result", args=[assessment.pk, result.pk],
        )
        data = dict(revision=revision, verified="on", reason="Compared the original and verified student identity")
        data.update({f"answer_{number}": value for number, value in enumerate(answers, 1)})
        if confirm_capture:
            data["confirm_capture"] = "on"
        return self.client.post(path, data, secure=True)

    def test_legacy_results_need_explicit_capture_review_before_official_use(self):
        self.assertFalse(ScanCapture.objects.exists())
        result = self.result
        detail = self.client.get(self.url("review_result", result), secure=True)
        self.assertContains(detail, "Historical authorization is unverified")
        self.assertContains(detail, "Workstation-reported capture time")
        self.assertFalse(detail.context["form"]["confirm_capture"].value())
        with self.assertRaisesMessage(ValidationError, "Select eligible results"):
            self.token()
        self.assertEqual(self.submit_review(result, 0).status_code, 302)
        self.assertFalse(result.review_revisions.get().capture_recovery_confirmed)
        self.assertEqual(self.submit_review(result, 1, confirm_capture=True, answers="ABC-").status_code, 422)
        with self.assertRaises(ValidationError):
            self.token()
        self.assertFalse(StudentActivityScore.objects.exists())
        self.assertEqual(self.submit_review(result, 1, confirm_capture=True).status_code, 302)
        approval = result.review_revisions.get(number=2)
        self.assertTrue(approval.capture_recovery_confirmed)
        self.assertEqual(approval.actor, self.faculty)
        self.assertIsNotNone(approval.created_at)
        self.assertIn("verified student identity", approval.reason)
        audit = AuditLog.objects.filter(action="AC_SCAN_REVIEW_SAVED").latest("pk")
        self.assertTrue(audit.metadata_json["capture_recovery_confirmed"])
        with self.assertRaises(ValidationError):
            ScanReviewRevision.objects.filter(pk=approval.pk).update(capture_recovery_confirmed=False)
        token = self.token()
        posted = self.confirm(token)
        receipt = posted.receipts.get()
        self.assertEqual((receipt.confirmed_score, receipt.revision_id), (4, approval.pk))
        self.assertEqual(self.confirm(token).pk, posted.pk)
        self.assertEqual(PostingReceipt.objects.count(), 1)

    def test_backdated_proof_stays_on_hold_and_capture_review_is_scoped(self):
        from django.conf import settings
        from django.contrib.auth import get_user_model
        from apps.rbac.models import UserRole
        from apps.tenants.models import Campus
        from .scan_views import _digest
        from .tests_scan_results import signed_capture

        captured = timezone.now() - timedelta(minutes=20)
        enrollment = self._student("BACKDATED-CAPTURE")
        issue = services.issue_sheet(self.faculty, self.assessment.sittings.get().pk, enrollment.pk, portal="FACULTY")
        self.device.activation_origin = "https://testserver"
        self.device.activated_at = captured - timedelta(minutes=1)
        self.device.revoked_at = timezone.now()
        self.device.save(update_fields=["activation_origin", "activated_at", "revoked_at"])
        current = ScanDevice.objects.create(
            assessment=self.assessment, operator=self.faculty, portal="FACULTY", label="Renewed",
            activation_origin=self.device.activation_origin, activated_at=timezone.now(),
            expires_at=timezone.now() + timedelta(hours=1), credential_digest=_digest("r" * 43),
            account_stamp=self.device.account_stamp,
        )
        batch = uuid.uuid4()
        page = signed_capture(self.page(issue=issue), batch, self.device, captured)
        result = self.capture(page, batch=batch, bearer=f"Bearer {current.pk}." + "r" * 43)
        self.assertEqual(ScanCapture.objects.get(pk=result.page_id).device_id, self.device.pk)
        chosen = next(row for row in posting.rows_for(self.assessment, self.activity) if row["id"] == str(result.pk))
        self.assertEqual(chosen["reason"], "Capture review required before posting.")
        other = services.register(self.faculty, self.offering.pk, portal="FACULTY", title="Other assessment",
                                  question_count=4, answers="ABCD")
        self.assertEqual(self.submit_review(result, 0, confirm_capture=True, assessment=other).status_code, 404)

        campus = Campus.objects.create(tenant=self.other_tenant, code="REC", name="Other campus")
        outsider = get_user_model().objects.create_user(
            "recovery-outsider", "recovery@example.org", "Pass123!", default_tenant=self.other_tenant,
            default_campus=campus, privacy_consent_version=settings.PRIVACY_CONSENT_VERSION,
            privacy_consent_at=timezone.now(),
        )
        role = UserRole.objects.get(user=self.faculty, tenant=self.tenant).role
        UserRole.objects.create(user=outsider, role=role, tenant=self.other_tenant, campus=campus)
        self.client.force_login(outsider)
        self.assertIn(self.submit_review(result, 0, confirm_capture=True).status_code, (403, 404))
        self.client.force_login(self.faculty)
        deny = UserPermission.objects.create(
            user=self.faculty, permission=Permission.objects.get(code=services.FACULTY_PERMISSION),
            tenant=self.tenant, campus=self.campus, grant_type="DENY",
        )
        self.assertIn(self.submit_review(result, 0, confirm_capture=True).status_code, (403, 404))
        self.assertFalse(result.review_revisions.exists())
        self.assertFalse(GradePosting.objects.exists())
        deny.delete()
        self.assertEqual(self.submit_review(result, 0, confirm_capture=True).status_code, 302)
        self.assertTrue(result.review_revisions.get().capture_recovery_confirmed)
        self.assertEqual(self.submit_review(result, 0, confirm_capture=True).status_code, 409)
        self.assertContains(self.client.get(self.url("review_result", result), secure=True),
                            "Historical authorization is unverified")


@skipUnlessDBFeature("has_select_for_update_nowait")
@override_settings(ALLOWED_HOSTS=["testserver"], EMAIL_BACKEND="django.core.mail.backends.locmem.EmailBackend")
class ConcurrentPostingTests(PostingFixture, Stage4TransactionTestCase):
    def governance_race(self, model, existing, writer_first):
        self.assertEqual(connection.vendor, "mysql")
        with connection.cursor() as cursor:
            cursor.execute("SELECT @@tx_isolation")
            self.assertEqual(cursor.fetchone()[0].upper(), "READ-COMMITTED")
        fields = dict(tenant=self.tenant, academic_year=self.offering.academic_year,
                      term=self.offering.term, period_code=self.period.code)
        if model is GradingPeriodLock:
            fields.update(campus=self.campus)
            restriction = {"is_locked": True}
        else:
            restriction = {"status": "CLOSED", "reason": "Test", "notice_to_faculty": "Test"}
        row = model.objects.create(**fields) if existing else None
        token = self.token()
        entered, release, attempting = Event(), Event(), Event()

        def restrict():
            try:
                with transaction.atomic():
                    attempting.set()
                    if row:
                        for name, value in restriction.items():
                            setattr(row, name, value)
                        row.save()
                    else:
                        model.objects.create(**fields, **restriction)
                    if writer_first:
                        entered.set()
                        self.assertTrue(release.wait(15))
            finally:
                connections["default"].close()

        if writer_first:
            with ThreadPoolExecutor(max_workers=1) as pool:
                future = pool.submit(restrict)
                try:
                    self.assertTrue(entered.wait(10))
                    with self.assertRaises(OperationalError):
                        self.confirm(token)
                finally:
                    release.set()
                future.result(timeout=15)
            with self.assertRaises(ValidationError):
                self.confirm(token)
            self.assertFalse(PostingReceipt.objects.exists())
        else:
            original = services._audit

            def pause(*args, **kwargs):
                if args[3] == "AC_GRADE_POSTED":
                    entered.set()
                    self.assertTrue(release.wait(15))
                return original(*args, **kwargs)

            def post():
                try:
                    return self.confirm(token)
                finally:
                    connections["default"].close()

            with patch.object(services, "_audit", side_effect=pause), ThreadPoolExecutor(max_workers=2) as pool:
                first = pool.submit(post)
                try:
                    self.assertTrue(entered.wait(10))
                    second = pool.submit(restrict)
                    self.assertTrue(attempting.wait(10))
                    from concurrent.futures import TimeoutError
                    with self.assertRaises(TimeoutError):
                        second.result(timeout=0.5)
                finally:
                    release.set()
                first.result(timeout=15)
                second.result(timeout=15)
            self.assertEqual(PostingReceipt.objects.count(), 1)
            self.assertTrue(model.objects.filter(**restriction).exists())

    def test_gradingperiodlock_new_posting_first(self):
        self.governance_race(GradingPeriodLock, False, False)

    def test_gradingperiodlock_new_writer_first(self):
        self.governance_race(GradingPeriodLock, False, True)

    def test_gradingperiodlock_existing_posting_first(self):
        self.governance_race(GradingPeriodLock, True, False)

    def test_gradingperiodlock_existing_writer_first(self):
        self.governance_race(GradingPeriodLock, True, True)

    def test_gradeencodingcontrol_new_posting_first(self):
        self.governance_race(GradeEncodingControl, False, False)

    def test_gradeencodingcontrol_new_writer_first(self):
        self.governance_race(GradeEncodingControl, False, True)

    def test_gradeencodingcontrol_existing_posting_first(self):
        self.governance_race(GradeEncodingControl, True, False)

    def test_gradeencodingcontrol_existing_writer_first(self):
        self.governance_race(GradeEncodingControl, True, True)

    def active_period_race(self, writer_first):
        self.assertEqual(connection.vendor, "mysql")
        prelim, midterm = [
            TenantTermGradingPeriod.objects.create(
                tenant=self.tenant, term=self.offering.term, code=code,
                name=code.title(), sequence_no=sequence,
            )
            for sequence, code in enumerate(("PRELIM", "MIDTERM"), 1)
        ]

        def set_period(period):
            return AcademicGovernanceService.set_active_grading_period(
                tenant_id=self.tenant.pk, campus=self.campus, term=self.offering.term,
                period=period,
            )

        def connection_id():
            with connection.cursor() as cursor:
                cursor.execute("SELECT CONNECTION_ID(), @@tx_isolation")
                identifier, isolation = cursor.fetchone()
                self.assertEqual(isolation.upper(), "READ-COMMITTED")
                return identifier

        set_period(midterm)
        token = self.token()
        entered, release, attempting = Event(), Event(), Event()
        connection_ids = {"main": connection_id()}

        def restrict():
            try:
                connection_ids["writer"] = connection_id()
                with transaction.atomic():
                    attempting.set()
                    set_period(prelim)
                    if writer_first:
                        entered.set()
                        self.assertTrue(release.wait(15))
            finally:
                connections["default"].close()

        if writer_first:
            with ThreadPoolExecutor(max_workers=1) as pool:
                future = pool.submit(restrict)
                try:
                    self.assertTrue(entered.wait(10))
                    self.assertNotEqual(connection_ids["writer"], connection_ids["main"])
                    with self.assertRaises(OperationalError) as busy:
                        self.confirm(token)
                    self.assertIn(busy.exception.args[0], {1205, 1213, 3572})
                finally:
                    release.set()
                future.result(timeout=15)
            with self.assertRaises(ValidationError):
                self.confirm(token)
            self.assertFalse(GradePosting.objects.exists())
            self.assertFalse(PostingReceipt.objects.exists())
            self.assertFalse(StudentActivityScore.objects.exists())
            set_period(midterm)
            batch = self.confirm(token)
        else:
            original = services._audit
            with ThreadPoolExecutor(max_workers=1) as pool:
                future = None

                def pause(*args, **kwargs):
                    nonlocal future
                    if args[3] == "AC_GRADE_POSTED":
                        future = pool.submit(restrict)
                        self.assertTrue(attempting.wait(10))
                        self.assertNotEqual(connection_ids["writer"], connection_ids["main"])
                        deadline = monotonic() + 5
                        waiting = False
                        observed = []
                        while monotonic() < deadline and not waiting and not future.done():
                            with connection.cursor() as cursor:
                                cursor.execute(
                                    "SELECT l.lock_table, l.lock_type FROM information_schema.INNODB_LOCK_WAITS w "
                                    "JOIN information_schema.INNODB_TRX r ON r.trx_id=w.requesting_trx_id "
                                    "JOIN information_schema.INNODB_TRX b ON b.trx_id=w.blocking_trx_id "
                                    "JOIN information_schema.INNODB_LOCKS l ON l.lock_id=w.requested_lock_id "
                                    "WHERE r.trx_mysql_thread_id=%s AND b.trx_mysql_thread_id=%s",
                                    (connection_ids["writer"], connection_ids["main"]),
                                )
                                rows = cursor.fetchall()
                                observed.extend(rows)
                                waiting = any(
                                    table.rsplit(".", 1)[-1].strip("`") == Term._meta.db_table and kind == "RECORD"
                                    for table, kind in rows
                                )
                            if not waiting:
                                sleep(0.25)
                        if future.done():
                            future.result()
                        self.assertTrue(waiting, f"Active-period writer did not wait for the academic term: {observed!r}, IDs={connection_ids!r}")
                    return original(*args, **kwargs)

                with patch.object(services, "_audit", side_effect=pause):
                    batch = self.confirm(token)
                future.result(timeout=15)
            current = AcademicGovernanceService.resolve_active_grading_period(
                tenant_id=self.tenant.pk, campus_id=self.campus.pk, term_id=self.offering.term_id,
            )
            self.assertEqual(current.period_id, prelim.pk)

        self.assertEqual(self.confirm(token).pk, batch.pk)
        self.assertEqual(GradePosting.objects.count(), 1)
        self.assertEqual(PostingReceipt.objects.count(), 1)
        self.assertEqual(StudentActivityScore.objects.get().raw_score, 4)

    def test_active_period_writer_first(self):
        self.active_period_race(writer_first=True)

    def test_active_period_posting_first(self):
        self.active_period_race(writer_first=False)

    def test_concurrent_posting_and_ack_retry(self):
        token, competing = self.token(), self.token()
        inside, release = Event(), Event()
        original = services._audit

        def pause(*args, **kwargs):
            if args[3] == "AC_GRADE_POSTED":
                inside.set()
                self.assertTrue(release.wait(15))
            return original(*args, **kwargs)

        def writer():
            try:
                return self.confirm(token)
            finally:
                connections["default"].close()

        with patch.object(services, "_audit", side_effect=pause), ThreadPoolExecutor(max_workers=1) as pool:
            future = pool.submit(writer)
            try:
                if not inside.wait(10):
                    future.result(timeout=1)
                    self.fail("Posting did not reach the audit boundary")
                with self.assertRaises(OperationalError) as busy:
                    self.confirm(competing)
                self.assertIn(busy.exception.args[0], {1205, 1213, 3572})
            finally:
                release.set()
            batch = future.result(timeout=10)
        self.assertEqual(self.confirm(token).pk, batch.pk)
        with self.assertRaises(ValidationError):
            self.confirm(competing)
        self.assertEqual(PostingReceipt.objects.count(), 1)
        self.assertEqual(StudentActivityScore.objects.count(), 1)
        self.assertEqual(NotificationQueue.objects.filter(reference_type=posting_mail.REFERENCE).count(), 1)


@override_settings(ALLOWED_HOSTS=["testserver"])
class PostingMigrationTests(PostingFixture, Stage4TransactionTestCase):
    approve_fixture_capture = False

    def test_reversal_guard(self):
        from django.db.migrations.exceptions import IrreversibleError
        from django.db.migrations.executor import MigrationExecutor
        previous = [("assessment_checking", "0006_scan_review_revision")]
        original = [("assessment_checking", "0007_grade_posting")]
        latest = [("assessment_checking", "0012_evidence_disposition")]
        try:
            executor = MigrationExecutor(connection)
            executor.migrate(previous)
            self.assertNotIn(GradePosting._meta.db_table, connection.introspection.table_names())
            executor = MigrationExecutor(connection)
            executor.migrate(original)
            old = executor.loader.project_state(original).apps.get_model("assessment_checking", "GradePosting")
            retained = old.objects.create(id=uuid.uuid4(), actor_id=self.faculty.pk, assessment_id=self.assessment.pk,
                                          activity_id=self.activity.pk, period_id=self.period.pk, target_snapshot={},
                                          selection_digest="0" * 64, undertaking_version="1",
                                          undertaking_text=posting.UNDERTAKING, posted=1, excluded=0, conflicts=0)
            with self.assertRaises(IrreversibleError):
                MigrationExecutor(connection).migrate(previous)
        finally:
            MigrationExecutor(connection).migrate(latest)
        self.assertEqual(GradePosting.objects.get(pk=retained.pk).undertaking_text, posting.UNDERTAKING)
