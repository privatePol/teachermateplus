"""Focused ScanDesk local-recognition transport and performance fixtures."""
import hashlib
import hmac
import json
import os
import secrets
import statistics
import uuid
from time import perf_counter

from django.core.exceptions import ValidationError
from django.db import IntegrityError, connection, transaction
from django.test import Client, override_settings
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from django.utils import timezone
from datetime import UTC, datetime, timedelta

from apps.academics.models import FacultyAssignment
from apps.academics.services import AcademicGovernanceService
from apps.core.services.settings import SystemSettingService
from apps.departmental_exams import stage4_test_support
from apps.departmental_exams.stage4_test_support import Stage4TestCase
from apps.departmental_exams import tests_personalized_answer_sheets as fixtures
from apps.rbac.models import Permission, UserPermission

from . import services
from .models import ScanCapture, ScanDevice, ScanPage, ScanReceipt, ScanResult
from .scan_views import _digest


def signed_capture(page, batch, device, acquired):
    timestamp = int(acquired.timestamp() * 1000)
    message = "\n".join((
        "tmp-scandesk-capture-v1", str(device.pk), str(batch), page["page"], str(page["slot"]),
        page["prior"] or "-", page["image_sha256"], str(page["bytes"]), str(timestamp),
    )).encode("ascii")
    tag = hmac.new(bytes.fromhex(device.credential_digest), message, "sha256").hexdigest()
    return {**page, "capture": {"v": 1, "device": str(device.pk), "time": timestamp, "proof": tag}}


