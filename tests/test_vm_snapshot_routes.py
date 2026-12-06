"""The snapshot routes and jobs (app/routes/vm_snapshots.py, app/vm_snapshot_jobs.py), the expiry switch and thread."""

from __future__ import annotations

import threading
import time
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
from test_vm_snapshots import (
    NOW,
    FakeVM,
    InvalidState,
    NoDiskSpace,
    days_ago,
    marker,
    tree_node,
)

import app.main as main_module
from app import (
    audit_log,
    connection_settings,
    holds,
    live_lock,
    push_jobs,
    snapshot_expiry,
    snapshot_settings,
    vm_snapshots,
)


@pytest.fixture(autouse=True)
def _clean(app_state):
    vm_snapshots._busy.clear()
    app_state.snapshot_jobs = {}
    yield
    vm_snapshots._busy.clear()


@pytest.fixture
def vm(app_state):
    fake = FakeVM()
    connection = MagicMock()
    connection.get_vm.side_effect = lambda name: fake if name == "VM1" else None
    connection.get_vm_network_names.return_value = ["VM1_eth0"]
    app_state.esxi_connection = connection
    return fake


def wait_for_end(client, job_id, timeout=10.0):
    deadline = time.time() + timeout
    while time.time() < deadline:
        body = client.get(f"/snapshot-jobs/{job_id}").json()
        if body["status"] != "running":
            return body
        time.sleep(0.02)
    raise AssertionError("the job did not finish")


def start(client, **body):
    return client.post("/nodes/VM1/snapshots", json={"name": "before", **body})


# ---- the list ----


def test_the_list_route_answers_the_tree_and_warnings(client, vm):
    root = vm.add(tree_node(vm, 1, "base", days_ago(9)))
    vm.add(tree_node(vm, 2, "later", days_ago(1)), parent=root, current=True)
    body = client.get("/nodes/VM1/snapshots").json()
    assert body["node"] == "VM1" and body["power_state"] == "poweredOn"
    assert [(r["id"], r["depth"], r["current"]) for r in body["snapshots"]] == [
        ("1", 0, False),
        ("2", 1, True),
    ]
    assert body["tools_running"] is True and "older than 7 days" in body["warnings"][0]


def test_a_gns3_node_answers_400_with_a_clear_sentence(client, vm):
    reasons = [
        client.get("/nodes/R1/snapshots"),
        client.post("/nodes/R1/snapshots", json={"name": "x"}),
        client.post("/nodes/SW1/snapshots/1/revert"),
        client.delete("/nodes/R1/snapshots/1"),
    ]
    for response in reasons:
        assert response.status_code == 400, response.text
        assert "only ESXi virtual machines" in response.json()["detail"]
    assert app_jobs(client) == {}


def app_jobs(client):
    return main_module.app.state.snapshot_jobs


def test_an_unknown_node_answers_404_and_a_vm_gone_from_the_host_404(client, vm):
    assert client.get("/nodes/nope/snapshots").status_code == 404
    assert client.post("/nodes/nope/snapshots", json={"name": "x"}).status_code == 404
    main_module.app.state.esxi_connection.get_vm.side_effect = lambda name: None
    response = client.get("/nodes/VM1/snapshots")
    assert (
        response.status_code == 404 and "not found on ESXi" in response.json()["detail"]
    )


def test_an_unreachable_host_answers_503_for_the_list(client, app_state):
    app_state.esxi_connection = MagicMock()
    app_state.esxi_connection.get_vm.side_effect = ConnectionError("host is down")
    response = client.get("/nodes/VM1/snapshots")
    assert (
        response.status_code == 503 and "could not be read" in response.json()["detail"]
    )


# ---- who may ----


def test_everything_needs_a_login(vm):
    from fastapi.testclient import TestClient

    anonymous = TestClient(main_module.app)
    for method, path in (
        ("GET", "/nodes/VM1/snapshots"),
        ("POST", "/nodes/VM1/snapshots"),
        ("POST", "/nodes/VM1/snapshots/1/revert"),
        ("DELETE", "/nodes/VM1/snapshots/1"),
        ("POST", "/snapshots/group"),
        ("GET", "/snapshot-jobs/abc"),
    ):
        assert anonymous.request(method, path, json={"name": "x"}).status_code == 401, (
            path
        )


