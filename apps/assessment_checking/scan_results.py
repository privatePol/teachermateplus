"""Bounded, immutable intake for recognition performed by ScanDesk."""
import hashlib
import hmac
import json
import re
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta

from django.db import IntegrityError, connection, transaction
from django.db.models import Q
from django.http import JsonResponse
from django.utils.crypto import constant_time_compare
from django.views.decorators.csrf import csrf_exempt
from django.views.decorators.http import require_POST

from apps.academics.models import CourseOffering
from apps.enrollment.models import Enrollment
from apps.students.models import Student

from . import services
from .models import AnswerSheetIssue, ScanCapture, ScanDevice, ScanResult
from .scan_identity import PageReservations, lock_batch
from .scan_storage import MAX_BYTES
from .scan_views import (
    DIGEST, ScanError, _api, _device, _request_credentials, _require_intake_socket,
    _require_scope, _uuid, _validate_device, scan_origin,
)

MAX_REQUEST = 128 * 1024
MAX_PAGES = 10
ENGINE_VERSIONS = ("1.4.2", "1.4.3")
CAPTURE_EPOCH = datetime(1970, 1, 1, tzinfo=UTC)
CAPTURE_MAX_REPORTED_MS = (datetime(9999, 1, 1, tzinfo=UTC) - CAPTURE_EPOCH) // timedelta(milliseconds=1)
KEYS = {"id", "page", "slot", "prior", "qr", "image_sha256", "bytes", "worker", "layout", "count", "marks"}


@dataclass(frozen=True)
class Submission:
    result: object
    page: object
    prior: object
    issue_public_id: object
    data: dict
    digest: str
    capture_device: object = None


def _unique_object(pairs):
    value = dict(pairs)
    if len(pairs) != len(value):
        raise ValueError("duplicate JSON member")
    return value


def _parse(request):
    length = request.META.get("CONTENT_LENGTH", "")
    if request.content_type != "application/json" or not re.fullmatch(r"[0-9]{1,7}", length):
        raise ScanError(400, "invalid_result_request")
    size = int(length)
    if not 0 < size <= MAX_REQUEST:
        raise ScanError(413, "result_request_too_large")
    wire = request.read(size + 1)
    expected = request.headers.get("X-Scan-Result-Sha256", "")
    if (len(wire) != size or not DIGEST.fullmatch(expected)
            or not constant_time_compare(hashlib.sha256(wire).hexdigest(), expected)):
        raise ScanError(422, "result_checksum_mismatch")
    try:
        value = json.loads(wire.decode("utf-8"), object_pairs_hook=_unique_object)
        if type(value) is not list or not 0 < len(value) <= MAX_PAGES:
            raise ValueError
        parsed = [_parse_page(page) for page in value]
        if len({page.result for page in parsed}) != len(parsed) or len({page.page for page in parsed}) != len(parsed):
            raise ValueError
    except (ValueError, RecursionError):
        raise ScanError(422, "invalid_recognition_payload") from None
    return parsed, expected


def _parse_page(page):
    if type(page) is not dict or set(page) not in (KEYS, KEYS | {"capture"}):
        raise ValueError
    if (type(page["slot"]) is not int or not 0 < page["slot"] <= 999999
            or type(page["bytes"]) is not int or not 0 < page["bytes"] <= MAX_BYTES
            or type(page["count"]) is not int or not 1 <= page["count"] <= 75
            or not isinstance(page["image_sha256"], str) or not DIGEST.fullmatch(page["image_sha256"])
            or page["worker"] not in ENGINE_VERSIONS or page["layout"] != services.LAYOUT_VERSION):
        raise ValueError
    # Each pair carries the option and confidence, blank, ambiguous option mask,
    # or multiple option mask. A null marks field is a rejected alignment.
    marks = page["marks"]
    if marks is not None:
        if not isinstance(marks, str) or len(marks) != 2 * page["count"]:
            raise ValueError
        for state, evidence in zip(marks[::2], marks[1::2], strict=True):
            if (state in "ABCD" and evidence in "sr" or state == "_" and evidence == "0"
                    or state == "?" and evidence in "0123456789abcdef"
                    or state == "M" and evidence in "35679abcdef"):
                continue
            raise ValueError
    if not isinstance(page["qr"], str) or len(page["qr"]) != 47:
        raise ValueError
    canonical = json.dumps(page, sort_keys=True, separators=(",", ":"), ensure_ascii=True).encode("ascii")
    result = _uuid(page["id"])
    identifier = _uuid(page["page"])
    prior = _uuid(page["prior"]) if page["prior"] is not None else None
    if prior == identifier:
        raise ValueError
    capture_device = None
    if "capture" in page:
        capture = page["capture"]
        if (type(capture) is not dict or set(capture) != {"v", "device", "time", "proof"}
                or type(capture["v"]) is not int or capture["v"] != 1
                or type(capture["time"]) is not int or not 0 < capture["time"] < CAPTURE_MAX_REPORTED_MS
                or not isinstance(capture["proof"], str) or not DIGEST.fullmatch(capture["proof"])):
            raise ValueError
        try:
            capture_device = _uuid(capture["device"])
        except ScanError:
            raise ValueError from None
    return Submission(result, identifier, prior, None, page, hashlib.sha256(canonical).hexdigest(), capture_device)


