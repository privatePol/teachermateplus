"""Browser-approved ScanDesk devices and bearer-only image ingestion."""
import hashlib
import re
import secrets
import uuid
from datetime import timedelta
from functools import wraps

from django.conf import settings
from django.core.exceptions import PermissionDenied, ValidationError
from django.db import IntegrityError, OperationalError, transaction
from django.http import JsonResponse
from django.shortcuts import get_object_or_404, redirect
from django.utils import timezone
from django.utils.crypto import constant_time_compare
from django.views.decorators.cache import never_cache
from django.views.decorators.csrf import csrf_exempt
from django.views.decorators.http import require_http_methods, require_POST

from config.scandesk_gateway import INTAKE_MARKER

from apps.accounts.login_control import LoginAccessService
from apps.core.middleware import PostLoginSecurityMiddleware

from . import services
from .models import CheckingAssessment, ScanDevice, ScanReceipt
from .scan_identity import PageReservations, ScanError, lock_batch
from .scan_storage import MAX_BYTES, InvalidScan, persist, private_root, validate_png
from .views import _portal, _render

TOKEN = re.compile(r"[A-Za-z0-9_-]{43}")
DIGEST = re.compile(r"[0-9a-f]{64}")


def _digest(value):
    return hashlib.sha256(value.encode("ascii")).hexdigest()


def scan_origin(request):
    return f"https://{request.get_host().lower()}"


def bound_activation_digest(challenge, secret, origin):
    return _digest(f"scandesk-launch:{challenge}:{secret}:{origin}")


def _require_scope(operator, assessment, portal):
    if (not LoginAccessService.login_allowed(operator)
            or operator.must_change_password
            or PostLoginSecurityMiddleware._requires_privacy_consent(operator)):
        raise PermissionDenied
    offering = assessment.offering
    services.require_access(operator, offering, portal=portal)
    if assessment.scope_snapshot != services.scope_snapshot(offering):
        raise PermissionDenied
    if portal == "FACULTY" and (assessment.generation_revision_id or assessment.grade_activity_id):
        from .faculty_workflow import require_active, require_activity
        require_active(offering)
        require_activity(assessment)
    if assessment.generation_revision_id:
        release = services._effective_release(assessment, offering).first()
        if release is None:
            raise PermissionDenied
        try:
            if portal == "FACULTY":
                from .faculty_workflow import checking_sets
                checking_sets(release, offering, existing=assessment)
            else:
                services._require_released_revision(release, offering)
        except ValidationError as exc:
            raise PermissionDenied from exc


@never_cache
@require_http_methods(["GET", "POST"])
def devices(request, portal, assessment_id):
    if not request.is_secure():
        raise PermissionDenied("ScanDesk requires HTTPS.")
    tenant, campus = _portal(request, portal)
    assessment = get_object_or_404(CheckingAssessment, pk=assessment_id,
                                   offering__tenant_id=tenant, offering__campus_id=campus)
    # Permit revoking one's own grants even if this exam revision was retired.
    if request.method == "POST" and request.POST.get("action") == "revoke":
        target = get_object_or_404(ScanDevice, pk=_uuid(request.POST.get("device"), browser=True),
                                   assessment=assessment)
        if target.operator_id != request.user.pk:
            if portal != "ADMIN":
                raise PermissionDenied
            services.require_access(request.user, assessment.offering, portal=portal)
        with transaction.atomic():
            target = ScanDevice.objects.select_for_update().get(pk=target.pk)
            if target.revoked_at is None:
                target.revoked_at = timezone.now()
                target.save(update_fields=["revoked_at"])
                services._audit(request.user, portal, assessment.offering, "AC_SCAN_DEVICE_REVOKED", target)
        return redirect(f"assessment_checking_{portal.lower()}:devices", assessment_id=assessment.id)

    _require_scope(request.user, assessment, portal)
    pairing = error = ""
    if request.method == "POST":
        label = request.POST.get("label", "").strip()
        if request.POST.get("action") != "register" or not label or len(label) > 80:
            error = "Enter a device name of up to 80 characters."
        else:
            secret = secrets.token_urlsafe(32)
            with transaction.atomic():
                target = ScanDevice.objects.create(
                    assessment=assessment, operator=request.user, portal=portal, label=label,
                    credential_digest=_digest(secret), account_stamp=_digest(request.user.get_session_auth_hash()),
                    expires_at=timezone.now() + timedelta(minutes=5),
                )
                services._audit(request.user, portal, assessment.offering, "AC_SCAN_DEVICE_REGISTERED", target)
            pairing = f"{target.id}.{secret}"
    visible = ScanDevice.objects.filter(assessment=assessment)
    if portal != "ADMIN":
        visible = visible.filter(operator=request.user)
    from .scan_launch import connection_url
    return _render(request, "devices", portal, launch_url=connection_url(request, assessment, portal), assessment=assessment, pairing=pairing, error=error,
                   devices=visible.order_by("-expires_at")[:50], now=timezone.now())


