from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from io import StringIO
import smtplib
from unittest.mock import patch

from django.contrib.messages.storage.fallback import FallbackStorage
from django.core import mail
from django.core.management import call_command, CommandError
from django.core.mail import EmailMultiAlternatives
from django.core.mail.backends.smtp import EmailBackend as SMTPBackend
from django.db import close_old_connections, connection, IntegrityError, transaction
from django.test import TestCase, TransactionTestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from apps.accounts.models import User
from apps.admin_portal import tests_class_list_change_requests as workflow_fixtures
from apps.admin_portal.views import class_list_change_request_list_view
from apps.core.services.features import FeatureSettingsService
from apps.core.services.settings import SystemSettingService
from apps.enrollment.models import ClassListChangeEmailDelivery as Delivery, ClassListChangeRequest, Enrollment
from apps.enrollment.notifications import ClassListChangeNotificationService as Service, _DispatchStopped, _LeaseSocket
from apps.enrollment.services import ClassListChangeRequestService
from apps.faculty_portal.views import offering_enrollment_view
from apps.rbac.models import Permission, Role, RolePermission, UserPermission, UserRole
from apps.students.models import Student
from apps.tenants.models import Campus, Department, Tenant


class MockSMTPWire:
    """An in-memory socket script: exercises smtplib without connecting anywhere."""

    def __init__(self, replies=None, *, clock=None, read_delay=0):
        self.replies = list(replies or [b"250 OK\r\n", b"250 OK\r\n", b"354 Send data\r\n", b"250 Accepted\r\n"])
        self.clock, self.read_delay = clock, read_delay
        self.writes, self.timeouts = [], []
        self.closed = False

    def settimeout(self, timeout):
        self.timeouts.append(timeout)

    def send(self, data):
        self.writes.append(bytes(data))
        return len(data)

    def recv_into(self, buffer):
        if self.clock is not None:
            timeout = self.timeouts[-1]
            self.clock[0] += min(self.read_delay, timeout)
            if self.read_delay > timeout:
                raise TimeoutError("Synthetic socket timeout")
        reply = self.replies.pop(0)
        buffer[:len(reply)] = reply
        return len(reply)

    def close(self):
        self.closed = True


def mock_smtp_backend(wire):
    backend = SMTPBackend(host="smtp.example.invalid", timeout=Service.TIMEOUT)
    smtp = smtplib.SMTP()  # Empty host: no network connection.
    smtp.sock = wire
    smtp.helo_resp = b"250 Ready"
    backend.connection = smtp
    return backend


class CMLFixtures:
    _grant_role_permissions = workflow_fixtures.ClassListChangeRequestWorkflowTests._grant_role_permissions
    _build_request = workflow_fixtures.ClassListChangeRequestWorkflowTests._build_request

    def setUp(self):
        super().setUp()
        workflow_fixtures.ClassListChangeRequestWorkflowTests.setUp(self)
        self.set_enabled(True)
        self.now = timezone.now()

    def set_enabled(self, enabled, tenant_id="current"):
        SystemSettingService.set(FeatureSettingsService.CML_CHANGE_REQUEST_EMAIL_ENABLED_KEY, enabled,
            tenant_id=self.tenant.pk if tenant_id == "current" else tenant_id, value_type="BOOL")

    def create(self, **kwargs):
        return ClassListChangeRequestService.create_request(
            user=self.fairview_faculty, offering=self.fairview_offering,
            **({"request_type": "ADD", "student": self.fairview_request_student} | kwargs),
        )

    def admin(self, username="second-admin", *, email=None, tenant=None, campus=None, role=None, department=None):
        user = User.objects.create_user(username, email or f"{username}@example.invalid")
        UserRole.objects.create(user=user, role=role or self.campus_admin_role,
            tenant=tenant or self.tenant, campus=campus or self.fairview, department=department)
        return user

    def post(self, action, *, ajax=False, **data):
        request = self._build_request(self.fairview_faculty, method="post",
            path=reverse("faculty_portal:offering_enrollment", args=[self.fairview_offering.pk]),
            data={"action": action, **data})
        request._messages = FallbackStorage(request)
        if ajax:
            request.META["HTTP_X_REQUESTED_WITH"] = "XMLHttpRequest"
        return offering_enrollment_view(request, offering_id=self.fairview_offering.pk)


