from concurrent.futures import ThreadPoolExecutor
from threading import Event
from time import monotonic, sleep
from unittest.mock import patch
import uuid

from django.core import mail, signing
from django.core.exceptions import PermissionDenied, ValidationError
from django.db import OperationalError, connection, connections, transaction
from django.test import override_settings, skipUnlessDBFeature
from django.utils import timezone

from apps.academics.models import FacultyAssignment, TenantTermGradingPeriod, Term
from apps.academics.services import AcademicGovernanceService
from apps.auditlog.models import AuditLog
from apps.departmental_exams.stage4_test_support import Stage4TestCase, Stage4TransactionTestCase
from apps.grading.models import (
    GradeActivity, GradeEncodingControl, GradingPeriodLock, GradingTemplate, GradingTemplateComponent, GradingTemplatePeriod,
    StudentActivityScore,
)
from apps.grading.services import FacultyGradingService
from apps.notifications.models import NotificationQueue
from apps.rbac.models import Permission, UserPermission

from . import posting, posting_mail, review, services
from .models import GradePosting, PostedScoreChange, PostingReceipt
from .tests_review import ReviewFixture


class PostingFixture(ReviewFixture):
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
        self.result = self.capture(self.page())
        self.path = self.url("post_scores")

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
    def test_faculty_confirmation_and_history(self):
        review.save_review(self.faculty, "FACULTY", self.assessment.pk, self.result.pk, 0, "A_MD", "Verified")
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
        self.assertContains(self.client.get(response.url, secure=True), "Posted 1")
        item = PostingReceipt.objects.get()
        self.assertEqual((item.initial_score, item.confirmed_score, item.grade.raw_score), (4, 2, 2))
        self.assertEqual(item.revision.number, 1)
        self.assertEqual(item.posting.actor, self.faculty)
        self.assertEqual(NotificationQueue.objects.filter(reference_type=posting_mail.REFERENCE).count(), 1)
        posting_mail.process()
        posting_mail.process()
        self.assertEqual(len(mail.outbox), 1)
        self.assertIn(response.url, mail.outbox[0].body)
        self.assertNotIn(self.issue.student.student_no, mail.outbox[0].body)
        with self.assertRaises(ValidationError):
            PostingReceipt.objects.update(confirmed_score=0)
        review.save_review(self.faculty, "FACULTY", self.assessment.pk, self.result.pk, 1, "ABCD", "Rechecked")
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
        review.save_review(delegate, "ADMIN", self.assessment.pk, self.result.pk, 0, "ABCD", "Checked")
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
        review.save_review(self.faculty, "FACULTY", self.assessment.pk, self.result.pk, 0, "ABCD", "Checked")
        with self.assertRaises(ValidationError):
            self.confirm(token)
        token = self.token()
        self.capture(self.page(prior=str(self.result.page_id)))
        with self.assertRaises(ValidationError):
            self.confirm(token)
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
        review.save_review(self.faculty, "FACULTY", self.assessment.pk, self.result.pk, 0, "ABC-", "Uncertain")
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
        self.capture(self.page("BsAsDsCs", issue=issue), batch=uuid.uuid4())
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
    def test_reversal_guard(self):
        from django.db.migrations.exceptions import IrreversibleError
        from django.db.migrations.executor import MigrationExecutor
        previous = [("assessment_checking", "0006_scan_review_revision")]
        try:
            MigrationExecutor(connection).migrate(previous)
            self.assertNotIn(GradePosting._meta.db_table, connection.introspection.table_names())
        finally:
            MigrationExecutor(connection).migrate([("assessment_checking", "0007_grade_posting")])
        self.confirm(self.token())
        with self.assertRaises(IrreversibleError):
            MigrationExecutor(connection).migrate(previous)
        self.assertEqual(PostingReceipt.objects.get().confirmed_score, 4)
