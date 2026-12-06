"""
VM snapshots of the ESXi VMs of the live topology: list, create, revert, delete, one snapshot on every VM, and the
removal of the snapshots this app gave an expiry date.

(Not to be confused with app/project_snapshots.py, the checkpoints of a design sketch - those are files, these are real
ESXi snapshots of a running lab.)

Only ESXi VMs have them. A GNS3 node (VPCS, IOSv, ...) is refused with a plain sentence. Everything talks to pyVmomi
directly like the rest of the app (`esxi_connection.get_vm(name)`, `vm.snapshot.rootSnapshotList`,
`CreateSnapshot_Task`, `RevertToSnapshot_Task`, `RemoveSnapshot_Task`); a vSphere fault is turned into a readable sentence
(`explain_fault`) - never a stack trace, never a datastore path - and a task is waited for with a bound
(`wait_for_task`), the wait ends with a message instead of hanging when the host never finishes.

A snapshot is identified by the numeric id vSphere gives it inside the VM (`SnapshotTree.id`), as a string.

Expiry: "keep for N days" at creation writes a marker as the LAST line of the snapshot's description,
`[ginnungagap-expires=2026-12-20T10:00:00Z]` (UTC). `sweep_expired` removes exactly the snapshots that carry such a marker
as their last line, with a valid date that has passed - a snapshot made elsewhere, one without the marker or one with a
marker nobody can read is never touched. A description the user typed can not smuggle a marker in: lines that look like
one are dropped from it.

Every action is written to the audit log (app/audit_log.py): who, which VM, which snapshot.
"""

from __future__ import annotations

import re
import threading
import time
from collections import Counter
from collections.abc import Callable, Iterator
from datetime import UTC, datetime, timedelta
from typing import Any

import requests
from fastapi import FastAPI
from loguru import logger
from src.connections.gns3_connection import GNS3Connection  # noqa: F401  (the Builder's imports are circular: connections first)
from src.graph.environment import Environment

from app import audit_log, guest_nics, public_text

# How long a vSphere task is waited for. A memory snapshot or a consolidation of a big VM can take many minutes; a task that
# is still running after this is reported as such (it may well finish on the host), the app does not wait for ever.
TASK_WAIT_SECONDS = 30 * 60
TASK_POLL_SECONDS = 2.0

MAX_NAME_CHARS = 80
MAX_DESCRIPTION_CHARS = 1000
MAX_KEEP_DAYS = 365
# a VM with this many snapshots (or one older than OLD_AFTER_DAYS) gets a warning: delta disks slow it down and fill the datastore
MANY_SNAPSHOTS = 3
OLD_AFTER_DAYS = 7

_EXPIRES_FORMAT = "%Y-%m-%dT%H:%M:%SZ"
_MARKER = re.compile(
    r"^\[ginnungagap-expires=(\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z)\]$"
)
# anything that merely LOOKS like the marker is removed from a text a user typed
_MARKER_LOOKALIKE = re.compile(r"^\s*\[ginnungagap-expires=.*\]\s*$", re.IGNORECASE)
_CONTROL_CHARACTERS = re.compile(r"[\x00-\x1f\x7f]")
_DATASTORE_PATH = re.compile(r"\[[^\]\n]+\]\s*[^\s,;]+")


class SnapshotError(Exception):
    """A snapshot action that cannot be done; the message is a sentence for the user. `status` is the HTTP status it maps to."""

    status = 502


class InvalidRequest(SnapshotError):
    status = 400


class NotFound(SnapshotError):
    status = 404


class Busy(SnapshotError):
    status = 409


# ---------------------------------------------------------------------------------------------------------------------
# one snapshot action per VM at a time
# ---------------------------------------------------------------------------------------------------------------------

_busy: dict[str, str] = {}
_busy_lock = threading.Lock()


def reserve(names: list[str], owner: str) -> None:
    """Claims the VMs for `owner`, all or none. :raises Busy: one of them is claimed already."""
    with _busy_lock:
        taken = [name for name in names if name in _busy]
        if taken:
            raise Busy(
                f"VM {taken[0]!r} already has a snapshot action running - wait until it has finished."
            )
        for name in names:
            _busy[name] = owner


def release(names: list[str], owner: str) -> None:
    with _busy_lock:
        for name in names:
            if _busy.get(name) == owner:
                del _busy[name]


def is_reserved(name: str) -> bool:
    with _busy_lock:
        return name in _busy


# ---------------------------------------------------------------------------------------------------------------------
# readable errors
# ---------------------------------------------------------------------------------------------------------------------

