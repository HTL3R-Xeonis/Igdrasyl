import io
import json
import time
import zipfile
from unittest.mock import MagicMock, patch

import pytest
import requests
import yaml
from src.settings import Settings

import app.main as app_module
from app.config_push import DeviceResult


@pytest.fixture(autouse=True)
def _mock_import_gns3_lookup():
    # These endpoint tests use a fake backend; neither deploy completion nor
    # progress polling should wait for a real GNS3 controller.
    with (
        patch("app.project_bundle.resolve_project_id", return_value=None),
        patch("app.import_jobs.resolve_project_id", return_value=None),
    ):
        yield


def test_config_snippet_crud(client):
    url = "/config-snippets/router.json"
    snippet = {"label": "Router info", "commands": ["show version"]}
    assert client.get(url).status_code == 404
    assert client.put(url, json=snippet).json() == snippet
    assert client.get("/config-snippets").json() == [
        {"name": "router.json", "label": "Router info", "command_count": 1}
    ]
    assert client.get(url).json() == snippet
    assert client.put(url, json={**snippet, "commands": []}).status_code == 422
    assert client.get(url).json() == snippet
    assert client.put("/config-snippets/router.txt", json=snippet).status_code == 400
    assert client.delete(url).status_code == 204
    assert client.delete(url).status_code == 404
    assert client.get("/config-snippets").json() == []


def test_config_push_audit_records_direct_and_background_push_once(
    client, app_state, monkeypatch
):
    monkeypatch.setattr(app_state, "push_job", None, raising=False)
    monkeypatch.setattr(app_state, "connectivity_job", None, raising=False)
    request = {"devices": {"R1": ["show version"]}}
    result = [
        DeviceResult(
            device="R1", transport="netmiko", ok=True, executed=1, total_commands=1
        )
    ]
    assert client.get("/config-push/audit").json() == []
    with patch("app.routes.push.push_all", return_value=result):
        assert client.post("/config-push", json=request).status_code == 200
    with patch("app.push_jobs.push_all", return_value=result):
        started = client.post("/config-push/jobs", json={**request, "wait_seconds": 0})
        assert started.status_code == 202
        job_url = f"/config-push/jobs/{started.json()['job_id']}"
        deadline = time.monotonic() + 3
        while (
            client.get(job_url).json()["status"] == "running"
            and time.monotonic() < deadline
        ):
            time.sleep(0.01)
        assert client.get(job_url).json()["status"] == "done"
    history = client.get("/config-push/audit").json()
    assert [row["note"] for row in history] == ["Background push", "Direct push"]
    assert all(row["devices"][0]["executed"] == 1 for row in history)
    assert client.get("/config-push/audit?limit=1").json() == history[:1]
    assert client.get("/config-push/audit?limit=0").status_code == 422


def test_health_reports_degraded_state(client, app_state):
    app_state.startup_warning = "GNS3 VM not found"
    resp = client.get("/health")
    assert resp.status_code == 200
    body = resp.json()
    assert body["warning"] == "GNS3 VM not found"
    assert body["gns3_project_id"] is None


def test_health_reports_incremental_deploy_setting(client, app_state):
    original = Settings.INCREMENTAL_DEPLOY
    try:
        Settings.INCREMENTAL_DEPLOY = False
        resp = client.get("/health")
        assert resp.json()["incremental_deploy"] is False
    finally:
        Settings.INCREMENTAL_DEPLOY = original


def test_health_reports_gns3_port(client, app_state):
    resp = client.get("/health")
    assert resp.json()["gns3_port"] == Settings.GNS3.PORT


def test_health_never_exposes_the_topology_path(client, app_state):
    original = Settings.TOPOLOGY_FILE
    try:
        Settings.TOPOLOGY_FILE = "/srv/private/projects/topology.yaml"
        response = client.get("/health")
        assert "topology_file" not in response.json()
        assert "/srv/private" not in response.text
    finally:
        Settings.TOPOLOGY_FILE = original


def test_health_redacts_paths_from_warnings(client, app_state):
    app_state.startup_warning = "Could not open /srv/private/topology.yaml"
    response = client.get("/health")
    assert response.json()["warning"] == "Could not open [server file]"


def test_license_serves_the_repo_root_license_file(client, app_state):
    resp = client.get("/license")
    assert resp.status_code == 200
    assert resp.headers["content-type"].startswith("text/plain")
    assert "GNU GENERAL PUBLIC LICENSE" in resp.text


def test_reload_gns3_project_closes_and_reopens(client, app_state):
    app_state.project_id = "proj-1"
    app_state.gns3_vm_ip = "10.20.20.231"

    with patch("app.routes.projects.reload_project", return_value=[]) as fake_reload:
        resp = client.post("/project/reload-gns3")

    assert resp.status_code == 200, resp.text
    assert resp.json() == {"status": "ok", "failed_nodes": []}
    fake_reload.assert_called_once_with("10.20.20.231", Settings.GNS3.PORT, "proj-1")


