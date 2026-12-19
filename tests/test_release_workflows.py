from __future__ import annotations

from pathlib import Path
from typing import Any

import yaml

ROOT = Path(__file__).parent.parent
WORKFLOWS = ROOT / ".github" / "workflows"


def _load_workflow(name: str) -> dict[str, Any]:
    data = yaml.safe_load((WORKFLOWS / name).read_text(encoding="utf-8"))
    if True in data:
        data["on"] = data.pop(True)
    return data


def _as_list(value: Any) -> list[str]:
    if isinstance(value, str):
        return [value]
    return list(value)


def _jobs_using(workflow: dict[str, Any], action_prefix: str) -> set[str]:
    return {
        name
        for name, job in workflow["jobs"].items()
        if any(str(step.get("uses", "")).startswith(action_prefix) for step in job.get("steps", []))
    }


def test_post_release_smoke_exposes_reusable_and_manual_triggers() -> None:
    triggers = _load_workflow("post-release-smoke.yml")["on"]
    assert "release" in triggers
    assert "workflow_dispatch" in triggers
    assert "workflow_call" in triggers

    version_input = triggers["workflow_call"]["inputs"]["version"]
    assert version_input["required"] is True
    assert version_input["type"] == "string"


def test_post_release_smoke_checks_out_resolved_version() -> None:
    workflow = _load_workflow("post-release-smoke.yml")
    steps = workflow["jobs"]["action-default"]["steps"]
    checkout = next(step for step in steps if step.get("name") == "Check out released action")
    assert checkout["with"]["ref"] == "v${{ steps.version.outputs.version }}"


def test_release_calls_smoke_after_publishing() -> None:
    workflow = _load_workflow("release.yml")
    jobs = workflow["jobs"]
    smoke = jobs["smoke"]

    publish_jobs = _jobs_using(workflow, "pypa/gh-action-pypi-publish@")
    release_jobs = _jobs_using(workflow, "softprops/action-gh-release@")
    assert publish_jobs == {"publish"}
    assert release_jobs <= set(_as_list(smoke["needs"]))

    assert smoke["uses"] == "./.github/workflows/post-release-smoke.yml"
    assert publish_jobs <= set(_as_list(smoke["needs"]))
    assert smoke["with"]["version"]
    assert smoke.get("secrets") != "inherit"


def test_release_id_token_write_is_only_on_publish_job() -> None:
    workflow = _load_workflow("release.yml")
    id_token_jobs = {
        name
        for name, job in workflow["jobs"].items()
        if job.get("permissions", {}).get("id-token") == "write"
    }
    assert id_token_jobs == {"publish"}