# vSphere fault class name -> what it means for the person at the screen. Looked up along the class hierarchy, so a
# subclass without an entry of its own gets its parent's sentence (SnapshotFault is the catch-all of the snapshot faults).
_FAULT_TEXT = {
    "InvalidState": "The VM is in a state that does not allow this right now (another task may be running on it). Wait a moment and try again.",
    "InvalidPowerState": "The VM's power state does not allow this.",
    "TaskInProgress": "Another task is still running on this VM. Wait until it has finished.",
    "TooManySnapshotLevels": "The VM has reached the maximum depth of its snapshot tree. Delete snapshots you no longer need first.",
    "SnapshotLocked": "The snapshot is locked by another operation. Try again in a moment.",
    "SnapshotDisabled": "Snapshots are switched off for this VM.",
    "SnapshotNoChange": "ESXi found nothing to change.",
    "SnapshotRevertIssue": "ESXi could not revert to this snapshot (the VM no longer matches it).",
    "SnapshotIncompatibleDeviceInVm": "The VM has a device (for example a shared or physical disk, or a passthrough device) that does not allow snapshots.",
    "MultipleSnapshotsNotSupported": "This VM's disks do not support more than one snapshot.",
    "InvalidSnapshotFormat": "The snapshot's files on the datastore are damaged or in an unknown format.",
    "SnapshotCopyNotSupported": "This VM's configuration does not allow a snapshot.",
    "SnapshotCloneNotSupported": "This VM's configuration does not allow a snapshot.",
    "ApplicationQuiesceFault": "The guest could not be quiesced (VMware Tools or a program in the guest did not cooperate). Try again without quiesce.",
    "QuiesceDatastoreIOFailed": "The guest could not be quiesced because the datastore did not answer in time. Try again without quiesce.",
    "SnapshotFault": "ESXi refused the snapshot operation.",
    "NoDiskSpace": "The datastore has no space left. Delete snapshots or free some space and try again.",
    "FileLocked": "A file of the VM is locked by another operation. Try again in a moment.",
    "CannotAccessFile": "A file of the VM can not be accessed on the datastore.",
    "InvalidDatastore": "The VM's datastore is not available.",
    "InsufficientResourcesFault": "The ESXi host does not have enough free resources (memory or disk space) for this.",
    "NoPermission": "The ESXi account this app uses is not allowed to do this.",
    "InvalidName": "ESXi does not accept this snapshot name.",
    "ToolsUnavailable": "VMware Tools is not running in the VM.",
    "VmConfigFault": "The VM's configuration does not allow this.",
    "InvalidVmConfig": "The VM's configuration does not allow this.",
    "HostNotConnected": "The ESXi host is not connected.",
    "ManagedObjectNotFound": "The VM or the snapshot no longer exists on the host - it was probably removed meanwhile.",
    "NotFound": "The VM or the snapshot no longer exists on the host - it was probably removed meanwhile.",
    "RequestCanceled": "The operation was cancelled on the ESXi host.",
    "ConcurrentAccess": "The VM was changed by someone else meanwhile. Try again.",
    "NotSupported": "ESXi does not support this for the VM.",
}


def _fault_name(exc: BaseException) -> str | None:
    for cls in type(exc).__mro__:
        # pyVmomi names its classes "vim.fault.InvalidState": the last part is the fault's own name
        short = cls.__name__.rsplit(".", 1)[-1]
        if short in _FAULT_TEXT:
            return short
    return None


def is_vsphere_fault(exc: BaseException) -> bool:
    from pyVmomi import vmodl

    return isinstance(exc, vmodl.MethodFault) or _fault_name(exc) is not None


def _scrub(text: str) -> str:
    """A fault message without datastore paths or server file paths, on one line, not endless."""
    text = _DATASTORE_PATH.sub("[file]", text)
    text = public_text.redact_paths(text)
    return " ".join(text.split())[:300]


def explain_fault(exc: BaseException) -> str:
    """One sentence for a vSphere fault: a known kind in words, anything else with its (scrubbed) message."""
    known = _fault_name(exc)
    if known is not None:
        return _FAULT_TEXT[known]
    # a pyVmomi fault has `msg` (maybe unset); its str() is a dump of the whole data object, never shown
    message = _scrub(str(exc.msg or "")) if hasattr(exc, "msg") else _scrub(str(exc))
    if message:
        return f"ESXi reported: {message}"
    return f"ESXi reported an error ({type(exc).__name__.rsplit('.', 1)[-1]})."


