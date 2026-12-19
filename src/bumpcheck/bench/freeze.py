"""Freeze manifests and guards for held-out benchmark splits."""

from __future__ import annotations

import hashlib
import json
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Mapping

import bumpcheck.verdict as verdict_module
from bumpcheck.bench.labels import load_candidates
from bumpcheck.bench.snapshot import case_slug
from bumpcheck.verdict import PIPELINE_VERSION

FREEZE_FILENAME = "FREEZE.json"
FREEZE_VERSION = 1
_INITIAL_PIPELINE_VERSION = PIPELINE_VERSION


def _current_pipeline_version() -> str:
    if PIPELINE_VERSION != _INITIAL_PIPELINE_VERSION:
        return PIPELINE_VERSION
    return str(verdict_module.PIPELINE_VERSION)


class FreezeError(ValueError):
    """Raised when a freeze manifest or split invariant is invalid."""


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _source_root(project_root: Path | None = None) -> Path:
    if project_root is not None:
        return Path(project_root) / "src" / "bumpcheck"
    return Path(__file__).resolve().parents[1]


def pipeline_files(project_root: Path | None = None) -> list[Path]:
    """Return every source file outside bench/ and cli.py, sorted by path."""
    root = _source_root(project_root)
    if not root.is_dir():
        return []
    files: list[Path] = []
    for path in root.rglob("*"):
        if not path.is_file():
            continue
        relative = path.relative_to(root)
        if "__pycache__" in relative.parts or path.suffix == ".pyc":
            continue
        if relative.parts and relative.parts[0] == "bench":
            continue
        if relative.as_posix() == "cli.py":
            continue
        files.append(path)
    return sorted(files, key=lambda item: item.relative_to(root).as_posix())


def pipeline_hashes(project_root: Path | None = None) -> dict[str, str]:
    """SHA-256 of every pipeline file, keyed by path relative to src/bumpcheck."""
    root = _source_root(project_root)
    return {
        path.relative_to(root).as_posix(): sha256_file(path)
        for path in pipeline_files(project_root)
    }


def _read_jsonl(path: Path) -> list[dict[str, Any]]:
    records: list[dict[str, Any]] = []
    if not path.is_file():
        return records
    for line in path.read_text(encoding="utf-8").splitlines():
        if not line.strip():
            continue
        try:
            payload = json.loads(line)
        except ValueError:
            continue
        if isinstance(payload, dict) and isinstance(payload.get("case_id"), str):
            records.append(payload)
    return records


def validate_repo_disjoint(candidates: Mapping[str, dict[str, Any]]) -> None:
    """Refuse a dataset where one repo appears in both dev and test splits."""
    by_repo: dict[str, set[str]] = {}
    for candidate in candidates.values():
        repo = str(candidate.get("repo") or "").strip()
        if not repo:
            continue
        split = str(candidate.get("split") or "dev")
        by_repo.setdefault(repo, set()).add(split)
    violations = sorted(repo for repo, splits in by_repo.items() if len(splits) > 1)
    if violations:
        raise FreezeError("repos appear in more than one split: " + ", ".join(violations))


def _snapshot_hashes(base: Path, candidates: Mapping[str, dict[str, Any]]) -> dict[str, str]:
    hashes: dict[str, str] = {}
    for case_id in sorted(candidates):
        candidate = candidates[case_id]
        if str(candidate.get("split") or "dev") != "dev":
            continue
        manifest = base / "snapshots" / case_slug(candidate) / "manifest.json"
        if manifest.is_file():
            relative = manifest.relative_to(base).as_posix()
            hashes[relative] = sha256_file(manifest)
    return hashes


