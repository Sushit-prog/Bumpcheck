from __future__ import annotations

import csv
import json
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import pytest
from typer.testing import CliRunner

from bumpcheck.bench.labels import (
    Label,
    check_relabel_gap,
    load_labels,
    select_relabel_cases,
    write_labels,
)
from bumpcheck.bench.worksheet import (
    WORKSHEET_COLUMNS,
    export_relabel_worksheet,
    export_worksheet,
    import_worksheet,
)
from bumpcheck.cli import app

runner = CliRunner()
FIXED = date(2026, 3, 15)


def _candidate(case_id: str, **overrides: Any) -> dict[str, Any]:
    repo, _, number = case_id.partition("#")
    payload: dict[str, Any] = {
        "case_id": case_id,
        "repo": repo,
        "pr_number": int(number),
        "title": "Bump pkg from 1.0.0 to 2.0.0",
        "package": "pkg",
        "old_version": "1.0.0",
        "new_version": "2.0.0",
        "merged": True,
        "ci_summary": "all_passed",
        "label_suggestion": "OK_SUSPECT",
        "split": "dev",
    }
    payload.update(overrides)
    return payload


def _setup(
    tmp_path: Path, candidates: list[dict[str, Any]], labels: list[Label] | None = None
) -> Path:
    directory = tmp_path / "bench"
    directory.mkdir()
    (directory / "candidates.jsonl").write_text(
        "".join(json.dumps(row) + "\n" for row in candidates), encoding="utf-8"
    )
    if labels:
        write_labels(directory / "labels.jsonl", labels)
    return directory


def _label(case_id: str, value: str, **overrides: Any) -> Label:
    payload: dict[str, Any] = {
        "case_id": case_id,
        "round": 1,
        "label": value,
        "labeled_on": FIXED,
    }
    if value == "BROKE":
        payload.update(
            break_category="api_break",
            evidence_kind="log_names_package",
            evidence="ImportError: pkg.legacy",
        )
    elif value == "EXCLUDE":
        payload.update(exclude_reason="superseded", evidence="closed later")
    payload.update(overrides)
    return Label.model_validate(payload)


def _write_rows(
    path: Path, rows: list[dict[str, str]], fieldnames: list[str] | None = None
) -> None:
    with path.open("w", encoding="utf-8", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=fieldnames or list(WORKSHEET_COLUMNS))
        writer.writeheader()
        writer.writerows(rows)


def _blank_row(case_id: str) -> dict[str, str]:
    return {name: "" for name in WORKSHEET_COLUMNS} | {"case_id": case_id}


def test_export_worksheet_is_blind_and_only_includes_unlabeled_cases(tmp_path: Path) -> None:
    candidates = [
        _candidate("acme/a#1", label_suggestion="BROKE_SUSPECT"),
        _candidate("acme/b#2", label_suggestion="OK_SUSPECT"),
        _candidate("acme/c#3", label_suggestion="UNCLEAR"),
    ]
    directory = _setup(tmp_path, candidates, [_label("acme/a#1", "OK")])
    out = tmp_path / "worksheet.csv"

    count = export_worksheet(directory, out)

    assert count == 2
    text = out.read_text(encoding="utf-8")
    assert "BROKE_SUSPECT" not in text
    assert "OK_SUSPECT" not in text
    assert "UNCLEAR" not in text
    with out.open(encoding="utf-8", newline="") as handle:
        reader = csv.DictReader(handle)
        assert reader.fieldnames == list(WORKSHEET_COLUMNS)
        rows = list(reader)
    assert [row["case_id"] for row in rows] == ["acme/b#2", "acme/c#3"]
    assert all(row["label"] == "" for row in rows)
    assert all(row["break_category"] == "" for row in rows)
    assert all(row["evidence"] == "" for row in rows)
    assert rows[0]["url"] == "https://github.com/acme/b/pull/2"


