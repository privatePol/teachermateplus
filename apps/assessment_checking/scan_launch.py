"""Browser approval and verifier-bound ScanDesk launch."""
import re
import secrets
import uuid
from datetime import timedelta
from urllib.parse import urlencode

from django.core import signing
from django.http import JsonResponse
from django.core.exceptions import PermissionDenied
from django.db import transaction
from django.shortcuts import get_object_or_404, render
from django.urls import reverse
from django.utils import timezone
from django.views.decorators.cache import never_cache
from django.views.decorators.csrf import csrf_exempt
from django.views.decorators.http import require_http_methods, require_POST

from . import services
from .models import CheckingAssessment, ScanDevice, ScanLaunchAttempt
from .scan_views import DIGEST, TOKEN, _api, _digest, _require_scope, bound_activation_digest, scan_origin
from .views import _portal, _render

INTENT_SALT = "assessment-checking.scandesk-intent"
APPROVAL_SALT = "assessment-checking.scandesk-approval"
RENDEZVOUS_SALT = "assessment-checking.scandesk-rendezvous"
PORT = re.compile(r"[1-9][0-9]{0,4}")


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
        response = _handoff(request, assessment, origin, port, state, challenge)
    # Keep the browser's Origin on the POST and omit any path/query from its referrer.
    response["Referrer-Policy"] = "origin"
    return response


def _handoff(request, assessment, origin, port, state, challenge):
    portal = "FACULTY"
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
    response["Referrer-Policy"] = "origin"
    return response


def connection_url(request, assessment, portal):
    if request.is_secure() and portal == "FACULTY":
        return reverse("assessment_checking_faculty:scan_connect", args=[assessment.pk])
    return ""


def _request_scope(request, assessment_id):
    if not request.is_secure() or not request.session.session_key:
        raise PermissionDenied
    tenant, campus = _portal(request, "FACULTY")
    assessment = get_object_or_404(CheckingAssessment.objects.select_related("offering"),
                                   pk=assessment_id, offering__tenant_id=tenant,
                                   offering__campus_id=campus)
    _require_scope(request.user, assessment, "FACULTY")
    return assessment, scan_origin(request)


def _rendezvous(value):
    scope, identifier, session = _load(value, RENDEZVOUS_SALT, 120)
    return scope, uuid.UUID(identifier), session


@never_cache
@require_http_methods(["GET", "POST"])
def connect(request, assessment_id):
    assessment, origin = _request_scope(request, assessment_id)
    scope = _scope(request, assessment, origin)
    session = _digest(request.session.session_key)
    ticket = request.POST.get("ticket", "")
    if request.method == "POST":
        expected, identifier, session_digest = _rendezvous(ticket)
        if expected != scope or session != session_digest:
            raise PermissionDenied
        with transaction.atomic():
            attempt = ScanLaunchAttempt.objects.select_for_update().filter(
                pk=identifier, expires_at__gt=timezone.now(), consumed_at__isnull=True,
            ).first()
            if attempt is None:
                raise PermissionDenied
            response = _handoff(request, assessment, origin, attempt.port, attempt.state, attempt.challenge)
            attempt.consumed_at = timezone.now()
            attempt.save(update_fields=["consumed_at"])
        return response

    ticket = signing.dumps([scope, str(uuid.uuid4()), session], salt=RENDEZVOUS_SALT)
    query = urlencode(dict(origin=origin, assessment=assessment.pk, operator=request.user.pk,
                           tenant=scope[3], campus=scope[4], intent=ticket))
    response = _render(request, "scan_connect", "FACULTY", assessment=assessment,
                       launch="tmp-scandesk://open?" + query, ticket=ticket,
                       poll_url=reverse("assessment_checking_faculty:scan_connect_poll", args=[assessment.pk]))
    response["X-Frame-Options"] = "DENY"
    return response


@never_cache
@require_POST
def connect_poll(request, assessment_id):
    assessment, origin = _request_scope(request, assessment_id)
    scope, identifier, session = _rendezvous(request.POST.get("ticket", ""))
    if scope != _scope(request, assessment, origin) or session != _digest(request.session.session_key):
        raise PermissionDenied
    ready = ScanLaunchAttempt.objects.filter(
        pk=identifier, expires_at__gt=timezone.now(), consumed_at__isnull=True,
    ).exists()
    return JsonResponse({"ready": ready})


@csrf_exempt
@require_POST
@_api
def announce(request):
    length = request.META.get("CONTENT_LENGTH", "")
    if not re.fullmatch(r"[0-9]{1,4}", length) or not 1 <= int(length) <= 4096:
        raise PermissionDenied
    scope, identifier, _ = _rendezvous(request.POST.get("ticket", ""))
    if scope[0] != scan_origin(request):
        raise PermissionDenied
    port, state, challenge = _callback(request.POST)
    now = timezone.now()
    # Limit pruning work per request. Retain consumed tickets beyond the
    # signed ticket lifetime so replay cannot recreate a rendezvous.
    stale = list(ScanLaunchAttempt.objects.filter(expires_at__lt=now - timedelta(minutes=3))
                 .values_list("pk", flat=True)[:20])
    if stale:
        ScanLaunchAttempt.objects.filter(pk__in=stale).delete()
    attempt, created = ScanLaunchAttempt.objects.get_or_create(pk=identifier, defaults={
        "port": int(port), "state": state, "challenge": challenge,
        "expires_at": now + timedelta(seconds=120),
    })
    if not created and (attempt.consumed_at or attempt.expires_at <= now or
                        (attempt.port, attempt.state, attempt.challenge) != (int(port), state, challenge)):
        raise PermissionDenied
    return JsonResponse({"waiting": True})
