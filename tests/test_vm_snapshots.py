"""
VM snapshots of ESXi VMs (app/vm_snapshots.py): the tree, create / revert / delete, the group snapshot, the expiry sweep.
No real ESXi: the VM, its snapshot tree and its tasks are small fakes with the shape of the vSphere objects.
"""

from __future__ import annotations

import json
import threading
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from app import audit_log, vm_snapshots
from app.vm_snapshots import (
    InvalidRequest,
    NotFound,
    SnapshotError,
)

NOW = datetime(2026, 12, 6, 12, 0, 0, tzinfo=UTC)


# ---- fakes of the vSphere objects ----


class Fault(Exception):
    """A vSphere fault: the app looks at the class NAME (InvalidState, NoDiskSpace, ...) and `msg`."""

    def __init__(self, msg="boom"):
        super().__init__(msg)
        self.msg = msg


class InvalidState(Fault):
    pass


class NoDiskSpace(Fault):
    pass


class WeirdFault(Fault):
    pass


class FakeTask:
    def __init__(self, state="success", result=None, error=None, progress=None):
        self.info = SimpleNamespace(
            state=state, result=result, error=error, progress=progress
        )


class FakeSnapshot:
    """The vim.vm.Snapshot managed object of one tree node."""

    def __init__(self, vm, mo_id):
        self._moId = mo_id
        self.vm = vm
        self.reverted = 0
        self.removed: list[dict] = []
        self.fail_remove: Exception | None = None

    def RevertToSnapshot_Task(self):
        self.reverted += 1
        self.vm.on_revert(self)
        return FakeTask()

    def RemoveSnapshot_Task(self, removeChildren, consolidate):
        if self.fail_remove is not None:
            raise self.fail_remove
        self.removed.append(
            {"removeChildren": removeChildren, "consolidate": consolidate}
        )
        self.vm.drop(self, removeChildren)
        return FakeTask()


def tree_node(
    vm, snap_id, name, created, description="", children=(), state="poweredOff"
):
    return SimpleNamespace(
        snapshot=FakeSnapshot(vm, f"snapshot-{snap_id}"),
        id=snap_id,
        name=name,
        description=description,
        createTime=created,
        state=state,
        quiesced=False,
        childSnapshotList=list(children),
    )


class FakeVM:
    def __init__(self, name="VM1", power="poweredOn", tools="guestToolsRunning"):
        self.name = name
        self.runtime = SimpleNamespace(powerState=power)
        self.guest = SimpleNamespace(toolsRunningStatus=tools)
        self.roots: list = []
        self.current = None
        self.memory_of: dict[str, int] = {}  # snapshot moId -> memoryKey
        self.created: list[dict] = []
        self.next_id = 100
        self.create_error: Exception | None = None
        self.create_task_error: Exception | None = None
        self.power_after_revert: str | None = None
        self.gate: threading.Event | None = None  # blocks CreateSnapshot_Task until set

    @property
    def snapshot(self):
        if not self.roots:
            return None
        return SimpleNamespace(
            rootSnapshotList=self.roots,
            currentSnapshot=self.current.snapshot if self.current else None,
        )

    @property
    def layoutEx(self):
        return SimpleNamespace(
            snapshot=[
                SimpleNamespace(key=_find(self.roots, mo).snapshot, memoryKey=key)
                for mo, key in self.memory_of.items()
            ]
        )

    def add(self, node, parent=None, current=False):
        (parent.childSnapshotList if parent else self.roots).append(node)
        if current:
            self.current = node
        return node

    def CreateSnapshot_Task(self, name, description, memory, quiesce):
        if self.gate is not None:
            assert self.gate.wait(10), "the test never released the snapshot"
        if self.create_error is not None:
            raise self.create_error
        self.created.append(
            {
                "name": name,
                "description": description,
                "memory": memory,
                "quiesce": quiesce,
            }
        )
        if self.create_task_error is not None:
            return FakeTask(state="error", error=self.create_task_error)
        self.next_id += 1
        node = tree_node(self, self.next_id, name, NOW, description)
        self.add(node, parent=self.current, current=True)
        if memory:
            self.memory_of[node.snapshot._moId] = 7
        return FakeTask(result=node.snapshot)

    def on_revert(self, snapshot):
        if self.power_after_revert:
            self.runtime.powerState = self.power_after_revert

    def drop(self, snapshot, remove_children):
        def prune(siblings):
            for node in list(siblings):
                if node.snapshot is snapshot:
                    siblings.remove(node)
                    if not remove_children:
                        siblings.extend(node.childSnapshotList)
                    return True
                if prune(node.childSnapshotList):
                    return True
            return False

        prune(self.roots)


