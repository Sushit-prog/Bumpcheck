"""Resumable mining frame records and stratum metadata."""

from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any

FRAME_FILENAME = "frame.jsonl"


def load_frame(path: Path) -> dict[str, dict[str, Any]]:
    """Load frame records keyed by case_id."""
    if not path.is_file():
        return {}
    records: dict[str, dict[str, Any]] = {}
    for line in path.read_text(encoding="utf-8").splitlines():
        if not line.strip():
            continue
        try:
            payload = json.loads(line)
        except ValueError:
            continue
        if isinstance(payload, dict) and isinstance(payload.get("case_id"), str):
            records[payload["case_id"]] = payload
    return records


def write_frame(path: Path, records: dict[str, dict[str, Any]]) -> None:
    temp = path.with_name(path.name + ".tmp")
    try:
        with temp.open("w", encoding="utf-8", newline="\n") as handle:
            for case_id in sorted(records):
                handle.write(json.dumps(records[case_id], ensure_ascii=False) + "\n")
            handle.flush()
            os.fsync(handle.fileno())
        temp.replace(path)
    except BaseException:
        try:
            temp.unlink()
        except FileNotFoundError:
            pass
        raise


def stratum_for(split: str, sampled_by: str) -> str:
    return f"{split}:{sampled_by}"


def build_frame_record(
    *,
    case_id: str,
    repo: str,
    pr_number: int,
    split: str,
    sampled_by: str,
    outcome: str,
    record: dict[str, Any],
    bot: str | None = None,
    window_start: str = "",
    window_end: str = "",
    page: int | None = None,
    label_suggestion: str | None = None,
    reason: str | None = None,
) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "case_id": case_id,
        "repo": repo,
        "pr_number": pr_number,
        "split": split,
        "sampled_by": sampled_by,
        "stratum": stratum_for(split, sampled_by),
        "outcome": outcome,
        "record": record,
    }
    if bot:
        payload["bot"] = bot
    if window_start:
        payload["window_start"] = window_start
    if window_end:
        payload["window_end"] = window_end
    if page is not None:
        payload["page"] = page
    if label_suggestion is not None:
        payload["label_suggestion"] = label_suggestion
    if reason is not None:
        payload["reason"] = reason
    return payload


def restore_from_frame(
    frame: dict[str, dict[str, Any]],
    candidates: dict[str, dict[str, Any]],
    excluded: dict[str, dict[str, Any]],
) -> None:
    """Restore candidate/exclusion payloads when only the frame survived."""
    for case_id, entry in frame.items():
        record = entry.get("record")
        if not isinstance(record, dict):
            continue
        if entry.get("outcome") == "kept":
            candidates.setdefault(case_id, record)
        elif entry.get("outcome") == "excluded":
            excluded.setdefault(case_id, record)


def stratum_counts(frame: dict[str, dict[str, Any]]) -> dict[str, int]:
    counts: dict[str, int] = {}
    for entry in frame.values():
        stratum = str(entry.get("stratum") or "unknown")
        counts[stratum] = counts.get(stratum, 0) + 1
    return {key: counts[key] for key in sorted(counts)}
