"""Failure-sampled, config-driven mining for the v1 benchmark expansion.

Prioritization only orders candidates for human review; labels are never
assigned from CI logs. Split assignment uses ``mine._split_for`` (the only
repo-disjoint split rule in the codebase) and preserves existing splits.
"""

from __future__ import annotations

import argparse
import datetime as dt
import json
import os
import sys
import urllib.parse
from collections import Counter
from pathlib import Path
from typing import Any, Callable, Iterable, Iterator, Mapping

from packaging.utils import canonicalize_name
from packaging.version import InvalidVersion, Version

from bumpcheck.bench import frame, github, mine, worksheet
from bumpcheck.bench.freeze import validate_repo_disjoint
from bumpcheck.bench.github import GitHubClient
from bumpcheck.bench.mining_config import (
    DEFAULT_CONFIG_PATH,
    LibraryClass,
    MiningConfig,
    load_config,
)
from bumpcheck.envfile import load_env

DEFAULT_OUT = Path("bench/v1-failures")
SPLIT_RULE = "mine._split_for"
BOTS = ("dependabot", "renovate")


def _project_root() -> Path:
    return Path(__file__).resolve().parents[3]


def _normalize_repo(repo: str) -> str:
    return repo.strip().lower()


def case_key(repo: str, pr_number: int) -> str:
    """Normalized ``repo#pr_number`` key used for dedupe across datasets."""
    return f"{_normalize_repo(repo)}#{pr_number}"


def record_key(record: Mapping[str, Any]) -> str | None:
    repo = record.get("repo")
    number = record.get("pr_number")
    if isinstance(repo, str) and isinstance(number, int) and not isinstance(number, bool):
        return case_key(repo, number)
    return None


def _read_jsonl(path: Path) -> Iterator[dict[str, Any]]:
    if not path.is_file():
        return
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            record = json.loads(line)
        except ValueError:
            continue
        if isinstance(record, dict):
            yield record


def existing_case_keys(directories: Iterable[str | Path], root: Path | None = None) -> set[str]:
    """Case keys from ``candidates.jsonl`` and ``excluded.jsonl`` in existing dirs."""
    base = _project_root() if root is None else Path(root)
    keys: set[str] = set()
    for entry in directories:
        path = Path(entry)
        directory = path if path.is_absolute() else base / path
        for filename in ("candidates.jsonl", "excluded.jsonl"):
            for record in _read_jsonl(directory / filename):
                key = record_key(record)
                if key is not None:
                    keys.add(key)
    return keys


def existing_repo_splits(
    directories: Iterable[str | Path], root: Path | None = None
) -> dict[str, str]:
    """Splits already assigned to repos in existing candidate datasets."""
    base = _project_root() if root is None else Path(root)
    splits: dict[str, str] = {}
    for entry in directories:
        path = Path(entry)
        directory = path if path.is_absolute() else base / path
        for record in _read_jsonl(directory / "candidates.jsonl"):
            repo = record.get("repo")
            split = record.get("split")
            if isinstance(repo, str) and split in {"dev", "test"}:
                splits.setdefault(_normalize_repo(repo), str(split))
    return splits


def _version_crossing(old_version: str | None, new_version: str | None) -> bool:
    if not old_version or not new_version:
        return False
    try:
        old = Version(old_version)
        new = Version(new_version)
    except InvalidVersion:
        return False
    return old.release[:2] != new.release[:2]


