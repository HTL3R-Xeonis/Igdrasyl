"""
Adding and removing a network interface of an ESXi VM without a link (POST /nodes/{name}/interfaces,
DELETE /nodes/{name}/interfaces/{interface}): the checks that need no deploy, the background jobs of
app/edit_jobs.py (kinds "add_interface" / "remove_interface") and how the extra interfaces reach the canvas data.
A fake TopologyBackend stands in for the Builder (see test_topology_write.py); the fixture topology's VM1 is an ESXi VM
without a link, which the Builder gives the interface eth0 on its own.
"""

from __future__ import annotations

import time
from pathlib import Path
from unittest.mock import MagicMock

import pytest
import yaml
from test_topology_write import _FakeBackend

from app import topology_write
from app.topology import load_graph


@pytest.fixture(autouse=True)
def _fresh_jobs(app_state):
    app_state.edit_jobs = {}
    topology_write._PENDING_INTERFACES.clear()
    yield
    topology_write._PENDING_INTERFACES.clear()


def _wait_for_end(client, job_id, timeout=10.0):
    deadline = time.time() + timeout
    while time.time() < deadline:
        body = client.get(f"/node-jobs/{job_id}").json()
        if body["status"] != "running":
            return body
        time.sleep(0.02)
    raise AssertionError("the job did not finish")


class _BlockingBackend(_FakeBackend):
    """The interface changes wait until the test lets them go - a deploy that takes a long time."""

    def __init__(self):
        super().__init__()
        import threading

        self.entered = threading.Event()
        self.release = threading.Event()

    def _block(self):
        self.entered.set()
        assert self.release.wait(10), "the test never released the deploy"

    def add_interface(self, topology_file, node, interface):
        self._block()
        super().add_interface(topology_file, node, interface)

    def remove_interface(self, topology_file, node, interface):
        self._block()
        super().remove_interface(topology_file, node, interface)


def _topology(path: Path) -> dict:
    return yaml.safe_load(path.read_text())


def _with_extras(path: Path, node: str, names: list[str]) -> None:
    data = _topology(path)
    data["extra_interfaces"] = {node: names}
    path.write_text(yaml.safe_dump(data))


def _reload(app_state):
    app_state.graph = load_graph()


def test_the_fixture_vm_has_the_default_interface_the_builder_gives_an_unlinked_vm(
    app_state,
):
    assert list(app_state.graph.nodes["VM1"].interfaces) == ["eth0"]


def test_a_background_add_answers_202_and_finishes_as_an_add_interface_job(
    client, app_state, temp_topology_file
):
    fake = _BlockingBackend()
    app_state.topology_backend = fake

    resp = client.post(
        "/nodes/VM1/interfaces", json={"name": "eth1", "background": True}
    )

    assert resp.status_code == 202, resp.text
    job_id = resp.json()["job_id"]
    assert resp.json()["status"] == "running"
    assert fake.entered.wait(5)
    running = client.get(f"/node-jobs/{job_id}").json()
    assert running["status"] == "running"
    assert running["kind"] == "add_interface" and running["label"] == "VM1:eth1"
    assert running["node"] == "VM1" and running["interface"] == "eth1"
    assert "eth1" not in app_state.graph.nodes["VM1"].interfaces  # still deploying

    fake.release.set()
    done = _wait_for_end(client, job_id)
    assert done["status"] == "done" and "error" not in done
    assert fake.calls == [("add_interface", str(temp_topology_file), "VM1", "eth1")]
    # the implicit default eth0 of an unlinked VM is written out together with the first extra interface (like the Builder)
    assert _topology(temp_topology_file)["extra_interfaces"] == {
        "VM1": ["eth0", "eth1"]
    }
    interfaces = app_state.graph.nodes["VM1"].interfaces
    assert "eth1" in interfaces and interfaces["eth1"].neighbour is None


