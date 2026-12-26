"""Opt-in local benchmark instrumentation; never used in request handling."""
from collections import Counter
from contextlib import contextmanager
from dataclasses import dataclass, field
from hashlib import sha256
from time import perf_counter, thread_time

import re


@dataclass
class RequestMetrics:
    elapsed_ms: float = 0
    cpu_ms: float = 0
    sql_ms: float = 0
    connect_ms: float = 0
    queries: int = 0
    transaction_ms: float = 0
    sql_shapes: Counter = field(default_factory=Counter)

    def execute(self, execute, sql, params, many, context):
        start = perf_counter()
        try:
            return execute(sql, params, many, context)
        finally:
            elapsed = (perf_counter() - start) * 1000
            self.sql_ms += elapsed
            self.queries += 1
            # Report query shape and table names, never parameter values.
            tables = ",".join(re.findall(r"(?:FROM|JOIN|UPDATE|INTO)\s+`?([A-Za-z_0-9]+)", sql, re.I))
            fingerprint = sha256(sql.encode()).hexdigest()[:10]
            self.sql_shapes[f"{fingerprint}:{tables[:160]}"] += 1


@contextmanager
def measure_request():
    from django.db import connection

    metrics = RequestMetrics()
    connected = connection.connect
    original_autocommit = connection.set_autocommit
    transaction_started = None

    def connect():
        start = perf_counter()
        try:
            return connected()
        finally:
            metrics.connect_ms += (perf_counter() - start) * 1000

    def set_autocommit(autocommit, *args, **kwargs):
        nonlocal transaction_started
        if not autocommit:
            transaction_started = perf_counter()
        try:
            return original_autocommit(autocommit, *args, **kwargs)
        finally:
            if autocommit and transaction_started is not None:
                metrics.transaction_ms += (perf_counter() - transaction_started) * 1000
                transaction_started = None

    connection.connect = connect
    connection.set_autocommit = set_autocommit
    started, cpu = perf_counter(), thread_time()
    try:
        with connection.execute_wrapper(metrics.execute):
            yield metrics
    finally:
        metrics.elapsed_ms = (perf_counter() - started) * 1000
        metrics.cpu_ms = (thread_time() - cpu) * 1000
        connection.connect = connected
        connection.set_autocommit = original_autocommit


def database_status():
    from django.db import connection

    names = ("Innodb_row_lock_waits", "Innodb_row_lock_time", "Innodb_row_lock_current_waits",
             "Threads_connected", "Threads_running", "Max_used_connections", "Connections", "Queries",
             "Innodb_buffer_pool_reads", "Innodb_data_reads", "Innodb_data_writes",
             "Innodb_data_read", "Innodb_data_written", "Innodb_os_log_fsyncs")
    with connection.cursor() as cursor:
        cursor.execute("SHOW GLOBAL STATUS WHERE Variable_name IN %s", [names])
        return {name.lower(): int(value) for name, value in cursor.fetchall()}


def initialize_wsgi_worker(database, host, port, dedicated=False, require_dedicated=False):
    """Spawn-safe benchmark worker using the already verified disposable DB."""
    import os

    if not database.startswith(("test_gate5cb1_", "test_gate5cb3_")) or host != "127.0.0.1":
        raise RuntimeError("Expected the isolated ScanDesk performance database")
    os.environ["DB_NAME"] = database
    os.environ["DJANGO_ALLOWED_HOSTS"] = "testserver"
    if require_dedicated:
        os.environ["SCANDESK_REQUIRE_DEDICATED_INTAKE"] = "1"
    from django.core.wsgi import get_wsgi_application
    from django.db import connection

    global _application
    _application = get_wsgi_application()
    if dedicated:
        from config.scandesk_gateway import dedicated_wsgi
        _application = dedicated_wsgi(_application)
    actual = connection.settings_dict
    if (actual["NAME"], actual["HOST"], str(actual["PORT"])) != (database, host, str(port)):
        raise RuntimeError("Unexpected worker database destination")
    with connection.cursor() as cursor:
        cursor.execute("SELECT DATABASE(), @@port")
        if cursor.fetchone() != (database, int(port)):
            raise RuntimeError("Unexpected worker database connection")
    connection.close()


def warm_wsgi_worker():
    import os
    import time

    time.sleep(.25)
    return os.getpid()


def wsgi_request(task):
    """One request through the actual Django WSGI stack, measured in its worker."""
    import io
    import json
    import os
    from wsgiref.util import setup_testing_defaults
    from django.db import close_old_connections, connections

    label, route, headers, data, submitted = task
    queue_ms = (perf_counter() - submitted) * 1000
    environ = {}
    setup_testing_defaults(environ)
    environ.update({"REQUEST_METHOD": "POST" if label == "intake" else "GET",
                    "PATH_INFO": route, "QUERY_STRING": "", "HTTP_HOST": "testserver",
                    "SERVER_NAME": "testserver", "SERVER_PORT": "443",
                    "wsgi.url_scheme": "https", "wsgi.input": io.BytesIO(data)})
    environ.update(headers)
    status = None

    def start_response(value, _headers, _exc_info=None):
        nonlocal status
        status = int(value.split(" ", 1)[0])

    close_old_connections()
    try:
        with measure_request() as profile:
            response = _application(environ, start_response)
            try:
                body = b"".join(response)
            finally:
                response.close()
        receipt = []
        if label == "intake" and status == 200:
            receipt = [(item["id"], item["page"]) for item in json.loads(body)["results"]]
        return status, profile, queue_ms, os.getpid(), receipt
    finally:
        connections["default"].close()