def test_a_readonly_user_may_read_but_not_change_anything(readonly_client, vm):
    assert readonly_client.get("/nodes/VM1/snapshots").status_code == 200
    for method, path in (
        ("POST", "/nodes/VM1/snapshots"),
        ("POST", "/nodes/VM1/snapshots/1/revert"),
        ("DELETE", "/nodes/VM1/snapshots/1"),
        ("POST", "/snapshots/group"),
    ):
        response = readonly_client.request(method, path, json={"name": "x"})
        assert response.status_code == 403, path
    assert vm.created == []


def test_a_regular_user_may_snapshot_like_stopping_a_node(user_client, vm):
    response = start(user_client)
    assert response.status_code == 202
    assert wait_for_end(user_client, response.json()["job_id"])["status"] == "done"
    assert audit_log.recent(5)[0]["username"] == "test-user"


# ---- create as a job ----


def test_a_snapshot_runs_as_a_job_and_ends_with_its_result(client, vm):
    vm.gate = threading.Event()
    response = start(client, description="note", keep_days=3)
    assert response.status_code == 202 and response.json()["status"] == "running"
    job_id = response.json()["job_id"]
    running = client.get(f"/snapshot-jobs/{job_id}").json()
    assert (
        running["status"] == "running"
        and running["kind"] == "create"
        and running["node"] == "VM1"
    )
    assert client.get("/snapshot-jobs/current").json()["job_id"] == job_id
    vm.gate.set()
    done = wait_for_end(client, job_id)
    assert done["status"] == "done"
    assert done["result"]["name"] == "before" and done["result"]["snapshot_id"] == "101"
    assert "[ginnungagap-expires=" in vm.created[0]["description"]
    assert client.get("/snapshot-jobs/current").json() == {"job_id": None}


def test_a_failing_snapshot_job_ends_with_the_sentence_and_frees_the_vm(client, vm):
    vm.create_task_error = NoDiskSpace("no space on [ds] a.vmdk")
    done = wait_for_end(client, start(client).json()["job_id"])
    assert (
        done["status"] == "error"
        and "no space left" in done["error"]
        and "[ds]" not in done["error"]
    )
    assert done["error_status"] == 502
    assert not vm_snapshots.is_reserved("VM1")
    assert not live_lock.is_busy()
    vm.create_task_error = None
    assert wait_for_end(client, start(client).json()["job_id"])["status"] == "done"


def test_a_dead_host_ends_the_job_with_a_sentence_and_no_trace(client, vm):
    vm.create_error = ConnectionError("down at /vmfs/volumes/x")
    done = wait_for_end(client, start(client).json()["job_id"])
    assert done["status"] == "error" and "could not be reached" in done["error"]
    assert "/vmfs" not in done["error"] and "Traceback" not in done["error"]


def test_tools_missing_for_quiesce_is_a_job_error_with_the_reason(client, vm):
    vm.guest.toolsRunningStatus = "guestToolsNotRunning"
    done = wait_for_end(client, start(client, quiesce=True).json()["job_id"])
    assert (
        done["status"] == "error"
        and "VMware Tools" in done["error"]
        and done["error_status"] == 400
    )
    assert vm.created == []


@pytest.mark.parametrize(
    "body",
    [
        {"name": ""},
        {"name": "a\nb"},
        {"name": "ok", "keep_days": 0},
        {"name": "ok", "memory": True, "quiesce": True},
    ],
)
def test_bad_input_is_a_400_at_once_and_starts_no_job(client, vm, body):
    assert client.post("/nodes/VM1/snapshots", json=body).status_code == 400
    assert app_jobs(client) == {}


def test_the_job_status_of_an_unknown_id_is_404(client):
    assert client.get("/snapshot-jobs/nothing").status_code == 404


# ---- revert and delete as jobs ----


