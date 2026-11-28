"""app/profile_secrets.py: a damaged secrets file is an error that is named, never silently "no passwords"."""

import json
import stat

import pytest

from app import profile_secrets


@pytest.fixture(autouse=True)
def _profiles_dir(tmp_path, monkeypatch):
    monkeypatch.setenv("TOPOLOGYOPERATOR_SETTINGS_PROFILES_DIR", str(tmp_path))
    profile_secrets._problems.clear()
    return tmp_path


def _secrets_file(tmp_path, text):
    folder = tmp_path / ".secrets"
    folder.mkdir(exist_ok=True)
    path = folder / "host.yml.json"
    path.write_text(text)
    return path


def test_a_missing_file_is_simply_no_passwords_and_no_problem():
    assert profile_secrets.status("host.yml") == {
        "esxi_password": False,
        "gns3_password": False,
    }
    assert profile_secrets.take_problem("host.yml") is None


@pytest.mark.parametrize("content", ["{not json", "[1, 2]", '{"esxi_password": 5}'])
def test_a_damaged_file_is_kept_aside_and_named(_profiles_dir, content):
    path = _secrets_file(_profiles_dir, content)

    assert profile_secrets.status("host.yml") == {
        "esxi_password": False,
        "gns3_password": False,
    }

    assert not path.exists()
    kept = list(path.parent.glob("host.yml.json.corrupt-*"))
    assert len(kept) == 1 and kept[0].read_text() == content
    problem = profile_secrets.take_problem("host.yml")
    assert "host.yml" in problem and kept[0].name in problem
    assert profile_secrets.take_problem("host.yml") is None  # told once


def test_saving_after_damage_does_not_destroy_the_old_file(_profiles_dir):
    path = _secrets_file(_profiles_dir, "{broken")

    profile_secrets.save("host.yml", {"gns3_password": "new-one"})

    assert json.loads(path.read_text()) == {"gns3_password": "new-one"}
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    kept = list(path.parent.glob("host.yml.json.corrupt-*"))
    assert len(kept) == 1 and kept[0].read_text() == "{broken"
    assert profile_secrets.take_problem("host.yml") is not None


def test_apply_reports_the_damage_for_the_startup_warning(_profiles_dir):
    _secrets_file(_profiles_dir, "{broken")
    assert profile_secrets.apply("host.yml") == []
    assert "not valid JSON" in profile_secrets.take_problem("host.yml")


def test_the_problem_text_never_contains_file_content(_profiles_dir):
    _secrets_file(_profiles_dir, '{"esxi_password": "super-secret-value", broken')
    profile_secrets.status("host.yml")
    assert "super-secret-value" not in profile_secrets.take_problem("host.yml")


def test_an_unreadable_file_is_reported_and_left_in_place(_profiles_dir, monkeypatch):
    path = _secrets_file(_profiles_dir, "{}")
    real_read_text = type(path).read_text

    def refuse(self, *args, **kwargs):
        if self == path:
            raise PermissionError("denied")
        return real_read_text(self, *args, **kwargs)

    monkeypatch.setattr(type(path), "read_text", refuse)
    assert profile_secrets.status("host.yml")["esxi_password"] is False
    assert path.exists()
    assert "PermissionError" in profile_secrets.take_problem("host.yml")


def test_connection_settings_response_carries_the_problem_once(
    _profiles_dir, gateway_client
):
    (_profiles_dir / "host.yml").write_text("esxi:\n  ip: 192.0.2.1\n")
    _secrets_file(_profiles_dir, "{broken")

    first = gateway_client.get("/settings-profiles/host.yml/connections").json()
    assert "unusable" in first["credentials_problem"]
    second = gateway_client.get("/settings-profiles/host.yml/connections").json()
    assert second["credentials_problem"] is None
