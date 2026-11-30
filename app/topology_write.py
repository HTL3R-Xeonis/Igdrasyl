"""
Live node/link create+delete, via TopologyBuilder's own TopologyBackend
facade - the write-side counterpart to app/topology.py's read-only
load_graph(). Kept in its own module, independently testable, same
separation main.py already uses for config_push.py/vm_screen.py.

TopologyBackend constructs its own VMOrchestrator internally (its own
ESXi connection, separate from app.state.esxi_connection) - a real,
inherited second-session cost, not fixable from this repo. Built lazily
here (on first mutating call, not in main.py's lifespan) so that cost -
and any of its construction failures - is only paid if Phase B is
actually used, rather than becoming a second way for the whole app to
fail to start.
"""

from __future__ import annotations

import os
import threading
from collections.abc import Callable, Iterator
from contextlib import contextmanager, nullcontext
from pathlib import Path
from typing import Any

import requests
from fastapi import FastAPI
from loguru import logger
from src.backend import TopologyBackend
from src.connections.api_handler import APIHandler
from src.graph.environment import Environment
from src.settings import Settings

from app import node_names
from app.esxi_session import EsxiUnavailable, password_missing_message
from app.live_lock import exclusive
from app.topology import load_graph


def get_or_create_backend(app: FastAPI) -> TopologyBackend:
    backend = getattr(app.state, "topology_backend", None)
    if backend is None:
        esxi_host = Settings.ESXI.IP
        esxi_password = Settings.ESXI.PASSWORD
        gns3_password = Settings.GNS3.PASSWORD
        for service, password in (("ESXi", esxi_password), ("GNS3", gns3_password)):
            if not password:
                message = password_missing_message(service, esxi_host)
                logger.error(message)
                raise EsxiUnavailable(message)
        backend = TopologyBackend(
            esxi_host,
            Settings.ESXI.PORT,
            Settings.ESXI.USERNAME,
            esxi_password,
            Settings.ESXI.GNS3_VM_NAME,
            Settings.GNS3.USERNAME,
            gns3_password,
            Settings.GNS3.PORT,
        )
        app.state.topology_backend = backend
    return backend


# Why the last GNS3 template fetch failed (None while it works). list_templates reports it to the frontend as a warning,
# so the missing port lists and categories are explained on screen and not only in the log.
_template_detail_error: str | None = None


def _fetch_gns3_templates() -> list[dict]:
    """
    Raw template list from the GNS3 Template-API server (see
    Settings.API.GNS3_TEMPLATE_SERVER_URL) - the one shared fetch behind
    both _gns3_template_categories and _gns3_template_port_specs, so
    list_templates only hits this server once for both instead of twice.

    Deliberately tolerant of the Template-API server being unreachable,
    slow, or returning a differently-shaped body (that exact server has
    had a real outage this project already hit and diagnosed) - any failure here just means the frontend falls back to
    guessing (categories) or free text (ports) for every GNS3 template,
    a degraded UI, not a broken /templates endpoint.
    """
    global _template_detail_error
    if Settings.API.LITERAL_API_VALUES:
        return []
    try:
        data = APIHandler.get(f"{Settings.API.GNS3_TEMPLATE_SERVER_URL}/api/templates")
        _template_detail_error = None
        return data.get("templates", [])
    except (
        requests.exceptions.RequestException,
        TimeoutError,
        ValueError,
        KeyError,
    ) as exc:
        logger.warning(
            f"Couldn't fetch GNS3 template details, frontend will fall back to guessing/free text: {exc}"
        )
        _template_detail_error = f"{type(exc).__name__}: {exc}"
        return []


