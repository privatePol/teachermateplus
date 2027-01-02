from concurrent.futures import ThreadPoolExecutor
from threading import Barrier, Event

import hashlib
import io
import re
import secrets
import tempfile
import uuid
from datetime import timedelta
from pathlib import Path
from unittest.mock import patch

from django.conf import settings
from django.db import OperationalError, close_old_connections, connection, connections
from django.db.migrations.exceptions import IrreversibleError
from django.db.migrations.executor import MigrationExecutor
from django.test import Client, TransactionTestCase, override_settings, skipUnlessDBFeature
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from django.utils import timezone
from PIL import Image

from apps.academics.models import FacultyAssignment
from apps.academics.services import AcademicGovernanceService
from apps.core.services.settings import SystemSettingService
from apps.departmental_exams.stage4_test_support import Stage4TestCase
from apps.rbac.models import Permission, UserPermission

from . import services
from .models import CheckingAssessment, ScanBatch, ScanDevice, ScanReceipt
from .scan_storage import persist, validate_png


def png(mode="L", size=(2550, 3300), dpi=(300, 300), fill=240):
    stream = io.BytesIO()
    Image.new(mode, size, fill).save(stream, format="PNG", dpi=dpi)
    return stream.getvalue()


@override_settings(ALLOWED_HOSTS=["testserver"])
class ScanDeskTests(Stage4TestCase):
    def setUp(self):
        super().setUp()
        parent = self.make_course()
        self.offering = parent.offering_snapshots.get().offering
        self.faculty = self.make_user("scan-faculty", self.department,
                                      ("faculty_portal.access", services.FACULTY_PERMISSION))
        self.assignment = FacultyAssignment.objects.create(
            tenant=self.tenant, campus=self.campus, offering=self.offering,
            faculty_user=self.faculty, response_status="ACCEPTED",
        )
        self.enable()
        self.assessment = services.register(self.faculty, self.offering.id, portal="FACULTY",
                                            title="Synthetic scan test", question_count=1, answers="B")
        self.device_url = reverse("assessment_checking_faculty:devices", args=[self.assessment.pk])
        self.activate_url = reverse("scandesk_api:activate")
        self.status_url = reverse("scandesk_api:status")
        self.browser = Client(enforce_csrf_checks=True)
        self.browser.force_login(self.faculty)
        self.api = Client(enforce_csrf_checks=True)
        self.storage = self.enterContext(tempfile.TemporaryDirectory(prefix="tmp-scandesk-tests-"))
        self.enterContext(override_settings(ASSESSMENT_SCAN_PRIVATE_ROOT=self.storage))
        self.batch, self.page, self.image = uuid.uuid4(), uuid.uuid4(), png()

    def enable(self, value=True):
        SystemSettingService.set("FEATURE_ASSESSMENT_CHECKING_ENABLED", value, tenant_id=self.tenant.pk, value_type="BOOL")

    def browser_post(self, data):
        self.browser.get(self.device_url, secure=True)
        token = self.browser.cookies["csrftoken"].value
        return self.browser.post(self.device_url, data, secure=True, HTTP_X_CSRFTOKEN=token,
                                 HTTP_ORIGIN="https://testserver")

    def pair(self):
        response = self.browser_post({"action": "register", "label": "Synthetic workstation"})
        self.assertEqual(response.status_code, 200)
        self.assertIn("no-store", response.headers["Cache-Control"])
        return re.search(rb'value="([0-9a-f-]{36}\.[A-Za-z0-9_-]{43})"', response.content)[1].decode()

    def activate(self, code=None):
        code = code or self.pair()
        secret = secrets.token_urlsafe(32)
        result = self.api.post(self.activate_url, secure=True, HTTP_AUTHORIZATION=f"Bearer {code}",
                               HTTP_X_SCAN_DEVICE_SECRET=secret)
        self.assertEqual(result.status_code, 200, result.content)
        self.assertEqual(result.json()["operator"], self.faculty.pk)
        return code.split(".")[0] + "." + secret

    def upload(self, token, *, batch=None, page=None, image=None, digest=None, secure=True, sequence=1, **headers):
        image = self.image if image is None else image
        return self.api.post(reverse("scandesk_api:upload", args=[batch or self.batch, page or self.page]),
                             data=image, content_type="image/png", secure=secure,
                             HTTP_AUTHORIZATION=f"Bearer {token}",
                             HTTP_X_SCAN_SEQUENCE=str(sequence),
                             HTTP_X_SCAN_SHA256=digest or hashlib.sha256(image).hexdigest(), **headers)

    def test_browser_requires_https_session_scope_and_csrf(self):
        self.assertEqual(self.browser.get(self.device_url).status_code, 403)
        self.assertEqual(self.browser.post(self.device_url, {"action": "register"}, secure=True).status_code, 403)
        self.assertEqual(self.api.get(self.device_url, secure=True).status_code, 302)
        self.assertEqual(self.api.get(self.status_url, secure=True).status_code, 401)
        stranger = self.make_user("scan-stranger", self.department,
                                  ("faculty_portal.access", services.FACULTY_PERMISSION))
        self.browser.force_login(stranger)
        self.assertEqual(self.browser.get(self.device_url, secure=True).status_code, 403)
        self.assertFalse(ScanDevice.objects.exists())

    def test_pairing_is_one_use_and_requires_device_credential(self):
        code = self.pair()
        self.assertEqual(self.upload(code).status_code, 401)
        token = self.activate(code)
        self.assertEqual(self.api.post(self.activate_url, secure=True, HTTP_AUTHORIZATION=f"Bearer {code}",
                                       HTTP_X_SCAN_DEVICE_SECRET=secrets.token_urlsafe(32)).status_code, 401)
        status = self.api.get(self.status_url, secure=True, HTTP_AUTHORIZATION=f"Bearer {token}")
        self.assertEqual(status.json()["assessment"], self.assessment.pk)
        self.assertEqual(status.json()["tenant"], self.tenant.pk)
        self.assertEqual(status.json()["campus"], self.campus.pk)
        self.assertEqual(self.upload(token, secure=False).status_code, 403)
        self.assertFalse(ScanReceipt.objects.exists())

    def launch_approval(self):
        from django.core import signing
        from .scan_launch import INTENT_SALT

        verifier = secrets.token_urlsafe(32)
        challenge = hashlib.sha256(verifier.encode("ascii")).hexdigest()
        state = secrets.token_urlsafe(32)
        self.browser.get(self.device_url, secure=True)
        intent = signing.dumps(["https://testserver", self.faculty.pk, self.assessment.pk,
                                self.tenant.pk, self.campus.pk], salt=INTENT_SALT)
        url = reverse("assessment_checking_faculty:scan_launch", args=[self.assessment.pk])
        data = dict(port="51123", state=state, challenge=challenge, intent=intent)
        consent = self.browser.get(url, data, secure=True)
        self.assertEqual(consent.status_code, 200)
        self.assertEqual(consent.headers["X-Frame-Options"], "DENY")
        return url, data, consent.context["approval"], verifier

    def approve_launch(self, url, approval):
        return self.browser.post(url, {"approval": approval}, secure=True,
                                 HTTP_X_CSRFTOKEN=self.browser.cookies["csrftoken"].value,
                                 HTTP_ORIGIN="https://testserver")

    def test_assessment_launch_claim_is_workstation_origin_and_replay_bound(self):
        from urllib.parse import urlsplit

        url, data, approval, verifier = self.launch_approval()
        self.assertFalse(ScanDevice.objects.exists())
        self.assertEqual(self.browser.post(url, {"approval": approval}, secure=True).status_code, 403)
        response = self.approve_launch(url, approval)
        self.assertEqual(response.status_code, 200)
        callback = urlsplit(response.context["callback"])
        self.assertEqual((callback.scheme, callback.netloc, callback.path, callback.query, callback.fragment),
                         ("http", "127.0.0.1:51123", "/scandesk/callback", "", ""))
        self.assertEqual(response.context["state"], data["state"])
        code = response.context["grant"]
        self.assertNotIn("Location", response.headers)
        self.assertNotIn(code, str(response.headers))
        self.assertNotIn(code, response.context["callback"])
        self.assertContains(response, 'action="http://127.0.0.1:51123/scandesk/callback" method="post"')
        self.assertContains(response, f'name="grant" value="{code}"')
        self.assertNotContains(response, verifier)
        self.assertIn("no-store", response.headers["Cache-Control"])
        self.assertIn("frame-ancestors 'none'", response.headers["Content-Security-Policy"])
        self.assertEqual(self.approve_launch(url, approval).status_code, 403)
        self.assertEqual(ScanDevice.objects.count(), 1)
        secret = secrets.token_urlsafe(32)
        headers = dict(HTTP_AUTHORIZATION=f"Bearer {code}", HTTP_X_SCAN_DEVICE_SECRET=secret)
        self.assertEqual(self.api.post(self.activate_url, secure=True, **headers).status_code, 401)
        headers["HTTP_X_SCAN_LAUNCH_VERIFIER"] = secrets.token_urlsafe(32)
        self.assertEqual(self.api.post(self.activate_url, secure=True, **headers).status_code, 401)
        headers["HTTP_X_SCAN_LAUNCH_VERIFIER"] = verifier
        with override_settings(ALLOWED_HOSTS=["testserver", "other.test"]):
            self.assertEqual(self.api.post(self.activate_url, secure=True, HTTP_HOST="other.test",
                                           **headers).status_code, 401)
        self.assertEqual(self.api.get(self.status_url, secure=True,
                                      HTTP_AUTHORIZATION=f"Bearer {code}").status_code, 401)
        claim = self.api.post(self.activate_url, secure=True, **headers)
        self.assertEqual(claim.status_code, 200)
        self.assertEqual(claim.json()["assessment"], self.assessment.pk)
        self.assertEqual(claim.json()["operator"], self.faculty.pk)
        self.assertEqual(self.api.post(self.activate_url, secure=True, **headers).status_code, 401)
        token = code.split(".")[0] + "." + secret
        self.assertEqual(self.api.get(self.status_url, secure=True,
                                      HTTP_AUTHORIZATION=f"Bearer {token}").status_code, 200)

    def test_launch_scope_callback_expiry_and_revocation(self):
        from datetime import timedelta
        from unittest.mock import patch

        url, data, approval, verifier = self.launch_approval()
        self.assertEqual(self.browser.get(url, {**data, "port": "80"}, secure=True).status_code, 403)
        self.assertEqual(self.browser.get(url, {**data, "intent": data["intent"] + "x"}, secure=True).status_code, 403)
        wrong = url.replace(f"/{self.assessment.pk}/", "/2147483647/")
        self.assertEqual(self.browser.get(wrong, data, secure=True).status_code, 404)
        stranger = self.make_user("launch-stranger", self.department,
                                  ("faculty_portal.access", services.FACULTY_PERMISSION))
        self.browser.force_login(stranger)
        self.assertEqual(self.approve_launch(url, approval).status_code, 403)
        self.browser.force_login(self.faculty)
        with patch("django.core.signing.time.time", return_value=timezone.now().timestamp() + 121):
            self.assertEqual(self.approve_launch(url, approval).status_code, 403)
        response = self.approve_launch(url, approval)
        self.assertEqual(response.status_code, 200)
        code = response.context["grant"]
        headers = dict(HTTP_AUTHORIZATION=f"Bearer {code}", HTTP_X_SCAN_LAUNCH_VERIFIER=verifier,
                       HTTP_X_SCAN_DEVICE_SECRET=secrets.token_urlsafe(32))
        self.enable(False)
        self.assertEqual(self.api.post(self.activate_url, secure=True, **headers).status_code, 403)
        self.enable()
        ScanDevice.objects.update(expires_at=timezone.now() - timedelta(seconds=1))
        self.assertEqual(self.api.post(self.activate_url, secure=True, **headers).status_code, 401)

    def modern_ticket(self, browser=None):
        from urllib.parse import parse_qs, urlsplit
        browser = browser or self.browser
        connect = reverse("assessment_checking_faculty:scan_connect", args=[self.assessment.pk])
        page = browser.get(connect, secure=True)
        self.assertEqual(page.status_code, 200)
        self.assertContains(page, "Approve connection")
        ticket = page.context["ticket"]
        launch = parse_qs(urlsplit(page.context["launch"]).query)
        self.assertEqual(launch["intent"], [ticket])
        self.assertEqual(launch["tenant"], [str(self.tenant.pk)])
        poll = page.context["poll_url"]
        verifier = secrets.token_urlsafe(32)
        ready = dict(ticket=ticket, port="51123", state=secrets.token_urlsafe(32),
                     challenge=hashlib.sha256(verifier.encode("ascii")).hexdigest())
        return connect, poll, ready, verifier

    def csrf_post(self, browser, url, data):
        return browser.post(url, data, secure=True, HTTP_ORIGIN="https://testserver",
                            HTTP_X_CSRFTOKEN=browser.cookies["csrftoken"].value)

    def modern_grant(self):
        connect, poll, ready, verifier = self.modern_ticket()
        announce = reverse("scandesk_api:launch_announce")
        self.assertFalse(self.csrf_post(self.browser, poll, {"ticket": ready["ticket"]}).json()["ready"])
        with override_settings(ALLOWED_HOSTS=["testserver", "other.test"]):
            self.assertEqual(self.api.post(announce, ready, secure=True, HTTP_HOST="other.test").status_code, 403)
        self.assertEqual(self.api.post(announce, ready, secure=True).status_code, 200)
        self.assertEqual(self.api.post(announce, {**ready, "port": "51124"}, secure=True).status_code, 403)
        self.assertTrue(self.csrf_post(self.browser, poll, {"ticket": ready["ticket"]}).json()["ready"])
        other_browser = Client(enforce_csrf_checks=True)
        other_browser.force_login(self.faculty)
        other_browser.get(connect, secure=True)
        self.assertEqual(self.csrf_post(other_browser, poll, {"ticket": ready["ticket"]}).status_code, 403)
        self.assertEqual(self.csrf_post(other_browser, connect, {"ticket": ready["ticket"]}).status_code, 403)
        response = self.csrf_post(self.browser, connect, {"ticket": ready["ticket"]})
        self.assertEqual(response.status_code, 200)
        grant = response.context["grant"]
        self.assertNotIn(grant, str(response.headers))
        self.assertEqual(response.context["callback"], "http://127.0.0.1:51123/scandesk/callback")
        self.assertFalse(self.csrf_post(self.browser, poll, {"ticket": ready["ticket"]}).json()["ready"])
        self.assertEqual(self.csrf_post(self.browser, connect, {"ticket": ready["ticket"]}).status_code, 403)
        self.assertEqual(self.api.post(announce, ready, secure=True).status_code, 403)
        return grant, verifier

    def test_same_browser_rendezvous_and_proven_replacement(self):
        old = self.activate()
        other_workstation = self.activate()
        grant, verifier = self.modern_grant()
        second_grant, second_verifier = self.modern_grant()
        headers = dict(HTTP_AUTHORIZATION=f"Bearer {grant}", HTTP_X_SCAN_LAUNCH_VERIFIER=verifier,
                       HTTP_X_SCAN_DEVICE_SECRET=secrets.token_urlsafe(32))
        old_id, old_secret = old.split(".")
        wrong_proof = old_id + "." + secrets.token_urlsafe(32)
        self.assertEqual(self.api.post(self.activate_url, secure=True, HTTP_X_SCAN_PREDECESSOR=wrong_proof,
                                       **headers).status_code, 409)
        with patch("apps.assessment_checking.scan_views.services._audit",
                   side_effect=[None, OperationalError("synthetic rollback")]):
            self.assertEqual(self.api.post(self.activate_url, secure=True, HTTP_X_SCAN_PREDECESSOR=old,
                                           **headers).status_code, 503)
        self.assertIsNone(ScanDevice.objects.get(pk=grant.split(".")[0]).activated_at)
        self.assertIsNone(ScanDevice.objects.get(pk=old_id).revoked_at)
        response = self.api.post(self.activate_url, secure=True, HTTP_X_SCAN_PREDECESSOR=old, **headers)
        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.json()["replacement_supported"])
        self.assertEqual(self.api.get(self.status_url, secure=True, HTTP_AUTHORIZATION=f"Bearer {old}").status_code, 401)
        self.assertEqual(self.api.get(self.status_url, secure=True,
                                      HTTP_AUTHORIZATION=f"Bearer {other_workstation}").status_code, 200)
        new_secret = grant.split(".")[0] + "." + headers["HTTP_X_SCAN_DEVICE_SECRET"]
        self.assertEqual(self.api.get(self.status_url, secure=True,
                                      HTTP_AUTHORIZATION=f"Bearer {new_secret}").status_code, 200)
        self.assertEqual(self.api.post(self.activate_url, secure=True, HTTP_X_SCAN_PREDECESSOR=old,
                                       **headers).status_code, 401)
        competition = dict(headers, HTTP_AUTHORIZATION=f"Bearer {second_grant}",
                           HTTP_X_SCAN_LAUNCH_VERIFIER=second_verifier)
        self.assertEqual(self.api.post(self.activate_url, secure=True, HTTP_X_SCAN_PREDECESSOR=old,
                                       **competition).status_code, 409)
        self.assertIsNone(ScanDevice.objects.get(pk=second_grant.split(".")[0]).activated_at)

    def test_device_management_distinguishes_active_pending_expired_and_revoked(self):
        token = self.activate()
        expired = self.pair()
        revoked = self.pair()
        self.pair()
        ScanDevice.objects.filter(pk=expired.split(".")[0]).update(expires_at=timezone.now() - timedelta(seconds=1))
        ScanDevice.objects.filter(pk=revoked.split(".")[0]).update(revoked_at=timezone.now())
        page = self.browser.get(self.device_url, secure=True)
        for label in ("Connected", "Awaiting approval", "Expired", "Revoked"):
            self.assertContains(page, label)
        self.assertNotContains(page, token)

    def test_rendezvous_expires_and_rejects_invalid_announcement(self):
        connect, poll, ready, _ = self.modern_ticket()
        announce = reverse("scandesk_api:launch_announce")
        self.assertEqual(self.api.post(announce, {**ready, "port": "80"}, secure=True).status_code, 403)
        self.assertEqual(self.api.post(announce, ready).status_code, 403)
        with patch("django.core.signing.time.time", return_value=timezone.now().timestamp() + 121):
            self.assertEqual(self.api.post(announce, ready, secure=True).status_code, 403)
            self.assertEqual(self.csrf_post(self.browser, poll, {"ticket": ready["ticket"]}).status_code, 403)
            self.assertEqual(self.csrf_post(self.browser, connect, {"ticket": ready["ticket"]}).status_code, 403)
        self.assertFalse(ScanDevice.objects.exists())

    def test_expired_revoked_and_account_change(self):
        expired_code = self.pair()
        ScanDevice.objects.filter(pk=expired_code.split(".")[0]).update(expires_at=timezone.now() - timedelta(seconds=1))
        self.assertEqual(self.api.post(self.activate_url, secure=True, HTTP_AUTHORIZATION=f"Bearer {expired_code}",
                                       HTTP_X_SCAN_DEVICE_SECRET=secrets.token_urlsafe(32)).status_code, 401)
        token = self.activate()
        identifier = token.split(".")[0]
        self.assertEqual(self.browser_post({"action": "revoke", "device": identifier}).status_code, 302)
        self.assertEqual(self.upload(token).status_code, 401)
        token = self.activate()
        ScanDevice.objects.filter(pk=token.split(".")[0]).update(expires_at=timezone.now() - timedelta(seconds=1))
        self.assertEqual(self.upload(token).status_code, 401)
        token = self.activate()
        self.faculty.set_password("New temporary test password")
        self.faculty.save()
        self.assertEqual(self.upload(token).status_code, 401)

    def test_disabled_feature_and_direct_deny_take_effect_on_existing_grant(self):
        token = self.activate()
        self.enable(False)
        self.assertEqual(self.upload(token).status_code, 403)
        self.enable()
        UserPermission.objects.create(user=self.faculty, permission=Permission.objects.get(code=services.FACULTY_PERMISSION),
                                      tenant=self.tenant, campus=self.campus, grant_type="DENY")
        self.assertEqual(self.upload(token).status_code, 403)
        self.assertFalse(ScanReceipt.objects.exists())

    def test_cross_campus_and_tenant_device_scope(self):
        from apps.tenants.models import Campus

        for other in [self.other_campus, Campus.objects.create(tenant=self.other_tenant, code="X", name="Other tenant")]:
            with self.subTest(campus=other.pk):
                token = self.activate()
                self.offering.campus = other
                self.offering.save(update_fields=["campus"])
                self.assertEqual(self.upload(token, batch=uuid.uuid4(), page=uuid.uuid4()).status_code, 403)
                self.offering.campus = self.campus
                self.offering.save(update_fields=["campus"])
        token = self.activate()
        self.assignment.is_active = False
        self.assignment.save(update_fields=["is_active"])
        self.assertEqual(self.upload(token).status_code, 403)

    def test_delegated_operator_can_pair_and_revoke_in_scope(self):
        delegate = self.make_user("scan-delegate", self.department, ("admin_portal.access", services.ADMIN_PERMISSION))
        other = self.make_user("scan-other", self.other_department, ("admin_portal.access", services.ADMIN_PERMISSION))
        self.device_url = reverse("assessment_checking_admin:devices", args=[self.assessment.pk])
        self.browser.force_login(other)
        self.assertIn(self.browser.get(self.device_url, secure=True).status_code, (403, 404))
        self.browser.force_login(delegate)
        code = self.pair()
        token = secrets.token_urlsafe(32)
        response = self.api.post(self.activate_url, secure=True, HTTP_AUTHORIZATION=f"Bearer {code}",
                                 HTTP_X_SCAN_DEVICE_SECRET=token)
        self.assertEqual(response.json()["operator"], delegate.pk)
        self.assertEqual(self.upload(code.split(".")[0] + "." + token).status_code, 201)

    @override_settings(SCANDESK_REQUIRE_DEDICATED_INTAKE=True)
    def test_dedicated_evidence_gate_preserves_pairing_and_idempotent_receipt(self):
        from config.scandesk_gateway import INTAKE_MARKER

        token = self.activate()
        for headers in ({}, {"HTTP_TMP_SCANDESK_INTAKE": "true"}, {INTAKE_MARKER: "true"}):
            rejected = self.upload(token, **headers)
            self.assertEqual(rejected.status_code, 503)
            self.assertEqual(rejected.headers["Retry-After"], "10")
        self.assertFalse(ScanReceipt.objects.exists())
        first = self.upload(token, **{INTAKE_MARKER: True})
        self.assertEqual(first.status_code, 201)
        repeat = self.upload(token, **{INTAKE_MARKER: True})
        self.assertEqual(repeat.status_code, 200)
        self.assertEqual(first.json(), repeat.json())
        self.assertEqual(ScanReceipt.objects.count(), 1)

    def test_private_upload_receipt_retry_conflict_and_replacement(self):
        token = self.activate()
        first = self.upload(token)
        self.assertEqual(first.status_code, 201, first.content)
        row = ScanReceipt.objects.get(pk=self.page)
        path = Path(self.storage) / f"{row.id.hex}.png"
        self.assertEqual(path.read_bytes(), self.image)
        resumed = self.upload(self.activate())
        self.assertEqual(resumed.status_code, 200, resumed.content)
        self.assertEqual(first.json(), resumed.json())
        self.assertEqual(self.upload(token, image=png(fill=230)).status_code, 409)
        self.assertEqual(self.upload(token, page=uuid.uuid4()).status_code, 409)
        self.assertEqual(self.upload(token, page=uuid.uuid4(), HTTP_X_SCAN_REPLACES=str(uuid.uuid4())).status_code, 409)
        replacement_page = uuid.uuid4()
        self.assertEqual(self.upload(token, page=replacement_page, HTTP_X_SCAN_REPLACES=str(self.page)).status_code, 201)
        self.assertEqual(ScanReceipt.objects.get(pk=replacement_page).replaces.pk, self.page)
        self.assertEqual(self.upload(token, page=uuid.uuid4(), HTTP_X_SCAN_REPLACES=str(self.page)).status_code, 409)
        self.assertEqual(path.read_bytes(), self.image)
        self.assertEqual(ScanReceipt.objects.count(), 2)
        self.assertEqual(self.api.get(settings.MEDIA_URL + path.name, secure=True).status_code, 404)
        self.assertEqual(self.api.get(reverse("scandesk_api:upload", args=[self.batch, self.page]), secure=True).status_code, 405)
        other_assessment = services.register(self.faculty, self.offering.pk, portal="FACULTY",
                                             title="Other scope", question_count=1, answers="C")
        self.device_url = reverse("assessment_checking_faculty:devices", args=[other_assessment.pk])
        other_token = self.activate()
        self.assertEqual(self.upload(other_token).status_code, 409)
        self.assertEqual(self.upload(other_token, page=uuid.uuid4()).status_code, 409)
        self.assertEqual(self.upload(other_token, batch=uuid.uuid4(), sequence=2).status_code, 409)

    def test_invalid_images_and_unsafe_configuration_never_reserve(self):
        token = self.activate()
        for image in [b"not a png", png("RGB", fill=(1, 2, 3)), png(size=(2551, 3300)),
                      png(dpi=(300, 200)), self.image[:-8], self.image + self.image[-12:]]:
            with self.subTest(length=len(image)):
                self.assertEqual(self.upload(token, image=image).status_code, 422)
        self.assertEqual(self.upload(token, digest="0" * 64).json()["error"], "checksum_mismatch")
        with override_settings(ASSESSMENT_SCAN_PRIVATE_ROOT=str(settings.BASE_DIR)):
            self.assertEqual(self.upload(token).status_code, 503)
        self.assertFalse(ScanReceipt.objects.exists())

    def test_recover_after_filesystem_or_final_transaction_failure(self):
        token = self.activate()
        with patch("apps.assessment_checking.scan_views.persist", side_effect=OSError("volume unavailable")):
            self.assertEqual(self.upload(token).status_code, 503)
        pending = ScanReceipt.objects.get()
        self.assertIsNone(pending.stored_at)

        def fail_after_write(root, row, data):
            persist(root, row, data)
            raise OSError("failure after durable file write")

        with patch("apps.assessment_checking.scan_views.persist", side_effect=fail_after_write):
            self.assertEqual(self.upload(token).status_code, 503)
        self.assertIsNone(ScanReceipt.objects.get().stored_at)
        self.assertEqual(len(list(Path(self.storage).glob("*.png"))), 1)
        self.assertEqual(self.upload(token, image=png(fill=22)).status_code, 409)
        finished = self.upload(token)
        self.assertEqual(finished.status_code, 201, finished.content)
        self.assertEqual(finished.json()["receipt"], str(pending.id))
        self.assertEqual(ScanReceipt.objects.count(), 1)
        self.assertEqual(ScanBatch.objects.count(), 1)

    def test_existing_real_synthetic_png_profile(self):
        import os
        fixture = os.getenv("TMP_GATE5C_SCAN_FIXTURE")
        if not fixture:
            self.skipTest("Disposition of retained synthetic scan fixture not provided")
        token = self.activate()
        result = self.upload(token, image=Path(fixture).read_bytes())
        self.assertEqual(result.status_code, 201, result.content)