@override_settings(SITE_URL="https://tmp.example.invalid", EMAIL_BACKEND="django.core.mail.backends.locmem.EmailBackend")
class CMLNotificationTests(CMLFixtures, TestCase):
    def test_normal_and_ajax_add_and_remove_enqueue_without_smtp(self):
        with patch.object(EmailMultiAlternatives, "send") as send:
            for ajax in (False, True):
                for action, data in (
                    ("request_add_class_list_change", {"student": self.fairview_request_student.pk}),
                    ("request_remove_class_list_change", {"enrollments": [self.fairview_enrollment.pk], "remarks": "Synthetic removal"}),
                ):
                    with self.subTest(ajax=ajax, action=action):
                        response = self.post(action, ajax=ajax, **data)
                        self.assertEqual(response.status_code, 200 if ajax else 302)
            self.assertEqual(Delivery.objects.count(), 4)
            self.assertEqual(ClassListChangeRequest.objects.count(), 6)
            send.assert_not_called()
        self.assertEqual(Service.dispatch()["sent"], 4)
        self.assertEqual(len(mail.outbox), 4)

    def test_four_student_snapshot_content_escaping_plain_text_and_branding(self):
        self.fairview_faculty.first_name = "Ada"
        self.fairview_faculty.middle_name = "M."
        self.fairview_faculty.last_name = "Example"
        self.fairview_faculty.save()
        rows = [self.fairview_enrollment]
        for index in range(2, 5):
            student = Student.objects.create(tenant=self.tenant, campus=self.fairview,
                department=self.fairview_department, program=self.fairview_program,
                student_no=f"SYN-{index}", last_name=f"Student{index}", first_name="Test", middle_name="Middle")
            rows.append(Enrollment.objects.create(tenant=self.tenant, campus=self.fairview,
                academic_year=self.academic_year, term=self.term, course_offering=self.fairview_offering, student=student))
        request = self.create(request_type="REMOVE", student=None, enrollments=rows,
                              remarks='<script>alert("synthetic")</script> & review')
        row = request.email_deliveries.get()
        # Submission context is stable even if live remarks change before sending.
        request.remarks = "Changed after submission"
        request.save(update_fields=["remarks"])
        message = Service.build_message(row)
        html = message.alternatives[0].content
        self.assertEqual(message.subject,
            f"NCBA | TeacherMatePlus: Class List Change Request #{request.pk} - Fairview - Remove Student")
        self.assertEqual(message.to, [self.campus_admin.email])
        for text in ("Ada M. Example", self.fairview_faculty.email, self.course.code, self.course.title,
                     self.fairview_section.code, self.fairview_section.name, self.academic_year.name,
                     self.term.code, self.term.name, "Pending", "Remove Student", "Affected students (4)"):
            self.assertIn(text, message.body)
            self.assertIn(text, html)
        for enrollment in rows:
            self.assertIn(enrollment.student.student_no, message.body)
            self.assertIn(enrollment.student.last_name, html)
        self.assertIn("Test Middle", html)
        self.assertIn("&lt;script&gt;", html)
        self.assertNotIn("<script>", html)
        self.assertIn('<script>alert("synthetic")</script> & review', message.body)
        self.assertNotIn("Changed after submission", html)
        self.assertIn("background:linear-gradient(90deg,#1f6a3d", html)
        self.assertIn("Review Class List Change Request", html)
        path = reverse("admin_portal:class_list_change_request_review", args=[request.pk])
        self.assertIn(f"https://tmp.example.invalid{path}?scope_tenant_id={self.tenant.pk}&scope_campus_id={self.fairview.pk}", message.body)
        self.assertNotIn(rows[0].student.student_no, message.subject)
        self.assertNotIn("synthetic", message.subject)
        self.assertEqual(message.alternatives[0].mimetype, "text/html")

    def test_manual_student_references_and_missing_fields(self):
        for name, number, missing in (("Manual Test", "", "Student number not supplied"),
                                       ("", "SYN-MANUAL", "Student name not supplied"),
                                       ("Manual Test", "SYN-MANUAL", None)):
            request = self.create(student=None, student_name=name, student_number=number)
            message = Service.build_message(request.email_deliveries.get())
            self.assertIn("Manual reference", message.body)
            if missing:
                self.assertIn(missing, message.body)
            self.assertEqual(request.email_deliveries.get().submission_context["students"][0]["name"], name)

    def test_number_only_form_does_not_invent_student_name(self):
        response = self.post("request_add_class_list_change", ajax=True, student_number="SYN-NUMBER-ONLY")
        self.assertEqual(response.status_code, 200)
        row = Delivery.objects.get()
        self.assertEqual(row.submission_context["students"][0],
            {"name": "", "number": "SYN-NUMBER-ONLY", "manual": True})
        # Existing item fallback remains compatible with the review UI.
        self.assertEqual(row.request.items.get().reference_student_name, "SYN-NUMBER-ONLY")

    def test_all_eligible_admins_receive_individual_messages(self):
        second = self.admin()
        self.create()
        self.assertEqual(Service.dispatch()["sent"], 2)
        self.assertEqual({tuple(message.to) for message in mail.outbox}, {(self.campus_admin.email,), (second.email,)})
        self.assertTrue(all(not message.cc and not message.bcc for message in mail.outbox))

    def test_normalized_duplicate_addresses_and_repeated_queue_are_deduplicated(self):
        self.admin(email=self.campus_admin.email.upper())
        request = self.create()
        Service.queue_submission(request)
        self.assertEqual(request.email_deliveries.count(), 1)
        self.assertEqual(Service.dispatch()["sent"], 1)
        self.assertEqual(Service.dispatch()["sent"], 0)

    def test_database_constraints_prevent_duplicate_recipient_and_address(self):
        row = self.create().email_deliveries.get()
        second = self.admin()
        for recipient, email in ((row.recipient, "another@example.invalid"), (second, row.recipient_email)):
            with self.subTest(recipient=recipient.pk), self.assertRaises(IntegrityError), transaction.atomic():
                Delivery.objects.create(request=row.request, recipient=recipient, recipient_email=email,
                    tenant=row.tenant, campus=row.campus, submission_context=row.submission_context)

    def test_cross_campus_cross_tenant_wrong_role_and_superuser_excluded(self):
        self.admin("other-campus", campus=self.cubao)
        tenant = Tenant.objects.create(code="OTHER", name="Other tenant")
        campus = Campus.objects.create(tenant=tenant, code="OTHER", name="Other campus")
        self.admin("other-tenant", tenant=tenant, campus=campus)
        registrar = Role.objects.create(code="SYN_REGISTRAR", name="Registrar")
        self._grant_role_permissions(registrar, ["admin_portal.access", "class_list_change_requests.view", "class_list_change_requests.review"])
        self.admin("registrar", role=registrar)
        self.admin("faculty-only", role=self.faculty_role)
        self.create()
        self.assertEqual(list(Delivery.objects.values_list("recipient_id", flat=True)), [self.campus_admin.pk])
        self.assertFalse(Service.eligible(self.fairview_add_request, self.superadmin))

    def test_inactive_user_role_assignment_and_invalid_email_excluded(self):
        for field, obj, invalid in (("is_active", self.campus_admin, False),
                                    ("is_active", self.campus_admin_role, False),
                                    ("is_active", self.campus_admin.user_roles.get(), False),
                                    ("email", self.campus_admin, "not-an-email")):
            old = getattr(obj, field)
            setattr(obj, field, invalid)
            obj.save(update_fields=[field])
            self.assertEqual(self.create().email_deliveries.count(), 0)
            setattr(obj, field, old)
            obj.save(update_fields=[field])

    def test_each_required_permission_and_direct_deny_scopes(self):
        for code in ("admin_portal.access", "class_list_change_requests.view", "class_list_change_requests.review"):
            permission = Permission.objects.get(code=code)
            role_permission = RolePermission.objects.get(role=self.campus_admin_role, permission=permission)
            role_permission.delete()
            self.assertFalse(Service.eligible(self.fairview_add_request, self.campus_admin))
            RolePermission.objects.create(role=self.campus_admin_role, permission=permission)
            for scope in ({}, {"tenant": self.tenant}, {"tenant": self.tenant, "campus": self.fairview}):
                deny = UserPermission.objects.create(user=self.campus_admin, permission=permission, grant_type="DENY", **scope)
                self.assertEqual(self.create().email_deliveries.count(), 0)
                deny.delete()

    def test_other_campus_direct_deny_does_not_block_recipient(self):
        UserPermission.objects.create(user=self.campus_admin,
            permission=Permission.objects.get(code="class_list_change_requests.review"), grant_type="DENY",
            tenant=self.tenant, campus=self.cubao)
        self.assertEqual(self.create().email_deliveries.count(), 1)

    def test_superuser_needs_campus_admin_assignment_and_direct_deny_still_wins(self):
        self.campus_admin.is_superuser = True
        self.campus_admin.save()
        UserPermission.objects.create(user=self.campus_admin,
            permission=Permission.objects.get(code="class_list_change_requests.review"), grant_type="DENY")
        self.assertEqual(self.create().email_deliveries.count(), 0)

    def test_department_and_academic_scope_restrictions(self):
        unrelated = Department.objects.create(tenant=self.tenant, campus=self.fairview, code="UNRELATED", name="Other")
        assignment = self.campus_admin.user_roles.get()
        assignment.department = unrelated
        assignment.save()
        self.assertEqual(self.create().email_deliveries.count(), 0)
        assignment.department = self.fairview_department
        assignment.save()
        for obj in (self.academic_year, self.term, self.course, self.fairview_section):
            obj.is_active = False
            obj.save(update_fields=["is_active"])
            self.assertEqual(self.create().email_deliveries.count(), 0)
            obj.is_active = True
            obj.save(update_fields=["is_active"])

    def test_null_scope_requires_authoritative_scope_visibility(self):
        assignment = self.campus_admin.user_roles.get()
        assignment.campus = None
        assignment.department = None
        assignment.save()
        # Tenant-wide assignment is established by existing ScopeService.
        self.assertTrue(Service.eligible(self.fairview_add_request, self.campus_admin))
        assignment.tenant = None
        assignment.save()
        # A NULL/global role alone cannot bypass build_scope's membership resolution.
        self.assertFalse(Service.eligible(self.fairview_add_request, self.campus_admin))

    def test_feature_off_creation_has_no_backfill_and_queued_rows_pause_then_resume(self):
        request = self.create()
        self.set_enabled(False)
        historical = self.create()
        self.assertEqual(historical.email_deliveries.count(), 0)
        counts = Service.dispatch()
        self.assertEqual(counts["paused"], 1)
        row = request.email_deliveries.get()
        self.assertEqual((row.status, row.attempt_count), (Delivery.Status.PENDING, 0))
        self.set_enabled(True)
        self.assertEqual(Service.dispatch()["sent"], 1)
        self.assertEqual(historical.email_deliveries.count(), 0)

    def test_global_fallback_tenant_override_and_default_off(self):
        SystemSettingService.set(FeatureSettingsService.CML_CHANGE_REQUEST_EMAIL_ENABLED_KEY, False, value_type="BOOL", tenant_id=self.tenant.pk)
        self.assertFalse(FeatureSettingsService.is_cml_change_request_email_enabled(tenant_id=self.tenant.pk))
        from apps.tenants.models import SystemSetting
        SystemSetting.objects.filter(setting_key=FeatureSettingsService.CML_CHANGE_REQUEST_EMAIL_ENABLED_KEY).delete()
        self.assertFalse(FeatureSettingsService.is_cml_change_request_email_enabled(tenant_id=self.tenant.pk))
        self.set_enabled(True, tenant_id=None)
        self.assertTrue(FeatureSettingsService.is_cml_change_request_email_enabled(tenant_id=self.tenant.pk))
        self.set_enabled(False)
        self.assertFalse(FeatureSettingsService.is_cml_change_request_email_enabled(tenant_id=self.tenant.pk))

    def test_revoked_role_direct_deny_membership_and_email_identity_before_dispatch(self):
        for change in ("role", "deny", "campus", "email", "inactive", "department", "academic"):
            with self.subTest(change=change), transaction.atomic():
                request = self.create()
                if change == "role":
                    self.campus_admin.user_roles.update(is_active=False)
                elif change == "deny":
                    UserPermission.objects.create(user=self.campus_admin,
                        permission=Permission.objects.get(code="class_list_change_requests.view"), grant_type="DENY")
                elif change == "campus":
                    self.campus_admin.user_roles.update(campus=self.cubao)
                elif change == "email":
                    User.objects.filter(pk=self.campus_admin.pk).update(email="changed@example.invalid")
                elif change == "inactive":
                    User.objects.filter(pk=self.campus_admin.pk).update(is_active=False)
                elif change == "department":
                    self.campus_admin.user_roles.update(department=self.cubao_department)
                else:
                    type(self.term).objects.filter(pk=self.term.pk).update(is_active=False)
                self.assertEqual(Service.dispatch()["sent"], 0)
                self.assertEqual(request.email_deliveries.get().status, Delivery.Status.SKIPPED)
                transaction.set_rollback(True)

    def test_disabled_during_claim_is_paused_without_consuming_attempt(self):
        self.create()
        original = Service.preflight
        def disable(*args, **kwargs):
            self.set_enabled(False)
            return original(*args, **kwargs)
        with patch.object(Service, "preflight", side_effect=disable):
            self.assertEqual(Service.dispatch()["paused"], 1)
        row = Delivery.objects.get()
        self.assertEqual((row.status, row.attempt_count), (Delivery.Status.PENDING, 0))
        self.set_enabled(True)
        self.assertEqual(Service.dispatch()["sent"], 1)

    def test_claim_repetition_stale_recovery_and_sent_finality(self):
        request = self.create()
        row = request.email_deliveries.get()
        first = Service.claim(row.pk, now=self.now)
        self.assertIsNotNone(first)
        self.assertIsNone(Service.claim(row.pk, now=self.now))
        later = self.now + Service.LEASE + timedelta(seconds=1)
        self.assertEqual(Service.dispatch(now=later)["sent"], 1)
        self.assertEqual(Service.dispatch(now=later + Service.LEASE)["sent"], 0)
        row.refresh_from_db()
        self.assertEqual((row.status, row.attempt_count), (Delivery.Status.SENT, 2))

    def test_lost_and_expired_claims_cannot_finalize_replacement_owner(self):
        row = self.create().email_deliveries.get()
        old = Service.claim(row.pk, now=self.now)
        ready, reason = Service.preflight(row.pk, old, now=self.now + Service.LEASE)
        self.assertIsNone(ready)
        self.assertEqual(reason, "claim_lost")
        later = self.now + Service.LEASE + timedelta(seconds=1)
        replacement = Service.claim(row.pk, now=later)
        self.assertNotEqual(old, replacement)
        self.assertEqual(Service.preflight(row.pk, old, now=later)[1], "claim_lost")

    def test_paused_preparation_cannot_send_after_replacement_worker_sent(self):
        row = self.create().email_deliveries.get()
        clock = [self.now]
        original_build = Service.build_message
        replacement_results = []

        def paused_build(delivery):
            message = original_build(delivery)
            if not replacement_results:
                # A has passed preflight. While A is preparing its message, its
                # lease expires and B completes a reclaimed delivery.
                replacement_results.append(None)
                clock[0] += Service.LEASE + timedelta(seconds=1)
                replacement_results[0] = Service.dispatch()
            return message

        with patch("apps.enrollment.notifications.timezone.now", side_effect=lambda: clock[0]):
            with patch.object(Service, "build_message", side_effect=paused_build):
                first_result = Service.dispatch()
        row.refresh_from_db()
        self.assertEqual(replacement_results[0]["sent"], 1)
        self.assertEqual(first_result["sent"], 0)
        self.assertEqual((row.status, row.attempt_count), (Delivery.Status.SENT, 2))
        self.assertEqual(len(mail.outbox), 1)

    def test_expired_preparation_cannot_renew_or_send_and_remains_reclaimable(self):
        row = self.create().email_deliveries.get()
        clock = [self.now]
        original_build = Service.build_message
        def expire(delivery):
            message = original_build(delivery)
            clock[0] += Service.LEASE + timedelta(seconds=1)
            return message
        with patch("apps.enrollment.notifications.timezone.now", side_effect=lambda: clock[0]):
            with patch.object(Service, "build_message", side_effect=expire):
                self.assertEqual(Service.dispatch()["sent"], 0)
            row.refresh_from_db()
            token, until = row.claim_token, row.claimed_until
            self.assertFalse(Service.renew_claim(row.pk, token, now=clock[0]))
            row.refresh_from_db()
            self.assertEqual((row.status, row.claimed_until), (Delivery.Status.PROCESSING, until))
            self.assertEqual(Service.dispatch()["sent"], 1)
        self.assertEqual(len(mail.outbox), 1)

    def test_atomic_renewal_rejects_replacement_between_preflight_and_update(self):
        from uuid import uuid4
        row = self.create().email_deliveries.get()
        token = Service.claim(row.pk, now=self.now)
        replacement = uuid4()
        original_preflight = Service.preflight
        def supersede(*args, **kwargs):
            result = original_preflight(*args, **kwargs)
            Delivery.objects.filter(pk=row.pk).update(status=Delivery.Status.SENT, claim_token=replacement)
            return result
        with patch.object(Service, "preflight", side_effect=supersede):
            with self.assertRaises(_DispatchStopped) as exc:
                Service.authorize_transport(row.pk, token, clock=lambda: self.now)
        self.assertEqual(exc.exception.reason, "claim_lost")
        self.assertFalse(Service.renew_claim(row.pk, token, now=self.now))
        row.refresh_from_db()
        self.assertEqual((row.status, row.claim_token), (Delivery.Status.SENT, replacement))

    def test_valid_renewal_extends_lease_without_spending_another_attempt(self):
        row = self.create().email_deliveries.get()
        token = Service.claim(row.pk, now=self.now)
        renewed = self.now + timedelta(seconds=30)
        self.assertTrue(Service.renew_claim(row.pk, token, now=renewed))
        row.refresh_from_db()
        self.assertEqual((row.claimed_until, row.attempt_count), (renewed + Service.LEASE, 1))

    def test_authorization_and_feature_changes_during_preparation_prevent_send(self):
        original_build = Service.build_message
        for change in ("feature", "deny", "email", "role"):
            with self.subTest(change=change), transaction.atomic():
                row = self.create().email_deliveries.get()
                def change_authority(delivery):
                    message = original_build(delivery)
                    if change == "feature":
                        self.set_enabled(False)
                    elif change == "deny":
                        UserPermission.objects.create(user=self.campus_admin,
                            permission=Permission.objects.get(code="class_list_change_requests.review"), grant_type="DENY")
                    elif change == "email":
                        User.objects.filter(pk=self.campus_admin.pk).update(email="replaced@example.invalid")
                    else:
                        self.campus_admin.user_roles.update(is_active=False)
                    return message
                with patch.object(Service, "build_message", side_effect=change_authority):
                    with patch.object(EmailMultiAlternatives, "send") as send:
                        self.assertEqual(Service.dispatch()["sent"], 0)
                        send.assert_not_called()
                row.refresh_from_db()
                self.assertEqual(row.status, Delivery.Status.PENDING if change == "feature" else Delivery.Status.SKIPPED)
                transaction.set_rollback(True)

    def test_mock_smtp_success_and_lease_budget_coordination(self):
        row = self.create().email_deliveries.get()
        wire = MockSMTPWire()
        backend = mock_smtp_backend(wire)
        self.assertLess(Service.TRANSPORT_BUDGET + Service.TIMEOUT, Service.LEASE.total_seconds())
        with patch("apps.enrollment.notifications.get_connection", return_value=backend), patch.object(backend, "open", return_value=False):
            self.assertEqual(Service.dispatch()["sent"], 1)
        row.refresh_from_db()
        self.assertEqual((row.status, row.attempt_count), (Delivery.Status.SENT, 1))
        self.assertEqual(len(wire.writes), 4)  # MAIL, RCPT, DATA, complete MIME body.
        self.assertIn(b"Class List Change Request", wire.writes[-1])
        self.assertTrue(wire.closed)
        self.assertTrue(all(0 < timeout <= Service.TIMEOUT for timeout in wire.timeouts))

    def test_slow_multiline_smtp_replies_share_one_total_deadline(self):
        row = self.create().email_deliveries.get()
        clock = [0.0]
        wire = MockSMTPWire([b"250-Slow reply\r\n"] * 20, clock=clock, read_delay=8)
        backend = mock_smtp_backend(wire)
        with patch("apps.enrollment.notifications.get_connection", return_value=backend), patch.object(backend, "open", return_value=False):
            with patch("apps.enrollment.notifications.monotonic", side_effect=lambda: clock[0]):
                self.assertEqual(Service.dispatch()["failed"], 1)
        self.assertEqual(clock[0], Service.TRANSPORT_BUDGET)
        self.assertEqual(len(wire.writes), 1)  # Deadline expired before RCPT or DATA.
        self.assertTrue(wire.closed)
        row.refresh_from_db()
        self.assertEqual(row.status, Delivery.Status.FAILED)
        self.assertEqual(row.outcome_code, "email_or_preflight_failed")

    def test_expired_smtp_setup_cannot_start_message_transmission(self):
        row = self.create().email_deliveries.get()
        clock = [0.0]
        wire = MockSMTPWire()
        backend = mock_smtp_backend(wire)
        def slow_setup():
            clock[0] += Service.TRANSPORT_BUDGET + 1
            return False
        with patch("apps.enrollment.notifications.get_connection", return_value=backend), patch.object(backend, "open", side_effect=slow_setup):
            with patch("apps.enrollment.notifications.monotonic", side_effect=lambda: clock[0]):
                self.assertEqual(Service.dispatch()["failed"], 1)
        self.assertFalse(wire.writes)
        self.assertTrue(wire.closed)

    def test_smtp_socket_write_rejects_lost_owner_without_sending(self):
        row = self.create().email_deliveries.get()
        clock = [0.0]
        wire = MockSMTPWire()
        def lost_owner():
            raise _DispatchStopped("claim_lost")
        guarded = _LeaseSocket(wire, deadline=60, timeout=10, renew=lost_owner)
        with patch("apps.enrollment.notifications.monotonic", side_effect=lambda: clock[0]):
            with self.assertRaises(_DispatchStopped):
                guarded.sendall(b"DATA must not leave this worker")
        self.assertFalse(wire.writes)

    def test_smtp_owner_is_rechecked_after_setup_before_data(self):
        from uuid import uuid4
        row = self.create().email_deliveries.get()
        wire = MockSMTPWire()
        backend = mock_smtp_backend(wire)
        replacement = uuid4()
        def replacement_completed():
            Delivery.objects.filter(pk=row.pk).update(status=Delivery.Status.SENT, claim_token=replacement)
            return False
        with patch("apps.enrollment.notifications.get_connection", return_value=backend), patch.object(backend, "open", side_effect=replacement_completed):
            self.assertEqual(Service.dispatch()["sent"], 0)
        self.assertFalse(wire.writes)
        row.refresh_from_db()
        self.assertEqual((row.status, row.claim_token), (Delivery.Status.SENT, replacement))

    def test_worker_losing_claim_while_sending_does_not_overwrite_new_owner(self):
        row = self.create().email_deliveries.get()
        replacement_tokens = []
        def replace_owner(message, **kwargs):
            Delivery.objects.filter(pk=row.pk).update(claimed_until=self.now - timedelta(seconds=1))
            replacement_tokens.append(Service.claim(row.pk, now=self.now))
            return 1
        with patch.object(EmailMultiAlternatives, "send", autospec=True, side_effect=replace_owner):
            self.assertEqual(Service.dispatch(now=self.now)["sent"], 0)
        row.refresh_from_db()
        self.assertEqual(row.status, Delivery.Status.PROCESSING)
        self.assertEqual(row.claim_token, replacement_tokens[0])

    def test_partial_failure_retries_only_failed_recipient_and_sanitizes_errors(self):
        second = self.admin()
        self.create()
        original = EmailMultiAlternatives.send
        def send(message, **kwargs):
            if message.to == [second.email]:
                raise RuntimeError("SYN-SECRET-STUDENT faculty remarks smtp credentials")
            return original(message, **kwargs)
        with patch.object(EmailMultiAlternatives, "send", autospec=True, side_effect=send):
            counts = Service.dispatch(now=self.now)
        self.assertEqual((counts["sent"], counts["failed"]), (1, 1))
        failed = Delivery.objects.get(recipient=second)
        self.assertEqual(failed.outcome_code, "email_or_preflight_failed")
        self.assertEqual(Service.dispatch(now=self.now)["sent"], 0)
        self.assertEqual(Service.dispatch(now=self.now + timedelta(minutes=1))["sent"], 1)
        self.assertEqual(len(mail.outbox), 2)

    def test_retry_budget_and_final_crashed_claim_are_bounded(self):
        row = self.create().email_deliveries.get()
        with patch.object(EmailMultiAlternatives, "send", return_value=0) as send:
            for index in range(7):
                Service.dispatch(now=self.now + timedelta(minutes=index * 10))
            self.assertEqual(send.call_count, Service.MAX_ATTEMPTS)
        row.refresh_from_db()
        self.assertEqual((row.status, row.attempt_count), (Delivery.Status.FAILED, 5))
        Delivery.objects.filter(pk=row.pk).update(status=Delivery.Status.PROCESSING,
            claimed_until=self.now - timedelta(seconds=1))
        Service.dispatch(now=self.now)
        row.refresh_from_db()
        self.assertEqual((row.status, row.outcome_code), (Delivery.Status.FAILED, "retry_exhausted"))

    def test_no_notifications_from_gets_saves_review_cancel_or_unrelated_update(self):
        # Existing fixture requests predate enablement, so updates cannot backfill.
        request = self._build_request(self.campus_admin)
        self.assertEqual(class_list_change_request_list_view(request).status_code, 200)
        self.fairview_add_request.remarks = "Changed"
        self.fairview_add_request.save()
        ClassListChangeRequestService.review_request(user=self.campus_admin,
            request_obj=self.fairview_add_request, approved=False, review_remarks="Rejected")
        ClassListChangeRequestService.cancel_request(user=self.cubao_faculty, request_obj=self.cubao_remove_request)
        self.assertFalse(Delivery.objects.exists())
        pending = self.create()
        ClassListChangeRequestService.review_request(user=self.campus_admin, request_obj=pending, approved=True)
        self.assertEqual(Service.dispatch()["sent"], 0)
        self.assertEqual(Delivery.objects.count(), 1)

    def test_pending_cancellation_suppresses_already_queued_email(self):
        request = self.create()
        ClassListChangeRequestService.cancel_request(user=self.fairview_faculty, request_obj=request)
        self.assertEqual(Service.dispatch()["skipped"], 1)

    def test_scope_mismatch_is_suppressed(self):
        row = self.create().email_deliveries.get()
        Delivery.objects.filter(pk=row.pk).update(campus=self.cubao)
        self.assertEqual(Service.dispatch()["skipped"], 1)
        row.refresh_from_db()
        self.assertEqual(row.outcome_code, "scope_mismatch")

    def test_missing_or_unsafe_site_url_fails_without_disclosing_content(self):
        for url in ("", "javascript:alert(1)", "https://user:password@example.invalid", "https://tmp.example.invalid?x=1"):
            with self.subTest(url=url), override_settings(SITE_URL=url), transaction.atomic():
                row = self.create().email_deliveries.get()
                self.assertEqual(Service.dispatch()["failed"], 1)
                row.refresh_from_db()
                self.assertEqual(row.outcome_code, "email_or_preflight_failed")
                transaction.set_rollback(True)

    def test_console_backend_never_prints_private_content(self):
        self.create(remarks="SYN-PRIVATE-REMARKS")
        output = StringIO()
        with override_settings(EMAIL_BACKEND="django.core.mail.backends.console.EmailBackend"), patch("sys.stdout", output):
            self.assertEqual(Service.dispatch()["failed"], 1)
        self.assertEqual(output.getvalue(), "")
        self.assertEqual(Delivery.objects.get().outcome_code, "unsafe_console_backend")

    def test_worker_command_outputs_counts_only_and_validates_limit(self):
        self.create(remarks="SYN-PRIVATE-REMARKS")
        output = StringIO()
        call_command("process_cml_email_notifications", stdout=output)
        self.assertEqual(output.getvalue().strip(), "CML email: sent=1, failed=0, skipped=0, paused=0")
        with self.assertRaises(CommandError):
            call_command("process_cml_email_notifications", limit=0)
        with patch.object(Service, "dispatch", side_effect=RuntimeError("SYN-PRIVATE-SQL")):
            with self.assertRaisesMessage(CommandError, "CML email dispatch deferred") as exc:
                call_command("process_cml_email_notifications")
            self.assertNotIn("SYN-PRIVATE", str(exc.exception))


