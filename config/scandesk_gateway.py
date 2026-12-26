"""Restricted WSGI entry for the ScanDesk intake service."""
import re

INTAKE_MARKER = "tmp.scandesk_intake"
UUID_PATH = r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}"
RESULT_PATH = re.compile(r"^/api/scandesk/v1/batches/[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}/results/$")
EVIDENCE_PATH = re.compile(r"^/api/scandesk/v1/batches/[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}/pages/[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}/$")


def intake_kind(path):
    if RESULT_PATH.fullmatch(path):
        return "results"
    if EVIDENCE_PATH.fullmatch(path):
        return "evidence"
    return None


def dedicated_wsgi(application):
    """Only the two canonical POST paths may reach Django from this socket.

    The marker is an internal WSGI environment key, not a request header.
    Django still performs HTTPS, device, RBAC and academic validation.
    """
    def serve(environ, start_response):
        path = environ.get("PATH_INFO", "")
        raw = environ.get("RAW_URI", environ.get("REQUEST_URI", path))
        if (not intake_kind(path) or raw != path or environ.get("QUERY_STRING")
                or environ.get("SCRIPT_NAME")):
            status = "404 Not Found"
        elif environ.get("REQUEST_METHOD") != "POST":
            status = "405 Method Not Allowed"
        elif environ.get("wsgi.url_scheme") != "https":
            status = "403 Forbidden"
        else:
            scoped = environ.copy()
            scoped[INTAKE_MARKER] = True
            return application(scoped, start_response)

        headers = [("Content-Length", "0"), ("Cache-Control", "no-store")]
        if status.startswith("405"):
            headers.append(("Allow", "POST"))
        start_response(status, headers)
        return [b""]

    return serve
