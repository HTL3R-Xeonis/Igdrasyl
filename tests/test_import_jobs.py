import io
import json
import time
import zipfile
from unittest.mock import MagicMock, patch

import pytest

from app import import_jobs
from app.config_push import DeviceResult


def _bundle_with_topology(topology_yaml_text: str) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr("topology.yaml", topology_yaml_text)
    return buf.getvalue()


def test_peek_target_node_names_extracts_every_group(temp_topology_file):
    bundle = _bundle_with_topology(temp_topology_file.read_text())
    assert import_jobs.peek_target_node_names(bundle) == {"R1", "SW1", "VM1"}


def test_peek_target_node_names_returns_empty_set_for_malformed_bundle():
    assert import_jobs.peek_target_node_names(b"not a zip") == set()


def test_peek_target_node_names_returns_empty_set_when_topology_yaml_missing():
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr("manifest.json", json.dumps({}))
    assert import_jobs.peek_target_node_names(buf.getvalue()) == set()


def _fake_app(app_state):
    class FakeApp:
        state = app_state

    return FakeApp()


def test_create_job_sets_total_from_target_names(app_state):
    job = import_jobs.create_job(_fake_app(app_state), {"R1", "SW1"})
    assert job.total == 2
    assert job.status == "running"
    assert job.completed == 0


def test_create_job_prunes_old_finished_jobs_but_keeps_running_ones(app_state):
    app = _fake_app(app_state)
    app.state.import_jobs = {}
    for i in range(import_jobs._MAX_FINISHED_JOBS + 10):
        old = import_jobs.ImportJob(id=f"finished-{i}", total=1, status="done")
        app.state.import_jobs[old.id] = old
    running = import_jobs.ImportJob(id="still-running", total=1, status="running")
    app.state.import_jobs[running.id] = running

    import_jobs.create_job(app, {"R1"})

    jobs = app.state.import_jobs
    assert running.id in jobs
    assert sum(1 for job in jobs.values() if job.status != "running") <= (
        import_jobs._MAX_FINISHED_JOBS
    )
    # The oldest finished jobs are the ones dropped, not the newest.
    assert "finished-0" not in jobs
    assert f"finished-{import_jobs._MAX_FINISHED_JOBS + 9}" in jobs


def test_poll_progress_counts_live_esxi_vms_by_name(app_state):
    app = _fake_app(app_state)
    job = import_jobs.create_job(app, {"VM1", "VM2"})
    app_state.esxi_connection.get_vm.side_effect = lambda name: (
        object() if name == "VM1" else None
    )

    completed = import_jobs.poll_progress(app, job)

    assert completed == 1
    assert job.completed == 1


def test_poll_progress_counts_live_gns3_nodes_by_name(app_state):
    app = _fake_app(app_state)
    app_state.gns3_vm_ip = "10.20.20.231"
    app_state.project_name = "proj"
    app_state.esxi_connection.get_vm.return_value = None
    job = import_jobs.create_job(app, {"R1", "SW1"})

    live = [{"name": "R1"}]
    with (
        patch("app.import_jobs.resolve_project_id", return_value="pid-1"),
        patch("app.import_jobs.GNS3Connection.list_project_nodes", return_value=live),
    ):
        completed = import_jobs.poll_progress(app, job)

    assert completed == 1


def test_poll_progress_never_exceeds_total(app_state):
    app = _fake_app(app_state)
    app_state.esxi_connection.get_vm.return_value = object()
    job = import_jobs.create_job(app, {"VM1"})

    completed = import_jobs.poll_progress(app, job)

    assert completed == 1
    assert completed <= job.total


def test_poll_progress_is_a_noop_once_job_is_no_longer_running(app_state):
    app = _fake_app(app_state)
    job = import_jobs.create_job(app, {"VM1"})
    job.status = "done"
    job.completed = 1

    assert import_jobs.poll_progress(app, job) == 1
    app_state.esxi_connection.get_vm.assert_not_called()


