"""Unit tests for testkit/settings.py."""

from pathlib import Path

import pytest
import yaml

from testkit.settings import CONFIG_DIR, Settings, SettingsError, load_settings

pytestmark = pytest.mark.unit


@pytest.mark.parametrize("target", ["local", "aws"])
def test_loads_both_targets(target: str) -> None:
    s = load_settings(target)
    assert isinstance(s, Settings)
    assert s.target == target
    assert s.server.handler in ("stub", "game")
    assert s.run_id.endswith(f"-{target}")
    assert s.results_dir.name == s.run_id


def test_local_and_aws_sections() -> None:
    assert load_settings("local").local is not None
    assert load_settings("local").dynamodb.endpoint_url is not None
    aws = load_settings("aws")
    assert aws.aws is not None
    assert aws.dynamodb.endpoint_url is None


def _write(tmp_path: Path, data: dict, target: str = "local") -> Path:
    (tmp_path / f"{target}.yaml").write_text(yaml.safe_dump(data), encoding="utf-8")
    return tmp_path


def _local_data() -> dict:
    return yaml.safe_load((CONFIG_DIR / "local.yaml").read_text(encoding="utf-8"))


def test_missing_key_names_the_path(tmp_path: Path) -> None:
    data = _local_data()
    del data["server"]["ws_url"]
    with pytest.raises(SettingsError, match=r"local\.yaml: missing key 'server\.ws_url'"):
        load_settings("local", _write(tmp_path, data))


def test_missing_section(tmp_path: Path) -> None:
    data = _local_data()
    del data["directory"]
    with pytest.raises(SettingsError, match="missing key 'directory'"):
        load_settings("local", _write(tmp_path, data))


def test_unknown_key_is_an_error(tmp_path: Path) -> None:
    data = _local_data()
    data["timing"]["anser_grace_ms"] = 900
    with pytest.raises(SettingsError, match=r"unknown key\(s\): timing\.anser_grace_ms"):
        load_settings("local", _write(tmp_path, data))


def test_optional_timing_falls_back_to_contract_default(tmp_path: Path) -> None:
    data = _local_data()
    del data["timing"]
    assert load_settings("local", _write(tmp_path, data)).timing.answer_grace_ms == 1000


def test_bad_handler(tmp_path: Path) -> None:
    data = _local_data()
    data["server"]["handler"] = "fake"
    with pytest.raises(SettingsError, match="server.handler"):
        load_settings("local", _write(tmp_path, data))


def test_target_mismatch(tmp_path: Path) -> None:
    data = _local_data()
    data["target"] = "aws"
    with pytest.raises(SettingsError, match="expected 'local'"):
        load_settings("local", _write(tmp_path, data))


def test_unknown_target_and_missing_file(tmp_path: Path) -> None:
    with pytest.raises(SettingsError, match="unknown target"):
        load_settings("prod")
    with pytest.raises(SettingsError, match="not found"):
        load_settings("aws", tmp_path)