def test_reload_gns3_project_reports_nodes_that_did_not_start_again(client, app_state):
    app_state.project_id = "proj-1"
    app_state.gns3_vm_ip = "10.20.20.231"
    failed = [{"name": "R1", "reason": "boom"}]

    with patch("app.routes.projects.reload_project", return_value=failed):
        resp = client.post("/project/reload-gns3")

    assert resp.status_code == 200, resp.text
    assert resp.json() == {"status": "partial", "failed_nodes": failed}


def test_reload_gns3_project_503s_when_no_live_project(client, app_state):
    app_state.project_id = None
    resp = client.post("/project/reload-gns3")
    assert resp.status_code == 503


def test_reload_gns3_project_502s_on_gns3_failure(client, app_state):
    app_state.project_id = "proj-1"
    app_state.gns3_vm_ip = "10.20.20.231"

    with patch(
        "app.routes.projects.reload_project",
        side_effect=requests.ConnectionError("boom"),
    ):
        resp = client.post("/project/reload-gns3")

    assert resp.status_code == 502


def test_deploy_gns3_vm_400s_when_unconfigured(client, app_state):
    from app import gns3_vm_deploy_jobs

    with patch(
        "app.gns3_vm_deploy_jobs.start_job",
        side_effect=gns3_vm_deploy_jobs.NotConfigured("not configured"),
    ):
        resp = client.post("/gns3-vm/deploy")
    assert resp.status_code == 400


def test_deploy_gns3_vm_409s_when_already_running(client, app_state):
    from app import gns3_vm_deploy_jobs

    with patch(
        "app.gns3_vm_deploy_jobs.start_job",
        side_effect=gns3_vm_deploy_jobs.AlreadyRunning("already running"),
    ):
        resp = client.post("/gns3-vm/deploy")
    assert resp.status_code == 409


def test_deploy_gns3_vm_returns_job_id(client, app_state):
    from app import gns3_vm_deploy_jobs

    fake_job = gns3_vm_deploy_jobs.GNS3VMDeployJob(id="job-1")
    with patch("app.gns3_vm_deploy_jobs.start_job", return_value=fake_job):
        resp = client.post("/gns3-vm/deploy")
    assert resp.status_code == 200
    assert resp.json() == {"job_id": "job-1"}


def test_deploy_gns3_vm_defaults_to_keeping_the_old_vm(client, app_state):
    from app import gns3_vm_deploy_jobs

    fake_job = gns3_vm_deploy_jobs.GNS3VMDeployJob(id="job-1")
    with patch(
        "app.gns3_vm_deploy_jobs.start_job", return_value=fake_job
    ) as fake_start:
        resp = client.post("/gns3-vm/deploy")
    assert resp.status_code == 200
    assert fake_start.call_args.kwargs == {"delete_old_vm": False}


def test_deploy_gns3_vm_forwards_delete_old_vm(client, app_state):
    from app import gns3_vm_deploy_jobs

    fake_job = gns3_vm_deploy_jobs.GNS3VMDeployJob(id="job-1")
    with patch(
        "app.gns3_vm_deploy_jobs.start_job", return_value=fake_job
    ) as fake_start:
        resp = client.post("/gns3-vm/deploy", json={"delete_old_vm": True})
    assert resp.status_code == 200
    assert fake_start.call_args.kwargs == {"delete_old_vm": True}


def test_gns3_vm_deploy_status_404s_for_unknown_job(client, app_state):
    app_state.gns3_vm_deploy_job = None
    resp = client.get("/gns3-vm/deploy/nope")
    assert resp.status_code == 404


def test_gns3_vm_deploy_status_reports_running_stage(client, app_state):
    from app import gns3_vm_deploy_jobs

    app_state.gns3_vm_deploy_job = gns3_vm_deploy_jobs.GNS3VMDeployJob(
        id="job-1", status="running", stage="importing OVA"
    )
    resp = client.get("/gns3-vm/deploy/job-1")
    assert resp.status_code == 200
    assert resp.json() == {"status": "running", "stage": "importing OVA"}


def test_gns3_vm_deploy_status_reports_done_with_ip(client, app_state):
    from app import gns3_vm_deploy_jobs

    app_state.gns3_vm_deploy_job = gns3_vm_deploy_jobs.GNS3VMDeployJob(
        id="job-1",
        status="done",
        stage="waiting for an IP address",
        ip_address="10.20.20.233",
    )
    resp = client.get("/gns3-vm/deploy/job-1")
    assert resp.status_code == 200
    body = resp.json()
    assert body["status"] == "done"
    assert body["ip_address"] == "10.20.20.233"


def test_gns3_vm_deploy_status_reports_error(client, app_state):
    from app import gns3_vm_deploy_jobs

    app_state.gns3_vm_deploy_job = gns3_vm_deploy_jobs.GNS3VMDeployJob(
        id="job-1", status="error", error="no IP reported"
    )
    resp = client.get("/gns3-vm/deploy/job-1")
    assert resp.status_code == 200
    body = resp.json()
    assert body["status"] == "error"
    assert body["error"] == "no IP reported"


def test_topology_returns_static_structure_regardless_of_live_state(client, app_state):
    resp = client.get("/topology")
    assert resp.status_code == 200
    by_name = {n["name"]: n for n in resp.json()}
    assert by_name["R1"]["environment"] == "ON_GNS3"
    assert by_name["VM1"]["environment"] == "ON_ESXI"
    assert by_name["R1"]["interfaces"]["gi0/0"] == "SW1"


