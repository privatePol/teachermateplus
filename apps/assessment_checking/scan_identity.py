"""One physical page identity and replacement chain for both intake paths."""
from django.db.models import Q

from .scan_models import ScanBatch, ScanPage


class ScanError(Exception):
    def __init__(self, status, code):
        self.status, self.code = status, code
        super().__init__(code)


def lock_batch(device, batch_id):
    batch, _ = ScanBatch.objects.select_for_update().get_or_create(
        pk=batch_id, defaults={"assessment_id": device.assessment_id, "operator_id": device.operator_id},
    )
    if (batch.assessment_id, batch.operator_id) != (device.assessment_id, device.operator_id):
        raise ScanError(409, "identifier_conflict")
    return batch


class PageReservations:
    """Load relevant identities in one query while holding the batch row lock."""

    def __init__(self, batch, pages, priors, slots, *, complete_chains=False):
        self.batch = batch
        self.slots = slots
        slot_pages = Q(batch=batch, sequence__in=slots)
        if not complete_chains:
            slot_pages &= Q(root_marker=1)
        self.pages = {page.pk: page for page in ScanPage.objects.filter(
            Q(pk__in=pages | priors) | Q(replaces_id__in=pages | priors)
            | slot_pages
        )}
        self.children = {page.replaces_id: page for page in self.pages.values() if page.replaces_id is not None}
        self.roots = {page.sequence: page for page in self.pages.values()
                      if page.batch_id == batch.pk and page.root_marker == 1}
        self.pending = []

    def reserve(self, page_id, sequence, prior, digest, size):
        existing = self.pages.get(page_id)
        if existing is not None:
            if (existing.batch_id, existing.sequence, existing.replaces_id, existing.sha256, existing.byte_count) != (
                self.batch.pk, sequence, prior, digest, size,
            ):
                raise ScanError(409, "evidence_metadata_conflict")
            return existing
        if prior is None:
            if sequence in self.roots:
                raise ScanError(409, "invalid_replacement_lineage")
        else:
            predecessor = self.pages.get(prior)
            if (predecessor is None or predecessor.batch_id != self.batch.pk or predecessor.sequence != sequence
                    or prior in self.children):
                raise ScanError(409, "invalid_replacement_lineage")
        page = ScanPage(id=page_id, batch=self.batch, sequence=sequence, replaces_id=prior,
                        sha256=digest, byte_count=size, root_marker=1 if prior is None else None)
        self.pages[page_id] = page
        if prior is None:
            self.roots[sequence] = page
        else:
            self.children[prior] = page
        self.pending.append(page)
        return page

    def ordered_chains(self):
        """Traverse complete reserved slots in physical order, including image-only pages."""
        expected = {page.pk for page in self.pages.values()
                    if page.batch_id == self.batch.pk and page.sequence in self.slots}
        visited = set()
        for slot, root in self.roots.items():
            if slot not in self.slots:
                continue
            chain = []
            page = root
            while page is not None:
                if page.pk in visited or page.pk not in expected or page.sequence != slot:
                    raise ScanError(409, "invalid_replacement_lineage")
                visited.add(page.pk)
                chain.append(page.pk)
                page = self.children.get(page.pk)
            yield chain
        if visited != expected:
            raise ScanError(409, "invalid_replacement_lineage")

    def persist(self):
        # Insert independent roots/existing-parent children together, then new descendants.
        pending_ids = {page.pk for page in self.pending}
        independent = [page for page in self.pending if page.replaces_id not in pending_ids]
        ScanPage.objects.bulk_create(independent)
        for page in self.pending:
            if page.replaces_id in pending_ids:
                page.save()