def _find(trees, mo_id):
    for node in trees:
        if node.snapshot._moId == mo_id:
            return node
        found = _find(node.childSnapshotList, mo_id)
        if found:
            return found
    return None


def days_ago(days):
    return NOW - timedelta(days=days)


def marker(moment):
    return f"[ginnungagap-expires={moment.strftime('%Y-%m-%dT%H:%M:%SZ')}]"


@pytest.fixture(autouse=True)
def _clean_registry():
    vm_snapshots._busy.clear()
    yield
    vm_snapshots._busy.clear()


@pytest.fixture
def application(app_state):
    """What the module functions take as `app`: only `.state` is used."""
    return SimpleNamespace(state=app_state)


@pytest.fixture
def esxi(application):
    """The app's ESXi connection answering with one fake VM called VM1 (the topology's only ESXi node)."""
    vm = FakeVM()
    connection = MagicMock()
    connection.get_vm.side_effect = lambda name: vm if name == "VM1" else None
    connection.get_vm_network_names.return_value = ["VM1_eth0"]
    application.state.esxi_connection = connection
    return SimpleNamespace(vm=vm, connection=connection)


def audit_events():
    return [
        (e["event"], e["username"], e["detail"])
        for e in reversed(audit_log.recent(100))
    ]


# ---- the tree ----


def _tree_vm():
    vm = FakeVM(power="poweredOff")
    root = vm.add(
        tree_node(
            vm, 1, "base", days_ago(10), "first\n" + marker(NOW + timedelta(days=3))
        )
    )
    child = vm.add(
        tree_node(vm, 2, "patched", days_ago(2), state="poweredOn"), parent=root
    )
    vm.add(tree_node(vm, 3, "experiment", days_ago(0.5)), parent=child, current=True)
    vm.add(tree_node(vm, 4, "other branch", days_ago(1)), parent=root)
    vm.memory_of = {"snapshot-2": 7, "snapshot-3": -1}
    return vm


def test_the_tree_is_flattened_parents_first_with_depth_and_parent():
    rows = vm_snapshots.flatten(_tree_vm(), NOW)
    assert [(r["id"], r["parent_id"], r["depth"]) for r in rows] == [
        ("1", None, 0),
        ("2", "1", 1),
        ("3", "2", 2),
        ("4", "1", 1),
    ]


def test_a_row_carries_name_time_state_age_and_the_current_flag():
    rows = {r["id"]: r for r in vm_snapshots.flatten(_tree_vm(), NOW)}
    assert rows["2"]["name"] == "patched" and rows["2"]["state"] == "poweredOn"
    assert (
        rows["2"]["created"] == "2026-12-04T12:00:00Z" and rows["2"]["age_days"] == 2.0
    )
    assert rows["3"]["age_days"] == 0.5
    assert [r["id"] for r in rows.values() if r["current"]] == ["3"]
    assert rows["1"]["quiesced"] is False


def test_memory_comes_from_the_file_layout_and_is_unknown_without_it():
    rows = {r["id"]: r for r in vm_snapshots.flatten(_tree_vm(), NOW)}
    assert rows["2"]["has_memory"] is True  # memoryKey 7
    assert rows["3"]["has_memory"] is False  # memoryKey -1
    assert rows["4"]["has_memory"] is None  # not in the layout


def test_the_expiry_marker_is_shown_as_expires_at_and_not_in_the_description():
    row = vm_snapshots.flatten(_tree_vm(), NOW)[0]
    assert row["expires_at"] == "2026-12-09T12:00:00Z"
    assert row["description"] == "first"
    assert vm_snapshots.flatten(_tree_vm(), NOW)[1]["expires_at"] is None


def test_a_vm_without_snapshots_has_an_empty_list():
    assert vm_snapshots.flatten(FakeVM(), NOW) == []
    assert vm_snapshots.list_snapshots(FakeVM(), NOW)["warnings"] == []


