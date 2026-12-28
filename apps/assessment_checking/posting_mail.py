"""Use TMP's notification queue and bounded pre-send retry policy."""
from urllib.parse import urlsplit

from django.conf import settings
from django.core.exceptions import PermissionDenied
from django.core.mail import EmailMessage
from django.db import transaction
from django.db.models import CharField, Exists, OuterRef, Value
from django.db.models.functions import Cast, Replace
from django.urls import reverse
from django.utils import timezone

from apps.notifications.contribution_reminders import ContributionDeadlineReminderService as RetryPolicy
from apps.notifications.models import NotificationQueue as Queue

from .models import GradePosting
from .posting import authority

REFERENCE = "AC_GRADE_POSTED"


def enqueue(posting):
    assessment = posting.assessment
    path = reverse("assessment_checking_faculty:post_scores", args=[assessment.pk])
    return Queue.objects.get_or_create(
        recipient_user=posting.actor, channel=Queue.Channel.EMAIL, reference_type=REFERENCE,
        reference_id=posting.pk.hex, scheduled_at=posting.created_at,
        defaults=dict(
            tenant_id=assessment.scope_snapshot["tenant_id"], campus_id=assessment.scope_snapshot["campus_id"],
            subject="TeacherMate+ Grade Book posting summary",
            body=(f"{assessment.title} · {assessment.offering.course}\n"
                  f"Posted: {posting.posted}. Excluded (including pending): {posting.excluded}. "
                  f"Existing-score conflicts: {posting.conflicts}.\n"),
            metadata_json={"path": f"{path}?receipt={posting.pk}", "attempts": 0},
        ),
    )[0]


def dispatch(pk):
    with transaction.atomic():
        row = Queue.objects.select_for_update().filter(pk=pk, reference_type=REFERENCE,
                                                       status=Queue.Status.PENDING, channel=Queue.Channel.EMAIL).first()
        if not row:
            return
        meta = row.metadata_json
        meta["attempts"] += 1
        try:
            batch = GradePosting.objects.select_related("actor", "assessment__offering").get(
                pk=row.reference_id, actor_id=row.recipient_user_id, assessment__offering__tenant_id=row.tenant_id,
                assessment__offering__campus_id=row.campus_id, created_at=row.scheduled_at,
            )
            authority(batch.actor, batch.assessment)
            email, error = RetryPolicy._valid_email(batch.actor.email)
            base = (getattr(settings, "FACULTY_PORTAL_BASE_URL", "") or getattr(settings, "SITE_URL", "")).rstrip("/")
            url = urlsplit(base)
            if error or url.scheme != "https" or not url.hostname or url.username or url.password or url.query or url.fragment:
                raise ValueError
            message = EmailMessage(row.subject, row.body + base + meta["path"], to=[email])
        except PermissionDenied:
            row.status = Queue.Status.CANCELLED
            meta["state"] = "ACCESS_REVOKED"
        except (ValueError, GradePosting.DoesNotExist):
            meta["state"] = "FAILED_PRE_SEND"
            if meta["attempts"] >= RetryPolicy.MAX_PRE_SEND_ATTEMPTS:
                row.status = Queue.Status.FAILED
        else:
            # Persist the claim before SMTP. An interrupted send is never automatically repeated.
            row.status = Queue.Status.FAILED
            meta["state"] = "DISPATCHING"
        row.save(update_fields=["metadata_json", "status", "updated_at"])
    if meta["state"] != "DISPATCHING":
        return
    try:
        if message.send(fail_silently=False) != 1:
            raise RuntimeError
    except Exception:
        meta["state"] = "UNCERTAIN"
    else:
        meta["state"] = "SENT"
        row.status = Queue.Status.SENT
        row.sent_at = timezone.now()
    row.save(update_fields=["metadata_json", "status", "sent_at", "updated_at"])


def process(limit=100):
    # Recover from an interrupted on_commit callback without replaying sent mail.
    queue = Queue.objects.filter(reference_type=REFERENCE, channel=Queue.Channel.EMAIL)
    missing = GradePosting.objects.alias(
        ref=Replace(Cast("pk", CharField(max_length=36)), Value("-"), Value("")),
    ).filter(~Exists(queue.filter(reference_id=OuterRef("ref"))))
    for batch in missing.order_by("created_at")[:limit]:
        enqueue(batch)
    for pk in queue.filter(status=Queue.Status.PENDING).order_by("pk").values_list("pk", flat=True)[:limit]:
        dispatch(pk)