def _gns3_template_categories(templates: list[dict]) -> dict[str, str]:
    """
    name -> GNS3 category ("router"/"switch"/"guard"/"guest"/...).
    Lets the frontend's Add Node Role filter go by GNS3's own real
    categorization instead of guessing from a template's display name
    (which the name alone can't reliably tell apart - e.g. Cisco's
    "IOSv" router and "IOSvL2" switch images only differ by an "L2"
    substring).
    :param templates: _fetch_gns3_templates()'s own result
    """
    return {
        template["name"]: template["category"]
        for template in templates
        if "name" in template and "category" in template
    }


def _gns3_template_port_specs(templates: list[dict]) -> dict[str, dict[str, Any]]:
    """
    name -> {"adapters", "port_name_format", "port_segment_size",
    "first_port_name"} for every GNS3 template whose real interface
    names can be computed without ever deploying it - lets Add Link
    offer the same named ports GNS3 itself would create (e.g. Cisco
    IOSv's Gi0/0..Gi0/3) for a node that was never actually deployed
    (the offline design canvas's whole point - see app/design.py), and
    as a same-quality fallback for a live node whose own GET
    /nodes/{name}/ports call fails transiently. GNS3's own port-naming
    rule, reproduced in the frontend's computeGns3PortNames(): port
    index i's name is port_name_format.format(i % port_segment_size,
    i // port_segment_size) when port_segment_size is set, otherwise
    just port_name_format.format(i, 0) - except index 0 uses
    first_port_name verbatim when the template gives one.

    A template missing "adapters" or "port_name_format" has no entry here
    unless it is one of the built-in nodes with fixed port names
    (_BUILTIN_PORT_SPECS: Ethernet switch, Ethernet hub, VPCS). The others
    (Cloud, NAT, Frame Relay/ATM switch, Docker-based ones) GNS3 names
    dynamically; the frontend offers a free-text field for those, and the
    ESXi images get the adapter names eth0..eth9 (see promptForInterface).
    :param templates: _fetch_gns3_templates()'s own result
    """
    specs = {}
    for template in templates:
        name = template.get("name")
        adapters = template.get("adapters")
        port_name_format = template.get("port_name_format")
        if name and adapters and port_name_format:
            specs[name] = {
                "adapters": adapters,
                "port_name_format": port_name_format,
                "port_segment_size": template.get("port_segment_size") or 0,
                "first_port_name": template.get("first_port_name") or "",
            }
        elif name in _BUILTIN_PORT_SPECS:
            specs[name] = dict(_BUILTIN_PORT_SPECS[name])
    return specs


# GNS3's own simple infrastructure nodes declare no port format in the template list, but GNS3 creates their ports with
# fixed names when the node is deployed (the Ethernet switch and hub with eight ports "Ethernet0".."Ethernet7", VPCS with
# one). The offline design canvas has no deployed node to ask, so Add Link is given the same names from here. The Builder
# matches an interface to a GNS3 port by name, by the only port, or by the trailing number, so these names always resolve.
_BUILTIN_PORT_SPECS: dict[str, dict[str, Any]] = {
    "Ethernet switch": {
        "adapters": 8,
        "port_name_format": "Ethernet{0}",
        "port_segment_size": 0,
        "first_port_name": "",
    },
    "Ethernet hub": {
        "adapters": 8,
        "port_name_format": "Ethernet{0}",
        "port_segment_size": 0,
        "first_port_name": "",
    },
    "VPCS": {
        "adapters": 1,
        "port_name_format": "Ethernet{0}",
        "port_segment_size": 0,
        "first_port_name": "",
    },
}


_HIDDEN_TEMPLATE_NAMES = frozenset({"gns3-vm", "ginnungagap-appliance"})


# Appliance images carry their version in the template name (ginnungagap-appliance-v1.0.0); with the built-in list every
# such name is hidden too. A list set through the environment is matched exactly, as before.
_APPLIANCE_IMAGE_PREFIX = "ginnungagap-appliance-"


def _is_hidden(name: object, hidden: frozenset[str]) -> bool:
    folded = str(name).casefold()
    if folded in hidden:
        return True
    return hidden is _HIDDEN_TEMPLATE_NAMES and folded.startswith(
        _APPLIANCE_IMAGE_PREFIX
    )


