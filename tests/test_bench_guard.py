from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest
from typer.testing import CliRunner

import bumpcheck.verdict as verdict_module
from bumpcheck import cli
from bumpcheck.bench import eval as bench_eval
from bumpcheck.bench import freeze as bench_freeze
from bumpcheck.bench.eval import RESULTS_SCHEMA_VERSION
from bumpcheck.bench.freeze import FreezeError, write_freeze
from bumpcheck.bench.gate import GateResult, run_gate
from bumpcheck.cli import app

runner = CliRunner()
REGRESSION_DIR = Path(__file__).parent.parent / "bench" / "regression"
FINGERPRINT = {"id": "fp", "git_sha": "abc", "dirty": False, "source_sha256": "x"}


def _write_jsonl(path: Path, rows: list[dict[str, Any]]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("".join(json.dumps(row) + "\n" for row in rows), encoding="utf-8")


def _base(tmp_path: Path, *, freeze: bool = True, split: str = "test") -> Path:
    _write_jsonl(
        tmp_path / "candidates.jsonl",
        [{"case_id": "owner/repo#1", "repo": "owner/repo", "pr_number": 1, "split": split}],
    )
    _write_jsonl(
        tmp_path / "labels.jsonl",
        [
            {
                "case_id": "owner/repo#1",
                "round": 1,
                "label": "OK",
                "labeled_on": "2026-01-01",
            }
        ],
    )
    _write_jsonl(
        tmp_path / "eval" / "results.jsonl",
        [
            {
                "case_id": "owner/repo#1",
                "label": "OK",
                "break_category": None,
                "split": split,
                "fingerprint": FINGERPRINT,
                "results_schema_version": RESULTS_SCHEMA_VERSION,
                "verdicts": {
                    "bumpcheck": "SAFE",
                    "always_safe": "SAFE",
                    "semver_rule": "SAFE",
                },
                "fired_rule_ids": {"bumpcheck": []},
                "error_kind": None,
            }
        ],
    )
    (tmp_path / "gate-policy.json").write_text(
        json.dumps({"min_broke": 0, "min_ok": 0}), encoding="utf-8"
    )
    if freeze:
        write_freeze(tmp_path)
    return tmp_path


def _runner(payload: dict[str, Any], timeout: float) -> dict[str, Any]:
    return {
        "verdicts": {"bumpcheck": "SAFE", "always_safe": "SAFE", "semver_rule": "SAFE"},
        "fired_rule_ids": {"bumpcheck": []},
        "evidence_refs": [],
        "parse_failures": 0,
        "runtime_s": 0.1,
        "error_kind": None,
        "snapshot_status": "complete",
    }


def _guard_calls(directory: Path, *, acknowledge: bool = False) -> None:
    bench_eval.evaluate(
        directory,
        split="test",
        fingerprint=FINGERPRINT,
        runner=_runner,
        acknowledge_unfrozen=acknowledge,
    )
    run_gate(
        directory,
        split="test",
        policy_path=directory / "gate-policy.json",
        fingerprint=FINGERPRINT,
        acknowledge_unfrozen=acknowledge,
    )


def test_test_split_refuses_missing_freeze_manifest(tmp_path: Path) -> None:
    directory = _base(tmp_path, freeze=False)

    with pytest.raises(FreezeError, match="FREEZE.json not found"):
        bench_eval.evaluate(directory, split="test", runner=_runner)
    with pytest.raises(FreezeError, match="FREEZE.json not found"):
        run_gate(
            directory,
            split="test",
            policy_path=directory / "gate-policy.json",
            fingerprint=FINGERPRINT,
        )


def test_test_split_passes_with_unchanged_hashes(tmp_path: Path) -> None:
    directory = _base(tmp_path)
    _guard_calls(directory)
    assert (directory / "eval" / "results.jsonl").is_file()


def test_changed_file_fails_without_acknowledge_and_passes_with_flag(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    directory = _base(tmp_path)
    real_hashes = bench_freeze.pipeline_hashes

    def changed_hashes(project_root: Path | None = None) -> dict[str, str]:
        hashes = real_hashes(project_root)
        hashes["verdict.py"] = "changed"
        return hashes

    monkeypatch.setattr(bench_freeze, "pipeline_hashes", changed_hashes)

    with pytest.raises(FreezeError, match="pipeline file changed: verdict.py"):
        bench_eval.evaluate(directory, split="test", runner=_runner)
    with pytest.raises(FreezeError, match="pipeline file changed: verdict.py"):
        run_gate(
            directory,
            split="test",
            policy_path=directory / "gate-policy.json",
            fingerprint=FINGERPRINT,
        )

    _guard_calls(directory, acknowledge=True)


def test_changed_pipeline_version_fails_without_flag_and_passes_with_flag(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    directory = _base(tmp_path)
    monkeypatch.setattr(verdict_module, "PIPELINE_VERSION", "9.9.9-test")

    with pytest.raises(FreezeError, match="PIPELINE_VERSION mismatch"):
        bench_eval.evaluate(directory, split="test", runner=_runner)
    with pytest.raises(FreezeError, match="PIPELINE_VERSION mismatch"):
        run_gate(
            directory,
            split="test",
            policy_path=directory / "gate-policy.json",
            fingerprint=FINGERPRINT,
        )

    _guard_calls(directory, acknowledge=True)


def test_dev_split_and_regression_gate_are_unaffected_by_guard(tmp_path: Path) -> None:
    directory = _base(tmp_path, freeze=False, split="dev")

    records = bench_eval.evaluate(directory, split="dev", fingerprint=FINGERPRINT, runner=_runner)
    assert records[0]["label"] == "OK"
    result = run_gate(
        directory,
        split="dev",
        policy_path=directory / "gate-policy.json",
        fingerprint=FINGERPRINT,
    )
    assert result.split == "dev"

    assert not (REGRESSION_DIR / "FREEZE.json").exists()
    regression = run_gate(
        REGRESSION_DIR,
        split="dev",
        policy_path=REGRESSION_DIR / "gate-policy.json",
    )
    assert regression.split == "dev"


def test_cli_eval_and_gate_refuse_missing_manifest_for_test_split(tmp_path: Path) -> None:
    directory = _base(tmp_path, freeze=False)

    evaluated = runner.invoke(app, ["bench", "eval", "--dir", str(directory), "--split", "test"])
    assert evaluated.exit_code == 2
    assert "FREEZE.json not found" in evaluated.output

    gated = runner.invoke(app, ["bench", "gate", "--dir", str(directory), "--split", "test"])
    assert gated.exit_code == 2
    assert "FREEZE.json not found" in gated.output


def test_cli_acknowledge_unfrozen_flag_is_passed_to_eval_and_gate(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    directory = _base(tmp_path)
    captured: list[dict[str, Any]] = []

    def fake_eval(*args: Any, **kwargs: Any) -> list[dict[str, Any]]:
        captured.append(kwargs)
        return []

    def fake_gate(*args: Any, **kwargs: Any) -> GateResult:
        captured.append(kwargs)
        return GateResult(
            split="test",
            policy_path=None,
            policy={},
            checks=(),
            metrics={},
        )

    monkeypatch.setattr(cli, "run_eval", fake_eval)
    monkeypatch.setattr(cli, "run_gate", fake_gate)

    evaluated = runner.invoke(
        app,
        [
            "bench",
            "eval",
            "--dir",
            str(directory),
            "--split",
            "test",
            "--acknowledge-unfrozen",
        ],
    )
    assert evaluated.exit_code == 0, evaluated.output
    gated = runner.invoke(
        app,
        [
            "bench",
            "gate",
            "--dir",
            str(directory),
            "--split",
            "test",
            "--acknowledge-unfrozen",
        ],
    )
    assert gated.exit_code == 0, gated.output
    assert captured[0]["acknowledge_unfrozen"] is True
    assert captured[1]["acknowledge_unfrozen"] is True


def test_freeze_is_not_auto_run_by_eval_or_gate(tmp_path: Path) -> None:
    directory = _base(tmp_path)
    (directory / "FREEZE.json").unlink()
    with pytest.raises(FreezeError, match="FREEZE.json not found"):
        bench_eval.evaluate(directory, split="test", runner=_runner)
    assert not (directory / "FREEZE.json").exists()
