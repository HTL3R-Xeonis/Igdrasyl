"""
Switches of the browser consoles, from the `console` section of the active host profile (read once at start, like the
`config_push` section in app/config_push.py). Each one is off unless the profile says `true`; a missing key, a
missing profile or any other value keeps it off.

  telnet_naws   a GNS3 console that asks for the window size (Telnet option NAWS, RFC 1073) gets the size of the
                browser terminal, and a new one whenever the panel is resized (app/tcp_bridge.py)
"""

from __future__ import annotations

from pathlib import Path

import yaml
from loguru import logger

_telnet_naws = False


def initialise(settings_path: str | None) -> None:
    global _telnet_naws
    _telnet_naws = False
    if not settings_path:
        return
    try:
        data = yaml.safe_load(Path(settings_path).read_text(encoding="utf-8")) or {}
    except (OSError, yaml.YAMLError) as exc:
        logger.warning(f"console settings: profile not readable: {exc}")
        return
    section = data.get("console") if isinstance(data, dict) else None
    if not isinstance(section, dict) or "telnet_naws" not in section:
        return
    value = section["telnet_naws"]
    if not isinstance(value, bool):
        logger.error(
            f"console.telnet_naws must be true or false, not {value!r}: it stays off"
        )
        return
    _telnet_naws = value
    if value:
        logger.info("console: telnet_naws is on")


def telnet_naws_enabled() -> bool:
    return _telnet_naws
