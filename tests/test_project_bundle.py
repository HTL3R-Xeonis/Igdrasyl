"""
Tests app/project_bundle.py against a fake TopologyBackend, same
reasoning as test_topology_write.py - a real TopologyBackend opens a
real pyvmomi/GNS3 session. build_export/apply_import's own zip
handling is real (not mocked) - only the live deploy itself is faked.
"""

from __future__ import annotations

import io
import json
import zipfile
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest
import requests
import yaml
from src.settings import Settings

from app import project_bundle

_FIXTURE_TOPOLOGY = Path(__file__).parent / "fixtures" / "topology.yaml"


def _make_bundle(
    *,
    format_version=1,
    esxi_ip=None,
    esxi_vm_name=None,
    omit=(),
    drawings=None,
    layout=None,
    labels=None,
    auto_config_push=False,
    topology_text=None,
) -> bytes:
    manifest = {
        "format_version": format_version,
        "project_name": "test",
        "exported_at": "now",
        "auto_config_push": auto_config_push,
    }
    settings = {
        "esxi": {
            "ip": esxi_ip if esxi_ip is not None else Settings.ESXI.IP,
            "gns3_vm_name": esxi_vm_name
            if esxi_vm_name is not None
            else Settings.ESXI.GNS3_VM_NAME,
        },
        "gns3": {"username": Settings.GNS3.USERNAME, "port": Settings.GNS3.PORT},
    }
    members = {
        "manifest.json": json.dumps(manifest),
        "topology.yaml": topology_text
        if topology_text is not None
        else _FIXTURE_TOPOLOGY.read_text(),
        "settings.yml": yaml.safe_dump(settings),
        "configs.json": json.dumps({"devices": {"R1": ["show version"]}}),
    }
    # drawings.json/layout.json are deliberately optional - a bundle
    # exported before they existed won't have them, and that's not a
    # validation failure (see apply_import) - only add one here when a
    # test asks for it.
    if drawings is not None:
        members["drawings.json"] = json.dumps({"drawings": drawings})
    if layout is not None:
        members["layout.json"] = json.dumps({"layout": layout})
    if labels is not None:
        members["labels.json"] = json.dumps({"labels": labels})
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        for name, content in members.items():
            if name in omit:
                continue
            zf.writestr(name, content)
    return buf.getvalue()


class _FakeBackend:
    def __init__(self):
        self.calls: list[tuple] = []

    def deploy_topology(self, topology_file, topology_yaml_text):
        self.calls.append(("deploy_topology", topology_file, topology_yaml_text))
        Path(topology_file).write_text(topology_yaml_text)


def test_build_export_produces_expected_zip_members(
    app_state, temp_topology_file, tmp_path, monkeypatch
):
    monkeypatch.setenv("TOPOLOGYOPERATOR_LAYOUT_FILE", str(tmp_path / "layout.json"))
    app_state.last_config_push = {"R1": ["show version"]}
    app_state.last_drawings = [
        {"id": 1, "type": "text", "x1": 10, "y1": 20, "text": "hi"}
    ]

    data = project_bundle.build_export(_app())

    zf = zipfile.ZipFile(io.BytesIO(data))
    assert set(zf.namelist()) == {
        "manifest.json",
        "topology.yaml",
        "settings.yml",
        "configs.json",
        "drawings.json",
        "layout.json",
        "labels.json",
        "notes.json",
    }

    manifest = json.loads(zf.read("manifest.json"))
    assert manifest["format_version"] == 1
    assert manifest["project_name"] == app_state.project_name

    assert zf.read("topology.yaml").decode() == temp_topology_file.read_text()

    configs = json.loads(zf.read("configs.json"))
    assert configs == {"devices": {"R1": ["show version"]}}

    settings = yaml.safe_load(zf.read("settings.yml"))
    assert settings["esxi"]["ip"] == Settings.ESXI.IP
    assert settings["esxi"]["gns3_vm_name"] == Settings.ESXI.GNS3_VM_NAME

    # A live export always starts a bundle with auto_config_push off -
    # opting a specific bundle in is a manual manifest.json edit (or set
    # when building one by hand), not something export ever infers.
    assert manifest["auto_config_push"] is False

    drawings = json.loads(zf.read("drawings.json"))
    assert drawings == {"drawings": app_state.last_drawings}

    # No prior drag in this test, so every node falls back to a computed
    # default position (see app/layout.py's load_layout) - just assert
    # every node got one, not any specific coordinates.
    layout = json.loads(zf.read("layout.json"))["layout"]
    assert set(layout) == set(app_state.graph.nodes)


