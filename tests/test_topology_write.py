"""
Tests app/topology_write.py's endpoints against a fake TopologyBackend -
a real TopologyBackend opens a real pyvmomi/GNS3 session (see its own
module docstring), same reason app_state's esxi_connection is a
MagicMock rather than a real ESXiConnection. Each fake method mimics the
one thing these tests actually need to prove: the topology YAML file
ends up changed on disk and app.state.graph gets reloaded afterward -
whether the change is deploy-live-accurate is TopologyBuilder's own,
already-tested concern.
"""

from __future__ import annotations

from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest
import yaml
from src.settings import Settings

from app import topology_write


class _FakeBackend:
    def __init__(self):
        self.calls: list[tuple] = []

    def _read(self, topology_file):
        return yaml.safe_load(Path(topology_file).read_text())

    def _write(self, topology_file, data):
        Path(topology_file).write_text(yaml.safe_dump(data))

    def add_node(self, topology_file, name, role, image):
        self.calls.append(("add_node", topology_file, name, role, image))
        data = self._read(topology_file)
        data["nodes"].append({"names": [name], "role": role, "image": image})
        self._write(topology_file, data)

    def remove_node(self, topology_file, name):
        self.calls.append(("remove_node", topology_file, name))
        data = self._read(topology_file)
        data["nodes"] = [n for n in data["nodes"] if name not in n["names"]]
        data["edges"] = [e for e in data["edges"] if name not in (e[0], e[2])]
        self._write(topology_file, data)

    def add_link(self, topology_file, node1, if1, node2, if2):
        self.calls.append(("add_link", topology_file, node1, if1, node2, if2))
        data = self._read(topology_file)
        data.setdefault("edges", []).append([node1, if1, node2, if2])
        self._write(topology_file, data)

    def add_interface(self, topology_file, node, interface):
        """What the Builder does (its own tests cover the deploy): record the interface as `extra_interfaces` of the node."""
        self.calls.append(("add_interface", topology_file, node, interface))
        data = self._read(topology_file)
        extras = data.setdefault("extra_interfaces", {})
        used_by_a_link = any(
            node in (edge[0], edge[2]) for edge in data.get("edges", [])
        )
        # like the Builder: a VM with no interface at all has an implicit `eth0` that is not in the file; it is written out
        # together with the first extra interface, because the graph no longer adds it once another interface exists
        if node not in extras and not used_by_a_link and interface != "eth0":
            extras[node] = ["eth0"]
        extras.setdefault(node, []).append(interface)
        self._write(topology_file, data)

    def remove_interface(self, topology_file, node, interface):
        self.calls.append(("remove_interface", topology_file, node, interface))
        data = self._read(topology_file)
        extra = data.get("extra_interfaces", {})
        if interface not in extra.get(node, []):
            raise ValueError(f"{node} has no extra interface {interface}")
        extra[node].remove(interface)
        if not extra[node]:
            del extra[node]
        if not extra:
            data.pop("extra_interfaces", None)
        self._write(topology_file, data)

    def remove_link(self, topology_file, node1, node2, if1=None, if2=None):
        self.calls.append(
            ("remove_link", topology_file, node1, node2)
            + ((if1, if2) if if1 is not None or if2 is not None else ())
        )
        data = self._read(topology_file)

        def matches(edge):
            if (edge[0], edge[2]) == (node1, node2):
                near, far = edge[1], edge[3]
            elif (edge[0], edge[2]) == (node2, node1):
                near, far = edge[3], edge[1]
            else:
                return False
            return (if1 is None or near == if1) and (if2 is None or far == if2)

        data["edges"] = [e for e in data["edges"] if not matches(e)]
        self._write(topology_file, data)