@override_settings(ALLOWED_HOSTS=["testserver"])
class ScanResultTests(Stage4TestCase):
    _student = fixtures.PersonalizedAnswerSheetTests._student

    @classmethod
    def setUpTestData(cls):
        super().setUpTestData()

    def setUp(self):
        super().setUp()
        self.parent = self.make_course()
        self.offering = self.parent.offering_snapshots.get().offering
        AcademicGovernanceService.set_active_scope(tenant_id=self.tenant.pk, academic_year=self.year, term=self.term)
        self.faculty = self.make_user("result-faculty", self.department,
                                      ("faculty_portal.access", services.FACULTY_PERMISSION))
        FacultyAssignment.objects.create(tenant=self.tenant, campus=self.campus, offering=self.offering,
                                         faculty_user=self.faculty, response_status="ACCEPTED")
        SystemSettingService.set("FEATURE_ASSESSMENT_CHECKING_ENABLED", True, tenant_id=self.tenant.pk, value_type="BOOL")
        self.assessment = services.register(self.faculty, self.offering.pk, portal="FACULTY",
                                            title="Synthetic results", question_count=75, answers="A" * 75)
        secret = secrets.token_urlsafe(32)
        self.device = ScanDevice.objects.create(
            assessment=self.assessment, operator=self.faculty, portal="FACULTY", label="Test client",
            credential_digest=_digest(secret), account_stamp=_digest(self.faculty.get_session_auth_hash()),
            expires_at=timezone.now() + timedelta(hours=1), activated_at=timezone.now(),
        )
        self.bearer = f"Bearer {self.device.id}.{secret}"
        self.batch = uuid.uuid4()
        self.client = Client(enforce_csrf_checks=True)

    def make_page(self, number=1, issue=None, prior=None):
        if issue is None:
            enrollment = self._student(f"RESULT-{number}")
            issue = services.issue_sheet(self.faculty, self.assessment.sittings.get(number=1).pk,
                                         enrollment.pk, portal="FACULTY")
        return issue, {
            "id": str(uuid.uuid4()), "page": str(uuid.uuid4()), "slot": number, "prior": prior,
            "qr": services.qr_token(issue), "image_sha256": "0" * 64, "bytes": 4510, "worker": "1.4.2",
            "layout": services.LAYOUT_VERSION, "count": 75, "marks": "As" * 75,
        }

    def send(self, rows, *, digest=None, secure=True, bearer=None, batch=None, **headers):
        raw = json.dumps(rows, separators=(",", ":")).encode("utf-8")
        return self.client.post(reverse("scandesk_api:results", args=[batch or self.batch]),
                                data=raw, content_type="application/json", secure=secure,
                                HTTP_AUTHORIZATION=self.bearer if bearer is None else bearer,
                                HTTP_X_SCAN_RESULT_SHA256=digest or hashlib.sha256(raw).hexdigest(), **headers)

    def enable_capture_proof(self, at):
        self.device.activation_origin = "https://testserver"
        self.device.activated_at = at
        self.device.save(update_fields=["activation_origin", "activated_at"])

    def test_capture_proof_and_idempotency_preserve_physical_history(self):
        acquired = timezone.now() - timedelta(minutes=3)
        self.enable_capture_proof(acquired - timedelta(minutes=1))
        issue, original = self.make_page()
        page = signed_capture(original, self.batch, self.device, acquired)
        first = self.send([page])
        self.assertEqual(first.status_code, 200, first.content)
        self.assertEqual(first.json(), self.send([page]).json())
        capture = ScanCapture.objects.get()
        self.assertEqual(capture.device.operator_id, self.faculty.pk)
        self.assertEqual(capture.device.assessment_id, self.assessment.pk)
        self.assertEqual(capture.captured_at, datetime.fromtimestamp(page["capture"]["time"] / 1000, UTC))
        self.assertLess(capture.captured_at, ScanResult.objects.get().created_at)

        rerun = dict(page, id=str(uuid.uuid4()), worker="1.4.3")
        self.assertEqual(self.send([rerun]).status_code, 200)
        self.assertEqual(self.send([dict(original, id=str(uuid.uuid4()))]).status_code, 200)
        self.assertEqual(ScanCapture.objects.count(), 1)
        changed = signed_capture(rerun, self.batch, self.device, acquired + timedelta(seconds=1))
        self.assertEqual(self.send([dict(changed, id=str(uuid.uuid4()))]).json()["error"], "capture_provenance_conflict")
        for mutate in (
            lambda: ScanCapture.objects.filter(pk=capture.pk).update(captured_at=timezone.now()),
            lambda: ScanCapture.objects.filter(pk=capture.pk).delete(),
        ):
            with self.assertRaises(ValidationError):
                mutate()
        with self.assertRaises(IntegrityError), transaction.atomic():
            ScanCapture(page_id=capture.pk, device=self.device, captured_at=timezone.now()).save()
        capture.refresh_from_db()
        self.assertEqual(capture.captured_at, datetime.fromtimestamp(page["capture"]["time"] / 1000, UTC))

        _, replacement = self.make_page(issue=issue, prior=original["page"])
        replacement = signed_capture(replacement, self.batch, self.device, acquired + timedelta(minutes=1))
        saved = self.send([replacement])
        self.assertEqual(saved.status_code, 200, saved.content)
        self.assertEqual(ScanCapture.objects.count(), 2)
        self.assertGreater(ScanCapture.objects.get(pk=replacement["page"]).captured_at, capture.captured_at)

    def test_capture_claim_scope_and_tampering_are_atomic(self):
        now = timezone.now()
        self.enable_capture_proof(now - timedelta(minutes=2))
        _, page = self.make_page()
        _, next_page = self.make_page(number=2)
        first = signed_capture(page, self.batch, self.device, now - timedelta(minutes=1))
        next_valid = signed_capture(next_page, self.batch, self.device, now - timedelta(minutes=1))
        impostor = ScanDevice.objects.create(
            assessment=self.assessment, operator=self.make_user("different-capture-operator", self.department, ()),
            portal="FACULTY", label="Other operator", activation_origin="https://testserver",
            activated_at=now - timedelta(hours=1), expires_at=now + timedelta(hours=1),
            credential_digest=_digest("a" * 43), account_stamp="",
        )
        for invalid, error in (
            (dict(first, image_sha256="f" * 64), "invalid_capture_proof"),
            (dict(first, capture={**first["capture"], "operator": self.faculty.pk}), "invalid_recognition_payload"),
            (signed_capture(page, uuid.uuid4(), self.device, now), "invalid_capture_proof"),
            (signed_capture(page, self.batch, impostor, now), "capture_authorization_mismatch"),
        ):
            with self.subTest(error=error):
                rejected = self.send([next_valid, invalid])
                self.assertEqual(rejected.status_code, 422, rejected.content)
                self.assertEqual(rejected.json()["error"], error)
                self.assertFalse(ScanPage.objects.exists())
                self.assertFalse(ScanResult.objects.exists())
                self.assertFalse(ScanCapture.objects.exists())
        ahead = signed_capture(page, self.batch, self.device, now + timedelta(days=2))
        behind = signed_capture(next_page, self.batch, self.device, now - timedelta(days=2))
        accepted = self.send([ahead, behind])
        self.assertEqual(accepted.status_code, 200, accepted.content)
        self.assertEqual(ScanCapture.objects.count(), 2)
        self.assertGreater(ScanCapture.objects.get(pk=page["page"]).captured_at, ScanResult.objects.get(pk=page["id"]).created_at)

    def test_offline_and_backdated_proofs_require_current_scoped_sync_and_capture_review(self):
        from .review import review_results

        now = timezone.now()
        source = self.device
        self.enable_capture_proof(now - timedelta(hours=2))
        replacement_secret = secrets.token_urlsafe(32)
        renewed = ScanDevice.objects.create(
            assessment=self.assessment, operator=self.faculty, portal="FACULTY", label="Replacement",
            activated_at=now - timedelta(minutes=4), expires_at=now + timedelta(hours=12),
            activation_origin=source.activation_origin, credential_digest=_digest(replacement_secret),
            account_stamp=source.account_stamp,
        )
        bearer = f"Bearer {renewed.pk}.{replacement_secret}"
        _, page = self.make_page()
        offline = signed_capture(page, self.batch, source, now - timedelta(minutes=20))
        source.revoked_at = now
        source.save(update_fields=["revoked_at"])
        _, page_after_revocation = self.make_page(number=2)
        after_revocation = signed_capture(page_after_revocation, self.batch, source, now - timedelta(minutes=20))
        expiry_secret = secrets.token_urlsafe(32)
        expired = ScanDevice.objects.create(
            assessment=self.assessment, operator=self.faculty, portal="FACULTY", label="Expired device",
            activated_at=now - timedelta(hours=2), expires_at=now - timedelta(minutes=10),
            activation_origin=source.activation_origin, credential_digest=_digest(expiry_secret),
            account_stamp=source.account_stamp,
        )
        _, page_after_expiry = self.make_page(number=3)
        after_expiry = signed_capture(page_after_expiry, self.batch, expired, now - timedelta(minutes=20))
        self.assertEqual(self.send([after_revocation]).status_code, 401)
        self.assertEqual(self.send([after_expiry], bearer=f"Bearer {expired.pk}.{expiry_secret}").status_code, 401)

        rows = [offline, after_revocation, after_expiry]
        first = self.send(rows, bearer=bearer)
        self.assertEqual(first.status_code, 200, first.content)
        self.assertEqual(first.json(), self.send(rows, bearer=bearer).json())
        self.assertEqual(set(ScanResult.objects.values_list("device_id", flat=True)), {renewed.pk})
        self.assertEqual(ScanCapture.objects.count(), 3)
        self.assertEqual(ScanCapture.objects.get(pk=page_after_revocation["page"]).device_id, source.pk)
        self.assertEqual(ScanCapture.objects.get(pk=page_after_expiry["page"]).device_id, expired.pk)
        self.assertEqual(set(review_results(self.assessment).values_list("capture_recovery_confirmed", flat=True)), {None})

        other = services.register(self.faculty, self.offering.pk, portal="FACULTY",
                                  title="Other assessment", question_count=75, answers="A" * 75)
        wrong = ScanDevice.objects.create(
            assessment=other, operator=self.faculty, portal="FACULTY", label="Other assessment",
            activated_at=now, expires_at=now + timedelta(hours=12), activation_origin=source.activation_origin,
            credential_digest=_digest(replacement_secret), account_stamp=source.account_stamp,
        )
        wrong_batch = uuid.uuid4()
        other_issue = services.issue_sheet(self.faculty, other.sittings.get().pk,
                                           self._student("WRONG-CAPTURE").pk, portal="FACULTY")
        _, foreign_page = self.make_page(number=4, issue=other_issue)
        mismatched = signed_capture(foreign_page, wrong_batch, source, now - timedelta(minutes=20))
        denied = self.send([mismatched], bearer=f"Bearer {wrong.pk}.{replacement_secret}", batch=wrong_batch)
        self.assertEqual(denied.status_code, 422, denied.content)
        self.assertEqual(denied.json()["error"], "capture_authorization_mismatch")
        self.assertEqual(ScanCapture.objects.count(), 3)

    def test_legacy_capture_missing_and_no_retrospective_provenance(self):
        now = timezone.now()
        self.enable_capture_proof(now - timedelta(hours=1))
        _, legacy = self.make_page()
        self.assertEqual(self.send([legacy]).status_code, 200)
        rerun = dict(legacy, id=str(uuid.uuid4()), worker="1.4.3")
        attempt = signed_capture(rerun, self.batch, self.device, now - timedelta(minutes=1))
        self.assertEqual(self.send([attempt]).json()["error"], "capture_provenance_conflict")
        self.assertEqual(self.send([rerun]).status_code, 200)
        self.assertFalse(ScanCapture.objects.exists())

    @override_settings(SCANDESK_REQUIRE_DEDICATED_INTAKE=True)
    def test_dedicated_result_gate_blocks_regular_socket_and_spoofed_header(self):
        from config.scandesk_gateway import INTAKE_MARKER

        issue, page = self.make_page()
        for headers in ({}, {"HTTP_TMP_SCANDESK_INTAKE": "true"}, {INTAKE_MARKER: "true"}):
            rejected = self.send([page], **headers)
            self.assertEqual(rejected.status_code, 503)
            self.assertEqual(rejected.headers["Retry-After"], "10")
        self.assertFalse(ScanResult.objects.exists())
        self.assertEqual(self.send([page], bearer="invalid", **{INTAKE_MARKER: True}).status_code, 401)
        self.assertFalse(ScanResult.objects.exists())
        first = self.send([page], **{INTAKE_MARKER: True})
        self.assertEqual(first.status_code, 200)
        replay = self.send([page], **{INTAKE_MARKER: True})
        self.assertEqual(first.json(), replay.json())
        self.assertEqual(ScanResult.objects.get().issue_id, issue.pk)
        self.assertEqual(ScanResult.objects.count(), 1)

    def test_immutable_receipt_and_copy_detection(self):
        issue, page = self.make_page()
        first = self.send([page])
        self.assertEqual(first.status_code, 200, first.content)
        self.assertEqual(first.json(), self.send([page]).json())
        row = ScanResult.objects.get()
        self.assertEqual(row.issue_id, issue.pk)
        self.assertEqual(row.payload, page)
        self.assertFalse(row.review_required)
        self.assertFalse(ScanReceipt.objects.exists())
        row.payload = {}
        with self.assertRaises(ValidationError):
            row.save()
        with self.assertRaises(ValidationError):
            ScanResult.objects.update(payload={})
        self.assertEqual(ScanResult.objects.get().payload, page)
        bad = dict(page, marks="Bs" * 75)
        self.assertEqual(self.send([bad]).status_code, 409)
        duplicate = self.make_page(2, issue=issue)[1]
        self.assertTrue(self.send([duplicate]).json()["results"][0]["review"])

    def test_mixed_worker_versions_preserve_payloads_and_retry_identity(self):
        _, legacy = self.make_page()
        _, candidate = self.make_page(2)
        candidate["worker"] = "1.4.3"
        pages = [legacy, candidate]

        first = self.send(pages)
        self.assertEqual(first.status_code, 200, first.content)
        reordered_keys = [dict(reversed(list(page.items()))) for page in pages]
        retry = self.send(reordered_keys)
        self.assertEqual(retry.status_code, 200, retry.content)
        self.assertEqual(first.json()["results"], retry.json()["results"])

        for page, other_version in ((legacy, "1.4.3"), (candidate, "1.4.2")):
            with self.subTest(worker=page["worker"]):
                changed = self.send([dict(page, worker=other_version)])
                self.assertEqual(changed.status_code, 409)
                self.assertEqual(changed.json()["error"], "identifier_conflict")
                saved = ScanResult.objects.get(pk=page["id"])
                canonical = json.dumps(page, sort_keys=True, separators=(",", ":")).encode("ascii")
                self.assertEqual(saved.payload, page)
                self.assertEqual(saved.payload_sha256, hashlib.sha256(canonical).hexdigest())
        self.assertEqual(ScanResult.objects.count(), 2)

    def test_unsupported_and_malformed_worker_versions_reject_the_entire_batch(self):
        from .models import ScanPage

        _, invalid = self.make_page()
        _, valid = self.make_page(2)
        for worker in ("1.4.1", "1.4.4", "v1.4.3", "1.4.3 ", None, 143, ["1.4.3"], {"version": "1.4.3"}):
            with self.subTest(worker=worker):
                response = self.send([valid, dict(invalid, worker=worker)])
                self.assertEqual(response.status_code, 422)
                self.assertEqual(response.json()["error"], "invalid_recognition_payload")
                self.assertFalse(ScanResult.objects.exists())
                self.assertFalse(ScanPage.objects.exists())

    def test_worker_upgrade_rerun_appends_versioned_observations(self):
        from .models import ScanPage

        _, original = self.make_page()
        self.assertEqual(self.send([original]).status_code, 200)
        rerun = dict(original, id=str(uuid.uuid4()), worker="1.4.3", marks="Bs" * 75)
        received = self.send([rerun])
        self.assertEqual(received.status_code, 200, received.content)
        self.assertTrue(received.json()["results"][0]["review"])
        self.assertEqual(received.json(), self.send([rerun]).json())

        original_row = ScanResult.objects.get(pk=original["id"])
        rerun_row = ScanResult.objects.get(pk=rerun["id"])
        self.assertEqual(rerun_row.rerun_of_id, original_row.pk)
        self.assertEqual(rerun_row.page_id, original_row.page_id)
        self.assertEqual(rerun_row.issue_id, original_row.issue_id)
        self.assertEqual(original_row.payload, original)
        self.assertEqual(rerun_row.payload, rerun)
        self.assertEqual(ScanPage.objects.count(), 1)
        self.assertEqual(ScanResult.objects.count(), 2)

    def test_replacement_and_optional_evidence_match(self):
        from .tests_scandesk import png
        from django.test import override_settings
        import tempfile

        issue, first = self.make_page()
        self.assertEqual(self.send([first]).status_code, 200)
        next_page = self.make_page(issue=issue, prior=first["page"])[1]
        image = png()
        next_page.update(image_sha256=hashlib.sha256(image).hexdigest(), bytes=len(image))
        self.assertEqual(self.send([next_page]).status_code, 200)
        self.assertEqual(ScanResult.objects.get(pk=next_page["id"]).replaces.page_id.hex, uuid.UUID(first["page"]).hex)
        self.assertEqual(self.send([self.make_page(issue=issue, prior=first["page"])[1]]).status_code, 409)
        with tempfile.TemporaryDirectory() as root, override_settings(ASSESSMENT_SCAN_PRIVATE_ROOT=root):
            route = reverse("scandesk_api:upload", args=[self.batch, next_page["page"]])
            headers = dict(HTTP_AUTHORIZATION=self.bearer, HTTP_X_SCAN_SEQUENCE="1",
                           HTTP_X_SCAN_REPLACES=first["page"], HTTP_X_SCAN_SHA256=next_page["image_sha256"])
            photo = self.client.post(route, data=image, content_type="image/png", secure=True, **headers)
            self.assertEqual(photo.status_code, 201, photo.content)
            retry = self.client.post(route, data=image, content_type="image/png", secure=True, **headers)
            self.assertEqual(retry.status_code, 200, retry.content)
            self.assertEqual(photo.json(), retry.json())
        self.assertEqual(ScanReceipt.objects.count(), 1)

    def upload_photo(self, page, image, **headers):
        metadata = dict(HTTP_AUTHORIZATION=self.bearer, HTTP_X_SCAN_SEQUENCE=str(page["slot"]),
                        HTTP_X_SCAN_SHA256=page["image_sha256"])
        if page["prior"]:
            metadata["HTTP_X_SCAN_REPLACES"] = page["prior"]
        return self.client.post(reverse("scandesk_api:upload", args=[self.batch, page["page"]]),
                                data=image, content_type="image/png", secure=True, **(metadata | headers))

    def test_cross_path_identity_and_late_optional_evidence(self):
        import tempfile
        from .models import ScanPage
        from .tests_scandesk import png

        image = png()
        def with_image(page):
            return dict(page, image_sha256=hashlib.sha256(image).hexdigest(), bytes=len(image))

        issue, root = self.make_page()
        root = with_image(root)
        acquired = timezone.now() - timedelta(minutes=1)
        self.enable_capture_proof(acquired - timedelta(minutes=1))
        root = signed_capture(root, self.batch, self.device, acquired)
        conflict = with_image(self.make_page(issue=issue)[1])
        with tempfile.TemporaryDirectory() as storage, override_settings(ASSESSMENT_SCAN_PRIVATE_ROOT=storage):
            first = self.upload_photo(root, image)
            self.assertEqual(first.status_code, 201, first.content)
            self.assertEqual(self.send([conflict]).status_code, 409)
            self.assertFalse(ScanCapture.objects.exists())
            self.assertEqual(self.send([root]).status_code, 200)
            self.assertEqual(ScanCapture.objects.get().device_id, self.device.pk)
            successor = with_image(self.make_page(issue=issue, prior=root["page"])[1])
            self.assertEqual(self.send([successor]).status_code, 200)
            self.assertEqual(self.upload_photo(conflict, image).status_code, 409)
            leaf = with_image(self.make_page(issue=issue, prior=successor["page"])[1])
            self.assertEqual(self.upload_photo(leaf, image).status_code, 201)
            self.assertEqual(self.send([leaf]).status_code, 200)
            # Upload the intermediate photo later; the original leaf receipt is retained.
            self.assertEqual(self.upload_photo(successor, image).status_code, 201)
            self.assertEqual(self.upload_photo(leaf, image).status_code, 200)
            self.assertEqual(self.upload_photo(root, image).json(), first.json())
            self.assertEqual(self.send([dict(leaf, prior=root["page"])]).status_code, 409)
        self.assertEqual(ScanPage.objects.count(), 3)
        self.assertEqual(str(ScanPage.objects.get(pk=leaf["page"]).replaces_id), successor["page"])
        self.assertIsNone(ScanReceipt.objects.get(pk=leaf["page"]).replaces_id)

    def test_result_first_conflicting_image_and_recognition_rerun(self):
        import tempfile
        from .models import ScanPage
        from .tests_scandesk import png

        issue, root = self.make_page()
        image = png()
        root.update(image_sha256=hashlib.sha256(image).hexdigest(), bytes=len(image))
        original = self.send([root])
        self.assertEqual(original.status_code, 200, original.content)
        with tempfile.TemporaryDirectory() as storage, override_settings(ASSESSMENT_SCAN_PRIVATE_ROOT=storage):
            self.assertEqual(self.upload_photo(dict(root, page=str(uuid.uuid4())), image).status_code, 409)
            self.assertEqual(self.upload_photo(root, image).status_code, 201)
        rerun = dict(root, id=str(uuid.uuid4()), marks="Bs" * 75)
        response = self.send([rerun])
        self.assertEqual(response.status_code, 200, response.content)
        self.assertTrue(response.json()["results"][0]["review"])
        self.assertEqual(response.json(), self.send([rerun]).json())
        self.assertEqual(original.json(), self.send([root]).json())
        self.assertEqual(str(ScanResult.objects.get(pk=rerun["id"]).rerun_of_id), root["id"])
        self.assertEqual(ScanPage.objects.count(), 1)
        foreign, _ = self.make_page(2)
        self.assertEqual(self.send([dict(rerun, id=str(uuid.uuid4()), qr=services.qr_token(foreign))]).status_code, 409)
        self.assertEqual(self.send([dict(rerun, id=str(uuid.uuid4()), image_sha256="1" * 64)]).status_code, 409)
        replacement = self.make_page(issue=issue, prior=root["page"])[1]
        self.assertEqual(self.send([replacement]).status_code, 200)
        self.assertEqual(str(ScanResult.objects.get(pk=replacement["id"]).replaces_id), root["id"])

    def _image_chain(self, issue, image, length=5):
        chain = []
        for _ in range(length):
            prior = chain[-1]["page"] if chain else None
            _, page = self.make_page(issue=issue, prior=prior)
            page.update(image_sha256=hashlib.sha256(image).hexdigest(), bytes=len(image))
            self.assertEqual(self.upload_photo(page, image).status_code, 201)
            chain.append(page)
        return chain

    def test_complete_chain_rejects_incompatible_bindings_in_both_orders(self):
        import tempfile
        from .models import ScanPage
        from .tests_scandesk import png

        issue, _ = self.make_page()
        other, _ = self.make_page(2)
        image = png()
        with tempfile.TemporaryDirectory() as storage, override_settings(ASSESSMENT_SCAN_PRIVATE_ROOT=storage):
            for first, second in ((0, 4), (4, 0)):
                with self.subTest(first=first, second=second):
                    self.batch = uuid.uuid4()
                    chain = self._image_chain(issue, image)
                    accepted = self.send([chain[first]])
                    self.assertEqual(accepted.status_code, 200, accepted.content)
                    conflicting = dict(chain[second], qr=services.qr_token(other))
                    rejected = self.send([conflicting])
                    self.assertEqual(rejected.status_code, 409, rejected.content)
                    self.assertEqual(rejected.json()["error"], "replacement_sheet_mismatch")
                    self.assertEqual(ScanResult.objects.filter(batch_id=self.batch).count(), 1)
                    self.assertEqual(ScanPage.objects.filter(batch_id=self.batch).count(), 5)
                    self.assertEqual(ScanReceipt.objects.filter(batch_id=self.batch).count(), 5)
                    self.assertEqual(self.send([chain[first]]).json(), accepted.json())
                    valid = self.send([chain[second]])
                    self.assertEqual(valid.status_code, 200, valid.content)
                    self.assertTrue(valid.json()["results"][0]["review"])
                    # A third binding in the middle must agree with both distant endpoints.
                    self.assertEqual(self.send([dict(chain[2], qr=services.qr_token(other))]).status_code, 409)
                    self.assertEqual(self.send([chain[2]]).status_code, 200)
                    self.assertEqual(ScanResult.objects.filter(batch_id=self.batch).count(), 3)

    def test_complete_chain_rejects_mixed_chunk_atomically_and_other_sitting(self):
        import tempfile
        from .models import ScanPage
        from .tests_scandesk import png

        issue, _ = self.make_page()
        sitting = services.add_special_sitting(self.faculty, self.assessment.pk, portal="FACULTY", label="Makeup")
        other = services.issue_sheet(self.faculty, sitting.pk, issue.enrollment_id, portal="FACULTY")
        image = png()
        with tempfile.TemporaryDirectory() as storage, override_settings(ASSESSMENT_SCAN_PRIVATE_ROOT=storage):
            chain = self._image_chain(issue, image)
            leaf = self.make_page(issue=issue, prior=chain[-1]["page"])[1]
            unrelated = self.make_page(2)[1]
            conflict = dict(chain[0], qr=services.qr_token(other))
            # The new leaf and independent root must not be persisted if any binding conflicts.
            response = self.send([leaf, unrelated, conflict])
            self.assertEqual(response.status_code, 409, response.content)
            self.assertFalse(ScanResult.objects.filter(batch_id=self.batch).exists())
            self.assertEqual(ScanPage.objects.filter(batch_id=self.batch).count(), 5)
            accepted = self.send([leaf, unrelated, chain[0]])
            self.assertEqual(accepted.status_code, 200, accepted.content)
            self.assertTrue(accepted.json()["results"][2]["review"])
            self.assertEqual(ScanPage.objects.filter(batch_id=self.batch).count(), 7)

    def test_result_only_endpoints_with_intervening_selective_images(self):
        import tempfile
        from .models import ScanPage
        from .tests_scandesk import png

        issue, root = self.make_page()
        other, _ = self.make_page(2)
        first = self.send([root])
        self.assertEqual(first.status_code, 200, first.content)
        image = png()
        prior = root["page"]
        with tempfile.TemporaryDirectory() as storage, override_settings(ASSESSMENT_SCAN_PRIVATE_ROOT=storage):
            for _ in range(3):
                _, middle = self.make_page(issue=issue, prior=prior)
                middle.update(image_sha256=hashlib.sha256(image).hexdigest(), bytes=len(image))
                self.assertEqual(self.upload_photo(middle, image).status_code, 201)
                prior = middle["page"]
            leaf = self.make_page(issue=issue, prior=prior)[1]
            rejected = self.send([dict(leaf, qr=services.qr_token(other))])
            self.assertEqual(rejected.status_code, 409, rejected.content)
            self.assertFalse(ScanPage.objects.filter(pk=leaf["page"]).exists())
            accepted = self.send([leaf])
            self.assertEqual(accepted.status_code, 200, accepted.content)
            self.assertEqual(self.send([leaf]).json(), accepted.json())
            self.assertEqual(self.send([root]).json(), first.json())
            self.assertFalse(ScanReceipt.objects.filter(pk__in=[root["page"], leaf["page"]]).exists())
        self.assertEqual(ScanPage.objects.count(), 5)
        self.assertEqual(ScanReceipt.objects.count(), 3)
        self.assertEqual(ScanResult.objects.count(), 2)

    def test_complete_chain_preserves_authorized_reissues_and_reruns(self):
        import tempfile
        from .tests_scandesk import png

        issue, _ = self.make_page()
        image = png()
        with tempfile.TemporaryDirectory() as storage, override_settings(ASSESSMENT_SCAN_PRIVATE_ROOT=storage):
            chain = self._image_chain(issue, image)
            # Bind a middle physical page while the original issuance is active.
            first = self.send([chain[2]])
            self.assertEqual(first.status_code, 200, first.content)
            self.assertEqual(self.send([chain[2]]).json(), first.json())
            latest = issue
            for _ in range(2):
                latest = services.issue_sheet(self.faculty, issue.sitting_id, issue.enrollment_id,
                    portal="FACULTY", replace_id=latest.pk, reason="Synthetic authorized reprint")
            newest = dict(chain[4], qr=services.qr_token(latest))
            accepted = self.send([newest])
            self.assertEqual(accepted.status_code, 200, accepted.content)
            self.assertTrue(accepted.json()["results"][0]["review"])
            # The newest issuance cannot move backwards across an older recorded binding.
            self.assertEqual(self.send([dict(chain[0], qr=services.qr_token(latest))]).status_code, 409)
            wrong_rerun = dict(chain[2], id=str(uuid.uuid4()), qr=services.qr_token(latest))
            self.assertEqual(self.send([wrong_rerun]).status_code, 409)
            valid_rerun = dict(newest, id=str(uuid.uuid4()), marks="Bs" * 75)
            rerun = self.send([valid_rerun])
            self.assertEqual(rerun.status_code, 200, rerun.content)
            self.assertEqual(rerun.json(), self.send([valid_rerun]).json())
            self.assertEqual(str(ScanResult.objects.get(pk=valid_rerun["id"]).rerun_of_id), newest["id"])
            self.assertEqual(ScanResult.objects.filter(batch_id=self.batch).count(), 3)

    def test_receipt_and_batch_immutable_write_paths(self):
        import tempfile
        from django.db import IntegrityError, transaction
        from .models import ScanBatch, ScanPage
        from .tests_scandesk import png

        _, page = self.make_page()
        image = png()
        page.update(image_sha256=hashlib.sha256(image).hexdigest(), bytes=len(image))
        with tempfile.TemporaryDirectory() as storage, override_settings(ASSESSMENT_SCAN_PRIVATE_ROOT=storage):
            self.assertEqual(self.upload_photo(page, image).status_code, 201)
        for model, field, value in ((ScanBatch, "operator_id", self.admin.pk),
                                    (ScanReceipt, "sha256", "f" * 64), (ScanPage, "sha256", "f" * 64)):
            row = model.objects.get()
            before = model.objects.values().get()
            setattr(row, field, value)
            with self.assertRaises(ValidationError):
                row.save()
            with self.assertRaises(ValidationError):
                model.objects.filter(pk=row.pk).update(**{field: value})
            with self.assertRaises(ValidationError):
                model.objects.bulk_update([row], [field])
            with self.assertRaises(ValidationError):
                model.objects.bulk_create([row], update_conflicts=True, update_fields=[field], unique_fields=["pk"])
            with self.assertRaises(ValidationError):
                model.objects.bulk_create([row], ignore_conflicts=True)
            with self.assertRaises(ValidationError):
                row.delete()
            with self.assertRaises(ValidationError):
                model._base_manager.filter(pk=row.pk).delete()
            clone = model(**before)
            if model is ScanReceipt:
                clone.stored_at = None
            with self.assertRaises(IntegrityError), transaction.atomic():
                clone.save()
            self.assertEqual(model.objects.values().get(), before)
        receipt = ScanReceipt.objects.get()
        with self.assertRaises(ValidationError):
            receipt._finalize_storage()
        with self.assertRaises(ValidationError):
            receipt.save(update_fields=["stored_at"])

    def test_qr_shape_eligibility_and_body_integrity(self):
        issue, page = self.make_page()
        for bad in (dict(page, qr="AC1." + "0" * 43), dict(page, count=74, marks="As" * 74),
                    dict(page, marks="M1" * 75), dict(page, score=100), dict(page, layout="other")):
            self.assertEqual(self.send([bad]).status_code, 422)
        self.assertEqual(self.send([page], digest="0" * 64).status_code, 422)
        self.assertEqual(self.send([page], secure=False).status_code, 403)
        self.assertEqual(self.send([page], bearer="invalid").status_code, 401)
        services.void_sheet(self.faculty, issue.pk, portal="FACULTY", reason="Synthetic revocation")
        self.assertEqual(self.send([page]).status_code, 422)
        self.assertFalse(ScanResult.objects.exists())

    def test_feature_deny_and_device_revocation(self):
        _, page = self.make_page()
        SystemSettingService.set("FEATURE_ASSESSMENT_CHECKING_ENABLED", False, tenant_id=self.tenant.pk, value_type="BOOL")
        self.assertEqual(self.send([page]).status_code, 403)
        SystemSettingService.set("FEATURE_ASSESSMENT_CHECKING_ENABLED", True, tenant_id=self.tenant.pk, value_type="BOOL")
        denied = UserPermission.objects.create(user=self.faculty, permission=Permission.objects.get(code=services.FACULTY_PERMISSION),
                                               tenant=self.tenant, campus=self.campus, grant_type="DENY")
        self.assertEqual(self.send([page]).status_code, 403)
        denied.delete()
        self.device.revoked_at = timezone.now()
        self.device.save(update_fields=["revoked_at"])
        self.assertEqual(self.send([page]).status_code, 401)
        self.assertFalse(ScanResult.objects.exists())

    def test_foreign_assessment_and_ineligible_enrollment_fail_closed(self):
        from apps.students.models import Student
        from .models import AnswerSheetIssue

        issue, page = self.make_page()
        other = services.register(self.faculty, self.offering.pk, portal="FACULTY",
                                  title="Other assessment", question_count=75, answers="B" * 75)
        # An otherwise valid token for an accessible sibling assessment cannot
        # be submitted using the wrong assessment-bound device grant.
        foreign = services.issue_sheet(self.faculty, other.sittings.get().pk, issue.enrollment_id, portal="FACULTY")
        self.assertEqual(self.send([dict(page, qr=services.qr_token(foreign))]).status_code, 422)
        Student.objects.filter(pk=issue.student_id).update(is_active=False)
        self.assertEqual(self.send([page]).status_code, 422)
        self.assertFalse(ScanResult.objects.exists())
        self.assertEqual(AnswerSheetIssue.objects.filter(pk=issue.pk).count(), 1)
    def test_ten_page_query_budget_and_fifty_page_wire_size(self):
        ten = [self.make_page(number)[1] for number in range(1, 11)]
        encoded = len(json.dumps(ten, separators=(",", ":")).encode("utf-8"))
        with CaptureQueriesContext(connection) as queries:
            result = self.send(ten)
        self.assertEqual(result.status_code, 200, result.content)
        print(f"Gate 5C-B: {len(queries)} SQL queries per fresh ten-page request; 50-page wire projection {encoded * 5} bytes", flush=True)
        self.assertLessEqual(len(queries), 40)
        self.assertLessEqual(encoded * 5, 256 * 1024)
        n = int(os.getenv("TMP_SCANDESK_BENCH_ITERATIONS", "0"))
        if n:
            elapsed = []
            for _ in range(n):
                batch = uuid.uuid4()
                fresh = [dict(item, id=str(uuid.uuid4()), page=str(uuid.uuid4())) for item in ten]
                start = perf_counter()
                self.assertEqual(self.send(fresh, batch=batch).status_code, 200)
                elapsed.append((perf_counter() - start) * 1000)
            print(f"Gate 5C-B: isolated fresh intake n={n}, median={statistics.median(elapsed):.1f} ms, "
                  f"p95={sorted(elapsed)[(95*n+99)//100-1]:.1f} ms", flush=True)

    def test_provenance_ten_page_query_budget(self):
        acquired = timezone.now() - timedelta(minutes=1)
        self.enable_capture_proof(acquired - timedelta(minutes=1))
        pages = [signed_capture(self.make_page(number)[1], self.batch, self.device, acquired)
                 for number in range(1, 11)]
        wire = len(json.dumps(pages, separators=(",", ":")).encode("utf-8"))
        with CaptureQueriesContext(connection) as queries:
            response = self.send(pages)
        self.assertEqual(response.status_code, 200, response.content)
        self.assertEqual(ScanCapture.objects.count(), 10)
        self.assertLessEqual(len(queries), 40)
        self.assertLessEqual(wire * 5, 256 * 1024)
        print(f"Capture provenance: {len(queries)} SQL statements per ten pages, {wire*5} projected bytes per fifty pages.")

    def test_ten_page_complete_chain_query_budget(self):
        from .models import ScanPage

        ten = [self.make_page(number)[1] for number in range(1, 11)]

        def prepare():
            self.batch = uuid.uuid4()
            roots = [dict(item, id=str(uuid.uuid4()), page=str(uuid.uuid4())) for item in ten]
            first = self.send(roots)
            self.assertEqual(first.status_code, 200, first.content)
            previous = roots
            for _ in range(2):
                layer = [dict(item, page=str(uuid.uuid4()), prior=item["page"]) for item in previous]
                ScanPage.objects.bulk_create([
                    ScanPage(id=item["page"], batch_id=self.batch, sequence=item["slot"],
                             replaces_id=item["prior"], sha256=item["image_sha256"], byte_count=item["bytes"])
                    for item in layer
                ])
                # Pending reservations represent selectively received images awaiting finalization.
                ScanReceipt.objects.bulk_create([
                    ScanReceipt(page_id=item["page"], batch_id=self.batch, device=self.device,
                                sequence=item["slot"], sha256=item["image_sha256"], byte_count=item["bytes"])
                    for item in layer
                ])
                previous = layer
            return [dict(item, id=str(uuid.uuid4()), page=str(uuid.uuid4()), prior=parent["page"])
                    for item, parent in zip(ten, previous)]

        late = prepare()
        with CaptureQueriesContext(connection) as queries:
            response = self.send(late)
        self.assertEqual(response.status_code, 200, response.content)
        self.assertLessEqual(len(queries), 40)
        print(f"Gate 5C-B.4.3: {len(queries)} SQL queries per ten-page complete-chain request", flush=True)
        n = int(os.getenv("TMP_SCANDESK_BENCH_ITERATIONS", "0"))
        if n:
            elapsed = []
            for _ in range(n):
                late = prepare()
                start = perf_counter()
                self.assertEqual(self.send(late).status_code, 200)
                elapsed.append((perf_counter() - start) * 1000)
            p95 = sorted(elapsed)[(95*n+99)//100-1]
            print(f"Gate 5C-B.4.3: ten-page complete-chain n={n}, median={statistics.median(elapsed):.1f} ms, "
                  f"p95={p95:.1f} ms", flush=True)
            self.assertLessEqual(p95, 500)


class ScanResultMigrationTests(stage4_test_support.Stage4TransactionTestCase):
    _student = fixtures.PersonalizedAnswerSheetTests._student

    def test_reversal_preserves_populated_results_before_destructive_operations(self):
        from django.db.migrations.exceptions import IrreversibleError
        from django.db.migrations.executor import MigrationExecutor
        from .models import ScanBatch

        previous = [("assessment_checking", "0003_scandesk_upload")]
        current = [("assessment_checking", "0004_scandesk_results")]
        table = ScanResult._meta.db_table
        try:
            MigrationExecutor(connection).migrate(previous)
            self.assertNotIn(table, connection.introspection.table_names())
            MigrationExecutor(connection).migrate(current)
            self.assertIn(table, connection.introspection.table_names())
            Permission.objects.get_or_create(code=services.ADMIN_PERMISSION,
                                             defaults={"module": "assessment_checking", "action": "delegate"})
            actor = self.make_user("migration-op", self.department, ("admin_portal.access", services.ADMIN_PERMISSION))
            SystemSettingService.set("FEATURE_ASSESSMENT_CHECKING_ENABLED", True, tenant_id=self.tenant.pk, value_type="BOOL")
            self.parent = self.make_course()
            self.offering = self.parent.offering_snapshots.get().offering
            AcademicGovernanceService.set_active_scope(tenant_id=self.tenant.pk, academic_year=self.year, term=self.term)
            historical_apps = MigrationExecutor(connection).loader.project_state(current).apps
            assessment = historical_apps.get_model("assessment_checking", "CheckingAssessment").objects.create(
                offering_id=self.offering.pk, scope_snapshot=services.scope_snapshot(self.offering),
                title="Migration probe", kind="STANDALONE", question_count=1, registered_by_id=actor.pk)
            enrollment = self._student("MIGRATION-1")
            sitting = historical_apps.get_model("assessment_checking", "AssessmentSitting").objects.create(
                assessment=assessment, kind="REGULAR", number=1, label="Regular", created_by_id=actor.pk)
            key = historical_apps.get_model("assessment_checking", "AnswerKeyVersion").objects.create(
                assessment=assessment, version=1, answers=["A"], created_by_id=actor.pk)
            issue = historical_apps.get_model("assessment_checking", "AnswerSheetIssue").objects.create(
                sitting=sitting, enrollment_id=enrollment.pk, student_id=enrollment.student_id, answer_key=key,
                attempt=1, layout_version=services.LAYOUT_VERSION, issued_by_id=actor.pk)
            historical_device = historical_apps.get_model("assessment_checking", "ScanDevice")
            device = historical_device.objects.create(assessment_id=assessment.pk, operator_id=actor.pk, portal="ADMIN",
                                               label="Probe", credential_digest="0"*64, account_stamp="0"*64,
                                               expires_at=timezone.now() + timedelta(hours=1))
            batch = ScanBatch.objects.create(id=uuid.uuid4(), assessment_id=assessment.pk, operator=actor)
            historical_result = historical_apps.get_model("assessment_checking", "ScanResult")
            payload = {"marks": "As", "prior": None, "image_sha256": "0" * 64, "bytes": 4510}
            result = historical_result.objects.create(id=uuid.uuid4(), page_id=uuid.uuid4(), batch_id=batch.pk, device_id=device.pk,
                                               sequence=1, issue_id=issue.pk, payload=payload,
                                               payload_sha256="1"*64, review_required=False)
            with CaptureQueriesContext(connection) as captured:
                with self.assertRaisesMessage(IrreversibleError, "ScanDesk results exist"):
                    MigrationExecutor(connection).migrate(previous)
            self.assertFalse(any(query["sql"].lstrip().upper().startswith(("ALTER ", "DROP "))
                                 for query in captured.captured_queries))
            self.assertEqual(historical_result.objects.get(pk=result.pk).payload, payload)
            latest = [("assessment_checking", "0005_scan_page_identity")]
            historical_receipt = MigrationExecutor(connection).loader.project_state(current).apps.get_model(
                "assessment_checking", "ScanReceipt")
            conflicting = historical_receipt.objects.create(page_id=uuid.uuid4(), batch_id=batch.pk,
                device_id=device.pk, sequence=1, sha256="0" * 64, byte_count=4510)
            with CaptureQueriesContext(connection) as captured:
                with self.assertRaisesMessage(RuntimeError, "Conflicting historical roots"):
                    MigrationExecutor(connection).migrate(latest)
            self.assertFalse(any(query["sql"].lstrip().upper().startswith(("ALTER ", "DROP ", "CREATE TABLE"))
                                 for query in captured.captured_queries))
            conflicting.delete()  # disposable historical fixture only
            child_result = historical_result.objects.create(id=uuid.uuid4(), page_id=uuid.uuid4(),
                batch_id=batch.pk, device_id=device.pk, sequence=1, issue_id=issue.pk, replaces_id=result.pk,
                payload=dict(payload, prior=str(result.page_id)), payload_sha256="2" * 64, review_required=True)
            historical_receipt.objects.create(page_id=child_result.page_id, batch_id=batch.pk,
                device_id=device.pk, sequence=1, sha256="0" * 64, byte_count=4510)
            MigrationExecutor(connection).migrate(latest)
            from .models import ScanPage
            identity = ScanPage.objects.get(pk=result.page_id)
            self.assertEqual((identity.batch_id, identity.sequence, identity.sha256, identity.byte_count),
                             (batch.pk, 1, "0" * 64, 4510))
            self.assertEqual(ScanPage.objects.get(pk=child_result.page_id).replaces_id, result.page_id)
            self.assertIsNone(ScanReceipt.objects.get(pk=child_result.page_id).replaces_id)
            with CaptureQueriesContext(connection) as captured:
                with self.assertRaisesMessage(IrreversibleError, "ScanDesk page history exists"):
                    MigrationExecutor(connection).migrate(current)
            self.assertFalse(any(query["sql"].lstrip().upper().startswith(("ALTER ", "DROP "))
                                 for query in captured.captured_queries))
            self.assertEqual(ScanResult.objects.get(pk=result.pk).payload, payload)
        finally:
            MigrationExecutor(connection).migrate([("assessment_checking", "0012_evidence_disposition")])