def _app():
    import app.main as main_module

    return main_module.app


def test_apply_import_happy_path_deploys_and_reloads_graph(
    app_state, temp_topology_file
):
    fake = _FakeBackend()
    app_state.topology_backend = fake
    bundle = _make_bundle()

    result = project_bundle.apply_import(_app(), bundle)

    assert fake.calls[0][0] == "deploy_topology"
    assert fake.calls[0][1] == str(temp_topology_file)
    assert result["manifest"]["format_version"] == 1
    assert result["configs"] == {"R1": ["show version"]}
    assert "R1" in app_state.graph.nodes
    # No drawings.json in this bundle (pre-existing helper default) -
    # backward-compatible with bundles exported before drawings existed.
    assert result["drawings"] == []
    assert app_state.last_drawings == []
    assert result["auto_config_push"] is False


def test_apply_import_surfaces_auto_config_push_from_the_manifest(
    app_state, temp_topology_file
):
    app_state.topology_backend = _FakeBackend()
    bundle = _make_bundle(auto_config_push=True)

    result = project_bundle.apply_import(_app(), bundle)

    assert result["auto_config_push"] is True


def test_apply_import_defaults_auto_config_push_false_for_older_bundles(
    app_state, temp_topology_file
):
    """A bundle built before this field existed has no manifest key at all - must default to False, never crash."""
    app_state.topology_backend = _FakeBackend()
    bundle = _make_bundle()
    zf_in = zipfile.ZipFile(io.BytesIO(bundle))
    manifest = json.loads(zf_in.read("manifest.json"))
    del manifest["auto_config_push"]
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf_out:
        for name in zf_in.namelist():
            content = (
                json.dumps(manifest) if name == "manifest.json" else zf_in.read(name)
            )
            zf_out.writestr(name, content)

    result = project_bundle.apply_import(_app(), buf.getvalue())

    assert result["auto_config_push"] is False


def test_apply_import_restores_bundled_drawings(app_state, temp_topology_file):
    app_state.topology_backend = _FakeBackend()
    bundled_drawings = [{"id": 1, "type": "text", "x1": 5, "y1": 5, "text": "hi"}]
    bundle = _make_bundle(drawings=bundled_drawings)

    result = project_bundle.apply_import(_app(), bundle)

    assert result["drawings"] == bundled_drawings
    assert app_state.last_drawings == bundled_drawings


def test_apply_import_restores_bundled_layout(
    app_state, temp_topology_file, tmp_path, monkeypatch
):
    monkeypatch.setenv("TOPOLOGYOPERATOR_LAYOUT_FILE", str(tmp_path / "layout.json"))
    app_state.topology_backend = _FakeBackend()
    bundle = _make_bundle(layout={"R1": {"x": 42, "y": 84}, "GHOST": {"x": 1, "y": 2}})

    project_bundle.apply_import(_app(), bundle)

    from app.layout import load_layout

    saved = load_layout(app_state.graph.nodes)
    assert saved["R1"] == {"x": 42, "y": 84}
    # GHOST isn't a real node (post-deploy graph), so it's dropped rather
    # than saved as a position pointing at nothing.
    assert "GHOST" not in saved


