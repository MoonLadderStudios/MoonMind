"""The reach probe must separate an open route from each way of being shut."""

from __future__ import annotations

import json
import socket
import subprocess
import sys
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

SCRIPT = Path(__file__).resolve().parents[3] / "tools/host_network_reach.py"


def _run(*args: str) -> dict[str, dict]:
    # The journey feeds the file on stdin because the container has no checkout.
    result = subprocess.run(
        [sys.executable, "-", *args],
        stdin=SCRIPT.open(),
        capture_output=True,
        text=True,
        timeout=60,
        check=True,
    )
    return {row["target"]: row for row in json.loads(result.stdout)["observations"]}


def test_direct_routes_report_open_refused_and_unresolved() -> None:
    with socket.create_server(("127.0.0.1", 0)) as listener, socket.socket() as closed:
        closed.bind(("127.0.0.1", 0))
        rows = _run(
            f"peer=127.0.0.1:{listener.getsockname()[1]}",
            f"database=127.0.0.1:{closed.getsockname()[1]}",
            "missing=no-such-host.invalid:5432",
        )
    assert rows["peer"]["result"] == "open"
    assert rows["database"]["result"] == "refused"
    assert rows["missing"]["result"] == "unresolved"


def test_proxy_routes_report_the_status_the_proxy_answers() -> None:
    class Proxy(BaseHTTPRequestHandler):
        def do_GET(self) -> None:  # noqa: N802
            self.send_response(200 if "omnigent" in self.path else 403)
            self.end_headers()

        def do_CONNECT(self) -> None:  # noqa: N802
            self.send_response(403)
            self.end_headers()

        def log_message(self, *args: object) -> None:
            pass

    server = HTTPServer(("127.0.0.1", 0), Proxy)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        rows = _run(
            f"--proxy=127.0.0.1:{server.server_port}",
            "--via=GET http://omnigent:8000/v1/sessions",
            "--via=GET http://minio:9000/",
            "--via=CONNECT postgres:5432",
        )
    finally:
        server.shutdown()
    assert rows["GET http://omnigent:8000/v1/sessions"]["status"] == 200
    assert rows["GET http://minio:9000/"]["status"] == 403
    assert rows["CONNECT postgres:5432"]["status"] == 403
