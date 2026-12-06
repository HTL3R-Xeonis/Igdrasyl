"""
Shared WebSocket<->WebSocket byte-pumping - app/vm_screen.py's own
counterpart to app/tcp_bridge.py's TCP<->WebSocket bridge. Used to
proxy a browser's WebSocket connection through to a real upstream
WebSocket server (ESXi's own WebMKS ticket endpoint) that the browser
can't safely connect to directly - it needs a fresh, short-lived
ticket acquired server-side right before connecting, and the host's
self-signed TLS cert a browser would otherwise refuse outright.
"""

from __future__ import annotations

import asyncio

import websockets
from fastapi import WebSocket, WebSocketDisconnect
from loguru import logger
from websockets.exceptions import ConnectionClosed

# Largest single message an upstream may send through a bridge. The `websockets` default (1 MiB) is far too small for a VM
# screen: one framebuffer update of a 1024x768 desktop in Raw encoding is 3 MiB, a full-HD one 8 MiB. Over the limit the
# client library closes the connection (1009), the viewer reconnects and redraws the whole screen - which looked like the
# screen "refreshing" instead of updating live. 64 MiB covers a raw 4K frame (33 MiB) with room to spare.
MAX_MESSAGE_BYTES = 64 * 2**20

# Close codes that mean "the other side hung up normally" - anything else is logged as a warning (see bridge_ws).
_NORMAL_CLOSE_CODES = (None, 1000, 1001, 1005)

# A WebSocket close frame carries at most 123 bytes of reason (RFC 6455); a longer one makes the browser drop the whole close
# (it then sees code 1006 and no reason at all).
_MAX_CLOSE_REASON_BYTES = 123


def clip_reason(reason: str | None) -> str:
    """The text cut so it fits a close frame (on a character boundary, so no half-written UTF-8 sequence)."""
    return (
        (reason or "")
        .encode("utf-8")[:_MAX_CLOSE_REASON_BYTES]
        .decode("utf-8", "ignore")
    )


def _forwardable_close(code: int | None, reason: str | None) -> tuple[int, str]:
    """
    The close the browser gets when the upstream hung up: the upstream's own code and reason when a close frame can carry
    them (a VM screen refused with 1008 "must be powered on" has to arrive as that - the viewer stops retrying on it and
    shows the reason - not as a plain 1000), 1011 when the upstream just vanished (1006/1015 cannot be sent on).
    """
    if code is None or code == 1005:
        return 1000, ""
    if code in (1006, 1015):
        return 1011, "the connection to the upstream was lost"
    if not (1000 <= code <= 1014 and code != 1004 or 3000 <= code <= 4999):
        return 1011, "the upstream closed the connection with an unusable code"
    return code, clip_reason(reason)


# Swallowed silently when a pump task ends with one of these - they're the
# expected shape of "the other side hung up", not a real failure worth
# logging. Mirrors app/tcp_bridge.py's own _EXPECTED_PUMP_EXCEPTIONS.
_EXPECTED_PUMP_EXCEPTIONS = (
    ConnectionClosed,
    WebSocketDisconnect,
)


async def _pump_upstream_to_browser(
    upstream: websockets.ClientConnection, websocket: WebSocket, preserve_text: bool
) -> None:
    async for data in upstream:
        if isinstance(data, str) and preserve_text:
            await websocket.send_text(data)
        else:
            await websocket.send_bytes(data.encode() if isinstance(data, str) else data)


async def _pump_browser_to_upstream(
    websocket: WebSocket, upstream: websockets.ClientConnection, preserve_text: bool
) -> None:
    while True:
        if not preserve_text:
            await upstream.send(await websocket.receive_bytes())
            continue
        message = await websocket.receive()
        if message["type"] == "websocket.disconnect":
            return
        data = message.get("bytes")
        await upstream.send(message["text"] if data is None else data)


async def bridge_ws(
    websocket: WebSocket,
    upstream: websockets.ClientConnection,
    *,
    label: str,
    preserve_text: bool = False,
) -> None:
    up_to_browser = asyncio.create_task(
        _pump_upstream_to_browser(upstream, websocket, preserve_text)
    )
    browser_to_up = asyncio.create_task(
        _pump_browser_to_upstream(websocket, upstream, preserve_text)
    )
    try:
        done, pending = await asyncio.wait(
            {up_to_browser, browser_to_up}, return_when=asyncio.FIRST_COMPLETED
        )
        for task in pending:
            task.cancel()
        await asyncio.gather(*pending, return_exceptions=True)
        for task in done:
            exc = task.exception()
            if exc is not None and not isinstance(exc, _EXPECTED_PUMP_EXCEPTIONS):
                logger.debug(f"{label} proxy ended with: {exc!r}")
        if upstream.close_code not in _NORMAL_CLOSE_CODES:
            logger.warning(
                f"{label}: upstream connection closed with code {upstream.close_code} "
                f"({upstream.close_reason or 'no reason given'})"
            )
    finally:
        await upstream.close()
        code, reason = _forwardable_close(upstream.close_code, upstream.close_reason)
        try:
            await websocket.close(code=code, reason=reason)
        except RuntimeError:
            pass  # already closed
