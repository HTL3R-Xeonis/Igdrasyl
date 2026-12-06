"""
A library project can be selected for several host profiles: they then share ONE topology file. The selection API and the
page's own project info say so (`shared_with`), so nobody finds out by a deploy importing another host's VMs.
"""

from __future__ import annotations

import pytest

from app import project_library, project_selection


@pytest.fixture
def hosts(tmp_path, monkeypatch):
    monkeypatch.setenv("TOPOLOGYOPERATOR_SETTINGS_PROFILES_DIR", str(tmp_path))
    monkeypatch.setenv(
        "TOPOLOGYOPERATOR_PROJECT_SELECTIONS", str(tmp_path / "selections.json")
    )
    monkeypatch.setenv("TOPOLOGYOPERATOR_PROJECTS_DIR", str(tmp_path / "projects"))
    monkeypatch.delenv("TOPOLOGYOPERATOR_SETTINGS", raising=False)
    for index, name in enumerate(("a.yml", "b.yml", "c.yml", "d.yml"), start=1):
        (tmp_path / name).write_text(f"esxi: {{ip: 192.0.2.{index}}}\n")
    return project_library.create("Shared lab"), project_library.create("Own lab")


def select(client, host, project, name=""):
    return client.put(
        f"/settings-profiles/{host}/project",
        json={"project_id": project["id"] if project else None, "project_name": name},
    )


def test_a_project_nobody_else_uses_is_not_shared(hosts, client):
    shared, _ = hosts
    body = select(client, "a.yml", shared).json()
    assert body["project_id"] == shared["id"]
    assert body["shared_with"] == []


def test_a_second_host_is_told_about_the_first(hosts, client):
    shared, _ = hosts
    select(client, "a.yml", shared)
    assert select(client, "b.yml", shared).json()["shared_with"] == ["a.yml"]


def test_several_hosts_are_listed_and_the_current_one_never(hosts, client):
    shared, _ = hosts
    for host in ("a.yml", "b.yml", "c.yml"):
        select(client, host, shared)
    assert select(client, "d.yml", shared).json()["shared_with"] == [
        "a.yml",
        "b.yml",
        "c.yml",
    ]
    assert select(client, "b.yml", shared).json()["shared_with"] == [
        "a.yml",
        "c.yml",
        "d.yml",
    ]


def test_a_host_with_another_project_or_none_is_not_counted(hosts, client):
    shared, own = hosts
    select(client, "a.yml", own)
    select(client, "b.yml", None)
    assert select(client, "c.yml", shared).json()["shared_with"] == []


def test_selecting_no_project_has_nobody_to_share_with(hosts, client):
    shared, _ = hosts
    select(client, "a.yml", shared)
    body = select(client, "b.yml", None).json()
    assert body["project_id"] is None and body["shared_with"] == []


def test_reading_the_selection_carries_shared_with_too(hosts, client):
    shared, _own = hosts
    select(client, "a.yml", shared)
    select(client, "b.yml", shared)
    assert client.get("/settings-profiles/a.yml/project").json() == {
        "project_id": shared["id"],
        "project_name": "Shared lab",
        "shared_with": ["b.yml"],
    }
    assert client.get("/settings-profiles/c.yml/project").json()["shared_with"] == []


def test_the_selection_file_itself_stays_free_of_shared_with(hosts, client, tmp_path):
    shared, _ = hosts
    select(client, "a.yml", shared)
    select(client, "b.yml", shared)
    assert "shared_with" not in (tmp_path / "selections.json").read_text()


def test_a_deleted_host_no_longer_shares(hosts, client):
    shared, _ = hosts
    select(client, "a.yml", shared)
    select(client, "b.yml", shared)
    project_selection.forget("a.yml")
    assert client.get("/settings-profiles/b.yml/project").json()["shared_with"] == []


def test_the_helper_for_pages_never_raises(hosts, tmp_path):
    shared, _ = hosts
    project_selection.save_selection("a.yml", "", shared["id"])
    project_selection.save_selection("b.yml", "", shared["id"])
    assert project_selection.shared_with_host("b.yml") == ["a.yml"]
    assert project_selection.shared_with_host(None) == []
    assert project_selection.shared_with_host("unknown.yml") == []
    (tmp_path / "selections.json").write_text("{not json")
    assert project_selection.shared_with_host("b.yml") == []


def test_health_exposes_it_for_the_active_host(hosts, client, tmp_path, monkeypatch):
    shared, _ = hosts
    select(client, "a.yml", shared)
    select(client, "b.yml", shared)
    monkeypatch.setenv("TOPOLOGYOPERATOR_SETTINGS", str(tmp_path / "b.yml"))
    assert client.get("/health").json()["shared_with"] == ["a.yml"]
    monkeypatch.delenv("TOPOLOGYOPERATOR_SETTINGS")
    assert client.get("/health").json()["shared_with"] == []


def test_opening_a_project_in_the_designer_tells_who_shares_it(
    hosts, client, tmp_path, monkeypatch
):
    shared, _ = hosts
    select(client, "a.yml", shared)
    monkeypatch.setenv("TOPOLOGYOPERATOR_SETTINGS", str(tmp_path / "b.yml"))
    body = client.post(f"/design/project/{shared['id']}/open").json()
    assert body["shared_with"] == ["a.yml"]
    assert project_selection.get_selection("b.yml")["project_id"] == shared["id"]


# ---- the page ----


def test_the_page_has_the_persistent_hint_the_notice_and_no_tooltip():
    from pathlib import Path

    static = Path(__file__).resolve().parent.parent / "app" / "static"
    html = (static / "index.html").read_text(encoding="utf-8")
    css = (static / "styles.css").read_text(encoding="utf-8")
    for element_id in (
        "project-shared-hint",
        "project-shared-line",
        "project-selection-shared",
    ):
        tag = next(line for line in html.splitlines() if f'id="{element_id}"' in line)
        assert " hidden" in tag and "title=" not in tag
    assert ":hover" not in css[css.index("#project-shared-hint") :]
    core = (static / "core.js").read_text(encoding="utf-8")
    assert "They share one topology file: a change made here " in core
    assert "showSharedProjectHint(designMode ? [] : health.shared_with)" in (
        static / "canvas-state.js"
    ).read_text(encoding="utf-8")