def priority_signals(candidate: Mapping[str, Any], config: MiningConfig) -> tuple[int, list[str]]:
    """Score a mined candidate for human-review priority (never a label)."""
    score = 0
    reasons: list[str] = []
    weights = config.priority_weights

    excerpts = candidate.get("failure_excerpts")
    matched_lines = 0
    if isinstance(excerpts, list):
        for excerpt in excerpts:
            if not isinstance(excerpt, Mapping):
                continue
            lines = excerpt.get("lines")
            if not isinstance(lines, list):
                continue
            for line in lines:
                if isinstance(line, str) and any(
                    signal.lower() in line.lower() for signal in config.failure_signals
                ):
                    matched_lines += 1
    if matched_lines and weights.failure_signal:
        score += weights.failure_signal * min(3, matched_lines)
        reasons.append(f"failure_signal:{min(3, matched_lines)}")

    package = candidate.get("package")
    if isinstance(package, str):
        canonical = canonicalize_name(package)
        library_class = config.class_by_package.get(canonical)
        if library_class is not None and weights.target_package:
            score += weights.target_package
            reasons.append(f"target_package:{library_class}")

    if _version_crossing(candidate.get("old_version"), candidate.get("new_version")):
        if weights.version_crossing:
            score += weights.version_crossing
            reasons.append("version_crossing:major_or_minor")

    if candidate.get("label_suggestion") == "BROKE_SUSPECT" and weights.broke_suspect:
        score += weights.broke_suspect
        reasons.append("broke_suspect")

    return score, reasons


def order_candidates(
    candidates: Iterable[Mapping[str, Any]], config: MiningConfig
) -> list[tuple[int, str, list[str], Mapping[str, Any]]]:
    """Return ``(score, case_id, reasons, candidate)`` sorted by priority desc."""
    scored: list[tuple[int, str, list[str], Mapping[str, Any]]] = []
    for candidate in candidates:
        case_id = str(candidate.get("case_id", ""))
        score, reasons = priority_signals(candidate, config)
        scored.append((score, case_id, reasons, candidate))
    scored.sort(key=lambda item: (-item[0], item[1]))
    return scored


def discovery_priority(item: mine.SearchItem, config: MiningConfig) -> int:
    """Cheap pre-mining ordering from PR titles; never used as a label."""
    lowered = item.title.lower()
    score = 0
    if any(package in lowered for package in config.target_packages):
        score += config.priority_weights.target_package
    old_version: str | None = None
    new_version: str | None = None
    if " from " in item.title and " to " in item.title:
        old_version = item.title.split(" from ", 1)[1].split(" to ", 1)[0].strip()
        new_version = item.title.split(" to ", 1)[1].split(" ", 1)[0].strip()
    if _version_crossing(old_version, new_version):
        score += config.priority_weights.version_crossing
    return score


def class_search_url(
    library_class: LibraryClass,
    template: str,
    bot: str,
    start: dt.date,
    end: dt.date,
    page: int,
    *,
    ci_status: str = "failure",
    dependabot_label: str = mine.DEFAULT_DEPENDABOT_LABEL,
) -> str:
    """Build a failure-sampled search URL scoped to a library class."""
    base_url = mine.search_url(bot, start, end, page, ci_status, dependabot_label)
    parts = urllib.parse.urlsplit(base_url)
    params = urllib.parse.parse_qs(parts.query, keep_blank_values=True)
    query = params.get("q", [""])[0]
    packages = " OR ".join(f'"{package}"' for package in library_class.packages)
    clause = template.format(packages=packages, name=library_class.name).strip()
    if clause:
        query = f"{query} {clause}"
    params["q"] = [query]
    return urllib.parse.urlunsplit(
        (parts.scheme, parts.netloc, parts.path, urllib.parse.urlencode(params, doseq=True), "")
    )


def planned_search_urls(config: MiningConfig, since: dt.date, until: dt.date) -> list[str]:
    """Search URLs an overnight run would fetch (upper bound, no network)."""
    urls: list[str] = []
    for start, end in mine._spread_windows(since, until, config.window_days):
        for library_class in config.classes:
            for template in library_class.query_templates:
                for bot in BOTS:
                    for page in range(1, config.pages_per_window + 1):
                        urls.append(
                            class_search_url(library_class, template, bot, start, end, page)
                        )
    return urls