def test_topology_lists_every_link_with_the_interface_on_the_far_side(
    client, app_state
):
    resp = client.get("/topology")
    by_name = {n["name"]: n for n in resp.json()}

    assert by_name["R1"]["links"], "R1 has at least one link in the fixture topology"
    for node in by_name.values():
        for link in node["links"]:
            assert {
                "interface": link["peer_interface"],
                "peer": node["name"],
                "peer_interface": link["interface"],
            } in by_name[link["peer"]]["links"]
    assert {link["interface"] for link in by_name["R1"]["links"]} == set(
        by_name["R1"]["interfaces"]
    )


def test_link_endpoints_pass_the_interfaces_on_to_capture_and_options(
    client, app_state
):
    with patch("app.capture.start_capture", return_value={"status": "ok"}) as start:
        assert (
            client.post(
                "/links/R1/SW1/capture/start", params={"if1": "Gi0/1", "if2": "Gi0/2"}
            ).status_code
            == 200
        )
    start.assert_called_once_with(app_module.app, "R1", "SW1", "Gi0/1", "Gi0/2")

    with patch("app.capture.stop_capture") as stop:
        assert (
            client.post(
                "/links/R1/SW1/capture/stop", params={"if1": "Gi0/1"}
            ).status_code
            == 200
        )
    stop.assert_called_once_with(app_module.app, "R1", "SW1", "Gi0/1", None)

    with patch("app.link_options.set_options", return_value={}) as options:
        assert (
            client.put(
                "/links/R1/SW1/options",
                params={"if1": "Gi0/1", "if2": "Gi0/2"},
                json={"delay_ms": 5},
            ).status_code
            == 200
        )
    assert (
        options.call_args.kwargs["if1"] == "Gi0/1"
        and options.call_args.kwargs["if2"] == "Gi0/2"
    )


def test_design_remove_link_takes_the_interfaces_to_remove_one_of_several(
    client, app_state
):
    with patch("app.design.remove_link") as remove:
        assert (
            client.delete(
                "/design/links/R1/R2", params={"if1": "Gi0/1", "if2": "Gi0/1"}
            ).status_code
            == 200
        )
    assert remove.call_args[0][1:] == ("R1", "R2", "Gi0/1", "Gi0/1")


def test_nodes_merges_live_gns3_data_for_gns3_nodes(client, app_state):
    app_state.project_id = "proj-1"
    live = [
        {
            "name": "R1",
            "node_id": "n1",
            "status": "started",
            "console": 5000,
            "console_type": "telnet",
        }
    ]
    with patch("app.gns3_state.GNS3Connection.list_project_nodes", return_value=live):
        resp = client.get("/nodes")
    assert resp.status_code == 200
    by_name = {n["name"]: n for n in resp.json()}
    assert by_name["R1"]["status"] == "started"
    assert by_name["R1"]["console_type"] == "telnet"


def test_node_ports_returns_real_interfaces_for_gns3_node(client, app_state):
    app_state.project_id = "proj-1"
    live = [
        {
            "name": "R1",
            "node_id": "n1",
            "ports": [{"name": "gi0/0", "adapter_number": 0, "port_number": 0}],
        }
    ]
    with (
        patch("app.gns3_state.GNS3Connection.list_project_nodes", return_value=live),
        patch("app.gns3_state.GNS3Connection.list_project_links", return_value=[]),
    ):
        resp = client.get("/nodes/R1/ports")
    assert resp.status_code == 200
    assert resp.json() == [{"name": "gi0/0", "in_use": False}]


def test_node_ports_404_for_an_esxi_vm_that_is_not_on_esxi(client, app_state):
    app_state.esxi_connection.get_vm.return_value = None
    resp = client.get("/nodes/VM1/ports")
    assert resp.status_code == 404
    assert "not found on ESXi" in resp.json()["detail"]


def test_node_ports_of_an_esxi_vm_come_from_its_adapters(client, app_state):
    from types import SimpleNamespace

    from pyVmomi import vim

    nic = MagicMock(spec=vim.vm.device.VirtualVmxnet3)
    nic.backing = SimpleNamespace(deviceName="VM1_eth0")
    nic.macAddress = "00:50:56:00:00:01"
    vm = MagicMock()
    vm.config.hardware.device = [nic]
    app_state.esxi_connection.get_vm.return_value = vm

    resp = client.get("/nodes/VM1/ports")

    assert resp.status_code == 200
    assert [(p["name"], p["mac"]) for p in resp.json()] == [
        ("eth0", "00:50:56:00:00:01")
    ]


def test_node_ports_report_an_unreachable_esxi_instead_of_falling_back(
    client, app_state
):
    app_state.esxi_connection.get_vm.side_effect = TimeoutError("ESXi is slow")
    resp = client.get("/nodes/VM1/ports")
    assert resp.status_code == 503
    assert "ESXi is slow" in resp.json()["detail"]


