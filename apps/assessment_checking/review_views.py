"""Assessment review pages and scoped evidence access."""
from hashlib import sha256

from django import forms
from django.core.exceptions import ValidationError
from django.core.paginator import Paginator
from django.db import OperationalError, connection
from django.db.models import Case, CharField, Count, Q, Value, When
from django.db.models.fields.json import KeyTextTransform
from django.http import Http404, HttpResponse
from django.shortcuts import get_object_or_404, redirect
from django.urls import reverse
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_GET, require_http_methods

from . import review, services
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
    "received": "Received", "pending": "Pending review",
    "reviewed": "Reviewed", "held": "On hold",
}


@never_cache
@require_GET
def workspace(request, portal, assessment_id):
    assessment = _assessment(request, portal, assessment_id)
    results = review.review_results(assessment).alias(raw_marks=KeyTextTransform("marks", "payload"))
    results = results.annotate(review_state=Case(
        When(held=True, then=Value("held")),
        When(review_unresolved=0, then=Value("reviewed")),
        When(Q(review_unresolved__gt=0) | Q(review_required=True) | Q(raw_marks__contains="_"),
             then=Value("pending")),
        default=Value("received"), output_field=CharField(),
    ))
    counts = {row["review_state"]: row["total"]
              for row in results.values("review_state").annotate(total=Count("pk"))}
    progress = [(label, counts.get(code, 0)) for code, label in FILTERS.items()]
    status = request.GET.get("status", "")
    if status in FILTERS:
        results = results.filter(review_state=status)
    search = request.GET.get("student", "").strip()[:64]
    if search:
        results = results.filter(Q(issue__student__student_no__icontains=search)
                                 | Q(issue__student__last_name__icontains=search))
    page = Paginator(results.order_by("issue__student__last_name", "issue__student__student_no", "pk"), 25).get_page(
        request.GET.get("page")
    )
    rows = []
    for result in page:
        _, _, unresolved, score = review.summary(result, assessment)
        label = FILTERS["held" if result.held else result.review_state]
        rows.append((result, label, unresolved, score,
                     _url(portal, "review_result", assessment.pk, result.pk)))
    return _render(request, "review_workspace", portal, assessment=assessment, page=page, rows=rows,
                   filters=FILTERS, status=status, search=search, progress=progress,
                   assessment_url=_url(portal, "detail", assessment.pk))


class ReviewForm(forms.Form):
    revision = forms.IntegerField(min_value=0, max_value=2147483647, widget=forms.HiddenInput)
    reason = forms.CharField(max_length=250, widget=forms.Textarea(attrs={"rows": 2, "class": "form-control"}))
    verified = forms.BooleanField(label="I verified the responses recorded in this revision.")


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
                                   answers, form.cleaned_data["reason"])
            except review.ReviewConflict as exc:
                error, status = str(exc), 409
            except ValidationError as exc:
                error, status = " ".join(exc.messages), 422
            except OperationalError as exc:
                if connection.vendor != "mysql" or not exc.args or exc.args[0] not in {1205, 1213, 3572}:
                    raise
                error, status = "Review is busy. Reload and retry.", 409
            else:
                return redirect(_url(portal, "review_result", assessment_id, result_id))
        else:
            error, status = "Complete the review reason and verification fields.", 422
        result = get_object_or_404(results, pk=result_id)
        # A conflict must show the current revision, never reuse the stale form token.
        form = ReviewForm(initial={"revision": result.review_number or 0})
    observed, answers, unresolved, score = review.summary(result, assessment)
    receipt_exists = ScanReceipt.objects.filter(
        pk=result.page_id, batch=result.batch, stored_at__isnull=False,
    ).exists()
    pending = results.filter(held=False).filter(Q(review_number__isnull=True) | Q(review_unresolved__gt=0))
    next_result = pending.filter(pk__gt=result.pk).order_by("pk").values_list("pk", flat=True).first()
    if next_result is None:
        next_result = pending.filter(pk__lt=result.pk).order_by("pk").values_list("pk", flat=True).first()
    labels = dict(review.REVIEW_CHOICES)
    response = _render(
        request, "review_result", portal, assessment=assessment, result=result, form=form, error=error,
        rows=[(number, review.observed_label(result, mark, number - 1), answer, labels[answer])
              for number, (mark, answer) in enumerate(zip(observed, answers, strict=True), 1)],
        unresolved=unresolved, score=score, choices=review.REVIEW_CHOICES,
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
    response["Content-Disposition"] = 'attachment; filename="scan-evidence.png"'
    response["X-Content-Type-Options"] = "nosniff"
    return response
