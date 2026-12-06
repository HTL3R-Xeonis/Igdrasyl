"""
A second, much smaller, admin-readable log: named security/admin events
only (who logged in, who created/deleted/changed a user, who activated or
restarted a backend, ...). app/request_logging.py's existing DEBUG-level
request log already records every request/response and stays exactly as
it is - that's for debugging; this one exists so "who did what" doesn't
need scrolling through that verbose stream to find it.

Scope is deliberately bounded to events that live on the gateway (or, in
today's not-yet-cut-over Phase 1/2 deployment, the single process) - see
the call sites in app/routes/auth.py, app/routes/admin.py,
app/routes/host_settings.py and app/routes_gateway.py. Backend-side
actions (config push, node/link add/remove, project deploy) are out of
scope for this first pass - auditing those would need a way for a backend
to ship events to wherever this log lives, a separate piece of design
work, not an extension of this.

Reuses app/log_store.py's LineLimitedFile for the same bounded-size-on-
disk rotation the main log already has, rather than inventing a second
one. One JSON object per line: {"ts": <unix time>, "event": ...,
"username": ..., "detail": ...}.
"""

from __future__ import annotations

import csv
import io
import json
import os
import time
from datetime import UTC, datetime
from pathlib import Path
from threading import Lock
from typing import Any

from loguru import logger

from app import log_store

_lock = Lock()
_sink: log_store.LineLimitedFile | None = None
_sink_path: Path | None = None


def _path() -> Path:
    return Path(os.getenv("TOPOLOGYOPERATOR_AUDIT_LOG_FILE", "audit.log"))


def _sink_for(path: Path) -> log_store.LineLimitedFile:
    global _sink, _sink_path
    with _lock:
        if _sink is None or _sink_path != path:
            if _sink is not None:
                _sink.stop()
            _sink = log_store.LineLimitedFile(path)
            _sink_path = path
        return _sink


def record(event: str, username: str, detail: str = "") -> None:
    """
    Appends one audit event. Never raises - a disk-full/permission problem
    writing the audit log must not be allowed to break the actual action
    it's recording; the failure itself goes to the regular log instead.
    """
    line = json.dumps(
        {"ts": time.time(), "event": event, "username": username, "detail": detail}
    )
    try:
        _sink_for(_path()).write(line + "\n")
    except OSError as exc:
        logger.warning(f"Failed to write audit log event {event!r}: {exc}")


def _parse(lines: list[str]) -> list[dict[str, Any]]:
    events = []
    for line in lines:
        try:
            event = json.loads(line)
        except (json.JSONDecodeError, TypeError):
            continue
        if isinstance(event, dict):
            events.append(event)
    return events


def _matches(
    entry: dict[str, Any],
    event: str | None,
    username: str | None,
    search: str | None,
) -> bool:
    if event and entry.get("event") != event:
        return False
    if username and str(entry.get("username", "")).lower() != username.lower():
        return False
    if search:
        needle = search.lower()
        haystack = " ".join(
            str(entry.get(key, "")) for key in ("event", "username", "detail")
        )
        if needle not in haystack.lower():
            return False
    return True


def recent(
    limit: int = 200,
    *,
    event: str | None = None,
    username: str | None = None,
    search: str | None = None,
) -> list[dict[str, Any]]:
    """
    The most recent audit events, newest first. A malformed/partial line is skipped, not fatal.

    Optional filters (all must match): `event` is the exact event name, `username` the exact
    user name (case-insensitive), `search` a case-insensitive text that must appear in the
    event name, user name or detail. The filters apply to the whole retained log, then the
    newest `limit` matches are returned; without a filter it is the newest `limit` lines, as before.
    """
    filtering = bool(event or username or search)
    events = _parse(log_store.read_lines(_path(), None if filtering else limit))
    if filtering:
        events = [e for e in events if _matches(e, event, username, search)][-limit:]
    events.reverse()
    return events


def event_names() -> list[str]:
    """Every distinct event name in the retained log, sorted (what the admin panel's filter offers)."""
    events = _parse(log_store.read_lines(_path()))
    return sorted({str(e["event"]) for e in events if e.get("event")})


def last_logins() -> dict[str, float]:
    """Account name (lower case) -> time of its newest successful sign-in in the retained audit log."""
    latest: dict[str, float] = {}
    for entry in _parse(log_store.read_lines(_path())):
        if entry.get("event") != "login_success":
            continue
        try:
            stamp = float(entry["ts"])
        except (KeyError, TypeError, ValueError):
            continue
        name = str(entry.get("username", "")).lower()
        if name and stamp > latest.get(name, 0.0):
            latest[name] = stamp
    return latest


def with_last_login(accounts: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """
    The account list with `last_login` (UTC, ISO 8601, to the second) added to every entry - null when the retained
    audit log holds no sign-in of that account (it is bounded, so an old one may be gone; nothing is stored for this).
    """
    latest = last_logins()
    result = []
    for account in accounts:
        stamp = latest.get(str(account.get("username", "")).lower())
        when = None
        if stamp is not None:
            try:
                when = datetime.fromtimestamp(stamp, UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
            except (OverflowError, OSError, ValueError):
                when = None
        result.append({**account, "last_login": when})
    return result


def _csv_cell(value: Any) -> str:
    """A cell a spreadsheet shows as text: a leading = + - @ (or tab/CR) would otherwise be run as a formula."""
    text = "" if value is None else str(value)
    if text[:1] in ("=", "+", "-", "@", "\t", "\r"):
        return "'" + text
    return text


csv_cell = _csv_cell  # for the other CSV exports (app/push_audit.py)


def to_csv(events: list[dict[str, Any]]) -> str:
    """The events (in the given order) as CSV: UTC time, event, username, detail."""
    out = io.StringIO()
    writer = csv.writer(out, lineterminator="\r\n")
    writer.writerow(["Time (UTC)", "Event", "Username", "Detail"])
    for entry in events:
        try:
            stamp = datetime.fromtimestamp(float(entry.get("ts", 0)), UTC)
            when = stamp.strftime("%Y-%m-%d %H:%M:%S")
        except (TypeError, ValueError, OverflowError, OSError):
            when = ""
        writer.writerow(
            [
                when,
                _csv_cell(entry.get("event")),
                _csv_cell(entry.get("username")),
                _csv_cell(entry.get("detail")),
            ]
        )
    return out.getvalue()