class ScanMigrationTests(TransactionTestCase):
    make_course = Stage4TestCase.make_course
    make_cycle = Stage4TestCase.make_cycle

    def test_empty_reverse_then_guard_population_before_ddl(self):
        previous = [("assessment_checking", "0002_seed_permissions_navigation")]
        current = [("assessment_checking", "0003_scandesk_upload")]
        tables = {model._meta.db_table for model in (ScanBatch, ScanDevice, ScanReceipt)}
        try:
            MigrationExecutor(connection).migrate(previous)
            self.assertFalse(tables & set(connection.introspection.table_names()))
            MigrationExecutor(connection).migrate(current)
            self.assertTrue(tables <= set(connection.introspection.table_names()))
            Stage4TestCase.setUpTestData.__func__(type(self))
            offering = self.make_course().offering_snapshots.get().offering
            historical = MigrationExecutor(connection).loader.project_state(current).apps
            assessment = historical.get_model("assessment_checking", "CheckingAssessment").objects.create(
                offering_id=offering.pk, scope_snapshot=services.scope_snapshot(offering),
                title="Scan migration evidence", kind="STANDALONE", question_count=1, registered_by_id=self.admin.pk,
            )
            batch = ScanBatch.objects.create(id=uuid.uuid4(), assessment_id=assessment.pk, operator=self.admin)
            with CaptureQueriesContext(connection) as captured:
                with self.assertRaisesMessage(IrreversibleError, "ScanDesk history exists"):
                    MigrationExecutor(connection).migrate(previous)
            self.assertTrue(ScanBatch.objects.filter(pk=batch.pk).exists())
            self.assertFalse(any(row["sql"].lstrip().upper().startswith(("ALTER ", "DROP "))
                                 for row in captured.captured_queries))
            self.assertTrue(tables <= set(connection.introspection.table_names()))
        finally:
            MigrationExecutor(connection).migrate([("assessment_checking", "0012_evidence_disposition")])


