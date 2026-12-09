"""Isolated CML validation: no dotenv, normal database, disk media or email delivery."""
import os
from pathlib import Path

from config.settings.base import *  # noqa: F401,F403

SECRET_KEY = "synthetic-cml-validation-only"
DATABASES = {"default": {"ENGINE": "django.db.backends.sqlite3", "NAME": ":memory:"}}
# An explicitly supplied disposable SQLite file supports multi-connection tests.
if os.environ.get("CML_DISPOSABLE_TEST_DB"):
    disposable_db = Path(os.environ["CML_DISPOSABLE_TEST_DB"]).resolve()
    if disposable_db != (BASE_DIR / "cml-validation.sqlite3").resolve():  # noqa: F405
        raise ValueError("CML_DISPOSABLE_TEST_DB must be this worktree's cml-validation.sqlite3")
    DATABASES["default"]["TEST"] = {"NAME": str(disposable_db)}
LOGGING = {"version": 1, "disable_existing_loggers": False,
           "handlers": {"console": {"class": "logging.StreamHandler"}},
           "root": {"handlers": ["console"], "level": "ERROR"}}
PASSWORD_HASHERS = ["django.contrib.auth.hashers.MD5PasswordHasher"]
EMAIL_BACKEND = "django.core.mail.backends.locmem.EmailBackend"
ALLOWED_HOSTS = ["testserver", "localhost"]
STORAGES = {"default": {"BACKEND": "django.core.files.storage.InMemoryStorage"},
            "staticfiles": {"BACKEND": "django.contrib.staticfiles.storage.StaticFilesStorage"}}
