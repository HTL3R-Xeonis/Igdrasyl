"""
VM snapshot actions as background jobs (same shape as app/edit_jobs.py and app/push_jobs.py).

A memory snapshot, a revert, a consolidating delete or a snapshot of every VM can run for minutes - far beyond what one
HTTP request (a gateway gives up after 300 seconds) should wait for. Every create/revert/delete/group request therefore
checks what it can at once (a bad name, a GNS3 node, a refusal below: plain 4xx answers), starts a thread and answers
202 {"job_id"}; the page polls GET /snapshot-jobs/{job_id}.

One snapshot job runs at a time, and each VM has at most one (app/vm_snapshots.reserve). The job holds the lab lock
(app/live_lock.py) while it works: a deploy, an added node or a hold/resume must not rename, re-wire or delete a VM in the
middle of its revert. It is refused up front (409) while

  - another snapshot job runs,
  - another change to the lab holds the lock (the sweep of expired snapshots too),
  - the project is on hold (app/holds.py: its VMs are renamed and parked),
  - a config push job is pushing into one of the VMs (or a connectivity test runs - it pushes too).
"""

from __future__ import annotations

import os
import threading
import time
import uuid
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from fastapi import FastAPI
from loguru import logger

from app import holds, live_lock, push_jobs, vm_snapshots

_MAX_FINISHED_JOBS = 50
_start_lock = threading.Lock()


@dataclass
class SnapshotJob:
    id: str
    kind: str  # "create" | "revert" | "delete" | "group"
    label: (
        str  # what the page calls it: "<VM>: <snapshot>" or the group's snapshot name
    )
    actor: str
    node: str | None = None  # the VM (None for a group)
    status: str = "running"  # "running" | "done" | "error"
    # While running: "queued" = waiting for the lab lock, "working" = ESXi is at it.
    phase: str = "queued"
    percent: int | None = None  # the vSphere task's own progress, when it reports one
    error: str | None = None
    error_status: int | None = None
    warnings: list[str] = field(default_factory=list)
    result: dict[str, Any] | None = None
    # group only: one entry per VM so far, and how many VMs there are
    results: list[dict[str, Any]] = field(default_factory=list)
    total: int = 0
    started_at: float = field(default_factory=time.time)
    finished_at: float | None = None

    def finish(self, status: str) -> None:
        self.status = status
        self.finished_at = time.time()

    def as_dict(self) -> dict[str, Any]:
        end = self.finished_at if self.finished_at is not None else time.time()
        body: dict[str, Any] = {
            "job_id": self.id,
            "kind": self.kind,
            "label": self.label,
            "node": self.node,
            "status": self.status,
            "elapsed_seconds": int(end - self.started_at),
        }
        if self.status == "running":
            body["phase"] = self.phase
            if self.percent is not None:
                body["percent"] = self.percent
        if self.kind == "group":
            body["total"] = self.total
            body["done"] = len(self.results)
            body["results"] = list(self.results)
        if self.status == "error":
            body["error"] = self.error
            body["error_status"] = self.error_status
        if self.status == "done":
            body["result"] = self.result
            if self.warnings:
                body["warnings"] = self.warnings
        return body


def _jobs(app: FastAPI) -> dict[str, SnapshotJob]:
    if not hasattr(app.state, "snapshot_jobs"):
        app.state.snapshot_jobs = {}
    return app.state.snapshot_jobs


def get_job(app: FastAPI, job_id: str) -> SnapshotJob | None:
    return _jobs(app).get(job_id)


def running_job(app: FastAPI) -> SnapshotJob | None:
    return next((j for j in _jobs(app).values() if j.status == "running"), None)


def _active_host_filename() -> str | None:
    from app.routes.common import SETTINGS_ENV_VAR

    path = os.getenv(SETTINGS_ENV_VAR)
    return Path(path).name if path else None


def refusal(app: FastAPI, names: list[str]) -> str | None:
    """Why no snapshot job may start for these VMs right now (a sentence), None when one may."""
    running = running_job(app)
    if running is not None:
        return f"A snapshot job ({running.kind}: {running.label}) is still running - one at a time. Wait until it has finished."
    for name in names:
        if vm_snapshots.is_reserved(name):
            return f"VM {name!r} already has a snapshot action running - wait until it has finished."
    try:
        held = holds.active_hold(
            getattr(app.state, "project_name", None), _active_host_filename()
        )
    except holds.HoldError as exc:
        logger.warning(f"VM snapshots: the hold registry could not be read: {exc}")
        held = None
    if held:
        return "The project is on hold - its VMs are parked. Resume it first."
    if live_lock.is_busy():
        return (
            "Another change to the lab (a deploy, a new node, a hold or resume) is running. "
            "Wait until it has finished."
        )
    push = push_jobs.running_job(app)
    if push is not None:
        pushed = sorted(set(names) & set(push.devices))
        if pushed:
            return f"A config push into {pushed[0]!r} is running - wait until it has finished."
    connectivity = getattr(app.state, "connectivity_job", None)
    if connectivity is not None and connectivity.status == "running":
        return "A connectivity test is running (it pushes into the VMs) - wait until it has finished."
    return None


def _prune(jobs: dict[str, SnapshotJob]) -> None:
    finished = [job_id for job_id, job in jobs.items() if job.status != "running"]
    for job_id in finished[: len(finished) - _MAX_FINISHED_JOBS]:
        del jobs[job_id]


