"""Regression gate for held-out benchmark splits."""

from __future__ import annotations

import json
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any, Mapping

from bumpcheck.bench.eval import (
    RESULTS_SCHEMA_VERSION,
    _label_records,
    current_fingerprint,
    load_results,
)
from bumpcheck.bench.freeze import require_frozen_pipeline
from bumpcheck.bench.labels import load_candidates, load_labels
from bumpcheck.bench.report import _join_current_labels, _table, _verdict, format_rate

DEFAULT_POLICY: dict[str, Any] = {
    "min_broke": 5,
    "min_ok": 10,
    "max_false_safe": 0,
    "max_errors": 0,
    "require_current_fingerprint": True,
    "expected_verdicts": {},
}
_INT_KEYS = ("min_broke", "min_ok", "max_false_safe", "max_errors")
_BOOL_KEYS = ("require_current_fingerprint",)
_VERDICTS = frozenset({"SAFE", "REVIEW", "LIKELY_BREAKING", "UNKNOWN"})


@dataclass(frozen=True)
class GateCheck:
    name: str
    passed: bool
    detail: str


@dataclass(frozen=True)
class GateResult:
    split: str
    policy_path: Path | None
    policy: dict[str, Any]
    checks: tuple[GateCheck, ...]
    metrics: dict[str, Any]

    @property
    def passed(self) -> bool:
        return all(check.passed for check in self.checks)


def load_policy(path: Path | None) -> dict[str, Any]:
    policy = dict(DEFAULT_POLICY)
    policy["expected_verdicts"] = {}
    if path is None:
        return policy
    if not path.is_file():
        raise ValueError(f"policy file not found: {path}")
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except ValueError as exc:
        raise ValueError(f"invalid policy JSON: {exc}") from exc
    if not isinstance(payload, dict):
        raise ValueError("policy must be a JSON object")
    unknown = sorted(set(payload) - set(DEFAULT_POLICY))
    if unknown:
        raise ValueError("unknown policy keys: " + ", ".join(unknown))
    for key in _INT_KEYS:
        if key not in payload:
            continue
        value = payload[key]
        if isinstance(value, bool) or not isinstance(value, int) or value < 0:
            raise ValueError(f"policy {key} must be a non-negative integer")
        policy[key] = value
    for key in _BOOL_KEYS:
        if key not in payload:
            continue
        value = payload[key]
        if not isinstance(value, bool):
            raise ValueError(f"policy {key} must be a boolean")
        policy[key] = value
    expected = payload.get("expected_verdicts", {})
    if not isinstance(expected, dict):
        raise ValueError("policy expected_verdicts must be an object")
    normalized: dict[str, str] = {}
    for case_id, verdict in expected.items():
        if not isinstance(case_id, str) or not isinstance(verdict, str) or verdict not in _VERDICTS:
            raise ValueError("policy expected_verdicts must map case ids to BumpCheck verdicts")
        normalized[case_id] = verdict
    policy["expected_verdicts"] = normalized
    return policy


def _split_matches(candidate_split: str, requested: str) -> bool:
    return requested == "all" or candidate_split == requested


def _detail(values: list[str]) -> str:
    return ", ".join(values) if values else "none"