def describe_error(exc: BaseException) -> str:
    """What a page is told about ANY failure of a snapshot action - a SnapshotError's own sentence, a connection problem, or an unexpected one (no details)."""
    if isinstance(exc, SnapshotError):
        return str(exc)
    if is_vsphere_fault(exc):
        return explain_fault(exc)
    if isinstance(exc, (OSError, RuntimeError, requests.exceptions.RequestException)):
        return f"ESXi could not be reached or did not answer: {_scrub(str(exc)) or type(exc).__name__}"
    logger.opt(exception=exc).error("VM snapshot action failed unexpectedly")
    return f"Unexpected failure ({type(exc).__name__}). Check the server logs."


# ---------------------------------------------------------------------------------------------------------------------
# vSphere tasks
# ---------------------------------------------------------------------------------------------------------------------


# The states of a vSphere TaskInfo that mean "still going" (the other two end the wait).
_TASK_PENDING_STATES = ("queued", "running")


def wait_for_task(
    task: Any,
    what: str,
    *,
    timeout: float | None = None,
    poll: float | None = None,
    sleep: Callable[[float], None] = time.sleep,
    clock: Callable[[], float] = time.monotonic,
    on_progress: Callable[[int], None] | None = None,
) -> Any:
    """
    Waits for a vSphere task and returns its result.
    :param what: the action as a phrase for messages, e.g. "Creating the snapshot of 'VM1'"
    :raises SnapshotError: the task failed (the fault in words) or did not finish within `timeout`
    """
    timeout = TASK_WAIT_SECONDS if timeout is None else timeout
    poll = TASK_POLL_SECONDS if poll is None else poll
    started = clock()
    while True:
        try:
            info = task.info
            state = str(info.state)
        except Exception as exc:
            if is_vsphere_fault(exc):
                raise SnapshotError(f"{what} failed: {explain_fault(exc)}") from exc
            raise
        if state == "success":
            return info.result
        if state == "error":
            raise SnapshotError(f"{what} failed: {explain_fault(info.error)}")
        if state not in _TASK_PENDING_STATES:
            # Not a vSphere task state at all (a host or proxy that answers with something else): waiting for it for the
            # whole timeout would hold the lab lock for half an hour on nothing.
            raise SnapshotError(
                f"{what}: ESXi answered with an unknown task state ({state[:40]!r}), so the result is not known - look at "
                f"the VM's snapshot list before you try again."
            )
        if on_progress is not None:
            progress = getattr(info, "progress", None)
            if isinstance(progress, int):
                on_progress(progress)
        if clock() - started > timeout:
            raise SnapshotError(
                f"{what}: ESXi has not finished within {timeout / 60:.0f} minutes. The task may still be running on the "
                f"host - look at the VM's snapshot list before you try again."
            )
        sleep(poll)


def _start(what: str, call: Callable[[], Any]) -> Any:
    """Starts a vSphere task; a fault that refuses it at once (not an error of the task itself) becomes a sentence too."""
    try:
        return call()
    except SnapshotError:
        raise
    except Exception as exc:
        if is_vsphere_fault(exc):
            raise SnapshotError(f"{what} was refused: {explain_fault(exc)}") from exc
        raise


# ---------------------------------------------------------------------------------------------------------------------
# the expiry marker
# ---------------------------------------------------------------------------------------------------------------------


def format_utc(moment: datetime) -> str:
    return moment.astimezone(UTC).strftime(_EXPIRES_FORMAT)


def split_description(text: str | None) -> tuple[str, datetime | None]:
    """
    (the description without the marker line, the expiry time). The marker only counts as the LAST non-empty line of the
    description and with a date that parses; otherwise the text is returned whole and the expiry is None.
    """
    lines = (text or "").replace("\r\n", "\n").replace("\r", "\n").rstrip().split("\n")
    match = _MARKER.match(lines[-1].strip()) if lines else None
    if match is None:
        return "\n".join(lines).strip(), None
    try:
        expires = datetime.strptime(match.group(1), _EXPIRES_FORMAT).replace(tzinfo=UTC)
    except ValueError:
        return "\n".join(lines).strip(), None
    return "\n".join(lines[:-1]).strip(), expires


def build_description(text: str, expires: datetime | None) -> str:
    """The description to store: the user's text (any marker-looking line removed) plus, last, the marker when there is an expiry."""
    kept = [
        line
        for line in (text or "").replace("\r\n", "\n").replace("\r", "\n").split("\n")
        if not _MARKER_LOOKALIKE.match(line)
    ]
    body = "\n".join(kept).strip()
    if expires is None:
        return body
    marker = f"[ginnungagap-expires={format_utc(expires)}]"
    return f"{body}\n{marker}" if body else marker