def test_export_round_two_hides_round_one_labels(tmp_path: Path) -> None:
    directory = _setup(
        tmp_path,
        [_candidate("acme/a#1"), _candidate("acme/b#2")],
        [_label("acme/a#1", "BROKE"), _label("acme/b#2", "OK")],
    )
    out = tmp_path / "round2.csv"

    assert export_worksheet(directory, out, round=2, today=lambda: date(2026, 12, 20)) == 2
    text = out.read_text(encoding="utf-8")
    assert "api_break" not in text
    assert "ImportError" not in text
    with out.open(encoding="utf-8", newline="") as handle:
        rows = list(csv.DictReader(handle))
    assert [row["case_id"] for row in rows] == ["acme/a#1", "acme/b#2"]
    assert all(row["label"] == "" for row in rows)


def test_import_worksheet_accepts_all_labels_and_is_idempotent(tmp_path: Path) -> None:
    directory = _setup(
        tmp_path,
        [_candidate("acme/a#1"), _candidate("acme/b#2"), _candidate("acme/c#3")],
    )
    source = tmp_path / "filled.csv"
    broke = _blank_row("acme/a#1") | {
        "label": "broke",
        "break_category": "api_break",
        "evidence_kind": "log_names_package",
        "evidence": "ImportError: pkg.legacy",
        "notes": "checked log",
    }
    ok = _blank_row("acme/b#2") | {"label": "OK"}
    excluded = _blank_row("acme/c#3") | {
        "label": "EXCLUDE",
        "exclude_reason": "superseded",
        "evidence": "closed later",
    }
    _write_rows(source, [broke, ok, excluded, _blank_row("missing/not#4")])

    counts = import_worksheet(directory, source, today=lambda: FIXED)

    assert counts == {"imported": 3, "replaced": 0, "unchanged": 0, "skipped_blank": 1}
    labels = load_labels(directory / "labels.jsonl")
    assert labels[("acme/a#1", 1)].label == "BROKE"
    assert labels[("acme/a#1", 1)].break_category == "api_break"
    assert labels[("acme/a#1", 1)].labeled_on == FIXED
    assert labels[("acme/b#2", 1)].label == "OK"
    assert labels[("acme/c#3", 1)].exclude_reason == "superseded"

    again = import_worksheet(directory, source, today=lambda: FIXED)
    assert again == {"imported": 0, "replaced": 0, "unchanged": 3, "skipped_blank": 1}


def test_import_worksheet_rejects_invalid_rows_atomically(tmp_path: Path) -> None:
    directory = _setup(
        tmp_path,
        [_candidate("acme/a#1"), _candidate("acme/b#2"), _candidate("acme/c#3")],
    )
    labels_path = directory / "labels.jsonl"
    source = tmp_path / "bad.csv"
    _write_rows(
        source,
        [
            _blank_row("acme/a#1") | {"label": "BROKE", "break_category": "api_break"},
            _blank_row("missing/not#4") | {"label": "OK"},
            _blank_row("acme/b#2") | {"label": "MAYBE"},
            _blank_row("acme/c#3") | {"label": "EXCLUDE", "exclude_reason": "bad"},
        ],
    )

    try:
        import_worksheet(directory, source)
    except ValueError as exc:
        message = str(exc)
    else:
        raise AssertionError("expected ValueError")

    assert "line 2:" in message
    assert "line 3: candidate not found: missing/not#4" in message
    assert "line 4: label must be one of" in message
    assert "line 5: exclude_reason must be one of" in message
    assert not labels_path.exists()


