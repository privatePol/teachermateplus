"""CML submission outbox. Only create_request enqueues; workers never backfill requests."""
from datetime import timedelta
from io import BufferedReader, RawIOBase
from time import monotonic
from types import SimpleNamespace
from urllib.parse import urlencode, urlsplit
from uuid import uuid4

from django.conf import settings
from django.core.exceptions import ValidationError
from django.core.mail import EmailMultiAlternatives, get_connection
from django.core.mail.backends.console import EmailBackend as ConsoleBackend
from django.core.mail.backends.smtp import EmailBackend as SMTPBackend
from django.core.mail.message import sanitize_address
from django.core.validators import validate_email
from django.db.models import F, Q
from django.template.loader import render_to_string
from django.urls import reverse
from django.utils import timezone

from apps.core.services.email_assets import attach_logo_for_src, build_email_logo_context, format_email_subject
from apps.core.services.features import FeatureSettingsService
from apps.core.services.permissions import PermissionService
from apps.core.services.scope import ScopeService
from apps.enrollment.models import ClassListChangeEmailDelivery as Delivery, ClassListChangeRequest
from apps.rbac.models import UserRole


class _DispatchStopped(Exception):
    def __init__(self, reason):
        self.reason = reason


class _LeaseSocketReader(RawIOBase):
    def __init__(self, sock):
        self.sock = sock

    def readable(self):
        return True

    def readinto(self, buffer):
        return self.sock.recv_into(buffer)


class _LeaseSocket:
    """Bound every SMTP read/write by one deadline, including multiline replies.

    Socket timeouts alone reset on successive SMTP operations. A buffered reader
    over our readinto (rather than the underlying socket.makefile) keeps the same
    total deadline during slow/drip-fed multiline responses, also over TLS.
    """

    def __init__(self, sock, *, deadline, timeout, renew):
        self.sock, self.deadline, self.timeout, self.renew = sock, deadline, timeout, renew

    def _remaining(self):
        remaining = self.deadline - monotonic()
        if remaining <= 0:
            raise TimeoutError("CML transport deadline exceeded")
        return remaining

    def sendall(self, data):
        remaining_data = memoryview(data)
        while remaining_data:
            self._remaining()
            self.renew()  # Atomic token/expiry validation before each SMTP write.
            self.sock.settimeout(min(self.timeout, self._remaining()))
            sent = self.sock.send(remaining_data)
            if not sent:
                raise ConnectionError("CML transport closed")
            remaining_data = remaining_data[sent:]

    def recv_into(self, buffer):
        self.sock.settimeout(min(self.timeout, self._remaining()))
        return self.sock.recv_into(buffer)

    def makefile(self, mode):
        if mode != "rb":
            raise ValueError("CML SMTP reader requires binary mode")
        return BufferedReader(_LeaseSocketReader(self))

    def close(self):
        self.sock.close()


class _LeaseSMTPTransport:
    """Use the configured Django SMTP connection without a DB lock across SMTP."""

    def __init__(self, backend, *, authorize, renew, budget, timeout):
        self.backend, self.authorize, self.renew = backend, authorize, renew
        self.budget, self.timeout = budget, timeout

    def send_messages(self, messages):
        sent = 0
        with self.backend._lock:
            try:
                for message in messages:
                    encoding = message.encoding or settings.DEFAULT_CHARSET
                    sender = sanitize_address(message.from_email, encoding)
                    recipients = [sanitize_address(addr, encoding) for addr in message.recipients()]
                    # Serialize MIME/attachments before granting permission to send.
                    payload = message.message().as_bytes(linesep="\r\n")
                    self.authorize()
                    deadline = monotonic() + self.budget
                    self.backend.open()  # DNS/TLS/auth may take multiple socket timeouts.
                    self.authorize()  # Setup must not carry expired/replaced authority into DATA.
                    smtp = self.backend.connection
                    if not smtp:
                        return sent
                    guarded = _LeaseSocket(smtp.sock, deadline=deadline, timeout=self.timeout, renew=self.renew)
                    guarded._remaining()  # Reject setup that already exhausted the total budget.
                    if smtp.file:
                        smtp.file.close()
                    smtp.file = None
                    smtp.sock = guarded
                    smtp.sendmail(sender, recipients, payload)
                    sent += 1
            finally:
                if self.backend.connection:
                    # Close without QUIT: no extra network wait after DATA acceptance,
                    # and a timed-out/lost owner must not issue another SMTP command.
                    self.backend.connection.close()
                    self.backend.connection = None
        return sent