def _lock_rows(model, keys):
    return model.objects.select_for_update().filter(pk__in=keys).order_by("pk").in_bulk()


def _bound_issues(assessment, submissions):
    offering = assessment.offering
    snapshot = assessment.scope_snapshot
    issues = {
        issue.public_id: issue for issue in AnswerSheetIssue.objects.filter(
            public_id__in={row.issue_public_id for row in submissions}, sitting__assessment_id=assessment.pk,
        ).select_related("answer_key__generated_set", "personalized_assignment")
    }
    if any(row.issue_public_id not in issues for row in submissions):
        raise ScanError(422, "invalid_sheet_binding")
    enrollments = _lock_rows(Enrollment, {issue.enrollment_id for issue in issues.values()})
    students = _lock_rows(Student, {issue.student_id for issue in issues.values()})
    for row in submissions:
        issue = issues[row.issue_public_id]
        enrollment = enrollments[issue.enrollment_id]
        student = students[issue.student_id]
        key = issue.answer_key
        if (issue.status != AnswerSheetIssue.Status.ACTIVE or issue.layout_version != row.data["layout"]
                or enrollment.student_id != student.pk or not student.is_active or student.status != Student.Status.ACTIVE
                or student.tenant_id != offering.tenant_id or student.campus_id != offering.campus_id
                or enrollment.course_offering_id != offering.pk
                or not enrollment.is_active or enrollment.enrollment_status != Enrollment.Status.ACTIVE
                or any(getattr(enrollment, field) != snapshot[field]
                       for field in ("tenant_id", "campus_id", "academic_year_id", "term_id"))
                or row.data["count"] != assessment.question_count or key.assessment_id != assessment.pk
                or not isinstance(key.answers, list) or len(key.answers) != assessment.question_count
                or any(answer not in ("A", "B", "C", "D") for answer in key.answers)):
            raise ScanError(422, "invalid_sheet_binding")
        if assessment.generation_revision_id:
            generated = key.generated_set
            assignment = issue.personalized_assignment
            if (not generated or not assignment or generated.generation_revision_id != assessment.generation_revision_id
                    or assignment.generation_revision_id != generated.generation_revision_id
                    or assignment.course_offering_id != offering.pk or assignment.enrollment_id != enrollment.pk
                    or generated.set_code != assignment.set_code or key.set_code != generated.set_code):
                raise ScanError(422, "invalid_sheet_binding")
    return issues


def _sheet_identity(issue):
    return (issue.sitting_id, issue.enrollment_id, issue.student_id, issue.answer_key_id,
            issue.personalized_assignment_id, issue.layout_version)


def _validate_reissue_gaps(transitions):
    """Verify skipped issuance attempts using one bounded-family history query."""
    if not transitions:
        return
    ranges = {}
    for earlier, later in transitions:
        family = (earlier.sitting_id, earlier.enrollment_id)
        first, last = ranges.get(family, (earlier.attempt, later.attempt))
        ranges[family] = (min(first, earlier.attempt), max(last, later.attempt))
    history_filter = Q()
    for (sitting_id, enrollment_id), attempts in ranges.items():
        history_filter |= Q(sitting_id=sitting_id, enrollment_id=enrollment_id, attempt__range=attempts)
    history = AnswerSheetIssue.objects.filter(history_filter).in_bulk()
    for earlier, later in transitions:
        current = later
        while current.pk != earlier.pk:
            parent = history.get(current.supersedes_id)
            if (parent is None or parent.attempt != current.attempt - 1
                    or _sheet_identity(parent) != _sheet_identity(earlier)):
                raise ScanError(409, "replacement_sheet_mismatch")
            current = parent


