from __future__ import annotations

import json
from contextlib import nullcontext
from functools import wraps

from django.contrib.contenttypes.models import ContentType
from django.db import connections, transaction
from django.db.models import F
from django.db.transaction import TransactionManagementError

from apps.tenants.models import SystemSetting

ACTIVE_ACADEMIC_YEAR_KEY = "ACTIVE_ACADEMIC_YEAR_CODE"
ACTIVE_ACADEMIC_TERM_KEY = "ACTIVE_TERM_CODE"
ACTIVE_SCOPE_KEYS = {ACTIVE_ACADEMIC_YEAR_KEY, ACTIVE_ACADEMIC_TERM_KEY}


def lock_active_scope(*, write=False):
    """Protect tenant overrides and global fallbacks with one transaction lock."""
    db = connections["default"]
    if not db.in_atomic_block:
        raise TransactionManagementError("Active academic scope requires a transaction.")
    # The unique metadata row exists before any tenant or scope setting does.
    anchor = ContentType.objects.filter(app_label="tenants", model="systemsetting")
    if db.vendor == "sqlite":
        if not anchor.update(model=F("model")):
            raise ContentType.DoesNotExist("The active-scope lock target is missing.")
    elif write or db.vendor not in {"mysql", "postgresql"}:
        anchor.select_for_update().get()
    else:
        clause = "LOCK IN SHARE MODE" if db.vendor == "mysql" else "FOR SHARE"
        table = db.ops.quote_name(ContentType._meta.db_table)
        with db.cursor() as cursor:
            cursor.execute(f"SELECT id FROM {table} WHERE app_label = %s AND model = %s {clause}",
                           ("tenants", "systemsetting"))
            if cursor.fetchone() is None:
                raise ContentType.DoesNotExist("The active-scope lock target is missing.")


def active_scope_write(fn):
    @wraps(fn)
    @transaction.atomic
    def locked(*args, **kwargs):
        lock_active_scope(write=True)
        return fn(*args, **kwargs)
    return locked


class SystemSettingService:
    @staticmethod
    def _cast_value(value: str, value_type: str):
        value_type = (value_type or "STRING").upper()
        if value_type == "INT":
            try:
                return int(value)
            except (TypeError, ValueError):
                return None
        if value_type == "BOOL":
            return str(value).lower() in {"1", "true", "yes", "on"}
        if value_type == "JSON":
            try:
                return json.loads(value)
            except (TypeError, json.JSONDecodeError):
                return None
        return value

    @classmethod
    def get(cls, key: str, tenant_id: int | None = None, default=None):
        setting = None
        if tenant_id is not None:
            setting = SystemSetting.objects.filter(
                setting_key=key, is_active=True, tenant_id=tenant_id
            ).first()
        if setting is None:
            setting = SystemSetting.objects.filter(
                setting_key=key, is_active=True, tenant__isnull=True
            ).first()
        if setting is None:
            return default
        return cls._cast_value(setting.setting_value, setting.value_type)

    @staticmethod
    def _stringify(value):
        if value is None:
            return ""
        if isinstance(value, bool):
            return "true" if value else "false"
        if isinstance(value, (dict, list)):
            return json.dumps(value)
        return str(value)

    @classmethod
    def set(
        cls,
        key: str,
        value,
        *,
        tenant_id: int | None = None,
        value_type: str = SystemSetting.ValueType.STRING,
        is_active: bool = True,
        description: str | None = None,
    ):
        # `description` is accepted for forward compatibility with callers,
        # but the current SystemSetting model does not persist it.
        changes_scope = key in ACTIVE_SCOPE_KEYS
        with transaction.atomic() if changes_scope else nullcontext():
            if changes_scope:
                lock_active_scope(write=True)
            setting, _ = SystemSetting.objects.update_or_create(
                tenant_id=tenant_id,
                setting_key=key,
                defaults={
                    "setting_value": cls._stringify(value),
                    "value_type": value_type,
                    "is_active": is_active,
                },
            )
            return setting
