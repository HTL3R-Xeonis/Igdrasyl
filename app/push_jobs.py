"""
Config pushes as background jobs.

A push can be long - up to 10 000 commands per VM, and a guest-operations
command takes about a second - far too long for one HTTP request. The job runs
the push on a thread (same model as app/import_jobs.py) and exposes progress per
device; the browser polls it. Only one push runs at a time: two pushes into the
same device would interleave their commands.
"""

from __future__ import annotations

import threading
import time
import uuid
from collections.abc import Callable
from contextlib import nullcontext
from dataclasses import dataclass, field
from typing import Any

from fastapi import FastAPI
from loguru import logger

from app import push_audit
from app.config_push import (
    DEFAULT_WAIT_SECONDS,
    DeviceResult,
    DeviceSpec,
    normalize,
    push_all,
    push_all_waiting,
)
from app.live_lock import exclusive

_start_lock = threading.Lock()


class AlreadyRunning(Exception):
    """A config push is already in progress."""


@dataclass
class PushJob:
    id: str
    total_commands: int
    audit_note: str = "Background push"
    status: str = "running"  # "running" | "done" | "error"
    # device -> {"done": int, "total": int}
    devices: dict[str, dict[str, int]] = field(default_factory=dict)
    # Devices still booting that the push is waiting for (it retries them on its own).
    waiting_for: list[str] = field(default_factory=list)
    results: list[DeviceResult] | None = None
    error: str | None = None
    started: float = field(default_factory=time.monotonic)

    def progress(self) -> dict[str, Any]:
        done = sum(d["done"] for d in self.devices.values())
        return {
            "status": self.status,
            "total_commands": self.total_commands,
            "done_commands": done,
            "elapsed_seconds": round(time.monotonic() - self.started, 1),
            "waiting_for": list(self.waiting_for),
            "devices": [
                {"device": name, **numbers} for name, numbers in self.devices.items()
            ],
        }


def _storable(devices: dict[str, Any]) -> dict[str, Any]:
    """The pushed configs as plain JSON data (a DeviceSpec becomes its non-default fields), as a project bundle stores them."""
    return {
        name: entry.model_dump(exclude_defaults=True)
        if isinstance(entry, DeviceSpec)
        else entry
        for name, entry in devices.items()
    }


def _run(
    app: FastAPI,
    job: PushJob,
    devices: dict[str, Any],
    wait_seconds: int,
    verify_target: Callable[[], None] | None = None,
) -> None:
    def on_progress(device: str, done: int, total: int) -> None:
        job.devices[device] = {"done": done, "total": total}

    def on_waiting(names: list[str]) -> None:
        job.waiting_for = names

    try:
        target_lock = exclusive("AI snippet push") if verify_target else nullcontext()
        with target_lock, push_audit.track(job.audit_note) as audit:
            if verify_target:
                verify_target()
                app.state.last_config_push = _storable(devices)
            if wait_seconds > 0:
                job.results = push_all_waiting(
                    devices,
                    app,
                    wait_seconds=wait_seconds,
                    on_progress=on_progress,
                    on_waiting=on_waiting,
                )
            else:
                job.results = push_all(devices, app, on_progress=on_progress)
            audit.extend(job.results)
        job.waiting_for = []
        job.status = "done"
    except Exception as exc:
        # A thread that dies silently would leave the job "running" forever.
        job.status = "error"
        job.error = str(exc) or type(exc).__name__
        logger.opt(exception=exc).error(f"Config push job {job.id} failed: {exc}")


def start_job(
    app: FastAPI,
    devices: dict[str, Any],
    wait_seconds: int | None = None,
    *,
    audit_note: str = "Background push",
    verify_target: Callable[[], None] | None = None,
) -> PushJob:
    """
    :param wait_seconds: how long to keep retrying devices that are still booting (see
        push_all_waiting); None = the default (15 minutes), 0 = try each device once
    :raises AlreadyRunning: another push is still running
    """
    if wait_seconds is None:
        wait_seconds = DEFAULT_WAIT_SECONDS
    with _start_lock:
        # the check and the registration below are one step: two requests arriving together both passed an unguarded
        # check and both started a push, which is exactly what "only one push at a time" rules out
        busy = busy_reason(app)
        if busy is not None:
            raise AlreadyRunning(busy)
        return _start_locked(app, devices, wait_seconds, audit_note, verify_target)


def running_job(app: FastAPI) -> PushJob | None:
    """The push job that is running right now, None when there is none."""
    job: PushJob | None = getattr(app.state, "push_job", None)
    return job if job is not None and job.status == "running" else None


def busy_reason(app: FastAPI) -> str | None:
    """Why no further push may start (a push job, or a connectivity test - it pushes too), None when one may."""
    existing = running_job(app)
    if existing is not None:
        return f"push job {existing.id} is still running"
    connectivity = getattr(app.state, "connectivity_job", None)
    if connectivity is not None and connectivity.status == "running":
        return f"connectivity test {connectivity.id} is still running (it pushes too)"
    return None


def _start_locked(
    app: FastAPI,
    devices: dict[str, Any],
    wait_seconds: int,
    audit_note: str,
    verify_target: Callable[[], None] | None,
) -> PushJob:
    specs = normalize(devices)
    job = PushJob(
        id=uuid.uuid4().hex,
        total_commands=sum(len(spec.commands) for spec in specs.values()),
        audit_note=audit_note,
        devices={
            name: {"done": 0, "total": len(spec.commands)}
            for name, spec in specs.items()
        },
    )
    app.state.push_job = job
    if verify_target is None:
        app.state.last_config_push = _storable(devices)
    threading.Thread(
        target=_run, args=(app, job, devices, wait_seconds, verify_target), daemon=True
    ).start()
    return job


def get_job(app: FastAPI, job_id: str) -> PushJob | None:
    job: PushJob | None = getattr(app.state, "push_job", None)
    return job if job is not None and job.id == job_id else None