def test_a_revert_job_reports_power_state_and_the_adapter_warning(client, vm):
    vm.add(tree_node(vm, 5, "good", days_ago(1)), current=True)
    vm.power_after_revert = "poweredOff"
    main_module.app.state.esxi_connection.get_vm_network_names.return_value = []
    response = client.post("/nodes/VM1/snapshots/5/revert")
    assert response.status_code == 202
    done = wait_for_end(client, response.json()["job_id"])
    assert done["status"] == "done" and done["result"]["power_state"] == "poweredOff"
    assert (
        done["result"]["verify_suggested"] is True and "VM1_eth0" in done["warnings"][0]
    )
    assert done["label"] == "VM1: good"


def test_a_revert_to_a_missing_snapshot_is_a_job_error_404(client, vm):
    done = wait_for_end(
        client, client.post("/nodes/VM1/snapshots/77/revert").json()["job_id"]
    )
    assert done["status"] == "error" and done["error_status"] == 404


def test_a_delete_job_passes_remove_children(client, vm):
    root = vm.add(tree_node(vm, 1, "a", days_ago(2)))
    vm.add(tree_node(vm, 2, "b", days_ago(1)), parent=root)
    response = client.delete("/nodes/VM1/snapshots/1?remove_children=true")
    assert response.status_code == 202
    done = wait_for_end(client, response.json()["job_id"])
    assert done["status"] == "done" and done["result"]["removed"] == 2
    assert root.snapshot.removed == [{"removeChildren": True, "consolidate": True}]


def test_a_refused_delete_is_reported_by_the_job(client, vm):
    root = vm.add(tree_node(vm, 1, "a", days_ago(2)))
    root.snapshot.fail_remove = InvalidState()
    done = wait_for_end(
        client, client.delete("/nodes/VM1/snapshots/1").json()["job_id"]
    )
    assert done["status"] == "error" and "was refused" in done["error"]


# ---- the group job ----


@pytest.fixture
def three_vms(app_state):
    from src.graph.environment import Environment

    nodes = {
        name: SimpleNamespace(
            name=name, env=Environment.ON_ESXI, image="debian", interfaces={}
        )
        for name in ("A", "B", "C")
    }
    app_state.graph = SimpleNamespace(nodes=nodes, edges=[])
    vms = {name: FakeVM(name) for name in nodes}
    app_state.esxi_connection = MagicMock()
    app_state.esxi_connection.get_vm.side_effect = lambda name: vms.get(name)
    app_state.esxi_connection.get_vm_network_names.return_value = []
    return vms


def test_a_group_job_reports_one_result_per_vm_and_goes_on_after_a_failure(
    client, three_vms
):
    three_vms["B"].create_task_error = NoDiskSpace()
    response = client.post("/snapshots/group", json={"name": "nightly"})
    assert response.status_code == 202
    done = wait_for_end(client, response.json()["job_id"])
    assert done["status"] == "done" and done["total"] == 3 and done["done"] == 3
    assert [(r["node"], r["status"]) for r in done["results"]] == [
        ("A", "ok"),
        ("B", "error"),
        ("C", "ok"),
    ]
    assert done["result"] == {"ok": 2, "failed": 1}
    assert three_vms["C"].created
    assert not any(vm_snapshots.is_reserved(n) for n in three_vms)


def test_a_group_job_where_every_vm_fails_is_an_error_that_still_lists_them(
    client, three_vms
):
    for vm in three_vms.values():
        vm.create_task_error = NoDiskSpace()
    done = wait_for_end(
        client, client.post("/snapshots/group", json={"name": "x"}).json()["job_id"]
    )
    assert done["status"] == "error" and "No VM could be snapshotted" in done["error"]
    assert len(done["results"]) == 3


def test_a_group_job_claims_all_vms_while_it_runs(client, three_vms):
    three_vms["A"].gate = threading.Event()
    job_id = client.post("/snapshots/group", json={"name": "x"}).json()["job_id"]
    refused = client.post("/nodes/B/snapshots", json={"name": "y"})
    assert refused.status_code == 409
    three_vms["A"].gate.set()
    wait_for_end(client, job_id)


