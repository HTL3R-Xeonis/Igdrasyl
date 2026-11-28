"""
Per-host ESXi/GNS3 passwords entered in the host settings form.

TopologyBuilder's settings loader refuses a password in a settings file
on purpose (see its Settings.initialise_settings), so these never go into
the profile YAML. They live next to it instead, in
<profiles dir>/.secrets/<profile filename>.json, written with mode 0600
and replaced atomically. The browser can only ever *set* them: reads
report whether one is stored (status), never its value, and nothing here
logs a value. A stored password takes precedence over the ESXI_PASSWORD /
GNS3_PASSWORD environment variables for that host (see apply).
"""

from __future__ import annotations

import json
import os
import tempfile
from datetime import datetime
from pathlib import Path

from loguru import logger
from src.settings import Settings

from app import settings_profiles

SECRET_KEYS = ("esxi_password", "gns3_password")
_MAX_LENGTH = 256


def _secrets_dir() -> Path:
    path = settings_profiles._profiles_dir() / ".secrets"
    path.mkdir(mode=0o700, exist_ok=True)
    return path


def _secret_path(filename: str) -> Path:
    settings_profiles._validate_name(filename)
    return _secrets_dir() / f"{filename}.json"


# filename -> what was wrong with that host's secrets file, until someone has been told (take_problem). Never holds a value.
_problems: dict[str, str] = {}


def take_problem(filename: str) -> str | None:
    """What went wrong reading this host's secrets file (and where the file went), once - None if nothing."""
    return _problems.pop(filename, None)


def _report_unusable(path: Path, filename: str, what: str, *, move_aside: bool) -> None:
    """
    A secrets file that exists but cannot be used is not "no passwords": say so (log + take_problem for the startup/host
    settings warning) and, when it is damaged rather than just unreadable, move it aside instead of leaving it where the
    next save would overwrite it. Only the kind of failure is reported, never file content.
    """
    kept = "left in place"
    if move_aside:
        aside = path.with_name(
            f"{path.name}.corrupt-{datetime.now().astimezone().strftime('%Y%m%d-%H%M%S')}"
        )
        try:
            path.rename(aside)
            kept = f"kept as {aside.name}"
        except OSError as exc:
            kept = f"could not be moved aside ({type(exc).__name__}) and will be overwritten by the next save"
    problem = (
        f"The stored passwords of host profile {filename!r} are unusable ({what}); file {kept}. "
        f"The passwords of this host count as not set - enter them again in the host settings."
    )
    _problems[filename] = problem
    logger.error(problem)


def _read(filename: str) -> dict[str, str]:
    path = _secret_path(filename)
    try:
        text = path.read_text()
    except FileNotFoundError:
        return {}
    except OSError as exc:
        _report_unusable(
            path, filename, f"unreadable: {type(exc).__name__}", move_aside=False
        )
        return {}
    try:
        data = json.loads(text)
    except ValueError:
        _report_unusable(path, filename, "not valid JSON", move_aside=True)
        return {}
    if not isinstance(data, dict) or any(
        key in data and not isinstance(data[key], str) for key in SECRET_KEYS
    ):
        _report_unusable(
            path, filename, "not the expected key/value layout", move_aside=True
        )
        return {}
    return {k: v for k, v in data.items() if k in SECRET_KEYS}


def stored_value(filename: str, key: str) -> str | None:
    """One stored secret of this host, for the few server-side callers that must hand it on (never for a browser)."""
    return _read(filename).get(key) or None


def validate(secrets: dict[str, str]) -> dict[str, str]:
    """
    Drops blank entries (blank means "keep what is stored").
    :raises ValueError: unknown key, or a value that isn't one line of at most 256 characters.
    """
    result = {}
    for key, value in secrets.items():
        if key not in SECRET_KEYS or not isinstance(value, str):
            raise ValueError(f"Unsupported credential field: {key}")
        if not value:
            continue
        if len(value) > _MAX_LENGTH or "\n" in value or "\r" in value:
            raise ValueError(
                f"{key} must be a single line of at most {_MAX_LENGTH} characters"
            )
        result[key] = value
    return result


def status(filename: str) -> dict[str, bool]:
    """Which passwords are stored for this host - never their values."""
    stored = _read(filename)
    return {key: key in stored for key in SECRET_KEYS}


def save(filename: str, secrets: dict[str, str]) -> None:
    """Merges the non-blank values into the host's stored passwords."""
    updates = validate(secrets)
    if not updates:
        return
    merged = {**_read(filename), **updates}
    path = _secret_path(filename)
    fd, temporary = tempfile.mkstemp(dir=path.parent, prefix=".secret-")
    try:
        with os.fdopen(fd, "w") as stream:
            json.dump(merged, stream)
        os.chmod(temporary, 0o600)
        os.replace(temporary, path)
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)


def delete(filename: str) -> None:
    _secret_path(filename).unlink(missing_ok=True)


def apply(filename: str) -> list[str]:
    """
    Puts the host's stored passwords into the process-wide Settings (call
    after Settings.initialise_settings).
    :return: which ones were applied, by key - for logging, never the values
    """
    stored = _read(filename)
    if "esxi_password" in stored:
        Settings.ESXI.PASSWORD = stored["esxi_password"]
    if "gns3_password" in stored:
        Settings.GNS3.PASSWORD = stored["gns3_password"]
    return sorted(stored)


def drop_environment_passwords(filename: str, stored: list[str]) -> list[str]:
    """
    A host's passwords come from its stored secrets only. TopologyBuilder's Settings also reads ESXI_PASSWORD/
    GNS3_PASSWORD from the environment, which would silently hand one host's password to another profile - so whatever
    the environment put there is cleared when this host has no stored one.
    :return: the human-readable problems to log (never containing a value)
    """
    problems = []
    if "esxi_password" not in stored:
        Settings.ESXI.PASSWORD = None
        problems.append(
            f"Host profile {filename!r} has no stored ESXi password - set one in the host settings; the ESXI_PASSWORD "
            f"environment variable is no longer used, so connections to this host will fail until then."
        )
    if "gns3_password" not in stored:
        Settings.GNS3.PASSWORD = None
        problems.append(
            f"Host profile {filename!r} has no stored GNS3 password - set one in the host settings; the GNS3_PASSWORD "
            f"environment variable is no longer used."
        )
    return problems