def _hidden_template_names() -> frozenset[str]:
    configured = os.getenv("TOPOLOGYOPERATOR_HIDDEN_TEMPLATE_NAMES", "")
    names = frozenset(
        name.strip().casefold() for name in configured.split(",") if name.strip()
    )
    return names or _HIDDEN_TEMPLATE_NAMES


def list_templates() -> dict[str, Any]:
    """List placeable images for the live and design palettes.

    Category and port metadata describe visible GNS3 entries. The underlying
    template catalog still provides all images for deployment and validation.
    :raises TimeoutError: propagated from either Template-API server.
    """
    hidden = _hidden_template_names()
    gns3_templates = [
        template
        for template in _fetch_gns3_templates()
        if not _is_hidden(template.get("name", ""), hidden)
    ]
    result: dict[str, Any] = {
        "gns3": sorted(
            name
            for name in APIHandler.get_gns3_template_names()
            if not _is_hidden(name, hidden)
        ),
        "esxi": sorted(
            name
            for name in APIHandler.get_esxi_template_names()
            if not _is_hidden(name, hidden)
        ),
        "gns3_categories": _gns3_template_categories(gns3_templates),
        "gns3_port_specs": _gns3_template_port_specs(gns3_templates),
    }
    if _template_detail_error:
        result["warnings"] = [
            (
                "The GNS3 template service did not answer, so device categories and port lists are not available "
                f"({_template_detail_error})."
            )
        ]
    return result


_PENDING_NAMES: set[str] = set()  # lower-cased names of nodes being added right now
_PENDING_LOCK = threading.Lock()


def _check_name_free(app: FastAPI, key: str, name: str) -> None:
    """Raises ValueError when the (lower-cased) name is in the topology or being added. Call with _PENDING_LOCK held."""
    existing = (
        {n.lower() for n in app.state.graph.nodes}
        if getattr(app.state, "graph", None) is not None
        else set()
    )
    if key in existing:
        raise ValueError(f"a node named {name!r} already exists")
    if key in _PENDING_NAMES:
        raise ValueError(
            f"a node named {name!r} is just being deployed - pick another name"
        )


def reserve_name(app: FastAPI, name: str) -> str:
    """
    Validates a new node's name and claims it, the moment the request arrives - before it may have to wait for the live
    lock - so a second "Add node" with the same name is turned down at once, even while the first is still deploying and
    not yet in the topology. Case-insensitive, like ESXi VM names effectively are. Hand the returned key to release_name().
    :raises ValueError: the name is not valid, is in the topology, or is being added
    """
    existing = app.state.graph.nodes if app.state.graph is not None else ()
    node_names.validate(name, existing)
    key = name.strip().lower()
    if not key:
        raise ValueError("name must not be empty")
    with _PENDING_LOCK:
        _check_name_free(app, key, name)
        _PENDING_NAMES.add(key)
    return key


def release_name(key: str) -> None:
    with _PENDING_LOCK:
        _PENDING_NAMES.discard(key)


@contextmanager
def _reserved_name(app: FastAPI, name: str) -> Iterator[None]:
    """reserve_name() for the length of a with block."""
    key = reserve_name(app, name)
    try:
        yield
    finally:
        release_name(key)


