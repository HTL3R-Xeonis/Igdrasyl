"""The live lab: topology, nodes, layout, labels, notes, links, link capture, serial console, start/stop."""

from __future__ import annotations

from typing import Any

import requests
from fastapi import HTTPException, Response
from fastapi.responses import JSONResponse, StreamingResponse
from pydantic import BaseModel
from src.graph.environment import Environment

from app import (
    capture,
    deploy_guard,
    design,
    edit_jobs,
    esxi_ports,
    esxi_serial,
    label_layout,
    lifecycle,
    link_options,
    node_credentials,
    node_names,
    node_notes,
    template_health,
    topology_write,
)
from app.application import app
from app.gns3_state import (
    NoLiveProject,
    list_live_nodes,
    list_node_ports,
)
from app.layout import load_layout, save_position, save_positions
from app.routes.common import (
    LIVE_READ_ERRORS,
    LIVE_WRITE_ERRORS,
    require_active_host,
    require_live_topology,
)
from app.routes.models import (
    AddInterfaceRequest,
    AddLinkRequest,
    AddNodeRequest,
    DrawingsRequest,
    LabelsUpdate,
    LayoutUpdate,
    NoteUpdate,
    PositionsUpdate,
    label_changes,
)


@app.get("/topology")
def topology() -> list[dict[str, Any]]:
    """The topology file's own structure - no live GNS3/ESXi state."""
    if app.state.graph is None:
        raise HTTPException(503, app.state.startup_warning or "topology unavailable")
    edges = getattr(app.state.graph, "edges", None)
    if not isinstance(edges, (list, tuple)):
        edges = []
    return [
        {
            "name": node.name,
            "role": node.role,
            "image": node.image,
            "environment": node.env.name,
            "interfaces": {
                if_name: (intf.neighbour.name if intf.neighbour is not None else None)
                for if_name, intf in node.interfaces.items()
            },
            # every link incl. the interface on the far side, so two nodes linked more than
            # once over different interfaces can be told apart (interfaces above cannot)
            "links": design.node_links(edges, node.name),
        }
        for node in app.state.graph.nodes.values()
    ]


def esxi_power_states(esxi_connection, names: list[str]) -> dict[str, str | None]:
    """
    The power state of every named ESXi VM (None: no such VM). With a Builder that has ``get_vms`` it is ONE read of
    the host's VM list for all of them; looking each VM up with get_vm took ~108 ms per VM plus one more round trip
    for its power state, ~0.5 s for /nodes with six VMs (finding F56, measured 2026-12-02). An older Builder without
    ``get_vms`` still gets the per-VM lookup.
    """
    if not names:
        return {}
    get_vms = getattr(esxi_connection, "get_vms", None)
    if callable(get_vms):
        rows = get_vms(names)
        return {
            name: (row.power_state if row is not None else None)
            for name, row in rows.items()
        }
    states: dict[str, str | None] = {}
    for name in names:
        vm = esxi_connection.get_vm(name)
        states[name] = str(vm.runtime.powerState) if vm is not None else None
    return states


@app.get("/nodes")
def nodes() -> list[dict[str, Any]]:
    """
    Topology nodes merged with live state: GNS3 status/console port+
    type for ON_GNS3 nodes, ESXi VM power state for ON_ESXI ones - two
    independent live sources, so a missing GNS3 project (see /health's
    own warning for that) no longer blocks ESXi status from coming
    back, unlike this endpoint's very first version.

    An ON_ESXI node's status always comes from the real ESXi VM lookup,
    never from a live GNS3 entry, even when one exists (its own
    `gns3_node_id` is still taken from there, when present, since
    that's still useful e.g. for delete). Real bug found live: an
    ESXi-hosted node also gets a GNS3-side Cloud node wrapper once
    linked into the topology (see TopologyBuilder's own
    _partially_link_gns3_nodes), and that wrapper's own "status" is
    just "started" for as long as it exists - it doesn't track the
    real VM's lifecycle at all. A VM destroyed independently of its
    Cloud node (e.g. by a non-incremental deploy that resets the ESXi
    vSwitch but leaves the Cloud node behind) used to still report
    "started" here, since a live entry existing at all short-circuited
    the real ESXi lookup entirely.
    """
    if app.state.graph is None:
        raise HTTPException(503, app.state.startup_warning or "topology unavailable")
    try:
        live_by_name = {n["name"]: n for n in list_live_nodes(app)}
    except NoLiveProject:
        live_by_name = {}
    except LIVE_READ_ERRORS as exc:
        # The GNS3 VM does not answer (powered off, still booting): the page polls this and falls back to "no live state"
        raise HTTPException(503, f"The GNS3 VM could not be reached: {exc}") from exc

    esxi_names = [
        node.name
        for node in app.state.graph.nodes.values()
        if node.env == Environment.ON_ESXI
    ]
    try:
        power_states = esxi_power_states(app.state.esxi_connection, esxi_names)
    except LIVE_READ_ERRORS as exc:
        raise HTTPException(503, f"ESXi could not be reached: {exc}") from exc

    result = []
    for node in app.state.graph.nodes.values():
        entry: dict[str, Any] = {
            "name": node.name,
            "role": node.role,
            "environment": node.env.name,
        }
        live = live_by_name.get(node.name)
        if node.env == Environment.ON_ESXI:
            if live is not None:
                entry["gns3_node_id"] = live.get("node_id")
            entry["status"] = power_states.get(node.name)
            entry["console_port"] = None
            entry["console_type"] = None
        elif live is not None:
            entry.update(
                {
                    "gns3_node_id": live.get("node_id"),
                    "status": live.get("status"),
                    "console_port": live.get("console"),
                    "console_type": live.get("console_type"),
                }
            )
        result.append(entry)
    return result