# ---------------------------------------------------------------------------------------------------------------------
# reading the snapshot tree
# ---------------------------------------------------------------------------------------------------------------------


def _ref_id(obj: Any) -> str | None:
    """The identity of a vSphere managed object (its moId), None when there is none."""
    value = getattr(obj, "_moId", None)
    return str(value) if value is not None else None


def _walk(vm: Any) -> Iterator[tuple[Any, str | None, int]]:
    """Every node of the VM's snapshot tree, parents first: (tree node, parent id, depth)."""
    snapshot = getattr(vm, "snapshot", None)
    if snapshot is None:
        return

    def visit(
        trees: Any, parent: str | None, depth: int
    ) -> Iterator[tuple[Any, str | None, int]]:
        for tree in trees or []:
            yield tree, parent, depth
            yield from visit(tree.childSnapshotList, str(tree.id), depth + 1)

    yield from visit(snapshot.rootSnapshotList, None, 0)


def find_tree(vm: Any, snapshot_id: str) -> Any:
    """:raises NotFound: the VM has no snapshot with this id"""
    for tree, _parent, _depth in _walk(vm):
        if str(tree.id) == str(snapshot_id):
            return tree
    raise NotFound(
        f"The VM has no snapshot with the id {snapshot_id!r} (it may have been deleted meanwhile)."
    )


def _memory_by_snapshot(vm: Any) -> dict[str, bool]:
    """snapshot moId -> whether its memory was saved, from the VM's file layout (best effort: empty when it cannot be read)."""
    try:
        layout = getattr(vm, "layoutEx", None)
        result: dict[str, bool] = {}
        for entry in getattr(layout, "snapshot", None) or []:
            key = _ref_id(entry.key)
            if key is not None:
                memory_key = getattr(entry, "memoryKey", None)
                result[key] = memory_key is not None and memory_key != -1
        return result
    except Exception as exc:
        logger.debug(f"Could not read the snapshot file layout: {type(exc).__name__}")
        return {}


def _utc(moment: datetime) -> datetime:
    return (moment if moment.tzinfo else moment.replace(tzinfo=UTC)).astimezone(UTC)


def flatten(vm: Any, now: datetime | None = None) -> list[dict[str, Any]]:
    """The VM's snapshot tree as one list, parents before children (the UI indents by `depth`)."""
    now = now or datetime.now(UTC)
    current = (
        _ref_id(vm.snapshot.currentSnapshot) if getattr(vm, "snapshot", None) else None
    )
    memory = _memory_by_snapshot(vm)
    rows = []
    for tree, parent, depth in _walk(vm):
        created = _utc(tree.createTime)
        description, expires = split_description(tree.description)
        reference = _ref_id(tree.snapshot)
        rows.append(
            {
                "id": str(tree.id),
                "name": tree.name,
                "description": description,
                "created": format_utc(created),
                "state": str(tree.state),
                "has_memory": memory.get(reference) if reference is not None else None,
                "quiesced": bool(tree.quiesced),
                "parent_id": parent,
                "depth": depth,
                "current": current is not None and reference == current,
                "age_days": round(max(0.0, (now - created).total_seconds()) / 86400, 1),
                "expires_at": format_utc(expires) if expires else None,
            }
        )
    return rows


def warnings_for(rows: list[dict[str, Any]]) -> list[str]:
    """Why a VM should not keep its snapshots for long: they slow it down (delta disks) and fill the datastore."""
    warnings = []
    if len(rows) >= MANY_SNAPSHOTS:
        warnings.append(
            f"This VM has {len(rows)} snapshots. Every snapshot makes it slower (delta disks) and uses datastore space - "
            f"delete the ones you no longer need."
        )
    old = [row for row in rows if row["age_days"] > OLD_AFTER_DAYS]
    if old:
        names = ", ".join(repr(row["name"]) for row in old[:3]) + (
            ", ..." if len(old) > 3 else ""
        )
        warnings.append(
            f"{len(old)} snapshot(s) older than {OLD_AFTER_DAYS} days: {names}. An old snapshot grows with every write "
            f"and slows the VM - delete it if you do not need it."
        )
    return warnings


def _power_state(vm: Any) -> str:
    return str(vm.runtime.powerState)