@pytest.mark.parametrize(
    ("missing", "esxi_password", "gns3_password"),
    [
        ("ESXi", None, "fixture-gns3-password"),
        ("GNS3", "fixture-esxi-password", ""),
    ],
)
def test_live_changes_report_the_missing_password_before_building_the_backend(
    client,
    app_state,
    temp_topology_file,
    monkeypatch,
    missing,
    esxi_password,
    gns3_password,
):
    monkeypatch.setattr(app_state, "topology_backend", None, raising=False)
    monkeypatch.setattr(Settings.ESXI, "IP", "192.0.2.20")
    monkeypatch.setattr(Settings.ESXI, "PASSWORD", esxi_password)
    monkeypatch.setattr(Settings.GNS3, "PASSWORD", gns3_password)

    with (
        patch("app.topology_write.TopologyBackend") as backend,
        patch("app.topology_write.logger.error") as error,
    ):
        response = client.post(
            "/nodes", json={"name": "PC1", "role": "PC", "image": "VPCS"}
        )

    assert response.status_code == 502
    assert response.json()["detail"] == (
        f"{missing} password for host 192.0.2.20 is not set - enter it in the host "
        "profile (Host settings > Credentials). No connection attempted."
    )
    error.assert_called_once_with(response.json()["detail"])
    backend.assert_not_called()


def test_live_backend_passes_both_configured_passwords_and_reuses_the_client(
    client, app_state, monkeypatch
):
    monkeypatch.setattr(app_state, "topology_backend", None, raising=False)
    monkeypatch.setattr(Settings.ESXI, "PASSWORD", "fixture-esxi-password")
    monkeypatch.setattr(Settings.GNS3, "PASSWORD", "fixture-gns3-password")

    with patch("app.topology_write.TopologyBackend") as backend:
        assert topology_write.get_or_create_backend(client.app) is backend.return_value
        assert topology_write.get_or_create_backend(client.app) is backend.return_value

    backend.assert_called_once_with(
        Settings.ESXI.IP,
        Settings.ESXI.PORT,
        Settings.ESXI.USERNAME,
        "fixture-esxi-password",
        Settings.ESXI.GNS3_VM_NAME,
        Settings.GNS3.USERNAME,
        "fixture-gns3-password",
        Settings.GNS3.PORT,
    )


def test_add_node_calls_backend_and_reloads_graph(
    client, app_state, temp_topology_file
):
    fake = _FakeBackend()
    app_state.topology_backend = fake

    resp = client.post("/nodes", json={"name": "PC1", "role": "PC", "image": "VPCS"})

    assert resp.status_code == 200, resp.text
    assert fake.calls == [("add_node", str(temp_topology_file), "PC1", "PC", "VPCS")]
    assert "PC1" in app_state.graph.nodes


def test_add_node_value_error_maps_to_400(client, app_state, temp_topology_file):
    fake = MagicMock()
    fake.add_node.side_effect = ValueError("node 'R1' already exists")
    app_state.topology_backend = fake

    resp = client.post(
        "/nodes", json={"name": "R1", "role": "ROUTER", "image": "Cisco IOSv 15.6(1)T"}
    )

    assert resp.status_code == 400
    assert "already exists" in resp.json()["detail"]


def test_add_node_runtime_error_maps_to_502(client, app_state, temp_topology_file):
    fake = MagicMock()
    fake.add_node.side_effect = RuntimeError("deploy failed")
    app_state.topology_backend = fake

    resp = client.post("/nodes", json={"name": "PC1", "role": "PC", "image": "VPCS"})

    assert resp.status_code == 502


def test_a_failed_change_restores_the_topology_file_and_keeps_the_original_error(
    client, app_state, temp_topology_file
):
    before = temp_topology_file.read_text()
    fake = MagicMock()

    def touch_then_fail(*_args):
        temp_topology_file.write_text("half written")
        raise ValueError("deploy rejected")

    fake.add_node.side_effect = touch_then_fail
    app_state.topology_backend = fake

    resp = client.post("/nodes", json={"name": "PC1", "role": "PC", "image": "VPCS"})

    assert resp.status_code == 400 and "deploy rejected" in resp.json()["detail"]
    assert temp_topology_file.read_text() == before


def test_a_failed_restore_is_reported_not_hidden_behind_the_original_error(
    client, app_state, temp_topology_file
):
    fake = MagicMock()
    fake.add_node.side_effect = ValueError("deploy rejected")
    app_state.topology_backend = fake

    with patch("pathlib.Path.write_text", side_effect=OSError("disk full")):
        resp = client.post(
            "/nodes", json={"name": "PC1", "role": "PC", "image": "VPCS"}
        )

    assert resp.status_code == 502
    detail = resp.json()["detail"]
    assert "could not be restored" in detail and "disk full" in detail