def test_without_the_flag_the_add_waits_for_the_deploy(
    client, app_state, temp_topology_file
):
    app_state.topology_backend = _FakeBackend()
    resp = client.post("/nodes/VM1/interfaces", json={"name": "eth1"})
    assert resp.status_code == 200 and resp.json() == {"status": "ok"}
    assert "eth1" in app_state.graph.nodes["VM1"].interfaces


def test_the_warnings_of_the_builder_come_with_the_finished_job(
    client, app_state, temp_topology_file
):
    fake = _FakeBackend()
    fake.take_warnings = lambda: ["note of the builder"]
    app_state.topology_backend = fake
    job = client.post(
        "/nodes/VM1/interfaces", json={"name": "eth1", "background": True}
    )
    body = _wait_for_end(client, job.json()["job_id"])
    assert body["status"] == "done" and body["warnings"] == ["note of the builder"]


@pytest.mark.parametrize(
    "name",
    ["", "  ", " eth1", "eth1 ", "eth1\n", "eth\x001", "e" * 33],
)
def test_an_invalid_name_is_a_400_at_once_and_starts_no_job(
    client, app_state, temp_topology_file, name
):
    app_state.topology_backend = _FakeBackend()
    resp = client.post("/nodes/VM1/interfaces", json={"name": name, "background": True})
    assert resp.status_code == 400
    assert app_state.edit_jobs == {}
    assert app_state.topology_backend.calls == []
    assert topology_write._PENDING_INTERFACES == {}


@pytest.mark.parametrize("name", ["eth0", "ETH0"])
def test_a_name_that_is_already_an_interface_is_a_400(
    client, app_state, temp_topology_file, name
):
    app_state.topology_backend = _FakeBackend()
    resp = client.post("/nodes/VM1/interfaces", json={"name": name, "background": True})
    assert resp.status_code == 400 and "already exists" in resp.json()["detail"]


def test_a_gns3_device_is_refused_at_once(client, app_state, temp_topology_file):
    app_state.topology_backend = _FakeBackend()
    for node in ("R1", "SW1"):
        resp = client.post(
            f"/nodes/{node}/interfaces", json={"name": "eth1", "background": True}
        )
        assert resp.status_code == 400 and "not an ESXi VM" in resp.json()["detail"]
    removal = client.delete("/nodes/SW1/interfaces/Ethernet0?background=true")
    assert removal.status_code == 400 and "not an ESXi VM" in removal.json()["detail"]
    assert app_state.edit_jobs == {}


def test_an_unknown_node_is_a_404(client, app_state, temp_topology_file):
    app_state.topology_backend = _FakeBackend()
    add = client.post(
        "/nodes/NOPE/interfaces", json={"name": "eth1", "background": True}
    )
    assert add.status_code == 404
    remove = client.delete("/nodes/NOPE/interfaces/eth1?background=true")
    assert remove.status_code == 404
    assert (
        client.post("/nodes/NOPE/interfaces", json={"name": "eth1"}).status_code == 404
    )


def test_the_tenth_adapter_is_allowed_and_the_eleventh_is_refused(
    client, app_state, temp_topology_file
):
    app_state.topology_backend = _FakeBackend()
    # extras eth0..eth8 = nine adapters (a VM with extra interfaces has no implicit default eth0 besides them)
    _with_extras(temp_topology_file, "VM1", [f"eth{i}" for i in range(9)])
    _reload(app_state)
    assert len(app_state.graph.nodes["VM1"].interfaces) == 9

    tenth = client.post(
        "/nodes/VM1/interfaces", json={"name": "eth9", "background": True}
    )
    assert tenth.status_code == 202
    _wait_for_end(client, tenth.json()["job_id"])

    eleventh = client.post(
        "/nodes/VM1/interfaces", json={"name": "extra", "background": True}
    )
    assert eleventh.status_code == 400
    assert "at most 10" in eleventh.json()["detail"]