def _run(
    job: SnapshotJob, names: list[str], work: Callable[[SnapshotJob], None]
) -> None:
    started = time.monotonic()
    try:
        with live_lock.exclusive(f"VM snapshot {job.kind}"):
            job.phase = "working"
            work(job)
        if job.status == "running":
            job.finish("done")
        logger.info(
            f"Snapshot job {job.id}: {job.kind} {job.label} finished in {time.monotonic() - started:.1f}s"
        )
    except vm_snapshots.SnapshotError as exc:
        job.error = str(exc)
        job.error_status = exc.status
        job.finish("error")
        logger.warning(f"Snapshot job {job.id}: {job.kind} {job.label} failed: {exc}")
    except Exception as exc:
        job.error = vm_snapshots.describe_error(exc)
        job.error_status = 502
        job.finish("error")
        logger.warning(
            f"Snapshot job {job.id}: {job.kind} {job.label} failed: {type(exc).__name__}"
        )
    finally:
        vm_snapshots.release(names, job.id)


def _start(
    app: FastAPI,
    job: SnapshotJob,
    names: list[str],
    work: Callable[[SnapshotJob], None],
) -> SnapshotJob:
    """
    Checks the refusals, claims the VMs and starts the thread - as one step, so two requests arriving together cannot both start.
    :raises vm_snapshots.Busy: see `refusal`
    """
    with _start_lock:
        reason = refusal(app, names)
        if reason is not None:
            raise vm_snapshots.Busy(reason)
        vm_snapshots.reserve(names, job.id)
        jobs = _jobs(app)
        _prune(jobs)
        jobs[job.id] = job
        try:
            threading.Thread(
                target=_run, args=(job, names, work), daemon=True, name="vm-snapshot"
            ).start()
        except BaseException:
            del jobs[job.id]
            vm_snapshots.release(names, job.id)
            raise
    return job


def _progress(job: SnapshotJob) -> Callable[[int], None]:
    def update(percent: int) -> None:
        job.percent = percent

    return update


def start_create(
    app: FastAPI,
    node: str,
    name: str,
    description: str,
    *,
    memory: bool,
    quiesce: bool,
    keep_days: int | None,
    actor: str,
) -> SnapshotJob:
    """
    :raises vm_snapshots.InvalidRequest: a bad name, memory with quiesce, or a GNS3 node
    :raises vm_snapshots.NotFound: no such node
    :raises vm_snapshots.Busy: see `refusal`
    """
    name, description, keep_days = vm_snapshots.validate_create(
        name, description, memory, quiesce, keep_days
    )
    vm_snapshots.esxi_node(app, node)
    job = SnapshotJob(
        id=uuid.uuid4().hex,
        kind="create",
        label=f"{node}: {name}",
        actor=actor,
        node=node,
    )

    def work(job: SnapshotJob) -> None:
        job.result = vm_snapshots.create_snapshot(
            app,
            node,
            name,
            description,
            memory=memory,
            quiesce=quiesce,
            keep_days=keep_days,
            actor=actor,
            on_progress=_progress(job),
        )
        job.warnings = job.result["warnings"]

    return _start(app, job, [node], work)


def start_revert(
    app: FastAPI, node: str, snapshot_id: str, *, actor: str
) -> SnapshotJob:
    vm_snapshots.esxi_node(app, node)
    job = SnapshotJob(
        id=uuid.uuid4().hex,
        kind="revert",
        label=f"{node}: snapshot {snapshot_id}",
        actor=actor,
        node=node,
    )

    def work(job: SnapshotJob) -> None:
        job.result = vm_snapshots.revert_snapshot(
            app, node, snapshot_id, actor=actor, on_progress=_progress(job)
        )
        job.label = f"{node}: {job.result['name']}"
        job.warnings = job.result["warnings"]

    return _start(app, job, [node], work)


def start_delete(
    app: FastAPI,
    node: str,
    snapshot_id: str,
    *,
    remove_children: bool,
    actor: str,
) -> SnapshotJob:
    vm_snapshots.esxi_node(app, node)
    job = SnapshotJob(
        id=uuid.uuid4().hex,
        kind="delete",
        label=f"{node}: snapshot {snapshot_id}",
        actor=actor,
        node=node,
    )

    def work(job: SnapshotJob) -> None:
        job.result = vm_snapshots.delete_snapshot(
            app,
            node,
            snapshot_id,
            remove_children=remove_children,
            actor=actor,
            on_progress=_progress(job),
        )
        job.label = f"{node}: {job.result['name']}"

    return _start(app, job, [node], work)


def start_group(
    app: FastAPI,
    name: str,
    description: str,
    *,
    memory: bool,
    quiesce: bool,
    keep_days: int | None,
    actor: str,
) -> SnapshotJob:
    """The same snapshot on every ESXi VM, one after the other (see vm_snapshots.group_snapshot)."""
    name, description, keep_days = vm_snapshots.validate_create(
        name, description, memory, quiesce, keep_days
    )
    names = vm_snapshots.esxi_vm_names(app)
    if not names:
        raise vm_snapshots.InvalidRequest("The topology has no ESXi VM to snapshot.")
    job = SnapshotJob(
        id=uuid.uuid4().hex,
        kind="group",
        label=name,
        actor=actor,
        total=len(names),
    )

    def on_result(results: list[dict[str, Any]], total: int) -> None:
        job.results = list(results)

    def work(job: SnapshotJob) -> None:
        results = vm_snapshots.group_snapshot(
            app,
            name,
            description,
            memory=memory,
            quiesce=quiesce,
            keep_days=keep_days,
            actor=actor,
            on_result=on_result,
        )
        job.results = results
        job.warnings = [
            f"{r['node']}: {w}" for r in results for w in r.get("warnings", [])
        ]
        failed = [r for r in results if r["status"] != "ok"]
        job.result = {"ok": len(results) - len(failed), "failed": len(failed)}
        if len(failed) == len(results):
            job.error = f"No VM could be snapshotted (first problem: {failed[0]['node']}: {failed[0]['error']})"
            job.error_status = 502
            job.finish("error")

    return _start(app, job, names, work)
