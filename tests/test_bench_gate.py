from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from bumpcheck.bench.eval import RESULTS_SCHEMA_VERSION
from bumpcheck.bench.freeze import write_freeze
from bumpcheck.bench.gate import load_policy, render_gate, run_gate
from bumpcheck.bench.labels import load_candidates, load_labels

REGRESSION_DIR = Path(__file__).parent.parent / "bench" / "regression"


def _label(
    case_id: str,
    value: str,
    *,
    category: str | None = None,
    round_number: int = 1,
) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "case_id": case_id,
        "round": round_number,
        "label": value,
        "labeled_on": "2026-01-01",
    }
    if value == "BROKE":
        payload.update(
            {
                "break_category": category or "api_break",
                "evidence_kind": "log_names_package",
                "evidence": "log names package",
            }
        )
    elif value == "EXCLUDE":
        payload.update({"exclude_reason": "not_attributable", "evidence": "not relevant"})
    return payload


def _candidate(case_id: str, *, split: str = "test") -> dict[str, Any]:
    return {"case_id": case_id, "split": split}


def _fingerprint(value: str) -> dict[str, Any]:
    return {"id": value, "git_sha": value, "dirty": False, "source_sha256": value}


def _result(
    case_id: str,
    label_value: str,
    verdict: str,
    *,
    category: str | None = None,
    fingerprint: str = "fp",
    split: str = "test",
    error_kind: str | None = None,
) -> dict[str, Any]:
    return {
        "case_id": case_id,
        "label": label_value,
        "break_category": category,
        "split": split,
        "fingerprint": _fingerprint(fingerprint),
        "results_schema_version": RESULTS_SCHEMA_VERSION,
        "verdicts": {"bumpcheck": verdict, "always_safe": "SAFE", "semver_rule": "REVIEW"},
        "fired_rule_ids": {"bumpcheck": []},
        "error_kind": error_kind,
    }


def _write_jsonl(path: Path, rows: list[dict[str, Any]]) -> None:
    path.write_text("".join(json.dumps(row) + "\n" for row in rows), encoding="utf-8")


def _base(
    tmp_path: Path,
    *,
    labels: list[dict[str, Any]],
    candidates: list[dict[str, Any]],
    results: list[dict[str, Any]],
    policy: dict[str, Any] | None = None,
) -> Path:
    _write_jsonl(tmp_path / "candidates.jsonl", candidates)
    _write_jsonl(tmp_path / "labels.jsonl", labels)
    eval_dir = tmp_path / "eval"
    eval_dir.mkdir(parents=True, exist_ok=True)
    _write_jsonl(eval_dir / "results.jsonl", results)
    policy_path = tmp_path / "gate-policy.json"
    policy_path.write_text(
        json.dumps(policy or {"min_broke": 0, "min_ok": 0}),
        encoding="utf-8",
    )
    write_freeze(tmp_path, force=True)
    return tmp_path


def _passing_base(tmp_path: Path) -> Path:
    labels = [_label(f"b{i}", "BROKE") for i in range(5)]
    labels += [_label(f"o{i}", "OK") for i in range(10)]
    candidates = [_candidate(case_id) for case_id in (item["case_id"] for item in labels)]
    results = [_result(f"b{i}", "BROKE", "LIKELY_BREAKING", category="api_break") for i in range(5)]
    results += [_result(f"o{i}", "OK", "SAFE") for i in range(10)]
    return _base(
        tmp_path,
        labels=labels,
        candidates=candidates,
        results=results,
        policy={"min_broke": 5, "min_ok": 10},
    )


def test_gate_passes_with_zero_false_safe_and_sufficient_sample(tmp_path: Path) -> None:
    directory = _passing_base(tmp_path)

    result = run_gate(
        directory,
        split="test",
        policy_path=directory / "gate-policy.json",
        fingerprint=_fingerprint("fp"),
    )

    assert result.passed
    assert result.metrics["BROKE cases"] == 5
    assert result.metrics["OK cases"] == 10
    assert result.metrics["false-safe rate"].startswith("0/5")
    assert result.metrics["breakage recall"].startswith("5/5")


