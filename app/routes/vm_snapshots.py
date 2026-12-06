"""VM snapshots of the ESXi VMs (see app/vm_snapshots.py and app/vm_snapshot_jobs.py)."""

from __future__ import annotations

from typing import Annotated, Any

from fastapi import Depends, HTTPException
from pydantic import BaseModel

from app import snapshot_settings, vm_snapshot_jobs, vm_snapshots
from app.application import app
from app.auth import current_user
from app.routes.common import (
    LIVE_READ_ERRORS,
    require_active_host,
    require_live_topology,
)

User = Annotated[tuple[str, str], Depends(current_user)]


class SnapshotRequest(BaseModel):
    name: str
    description: str = ""
    memory: bool = False
    quiesce: bool = False
    # None keeps the snapshot until somebody deletes it
    keep_days: int | None = None


def _refuse(exc: vm_snapshots.SnapshotError) -> HTTPException:
    return HTTPException(exc.status, str(exc))


@app.get("/snapshots/settings")
def snapshot_ui_settings() -> dict[str, Any]:
    """
    What the host profile's `snapshots` section means for the dialogs: `default_keep_days` (the "Keep for" field starts with it;
    null = no default, keep until deleted) and whether `auto_expire` removes expired snapshots by itself.
    """
    return {
        "default_keep_days": snapshot_settings.default_keep_days(),
        "auto_expire": snapshot_settings.auto_expire_enabled(),
    }


@app.get("/nodes/{name}/snapshots")
def list_node_snapshots(name: str) -> dict[str, Any]:
    """
    The snapshot tree of an ESXi VM as a flat list (`depth`, `parent_id`, `current`, `age_days`, `expires_at`, ...), the
    VM's power state, whether VMware Tools run, and `warnings` for a VM with many or old snapshots. 400 for a GNS3 node.
    """
    require_live_topology()
    try:
        _node, vm = vm_snapshots.esxi_vm(app, name)
        return {"node": name, **vm_snapshots.list_snapshots(vm)}
    except vm_snapshots.SnapshotError as exc:
        raise _refuse(exc) from exc
    except LIVE_READ_ERRORS as exc:
        raise HTTPException(
            503,
            f"The snapshots of {name!r} could not be read: {vm_snapshots.describe_error(exc)}",
        ) from exc


def _started(job: vm_snapshot_jobs.SnapshotJob) -> dict[str, str]:
    return {"job_id": job.id, "status": job.status}


@app.post("/nodes/{name}/snapshots", status_code=202)
def create_node_snapshot(
    name: str, request: SnapshotRequest, user: User
) -> dict[str, str]:
    """
    Takes a snapshot in the background (a job: poll GET /snapshot-jobs/{job_id}). Crash-consistent unless `memory` (the VM is
    paused for a moment, the snapshot is bigger) or `quiesce` (needs VMware Tools) is set; `keep_days` marks it for removal by
    the expiry sweep. 400 for a GNS3 node or a bad value, 409 while something else is running.
    """
    require_live_topology()
    require_active_host("VM snapshot")
    try:
        job = vm_snapshot_jobs.start_create(
            app,
            name,
            request.name,
            request.description,
            memory=request.memory,
            quiesce=request.quiesce,
            keep_days=request.keep_days,
            actor=user[0],
        )
    except vm_snapshots.SnapshotError as exc:
        raise _refuse(exc) from exc
    return _started(job)


@app.post("/nodes/{name}/snapshots/{snapshot_id}/revert", status_code=202)
def revert_node_snapshot(name: str, snapshot_id: str, user: User) -> dict[str, str]:
    """Reverts the VM to the snapshot, as a job. Everything since is lost; the job's result carries the power state and warnings."""
    require_live_topology()
    require_active_host("VM snapshot revert")
    try:
        job = vm_snapshot_jobs.start_revert(app, name, snapshot_id, actor=user[0])
    except vm_snapshots.SnapshotError as exc:
        raise _refuse(exc) from exc
    return _started(job)


@app.delete("/nodes/{name}/snapshots/{snapshot_id}", status_code=202)
def delete_node_snapshot(
    name: str, snapshot_id: str, user: User, remove_children: bool = False
) -> dict[str, str]:
    """Deletes a snapshot, as a job. Its children stay (and merge into the disk) unless `?remove_children=true`."""
    require_live_topology()
    require_active_host("VM snapshot delete")
    try:
        job = vm_snapshot_jobs.start_delete(
            app, name, snapshot_id, remove_children=remove_children, actor=user[0]
        )
    except vm_snapshots.SnapshotError as exc:
        raise _refuse(exc) from exc
    return _started(job)


@app.post("/snapshots/group", status_code=202)
def create_group_snapshot(request: SnapshotRequest, user: User) -> dict[str, str]:
    """The same snapshot on every ESXi VM of the topology, one after the other, as a job with one result per VM."""
    require_live_topology()
    require_active_host("VM group snapshot")
    try:
        job = vm_snapshot_jobs.start_group(
            app,
            request.name,
            request.description,
            memory=request.memory,
            quiesce=request.quiesce,
            keep_days=request.keep_days,
            actor=user[0],
        )
    except vm_snapshots.SnapshotError as exc:
        raise _refuse(exc) from exc
    return _started(job)


@app.get("/snapshot-jobs/current")
def current_snapshot_job() -> dict[str, Any]:
    """The snapshot job that is running right now (so a page that was reloaded can follow it); {"job_id": null} when none."""
    job = vm_snapshot_jobs.running_job(app)
    return job.as_dict() if job is not None else {"job_id": None}


@app.get("/snapshot-jobs/{job_id}")
def snapshot_job_status(job_id: str) -> dict[str, Any]:
    """Poll target of a snapshot action: status running/done/error, progress, the result, or the reason."""
    job = vm_snapshot_jobs.get_job(app, job_id)
    if job is None:
        raise HTTPException(404, f"no snapshot job {job_id!r}")
    return job.as_dict()