def test_run_import_job_marks_done_and_stores_result(app_state, temp_topology_file):
    app = _fake_app(app_state)
    app_state.topology_backend = MagicMock()
    job = import_jobs.create_job(app, set())

    fake_result = {
        "manifest": {},
        "configs": {},
        "drawings": [],
        "auto_config_push": False,
    }
    with patch("app.project_bundle.apply_import", return_value=fake_result):
        import_jobs.run_import_job(app, job, b"irrelevant")

    assert job.status == "done"
    assert job.completed == job.total
    assert job.result == fake_result


def test_run_import_job_marks_error_on_bad_bundle(app_state):
    app = _fake_app(app_state)
    job = import_jobs.create_job(app, set())

    with patch("app.project_bundle.apply_import", side_effect=ValueError("bad bundle")):
        import_jobs.run_import_job(app, job, b"irrelevant")

    assert job.status == "error"
    assert job.error_kind == "bad_bundle"
    assert job.error == "bad bundle"


def test_run_import_job_marks_error_on_deploy_failure(app_state):
    app = _fake_app(app_state)
    job = import_jobs.create_job(app, set())

    with patch(
        "app.project_bundle.apply_import", side_effect=RuntimeError("deploy failed")
    ):
        import_jobs.run_import_job(app, job, b"irrelevant")

    assert job.status == "error"
    assert job.error_kind == "deploy_failed"


@pytest.mark.parametrize("error", [TypeError("bad path"), KeyError("missing field")])
def test_unexpected_import_failure_finishes_the_job(app_state, error):
    app = _fake_app(app_state)
    job = import_jobs.create_job(app, {"R1"})
    with patch("app.project_bundle.apply_import", side_effect=error):
        import_jobs.run_import_job(app, job, b"irrelevant")
    assert job.status == "error"
    assert job.error_kind == "deploy_failed"
    assert type(error).__name__ in job.error
    assert str(error) not in job.error


def test_run_import_job_auto_pushes_when_result_says_so(app_state):
    app = _fake_app(app_state)
    job = import_jobs.create_job(app, set())

    fake_result = {
        "manifest": {},
        "configs": {"R1": ["show version"]},
        "drawings": [],
        "auto_config_push": True,
    }
    with (
        patch("app.project_bundle.apply_import", return_value=fake_result),
        patch(
            "app.config_push.push_all",
            return_value=[DeviceResult(device="R1", transport="netmiko", ok=True)],
        ) as fake_push_all,
    ):
        import_jobs.run_import_job(app, job, b"irrelevant")

    fake_push_all.assert_called_once_with({"R1": ["show version"]}, app, None)
    assert [r.device for r in job.result["push_results"]] == ["R1"]
    assert app_state.last_config_push == {"R1": ["show version"]}


def test_start_job_runs_in_the_background_and_completes(app_state, temp_topology_file):
    app = _fake_app(app_state)
    app_state.topology_backend = MagicMock()
    bundle = _bundle_with_topology(temp_topology_file.read_text())

    fake_result = {
        "manifest": {},
        "configs": {},
        "drawings": [],
        "auto_config_push": False,
    }
    with patch("app.project_bundle.apply_import", return_value=fake_result):
        job = import_jobs.start_job(app, bundle)

        deadline = time.monotonic() + 2
        while job.status == "running" and time.monotonic() < deadline:
            time.sleep(0.01)

    assert job.status == "done"
    assert job.total == 3  # R1, SW1, VM1 from the fixture topology


_MISSING = "Image 'NAT' not found on ESXi or GNS3"


def test_run_import_job_repeats_the_import_once_the_template_service_recovered(
    app_state,
):
    app = _fake_app(app_state)
    job = import_jobs.create_job(app, set())
    fake_result = {
        "manifest": {},
        "configs": {},
        "drawings": [],
        "auto_config_push": False,
    }

    with (
        patch(
            "app.project_bundle.apply_import",
            side_effect=[ValueError(_MISSING), fake_result],
        ) as apply,
        patch("app.template_health.heal", return_value=True),
    ):
        import_jobs.run_import_job(app, job, b"irrelevant")

    assert apply.call_count == 2
    assert job.status == "done"


def test_run_import_job_reports_a_really_missing_image_without_a_second_try(app_state):
    app = _fake_app(app_state)
    job = import_jobs.create_job(app, set())

    with (
        patch(
            "app.project_bundle.apply_import", side_effect=ValueError(_MISSING)
        ) as apply,
        patch("app.template_health.heal", return_value=False),
        patch("app.template_health.explain", side_effect=lambda text: text),
    ):
        import_jobs.run_import_job(app, job, b"irrelevant")

    assert apply.call_count == 1
    assert job.status == "error" and job.error_kind == "bad_bundle"