def test_gate_fails_on_false_safe_broke_case(tmp_path: Path) -> None:
    directory = _base(
        tmp_path,
        labels=[_label("o/r#1", "BROKE")],
        candidates=[_candidate("o/r#1")],
        results=[_result("o/r#1", "BROKE", "SAFE", category="api_break")],
        policy={"min_broke": 0, "min_ok": 0, "max_false_safe": 0},
    )

    result = run_gate(
        directory,
        split="test",
        policy_path=directory / "gate-policy.json",
        fingerprint=_fingerprint("fp"),
    )

    assert not result.passed
    checks = {check.name: check for check in result.checks}
    assert not checks["false_safe"].passed
    assert checks["false_safe"].detail == "1 of 1 BROKE cases"


def test_gate_fails_when_result_is_missing(tmp_path: Path) -> None:
    directory = _base(
        tmp_path,
        labels=[_label("o/r#1", "OK")],
        candidates=[_candidate("o/r#1")],
        results=[],
    )

    result = run_gate(
        directory,
        split="test",
        policy_path=directory / "gate-policy.json",
        fingerprint=_fingerprint("fp"),
    )

    checks = {check.name: check for check in result.checks}
    assert not checks["results_present"].passed
    assert checks["results_present"].detail == "o/r#1"


def test_gate_fails_on_stale_result(tmp_path: Path) -> None:
    directory = _base(
        tmp_path,
        labels=[_label("o/r#1", "OK")],
        candidates=[_candidate("o/r#1")],
        results=[_result("o/r#1", "OK", "SAFE", fingerprint="old")],
    )

    result = run_gate(
        directory,
        split="test",
        policy_path=directory / "gate-policy.json",
        fingerprint=_fingerprint("fp"),
    )

    checks = {check.name: check for check in result.checks}
    assert not checks["fresh_results"].passed
    assert checks["fresh_results"].detail == "o/r#1"


def test_gate_fails_on_disputed_label(tmp_path: Path) -> None:
    directory = _base(
        tmp_path,
        labels=[_label("o/r#1", "BROKE"), _label("o/r#1", "OK", round_number=2)],
        candidates=[_candidate("o/r#1")],
        results=[_result("o/r#1", "BROKE", "LIKELY_BREAKING", category="api_break")],
    )

    result = run_gate(
        directory,
        split="test",
        policy_path=directory / "gate-policy.json",
        fingerprint=_fingerprint("fp"),
    )

    checks = {check.name: check for check in result.checks}
    assert not checks["undisputed"].passed
    assert checks["undisputed"].detail == "o/r#1"


def test_gate_fails_on_evaluation_error(tmp_path: Path) -> None:
    directory = _base(
        tmp_path,
        labels=[_label("o/r#1", "BROKE")],
        candidates=[_candidate("o/r#1")],
        results=[
            _result(
                "o/r#1",
                "BROKE",
                "UNKNOWN",
                category="api_break",
                error_kind="no_wheel",
            )
        ],
    )

    result = run_gate(
        directory,
        split="test",
        policy_path=directory / "gate-policy.json",
        fingerprint=_fingerprint("fp"),
    )

    checks = {check.name: check for check in result.checks}
    assert not checks["errors"].passed
    assert checks["errors"].detail == "1 of 1 evaluated"


def test_gate_allows_unknown_and_reports_abstention(tmp_path: Path) -> None:
    directory = _base(
        tmp_path,
        labels=[_label("o/r#1", "BROKE")],
        candidates=[_candidate("o/r#1")],
        results=[_result("o/r#1", "BROKE", "UNKNOWN", category="api_break")],
    )

    result = run_gate(
        directory,
        split="test",
        policy_path=directory / "gate-policy.json",
        fingerprint=_fingerprint("fp"),
    )

    assert result.passed
    assert result.metrics["false-safe rate"].startswith("0/1")
    assert result.metrics["UNKNOWN abstention"].startswith("1/1")


