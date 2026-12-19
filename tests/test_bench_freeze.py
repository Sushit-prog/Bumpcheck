from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest
from typer.testing import CliRunner

from bumpcheck.bench.freeze import (
    FREEZE_FILENAME,
    FreezeError,
    build_freeze_manifest,
    pipeline_hashes,
    sha256_file,
    validate_repo_disjoint,
    write_freeze,
)
from bumpcheck.bench.labels import load_candidates, load_labels
from bumpcheck.bench.merge import merge_into_dev
from bumpcheck.bench.snapshot import case_slug
from bumpcheck.cli import app

runner = CliRunner()


def _candidate(case_id: str, *, split: str = "dev") -> dict[str, Any]:
    repo, _, number = case_id.partition("#")
    return {
        "case_id": case_id,
        "repo": repo,
        "pr_number": int(number),
        "package": "pkg",
        "old_version": "1.0.0",
        "new_version": "2.0.0",
        "split": split,
        "sampled_by": "failure",
    }


def _label(case_id: str, value: str = "OK", **overrides: Any) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "case_id": case_id,
        "round": 1,
        "label": value,
        "labeled_on": "2026-01-01",
    }
    payload.update(overrides)
    return payload


def _write_jsonl(path: Path, rows: list[dict[str, Any]]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("".join(json.dumps(row) + "\n" for row in rows), encoding="utf-8")


def _snapshot(directory: Path, candidate: dict[str, Any], data: bytes = b"snap") -> Path:
    root = directory / "snapshots" / case_slug(candidate)
    root.mkdir(parents=True, exist_ok=True)
    (root / "manifest.json").write_text(
        json.dumps({"case_id": candidate["case_id"], "status": "complete"}) + "\n",
        encoding="utf-8",
    )
    (root / "payload.bin").write_bytes(data)
    return root


def _bench_dir(
    tmp_path: Path,
    *,
    candidates: list[dict[str, Any]],
    labels: list[dict[str, Any]] | None = None,
    snapshots: list[dict[str, Any]] | None = None,
) -> Path:
    directory = tmp_path
    _write_jsonl(directory / "candidates.jsonl", candidates)
    _write_jsonl(directory / "labels.jsonl", labels or [])
    for candidate in snapshots or []:
        _snapshot(directory, candidate)
    return directory


def test_freeze_manifest_contains_repos_file_hashes_and_pipeline_hashes(tmp_path: Path) -> None:
    dev = _candidate("acme/dev#1", split="dev")
    test = _candidate("acme/test#2", split="test")
    directory = _bench_dir(
        tmp_path,
        candidates=[dev, test],
        labels=[_label("acme/dev#1"), _label("acme/test#2")],
        snapshots=[dev, test],
    )

    manifest = write_freeze(directory, timestamp="2026-12-20T00:00:00Z")

    assert manifest["version"] == 1
    assert manifest["frozen_at"] == "2026-12-20T00:00:00Z"
    assert manifest["frozen_dev_repos"] == ["acme/dev"]
    assert manifest["retired_repos"] == ["acme/test"]
    assert manifest["file_sha256"]["candidates.jsonl"] == sha256_file(
        directory / "candidates.jsonl"
    )
    assert manifest["file_sha256"]["labels.jsonl"] == sha256_file(directory / "labels.jsonl")
    dev_manifest = f"snapshots/{case_slug(dev)}/manifest.json"
    test_manifest = f"snapshots/{case_slug(test)}/manifest.json"
    assert manifest["file_sha256"][dev_manifest] == sha256_file(directory / dev_manifest)
    assert test_manifest not in manifest["file_sha256"]
    assert manifest["pipeline_version"]
    assert manifest["pipeline_sha256"] == pipeline_hashes()
    assert "cli.py" not in manifest["pipeline_sha256"]
    assert not any(key.startswith("bench/") for key in manifest["pipeline_sha256"])
    assert "verdict.py" in manifest["pipeline_sha256"]
    written = json.loads((directory / FREEZE_FILENAME).read_text(encoding="utf-8"))
    assert written == manifest


def test_freeze_refuses_repo_overlap_across_splits(tmp_path: Path) -> None:
    candidates = {
        "acme/shared#1": _candidate("acme/shared#1", split="dev"),
        "acme/shared#2": _candidate("acme/shared#2", split="test"),
    }
    with pytest.raises(FreezeError, match="more than one split: acme/shared"):
        validate_repo_disjoint(candidates)
    directory = _bench_dir(
        tmp_path,
        candidates=list(candidates.values()),
        labels=[_label("acme/shared#1"), _label("acme/shared#2")],
    )
    with pytest.raises(FreezeError, match="more than one split"):
        build_freeze_manifest(directory)


def test_freeze_refuses_overwrite_without_force(tmp_path: Path) -> None:
    directory = _bench_dir(
        tmp_path,
        candidates=[_candidate("acme/dev#1")],
        labels=[_label("acme/dev#1")],
    )
    first = write_freeze(directory, timestamp="2026-01-01T00:00:00Z")
    before = (directory / FREEZE_FILENAME).read_bytes()

    with pytest.raises(FreezeError, match="already exists"):
        write_freeze(directory, timestamp="2026-01-02T00:00:00Z")
    assert (directory / FREEZE_FILENAME).read_bytes() == before

    second = write_freeze(directory, force=True, timestamp="2026-01-02T00:00:00Z")
    assert second["frozen_at"] == "2026-01-02T00:00:00Z"
    assert first["frozen_at"] != second["frozen_at"]


def test_cli_freeze_writes_and_refuses_overwrite_until_force(tmp_path: Path) -> None:
    directory = _bench_dir(
        tmp_path,
        candidates=[_candidate("acme/dev#1")],
        labels=[_label("acme/dev#1")],
    )

    result = runner.invoke(app, ["bench", "freeze", "--dir", str(directory)])
    assert result.exit_code == 0, result.output
    assert "wrote" in result.output
    assert "frozen dev repos: 1" in result.output
    assert (directory / FREEZE_FILENAME).is_file()

    again = runner.invoke(app, ["bench", "freeze", "--dir", str(directory)])
    assert again.exit_code == 2
    assert "already exists" in again.output

    forced = runner.invoke(app, ["bench", "freeze", "--dir", str(directory), "--force"])
    assert forced.exit_code == 0, forced.output


def test_merge_into_dev_forces_dev_dedupes_and_copies_labels_and_snapshots(
    tmp_path: Path,
) -> None:
    destination = _bench_dir(
        tmp_path / "into",
        candidates=[_candidate("acme/existing#1", split="dev")],
        labels=[_label("acme/existing#1")],
        snapshots=[_candidate("acme/existing#1", split="dev")],
    )
    source_a = _bench_dir(
        tmp_path / "source-a",
        candidates=[
            _candidate("acme/existing#1", split="test"),
            _candidate("acme/retired#2", split="test"),
        ],
        labels=[
            _label(
                "acme/existing#1",
                "BROKE",
                break_category="api_break",
                evidence_kind="log_names_package",
                evidence="e",
                round=2,
            ),
            _label("acme/retired#2"),
        ],
        snapshots=[_candidate("acme/retired#2", split="test")],
    )
    source_b = _bench_dir(
        tmp_path / "source-b",
        candidates=[_candidate("acme/other#3", split="test")],
        labels=[_label("acme/other#3")],
        snapshots=[_candidate("acme/other#3", split="test")],
    )

    report = merge_into_dev([source_a, source_b], destination)

    assert report.before == {
        "candidates": 1,
        "labels": 1,
        "snapshots": 1,
        "dev": 1,
        "test": 0,
    }
    assert report.after == {
        "candidates": 3,
        "labels": 4,
        "snapshots": 3,
        "dev": 3,
        "test": 0,
    }
    candidates = load_candidates(destination / "candidates.jsonl")
    assert set(candidates) == {"acme/existing#1", "acme/retired#2", "acme/other#3"}
    assert all(candidate["split"] == "dev" for candidate in candidates.values())
    assert sorted((destination / "snapshots").iterdir()) == sorted(
        destination / "snapshots" / case_slug(candidates[case_id]) for case_id in sorted(candidates)
    )
    labels = load_labels(destination / "labels.jsonl")
    assert ("acme/retired#2", 1) in labels
    assert ("acme/other#3", 1) in labels
    assert ("acme/existing#1", 2) in labels

    # Idempotent: a second merge changes nothing.
    before_bytes = {
        name: (destination / name).read_bytes() for name in ("candidates.jsonl", "labels.jsonl")
    }
    second = merge_into_dev([source_a, source_b], destination)
    assert second.before == second.after == report.after
    assert {
        name: (destination / name).read_bytes() for name in ("candidates.jsonl", "labels.jsonl")
    } == before_bytes


def test_cli_merge_into_dev_reports_counts_and_is_idempotent(tmp_path: Path) -> None:
    destination = _bench_dir(
        tmp_path / "into",
        candidates=[_candidate("acme/existing#1")],
        labels=[_label("acme/existing#1")],
    )
    source = _bench_dir(
        tmp_path / "source",
        candidates=[_candidate("acme/retired#2", split="test")],
        labels=[_label("acme/retired#2")],
        snapshots=[_candidate("acme/retired#2", split="test")],
    )

    result = runner.invoke(
        app, ["bench", "merge-into-dev", "--from", str(source), "--into", str(destination)]
    )
    assert result.exit_code == 0, result.output
    text = result.output.replace("\r\n", "\n")
    assert "before: candidates=1 labels=1 snapshots=0 dev=1 test=0" in text
    assert f"source {source}: candidates=1 labels=1 snapshots=1 skipped_candidates=0" in text
    assert "after: candidates=2 labels=2 snapshots=1 dev=2 test=0" in text

    again = runner.invoke(
        app, ["bench", "merge-into-dev", "--from", str(source), "--into", str(destination)]
    )
    assert again.exit_code == 0, again.output
    assert "before: candidates=2 labels=2 snapshots=1 dev=2 test=0" in again.output
    assert "skipped_candidates=1" in again.output


def test_freeze_does_not_run_during_other_commands(tmp_path: Path) -> None:
    directory = _bench_dir(
        tmp_path,
        candidates=[_candidate("acme/dev#1")],
        labels=[_label("acme/dev#1")],
    )
    assert not (directory / FREEZE_FILENAME).exists()
    assert not (Path(__file__).parent.parent / "bench" / "v0-candidates" / FREEZE_FILENAME).exists()