@contextmanager
def _restore_on_failure(app: FastAPI, what: str) -> Iterator[None]:
    """
    Safety net: TopologyBackend deploys first and writes the topology file only
    after that succeeded, so a failed deploy normally leaves the file alone. If
    the file was touched anyway (a partial write, a future change there), put it
    back exactly as it was and re-read the graph. Whatever a failed deploy half
    created on ESXi/GNS3 is not touched here - Find Orphans lists and removes it.
    """
    path = Path(Settings.TOPOLOGY_FILE)
    before = path.read_text(encoding="utf-8")
    try:
        yield
    except Exception as failure:
        logger.warning(f"Failed {what}: restoring the topology file as it was")
        try:
            path.write_text(before, encoding="utf-8")
        except OSError as exc:
            # The user must not read "it failed, nothing changed" when the file may be half written.
            logger.error(f"Could not restore {path} after failed {what}: {exc}")
            raise RuntimeError(
                f"Failed {what} ({failure}) and the topology file {path.name} could not be restored ({exc}) - "
                f"check its content before the next change."
            ) from failure
        try:
            app.state.graph = load_graph()
        except Exception as exc:
            # app.state.graph is only replaced after a successful change, so it still matches the restored file.
            logger.warning(f"Could not reload the topology after the rollback: {exc}")
        raise


def builder_warnings(backend: Any) -> list[str]:
    """
    Notes of the Builder about interface names it corrected automatically during the last live change (for example a link
    written as 'gi0/2' wired to the port 'Ethernet2'), returned once. An older Builder without the method gives none.
    """
    take = getattr(backend, "take_warnings", None)
    if not callable(take):
        return []
    try:
        return [str(note) for note in take()]
    except (
        Exception
    ) as exc:  # the change itself succeeded, the notes are only extra information
        logger.warning(f"Could not read the Builder's warnings: {exc}")
        return []


def add_node(
    app: FastAPI,
    name: str,
    role: str,
    image: str,
    *,
    name_reserved: bool = False,
    on_locked: Callable[[], None] | None = None,
) -> list[str]:
    """
    Adds the node and deploys it live (slow). `name_reserved`: the caller already holds the name through reserve_name()
    (a background job that reserved it when the request arrived) and releases it itself. `on_locked` is called once the live
    lock is held, i.e. when the deploy really starts (before that the add waits behind another change to the lab).
    """
    existing = app.state.graph.nodes if app.state.graph is not None else ()
    node_names.validate(name, existing)
    with (
        nullcontext() if name_reserved else _reserved_name(app, name),
        exclusive("Add node"),
    ):
        if on_locked is not None:
            on_locked()
        if not Settings.TOPOLOGY_FILE:
            raise RuntimeError("Select a project before editing a live topology")
        logger.info(f"Adding node {name!r} (role {role}, image {image!r}) live")
        backend = get_or_create_backend(app)
        with _restore_on_failure(app, f"adding node {name!r}"):
            backend.add_node(Settings.TOPOLOGY_FILE, name, role, image)
        app.state.graph = load_graph()
        logger.info(f"Node {name!r} added")
        return builder_warnings(backend)


# VMware allows ten network adapters per VM (the frontend's ESXI_MAX_ADAPTERS says the same).
ESXI_MAX_ADAPTERS = 10


class NodeNotFound(ValueError):
    """The node of an interface change is not in the topology (a ValueError for the jobs, a 404 for the routes)."""


# Interface changes being deployed right now: (node, interface key) -> "add" | "remove". Reserved when the request arrives -
# before it may wait for the live lock - so a second click on the same interface is turned down at once, and the adapters
# of a VM still being added are counted against the limit of ten.
_PENDING_INTERFACES: dict[tuple[str, str], str] = {}


def _esxi_node(app: FastAPI, node_name: str) -> Any:
    """The topology node `node_name`, which must be an ESXi VM (only those have network adapters of their own)."""
    graph = getattr(app.state, "graph", None)
    if graph is None:
        raise ValueError(app.state.startup_warning or "topology unavailable")
    node = graph.nodes.get(node_name)
    if node is None:
        raise NodeNotFound(f"no node named {node_name!r}")
    if node.env != Environment.ON_ESXI:
        raise ValueError(
            f"{node_name!r} is not an ESXi VM: only an ESXi VM gets network adapters added or removed here "
            f"(the ports of a GNS3 device come from its template)"
        )
    return node


