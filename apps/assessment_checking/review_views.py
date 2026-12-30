"""Assessment review pages and scoped evidence access."""
import json
from collections import Counter
from hashlib import sha256
from uuid import UUID

from django import forms
from django.core import signing
from django.core.exceptions import ValidationError
from django.core.paginator import Paginator
from django.db import OperationalError, connection
from django.db.models import Q
from django.http import Http404, HttpResponse
from django.shortcuts import get_object_or_404, redirect
from django.urls import reverse
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_GET, require_http_methods

from . import faculty_dashboard, review, scan_trace, services
from .models import CheckingAssessment, ScanReceipt
from .scan_storage import MAX_BYTES, private_root
from .scan_views import _require_scope
from .views import _portal, _render


def _assessment(request, portal, assessment_id):
    tenant, campus = _portal(request, portal)
    assessment = get_object_or_404(
        CheckingAssessment.objects.select_related("offering"), pk=assessment_id,
        offering__tenant_id=tenant, offering__campus_id=campus,
    )
    _require_scope(request.user, assessment, portal)
    return assessment


def _url(portal, name, *ids):
    return reverse(f"assessment_checking_{portal.lower()}:{name}", args=ids)


FILTERS = {
    "pending": "Needs review", "ready": "Ready to verify", "reviewed": "Verified",
    "posted": "Posted", "missing": "Not yet received", "held": "On hold",
}
BADGES = {"ready": "muted", "pending": "warn", "held": "warn", "reviewed": "good", "posted": "good"}
BULK_SALT = "assessment-checking.bulk-review.v1"


class BulkReviewForm(forms.Form):
    snapshot = forms.CharField(widget=forms.HiddenInput)
    reason = forms.CharField(
        label="What evidence did you check?", max_length=250,
        widget=forms.Textarea(attrs={"rows": 2, "class": "form-control"}),
    )
    verified = forms.BooleanField(label=(
        "I checked the original evidence, student identity and responses for every selected result."
    ))


def _bulk_scope(request, portal, assessment):
    return dict(actor=request.user.pk, portal=portal, assessment=assessment.pk)


def _selection(request, portal, assessment, signed_snapshot):
    try:
        snapshot = signing.loads(signed_snapshot, salt=BULK_SALT)
        packed = request.POST.get("selected_results")
        selected = json.loads(packed) if packed else request.POST.getlist("selected")
        if (snapshot["scope"] != _bulk_scope(request, portal, assessment)
                or not isinstance(selected, list) or not selected
                or any(not isinstance(pk, str) or pk not in snapshot["revisions"] for pk in selected)
                or len(selected) != len(set(selected))):
            raise ValueError
        return {UUID(pk): snapshot["revisions"][pk] for pk in selected}
    except (signing.BadSignature, KeyError, ValueError, TypeError):
        raise ValidationError("Select results from this workspace and verify them before confirming.") from None


def _workspace_rows(assessment, portal):
    results = review.workspace_results(assessment).order_by(
        "issue__student__last_name", "issue__student__student_no", "pk",
    ).select_related("issue__enrollment")
    for result in results:
        _, answers, unresolved, score = review.summary(result, assessment)
        state = review.workspace_state(result, unresolved)
        yield dict(result=result, student=result.issue.student, answers=answers, unresolved=unresolved, score=score, state=state,
                   label=FILTERS[state], badge=BADGES[state],
                   url=_url(portal, "review_result", assessment.pk, result.pk))


def _prepare_evidence(ready, assessment, portal):
    receipts = set(ScanReceipt.objects.filter(
        pk__in=[row["result"].page_id for row in ready], stored_at__isnull=False,
    ).values_list("pk", "batch_id", "sequence", "sha256", "byte_count"))
    labels = {"_": "Blank", "M": "Multiple"}
    for row in ready:
        result = row["result"]
        proof = (result.page_id, result.batch_id, result.sequence,
                 result.payload.get("image_sha256"), result.payload.get("bytes"))
        row["evidence"] = _url(portal, "review_evidence", assessment.pk, result.pk) if proof in receipts else ""
        answers = row["answers"]
        groups = []
        for offset in range(0, len(answers), 10):
            chunk = answers[offset:offset + 10]
            numbered = " | ".join(
                f"{number}. {labels.get(mark, mark)}" for number, mark in enumerate(chunk, offset + 1)
            )
            groups.append((offset + 1, offset + len(chunk), numbered))
        row["groups"] = groups


