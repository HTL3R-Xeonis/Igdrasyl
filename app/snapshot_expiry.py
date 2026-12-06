"""
The background sweep that removes expired VM snapshots (only with `snapshots.auto_expire: true` in the host profile, see
app/snapshot_settings.py).

A daemon thread, started by the lifespan like app/startup_retry.py. Every INTERVAL_SECONDS it removes the snapshots this app
marked with "keep for N days" whose time has passed (app/vm_snapshots.sweep_expired - never one without the marker). It
never runs while another change to the lab holds the lock (it simply tries again at the next tick), never without a loaded
topology, and an exception of one pass is logged and does not end the thread.
"""

from __future__ import annotations

import threading
from collections.abc import Callable

from fastapi import FastAPI
from loguru import logger

from app import live_lock, vm_snapshots

INTERVAL_SECONDS = 15 * 60
FIRST_PASS_AFTER_SECONDS = 120


def sweep_once(app: FastAPI) -> bool:
    """One pass; False when it did not run (no topology, or the lab was busy with another change)."""
    if getattr(app.state, "graph", None) is None:
        return False
    with live_lock.try_exclusive() as got:
        if not got:
            return False
        result = vm_snapshots.sweep_expired(app)
    if result["removed"] or result["errors"]:
        logger.info(
            f"Snapshot expiry: {len(result['removed'])} removed, {len(result['errors'])} problem(s)"
        )
    return True


def run(
    sweep: Callable[[], bool],
    stop: threading.Event,
    interval: float = INTERVAL_SECONDS,
    first_after: float = FIRST_PASS_AFTER_SECONDS,
) -> None:
    """Loops until `stop` is set: waits, sweeps, repeats. A failed pass is logged, never fatal."""
    wait = first_after
    while not stop.wait(wait):
        wait = interval
        try:
            sweep()
        except Exception as exc:
            logger.opt(exception=exc).warning(
                "Snapshot expiry pass failed - trying again at the next interval"
            )


def start(
    app: FastAPI,
    stop: threading.Event,
    interval: float = INTERVAL_SECONDS,
    first_after: float = FIRST_PASS_AFTER_SECONDS,
) -> threading.Thread:
    thread = threading.Thread(
        target=run,
        args=(lambda: sweep_once(app), stop, interval, first_after),
        name="snapshot-expiry",
        daemon=True,
    )
    thread.start()
    return thread