def test_build_export_carries_the_moved_labels_of_existing_nodes_only(
    app_state, temp_topology_file, tmp_path, monkeypatch
):
    monkeypatch.setenv("TOPOLOGYOPERATOR_LAYOUT_FILE", str(tmp_path / "layout.json"))
    from app import label_layout

    label_layout.save_changes(
        {
            "R1|Gi0/0": {"dx": 5, "dy": 6},
            "R1|": {"dx": 1, "dy": 2},
            "GONE|": {"dx": 9, "dy": 9},
        }
    )

    data = project_bundle.build_export(_app())

    labels = json.loads(zipfile.ZipFile(io.BytesIO(data)).read("labels.json"))["labels"]
    assert labels == {"R1|Gi0/0": {"dx": 5.0, "dy": 6.0}, "R1|": {"dx": 1.0, "dy": 2.0}}


def test_apply_import_restores_bundled_labels_and_replaces_stale_ones(
    app_state, temp_topology_file, tmp_path, monkeypatch
):
    monkeypatch.setenv("TOPOLOGYOPERATOR_LAYOUT_FILE", str(tmp_path / "layout.json"))
    from app import label_layout

    # left over from an earlier project that reused the name R1
    label_layout.save_changes({"R1|Gi9/9": {"dx": 70, "dy": 70}})
    app_state.topology_backend = _FakeBackend()
    bundle = _make_bundle(
        labels={
            "R1|Gi0/0": {"dx": 12, "dy": -8},
            "GHOST|Gi0/0": {"dx": 1, "dy": 2},
            "R1|Gi0/1": {"dx": "not a number"},
        }
    )

    project_bundle.apply_import(_app(), bundle)

    # the bundle's usable entries replace everything; a ghost node and a broken entry are dropped
    assert label_layout.load() == {"R1|Gi0/0": {"dx": 12.0, "dy": -8.0}}


def test_a_bundle_without_labels_clears_the_saved_ones(
    app_state, temp_topology_file, tmp_path, monkeypatch
):
    monkeypatch.setenv("TOPOLOGYOPERATOR_LAYOUT_FILE", str(tmp_path / "layout.json"))
    from app import label_layout

    label_layout.save_changes({"R1|": {"dx": 3, "dy": 3}})
    app_state.topology_backend = _FakeBackend()

    project_bundle.apply_import(_app(), _make_bundle())

    assert label_layout.load() == {}


def test_apply_import_rejects_invalid_labels_json(app_state, temp_topology_file):
    app_state.topology_backend = _FakeBackend()
    bundle = _make_bundle()
    with zipfile.ZipFile(io.BytesIO(bundle)) as source:
        members = {n: source.read(n) for n in source.namelist()}
    members["labels.json"] = b"{nope"
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        for name, content in members.items():
            zf.writestr(name, content)

    with pytest.raises(project_bundle.BundleValidationError, match="labels.json"):
        project_bundle.apply_import(_app(), buf.getvalue())


def test_apply_import_re_resolves_a_project_id_the_deploy_changed(
    app_state, temp_topology_file
):
    """
    Real bug found live: a non-incremental deploy deleted and recreated
    the whole GNS3 project under a new id, but the already-running
    server kept using the old one (cached at startup) - every GNS3 call
    404ed until the process was manually restarted. apply_import must
    re-resolve project_id after every deploy so that doesn't happen.
    """
    app_state.topology_backend = _FakeBackend()
    app_state.gns3_vm_ip = "10.20.20.231"
    app_state.project_id = "stale-id"
    bundle = _make_bundle()

    with patch(
        "app.project_bundle.resolve_project_id", return_value="fresh-id"
    ) as fake_resolve:
        project_bundle.apply_import(_app(), bundle)

    fake_resolve.assert_called_once_with("10.20.20.231", app_state.project_name)
    assert app_state.project_id == "fresh-id"


def test_apply_import_keeps_old_project_id_when_gns3_unreachable(
    app_state, temp_topology_file
):
    app_state.topology_backend = _FakeBackend()
    app_state.gns3_vm_ip = "10.20.20.231"
    app_state.project_id = "stale-id"
    bundle = _make_bundle()

    with patch(
        "app.project_bundle.resolve_project_id", side_effect=requests.ConnectionError()
    ):
        project_bundle.apply_import(_app(), bundle)

    assert app_state.project_id == "stale-id"


