import json
import os
from datetime import timedelta
from io import BytesIO
from pathlib import Path
import subprocess
import uuid

from django.core.exceptions import PermissionDenied
from django.test import override_settings
from django.urls import reverse
from django.utils import timezone
from pypdf import PdfReader

from apps.academics.services import AcademicGovernanceService
from apps.core.services.settings import SystemSettingService
from apps.departmental_exams.stage4_test_support import Stage4TestCase

from . import posting, review, services
from .models import AnswerSheetIssue, CheckingAssessment, ScanCapture, ScanDevice
from .tests_posting import PostingFixture


@override_settings(ALLOWED_HOSTS=["testserver"])
class GuidedFacultyTests(PostingFixture, Stage4TestCase):
    approve_fixture_capture = False

    def setUp(self):
        super().setUp()
        AcademicGovernanceService.set_active_scope(
            tenant_id=self.tenant.pk, academic_year=self.offering.academic_year, term=self.offering.term,
        )

    def artifact(self, name, response):
        folder = os.environ.get("TMP_GATE5HR_ARTIFACTS")
        if folder:
            Path(folder, name).write_bytes(response.content)

    def test_guided_activity_issue_and_reprint(self):
        index_url = reverse("assessment_checking_faculty:index")
        index = self.client.get(index_url, secure=True)
        self.assertContains(index, "TMP ScanDesk")
        self.assertContains(index, self.offering.section.code)
        self.artifact("01-select.html", index)
        url = reverse("assessment_checking_faculty:activity", args=[self.offering.pk, self.activity.pk])
        self.assertContains(self.client.get(url, secure=True), "Enter 4 answers")
        invalid = self.client.post(url, {"answers": "ABX"}, secure=True)
        self.assertContains(invalid, "Enter exactly one")
        self.assertFalse(CheckingAssessment.objects.filter(grade_activity=self.activity).exists())
        opened = self.client.post(url, {"answers": "ABCD"}, secure=True)
        self.assertEqual(opened.status_code, 302)
        assessment = CheckingAssessment.objects.get(grade_activity=self.activity)
        detail = self.client.get(opened.url, secure=True)
        self.assertContains(detail, "Open ScanDesk")
        self.assertNotContains(detail, "Generate Pairing Code")
        self.artifact("02-scan.html", detail)
        self.assertRedirects(self.client.get(url, secure=True), opened.url)
        self.assertEqual(self.client.post(url, {}, secure=True).url, opened.url)
        self.assertEqual(list(posting.activities(assessment)), [self.activity])
        self.assertNotIn(self.activity, posting.activities(self.assessment))

        print_url = reverse("assessment_checking_faculty:activity_paper", args=[assessment.pk])
        issued = self.client.post(print_url, secure=True)
        self.assertEqual(issued.status_code, 302, issued.content[:140])
        labels = AnswerSheetIssue.objects.filter(sitting__assessment=assessment)
        original = labels.get()
        pdf = self.client.get(issued.url, secure=True)
        self.assertEqual(pdf.status_code, 200)
        self.assertEqual(pdf["Content-Type"], "application/pdf")
        document = PdfReader(BytesIO(pdf.content))
        page = document.pages[0]
        text = page.extract_text()
        self.assertEqual((float(page.mediabox.width), float(page.mediabox.height)), (612, 792))
        self.assertEqual(document.viewer_preferences.print_scaling, "/None")
        self.assertIn(assessment.title.upper(), text)
        self.assertIn(f"{self.offering.campus.name.upper()}", text)
        self.assertIn(f"GRADING PERIOD: {self.period.name.upper()}", text)
        self.assertIn(f"ACADEMIC YEAR: {self.offering.academic_year.name}", text)
        self.assertIn(self.enrollment.student.student_no, text)
        self.artifact("formative-letter.pdf", pdf)
        again = self.client.post(print_url, secure=True)
        self.assertEqual(self.client.get(again.url, secure=True).status_code, 200)
        self.assertEqual(labels.get().pk, original.pk)
        replacement = services.issue_sheet(self.faculty, original.sitting_id, original.enrollment_id,
                                           portal="FACULTY", replace_id=original.pk, reason="Established test reissue")
        self.assertNotEqual(replacement.public_id, original.public_id)
        self.assertEqual(self.client.get(issued.url, secure=True).status_code, 403)
        SystemSettingService.set("FEATURE_ASSESSMENT_CHECKING_ENABLED", False, tenant_id=self.tenant.pk, value_type="BOOL")
        self.assertEqual(self.client.get(index_url, secure=True).status_code, 403)
        self.assertEqual(labels.count(), 2)

    def test_bound_activity_drift_rejects_guided_issue_and_advanced_issue_and_replace(self):
        from apps.grading.models import GradeActivity
        from .faculty_workflow import formative_context, paper_ticket

        assessment = formative_context(self.faculty, self.offering, self.activity.pk, "ABCD")
        detail = reverse("assessment_checking_faculty:detail", args=[assessment.pk])
        paper = reverse("assessment_checking_faculty:activity_paper", args=[assessment.pk])
        sitting = assessment.sittings.get()
        issue_data = {"action": "issue", "sitting": sitting.pk, "enrollment": self.enrollment.pk}
        valid = self.client.post(detail, issue_data, secure=True)
        self.assertEqual(valid["Content-Type"], "application/pdf")
        first = sitting.issues.get()
        replace = dict(issue_data, action="replace", issue=first.pk, text="Damaged original")
        valid = self.client.post(detail, replace, secure=True)
        self.assertEqual(valid["Content-Type"], "application/pdf")
        first.refresh_from_db()
        original = first.replacement
        self.assertEqual(original.answer_key_id, first.answer_key_id)
        self.assertEqual(first.status, AnswerSheetIssue.Status.SUPERSEDED)
        new_enrollment = self._student("STAMP-002")
        issue_data["enrollment"] = new_enrollment.pk
        replace["issue"] = original.pk
        ticket = paper_ticket(self.faculty, assessment, [original])
        for field, changed, restored in (
            ("total_score", 5, 4),
            ("is_active", False, True),
        ):
            with self.subTest(field=field):
                GradeActivity.objects.filter(pk=self.activity.pk).update(**{field: changed})
                self.assertEqual(self.client.post(paper, secure=True).status_code, 403)
                self.assertEqual(self.client.get(paper, {"issued": ticket}, secure=True).status_code, 403)
                for form in (issue_data, replace):
                    response = self.client.post(detail, form, secure=True)
                    self.assertEqual(response.status_code, 403)
                    self.assertNotEqual(response["Content-Type"], "application/pdf")
                original.refresh_from_db()
                self.assertEqual(original.status, AnswerSheetIssue.Status.ACTIVE)
                self.assertEqual(sitting.issues.count(), 2)
                GradeActivity.objects.filter(pk=self.activity.pk).update(**{field: restored})
        self.period.is_active = False
        self.period.save(update_fields=["is_active"])
        self.assertEqual(self.client.post(detail, replace, secure=True).status_code, 403)

    def test_inactive_term_blocks_new_issuance_and_replacement_and_allows_void(self):
        from apps.academics.models import Term
        from .faculty_workflow import formative_context, issue_regular

        assessment = formative_context(self.faculty, self.offering, self.activity.pk, "ABCD")
        original = issue_regular(self.faculty, assessment, [self.enrollment.pk])[0]
        other = self._student("STAMP-003")
        term = Term.objects.create(tenant=self.tenant, academic_year=self.offering.academic_year,
                                   code="NEXT", name="Next term")
        AcademicGovernanceService.set_active_scope(
            tenant_id=self.tenant.pk, academic_year=self.offering.academic_year, term=term,
        )
        paper = reverse("assessment_checking_faculty:activity_paper", args=[assessment.pk])
        detail = reverse("assessment_checking_faculty:detail", args=[assessment.pk])
        with self.assertRaises(PermissionDenied):
            issue_regular(self.faculty, assessment, [other.pk])
        self.assertEqual(self.client.post(paper, secure=True).status_code, 403)
        self.assertEqual(self.client.post(detail, {
            "action": "issue", "sitting": original.sitting_id, "enrollment": other.pk,
        }, secure=True).status_code, 403)
        self.assertEqual(self.client.post(detail, {
            "action": "replace", "sitting": original.sitting_id, "enrollment": self.enrollment.pk,
            "issue": original.pk, "text": "Damaged",
        }, secure=True).status_code, 403)
        self.assertContains(self.client.get(detail, {"advanced": 1}, secure=True), "Answer-sheet history")
        self.assertEqual(self.client.post(detail, {
            "action": "void", "issue": original.pk, "text": "Retired after the term ended",
        }, secure=True).status_code, 302)
        original.refresh_from_db()
        self.assertEqual(original.status, AnswerSheetIssue.Status.VOID)
        self.assertEqual(original.sitting.issues.count(), 1)

    def test_actual_csharp_proof_django_intake_with_port(self):
        dll = os.environ.get("TMP_GATE5HR_CAPTURE_DLL")
        if not dll:
            self.skipTest("Point TMP_GATE5HR_CAPTURE_DLL to the desktop validation build.")
        self.device.activation_origin = "https://testserver:8443"
        self.device.save(update_fields=["activation_origin"])
        row = self.page()
        millis = int((timezone.now() - timedelta(seconds=5)).timestamp()*1000)
        completed = subprocess.run([
            "dotnet", dll, "--capture-proof-fixture",
        ], text=True, check=True, capture_output=True, timeout=15, input=json.dumps({
            "device": str(self.device.pk), "batch": str(self.batch), "page": row["page"], "slot": row["slot"],
            "prior": row["prior"], "sha256": row["image_sha256"], "bytes": row["bytes"], "time": millis,
        }))
        row["capture"] = json.loads(completed.stdout)
        alternate = uuid.uuid4()
        self.assertEqual(self.send([row], batch=alternate, HTTP_HOST="testserver").json()["error"],
                         "capture_authorization_mismatch")
        # PostingFixture already created a different root in this batch, so use
        # a new batch and have the real C# producer bind that exact identity.
        fixture = {"device":str(self.device.pk),"batch":str(alternate),"page":row["page"],"slot":row["slot"],
                   "prior":row["prior"],"sha256":row["image_sha256"],"bytes":row["bytes"],"time":millis}
        row["capture"] = json.loads(subprocess.check_output(
            ["dotnet",dll,"--capture-proof-fixture"],input=json.dumps(fixture),text=True,timeout=15,
        ))
        response = self.send([row], batch=alternate, HTTP_HOST="testserver:8443")
        self.assertEqual(response.status_code, 200, response.content)
        self.assertEqual(ScanCapture.objects.get(page_id=row["page"]).device_id, self.device.pk)

    def test_rollover_removes_previous_activity_from_normal_selection(self):
        from apps.academics.models import Term
        index_url = reverse("assessment_checking_faculty:index")
        filtered = self.client.get(index_url, {
            "offering": self.offering.pk, "kind": "activity", "period": self.period.name,
        }, secure=True)
        self.assertEqual(filtered.context["selected_period"], self.period.name)
        term = Term.objects.create(tenant=self.tenant, academic_year=self.offering.academic_year,
                                   code="SUMMER", name="Summer", term_type="SUMMER")
        AcademicGovernanceService.set_active_scope(
            tenant_id=self.tenant.pk, academic_year=self.offering.academic_year, term=term,
        )
        index = self.client.get(index_url, secure=True)
        self.assertContains(index, "No eligible classes")
        self.assertEqual((index.context["kind"], index.context["selected_period"]), ("", ""))
        url = reverse("assessment_checking_faculty:activity", args=[self.offering.pk, self.activity.pk])
        self.assertEqual(self.client.post(url, {"answers": "ABCD"}, secure=True).status_code, 403)

    def test_filter_preferences_isolate_user_campus_and_tenant(self):
        from apps.academics.models import AcademicYear, Term
        from apps.rbac.models import Permission, UserPermission
        from apps.tenants.models import Campus

        foreign_campus = Campus.objects.create(tenant=self.other_tenant, name="Other tenant", code="OTHER")
        year = AcademicYear.objects.create(tenant=self.other_tenant, code="AY", name="AY",
                                           start_date=self.year.start_date, end_date=self.year.end_date)
        term = Term.objects.create(tenant=self.other_tenant, academic_year=year, code="T1", name="Term 1")
        AcademicGovernanceService.set_active_scope(tenant_id=self.other_tenant.pk, academic_year=year, term=term)
        SystemSettingService.set("FEATURE_ASSESSMENT_CHECKING_ENABLED", True,
                                 tenant_id=self.other_tenant.pk, value_type="BOOL")
        permission = Permission.objects.get(code=services.FACULTY_PERMISSION)
        for campus in (self.campus, self.other_campus, foreign_campus):
            UserPermission.objects.create(user=self.admin, permission=permission,
                                          tenant=campus.tenant, campus=campus, grant_type="ALLOW")
        self.client.force_login(self.admin)
        index = reverse("assessment_checking_faculty:index")

        def visit(campus, **filters):
            response = self.client.get(index, dict(scope_tenant_id=campus.tenant_id, scope_campus_id=campus.pk,
                                                  **filters), secure=True)
            self.assertEqual(response.status_code, 200)
            self.assertEqual(response.context["current_campus"], campus)
            return response.context["kind"]

        self.assertEqual(visit(self.campus, kind="exam"), "exam")
        self.assertEqual(visit(self.other_campus), "")
        self.assertEqual(visit(self.other_campus, kind="activity"), "activity")
        self.assertEqual(visit(foreign_campus), "")
        self.assertEqual(visit(self.campus), "exam")
        self.client.force_login(self.faculty)
        self.assertEqual(visit(self.campus), "")

    def test_workspace_and_posting_views_preserve_undertaking(self):
        from .faculty_workflow import formative_context, issue_regular
        from .scan_views import _digest
        assessment = formative_context(self.faculty, self.offering, self.activity.pk, "ABCD")
        issue = issue_regular(self.faculty, assessment, [self.enrollment.pk])[0]
        device = ScanDevice.objects.create(
            assessment=assessment, operator=self.faculty, portal="FACULTY", label="Guided test",
            credential_digest=_digest("s"*43), account_stamp=self.device.account_stamp,
            expires_at=timezone.now()+timedelta(hours=1), activated_at=timezone.now(),
        )
        result = self.capture(self.page(issue=issue), batch=uuid.uuid4(), bearer=f"Bearer {device.pk}."+"s"*43)
        review.save_review(self.faculty, "FACULTY", assessment.pk, result.pk, 0, "ABCD",
                           "Verified against the fixture", confirm_capture=True)
        workspace = reverse("assessment_checking_faculty:review_workspace", args=[assessment.pk])
        response = self.client.get(workspace, secure=True)
        self.assertContains(response, "Verified 1")
        self.artifact("03-review.html", response)
        path = reverse("assessment_checking_faculty:post_scores", args=[assessment.pk])
        target = self.client.get(path, {"activity": self.activity.pk}, secure=True)
        response = self.client.post(path, {"activity": self.activity.pk,
            "snapshot": target.context["snapshot"], "selected": [str(result.pk)]}, secure=True)
        self.assertContains(response, posting.UNDERTAKING)
        self.artifact("04-confirm-post.html", response)
        posted = self.client.post(path, {"confirmation": response.context["confirmation"], "verified":"yes"}, secure=True)
        self.assertEqual(posted.status_code, 302)
        self.assertEqual(posting.PostingReceipt.objects.get(result=result).confirmed_score, 4)
        self.artifact("05-posted.html", self.client.get(posted.url, secure=True))
