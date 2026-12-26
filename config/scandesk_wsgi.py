"""Gunicorn application factories for the two isolated environment sockets."""
import os

from django.conf import settings
from django.core.exceptions import ImproperlyConfigured

from config.scandesk_gateway import dedicated_wsgi


def _application(expected):
    os.environ.setdefault("DJANGO_SETTINGS_MODULE", "config.settings")
    # Validate before importing the Django WSGI application. Refuse local or
    # mismatched deployment configuration and accidental SQLite fallback.
    if (settings.SETTINGS_MODULE not in {"config.settings", "config.settings.production"}
            or settings.DJANGO_ENV != "production" or settings.QUITIZZ_DEPLOYMENT != expected
            or not settings.SCANDESK_REQUIRE_DEDICATED_INTAKE
            or settings.DATABASES["default"]["ENGINE"] != "django.db.backends.mysql"):
        raise ImproperlyConfigured("ScanDesk intake environment does not match its service.")
    from config.wsgi import application
    return dedicated_wsgi(application)


def production():
    return _application("production")


def staging():
    return _application("staging")
