import uuid

from django.conf import settings
from django.core.exceptions import ValidationError
from django.db import models

from apps.core.models import TimeStampedModel

from .immutability import ImmutableEvidence, ImmutableQuerySet
from .scan_models import ScanBatch, ScanCapture, ScanDevice, ScanLaunchAttempt, ScanPage, ScanReceipt  # noqa: F401


class ImmutableRecord(ImmutableEvidence, TimeStampedModel):
    class Meta(ImmutableEvidence.Meta):
        abstract = True


class CheckingAssessment(ImmutableRecord):
    class Kind(models.TextChoices):
        STANDALONE = "STANDALONE", "Standalone"
        DEPARTMENTAL = "DEPARTMENTAL", "Departmental"
        STANDARDIZED = "STANDARDIZED", "Standardized"

    offering = models.ForeignKey("academics.CourseOffering", on_delete=models.PROTECT)
    # Preserve the exact academic identity even if offering administration changes later.
    scope_snapshot = models.JSONField()
    title = models.CharField(max_length=160)
    kind = models.CharField(max_length=16, choices=Kind.choices)
    question_count = models.PositiveSmallIntegerField()
    generation_revision = models.ForeignKey(
        "departmental_exams.ExamGenerationRevision", on_delete=models.PROTECT, null=True, blank=True
    )
    grade_activity = models.OneToOneField(
        "grading.GradeActivity", on_delete=models.PROTECT, null=True, blank=True, related_name="paper_checking",
    )
    grade_period = models.ForeignKey(
        "grading.GradingTemplatePeriod", on_delete=models.PROTECT, null=True, blank=True,
    )
    print_release = models.ForeignKey(
        "departmental_exams.QuestionnairePrintRelease", on_delete=models.PROTECT, null=True, blank=True
    )
    registered_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT)

    class Meta(ImmutableRecord.Meta):
        constraints = [
            models.CheckConstraint(condition=models.Q(question_count__range=(1, 75)), name="ck_ac_question_count"),
            models.CheckConstraint(
                condition=(
                    models.Q(kind="STANDALONE", generation_revision__isnull=True, print_release__isnull=True)
                    | models.Q(kind__in=["DEPARTMENTAL", "STANDARDIZED"], generation_revision__isnull=False,
                               print_release__isnull=False)
                ),
                name="ck_ac_generated_binding",
            ),
            models.UniqueConstraint(fields=["offering", "generation_revision"], name="uq_ac_offering_revision"),
            models.CheckConstraint(
                condition=(models.Q(grade_activity__isnull=True, grade_period__isnull=True)
                           | models.Q(kind="STANDALONE", grade_activity__isnull=False, grade_period__isnull=False)),
                name="ck_ac_grade_activity_period",
            ),
        ]

    def __str__(self):
        return self.title


class AssessmentSitting(ImmutableRecord):
    class Kind(models.TextChoices):
        REGULAR = "REGULAR", "Regular"
        SPECIAL = "SPECIAL", "Special / makeup"

    assessment = models.ForeignKey(CheckingAssessment, on_delete=models.PROTECT, related_name="sittings")
    kind = models.CharField(max_length=8, choices=Kind.choices)
    number = models.PositiveIntegerField()
    label = models.CharField(max_length=100)
    created_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT)

    class Meta(ImmutableRecord.Meta):
        constraints = [
            models.UniqueConstraint(fields=["assessment", "number"], name="uq_ac_sitting_number"),
            models.CheckConstraint(
                condition=models.Q(kind="REGULAR", number=1) | models.Q(kind="SPECIAL", number__gt=1),
                name="ck_ac_sitting_kind",
            ),
        ]


class AnswerKeyVersion(ImmutableRecord):
    assessment = models.ForeignKey(CheckingAssessment, on_delete=models.PROTECT, related_name="keys")
    set_code = models.CharField(max_length=32, blank=True)
    version = models.PositiveIntegerField()
    answers = models.JSONField()
    generated_set = models.ForeignKey(
        "departmental_exams.GeneratedExamSet", on_delete=models.PROTECT, null=True, blank=True
    )
    created_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT)

    class Meta(ImmutableRecord.Meta):
        constraints = [
            models.UniqueConstraint(fields=["assessment", "set_code", "version"], name="uq_ac_key_version"),
            models.CheckConstraint(condition=models.Q(version__gte=1), name="ck_ac_key_version"),
        ]