def test_remove_node_calls_backend_and_reloads_graph(
    client, app_state, temp_topology_file
):
    fake = _FakeBackend()
    app_state.topology_backend = fake

    resp = client.delete("/nodes/SW1")

    assert resp.status_code == 200, resp.text
    assert fake.calls == [("remove_node", str(temp_topology_file), "SW1")]
    assert "SW1" not in app_state.graph.nodes
    assert "gi0/0" not in app_state.graph.nodes["R1"].interfaces


def test_remove_node_value_error_maps_to_404(client, app_state, temp_topology_file):
    fake = MagicMock()
    fake.remove_node.side_effect = ValueError("no node named 'GHOST'")
    app_state.topology_backend = fake

    resp = client.delete("/nodes/GHOST")

    assert resp.status_code == 404


def test_remove_node_runtime_error_maps_to_502(client, app_state, temp_topology_file):
    fake = MagicMock()
    fake.remove_node.side_effect = RuntimeError("delete failed")
    app_state.topology_backend = fake

    resp = client.delete("/nodes/SW1")

    assert resp.status_code == 502


def test_add_link_calls_backend_and_reloads_graph(
    client, app_state, temp_topology_file
):
    fake = _FakeBackend()
    app_state.topology_backend = fake

    resp = client.post(
        "/links",
        json={"node1": "VM1", "if1": "eth0", "node2": "SW1", "if2": "Ethernet1"},
    )

    assert resp.status_code == 200, resp.text
    assert fake.calls == [
        ("add_link", str(temp_topology_file), "VM1", "eth0", "SW1", "Ethernet1")
    ]
    assert app_state.graph.nodes["VM1"].interfaces["eth0"].neighbour.name == "SW1"


def test_add_link_value_error_maps_to_400(client, app_state, temp_topology_file):
    fake = MagicMock()
    fake.add_link.side_effect = ValueError("interface already in use")
    app_state.topology_backend = fake

    resp = client.post(
        "/links", json={"node1": "R1", "if1": "gi0/0", "node2": "VM1", "if2": "eth0"}
    )

    assert resp.status_code == 400


def test_add_link_runtime_error_maps_to_502(client, app_state, temp_topology_file):
    fake = MagicMock()
    fake.add_link.side_effect = RuntimeError("deploy failed")
    app_state.topology_backend = fake

    resp = client.post(
        "/links",
        json={"node1": "VM1", "if1": "eth0", "node2": "SW1", "if2": "Ethernet1"},
    )

    assert resp.status_code == 502


def test_remove_link_calls_backend_and_reloads_graph(
    client, app_state, temp_topology_file
):
    fake = _FakeBackend()
    app_state.topology_backend = fake

    resp = client.delete("/links/R1/SW1")

    assert resp.status_code == 200, resp.text
    assert fake.calls == [("remove_link", str(temp_topology_file), "R1", "SW1")]
    assert app_state.graph.nodes["R1"].interfaces == {}


def test_remove_link_runtime_error_maps_to_502(client, app_state, temp_topology_file):
    fake = MagicMock()
    fake.remove_link.side_effect = RuntimeError("delete failed")
    app_state.topology_backend = fake

    resp = client.delete("/links/R1/SW1")

    assert resp.status_code == 502


@pytest.mark.parametrize("path", ["/templates", "/design/templates"])
def test_palettes_hide_infrastructure_templates_and_their_metadata(
    client, monkeypatch, path
):
    monkeypatch.delenv("TOPOLOGYOPERATOR_HIDDEN_TEMPLATE_NAMES", raising=False)
    with (
        patch(
            "app.topology_write.APIHandler.get_gns3_template_names",
            return_value={"VPCS", "Cisco IOSv 15.6(1)T", "GNS3-VM"},
        ),
        patch(
            "app.topology_write.APIHandler.get_esxi_template_names",
            return_value={
                "debian",
                "pfSense",
                "gns3-vm",
                "Ginnungagap-Appliance",
                "gns3-vm-v2",
            },
        ),
        patch(
            "app.topology_write._fetch_gns3_templates",
            return_value=[
                {"name": "Cisco IOSv 15.6(1)T", "category": "router"},
                {"name": "VPCS", "category": "guest"},
                {
                    "name": "GNS3-VM",
                    "category": "guest",
                    "adapters": 2,
                    "port_name_format": "eth{0}",
                },
            ],
        ),
    ):
        resp = client.get(path)

    assert resp.status_code == 200
    assert resp.json() == {
        "gns3": ["Cisco IOSv 15.6(1)T", "VPCS"],
        "esxi": ["debian", "gns3-vm-v2", "pfSense"],
        "gns3_categories": {"Cisco IOSv 15.6(1)T": "router", "VPCS": "guest"},
        # VPCS declares no ports in the template list; its single port "Ethernet0" comes from the built-in table
        "gns3_port_specs": {
            "VPCS": {
                "adapters": 1,
                "port_name_format": "Ethernet{0}",
                "port_segment_size": 0,
                "first_port_name": "",
            }
        },
    }


