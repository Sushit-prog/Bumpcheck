"""Merge benchmark directories into a single repo-disjoint dev pool."""

from __future__ import annotations

import json
import os
import shutil
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Mapping

from bumpcheck.bench.labels import load_candidates, load_labels, write_labels
from bumpcheck.bench.mine import _split_for
from bumpcheck.bench.snapshot import case_slug


@dataclass(frozen=True)
class MergeReport:
    before: dict[str, int]
    after: dict[str, int]
    source_reports: tuple[dict[str, Any], ...]


def _read_candidates(path: Path) -> dict[str, dict[str, Any]]:
    return load_candidates(path)


def _write_candidates(path: Path, records: dict[str, dict[str, Any]]) -> None:
    temp = path.with_name(path.name + ".tmp")
    with temp.open("w", encoding="utf-8", newline="\n") as handle:
        for case_id in sorted(records):
            handle.write(json.dumps(records[case_id], ensure_ascii=False) + "\n")
        handle.flush()
        os.fsync(handle.fileno())
    temp.replace(path)


def _normalize_repo(repo: str) -> str:
    return repo.strip().lower()


def _case_repo(record: Mapping[str, Any], *, context: str) -> str:
    repo = record.get("repo")
    if not isinstance(repo, str) or not repo.strip():
        raise ValueError(f"{context}: missing repo")
    return repo


def _case_pr(record: Mapping[str, Any], *, context: str) -> int:
    pr_number = record.get("pr_number")
    if isinstance(pr_number, bool) or not isinstance(pr_number, int):
        raise ValueError(f"{context}: missing integer pr_number")
    return pr_number


def _case_key(record: Mapping[str, Any], *, context: str) -> str:
    repo = _case_repo(record, context=context)
    number = _case_pr(record, context=context)
    return f"{_normalize_repo(repo)}#{number}"


def _expected_split(record: Mapping[str, Any], *, context: str) -> str:
    repo = _case_repo(record, context=context)
    expected = _split_for(repo)
    stored = record.get("split")
    if not isinstance(stored, str) or not stored.strip():
        raise ValueError(f"{context}: missing or invalid split value {stored!r}")
    if stored not in {"dev", "test"}:
        raise ValueError(
            f"{context}: invalid split value {stored!r}; expected 'dev' or 'test'"
        )
    if stored != expected:
        raise ValueError(
            f"{context}: split mismatch for repo {repo!r}: stored={stored!r} "
                f"expected={expected!r} by mine._split_for(repo)"
            )
    return expected


def _validate_destination_record(case_id: str, record: Mapping[str, Any], *, into: Path) -> None:
    context = f"destination {into} case {case_id}"
    expected = _expected_split(record, context=context)
    repo = _case_repo(record, context=context)
    if expected != "dev":
        raise ValueError(
            f"{context}: repository {repo!r} is assigned to test split; "
            "merge-into-dev requires a dev-only destination"
        )


def _load_protected_test_repos(directories: list[Path] | None) -> dict[str, str]:
    protected: dict[str, str] = {}
    for directory in directories or []:
        base = Path(directory)
        candidates_path = base / "candidates.jsonl"
        if not candidates_path.is_file():
            raise ValueError(f"protected candidates file not found: {candidates_path}")
        for case_id, record in _read_candidates(candidates_path).items():
            context = f"protected {base} case {case_id}"
            expected = _expected_split(record, context=context)
            repo = _case_repo(record, context=context)
            if expected == "test":
                protected.setdefault(_normalize_repo(repo), str(base))
    return protected


def _normalized_payload(case_id: str, record: Mapping[str, Any]) -> dict[str, Any]:
    payload = dict(record)
    payload["case_id"] = case_id
    return payload


