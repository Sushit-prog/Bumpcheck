from __future__ import annotations

import json
import urllib.parse
from datetime import date
from pathlib import Path
from typing import Any

import pytest

import bumpcheck.bench.mining_v1 as mining_v1
from bumpcheck.bench.github import GitHubClient
from bumpcheck.bench.mining_config import parse_config
from bumpcheck.bench.worksheet import export_worksheet, import_worksheet

API = "https://api.github.com"
BLOB_URL = "https://blob.example/log"
BASE_SHA = "base000"
HEAD_SHA = "head111"


def _config_payload(**overrides: Any) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "version": 1,
        "target_candidates": 200,
        "min_new_repos": 20,
        "max_per_repo": 2,
        "split_rule": "mine._split_for",
        "since_days": 180,
        "window_days": 7,
        "pages_per_window": 1,
        "dedupe_against": [],
        "failure_signals": ["ImportError", "AttributeError", "TypeError"],
        "priority_weights": {
            "failure_signal": 3,
            "target_package": 2,
            "version_crossing": 2,
            "broke_suspect": 1,
        },
        "classes": [
            {
                "name": "http_clients",
                "packages": ["requests"],
                "query_templates": ["({packages})"],
            }
        ],
    }
    payload.update(overrides)
    return payload


def _json(payload: object) -> tuple[int, dict, bytes]:
    return 200, {"Content-Type": "application/json"}, json.dumps(payload).encode("utf-8")


class FakeGitHub:
    """Minimal offline GitHub transport for failure-sampled PR mining."""

    def __init__(
        self,
        repos: dict[str, list[dict[str, Any]]],
        *,
        interrupt_at: int | None = None,
    ) -> None:
        self.repos = repos
        self.interrupt_at = interrupt_at
        self.calls: list[str] = []
        self.mined: int = 0

    def __call__(self, method: str, url: str, headers: dict) -> tuple:
        self.calls.append(url)
        parsed = urllib.parse.urlparse(url)
        path = parsed.path
        if parsed.netloc == "raw.githubusercontent.com":
            parts = path.lstrip("/").split("/")
            body = (
                'version = 1\n\n[[package]]\nname = "requests"\nversion = "2.31.0"\n'
                if parts[2] == BASE_SHA
                else 'version = 1\n\n[[package]]\nname = "requests"\nversion = "3.0.0"\n'
            )
            return 200, {}, body.encode("utf-8")
        if url == BLOB_URL:
            return (
                200,
                {"Content-Type": "text/plain"},
                b"2026-01-02Z ImportError: cannot import name 'legacy' from 'requests'\n",
            )
        if path.endswith("/actions/jobs/9001/logs"):
            return 302, {"Location": BLOB_URL}, b""
        if path == "/search/issues":
            query = urllib.parse.parse_qs(parsed.query)["q"][0]
            items: list[dict[str, Any]] = []
            for repo, prs in self.repos.items():
                for pr in prs:
                    if '"requests"' not in query:
                        continue
                    items.append(
                        {
                            "number": pr["number"],
                            "title": pr["title"],
                            "user": {"login": "dependabot[bot]"},
                            "created_at": "2026-01-01T00:00:00Z",
                            "repository_url": f"{API}/repos/{repo}",
                            "html_url": f"https://github.com/{repo}/pull/{pr['number']}",
                        }
                    )
            return _json({"total_count": len(items), "items": items})

        for repo in self.repos:
            prefix = f"/repos/{repo}/"
            if path.startswith(prefix):
                suffix = path[len(prefix) :]
                if suffix.startswith("pulls/") and "/" not in suffix[len("pulls/") :]:
                    number = int(suffix.split("/", 1)[1])
                    if self.interrupt_at is not None and self.mined >= self.interrupt_at:
                        raise KeyboardInterrupt
                    self.mined += 1
                    pr = next(p for p in self.repos[repo] if p["number"] == number)
                    return _json(
                        {
                            "title": pr["title"],
                            "user": {"login": "dependabot[bot]"},
                            "merged": True,
                            "merged_at": "2026-01-05T10:00:00Z",
                            "closed_at": "2026-01-05T10:00:00Z",
                            "base": {"sha": BASE_SHA, "ref": "main"},
                            "head": {"sha": HEAD_SHA},
                        }
                    )
                if suffix.endswith("/files"):
                    return _json([{"filename": "uv.lock", "status": "modified"}])
                if suffix.startswith("commits/") and suffix.endswith("/check-runs"):
                    sha = suffix.split("/")[1]
                    conclusion = "failure" if sha == HEAD_SHA else "success"
                    run = {
                        "id": 9001,
                        "name": "tests",
                        "status": "completed",
                        "conclusion": conclusion,
                        "started_at": "2026-01-02T00:00:00Z",
                        "html_url": "https://ci/tests",
                    }
                    return _json({"total_count": 1, "check_runs": [run]})
                if suffix == "commits/head111/status":
                    return _json({"statuses": []})
                if path.endswith("/commits"):
                    return _json([])
        raise AssertionError(f"unexpected URL: {url}")


