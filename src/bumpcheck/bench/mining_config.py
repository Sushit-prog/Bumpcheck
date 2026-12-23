"""Config-driven failure-sampled mining for the v1 benchmark expansion."""

from __future__ import annotations

import json
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from packaging.utils import canonicalize_name

CONFIG_VERSION = 1
DEFAULT_CONFIG_FILENAME = "mining-config.json"
DEFAULT_CONFIG_PATH = Path(__file__).resolve().parents[3] / "bench" / DEFAULT_CONFIG_FILENAME


@dataclass(frozen=True)
class LibraryClass:
    name: str
    packages: tuple[str, ...]
    query_templates: tuple[str, ...]


@dataclass(frozen=True)
class PriorityWeights:
    failure_signal: int = 3
    target_package: int = 2
    version_crossing: int = 2
    broke_suspect: int = 1


@dataclass(frozen=True)
class MiningConfig:
    version: int
    target_candidates: int
    min_new_repos: int
    max_per_repo: int
    split_rule: str
    since_days: int
    window_days: int
    pages_per_window: int
    dedupe_against: tuple[str, ...]
    failure_signals: tuple[str, ...]
    priority_weights: PriorityWeights
    classes: tuple[LibraryClass, ...]

    @property
    def target_packages(self) -> frozenset[str]:
        return frozenset(package for entry in self.classes for package in entry.packages)

    @property
    def class_by_package(self) -> dict[str, str]:
        return {package: entry.name for entry in self.classes for package in entry.packages}


def _require_keys(obj: Any, keys: tuple[str, ...], context: str) -> dict[str, Any]:
    if not isinstance(obj, dict):
        raise ValueError(f"{context} must be an object")
    missing = [key for key in keys if key not in obj]
    if missing:
        raise ValueError(f"{context} is missing required key(s): {', '.join(missing)}")
    return obj


def _positive_int(value: Any, context: str, *, minimum: int = 1) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < minimum:
        raise ValueError(f"{context} must be an integer >= {minimum}")
    return value


def _string_list(value: Any, context: str, *, allow_empty: bool = False) -> tuple[str, ...]:
    if not isinstance(value, list):
        raise ValueError(f"{context} must be a list of strings")
    result: list[str] = []
    for index, item in enumerate(value):
        if not isinstance(item, str) or not item.strip():
            raise ValueError(f"{context}[{index}] must be a non-empty string")
        result.append(item.strip())
    if not allow_empty and not result:
        raise ValueError(f"{context} must not be empty")
    return tuple(result)


def parse_config(payload: Any, source: str = "mining config") -> MiningConfig:
    """Validate a mining config payload and return a typed config."""
    data = _require_keys(
        payload,
        (
            "version",
            "target_candidates",
            "min_new_repos",
            "max_per_repo",
            "split_rule",
            "since_days",
            "window_days",
            "pages_per_window",
            "dedupe_against",
            "failure_signals",
            "priority_weights",
            "classes",
        ),
        source,
    )
    version = data["version"]
    if isinstance(version, bool) or version != CONFIG_VERSION:
        raise ValueError(f"{source}: version must be {CONFIG_VERSION}, got {version!r}")

    split_rule = data["split_rule"]
    if not isinstance(split_rule, str) or not split_rule.strip():
        raise ValueError(f"{source}: split_rule must be a non-empty string")
    if split_rule != "mine._split_for":
        raise ValueError(
            f"{source}: unsupported split_rule {split_rule!r}; expected 'mine._split_for'"
        )

    target_candidates = _positive_int(data["target_candidates"], f"{source}: target_candidates")
    min_new_repos = _positive_int(data["min_new_repos"], f"{source}: min_new_repos")
    max_per_repo = _positive_int(data["max_per_repo"], f"{source}: max_per_repo")
    since_days = _positive_int(data["since_days"], f"{source}: since_days")
    window_days = _positive_int(data["window_days"], f"{source}: window_days")
    pages = _positive_int(data["pages_per_window"], f"{source}: pages_per_window", minimum=1)
    if pages > 10:
        raise ValueError(f"{source}: pages_per_window must be between 1 and 10")

    dedupe_against = _string_list(
        data["dedupe_against"], f"{source}: dedupe_against", allow_empty=True
    )
    failure_signals = _string_list(data["failure_signals"], f"{source}: failure_signals")

    weights_raw = _require_keys(
        data["priority_weights"],
        ("failure_signal", "target_package", "version_crossing", "broke_suspect"),
        f"{source}: priority_weights",
    )
    weights = PriorityWeights(
        failure_signal=_positive_int(
            weights_raw["failure_signal"],
            f"{source}: priority_weights.failure_signal",
            minimum=0,
        ),
        target_package=_positive_int(
            weights_raw["target_package"],
            f"{source}: priority_weights.target_package",
            minimum=0,
        ),
        version_crossing=_positive_int(
            weights_raw["version_crossing"],
            f"{source}: priority_weights.version_crossing",
            minimum=0,
        ),
        broke_suspect=_positive_int(
            weights_raw["broke_suspect"],
            f"{source}: priority_weights.broke_suspect",
            minimum=0,
        ),
    )

    raw_classes = data["classes"]
    if not isinstance(raw_classes, list) or not raw_classes:
        raise ValueError(f"{source}: classes must be a non-empty list")
    classes: list[LibraryClass] = []
    seen_names: set[str] = set()
    seen_packages: set[str] = set()
    for index, entry in enumerate(raw_classes):
        context = f"{source}: classes[{index}]"
        item = _require_keys(entry, ("name", "packages", "query_templates"), context)
        name = item["name"]
        if not isinstance(name, str) or not name.strip():
            raise ValueError(f"{context}: name must be a non-empty string")
        if name in seen_names:
            raise ValueError(f"{context}: duplicate class name {name!r}")
        seen_names.add(name)
        packages = _string_list(item["packages"], f"{context}: packages")
        canonical_packages = tuple(canonicalize_name(package) for package in packages)
        for package in canonical_packages:
            if package in seen_packages:
                raise ValueError(f"{context}: duplicate package {package!r} across classes")
            seen_packages.add(package)
        templates = _string_list(item["query_templates"], f"{context}: query_templates")
        classes.append(
            LibraryClass(name=name, packages=canonical_packages, query_templates=templates)
        )

    return MiningConfig(
        version=version,
        target_candidates=target_candidates,
        min_new_repos=min_new_repos,
        max_per_repo=max_per_repo,
        split_rule=split_rule,
        since_days=since_days,
        window_days=window_days,
        pages_per_window=pages,
        dedupe_against=dedupe_against,
        failure_signals=failure_signals,
        priority_weights=weights,
        classes=tuple(classes),
    )


def load_config(path: Path | None = None) -> MiningConfig:
    """Load and validate a checked-in mining config."""
    target = Path(path) if path is not None else DEFAULT_CONFIG_PATH
    try:
        payload = json.loads(target.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise ValueError(f"cannot read mining config {target}: {exc}") from exc
    return parse_config(payload, source=str(target))
