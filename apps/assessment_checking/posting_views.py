from django.core import signing
from django.core.exceptions import ValidationError
from django.db import OperationalError, connection
from django.db.models import Count, Q
from django.shortcuts import redirect
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_http_methods

from . import faculty_dashboard, posting, scan_trace, services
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
            receipt = context["receipt"]
            context["items"] = receipt.receipts.select_related("student", "revision")
            eligible = services.eligible_enrollments(assessment.offering)
            previous = Q(posting__created_at__lt=receipt.created_at) | Q(
                posting__created_at=receipt.created_at, posting_id__lt=receipt.pk,
            )
            totals = posting.PostingReceipt.objects.filter(
                assessment=assessment, student_id__in=eligible.values("student_id"),
            ).aggregate(total=Count("pk"), previous=Count("pk", filter=previous),
                        current=Count("pk", filter=Q(posting=receipt)))
            class_size = eligible.values("student_id").distinct().count()
            remaining = class_size - totals["total"]
            context.update(class_size=class_size, total_posted=totals["total"], class_total=f'{totals["total"]}/{class_size}',
                           previously_posted=totals["previous"],
                           posted_later=totals["total"] - totals["previous"] - totals["current"], remaining=remaining,
                           not_received=faculty_dashboard.progress(assessment)["missing"] if remaining else 0)
        else:
            targets = list(posting.activities(assessment))
            context["targets"] = targets
            target = (request.POST if request.method == "POST" else request.GET).get("activity")
            if request.method == "GET" and not target and len(targets) == 1 and (
                assessment.grade_activity_id or posting.GradePosting.objects.filter(assessment=assessment).exists()
            ):
                target = str(targets[0].pk)
            context["choose_activity"] = not target or len(targets) > 1
            if target:
                activity = next((a for a in targets if str(a.pk) == target), None)
                if not activity:
                    raise ValidationError(posting.STALE)
                try:
                    posting.assert_open(assessment.offering, activity.template_period)
                except ValidationError as exc:
                    if request.method == "POST":
                        raise
                    context["posting_unavailable"] = " ".join(exc.messages)
                rows = posting.rows_for(assessment, activity)
                students = {row["result"].issue.student_id for row in rows}
                verified = {row["result"].issue.student_id for row in rows
                            if row["result"].capture_recovery_confirmed and row["score"] is not None}
                context.update(activity=activity, total_students=len(students), verified_students=len(verified),
                               conflicts=len({row["result"].issue.student_id for row in rows if row["conflict"]}))
                if request.method == "POST":
                    all_rows = rows
                    rows, context["confirmation"] = posting.preview(
                        request.user, assessment, activity, rows, request.POST.get("snapshot", ""),
                        request.POST.getlist("selected"),
                    )
                    included = {row["id"] for row in rows}
                    context["excluded_rows"] = [row for row in all_rows if row["id"] not in included]
                    context["scan_summary"] = scan_trace.summary([row["result"] for row in rows])
                else:
                    context["snapshot"] = signing.dumps(posting.snapshot(request.user, assessment, activity, rows),
                                                        salt=posting.SALT)
                selected = {row["result"].issue.student_id for row in rows if not row["reason"]}
                context.update(rows=rows, selected_students=len(selected), excluded_students=len(students - selected))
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