def _require_addable(node: Any, node_name: str, interface: str, pending: int) -> None:
    node_names.validate_interface(interface, node.interfaces)
    count = len(node.interfaces) + pending
    if count >= ESXI_MAX_ADAPTERS:
        raise ValueError(
            f"{node_name!r} already has {count} network adapters - VMware allows at most {ESXI_MAX_ADAPTERS} per VM"
        )


def _require_removable(node: Any, node_name: str, interface: str) -> None:
    found = node.interfaces.get(interface)
    if len(node.interfaces) <= 1 and found is not None and found.neighbour is None:
        raise ValueError(
            f"{interface!r} is the only network adapter of {node_name!r} - a VM keeps at least one"
        )
    if found is None:
        raise ValueError(f"{node_name!r} has no interface {interface!r}")
    if found.neighbour is not None:
        raise ValueError(
            f"{node_name}:{interface} is used by the link to {found.neighbour.name!r} - delete the link first"
        )


def _reserve_interface(
    app: FastAPI, node_name: str, interface: str, kind: str
) -> tuple[str, str]:
    node = _esxi_node(app, node_name)
    with _PENDING_LOCK:
        pending = sum(
            1
            for (n, _), k in _PENDING_INTERFACES.items()
            if n == node_name and k == "add"
        )
        if kind == "add":
            _require_addable(node, node_name, interface, pending)
        else:
            _require_removable(node, node_name, interface)
        key = (node_name, node_names.interface_key(interface))
        if key in _PENDING_INTERFACES:
            raise ValueError(
                f"{node_name}:{interface} is just being {'added' if _PENDING_INTERFACES[key] == 'add' else 'removed'}"
                f" - wait until that is done"
            )
        _PENDING_INTERFACES[key] = kind
    return key


def reserve_interface_add(
    app: FastAPI, node_name: str, interface: str
) -> tuple[str, str]:
    """
    Checks a new interface of an ESXi VM and claims it, the moment the request arrives (see _PENDING_INTERFACES). Hand the
    returned key to release_interface().
    :raises NodeNotFound: no such node (a ValueError)
    :raises ValueError: not an ESXi VM, an invalid or taken name, the ten adapters are used up, or it is being changed
    """
    return _reserve_interface(app, node_name, interface, "add")


def reserve_interface_removal(
    app: FastAPI, node_name: str, interface: str
) -> tuple[str, str]:
    """
    Checks the removal of an interface of an ESXi VM and claims it. Hand the key to release_interface().
    :raises NodeNotFound: no such node (a ValueError)
    :raises ValueError: not an ESXi VM, no such interface, still used by a link, or it is being changed
    """
    return _reserve_interface(app, node_name, interface, "remove")


def release_interface(key: tuple[str, str]) -> None:
    with _PENDING_LOCK:
        _PENDING_INTERFACES.pop(key, None)


@contextmanager
def _reserved_interface(
    app: FastAPI, node_name: str, interface: str, kind: str
) -> Iterator[None]:
    key = _reserve_interface(app, node_name, interface, kind)
    try:
        yield
    finally:
        release_interface(key)


def add_interface(
    app: FastAPI,
    node_name: str,
    interface: str,
    *,
    reserved: bool = False,
    on_locked: Callable[[], None] | None = None,
) -> list[str]:
    """
    Gives an ESXi VM one more network adapter, named `interface`, that no link uses (the Builder hot-adds it, also to a
    running VM, and records it as `extra_interfaces` in the topology file). `reserved`/`on_locked` as for add_node.
    :raises ValueError: refused (see reserve_interface_add), also by the Builder
    """
    with (
        nullcontext()
        if reserved
        else _reserved_interface(app, node_name, interface, "add"),
        exclusive("Add interface"),
    ):
        if on_locked is not None:
            on_locked()
        if not Settings.TOPOLOGY_FILE:
            raise RuntimeError("Select a project before editing a live topology")
        # Another change may have run while this one waited for the lock: look at the topology as it is now.
        _require_addable(_esxi_node(app, node_name), node_name, interface, 0)
        logger.info(f"Adding interface {interface!r} to node {node_name!r} live")
        backend = get_or_create_backend(app)
        with _restore_on_failure(app, f"adding interface {node_name}:{interface}"):
            backend.add_interface(Settings.TOPOLOGY_FILE, node_name, interface)
        app.state.graph = load_graph()
        logger.info(f"Interface {node_name}:{interface} added")
        return builder_warnings(backend)