def test_three_snapshots_and_an_old_one_each_give_a_warning():
    vm = FakeVM()
    for number, age in ((1, 1), (2, 2), (3, 3)):
        vm.add(tree_node(vm, number, f"s{number}", days_ago(age)))
    warnings = vm_snapshots.list_snapshots(vm, NOW)["warnings"]
    assert len(warnings) == 1 and "3 snapshots" in warnings[0]

    old = FakeVM()
    old.add(tree_node(old, 1, "ancient", days_ago(8)))
    warnings = vm_snapshots.list_snapshots(old, NOW)["warnings"]
    assert (
        len(warnings) == 1
        and "'ancient'" in warnings[0]
        and "older than 7 days" in warnings[0]
    )

    fresh = FakeVM()
    fresh.add(tree_node(fresh, 1, "new", days_ago(7)))  # exactly 7 days is not older
    assert vm_snapshots.list_snapshots(fresh, NOW)["warnings"] == []


def test_the_list_reports_power_state_and_whether_tools_run():
    body = vm_snapshots.list_snapshots(FakeVM(tools="guestToolsNotRunning"), NOW)
    assert body["power_state"] == "poweredOn" and body["tools_running"] is False


# ---- the marker text ----


def test_a_marker_only_counts_as_the_last_line_with_a_valid_date():
    text, expires = vm_snapshots.split_description(
        "note\n[ginnungagap-expires=2026-12-20T10:00:00Z]\n"
    )
    assert text == "note" and expires == datetime(2026, 12, 20, 10, 0, tzinfo=UTC)
    for kept in (
        "[ginnungagap-expires=2026-12-20T10:00:00Z]\nmore text",  # not last
        "[ginnungagap-expires=2026-13-45T10:00:00Z]",  # no such date
        "[ginnungagap-expires=tomorrow]",
        "see [ginnungagap-expires=2026-12-20T10:00:00Z]",  # not a line of its own
        "",
    ):
        assert vm_snapshots.split_description(kept)[1] is None
        assert vm_snapshots.split_description(kept)[0] == kept.strip()


def test_the_stored_description_ends_with_the_marker_and_a_typed_one_is_dropped():
    expires = datetime(2026, 12, 20, 10, 0, tzinfo=UTC)
    assert (
        vm_snapshots.build_description("hello", expires)
        == "hello\n[ginnungagap-expires=2026-12-20T10:00:00Z]"
    )
    assert (
        vm_snapshots.build_description("", expires)
        == "[ginnungagap-expires=2026-12-20T10:00:00Z]"
    )
    assert vm_snapshots.build_description("hello", None) == "hello"
    smuggled = "hello\n[ginnungagap-expires=2000-01-01T00:00:00Z]"
    assert vm_snapshots.build_description(smuggled, None) == "hello"
    assert (
        vm_snapshots.split_description(vm_snapshots.build_description(smuggled, None))[
            1
        ]
        is None
    )


# ---- create ----


def create(application, **kwargs):
    kwargs.setdefault("actor", "alice")
    kwargs.setdefault("now", NOW)
    return vm_snapshots.create_snapshot(
        application,
        "VM1",
        kwargs.pop("name", "before"),
        kwargs.pop("description", ""),
        **kwargs,
    )


def test_the_default_snapshot_is_crash_consistent_without_memory_or_quiesce(
    application, esxi
):
    result = create(application)
    assert esxi.vm.created == [
        {"name": "before", "description": "", "memory": False, "quiesce": False}
    ]
    assert (
        result["snapshot_id"] == "101"
        and result["name"] == "before"
        and result["expires_at"] is None
    )


def test_keep_days_writes_the_marker_as_the_last_line_of_the_description(
    application, esxi
):
    result = create(application, description="before the upgrade", keep_days=14)
    stored = esxi.vm.created[0]["description"]
    assert stored == "before the upgrade\n[ginnungagap-expires=2026-12-20T12:00:00Z]"
    assert result["expires_at"] == "2026-12-20T12:00:00Z"
    row = vm_snapshots.flatten(esxi.vm, NOW)[0]
    assert (
        row["expires_at"] == "2026-12-20T12:00:00Z"
        and row["description"] == "before the upgrade"
    )


def test_a_memory_snapshot_passes_the_flag_and_reports_progress(application, esxi):
    seen = []
    create(application, memory=True, on_progress=seen.append)
    assert esxi.vm.created[0]["memory"] is True
    assert vm_snapshots.flatten(esxi.vm, NOW)[0]["has_memory"] is True


