"""
Runs a live "Add node" (and "Add interface" / "Remove interface") as a background job instead of one long request.

Adding a node live deploys the whole project again (the Builder imports VMs, creates GNS3 nodes, sets up the VLAN
subinterfaces) and can take many minutes - on the testbox on 2026-11-30 one ran past the gateway's 300 second read timeout,
the browser got a plain-text 502 and the page said "Unexpected token 'U'" although the deploy went on. As a job the request
returns at once; the page polls GET /node-jobs/{id} and is told when it is done or why it failed. The job runs on its own
thread, so leaving the canvas (or a gateway timeout) does not stop it, and a page that opens later is offered the job
that is still running or that finished unseen (current_edit_job), the same way as for a project deploy (import_jobs.py).

The synchronous POST /nodes stays for scripts: without "background" it behaves as before.

Adding or removing a network adapter of an ESXi VM (POST /nodes/{name}/interfaces, DELETE /nodes/{name}/interfaces/{interface})
deploys the topology incrementally as well, so it runs as the same kind of job: kind "add_interface" / "remove_interface", the
label "<node>:<interface>", and the job carries `node` and `interface` so the page can tell which VM to look at when it is done.
"""

from __future__ import annotations

import threading
import time
import uuid
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

from fastapi import FastAPI
from loguru import logger

from app import template_health, topology_write
from app.import_jobs import _UNACKNOWLEDGED_WINDOW_SECONDS
from app.layout import save_position

_MAX_FINISHED_JOBS = 50


@dataclass
class EditJob:
    id: str
    kind: str  # "add_node" | "add_interface" | "remove_interface"
    label: str  # what the page calls it: the node's name, or "<node>:<interface>"
    status: str = "running"  # "running" | "done" | "error"
    # While running: "queued" = waiting behind another change to the lab (only one runs at a time), "deploying" = this one
    # holds the lock and the Builder is at work.
    phase: str = "queued"
    error: str | None = None
    # The HTTP status the synchronous request would have answered: 400 refused, 502 the deploy failed, 500 unexpected.
    error_status: int | None = None
    warnings: list[str] = field(default_factory=list)
    started_at: float = field(default_factory=time.time)
    finished_at: float | None = None
    # Set once a page has shown the end of the job; until then a page that opens later shows it (see current_edit_job).
    acknowledged: bool = False
    # The interface kinds only: which VM and which interface of it.
    node: str | None = None
    interface: str | None = None

    def finish(self, status: str) -> None:
        self.status = status
        self.finished_at = time.time()

    @property
    def elapsed_seconds(self) -> int:
        end = self.finished_at if self.finished_at is not None else time.time()
        return int(end - self.started_at)

    def as_dict(self) -> dict[str, Any]:
        result: dict[str, Any] = {
            "job_id": self.id,
            "kind": self.kind,
            "label": self.label,
            "status": self.status,
            "elapsed_seconds": self.elapsed_seconds,
        }
        if self.node is not None:
            result["node"] = self.node
            result["interface"] = self.interface
        if self.status == "running":
            result["phase"] = self.phase
        if self.status == "error":
            result["error"] = self.error
            result["error_status"] = self.error_status
        if self.status == "done" and self.warnings:
            result["warnings"] = self.warnings
        return result


def _jobs(app: FastAPI) -> dict[str, EditJob]:
    if not hasattr(app.state, "edit_jobs"):
        app.state.edit_jobs = {}
    return app.state.edit_jobs


def get_job(app: FastAPI, job_id: str) -> EditJob | None:
    return _jobs(app).get(job_id)


def current_edit_job(app: FastAPI) -> EditJob | None:
    """The newest job a returning page should pick up: one still running, or one that finished unseen (within an hour)."""
    for job in reversed(list(_jobs(app).values())):
        if job.status == "running":
            return job
        if (
            not job.acknowledged
            and job.finished_at is not None
            and time.time() - job.finished_at < _UNACKNOWLEDGED_WINDOW_SECONDS
        ):
            return job
    return None


def unseen_jobs(app: FastAPI) -> list[EditJob]:
    """
    Every job a returning page should pick up, oldest first: all that are still running and all that finished unseen (within an
    hour). Several adds can run at once (they queue on the live lock), so one page may have to follow more than one.
    """
    now = time.time()
    return [
        job
        for job in _jobs(app).values()
        if job.status == "running"
        or (
            not job.acknowledged
            and job.finished_at is not None
            and now - job.finished_at < _UNACKNOWLEDGED_WINDOW_SECONDS
        )
    ]


def _prune_finished(jobs: dict[str, EditJob]) -> None:
    finished = [job_id for job_id, job in jobs.items() if job.status != "running"]
    for job_id in finished[: len(finished) - _MAX_FINISHED_JOBS]:
        del jobs[job_id]