def test_import_worksheet_rejects_duplicate_cases_and_conflicting_labels(tmp_path: Path) -> None:
    directory = _setup(
        tmp_path,
        [_candidate("acme/a#1"), _candidate("acme/b#2")],
        [_label("acme/a#1", "OK")],
    )
    duplicate = tmp_path / "duplicate.csv"
    _write_rows(
        duplicate,
        [
            _blank_row("acme/b#2") | {"label": "OK"},
            _blank_row("acme/b#2") | {"label": "OK"},
        ],
    )
    try:
        import_worksheet(directory, duplicate)
    except ValueError as exc:
        assert "line 3: duplicate case_id in worksheet: acme/b#2" in str(exc)
    else:
        raise AssertionError("expected ValueError")

    conflict = tmp_path / "conflict.csv"
    _write_rows(
        conflict,
        [
            _blank_row("acme/a#1")
            | {
                "label": "BROKE",
                "break_category": "api_break",
                "evidence_kind": "other",
                "evidence": "e",
            }
        ],
    )
    before = (directory / "labels.jsonl").read_bytes()
    try:
        import_worksheet(directory, conflict)
    except ValueError as exc:
        assert "existing label differs" in str(exc)
    else:
        raise AssertionError("expected ValueError")
    assert (directory / "labels.jsonl").read_bytes() == before
    assert not (directory / "labels.history.jsonl").exists()

    counts = import_worksheet(directory, conflict, replace=True, today=lambda: FIXED)
    assert counts == {"imported": 0, "replaced": 1, "unchanged": 0, "skipped_blank": 0}
    assert load_labels(directory / "labels.jsonl")[("acme/a#1", 1)].label == "BROKE"
    history = json.loads(
        (directory / "labels.history.jsonl").read_text(encoding="utf-8").splitlines()[0]
    )
    assert history["previous"]["label"] == "OK"
    assert history["replacement"]["label"] == "BROKE"


def test_cli_label_export_and_import_round_trip(tmp_path: Path) -> None:
    directory = _setup(tmp_path, [_candidate("acme/a#1")])
    out = tmp_path / "worksheet.csv"

    exported = runner.invoke(
        app, ["bench", "label-export", "--dir", str(directory), "--out", str(out)]
    )
    assert exported.exit_code == 0, exported.output
    assert "wrote 1 case(s)" in exported.output

    with out.open("w", encoding="utf-8", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=list(WORKSHEET_COLUMNS))
        writer.writeheader()
        writer.writerow(_blank_row("acme/a#1") | {"label": "OK"})

    imported = runner.invoke(
        app, ["bench", "label-import", "--dir", str(directory), "--from", str(out)]
    )
    assert imported.exit_code == 0, imported.output
    assert "imported: 1 new, 0 replaced, 0 unchanged, 0 blank skipped" in imported.output
    assert load_labels(directory / "labels.jsonl")[("acme/a#1", 1)].label == "OK"

    failed = runner.invoke(
        app,
        [
            "bench",
            "label-import",
            "--dir",
            str(directory),
            "--from",
            str(tmp_path / "missing.csv"),
        ],
    )
    assert failed.exit_code == 2


def test_relabel_selection_is_deterministic_and_skips_excluded(tmp_path: Path) -> None:
    labels = {
        (f"acme/case#{index}", 1): _label(f"acme/case#{index}", "BROKE" if index % 2 else "OK")
        for index in range(1, 11)
    }
    labels[("acme/case#11", 1)] = _label("acme/case#11", "EXCLUDE")
    first = select_relabel_cases(labels, fraction=0.2, seed=0)
    second = select_relabel_cases(labels, fraction=0.2, seed=0)
    assert first == second
    assert len(first) == 2
    assert set(first) <= {case_id for case_id, _ in labels}
    assert "acme/case#11" not in first
    assert len(select_relabel_cases(labels, fraction=0.5, seed=0)) == 5


def test_relabel_seven_day_guard() -> None:
    labels = {("acme/a#1", 1): _label("acme/a#1", "OK")}
    with pytest.raises(ValueError, match="7-day wait not met for acme/a#1"):
        check_relabel_gap(labels, ["acme/a#1"], min_days=7, today=lambda: date(2026, 3, 21))
    with pytest.raises(ValueError, match="ready 2026-03-22"):
        check_relabel_gap(labels, ["acme/a#1"], min_days=7, today=lambda: date(2026, 3, 21))
    check_relabel_gap(labels, ["acme/a#1"], min_days=7, today=lambda: date(2026, 3, 22))