def test_a_group_with_a_bad_name_answers_400(client, three_vms):
    assert client.post("/snapshots/group", json={"name": " "}).status_code == 400


# ---- the refusals (409) ----


def test_a_second_snapshot_job_is_refused_while_one_runs(client, vm):
    vm.gate = threading.Event()
    job_id = start(client).json()["job_id"]
    second = start(client, name="again")
    assert second.status_code == 409 and "still running" in second.json()["detail"]
    other = client.post("/nodes/VM1/snapshots/1/revert")
    assert other.status_code == 409
    vm.gate.set()
    wait_for_end(client, job_id)
    assert (
        wait_for_end(client, start(client, name="again").json()["job_id"])["status"]
        == "done"
    )


def test_a_running_snapshot_job_blocks_the_lab_lock_for_other_changes(client, vm):
    vm.gate = threading.Event()
    job_id = start(client).json()["job_id"]
    deadline = time.time() + 5
    while not live_lock.is_busy() and time.time() < deadline:
        time.sleep(0.01)
    assert live_lock.is_busy()
    vm.gate.set()
    wait_for_end(client, job_id)
    assert not live_lock.is_busy()


def test_the_lab_lock_held_by_another_change_refuses_the_request(client, vm):
    with live_lock.exclusive("a deploy"):
        refused = []
        worker = threading.Thread(target=lambda: refused.append(start(client)))
        worker.start()
        worker.join(5)
    response = refused[0]
    assert (
        response.status_code == 409
        and "Another change to the lab" in response.json()["detail"]
    )
    assert vm.created == []


def test_a_project_on_hold_refuses_every_snapshot_action(client, vm, monkeypatch):
    monkeypatch.setattr(
        holds, "active_hold", lambda project, host: {"id": "p1", "name": project}
    )
    for response in (
        start(client),
        client.post("/nodes/VM1/snapshots/1/revert"),
        client.delete("/nodes/VM1/snapshots/1"),
        client.post("/snapshots/group", json={"name": "x"}),
    ):
        assert response.status_code == 409 and "on hold" in response.json()["detail"]
    assert client.get("/nodes/VM1/snapshots").status_code == 200  # looking is fine


def test_a_config_push_into_the_vm_refuses_it_but_a_push_elsewhere_does_not(
    client, vm, app_state
):
    app_state.push_job = push_jobs.PushJob(
        id="p", total_commands=1, devices={"VM1": {"done": 0, "total": 1}}
    )
    refused = start(client)
    assert (
        refused.status_code == 409
        and "config push into 'VM1'" in refused.json()["detail"]
    )

    app_state.push_job = push_jobs.PushJob(
        id="p", total_commands=1, devices={"R1": {"done": 0, "total": 1}}
    )
    assert wait_for_end(client, start(client).json()["job_id"])["status"] == "done"

    app_state.push_job.status = "done"
    app_state.push_job = None


def test_a_connectivity_test_refuses_snapshots(client, vm, app_state):
    app_state.connectivity_job = SimpleNamespace(status="running", id="c")
    try:
        response = start(client)
        assert (
            response.status_code == 409
            and "connectivity test" in response.json()["detail"]
        )
    finally:
        app_state.connectivity_job = None


def test_the_sweep_holding_a_vm_refuses_a_snapshot_of_it(client, vm):
    vm_snapshots.reserve(["VM1"], "expiry sweep")
    response = start(client)
    assert (
        response.status_code == 409
        and "already has a snapshot action" in response.json()["detail"]
    )


# ---- the gateway ----


def test_the_gateway_has_no_snapshot_routes_of_its_own_so_the_proxy_carries_them():
    import app.gateway_main as gateway_module

    paths = [getattr(route, "path", "") for route in gateway_module.app.routes]
    assert not [p for p in paths if "snapshot" in p]
    # the proxy mount at "/" is last: every path the gateway does not own is forwarded to the backend
    assert getattr(gateway_module.app.routes[-1], "path", None) in ("", "/")


# ---- the settings switch ----


