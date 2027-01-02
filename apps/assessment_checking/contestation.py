"""Historical originals use the posted receipt, independent of live review eligibility."""
from django.core.exceptions import PermissionDenied
from django.db import transaction
from django.http import Http404, HttpResponse
from django.shortcuts import get_object_or_404, redirect
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_http_methods

from apps.core.services.permissions import PermissionService
from apps.core.services.scope import ScopeService
from . import evidence, review, services
from .models import EvidenceDisposition, PostedScoreChange, PostingReceipt, ScanCapture, ScanReceipt
from .views import _portal, _render

VIEW = "assessment_checking.view_original"
HOLD = "assessment_checking.hold_original"


def authorized(actor, tenant, campus, permission=VIEW):
    return (tenant in ScopeService.get_accessible_tenant_ids(actor)
            and campus in ScopeService.get_accessible_campus_ids(actor, tenant)
            and PermissionService.has_assigned_permission(actor, permission, tenant, campus))


@never_cache
@require_http_methods(["GET", "POST"])
def contest(request, receipt_id=None):
    tenant, campus = _portal(request, "ADMIN")
    actor = request.user
    if not request.is_secure() or not authorized(actor, tenant, campus):
        raise PermissionDenied
    if receipt_id is None:
        if request.method != "POST":
            return _render(request, "contest", "ADMIN")
        assessment = request.POST.get("assessment", "")
        if not assessment.isascii() or not assessment.isdigit() or len(assessment) > 18:
            raise Http404
        receipt = get_object_or_404(PostingReceipt, assessment_id=int(assessment),
                                    assessment__offering__tenant_id=tenant, assessment__offering__campus_id=campus,
                                    student__tenant_id=tenant, result__issue__enrollment__campus_id=campus,
                                    student__student_no=request.POST.get("student", "").strip())
    else:
        receipt = get_object_or_404(PostingReceipt, pk=receipt_id, assessment__offering__tenant_id=tenant,
                                    assessment__offering__campus_id=campus, student__tenant_id=tenant)
    assessment = receipt.assessment
    offering = assessment.offering
    result = receipt.result
    if (assessment.scope_snapshot != services.scope_snapshot(offering)
            or result.batch.assessment_id != assessment.pk or result.issue.sitting.assessment_id != assessment.pk
            or result.issue.student_id != receipt.student_id or receipt.posting.assessment_id != assessment.pk):
        raise Http404
    for permission in (services.ADMIN_PERMISSION, VIEW):
        services.require_department(actor, offering, permission)
    if receipt_id is None:
        return redirect("assessment_checking_admin:contest_original", receipt.pk)
    original = evidence.receipts([result]).get(result.page_id)
    manage = authorized(actor, tenant, campus, HOLD)
    if manage:
        try:
            services.require_department(actor, offering, HOLD)
        except PermissionDenied:
            manage = False
    if request.method == "POST":
        action = request.POST.get("action")
        reason = request.POST.get("reason", "").strip()
        if not manage or not original or action not in {"hold", "release"} or not 1 <= len(reason) <= 250:
            raise PermissionDenied
        with transaction.atomic():
            locked = ScanReceipt.objects.select_for_update().get(pk=original.pk)
            latest = locked.dispositions.order_by("-pk").first()
            if request.POST.get("last") != str(latest.pk if latest else 0) or bool(latest and latest.held) == (action == "hold"):
                return HttpResponse("Hold status changed. Reload before retrying.", status=409)
            event = EvidenceDisposition.objects.create(receipt=locked, actor=actor, held=action == "hold", reason=reason)
            services._audit(actor, "ADMIN", offering, "AC_EVIDENCE_DISPOSITION", event, receipt=receipt.pk, held=event.held)
        return redirect(request.path)
    data = evidence.verified_bytes(original)
    image = request.GET.get("image") == "1"
    services._audit(actor, "ADMIN", offering, "AC_CONTEST_IMAGE" if image else "AC_CONTEST_VIEW",
                    receipt, page=str(result.page_id), integrity=bool(data))
    if image:
        if not data:
            raise Http404
        return HttpResponse(data, content_type="image/png", headers={
            "X-Content-Type-Options": "nosniff", "Cross-Origin-Resource-Policy": "same-origin"})
    capture = ScanCapture.objects.filter(page_id=result.page_id).first()
    held, due = evidence.retention(original, tenant) if original else (False, None)
    return _render(request, "contest", "ADMIN", receipt=receipt, assessment=assessment, valid=bool(data),
                   capture=capture, original=original, manage=manage, held=held, due=due,
                   events=original.dispositions.select_related("actor").order_by("-pk") if original else [],
                   marks=review.observation(result, assessment.question_count),
                   revisions=result.review_revisions.select_related("actor").order_by("number"),
                   changes=PostedScoreChange.objects.filter(receipt=receipt).select_related("actor").order_by("pk"))
