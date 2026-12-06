"""
Embedded VM screens via WebMKS (vSphere's own built-in console-ticket
API), proxied through this app's own backend rather than connected to
directly from the browser: a WebMKS ticket is short-lived/effectively
single-use, and the ESXi host's TLS cert is self-signed (a browser
would refuse it outright, or an operator would have to manually trust
it per-host) - both sidestepped by acquiring the ticket and opening the
real upstream WebSocket server-side, right when a browser connects,
then just bridging bytes (see app/ws_bridge.py). Same "proxy through
our own backend" shape as app/console.py, just with a WebSocket-to-
WebSocket bridge instead of TCP-to-WebSocket, since WebMKS's own
transport already is a WebSocket carrying raw RFB (VNC) protocol bytes.

Historically a dead end on this project's real infrastructure (after a
full investigation): WebMKS and classic VNC both hit the
exact same "accepted then instantly closed, zero bytes" failure,
traced to what looked like a genuine build-level bug in vmx's own mks
subsystem - concluded as infrastructure work beyond this project's own
scope, and parked in favor of a network-backed serial console instead
(since removed - this Screen feature alone now covers ESXi VM access).
Re-verified fresh, independently, before building any of this - and
found now genuinely working end-to-end: a full RFB handshake
completes, with a real framebuffer and desktop name back from the
actual VM. Whatever was broken on the host appears to have been
resolved since the last investigation (unconfirmed why - possibly a
host patch, a reboot, or a hostd/rhttpproxy restart that happened for
unrelated reasons).

This needs no VM reconfiguration and no power cycle - WebMKS works for
any already-running VM regardless of guest OS, so there's no separate
"prepare" endpoint here (contrast the removed serial console's own
prepare step, which could take up to ~60s and power-cycled the VM the
first time). The only precondition is that the VM is actually powered
on, checked before ever acquiring a ticket.
"""

from __future__ import annotations

import asyncio
import ssl
from typing import NamedTuple

import websockets
from fastapi import APIRouter, WebSocket
from loguru import logger

from app.ws_bridge import MAX_MESSAGE_BYTES, bridge_ws, clip_reason

router = APIRouter()

# Same self-signed-cert handling ESXiConnection.connect() already uses -
# not a shortcut specific to this module, this host's cert is genuinely
# self-signed.
_UNVERIFIED_SSL_CONTEXT = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
_UNVERIFIED_SSL_CONTEXT.check_hostname = False
_UNVERIFIED_SSL_CONTEXT.verify_mode = ssl.CERT_NONE

_UPSTREAM_CONNECT_TIMEOUT_SECONDS = 10


class _Refusal(NamedTuple):
    code: int
    reason: str


def _acquire_ticket(esxi_connection, node_name: str):
    """
    Looks the VM up, checks it is powered on and acquires a WebMKS ticket for it - the blocking vSphere part of
    vm_screen_proxy, run in a worker thread. Returns the ticket, or a _Refusal saying how to close the browser's socket.
    """
    from pyVmomi import vim

    try:
        vm = esxi_connection.get_vm(node_name)
        power_state = None if vm is None else vm.runtime.powerState
    except Exception as exc:
        # vCenter not answering / the session expired: a close with a reason, not a dropped socket the viewer can only call "cut"
        logger.warning(f"Looking up {node_name!r} on ESXi failed: {exc!r}")
        return _Refusal(1011, f"couldn't read the VM from ESXi: {exc}")
    if vm is None:
        return _Refusal(1008, f"VM {node_name!r} not found on ESXi")
    if power_state == vim.VirtualMachine.PowerState.suspended:
        # Not woken up from here: opening a screen only looks at a VM and must not change its state. Saying what to do
        # instead of "status: suspended".
        return _Refusal(
            1008,
            f"VM {node_name!r} is suspended - resume it (power it on), then open the screen",
        )
    if power_state != vim.VirtualMachine.PowerState.poweredOn:
        return _Refusal(
            1008,
            f"VM {node_name!r} must be powered on for a screen (status: {power_state})",
        )
    try:
        return vm.AcquireTicket(ticketType="webmks")
    except Exception as exc:
        logger.warning(f"WebMKS ticket acquisition failed for {node_name!r}: {exc!r}")
        return _Refusal(1011, f"couldn't acquire a WebMKS ticket: {exc}")


@router.websocket("/ws/vm-screen/{node_name}")
async def vm_screen_proxy(websocket: WebSocket, node_name: str) -> None:
    """
    Accepts the browser's WebSocket (with the "binary" subprotocol
    noVNC's RFB.js requests), acquires a fresh WebMKS ticket for
    node_name, opens the real upstream WebMKS WebSocket, then bridges
    raw RFB bytes between the two until either side closes. Refuses
    - with a clear close reason surfaced to the frontend - if the node
    isn't a running ESXi VM, or if a ticket/upstream connection can't
    be obtained.
    """
    await websocket.accept(subprotocol="binary")
    app = websocket.app

    from src.graph.environment import Environment

    node = app.state.graph.nodes.get(node_name)
    if node is None or node.env != Environment.ON_ESXI:
        await websocket.close(
            code=1008, reason=clip_reason(f"no ESXi VM node named {node_name!r}")
        )
        return

    # vSphere calls block (a round trip to the host each) - in a worker thread, so a reconnecting screen never stalls
    # the other open consoles and screens, which all share this event loop.
    outcome = await asyncio.to_thread(
        _acquire_ticket, app.state.esxi_connection, node_name
    )
    if isinstance(outcome, _Refusal):
        await websocket.close(code=outcome.code, reason=clip_reason(outcome.reason))
        return
    ticket = outcome

    from src.settings import Settings

    # ticket.host can come back empty when talking directly to a
    # standalone ESXi host - falls back to our own configured ESXi IP in
    # that case. When going through vCenter (this project's real host
    # is vCenter-managed), ticket.host is the correct, real ESXi host to
    # open the console on, which must NOT be overridden.
    ticket_host = ticket.host or Settings.ESXI.IP
    ws_url = f"wss://{ticket_host}:{ticket.port}/ticket/{ticket.ticket}"

    try:
        upstream = await websockets.connect(
            ws_url,
            subprotocols=["binary"],
            ssl=_UNVERIFIED_SSL_CONTEXT,
            open_timeout=_UPSTREAM_CONNECT_TIMEOUT_SECONDS,
            max_size=MAX_MESSAGE_BYTES,
            # No keepalive pings: ESXi's WebMKS endpoint closes the connection (code 1000) on the first WebSocket ping
            # (measured live 2026-12-02: with the library's default 20 s interval every screen dropped after exactly
            # 20.1 s, reconnected and redrew - the "refreshing" screen; with a 5 s interval after 5.0 s; without pings
            # it stays). A dead upstream still ends the bridge through TCP itself.
            ping_interval=None,
        )
    except Exception as exc:
        logger.warning(f"couldn't reach WebMKS console for {node_name!r}: {exc!r}")
        await websocket.close(
            code=1011, reason=clip_reason(f"couldn't reach WebMKS console: {exc}")
        )
        return

    await bridge_ws(websocket, upstream, label=f"VM screen proxy for {node_name!r}")
