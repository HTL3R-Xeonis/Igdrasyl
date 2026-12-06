"""
Shared TCP<->WebSocket byte-pumping for app/console.py's GNS3 Telnet
console proxy: a plain-text TCP stream bridged to a browser xterm.js
terminal over a WebSocket. Originally shared with a second consumer, a
now-removed ESXi VM serial-console feature that was the same shape of
thing underneath - kept as its own module rather than folded back into
console.py, since a second consumer could reasonably need it again.
"""

from __future__ import annotations

import asyncio
import json
from dataclasses import dataclass

from fastapi import WebSocket
from loguru import logger

_READ_CHUNK_SIZE = 4096

# Swallowed silently when a pump task ends with one of these - they're the
# expected shape of "the other side hung up", not a real failure worth
# logging.
_EXPECTED_PUMP_EXCEPTIONS = (ConnectionResetError, ConnectionAbortedError)


# ---- terminal size ----
# The browser tells the server how big its terminal is with ONE JSON text frame: {"type": "resize", "cols": 120, "rows": 30}
# (typing always travels as binary frames, so a text frame of this exact shape cannot be typing). The frame is never
# written to the device. A device that asked for the window size over Telnet (option NAWS, RFC 1073) gets it; for any
# other device and for a serial line nothing is sent - there is no safe way to tell those their size (a command typed
# into the line would land in a login prompt, a password prompt or a half-typed command).
MAX_COLS = 500
MAX_ROWS = 200

_IAC, _DONT, _DO, _WONT, _WILL, _SB, _SE = 255, 254, 253, 252, 251, 250, 240
_NAWS = 31


def parse_resize(text: str) -> tuple[int, int] | None:
    """(cols, rows) of a resize frame, None for anything else (that text is typing)."""
    if not text.startswith("{"):
        return None
    try:
        message = json.loads(text)
    except ValueError:
        return None
    if not isinstance(message, dict) or message.get("type") != "resize":
        return None
    cols, rows = message.get("cols"), message.get("rows")
    for value, limit in ((cols, MAX_COLS), (rows, MAX_ROWS)):
        if (
            isinstance(value, bool)
            or not isinstance(value, int)
            or not 1 <= value <= limit
        ):
            return None
    return cols, rows


def naws_frame(cols: int, rows: int) -> bytes:
    """IAC SB NAWS <cols> <rows> IAC SE; a size byte of 255 is doubled, as every data byte 255 in Telnet."""
    body = bytearray()
    for byte in (cols >> 8, cols & 0xFF, rows >> 8, rows & 0xFF):
        body.append(byte)
        if byte == _IAC:
            body.append(_IAC)
    return bytes([_IAC, _SB, _NAWS]) + bytes(body) + bytes([_IAC, _SE])


@dataclass
class TerminalSize:
    """The size the browser reported, and whether the device asked for it (NAWS negotiated)."""

    cols: int | None = None
    rows: int | None = None
    naws: bool = False
    # the last two bytes of the previous chunk: an IAC sequence can be split between two reads
    _tail: bytes = b""

    def frame(self) -> bytes:
        return naws_frame(self.cols, self.rows) if self.naws and self.cols else b""

    def negotiate(self, data: bytes) -> bytes:
        """
        Looks in what the device sent for `IAC DO NAWS` (it asks for the size) and `IAC DONT NAWS` (it does not any
        more). Returns the bytes to send back: `IAC WILL NAWS` and the size, once, per request. The data itself
        is forwarded to the browser unchanged either way.
        """
        window = self._tail + data
        self._tail = window[-2:]
        ask = bytes([_IAC, _DO, _NAWS])
        stop = bytes([_IAC, _DONT, _NAWS])
        asked, stopped = window.rfind(ask), window.rfind(stop)
        if asked > stopped and not self.naws:
            self.naws = True
            return bytes([_IAC, _WILL, _NAWS]) + self.frame()
        if stopped > asked and self.naws:
            self.naws = False
            return bytes([_IAC, _WONT, _NAWS])
        return b""


async def _pump_tcp_to_ws(
    reader: asyncio.StreamReader,
    websocket: WebSocket,
    writer: asyncio.StreamWriter | None = None,
    size: TerminalSize | None = None,
) -> None:
    while True:
        data = await reader.read(_READ_CHUNK_SIZE)
        if not data:
            return
        if size is not None and writer is not None:
            answer = size.negotiate(data)
            if answer:
                writer.write(answer)
                await writer.drain()
        await websocket.send_bytes(data)


async def _pump_ws_to_tcp(
    websocket: WebSocket,
    writer: asyncio.StreamWriter,
    size: TerminalSize | None = None,
) -> None:
    while True:
        message = await websocket.receive()
        if message["type"] == "websocket.disconnect":
            return
        # A text frame (a client that does not send binary) is typing like any other - receive_bytes() would raise a
        # KeyError on it and silently end the whole console. Except a resize frame (see above): that is never typed.
        data = message.get("bytes")
        if data is None:
            text = message.get("text") or ""
            resize = parse_resize(text)
            if resize is not None:
                if size is not None:
                    size.cols, size.rows = resize
                    frame = size.frame()
                    if frame:
                        writer.write(frame)
                        await writer.drain()
                continue
            data = text.encode("utf-8")
        writer.write(data)
        await writer.drain()


async def bridge(
    websocket: WebSocket,
    reader: asyncio.StreamReader,
    writer: asyncio.StreamWriter,
    *,
    label: str,
    naws: bool = False,
) -> None:
    """`naws`: answer a Telnet device that asks for the window size (setting `console.telnet_naws`, default off)."""
    size = TerminalSize()
    tcp_to_ws = asyncio.create_task(
        _pump_tcp_to_ws(reader, websocket, writer, size if naws else None)
    )
    ws_to_tcp = asyncio.create_task(_pump_ws_to_tcp(websocket, writer, size))
    close_reason = ""
    try:
        done, pending = await asyncio.wait(
            {tcp_to_ws, ws_to_tcp}, return_when=asyncio.FIRST_COMPLETED
        )
        if tcp_to_ws in done:
            # the device (or the serial line) hung up - say so, instead of a close the tab can only call "closed"
            close_reason = "the device closed the console connection"
        for task in pending:
            task.cancel()
        await asyncio.gather(*pending, return_exceptions=True)
        for task in done:
            exc = task.exception()
            if exc is not None and not isinstance(exc, _EXPECTED_PUMP_EXCEPTIONS):
                logger.debug(f"{label} proxy ended with: {exc!r}")
    finally:
        writer.close()
        try:
            await writer.wait_closed()
        except OSError:
            pass
        try:
            await websocket.close(code=1000, reason=close_reason)
        except RuntimeError:
            pass  # already closed
