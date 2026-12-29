from django.core import signing
from django.core.exceptions import ValidationError
from django.db import OperationalError, connection
from django.shortcuts import redirect
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_http_methods

from . import posting, scan_trace
from .review_views import _assessment, _url
from .views import _render


@never_cache
@require_http_methods(["GET", "POST"])
def post_scores(request, assessment_id):
    assessment = _assessment(request, "FACULTY", assessment_id)
    posting.authority(request.user, assessment)
    context = dict(assessment=assessment, undertaking=posting.UNDERTAKING, workspace=_url("FACULTY", "review_workspace", assessment_id))
    status = 200
    try:
        if request.method == "POST" and "confirmation" in request.POST:
            receipt = posting.confirm(request.user, assessment_id, request.POST["confirmation"],
                                      verified=request.POST.get("verified") == "yes")
            return redirect(request.path + "?receipt=" + str(receipt.pk))
        if request.GET.get("receipt"):
            from uuid import UUID
            from django.shortcuts import get_object_or_404
            from django.http import Http404
            try:
                receipt_id = UUID(request.GET["receipt"])
            except ValueError:
                raise Http404 from None
            context["receipt"] = get_object_or_404(posting.GradePosting, pk=receipt_id,
                                                   actor=request.user, assessment=assessment)
            context["items"] = context["receipt"].receipts.select_related("student", "revision")
        else:
            targets = list(posting.activities(assessment))
            context["targets"] = targets
            target = (request.POST if request.method == "POST" else request.GET).get("activity")
            if target:
                activity = next((a for a in targets if str(a.pk) == target), None)
                if not activity:
                    raise ValidationError(posting.STALE)
                rows = posting.rows_for(assessment, activity)
                context.update(activity=activity, excluded=sum(bool(r["reason"]) for r in rows),
                               conflicts=sum(r["conflict"] for r in rows), total=len(rows))
                if request.method == "POST":
                    rows, context["confirmation"] = posting.preview(
                        request.user, assessment, activity, rows, request.POST.get("snapshot", ""),
                        request.POST.getlist("selected"),
                    )
                    context["excluded"] = context["total"] - len(rows)
                    context["scan_summary"] = scan_trace.summary([row["result"] for row in rows])
                else:
                    context["snapshot"] = signing.dumps(posting.snapshot(request.user, assessment, activity, rows),
                                                        salt=posting.SALT)
                context["rows"] = rows
            elif request.method == "POST":
                raise ValidationError("Choose a Grade Book activity.")
    except signing.BadSignature:
        context["error"], status = "Invalid or expired confirmation. Start again.", 409
    except ValidationError as exc:
        context["error"], status = " ".join(exc.messages), 409
    except OperationalError as exc:
        if connection.vendor != "mysql" or not exc.args or exc.args[0] not in {1205, 1213, 3572}:
            raise
        context["error"], status = "Another update is in progress. Reload and retry.", 409
    response = _render(request, "posting", "FACULTY", **context)
    response.status_code = status
    return response
