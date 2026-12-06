"""
The deploy guard (app/deploy_guard.py): a live change that deploys the whole topology file must not silently import VMs the
host does not have - the 2026-12-06 incident, where one added node imported seven VMs that only another host had.
Offline: the ESXi connection is a fake that answers the Builder's vm_table().
"""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
import yaml
from src.settings import Settings
from test_topology_write import _FakeBackend

import app.main as main_module
from app import deploy_guard
from app.topology import load_graph

HOST = "esxi-b.yml"


class FakeEsxi:
    """The part of the Builder's ESXiConnection the guard reads: one table of the VMs on the host."""

    def __init__(self, *names):
        self.rows = [SimpleNamespace(name=name) for name in names]
        self.reads = 0

    def vm_table(self):
        self.reads += 1
        return self.rows


class BrokenEsxi:
    def vm_table(self):
        raise RuntimeError("host unreachable")


class OldBuilderEsxi:
    """A Builder without vm_table: only get_all_vms()."""

    def __init__(self, *names):
        self.vms = [SimpleNamespace(name=name) for name in names]

    def get_all_vms(self):
        return self.vms


def write_topology(path: Path, esxi=(), gns3=("R1",), edges=()):
    nodes = [{"names": list(gns3), "role": "ROUTER", "image": "Cisco IOSv 15.6(1)T"}]
    if esxi:
        nodes.append({"names": list(esxi), "role": "VM", "image": "debian"})
    path.write_text(yaml.safe_dump({"nodes": nodes, "edges": list(edges)}))


@pytest.fixture
def lab(app_state, temp_topology_file):
    """The fixture project with three ESXi VMs (VM1..VM3) and a GNS3 router; the host has the VMs given to `host()`."""
    write_topology(temp_topology_file, esxi=("VM1", "VM2", "VM3"))
    app_state.graph = load_graph()
    app_state.topology_backend = _FakeBackend()

    def host(*names, connection=None):
        app_state.esxi_connection = connection or FakeEsxi(*names)
        return app_state.esxi_connection

    return SimpleNamespace(
        app=main_module.app, state=app_state, path=temp_topology_file, host=host
    )


# ---- which VMs does the host lack ----


def test_an_existing_vm_and_the_builders_auto_renamed_duplicates_count_as_present():
    present = ["PC4 (11)", "PC5_1", "PC6 2", "PC7"]
    assert deploy_guard.missing_vms(["PC4", "PC5", "PC6", "PC7"], present) == []


def test_a_name_that_only_starts_like_another_does_not_count():
    assert deploy_guard.missing_vms(
        ["PC4"], ["PC41", "PC4x", "PC", "xPC4", "PC4 (a)"]
    ) == ["PC4"]


def test_missing_vms_keep_the_order_of_the_file():
    assert deploy_guard.missing_vms(["B", "A", "C"], ["A"]) == ["B", "C"]


def test_a_vm_list_that_is_not_a_list_is_unreadable():
    with pytest.raises(deploy_guard.HostUnreadable):
        deploy_guard.vm_names_on_host(
            MagicMock()
        )  # a bare mock answers a mock, not a list
    with pytest.raises(deploy_guard.HostUnreadable):
        deploy_guard.vm_names_on_host(object())


def test_an_older_builder_without_vm_table_is_read_through_get_all_vms():
    assert deploy_guard.vm_names_on_host(OldBuilderEsxi("A", "B")) == ["A", "B"]


# ---- the decision table of check() ----


def test_nothing_missing_nothing_to_confirm(lab):
    lab.host("VM1", "VM2", "VM3")
    result = deploy_guard.check(lab.app)
    assert result.checked and result.missing == [] and result.would_import == []
    assert not result.needs_confirmation


def test_only_the_node_the_action_adds_is_missing(lab):
    lab.host("VM1", "VM2")  # VM3 is the node being added: no surprise
    result = deploy_guard.check(lab.app, adds=["VM3"])
    assert result.missing == ["VM3"] and result.would_import == []
    deploy_guard.enforce(lab.app, ["VM3"])  # does not raise


