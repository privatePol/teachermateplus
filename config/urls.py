from django.conf import settings
from django.contrib import admin
from django.conf.urls.static import static
from django.urls import include, path

from apps.assessment_checking.urls import portal_patterns, scan_api_patterns

urlpatterns = [
    path("api/scandesk/v1/", include((scan_api_patterns, "scandesk_api"))),
    path(f"{settings.DJANGO_ADMIN_PATH}/", admin.site.urls),
    path("", include("apps.accounts.urls")),
    path("", include("apps.admin_portal.urls")),
    path("", include("apps.faculty_portal.urls")),
    path("", include("apps.faculty_attendance.urls")),
    path("", include("apps.exit_pulse.urls")),
    path("", include("apps.orientation_feedback.urls")),
    path("", include("apps.quitizz.urls")),
    path("", include("apps.departmental_exams.urls")),
    path("", include("apps.student_portal.urls")),
    path("faculty/assessment-checking/", include((portal_patterns("FACULTY"), "assessment_checking_faculty"))),
    path("admin-portal/assessment-checking/", include((portal_patterns("ADMIN"), "assessment_checking_admin"))),
]

if settings.DEBUG:
    urlpatterns += static(settings.MEDIA_URL, document_root=settings.MEDIA_ROOT)

if getattr(settings, "DEBUG_TOOLBAR_ENABLED", False):
    urlpatterns.append(path("__debug__/", include("debug_toolbar.urls")))