def _uuid(value, *, browser=False):
    try:
        result = uuid.UUID(value)
        if str(result) == value and result.int:
            return result
    except (ValueError, TypeError, AttributeError):
        pass
    if browser:
        raise PermissionDenied
    raise ScanError(400, "invalid_identifier")


def _credential_parts(credentials):
    identifier, _, secret = credentials.partition(".")
    if len(identifier) != 36 or not TOKEN.fullmatch(secret):
        raise ScanError(401, "invalid_credentials")
    try:
        key = _uuid(identifier)
    except ScanError:
        raise ScanError(401, "invalid_credentials") from None
    return key, secret


def _request_credentials(request):
    scheme, _, credentials = request.headers.get("Authorization", "").partition(" ")
    if scheme != "Bearer":
        raise ScanError(401, "invalid_credentials")
    return _credential_parts(credentials)


def _device(request, *, claim=False, lock=False, check_scope=True, verifier=None):
    key, secret = _request_credentials(request)
    qs = ScanDevice.objects
    if lock:
        qs = qs.select_for_update()
    return _validate_device(request, qs.filter(pk=key).first(), secret, claim=claim,
                            check_scope=check_scope, verifier=verifier)


def _validate_device(request, device, secret, *, claim=False, check_scope=True, verifier=None):
    digest = (_digest(secret) if verifier is None else
              bound_activation_digest(_digest(verifier), secret, scan_origin(request)))
    if (not device or device.revoked_at or device.expires_at <= timezone.now()
            or claim == (device.activated_at is not None)
            or not constant_time_compare(device.credential_digest, digest)):
        raise ScanError(401, "invalid_credentials")
    if check_scope:
        _require_scope(device.operator, device.assessment, device.portal)
    if not constant_time_compare(device.account_stamp, _digest(device.operator.get_session_auth_hash())):
        raise ScanError(401, "invalid_credentials")
    return device


def _device_payload(device):
    assessment = device.assessment
    return {"device": str(device.pk), "assessment": assessment.pk, "operator": device.operator_id,
            "tenant": assessment.offering.tenant_id, "campus": assessment.offering.campus_id,
            "title": assessment.title, "expires_at": device.expires_at.isoformat(),
            "count": assessment.question_count, "layout": services.LAYOUT_VERSION,
            "replacement_supported": bool(device.activation_origin), "portal": device.portal}


def _require_intake_socket(request):
    if settings.SCANDESK_REQUIRE_DEDICATED_INTAKE and request.META.get(INTAKE_MARKER) is not True:
        raise ScanError(503, "dedicated_intake_unavailable")


def _api(view):
    @wraps(view)
    def run(request, *args, **kwargs):
        try:
            if not request.is_secure():
                raise ScanError(403, "https_required")
            return view(request, *args, **kwargs)
        except ScanError as exc:
            response = JsonResponse({"error": exc.code}, status=exc.status)
            if exc.status == 401:
                response["WWW-Authenticate"] = "Bearer"
            if exc.status in (429, 503):
                response["Retry-After"] = "10"
            return response
        except PermissionDenied:
            return JsonResponse({"error": "scope_unavailable"}, status=403)
        except InvalidScan:
            return JsonResponse({"error": "scan_profile_invalid"}, status=422)
        except (OSError, OperationalError):
            response = JsonResponse({"error": "temporarily_unavailable"}, status=503)
            response["Retry-After"] = "10"
            return response
    return never_cache(run)