def dry_run_plan(
    config: MiningConfig,
    since: dt.date,
    until: dt.date,
    *,
    out: Path | None = None,
    root: Path | None = None,
) -> dict[str, Any]:
    """Describe what a real run WOULD fetch without touching the network."""
    until = until or dt.date.today()
    since = since or (until - dt.timedelta(days=config.since_days))
    urls = planned_search_urls(config, since, until)
    windows = mine._spread_windows(since, until, config.window_days)
    dedupe_keys = existing_case_keys(config.dedupe_against, root=root)
    return {
        "dry_run": True,
        "out": str(out or DEFAULT_OUT),
        "split_rule": SPLIT_RULE,
        "since": since.isoformat(),
        "until": until.isoformat(),
        "window_days": config.window_days,
        "windows": len(windows),
        "pages_per_window": config.pages_per_window,
        "classes": [entry.name for entry in config.classes],
        "target_packages": len(config.target_packages),
        "search_calls_planned": len(urls),
        "candidate_target": config.target_candidates,
        "min_new_repos": config.min_new_repos,
        "max_per_repo": config.max_per_repo,
        "existing_case_keys_for_dedupe": len(dedupe_keys),
        "failure_signals": list(config.failure_signals),
        "priority_weights": {
            "failure_signal": config.priority_weights.failure_signal,
            "target_package": config.priority_weights.target_package,
            "version_crossing": config.priority_weights.version_crossing,
            "broke_suspect": config.priority_weights.broke_suspect,
        },
    }


def _iter_class_discoveries(
    client: GitHubClient,
    config: MiningConfig,
    since: dt.date,
    until: dt.date,
) -> Iterator[tuple[LibraryClass, mine.SearchItem]]:
    noise_patterns = mine._compile_skip_patterns(mine.DEFAULT_SKIP_REPO_PATTERNS)
    for start, end in mine._spread_windows(since, until, config.window_days):
        for library_class in config.classes:
            for template in library_class.query_templates:
                for bot in BOTS:
                    for page in range(1, config.pages_per_window + 1):
                        url = class_search_url(library_class, template, bot, start, end, page)
                        payload = client.get_json(url)
                        if not isinstance(payload, dict):
                            raise github.GitHubError("Unexpected GitHub search response")
                        raw_items = payload.get("items")
                        if not isinstance(raw_items, list):
                            raw_items = []
                        items = [
                            item
                            for item in map(mine._search_item, raw_items)
                            if item is not None and not mine._is_noise(item.repo, noise_patterns)
                        ]
                        items.sort(
                            key=lambda item: (
                                -discovery_priority(item, config),
                                item.created_at,
                                item.number,
                            )
                        )
                        for item in items:
                            yield (
                                library_class,
                                mine.replace(
                                    item,
                                    window_start=start.isoformat(),
                                    window_end=end.isoformat(),
                                    page=page,
                                    ci_status="failure",
                                ),
                            )
                        if len(raw_items) < mine.PAGE_SIZE:
                            break


def _write_ordered_jsonl(
    path: Path,
    ordered: list[tuple[int, str, list[str], Mapping[str, Any]]],
) -> None:
    tmp = path.with_name(path.name + ".tmp")
    try:
        with tmp.open("w", encoding="utf-8", newline="\n") as handle:
            for _, _, _, candidate in ordered:
                handle.write(json.dumps(dict(candidate), ensure_ascii=False) + "\n")
            handle.flush()
            os.fsync(handle.fileno())
        mine._replace_with_retry(tmp, path)
    except BaseException:
        try:
            tmp.unlink()
        except FileNotFoundError:
            pass
        raise


def _check_split_discipline(
    candidates: Mapping[str, dict[str, Any]],
    existing: Mapping[str, dict[str, Any]],
    prior_splits: Mapping[str, str],
) -> None:
    merged = dict(existing)
    for case_id, record in candidates.items():
        if case_id in merged:
            raise ValueError(f"dedupe collision with existing dataset: {case_id}")
        repo = str(record.get("repo", ""))
        split = record.get("split")
        expected = mine._split_for(repo)
        if split != expected:
            raise ValueError(f"split mismatch for {repo}: {split!r} != {expected!r}")
        prior = prior_splits.get(_normalize_repo(repo))
        if prior is not None and prior != split:
            raise ValueError(f"repo {repo} would change split from {prior} to {split}")
        merged[case_id] = record
    validate_repo_disjoint(merged)