def _counts(base: Path) -> dict[str, int]:
    candidates_path = base / "candidates.jsonl"
    candidates = _read_candidates(candidates_path) if candidates_path.is_file() else {}
    labels = load_labels(base / "labels.jsonl")
    snapshot_root = base / "snapshots"
    snapshots = (
        sum(1 for path in snapshot_root.iterdir() if path.is_dir()) if snapshot_root.is_dir() else 0
    )
    dev = sum(
        1 for candidate in candidates.values() if str(candidate.get("split") or "dev") == "dev"
    )
    test = sum(1 for candidate in candidates.values() if candidate.get("split") == "test")
    return {
        "candidates": len(candidates),
        "labels": len(labels),
        "snapshots": snapshots,
        "dev": dev,
        "test": test,
    }


def merge_into_dev(
    source_dirs: list[Path],
    into: Path,
    *,
    frozen_dirs: list[Path] | None = None,
) -> MergeReport:
    """Copy candidates, labels and snapshots from sources into ``into`` as dev."""
    destination = Path(into)
    destination_candidates_path = destination / "candidates.jsonl"
    destination_candidates = (
        _read_candidates(destination_candidates_path)
        if destination_candidates_path.is_file()
        else {}
    )
    destination_labels = load_labels(destination / "labels.jsonl")
    before = _counts(destination)

    destination_repo_splits: dict[str, str] = {}
    destination_repo_prs: dict[str, str] = {}
    for case_id, record in destination_candidates.items():
        _validate_destination_record(case_id, record, into=destination)
        repo = _case_repo(record, context=f"destination {destination} case {case_id}")
        repo_key = _normalize_repo(repo)
        destination_repo_splits[repo_key] = "dev"
        context = f"destination {destination} case {case_id}"
        case_key = _case_key(record, context=context)
        existing_case_id = destination_repo_prs.get(case_key)
        if existing_case_id is not None and existing_case_id != case_id:
            raise ValueError(
                f"{context}: repository/pr {case_key} already exists as {existing_case_id}; "
                "destination contains duplicate repo/pr keys with different case IDs"
            )
        destination_repo_prs[case_key] = case_id

    protected_test_repos = _load_protected_test_repos(frozen_dirs)
    for case_id, record in destination_candidates.items():
        repo = _case_repo(record, context=f"destination {destination} case {case_id}")
        repo_key = _normalize_repo(repo)
        if repo_key in protected_test_repos:
            raise ValueError(
                f"destination {destination} contains repo {repo!r} which is protected as a test "
                f"repository by {protected_test_repos[repo_key]}"
            )

    reports: list[dict[str, Any]] = []
    imported_candidates = 0
    imported_labels = 0
    imported_snapshots = 0
    skipped_candidates = 0
    staged_sources: list[dict[str, Any]] = []
    seen_repo_splits = dict(destination_repo_splits)
    seen_repo_prs = dict(destination_repo_prs)
    seen_case_payloads: dict[str, dict[str, Any]] = {
        case_id: _normalized_payload(case_id, record)
        for case_id, record in destination_candidates.items()
    }
    seen_case_origins: dict[str, str] = {
        case_id: f"destination {destination} case {case_id}" for case_id in destination_candidates
    }

    for source_path in source_dirs:
        source = Path(source_path)
        if not source.is_dir():
            raise ValueError(f"source directory not found: {source}")
        source_candidates_path = source / "candidates.jsonl"
        if not source_candidates_path.is_file():
            raise ValueError(f"candidates file not found: {source_candidates_path}")
        source_candidates = _read_candidates(source_candidates_path)
        source_labels = load_labels(source / "labels.jsonl")

        source_skipped = 0
        planned: list[tuple[str, dict[str, Any]]] = []

        for case_id in sorted(source_candidates):
            record = dict(source_candidates[case_id])
            record["case_id"] = case_id
            context = f"source {source} case {case_id}"
            expected = _expected_split(record, context=context)
            repo = _case_repo(record, context=context)
            repo_key = _normalize_repo(repo)
            case_key = _case_key(record, context=context)
            payload = _normalized_payload(case_id, record)

            existing_payload = seen_case_payloads.get(case_id)
            if existing_payload is not None:
                if payload == existing_payload:
                    if case_id in destination_candidates:
                        source_skipped += 1
                        skipped_candidates += 1
                        continue
                    raise ValueError(
                        f"{context}: duplicate case_id also present in "
                        f"{seen_case_origins[case_id]}; refusing ambiguous duplicate import"
                    )
                origin = seen_case_origins.get(case_id, "another record")
                if case_id in destination_candidates:
                    raise ValueError(
                        f"{context}: conflicting payload for existing case_id {case_id} "
                        f"(already present in {origin}); refusing to overwrite"
                    )
                raise ValueError(
                    f"{context}: conflicting duplicate case_id also present in {origin}; "
                    "refusing ambiguous duplicate import"
                )

            protected_by = protected_test_repos.get(repo_key)
            if protected_by is not None:
                raise ValueError(
                    f"{context}: repository {repo!r} is protected as a test repository by "
                    f"{protected_by}; refusing to import into dev dataset"
                )

            if expected != "dev":
                raise ValueError(
                    f"{context}: repository {repo!r} is assigned to test split by mine._split_for; "
                    "refusing to import test-origin repository into dev dataset"
                )

            existing_split = seen_repo_splits.get(repo_key)
            if existing_split is not None and existing_split != expected:
                raise ValueError(
                    f"{context}: repository {repo!r} would appear in multiple splits "
                    f"(existing={existing_split!r}, incoming={expected!r})"
                )

            existing_case_id = seen_repo_prs.get(case_key)
            if existing_case_id is not None and existing_case_id != case_id:
                raise ValueError(
                    f"{context}: repository/pr {case_key} already exists as {existing_case_id}; "
                    "refusing ambiguous duplicate import"
                )

            seen_repo_splits[repo_key] = expected
            seen_repo_prs[case_key] = case_id
            seen_case_payloads[case_id] = payload
            seen_case_origins[case_id] = context
            planned.append((case_id, record))

        staged_sources.append(
            {
                "source": source,
                "candidates": source_candidates,
                "labels": source_labels,
                "planned": planned,
                "skipped": source_skipped,
            }
        )

    destination.mkdir(parents=True, exist_ok=True)
    destination_snapshot_root = destination / "snapshots"
    destination_snapshot_root.mkdir(parents=True, exist_ok=True)

    for staged in staged_sources:
        source = staged["source"]
        source_candidates = staged["candidates"]
        source_labels = staged["labels"]
        planned = staged["planned"]
        source_imported_candidates = 0
        source_skipped = int(staged["skipped"])
        source_imported_labels = 0
        source_imported_snapshots = 0

        for case_id, record in planned:
            destination_candidates[case_id] = record
            source_imported_candidates += 1
            imported_candidates += 1

        for (case_id, label_round), label in sorted(source_labels.items()):
            if case_id not in destination_candidates:
                continue
            key = (case_id, label_round)
            if key in destination_labels:
                continue
            destination_labels[key] = label
            source_imported_labels += 1
            imported_labels += 1

        for case_id in sorted(destination_candidates):
            source_candidate = source_candidates.get(case_id)
            if source_candidate is None:
                continue
            slug = case_slug(source_candidate)
            source_snapshot = source / "snapshots" / slug
            target_snapshot = destination_snapshot_root / slug
            if not source_snapshot.is_dir() or target_snapshot.exists():
                continue
            shutil.copytree(source_snapshot, target_snapshot)
            source_imported_snapshots += 1
            imported_snapshots += 1

        reports.append(
            {
                "source": str(source),
                "candidates": source_imported_candidates,
                "labels": source_imported_labels,
                "snapshots": source_imported_snapshots,
                "skipped_candidates": source_skipped,
            }
        )

    _write_candidates(destination_candidates_path, destination_candidates)
    destination_labels_path = destination / "labels.jsonl"
    write_labels(destination_labels_path, destination_labels.values())
    after = _counts(destination)
    return MergeReport(before=before, after=after, source_reports=tuple(reports))