def test_nodes_resolves_esxi_power_state_independent_of_gns3_project(client, app_state):
    """
    Real regression test for a real bug this session: /nodes used to
    503 its *entire* response whenever no GNS3 project was resolved,
    even though ESXi VM status is a fully independent data source.
    """
    app_state.project_id = None  # no live GNS3 project at all
    app_state.esxi_connection.get_vms.side_effect = lambda names: {
        name: MagicMock(power_state="poweredOn") for name in names
    }

    resp = client.get("/nodes")
    assert resp.status_code == 200, resp.text
    by_name = {n["name"]: n for n in resp.json()}
    assert by_name["VM1"]["status"] == "poweredOn"


def test_nodes_esxi_status_none_when_vm_not_found(client, app_state):
    app_state.project_id = None
    app_state.esxi_connection.get_vms.side_effect = lambda names: dict.fromkeys(names)

    resp = client.get("/nodes")
    assert resp.status_code == 200
    by_name = {n["name"]: n for n in resp.json()}
    assert by_name["VM1"]["status"] is None


def test_nodes_esxi_status_ignores_a_stale_gns3_cloud_node_entry(client, app_state):
    """
    Real bug found live: an ESXi-hosted node also gets a GNS3-side
    Cloud node wrapper once linked into the topology, and that
    wrapper's own "status" is just "started" for as long as it exists
    - it never tracks the real VM's lifecycle. A VM destroyed
    independently of its Cloud node (e.g. by a non-incremental deploy
    resetting the ESXi vSwitch, which doesn't clean up Cloud nodes)
    used to still report "started" here, since a live GNS3 entry
    existing at all short-circuited the real ESXi lookup entirely.
    """
    app_state.project_id = "proj-1"
    live = [
        {
            "name": "VM1",
            "node_id": "cloud-1",
            "status": "started",
            "console": None,
            "console_type": "none",
        }
    ]
    app_state.esxi_connection.get_vms.side_effect = lambda names: dict.fromkeys(names)

    with patch("app.gns3_state.GNS3Connection.list_project_nodes", return_value=live):
        resp = client.get("/nodes")

    assert resp.status_code == 200
    by_name = {n["name"]: n for n in resp.json()}
    assert by_name["VM1"]["status"] is None
    assert by_name["VM1"]["gns3_node_id"] == "cloud-1"


def test_nodes_reads_the_vm_list_once_for_all_esxi_nodes(client, app_state):
    # F56: one get_vm per ESXi node (~108 ms each plus a power-state round trip) made /nodes take ~0.5 s
    app_state.project_id = None
    app_state.esxi_connection.get_vms.side_effect = lambda names: {
        name: MagicMock(power_state="poweredOff") for name in names
    }

    resp = client.get("/nodes")

    assert resp.status_code == 200
    app_state.esxi_connection.get_vms.assert_called_once()
    app_state.esxi_connection.get_vm.assert_not_called()
    esxi = [n for n in app_state.graph.nodes.values() if n.env.name == "ON_ESXI"]
    assert sorted(app_state.esxi_connection.get_vms.call_args.args[0]) == sorted(
        n.name for n in esxi
    )


def test_nodes_still_works_with_an_older_builder_without_get_vms(client, app_state):
    from types import SimpleNamespace

    vm = MagicMock()
    vm.runtime.powerState = "poweredOn"
    app_state.project_id = None
    app_state.esxi_connection = SimpleNamespace(get_vm=lambda name: vm)

    resp = client.get("/nodes")

    assert resp.status_code == 200
    assert {n["name"]: n for n in resp.json()}["VM1"]["status"] == "poweredOn"


def test_nodes_reports_an_ambiguous_vm_name_as_esxi_problem(client, app_state):
    app_state.project_id = None
    app_state.esxi_connection.get_vms.side_effect = RuntimeError(
        "Multiple managed ESXi VMs match 'VM1'"
    )

    resp = client.get("/nodes")

    assert resp.status_code == 503
    assert "Multiple managed ESXi VMs" in resp.json()["detail"]


def test_layout_get_returns_a_position_for_every_node(
    client, app_state, tmp_path, monkeypatch
):
    monkeypatch.setenv("TOPOLOGYOPERATOR_LAYOUT_FILE", str(tmp_path / "layout.json"))
    resp = client.get("/layout")
    assert resp.status_code == 200
    assert set(resp.json()) == {"R1", "SW1", "VM1"}


def test_layout_post_then_get_round_trips(client, app_state, tmp_path, monkeypatch):
    monkeypatch.setenv("TOPOLOGYOPERATOR_LAYOUT_FILE", str(tmp_path / "layout.json"))
    resp = client.post("/layout", json={"name": "R1", "x": 10, "y": 20})
    assert resp.status_code == 200

    resp = client.get("/layout")
    assert resp.json()["R1"] == {"x": 10, "y": 20}


def test_layout_post_rejects_unknown_node(client, app_state, tmp_path, monkeypatch):
    monkeypatch.setenv("TOPOLOGYOPERATOR_LAYOUT_FILE", str(tmp_path / "layout.json"))
    resp = client.post("/layout", json={"name": "GHOST", "x": 0, "y": 0})
    assert resp.status_code == 404


def test_drawings_get_reflects_current_state(client, app_state):
    app_state.last_drawings = []
    resp = client.get("/drawings")
    assert resp.status_code == 200
    assert resp.json() == []