def mine_failure_strata(
    *,
    out: Path,
    config: MiningConfig,
    since: dt.date | None = None,
    until: dt.date | None = None,
    limit: int | None = None,
    logs: bool = True,
    offline: bool = False,
    cache_dir: Path | None = None,
    client: GitHubClient | None = None,
    max_rate_limit_wait_s: float = 900.0,
    emit: Callable[[str], None] | None = None,
) -> dict[str, Any]:
    """Mine failure-sampled candidates into ``out`` with strict dedupe and splits."""
    target = int(config.target_candidates if limit is None else limit)
    if target < 0:
        raise ValueError("limit must be zero or greater")
    until_date = until or dt.date.today()
    since_date = since or (until_date - dt.timedelta(days=config.since_days))
    if since_date >= until_date:
        raise ValueError("--since must be earlier than --until")

    output = Path(out)
    active_client = client or GitHubClient(
        cache_dir=cache_dir,
        offline=offline,
        prefer_cache=True,
        max_rate_limit_wait_s=max_rate_limit_wait_s,
    )
    if logs and not active_client.token:
        raise github.GitHubError("GITHUB_TOKEN is required for --logs job log excerpts")

    output.mkdir(parents=True, exist_ok=True)
    candidates_path = output / "candidates.jsonl"
    excluded_path = output / "excluded.jsonl"
    frame_path = output / frame.FRAME_FILENAME
    candidates = mine._load_records(candidates_path)
    excluded = mine._load_records(excluded_path)
    frame_records = frame.load_frame(frame_path)
    frame.restore_from_frame(frame_records, candidates, excluded)

    dedupe_keys = existing_case_keys(config.dedupe_against)
    prior_splits = existing_repo_splits(config.dedupe_against)
    seen = set(candidates) | set(excluded) | dedupe_keys
    case_id_keys = {record_key(record) for record in candidates.values()}
    case_id_keys.discard(None)
    repo_counts = Counter(str(record.get("repo", "")) for record in candidates.values())
    noise_patterns = mine._compile_skip_patterns(mine.DEFAULT_SKIP_REPO_PATTERNS)
    say = emit if emit is not None else (lambda message: print(message, file=sys.stderr))

    try:
        for library_class, item in _iter_class_discoveries(
            active_client, config, since_date, until_date
        ):
            case_id = f"{item.repo}#{item.number}"
            if case_id in seen or case_key(item.repo, item.number) in case_id_keys:
                continue
            if mine._is_noise(item.repo, noise_patterns):
                result: mine.Candidate | mine.Excluded = mine._excluded(item, "noise_repo")
            elif repo_counts[item.repo] >= config.max_per_repo:
                result = mine._excluded(item, "repo_cap")
            else:
                result = mine._mine_safely(active_client, item, logs=logs, ci_status="failure")
            sampled_by = item.ci_status or "failure"
            if isinstance(result, mine.Candidate):
                payload = result.model_dump()
                score, reasons = priority_signals(payload, config)
                payload["mining_priority"] = score
                payload["mining_priority_reasons"] = reasons
                payload["mining_class"] = library_class.name
                candidates[case_id] = payload
                case_id_keys.add(case_key(item.repo, item.number))
                repo_counts[item.repo] += 1
                outcome = f"kept ({result.label_suggestion}, priority={score})"
                frame_records[case_id] = frame.build_frame_record(
                    case_id=case_id,
                    repo=item.repo,
                    pr_number=item.number,
                    split=result.split,
                    sampled_by=result.sampled_by,
                    outcome="kept",
                    record=payload,
                    bot=result.bot,
                    window_start=item.window_start,
                    window_end=item.window_end,
                    page=item.page,
                    label_suggestion=result.label_suggestion,
                )
            else:
                payload = result.model_dump()
                excluded[case_id] = payload
                outcome = f"excluded ({result.reason})"
                frame_records[case_id] = frame.build_frame_record(
                    case_id=case_id,
                    repo=item.repo,
                    pr_number=item.number,
                    split=mine._split_for(item.repo),
                    sampled_by=sampled_by,
                    outcome="excluded",
                    record=payload,
                    window_start=item.window_start,
                    window_end=item.window_end,
                    page=item.page,
                    reason=result.reason,
                )
            seen.add(case_id)
            _write_ordered_jsonl(candidates_path, order_candidates(candidates.values(), config))
            mine._write_jsonl(excluded_path, excluded)
            frame.write_frame(frame_path, frame_records)
            say(f"[{len(candidates)}/{target}] {case_id} -> {outcome}")
            if len(candidates) >= target:
                break
    except (github.GitHubFatalError, KeyboardInterrupt):
        _write_ordered_jsonl(candidates_path, order_candidates(candidates.values(), config))
        mine._write_jsonl(excluded_path, excluded)
        frame.write_frame(frame_path, frame_records)
        mine._write_summary(output, candidates, excluded, active_client, frame=frame_records)
        raise

    ordered = order_candidates(candidates.values(), config)
    _write_ordered_jsonl(candidates_path, ordered)
    mine._write_jsonl(excluded_path, excluded)
    frame.write_frame(frame_path, frame_records)
    summary = mine._write_summary(output, candidates, excluded, active_client, frame=frame_records)
    existing_candidates: dict[str, dict[str, Any]] = {}
    for entry in config.dedupe_against:
        path = Path(entry)
        directory = path if path.is_absolute() else _project_root() / path
        for record in _read_jsonl(directory / "candidates.jsonl"):
            case_id = record.get("case_id")
            if isinstance(case_id, str):
                existing_candidates[case_id] = record
    _check_split_discipline(candidates, existing_candidates, prior_splits)

    summary_payload = json.loads((output / "summary.json").read_text(encoding="utf-8"))
    summary_payload.update(
        {
            "split_rule": SPLIT_RULE,
            "dedupe_existing_case_keys": len(dedupe_keys),
            "new_repos": summary.distinct_repos,
            "broke_suspects": summary.labels.get("BROKE_SUSPECT", 0),
            "priority_top": [
                {"case_id": entry[1], "priority": entry[0], "reasons": entry[2]}
                for entry in ordered[:5]
            ],
        }
    )
    (output / "summary.json").write_text(
        json.dumps(summary_payload, indent=2) + "\n", encoding="utf-8"
    )
    if ordered:
        worksheet.export_worksheet(output, output / "worksheet.csv")
    return summary_payload


