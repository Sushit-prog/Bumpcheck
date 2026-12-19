"""Merge benchmark directories into a single repo-disjoint dev pool."""

from __future__ import annotations

import json
import os
import shutil
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from bumpcheck.bench.labels import load_candidates, load_labels, write_labels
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


def _counts(base: Path) -> dict[str, int]:
    candidates = _read_candidates(base / "candidates.jsonl")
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


def merge_into_dev(source_dirs: list[Path], into: Path) -> MergeReport:
    """Copy candidates, labels and snapshots from sources into ``into`` as dev."""
    destination = Path(into)
    destination.mkdir(parents=True, exist_ok=True)
    before = _counts(destination)
    destination_candidates_path = destination / "candidates.jsonl"
    if not destination_candidates_path.exists():
        destination_candidates_path.write_text("", encoding="utf-8")
    destination_candidates = _read_candidates(destination_candidates_path)
    destination_labels = load_labels(destination / "labels.jsonl")
    destination_snapshot_root = destination / "snapshots"
    destination_snapshot_root.mkdir(parents=True, exist_ok=True)

    reports: list[dict[str, Any]] = []
    imported_candidates = 0
    imported_labels = 0
    imported_snapshots = 0
    skipped_candidates = 0

    for source_path in source_dirs:
        source = Path(source_path)
        if not source.is_dir():
            raise ValueError(f"source directory not found: {source}")
        source_candidates_path = source / "candidates.jsonl"
        if not source_candidates_path.is_file():
            raise ValueError(f"candidates file not found: {source_candidates_path}")
        source_candidates = _read_candidates(source_candidates_path)
        source_labels = load_labels(source / "labels.jsonl")

        source_imported_candidates = 0
        source_skipped = 0
        source_imported_labels = 0
        source_imported_snapshots = 0

        for case_id in sorted(source_candidates):
            if case_id in destination_candidates:
                source_skipped += 1
                skipped_candidates += 1
                continue
            record = dict(source_candidates[case_id])
            record["case_id"] = case_id
            record["split"] = "dev"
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
