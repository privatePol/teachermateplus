"""Local contract tests for the dedicated socket and inactive config templates."""
from configparser import ConfigParser
from pathlib import Path
import re
import uuid

from django.conf import settings
from django.core.exceptions import ImproperlyConfigured
from django.test import SimpleTestCase, override_settings

from config.scandesk_gateway import INTAKE_MARKER, dedicated_wsgi, intake_kind
from config import scandesk_wsgi


class DedicatedGatewayTests(SimpleTestCase):
    def test_two_post_paths_only_and_internal_marker(self):
        batch, page = str(uuid.uuid4()), str(uuid.uuid4())
        result = f"/api/scandesk/v1/batches/{batch}/results/"
        evidence = f"/api/scandesk/v1/batches/{batch}/pages/{page}/"
        seen = []

        def application(environ, start):
            seen.append(environ)
            start("200 OK", [])
            return [b"ok"]

        wrapped = dedicated_wsgi(application)

        def request(path, method="POST", scheme="https", **overrides):
            env = {"PATH_INFO": path, "RAW_URI": path, "REQUEST_METHOD": method,
                   "wsgi.url_scheme": scheme, "QUERY_STRING": "", "SCRIPT_NAME": "",
                   "HTTP_TMP_SCANDESK_INTAKE": "true", **overrides}
            status = []
            body = b"".join(wrapped(env, lambda value, headers: status.append(value)))
            self.assertNotIn(INTAKE_MARKER, env)
            return status[0], body

        for path in (result, evidence):
            self.assertEqual(request(path), ("200 OK", b"ok"))
            self.assertIs(seen[-1][INTAKE_MARKER], True)
        for path in ("/faculty/assessment-checking/", "/api/scandesk/v1/activate/",
                     "/api/scandesk/v1/status/", result.rstrip("/"), result.upper(),
                     result.replace(batch, "no-uuid"), result + "other", evidence + "/"):
            self.assertTrue(request(path)[0].startswith("404"), path)
        self.assertTrue(request(result, RAW_URI=result.replace("/results/", "/%72esults/"))[0].startswith("404"))
        self.assertTrue(request(result, QUERY_STRING="x=1")[0].startswith("404"))
        self.assertTrue(request(result, SCRIPT_NAME="/else")[0].startswith("404"))
        self.assertTrue(request(result, method="GET")[0].startswith("405"))
        self.assertTrue(request(result, scheme="http")[0].startswith("403"))
        self.assertEqual(len(seen), 2)

    @override_settings(DJANGO_ENV="production", QUITIZZ_DEPLOYMENT="staging",
                       SCANDESK_REQUIRE_DEDICATED_INTAKE=True)
    def test_production_factory_rejects_staging_environment(self):
        with self.assertRaises(ImproperlyConfigured):
            scandesk_wsgi.production()

    @override_settings(SETTINGS_MODULE="config.settings.local", DJANGO_ENV="production",
                       QUITIZZ_DEPLOYMENT="staging", SCANDESK_REQUIRE_DEDICATED_INTAKE=True)
    def test_dedicated_factory_rejects_mislabeled_local_settings(self):
        with self.assertRaises(ImproperlyConfigured):
            scandesk_wsgi.staging()

    @override_settings(DJANGO_ENV="local", QUITIZZ_DEPLOYMENT="local",
                       SCANDESK_REQUIRE_DEDICATED_INTAKE=False)
    def test_dedicated_factory_rejects_local_environment(self):
        for factory in (scandesk_wsgi.production, scandesk_wsgi.staging):
            with self.assertRaises(ImproperlyConfigured):
                factory()