def test_quiesce_is_refused_when_vmware_tools_do_not_run(application, esxi):
    esxi.vm.guest.toolsRunningStatus = "guestToolsNotRunning"
    with pytest.raises(InvalidRequest, match="VMware Tools"):
        create(application, quiesce=True)
    assert esxi.vm.created == []  # ESXi was never asked
    assert any(e[0] == "vm_snapshot_failed" for e in audit_events())


def test_quiesce_works_with_tools_and_is_left_out_for_a_vm_that_is_off(
    application, esxi
):
    create(application, quiesce=True)
    assert esxi.vm.created[0]["quiesce"] is True

    esxi.vm.runtime.powerState = "poweredOff"
    esxi.vm.guest.toolsRunningStatus = "guestToolsNotRunning"
    result = create(application, name="off", quiesce=True)
    assert esxi.vm.created[1]["quiesce"] is False
    assert "nothing to quiesce" in result["warnings"][0]
    result = create(application, name="off2", memory=True)
    assert (
        esxi.vm.created[2]["memory"] is False and "no memory" in result["warnings"][0]
    )


def test_memory_and_quiesce_together_are_refused(application, esxi):
    with pytest.raises(InvalidRequest, match="can not be combined"):
        create(application, memory=True, quiesce=True)


@pytest.mark.parametrize(
    ("name", "keep", "reason"),
    [
        ("", None, "needs a name"),
        ("   ", None, "needs a name"),
        ("a\nb", None, "control characters"),
        ("x" * 81, None, "at most 80"),
        ("ok", 0, "from 1 to 365"),
        ("ok", 366, "from 1 to 365"),
        ("ok", True, "from 1 to 365"),
    ],
)
def test_bad_input_is_refused_before_esxi_is_asked(
    application, esxi, name, keep, reason
):
    with pytest.raises(InvalidRequest, match=reason):
        create(application, name=name, keep_days=keep)
    esxi.connection.get_vm.assert_not_called()


def test_a_gns3_node_is_refused_with_a_clear_sentence(application, esxi):
    with pytest.raises(InvalidRequest) as caught:
        vm_snapshots.create_snapshot(application, "R1", "x", actor="alice")
    assert "GNS3 device" in str(caught.value) and "only ESXi virtual machines" in str(
        caught.value
    )
    with pytest.raises(NotFound):
        vm_snapshots.create_snapshot(application, "nope", "x", actor="alice")


def test_a_vm_missing_on_the_host_is_not_found(application, esxi):
    esxi.connection.get_vm.side_effect = lambda name: None
    with pytest.raises(NotFound, match="not found on ESXi"):
        create(application)


def test_a_fault_that_refuses_the_task_becomes_a_sentence(application, esxi):
    esxi.vm.create_error = InvalidState(
        "The operation is not allowed in the current state of /vmfs/volumes/ds1/VM1/VM1.vmx"
    )
    with pytest.raises(SnapshotError) as caught:
        create(application)
    text = str(caught.value)
    assert "refused" in text and "state that does not allow this" in text
    assert "vmfs" not in text and "Traceback" not in text and ".vmx" not in text


def test_a_failed_task_becomes_a_sentence_and_is_audited(application, esxi):
    esxi.vm.create_task_error = NoDiskSpace(
        "no space on [datastore1] VM1/VM1-000001.vmdk"
    )
    with pytest.raises(SnapshotError, match="no space left") as caught:
        create(application, name="big")
    assert "datastore1" not in str(caught.value)
    event, user, detail = audit_events()[-1]
    assert (event, user) == ("vm_snapshot_failed", "alice")
    assert "VM1" in detail and "'big'" in detail and "datastore1" not in detail


def test_an_unknown_fault_shows_its_message_without_paths(application, esxi):
    esxi.vm.create_task_error = WeirdFault(
        "bad thing at [ds] a/b.vmx and /vmfs/volumes/x/y/z.vmdk done"
    )
    with pytest.raises(SnapshotError) as caught:
        create(application)
    text = str(caught.value)
    assert text.startswith(
        "Creating the snapshot 'before' of 'VM1' failed: ESXi reported:"
    )
    assert "a/b.vmx" not in text and "/vmfs" not in text