def _parse_date(value: str | None) -> dt.date | None:
    if not value:
        return None
    try:
        return dt.date.fromisoformat(value)
    except ValueError as exc:
        raise ValueError(f"invalid date {value!r}: expected YYYY-MM-DD") from exc


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="python -m bumpcheck.bench.mining_v1",
        description="Config-driven failure-sampled benchmark mining (v1 expansion).",
    )
    parser.add_argument("--config", type=Path, default=DEFAULT_CONFIG_PATH)
    parser.add_argument("--out", type=Path, default=DEFAULT_OUT)
    parser.add_argument("--since", type=str, default=None)
    parser.add_argument("--until", type=str, default=None)
    parser.add_argument("--limit", type=int, default=None)
    parser.add_argument(
        "--dry-run", action="store_true", help="Print the planned fetch without network"
    )
    parser.add_argument("--offline", action="store_true", help="Read only the disk cache")
    parser.add_argument("--cache-dir", type=Path, default=None)
    args = parser.parse_args(argv)

    try:
        config = load_config(args.config)
        since = _parse_date(args.since)
        until = _parse_date(args.until)
        if args.dry_run:
            plan = dry_run_plan(config, since, until, out=args.out)
            print(json.dumps(plan, indent=2))
            return 0
        if not args.offline:
            load_env(verbose=False)
        result = mine_failure_strata(
            out=args.out,
            config=config,
            since=since,
            until=until,
            limit=args.limit,
            offline=args.offline,
            cache_dir=args.cache_dir,
        )
        print(json.dumps(result, indent=2))
        return 0
    except (ValueError, github.GitHubError) as exc:
        print(str(exc), file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