def tools_running(vm: Any) -> bool:
    return str(vm.guest.toolsRunningStatus) == "guestToolsRunning"


def list_snapshots(vm: Any, now: datetime | None = None) -> dict[str, Any]:
    rows = flatten(vm, now)
    return {
        "snapshots": rows,
        "warnings": warnings_for(rows),
        "power_state": _power_state(vm),
        "tools_running": tools_running(vm),
    }


# ---------------------------------------------------------------------------------------------------------------------
# which VM
# ---------------------------------------------------------------------------------------------------------------------


def esxi_node(app: FastAPI, name: str) -> Any:
    """The topology node `name`, which has to be an ESXi VM. :raises NotFound: no such node. :raises InvalidRequest: a GNS3 node."""
    graph = app.state.graph
    if graph is None:
        raise SnapshotError(
            app.state.startup_warning or "The topology is not available."
        )
    node = graph.nodes.get(name)
    if node is None:
        raise NotFound(f"There is no node named {name!r}.")
    if node.env != Environment.ON_ESXI:
        raise InvalidRequest(
            f"{name!r} is a GNS3 device ({node.image}) - only ESXi virtual machines can be snapshotted; "
            f"GNS3 nodes have no VM snapshots."
        )
    return node


def esxi_vm(app: FastAPI, name: str) -> tuple[Any, Any]:
    """(topology node, live VM) of an ESXi node. :raises NotFound: the VM is not on the host."""
    node = esxi_node(app, name)
    vm = app.state.esxi_connection.get_vm(name)
    if vm is None:
        raise NotFound(f"VM {name!r} was not found on ESXi.")
    return node, vm


def esxi_vm_names(app: FastAPI) -> list[str]:
    graph = app.state.graph
    if graph is None:
        return []
    return [n.name for n in graph.nodes.values() if n.env == Environment.ON_ESXI]


# ---------------------------------------------------------------------------------------------------------------------
# validation of what a user typed
# ---------------------------------------------------------------------------------------------------------------------


def clean_name(value: str | None) -> str:
    name = (value or "").strip()
    if not name:
        raise InvalidRequest("A snapshot needs a name.")
    if _CONTROL_CHARACTERS.search(name):
        raise InvalidRequest(
            "The snapshot name must not contain control characters or line breaks."
        )
    if len(name) > MAX_NAME_CHARS:
        raise InvalidRequest(
            f"The snapshot name can have at most {MAX_NAME_CHARS} characters."
        )
    return name


def clean_description(value: str | None) -> str:
    text = (value or "").strip()
    if len(text) > MAX_DESCRIPTION_CHARS:
        raise InvalidRequest(
            f"The description can have at most {MAX_DESCRIPTION_CHARS} characters."
        )
    if re.search(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]", text):
        raise InvalidRequest("The description must not contain control characters.")
    return text


def clean_keep_days(value: int | None) -> int | None:
    if value is None:
        return None
    if (
        isinstance(value, bool)
        or not isinstance(value, int)
        or not 1 <= value <= MAX_KEEP_DAYS
    ):
        raise InvalidRequest(
            f'"Keep for" must be a whole number of days from 1 to {MAX_KEEP_DAYS}.'
        )
    return value


def validate_create(
    name: str | None,
    description: str | None,
    memory: bool,
    quiesce: bool,
    keep_days: int | None,
) -> tuple[str, str, int | None]:
    """The checks that need no ESXi: (clean name, clean description, keep_days). :raises InvalidRequest: with the reason."""
    cleaned = (
        clean_name(name),
        clean_description(description),
        clean_keep_days(keep_days),
    )
    if memory and quiesce:
        raise InvalidRequest(
            "Memory and quiesce can not be combined - choose one (the VMware client does not offer both either)."
        )
    return cleaned


# ---------------------------------------------------------------------------------------------------------------------
# audit
# ---------------------------------------------------------------------------------------------------------------------


def _audit_failure(
    actor: str, action: str, node: str, snapshot: str, exc: BaseException
) -> None:
    audit_log.record(
        "vm_snapshot_failed",
        actor,
        f"{action} {node}: {snapshot!r} - {_scrub(describe_error(exc))}",
    )


def _tree_count(tree: Any) -> int:
    return sum(1 + _tree_count(child) for child in tree.childSnapshotList or [])


# ---------------------------------------------------------------------------------------------------------------------
# the actions
# ---------------------------------------------------------------------------------------------------------------------