def _client(fake: FakeGitHub, cache_dir: Path) -> GitHubClient:
    return GitHubClient(
        token="test-token",
        transport=fake,
        sleep=lambda seconds: None,
        now=lambda: 1000.0,
        rng=lambda: 0.0,
        cache_dir=cache_dir,
        prefer_cache=True,
    )


def _candidate(
    case_id: str,
    *,
    package: str = "requests",
    old_version: str = "2.31.0",
    new_version: str = "2.32.0",
    failure_lines: list[str] | None = None,
    label_suggestion: str = "UNCLEAR",
) -> dict[str, Any]:
    repo, number = case_id.split("#")
    return {
        "case_id": case_id,
        "repo": repo,
        "pr_number": int(number),
        "package": package,
        "old_version": old_version,
        "new_version": new_version,
        "label_suggestion": label_suggestion,
        "split": mining_v1.mine._split_for(repo),
        "failure_excerpts": [
            {"check_name": "tests", "lines": failure_lines or [], "log_status": "matched"}
        ],
    }


def test_config_validation_errors(tmp_path: Path) -> None:
    config = parse_config(_config_payload())
    assert config.target_packages == frozenset({"requests"})
    assert config.split_rule == "mine._split_for"

    bad = _config_payload()
    del bad["classes"]
    with pytest.raises(ValueError, match="missing required key"):
        parse_config(bad, source="cfg.json")

    with pytest.raises(ValueError, match="version must be 1"):
        parse_config(_config_payload(version=2), source="cfg.json")

    with pytest.raises(ValueError, match="unsupported split_rule"):
        parse_config(_config_payload(split_rule="custom"), source="cfg.json")

    with pytest.raises(ValueError, match="duplicate class name"):
        parse_config(
            _config_payload(classes=[_config_payload()["classes"][0]] * 2), source="cfg.json"
        )

    with pytest.raises(ValueError, match="duplicate package"):
        parse_config(
            _config_payload(
                classes=[
                    {"name": "a", "packages": ["requests"], "query_templates": ["({packages})"]},
                    {"name": "b", "packages": ["requests"], "query_templates": ["({packages})"]},
                ]
            ),
            source="cfg.json",
        )

    with pytest.raises(ValueError, match="pages_per_window must be between 1 and 10"):
        parse_config(_config_payload(pages_per_window=11), source="cfg.json")


def test_failure_signal_prioritization_orders_candidates() -> None:
    config = parse_config(_config_payload())
    strong = _candidate(
        "acme/strong#1",
        new_version="3.0.0",
        failure_lines=["ImportError: cannot import name 'legacy' from 'requests'"],
        label_suggestion="BROKE_SUSPECT",
    )
    medium = _candidate("acme/medium#2", old_version="2.31.0", new_version="2.31.1")
    weak = _candidate("acme/weak#3", package="flask", new_version="2.31.1")
    ordered = mining_v1.order_candidates([weak, medium, strong], config)
    assert [item[1] for item in ordered] == ["acme/strong#1", "acme/medium#2", "acme/weak#3"]
    assert ordered[0][0] > ordered[1][0] > ordered[2][0]
    assert "failure_signal:1" in ordered[0][2]
    assert "target_package:http_clients" in ordered[0][2]
    assert "version_crossing:major_or_minor" in ordered[0][2]


def test_dedupe_against_existing_and_within_new(tmp_path: Path) -> None:
    existing = tmp_path / "existing"
    existing.mkdir()
    (existing / "candidates.jsonl").write_text(
        json.dumps(_candidate("acme/alpha#1")) + "\n", encoding="utf-8"
    )
    (existing / "excluded.jsonl").write_text(
        json.dumps({"case_id": "acme/alpha#2", "repo": "acme/alpha", "pr_number": 2}) + "\n",
        encoding="utf-8",
    )
    config = parse_config(_config_payload(dedupe_against=[str(existing)]))
    assert mining_v1.existing_case_keys(config.dedupe_against) == {
        "acme/alpha#1",
        "acme/alpha#2",
    }

    fake = FakeGitHub(
        {
            "acme/alpha": [
                {"number": 1, "title": "Bump requests from 2.31.0 to 3.0.0"},
                {"number": 2, "title": "Bump requests from 2.31.0 to 3.0.0"},
                {"number": 3, "title": "Bump requests from 2.31.0 to 3.0.0"},
                {"number": 3, "title": "Bump requests from 2.31.0 to 3.0.0"},
            ]
        }
    )
    out = tmp_path / "out"
    result = mining_v1.mine_failure_strata(
        out=out,
        config=config,
        since=date(2026, 1, 1),
        until=date(2026, 1, 8),
        client=_client(fake, tmp_path / "cache"),
        emit=lambda message: None,
    )
    assert result["dedupe_existing_case_keys"] == 2
    candidates = [
        json.loads(line)
        for line in (out / "candidates.jsonl").read_text(encoding="utf-8").splitlines()
    ]
    assert [record["case_id"] for record in candidates] == ["acme/alpha#3"]
    assert result["kept"] == 1