@override_settings(ALLOWED_HOSTS=["testserver"])
class ScanReplacementConcurrencyTest(TransactionTestCase):
    make_course = Stage4TestCase.make_course
    make_cycle = Stage4TestCase.make_cycle
    make_user = Stage4TestCase.make_user

    def setUp(self):
        Stage4TestCase.setUpTestData.__func__(type(self))
        code = services.ADMIN_PERMISSION
        Permission.objects.get_or_create(code=code, defaults={"module": "assessment_checking", "action": "delegate"})
        self.actor = self.make_user("pair-race", self.department, ("admin_portal.access", code))
        SystemSettingService.set("FEATURE_ASSESSMENT_CHECKING_ENABLED", True, tenant_id=self.tenant.pk, value_type="BOOL")
        offering = self.make_course().offering_snapshots.get().offering
        self.assessment = services.register(self.actor, offering.pk, portal="ADMIN",
                                            title="Concurrent credential replacement", question_count=1, answers="B")

    def test_two_connections_replacing_the_same_predecessor(self):
        from . import scan_views

        origin = "https://testserver"
        old_secret = secrets.token_urlsafe(32)
        common = dict(assessment=self.assessment, operator=self.actor, portal="ADMIN", label="Synthetic race",
                      account_stamp=scan_views._digest(self.actor.get_session_auth_hash()))
        old = ScanDevice.objects.create(**common, credential_digest=scan_views._digest(old_secret),
                                        expires_at=timezone.now() + timedelta(hours=1),
                                        activated_at=timezone.now(), activation_origin=origin)
        attempts = []
        for _ in range(2):
            secret, verifier = secrets.token_urlsafe(32), secrets.token_urlsafe(32)
            row = ScanDevice.objects.create(**common, expires_at=timezone.now() + timedelta(minutes=2),
                credential_digest=scan_views.bound_activation_digest(scan_views._digest(verifier), secret, origin))
            attempts.append((row.pk, dict(HTTP_AUTHORIZATION=f"Bearer {row.pk}.{secret}",
                HTTP_X_SCAN_DEVICE_SECRET=secrets.token_urlsafe(32), HTTP_X_SCAN_LAUNCH_VERIFIER=verifier,
                HTTP_X_SCAN_PREDECESSOR=f"{old.pk}.{old_secret}")))
        held, competing, release = Event(), Event(), Event()
        first, second = attempts
        original_audit = services._audit
        original_credentials = scan_views._request_credentials

        def audited(actor, portal, offering, action, obj, **metadata):
            original_audit(actor, portal, offering, action, obj, **metadata)
            if obj.pk == first[0] and action == "AC_SCAN_DEVICE_ACTIVATED":
                held.set()
                if not release.wait(timeout=10):
                    raise RuntimeError("fixture did not release the first activation")

        def credentials(request):
            parsed = original_credentials(request)
            if parsed[0] == second[0]:
                competing.set()
            return parsed

        def activate(headers):
            close_old_connections()
            try:
                connection.ensure_connection()
                handle = id(connection.connection)
                response = Client().post(reverse("scandesk_api:activate"), secure=True, **headers)
                return handle, response.status_code
            finally:
                connections["default"].close()

        with patch.object(services, "_audit", side_effect=audited), patch.object(
            scan_views, "_request_credentials", side_effect=credentials
        ), ThreadPoolExecutor(max_workers=2) as workers:
            left = workers.submit(activate, first[1])
            try:
                self.assertTrue(held.wait(timeout=10))
                right = workers.submit(activate, second[1])
                self.assertTrue(competing.wait(timeout=10))
            finally:
                release.set()
            first_handle, first_status = left.result(timeout=10)
            second_handle, second_status = right.result(timeout=10)
        self.assertNotEqual(first_handle, second_handle)
        self.assertEqual(first_status, 200)
        self.assertIn(second_status, (409,) if connection.features.has_select_for_update else (409, 503))
        old.refresh_from_db()
        self.assertIsNotNone(old.revoked_at)
        self.assertIsNone(ScanDevice.objects.get(pk=second[0]).activated_at)
        self.assertEqual(Client().post(reverse("scandesk_api:activate"), secure=True, **second[1]).status_code, 409)