def test_a_real_pyvmomi_fault_is_explained():
    from pyVmomi import vim

    fault = vim.fault.InvalidState()
    assert "does not allow this" in vm_snapshots.explain_fault(fault)
    assert vm_snapshots.is_vsphere_fault(fault)
    assert "datastore has no space" in vm_snapshots.explain_fault(
        vim.fault.NoDiskSpace()
    )
    assert not vm_snapshots.is_vsphere_fault(ValueError("x"))


def test_a_success_is_written_to_the_audit_log_with_user_node_and_name(
    application, esxi
):
    create(application, name="with all", memory=True, keep_days=2)
    event, user, detail = audit_events()[-1]
    assert (event, user) == ("vm_snapshot_created", "alice")
    assert detail == "VM1: 'with all' (with memory, expires 2026-12-08T12:00:00Z)"


def test_waiting_for_a_task_has_a_bound():
    clock = iter(range(0, 10_000, 100))
    slow = FakeTask(state="running")
    with pytest.raises(SnapshotError, match="has not finished within 1 minutes"):
        vm_snapshots.wait_for_task(
            slow,
            "Creating",
            timeout=60,
            sleep=lambda s: None,
            clock=lambda: next(clock),
        )


def test_a_task_that_succeeds_later_returns_its_result():
    states = iter(["running", "running", "success"])

    class Task:
        @property
        def info(self):
            return SimpleNamespace(
                state=next(states), result="done", error=None, progress=40
            )

    slept = []
    progress = []
    assert (
        vm_snapshots.wait_for_task(
            Task(), "x", sleep=slept.append, on_progress=progress.append
        )
        == "done"
    )
    assert len(slept) == 2 and progress == [40, 40]


# ---- revert ----


def _revert_vm(esxi, power="poweredOff"):
    vm = esxi.vm
    vm.runtime.powerState = "poweredOn"
    vm.add(tree_node(vm, 5, "known good", days_ago(1)), current=True)
    vm.power_after_revert = power
    return vm


def test_a_revert_returns_the_power_state_esxi_restored(application, esxi):
    _revert_vm(esxi, "poweredOff")
    result = vm_snapshots.revert_snapshot(application, "VM1", "5", actor="alice")
    assert result["power_state"] == "poweredOff" and result["name"] == "known good"
    assert esxi.vm.roots[0].snapshot.reverted == 1
    assert audit_events()[-1] == (
        "vm_snapshot_reverted",
        "alice",
        "VM1: 'known good' (now poweredOff)",
    )

    _revert_vm(esxi, "poweredOn")
    assert (
        vm_snapshots.revert_snapshot(application, "VM1", "5", actor="alice")[
            "power_state"
        ]
        == "poweredOn"
    )


def test_a_revert_with_matching_network_adapters_has_no_warning(application, esxi):
    _revert_vm(esxi)
    result = vm_snapshots.revert_snapshot(application, "VM1", "5", actor="alice")
    assert result["warnings"] == [] and result["verify_suggested"] is False


def test_a_revert_that_changes_the_adapters_warns_about_the_mismatch(application, esxi):
    _revert_vm(esxi)
    # the snapshot is older than the interface "eth0": the VM has no adapter on VM1_eth0 any more, but an old extra one
    esxi.connection.get_vm_network_names.return_value = ["VM1_eth7"]
    result = vm_snapshots.revert_snapshot(application, "VM1", "5", actor="alice")
    [warning] = result["warnings"]
    assert "VM1_eth0" in warning and "VM1_eth7" in warning and "health check" in warning
    assert result["verify_suggested"] is True


def test_an_extra_adapter_after_a_revert_is_a_mismatch_too(application, esxi):
    _revert_vm(esxi)
    esxi.connection.get_vm_network_names.return_value = ["VM1_eth0", "VM1_eth1"]
    [warning] = vm_snapshots.revert_snapshot(application, "VM1", "5", actor="alice")[
        "warnings"
    ]
    assert "VM1_eth1" in warning and "no interface of the topology" in warning


def test_when_the_adapters_cannot_be_read_the_revert_still_succeeds_with_a_warning(
    application, esxi
):
    _revert_vm(esxi)
    esxi.connection.get_vm_network_names.side_effect = RuntimeError("gone")
    result = vm_snapshots.revert_snapshot(application, "VM1", "5", actor="alice")
    assert "could not be compared" in result["warnings"][0]