def test_other_missing_vms_need_a_confirmation(lab):
    lab.host("VM1")
    result = deploy_guard.check(lab.app, adds=["VM3"])
    assert result.missing == ["VM2", "VM3"] and result.would_import == ["VM2"]
    with pytest.raises(deploy_guard.NeedsConfirmation) as refusal:
        deploy_guard.enforce(lab.app, ["VM3"])
    assert refusal.value.would_import == ["VM2"]


def test_the_confirm_flag_lets_everything_through_without_reading_the_host(lab):
    esxi = lab.host()
    deploy_guard.enforce(lab.app, (), confirmed=True)
    assert esxi.reads == 0


def test_an_auto_renamed_duplicate_counts_as_existing(lab):
    lab.host("VM1 (11)", "VM2_1", "VM3 2")
    assert deploy_guard.check(lab.app).would_import == []


def test_gns3_native_nodes_are_not_counted(lab):
    lab.host("VM1", "VM2", "VM3")  # no "R1" VM on the host - R1 is a GNS3 router
    assert deploy_guard.check(lab.app).missing == []


def test_a_topology_without_esxi_vms_reads_nothing(lab):
    write_topology(lab.path)
    esxi = lab.host()
    assert deploy_guard.check(lab.app).checked
    assert esxi.reads == 0


def test_the_topology_file_decides_not_the_graph_loaded_earlier(lab):
    """The other host added VMs to the shared file after this process loaded it: the stale graph must not hide them."""
    lab.host("VM1")
    write_topology(lab.path, esxi=("VM1", "VM2", "VM3", "VM4"))
    assert lab.state.graph is not None and "VM4" not in lab.state.graph.nodes
    assert deploy_guard.check(lab.app).would_import == ["VM2", "VM3", "VM4"]


def test_a_file_that_cannot_be_read_falls_back_to_the_loaded_graph(lab):
    lab.host("VM1")
    lab.path.write_text("nodes: [this is not a topology")
    assert deploy_guard.check(lab.app).would_import == ["VM2", "VM3"]


def test_an_unreadable_host_lets_the_change_through_and_says_why(lab):
    lab.host(connection=BrokenEsxi())
    result = deploy_guard.check(lab.app)
    assert result.checked is False and "host unreachable" in result.reason
    assert result.would_import == [] and not result.needs_confirmation
    deploy_guard.enforce(lab.app)  # does not raise


def test_an_unreadable_host_is_logged_as_a_warning(lab):
    from loguru import logger

    seen = []
    sink = logger.add(
        lambda message: seen.append(message.record["message"]), level="WARNING"
    )
    try:
        lab.host(connection=BrokenEsxi())
        deploy_guard.check(lab.app)
    finally:
        logger.remove(sink)
    assert any("could not tell which VMs this host lacks" in line for line in seen)


def test_a_connection_that_answers_nonsense_is_unreadable_not_empty(lab):
    lab.host(connection=MagicMock())
    assert deploy_guard.check(lab.app).checked is False


def test_nothing_is_imported_when_the_builder_only_works_on_gns3(lab, monkeypatch):
    lab.host()
    monkeypatch.setattr(Settings, "ONLY_ON_GNS3", True, raising=False)
    assert deploy_guard.check(lab.app).would_import == []


def test_the_refusal_names_the_vms_and_how_to_go_on():
    body = deploy_guard.NeedsConfirmation(["PC1", "PC2"], ["other.yml"]).body
    assert body["needs_confirmation"] is True
    assert body["would_import"] == ["PC1", "PC2"]
    assert body["shared_with"] == ["other.yml"]
    assert "2 VMs" in body["message"] and "PC1, PC2" in body["message"]
    assert "confirm_full_deploy" in body["message"]
    assert "shared_with" not in deploy_guard.NeedsConfirmation(["PC1"], []).body
    assert "1 VM " in deploy_guard.NeedsConfirmation(["PC1"], []).body["message"]