def create_snapshot(
    app: FastAPI,
    name: str,
    snapshot_name: str,
    description: str = "",
    *,
    memory: bool = False,
    quiesce: bool = False,
    keep_days: int | None = None,
    actor: str,
    now: datetime | None = None,
    on_progress: Callable[[int], None] | None = None,
) -> dict[str, Any]:
    """
    Takes a snapshot of the ESXi VM `name`. Crash-consistent by default (no memory, no quiesce). `memory` saves the running
    state too (the VM is stunned while ESXi writes it, the snapshot is bigger); `quiesce` asks VMware Tools to flush the
    guest's file systems first, which needs the Tools to run - without them the request is refused instead of letting ESXi
    fail. A VM that is not running has no memory and nothing to quiesce: both are left out, with a warning.
    :param keep_days: marks the snapshot as expired after that many days (see the module docstring)
    :raises SnapshotError: refused or failed, the message says why (InvalidRequest / NotFound / Busy are its kinds)
    """
    snapshot_name, description, keep_days = validate_create(
        snapshot_name, description, memory, quiesce, keep_days
    )
    now = now or datetime.now(UTC)
    try:
        _node, vm = esxi_vm(app, name)
        warnings: list[str] = []
        running = _power_state(vm) == "poweredOn"
        if quiesce and running and not tools_running(vm):
            raise InvalidRequest(
                f"Quiesce needs VMware Tools running in {name!r}, and they are not. Take the snapshot without quiesce "
                f"(it is then crash-consistent) or start the Tools first."
            )
        if not running and memory:
            memory = False
            warnings.append(
                "The VM is not running, so there is no memory to save - the snapshot was taken without it."
            )
        if not running and quiesce:
            quiesce = False
            warnings.append(
                "The VM is not running, so there is nothing to quiesce - the snapshot was taken without it."
            )
        expires = now + timedelta(days=keep_days) if keep_days else None
        what = f"Creating the snapshot {snapshot_name!r} of {name!r}"
        task = _start(
            what,
            lambda: vm.CreateSnapshot_Task(
                name=snapshot_name,
                description=build_description(description, expires),
                memory=memory,
                quiesce=quiesce,
            ),
        )
        created = wait_for_task(task, what, on_progress=on_progress)
        snapshot_id = _created_id(vm, created, snapshot_name)
    except Exception as exc:
        _audit_failure(actor, "create", name, snapshot_name, exc)
        raise
    extras = [
        word for word, on in (("with memory", memory), ("quiesced", quiesce)) if on
    ]
    if expires:
        extras.append(f"expires {format_utc(expires)}")
    audit_log.record(
        "vm_snapshot_created",
        actor,
        f"{name}: {snapshot_name!r}" + (f" ({', '.join(extras)})" if extras else ""),
    )
    logger.info(f"VM snapshot {snapshot_name!r} of {name!r} created by {actor}")
    return {
        "node": name,
        "name": snapshot_name,
        "snapshot_id": snapshot_id,
        "memory": memory,
        "quiesce": quiesce,
        "expires_at": format_utc(expires) if expires else None,
        "power_state": _power_state(vm),
        "warnings": warnings,
    }


def _created_id(vm: Any, created: Any, snapshot_name: str) -> str | None:
    """The id of the snapshot just taken: found by the managed object the task returned, else the newest one of that name."""
    wanted = _ref_id(created)
    newest: tuple[datetime, str] | None = None
    for tree, _parent, _depth in _walk(vm):
        if wanted is not None and _ref_id(tree.snapshot) == wanted:
            return str(tree.id)
        if tree.name == snapshot_name and (
            newest is None or _utc(tree.createTime) >= newest[0]
        ):
            newest = (_utc(tree.createTime), str(tree.id))
    return newest[1] if newest else None


def nic_mismatch_warnings(app: FastAPI, node: Any, vm: Any) -> list[str]:
    """
    A revert also restores the VM's network adapters. When an interface was added or removed since the snapshot, the topology
    file and the VM no longer agree: the port groups the VM's adapters sit on are compared with the ones the topology's
    interfaces need.
    """
    try:
        actual = Counter(
            name for name in app.state.esxi_connection.get_vm_network_names(vm) if name
        )
        expected = Counter(
            guest_nics.port_group_of(node, interface) for interface in node.interfaces
        )
    except Exception as exc:
        logger.warning(
            f"Could not compare the network adapters of {node.name!r} after a revert: {type(exc).__name__}"
        )
        return [
            "The VM's network adapters could not be compared with the topology after the revert - run the health check to be sure."
        ]
    missing = sorted((expected - actual).elements())
    unknown = sorted((actual - expected).elements())
    if not missing and not unknown:
        return []
    parts = []
    if missing:
        parts.append(
            f"the topology expects a network adapter on {', '.join(missing)}, the VM has none there"
        )
    if unknown:
        parts.append(
            f"the VM has an adapter on {', '.join(unknown)}, which no interface of the topology uses"
        )
    return [
        (
            f"After the revert the VM's network adapters do not match the topology: {'; '.join(parts)}. "
            f"The snapshot restored the adapters it had back then. Run the health check (verify) to compare the lab with the topology."
        )
    ]


