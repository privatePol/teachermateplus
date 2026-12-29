"""Persistent ScanDesk authorization and image receipts."""
import uuid

from django.conf import settings
from django.core.exceptions import ValidationError
from django.db import models
from django.utils import timezone

from .immutability import ImmutableEvidence, ImmutableQuerySet


class ScanDevice(models.Model):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    assessment = models.ForeignKey("assessment_checking.CheckingAssessment", on_delete=models.PROTECT)
    operator = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT)
    portal = models.CharField(max_length=7)
    label = models.CharField(max_length=80)
    credential_digest = models.CharField(max_length=64)
    account_stamp = models.CharField(max_length=64)
    expires_at = models.DateTimeField()
    activated_at = models.DateTimeField(null=True)
    revoked_at = models.DateTimeField(null=True)
    activation_origin = models.CharField(max_length=255, blank=True)


class ScanLaunchAttempt(models.Model):
    """Short-lived rendezvous for the original browser and the native listener."""

    id = models.UUIDField(primary_key=True, editable=False)
    challenge = models.CharField(max_length=64)
    state = models.CharField(max_length=43)
    port = models.PositiveIntegerField()
    expires_at = models.DateTimeField(db_index=True)
    consumed_at = models.DateTimeField(null=True)



class ScanBatch(ImmutableEvidence):
    id = models.UUIDField(primary_key=True, editable=False)
    assessment = models.ForeignKey("assessment_checking.CheckingAssessment", on_delete=models.PROTECT)
    operator = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT)
    created_at = models.DateTimeField(auto_now_add=True)


class ReceiptQuerySet(ImmutableQuerySet):
    def bulk_create(self, objs, *args, **kwargs):
        objs = list(objs)
        if any(obj.stored_at is not None for obj in objs):
            raise ValidationError("Use the authorized storage finalization service.")
        return super().bulk_create(objs, *args, **kwargs)


class ScanReceipt(ImmutableEvidence):
    page_id = models.UUIDField(primary_key=True, editable=False)
    id = models.UUIDField(default=uuid.uuid4, editable=False, unique=True)
    batch = models.ForeignKey(ScanBatch, on_delete=models.PROTECT)
    device = models.ForeignKey(ScanDevice, on_delete=models.PROTECT)
    sequence = models.PositiveIntegerField()
    replaces = models.OneToOneField("self", on_delete=models.PROTECT, null=True, related_name="replacement")
    sha256 = models.CharField(max_length=64)
    byte_count = models.PositiveIntegerField()
    stored_at = models.DateTimeField(null=True)

    objects = ReceiptQuerySet.as_manager()

    def save_base(self, *args, **kwargs):
        if self.stored_at is not None:
            raise ValidationError("Use the authorized storage finalization service.")
        return super().save_base(*args, **kwargs)

    def _finalize_storage(self):
        """Called only after verified persistence under the receipt row lock."""
        if self._state.adding or self.stored_at is not None:
            raise ValidationError("Receipt is already finalized or unavailable.")
        timestamp = timezone.now()
        pending = type(self).objects.using(self._state.db).filter(pk=self.pk, stored_at__isnull=True)
        if models.QuerySet.update(pending, stored_at=timestamp) != 1:
            raise ValidationError("Receipt is already finalized or unavailable.")
        self.stored_at = timestamp


class ScanPage(ImmutableEvidence):
    """A physical image identity shared by both intake paths."""
    id = models.UUIDField(primary_key=True, editable=False)
    batch = models.ForeignKey(ScanBatch, on_delete=models.PROTECT)
    sequence = models.PositiveIntegerField()
    replaces = models.OneToOneField("self", on_delete=models.PROTECT, null=True, related_name="replacement")
    sha256 = models.CharField(max_length=64)
    byte_count = models.PositiveIntegerField()
    root_marker = models.PositiveSmallIntegerField(null=True)

    class Meta(ImmutableEvidence.Meta):
        constraints = [
            models.UniqueConstraint(fields=["batch", "sequence", "root_marker"], name="ac_page_root_slot"),
            models.CheckConstraint(condition=(models.Q(root_marker=1, root_marker__isnull=False, replaces__isnull=True)
                                              | models.Q(root_marker__isnull=True, replaces__isnull=False)),
                                   name="ac_page_root_marker"),
        ]


class ScanCapture(ImmutableEvidence):
    """Credential-bound provenance and workstation-reported time for a physical page."""

    page = models.OneToOneField(ScanPage, primary_key=True, on_delete=models.PROTECT)
    device = models.ForeignKey(ScanDevice, on_delete=models.PROTECT)
    captured_at = models.DateTimeField()
