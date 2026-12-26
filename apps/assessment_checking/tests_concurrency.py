from concurrent.futures import ThreadPoolExecutor
from queue import Queue
from time import monotonic, sleep

from django.core.exceptions import ValidationError
from django.db import close_old_connections, connection, connections, transaction
from django.test import TransactionTestCase, skipUnlessDBFeature

from apps.auditlog.models import AuditLog
from apps.core.services.settings import SystemSettingService
from apps.departmental_exams.stage4_test_support import Stage4TestCase
from apps.departmental_exams import tests_personalized_answer_sheets as sheet_fixtures
from apps.enrollment.models import Enrollment
from apps.enrollment.services import EnrollmentAdjustmentService
from apps.rbac.models import Permission
from apps.students.models import Student

from . import services
from .models import AnswerSheetIssue


@skipUnlessDBFeature("has_select_for_update_nowait")
class IssuanceConcurrencyTests(TransactionTestCase):
    make_course = Stage4TestCase.make_course
    make_cycle = Stage4TestCase.make_cycle
    make_student_enrollment = sheet_fixtures.PersonalizedAnswerSheetTests._student

    def setUp(self):
        if connection.vendor != "mysql" or not connection.mysql_is_mariadb:
            self.skipTest("This test checks MariaDB/InnoDB server-side lock waits.")
        Stage4TestCase.setUpTestData.__func__(type(self))
        for code in ("admin_portal.access", services.ADMIN_PERMISSION):
            module, action = code.split(".")
            Permission.objects.get_or_create(code=code, defaults={"module": module, "action": action})
        self.actor = Stage4TestCase.make_user(self, "issuance-operator", self.department,
                                             ("admin_portal.access", services.ADMIN_PERMISSION))
        SystemSettingService.set("FEATURE_ASSESSMENT_CHECKING_ENABLED", True,
                                 tenant_id=self.tenant.pk, value_type="BOOL")
        self.parent = self.make_course()
        self.offering = self.parent.offering_snapshots.get().offering
        course = self.make_course(cycle=self.parent.cycle, code="DEST")
        self.destination = course.offering_snapshots.get().offering
        self.enrollment = self.make_student_enrollment("LOCK-001")
        assessment = services.register(self.actor, self.offering.pk, portal="ADMIN",
                                       title="Lock test", question_count=1, answers="A")
        self.sitting_id = assessment.sittings.get().pk
        with connection.cursor() as cursor:
            cursor.execute("SELECT CONNECTION_ID()")
            self.main_id = cursor.fetchone()[0]
            cursor.execute(
                """SELECT ENGINE FROM information_schema.TABLES
                   WHERE TABLE_SCHEMA=DATABASE() AND TABLE_NAME IN ('students', 'enrollments')"""
            )
            self.assertEqual(cursor.fetchall(), (("InnoDB",), ("InnoDB",)))

    def _issue(self):
        return services.issue_sheet(self.actor, self.sitting_id, self.enrollment.pk, portal="ADMIN")

    def _deactivate(self):
        # StudentForm persists eligibility through an ordinary Student row UPDATE.
        student = Student.objects.get(pk=self.enrollment.student_id)
        student.is_active = False
        student.status = Student.Status.INACTIVE
        student.save(update_fields=["is_active", "status", "updated_at"])

    def _move(self):
        result = EnrollmentAdjustmentService.process(
            user=self.admin, source_offering=self.offering, destination_offering=self.destination,
            student_ids=[self.enrollment.student_id], reason="Change section",
        )
        self.assertEqual(result["totals"]["completed"], 1, result)

    def _on_second_connection(self, conn_ids, action):
        close_old_connections()
        try:
            with connection.cursor() as cursor:
                cursor.execute("SET SESSION innodb_lock_wait_timeout = 12")
                cursor.execute("SELECT CONNECTION_ID()")
                conn_ids.put(cursor.fetchone()[0])
            return action()
        finally:
            connections["default"].close()

    def _wait_for_innodb_block(self, waiter, tables):
        deadline = monotonic() + 8
        while monotonic() < deadline:
            with connection.cursor() as cursor:
                cursor.execute(
                    """SELECT locks.lock_table, locks.lock_type
                       FROM information_schema.INNODB_LOCK_WAITS waits
                       JOIN information_schema.INNODB_TRX requesting
                         ON requesting.trx_id = waits.requesting_trx_id
                       JOIN information_schema.INNODB_TRX blocking
                         ON blocking.trx_id = waits.blocking_trx_id
                       JOIN information_schema.INNODB_LOCKS locks
                         ON locks.lock_id = waits.requested_lock_id
                       WHERE requesting.trx_mysql_thread_id = %s AND blocking.trx_mysql_thread_id = %s""",
                    [waiter, self.main_id],
                )
                for table, lock_type in cursor.fetchall():
                    if lock_type == "RECORD" and table.rsplit(".", 1)[-1].strip("`") in tables:
                        return
            sleep(0.15)
        self.fail(f"Expected InnoDB record lock wait on {tables} from connection {waiter}.")

    def _assert_writer_first(self, writer):
        conn_ids = Queue()
        with ThreadPoolExecutor(max_workers=1) as pool:
            with transaction.atomic():
                writer()
                issued = pool.submit(self._on_second_connection, conn_ids, self._issue)
                self.assertNotEqual(self.main_id, conn_ids.get(timeout=5))
                with self.assertRaisesMessage(ValidationError, "Reload and retry issuance"):
                    issued.result(timeout=5)
                self.assertFalse(AnswerSheetIssue.objects.exists())
                self.assertFalse(AuditLog.objects.filter(action="AC_SHEET_ISSUED").exists())
        with self.assertRaises(Enrollment.DoesNotExist):
            self._issue()

    def _assert_issuance_first(self, writer, tables):
        conn_ids = Queue()
        with ThreadPoolExecutor(max_workers=1) as pool:
            with transaction.atomic():
                issue = self._issue()
                competing = pool.submit(self._on_second_connection, conn_ids, writer)
                second_id = conn_ids.get(timeout=5)
                self.assertNotEqual(self.main_id, second_id)
                self._wait_for_innodb_block(second_id, tables)
            competing.result(timeout=15)
        self.assertEqual(AnswerSheetIssue.objects.get().pk, issue.pk)
        with self.assertRaises(Enrollment.DoesNotExist):
            self._issue()

    def test_deactivation_before_issuance(self):
        self._assert_writer_first(self._deactivate)

    def test_issuance_before_deactivation(self):
        self._assert_issuance_first(self._deactivate, {"students"})
        self.assertFalse(Student.objects.get(pk=self.enrollment.student_id).is_active)

    def test_move_before_issuance(self):
        self._assert_writer_first(self._move)

    def test_issuance_before_move(self):
        self._assert_issuance_first(self._move, {"enrollments", "students"})
        self.assertFalse(Enrollment.objects.get(pk=self.enrollment.pk).is_active)
        self.assertTrue(Enrollment.objects.filter(course_offering=self.destination,
                                                  student_id=self.enrollment.student_id, is_active=True).exists())