def build_freeze_manifest(
    directory: Path,
    *,
    project_root: Path | None = None,
    timestamp: str | None = None,
) -> dict[str, Any]:
    """Build a freeze manifest from the current benchmark directory."""
    base = Path(directory)
    candidates_path = base / "candidates.jsonl"
    labels_path = base / "labels.jsonl"
    if not candidates_path.is_file():
        raise FreezeError(f"candidates file not found: {candidates_path}")
    if not labels_path.is_file():
        raise FreezeError(f"labels file not found: {labels_path}")
    candidates = load_candidates(candidates_path)
    validate_repo_disjoint(candidates)
    frozen_dev_repos = sorted(
        {
            str(candidate.get("repo") or "")
            for candidate in candidates.values()
            if str(candidate.get("split") or "dev") == "dev" and candidate.get("repo")
        }
    )
    retired_repos = sorted(
        {
            str(candidate.get("repo") or "")
            for candidate in candidates.values()
            if str(candidate.get("split") or "dev") == "test" and candidate.get("repo")
        }
    )
    file_hashes: dict[str, str] = {
        "candidates.jsonl": sha256_file(candidates_path),
        "labels.jsonl": sha256_file(labels_path),
    }
    file_hashes.update(_snapshot_hashes(base, candidates))
    return {
        "version": FREEZE_VERSION,
        "frozen_at": timestamp or datetime.now(timezone.utc).isoformat().replace("+00:00", "Z"),
        "frozen_dev_repos": frozen_dev_repos,
        "retired_repos": retired_repos,
        "file_sha256": file_hashes,
        "pipeline_version": _current_pipeline_version(),
        "pipeline_sha256": pipeline_hashes(project_root),
    }


def write_freeze(
    directory: Path,
    *,
    force: bool = False,
    project_root: Path | None = None,
    timestamp: str | None = None,
) -> dict[str, Any]:
    """Write FREEZE.json; refuse to replace an existing manifest unless forced."""
    base = Path(directory)
    path = base / FREEZE_FILENAME
    if path.exists() and not force:
        raise FreezeError(f"{FREEZE_FILENAME} already exists in {base}; pass --force to overwrite")
    manifest = build_freeze_manifest(base, project_root=project_root, timestamp=timestamp)
    temp = path.with_name(path.name + ".tmp")
    temp.write_text(json.dumps(manifest, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    temp.replace(path)
    return manifest


def load_freeze(directory: Path) -> dict[str, Any]:
    path = Path(directory) / FREEZE_FILENAME
    if not path.is_file():
        raise FreezeError(f"{FREEZE_FILENAME} not found in {directory}")
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except ValueError as exc:
        raise FreezeError(f"invalid {FREEZE_FILENAME}: {exc}") from exc
    if not isinstance(payload, dict):
        raise FreezeError(f"{FREEZE_FILENAME} must be a JSON object")
    return payload


def check_frozen_pipeline(
    directory: Path,
    *,
    project_root: Path | None = None,
    expected_pipeline_version: str | None = None,
) -> list[str]:
    """Return human-readable mismatch descriptions; empty means frozen state matches."""
    manifest = load_freeze(directory)
    problems: list[str] = []
    expected_version = expected_pipeline_version or _current_pipeline_version()
    frozen_version = manifest.get("pipeline_version")
    if frozen_version != expected_version:
        problems.append(
            f"PIPELINE_VERSION mismatch: frozen={frozen_version!r}, current={expected_version!r}"
        )
    frozen_hashes = manifest.get("pipeline_sha256")
    if not isinstance(frozen_hashes, dict):
        problems.append("FREEZE.json is missing pipeline_sha256")
        frozen_hashes = {}
    current_hashes = pipeline_hashes(project_root)
    for name in sorted(set(frozen_hashes) | set(current_hashes)):
        frozen = frozen_hashes.get(name)
        current = current_hashes.get(name)
        if frozen != current:
            if frozen is None:
                problems.append(f"pipeline file added: {name}")
            elif current is None:
                problems.append(f"pipeline file removed: {name}")
            else:
                problems.append(f"pipeline file changed: {name}")
    return problems


def require_frozen_pipeline(
    directory: Path,
    *,
    acknowledge_unfrozen: bool = False,
    project_root: Path | None = None,
) -> None:
    """Raise FreezeError on freeze mismatch unless explicitly acknowledged."""
    problems = check_frozen_pipeline(directory, project_root=project_root)
    if problems and not acknowledge_unfrozen:
        raise FreezeError(
            "refusing to use unfrozen test split: "
            + "; ".join(problems)
            + " (pass --acknowledge-unfrozen to continue)"
        )


def freeze_summary(manifest: Mapping[str, Any]) -> list[str]:
    return [
        f"frozen dev repos: {len(manifest.get('frozen_dev_repos') or [])}",
        f"retired repos: {len(manifest.get('retired_repos') or [])}",
        f"file hashes: {len(manifest.get('file_sha256') or {})}",
        f"pipeline hashes: {len(manifest.get('pipeline_sha256') or {})}",
        f"pipeline version: {manifest.get('pipeline_version')}",
    ]