def test_adapters_still_being_added_count_against_the_limit(
    client, app_state, temp_topology_file
):
    fake = _BlockingBackend()
    app_state.topology_backend = fake
    _with_extras(temp_topology_file, "VM1", [f"eth{i}" for i in range(9)])
    _reload(app_state)  # nine adapters

    first = client.post(
        "/nodes/VM1/interfaces", json={"name": "eth9", "background": True}
    )
    assert first.status_code == 202 and fake.entered.wait(5)
    second = client.post(
        "/nodes/VM1/interfaces", json={"name": "other", "background": True}
    )
    assert second.status_code == 400 and "at most 10" in second.json()["detail"]
    fake.release.set()
    _wait_for_end(client, first.json()["job_id"])


def test_the_interface_is_held_while_the_job_runs_and_free_again_afterwards(
    client, app_state, temp_topology_file
):
    fake = _BlockingBackend()
    app_state.topology_backend = fake
    first = client.post(
        "/nodes/VM1/interfaces", json={"name": "eth1", "background": True}
    )
    assert fake.entered.wait(5)

    again = client.post(
        "/nodes/VM1/interfaces", json={"name": "ETH1", "background": True}
    )
    assert again.status_code == 400 and "just being added" in again.json()["detail"]
    removal = client.delete("/nodes/VM1/interfaces/eth1?background=true")
    assert removal.status_code == 400  # not in the topology yet

    fake.release.set()
    _wait_for_end(client, first.json()["job_id"])
    assert topology_write._PENDING_INTERFACES == {}


def test_a_failed_deploy_is_a_502_and_frees_the_interface(
    client, app_state, temp_topology_file
):
    backend = MagicMock()
    backend.add_interface.side_effect = RuntimeError("deploy failed")
    app_state.topology_backend = backend
    job = client.post(
        "/nodes/VM1/interfaces", json={"name": "eth1", "background": True}
    )
    body = _wait_for_end(client, job.json()["job_id"])
    assert body["status"] == "error"
    assert body["error"] == "deploy failed" and body["error_status"] == 502
    assert topology_write._PENDING_INTERFACES == {}
    assert "eth1" not in app_state.graph.nodes["VM1"].interfaces


def test_a_refusal_by_the_builder_is_reported_with_its_400(
    client, app_state, temp_topology_file
):
    backend = MagicMock()
    backend.add_interface.side_effect = ValueError("VM is not on ESXi")
    app_state.topology_backend = backend
    job = client.post(
        "/nodes/VM1/interfaces", json={"name": "eth1", "background": True}
    )
    body = _wait_for_end(client, job.json()["job_id"])
    assert body["status"] == "error" and body["error_status"] == 400
    assert "VM is not on ESXi" in body["error"]


def test_an_unexpected_error_is_reported_without_its_details(
    client, app_state, temp_topology_file
):
    backend = MagicMock()
    backend.remove_interface.side_effect = KeyError("secret-detail")
    app_state.topology_backend = backend
    _with_extras(temp_topology_file, "VM1", ["eth0", "eth1"])
    _reload(app_state)
    job = client.delete("/nodes/VM1/interfaces/eth1?background=true")
    body = _wait_for_end(client, job.json()["job_id"])
    assert body["status"] == "error" and body["error_status"] == 500
    assert "KeyError" in body["error"] and "secret-detail" not in body["error"]
    assert "removing the interface" in body["error"]


def test_a_topology_file_the_failed_deploy_touched_is_put_back(
    client, app_state, temp_topology_file
):
    class Touching(_FakeBackend):
        def add_interface(self, topology_file, node, interface):
            super().add_interface(topology_file, node, interface)
            raise RuntimeError("half way")

    before = temp_topology_file.read_text()
    app_state.topology_backend = Touching()
    resp = client.post("/nodes/VM1/interfaces", json={"name": "eth1"})
    assert resp.status_code == 502
    assert temp_topology_file.read_text() == before