def remove_interface(
    app: FastAPI,
    node_name: str,
    interface: str,
    *,
    reserved: bool = False,
    on_locked: Callable[[], None] | None = None,
) -> list[str]:
    """
    Removes an interface that no link uses from an ESXi VM (the Builder removes the adapter and the entry of the topology
    file). `reserved`/`on_locked` as for add_node.
    :raises ValueError: refused (see reserve_interface_removal), also by the Builder
    """
    with (
        nullcontext()
        if reserved
        else _reserved_interface(app, node_name, interface, "remove"),
        exclusive("Remove interface"),
    ):
        if on_locked is not None:
            on_locked()
        if not Settings.TOPOLOGY_FILE:
            raise RuntimeError("Select a project before editing a live topology")
        _require_removable(_esxi_node(app, node_name), node_name, interface)
        logger.warning(f"Removing interface {interface!r} of node {node_name!r} live")
        backend = get_or_create_backend(app)
        with _restore_on_failure(app, f"removing interface {node_name}:{interface}"):
            backend.remove_interface(Settings.TOPOLOGY_FILE, node_name, interface)
        app.state.graph = load_graph()
        logger.info(f"Interface {node_name}:{interface} removed")
        return builder_warnings(backend)


def remove_node(app: FastAPI, name: str) -> None:
    with exclusive("Remove node"):
        if not Settings.TOPOLOGY_FILE:
            raise RuntimeError("Select a project before editing a live topology")
        logger.warning(
            f"Removing node {name!r} live (GNS3 node and ESXi VM are deleted)"
        )
        backend = get_or_create_backend(app)
        backend.remove_node(Settings.TOPOLOGY_FILE, name)
        app.state.graph = load_graph()
        logger.info(f"Node {name!r} removed")


def add_link(app: FastAPI, node1: str, if1: str, node2: str, if2: str) -> list[str]:
    with exclusive("Add link"):
        if not Settings.TOPOLOGY_FILE:
            raise RuntimeError("Select a project before editing a live topology")
        logger.info(f"Adding link {node1}:{if1} <-> {node2}:{if2} live")
        backend = get_or_create_backend(app)
        with _restore_on_failure(app, f"adding link {node1}-{node2}"):
            backend.add_link(Settings.TOPOLOGY_FILE, node1, if1, node2, if2)
        app.state.graph = load_graph()
        logger.info(f"Link {node1}:{if1} <-> {node2}:{if2} added")
        return builder_warnings(backend)


def remove_link(
    app: FastAPI,
    node1: str,
    node2: str,
    if1: str | None = None,
    if2: str | None = None,
) -> None:
    """``if1``/``if2`` pick one of several links between the same two nodes (see TopologyBackend.remove_link)."""
    with exclusive("Remove link"):
        if not Settings.TOPOLOGY_FILE:
            raise RuntimeError("Select a project before editing a live topology")
        label = (
            f"{node1}{':' + if1 if if1 else ''} <-> {node2}{':' + if2 if if2 else ''}"
        )
        logger.warning(f"Removing link {label} live")
        backend = get_or_create_backend(app)
        if if1 is None and if2 is None:
            backend.remove_link(Settings.TOPOLOGY_FILE, node1, node2)
        else:
            backend.remove_link(Settings.TOPOLOGY_FILE, node1, node2, if1, if2)
        app.state.graph = load_graph()
        logger.info(f"Link {label} removed")