@skipUnlessDBFeature("has_select_for_update")
@override_settings(ALLOWED_HOSTS=["testserver"])
class ScanConcurrencyTests(TransactionTestCase):
    make_course = Stage4TestCase.make_course
    make_cycle = Stage4TestCase.make_cycle
    make_user = Stage4TestCase.make_user

    def setUp(self):
        Stage4TestCase.setUpTestData.__func__(type(self))
        code = services.ADMIN_PERMISSION
        Permission.objects.get_or_create(code=code, defaults={"module": "assessment_checking", "action": "delegate"})
        self.actor = self.make_user("scan-race", self.department, ("admin_portal.access", code))
        SystemSettingService.set("FEATURE_ASSESSMENT_CHECKING_ENABLED", True, tenant_id=self.tenant.pk, value_type="BOOL")
        self.parent = self.make_course()
        offering = self.parent.offering_snapshots.get().offering
        self.assessment = services.register(self.actor, offering.pk, portal="ADMIN",
                                            title="Concurrent receipts", question_count=1, answers="B")
        self.storage = self.enterContext(tempfile.TemporaryDirectory(prefix="tmp-scandesk-race-"))
        self.enterContext(override_settings(ASSESSMENT_SCAN_PRIVATE_ROOT=self.storage))
        self.url = reverse("scandesk_api:upload", args=[uuid.uuid4(), uuid.uuid4()])
        self.tokens = []
        from .scan_views import _digest
        for _ in range(2):
            secret = secrets.token_urlsafe(32)
            device = ScanDevice.objects.create(
                assessment=self.assessment, operator=self.actor, portal="ADMIN", label="Synthetic race",
                credential_digest=_digest(secret), account_stamp=_digest(self.actor.get_session_auth_hash()),
                expires_at=timezone.now() + timedelta(hours=1), activated_at=timezone.now(),
            )
            self.tokens.append(f"{device.pk}.{secret}")

    def race(self, first, second):
        ready = Barrier(2)

        def synchronized(data):
            validate_png(data)
            ready.wait(timeout=10)

        def send(index, data):
            close_old_connections()
            try:
                with connection.cursor() as cursor:
                    cursor.execute("SELECT CONNECTION_ID()")
                    connection_id = cursor.fetchone()[0]
                response = Client().post(self.url, data=data, content_type="image/png", secure=True,
                                         HTTP_AUTHORIZATION=f"Bearer {self.tokens[index]}",
                                         HTTP_X_SCAN_SEQUENCE="1", HTTP_X_SCAN_SHA256=hashlib.sha256(data).hexdigest())
                return connection_id, response
            finally:
                connections["default"].close()

        with patch("apps.assessment_checking.scan_views.validate_png", side_effect=synchronized):
            with ThreadPoolExecutor(max_workers=2) as executor:
                a, b = executor.submit(send, 0, first), executor.submit(send, 1, second)
                (id_a, response_a), (id_b, response_b) = a.result(timeout=20), b.result(timeout=20)
        self.assertNotEqual(id_a, id_b)
        self.assertEqual(ScanReceipt.objects.count(), 1)
        self.assertEqual(len(list(Path(self.storage).glob("*.png"))), 1)
        return response_a, response_b

    def test_concurrent_matching_uploads_share_receipt(self):
        data = png()
        a, b = self.race(data, data)
        self.assertCountEqual([a.status_code, b.status_code], [200, 201], [a.content, b.content])
        self.assertEqual(a.json(), b.json())

    def test_concurrent_conflicting_uploads_preserve_committed_bytes(self):
        a, b = self.race(png(fill=230), png(fill=240))
        self.assertCountEqual([a.status_code, b.status_code], [201, 409], [a.content, b.content])
        stored = ScanReceipt.objects.get()
        self.assertEqual(hashlib.sha256((Path(self.storage) / f"{stored.id.hex}.png").read_bytes()).hexdigest(),
                         stored.sha256)


    def test_concurrent_cross_path_conflicts_and_matching_identity(self):
        import json
        from threading import Event, current_thread
        from apps.departmental_exams.tests_personalized_answer_sheets import PersonalizedAnswerSheetTests
        from .models import ScanPage, ScanResult
        from .scan_identity import PageReservations, lock_batch

        self.offering = self.assessment.offering
        AcademicGovernanceService.set_active_scope(tenant_id=self.offering.tenant_id,
            academic_year=self.offering.academic_year, term=self.offering.term)
        # The enrollment fixture uses the offering and the tenant/campus fields.
        enrollment = PersonalizedAnswerSheetTests._student(self, "CROSS-RACE")
        issue = services.issue_sheet(self.actor, self.assessment.sittings.get().pk, enrollment.pk, portal="ADMIN")
        image = png()
        checksum = hashlib.sha256(image).hexdigest()
        original_persist = PageReservations.persist
        for first_path, matching in (("image", False), ("result", False), ("image", True), ("result", True)):
            with self.subTest(first_path=first_path, matching=matching):
                batch, image_page = uuid.uuid4(), uuid.uuid4()
                result_page = image_page if matching else uuid.uuid4()
                ScanBatch.objects.create(id=batch, assessment=self.assessment, operator=self.actor)
                payload = [{"id": str(uuid.uuid4()), "page": str(result_page), "slot": 1, "prior": None,
                            "qr": services.qr_token(issue), "image_sha256": checksum, "bytes": len(image),
                            "worker": "1.4.2", "layout": services.LAYOUT_VERSION, "count": 1, "marks": "Bs"}]
                wire = json.dumps(payload).encode()
                acquired, second_attempt = Event(), Event()

                def persist_first(reservations):
                    original_persist(reservations)
                    if current_thread().name == "cross-first":
                        acquired.set()
                        if not second_attempt.wait(10):
                            raise RuntimeError("Second intake did not attempt the locked batch")

                def acquire_batch(device, identifier):
                    if current_thread().name == "cross-second":
                        second_attempt.set()
                    return lock_batch(device, identifier)

                def send(path, first):
                    current_thread().name = "cross-first" if first else "cross-second"
                    close_old_connections()
                    try:
                        with connection.cursor() as cursor:
                            cursor.execute("SELECT CONNECTION_ID()")
                            cid = cursor.fetchone()[0]
                        if not first and not acquired.wait(10):
                            raise RuntimeError("First intake did not reserve page")
                        common = dict(secure=True, HTTP_AUTHORIZATION=f"Bearer {self.tokens[0 if first else 1]}")
                        if path == "image":
                            response = Client().post(reverse("scandesk_api:upload", args=[batch, image_page]),
                                data=image, content_type="image/png", HTTP_X_SCAN_SEQUENCE="1",
                                HTTP_X_SCAN_SHA256=checksum, **common)
                        else:
                            response = Client().post(reverse("scandesk_api:results", args=[batch]),
                                data=wire, content_type="application/json",
                                HTTP_X_SCAN_RESULT_SHA256=hashlib.sha256(wire).hexdigest(), **common)
                        return cid, response
                    finally:
                        connections["default"].close()

                with patch.object(PageReservations, "persist", persist_first), \
                        patch("apps.assessment_checking.scan_views.lock_batch", side_effect=acquire_batch), \
                        patch("apps.assessment_checking.scan_results.lock_batch", side_effect=acquire_batch):
                    with ThreadPoolExecutor(max_workers=2) as executor:
                        first = executor.submit(send, first_path, True)
                        second = executor.submit(send, "result" if first_path == "image" else "image", False)
                        (a, x), (b, y) = first.result(timeout=25), second.result(timeout=25)
                self.assertNotEqual(a, b)
                self.assertEqual(x.status_code, 201 if first_path == "image" else 200, x.content)
                expected = (200 if first_path == "image" else 201) if matching else 409
                self.assertEqual(y.status_code, expected, y.content)
                self.assertEqual(ScanPage.objects.filter(batch_id=batch).count(), 1)
                self.assertEqual(ScanReceipt.objects.filter(batch_id=batch).count(), int(matching or first_path == "image"))
                self.assertEqual(ScanResult.objects.filter(batch_id=batch).count(), int(matching or first_path == "result"))