def test_template_palette_filter_can_be_configured(client, monkeypatch):
    monkeypatch.setenv("TOPOLOGYOPERATOR_HIDDEN_TEMPLATE_NAMES", " VpCs , DEBIAN, ")
    with (
        patch(
            "app.topology_write.APIHandler.get_gns3_template_names",
            return_value={"VPCS", "Ethernet switch"},
        ),
        patch(
            "app.topology_write.APIHandler.get_esxi_template_names",
            return_value={"debian", "gns3-vm"},
        ),
        patch("app.topology_write._fetch_gns3_templates", return_value=[]),
    ):
        resp = client.get("/templates")

    assert resp.status_code == 200
    assert resp.json()["gns3"] == ["Ethernet switch"]
    assert resp.json()["esxi"] == ["gns3-vm"]


def test_templates_timeout_maps_to_503(client, app_state):
    with patch(
        "app.topology_write.APIHandler.get_gns3_template_names",
        side_effect=TimeoutError("template server slow"),
    ):
        resp = client.get("/templates")

    assert resp.status_code == 503


def test_fetch_gns3_templates_returns_raw_template_list(app_state):
    from app import topology_write

    fake_response = {
        "templates": [
            {"name": "Cisco IOSv 15.9(3)M6", "category": "router"},
            {"name": "Cisco IOSvL2 15.2.1", "category": "switch"},
        ]
    }
    # LITERAL_API_VALUES is forced "true" for the whole suite (see this
    # file's own top-of-conftest comment) so the real-fetch code path
    # needs its own override to actually run here.
    with (
        patch.object(topology_write.Settings.API, "LITERAL_API_VALUES", False),
        patch("app.topology_write.APIHandler.get", return_value=fake_response),
    ):
        result = topology_write._fetch_gns3_templates()

    assert result == fake_response["templates"]


def test_fetch_gns3_templates_tolerates_server_failure(app_state):
    from app import topology_write

    with (
        patch.object(topology_write.Settings.API, "LITERAL_API_VALUES", False),
        patch(
            "app.topology_write.APIHandler.get",
            side_effect=TimeoutError("template server slow"),
        ),
    ):
        result = topology_write._fetch_gns3_templates()

    assert result == []


def test_fetch_gns3_templates_short_circuits_in_literal_mode(app_state):
    from app import topology_write

    with patch("app.topology_write.APIHandler.get") as mock_get:
        result = topology_write._fetch_gns3_templates()

    assert result == []
    mock_get.assert_not_called()


def test_gns3_template_categories_returns_name_to_category_mapping(app_state):
    from app import topology_write

    templates = [
        {"name": "Cisco IOSv 15.9(3)M6", "category": "router"},
        {"name": "Cisco IOSvL2 15.2.1", "category": "switch"},
        {"name": "no category here"},
    ]

    assert topology_write._gns3_template_categories(templates) == {
        "Cisco IOSv 15.9(3)M6": "router",
        "Cisco IOSvL2 15.2.1": "switch",
    }


def test_gns3_template_port_specs_includes_templates_with_a_fixed_port_format(
    app_state,
):
    from app import topology_write

    templates = [
        {
            "name": "Cisco IOSv 15.6(1)T",
            "adapters": 4,
            "port_name_format": "Gi0/{0}",
            "port_segment_size": 0,
            "first_port_name": "",
        },
        {
            "name": "Cisco IOSvL2 15.2.1",
            "adapters": 16,
            "port_name_format": "Gi{1}/{0}",
            "port_segment_size": 4,
            "first_port_name": "",
        },
    ]

    assert topology_write._gns3_template_port_specs(templates) == {
        "Cisco IOSv 15.6(1)T": {
            "adapters": 4,
            "port_name_format": "Gi0/{0}",
            "port_segment_size": 0,
            "first_port_name": "",
        },
        "Cisco IOSvL2 15.2.1": {
            "adapters": 16,
            "port_name_format": "Gi{1}/{0}",
            "port_segment_size": 4,
            "first_port_name": "",
        },
    }