# ---- the routes ----


def _refused(response):
    assert response.status_code == 409, response.text
    body = response.json()
    assert body["needs_confirmation"] is True
    return body


def test_add_node_is_refused_when_other_vms_would_be_imported(lab, client):
    lab.host("VM1")
    body = _refused(
        client.post("/nodes", json={"name": "PC1", "role": "PC", "image": "VPCS"})
    )
    assert body["would_import"] == ["VM2", "VM3"]
    assert isinstance(body["message"], str) and "VM2, VM3" in body["message"]
    assert lab.state.topology_backend.calls == []  # nothing was deployed


def test_add_node_with_the_confirm_flag_goes_through(lab, client):
    lab.host("VM1")
    response = client.post(
        "/nodes",
        json={
            "name": "PC1",
            "role": "PC",
            "image": "VPCS",
            "confirm_full_deploy": True,
        },
    )
    assert response.status_code == 200, response.text
    assert [call[0] for call in lab.state.topology_backend.calls] == ["add_node"]


def test_add_node_passes_when_only_the_new_node_is_missing(lab, client):
    lab.host("VM1", "VM2", "VM3")
    response = client.post(
        "/nodes", json={"name": "PC1", "role": "PC", "image": "VPCS"}
    )
    assert response.status_code == 200, response.text


def test_a_background_add_is_refused_before_a_job_exists(lab, client):
    lab.host("VM1")
    _refused(
        client.post(
            "/nodes",
            json={"name": "PC1", "role": "PC", "image": "VPCS", "background": True},
        )
    )
    assert not getattr(lab.state, "edit_jobs", {})
    assert client.get("/node-jobs/current").json() == {"job_id": None}


def test_a_bad_node_name_is_still_a_400_not_a_confirmation(lab, client):
    lab.host("VM1")
    response = client.post(
        "/nodes", json={"name": "VM1", "role": "PC", "image": "VPCS"}
    )
    assert response.status_code == 400


def test_add_link_is_guarded_even_though_it_adds_no_node(lab, client):
    lab.host("VM1", "VM2")
    link = {"node1": "R1", "if1": "gi0/0", "node2": "VM1", "if2": "eth0"}
    assert _refused(client.post("/links", json=link))["would_import"] == ["VM3"]
    response = client.post("/links", json={**link, "confirm_full_deploy": True})
    assert response.status_code == 200, response.text


def test_a_link_is_not_excused_by_naming_one_of_its_nodes(lab, client):
    lab.host(
        "VM1"
    )  # VM2 is an end of the link, but the link does not add it: it would still be imported
    link = {"node1": "VM1", "if1": "eth0", "node2": "VM2", "if2": "eth0"}
    assert _refused(client.post("/links", json=link))["would_import"] == ["VM2", "VM3"]


def test_add_interface_is_guarded_and_a_gns3_device_is_left_to_its_own_400(lab, client):
    lab.host("VM1")
    url = "/nodes/VM1/interfaces"
    assert _refused(client.post(url, json={"name": "eth1"}))["would_import"] == [
        "VM2",
        "VM3",
    ]
    assert client.post("/nodes/R1/interfaces", json={"name": "eth1"}).status_code == 400
    assert (
        client.post("/nodes/NOPE/interfaces", json={"name": "eth1"}).status_code == 404
    )
    done = client.post(url, json={"name": "eth1", "confirm_full_deploy": True})
    assert done.status_code == 200, done.text


def test_a_background_interface_change_is_refused_before_a_job_exists(lab, client):
    lab.host("VM1")
    _refused(
        client.post("/nodes/VM1/interfaces", json={"name": "eth1", "background": True})
    )
    assert not getattr(lab.state, "edit_jobs", {})


def test_remove_interface_is_guarded_through_the_query_parameter(lab, client):
    lab.host("VM1", "VM2", "VM3")
    assert (
        client.post("/nodes/VM1/interfaces", json={"name": "eth1"}).status_code == 200
    )
    lab.host("VM1")
    url = "/nodes/VM1/interfaces/eth1"
    assert _refused(client.delete(url))["would_import"] == ["VM2", "VM3"]
    assert client.delete(url + "?confirm_full_deploy=true").status_code == 200