def revert_snapshot(
    app: FastAPI,
    name: str,
    snapshot_id: str,
    *,
    actor: str,
    on_progress: Callable[[int], None] | None = None,
) -> dict[str, Any]:
    """
    Reverts the VM to a snapshot - everything since then is lost. The power state afterwards is the one ESXi restores: a
    snapshot with memory brings the VM back running, one without leaves it powered off. The result carries the VM's real
    power state and `warnings` when the network adapters no longer match the topology.
    """
    snapshot_label = str(snapshot_id)
    try:
        node, vm = esxi_vm(app, name)
        tree = find_tree(vm, snapshot_id)
        snapshot_label = tree.name
        what = f"Reverting {name!r} to {tree.name!r}"
        task = _start(what, lambda: tree.snapshot.RevertToSnapshot_Task())
        wait_for_task(task, what, on_progress=on_progress)
        power_state = _power_state(vm)
        warnings = nic_mismatch_warnings(app, node, vm)
    except Exception as exc:
        _audit_failure(actor, "revert", name, snapshot_label, exc)
        raise
    audit_log.record(
        "vm_snapshot_reverted",
        actor,
        f"{name}: {snapshot_label!r} (now {power_state})",
    )
    logger.info(f"VM {name!r} reverted to snapshot {snapshot_label!r} by {actor}")
    return {
        "node": name,
        "name": snapshot_label,
        "snapshot_id": str(snapshot_id),
        "power_state": power_state,
        "warnings": warnings,
        "verify_suggested": bool(warnings),
    }


def delete_snapshot(
    app: FastAPI,
    name: str,
    snapshot_id: str,
    *,
    remove_children: bool = False,
    actor: str,
    on_progress: Callable[[int], None] | None = None,
) -> dict[str, Any]:
    """
    Deletes a snapshot (its changes are merged into the disk, nothing is lost). Children stay unless `remove_children`.
    """
    snapshot_label = str(snapshot_id)
    try:
        _node, vm = esxi_vm(app, name)
        tree = find_tree(vm, snapshot_id)
        snapshot_label = tree.name
        children = _tree_count(tree)
        what = f"Deleting the snapshot {tree.name!r} of {name!r}"
        task = _start(
            what,
            lambda: tree.snapshot.RemoveSnapshot_Task(
                removeChildren=bool(remove_children), consolidate=True
            ),
        )
        wait_for_task(task, what, on_progress=on_progress)
    except Exception as exc:
        _audit_failure(actor, "delete", name, snapshot_label, exc)
        raise
    removed = 1 + (children if remove_children else 0)
    audit_log.record(
        "vm_snapshot_deleted",
        actor,
        f"{name}: {snapshot_label!r}"
        + (
            f" and {children} child snapshot(s)" if remove_children and children else ""
        ),
    )
    logger.info(f"VM snapshot {snapshot_label!r} of {name!r} deleted by {actor}")
    return {
        "node": name,
        "name": snapshot_label,
        "snapshot_id": str(snapshot_id),
        "removed": removed,
        "kept_children": 0 if remove_children else children,
    }


