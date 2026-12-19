"""Golden verdict hash for the offline regression fixtures.

Any change to a verdict produced by these fixtures must be paired with a
``PIPELINE_VERSION`` bump and an update to the two golden constants in
``bumpcheck.verdict``.
"""

from __future__ import annotations

import hashlib
import json
from pathlib import Path

from bumpcheck.apidiff import ApiDiffResult
from bumpcheck.check import check
from bumpcheck.projectpython import ProjectPythonSet
from bumpcheck.verdict import (
    PIPELINE_GOLDEN_VERDICTS_SHA256,
    PIPELINE_GOLDEN_VERSION,
    PIPELINE_VERSION,
    CheckResult,
)

FIXTURES = Path(__file__).parent / "fixtures" / "offline_regressions"


def _uv_lock(*packages: tuple[str, str]) -> str:
    return "".join(
        f'[[package]]\nname = "{name}"\nversion = "{version}"\n\n' for name, version in packages
    )


def _api_diff(case: str) -> ApiDiffResult:
    return ApiDiffResult.model_validate_json(
        (FIXTURES / case / "diff.json").read_text(encoding="utf-8")
    )


def _run(
    repo: Path,
    api: ApiDiffResult,
    project: ProjectPythonSet | None = None,
) -> CheckResult:
    return check(
        repo,
        _uv_lock((api.package, api.old_version)),
        _uv_lock((api.package, api.new_version)),
        "uv.lock",
        diff_fn=lambda *_args, **_kwargs: api,
        project_python_fn=lambda _: project or ProjectPythonSet(source="unknown", status="unknown"),
    )


def _source_repo(root: Path, source: str) -> Path:
    repo = root / "repo"
    repo.mkdir(parents=True)
    (repo / "app.py").write_text(source, encoding="utf-8")
    return repo


def golden_cases(tmp_path: Path) -> list[CheckResult]:
    idna = _api_diff("idna_removed_label")
    project = ProjectPythonSet(
        source="ci_matrix",
        status="explicit",
        versions=("3.8", "3.9", "3.10"),
    )
    return [
        _run(FIXTURES / "idna_removed_label" / "repo", idna),
        _run(
            _source_repo(
                tmp_path / "exact",
                "from idna.core import valid_string_length\n\n"
                'valid_string_length("example.com", label=1)\n',
            ),
            idna,
        ),
        _run(_source_repo(tmp_path / "safe", "value = 1\n"), idna),
        _run(tmp_path / "empty", idna),
        _run(_source_repo(tmp_path / "no-api-diff", "value = 1\n"), _api_diff("no_api_diff")),
        _run(
            _source_repo(tmp_path / "python-support", "value = 1\n"),
            _api_diff("python_version_support"),
            project=project,
        ),
    ]


def golden_digest(results: list[CheckResult]) -> str:
    payload = [result.model_dump(mode="json", exclude={"pipeline_version"}) for result in results]
    encoded = json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def test_pipeline_version_matches_golden() -> None:
    assert PIPELINE_VERSION == PIPELINE_GOLDEN_VERSION


def test_offline_verdicts_match_golden(tmp_path: Path) -> None:
    digest = golden_digest(golden_cases(tmp_path))

    assert digest == PIPELINE_GOLDEN_VERDICTS_SHA256, (
        "offline regression verdicts changed; bump PIPELINE_VERSION and update "
        "PIPELINE_GOLDEN_VERSION / PIPELINE_GOLDEN_VERDICTS_SHA256"
    )
