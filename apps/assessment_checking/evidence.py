"""Originals are bound to physical page IDs, never to a student's latest scan."""
from datetime import datetime, timedelta, timezone
from hashlib import sha256

from django.conf import settings

from .models import ScanCapture, ScanPage, ScanReceipt
from .scan_storage import MAX_BYTES, private_root


def receipts(results):
    expected = {(r.page_id, r.batch_id, r.sequence, r.payload.get("image_sha256"), r.payload.get("bytes"))
                for r in results}
    ids = [key[0] for key in expected]
    pages = set(ScanPage.objects.filter(pk__in=ids).values_list("pk", "batch_id", "sequence", "sha256", "byte_count"))
    matched = expected & pages
    reports = {r.page_id: r.payload["capture"] for r in results if r.payload.get("capture")}
    if reports:
        captures = ScanCapture.objects.in_bulk(reports)
        for page_id, report in reports.items():
            capture = captures.get(page_id)
            if (not capture or str(capture.device_id) != report["device"] or
                    capture.captured_at != datetime(1970, 1, 1, tzinfo=timezone.utc) + timedelta(milliseconds=report["time"])):
                matched = {key for key in matched if key[0] != page_id}
    return {r.pk: r for r in ScanReceipt.objects.filter(pk__in=ids, stored_at__isnull=False)
            if (r.pk, r.batch_id, r.sequence, r.sha256, r.byte_count) in matched}


def verified_bytes(receipt):
    if not receipt or not receipt.stored_at or not 0 < receipt.byte_count <= MAX_BYTES:
        return None
    try:
        path = private_root() / f"{receipt.id.hex}.png"
        if path.is_symlink() or not path.is_file():
            return None
        with path.open("rb") as stream:
            data = stream.read(receipt.byte_count + 1)
    except OSError:
        return None
    if len(data) == receipt.byte_count and sha256(data).hexdigest() == receipt.sha256:
        return data
    return None


def retention(receipt, tenant):
    """Review date only. No policy authorizes physical deletion."""
    event = receipt.dispositions.order_by("-pk").first()
    days = getattr(settings, "ASSESSMENT_EVIDENCE_REVIEW_DAYS", {}).get(str(tenant))
    held = bool(event and event.held)
    due = None
    if not held and type(days) is int and 0 < days <= 36500:
        due = receipt.stored_at + timedelta(days=days)
    return held, due
