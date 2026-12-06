"""
Switches of the VM snapshots, from the `snapshots` section of the active host profile (read once at start, like the
`config_push` section in app/config_push.py). Each one is off unless the profile says `true`; a missing key, a missing
profile or any other value keeps it off.

  auto_expire   a background sweep removes the snapshots THIS app made with "keep for N days" once their time has passed
                (app/snapshot_expiry.py). Snapshots without the app's marker in their description are never touched.
"""

from __future__ import annotations

from pathlib import Path

import yaml
from loguru import logger

_auto_expire = False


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


def initialise(settings_path: str | None) -> None:
    """Reads the `snapshots` switches from the host profile; no profile, no key or an invalid value means off."""
    global _auto_expire
    _auto_expire = _switch(_profile_section(settings_path), "auto_expire")


def auto_expire_enabled() -> bool:
    return _auto_expire
