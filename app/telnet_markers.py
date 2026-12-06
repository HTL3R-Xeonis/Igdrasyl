"""
Error texts of GNS3 console devices, per image family (setting `config_push.telnet_error_markers`).

A console device answers a command with plain text and no exit code, so the config push can only recognise a failure by
a text the device is known to print. The tables below hold such texts, chosen narrowly: each is a message a device
prints ONLY for a command it did not accept, so that a missed failure is possible but a false one is not (a router
interface description that says "invalid" must not fail the push). Matching is a case-insensitive substring search of the
command's output. More texts for any console device come from `config_push.telnet_extra_error_markers` in the host profile.

Cisco IOS keeps its four long-standing markers (config_push._IOS_ERROR_MARKERS), which are always on; the switch adds
the ones below. The VPCS texts are the ones VPCS prints (`Bad command: "foo". Use ? for help.`, and a ping whose ARP request
got no answer: `host (10.0.0.9) not reachable`); they are written down from the VPCS source, not measured against a
console here - check them with a wrong command on a VPCS node before relying on them.
"""

from __future__ import annotations

# family -> texts (lower case). The family comes from the image name (family_of).
MARKERS: dict[str, tuple[str, ...]] = {
    # on top of the always-on "% invalid", "% incomplete", "% unrecognized", "% ambiguous"
    "cisco_ios": ("% unknown command",),
    "vpcs": ("bad command:", ") not reachable"),
}


def family_of(image: str) -> str | None:
    """The marker family of an image name, None for an image without a table."""
    name = image.lower()
    if "cisco ios" in name:
        return "cisco_ios"
    if "vpcs" in name:
        return "vpcs"
    return None


def looks_like_error(
    image: str, output: str, extra: tuple[str, ...] = ()
) -> str | None:
    """The marker the output contains (family table first, then the extras), None when it holds none."""
    lowered = output.lower()
    family = family_of(image)
    for marker in (*(MARKERS[family] if family else ()), *extra):
        if marker.lower() in lowered:
            return marker
    return None