def run_gate(
    directory: Path,
    *,
    split: str = "test",
    policy_path: Path | None = None,
    fingerprint: Mapping[str, Any] | None = None,
    acknowledge_unfrozen: bool = False,
    project_root: Path | None = None,
) -> GateResult:
    base = Path(directory)
    if split == "test":
        require_frozen_pipeline(
            base,
            acknowledge_unfrozen=acknowledge_unfrozen,
            project_root=project_root,
        )
    policy = load_policy(policy_path)
    candidates = load_candidates(base / "candidates.jsonl")
    labels = load_labels(base / "labels.jsonl")
    results = load_results(base / "eval" / "results.jsonl")
    current = dict(fingerprint) if fingerprint is not None else current_fingerprint()

    truths = _label_records(labels)
    expected_ids: set[str] = set()
    disputed_ids: set[str] = set()
    for case_id, truth in truths.items():
        candidate = candidates.get(case_id)
        if candidate is None:
            continue
        if not _split_matches(str(candidate.get("split") or "dev"), split):
            continue
        expected_ids.add(case_id)
        if truth.get("disputed"):
            disputed_ids.add(case_id)

    split_results = [
        record for record in results if split == "all" or str(record.get("split") or "dev") == split
    ]
    joined, ignored = _join_current_labels(split_results, labels)
    by_case = {str(record.get("case_id") or ""): record for record in joined}
    missing = sorted(expected_ids - set(by_case))
    disputed = sorted(
        disputed_ids
        | {case_id for case_id, record in by_case.items() if record.get("label") == "DISPUTED"}
    )

    stale: list[str] = []
    for case_id, record in by_case.items():
        schema_ok = record.get("results_schema_version") == RESULTS_SCHEMA_VERSION
        fingerprint_ok = record.get("fingerprint") == current
        if not schema_ok or (policy["require_current_fingerprint"] and not fingerprint_ok):
            stale.append(case_id)
    stale.sort()

    error_details = sorted(
        f"{case_id}: {record.get('error_kind')}"
        for case_id, record in by_case.items()
        if record.get("error_kind") not in (None, "", "none")
    )
    scored = [record for record in by_case.values() if record.get("label") in {"BROKE", "OK"}]
    broke = [record for record in scored if record.get("label") == "BROKE"]
    ok = [record for record in scored if record.get("label") == "OK"]
    false_safe = sorted(
        str(record.get("case_id")) for record in broke if _verdict(record, "bumpcheck") == "SAFE"
    )
    unknown = sorted(
        str(record.get("case_id"))
        for record in scored
        if _verdict(record, "bumpcheck") == "UNKNOWN"
    )
    recall = sum(
        1 for record in broke if _verdict(record, "bumpcheck") in {"REVIEW", "LIKELY_BREAKING"}
    )
    safe_all = [record for record in by_case.values() if _verdict(record, "bumpcheck") == "SAFE"]
    safe_ok = [record for record in safe_all if record.get("label") == "OK"]

    expected_verdicts: dict[str, str] = policy["expected_verdicts"]
    unexpected_expected_ids = sorted(set(expected_verdicts) - expected_ids)
    verdict_mismatches: list[str] = []
    for case_id, expected_verdict in expected_verdicts.items():
        record = by_case.get(case_id)
        if record is None:
            continue
        actual = _verdict(record, "bumpcheck")
        if actual != expected_verdict:
            verdict_mismatches.append(f"{case_id}: expected {expected_verdict}, got {actual}")
    verdict_mismatches.sort()

    checks = (
        GateCheck(
            "labeled_cases",
            bool(expected_ids),
            f"{len(expected_ids)} labeled cases in split {split}",
        ),
        GateCheck("results_present", not missing, _detail(missing)),
        GateCheck("current_labels", ignored == 0, f"{ignored} ignored result rows"),
        GateCheck("undisputed", not disputed, _detail(disputed)),
        GateCheck("fresh_results", not stale, _detail(stale)),
        GateCheck(
            "errors",
            len(error_details) <= policy["max_errors"],
            f"{len(error_details)} of {len(scored)} evaluated",
        ),
        GateCheck(
            "sample_size",
            len(broke) >= policy["min_broke"] and len(ok) >= policy["min_ok"],
            f"BROKE={len(broke)} (min {policy['min_broke']}), "
            f"OK={len(ok)} (min {policy['min_ok']})",
        ),
        GateCheck(
            "false_safe",
            len(false_safe) <= policy["max_false_safe"],
            f"{len(false_safe)} of {len(broke)} BROKE cases",
        ),
        GateCheck("policy_scope", not unexpected_expected_ids, _detail(unexpected_expected_ids)),
        GateCheck("expected_verdicts", not verdict_mismatches, _detail(verdict_mismatches)),
    )
    metrics: dict[str, Any] = {
        "results": len(by_case),
        "BROKE cases": len(broke),
        "OK cases": len(ok),
        "false-safe rate": format_rate(len(false_safe), len(broke)),
        "breakage recall": format_rate(recall, len(broke)),
        "SAFE precision": format_rate(len(safe_ok), len(safe_all)),
        "UNKNOWN abstention": format_rate(len(unknown), len(scored)),
        "errors": error_details,
        "disputed": disputed,
        "stale": stale,
        "ignored": ignored,
        "missing": missing,
        "false-safe cases": false_safe,
        "UNKNOWN cases": unknown,
        "expected verdict mismatches": verdict_mismatches,
    }
    return GateResult(
        split=split,
        policy_path=policy_path,
        policy=policy,
        checks=checks,
        metrics=metrics,
    )


def _metric_text(value: Any) -> str:
    if isinstance(value, list):
        return _detail([str(item) for item in value])
    if value is None:
        return "none"
    return str(value)


def render_gate_markdown(result: GateResult) -> str:
    lines = [
        "# Benchmark gate report",
        "",
        f"- passed: {'yes' if result.passed else 'no'}",
        f"- split: {result.split}",
        f"- policy: {result.policy_path or 'defaults'}",
        "",
        "## Metrics",
        "",
        _table(
            ["metric", "value"],
            [[name, _metric_text(value)] for name, value in result.metrics.items()],
        ),
        "",
        "## Checks",
        "",
        _table(
            ["check", "status", "detail"],
            [
                [check.name, "PASS" if check.passed else "FAIL", check.detail]
                for check in result.checks
            ],
        ),
    ]
    return "\n".join(lines)


def render_gate_json(result: GateResult) -> str:
    payload = asdict(result)
    payload["passed"] = result.passed
    payload["policy_path"] = str(result.policy_path) if result.policy_path is not None else None
    return json.dumps(payload, ensure_ascii=False, sort_keys=True, indent=2)


def render_gate(result: GateResult, *, output_format: str = "markdown") -> str:
    if output_format == "json":
        return render_gate_json(result)
    if output_format == "markdown":
        return render_gate_markdown(result)
    raise ValueError(f"unsupported gate output format: {output_format}")