def test_drawings_post_then_get_round_trips(client, app_state):
    drawing = {
        "id": 1,
        "type": "rect",
        "x1": 0,
        "y1": 0,
        "x2": 100,
        "y2": 50,
        "stroke": "#7cb342",
    }
    resp = client.post("/drawings", json={"drawings": [drawing]})
    assert resp.status_code == 200

    resp = client.get("/drawings")
    assert resp.json() == [drawing]
    assert app_state.last_drawings == [drawing]


def _valid_bundle(
    topology_yaml_text: str,
    layout: dict[str, dict[str, float]] | None = None,
    configs: dict[str, list[str]] | None = None,
    auto_config_push: bool = False,
) -> bytes:
    manifest = {
        "format_version": 1,
        "project_name": "test",
        "exported_at": "now",
        "auto_config_push": auto_config_push,
    }
    settings = {
        "esxi": {"ip": Settings.ESXI.IP, "gns3_vm_name": Settings.ESXI.GNS3_VM_NAME},
        "gns3": {"username": Settings.GNS3.USERNAME, "port": Settings.GNS3.PORT},
    }
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr("manifest.json", json.dumps(manifest))
        zf.writestr("topology.yaml", topology_yaml_text)
        zf.writestr("settings.yml", yaml.safe_dump(settings))
        zf.writestr("configs.json", json.dumps({"devices": configs or {}}))
        if layout is not None:
            zf.writestr("layout.json", json.dumps({"layout": layout}))
    return buf.getvalue()


def test_export_project_returns_zip_with_attachment_header(
    client, app_state, temp_topology_file, tmp_path, monkeypatch
):
    monkeypatch.setenv("TOPOLOGYOPERATOR_LAYOUT_FILE", str(tmp_path / "layout.json"))
    resp = client.get("/project/export")
    assert resp.status_code == 200
    assert resp.headers["content-type"] == "application/zip"
    assert ".topoproj" in resp.headers["content-disposition"]
    assert set(zipfile.ZipFile(io.BytesIO(resp.content)).namelist()) == {
        "manifest.json",
        "topology.yaml",
        "settings.yml",
        "configs.json",
        "drawings.json",
        "layout.json",
        "labels.json",
        "notes.json",
    }


def test_export_project_includes_current_node_positions(
    client, app_state, temp_topology_file, tmp_path, monkeypatch
):
    monkeypatch.setenv("TOPOLOGYOPERATOR_LAYOUT_FILE", str(tmp_path / "layout.json"))
    client.post("/layout", json={"name": "R1", "x": 111, "y": 222})

    resp = client.get("/project/export")
    zf = zipfile.ZipFile(io.BytesIO(resp.content))
    layout = json.loads(zf.read("layout.json"))["layout"]
    assert layout["R1"] == {"x": 111, "y": 222}


def _wait_for_import_job(client, job_id: str, timeout: float = 2.0) -> dict:
    """
    POST /project/import now only kicks off a background job (see
    app/import_jobs.py) and returns immediately - tests poll this same
    way the frontend does instead of asserting on the POST response
    itself.
    """
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        body = client.get(f"/project/import/{job_id}").json()
        if body["status"] != "running":
            return body
        time.sleep(0.01)
    raise AssertionError(f"import job {job_id!r} still running after {timeout}s")


def test_import_project_happy_path_returns_manifest_and_configs(
    client, app_state, temp_topology_file
):
    fake = MagicMock()
    app_state.topology_backend = fake
    bundle = _valid_bundle(temp_topology_file.read_text())

    resp = client.post(
        "/project/import",
        files={"file": ("bundle.topoproj", bundle, "application/zip")},
    )
    assert resp.status_code == 200, resp.text
    job_id = resp.json()["job_id"]

    result = _wait_for_import_job(client, job_id)
    assert result["status"] == "done"
    fake.deploy_topology.assert_called_once()
    assert result["manifest"]["format_version"] == 1


def test_a_page_that_returns_finds_the_deploy_again(
    client, app_state, temp_topology_file
):
    app_state.topology_backend = MagicMock()
    app_state.import_jobs = {}  # earlier tests leave finished jobs behind
    bundle = _valid_bundle(temp_topology_file.read_text())
    assert client.get("/project/import-jobs/current").json() == {"job_id": None}

    resp = client.post(
        "/project/import",
        files={"file": ("office.topoproj", bundle, "application/zip")},
    )
    job_id = resp.json()["job_id"]
    _wait_for_import_job(client, job_id)

    # The page was left before it saw the end: the server still offers the finished job, with the name it was started under.
    current = client.get("/project/import-jobs/current").json()
    assert current == {"job_id": job_id, "label": "office.topoproj", "status": "done"}

    assert client.post(f"/project/import/{job_id}/acknowledge").status_code == 200
    assert client.get("/project/import-jobs/current").json() == {"job_id": None}
    assert client.post("/project/import/unknown/acknowledge").status_code == 404