def test_export_relabel_worksheet_is_deterministic_blind_and_guarded(tmp_path: Path) -> None:
    candidates = [_candidate(f"acme/case#{index}") for index in range(1, 11)]
    labels = [
        _label(f"acme/case#{index}", "BROKE" if index % 2 else "OK") for index in range(1, 11)
    ]
    directory = _setup(tmp_path, candidates, labels)
    out = tmp_path / "relabel.csv"
    with pytest.raises(ValueError, match="relabel guard: 7-day wait not met"):
        export_relabel_worksheet(directory, out, percent=20, today=lambda: date(2026, 3, 21))
    assert not out.exists()

    count = export_relabel_worksheet(directory, out, percent=20, today=lambda: date(2026, 3, 22))
    assert count == 2
    first_bytes = out.read_bytes()
    assert (
        export_relabel_worksheet(directory, out, percent=20, today=lambda: date(2026, 3, 22)) == 2
    )
    assert out.read_bytes() == first_bytes
    with out.open(encoding="utf-8", newline="") as handle:
        rows = list(csv.DictReader(handle))
    assert len(rows) == 2
    assert all(row["label"] == "" for row in rows)
    assert "BROKE" not in out.read_text(encoding="utf-8")


def test_export_round_two_worksheet_enforces_seven_day_guard(tmp_path: Path) -> None:
    directory = _setup(
        tmp_path,
        [_candidate("acme/a#1")],
        [_label("acme/a#1", "BROKE")],
    )
    with pytest.raises(ValueError, match="relabel guard"):
        export_worksheet(
            directory,
            tmp_path / "round2.csv",
            round=2,
            today=lambda: date(2026, 3, 21),
        )


def test_cli_relabel_export_and_guard(tmp_path: Path) -> None:
    candidates = [_candidate(f"acme/case#{index}") for index in range(1, 6)]
    old_labels = [_label(f"acme/case#{index}", "OK") for index in range(1, 6)]
    directory = _setup(tmp_path, candidates, old_labels)
    out = tmp_path / "relabel.csv"

    result = runner.invoke(
        app, ["bench", "relabel-export", "--dir", str(directory), "--out", str(out)]
    )
    assert result.exit_code == 0, result.output
    assert "wrote 1 case(s)" in result.output
    assert out.is_file()

    via_flag = tmp_path / "relabel-flag.csv"
    flag_result = runner.invoke(
        app,
        [
            "bench",
            "label-export",
            "--dir",
            str(directory),
            "--out",
            str(via_flag),
            "--relabel",
        ],
    )
    assert flag_result.exit_code == 0, flag_result.output
    assert via_flag.read_bytes() == out.read_bytes()

    recent = tmp_path / "recent"
    recent.mkdir()
    recent_dir = _setup(
        recent,
        candidates,
        [_label(f"acme/case#{index}", "OK", labeled_on=date.today()) for index in range(1, 6)],
    )
    blocked = runner.invoke(
        app,
        [
            "bench",
            "relabel-export",
            "--dir",
            str(recent_dir),
            "--out",
            str(tmp_path / "blocked.csv"),
        ],
    )
    assert blocked.exit_code == 2
    assert "relabel guard: 7-day wait not met" in blocked.output


