"""A small local web server for the dashboard: ``gsc dashboard``.

Runs on 127.0.0.1 only. It logs in with the same credentials as the rest of
the connector (service account or OAuth), calls the Search Console API, and
serves one HTML page.

Routes:
    GET  /                 the dashboard page
    GET  /static/<file>    page assets (Chart.js)
    GET  /api/sites        properties this login can see
    GET  /api/defaults     the pre-filled filter regexes
    POST /api/dashboard    the numbers for the chosen sites and filters
"""

from __future__ import annotations

import json
import threading
import time
import webbrowser
from datetime import date
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Callable, Dict, Optional, Tuple

from ..client import GSCError, SearchConsoleClient
from .data import LONG_QUERY_REGEX, QUESTION_REGEX, DashboardRequest, build_dashboard

STATIC_DIR = Path(__file__).parent / "static"
CONTENT_TYPES = {
    ".html": "text/html; charset=utf-8",
    ".js": "application/javascript; charset=utf-8",
    ".css": "text/css; charset=utf-8",
}
CACHE_SECONDS = 15 * 60


class _Cache:
    """Keeps API results for a while so re-clicking Apply doesn't re-query Google."""

    def __init__(self, ttl: float = CACHE_SECONDS):
        self.ttl = ttl
        self._data: Dict[str, Tuple[float, Any]] = {}
        self._lock = threading.Lock()

    def get(self, key: str) -> Any:
        with self._lock:
            hit = self._data.get(key)
            if hit and time.time() - hit[0] < self.ttl:
                return hit[1]
            return None

    def put(self, key: str, value: Any) -> None:
        with self._lock:
            self._data[key] = (time.time(), value)


def make_handler(
    client: SearchConsoleClient,
    today: Callable[[], date] = date.today,
    cache: Optional[_Cache] = None,
):
    cache = cache or _Cache()

    class Handler(BaseHTTPRequestHandler):
        server_version = "gsc-dashboard"

        def log_message(self, fmt: str, *args: Any) -> None:  # quieter console
            pass

        # ------------------------------------------------------------ helpers

        def _send(self, status: int, body: bytes, content_type: str) -> None:
            self.send_response(status)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(body)

        def _json(self, status: int, payload: Any) -> None:
            self._send(status, json.dumps(payload).encode(), "application/json")

        def _error(self, status: int, message: str) -> None:
            self._json(status, {"error": message})

        # ------------------------------------------------------------- routes

        def do_GET(self) -> None:  # noqa: N802
            path = self.path.split("?", 1)[0]
            if path in ("/", "/index.html"):
                return self._static("index.html")
            if path.startswith("/static/"):
                return self._static(path[len("/static/"):])
            if path == "/api/defaults":
                return self._json(200, {"question_regex": QUESTION_REGEX, "long_query_regex": LONG_QUERY_REGEX})
            if path == "/api/sites":
                try:
                    sites = cache.get("sites")
                    if sites is None:
                        sites = sorted(client.list_sites(), key=lambda s: s.get("siteUrl", ""))
                        cache.put("sites", sites)
                    return self._json(200, {"sites": sites})
                except GSCError as exc:
                    return self._error(502, f"Search Console API error: {exc}")
            return self._error(404, "Not found")

        def do_POST(self) -> None:  # noqa: N802
            if self.path.split("?", 1)[0] != "/api/dashboard":
                return self._error(404, "Not found")
            try:
                length = int(self.headers.get("Content-Length") or 0)
                body = json.loads(self.rfile.read(length) or b"{}")
            except (ValueError, json.JSONDecodeError):
                return self._error(400, "Request body must be JSON.")

            sites = body.get("sites") or []
            if not isinstance(sites, list) or not all(isinstance(s, str) for s in sites):
                return self._error(400, "sites must be a list of property names.")
            try:
                chart_days = int(body.get("chart_days") or 90)
            except (TypeError, ValueError):
                return self._error(400, "chart_days must be a number.")
            question = (body.get("question_regex") or "").strip() or None
            long_query = (body.get("long_query_regex") or "").strip() or None

            key = json.dumps([sorted(sites), chart_days, question, long_query, today().isoformat()])
            cached = cache.get(key)
            if cached is not None:
                return self._json(200, cached)
            try:
                result = build_dashboard(
                    client,
                    DashboardRequest(
                        sites=sites,
                        chart_days=chart_days,
                        question_regex=question,
                        long_query_regex=long_query,
                        today=today(),
                    ),
                )
            except ValueError as exc:
                return self._error(400, str(exc))
            except GSCError as exc:
                return self._error(502, f"Search Console API error: {exc}")
            cache.put(key, result)
            return self._json(200, result)

        def _static(self, name: str) -> None:
            target = (STATIC_DIR / name).resolve()
            if STATIC_DIR.resolve() not in target.parents or not target.is_file():
                return self._error(404, "Not found")
            ctype = CONTENT_TYPES.get(target.suffix, "application/octet-stream")
            self._send(200, target.read_bytes(), ctype)

    return Handler


def serve(
    client: SearchConsoleClient,
    host: str = "127.0.0.1",
    port: int = 8050,
    open_browser: bool = True,
) -> None:
    httpd = ThreadingHTTPServer((host, port), make_handler(client))
    url = f"http://{host}:{httpd.server_address[1]}/"
    print(f"Dashboard running at {url}  (Ctrl+C to stop)")
    if open_browser:
        threading.Timer(0.5, lambda: webbrowser.open(url)).start()
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        print("\nStopped.")
    finally:
        httpd.server_close()
