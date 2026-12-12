"""Load ``config/<target>.yaml`` into a frozen dataclass tree.

Simplified: only the shape is checked. Sections may be nested dataclasses or lists
of them. A missing key without a default, an unknown key (usually a typo) or a
section that is not a mapping (or not a list, for a list of sections) raises
``SettingsError`` naming the key path and the file. Scalar values are taken
from YAML as they are. For the ``aws`` target, a non-empty ``DIRECTORY_URL`` replaces
``directory.url`` (``local`` ignores it).
"""

from __future__ import annotations

import dataclasses
import os
import types
import typing
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, TypeVar

import yaml

ROOT = Path(__file__).resolve().parent.parent  # system-tests/
CONFIG_DIR = ROOT / "config"
RESULTS_DIR = ROOT / "results"
TARGETS = ("local", "aws")
T = TypeVar("T")


class SettingsError(ValueError):
    """A config file is missing a key, has an unknown key or a bad value."""


@dataclass(frozen=True)
class DirectorySettings:
    url: str


@dataclass(frozen=True)
class Tables:
    servers: str
    games: str
    quizzes: str
    results: str


@dataclass(frozen=True)
class DynamoSettings:
    region: str
    endpoint_url: str | None  # None = real DynamoDB
    tables: Tables
    test_prefix: str  # prefix of every item the runs write


@dataclass(frozen=True)
class AwsSettings:
    region: str
    asg_name: str
    instance_type: str
    price_per_hour: float  # S6 baseline
    min_active_servers: int
    min_spare_servers: int
    directory_function: str  # Directory Lambda: Terraform output `function_name` (infra/directory)


@dataclass(frozen=True)
class Settings:
    target: str
    directory: DirectorySettings
    dynamodb: DynamoSettings
    aws: AwsSettings | None = None
    run_id: str = ""
    results_dir: Path = RESULTS_DIR


def load_settings(target: str, run_id: str | None = None) -> Settings:
    """Load the settings for ``target`` (``local`` or ``aws``). A new run ID is made
    unless ``run_id`` is given (workers use the master's)."""
    if target not in TARGETS:
        raise SettingsError(f"unknown target {target!r}, expected one of {TARGETS}")
    path = CONFIG_DIR / f"{target}.yaml"
    run_id = run_id or datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ") + f"-{target}"
    settings = load_config(Settings, path, run_id=run_id, results_dir=RESULTS_DIR / run_id)
    if settings.target != target:
        raise SettingsError(f"{path.name}: target is {settings.target!r}, expected {target!r}")
    url = os.environ.get("DIRECTORY_URL", "").strip().rstrip("/")
    if target == "aws" and url:  # printed by aws_deploy.sh; changes with each deploy
        settings = dataclasses.replace(settings, directory=DirectorySettings(url))
    return settings


def directory_url_missing(settings: Settings) -> bool:
    """True while the Directory URL is still the config file's placeholder."""
    return "TODO" in settings.directory.url


def load_config(cls: type[T], path: Path, **extra: Any) -> T:
    """Read the YAML file ``path`` into dataclass ``cls``; ``extra`` keys are added to it.
    Also used for the Locust run files."""
    path = Path(path)
    try:
        data = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    except FileNotFoundError as e:
        raise SettingsError(f"config file not found: {path}") from e
    return _build(cls, {**data, **extra}, path.name, "")


def _build(cls: type, data: Any, where: str, path: str) -> Any:
    """Build dataclass ``cls`` from a YAML mapping, recursing into nested dataclasses."""
    if not isinstance(data, dict):
        raise SettingsError(f"{where}: '{path.rstrip('.') or 'top level'}' must be a mapping")
    fields = dataclasses.fields(cls)
    unknown = sorted(set(data) - {f.name for f in fields})
    if unknown:
        raise SettingsError(f"{where}: unknown key(s): {', '.join(path + k for k in unknown)}")

    hints = typing.get_type_hints(cls)
    kwargs = {}
    for f in fields:
        if f.name not in data:
            if f.default is dataclasses.MISSING and f.default_factory is dataclasses.MISSING:
                raise SettingsError(f"{where}: missing key '{path}{f.name}'")
            continue
        value = data[f.name]
        hint = hints[f.name]
        item = _list_item(hint)
        if item is not None:
            if not isinstance(value, list):
                raise SettingsError(f"{where}: '{path}{f.name}' must be a list")
            value = [_build(item, v, where, f"{path}{f.name}[{i}].") for i, v in enumerate(value)]
        elif (sub := _dataclass_in(hint)) is not None and value is not None:
            value = _build(sub, value, where, f"{path}{f.name}.")
        kwargs[f.name] = value
    return cls(**kwargs)


def _dataclass_in(tp: Any) -> type | None:
    """Return the dataclass in ``tp`` (``X`` or ``X | None``), or None."""
    if dataclasses.is_dataclass(tp):
        return tp
    if typing.get_origin(tp) in (typing.Union, types.UnionType):
        return next((a for a in typing.get_args(tp) if dataclasses.is_dataclass(a)), None)
    return None


def _list_item(tp: Any) -> type | None:
    """Return ``X`` if ``tp`` is ``list[X]`` with ``X`` a dataclass, or None."""
    if typing.get_origin(tp) is list:
        (arg,) = typing.get_args(tp)
        return arg if dataclasses.is_dataclass(arg) else None
    return None
