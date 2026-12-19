"""Contract tests for the composite GitHub Action and its workflows."""

from __future__ import annotations

import re
import tomllib
from pathlib import Path

import yaml
from packaging.version import Version

ROOT = Path(__file__).parent.parent
ACTION = ROOT / "action.yml"
WORKFLOWS = ROOT / ".github" / "workflows"

# The action default may lag the project version during a release commit: it
# must be a pinned version that this source tree supports and the validation
# guard accepts. Keep this test offline.
EXACT_PINNED_VERSION_RE = re.compile(r"^[0-9]+\.[0-9]+\.[0-9]+([._+-]?[0-9A-Za-z.-]+)?$")
SETUP_UV_SHA = "29b21a839666e60d6a2015b4010b35b7911d3590"
SHA_RE = re.compile(r"@[0-9a-f]{40}$")
USES_RE = re.compile(r"^\s*uses:\s*(\S+)\s*(?:#.*)?$", re.MULTILINE)


def _load_action() -> dict:
    return yaml.safe_load(ACTION.read_text(encoding="utf-8"))


def _steps(action: dict) -> list[dict]:
    return action["runs"]["steps"]


def _run_scripts(action: dict) -> list[str]:
    return [step["run"] for step in _steps(action) if "run" in step]


def _uses(action: dict) -> list[str]:
    return [step["uses"] for step in _steps(action) if "uses" in step]


def _step(action: dict, name: str) -> dict:
    for step in _steps(action):
        if step.get("name") == name:
            return step
    raise AssertionError(f"step not found: {name}")


def _project_version() -> str:
    data = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    return data["project"]["version"]


def test_action_is_composite() -> None:
    assert _load_action()["runs"]["using"] == "composite"


def test_action_never_runs_uv_sync_or_uv_run() -> None:
    for script in _run_scripts(_load_action()):
        assert not re.search(r"\buv\s+sync\b", script)
        assert not re.search(r"\buv\s+run\b", script)


def test_action_installs_a_pinned_published_package() -> None:
    install = _step(_load_action(), "Install BumpCheck")
    assert re.search(r"uv tool install .*bumpcheck-py==", install["run"])

    default = _load_action()["inputs"]["bumpcheck-version"]["default"]
    assert isinstance(default, str)
    assert EXACT_PINNED_VERSION_RE.fullmatch(default)
    assert default.lower() != "latest"
    assert not any(char in default for char in " <>=!~*")
    parsed = Version(default)
    assert str(parsed)
    assert parsed <= Version(_project_version())


def test_action_passes_inputs_through_env_not_run_interpolation() -> None:
    for script in _run_scripts(_load_action()):
        assert "${{ inputs." not in script


def test_action_checkouts_base_at_depth_one() -> None:
    base = _step(_load_action(), "Check out base ref")
    assert base["with"]["fetch-depth"] == 1
    assert base["with"]["path"] == ".bumpcheck/base"


def test_action_supports_local_fixture_mode() -> None:
    action = _load_action()
    for name in ("base-path", "head-path"):
        assert name in action["inputs"]
        assert action["inputs"][name]["default"] == ""

    pr = _step(action, "Check pull request context")
    assert "BASE_PATH" in pr["env"]
    assert "HEAD_PATH" in pr["env"]
    assert "mode=pr" in pr["run"]
    assert "mode=local" in pr["run"]

    for name in ("Check out base ref", "Check out PR head"):
        assert _step(action, name)["if"] == "steps.pr.outputs.mode == 'pr'"

    validate = _step(action, "Validate inputs")
    assert "MODE" in validate["env"]
    assert "WORKSPACE" in validate["env"]
    assert "validate_tree" in validate["run"]

    run = _step(action, "Run BumpCheck")
    assert "MODE" in run["env"]
    assert "BASE_PATH" in run["env"]
    assert "HEAD_PATH" in run["env"]
    assert "$WORKSPACE/$BASE_PATH/$LOCKFILE" in run["run"]
    assert "$WORKSPACE/$HEAD_PATH/$LOCKFILE" in run["run"]


def test_action_uses_a_persisted_cache_with_restore_prefix() -> None:
    cache = _step(_load_action(), "Restore API-diff cache")
    assert cache["uses"].startswith("actions/cache@")
    assert cache["with"]["path"] == ".bumpcheck-cache"
    assert "bumpcheck-" in cache["with"]["key"]
    assert "run_id" in cache["with"]["key"]
    assert "bumpcheck-" in cache["with"]["restore-keys"]


