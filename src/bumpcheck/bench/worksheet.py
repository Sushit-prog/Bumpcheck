"""Blind worksheet export and validated label import."""

from __future__ import annotations

import csv
import json
from collections.abc import Callable
from datetime import date
from pathlib import Path
from typing import Any

from pydantic import ValidationError

from bumpcheck.bench.labels import (
    BREAK_CATEGORIES,
    EVIDENCE_KINDS,
    EXCLUDE_REASONS,
    LABEL_VALUES,
    Label,
    _clock_from_iso,
    _format_validation_error,
    _utc_now,
    check_relabel_gap,
    load_candidates,
    load_labels,
    mark_early_relabel,
    select_cases,
    select_relabel_cases,
    write_labels,
)

WORKSHEET_COLUMNS = (
    "case_id",
    "url",
    "title",
    "package",
    "old_version",
    "new_version",
    "merged",
    "ci_summary",
    "label",
    "break_category",
    "evidence_kind",
    "evidence",
    "exclude_reason",
    "notes",
    "annotator",
    "labeled_at",
)


def _cell(value: object) -> str:
    return "" if value is None else str(value)


def _write_worksheet_rows(
    candidates: dict[str, dict[str, Any]], case_ids: list[str], out: Path
) -> None:
    out.parent.mkdir(parents=True, exist_ok=True)
    with out.open("w", encoding="utf-8", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=WORKSHEET_COLUMNS)
        writer.writeheader()
        for case_id in case_ids:
            candidate = candidates[case_id]
            number = candidate.get("pr_number", "")
            repo = candidate.get("repo", "")
            writer.writerow(
                {
                    "case_id": case_id,
                    "url": f"https://github.com/{repo}/pull/{number}",
                    "title": _cell(candidate.get("title")),
                    "package": _cell(candidate.get("package")),
                    "old_version": _cell(candidate.get("old_version")),
                    "new_version": _cell(candidate.get("new_version")),
                    "merged": _cell(candidate.get("merged")),
                    "ci_summary": _cell(candidate.get("ci_summary")),
                    "label": "",
                    "break_category": "",
                    "evidence_kind": "",
                    "evidence": "",
                    "exclude_reason": "",
                    "notes": "",
                    "annotator": "",
                    "labeled_at": "",
                }
            )


def export_worksheet(
    directory: Path,
    out_path: Path,
    *,
    round: int = 1,
    only: str | None = None,
    sample: float | None = None,
    seed: int = 0,
    requested_ids: list[str] | None = None,
    min_days: int = 7,
    today: Callable[[], date] = date.today,
) -> int:
    """Write a blind CSV worksheet for unlabeled cases in ``round``."""
    base = Path(directory)
    candidates = load_candidates(base / "candidates.jsonl")
    labels = load_labels(base / "labels.jsonl")
    case_ids = select_cases(
        candidates,
        labels,
        round=round,
        only=only,
        sample=sample,
        seed=seed,
        requested_ids=requested_ids,
    )
    if round >= 2:
        check_relabel_gap(labels, case_ids, min_days=min_days, today=today)
    _write_worksheet_rows(candidates, case_ids, Path(out_path))
    return len(case_ids)


def export_relabel_worksheet(
    directory: Path,
    out_path: Path,
    *,
    percent: float = 20.0,
    seed: int = 0,
    min_days: int = 7,
    today: Callable[[], date] = date.today,
) -> int:
    """Export a deterministic 20% round-2 relabel worksheet after the wait."""
    if not 0 < percent <= 100:
        raise ValueError("relabel percent must be greater than 0 and at most 100")
    if min_days < 0:
        raise ValueError("relabel min days must be zero or greater")
    base = Path(directory)
    candidates = load_candidates(base / "candidates.jsonl")
    labels = load_labels(base / "labels.jsonl")
    selected = select_relabel_cases(labels, fraction=percent / 100, seed=seed)
    if not selected:
        raise ValueError("no round-1 BROKE/OK labels available for relabel")
    remaining = [case_id for case_id in selected if (case_id, 2) not in labels]
    if not remaining:
        raise ValueError("all selected relabel cases already have round-2 labels")
    check_relabel_gap(labels, remaining, min_days=min_days, today=today)
    _write_worksheet_rows(candidates, remaining, Path(out_path))
    return len(remaining)


def _optional_choice(value: str, allowed: tuple[str, ...], field: str, line: int) -> str | None:
    text = value.strip()
    if not text:
        return None
    if text not in allowed:
        raise ValueError(f"line {line}: {field} must be one of {', '.join(allowed)}")
    return text


def _history_payload(previous: Label, replacement: Label, round_number: int) -> dict[str, Any]:
    return {
        "replaced_on": date.today().isoformat(),
        "replaced_by_round": round_number,
        "previous": previous.model_dump(mode="json"),
        "replacement": replacement.model_dump(mode="json"),
    }


def _append_history(path: Path, payload: dict[str, Any]) -> None:
    with path.open("a", encoding="utf-8", newline="\n") as handle:
        handle.write(json.dumps(payload, ensure_ascii=False) + "\n")
        handle.flush()