class AnswerSheetIssueQuerySet(ImmutableQuerySet):
    def _retire_active(self, *, issue_id, status, actor, timestamp, reason):
        if status not in {self.model.Status.SUPERSEDED, self.model.Status.VOID}:
            raise ValidationError("An issued sheet may only be retired.")
        active = self.filter(pk=issue_id, status=self.model.Status.ACTIVE, active_marker=1)
        return models.QuerySet.update(
            active, status=status, active_marker=None, retired_at=timestamp, retired_by=actor,
            retirement_reason=reason, updated_at=timestamp,
        )


class AnswerSheetIssue(ImmutableRecord):
    class Status(models.TextChoices):
        ACTIVE = "ACTIVE", "Active"
        SUPERSEDED = "SUPERSEDED", "Superseded"
        VOID = "VOID", "Void"

    sitting = models.ForeignKey(AssessmentSitting, on_delete=models.PROTECT, related_name="issues")
    enrollment = models.ForeignKey("enrollment.Enrollment", on_delete=models.PROTECT)
    student = models.ForeignKey("students.Student", on_delete=models.PROTECT)
    personalized_assignment = models.ForeignKey(
        "departmental_exams.PersonalizedAnswerSheetAssignment", on_delete=models.PROTECT, null=True, blank=True
    )
    answer_key = models.ForeignKey(AnswerKeyVersion, on_delete=models.PROTECT)
    public_id = models.UUIDField(default=uuid.uuid4, unique=True, editable=False)
    attempt = models.PositiveIntegerField()
    layout_version = models.CharField(max_length=48)
    issued_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT)
    supersedes = models.OneToOneField("self", on_delete=models.PROTECT, null=True, blank=True, related_name="replacement")
    issuance_reason = models.CharField(max_length=250, blank=True)
    status = models.CharField(max_length=12, choices=Status.choices, default=Status.ACTIVE)
    active_marker = models.PositiveSmallIntegerField(default=1, null=True, blank=True)
    retired_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.PROTECT, null=True, blank=True, related_name="+"
    )
    retired_at = models.DateTimeField(null=True, blank=True)
    retirement_reason = models.CharField(max_length=250, blank=True)
    objects = AnswerSheetIssueQuerySet.as_manager()

    class Meta(ImmutableRecord.Meta):
        constraints = [
            models.UniqueConstraint(fields=["sitting", "enrollment", "attempt"], name="uq_ac_issue_attempt"),
            models.UniqueConstraint(fields=["sitting", "enrollment", "active_marker"], name="uq_ac_issue_active"),
            models.CheckConstraint(condition=models.Q(attempt__gte=1), name="ck_ac_issue_attempt"),
            models.CheckConstraint(
                condition=(
                    models.Q(status="ACTIVE", active_marker=1, active_marker__isnull=False,
                             retired_at__isnull=True, retired_by__isnull=True)
                    | models.Q(status__in=["SUPERSEDED", "VOID"], active_marker__isnull=True,
                               retired_at__isnull=False, retired_by__isnull=False)
                ),
                name="ck_ac_issue_status",
            ),
        ]

class ScanResult(ImmutableRecord):
    """Original client observations and the server-resolved issuance. No scores."""

    id = models.UUIDField(primary_key=True, editable=False)
    page_id = models.UUIDField(db_index=True, editable=False)
    batch = models.ForeignKey(ScanBatch, on_delete=models.PROTECT)
    device = models.ForeignKey(ScanDevice, on_delete=models.PROTECT)
    issue = models.ForeignKey(AnswerSheetIssue, on_delete=models.PROTECT)
    sequence = models.PositiveIntegerField()
    replaces = models.OneToOneField("self", on_delete=models.PROTECT, null=True, related_name="replacement")
    rerun_of = models.ForeignKey("self", on_delete=models.PROTECT, null=True, related_name="reruns")
    payload = models.JSONField()
    payload_sha256 = models.CharField(max_length=64)
    review_required = models.BooleanField()

    class Meta(ImmutableRecord.Meta):
        indexes = [models.Index(fields=["batch", "sequence"], name="ac_result_batch_slot")]