def _execute(
    job: EditJob,
    what: str,
    unexpected: str,
    work: Callable[[], None],
    release: Callable[[], None],
) -> None:
    """
    Runs `work` for a job on its background thread and records how it ended: done, refused (ValueError, 400), the deploy failed
    (LIVE_WRITE_ERRORS, 502) or something unexpected (500, without the details - those are in the log). Always calls `release`.
    :param what: for the log, e.g. "adding node 'PC1'"
    :param unexpected: what the page is told for an unexpected failure, e.g. "adding the node"
    """
    from app.routes.common import LIVE_WRITE_ERRORS

    started = time.monotonic()
    logger.info(f"Edit job {job.id}: {what} in the background")
    try:
        work()
        job.finish("done")
        logger.info(
            f"Edit job {job.id}: finished {what} in {time.monotonic() - started:.1f}s"
        )
    except ValueError as exc:
        job.error = template_health.explain(str(exc))
        job.error_status = 400
        job.finish("error")
        logger.warning(f"Edit job {job.id}: {what} was refused: {job.error}")
    except LIVE_WRITE_ERRORS as exc:
        job.error = str(exc)
        job.error_status = 502
        job.finish("error")
        logger.error(
            f"Edit job {job.id}: {what} failed after {time.monotonic() - started:.1f}s: "
            f"{type(exc).__name__}: {exc}"
        )
    except Exception as exc:
        job.error = f"Unexpected failure while {unexpected} ({type(exc).__name__}). Check the server logs."
        job.error_status = 500
        job.finish("error")
        logger.exception(f"Edit job {job.id}: {what} failed unexpectedly")
    finally:
        release()


def _register(app: FastAPI, job: EditJob, target: Callable[[], None]) -> EditJob:
    """Lists the job and starts its thread; when the thread cannot start the job is dropped again and the error raised."""
    jobs = _jobs(app)
    _prune_finished(jobs)
    jobs[job.id] = job
    try:
        threading.Thread(target=target, daemon=True).start()
    except BaseException:
        del jobs[job.id]
        raise
    return job


def run_add_node(
    app: FastAPI,
    job: EditJob,
    name: str,
    role: str,
    image: str,
    name_key: str,
    position: tuple[float, float] | None = None,
) -> None:
    """The add itself, on a plain background thread (the Builder's calls block); always frees the reserved name."""

    def work() -> None:
        job.warnings = topology_write.add_node(
            app,
            name,
            role,
            image,
            name_reserved=True,
            on_locked=lambda: setattr(job, "phase", "deploying"),
        )
        if position is not None:
            try:
                save_position(name, *position)
            except (
                Exception
            ) as exc:  # the node exists; only where it sits on the canvas was lost
                logger.warning(
                    f"Edit job {job.id}: could not save the position of {name!r}: {exc}"
                )
                job.warnings.append(
                    f"The position of {name!r} could not be saved ({exc})."
                )

    _execute(
        job,
        f"adding node {name!r}",
        "adding the node",
        work,
        lambda: topology_write.release_name(name_key),
    )


def start_add_node(
    app: FastAPI,
    name: str,
    role: str,
    image: str,
    position: tuple[float, float] | None = None,
) -> EditJob:
    """
    Starts the add in the background. The name is checked and claimed here, on the request, so a bad or taken name is
    still a plain 400 and two quick clicks cannot both start.
    :raises ValueError: the name is not valid, is in the topology, or is being added
    """
    name_key = topology_write.reserve_name(app, name)
    job = EditJob(id=str(uuid.uuid4()), kind="add_node", label=name)
    try:
        return _register(
            app,
            job,
            lambda: run_add_node(app, job, name, role, image, name_key, position),
        )
    except BaseException:
        topology_write.release_name(name_key)
        raise


def _start_interface_job(app: FastAPI, kind: str, node: str, interface: str) -> EditJob:
    """
    The interface jobs share their shape: the request has claimed the interface (key) already, the thread changes it and
    always lets it go again.
    :raises ValueError: refused before any deploy: see topology_write.reserve_interface_add / _removal
    """
    adding = kind == "add_interface"
    key = (
        topology_write.reserve_interface_add(app, node, interface)
        if adding
        else topology_write.reserve_interface_removal(app, node, interface)
    )
    job = EditJob(
        id=str(uuid.uuid4()),
        kind=kind,
        label=f"{node}:{interface}",
        node=node,
        interface=interface,
    )
    change = topology_write.add_interface if adding else topology_write.remove_interface

    def work() -> None:
        job.warnings = change(
            app,
            node,
            interface,
            reserved=True,
            on_locked=lambda: setattr(job, "phase", "deploying"),
        )

    verb = "adding" if adding else "removing"

    def target() -> None:
        _execute(
            job,
            f"{verb} interface {node}:{interface}",
            f"{verb} the interface",
            work,
            lambda: topology_write.release_interface(key),
        )

    try:
        return _register(app, job, target)
    except BaseException:
        topology_write.release_interface(key)
        raise


def start_add_interface(app: FastAPI, node: str, interface: str) -> EditJob:
    """
    Starts adding an interface (a network adapter without a link) to an ESXi VM in the background; checks and claims it on the
    request, so a refused one is still a plain error and two quick clicks cannot both start.
    :raises NodeNotFound: no such node (a ValueError)
    :raises ValueError: not an ESXi VM, the name is invalid or taken, the ten adapters are used up, or it is being changed
    """
    return _start_interface_job(app, "add_interface", node, interface)


def start_remove_interface(app: FastAPI, node: str, interface: str) -> EditJob:
    """
    Starts removing an interface without a link from an ESXi VM in the background.
    :raises NodeNotFound: no such node (a ValueError)
    :raises ValueError: not an ESXi VM, no such interface, still used by a link, or it is being changed
    """
    return _start_interface_job(app, "remove_interface", node, interface)