@override_settings(SITE_URL="https://tmp.example.invalid", EMAIL_BACKEND="django.core.mail.backends.locmem.EmailBackend")
class CMLTransactionTests(CMLFixtures, TransactionTestCase):
    def test_smtp_transport_holds_no_database_transaction_or_lock(self):
        row = self.create().email_deliveries.get()
        wire = MockSMTPWire()
        original_send = wire.send
        def checked_send(data):
            self.assertFalse(connection.in_atomic_block)
            self.assertTrue(connection.get_autocommit())
            # A competing worker cannot reclaim during the bounded active send.
            self.assertIsNone(Service.claim(row.pk, now=timezone.now()))
            return original_send(data)
        wire.send = checked_send
        backend = mock_smtp_backend(wire)
        with patch("apps.enrollment.notifications.get_connection", return_value=backend), patch.object(backend, "open", return_value=False):
            self.assertEqual(Service.dispatch()["sent"], 1)
        self.assertTrue(wire.closed)

    def test_uncommitted_intent_is_invisible_and_committed_request_dispatches(self):
        def visible_count():
            close_old_connections()
            try:
                return Delivery.objects.count()
            finally:
                close_old_connections()
        with transaction.atomic():
            request = self.create()
            self.assertEqual(request.email_deliveries.count(), 1)
            with ThreadPoolExecutor(max_workers=1) as pool:
                self.assertEqual(pool.submit(visible_count).result(), 0)
            self.assertFalse(getattr(mail, "outbox", []))
        self.assertEqual(Service.dispatch()["sent"], 1)

    def test_outer_rollback_and_item_failure_leave_no_intent_or_email(self):
        with self.assertRaises(RuntimeError):
            with transaction.atomic():
                self.create()
                raise RuntimeError("Rollback")
        self.assertFalse(Delivery.objects.exists())
        with patch("apps.enrollment.services.ClassListChangeRequestItem.objects.create", side_effect=RuntimeError("Item failure")):
            with self.assertRaises(RuntimeError):
                self.create()
        self.assertEqual(ClassListChangeRequest.objects.count(), 2)
        self.assertEqual(Service.dispatch()["sent"], 0)

    def test_smtp_failure_does_not_invalidate_committed_request(self):
        request = self.create()
        with patch.object(EmailMultiAlternatives, "send", side_effect=RuntimeError("SMTP failed")):
            self.assertEqual(Service.dispatch()["failed"], 1)
        request.refresh_from_db()
        self.assertEqual(request.status, ClassListChangeRequest.Status.PENDING)
        self.assertEqual(request.items.count(), 1)

    def test_simultaneous_workers_have_one_atomic_claim_owner(self):
        from threading import Barrier
        row = self.create().email_deliveries.get()
        barrier = Barrier(2)
        def claim():
            close_old_connections()
            try:
                barrier.wait(timeout=10)
                return Service.claim(row.pk, now=self.now)
            finally:
                close_old_connections()
        with ThreadPoolExecutor(max_workers=2) as pool:
            tokens = list(pool.map(lambda _: claim(), range(2)))
        self.assertEqual(sum(token is not None for token in tokens), 1)
        row.refresh_from_db()
        self.assertEqual(row.attempt_count, 1)

    def test_simultaneous_dispatch_sends_one_recipient_once(self):
        from threading import Barrier
        row = self.create().email_deliveries.get()
        barrier = Barrier(2)
        def dispatch():
            close_old_connections()
            try:
                barrier.wait(timeout=10)
                return Service.dispatch()
            finally:
                close_old_connections()
        with patch.object(EmailMultiAlternatives, "send", return_value=1) as send:
            with ThreadPoolExecutor(max_workers=2) as pool:
                results = list(pool.map(lambda _: dispatch(), range(2)))
            self.assertEqual(send.call_count, 1)
        self.assertEqual(sum(result["sent"] for result in results), 1)
        row.refresh_from_db()
        self.assertEqual((row.status, row.attempt_count), (Delivery.Status.SENT, 1))