def test_reverting_to_a_snapshot_that_does_not_exist_is_a_404_sentence(
    application, esxi
):
    with pytest.raises(NotFound, match="no snapshot with the id '9'"):
        vm_snapshots.revert_snapshot(application, "VM1", "9", actor="alice")
    assert audit_events()[-1][0] == "vm_snapshot_failed"


def test_a_refused_revert_is_a_sentence(application, esxi):
    _revert_vm(esxi)
    node = esxi.vm.roots[0]
    node.snapshot.RevertToSnapshot_Task = MagicMock(side_effect=InvalidState())
    with pytest.raises(
        SnapshotError, match="Reverting 'VM1' to 'known good' was refused"
    ):
        vm_snapshots.revert_snapshot(application, "VM1", "5", actor="alice")


# ---- delete ----


def _chain(esxi):
    vm = esxi.vm
    a = vm.add(tree_node(vm, 1, "a", days_ago(3)))
    b = vm.add(tree_node(vm, 2, "b", days_ago(2)), parent=a)
    vm.add(tree_node(vm, 3, "c", days_ago(1)), parent=b, current=True)
    return a, b


def test_a_delete_keeps_the_children_by_default(application, esxi):
    _a, b = _chain(esxi)
    result = vm_snapshots.delete_snapshot(application, "VM1", "2", actor="alice")
    assert b.snapshot.removed == [{"removeChildren": False, "consolidate": True}]
    assert result["kept_children"] == 1 and result["removed"] == 1
    assert [r["id"] for r in vm_snapshots.flatten(esxi.vm, NOW)] == ["1", "3"]
    assert audit_events()[-1] == ("vm_snapshot_deleted", "alice", "VM1: 'b'")


def test_a_delete_can_remove_the_children_too(application, esxi):
    _a, b = _chain(esxi)
    result = vm_snapshots.delete_snapshot(
        application, "VM1", "2", remove_children=True, actor="alice"
    )
    assert b.snapshot.removed == [{"removeChildren": True, "consolidate": True}]
    assert result["removed"] == 2 and result["kept_children"] == 0
    assert [r["id"] for r in vm_snapshots.flatten(esxi.vm, NOW)] == ["1"]
    assert "1 child" in audit_events()[-1][2]


def test_a_refused_delete_is_a_sentence_and_audited(application, esxi):
    a, _b = _chain(esxi)
    a.snapshot.fail_remove = InvalidState()
    with pytest.raises(SnapshotError, match="was refused"):
        vm_snapshots.delete_snapshot(application, "VM1", "1", actor="alice")
    assert audit_events()[-1][0] == "vm_snapshot_failed"


# ---- the group snapshot ----


def _three_vms(application):
    nodes = {
        name: SimpleNamespace(name=name, env=env, image="debian", interfaces={})
        for name, env in (
            ("A", "ON_ESXI"),
            ("G1", "ON_GNS3"),
            ("B", "ON_ESXI"),
            ("C", "ON_ESXI"),
        )
    }
    from src.graph.environment import Environment

    for node in nodes.values():
        node.env = Environment[node.env]
    application.state.graph = SimpleNamespace(nodes=nodes, edges=[])
    vms = {name: FakeVM(name) for name in "ABC"}
    connection = MagicMock()
    connection.get_vm.side_effect = lambda name: vms.get(name)
    connection.get_vm_network_names.return_value = []
    application.state.esxi_connection = connection
    return vms


def test_a_group_snapshot_goes_through_every_esxi_vm_in_order_and_skips_gns3(
    application,
):
    vms = _three_vms(application)
    results = vm_snapshots.group_snapshot(
        application, "nightly", actor="alice", now=NOW
    )
    assert [(r["node"], r["status"]) for r in results] == [
        ("A", "ok"),
        ("B", "ok"),
        ("C", "ok"),
    ]
    assert all(vm.created[0]["name"] == "nightly" for vm in vms.values())
    assert audit_events()[-1][0] == "vm_snapshot_group_finished"


def test_a_group_snapshot_goes_on_after_a_vm_fails(application):
    vms = _three_vms(application)
    vms["A"].create_task_error = NoDiskSpace()
    progress = []
    results = vm_snapshots.group_snapshot(
        application,
        "nightly",
        actor="alice",
        on_result=lambda r, n: progress.append((len(r), n)),
    )
    assert [(r["node"], r["status"]) for r in results] == [
        ("A", "error"),
        ("B", "ok"),
        ("C", "ok"),
    ]
    assert "no space left" in results[0]["error"]
    assert vms["B"].created and vms["C"].created
    assert progress == [(1, 3), (2, 3), (3, 3)]