def test_import_project_does_not_auto_push_by_default(
    client, app_state, temp_topology_file
):
    fake = MagicMock()
    app_state.topology_backend = fake
    bundle = _valid_bundle(
        temp_topology_file.read_text(), configs={"R1": ["show version"]}
    )

    with patch("app.config_push.push_all") as fake_push_all:
        resp = client.post(
            "/project/import",
            files={"file": ("bundle.topoproj", bundle, "application/zip")},
        )
        result = _wait_for_import_job(client, resp.json()["job_id"])

    assert result["status"] == "done"
    fake_push_all.assert_not_called()
    assert "push_results" not in result


def test_import_project_auto_pushes_when_the_bundle_enables_it(
    client, app_state, temp_topology_file
):
    """
    auto_config_push is a property of the .topoproj bundle itself
    (its manifest.json - see project_bundle.build_export), not a
    server-wide setting: a bundle someone else built and asked you to
    import shouldn't get to silently run commands on your live devices
    unless it says so itself, and you choose to import it at all.
    """
    fake = MagicMock()
    app_state.topology_backend = fake
    bundle = _valid_bundle(
        temp_topology_file.read_text(),
        configs={"R1": ["show version"]},
        auto_config_push=True,
    )
    fake_result = [DeviceResult(device="R1", transport="netmiko", ok=True)]

    with patch("app.config_push.push_all", return_value=fake_result) as fake_push_all:
        resp = client.post(
            "/project/import",
            files={"file": ("bundle.topoproj", bundle, "application/zip")},
        )
        result = _wait_for_import_job(client, resp.json()["job_id"])

    assert result["status"] == "done"
    assert fake_push_all.call_args[0][0] == {"R1": ["show version"]}
    assert result["push_results"] == [
        {
            "device": "R1",
            "transport": "netmiko",
            "ok": True,
            "commands": [],
            "error": None,
            "total_commands": 0,
            "executed": 0,
            "truncated": False,
            "not_ready": False,
        }
    ]
    assert app_state.last_config_push == {"R1": ["show version"]}
    assert [row["note"] for row in client.get("/config-push/audit").json()] == [
        "Automatic push after deploy"
    ]


def test_import_project_skips_auto_push_when_bundle_has_no_configs(
    client, app_state, temp_topology_file
):
    fake = MagicMock()
    app_state.topology_backend = fake
    bundle = _valid_bundle(temp_topology_file.read_text(), auto_config_push=True)

    with patch("app.config_push.push_all") as fake_push_all:
        resp = client.post(
            "/project/import",
            files={"file": ("bundle.topoproj", bundle, "application/zip")},
        )
        result = _wait_for_import_job(client, resp.json()["job_id"])

    assert result["status"] == "done"
    fake_push_all.assert_not_called()
    assert "push_results" not in result


def test_import_project_restores_bundled_node_positions(
    client, app_state, temp_topology_file, tmp_path, monkeypatch
):
    monkeypatch.setenv("TOPOLOGYOPERATOR_LAYOUT_FILE", str(tmp_path / "layout.json"))
    fake = MagicMock()
    app_state.topology_backend = fake
    bundle = _valid_bundle(
        temp_topology_file.read_text(),
        layout={"R1": {"x": 42, "y": 84}, "GHOST": {"x": 1, "y": 2}},
    )

    resp = client.post(
        "/project/import",
        files={"file": ("bundle.topoproj", bundle, "application/zip")},
    )
    assert resp.status_code == 200, resp.text
    result = _wait_for_import_job(client, resp.json()["job_id"])
    assert result["status"] == "done"

    layout = client.get("/layout").json()
    assert layout["R1"] == {"x": 42, "y": 84}
    assert "GHOST" not in layout


def test_import_project_bad_bundle_maps_to_error_status(
    client, app_state, temp_topology_file
):
    resp = client.post(
        "/project/import",
        files={"file": ("bundle.topoproj", b"not a zip", "application/zip")},
    )
    assert resp.status_code == 200, resp.text
    result = _wait_for_import_job(client, resp.json()["job_id"])
    assert result["status"] == "error"
    assert result["error_kind"] == "bad_bundle"


def test_import_project_deploy_failure_maps_to_error_status(
    client, app_state, temp_topology_file
):
    fake = MagicMock()
    fake.deploy_topology.side_effect = RuntimeError("deploy failed")
    app_state.topology_backend = fake
    bundle = _valid_bundle(temp_topology_file.read_text())

    resp = client.post(
        "/project/import",
        files={"file": ("bundle.topoproj", bundle, "application/zip")},
    )
    result = _wait_for_import_job(client, resp.json()["job_id"])
    assert result["status"] == "error"
    assert result["error_kind"] == "deploy_failed"


def test_import_job_status_404s_for_unknown_job(client, app_state):
    resp = client.get("/project/import/nonexistent-job-id")
    assert resp.status_code == 404


def test_generate_design_400s_for_empty_prompt(client, app_state):
    resp = client.post("/design/generate", json={"prompt": "   "})
    assert resp.status_code == 400


def test_generate_design_returns_job_id(client, app_state):
    from app import generate_jobs

    fake_job = generate_jobs.GenerateJob(id="job-1", max_attempts=4)
    with patch("app.generate_jobs.start_job", return_value=fake_job):
        resp = client.post(
            "/design/generate", json={"prompt": "a small office network"}
        )
    assert resp.status_code == 200
    assert resp.json() == {"job_id": "job-1"}


