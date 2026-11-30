"""POST /nodes with "background": the live add as a job (app/edit_jobs.py), so a long deploy never hangs one request."""

import threading
import time
from unittest.mock import MagicMock

import pytest
from test_topology_write import _FakeBackend

from app import edit_jobs, topology_write

NODE = {"name": "PC1", "role": "PC", "image": "VPCS"}


@pytest.fixture(autouse=True)
def _fresh_jobs(app_state):
    app_state.edit_jobs = {}
    topology_write._PENDING_NAMES.clear()
    yield
    topology_write._PENDING_NAMES.clear()


def _wait_for_end(client, job_id, timeout=10.0):
    deadline = time.time() + timeout
    while time.time() < deadline:
        body = client.get(f"/node-jobs/{job_id}").json()
        if body["status"] != "running":
            return body
        time.sleep(0.02)
    raise AssertionError("the job did not finish")


class _BlockingBackend(_FakeBackend):
    """add_node waits until the test lets it go - a deploy that takes a long time."""

    def __init__(self):
        super().__init__()
        self.entered = threading.Event()
        self.release = threading.Event()

    def add_node(self, topology_file, name, role, image):
        self.entered.set()
        assert self.release.wait(10), "the test never released the deploy"
        super().add_node(topology_file, name, role, image)


def test_a_background_add_answers_at_once_and_finishes_as_a_job(
    client, app_state, temp_topology_file
):
    fake = _BlockingBackend()
    app_state.topology_backend = fake

    resp = client.post("/nodes", json={**NODE, "background": True})

    assert resp.status_code == 202, resp.text
    job_id = resp.json()["job_id"]
    assert resp.json()["status"] == "running"
    assert fake.entered.wait(5)
    running = client.get(f"/node-jobs/{job_id}").json()
    assert running["status"] == "running" and running["label"] == "PC1"
    assert "PC1" not in app_state.graph.nodes  # the deploy is still going

    fake.release.set()
    done = _wait_for_end(client, job_id)
    assert done["status"] == "done" and "error" not in done
    assert fake.calls == [("add_node", str(temp_topology_file), "PC1", "PC", "VPCS")]
    assert "PC1" in app_state.graph.nodes


def test_a_bad_or_taken_name_is_a_400_at_once_and_starts_no_job(
    client, app_state, temp_topology_file
):
    app_state.topology_backend = _FakeBackend()
    bad = client.post("/nodes", json={**NODE, "name": "../etc", "background": True})
    assert bad.status_code == 400
    taken = next(iter(app_state.graph.nodes))
    again = client.post("/nodes", json={**NODE, "name": taken, "background": True})
    assert again.status_code == 400 and "already exists" in again.json()["detail"]
    assert app_state.edit_jobs == {}


def test_the_name_is_held_while_the_job_runs_and_free_again_after_a_failure(
    client, app_state, temp_topology_file
):
    fake = _BlockingBackend()
    app_state.topology_backend = fake
    first = client.post("/nodes", json={**NODE, "background": True})
    assert fake.entered.wait(5)

    second = client.post("/nodes", json={**NODE, "background": True})
    assert second.status_code == 400 and "just being deployed" in second.text

    fake.add_node = MagicMock(side_effect=RuntimeError("deploy failed"))
    fake.release.set()
    failed = _wait_for_end(client, first.json()["job_id"])
    assert failed["status"] == "done"  # the blocking add finished before the swap

    # now a job that fails: the name must be usable again afterwards
    app_state.topology_backend = MagicMock()
    app_state.topology_backend.add_node.side_effect = RuntimeError("deploy failed")
    job = client.post("/nodes", json={**NODE, "name": "PC9", "background": True})
    body = _wait_for_end(client, job.json()["job_id"])
    assert body["status"] == "error"
    assert body["error"] == "deploy failed" and body["error_status"] == 502
    assert "PC9" not in topology_write._PENDING_NAMES


def test_a_refusal_by_the_builder_is_reported_with_its_400(
    client, app_state, temp_topology_file
):
    fake = MagicMock()
    fake.add_node.side_effect = ValueError("deploy rejected")
    app_state.topology_backend = fake
    job = client.post("/nodes", json={**NODE, "background": True})
    body = _wait_for_end(client, job.json()["job_id"])
    assert body["status"] == "error"
    assert "deploy rejected" in body["error"] and body["error_status"] == 400


def test_an_unexpected_error_is_reported_without_its_details(
    client, app_state, temp_topology_file
):
    fake = MagicMock()
    fake.add_node.side_effect = KeyError("secret-detail")
    app_state.topology_backend = fake
    job = client.post("/nodes", json={**NODE, "background": True})
    body = _wait_for_end(client, job.json()["job_id"])
    assert body["status"] == "error" and body["error_status"] == 500
    assert "KeyError" in body["error"] and "secret-detail" not in body["error"]


def test_warnings_of_the_builder_come_with_the_finished_job(
    client, app_state, temp_topology_file
):
    fake = _FakeBackend()
    fake.take_warnings = lambda: ["port corrected"]
    app_state.topology_backend = fake
    job = client.post("/nodes", json={**NODE, "background": True})
    body = _wait_for_end(client, job.json()["job_id"])
    assert body["status"] == "done" and body["warnings"] == ["port corrected"]