@override_settings(ALLOWED_HOSTS=["testserver"])
class ScanChainConcurrencyTests(TransactionTestCase):
    make_course = Stage4TestCase.make_course
    make_cycle = Stage4TestCase.make_cycle
    make_user = Stage4TestCase.make_user
    setUp = ScanConcurrencyTests.setUp

    def test_concurrent_distant_bindings_serialize_and_retry(self):
        import json
        from threading import Event, current_thread
        from apps.departmental_exams.tests_personalized_answer_sheets import PersonalizedAnswerSheetTests
        from .models import ScanPage, ScanResult

        self.offering = self.assessment.offering
        AcademicGovernanceService.set_active_scope(tenant_id=self.offering.tenant_id,
            academic_year=self.offering.academic_year, term=self.offering.term)
        issues = []
        for number in (1, 2):
            enrollment = PersonalizedAnswerSheetTests._student(self, f"CHAIN-RACE-{number}")
            issues.append(services.issue_sheet(self.actor, self.assessment.sittings.get().pk,
                                               enrollment.pk, portal="ADMIN"))
        image = png()
        checksum = hashlib.sha256(image).hexdigest()
        original_insert = ScanResult.objects.bulk_create
        for first_index, matching in ((0, False), (4, False), (0, True), (4, True)):
            with self.subTest(first_index=first_index, matching=matching):
                batch = uuid.uuid4()
                chain = []
                for _ in range(5):
                    identifier = uuid.uuid4()
                    prior = chain[-1] if chain else None
                    metadata = {"HTTP_X_SCAN_REPLACES": str(prior)} if prior else {}
                    response = Client().post(reverse("scandesk_api:upload", args=[batch, identifier]),
                        data=image, content_type="image/png", secure=True,
                        HTTP_AUTHORIZATION=f"Bearer {self.tokens[0]}", HTTP_X_SCAN_SEQUENCE="1",
                        HTTP_X_SCAN_SHA256=checksum, **metadata)
                    self.assertEqual(response.status_code, 201, response.content)
                    chain.append(identifier)
                wires = []
                for index, issue in ((first_index, issues[0]), (4-first_index, issues[0 if matching else 1])):
                    prior = str(chain[index-1]) if index else None
                    payload = [{"id": str(uuid.uuid4()), "page": str(chain[index]), "slot": 1, "prior": prior,
                                "qr": services.qr_token(issue), "image_sha256": checksum, "bytes": len(image),
                                "worker": "1.4.2", "layout": services.LAYOUT_VERSION, "count": 1, "marks": "Bs"}]
                    wires.append(json.dumps(payload).encode())
                inserted, attempted = Event(), Event()

                def pause_insert(*args, **kwargs):
                    rows = original_insert(*args, **kwargs)
                    if current_thread().name == "chain-first":
                        inserted.set()
                        if not attempted.wait(15):
                            raise RuntimeError("Competing recognition submission did not finish")
                    return rows

                def post(index):
                    body = wires[index]
                    return Client().post(reverse("scandesk_api:results", args=[batch]), data=body,
                        content_type="application/json", secure=True, HTTP_AUTHORIZATION=f"Bearer {self.tokens[index]}",
                        HTTP_X_SCAN_RESULT_SHA256=hashlib.sha256(body).hexdigest())

                def send(index):
                    current_thread().name = "chain-first" if index == 0 else "chain-second"
                    close_old_connections()
                    try:
                        connection.ensure_connection()
                        if connection.vendor == "mysql":
                            with connection.cursor() as cursor:
                                cursor.execute("SELECT CONNECTION_ID()")
                                connection_id = cursor.fetchone()[0]
                        else:
                            connection_id = id(connection.connection)
                        if index == 1 and not inserted.wait(15):
                            raise RuntimeError("First recognition did not insert its binding")
                        return connection_id, post(index)
                    finally:
                        if index == 1:
                            attempted.set()
                        connections["default"].close()

                with patch.object(ScanResult.objects, "bulk_create", side_effect=pause_insert):
                    with ThreadPoolExecutor(max_workers=2) as executor:
                        first = executor.submit(send, 0)
                        second = executor.submit(send, 1)
                        (a, winning), (b, busy) = first.result(timeout=30), second.result(timeout=30)
                self.assertNotEqual(a, b)
                self.assertEqual(winning.status_code, 200, winning.content)
                self.assertEqual(busy.status_code, 503, busy.content)
                self.assertEqual(busy.headers["Retry-After"], "10")
                self.assertEqual(ScanResult.objects.filter(batch_id=batch).count(), 1)
                self.assertEqual(post(0).json(), winning.json())
                retry = post(1)
                self.assertEqual(retry.status_code, 200 if matching else 409, retry.content)
                if not matching:
                    self.assertEqual(retry.json()["error"], "replacement_sheet_mismatch")
                self.assertEqual(ScanResult.objects.filter(batch_id=batch).count(), 2 if matching else 1)
                self.assertEqual(ScanPage.objects.filter(batch_id=batch).count(), 5)
                self.assertEqual(ScanReceipt.objects.filter(batch_id=batch).count(), 5)