def test_a_background_removal_is_a_remove_interface_job(
    client, app_state, temp_topology_file
):
    fake = _BlockingBackend()
    app_state.topology_backend = fake
    _with_extras(temp_topology_file, "VM1", ["eth0", "eth1"])
    _reload(app_state)

    resp = client.delete("/nodes/VM1/interfaces/eth1?background=true")
    assert resp.status_code == 202, resp.text
    job_id = resp.json()["job_id"]
    assert fake.entered.wait(5)
    running = client.get(f"/node-jobs/{job_id}").json()
    assert running["kind"] == "remove_interface" and running["label"] == "VM1:eth1"

    fake.release.set()
    assert _wait_for_end(client, job_id)["status"] == "done"
    assert fake.calls == [("remove_interface", str(temp_topology_file), "VM1", "eth1")]
    assert _topology(temp_topology_file)["extra_interfaces"] == {"VM1": ["eth0"]}
    assert "eth1" not in app_state.graph.nodes["VM1"].interfaces


def test_without_the_flag_the_removal_waits_for_the_deploy(
    client, app_state, temp_topology_file
):
    app_state.topology_backend = _FakeBackend()
    _with_extras(temp_topology_file, "VM1", ["eth0", "eth1"])
    _reload(app_state)
    resp = client.delete("/nodes/VM1/interfaces/eth1")
    assert resp.status_code == 200 and resp.json() == {"status": "ok"}
    assert "eth1" not in app_state.graph.nodes["VM1"].interfaces


def test_a_failed_removal_without_the_flag_is_a_502(
    client, app_state, temp_topology_file
):
    backend = MagicMock()
    backend.remove_interface.side_effect = RuntimeError("deploy failed")
    app_state.topology_backend = backend
    _with_extras(temp_topology_file, "VM1", ["eth0", "eth1"])
    _reload(app_state)
    resp = client.delete("/nodes/VM1/interfaces/eth1")
    assert resp.status_code == 502 and "deploy failed" in resp.json()["detail"]


def test_an_interface_a_link_uses_cannot_be_removed(
    client, app_state, temp_topology_file
):
    app_state.topology_backend = _FakeBackend()
    data = _topology(temp_topology_file)
    data["edges"].append(["VM1", "eth0", "SW1", "Ethernet1"])
    temp_topology_file.write_text(yaml.safe_dump(data))
    _reload(app_state)

    resp = client.delete("/nodes/VM1/interfaces/eth0?background=true")
    assert resp.status_code == 400
    assert "used by the link to 'SW1'" in resp.json()["detail"]
    assert app_state.edit_jobs == {}


def test_an_interface_that_does_not_exist_cannot_be_removed(
    client, app_state, temp_topology_file
):
    app_state.topology_backend = _FakeBackend()
    resp = client.delete("/nodes/VM1/interfaces/eth7?background=true")
    assert resp.status_code == 400 and "no interface 'eth7'" in resp.json()["detail"]


def test_a_removal_is_refused_when_a_link_took_the_interface_while_it_waited(
    client, app_state, temp_topology_file
):
    """The job re-reads the topology once it holds the live lock: a link added meanwhile makes the removal moot."""
    from app.live_lock import _LOCK

    fake = _FakeBackend()
    app_state.topology_backend = fake
    _with_extras(temp_topology_file, "VM1", ["eth0", "eth1"])
    _reload(app_state)

    _LOCK.acquire()  # another change to the lab is running
    try:
        job = client.delete("/nodes/VM1/interfaces/eth1?background=true").json()
        time.sleep(0.2)
        assert client.get(f"/node-jobs/{job['job_id']}").json()["phase"] == "queued"
        data = _topology(temp_topology_file)
        data["edges"].append(["VM1", "eth1", "SW1", "Ethernet1"])
        data.pop("extra_interfaces")
        temp_topology_file.write_text(yaml.safe_dump(data))
        _reload(app_state)
    finally:
        _LOCK.release()
    body = _wait_for_end(client, job["job_id"])
    assert body["status"] == "error" and body["error_status"] == 400
    assert "used by the link" in body["error"]
    assert not any(call[0] == "remove_interface" for call in fake.calls)