def test_a_page_that_returns_finds_the_running_job_and_a_finished_unseen_one(
    client, app_state, temp_topology_file
):
    assert client.get("/node-jobs/current").json() == {"job_id": None}
    assert client.get("/node-jobs/unseen").json() == {"jobs": []}
    fake = _BlockingBackend()
    app_state.topology_backend = fake
    job = client.post("/nodes", json={**NODE, "background": True}).json()
    assert fake.entered.wait(5)
    current = client.get("/node-jobs/current").json()
    assert current["job_id"] == job["job_id"] and current["status"] == "running"

    fake.release.set()
    _wait_for_end(client, job["job_id"])
    unseen = client.get("/node-jobs/current").json()
    assert unseen["job_id"] == job["job_id"] and unseen["status"] == "done"

    assert client.post(f"/node-jobs/{job['job_id']}/acknowledge").json() == {"ok": True}
    assert client.get("/node-jobs/current").json() == {"job_id": None}


def test_an_unknown_job_is_a_404_and_a_running_job_is_not_acknowledged(
    client, app_state, temp_topology_file
):
    assert client.get("/node-jobs/nope").status_code == 404
    assert client.post("/node-jobs/nope/acknowledge").status_code == 404
    fake = _BlockingBackend()
    app_state.topology_backend = fake
    job = client.post("/nodes", json={**NODE, "background": True}).json()
    assert fake.entered.wait(5)
    client.post(f"/node-jobs/{job['job_id']}/acknowledge")
    assert edit_jobs.get_job(client.app, job["job_id"]).acknowledged is False
    fake.release.set()
    _wait_for_end(client, job["job_id"])


def test_without_the_flag_the_request_still_waits_for_the_deploy(
    client, app_state, temp_topology_file
):
    fake = _FakeBackend()
    app_state.topology_backend = fake
    resp = client.post("/nodes", json=NODE)
    assert resp.status_code == 200 and "job_id" not in resp.json()
    assert "PC1" in app_state.graph.nodes


def test_a_read_only_user_cannot_start_or_acknowledge_but_can_look(
    readonly_client, app_state
):
    assert (
        readonly_client.post("/nodes", json={**NODE, "background": True}).status_code
        == 403
    )
    assert readonly_client.post("/node-jobs/x/acknowledge").status_code == 403
    assert readonly_client.get("/node-jobs/current").status_code == 200


def test_the_position_is_saved_by_the_job_so_leaving_the_page_loses_nothing(
    client, app_state, temp_topology_file, monkeypatch
):
    saved = []
    monkeypatch.setattr(
        edit_jobs, "save_position", lambda name, x, y: saved.append((name, x, y))
    )
    app_state.topology_backend = _FakeBackend()
    job = client.post(
        "/nodes", json={**NODE, "background": True, "x": 120.5, "y": 40}
    ).json()
    body = _wait_for_end(client, job["job_id"])
    assert body["status"] == "done" and "warnings" not in body
    assert saved == [("PC1", 120.5, 40.0)]


def test_a_position_that_cannot_be_saved_is_a_warning_not_a_failed_add(
    client, app_state, temp_topology_file, monkeypatch
):
    def broken(name, x, y):
        raise OSError("disk full")

    monkeypatch.setattr(edit_jobs, "save_position", broken)
    app_state.topology_backend = _FakeBackend()
    job = client.post(
        "/nodes", json={**NODE, "background": True, "x": 1, "y": 2}
    ).json()
    body = _wait_for_end(client, job["job_id"])
    assert body["status"] == "done"
    assert "position" in body["warnings"][0] and "disk full" in body["warnings"][0]
    assert "PC1" in app_state.graph.nodes


def test_a_job_waiting_behind_another_change_says_so_until_its_deploy_starts(
    client, app_state, temp_topology_file
):
    """Only one change to the lab runs at a time: the second add must not claim to be deploying while it only waits."""
    fake = _BlockingBackend()
    app_state.topology_backend = fake
    first = client.post("/nodes", json={**NODE, "background": True}).json()
    assert fake.entered.wait(5)
    second = client.post(
        "/nodes", json={**NODE, "name": "PC2", "background": True}
    ).json()
    time.sleep(0.3)

    assert client.get(f"/node-jobs/{first['job_id']}").json()["phase"] == "deploying"
    assert client.get(f"/node-jobs/{second['job_id']}").json()["phase"] == "queued"

    fake.release.set()
    assert _wait_for_end(client, first["job_id"])["status"] == "done"
    ended = _wait_for_end(client, second["job_id"])
    assert ended["status"] == "done" and "phase" not in ended
    assert {"PC1", "PC2"} <= set(app_state.graph.nodes)


def test_unseen_lists_every_running_and_every_unacknowledged_finished_job(
    client, app_state, temp_topology_file
):
    """Several adds can run at once; a returning page must be told about all of them, oldest first, not only the newest."""
    fake = _BlockingBackend()
    app_state.topology_backend = fake
    first = client.post("/nodes", json={**NODE, "background": True}).json()
    assert fake.entered.wait(5)
    second = client.post(
        "/nodes", json={**NODE, "name": "PC2", "background": True}
    ).json()

    listed = client.get("/node-jobs/unseen").json()["jobs"]
    assert [job["job_id"] for job in listed] == [first["job_id"], second["job_id"]]
    assert [job["phase"] for job in listed] == ["deploying", "queued"]

    fake.release.set()
    _wait_for_end(client, first["job_id"])
    _wait_for_end(client, second["job_id"])
    finished = client.get("/node-jobs/unseen").json()["jobs"]
    assert [job["status"] for job in finished] == ["done", "done"]

    client.post(f"/node-jobs/{first['job_id']}/acknowledge")
    left = client.get("/node-jobs/unseen").json()["jobs"]
    assert [job["job_id"] for job in left] == [second["job_id"]]
    client.post(f"/node-jobs/{second['job_id']}/acknowledge")
    assert client.get("/node-jobs/unseen").json() == {"jobs": []}