def test_apply_import_clears_a_stale_startup_warning_once_the_project_resolves(
    app_state, temp_topology_file
):
    """
    Real bug found live: startup_warning is set once in lifespan (e.g.
    "no GNS3 project named X yet") and never revisited elsewhere, so
    /health's warning field - and the frontend's warning banner - stayed
    stuck showing that stale message forever, even after a real import
    successfully created the project it was complaining didn't exist.
    """
    app_state.topology_backend = _FakeBackend()
    app_state.gns3_vm_ip = "10.20.20.231"
    app_state.startup_warning = (
        "No GNS3 project named 'x' - has this topology actually been deployed?"
    )
    bundle = _make_bundle()

    with patch("app.project_bundle.resolve_project_id", return_value="fresh-id"):
        project_bundle.apply_import(_app(), bundle)

    assert app_state.startup_warning is None


def test_apply_import_keeps_the_warning_when_project_still_cannot_be_resolved(
    app_state, temp_topology_file
):
    app_state.topology_backend = _FakeBackend()
    app_state.gns3_vm_ip = "10.20.20.231"
    app_state.startup_warning = "some pre-existing warning"
    bundle = _make_bundle()

    with patch("app.project_bundle.resolve_project_id", return_value=None):
        project_bundle.apply_import(_app(), bundle)

    assert app_state.startup_warning == "some pre-existing warning"


def test_apply_import_rejects_mismatched_esxi_target(app_state, temp_topology_file):
    app_state.topology_backend = MagicMock()
    bundle = _make_bundle(esxi_ip="9.9.9.9")

    with pytest.raises(project_bundle.BundleValidationError, match="9.9.9.9"):
        project_bundle.apply_import(_app(), bundle)

    app_state.topology_backend.deploy_topology.assert_not_called()


def test_apply_import_rejects_malformed_zip(app_state, temp_topology_file):
    with pytest.raises(project_bundle.BundleValidationError, match="not a valid"):
        project_bundle.apply_import(_app(), b"not a zip file at all")


def test_apply_import_rejects_missing_member(app_state, temp_topology_file):
    bundle = _make_bundle(omit=("configs.json",))

    with pytest.raises(project_bundle.BundleValidationError, match="configs.json"):
        project_bundle.apply_import(_app(), bundle)


def test_apply_import_rejects_unsupported_format_version(app_state, temp_topology_file):
    bundle = _make_bundle(format_version=99)

    with pytest.raises(project_bundle.BundleValidationError, match="99"):
        project_bundle.apply_import(_app(), bundle)


def test_apply_import_propagates_deploy_failure_and_leaves_file_untouched(
    app_state, temp_topology_file
):
    fake = MagicMock()
    fake.deploy_topology.side_effect = RuntimeError("deploy failed")
    app_state.topology_backend = fake
    original_content = temp_topology_file.read_text()
    bundle = _make_bundle()

    with pytest.raises(RuntimeError, match="deploy failed"):
        project_bundle.apply_import(_app(), bundle)

    assert temp_topology_file.read_text() == original_content


def test_design_export_carries_configs_and_the_auto_push_switch():
    import io
    import json
    import zipfile

    from app import design, project_bundle

    state = design.new_state()
    plain = project_bundle.build_design_export(state, "Lab")
    with zipfile.ZipFile(io.BytesIO(plain)) as zf:
        assert json.loads(zf.read("manifest.json"))["auto_config_push"] is False
        assert json.loads(zf.read("configs.json")) == {"devices": {}}

    pushed = project_bundle.build_design_export(
        state, "Lab", configs={"R1": ["show version"]}, auto_config_push=True
    )
    with zipfile.ZipFile(io.BytesIO(pushed)) as zf:
        assert json.loads(zf.read("manifest.json"))["auto_config_push"] is True
        assert json.loads(zf.read("configs.json")) == {
            "devices": {"R1": ["show version"]}
        }

    # the switch without any configs would push nothing - it stays off
    empty = project_bundle.build_design_export(state, "Lab", {}, auto_config_push=True)
    with zipfile.ZipFile(io.BytesIO(empty)) as zf:
        assert json.loads(zf.read("manifest.json"))["auto_config_push"] is False