def test_a_job_waiting_behind_another_change_is_queued_and_all_are_unseen_listed(
    client, app_state, temp_topology_file
):
    fake = _BlockingBackend()
    app_state.topology_backend = fake
    first = client.post(
        "/nodes/VM1/interfaces", json={"name": "eth1", "background": True}
    ).json()
    assert fake.entered.wait(5)
    second = client.post(
        "/nodes/VM1/interfaces", json={"name": "eth2", "background": True}
    ).json()
    time.sleep(0.3)

    listed = client.get("/node-jobs/unseen").json()["jobs"]
    assert [job["job_id"] for job in listed] == [first["job_id"], second["job_id"]]
    assert [job["phase"] for job in listed] == ["deploying", "queued"]
    assert [job["label"] for job in listed] == ["VM1:eth1", "VM1:eth2"]
    current = client.get("/node-jobs/current").json()
    assert current["job_id"] == second["job_id"] and current["kind"] == "add_interface"

    fake.release.set()
    _wait_for_end(client, first["job_id"])
    ended = _wait_for_end(client, second["job_id"])
    assert ended["status"] == "done" and "phase" not in ended
    assert ended["node"] == "VM1" and ended["interface"] == "eth2"
    assert _topology(temp_topology_file)["extra_interfaces"] == {
        "VM1": ["eth0", "eth1", "eth2"]
    }

    finished = client.get("/node-jobs/unseen").json()["jobs"]
    assert [job["status"] for job in finished] == ["done", "done"]
    for job in finished:
        assert client.post(f"/node-jobs/{job['job_id']}/acknowledge").json() == {
            "ok": True
        }
    assert client.get("/node-jobs/unseen").json() == {"jobs": []}


def test_an_interface_job_next_to_a_node_job_keeps_each_kind(
    client, app_state, temp_topology_file
):
    app_state.topology_backend = _FakeBackend()
    node = client.post(
        "/nodes",
        json={"name": "PC1", "role": "PC", "image": "VPCS", "background": True},
    ).json()
    iface = client.post(
        "/nodes/VM1/interfaces", json={"name": "eth1", "background": True}
    ).json()
    kinds = {
        job_id: _wait_for_end(client, job_id)
        for job_id in (node["job_id"], iface["job_id"])
    }
    assert kinds[node["job_id"]]["kind"] == "add_node"
    assert "node" not in kinds[node["job_id"]]
    assert kinds[iface["job_id"]]["kind"] == "add_interface"


def test_a_read_only_user_cannot_add_or_remove_an_interface_but_can_look(
    readonly_client, app_state
):
    assert (
        readonly_client.post(
            "/nodes/VM1/interfaces", json={"name": "eth1", "background": True}
        ).status_code
        == 403
    )
    assert (
        readonly_client.delete("/nodes/VM1/interfaces/eth1?background=true").status_code
        == 403
    )
    assert readonly_client.get("/node-jobs/unseen").status_code == 200


def test_an_unavailable_topology_is_a_503(client, app_state):
    app_state.graph = None
    assert (
        client.post("/nodes/VM1/interfaces", json={"name": "eth1"}).status_code == 503
    )
    assert client.delete("/nodes/VM1/interfaces/eth1").status_code == 503


# ---- how the extra interfaces reach the canvas data ----


def test_topology_lists_an_extra_interface_without_a_neighbour(
    client, app_state, temp_topology_file
):
    _with_extras(temp_topology_file, "VM1", ["eth0", "eth1"])
    _reload(app_state)
    by_name = {node["name"]: node for node in client.get("/topology").json()}
    assert by_name["VM1"]["interfaces"] == {"eth0": None, "eth1": None}
    assert by_name["VM1"]["links"] == []
    assert by_name["R1"]["interfaces"] == {"gi0/0": "SW1"}