class CMLFeatureConfigurationTests(TestCase):
    def setUp(self):
        from apps.admin_portal import tests_assignment_acceptance as settings_fixtures
        settings_fixtures.AdminFacultyAssignmentAcceptanceViewTests.setUp(self)
        self.url = reverse("admin_portal:configurable_features_settings")
        self.client.force_login(self.admin_user)

    def payload(self, enabled):
        return {
            "cml_change_request_email_enabled": "on" if enabled else "",
            "enrollment_ownership_mode": "ADMIN_ONLY", "login_lockout_max_attempts": 5,
            "login_lockout_window_minutes": 15, "login_lockout_duration_minutes": 15,
            "faculty_assignment_response_window_days": 3, "faculty_assignment_first_reminder_days": 1,
            "faculty_assignment_repeat_reminder_days": 1, "submission_non_compliance_notice_interval_days": 1,
            "grade_deadline_enforcement_policy": "AUTO_CLOSE_REQUIRES_REOPEN",
            "grade_prediction_default_assumption": "IGNORE_MISSING",
        }

    def test_default_off_setting_renders_and_saves_on_then_off_with_audit(self):
        from apps.auditlog.models import AuditLog
        response = self.client.get(self.url)
        self.assertContains(response, "CML Change Request Email Notification")
        self.assertFalse(response.context["form"].initial["cml_change_request_email_enabled"])
        for enabled in (True, False):
            response = self.client.post(self.url, self.payload(enabled), follow=True)
            self.assertEqual(response.status_code, 200)
            self.assertEqual(FeatureSettingsService.is_cml_change_request_email_enabled(tenant_id=self.tenant.pk), enabled)
            self.assertEqual(response.context["form"].initial["cml_change_request_email_enabled"], enabled)
        self.assertTrue(any(FeatureSettingsService.CML_CHANGE_REQUEST_EMAIL_ENABLED_KEY in (metadata or {}).get("setting_keys", [])
                            for metadata in AuditLog.objects.values_list("metadata_json", flat=True)))

    def test_direct_deny_cannot_toggle_feature(self):
        UserPermission.objects.create(user=self.admin_user,
            permission=Permission.objects.get(code="system_settings.update"), grant_type="DENY")
        self.assertEqual(self.client.post(self.url, self.payload(True)).status_code, 403)
        self.assertFalse(FeatureSettingsService.is_cml_change_request_email_enabled(tenant_id=self.tenant.pk))

    def test_feature_change_stays_in_selected_tenant(self):
        other = Tenant.objects.create(code="CML-OTHER", name="Other")
        self.client.post(self.url, self.payload(True))
        self.assertTrue(FeatureSettingsService.is_cml_change_request_email_enabled(tenant_id=self.tenant.pk))
        self.assertFalse(FeatureSettingsService.is_cml_change_request_email_enabled(tenant_id=other.pk))