def test_import_worksheet_writes_annotator_and_timestamp(tmp_path: Path) -> None:
    directory = _setup(tmp_path, [_candidate("acme/a#1"), _candidate("acme/b#2")])
    source = tmp_path / "filled.csv"
    _write_rows(
        source,
        [
            _blank_row("acme/a#1") | {"label": "OK"},
            _blank_row("acme/b#2")
            | {
                "label": "OK",
                "annotator": "row-annotator",
                "labeled_at": "2026-03-15T10:00:00Z",
            },
        ],
    )

    counts = import_worksheet(
        directory,
        source,
        annotator="cli-annotator",
        now=lambda: "2026-03-15T09:00:00+00:00",
    )

    assert counts["imported"] == 2
    labels = load_labels(directory / "labels.jsonl")
    assert labels[("acme/a#1", 1)].annotator == "cli-annotator"
    assert labels[("acme/a#1", 1)].labeled_at == "2026-03-15T09:00:00+00:00"
    assert labels[("acme/b#2", 1)].annotator == "row-annotator"
    assert labels[("acme/b#2", 1)].labeled_at == "2026-03-15T10:00:00Z"


def test_cli_label_import_accepts_annotator(tmp_path: Path) -> None:
    directory = _setup(tmp_path, [_candidate("acme/a#1")])
    source = tmp_path / "filled.csv"
    _write_rows(source, [_blank_row("acme/a#1") | {"label": "OK"}])

    result = runner.invoke(
        app,
        [
            "bench",
            "label-import",
            "--dir",
            str(directory),
            "--from",
            str(source),
            "--annotator",
            "alice",
        ],
    )

    assert result.exit_code == 0, result.output
    label = load_labels(directory / "labels.jsonl")[("acme/a#1", 1)]
    assert label.annotator == "alice"
    assert label.labeled_at is not None


def test_cli_label_import_round_two_enforces_seven_day_guard(tmp_path: Path) -> None:
    recent = (datetime.now(timezone.utc) - timedelta(days=1)).isoformat()
    directory = _setup(
        tmp_path,
        [_candidate("acme/a#1")],
        [_label("acme/a#1", "BROKE", labeled_at=recent)],
    )
    source = tmp_path / "round2.csv"
    _write_rows(source, [_blank_row("acme/a#1") | {"label": "OK"}])

    refused = runner.invoke(
        app,
        [
            "bench",
            "label-import",
            "--dir",
            str(directory),
            "--from",
            str(source),
            "--round",
            "2",
        ],
    )
    assert refused.exit_code == 2
    assert "relabel guard: 7-day wait not met" in refused.output
    assert ("acme/a#1", 2) not in load_labels(directory / "labels.jsonl")

    allowed = runner.invoke(
        app,
        [
            "bench",
            "label-import",
            "--dir",
            str(directory),
            "--from",
            str(source),
            "--round",
            "2",
            "--allow-early",
        ],
    )
    assert allowed.exit_code == 0, allowed.output
    assert "WARNING: --allow-early" in allowed.output
    label = load_labels(directory / "labels.jsonl")[("acme/a#1", 2)]
    assert '"early_relabel": true' in label.notes


def test_cli_label_round_two_enforces_seven_day_guard(tmp_path: Path) -> None:
    recent = (datetime.now(timezone.utc) - timedelta(days=1)).isoformat()
    directory = _setup(
        tmp_path,
        [_candidate("acme/a#1")],
        [_label("acme/a#1", "BROKE", labeled_at=recent)],
    )

    refused = runner.invoke(
        app,
        [
            "bench",
            "label",
            "--dir",
            str(directory),
            "--round",
            "2",
            "--case",
            "acme/a#1",
        ],
        input="o\ny\n",
    )
    assert refused.exit_code == 2
    assert "relabel guard: 7-day wait not met" in refused.output
    assert ("acme/a#1", 2) not in load_labels(directory / "labels.jsonl")

    allowed = runner.invoke(
        app,
        [
            "bench",
            "label",
            "--dir",
            str(directory),
            "--round",
            "2",
            "--case",
            "acme/a#1",
            "--allow-early",
        ],
        input="o\ny\n",
    )
    assert allowed.exit_code == 0, allowed.output
    assert "WARNING: --allow-early" in allowed.output
    label = load_labels(directory / "labels.jsonl")[("acme/a#1", 2)]
    assert '"early_relabel": true' in label.notes