def test_gate_fails_below_minimum_sample(tmp_path: Path) -> None:
    directory = _base(
        tmp_path,
        labels=[_label("o/r#1", "BROKE"), _label("o/r#2", "OK")],
        candidates=[_candidate("o/r#1"), _candidate("o/r#2")],
        results=[
            _result("o/r#1", "BROKE", "LIKELY_BREAKING", category="api_break"),
            _result("o/r#2", "OK", "SAFE"),
        ],
        policy={"min_broke": 2, "min_ok": 1},
    )

    result = run_gate(
        directory,
        split="test",
        policy_path=directory / "gate-policy.json",
        fingerprint=_fingerprint("fp"),
    )

    checks = {check.name: check for check in result.checks}
    assert not checks["sample_size"].passed
    assert "BROKE=1 (min 2)" in checks["sample_size"].detail


def test_gate_detects_expected_verdict_regression_and_scope(tmp_path: Path) -> None:
    directory = _base(
        tmp_path,
        labels=[_label("o/r#1", "BROKE")],
        candidates=[_candidate("o/r#1")],
        results=[_result("o/r#1", "BROKE", "LIKELY_BREAKING", category="api_break")],
        policy={"expected_verdicts": {"o/r#1": "REVIEW"}},
    )

    result = run_gate(
        directory,
        split="test",
        policy_path=directory / "gate-policy.json",
        fingerprint=_fingerprint("fp"),
    )

    checks = {check.name: check for check in result.checks}
    assert not checks["expected_verdicts"].passed
    assert "expected REVIEW, got LIKELY_BREAKING" in checks["expected_verdicts"].detail

    (tmp_path / "scope").mkdir(parents=True, exist_ok=True)
    directory = _base(
        tmp_path / "scope",
        labels=[_label("o/r#1", "OK")],
        candidates=[_candidate("o/r#1")],
        results=[_result("o/r#1", "OK", "SAFE")],
        policy={"expected_verdicts": {"o/r#9": "SAFE"}},
    )
    result = run_gate(
        directory,
        split="test",
        policy_path=directory / "gate-policy.json",
        fingerprint=_fingerprint("fp"),
    )

    checks = {check.name: check for check in result.checks}
    assert not checks["policy_scope"].passed


def test_gate_rejects_unknown_policy_key(tmp_path: Path) -> None:
    directory = _base(
        tmp_path,
        labels=[_label("o/r#1", "OK")],
        candidates=[_candidate("o/r#1")],
        results=[_result("o/r#1", "OK", "SAFE")],
        policy={"min_ok": 1, "maximum_false_safe": 0},
    )

    try:
        run_gate(
            directory,
            split="test",
            policy_path=directory / "gate-policy.json",
            fingerprint=_fingerprint("fp"),
        )
    except ValueError as exc:
        assert "unknown policy keys: maximum_false_safe" in str(exc)
    else:
        raise AssertionError("expected ValueError")


def test_render_gate_markdown_and_json(tmp_path: Path) -> None:
    directory = _passing_base(tmp_path)
    result = run_gate(
        directory,
        split="test",
        policy_path=directory / "gate-policy.json",
        fingerprint=_fingerprint("fp"),
    )

    markdown = render_gate(result, output_format="markdown")
    payload = json.loads(render_gate(result, output_format="json"))

    assert markdown.startswith("# Benchmark gate report")
    assert "- passed: yes" in markdown
    assert "| false_safe | PASS |" in markdown
    assert payload["passed"] is True
    assert payload["split"] == "test"
    assert payload["metrics"]["BROKE cases"] == 5


def test_committed_regression_dataset_loads_and_matches_policy() -> None:
    candidates = load_candidates(REGRESSION_DIR / "candidates.jsonl")
    labels = load_labels(REGRESSION_DIR / "labels.jsonl")
    policy = load_policy(REGRESSION_DIR / "gate-policy.json")

    assert candidates
    assert 10 <= len(candidates) <= 15
    assert all(candidate.get("split") == "dev" for candidate in candidates.values())
    broke = [label for label in labels.values() if label.label == "BROKE"]
    ok = [label for label in labels.values() if label.label == "OK"]
    assert len(broke) >= 5
    assert len(ok) >= 10

    expected_verdicts = policy["expected_verdicts"]
    assert expected_verdicts
    assert set(expected_verdicts) <= set(candidates)
