"""Opt-in local MariaDB concurrent result intake benchmark; synthetic data only."""
import ctypes
import hashlib
import json
import os
import secrets
import statistics
import uuid
from concurrent.futures import ProcessPoolExecutor, ThreadPoolExecutor
from collections import Counter
from contextlib import ExitStack
from datetime import timedelta
from threading import Barrier
from time import perf_counter, process_time
from unittest import skipUnless

from django.db import close_old_connections, connections
from django.test import Client, override_settings
from django.urls import reverse
from django.utils import timezone

from apps.academics.models import FacultyAssignment
from apps.academics.services import AcademicGovernanceService
from apps.core.services.settings import SystemSettingService
from apps.departmental_exams import tests_personalized_answer_sheets as fixtures
from apps.departmental_exams.stage4_test_support import Stage4TransactionTestCase
from apps.rbac.models import Permission
from apps.tenants.models import Campus, Department

from . import services
from .models import ScanDevice, ScanResult
from .scan_views import _digest
from .performance_probe import (database_status, initialize_wsgi_worker, measure_request,
                                warm_wsgi_worker, wsgi_request)


def percentile(values, p=95):
    return sorted(values)[(p * len(values) + 99) // 100 - 1]

def p95(values):
    return percentile(values)


def database_cpu_seconds(pid):
    from ctypes import wintypes
    library = ctypes.WinDLL("kernel32", use_last_error=True)
    library.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    library.OpenProcess.restype = wintypes.HANDLE
    library.GetProcessTimes.argtypes = [wintypes.HANDLE, *([ctypes.POINTER(wintypes.FILETIME)] * 4)]
    library.CloseHandle.argtypes = [wintypes.HANDLE]
    handle = library.OpenProcess(0x1000, False, pid)
    if not handle:
        raise ctypes.WinError(ctypes.get_last_error())
    clocks = [wintypes.FILETIME() for _ in range(4)]
    try:
        if not library.GetProcessTimes(handle, *(ctypes.byref(value) for value in clocks)):
            raise ctypes.WinError(ctypes.get_last_error())
        return sum((value.dwHighDateTime << 32) + value.dwLowDateTime for value in clocks[2:]) / 1e7
    finally:
        library.CloseHandle(handle)


@skipUnless(os.getenv("TMP_SCANDESK_LOADBENCH") == "1", "Opt-in isolated MariaDB benchmark")
@override_settings(ALLOWED_HOSTS=["testserver"])
class IntakeLoadBenchmark(Stage4TransactionTestCase):
    _student = fixtures.PersonalizedAnswerSheetTests._student

    def test_thirty_operators_with_existing_faculty_detail_workflow(self):
        self.assertEqual(connections["default"].vendor, "mysql")
        pid = int(os.environ["TMP_SCANDESK_DB_PID"])
        SystemSettingService.set("FEATURE_ASSESSMENT_CHECKING_ENABLED", True, tenant_id=self.tenant.pk, value_type="BOOL")
        AcademicGovernanceService.set_active_scope(tenant_id=self.tenant.pk, academic_year=self.year, term=self.term)
        Permission.objects.get_or_create(code=services.FACULTY_PERMISSION,
                                         defaults={"module": "assessment_checking", "action": "manage_own"})
        Permission.objects.get_or_create(code="faculty_portal.access",
                                         defaults={"module": "faculty_portal", "action": "access"})
        devices = []
        probes = []
        cycle = self.make_cycle()
        for region in range(3):
            self.campus = Campus.objects.create(tenant=self.tenant, code=f"B{region}", name=f"Benchmark {region}")
            self.department = Department.objects.create(tenant=self.tenant, campus=self.campus, code="B", name="Benchmark")
            for index in range(10):
                suffix = f"{region}-{index}"
                self.parent = self.make_course(cycle=cycle, code=f"Benchmark-{suffix}")
                self.offering = self.parent.offering_snapshots.get().offering
                actor = self.make_user(f"bench-{suffix}", self.department,
                                       ("faculty_portal.access", services.FACULTY_PERMISSION))
                FacultyAssignment.objects.create(tenant=self.tenant, campus=self.campus, offering=self.offering,
                                                 faculty_user=actor, response_status="ACCEPTED")
                assessment = services.register(actor, self.offering.pk, portal="FACULTY",
                                               title="Synthetic load", question_count=75, answers="A" * 75)
                secret = secrets.token_urlsafe(32)
                device = ScanDevice.objects.create(
                    assessment=assessment, operator=actor, portal="FACULTY", label="Load fixture",
                    credential_digest=_digest(secret), account_stamp=_digest(actor.get_session_auth_hash()),
                    expires_at=timezone.now() + timedelta(hours=1), activated_at=timezone.now(),
                )
                rows = []
                for slot in range(1, 11):
                    enrollment = self._student(f"B-{suffix}-{slot}")
                    issue = services.issue_sheet(actor, assessment.sittings.get().pk, enrollment.pk, portal="FACULTY")
                    rows.append({"slot": slot, "prior": None, "qr": services.qr_token(issue), "image_sha256": "1" * 64,
                                 "bytes": 1500000, "worker": "1.4.2", "layout": services.LAYOUT_VERSION,
                                 "count": 75, "marks": "As" * 75})
                devices.append((f"Bearer {device.pk}.{secret}", rows))
                if index in (0, 5):
                    client = Client()
                    client.force_login(actor)
                    probes.append((client, reverse("assessment_checking_faculty:detail", args=[assessment.pk])))
        for client, path in probes:
            self.assertEqual(client.get(path, secure=True).status_code, 200)
        history_sql = {}

        def remember(execute, sql, params, many, context):
            if "assessment_checking_answersheetissue" in sql.lower() and sql.lstrip().upper().startswith("SELECT"):
                history_sql.setdefault(sql, params)
            return execute(sql, params, many, context)

        with connections["default"].execute_wrapper(remember):
            self.assertEqual(probes[0][0].get(probes[0][1], secure=True).status_code, 200)
        plans = []
        with connections["default"].cursor() as cursor:
            for sql, params in history_sql.items():
                cursor.execute("EXPLAIN " + sql, params)
                columns = [field[0] for field in cursor.description]
                plans.append([{key: value for key, value in zip(columns, row)
                               if key in {"table", "type", "key", "rows", "Extra"}} for row in cursor.fetchall()])
        print("Gate 5C-B.1 history EXPLAIN: " + json.dumps(plans, default=str), flush=True)

        mode = os.getenv("TMP_SCANDESK_BENCH_MODE", "thread")
        if mode in {"process", "both", "isolated"}:
            self._process_benchmark(pid, devices, probes, isolated=mode == "isolated")
            if mode in {"process", "isolated"}:
                return

        def phase(loaded):
            # Repeat independent synchronous bursts, measuring actual MariaDB process CPU
            # and an existing faculty detail request in the same local WSGI process.
            intake, workflow, result_codes = [], [], []
            intake_profiles, view_profiles, schedule_waits = [], [], []
            before_db = database_status()
            process_start = process_time()
            burst_release = [0.0]
            cpu_start, started = database_cpu_seconds(pid), perf_counter()
            with ThreadPoolExecutor(max_workers=36) as executor:
                def probe(client, route, barrier):
                    close_old_connections()
                    try:
                        barrier.wait(timeout=15)
                        delay = (perf_counter() - burst_release[0]) * 1000
                        with measure_request() as profile:
                            status = client.get(route, secure=True).status_code
                        return status, profile, delay
                    finally:
                        connections["default"].close()

                def upload(bearer, rows, barrier):
                    close_old_connections()
                    try:
                        pages = [dict(row, id=str(uuid.uuid4()), page=str(uuid.uuid4())) for row in rows]
                        data = json.dumps(pages, separators=(",", ":")).encode()
                        route = reverse("scandesk_api:results", args=[uuid.uuid4()])
                        barrier.wait(timeout=15)
                        delay = (perf_counter() - burst_release[0]) * 1000
                        with measure_request() as profile:
                            response = Client().post(route, data=data, content_type="application/json", secure=True,
                                                     HTTP_AUTHORIZATION=bearer,
                                                     HTTP_X_SCAN_RESULT_SHA256=hashlib.sha256(data).hexdigest())
                        return response.status_code, profile, delay
                    finally:
                        connections["default"].close()

                for _ in range(6):
                    barrier = Barrier(len(probes) + (len(devices) if loaded else 0),
                                      action=lambda: burst_release.__setitem__(0, perf_counter()))
                    views = [executor.submit(probe, client, route, barrier) for client, route in probes]
                    requests = [executor.submit(upload, bearer, rows, barrier) for bearer, rows in devices] if loaded else []
                    for call in views:
                        status, profile, delay = call.result(60)
                        self.assertEqual(status, 200)
                        workflow.append(profile.elapsed_ms)
                        view_profiles.append(profile)
                        schedule_waits.append(delay)
                    for call in requests:
                        status, profile, delay = call.result(60)
                        result_codes.append(status)
                        intake.append(profile.elapsed_ms)
                        intake_profiles.append(profile)
                        schedule_waits.append(delay)
            duration = perf_counter() - started
            cpu = (database_cpu_seconds(pid) - cpu_start) * 100 / (duration * os.cpu_count())
            after_db = database_status()

            def summarize(profiles):
                if not profiles:
                    return {}
                shapes = Counter()
                for profile in profiles:
                    shapes.update(profile.sql_shapes)
                return {
                    "n": len(profiles), "queries_median": statistics.median(p.queries for p in profiles),
                    "sql_ms_p50": statistics.median(p.sql_ms for p in profiles), "sql_ms_p95": p95([p.sql_ms for p in profiles]),
                    "transaction_p95_ms": p95([p.transaction_ms for p in profiles]), "connect_ms_p95": p95([p.connect_ms for p in profiles]), "thread_cpu_ms_p95": p95([p.cpu_ms for p in profiles]),
                    "elapsed_ms_p95": p95([p.elapsed_ms for p in profiles]),
                    "top_sql_shapes": shapes.most_common(6),
                }

            print("Gate 5C-B.1 profile: " + json.dumps({
                "loaded": loaded, "wall_seconds": duration, "throughput_rps": len(result_codes) / duration,
                "launch_delay_p95_ms": p95(schedule_waits),
                "app_cpu_pct_host": (process_time() - process_start) * 100 / (duration * os.cpu_count()),
                "db_cpu_pct_host": cpu, "db_counter_delta": {key: after_db[key] - value for key, value in before_db.items()},
                "db_max_used_connections": after_db.get("max_used_connections"),
                "workflow": summarize(view_profiles), "intake": summarize(intake_profiles),
            }), flush=True)
            return workflow, intake, result_codes, cpu

        before = ScanResult.objects.count()
        base, _, _, base_cpu = phase(False)
        workflows, intake, codes, mixed_cpu = phase(True)
        print("Gate 5C-B MariaDB load: " + json.dumps({
            "operators": len(devices), "campuses": 3, "successful": codes.count(200),
            "total": len(codes), "baseline_workflow_p95_ms": p95(base), "mixed_workflow_p95_ms": p95(workflows),
            "workflow_p95_increase_percent": 100 * (p95(workflows) / p95(base) - 1),
            "intake_median_ms": statistics.median(intake), "intake_p95_ms": p95(intake),
            "intake_p99_ms": percentile(intake, 99),
            "database_cpu_increase_pp": mixed_cpu - base_cpu,
        }), flush=True)
        self.assertEqual(set(codes), {200})
        self.assertEqual(ScanResult.objects.count() - before, 1800)


    def _process_benchmark(self, pid, devices, probes, *, isolated=False):
        from django.conf import settings
        from random import Random

        database = connections["default"].settings_dict
        repeats = int(os.getenv("TMP_SCANDESK_BENCH_REPEAT", "2"))
        workers = 3  # retained Windows diagnostic configuration, not verified production
        with ExitStack() as stack:
            args = (database["NAME"], database["HOST"], database["PORT"])
            executor = stack.enter_context(ProcessPoolExecutor(
                max_workers=workers, initializer=initialize_wsgi_worker,
                initargs=(*args, False, isolated),
            ))
            intake_executor = stack.enter_context(ProcessPoolExecutor(
                max_workers=2, initializer=initialize_wsgi_worker,
                initargs=(*args, True, True),
            )) if isolated else executor
            if isolated:
                intake_route = reverse("scandesk_api:results", args=[uuid.uuid4()])
                warming = [intake_executor.submit(warm_wsgi_worker) for _ in range(4)]
                intake_workers = {future.result(timeout=60) for future in warming}
                self.assertEqual(len(intake_workers), 2)
                arrived = perf_counter()
                warm_intake = [intake_executor.submit(wsgi_request,
                               ("intake", intake_route, {}, b"", arrived)) for _ in range(4)]
                self.assertEqual({future.result(timeout=60)[0] for future in warm_intake}, {401})
            warmed = {future.result(timeout=60) for future in
                      [executor.submit(warm_wsgi_worker) for _ in range(workers * 2)]}
            self.assertEqual(len(warmed), workers)
            # Import URLs and render the ordinary authenticated route in each
            # worker before the timed phases. A cold URL import biased the
            # first baseline in the earlier diagnostic run.
            arrived = perf_counter()
            warm_views = [
                executor.submit(wsgi_request, ("workflow", route,
                    {"HTTP_COOKIE": f"{settings.SESSION_COOKIE_NAME}={client.cookies[settings.SESSION_COOKIE_NAME].value}"},
                    b"", arrived))
                for client, route in probes
            ]
            warm_results = [future.result(timeout=60) for future in warm_views]
            self.assertEqual({result[0] for result in warm_results}, {200})
            self.assertEqual(len({result[3] for result in warm_results}), workers)
            if isolated:
                # A valid canonical intake path sent to the regular pool must
                # be unavailable even when the caller supplies a forged header.
                regular_probe = executor.submit(wsgi_request, (
                    "intake", intake_route, {"HTTP_TMP_SCANDESK_INTAKE": "true"}, b"", perf_counter()))
                self.assertEqual(regular_probe.result(timeout=60)[0], 503)

            def phase(loaded, run):
                profile_by_kind = {"intake": [], "workflow": []}
                queue_by_kind = {"intake": [], "workflow": []}
                submitted_rows = {}
                processes = set()
                process_by_kind = {"intake": set(), "workflow": set()}
                codes = []
                before_db = database_status()
                cpu_start, started = database_cpu_seconds(pid), perf_counter()
                for burst in range(6):
                    tasks = [("workflow", route,
                              {"HTTP_COOKIE": f"{settings.SESSION_COOKIE_NAME}={client.cookies[settings.SESSION_COOKIE_NAME].value}"},
                              b"") for client, route in probes]
                    if loaded:
                        for bearer, rows in devices:
                            pages = [dict(row, id=str(uuid.uuid4()), page=str(uuid.uuid4())) for row in rows]
                            for page in pages:
                                submitted_rows[page["id"]] = page
                            data = json.dumps(pages, separators=(",", ":")).encode()
                            route = reverse("scandesk_api:results", args=[uuid.uuid4()])
                            tasks.append(("intake", route,
                                          {"HTTP_AUTHORIZATION": bearer, "CONTENT_TYPE": "application/json",
                                           "CONTENT_LENGTH": str(len(data)),
                                           "HTTP_X_SCAN_RESULT_SHA256": hashlib.sha256(data).hexdigest()}, data))
                    # Fixed shuffle removes preferential queue placement while
                    # preserving arrival of all 36 operations in one burst.
                    Random(57100 + burst).shuffle(tasks)
                    arrived = perf_counter()
                    pending = [(task, (intake_executor if task[0] == "intake" else executor)
                                .submit(wsgi_request, (*task, arrived))) for task in tasks]
                    for task, future in pending:
                        status, profile, queue_ms, process, receipt = future.result(timeout=120)
                        kind = task[0]
                        processes.add(process)
                        process_by_kind[kind].add(process)
                        self.assertEqual(status, 200)
                        if kind == "intake":
                            codes.append(status)
                            expected = {(row["id"], row["page"]) for row in json.loads(task[3])}
                            self.assertEqual(set(receipt), expected)
                        profile_by_kind[kind].append(profile)
                        queue_by_kind[kind].append(queue_ms)
                duration = perf_counter() - started
                cpu = (database_cpu_seconds(pid) - cpu_start) * 100 / (duration * os.cpu_count())
                after_db = database_status()
                verified = 0
                if loaded:
                    records = ScanResult.objects.in_bulk(submitted_rows)
                    self.assertEqual(len(records), len(submitted_rows))
                    for result_id, page in submitted_rows.items():
                        record = records[uuid.UUID(result_id)]
                        self.assertEqual(record.page_id, uuid.UUID(page["page"]))
                        self.assertEqual(record.payload, page)
                        verified += 1
                    self.assertEqual(len(codes), 180)
                    if isolated:
                        self.assertEqual(len(process_by_kind["intake"]), 2)
                        self.assertFalse(process_by_kind["intake"] & process_by_kind["workflow"])

                def summarize(kind):
                    profiles = profile_by_kind[kind]
                    waits = queue_by_kind[kind]
                    if not profiles:
                        return {}
                    total = [p.elapsed_ms + wait for p, wait in zip(profiles, waits, strict=True)]
                    return {
                        "count": len(profiles), "p50_ms": statistics.median(total),
                        "p95_ms": p95(total), "p99_ms": percentile(total, 99),
                        "service_p95_ms": p95([p.elapsed_ms for p in profiles]),
                        "queue_p95_ms": p95(waits), "queue_p99_ms": percentile(waits, 99),
                        "sql_p95_ms": p95([p.sql_ms for p in profiles]),
                        "connect_p95_ms": p95([p.connect_ms for p in profiles]),
                        "transaction_p95_ms": p95([p.transaction_ms for p in profiles]),
                        "cpu_p95_ms": p95([p.cpu_ms for p in profiles]),
                        "median_queries": statistics.median(p.queries for p in profiles),
                    }

                report = {
                    "run": run, "loaded": loaded, "isolated": isolated, "workers": len(processes),
                    "worker_counts": {k: len(v) for k, v in process_by_kind.items()},
                    "wall_seconds": duration, "successful_submissions": len(codes),
                    "verified_rows": verified, "throughput_rps": len(codes) / duration,
                    "db_cpu_pct_host": cpu,
                    "app_thread_cpu_pct_host": sum(p.cpu_ms for group in profile_by_kind.values() for p in group)
                                                / (duration * os.cpu_count() * 10),
                    "db_counter_delta": {key: after_db[key] - value for key, value in before_db.items()},
                "db_max_used_connections": after_db.get("max_used_connections"),
                    "intake": summarize("intake"), "workflow": summarize("workflow"),
                }
                print(("Gate 5C-B.3 isolated WSGI: " if isolated else "Gate 5C-B.1 bounded WSGI: ") + json.dumps(report), flush=True)
                return report

            for run in range(1, repeats + 1):
                base = phase(False, run)
                mixed = phase(True, run)
                print(("Gate 5C-B.3 isolated comparison: " if isolated else "Gate 5C-B.1 bounded comparison: ") + json.dumps({
                    "run": run, "workflow_p95_delta_pct":
                        (mixed["workflow"]["p95_ms"] / base["workflow"]["p95_ms"] - 1) * 100,
                    "database_cpu_increase_pp": mixed["db_cpu_pct_host"] - base["db_cpu_pct_host"],
                }), flush=True)