@app.get("/nodes/{name}/ports")
def node_ports(name: str) -> list[dict[str, Any]]:
    """
    Real, live interface names for a node - Add Link's own picker uses this instead of free text. A GNS3 node's come from GNS3;
    an ESXi VM's from its own network adapters (app/esxi_ports.py: no VMware Tools needed). A node with no live instance 404s,
    and the frontend then offers the computed list (design nodes, a VM that was never deployed).
    """
    node = app.state.graph.nodes.get(name) if app.state.graph is not None else None
    try:
        if node is not None and node.env == Environment.ON_ESXI:
            return esxi_ports.list_esxi_node_ports(app, name)
        return list_node_ports(app, name)
    except (ValueError, NoLiveProject) as exc:
        raise HTTPException(404, str(exc)) from exc
    except LIVE_READ_ERRORS as exc:
        raise HTTPException(
            503, f"The ports of {name!r} could not be read: {exc}"
        ) from exc


@app.get("/layout")
def layout() -> dict[str, dict[str, float]]:
    """
    Every node's canvas position - saved (from a prior drag) where
    available, otherwise a computed force-directed default, so the
    frontend always gets a full layout even before anyone has dragged
    anything. See app/layout.py.
    """
    if app.state.graph is None:
        raise HTTPException(503, app.state.startup_warning or "topology unavailable")
    return load_layout(app.state.graph.nodes)


@app.post("/layout")
def update_layout(update: LayoutUpdate) -> dict[str, str]:
    if app.state.graph is None:
        raise HTTPException(503, app.state.startup_warning or "topology unavailable")
    if update.name not in app.state.graph.nodes:
        raise HTTPException(404, f"no node named {update.name!r}")
    save_position(update.name, update.x, update.y)
    return {"status": "ok"}


@app.post("/layout/batch")
def update_layout_batch(update: PositionsUpdate) -> dict[str, str]:
    """Moves several nodes at once (a group drag, or an undo of one) in a single write."""
    if app.state.graph is None:
        raise HTTPException(503, app.state.startup_warning or "topology unavailable")
    unknown = [n for n in update.positions if n not in app.state.graph.nodes]
    if unknown:
        raise HTTPException(404, f"no node named {unknown[0]!r}")
    save_positions({n: {"x": p.x, "y": p.y} for n, p in update.positions.items()})
    return {"status": "ok"}


@app.get("/labels")
def labels() -> dict[str, dict[str, float]]:
    """Offsets of the labels the user has moved (everything else sits at its default spot). See app/label_layout.py."""
    return label_layout.load()


@app.post("/labels")
def update_labels(update: LabelsUpdate) -> dict[str, dict[str, float]]:
    if app.state.graph is None:
        raise HTTPException(503, app.state.startup_warning or "topology unavailable")
    changes = label_changes(update, app.state.graph.nodes)
    try:
        return label_layout.save_changes(changes)
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from exc


@app.get("/notes")
def notes() -> dict[str, str]:
    """The notes the user keeps on nodes, by node name. See app/node_notes.py."""
    return node_notes.load()