def test_the_adapter_list_of_an_esxi_vm_counts_an_extra_interface_as_free(
    client, app_state, temp_topology_file
):
    from types import SimpleNamespace

    from pyVmomi import vim

    _with_extras(temp_topology_file, "VM1", ["eth0", "eth1"])
    _reload(app_state)

    def nic(port_group, mac):
        card = MagicMock(spec=vim.vm.device.VirtualVmxnet3)
        card.backing = SimpleNamespace(deviceName=port_group)
        card.macAddress = mac
        return card

    vm = MagicMock()
    vm.config.hardware.device = [
        nic("VM1_eth0", "00:50:56:00:00:01"),
        nic("VM1_eth1", "00:50:56:00:00:02"),
    ]
    app_state.esxi_connection.get_vm.return_value = vm
    ports = client.get("/nodes/VM1/ports").json()
    assert [(p["name"], p["in_use"]) for p in ports] == [
        ("eth0", False),
        ("eth1", False),
    ]


def test_the_graph_reads_the_optional_key_and_a_file_without_it_loads_as_before(
    app_state, temp_topology_file
):
    assert "extra_interfaces" not in _topology(temp_topology_file)
    assert list(load_graph().nodes["VM1"].interfaces) == ["eth0"]
    _with_extras(temp_topology_file, "VM1", ["eth0", "eth1", "eth2"])
    assert list(load_graph().nodes["VM1"].interfaces) == ["eth0", "eth1", "eth2"]


def test_adding_a_node_keeps_the_extra_interfaces_of_the_others(
    client, app_state, temp_topology_file
):
    app_state.topology_backend = _FakeBackend()
    _with_extras(temp_topology_file, "VM1", ["eth0", "eth1"])
    _reload(app_state)
    resp = client.post("/nodes", json={"name": "PC1", "role": "PC", "image": "VPCS"})
    assert resp.status_code == 200
    assert "eth1" in app_state.graph.nodes["VM1"].interfaces


def test_a_staged_copy_of_the_live_topology_keeps_the_extra_interfaces(
    app_state, temp_topology_file
):
    from app import design

    _with_extras(temp_topology_file, "VM1", ["eth0", "eth1"])
    _reload(app_state)
    state = design.from_graph(app_state.graph)
    assert state.nodes["VM1"].interfaces == {"eth0": None, "eth1": None}
    assert design.to_topology_yaml_dict(state)["extra_interfaces"] == {
        "VM1": ["eth0", "eth1"]
    }
    # a link on a free interface is allowed; the node's own links are untouched
    design.add_link(state, "VM1", "eth1", "SW1", "Ethernet1")
    assert state.nodes["VM1"].interfaces["eth1"] == "SW1"


def test_a_name_with_a_slash_is_free_text_and_collides_with_its_dash_form(
    client, app_state, temp_topology_file
):
    app_state.topology_backend = _FakeBackend()
    added = client.post(
        "/nodes/VM1/interfaces", json={"name": "gi0/1", "background": True}
    )
    assert added.status_code == 202
    assert _wait_for_end(client, added.json()["job_id"])["status"] == "done"

    same_port_group = client.post(
        "/nodes/VM1/interfaces", json={"name": "gi0-1", "background": True}
    )
    assert same_port_group.status_code == 400
    assert "already exists" in same_port_group.json()["detail"]

    # the slash travels in the URL of the removal
    removal = client.delete("/nodes/VM1/interfaces/gi0%2F1?background=true")
    assert removal.status_code == 202, removal.text
    assert _wait_for_end(client, removal.json()["job_id"])["status"] == "done"
    assert "gi0/1" not in app_state.graph.nodes["VM1"].interfaces


def test_the_only_interface_of_a_vm_is_never_removed(
    client, app_state, temp_topology_file
):
    """A VM keeps at least one adapter: the eth0 the Builder gives an unlinked VM is its only interface."""
    app_state.topology_backend = _FakeBackend()
    resp = client.delete("/nodes/VM1/interfaces/eth0?background=true")
    assert resp.status_code == 400
    assert "only network adapter" in resp.json()["detail"]
    assert app_state.topology_backend.calls == []
    # with a second interface either of them may go
    _with_extras(temp_topology_file, "VM1", ["eth0", "eth1"])
    _reload(app_state)
    assert (
        client.delete("/nodes/VM1/interfaces/eth0?background=true").status_code == 202
    )