class ScanReviewRevision(ImmutableRecord):
    """Faculty-confirmed observations, retained separately from recognition."""

    result = models.ForeignKey(ScanResult, on_delete=models.PROTECT, related_name="review_revisions")
    number = models.PositiveIntegerField()
    actor = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT)
    reason = models.CharField(max_length=250)
    answers = models.CharField(max_length=75)
    unresolved_count = models.PositiveSmallIntegerField()
    capture_recovery_confirmed = models.BooleanField(default=False, db_default=False)

    class Meta(ImmutableRecord.Meta):
        constraints = [
            models.UniqueConstraint(fields=["result", "number"], name="uq_ac_scan_review_revision"),
            models.CheckConstraint(
                condition=models.Q(capture_recovery_confirmed=False) | models.Q(unresolved_count=0),
                name="ac_recovered_capture_resolved",
            ),
        ]


class GradePosting(ImmutableRecord):
    """One signed faculty confirmation, also the durable summary notification intent."""

    id = models.UUIDField(primary_key=True, editable=False)
    actor = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT)
    assessment = models.ForeignKey(CheckingAssessment, on_delete=models.PROTECT)
    activity = models.ForeignKey("grading.GradeActivity", on_delete=models.PROTECT)
    period = models.ForeignKey("grading.GradingTemplatePeriod", on_delete=models.PROTECT)
    target_snapshot = models.JSONField()
    selection_digest = models.CharField(max_length=64)
    undertaking_version = models.CharField(max_length=20)
    undertaking_text = models.TextField()
    posted = models.PositiveIntegerField()
    excluded = models.PositiveIntegerField()
    conflicts = models.PositiveIntegerField()


class PostingReceipt(ImmutableRecord):
    posting = models.ForeignKey(GradePosting, on_delete=models.PROTECT, related_name="receipts")
    assessment = models.ForeignKey(CheckingAssessment, on_delete=models.PROTECT)
    student = models.ForeignKey("students.Student", on_delete=models.PROTECT)
    result = models.OneToOneField(ScanResult, on_delete=models.PROTECT)
    # Null denotes the original, unedited recognition (revision zero).
    revision = models.OneToOneField(ScanReviewRevision, null=True, on_delete=models.PROTECT)
    initial_score = models.PositiveSmallIntegerField(null=True)
    confirmed_score = models.PositiveSmallIntegerField()
    computed_score = models.DecimalField(max_digits=10, decimal_places=2)
    grade = models.OneToOneField("grading.StudentActivityScore", on_delete=models.PROTECT)

    class Meta(ImmutableRecord.Meta):
        constraints = [
            models.UniqueConstraint(fields=["assessment", "student"], name="uq_ac_post_student"),
        ]


class EvidenceDisposition(ImmutableRecord):
    """A hold or release never changes the physical receipt or deletes an original."""
    receipt = models.ForeignKey(ScanReceipt, on_delete=models.PROTECT, related_name="dispositions")
    actor = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT)
    held = models.BooleanField()
    reason = models.CharField(max_length=250)


class PostedScoreChange(ImmutableRecord):
    receipt = models.ForeignKey(PostingReceipt, on_delete=models.PROTECT)
    actor = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT)
    previous_computed = models.DecimalField(max_digits=10, decimal_places=2, null=True)
    current_computed = models.DecimalField(max_digits=10, decimal_places=2, null=True)
    previous = models.DecimalField(max_digits=10, decimal_places=2, null=True)
    current = models.DecimalField(max_digits=10, decimal_places=2, null=True)
    reason = models.CharField(max_length=255)