def _profile(tmp_path, text):
    path = tmp_path / "host.yml"
    path.write_text(text)
    return str(path)


@pytest.fixture(autouse=False)
def _switch_off():
    snapshot_settings.initialise(None)
    yield
    snapshot_settings.initialise(None)


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("snapshots:\n  auto_expire: true\n", True),
        ("snapshots:\n  auto_expire: false\n", False),
        ("snapshots:\n  auto_expire: 'true'\n", False),
        ("snapshots:\n  auto_expire: 1\n", False),
        ("snapshots: {}\n", False),
        ("snapshots: nonsense\n", False),
        ("esxi:\n  ip: 1.2.3.4\n", False),
        ("- not a mapping\n", False),
    ],
)
def test_auto_expire_is_on_only_for_a_real_true(tmp_path, _switch_off, text, expected):
    snapshot_settings.initialise(_profile(tmp_path, text))
    assert snapshot_settings.auto_expire_enabled() is expected


def test_without_a_profile_or_with_a_broken_one_the_switch_is_off(
    tmp_path, _switch_off
):
    snapshot_settings.initialise(str(tmp_path / "missing.yml"))
    assert snapshot_settings.auto_expire_enabled() is False
    snapshot_settings.initialise(_profile(tmp_path, "snapshots: [unclosed\n"))
    assert snapshot_settings.auto_expire_enabled() is False


def test_the_switch_is_a_checkbox_of_the_host_form_defaulting_to_off(profile_text=None):
    assert connection_settings.effective_defaults()["snapshots.auto_expire"] == "false"
    document = connection_settings.build_document({"snapshots.auto_expire": "true"})
    assert document["snapshots"]["auto_expire"] is True
    schema = {
        f["key"]: f for group in connection_settings.schema() for f in group["fields"]
    }
    assert schema["snapshots.auto_expire"]["type"] == "boolean"


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("snapshots:\n  default_keep_days: 7\n", 7),
        ("snapshots:\n  default_keep_days: 365\n", 365),
        ("snapshots:\n  default_keep_days: 0\n", None),
        ("snapshots: {}\n", 30),
        ("esxi:\n  ip: 1.2.3.4\n", 30),
        ("snapshots:\n  default_keep_days: 366\n", 30),
        ("snapshots:\n  default_keep_days: -1\n", 30),
        ("snapshots:\n  default_keep_days: 'ten'\n", 30),
        ("snapshots:\n  default_keep_days: '14'\n", 30),
        ("snapshots:\n  default_keep_days: true\n", 30),
        ("snapshots:\n  default_keep_days: 2.5\n", 30),
    ],
)
def test_default_keep_days_comes_from_the_profile_and_falls_back_to_30(
    tmp_path, _switch_off, text, expected
):
    snapshot_settings.initialise(_profile(tmp_path, text))
    assert snapshot_settings.default_keep_days() == expected


def test_default_keep_days_is_30_without_a_profile_or_with_a_broken_one(
    tmp_path, _switch_off
):
    snapshot_settings.initialise(None)
    assert snapshot_settings.default_keep_days() == 30
    snapshot_settings.initialise(_profile(tmp_path, "snapshots: [unclosed\n"))
    assert snapshot_settings.default_keep_days() == 30


def test_the_keep_days_limit_is_the_one_of_the_snapshot_code():
    assert snapshot_settings.MAX_KEEP_DAYS == vm_snapshots.MAX_KEEP_DAYS


def test_default_keep_days_is_a_number_field_of_the_host_form_defaulting_to_30():
    assert (
        connection_settings.effective_defaults()["snapshots.default_keep_days"] == "30"
    )
    schema = {
        f["key"]: f for group in connection_settings.schema() for f in group["fields"]
    }
    assert schema["snapshots.default_keep_days"]["type"] == "number"
    document = connection_settings.build_document({"snapshots.default_keep_days": "14"})
    assert document["snapshots"]["default_keep_days"] == 14
    # a form that leaves the field out gets the default
    assert (
        connection_settings.build_document({})["snapshots"]["default_keep_days"] == 30
    )