def test_generate_design_attachments_returns_job_id(client, app_state):
    from app import generate_jobs

    fake_job = generate_jobs.GenerateJob(id="job-1", max_attempts=4)
    with patch("app.generate_jobs.start_job", return_value=fake_job) as fake_start:
        resp = client.post(
            "/design/generate/attachments",
            data={"prompt": "a small office network"},
            files={"files": ("notes.txt", b"some content", "text/plain")},
        )
    assert resp.status_code == 200
    assert resp.json() == {"job_id": "job-1"}
    assert fake_start.call_args.kwargs["attachments"] == [
        ("notes.txt", b"some content")
    ]


def test_generate_design_attachments_400s_for_too_many_files(client, app_state):
    resp = client.post(
        "/design/generate/attachments",
        data={"prompt": ""},
        files=[("files", (f"f{i}.txt", b"x", "text/plain")) for i in range(6)],
    )
    assert resp.status_code == 400


def test_generate_design_attachments_400s_for_empty_file(client, app_state):
    resp = client.post(
        "/design/generate/attachments",
        data={"prompt": ""},
        files={"files": ("empty.txt", b"", "text/plain")},
    )
    assert resp.status_code == 400


def test_generate_design_attachments_413s_over_total_size_limit(client, app_state):
    from app.routes.design import MAX_GENERATE_ATTACHMENT_BYTES

    oversized = b"x" * (MAX_GENERATE_ATTACHMENT_BYTES + 1)
    resp = client.post(
        "/design/generate/attachments",
        data={"prompt": ""},
        files={"files": ("big.txt", oversized, "text/plain")},
    )
    assert resp.status_code == 413


def test_generate_design_status_404s_for_unknown_job(client, app_state):
    resp = client.get("/design/generate/nope")
    assert resp.status_code == 404


def test_generate_design_status_reports_running_attempt(client, app_state):
    from app import generate_jobs

    app_state.generate_jobs = {
        "job-1": generate_jobs.GenerateJob(
            id="job-1", status="running", attempt=2, max_attempts=4, warnings=["hmm"]
        )
    }
    resp = client.get("/design/generate/job-1")
    assert resp.status_code == 200
    assert resp.json() == {
        "status": "running",
        "attempt": 2,
        "max_attempts": 4,
        "warnings": ["hmm"],
    }


def test_topology_503s_when_graph_failed_to_load(client, app_state):
    app_state.graph = None
    app_state.startup_warning = "template service unreachable"
    resp = client.get("/topology")
    assert resp.status_code == 503
    assert resp.json()["detail"] == "template service unreachable"


def test_nodes_503s_when_graph_failed_to_load(client, app_state):
    app_state.graph = None
    resp = client.get("/nodes")
    assert resp.status_code == 503


def test_layout_get_and_post_503_when_graph_failed_to_load(client, app_state):
    app_state.graph = None
    assert client.get("/layout").status_code == 503
    assert (
        client.post("/layout", json={"name": "R1", "x": 1.0, "y": 2.0}).status_code
        == 503
    )


def test_design_endpoints_still_work_when_graph_failed_to_load(client, app_state):
    """The whole point of degrading gracefully: design mode never touches app.state.graph at all."""
    app_state.graph = None
    app_state.startup_warning = "template service unreachable"

    resp = client.post(
        "/design/nodes", json={"name": "R1", "role": "ROUTER", "image": "VPCS"}
    )
    assert resp.status_code == 200, resp.text
    assert client.get("/design/topology").status_code == 200


@pytest.mark.parametrize("path", ["/templates", "/design/templates"])
def test_template_lists_503_with_a_readable_reason_when_the_service_is_down(
    client, app_state, path
):
    down = requests.exceptions.ConnectionError(
        "HTTPConnectionPool(host='x', port=9): Max retries exceeded"
    )
    with (
        patch("app.topology_write.list_templates", side_effect=down),
        patch(
            "app.template_health.describe",
            return_value="The ESXi template service (x) is not reachable.",
        ),
    ):
        resp = client.get(path)

    assert resp.status_code == 503
    assert resp.json()["detail"] == "The ESXi template service (x) is not reachable."


def test_reload_endpoint_recovers_after_a_transient_failure(client, app_state):
    app_state.graph = None
    app_state.startup_warning = "boom"

    with (
        patch("app.startup.load_graph") as fake_load_graph,
        patch("app.startup.resolve_project_id", return_value=None),
        patch("app.gns3_vm_deploy_jobs.auto_deploy_if_missing"),
    ):
        fake_load_graph.return_value = MagicMock(nodes={})
        resp = client.post("/reload")

    assert resp.status_code == 200
    assert resp.json()["warning"] is None or "GNS3" in resp.json()["warning"]
    assert app_state.graph is not None


def test_live_links_returns_empty_list_with_no_live_project(client, app_state):
    app_state.project_id = None
    resp = client.get("/links")
    assert resp.status_code == 200
    assert resp.json() == []


