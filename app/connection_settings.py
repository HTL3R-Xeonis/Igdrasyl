"""Editable, non-secret profile fields and bounded reachability checks."""

import os
import re
import socket
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from urllib.parse import urlsplit

import requests
import yaml
from loguru import logger
from src.settings import Settings

from app import settings_profiles

# The sections of a profile this form edits (config_push, console and snapshots are Igdrasyl's own).
_SECTIONS = ("esxi", "gns3", "api", "config_push", "console", "snapshots")

# Capture library defaults before lifespan loads a host's settings.
FIELDS = {
    "esxi.ip": Settings.ESXI.IP,
    "esxi.port": Settings.ESXI.PORT,
    "esxi.username": Settings.ESXI.USERNAME,
    "esxi.gns3_vm_name": Settings.ESXI.GNS3_VM_NAME,
    "gns3.port": Settings.GNS3.PORT,
    "gns3.username": Settings.GNS3.USERNAME,
    "api.esxi_template_server_url": Settings.API.ESXI_TEMPLATE_SERVER_URL,
    "api.gns3_template_server_url": Settings.API.GNS3_TEMPLATE_SERVER_URL,
    "api.topology_generator_url": Settings.API.TOPOLOGY_GENERATOR_URL,
}

# Every override accepted by TopologyBuilder's YAML loader.
FIELDS.update(
    {
        "generate_max_retries": Settings.GENERATE_MAX_RETRIES,
        "esxi.gns3_vm_template_id": None,
        "incremental_deploy": Settings.INCREMENTAL_DEPLOY,
        # Igdrasyl's own setting, not TopologyBuilder's (app/config_push.py reads it from the profile)
        "config_push.batch_guest_ops": False,
        "config_push.batch_guest_ops_windows": False,
        "config_push.telnet_error_markers": False,
        "config_push.telnet_extra_error_markers": set(),
        "console.telnet_naws": False,
        "snapshots.auto_expire": False,
        "snapshots.default_keep_days": 30,
        **{
            f"esxi.{name}": getattr(Settings.ESXI, name.upper())
            for name in (
                "virtual_switch",
                "trunk_port_group",
                "ignore_port_groups",
                "datastore",
                "delete_unused_vms",
                "gns3_vm_mgmt_network",
                "gns3_vm_mac_range",
            )
        },
        "gns3.parent_interface": Settings.GNS3.PARENT_INTERFACE,
        "api.ova_base_url": Settings.API.OVA_BASE_URL,
    }
)
GROUPS = [
    (
        "General",
        [
            "generate_max_retries",
            "incremental_deploy",
            "config_push.batch_guest_ops",
            "config_push.batch_guest_ops_windows",
            "config_push.telnet_error_markers",
            "config_push.telnet_extra_error_markers",
            "console.telnet_naws",
            "snapshots.auto_expire",
            "snapshots.default_keep_days",
        ],
    ),
    (
        "ESXi host",
        [
            "esxi.ip",
            "esxi.port",
            "esxi.username",
            "esxi.datastore",
            "esxi.delete_unused_vms",
        ],
    ),
    (
        "Networking",
        [
            "esxi.virtual_switch",
            "esxi.trunk_port_group",
            "esxi.ignore_port_groups",
            "gns3.parent_interface",
        ],
    ),
    (
        "GNS3",
        [
            "esxi.gns3_vm_name",
            "esxi.gns3_vm_template_id",
            "gns3.username",
            "gns3.port",
            "esxi.gns3_vm_mgmt_network",
            "esxi.gns3_vm_mac_range",
        ],
    ),
    ("API services", [key for key in FIELDS if key.startswith("api.")]),
]
HELP = {
    "generate_max_retries": "Retries after the first unsuccessful generation attempt.",
    "incremental_deploy": "Keep enabled to reuse existing devices. Disabling resets networking and redeploys the topology.",
    "config_push.batch_guest_ops": "Config push to Linux VMs on ESXi: run consecutive commands in one guest call instead of one call each (about 5 s saved per command). Off by default.",
    "config_push.batch_guest_ops_windows": "The same for Windows VMs on ESXi, as one PowerShell script per guest call (about 1.5 s saved per command). Off by default.",
    "config_push.telnet_error_markers": "Config push to Telnet devices (GNS3 nodes): also count the error texts of known device families (Cisco IOS, VPCS) as a failed command. Off by default.",
    "config_push.telnet_extra_error_markers": "One per line, not case-sensitive. A command whose output contains one of these lines counts as failed; needs the switch above.",
    "console.telnet_naws": "GNS3 consoles in the browser: tell a device that asks for the window size (Telnet NAWS) how big the terminal is, and again when the panel is resized. Off by default.",
    "snapshots.auto_expire": 'VM snapshots: remove the snapshots Igdrasyl made with "keep for N days" once those days have passed (checked every 15 minutes). Snapshots made elsewhere are never touched. Off by default.',
    "snapshots.default_keep_days": 'VM snapshots: the number of days the "Keep for" field of the snapshot dialogs starts with (1-365; 0 = no default, snapshots are kept until deleted). The days only mark a snapshot; it is removed automatically only with the switch above. Default 30.',
    "esxi.delete_unused_vms": "During a full deployment, delete tool-created VMs absent from the new topology.",
    "esxi.gns3_vm_template_id": "OVA resource used to create or recover the GNS3 VM. Templates come from the configured template API.",
    "esxi.ignore_port_groups": "One per line. Include the GNS3 management port group to protect it during full deployments.",
    "esxi.datastore": "Leave blank to select the datastore with most free space.",
    "esxi.gns3_vm_mgmt_network": "Management port group for the GNS3 VM's first network adapter.",
    "esxi.gns3_vm_mac_range": "Optional inclusive range: start and end MAC addresses, one per line.",
    "gns3.parent_interface": "Leave blank to detect the trunk interface by MAC address.",
    "esxi.virtual_switch": "The vSwitch containing the GNS3 trunk port group.",
    "esxi.trunk_port_group": "The port group connected to the GNS3 VM's trunk adapter.",
}