def _validate_chain_bindings(reservations, initial, fresh, issues):
    """Validate the full physical chain before storing any new academic binding."""
    bindings = {page_id: result.issue for page_id, result in initial.items()}
    for row in fresh:
        issue = issues[row.issue_public_id]
        original = bindings.get(row.page)
        if original is not None and original.pk != issue.pk:
            raise ScanError(409, "rerun_sheet_mismatch")
        bindings[row.page] = issue

    recognized_successors = set()
    transitions = []
    visited = set()
    for chain in reservations.ordered_chains():
        visited.update(chain)
        recognized = [page_id for page_id in chain if page_id in bindings]
        recognized_successors.update(recognized[:-1])
        for earlier_page, later_page in zip(recognized, recognized[1:]):
            earlier, later = bindings[earlier_page], bindings[later_page]
            if earlier.pk == later.pk:
                continue
            if _sheet_identity(earlier) != _sheet_identity(later) or earlier.attempt >= later.attempt:
                raise ScanError(409, "replacement_sheet_mismatch")
            if later.supersedes_id != earlier.pk or later.attempt != earlier.attempt + 1:
                transitions.append((earlier, later))
    if not bindings.keys() <= visited:
        raise ScanError(409, "invalid_replacement_lineage")
    _validate_reissue_gaps(transitions)
    return recognized_successors


def _lock_capture_devices(request, submissions):
    claimed = {row.capture_device for row in submissions if row.capture_device is not None}
    if not claimed:
        return _device(request, lock=True, check_scope=False), {}
    key, secret = _request_credentials(request)
    if claimed == {key}:
        device = _device(request, lock=True, check_scope=False)
        if device.activation_origin != scan_origin(request):
            raise ScanError(422, "capture_authorization_mismatch")
        return device, {key: device}

    # Authenticate before locking any other device. Lock only the authorized
    # scope, in the same primary key order as credential replacement.
    candidate = ScanDevice.objects.select_related("operator").filter(pk=key).first()
    candidate = _validate_device(request, candidate, secret, check_scope=False)
    origin = scan_origin(request)
    if candidate.activation_origin != origin:
        raise ScanError(422, "capture_authorization_mismatch")
    devices = {row.pk: row for row in ScanDevice.objects.select_for_update().filter(
        pk__in=claimed | {key}, assessment_id=candidate.assessment_id, operator_id=candidate.operator_id,
        portal=candidate.portal, activation_origin=origin, activated_at__isnull=False,
    ).order_by("pk")}
    return _validate_device(request, devices.get(key), secret, check_scope=False), devices


def _capture_inserts(batch_id, fresh, initial, sources):
    claimed = [row for row in fresh if row.capture_device is not None]
    if not claimed:
        return []
    # The proof binds the reported time and image to a credential. It cannot
    # establish when the page was captured or when the proof was generated.
    retained = ScanCapture.objects.in_bulk(row.page for row in claimed if row.page in initial)
    inserts = []
    for row in claimed:
        data = row.data
        capture = data["capture"]
        captured_at = CAPTURE_EPOCH + timedelta(milliseconds=capture["time"])
        source = sources.get(row.capture_device)
        if source is None or not DIGEST.fullmatch(source.credential_digest):
            raise ScanError(422, "capture_authorization_mismatch")
        fields = ("tmp-scandesk-capture-v1", str(source.pk), str(batch_id), str(row.page),
                  str(data["slot"]), str(row.prior) if row.prior else "-", data["image_sha256"],
                  str(data["bytes"]), str(capture["time"]))
        expected = hmac.digest(bytes.fromhex(source.credential_digest), "\n".join(fields).encode("ascii"), "sha256").hex()
        if not constant_time_compare(expected, capture["proof"]):
            raise ScanError(422, "invalid_capture_proof")
        if row.page in initial:
            original = retained.get(row.page)
            if original is None or (original.device_id, original.captured_at) != (source.pk, captured_at):
                raise ScanError(409, "capture_provenance_conflict")
            continue
        inserts.append(ScanCapture(page_id=row.page, device=source, captured_at=captured_at))
    return inserts


