"""
GNS3 console embedding: a WebSocket that bridges a browser-side xterm.js
terminal to the raw Telnet TCP connection GNS3 exposes for a node's
console (same pattern ttyd/Wetty use - the interactive human-console path
stays a raw pipe, a human reads prompts themselves, per the project's own
design doc). Automated command push is a separate, later piece (Netmiko),
not this proxy.
"""

from __future__ import annotations

import asyncio

from fastapi import APIRouter, WebSocket
from loguru import logger

from app import console_settings
from app.gns3_state import NoLiveProject, list_live_nodes
from app.tcp_bridge import bridge
from app.ws_bridge import clip_reason

router = APIRouter()

_CONNECT_TIMEOUT_SECONDS = 10


@router.websocket("/ws/console/{node_name}")
async def console_proxy(websocket: WebSocket, node_name: str) -> None:
    await websocket.accept()
    app = websocket.app

    try:
        # GNS3 is asked over HTTP - in a worker thread, so opening a console never stalls the other consoles and screens
        # that share this event loop (a slow or unreachable GNS3 VM used to).
        live_nodes = await asyncio.to_thread(list_live_nodes, app)
        live_by_name = {n["name"]: n for n in live_nodes}
    except NoLiveProject as exc:
        # 1013 = "Try Again Later" - the closest standard WS close code to
        # "no live project resolved right now", distinct from a client-side
        # mistake (1008) below.
        await websocket.close(code=1013, reason=clip_reason(str(exc)))
        return
    except Exception as exc:  # GNS3 unreachable / not answering: say so instead of dropping the socket without a word
        logger.warning(
            f"console of {node_name!r}: couldn't ask GNS3 for the nodes: {exc!r}"
        )
        await websocket.close(
            code=1011, reason=clip_reason(f"couldn't ask GNS3 for the node list: {exc}")
        )
        return

    node = live_by_name.get(node_name)
    if node is None:
        await websocket.close(
            code=1008, reason=clip_reason(f"no such node: {node_name}")
        )
        return

    console_type = node.get("console_type")
    if console_type != "telnet":
        await websocket.close(
            code=1003, reason=clip_reason(f"unsupported console type: {console_type!r}")
        )
        return

    console_port = node.get("console")
    if console_port is None:
        await websocket.close(code=1011, reason="node has no console port assigned")
        return

    try:
        # without a limit an unreachable GNS3 VM leaves the tab "connecting" until the operating system gives up (minutes)
        reader, writer = await asyncio.wait_for(
            asyncio.open_connection(app.state.gns3_vm_ip, console_port),
            timeout=_CONNECT_TIMEOUT_SECONDS,
        )
    except (OSError, TimeoutError) as exc:
        reason = (
            f"the console did not answer within {_CONNECT_TIMEOUT_SECONDS} s"
            if isinstance(exc, TimeoutError)
            else f"couldn't reach console: {exc}"
        )
        await websocket.close(code=1011, reason=clip_reason(reason))
        return

    await bridge(
        websocket,
        reader,
        writer,
        label=f"console proxy for {node_name!r}",
        naws=console_settings.telnet_naws_enabled(),
    )