_DEFAULTS_FILE_ENV_VAR = "TOPOLOGYOPERATOR_HOST_DEFAULTS"
_DEFAULT_DEFAULTS_FILE = "host_defaults.yml"


def _defaults_path():
    return Path(os.getenv(_DEFAULTS_FILE_ENV_VAR, _DEFAULT_DEFAULTS_FILE))


def effective_defaults():
    """
    The value every field starts with in the "Design a host configuration"
    form: TopologyBuilder's own default, overridden by whatever the
    dedicated defaults file sets (host_defaults.yml next to the app, or the
    path in TOPOLOGYOPERATOR_HOST_DEFAULTS - same nested layout as a host
    settings file, see host_defaults.example.yml). Read on every call, so an
    edit applies to the next form that is opened, no restart. A missing
    file means no overrides; an unreadable or invalid one is logged and
    ignored as a whole rather than half-applied. Passwords are never read
    from it. Existing profiles are unaffected: a field they don't set
    still shows TopologyBuilder's real default, since that is what runs.
    """
    defaults = {key: field_string(value) for key, value in FIELDS.items()}
    path = _defaults_path()
    if not path.is_file():
        return defaults
    try:
        data = yaml.safe_load(path.read_text()) or {}
        if not isinstance(data, dict) or any(
            not isinstance(data.get(section, {}), dict) for section in _SECTIONS
        ):
            raise ValueError(
                "the file and its esxi, gns3, api, config_push, console and snapshots sections must be mappings"
            )
        overrides = {}
        for key in FIELDS:
            section, _, name = key.rpartition(".")
            source = data.get(section, {}) if section else data
            if name in source:
                overrides[key] = field_string(source[name])
        unknown = sorted(_unknown_keys(data))
        validate_fields({**defaults, **overrides})
    except (yaml.YAMLError, OSError, ValueError) as exc:
        logger.warning(f"Ignoring host defaults file {path.name}: {exc}")
        return defaults
    if unknown:
        logger.warning(
            f"Host defaults file {path.name}: ignoring unknown keys {unknown}"
        )
    return {**defaults, **overrides}


def _unknown_keys(data):
    for name, value in data.items():
        if isinstance(value, dict):
            for inner in value:
                if f"{name}.{inner}" not in FIELDS:
                    yield f"{name}.{inner}"
        elif name not in FIELDS:
            yield name


def field_string(value):
    if value is None:
        return ""
    if isinstance(value, bool):
        return str(value).lower()
    if isinstance(value, (list, tuple, set)):
        return "\n".join(sorted(value) if isinstance(value, set) else value)
    return str(value)


_LIST_KEYS = (
    "esxi.ignore_port_groups",
    "esxi.gns3_vm_mac_range",
    "config_push.telnet_extra_error_markers",
)
# a list field that may be empty
_OPTIONAL_LISTS = ("esxi.ignore_port_groups", "config_push.telnet_extra_error_markers")
MAX_EXTRA_MARKERS = 50
MAX_MARKER_CHARS = 200