def _ingest(request, batch_id, submissions):
    with transaction.atomic():
        # Serialize device revocation, then use the existing offering-first academic
        # lock order. All expensive untrusted parsing takes place before these locks.
        device, capture_devices = _lock_capture_devices(request, submissions)
        assessment = device.assessment
        offering = CourseOffering.objects.select_for_update(
            nowait=connection.features.has_select_for_update_nowait,
        ).get(pk=assessment.offering_id)
        offering = CourseOffering.objects.select_related(
            "tenant", "campus", "department", "academic_year", "term", "course", "section",
        ).get(pk=offering.pk)
        assessment.offering = offering
        _require_scope(device.operator, assessment, device.portal)
        batch = lock_batch(device, batch_id)

        existing = ScanResult.objects.in_bulk(row.result for row in submissions)
        fresh = []
        for row in submissions:
            old = existing.get(row.result)
            if old is None:
                fresh.append(row)
            elif old.batch_id != batch_id or old.payload_sha256 != row.digest:
                raise ScanError(409, "identifier_conflict")
        if not fresh:
            return [existing[row.result] for row in submissions]

        try:
            fresh = [replace(row, issue_public_id=services._qr_public_id(row.data["qr"])) for row in fresh]
        except ValueError:
            raise ScanError(422, "invalid_sheet_binding") from None
        issues = _bound_issues(assessment, fresh)
        seen = set(ScanResult.objects.filter(issue_id__in=[issue.pk for issue in issues.values()])
                   .values_list("issue_id", flat=True))
        slots = {row.data["slot"] for row in fresh}
        reservations = PageReservations(batch, {row.page for row in fresh},
                                        {row.prior for row in fresh if row.prior}, slots, complete_chains=True)
        for row in fresh:
            data = row.data
            reservations.reserve(row.page, data["slot"], row.prior, data["image_sha256"], data["bytes"])
        # Only initial recognition records participate in physical lineage. A rerun
        # appends observations to that same page without consuming a replacement slot.
        initial = {}
        for result in ScanResult.objects.filter(batch=batch, sequence__in=slots, rerun_of__isnull=True).select_related("issue"):
            if result.page_id in initial:
                raise ScanError(409, "invalid_replacement_lineage")
            initial[result.page_id] = result
        recognized_successors = _validate_chain_bindings(reservations, initial, fresh, issues)
        captures = _capture_inserts(batch_id, fresh, initial, capture_devices)
        inserts = []
        for row in fresh:
            data = row.data
            issue = issues[row.issue_public_id]
            original = initial.get(row.page)
            previous = initial.get(row.prior)
            result = ScanResult(
                id=row.result, page_id=row.page, batch=batch, device=device, sequence=data["slot"],
                replaces=previous if original is None else None, rerun_of=original,
                issue=issue, payload=data, payload_sha256=row.digest,
                review_required=(row.prior is not None or row.page in recognized_successors or original is not None
                                 or issue.pk in seen or data["marks"] is None
                                 or "?" in data["marks"][::2] or "M" in data["marks"][::2]),
            )
            if original is None:
                initial[row.page] = result
            seen.add(issue.pk)
            existing[result.id] = result
            inserts.append(result)
        reservations.persist()
        if captures:
            ScanCapture.objects.bulk_create(captures)
        # Parent rows must exist before their descendants on non-deferrable engines.
        inserted_ids = {result.id for result in inserts}
        roots = [result for result in inserts if result.replaces_id not in inserted_ids and result.rerun_of_id not in inserted_ids]
        ScanResult.objects.bulk_create(roots)
        root_ids = {result.id for result in roots}
        for result in inserts:
            if result.id not in root_ids:
                result.save()
        return [existing[row.result] for row in submissions]


@csrf_exempt
@require_POST
@_api
def submit(request, batch_id):
    _require_intake_socket(request)
    if not batch_id.int or not request.headers.get("Authorization", "").startswith("Bearer "):
        raise ScanError(401, "invalid_credentials")
    submissions, wire_digest = _parse(request)
    try:
        receipts = _ingest(request, batch_id, submissions)
    except IntegrityError:
        # A global page/result identifier may race across different authorized offerings.
        raise ScanError(409, "identifier_conflict") from None
    return JsonResponse({
        "sha256": wire_digest, "batch": str(batch_id),
        "results": [{"id": str(row.id), "page": str(row.page_id), "review": row.review_required} for row in receipts],
    })