def test_link_capture_start_stop_and_stream(client, app_state):
    app_state.project_id = "proj-1"
    app_state.gns3_vm_ip = "10.20.20.233"
    live_nodes = [{"name": "R1", "node_id": "n1"}, {"name": "SW1", "node_id": "n2"}]
    live_links = [
        {
            "link_id": "link-1",
            "capturing": False,
            "nodes": [
                {"node_id": "n1", "label": {"text": "eth0"}},
                {"node_id": "n2", "label": {"text": "Ethernet0"}},
            ],
        }
    ]
    with (
        patch(
            "app.gns3_state.GNS3Connection.list_project_nodes", return_value=live_nodes
        ),
        patch("app.capture.GNS3Connection.list_project_links", return_value=live_links),
        patch("app.capture.GNS3Connection.ensure_project_open"),
    ):
        resp = client.get("/links")
        assert resp.status_code == 200
        assert resp.json() == [
            {
                "node1": "R1",
                "if1": "eth0",
                "node2": "SW1",
                "if2": "Ethernet0",
                "port1": None,
                "port2": None,
                "capturing": False,
                "delay_ms": 0,
                "jitter_ms": 0,
                "loss_percent": 0,
                "corrupt_percent": 0,
                "suspended": False,
                "other_filters": [],
            }
        ]

        with patch("app.capture.GNS3Connection.post", return_value={"capturing": True}):
            resp = client.post("/links/R1/SW1/capture/start")
        assert resp.status_code == 200, resp.text

        with patch("app.capture.GNS3Connection.post"):
            resp = client.post("/links/R1/SW1/capture/stop")
        assert resp.status_code == 200, resp.text

        fake_stream = MagicMock()
        fake_stream.iter_content.return_value = iter([b"pcap-bytes"])
        with patch("app.capture.requests.get", return_value=fake_stream):
            resp = client.get("/links/R1/SW1/capture/stream")
        assert resp.status_code == 200
        assert resp.content == b"pcap-bytes"
        assert resp.headers["content-type"] == "application/vnd.tcpdump.pcap"


def test_link_capture_start_404s_when_no_live_link(client, app_state):
    app_state.project_id = "proj-1"
    with patch("app.gns3_state.GNS3Connection.list_project_nodes", return_value=[]):
        resp = client.post("/links/R1/SW1/capture/start")
    assert resp.status_code == 404


def test_generate_design_status_reports_error(client, app_state):
    from app import generate_jobs

    app_state.generate_jobs = {
        "job-1": generate_jobs.GenerateJob(
            id="job-1",
            status="error",
            attempt=4,
            max_attempts=4,
            error="no valid topology",
        )
    }
    resp = client.get("/design/generate/job-1")
    assert resp.status_code == 200
    body = resp.json()
    assert body["status"] == "error"
    assert body["error"] == "no valid topology"


def test_health_offers_the_selected_project_when_gns3_has_none(
    client, app_state, monkeypatch, tmp_path
):
    monkeypatch.setenv("TOPOLOGYOPERATOR_SETTINGS", str(tmp_path / "host.yml"))
    (tmp_path / "host.yml").write_text("esxi:\n  ip: 192.0.2.1\n")
    app_state.project_name = "Office"
    app_state.project_id = None
    app_state.gns3_vm_ip = "10.0.0.5"
    selection = {"project_id": "abc", "project_name": "Office"}
    with patch("app.project_selection.get_selection", return_value=selection):
        offered = client.get("/health").json()["deployable_project"]
        assert offered == {"id": "abc", "name": "Office", "filename": "host.yml"}

        app_state.project_id = "gns3-uuid"  # already deployed: nothing to offer
        assert client.get("/health").json()["deployable_project"] is None

        app_state.project_id = None
        app_state.gns3_vm_ip = None  # GNS3 VM unreachable: deploying can't work
        assert client.get("/health").json()["deployable_project"] is None


def test_health_offers_nothing_without_a_selected_project(
    client, app_state, monkeypatch, tmp_path
):
    monkeypatch.setenv("TOPOLOGYOPERATOR_SETTINGS", str(tmp_path / "host.yml"))
    (tmp_path / "host.yml").write_text("esxi:\n  ip: 192.0.2.1\n")
    app_state.project_name = "Office"
    app_state.project_id = None
    app_state.gns3_vm_ip = "10.0.0.5"
    selection = {"project_id": None, "project_name": None}
    with patch("app.project_selection.get_selection", return_value=selection):
        assert client.get("/health").json()["deployable_project"] is None


def test_the_page_and_scripts_are_revalidated_on_every_load(client):
    for path in ("/", "/core.js"):
        assert client.get(path).headers["cache-control"] == "no-cache"


def test_favicon_ico_is_answered_with_the_mark_instead_of_a_404(client):
    response = client.get("/favicon.ico")
    assert response.status_code == 200
    assert response.headers["content-type"].startswith("image/svg+xml")


def test_import_status_reports_elapsed_time_phase_and_pending_devices(client):
    from app import import_jobs

    job = import_jobs.create_job(client.app, {"ghost-device-1"})
    client.app.state.esxi_connection.get_vm.return_value = None

    body = client.get(f"/project/import/{job.id}").json()

    assert body["status"] == "running"
    assert body["pending"] == ["ghost-device-1"]
    assert body["phase"] == "creating devices"
    assert body["elapsed_seconds"] >= 0
