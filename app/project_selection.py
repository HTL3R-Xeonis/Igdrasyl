"""Managed-project selections stored separately from host profiles.

The browser only exchanges project IDs and display names. Filesystem paths stay
inside this module and are resolved when a host is activated.
"""

import json
import os
import tempfile
from pathlib import Path
from threading import Lock

from loguru import logger
from src.settings import Settings

from app import project_library, settings_profiles

_LOCK = Lock()


def _store():
    return Path(
        os.getenv("TOPOLOGYOPERATOR_PROJECT_SELECTIONS", "project_selections.json")
    )


def _read():
    path = _store()
    return json.loads(path.read_text()) if path.exists() else {}


def _selection_for_name(filename):
    saved = _read()
    selection = saved.get(filename) or {}
    return {
        "project_id": selection.get("project_id"),
        "project_name": selection.get("project_name"),
    }


def get_selection(filename):
    settings_profiles.profile_path(filename)
    return _selection_for_name(filename)


def save_selection(filename, project_name, project_id=None):
    settings_profiles.profile_path(filename)
    if project_id:
        project = project_library.get(project_id)
        project_name = project_name.strip() or project["name"]
    else:
        project_name = None
    selection = {
        "project_id": project_id,
        "project_name": project_name,
    }
    with _LOCK:
        saved = _read()
        saved[filename] = selection
        store = _store()
        store.parent.mkdir(parents=True, exist_ok=True)
        fd, temporary = tempfile.mkstemp(dir=store.parent, prefix=".project-selection-")
        try:
            with os.fdopen(fd, "w") as stream:
                json.dump(saved, stream, indent=2)
            os.replace(temporary, store)
        finally:
            if os.path.exists(temporary):
                os.unlink(temporary)
    return selection


def remember_opened(filename, project_id):
    """
    Makes the project that was just opened on this host the host's selection, so entering the host again opens the
    project that was open last (until now only "Save selection" in the project dialog wrote it). The name of the GNS3
    project stays as it was when the same project is already selected.
    :raises FileNotFoundError: no such profile or project.
    """
    project = project_library.get(project_id)
    current = _selection_for_name(filename)
    keep = current["project_id"] == project_id and current["project_name"]
    return save_selection(
        filename, current["project_name"] if keep else project["name"], project_id
    )


def forget(filename):
    """Drops the selection of a deleted profile."""
    with _LOCK:
        saved = _read()
        if filename not in saved:
            return
        del saved[filename]
        store = _store()
        fd, temporary = tempfile.mkstemp(dir=store.parent, prefix=".project-selection-")
        try:
            with os.fdopen(fd, "w") as stream:
                json.dump(saved, stream, indent=2)
            os.replace(temporary, store)
        finally:
            if os.path.exists(temporary):
                os.unlink(temporary)


def initialise(settings_path):
    filename = Path(settings_path).name if settings_path else None
    selection = _selection_for_name(filename) if filename else {}
    project_id = selection.get("project_id")
    Settings.TOPOLOGY_FILE = (
        str(project_library.topology_path(project_id)) if project_id else None
    )
    Settings.GNS3.PROJECT_NAME = selection.get("project_name")


def hosts_using(project_id):
    """Host profile filenames that have this library project selected."""
    return sorted(
        filename
        for filename, selection in _read().items()
        if isinstance(selection, dict) and selection.get("project_id") == project_id
    )


def shared_with(filename, project_id):
    """
    The other host profiles that have the same library project selected as `filename` does (or is about to select): the
    project's topology file is one file for all of them, so a change deployed through one host is a change for the others
    too (a live add-node on one host once imported the VMs that only another host had). Empty without a project.
    """
    if not project_id:
        return []
    return [host for host in hosts_using(project_id) if host != filename]


def shared_with_host(filename):
    """
    shared_with() for the project `filename` has selected, for pages that only display it: a missing profile, no selection or
    an unreadable selection file give an empty list (logged) instead of an error.
    """
    if not filename:
        return []
    try:
        return shared_with(filename, _selection_for_name(filename)["project_id"])
    except (OSError, ValueError) as exc:
        logger.warning(
            f"Could not look up which hosts share the project of {filename}: {exc}"
        )
        return []
