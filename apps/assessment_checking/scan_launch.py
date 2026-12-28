"""Browser approval and verifier-bound ScanDesk launch."""
import re
import secrets
import uuid
from datetime import timedelta
from urllib.parse import urlencode

from django.core import signing
from django.core.exceptions import PermissionDenied
from django.db import transaction
from django.shortcuts import get_object_or_404, render
from django.urls import reverse
from django.utils import timezone
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_http_methods

from . import services
from .models import CheckingAssessment, ScanDevice
from .scan_views import DIGEST, TOKEN, _digest, _require_scope, bound_activation_digest, scan_origin
from .views import _portal, _render

INTENT_SALT = "assessment-checking.scandesk-intent"
APPROVAL_SALT = "assessment-checking.scandesk-approval"
PORT = re.compile(r"[1-9][0-9]{0,4}")


def launch_url(request, assessment, portal):
    if not request.is_secure() or portal != "FACULTY":
        return ""
    origin = scan_origin(request)
    intent = signing.dumps(_scope(request, assessment, origin), salt=INTENT_SALT)
    query = urlencode(dict(origin=origin, assessment=assessment.pk, operator=request.user.pk, intent=intent))
    return "tmp-scandesk://open?" + query


def _scope(request, assessment, origin):
    offering = assessment.offering
    return [origin, request.user.pk, assessment.pk, offering.tenant_id, offering.campus_id]


def _load(value, salt, age):
    if len(value) > 2048:
        raise PermissionDenied
    try:
        return signing.loads(value, salt=salt, max_age=age)
    except signing.BadSignature as exc:
        raise PermissionDenied from exc


def _callback(data):
    port, state, challenge = (data.get(key, "") for key in ("port", "state", "challenge"))
    if (not PORT.fullmatch(port) or not 49152 <= int(port) <= 65535
            or not TOKEN.fullmatch(state) or not DIGEST.fullmatch(challenge)):
        raise PermissionDenied
    return port, state, challenge


@never_cache
@require_http_methods(["GET", "POST"])
def approve(request, assessment_id):
    if not request.is_secure():
        raise PermissionDenied
    portal = "FACULTY"
    tenant, campus = _portal(request, portal)
    assessment = get_object_or_404(
        CheckingAssessment.objects.select_related("offering"), pk=assessment_id,
        offering__tenant_id=tenant, offering__campus_id=campus,
    )
    _require_scope(request.user, assessment, portal)
    origin = scan_origin(request)
    scope = _scope(request, assessment, origin)
    if request.method == "GET":
        if _load(request.GET.get("intent", ""), INTENT_SALT, 1800) != scope:
            raise PermissionDenied
        port, state, challenge = _callback(request.GET)
        approval = signing.dumps([scope, port, state, challenge], salt=APPROVAL_SALT)
        response = _render(request, "scan_launch", portal, assessment=assessment, approval=approval,
                           action=reverse("assessment_checking_faculty:scan_launch", args=[assessment.pk]))
        response["X-Frame-Options"] = "DENY"
    else:
        approved_scope, port, state, challenge = _load(request.POST.get("approval", ""), APPROVAL_SALT, 120)
        if approved_scope != scope:
            raise PermissionDenied
        secret = secrets.token_urlsafe(32)
        # Enforce single issuance for a verifier challenge even on a concurrent double-click.
        identifier = uuid.uuid5(uuid.NAMESPACE_URL, "tmp-scandesk-approval:" + challenge)
        with transaction.atomic():
            device, created = ScanDevice.objects.get_or_create(pk=identifier, defaults=dict(
                assessment=assessment, operator=request.user, portal=portal, label="ScanDesk workstation",
                credential_digest=bound_activation_digest(challenge, secret, origin),
                account_stamp=_digest(request.user.get_session_auth_hash()),
                expires_at=timezone.now() + timedelta(seconds=60),
            ))
            if not created:
                raise PermissionDenied
            services._audit(request.user, portal, assessment.offering, "AC_SCAN_DEVICE_REGISTERED", device)
        # This document has no external assets. Send the one-use grant only
        # as a form field to the exclusive workstation callback.
        loopback = f"http://127.0.0.1:{port}"
        nonce = secrets.token_urlsafe(16)
        response = render(request, "assessment_checking/scan_handoff.html", {
            "callback": f"{loopback}/scandesk/callback",
            "state": state, "grant": f"{identifier}.{secret}", "nonce": nonce,
        })
        response["Content-Security-Policy"] = (
            f"default-src 'none'; script-src 'nonce-{nonce}'; "
            f"form-action {loopback} 'self'; base-uri 'none'; frame-ancestors 'none'"
        )
        response["X-Frame-Options"] = "DENY"
    # Keep the browser's Origin on the POST and omit any path/query from its referrer.
    response["Referrer-Policy"] = "origin"
    return response