def test_removing_a_node_or_a_link_deploys_nothing_and_is_not_guarded(lab, client):
    esxi = lab.host()  # the host has none of the VMs
    assert client.delete("/nodes/VM3").status_code == 200
    assert esxi.reads == 0


def test_an_unreadable_host_does_not_block_a_change(lab, client):
    lab.host(connection=BrokenEsxi())
    response = client.post(
        "/nodes", json={"name": "PC1", "role": "PC", "image": "VPCS"}
    )
    assert response.status_code == 200, response.text


def test_the_refusal_names_the_other_hosts_that_share_the_project(
    lab, client, monkeypatch
):
    lab.host("VM1")
    monkeypatch.setattr(deploy_guard, "shared_with_active_host", lambda: ["esxi-a.yml"])
    body = _refused(
        client.post("/nodes", json={"name": "PC1", "role": "PC", "image": "VPCS"})
    )
    assert body["shared_with"] == ["esxi-a.yml"]


def test_deploy_check_reads_and_changes_nothing(lab, client):
    lab.host("VM1")
    before = lab.path.read_text()
    answer = client.get("/deploy-check", params={"adds": "VM3"}).json()
    assert answer["checked"] is True
    assert answer["needs_confirmation"] is True
    assert answer["would_import"] == ["VM2"]
    assert answer["missing"] == ["VM2", "VM3"]
    assert "VM2" in answer["message"]
    assert lab.path.read_text() == before
    assert lab.state.topology_backend.calls == []

    lab.host("VM1", "VM2", "VM3")
    clean = client.get("/deploy-check").json()
    assert clean["needs_confirmation"] is False and clean["would_import"] == []
    assert "message" not in clean


def test_deploy_check_reports_an_unreadable_host_as_not_checked(lab, client):
    lab.host(connection=BrokenEsxi())
    answer = client.get("/deploy-check").json()
    assert answer["checked"] is False and "host unreachable" in answer["reason"]
    assert answer["needs_confirmation"] is False


def test_deploy_check_needs_a_loaded_topology(lab, client):
    lab.state.graph = None
    assert client.get("/deploy-check").status_code == 503


# ---- applying staged changes ----


def _stage_a_node(client):
    client.post("/live/stage")
    assert (
        client.post(
            "/live/stage/nodes", json={"name": "PC1", "role": "PC", "image": "VPCS"}
        ).status_code
        == 200
    )
    return client.get("/live/stage/diff").json()["review_id"]


def test_applying_staged_changes_is_guarded_and_the_review_survives_the_refusal(
    lab, client
):
    lab.host("VM1")
    review = _stage_a_node(client)
    refused = client.post(
        "/live/stage/apply", json={"confirm": True, "review_id": review}
    )
    assert _refused(refused)["would_import"] == ["VM2", "VM3"]
    assert lab.state.topology_backend.calls == []
    again = client.post(
        "/live/stage/apply",
        json={"confirm": True, "review_id": review, "confirm_full_deploy": True},
    )
    assert again.status_code == 200, again.text
    assert again.json()["applied"] is True


def test_staged_nodes_are_no_surprise_but_other_missing_vms_are(lab, client):
    lab.host("VM1", "VM2", "VM3")
    review = _stage_a_node(client)
    done = client.post("/live/stage/apply", json={"confirm": True, "review_id": review})
    assert done.status_code == 200, done.text


def test_staged_removals_deploy_nothing_and_are_not_guarded(lab, client):
    esxi = lab.host()
    client.post("/live/stage")
    client.delete("/live/stage/nodes/VM3")
    review = client.get("/live/stage/diff").json()["review_id"]
    done = client.post("/live/stage/apply", json={"confirm": True, "review_id": review})
    assert done.status_code == 200, done.text
    assert esxi.reads == 0