def test_a_group_snapshot_survives_a_vm_missing_on_the_host_and_a_dead_connection(
    application,
):
    vms = _three_vms(application)
    del vms["B"]
    vms["C"].create_error = ConnectionError("no route to /vmfs/x")
    results = vm_snapshots.group_snapshot(application, "nightly", actor="alice")
    assert [r["status"] for r in results] == ["ok", "error", "error"]
    assert "not found on ESXi" in results[1]["error"]
    assert (
        "could not be reached" in results[2]["error"]
        and "/vmfs" not in results[2]["error"]
    )


def test_a_group_snapshot_with_quiesce_reports_the_vm_without_tools_and_does_the_rest(
    application,
):
    vms = _three_vms(application)
    vms["B"].guest.toolsRunningStatus = "guestToolsNotRunning"
    results = vm_snapshots.group_snapshot(application, "q", quiesce=True, actor="alice")
    assert [r["status"] for r in results] == ["ok", "error", "ok"]
    assert "VMware Tools" in results[1]["error"]


def test_a_group_snapshot_with_bad_input_does_nothing(application):
    vms = _three_vms(application)
    with pytest.raises(InvalidRequest):
        vm_snapshots.group_snapshot(application, " ", actor="alice")
    assert not any(vm.created for vm in vms.values())


def test_a_topology_without_esxi_vms_has_nothing_to_snapshot(application):
    application.state.graph = SimpleNamespace(nodes={}, edges=[])
    with pytest.raises(InvalidRequest, match="no ESXi VM"):
        vm_snapshots.group_snapshot(application, "x", actor="alice")


# ---- expiry: the sweep removes ONLY marked snapshots whose time has passed ----


def _mixed_vm(esxi):
    vm = esxi.vm
    vm.add(
        tree_node(vm, 1, "made in vSphere", days_ago(400), "old, but nobody marked it")
    )
    vm.add(tree_node(vm, 2, "expired", days_ago(30), "mine\n" + marker(days_ago(1))))
    vm.add(tree_node(vm, 3, "not yet", days_ago(5), marker(NOW + timedelta(days=2))))
    vm.add(
        tree_node(
            vm,
            4,
            "marker not last",
            days_ago(30),
            marker(days_ago(3)) + "\nand then more text",
        )
    )
    vm.add(
        tree_node(
            vm, 5, "marker unreadable", days_ago(30), "[ginnungagap-expires=soon]"
        )
    )
    vm.add(
        tree_node(
            vm,
            6,
            "marker in a sentence",
            days_ago(30),
            "remove after " + marker(days_ago(3)),
        )
    )
    vm.add(
        tree_node(
            vm,
            7,
            "marker invalid day",
            days_ago(30),
            "[ginnungagap-expires=2026-02-31T00:00:00Z]",
        )
    )
    vm.add(
        tree_node(
            vm, 8, "other tool's marker", days_ago(30), "[expires=2020-01-01T00:00:00Z]"
        )
    )
    return vm


def test_only_the_marked_and_expired_snapshot_is_in_the_expired_list(application, esxi):
    _mixed_vm(esxi)
    assert [r["name"] for r in vm_snapshots.expired_rows(esxi.vm, NOW)] == ["expired"]


def test_the_sweep_removes_only_the_marked_expired_snapshot_and_audits_it(
    application, esxi
):
    vm = _mixed_vm(esxi)
    result = vm_snapshots.sweep_expired(application, NOW)
    assert [r["name"] for r in result["removed"]] == ["expired"] and result[
        "errors"
    ] == []
    left = [r["name"] for r in vm_snapshots.flatten(vm, NOW)]
    assert left == [
        "made in vSphere",
        "not yet",
        "marker not last",
        "marker unreadable",
        "marker in a sentence",
        "marker invalid day",
        "other tool's marker",
    ]
    events = [e for e in audit_events() if e[0] == "vm_snapshot_expired_removed"]
    assert len(events) == 1 and events[0][1] == "system"
    assert "VM1: 'expired'" in events[0][2] and "2026-12-05T12:00:00Z" in events[0][2]
    assert not any(
        e[0] == "vm_snapshot_expired_removed" and "vSphere" in e[2]
        for e in audit_events()
    )