def test_run_import_job_does_not_try_to_heal_other_bundle_errors(app_state):
    app = _fake_app(app_state)
    job = import_jobs.create_job(app, set())

    with (
        patch("app.project_bundle.apply_import", side_effect=ValueError("bad bundle")),
        patch("app.template_health.heal") as heal,
    ):
        import_jobs.run_import_job(app, job, b"irrelevant")

    heal.assert_not_called()


def test_poll_progress_names_the_devices_still_to_create(app_state):
    app = _fake_app(app_state)
    job = import_jobs.create_job(app, {"VM1", "VM2", "VM3"})
    app_state.esxi_connection.get_vm.side_effect = lambda name: (
        object() if name == "VM1" else None
    )

    import_jobs.poll_progress(app, job)

    assert job.pending == ["VM2", "VM3"]
    assert job.phase == "creating devices"


def test_phase_says_finishing_once_every_device_exists(app_state):
    app = _fake_app(app_state)
    job = import_jobs.create_job(app, {"VM1"})
    app_state.esxi_connection.get_vm.side_effect = lambda name: object()

    import_jobs.poll_progress(app, job)

    assert job.pending == []
    assert job.phase.startswith("finishing")


def test_phase_is_empty_once_the_job_is_over(app_state):
    job = import_jobs.create_job(_fake_app(app_state), {"VM1"})
    job.status = "done"

    assert job.phase == ""


def test_elapsed_seconds_counts_from_the_start(app_state):
    job = import_jobs.create_job(_fake_app(app_state), {"VM1"})
    job.started_at -= 90

    assert 90 <= job.elapsed_seconds < 95


def _app_with_jobs(*jobs):
    app = MagicMock()
    app.state.import_jobs = {job.id: job for job in jobs}
    return app


def test_current_job_offers_the_running_job():
    running = import_jobs.ImportJob(id="a", total=1, status="running", label="Office")
    assert import_jobs.current_job(_app_with_jobs(running)) is running


def test_current_job_offers_a_job_that_finished_unseen_until_it_is_acknowledged():
    job = import_jobs.ImportJob(id="a", total=1, label="Office")
    job.finish("done")
    app = _app_with_jobs(job)
    assert import_jobs.current_job(app) is job
    job.acknowledged = True
    assert import_jobs.current_job(app) is None


def test_current_job_forgets_an_old_unacknowledged_job():
    job = import_jobs.ImportJob(id="a", total=1)
    job.finish("error")
    job.finished_at = time.time() - import_jobs._UNACKNOWLEDGED_WINDOW_SECONDS - 1
    assert import_jobs.current_job(_app_with_jobs(job)) is None


def test_current_job_prefers_the_newest_job():
    old = import_jobs.ImportJob(id="old", total=1, status="running")
    new = import_jobs.ImportJob(id="new", total=1, status="running")
    assert import_jobs.current_job(_app_with_jobs(old, new)) is new


def test_current_job_is_none_without_jobs():
    assert import_jobs.current_job(MagicMock(state=MagicMock(spec=[]))) is None


def test_finish_sets_status_and_time():
    job = import_jobs.ImportJob(id="a", total=1)
    job.finish("error")
    assert job.status == "error" and job.finished_at is not None


def test_the_frontend_resumes_a_deploy_after_the_page_was_left():
    from pathlib import Path

    static = Path(__file__).resolve().parent.parent / "app" / "static"
    projects = (static / "projects.js").read_text()
    assert "/project/import-jobs/current" in projects
    assert "resumePendingLibraryDeployment().then(resumeRunningImport)" in projects
    for name in ("connection-settings-and-maintenance.js", "import-and-generate.js"):
        assert "resumeRunningImport();" in (static / name).read_text()
    # Only a poll that ended acknowledges, and a job the page already watches is not watched twice.
    polling = (static / "import-and-generate.js").read_text()
    assert "/acknowledge" in polling and "watchedImportJobs" in polling