def test_resume_does_not_refetch_cached_urls(tmp_path: Path) -> None:
    config = parse_config(_config_payload(max_per_repo=3))
    fake = FakeGitHub(
        {
            "acme/resume": [
                {"number": num, "title": "Bump requests from 2.31.0 to 3.0.0"} for num in (1, 2, 3)
            ]
        },
        interrupt_at=1,
    )
    out = tmp_path / "out"
    cache = tmp_path / "cache"
    with pytest.raises(KeyboardInterrupt):
        mining_v1.mine_failure_strata(
            out=out,
            config=config,
            since=date(2026, 1, 1),
            until=date(2026, 1, 8),
            client=_client(fake, cache),
            emit=lambda message: None,
        )
    first_calls = len(fake.calls)
    assert first_calls > 0

    resume_fake = FakeGitHub(
        {
            "acme/resume": [
                {"number": num, "title": "Bump requests from 2.31.0 to 3.0.0"} for num in (1, 2, 3)
            ]
        }
    )
    result = mining_v1.mine_failure_strata(
        out=out,
        config=config,
        since=date(2026, 1, 1),
        until=date(2026, 1, 8),
        client=_client(resume_fake, cache),
        emit=lambda message: None,
    )
    assert result["kept"] == 3
    cached_search = mining_v1.class_search_url(
        parse_config(_config_payload()).classes[0],
        "({packages})",
        "dependabot",
        date(2026, 1, 1),
        date(2026, 1, 8),
        1,
    )
    assert cached_search not in resume_fake.calls
    assert len(resume_fake.calls) < first_calls


def test_split_discipline_for_broke_bearing_repos(tmp_path: Path) -> None:
    config = parse_config(_config_payload())
    dev_repo = next(
        f"acme/dev{i}" for i in range(100) if mining_v1.mine._split_for(f"acme/dev{i}") == "dev"
    )
    test_repo = next(
        f"acme/test{i}" for i in range(100) if mining_v1.mine._split_for(f"acme/test{i}") == "test"
    )
    fake = FakeGitHub(
        {
            dev_repo: [{"number": 1, "title": "Bump requests from 2.31.0 to 3.0.0"}],
            test_repo: [{"number": 2, "title": "Bump requests from 2.31.0 to 3.0.0"}],
        }
    )
    out = tmp_path / "out"
    result = mining_v1.mine_failure_strata(
        out=out,
        config=config,
        since=date(2026, 1, 1),
        until=date(2026, 1, 8),
        client=_client(fake, tmp_path / "cache"),
        emit=lambda message: None,
    )
    assert result["splits"] == {"dev": 1, "test": 1}
    records = [
        json.loads(line)
        for line in (out / "candidates.jsonl").read_text(encoding="utf-8").splitlines()
    ]
    assert {record["repo"]: record["split"] for record in records} == {
        dev_repo: "dev",
        test_repo: "test",
    }
    assert all(record["label_suggestion"] == "BROKE_SUSPECT" for record in records)
    mining_v1._check_split_discipline({record["case_id"]: record for record in records}, {}, {})


def test_dry_run_plan_never_touches_network(tmp_path: Path) -> None:
    config_path = tmp_path / "config.json"
    config_path.write_text(json.dumps(_config_payload(dedupe_against=[])), encoding="utf-8")
    config = mining_v1.load_config(config_path)
    plan = mining_v1.dry_run_plan(
        config, date(2026, 1, 1), date(2026, 1, 22), out=tmp_path / "out", root=tmp_path
    )
    assert plan["dry_run"] is True
    assert plan["windows"] == 3
    assert plan["search_calls_planned"] == 6
    assert plan["split_rule"] == "mine._split_for"
    assert plan["candidate_target"] == 200


def test_worksheet_export_and_import_round_trip(tmp_path: Path) -> None:
    candidate = _candidate("acme/worksheet#1", label_suggestion="BROKE_SUSPECT")
    out = tmp_path / "out"
    out.mkdir()
    (out / "candidates.jsonl").write_text(json.dumps(candidate) + "\n", encoding="utf-8")
    (out / "labels.jsonl").write_text("", encoding="utf-8")
    path = out / "worksheet.csv"
    assert export_worksheet(out, path) == 1
    assert "acme/worksheet#1" in path.read_text(encoding="utf-8")
    result = import_worksheet(out, path)
    assert result == {"imported": 0, "replaced": 0, "unchanged": 0, "skipped_blank": 1}