@never_cache
@require_http_methods(["GET", "POST"])
def workspace(request, portal, assessment_id):
    assessment = _assessment(request, portal, assessment_id)
    outcome = None
    error = ""
    status_code = 200
    reason = ""
    if request.method == "POST":
        form = BulkReviewForm(request.POST)
        if form.is_valid() and request.POST.getlist("verified") == ["on"]:
            reason = form.cleaned_data["reason"]
            try:
                selected = _selection(request, portal, assessment, form.cleaned_data["snapshot"])
                confirmed, conflicts, excluded = review.confirm_selected(
                    request.user, portal, assessment.pk, selected, reason,
                )
            except ValidationError as exc:
                error, status_code = " ".join(exc.messages), 422
            except OperationalError as exc:
                if connection.vendor != "mysql" or not exc.args or exc.args[0] not in {1205, 1213, 3572}:
                    raise
                error, status_code = "Another review is in progress. Check the refreshed results and retry.", 409
            else:
                outcome = dict(confirmed=confirmed, excluded=excluded, conflicts=[
                    (result.issue.student, _url(portal, "review_result", assessment.pk, result.pk))
                    for result in conflicts
                ])
                if not confirmed:
                    status_code = 409
        else:
            error, status_code = "Describe the evidence and check the verification declaration.", 422
            reason = request.POST.get("reason", "")[:250]
    rows = list(_workspace_rows(assessment, portal))
    roster = list(faculty_dashboard.class_roster(assessment.offering))
    received = faculty_dashboard.synchronized_students(roster, (row["result"] for row in rows))
    # Keep historical results reachable without counting them as extra students.
    history = []
    current = []
    primary = {}
    for row in rows:
        result = row["result"]
        if row["state"] != "posted" and (result.replaced or result.latest_capture != result.pk):
            history.append(row)
            continue
        current.append(row)
        identity = result.issue.enrollment_id
        rank = (row["state"] == "posted", result.issue.status == "ACTIVE", result.created_at)
        if identity not in primary or rank > primary[identity][0]:
            primary[identity] = (rank, row)
    rows = current
    counts = Counter(row["state"] for _, row in primary.values())
    missing = [enrollment for enrollment in roster if enrollment.pk not in received]
    counts["missing"] = len(missing)
    status = request.GET.get("status", "")
    if status == "received":
        status = "ready"
    if status not in FILTERS and status != "history":
        status = ""
    sort = request.GET.get("sort", "")
    sort = sort if sort in {"name", "number"} else ""
    search = request.GET.get("student", "").strip()[:64]
    needle = search.casefold()

    def matches(student):
        return needle in f"{student.last_name}, {student.first_name} {student.student_no}".casefold() or (
            needle in f"{student.first_name} {student.last_name}".casefold()
        )

    candidates = history if status == "history" else rows
    matching = [row for row in candidates
                if (status not in FILTERS or row["state"] == status) and matches(row["result"].issue.student)]
    ready = [row for row in matching if row["state"] == "ready" and status != "history"]
    missing = [enrollment for enrollment in missing if matches(enrollment.student)] if status in {"", "missing"} else []

    def display_order(row):
        student = row["student"]
        name = (student.last_name.casefold(), student.first_name.casefold(), student.student_no)
        if sort == "number":
            return (student.student_no, *name)
        if sort == "name":
            return name
        return (list(FILTERS).index(row["state"]), *name)

    for row in ready:
        row["selectable"] = True
    other = [row for row in matching if not row.get("selectable")]
    other.extend(dict(student=enrollment.student, state="missing", label=FILTERS["missing"], badge="muted")
                 for enrollment in missing)
    page = Paginator(sorted(other, key=display_order), 25).get_page(request.GET.get("page"))
    page.querystring = request.GET.copy()
    page.querystring.pop("page", None)
    page.querystring = page.querystring.urlencode()
    table_rows = sorted([*ready, *page.object_list], key=display_order)
    _prepare_evidence(ready, assessment, portal)
    snapshot = signing.dumps(dict(scope=_bulk_scope(request, portal, assessment), revisions={
        str(row["result"].pk): row["result"].review_number or 0 for row in ready
    }), salt=BULK_SALT, compress=True) if ready else ""
    form = BulkReviewForm(initial={"snapshot": snapshot, "reason": reason})
    response = _render(
        request, "review_workspace", portal, missing=missing, assessment=assessment, page=page, rows=page.object_list,
        ready=ready, total=len(matching), form=form, outcome=outcome, error=error, has_history=bool(history),
        filters=FILTERS, status=status, search=search, sort=sort, table_rows=table_rows,
        progress=[dict(code=code, label=label, count=counts[code], selected=status == code,
                       tone=("amber" if code in {"pending", "held"} else
                             "green" if code in {"reviewed", "posted"} else "neutral"))
                  for code, label in FILTERS.items() if code != "held" or counts[code] or status == code],
        assessment_url=_url(portal, "detail", assessment.pk),
    )
    response.status_code = status_code
    return response


class ReviewForm(forms.Form):
    revision = forms.IntegerField(min_value=0, max_value=2147483647, widget=forms.HiddenInput)
    reason = forms.CharField(max_length=250, widget=forms.Textarea(attrs={"rows": 2, "class": "form-control"}))
    verified = forms.BooleanField(label="I verified the responses recorded in this revision.")
    confirm_capture = forms.BooleanField(required=False, label=(
        "I checked the original sheet and student identity and approve this result for use."
    ))


