from django.urls import path

from . import review_views, scan_launch, scan_results, scan_views, views


def portal_patterns(portal):
    routes = []
    if portal == "ADMIN":
        from .contestation import contest
        routes.extend([
            path("contestation/", contest, name="contest"),
            path("contestation/<int:receipt_id>/", contest, name="contest_original"),
        ])
    if portal == "FACULTY":
        from .posting_views import post_scores
        routes.extend([
            path("assessment/<int:assessment_id>/paper/", views.activity_paper, name="activity_paper"),
            path("offering/<int:offering_id>/activity/<int:activity_id>/", views.activity_view, name="activity"),
            path("offering/<int:offering_id>/examination/", views.examination_view, name="examination"),
            path("assessment/<int:assessment_id>/post/", post_scores, name="post_scores"),
            path("assessment/<int:assessment_id>/scandesk/connect/", scan_launch.connect, name="scan_connect"),
            path("assessment/<int:assessment_id>/scandesk/connect/poll/", scan_launch.connect_poll, name="scan_connect_poll"),
            path("assessment/<int:assessment_id>/scandesk/approve/", scan_launch.approve, name="scan_launch"),
        ])
    return routes + [
        path("", views.index, {"portal": portal}, name="index"),
        path("offering/<int:offering_id>/", views.offering_view, {"portal": portal}, name="offering"),
        path("assessment/<int:assessment_id>/", views.detail, {"portal": portal}, name="detail"),
        path("assessment/<int:assessment_id>/review/", review_views.workspace, {"portal": portal}, name="review_workspace"),
        path("assessment/<int:assessment_id>/review/<uuid:result_id>/", review_views.result_detail,
             {"portal": portal}, name="review_result"),
        path("assessment/<int:assessment_id>/review/<uuid:result_id>/evidence/", review_views.evidence,
             {"portal": portal}, name="review_evidence"),
        path("assessment/<int:assessment_id>/scandesk/", scan_views.devices, {"portal": portal}, name="devices"),
    ]


scan_api_patterns = [
    path("launch/announce/", scan_launch.announce, name="launch_announce"),
    path("activate/", scan_views.activate, name="activate"),
    path("status/", scan_views.status, name="status"),
    path("batches/<uuid:batch_id>/results/", scan_results.submit, name="results"),
    path("batches/<uuid:batch_id>/pages/<uuid:page_id>/", scan_views.upload, name="upload"),
]
