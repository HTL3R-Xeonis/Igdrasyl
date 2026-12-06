"""
Switches of the VM snapshots, from the `snapshots` section of the active host profile (read once at start, like the
`config_push` section in app/config_push.py). Each one is off unless the profile says `true`; a missing key, a missing
profile or any other value keeps it off.

  auto_expire   a background sweep removes the snapshots THIS app made with "keep for N days" once their time has passed
                (app/snapshot_expiry.py). Snapshots without the app's marker in their description are never touched.

and one number:

  default_keep_days   what the "Keep for" field of the snapshot dialogs is filled with (default 30). 1-365 days; 0 means no
                      default: the field starts empty and a snapshot is kept until somebody deletes it. A value that is not
                      a whole number in that range is reported and the default 30 is used.
"""

from __future__ import annotations

from pathlib import Path

import yaml
from loguru import logger

DEFAULT_KEEP_DAYS = 30
MAX_KEEP_DAYS = (
    365  # the same limit as vm_snapshots.MAX_KEEP_DAYS (a test keeps them equal)
)

_auto_expire = False
_default_keep_days: int | None = DEFAULT_KEEP_DAYS


def _profile_section(settings_path: str | None) -> dict:
    if not settings_path:
        return {}
    try:
        data = yaml.safe_load(Path(settings_path).read_text(encoding="utf-8")) or {}
    except (OSError, yaml.YAMLError) as exc:
        # the normal settings loading reports an unreadable profile; the switch just stays off
        logger.warning(f"snapshots settings: profile not readable: {exc}")
        return {}
    section = data.get("snapshots") if isinstance(data, dict) else None
    return section if isinstance(section, dict) else {}


def _switch(section: dict, key: str) -> bool:
    if key not in section:
        return False
    value = section[key]
    if not isinstance(value, bool):
        logger.error(
            f"snapshots.{key} must be true or false, not {value!r}: it stays off"
        )
        return False
    if value:
        logger.info(f"snapshots: {key} is on")
    return value


def _keep_days(section: dict) -> int | None:
    """The profile's default_keep_days: 30 when missing or invalid, None for 0 (no default), else 1-365."""
    if "default_keep_days" not in section:
        return DEFAULT_KEEP_DAYS
    value = section["default_keep_days"]
    if (
        isinstance(value, bool)
        or not isinstance(value, int)
        or not 0 <= value <= MAX_KEEP_DAYS
    ):
        logger.error(
            f"snapshots.default_keep_days must be a whole number from 0 to {MAX_KEEP_DAYS}, not {value!r}: "
            f"{DEFAULT_KEEP_DAYS} is used"
        )
        return DEFAULT_KEEP_DAYS
    return value or None


def initialise(settings_path: str | None) -> None:
    """Reads the `snapshots` section of the host profile; no profile, no key or an invalid value means the defaults."""
    global _auto_expire, _default_keep_days
    section = _profile_section(settings_path)
    _auto_expire = _switch(section, "auto_expire")
    _default_keep_days = _keep_days(section)


def auto_expire_enabled() -> bool:
    return _auto_expire


def default_keep_days() -> int | None:
    """Days the snapshot dialogs offer in "Keep for"; None = no default (empty field, keep until deleted)."""
    return _default_keep_days