def test_a_snapshot_that_expires_later_is_removed_once_its_time_has_come(
    application, esxi
):
    _mixed_vm(esxi)
    later = NOW + timedelta(days=3)
    result = vm_snapshots.sweep_expired(application, later)
    assert sorted(r["name"] for r in result["removed"]) == ["expired", "not yet"]
    assert len(vm_snapshots.flatten(esxi.vm, later)) == 6


def test_the_sweep_removes_several_in_a_chain_and_keeps_an_unexpired_child(
    application, esxi
):
    vm = esxi.vm
    root = vm.add(tree_node(vm, 1, "root", days_ago(9), marker(days_ago(2))))
    mid = vm.add(tree_node(vm, 2, "mid", days_ago(8), marker(days_ago(1))), parent=root)
    vm.add(
        tree_node(vm, 3, "keeper", days_ago(7), marker(NOW + timedelta(days=9))),
        parent=mid,
    )
    result = vm_snapshots.sweep_expired(application, NOW)
    assert [r["name"] for r in result["removed"]] == ["root", "mid"]
    assert [r["name"] for r in vm_snapshots.flatten(vm, NOW)] == ["keeper"]


def test_the_sweep_reports_a_failed_removal_and_still_does_the_others(
    application, esxi
):
    vm = esxi.vm
    stuck = vm.add(tree_node(vm, 1, "stuck", days_ago(9), marker(days_ago(2))))
    vm.add(tree_node(vm, 2, "fine", days_ago(9), marker(days_ago(2))))
    stuck.snapshot.fail_remove = InvalidState()
    result = vm_snapshots.sweep_expired(application, NOW)
    assert [r["name"] for r in result["removed"]] == ["fine"]
    assert len(result["errors"]) == 1 and "'stuck'" in result["errors"][0]
    assert [r["name"] for r in vm_snapshots.flatten(vm, NOW)] == ["stuck"]


def test_the_sweep_skips_a_vm_with_a_snapshot_action_running_and_survives_a_dead_host(
    application, esxi
):
    _mixed_vm(esxi)
    vm_snapshots.reserve(["VM1"], "someone")
    assert vm_snapshots.sweep_expired(application, NOW) == {"removed": [], "errors": []}
    vm_snapshots.release(["VM1"], "someone")

    esxi.connection.get_vm.side_effect = ConnectionError("host is down")
    result = vm_snapshots.sweep_expired(application, NOW)
    assert (
        result["removed"] == []
        and "VM1: ESXi could not be reached" in result["errors"][0]
    )
    assert not vm_snapshots.is_reserved("VM1")


def test_the_sweep_leaves_a_vm_that_is_gone_from_the_host_alone(application, esxi):
    esxi.connection.get_vm.side_effect = lambda name: None
    assert vm_snapshots.sweep_expired(application, NOW) == {"removed": [], "errors": []}


# ---- the reservation of a VM ----


def test_a_vm_can_only_be_claimed_by_one_action_at_a_time():
    vm_snapshots.reserve(["A", "B"], "job1")
    with pytest.raises(vm_snapshots.Busy, match="'B' already has"):
        vm_snapshots.reserve(["C", "B"], "job2")
    assert not vm_snapshots.is_reserved("C")  # all or nothing
    vm_snapshots.release(["A", "B"], "someone else")  # not the owner: nothing happens
    assert vm_snapshots.is_reserved("A")
    vm_snapshots.release(["A", "B"], "job1")
    assert not vm_snapshots.is_reserved("A")


def test_the_audit_lines_are_valid_json_with_the_event_names_the_admin_panel_lists(
    application, esxi
):
    create(application)
    names = audit_log.event_names()
    assert "vm_snapshot_created" in names
    path = audit_log._path()
    assert all(json.loads(line)["event"] for line in path.read_text().splitlines())


def test_a_task_with_an_unknown_state_ends_the_wait_at_once():
    class Task:
        info = SimpleNamespace(state="<MagicMock name='x'>", progress=None)

    with pytest.raises(vm_snapshots.SnapshotError, match="unknown task state"):
        vm_snapshots.wait_for_task(
            Task(), "Creating the snapshot", sleep=lambda _: None
        )