def test_design_export_carries_the_moved_labels_of_the_sketch():
    from app import design

    state = design.from_dict(
        {
            "nodes": [
                {
                    "name": "R1",
                    "role": "ROUTER",
                    "image": "VPCS",
                    "environment": "ON_GNS3",
                    "interfaces": {},
                }
            ],
            "links": [],
            "labels": {"R1|": {"dx": 4.0, "dy": 5.0}, "GONE|": {"dx": 1.0, "dy": 1.0}},
        }
    )

    data = project_bundle.build_design_export(state, "Lab")

    with zipfile.ZipFile(io.BytesIO(data)) as zf:
        assert json.loads(zf.read("labels.json")) == {
            "labels": {"R1|": {"dx": 4.0, "dy": 5.0}}
        }


def _topology_with_extra_interfaces() -> str:
    data = yaml.safe_load(_FIXTURE_TOPOLOGY.read_text())
    data["extra_interfaces"] = {"VM1": ["eth1", "eth2"]}
    return yaml.safe_dump(data, sort_keys=False)


def test_a_live_export_keeps_the_extra_interfaces_key_of_the_topology_file(
    app_state, temp_topology_file, tmp_path, monkeypatch
):
    monkeypatch.setenv("TOPOLOGYOPERATOR_LAYOUT_FILE", str(tmp_path / "layout.json"))
    temp_topology_file.write_text(_topology_with_extra_interfaces())

    exported = project_bundle.build_export(_app())

    with zipfile.ZipFile(io.BytesIO(exported)) as zf:
        assert zf.read("topology.yaml").decode() == temp_topology_file.read_text()
        assert yaml.safe_load(zf.read("topology.yaml"))["extra_interfaces"] == {
            "VM1": ["eth1", "eth2"]
        }


def test_importing_a_bundle_with_extra_interfaces_hands_the_file_on_unchanged(
    app_state, temp_topology_file
):
    fake = _FakeBackend()
    app_state.topology_backend = fake
    text = _topology_with_extra_interfaces()

    project_bundle.apply_import(_app(), _make_bundle(topology_text=text))

    assert fake.calls[0] == ("deploy_topology", str(temp_topology_file), text)
    interfaces = app_state.graph.nodes["VM1"].interfaces
    assert "eth1" in interfaces and interfaces["eth1"].neighbour is None


def test_export_then_import_keeps_the_extra_interfaces(
    app_state, temp_topology_file, tmp_path, monkeypatch
):
    monkeypatch.setenv("TOPOLOGYOPERATOR_LAYOUT_FILE", str(tmp_path / "layout.json"))
    temp_topology_file.write_text(_topology_with_extra_interfaces())
    exported = project_bundle.build_export(_app())

    temp_topology_file.write_text(
        _FIXTURE_TOPOLOGY.read_text()
    )  # another project was active
    app_state.topology_backend = _FakeBackend()
    project_bundle.apply_import(_app(), exported)

    assert yaml.safe_load(temp_topology_file.read_text())["extra_interfaces"] == {
        "VM1": ["eth1", "eth2"]
    }
    assert {"eth1", "eth2"} <= set(app_state.graph.nodes["VM1"].interfaces)


def test_a_design_export_carries_the_extra_interfaces_of_an_esxi_vm():
    from app import design

    state = design.from_dict(
        {
            "nodes": [
                {
                    "name": "VM1",
                    "role": "VM",
                    "image": "debian",
                    "environment": "ON_ESXI",
                    "interfaces": {"eth0": None, "eth1": None},
                }
            ],
            "links": [],
        }
    )

    data = project_bundle.build_design_export(state, "Lab")

    with zipfile.ZipFile(io.BytesIO(data)) as zf:
        topology = yaml.safe_load(zf.read("topology.yaml"))
    assert topology["extra_interfaces"] == {"VM1": ["eth0", "eth1"]}
    assert topology["edges"] == []