def test_gns3_template_port_specs_excludes_templates_with_no_fixed_format(app_state):
    from app import topology_write

    # Cloud/NAT and Docker-based templates look like this on the real
    # Template-API server - GNS3 names their ports dynamically, there's no
    # fixed format to compute from. (VPCS, Ethernet switch and Ethernet hub
    # look the same but have fixed port names, which the built-in table
    # supplies - see test_builtin_gns3_nodes_get_their_fixed_port_names.)
    templates = [
        {"name": "Cloud", "adapters": None, "port_name_format": None},
        {"name": "NAT", "adapters": None, "port_name_format": None},
        {"name": "alpine", "adapters": 1, "port_name_format": None},
    ]

    assert topology_write._gns3_template_port_specs(templates) == {}


def test_a_failed_add_node_restores_the_topology_file(app_state, temp_topology_file):
    import pytest

    import app.main as main_module
    from app import topology_write

    before = temp_topology_file.read_text()

    def failing_add(file, name, role, image):
        temp_topology_file.write_text(before + "\n# half written\n")
        raise RuntimeError("OVA import failed")

    backend = MagicMock()
    backend.add_node.side_effect = failing_add
    with patch("app.topology_write.get_or_create_backend", return_value=backend):
        with pytest.raises(RuntimeError, match="OVA import"):
            topology_write.add_node(main_module.app, "VM9", "VM", "debian")

    assert temp_topology_file.read_text() == before


def test_remove_link_passes_the_interfaces_so_one_of_several_links_goes(
    client, app_state, temp_topology_file
):
    fake = _FakeBackend()
    app_state.topology_backend = fake

    resp = client.delete("/links/R1/SW1", params={"if1": "gi0/0", "if2": "gi0/1"})

    assert resp.status_code == 200, resp.text
    assert fake.calls == [
        ("remove_link", str(temp_topology_file), "R1", "SW1", "gi0/0", "gi0/1")
    ]


def test_remove_link_with_ambiguous_interfaces_maps_to_404(
    client, app_state, temp_topology_file
):
    fake = MagicMock()
    fake.remove_link.side_effect = ValueError(
        "2 live links match; cannot tell which one to delete"
    )
    app_state.topology_backend = fake

    resp = client.delete("/links/R1/SW1", params={"if1": "gi0/0"})

    assert resp.status_code == 404
    assert "cannot tell which one" in resp.json()["detail"]


def test_versioned_appliance_images_are_hidden_with_the_default_list(monkeypatch):
    from app import topology_write

    monkeypatch.delenv("TOPOLOGYOPERATOR_HIDDEN_TEMPLATE_NAMES", raising=False)
    hidden = topology_write._hidden_template_names()
    assert topology_write._is_hidden("ginnungagap-appliance-v1.0.0", hidden)
    assert topology_write._is_hidden("Ginnungagap-Appliance-V2", hidden)
    assert topology_write._is_hidden("gns3-vm", hidden)
    assert not topology_write._is_hidden("ginnungagap", hidden)
    assert not topology_write._is_hidden("debian", hidden)


def test_a_list_from_the_environment_is_matched_exactly(monkeypatch):
    from app import topology_write

    monkeypatch.setenv("TOPOLOGYOPERATOR_HIDDEN_TEMPLATE_NAMES", "debian")
    hidden = topology_write._hidden_template_names()
    assert topology_write._is_hidden("debian", hidden)
    assert not topology_write._is_hidden("ginnungagap-appliance-v1.0.0", hidden)