@csrf_exempt
@require_POST
@_api
def activate(request):
    secret = request.headers.get("X-Scan-Device-Secret", "")
    verifier = request.headers.get("X-Scan-Launch-Verifier")
    if verifier is not None and not TOKEN.fullmatch(verifier):
        raise ScanError(400, "invalid_activation")
    if not TOKEN.fullmatch(secret) or request.headers.get("Authorization", "").endswith(f".{secret}"):
        raise ScanError(400, "invalid_activation")
    predecessor_proof = request.headers.get("X-Scan-Predecessor")
    with transaction.atomic():
        predecessor = None
        if predecessor_proof is None:
            device = _device(request, claim=True, lock=True, verifier=verifier)
        else:
            if verifier is None:
                raise ScanError(400, "invalid_activation")
            new_id, grant = _request_credentials(request)
            old_id, old_secret = _credential_parts(predecessor_proof)
            if old_id == new_id:
                raise ScanError(409, "predecessor_unavailable")
            devices = {row.pk: row for row in ScanDevice.objects.select_for_update()
                       .filter(pk__in=(new_id, old_id)).order_by("pk")}
            device = _validate_device(request, devices.get(new_id), grant, claim=True, verifier=verifier)
            try:
                predecessor = _validate_device(request, devices.get(old_id), old_secret)
            except ScanError as exc:
                raise ScanError(409, "predecessor_unavailable") from exc
            if (predecessor.activation_origin != scan_origin(request)
                    or predecessor.assessment_id != device.assessment_id
                    or predecessor.operator_id != device.operator_id or predecessor.portal != device.portal):
                raise ScanError(409, "predecessor_unavailable")
        device.credential_digest = _digest(secret)
        device.activated_at = timezone.now()
        device.expires_at = device.activated_at + timedelta(hours=12)
        device.activation_origin = scan_origin(request)
        device.save(update_fields=["credential_digest", "activated_at", "expires_at", "activation_origin"])
        services._audit(device.operator, device.portal, device.assessment.offering, "AC_SCAN_DEVICE_ACTIVATED", device)
        if predecessor:
            predecessor.revoked_at = device.activated_at
            predecessor.save(update_fields=["revoked_at"])
            services._audit(device.operator, device.portal, device.assessment.offering,
                            "AC_SCAN_DEVICE_REVOKED", predecessor, replaced_by=str(device.pk))
    return JsonResponse(_device_payload(device))


@require_http_methods(["GET"])
@_api
def status(request):
    return JsonResponse(_device_payload(_device(request)))


def _reserve(device, batch_id, page_id, sequence, replaces, digest, size):
    batch = lock_batch(device, batch_id)
    reservations = PageReservations(batch, {page_id}, {replaces} if replaces else set(), {sequence})
    reservations.reserve(page_id, sequence, replaces, digest, size)
    reservations.persist()
    existing = ScanReceipt.objects.filter(pk=page_id).first()
    if existing is not None:
        return existing
    # The canonical page links every physical predecessor, including result-only pages.
    stored_prior = replaces if ScanReceipt.objects.filter(pk=replaces).exists() else None
    return ScanReceipt.objects.create(page_id=page_id, batch=batch, device=device, sequence=sequence,
                                      replaces_id=stored_prior, sha256=digest, byte_count=size)


@csrf_exempt
@require_POST
@_api
def upload(request, batch_id, page_id):
    _require_intake_socket(request)
    _device(request)
    if not batch_id.int or not page_id.int:
        raise ScanError(400, "invalid_identifier")
    length = request.META.get("CONTENT_LENGTH", "")
    digest = request.headers.get("X-Scan-Sha256", "")
    slot = request.headers.get("X-Scan-Sequence", "")
    prior = request.headers.get("X-Scan-Replaces")
    if (request.content_type != "image/png" or not re.fullmatch(r"[0-9]{1,8}", length)
            or not DIGEST.fullmatch(digest) or not re.fullmatch(r"[1-9][0-9]{0,5}", slot)):
        raise ScanError(400, "invalid_upload_metadata")
    size = int(length)
    if not 0 < size <= MAX_BYTES:
        raise ScanError(413, "image_too_large")
    replaces = _uuid(prior) if prior is not None else None
    data = request.read(size + 1)
    if len(data) != size:
        raise ScanError(400, "incomplete_upload")
    if not constant_time_compare(hashlib.sha256(data).hexdigest(), digest):
        raise ScanError(422, "checksum_mismatch")
    validate_png(data)
    root = private_root()

    # Commit the durable reservation before touching the filesystem. A retry
    # finalizes the same receipt after failure between the file and DB commits.
    try:
        with transaction.atomic():
            device = _device(request, lock=True)
            receipt = _reserve(device, batch_id, page_id, int(slot), replaces, digest, size)
    except IntegrityError:
        raise ScanError(409, "identifier_conflict") from None

    with transaction.atomic():
        device = _device(request, lock=True)
        receipt = ScanReceipt.objects.select_for_update().get(pk=receipt.pk)
        persist(root, receipt, data)
        created = receipt.stored_at is None
        if created:
            receipt._finalize_storage()
    return JsonResponse({"receipt": str(receipt.id), "batch": str(batch_id), "page": str(page_id),
                         "sha256": receipt.sha256, "stored_at": receipt.stored_at.isoformat()},
                        status=201 if created else 200)