@app.put("/notes/{name}")
def update_note(name: str, update: NoteUpdate) -> dict[str, str]:
    """Sets a node's note; blank text removes it."""
    if app.state.graph is None:
        raise HTTPException(503, app.state.startup_warning or "topology unavailable")
    if name not in app.state.graph.nodes:
        raise HTTPException(404, f"no node named {name!r}")
    return node_notes.save_note(name, update.text)


@app.get("/nodes/{name}/credentials")
def node_default_credentials(name: str) -> dict[str, Any]:
    """The default login its template lists (ESXi: users/passwords, GNS3: the usage text), see app/node_credentials.py."""
    if app.state.graph is None:
        raise HTTPException(503, app.state.startup_warning or "topology unavailable")
    node = app.state.graph.nodes.get(name)
    if node is None:
        raise HTTPException(404, f"no node named {name!r}")
    return node_credentials.for_image(node.image, str(node.env.name))


@app.get("/templates")
def templates() -> dict[str, Any]:
    """
    Valid `image` names for POST /nodes, grouped by which backend they
    deploy to (GNS3 vs ESXi - see app/topology_write.py's own docstring:
    this is what actually decides a new node's environment, not its role),
    plus `gns3_categories` - a best-effort name -> GNS3 category hint
    for the frontend's own Role filter (see list_templates's docstring).
    """
    try:
        return topology_write.list_templates()
    except (TimeoutError, RuntimeError, requests.exceptions.RequestException) as exc:
        raise HTTPException(503, template_health.describe(exc)) from exc


@app.exception_handler(deploy_guard.NeedsConfirmation)
def _deploy_needs_confirmation(_request, exc: deploy_guard.NeedsConfirmation):
    """The deploy guard's refusal: 409 with the VMs that would be imported (see app/deploy_guard.py)."""
    return JSONResponse(status_code=409, content=exc.body)


@app.get("/deploy-check")
def deploy_check(adds: str | None = None) -> dict[str, Any]:
    """
    Read-only: which ESXi VMs of the topology file this host does not have, i.e. what the next live change that deploys the
    topology (add node/interface/link, remove interface, apply of staged changes) would import besides the node it adds
    (`adds`, optional). Same answer the deploy guard bases its 409 on; nothing is changed. `checked` is false (with `reason`)
    when the host's state could not be read - the guard lets changes through then.
    """
    require_live_topology()
    result = deploy_guard.check(app, [adds] if adds else [])
    answer: dict[str, Any] = {
        "checked": result.checked,
        "needs_confirmation": result.needs_confirmation,
        "would_import": result.would_import,
        "missing": result.missing,
    }
    if result.reason:
        answer["reason"] = result.reason
    if result.needs_confirmation:
        answer["message"] = deploy_guard.confirmation_message(result.would_import)
        answer["shared_with"] = deploy_guard.shared_with_active_host()
    return answer


def _ok_with_warnings(warnings: list[str]) -> dict[str, Any]:
    """{"status": "ok"}, plus "warnings" (what the Builder corrected on its own) only when there is something to tell."""
    result: dict[str, Any] = {"status": "ok"}
    if warnings:
        result["warnings"] = warnings
    return result


@app.post("/nodes")
def add_node(request: AddNodeRequest, response: Response) -> dict[str, Any]:
    """
    Adds a node to the topology YAML and deploys it live. Slow (a real
    deploy call) and disruptive - briefly interrupts every already-
    running ESXi-bridged Cloud connection, even for this one node (see
    TopologyBackend.add_node's own docstring) - the frontend confirms
    this with the user before calling here.

    With "background": true the deploy runs as a job (app/edit_jobs.py): the answer is 202 {"job_id", "status"} at once
    (a bad or taken name is still a 400) and GET /node-jobs/{job_id} tells how it went. Without it the request waits for
    the deploy and answers as before - but a gateway or proxy may give up on a long one, so pages use the job.

    The deploy imports every VM of the topology file this host does not have: when that is more than the new node the answer
    is 409 {"needs_confirmation": true, "would_import": [...], "message"} unless "confirm_full_deploy": true (app/deploy_guard.py).
    """
    _guard_new_node(request)
    if request.background:
        try:
            position = (
                (request.x, request.y)
                if request.x is not None and request.y is not None
                else None
            )
            job = edit_jobs.start_add_node(
                app, request.name, request.role, request.image, position
            )
        except ValueError as exc:
            raise HTTPException(400, template_health.explain(str(exc))) from exc
        response.status_code = 202
        return {"job_id": job.id, "status": job.status}
    try:
        warnings = topology_write.add_node(
            app, request.name, request.role, request.image
        )
    except ValueError as exc:
        raise HTTPException(400, template_health.explain(str(exc))) from exc
    except LIVE_WRITE_ERRORS as exc:
        raise HTTPException(502, str(exc)) from exc
    return _ok_with_warnings(warnings)