class InactiveTemplateTests(SimpleTestCase):
    root = Path(settings.BASE_DIR) / "ops" / "scandesk-intake"

    def test_environment_socket_and_route_contract(self):
        batch, page = str(uuid.uuid4()), str(uuid.uuid4())
        result = f"/api/scandesk/v1/batches/{batch}/results/"
        evidence = f"/api/scandesk/v1/batches/{batch}/pages/{page}/"
        shared = (self.root / "nginx/shared-http.conf").read_text(encoding="utf-8")
        routes = re.findall(r'"~(\^[^"]+\$)" (results|evidence);', shared)
        self.assertEqual(len(routes), 2)
        for path, kind in ((result, "results"), (evidence, "evidence"), (result.rstrip("/"), None),
                           (evidence + "?extra=1", None), (result.replace("/results/", "/%72esults/"), None)):
            matches = [label for pattern, label in routes if re.fullmatch(pattern, path)]
            self.assertEqual(matches, [kind] if kind else [])
            self.assertEqual(intake_kind(path), kind)

        for env, tag, name, user in (
            ("production", "prod", "teachermateplus-scandesk-intake", "teachermateplus"),
            ("staging", "stg", "teachermateplus-staging-scandesk-intake", "teachermateplus_staging"),
        ):
            service = (self.root / f"systemd/{name}.service").read_text(encoding="utf-8")
            socket = (self.root / f"systemd/{name}.socket").read_text(encoding="utf-8")
            http = (self.root / f"nginx/{env}-http.conf").read_text(encoding="utf-8")
            server = (self.root / f"nginx/{env}-server.conf").read_text(encoding="utf-8")
            unit = ConfigParser(interpolation=None, strict=True)
            unit.read_string(service)
            listener = ConfigParser(interpolation=None, strict=True)
            listener.read_string(socket)
            self.assertEqual(unit["Service"]["Sockets"], f"{name}.socket")
            self.assertEqual(listener["Socket"]["Service"], f"{name}.service")
            self.assertEqual(unit["Unit"]["Requires"], f"{name}.socket")
            self.assertIn(f"{name}.socket", unit["Unit"]["After"].split())
            self.assertEqual(
                [(key, value) for key, value in listener["Socket"].items() if key.startswith("listen")],
                [("listenstream", f"/run/{name}.sock")],
            )
            self.assertEqual(listener["Socket"]["Accept"], "no")
            self.assertIn(f"SocketUser={user}", socket)
            self.assertIn("SocketMode=0660", socket)
            self.assertIn("SocketGroup=www-data", socket)
            self.assertIn("Backlog=8", socket)
            self.assertIn(f"User={user}", service)
            self.assertIn(f"Group={user}", service)
            self.assertIn(f"config.scandesk_wsgi:{env}()", service)
            command = unit["Service"]["ExecStart"]
            self.assertIn("--workers 2 --worker-class sync", command)
            self.assertNotRegex(command, r"(?:^|\s)(?:--bind(?:=|\s|$)|-b\S*)")
            self.assertNotIn("fd://", command)
            self.assertIn("--no-control-socket", command.split())
            self.assertIn("CPUQuota=200%", service)
            self.assertIn("MemoryHigh=1536M", service)
            self.assertIn("MemoryMax=2G", service)
            self.assertIn(f"server unix:/run/{name}.sock;", http)
            self.assertIn(f"zone=tmp_scan_{tag}_results_rate:1m rate=6r/s;", http)
            self.assertIn(f"zone=tmp_scan_{tag}_evidence_rate:1m rate=1r/s;", http)
            self.assertEqual(re.findall(r'location ~ "(\^[^"]+\$)"', server), [pattern for pattern, _ in routes])
            self.assertEqual(server.count(f"proxy_pass http://tmp_scan_{tag}_backend;"), 2)
            self.assertEqual(server.count(f"limit_conn tmp_scan_{tag}_total 6;"), 2)
            self.assertEqual(server.count(f"limit_conn tmp_scan_{tag}_evidence 1;"), 1)
            self.assertIn(f"limit_req zone=tmp_scan_{tag}_results_rate burst=4 nodelay;", server)
            self.assertIn(f"limit_req zone=tmp_scan_{tag}_evidence_rate burst=1 nodelay;", server)
            self.assertIn("client_max_body_size 128k;", server)
            self.assertIn("client_max_body_size 12m;", server)
            self.assertIn("location /api/scandesk/v1/batches/ { return 404; }", server)
            self.assertEqual(server.count("add_header Retry-After 10 always;"), 2)
            self.assertEqual(server.count("limit_req_dry_run off;"), 2)
            self.assertEqual(server.count("limit_conn_dry_run off;"), 2)
            self.assertNotIn("gunicorn.sock", server.replace(f"{name}.sock", ""))
        common = (self.root / "nginx/proxy-common.conf").read_text(encoding="utf-8")
        self.assertIn("proxy_request_buffering on;", common)
        self.assertIn("proxy_next_upstream off;", common)
        self.assertIn("proxy_set_header X-Forwarded-Proto $scheme;", common)
        disabled = (self.root / "nginx/disabled-server.conf").read_text(encoding="utf-8")
        self.assertNotIn("proxy_pass", disabled)
        self.assertEqual(disabled.count("return 503;"), 2)


    def test_provisional_admission_model_mixed_burst(self):
        """Deterministic capacity model, not an Nginx runtime test."""
        server = (self.root / "nginx/staging-server.conf").read_text(encoding="utf-8")
        http = (self.root / "nginx/staging-http.conf").read_text(encoding="utf-8")
        total = int(re.search(r"limit_conn tmp_scan_stg_total (\d+);", server)[1])
        image_limit = int(re.search(r"limit_conn tmp_scan_stg_evidence (\d+);", server)[1])
        rate = int(re.search(r"zone=tmp_scan_stg_results_rate:1m rate=(\d+)r/s;", http)[1])
        burst = int(re.search(r"limit_req zone=tmp_scan_stg_results_rate burst=(\d+)", server)[1])
        active, images, tokens, last = 0, 0, float(burst + 1), 0.0

        def admit(kind, now):
            nonlocal active, images, tokens, last
            tokens = min(burst + 1, tokens + max(0, now - last) * rate)
            last = now
            if active >= total or (kind == "evidence" and images >= image_limit):
                return 429
            if kind == "results":
                if tokens < 1:
                    return 429
                tokens -= 1
            else:
                images += 1
            active += 1
            return 200

        def complete(kind):
            nonlocal active, images
            active -= 1
            if kind == "evidence":
                images -= 1

        first = [admit("results", 0) for _ in range(30)]
        self.assertEqual(first.count(200), 5)
        self.assertEqual(first.count(429), 25)
        self.assertEqual(admit("evidence", 0), 200)
        self.assertEqual(active, total)
        self.assertEqual(admit("evidence", 0), 429)
        complete("results")
        self.assertEqual(admit("evidence", 1), 429)
        complete("evidence")
        self.assertEqual(admit("evidence", 2), 200)
        self.assertEqual(images, 1)
        complete("evidence")
        while active:
            complete("results")
        for index in range(25):
            self.assertEqual(admit("results", 10 + index / 5), 200)
            complete("results")
        self.assertEqual(active, 0)
