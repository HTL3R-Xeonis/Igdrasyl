"""
The deploy guard: a live change that deploys the whole topology file must not silently import VMs this host does not have.

Why: two host profiles can select the SAME library project, so its topology file is shared state. On 2026-12-06 adding ONE
node while working on host B made the Builder deploy the whole file to host B and import seven other VMs (the ones that only
existed on host A) before it was aborted. Every live change that ends in an incremental `deploy_graph` does that - the
Builder reads the topology file fresh and imports every ESXi VM of it that has no VM of that name on the host yet:

    add node, add interface, remove interface, add link   (TopologyBackend.add_node/add_interface/remove_interface/add_link)
    apply of staged changes                                (the same add_node/add_link calls, one after the other)

Removing a node or a link does not deploy anything (TopologyBackend.remove_node/remove_link only delete), so they are not
guarded. A project import or a library deploy is a deliberate deploy of everything, with its own preview and confirmation.

The guard computes the ESXi VMs of the topology file the host does not have, the same way the Builder decides whether to
import (VMOrchestrator -> ESXiConnection.deploy_virtual_machine(incremental=True) skips a node when a VM with its name OR an
auto-renamed duplicate of it - "PC4 (11)", "PC4_1", "PC4 2" - exists). Whatever remains, except the node the action itself
adds, would be imported: the request is then refused with 409 {"needs_confirmation": true, "would_import": [...],
"message": ...} unless it carries `confirm_full_deploy: true`.

When the host's state cannot be read the guard lets the change through (and logs a warning): see check().
"""

from __future__ import annotations

import os
import re
from collections.abc import Iterable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from loguru import logger
from src.graph.environment import Environment
from src.settings import Settings

from app import project_selection
from app.routes.common import SETTINGS_ENV_VAR
from app.topology import load_graph


@dataclass(frozen=True)
class DeployCheck:
    """
    What a deploy of the topology file would import on this host.
    :param checked: False when the host's state or the topology file could not be read (see `reason`): nothing is known.
    :param missing: every ESXi VM of the topology file the host has no VM for, in file order.
    :param would_import: `missing` without the nodes the action itself adds - what needs the user's confirmation.
    :param reason: why the check could not be made (only when `checked` is False).
    """

    checked: bool
    missing: list[str] = field(default_factory=list)
    would_import: list[str] = field(default_factory=list)
    reason: str | None = None

    @property
    def needs_confirmation(self) -> bool:
        return bool(self.would_import)


class NeedsConfirmation(Exception):
    """A deploy would import VMs the request did not name and `confirm_full_deploy` is not set (answered as 409)."""

    def __init__(self, would_import: list[str], shared_with: list[str]) -> None:
        self.would_import = would_import
        self.shared_with = shared_with
        super().__init__(confirmation_message(would_import))

    @property
    def body(self) -> dict[str, Any]:
        body: dict[str, Any] = {
            "needs_confirmation": True,
            "would_import": self.would_import,
            "message": confirmation_message(self.would_import),
        }
        if self.shared_with:
            body["shared_with"] = self.shared_with
        return body


def confirmation_message(names: list[str]) -> str:
    count = len(names)
    vms = "1 VM" if count == 1 else f"{count} VMs"
    return (
        f"This change would also import {vms} that this host does not have yet: {', '.join(names)}. "
        "The project's topology file lists them, which usually means the project is shared with another host. "
        'Importing takes a long time and cannot be undone here. Repeat the request with "confirm_full_deploy": true '
        "to go ahead anyway."
    )


def vm_alias_pattern(name: str) -> re.Pattern[str]:
    """`name` itself or an auto-renamed duplicate of it: ESXi appends '_1', ' 2' or ' (1)' on a name collision."""
    # the same expression as the Builder's _vm_alias_pattern (src/connections/esxi_connection.py)
    return re.compile(rf"^{re.escape(name)}([ _]\(?\d+\)?)?$")


class HostUnreadable(Exception):
    """The VM list of the host could not be read (or came back in a shape nobody can use)."""