def _guard_new_node(request: AddNodeRequest) -> None:
    """The deploy guard for a new node: the node itself is expected, the rest is not. A bad name is left to the add (400)."""
    existing = app.state.graph.nodes if app.state.graph is not None else ()
    try:
        node_names.validate(request.name, existing)
    except ValueError:
        return
    deploy_guard.enforce(app, [request.name], request.confirm_full_deploy)


def _guard_interface_change(name: str, confirmed: bool) -> None:
    """The deploy guard for an interface change of an ESXi VM; an unknown node or a GNS3 device is left to the change (404/400)."""
    node = app.state.graph.nodes.get(name)
    if node is None or node.env != Environment.ON_ESXI:
        return
    deploy_guard.enforce(app, (), confirmed)


@app.delete("/nodes/{name}")
def remove_node(name: str) -> dict[str, str]:
    try:
        topology_write.remove_node(app, name)
    except ValueError as exc:
        raise HTTPException(404, str(exc)) from exc
    except LIVE_WRITE_ERRORS as exc:
        raise HTTPException(502, str(exc)) from exc
    return {"status": "ok"}


@app.post("/nodes/{name}/interfaces")
def add_interface(
    name: str, request: AddInterfaceRequest, response: Response
) -> dict[str, Any]:
    """
    Gives an ESXi VM one more network adapter, named `request.name`, that no link uses (the Builder hot-adds it, also to a
    running VM - the guest has to detect it itself, no IP is assigned - and records it as `extra_interfaces` in the topology
    file). Only ESXi VMs: 400 for a GNS3 device, an invalid or taken interface name, or when the ten adapters VMware allows are
    used up; 404 for an unknown node.

    With "background": true the deploy runs as a job (kind "add_interface", see app/edit_jobs.py): 202 {"job_id", "status"} at
    once, then GET /node-jobs/{job_id}. Without it the request waits and answers {"status": "ok", "warnings"?}.

    409 {"needs_confirmation": true, ...} unless "confirm_full_deploy": true when the deploy would import VMs this host does
    not have (the deploy guard, app/deploy_guard.py).
    """
    require_live_topology()
    _guard_interface_change(name, request.confirm_full_deploy)
    try:
        if request.background:
            job = edit_jobs.start_add_interface(app, name, request.name)
            response.status_code = 202
            return {"job_id": job.id, "status": job.status}
        warnings = topology_write.add_interface(app, name, request.name)
    except topology_write.NodeNotFound as exc:
        raise HTTPException(404, str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc
    except LIVE_WRITE_ERRORS as exc:
        raise HTTPException(502, str(exc)) from exc
    return _ok_with_warnings(warnings)


@app.delete("/nodes/{name}/interfaces/{interface:path}")
def remove_interface(
    name: str,
    interface: str,
    response: Response,
    background: bool = False,
    confirm_full_deploy: bool = False,
) -> dict[str, Any]:
    """
    Removes a network adapter of an ESXi VM that no link uses (the Builder deletes the adapter and the entry of the topology
    file). 400 when the interface is unknown, still used by a link (delete the link first), the VM's only one, or the node is no ESXi VM (the name may contain a '/'); 404
    for an unknown node. `?background=true` runs it as a job (kind "remove_interface"), exactly as POST .../interfaces.
    `?confirm_full_deploy=true` goes through the deploy guard's 409 (see POST /nodes).
    """
    require_live_topology()
    _guard_interface_change(name, confirm_full_deploy)
    try:
        if background:
            job = edit_jobs.start_remove_interface(app, name, interface)
            response.status_code = 202
            return {"job_id": job.id, "status": job.status}
        warnings = topology_write.remove_interface(app, name, interface)
    except topology_write.NodeNotFound as exc:
        raise HTTPException(404, str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc
    except LIVE_WRITE_ERRORS as exc:
        raise HTTPException(502, str(exc)) from exc
    return _ok_with_warnings(warnings)


@app.get("/node-jobs/current")
def current_node_job() -> dict[str, Any]:
    """
    The live node change a page that was left or reloaded meanwhile should pick up again: the one still running, or the one
    that finished unseen (see edit_jobs.current_edit_job). {"job_id": null} when there is none.
    """
    job = edit_jobs.current_edit_job(app)
    if job is None:
        return {"job_id": None}
    return job.as_dict()


@app.get("/node-jobs/unseen")
def unseen_node_jobs() -> dict[str, Any]:
    """
    All live node changes a returning page should pick up, oldest first: the ones still running and the ones that finished
    unseen (see edit_jobs.unseen_jobs). {"jobs": []} when there is none.
    """
    return {"jobs": [job.as_dict() for job in edit_jobs.unseen_jobs(app)]}


@app.post("/node-jobs/{job_id}/acknowledge")
def acknowledge_node_job(job_id: str) -> dict[str, bool]:
    """A page has shown the end of the job: it is not offered to pages that open later."""
    job = edit_jobs.get_job(app, job_id)
    if job is None:
        raise HTTPException(404, f"no node job {job_id!r}")
    if job.status != "running":
        job.acknowledged = True
    return {"ok": True}


@app.get("/node-jobs/{job_id}")
def node_job_status(job_id: str) -> dict[str, Any]:
    """Poll target of a live change started with "background" (POST /nodes, POST/DELETE .../interfaces): status running/done/error, the kind, the elapsed time, and the reason or warnings."""
    job = edit_jobs.get_job(app, job_id)
    if job is None:
        raise HTTPException(404, f"no node job {job_id!r}")
    return job.as_dict()


@app.post("/links")
def add_link(request: AddLinkRequest) -> dict[str, Any]:
    """Same deploy/disruption caveat and deploy guard (409, "confirm_full_deploy") as POST /nodes - see there."""
    deploy_guard.enforce(app, (), request.confirm_full_deploy)
    try:
        warnings = topology_write.add_link(
            app, request.node1, request.if1, request.node2, request.if2
        )
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc
    except LIVE_WRITE_ERRORS as exc:
        raise HTTPException(502, str(exc)) from exc
    return _ok_with_warnings(warnings)


@app.delete("/links/{node1}/{node2}")
def remove_link(
    node1: str, node2: str, if1: str | None = None, if2: str | None = None
) -> dict[str, str]:
    """``if1``/``if2`` (interface on node1/node2) pick one of several links between the same two nodes."""
    try:
        topology_write.remove_link(app, node1, node2, if1, if2)
    except ValueError as exc:
        raise HTTPException(404, str(exc)) from exc
    except LIVE_WRITE_ERRORS as exc:
        raise HTTPException(502, str(exc)) from exc
    return {"status": "ok"}


@app.get("/links")
def live_links() -> list[dict[str, Any]]:
    """Every live GNS3 link, for the canvas's link-actions popup to know which ones support capture. See app/capture.py."""
    try:
        return capture.list_live_links(app)
    except NoLiveProject:
        return []
    except LIVE_READ_ERRORS as exc:
        raise HTTPException(503, f"The GNS3 VM could not be reached: {exc}") from exc


class LinkOptions(BaseModel):
    delay_ms: int = 0
    jitter_ms: int = 0
    loss_percent: int = 0
    corrupt_percent: int = 0
    suspended: bool = False


@app.put("/links/{node1}/{node2}/options")
def set_link_options(
    node1: str,
    node2: str,
    options: LinkOptions,
    if1: str | None = None,
    if2: str | None = None,
) -> dict[str, Any]:
    """Latency/jitter, packet loss, corruption and suspend on a live link - see app/link_options.py."""
    try:
        link_options.filters_from_options(
            options.delay_ms,
            options.jitter_ms,
            options.loss_percent,
            options.corrupt_percent,
        )
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc
    try:
        return link_options.set_options(
            app, node1, node2, if1=if1, if2=if2, **options.model_dump()
        )
    except (NoLiveProject, ValueError) as exc:
        raise HTTPException(404, str(exc)) from exc
    except LIVE_WRITE_ERRORS as exc:
        raise HTTPException(502, str(exc)) from exc


@app.post("/links/{node1}/{node2}/capture/start")
def start_link_capture(
    node1: str, node2: str, if1: str | None = None, if2: str | None = None
) -> dict[str, Any]:
    try:
        return capture.start_capture(app, node1, node2, if1, if2) or {"status": "ok"}
    except (NoLiveProject, ValueError) as exc:
        raise HTTPException(404, str(exc)) from exc
    except LIVE_WRITE_ERRORS as exc:
        raise HTTPException(502, str(exc)) from exc


@app.post("/links/{node1}/{node2}/capture/stop")
def stop_link_capture(
    node1: str, node2: str, if1: str | None = None, if2: str | None = None
) -> dict[str, str]:
    try:
        capture.stop_capture(app, node1, node2, if1, if2)
    except (NoLiveProject, ValueError) as exc:
        raise HTTPException(404, str(exc)) from exc
    except LIVE_WRITE_ERRORS as exc:
        raise HTTPException(502, str(exc)) from exc
    return {"status": "ok"}


@app.get("/links/{node1}/{node2}/capture/stream")
def stream_link_capture(
    node1: str, node2: str, if1: str | None = None, if2: str | None = None
) -> StreamingResponse:
    """
    Proxies GNS3's own live pcap stream for this link straight through -
    the same mechanism GNS3's desktop client pipes into a local
    `wireshark -k -i -` process (see app/capture.py's own docstring for
    why there's no separate "finished file" to download instead).
    """
    try:
        upstream = capture.capture_stream(app, node1, node2, if1, if2)
    except (NoLiveProject, ValueError) as exc:
        raise HTTPException(404, str(exc)) from exc
    except LIVE_WRITE_ERRORS as exc:
        raise HTTPException(502, str(exc)) from exc
    return StreamingResponse(
        upstream.iter_content(chunk_size=4096),
        media_type="application/vnd.tcpdump.pcap",
        headers={
            "Content-Disposition": f'attachment; filename="{capture._capture_file_name(node1, node2, if1, if2)}"'
        },
    )


@app.get("/nodes/{name}/serial")
def serial_console_status(name: str) -> dict[str, Any]:
    """Whether an ESXi VM has a network serial port (and which), for the config push via serial."""
    require_active_host("serial console status")
    try:
        return esxi_serial.status(app, name)
    except esxi_serial.SerialSetupError as exc:
        raise HTTPException(404, str(exc)) from exc


@app.post("/nodes/{name}/serial/enable")
def enable_serial_console(name: str) -> dict[str, Any]:
    """
    Adds a network serial port to an ESXi VM - powering it off and on again if it runs -
    and, for a Linux guest with VMware Tools, a login prompt on it. See app/esxi_serial.py.
    """
    require_active_host("enabling the serial console")
    try:
        return esxi_serial.enable(app, name)
    except esxi_serial.SerialSetupError as exc:
        raise HTTPException(409, str(exc)) from exc
    except LIVE_WRITE_ERRORS as exc:
        raise HTTPException(502, str(exc)) from exc


@app.post("/nodes/{name}/start")
def start_node(name: str) -> dict[str, str]:
    try:
        lifecycle.start_node(app, name)
    except ValueError as exc:
        raise HTTPException(404, str(exc)) from exc
    except LIVE_WRITE_ERRORS as exc:
        raise HTTPException(502, str(exc)) from exc
    return {"status": "ok"}


@app.post("/nodes/{name}/stop")
def stop_node(name: str) -> dict[str, str]:
    try:
        lifecycle.stop_node(app, name)
    except ValueError as exc:
        raise HTTPException(404, str(exc)) from exc
    except LIVE_WRITE_ERRORS as exc:
        raise HTTPException(502, str(exc)) from exc
    return {"status": "ok"}


@app.post("/nodes/{name}/reload")
def reload_node(name: str) -> dict[str, str]:
    try:
        lifecycle.reload_node(app, name)
    except ValueError as exc:
        raise HTTPException(404, str(exc)) from exc
    except LIVE_WRITE_ERRORS as exc:
        raise HTTPException(502, str(exc)) from exc
    return {"status": "ok"}


@app.get("/drawings")
def get_drawings() -> list[dict[str, Any]]:
    """
    Canvas annotations (rectangles/ellipses/lines/text) - purely
    client-side data this app just stores and hands back, so a page
    reload doesn't lose them. Not validated/interpreted server-side,
    and not synced with GNS3's own real drawings.
    """
    return getattr(app.state, "last_drawings", [])


@app.post("/drawings")
def set_drawings(request: DrawingsRequest) -> dict[str, str]:
    app.state.last_drawings = request.drawings
    return {"status": "ok"}
