"""
What a new node may be called. The name becomes an ESXi VM name (and its folder on the datastore), a GNS3 node name, the
device's host name, a key in the topology YAML, a part of URLs and of shell commands - so a name like "../etc", "a b",
"x/y" or one with a line break breaks something on the way, often only at deploy time. Names that already exist in a
project are not checked (an imported topology keeps working); only names typed in now.
"""

from __future__ import annotations

import re
from collections.abc import Iterable

MAX_LENGTH = 63  # a host name label
_PATTERN = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]*")


def validate(name: str, existing: Iterable[str] = ()) -> None:
    """
    :raises ValueError: empty, too long, with characters other than letters, digits, '-' and '_' (it must start with a
        letter or digit), or - ignoring case, since ESXi treats R1 and r1 as one VM - already taken.
    """
    if not name.strip():
        raise ValueError("name must not be empty")
    if len(name) > MAX_LENGTH:
        raise ValueError(f"name must not be longer than {MAX_LENGTH} characters")
    if not _PATTERN.fullmatch(name):
        raise ValueError(
            "name may only contain letters, digits, '-' and '_' and must start with a letter or digit"
        )
    taken = {other.lower() for other in existing}
    if name.lower() in taken:
        raise ValueError(
            f"a node named '{name}' already exists (names are not case-sensitive)"
        )


# An interface name typed in for an ESXi VM (Add interface). It is free text, exactly the rule of the Builder's
# TopologyFileValidation.check_interface_name (mirrored here so the request is refused before any deploy, and so the page can
# mirror it too): a non-empty string without leading or trailing whitespace, printable characters only, at most 32 characters.
# Two names collide when they map to the same port group "<node>_<interface>", where the Builder writes "/" as "-": "gi0/1" and
# "gi0-1" are one (case is ignored as well, to be safe). Names of existing links are never checked, only names typed in now.
MAX_INTERFACE_LENGTH = 32


def interface_key(name: str) -> str:
    """What two interface names must differ in: case does not count and '/' is '-' (the same port group)."""
    return name.replace("/", "-").casefold()


def validate_interface(name: str, existing: Iterable[str] = ()) -> None:
    """
    :raises ValueError: empty, with leading or trailing whitespace, not printable, longer than MAX_INTERFACE_LENGTH, or already
        one of `existing` (compared by interface_key).
    """
    if not name:
        raise ValueError("interface name must not be empty")
    if name != name.strip():
        raise ValueError("interface name must not start or end with whitespace")
    if not name.isprintable():
        raise ValueError("interface name must only contain printable characters")
    if len(name) > MAX_INTERFACE_LENGTH:
        raise ValueError(
            f"interface name must not be longer than {MAX_INTERFACE_LENGTH} characters"
        )
    if interface_key(name) in {interface_key(other) for other in existing}:
        raise ValueError(
            f"an interface named '{name}' already exists (names that differ only in case, or in '/' versus '-', are the same)"
        )