def test_action_run_step_points_at_the_cached_directory() -> None:
    run = _step(_load_action(), "Run BumpCheck")
    assert run["env"]["BUMPCHECK_CACHE"].endswith("/.bumpcheck-cache")


def test_action_caps_the_cache() -> None:
    trim = _step(_load_action(), "Trim API-diff cache")
    assert "CACHE_MAX_MB" in trim["env"]
    assert "rm -f" in trim["run"]


def test_action_forwards_fail_on_unknown() -> None:
    action = _load_action()
    assert action["inputs"]["fail-on-unknown"]["default"] == "true"
    run = _step(action, "Run BumpCheck")
    assert "FAIL_ON_UNKNOWN" in run["env"]
    assert "--no-fail-on-unknown" in run["run"]


def test_action_validates_inputs_and_rejects_unsafe_lockfiles() -> None:
    validate = _step(_load_action(), "Validate inputs")
    script = validate["run"]
    for value in ("uv.lock", "poetry.lock", "requirements", "LIKELY_BREAKING", "REVIEW"):
        assert value in script
    assert "= /*" in script
    assert '".."' in script


def test_action_guards_fail_on_unknown_min_version() -> None:
    action = _load_action()
    validate = _step(action, "Validate inputs")
    script = validate["run"]
    assert "fail-on-unknown" in script
    assert "0.1.3" in script
    assert "sort -V" in script
    assert "requires bumpcheck-version >= 0.1.3" in script
    # Guard minimum must never exceed the version this source tree ships.
    assert Version("0.1.3") <= Version(_project_version())


def test_action_default_is_not_below_guard_minimum() -> None:
    action = _load_action()
    default = Version(action["inputs"]["bumpcheck-version"]["default"])
    validate_script = _step(action, "Validate inputs")["run"]
    match = re.search(r"requires bumpcheck-version >= ([0-9A-Za-z._+-]+)", validate_script)
    assert match is not None
    minimum = Version(match.group(1))
    assert default >= minimum
    assert minimum <= Version(_project_version())


def test_action_skip_guard_handles_missing_and_unchanged_lockfiles() -> None:
    script = _step(_load_action(), "Run BumpCheck")["run"]
    assert "not found in either" in script
    assert "cmp -s" in script
    assert "overall=SKIPPED" in script


def test_action_always_writes_a_job_summary_and_artifact() -> None:
    summary = _step(_load_action(), "Write job summary")
    assert "GITHUB_STEP_SUMMARY" in summary["run"]
    assert str(summary["if"]).startswith("always()")

    upload = _step(_load_action(), "Upload report")
    assert upload["if"].startswith("always()")
    assert upload["with"]["if-no-files-found"] == "warn"


def test_action_comment_is_best_effort() -> None:
    comment = _step(_load_action(), "Post sticky PR comment")
    assert comment["continue-on-error"] is True
    assert "core.warning" in comment["with"]["script"]


def test_action_third_party_uses_are_pinned_to_commit_shas() -> None:
    action = _load_action()
    for value in _uses(action):
        assert value.startswith("./") or SHA_RE.search(value), value
    assert any(value.startswith(f"astral-sh/setup-uv@{SETUP_UV_SHA}") for value in _uses(action))


def test_post_release_smoke_action_default_uses_local_mode() -> None:
    text = (WORKFLOWS / "post-release-smoke.yml").read_text(encoding="utf-8")
    assert "base-path: tests/fixtures/action_repo/base" in text
    assert "head-path: tests/fixtures/action_repo/head" in text
    assert 'if [ "${CONCLUSION:-}" = "failure" ]; then' in text
    unexpected = 'if [ "${OUTCOME:-}" = "failure" ] || [ "${CONCLUSION:-}" = "failure" ]; then'
    assert unexpected not in text


def test_all_workflow_uses_are_pinned_to_commit_shas() -> None:
    for path in sorted(WORKFLOWS.glob("*.yml")):
        text = path.read_text(encoding="utf-8")
        for value in USES_RE.findall(text):
            assert value.startswith("./") or SHA_RE.search(value), f"{path.name}: {value}"