def test_builtin_gns3_nodes_get_their_fixed_port_names():
    from app import topology_write

    specs = topology_write._gns3_template_port_specs(
        [
            {"name": "Ethernet switch", "category": "switch"},
            {"name": "Ethernet hub", "category": "switch"},
            {"name": "VPCS", "category": "guest"},
            {"name": "Cloud", "category": "guest"},
            {"name": "NAT", "category": "guest"},
        ]
    )

    assert specs["Ethernet switch"]["adapters"] == 8
    assert specs["Ethernet switch"]["port_name_format"] == "Ethernet{0}"
    assert specs["Ethernet hub"]["adapters"] == 8
    assert specs["VPCS"]["adapters"] == 1
    # Cloud and NAT name their ports on demand: no guess, the frontend asks for a typed name
    assert "Cloud" not in specs and "NAT" not in specs


def test_a_template_with_its_own_port_format_beats_the_builtin_table():
    from app import topology_write

    specs = topology_write._gns3_template_port_specs(
        [
            {
                "name": "Ethernet switch",
                "adapters": 16,
                "port_name_format": "Port{0}",
            }
        ]
    )

    assert specs["Ethernet switch"]["adapters"] == 16
    assert specs["Ethernet switch"]["port_name_format"] == "Port{0}"


def test_templates_report_a_warning_when_the_gns3_template_service_failed(client):
    from app import topology_write

    with (
        patch.object(topology_write.Settings.API, "LITERAL_API_VALUES", False),
        patch(
            "app.topology_write.APIHandler.get",
            side_effect=TimeoutError("template server slow"),
        ),
        patch(
            "app.topology_write.APIHandler.get_gns3_template_names",
            return_value={"Ethernet switch"},
        ),
        patch(
            "app.topology_write.APIHandler.get_esxi_template_names",
            return_value={"debian"},
        ),
    ):
        body = client.get("/templates").json()

    assert body["gns3_port_specs"] == {}
    assert len(body["warnings"]) == 1
    assert "template service did not answer" in body["warnings"][0]
    assert "template server slow" in body["warnings"][0]


def test_templates_have_no_warning_while_the_service_answers(client):
    from app import topology_write

    with (
        patch.object(topology_write.Settings.API, "LITERAL_API_VALUES", False),
        patch(
            "app.topology_write.APIHandler.get",
            return_value={"templates": [{"name": "VPCS", "category": "guest"}]},
        ),
        patch(
            "app.topology_write.APIHandler.get_gns3_template_names",
            return_value={"VPCS"},
        ),
        patch(
            "app.topology_write.APIHandler.get_esxi_template_names",
            return_value={"debian"},
        ),
    ):
        body = client.get("/templates").json()

    assert "warnings" not in body


# --- notes of the Builder about automatically corrected interface names -------------------------------------------------


def test_builder_warnings_returns_the_notes_once_as_strings():
    backend = MagicMock()
    backend.take_warnings.return_value = ["R1: gi0/2 -> Ethernet2"]

    assert topology_write.builder_warnings(backend) == ["R1: gi0/2 -> Ethernet2"]


def test_builder_warnings_is_empty_for_a_builder_without_the_method():
    class OldBackend:
        pass

    assert topology_write.builder_warnings(OldBackend()) == []


def test_builder_warnings_does_not_fail_the_change_when_reading_them_fails():
    backend = MagicMock()
    backend.take_warnings.side_effect = RuntimeError("boom")

    assert topology_write.builder_warnings(backend) == []


def test_add_link_route_reports_the_corrected_names(
    client, app_state, temp_topology_file
):
    fake = _FakeBackend()
    fake.take_warnings = lambda: [
        "Node 'SW1' has no port named 'gi0/1', using port 'Ethernet1'"
    ]
    app_state.topology_backend = fake

    resp = client.post(
        "/links",
        json={"node1": "VM1", "if1": "eth0", "node2": "SW1", "if2": "Ethernet1"},
    )

    assert resp.status_code == 200, resp.text
    assert resp.json()["status"] == "ok"
    assert resp.json()["warnings"] == [
        "Node 'SW1' has no port named 'gi0/1', using port 'Ethernet1'"
    ]


def test_add_link_route_has_no_warnings_key_when_nothing_was_corrected(
    client, app_state, temp_topology_file
):
    fake = _FakeBackend()
    fake.take_warnings = list
    app_state.topology_backend = fake

    resp = client.post(
        "/links",
        json={"node1": "VM1", "if1": "eth0", "node2": "SW1", "if2": "Ethernet1"},
    )

    assert resp.status_code == 200, resp.text
    assert resp.json() == {"status": "ok"}