def _label_content(label: Label) -> dict[str, Any]:
    return label.model_dump(exclude={"labeled_at"})


def import_worksheet(
    directory: Path,
    source: Path,
    *,
    round: int = 1,
    replace: bool = False,
    min_days: int = 7,
    allow_early: bool = False,
    today: Callable[[], date] = date.today,
    annotator: str | None = None,
    now: Callable[[], str] = _utc_now,
    output: Callable[[str], None] | None = None,
) -> dict[str, int]:
    """Validate and import a filled worksheet into labels.jsonl."""
    if round < 1:
        raise ValueError("round must be one or greater")
    base = Path(directory)
    candidates = load_candidates(base / "candidates.jsonl")
    labels_path = base / "labels.jsonl"
    labels = load_labels(labels_path)
    source_path = Path(source)
    if not source_path.is_file():
        raise ValueError(f"worksheet not found: {source_path}")

    errors: list[str] = []
    pending: dict[tuple[str, int], Label] = {}
    blank = 0
    with source_path.open("r", encoding="utf-8-sig", newline="") as handle:
        reader = csv.DictReader(handle)
        fields = set(reader.fieldnames or ())
        if "case_id" not in fields or "label" not in fields:
            raise ValueError("worksheet must have case_id and label columns")
        for line, row in enumerate(reader, start=2):
            case_id = (row.get("case_id") or "").strip()
            raw_label = (row.get("label") or "").strip().upper()
            if not raw_label:
                blank += 1
                continue
            if not case_id:
                errors.append(f"line {line}: case_id is required")
                continue
            if case_id not in candidates:
                errors.append(f"line {line}: candidate not found: {case_id}")
                continue
            if raw_label not in LABEL_VALUES:
                errors.append(f"line {line}: label must be one of {', '.join(LABEL_VALUES)}")
                continue
            key = (case_id, round)
            if key in pending:
                errors.append(f"line {line}: duplicate case_id in worksheet: {case_id}")
                continue
            try:
                break_category = _optional_choice(
                    row.get("break_category") or "", BREAK_CATEGORIES, "break_category", line
                )
                evidence_kind = _optional_choice(
                    row.get("evidence_kind") or "", EVIDENCE_KINDS, "evidence_kind", line
                )
                exclude_reason = _optional_choice(
                    row.get("exclude_reason") or "", EXCLUDE_REASONS, "exclude_reason", line
                )
                row_annotator = (row.get("annotator") or "").strip()
                row_labeled_at = (row.get("labeled_at") or "").strip()
                label = Label(
                    case_id=case_id,
                    round=round,
                    label=raw_label,  # type: ignore[arg-type]
                    break_category=break_category,  # type: ignore[arg-type]
                    evidence_kind=evidence_kind,  # type: ignore[arg-type]
                    evidence=(row.get("evidence") or "").strip(),
                    exclude_reason=exclude_reason,  # type: ignore[arg-type]
                    labeled_on=today(),
                    notes=(row.get("notes") or "").strip(),
                    labeled_at=row_labeled_at or now(),
                    annotator=row_annotator or annotator,
                )
            except (ValidationError, ValueError) as exc:
                errors.append(f"line {line}: {_format_validation_error(exc)}")
                continue
            existing = labels.get(key)
            if (
                existing is not None
                and _label_content(existing) != _label_content(label)
                and not replace
            ):
                errors.append(
                    f"line {line}: existing label differs for {case_id} in round {round}; "
                    "pass --replace to overwrite"
                )
                continue
            pending[key] = label

    if errors:
        raise ValueError("worksheet import failed:\n" + "\n".join(errors))

    if round >= 2 and pending:
        case_ids = sorted({case_id for case_id, _ in pending})
        try:
            check_relabel_gap(
                labels,
                case_ids,
                min_days=min_days,
                today=today,
                now=_clock_from_iso(now),
            )
        except ValueError as exc:
            if not allow_early:
                raise
            warning = (
                f"WARNING: --allow-early: {exc}. Imported labels will be marked "
                "early_relabel: true."
            )
            if output is not None:
                output(warning)
            else:
                print(warning)
            pending = {
                key: label.model_copy(update={"notes": mark_early_relabel(label.notes)})
                for key, label in pending.items()
            }

    inserted = replaced = unchanged = 0
    history_records: list[dict[str, Any]] = []
    for key, label in sorted(pending.items()):
        existing = labels.get(key)
        if existing is not None and _label_content(existing) == _label_content(label):
            unchanged += 1
            continue
        if existing is None:
            inserted += 1
        else:
            replaced += 1
            history_records.append(_history_payload(existing, label, round))
        labels[key] = label

    if inserted or replaced:
        write_labels(labels_path, labels.values())
    if history_records:
        history_path = labels_path.with_name("labels.history.jsonl")
        for payload in history_records:
            _append_history(history_path, payload)
    return {
        "imported": inserted,
        "replaced": replaced,
        "unchanged": unchanged,
        "skipped_blank": blank,
    }
