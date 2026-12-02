"""
F54/F55 (measured 2026-12-02): blocking work on the gateway's event loop - a `systemctl` subprocess per proxied request,
~0.36 s of PBKDF2 per login - held up every other request of every user. Both now run in worker threads; this checks it
by behaviour (two slow target decisions overlap instead of queueing) and the login wiring as text.
"""

from __future__ import annotations

import asyncio
import time
from pathlib import Path

from app.proxy import make_proxy_app

APP = Path(__file__).resolve().parent.parent / "app"


def test_two_slow_target_decisions_run_side_by_side_not_one_after_the_other():
    def slow_get_target(scope):
        # stands in for a systemd query or a slow account file read; no target -> the "no backend" answer, no upstream
        time.sleep(0.3)

    proxy = make_proxy_app(slow_get_target)
    sent = []

    async def send(message):
        sent.append(message)

    async def receive():
        return {"type": "http.request", "body": b"", "more_body": False}

    def scope():
        return {
            "type": "http",
            "method": "GET",
            "path": "/x",
            "headers": [],
            "query_string": b"",
        }

    async def main():
        t0 = time.perf_counter()
        await asyncio.gather(
            proxy(scope(), receive, send), proxy(scope(), receive, send)
        )
        return time.perf_counter() - t0

    elapsed = asyncio.run(main())
    assert elapsed < 0.5, (
        f"target decisions were serialized ({elapsed:.2f} s for two 0.3 s decisions)"
    )
    assert [m["status"] for m in sent if m["type"] == "http.response.start"] == [
        409,
        409,
    ]


def test_the_login_check_runs_in_a_worker_thread():
    source = (APP / "routes" / "auth.py").read_text(encoding="utf-8")
    assert "await run_in_threadpool(users.authenticate, username, password)" in source
    assert "role = users.authenticate(" not in source


def test_the_gateway_asks_systemd_through_the_cache():
    source = (APP / "routes_gateway.py").read_text(encoding="utf-8")
    block = source[source.index("def get_target(") : source.index("def _host_address(")]
    assert "backend_manager.is_active_cached(filename)" in block
    assert "backend_manager.is_active(filename)" not in block