@pytest.mark.parametrize("value", ["0", "1", "30", "365"])
def test_the_host_form_accepts_keep_days_from_0_to_365(value):
    checked = connection_settings.validate_fields(
        {"snapshots.default_keep_days": value}
    )
    assert checked == {"snapshots.default_keep_days": int(value)}


@pytest.mark.parametrize("value", ["", "-1", "366", "ten", "2.5"])
def test_the_host_form_refuses_other_keep_days(value):
    with pytest.raises(ValueError):
        connection_settings.validate_fields({"snapshots.default_keep_days": value})


def test_the_settings_route_tells_the_dialogs_the_default_and_whether_expiry_runs(
    client, tmp_path, _switch_off
):
    snapshot_settings.initialise(
        _profile(tmp_path, "snapshots:\n  auto_expire: true\n  default_keep_days: 14\n")
    )
    assert client.get("/snapshots/settings").json() == {
        "default_keep_days": 14,
        "auto_expire": True,
    }
    snapshot_settings.initialise(
        _profile(tmp_path, "snapshots:\n  default_keep_days: 0\n")
    )
    assert client.get("/snapshots/settings").json() == {
        "default_keep_days": None,
        "auto_expire": False,
    }
    snapshot_settings.initialise(None)
    assert client.get("/snapshots/settings").json() == {
        "default_keep_days": 30,
        "auto_expire": False,
    }


def test_the_example_settings_document_the_switch():
    from pathlib import Path

    text = (Path(__file__).resolve().parent.parent / "settings.example.yml").read_text()
    assert "snapshots:" in text and "auto_expire" in text
    assert "default_keep_days" in text


# ---- the sweep thread ----


def test_a_sweep_pass_does_nothing_without_a_topology_or_while_the_lab_is_busy(
    app_state, monkeypatch
):
    calls = []
    monkeypatch.setattr(
        vm_snapshots,
        "sweep_expired",
        lambda app: calls.append(1) or {"removed": [], "errors": []},
    )
    app = SimpleNamespace(state=app_state)
    with live_lock.exclusive("a deploy"):
        result = []
        worker = threading.Thread(
            target=lambda: result.append(snapshot_expiry.sweep_once(app))
        )
        worker.start()
        worker.join(5)
    assert result == [False] and calls == []
    saved = app_state.graph
    app_state.graph = None
    assert snapshot_expiry.sweep_once(app) is False
    app_state.graph = saved
    assert snapshot_expiry.sweep_once(app) is True and calls == [1]
    assert not live_lock.is_busy()


def test_the_sweep_thread_survives_a_failing_pass_and_stops_on_request():
    stop = threading.Event()
    passes = []

    def sweep():
        passes.append(1)
        if len(passes) == 1:
            raise RuntimeError("first pass fails")
        if len(passes) >= 3:
            stop.set()
        return True

    thread = threading.Thread(
        target=snapshot_expiry.run, args=(sweep, stop, 0.01, 0.01)
    )
    thread.start()
    thread.join(5)
    assert not thread.is_alive() and len(passes) == 3


def test_the_sweep_thread_is_only_started_with_the_switch(monkeypatch):
    from app import startup

    started = []
    monkeypatch.setattr(snapshot_expiry, "start", lambda app, stop: started.append(app))
    snapshot_settings._auto_expire = False
    assert snapshot_settings.auto_expire_enabled() is False
    source = Path(startup.__file__).read_text()
    assert (
        "if snapshot_settings.auto_expire_enabled():" in source
        and "snapshot_expiry.start(app, stop_retry)" in source
    )
    assert started == []


def test_the_expiry_removal_through_the_whole_stack_touches_only_marked_snapshots(
    app_state, vm
):
    vm.add(tree_node(vm, 1, "foreign", days_ago(100), "kept"))
    vm.add(tree_node(vm, 2, "mine", days_ago(30), marker(days_ago(1))))
    app = SimpleNamespace(state=app_state)
    assert snapshot_expiry.sweep_once(app) is True
    assert [r["name"] for r in vm_snapshots.flatten(vm, NOW)] == ["foreign"]