def vm_names_on_host(connection: Any) -> list[str]:
    """
    The names of every VM on the host, from ONE read (the Builder's vm_table; an older Builder without it: get_all_vms).
    :raises HostUnreadable: the connection has neither call, or answered something that is not a list of VMs.
    :raises Exception: whatever the connection raises (host down, login refused, ...).
    """
    for call_name in ("vm_table", "get_all_vms"):
        call = getattr(connection, call_name, None)
        if not callable(call):
            continue
        rows = call()
        if not isinstance(rows, (list, tuple)):
            raise HostUnreadable(f"{call_name}() did not answer a list of VMs")
        return [str(name) for row in rows if (name := getattr(row, "name", None))]
    raise HostUnreadable("the ESXi connection cannot list the VMs of the host")


def esxi_node_names(graph: Any) -> list[str]:
    """The nodes of the graph that are ESXi VMs, in file order - the only ones a deploy imports (GNS3 nodes are created in GNS3)."""
    return [
        node.name for node in graph.nodes.values() if node.env == Environment.ON_ESXI
    ]


def missing_vms(
    node_names: Iterable[str], existing_vm_names: Iterable[str]
) -> list[str]:
    """The node names without a VM on the host: neither the name itself nor an auto-renamed duplicate of it exists."""
    existing = list(existing_vm_names)
    return [
        name
        for name in node_names
        if not any(vm_alias_pattern(name).match(vm) for vm in existing)
    ]


def _topology_graph(app: Any) -> Any:
    """
    The topology file as the Builder is about to read it: fresh from disk, not app.state.graph - another host (or an earlier
    change) may have added to the shared file since this process loaded it, which is exactly the case that hurts. The
    loaded graph is the fallback when the file cannot be parsed right now.
    """
    try:
        return load_graph()
    except Exception as exc:
        graph = getattr(app.state, "graph", None)
        if graph is None:
            raise
        logger.warning(
            f"Deploy guard: could not read the topology file ({exc}); using the topology loaded earlier"
        )
        return graph


def check(app: Any, adds: Iterable[str] = ()) -> DeployCheck:
    """
    Which ESXi VMs of the topology file this host does not have yet, and which of them are more than the action itself adds.
    Read-only: one read of the host's VM list, nothing is changed.

    Fails open when the state cannot be read (host down, login refused, topology file unreadable): the answer is
    `checked=False` with the reason, a warning is logged, and the change goes on. Reasons: the deploy the change starts needs
    the very same ESXi host and reads the very same file - when they cannot be read it fails by itself, before any VM is
    imported (it reads the port groups first), with its own, clearer error; and a refusal that cannot name a single VM gives
    the user nothing to confirm, so it would only lock the host's canvas against every edit while ESXi is unreachable.
    The unsafe case - the host answered and VMs are missing - is the one that fails closed.

    :param adds: names of the nodes the action itself adds (they are no surprise): left out of `would_import`.
    """
    if getattr(Settings, "ONLY_ON_GNS3", False):
        return DeployCheck(
            checked=True
        )  # the Builder imports no VM at all in this mode
    try:
        names = esxi_node_names(_topology_graph(app))
        if not names:
            return DeployCheck(checked=True)
        missing = missing_vms(names, vm_names_on_host(app.state.esxi_connection))
    except Exception as exc:
        reason = f"{type(exc).__name__}: {exc}"
        logger.warning(
            f"Deploy guard: could not tell which VMs this host lacks ({reason}); letting the change through"
        )
        return DeployCheck(checked=False, reason=reason)
    own = set(adds)
    return DeployCheck(
        checked=True,
        missing=missing,
        would_import=[name for name in missing if name not in own],
    )


def shared_with_active_host() -> list[str]:
    """The other hosts that have the active host's project selected (for the refusal's answer); empty when unknown."""
    active = os.getenv(SETTINGS_ENV_VAR)
    return project_selection.shared_with_host(Path(active).name if active else None)


def enforce(app: Any, adds: Iterable[str] = (), confirmed: bool = False) -> None:
    """
    The guard of a live change that deploys the topology file.
    :param adds: names of the nodes the action itself adds
    :param confirmed: the request carried `confirm_full_deploy: true` - nothing is checked then
    :raises NeedsConfirmation: other VMs than the added ones would be imported and the request did not confirm it.
    """
    if confirmed:
        logger.warning(
            "Deploy guard skipped: the request confirmed a full deploy (confirm_full_deploy)"
        )
        return
    result = check(app, adds)
    if result.needs_confirmation:
        logger.warning(
            f"Deploy guard refused a change: it would also import {len(result.would_import)} VM(s) "
            f"this host does not have: {', '.join(result.would_import)}"
        )
        raise NeedsConfirmation(result.would_import, shared_with_active_host())
