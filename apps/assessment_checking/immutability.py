from django.core.exceptions import ValidationError
from django.db import models


class ImmutableQuerySet(models.QuerySet):
    def update(self, **kwargs):
        raise ValidationError("Use authorized Assessment Checking services.")

    def bulk_update(self, objs, fields, batch_size=None):
        raise ValidationError("Assessment checking records cannot be bulk updated.")

    def bulk_create(self, objs, batch_size=None, ignore_conflicts=False, update_conflicts=False,
                    update_fields=None, unique_fields=None):
        if ignore_conflicts or update_conflicts:
            raise ValidationError("Assessment checking records require insert-only writes.")
        return super().bulk_create(objs, batch_size=batch_size)

    def delete(self):
        raise ValidationError("Assessment checking history is retained.")


class ImmutableEvidence(models.Model):
    """Persist identity and evidence without rewriting prior records."""

    objects = ImmutableQuerySet.as_manager()

    class Meta:
        abstract = True
        base_manager_name = "objects"

    def save_base(self, raw=False, force_insert=False, force_update=False, using=None, update_fields=None):
        if not self._state.adding or force_update or update_fields is not None:
            raise ValidationError("Assessment checking records are immutable.")
        # Django otherwise tries UPDATE first when a new object supplies an explicit primary key.
        return super().save_base(raw=raw, force_insert=True, using=using)

    def delete(self, *args, **kwargs):
        raise ValidationError("Assessment checking history is retained.")