def schema():
    defaults = effective_defaults()
    return [
        {
            "title": title,
            "fields": [
                {
                    "key": key,
                    "default": defaults[key],
                    "optional": FIELDS[key] is None or isinstance(FIELDS[key], set),
                    "type": "boolean"
                    if isinstance(FIELDS[key], bool)
                    else "number"
                    if isinstance(FIELDS[key], int)
                    else "list"
                    if key in _LIST_KEYS
                    else "ova-template"
                    if key == "esxi.gns3_vm_template_id"
                    else "url"
                    if key.startswith("api.")
                    else "text",
                    "help": HELP.get(key, ""),
                }
                for key in keys
            ],
        }
        for title, keys in GROUPS
    ]


def build_document(values):
    defaults = effective_defaults()
    defaults.update(values)
    fields = validate_fields(defaults)
    data = {}
    for key, value in fields.items():
        section, _, name = key.rpartition(".")
        target = data.setdefault(section, {}) if section else data
        target[name] = value
    return data


def render_config(values):
    return yaml.safe_dump(build_document(values), sort_keys=False)


def create_profile(filename, values):
    settings_profiles._validate_name(filename)
    if filename == settings_profiles._active_settings_name():
        raise FileExistsError("A profile with that name already exists")
    content = render_config(values)
    path = settings_profiles._profiles_dir() / filename
    with path.open("x") as stream:
        stream.write(content)
    return {"status": "created", "filename": filename}


def read_document(filename):
    try:
        data = (
            yaml.safe_load(settings_profiles.profile_path(filename).read_text()) or {}
        )
    except yaml.YAMLError as exc:
        raise ValueError("Profile contains invalid YAML") from exc
    if not isinstance(data, dict) or any(
        not isinstance(data.get(section, {}), dict) for section in _SECTIONS
    ):
        raise ValueError(
            "Profile and its esxi, gns3, api, config_push, console and snapshots sections must be mappings"
        )
    return data


def read_fields(filename):
    data = read_document(filename)
    result = {}
    for key, default in FIELDS.items():
        section, _, name = key.rpartition(".")
        value = (
            data.get(section, {}).get(name, default)
            if section
            else data.get(name, default)
        )
        result[key] = field_string(value)
    return result


def validate_fields(values):
    result = {}
    for key, value in values.items():
        if key not in FIELDS or not isinstance(value, str):
            raise ValueError(f"Unsupported settings field: {key}")
        value = value.strip()
        if not value and FIELDS[key] is not None and key not in _OPTIONAL_LISTS:
            raise ValueError(f"{key} is required")
        if isinstance(FIELDS[key], bool):
            if value.lower() not in ("true", "false"):
                raise ValueError(f"{key} must be true or false")
            value = value.lower() == "true"
        elif key == "config_push.telnet_extra_error_markers":
            # one per line only: an error text may well contain a comma
            value = [line.strip() for line in value.splitlines() if line.strip()]
            if len(value) > MAX_EXTRA_MARKERS:
                raise ValueError(f"At most {MAX_EXTRA_MARKERS} extra error markers")
            if any(len(marker) > MAX_MARKER_CHARS for marker in value):
                raise ValueError(
                    f"An error marker can have at most {MAX_MARKER_CHARS} characters"
                )
        elif key in ("esxi.ignore_port_groups", "esxi.gns3_vm_mac_range"):
            value = [
                part.strip()
                for part in value.replace(",", "\n").splitlines()
                if part.strip()
            ]
            if key.endswith("mac_range"):
                if value:
                    if len(value) != 2 or any(
                        not re.fullmatch(r"(?:[0-9a-fA-F]{2}:){5}[0-9a-fA-F]{2}", mac)
                        for mac in value
                    ):
                        raise ValueError(
                            "MAC range needs two colon-separated MAC addresses"
                        )
                    if int(value[0].replace(":", ""), 16) > int(
                        value[1].replace(":", ""), 16
                    ):
                        raise ValueError("MAC range start must not exceed its end")
                else:
                    value = None
        elif key == "generate_max_retries":
            try:
                value = int(value)
            except ValueError:
                raise ValueError("Generation retries must be a whole number") from None
            if value < 0:
                raise ValueError("Generation retries cannot be negative")
        elif key == "snapshots.default_keep_days":
            try:
                value = int(value)
            except ValueError:
                raise ValueError(
                    "Snapshot default keep days must be a whole number"
                ) from None
            if not 0 <= value <= 365:
                raise ValueError("Snapshot default keep days must be from 0 to 365")
        elif key == "esxi.gns3_vm_template_id":
            if value and not re.fullmatch(r"[A-Za-z0-9._-]{1,128}", value):
                raise ValueError("GNS3 VM template selection is invalid")
            value = value or None
        elif not value and FIELDS[key] is None:
            value = None
        elif key.endswith(".port"):
            try:
                value = int(value)
            except ValueError:
                raise ValueError(f"{key} must be a port number") from None
            if not 1 <= value <= 65535:
                raise ValueError(f"{key} must be between 1 and 65535")
        elif key.startswith("api."):
            parsed = urlsplit(value)
            if (
                parsed.scheme not in ("http", "https")
                or not parsed.hostname
                or parsed.username
                or parsed.password
                or parsed.query
                or parsed.fragment
            ):
                raise ValueError(
                    f"{key} must be an HTTP(S) URL without credentials, query or fragment"
                )
            _ = parsed.port  # Validate an explicitly supplied port.
            value = value.rstrip("/")
        elif key == "esxi.ip" and any(c in value for c in "/@?# \t\n"):
            raise ValueError("ESXi host must be an IP address or hostname")
        result[key] = value
    return result