def _next_exception(results, result):
    pending = results.filter(held=False).filter(
        Q(review_unresolved__gt=0) | Q(review_required=True, review_number__isnull=True),
    )
    next_result = pending.filter(pk__gt=result.pk).order_by("pk").values_list("pk", flat=True).first()
    return next_result or pending.filter(pk__lt=result.pk).order_by("pk").values_list("pk", flat=True).first()


@never_cache
@require_http_methods(["GET", "POST"])
def result_detail(request, portal, assessment_id, result_id):
    assessment = _assessment(request, portal, assessment_id)
    results = review.review_results(assessment)
    result = get_object_or_404(results, pk=result_id)
    form = ReviewForm(request.POST if request.method == "POST" else None,
                      initial={"revision": result.review_number or 0})
    error = ""
    status = 200
    if request.method == "POST":
        if form.is_valid():
            try:
                answers = [request.POST.get(f"answer_{number}", "") for number in range(1, assessment.question_count + 1)]
                review.save_review(request.user, portal, assessment_id, result_id, form.cleaned_data["revision"],
                                   answers, form.cleaned_data["reason"],
                                   confirm_capture=form.cleaned_data["confirm_capture"])
            except review.ReviewConflict as exc:
                error, status = str(exc), 409
            except ValidationError as exc:
                error, status = " ".join(exc.messages), 422
            except OperationalError as exc:
                if connection.vendor != "mysql" or not exc.args or exc.args[0] not in {1205, 1213, 3572}:
                    raise
                error, status = "Review is busy. Reload and retry.", 409
            else:
                target = _next_exception(results, result) if request.POST.get("after_save") == "next" else None
                return redirect(_url(portal, "review_result", assessment_id, target or result_id))
        else:
            error, status = "Complete the review reason and verification fields.", 422
        result = get_object_or_404(results, pk=result_id)
        # A conflict must show the current revision, never reuse the stale form token.
        form = ReviewForm(initial={"revision": result.review_number or 0})
    observed, answers, unresolved, score = review.summary(result, assessment)
    receipt_exists = ScanReceipt.objects.filter(
        pk=result.page_id, batch=result.batch, stored_at__isnull=False,
    ).exists()
    next_result = _next_exception(results, result)
    labels = dict(review.REVIEW_CHOICES)
    rows = [(number, review.observed_label(result, mark, number - 1), answer, labels[answer])
            for number, (mark, answer) in enumerate(zip(observed, answers, strict=True), 1)]
    response = _render(
        request, "review_result", portal, assessment=assessment, result=result, form=form, error=error,
        exception_rows=[row for row in rows if row[2] == review.UNRESOLVED],
        response_rows=[row for row in rows if row[2] != review.UNRESOLVED],
        unresolved=unresolved, score=score, choices=review.REVIEW_CHOICES,
        scan_summary=scan_trace.summary([result]), scan_history=scan_trace.history(result),
        history=result.review_revisions.select_related("actor").order_by("-number")[:25],
        workspace_url=_url(portal, "review_workspace", assessment.pk),
        evidence_url=_url(portal, "review_evidence", assessment.pk, result.pk) if receipt_exists else "",
        next_url=_url(portal, "review_result", assessment.pk, next_result) if next_result else "",
    )
    response.status_code = status
    return response


@never_cache
@require_GET
def evidence(request, portal, assessment_id, result_id):
    assessment = _assessment(request, portal, assessment_id)
    result = get_object_or_404(review.review_results(assessment).filter(eligible=True, page_bound=True), pk=result_id)
    if not request.is_secure():
        raise Http404
    receipt = get_object_or_404(ScanReceipt, pk=result.page_id, batch=result.batch_id,
                                sha256=result.payload.get("image_sha256"), byte_count=result.payload.get("bytes"),
                                sequence=result.sequence, stored_at__isnull=False)
    try:
        path = private_root() / f"{receipt.id.hex}.png"
        if path.is_symlink():
            raise Http404
        with path.open("rb") as stream:
            data = stream.read(MAX_BYTES + 1)
    except OSError:
        raise Http404 from None
    if len(data) > MAX_BYTES or len(data) != receipt.byte_count or sha256(data).hexdigest() != receipt.sha256:
        raise Http404
    services._audit(request.user, portal, assessment.offering, "AC_SCAN_EVIDENCE_VIEWED", receipt,
                    assessment_id=assessment.pk, result_id=str(result.pk))
    response = HttpResponse(data, content_type="image/png")
    disposition = "inline" if request.GET.get("view") == "inline" else "attachment"
    response["Content-Disposition"] = f'{disposition}; filename="scan-evidence.png"'
    response["X-Content-Type-Options"] = "nosniff"
    return response