def group_snapshot(
    app: FastAPI,
    snapshot_name: str,
    description: str = "",
    *,
    memory: bool = False,
    quiesce: bool = False,
    keep_days: int | None = None,
    actor: str,
    on_result: Callable[[list[dict[str, Any]], int], None] | None = None,
    now: datetime | None = None,
) -> list[dict[str, Any]]:
    """
    The same snapshot on every ESXi VM of the current topology, one VM after the other. A VM that fails (gone from the
    host, Tools missing for quiesce, datastore full) is reported and the next one still gets its snapshot: one result per
    VM, {"node", "status": "ok"|"error", "snapshot_id"/"error", "warnings"}.
    :param on_result: called after every VM with (the results so far, how many VMs there are)
    :raises InvalidRequest: bad input, or no ESXi VM in the topology (nothing was done)
    """
    snapshot_name, description, keep_days = validate_create(
        snapshot_name, description, memory, quiesce, keep_days
    )
    names = esxi_vm_names(app)
    if not names:
        raise InvalidRequest("The topology has no ESXi VM to snapshot.")
    results: list[dict[str, Any]] = []
    for name in names:
        try:
            made = create_snapshot(
                app,
                name,
                snapshot_name,
                description,
                memory=memory,
                quiesce=quiesce,
                keep_days=keep_days,
                actor=actor,
                now=now,
            )
            results.append(
                {
                    "node": name,
                    "status": "ok",
                    "snapshot_id": made["snapshot_id"],
                    "warnings": made["warnings"],
                }
            )
        except Exception as exc:
            # one VM that fails never stops the others; create_snapshot has audited it already
            results.append(
                {"node": name, "status": "error", "error": describe_error(exc)}
            )
        if on_result is not None:
            on_result(results, len(names))
    ok = sum(1 for r in results if r["status"] == "ok")
    audit_log.record(
        "vm_snapshot_group_finished",
        actor,
        f"{snapshot_name!r}: {ok} of {len(names)} VM(s) done",
    )
    return results


# ---------------------------------------------------------------------------------------------------------------------
# expiry
# ---------------------------------------------------------------------------------------------------------------------


def expired_rows(vm: Any, now: datetime) -> list[dict[str, Any]]:
    """
    The snapshots of the VM that this app marked and whose time has passed - and only those. A snapshot without the marker
    (made in the vSphere client, by a script, by someone else), or with one that is not valid, is never in the list.
    """
    return [
        row
        for row in flatten(vm, now)
        if row["expires_at"] is not None
        and datetime.strptime(row["expires_at"], _EXPIRES_FORMAT).replace(tzinfo=UTC)
        <= now
    ]


def remove_expired_on_vm(
    app: FastAPI, name: str, vm: Any, now: datetime, *, actor: str = "system"
) -> tuple[list[dict[str, Any]], list[str]]:
    """
    Removes the expired snapshots of one VM, one at a time, reading the tree again before each. Children of a removed
    snapshot are kept (a child of its own that has not expired stays). A failure on one snapshot is recorded and the others
    are still tried. :return: (the removed ones, error sentences)
    """
    removed: list[dict[str, Any]] = []
    errors: list[str] = []
    failed: set[str] = set()
    for _ in range(len(flatten(vm, now)) + 1):
        todo = [row for row in expired_rows(vm, now) if row["id"] not in failed]
        if not todo:
            break
        row = todo[0]
        what = f"Removing the expired snapshot {row['name']!r} of {name!r}"
        try:
            tree = find_tree(vm, row["id"])
            task = _start(
                what,
                lambda tree=tree: tree.snapshot.RemoveSnapshot_Task(
                    removeChildren=False, consolidate=True
                ),
            )
            wait_for_task(task, what)
        except Exception as exc:
            failed.add(row["id"])
            sentence = describe_error(exc)
            errors.append(f"{name}: {row['name']!r}: {sentence}")
            audit_log.record(
                "vm_snapshot_failed",
                actor,
                f"remove expired {name}: {row['name']!r} - {_scrub(sentence)}",
            )
            continue
        removed.append(
            {
                "node": name,
                "snapshot_id": row["id"],
                "name": row["name"],
                "expires_at": row["expires_at"],
            }
        )
        audit_log.record(
            "vm_snapshot_expired_removed",
            actor,
            f"{name}: {row['name']!r} (expired {row['expires_at']})",
        )
        logger.info(f"Expired VM snapshot {row['name']!r} of {name!r} removed")
    return removed, errors


def sweep_expired(app: FastAPI, now: datetime | None = None) -> dict[str, Any]:
    """
    One pass over the ESXi VMs of the current topology (a VM with a snapshot action running is skipped until the next pass):
    removes what has expired. {"removed": [...], "errors": [...]}. Never raises for one VM's trouble.
    """
    now = now or datetime.now(UTC)
    removed: list[dict[str, Any]] = []
    errors: list[str] = []
    for name in esxi_vm_names(app):
        try:
            reserve([name], "expiry sweep")
        except Busy:
            continue
        try:
            vm = app.state.esxi_connection.get_vm(name)
            if vm is None:
                continue
            done, failed = remove_expired_on_vm(app, name, vm, now)
            removed += done
            errors += failed
        except Exception as exc:
            errors.append(f"{name}: {describe_error(exc)}")
        finally:
            release([name], "expiry sweep")
    return {"removed": removed, "errors": errors}