def update_fields(filename, values):
    data = read_document(filename)
    for key, value in validate_fields(values).items():
        section, _, name = key.rpartition(".")
        target = data.setdefault(section, {}) if section else data
        target[name] = value
    path = settings_profiles.profile_path(filename)
    # Replace atomically, retaining the existing file's permissions.
    import os
    import tempfile

    fd, temporary = tempfile.mkstemp(dir=path.parent, prefix=".settings-")
    try:
        with os.fdopen(fd, "w") as stream:
            stream.write(yaml.safe_dump(data, sort_keys=False))
        os.chmod(temporary, path.stat().st_mode & 0o777)
        os.replace(temporary, path)
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)


def _probe(item):
    label, address, port = item
    started = time.monotonic()
    result = {
        "service": label,
        "address": address,
        "check": "TCP" if port is not None else "HTTP GET",
    }
    try:
        if port is not None:
            with socket.create_connection((address, port), timeout=3):
                pass
            result.update(
                status="reachable",
                detail=f"TCP port {port} accepts connections; credentials not checked.",
            )
        else:
            # Stream headers only, and do not follow a redirect to another host.
            with requests.get(
                address, timeout=(3, 3), stream=True, allow_redirects=False
            ) as response:
                code = response.status_code
            result.update(
                status="reachable" if 200 <= code < 300 else "warning",
                detail=f"HTTP {code}. "
                + (
                    {
                        401: "Authentication is required.",
                        403: "Access was refused.",
                        404: "Server responded, but the base path has no route; this does not prove the API is down.",
                    }.get(
                        code,
                        "Server error; inspect service logs."
                        if code >= 500
                        else "Server responded.",
                    )
                )
                + " API operations and credentials not checked.",
            )
    except socket.gaierror:
        result.update(
            status="error",
            detail="Hostname could not be resolved. Check its spelling and the server's DNS configuration.",
        )
    except ConnectionRefusedError:
        result.update(
            status="error",
            detail="Connection refused. Check that the service is running and listening on the configured port.",
        )
    except (requests.Timeout, TimeoutError):
        result.update(
            status="error",
            detail="Timed out. Check the address, firewall rules and whether the service is running.",
        )
    except requests.exceptions.SSLError:
        result.update(
            status="error",
            detail="TLS certificate verification failed. Check the certificate hostname and server trust chain.",
        )
    except (OSError, requests.RequestException) as exc:
        result.update(
            status="error",
            detail=f"Connection failed ({type(exc).__name__}); check address, port and network access.",
        )
    result["duration_ms"] = round((time.monotonic() - started) * 1000)
    return result


def test_connections(filename, values, gns3_ip=None):
    fields = read_fields(filename) if filename else effective_defaults()
    fields.update(values)
    fields = validate_fields(fields)
    targets = [("ESXi", fields["esxi.ip"], fields["esxi.port"])]
    targets.extend(
        (label, fields[key], None)
        for label, key in (
            ("ESXi templates", "api.esxi_template_server_url"),
            ("GNS3 templates", "api.gns3_template_server_url"),
            ("Topology generator", "api.topology_generator_url"),
            ("OVA file server", "api.ova_base_url"),
        )
    )
    if (
        gns3_ip
        and fields["esxi.ip"] == Settings.ESXI.IP
        and fields["esxi.gns3_vm_name"] == Settings.ESXI.GNS3_VM_NAME
    ):
        targets.append(("GNS3", gns3_ip, fields["gns3.port"]))
    with ThreadPoolExecutor(max_workers=6) as pool:
        results = list(pool.map(_probe, targets))
    if len(targets) == 5:
        results.append(
            {
                "service": "GNS3",
                "address": "",
                "status": "skipped",
                "detail": "VM address unavailable for this host. Activate it to discover the GNS3 address.",
            }
        )
    return results