class ClassListChangeNotificationService:
    MAX_ATTEMPTS = 5
    LEASE = timedelta(minutes=5)
    TIMEOUT = 10
    TRANSPORT_BUDGET = 60  # Total SMTP message I/O budget, strictly shorter than LEASE.

    @staticmethod
    def normalized_email(user):
        email = (user.email or "").strip().lower()
        try:
            validate_email(email)
        except ValidationError:
            return ""
        return email

    @staticmethod
    def campus_admin_assignments(request_obj):
        # NULL coverage follows PermissionService conventions, then actual scope
        # and the review-page selector must independently establish visibility.
        return UserRole.objects.filter(
            is_active=True, role__is_active=True, role__code="CAMPUS_ADMIN", user__is_active=True,
        ).filter(Q(tenant_id=request_obj.tenant_id) | Q(tenant__isnull=True)).filter(
            Q(campus_id=request_obj.campus_id) | Q(campus__isnull=True))

    @classmethod
    def eligible(cls, request_obj, user):
        from apps.admin_portal.services import AdminScopeService

        if not user.is_active or not cls.normalized_email(user):
            return False
        if not cls.campus_admin_assignments(request_obj).filter(user_id=user.pk).exists():
            return False
        for code in ("admin_portal.access", "class_list_change_requests.view", "class_list_change_requests.review"):
            if not PermissionService.has_permission(
                user, code, tenant_id=request_obj.tenant_id, campus_id=request_obj.campus_id,
            ):
                return False
        scope = ScopeService.build_scope(user, tenant_id=request_obj.tenant_id, campus_id=request_obj.campus_id)
        if scope["tenant_id"] != request_obj.tenant_id or scope["campus_id"] != request_obj.campus_id:
            return False
        return AdminScopeService.scoped_class_list_change_requests(SimpleNamespace(user=user, scope=scope)).filter(
            pk=request_obj.pk, tenant_id=request_obj.tenant_id, campus_id=request_obj.campus_id,
        ).exists()

    @classmethod
    def recipients(cls, request_obj):
        from django.contrib.auth import get_user_model

        candidates = get_user_model().objects.filter(
            pk__in=cls.campus_admin_assignments(request_obj).values("user_id"), is_active=True,
        ).order_by("pk")
        seen = set()
        for user in candidates:
            email = cls.normalized_email(user)
            if email in seen or not cls.eligible(request_obj, user):
                continue
            seen.add(email)
            yield user, email

    @staticmethod
    def scope_consistent(request_obj):
        offering = request_obj.offering
        if (offering.tenant_id, offering.campus_id) != (request_obj.tenant_id, request_obj.campus_id):
            return False
        for item in request_obj.items.select_related("student", "enrollment"):
            if item.student_id and (item.student.tenant_id, item.student.campus_id) != (
                request_obj.tenant_id, request_obj.campus_id,
            ):
                return False
            if item.enrollment_id and (
                item.enrollment.course_offering_id != offering.pk
                or item.enrollment.tenant_id != request_obj.tenant_id
                or item.enrollment.campus_id != request_obj.campus_id
            ):
                return False
        return True

    @classmethod
    def submission_context(cls, request_obj, *, manual_student_name="", manual_student_number=""):
        offering = request_obj.offering
        students = []
        for item in request_obj.items.select_related("student").order_by("id"):
            if item.student_id:
                student = item.student
                given_names = " ".join(part for part in (student.first_name, student.middle_name) if part)
                name = ", ".join(part for part in (student.last_name, given_names) if part)
                number = student.student_no
            else:
                # The legacy item may substitute the number for a missing name;
                # retain the actual supplied fields rather than invent a name.
                name, number = manual_student_name, manual_student_number
            students.append({"number": (number or "").strip(), "name": (name or "").strip(),
                             "manual": not bool(item.student_id)})
        return {
            "request_id": request_obj.pk,
            "campus_name": request_obj.campus.name or request_obj.campus.code,
            "faculty_name": request_obj.faculty_requester.full_name,
            "faculty_email": request_obj.faculty_requester.email,
            "course_code": offering.course.code, "course_title": offering.course.title,
            "section_code": offering.section.code, "section_name": offering.section.name,
            "academic_year": offering.academic_year.name or offering.academic_year.code,
            "term_code": offering.term.code, "term_name": offering.term.name,
            "request_type": request_obj.get_request_type_display(),
            "submission_status": request_obj.get_status_display(),
            "remarks": request_obj.remarks, "students": students,
        }

    @classmethod
    def queue_submission(cls, request_obj, **manual_reference):
        # Runs inside create_request's transaction after every item was created.
        # No callback sends SMTP in the submitting HTTP process.
        if not FeatureSettingsService.is_cml_change_request_email_enabled(tenant_id=request_obj.tenant_id):
            return
        if not cls.scope_consistent(request_obj):
            return
        context = cls.submission_context(request_obj, **manual_reference)
        for user, email in cls.recipients(request_obj):
            Delivery.objects.get_or_create(
                request=request_obj, event=Delivery.Event.SUBMITTED, recipient=user,
                defaults={"recipient_email": email, "tenant_id": request_obj.tenant_id,
                          "campus_id": request_obj.campus_id, "submission_context": context},
            )

    @staticmethod
    def review_url(request_obj):
        base = (getattr(settings, "SITE_URL", "") or "").strip().rstrip("/")
        parsed = urlsplit(base)
        if (parsed.scheme not in {"http", "https"} or not parsed.hostname
                or parsed.username or parsed.password or parsed.query or parsed.fragment):
            raise ValueError("Application URL is not configured")
        path = reverse("admin_portal:class_list_change_request_review", kwargs={"request_id": request_obj.pk})
        query = urlencode({"scope_tenant_id": request_obj.tenant_id, "scope_campus_id": request_obj.campus_id})
        return f"{base}{path}?{query}"

    @classmethod
    def build_message(cls, row):
        context = {**row.submission_context, "review_url": cls.review_url(row.request)}
        context["subject_message"] = f"Class List Change Request #{row.request_id}"
        subject = format_email_subject(
            f"Class List Change Request #{row.request_id} - {context['campus_name']} - {context['request_type']}",
        )
        message = EmailMultiAlternatives(subject=subject, body="", from_email=settings.DEFAULT_FROM_EMAIL,
                                         to=[row.recipient_email])
        logo = build_email_logo_context(filename="ncba-logo.png", cid="ncba-logo",
            external_url=getattr(settings, "EMAIL_SCHOOL_LOGO_URL", ""),
            configured_path=getattr(settings, "EMAIL_SCHOOL_LOGO_PATH", ""))
        context.update(logo)
        attach_logo_for_src(message, src=logo["email_logo_src"], filename="ncba-logo.png", cid="ncba-logo",
                            configured_path=getattr(settings, "EMAIL_SCHOOL_LOGO_PATH", ""))
        message.body = render_to_string("enrollment/emails/class_list_change_submitted.txt", context)
        message.attach_alternative(render_to_string("enrollment/emails/class_list_change_submitted.html", context),
                                   "text/html")
        return message

    @classmethod
    def claim(cls, pk, *, now):
        available = Q(status__in=[Delivery.Status.PENDING, Delivery.Status.FAILED]) & (
            Q(next_attempt_at__isnull=True) | Q(next_attempt_at__lte=now))
        available |= Q(status=Delivery.Status.PROCESSING, claimed_until__lte=now)
        token = uuid4()
        updated = Delivery.objects.filter(pk=pk, attempt_count__lt=cls.MAX_ATTEMPTS).filter(available).update(
            status=Delivery.Status.PROCESSING, claim_token=token, claimed_until=now + cls.LEASE,
            attempt_count=F("attempt_count") + 1, last_attempt_at=now, outcome_code="", updated_at=now,
        )
        return token if updated else None

    @classmethod
    def preflight(cls, pk, token, *, now):
        row = Delivery.objects.select_related("recipient", "request", "request__offering").get(pk=pk)
        if row.status != Delivery.Status.PROCESSING or row.claim_token != token or row.claimed_until <= now:
            return None, "claim_lost"
        if not FeatureSettingsService.is_cml_change_request_email_enabled(tenant_id=row.tenant_id):
            return None, "feature_disabled"
        request_obj = row.request
        if (row.tenant_id, row.campus_id) != (request_obj.tenant_id, request_obj.campus_id):
            return None, "scope_mismatch"
        if row.event != Delivery.Event.SUBMITTED or row.submission_context.get("request_id") != request_obj.pk:
            return None, "event_mismatch"
        if request_obj.status != ClassListChangeRequest.Status.PENDING:
            return None, "request_not_pending"
        if not cls.scope_consistent(request_obj) or not cls.eligible(request_obj, row.recipient):
            return None, "recipient_ineligible"
        if cls.normalized_email(row.recipient) != row.recipient_email:
            return None, "email_identity_changed"
        return row, ""

    @classmethod
    def renew_claim(cls, pk, token, *, now):
        # One conditional UPDATE, not a SELECT followed by an unconditional write.
        # An expired token, replacement owner or terminal SENT row cannot be revived.
        return bool(Delivery.objects.filter(
            pk=pk, status=Delivery.Status.PROCESSING, claim_token=token, claimed_until__gt=now,
        ).update(claimed_until=now + cls.LEASE, updated_at=now))

    @classmethod
    def authorize_transport(cls, pk, token, *, clock):
        row, reason = cls.preflight(pk, token, now=clock())
        if not row:
            raise _DispatchStopped(reason)
        if not cls.renew_claim(pk, token, now=clock()):
            raise _DispatchStopped("claim_lost")

    @classmethod
    def dispatch(cls, *, limit=100, now=None):
        fixed_now = now
        now = now or timezone.now()
        # A worker may die on its final attempt. Expired ownership is reclaimable
        # until the bounded attempt budget is exhausted; never touch active owners.
        Delivery.objects.filter(status=Delivery.Status.PROCESSING, claimed_until__lte=now,
                                attempt_count__gte=cls.MAX_ATTEMPTS).update(
            status=Delivery.Status.FAILED, claim_token=None, claimed_until=None,
            outcome_code="retry_exhausted", updated_at=now,
        )
        due = Q(status__in=[Delivery.Status.PENDING, Delivery.Status.FAILED]) & (
            Q(next_attempt_at__isnull=True) | Q(next_attempt_at__lte=now))
        due |= Q(status=Delivery.Status.PROCESSING, claimed_until__lte=now)
        candidates = Delivery.objects.filter(due, attempt_count__lt=cls.MAX_ATTEMPTS).order_by("created_at", "pk")
        counts = {"sent": 0, "failed": 0, "skipped": 0, "paused": 0}
        # Disabled tenants do not consume attempts or starve enabled tenants.
        enabled = {}
        pks = []
        for pk, tenant_id in candidates.values_list("pk", "tenant_id").iterator():
            if tenant_id not in enabled:
                enabled[tenant_id] = FeatureSettingsService.is_cml_change_request_email_enabled(tenant_id=tenant_id)
            if not enabled[tenant_id]:
                counts["paused"] += 1
                continue
            pks.append(pk)
            if len(pks) >= limit:
                break
        for pk in pks:
            token = cls.claim(pk, now=fixed_now or timezone.now())
            if not token:
                continue
            row = None
            try:
                row, reason = cls.preflight(pk, token, now=fixed_now or timezone.now())
                if reason == "claim_lost":
                    continue
                status = Delivery.Status.SKIPPED
                if reason == "feature_disabled":
                    status = Delivery.Status.PENDING
                elif row:
                    message = cls.build_message(row)
                    message.connection = get_connection(fail_silently=False, timeout=cls.TIMEOUT)
                    if isinstance(message.connection, ConsoleBackend):
                        status, reason = Delivery.Status.FAILED, "unsafe_console_backend"
                    else:
                        clock = lambda: fixed_now or timezone.now()
                        def renew():
                            if not cls.renew_claim(pk, token, now=clock()):
                                raise _DispatchStopped("claim_lost")
                        authorize = lambda: cls.authorize_transport(pk, token, clock=clock)
                        if isinstance(message.connection, SMTPBackend):
                            message.connection = _LeaseSMTPTransport(
                                message.connection, authorize=authorize, renew=renew,
                                budget=cls.TRANSPORT_BUDGET, timeout=cls.TIMEOUT,
                            )
                        else:
                            authorize()  # Locmem/mocked backends still fence after preparation.
                        accepted = message.send(fail_silently=False)
                        status = Delivery.Status.SENT if accepted else Delivery.Status.FAILED
                        reason = "backend_accepted" if accepted else "backend_not_accepted"
            except _DispatchStopped as exc:
                if exc.reason == "claim_lost":
                    continue  # Never change the replacement owner's state.
                reason = exc.reason
                status = Delivery.Status.PENDING if reason == "feature_disabled" else Delivery.Status.SKIPPED
            except Exception:
                # Never persist raw SMTP/SQL exceptions, addresses or student data
                # into operational logs. Body data stays in this scoped outbox.
                status, reason = Delivery.Status.FAILED, "email_or_preflight_failed"
            finished = fixed_now or timezone.now()
            attempt = Delivery.objects.only("attempt_count").get(pk=pk).attempt_count
            updates = {"status": status, "outcome_code": reason, "claim_token": None, "claimed_until": None,
                       "updated_at": finished, "sent_at": finished if status == Delivery.Status.SENT else None,
                       "next_attempt_at": (finished + timedelta(minutes=min(2 ** (attempt - 1), 8))
                                           if status == Delivery.Status.FAILED and attempt < cls.MAX_ATTEMPTS else None)}
            if reason == "feature_disabled":
                updates["attempt_count"] = F("attempt_count") - 1
            updated = Delivery.objects.filter(pk=pk, claim_token=token, status=Delivery.Status.PROCESSING,
                                               claimed_until__gt=finished).update(**updates)
            if updated:
                key = "paused" if reason == "feature_disabled" else {
                    Delivery.Status.SENT: "sent", Delivery.Status.FAILED: "failed", Delivery.Status.SKIPPED: "skipped",
                }[status]
                counts[key] += 1
        return counts
