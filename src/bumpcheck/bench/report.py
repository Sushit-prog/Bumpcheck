"""Markdown reports for benchmark evaluation results."""

from __future__ import annotations

import json
import math
import random
from collections import Counter
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable

from packaging.version import InvalidVersion, Version

from bumpcheck.baselines import semver_rule
from bumpcheck.bench.eval import _label_records, _rules_fired, correctness_flags
from bumpcheck.bench.freeze import FreezeError, load_freeze
from bumpcheck.bench.labels import (
    compute_agreement,
    is_early_relabel,
    load_candidates,
    load_labels,
)
from bumpcheck.verdict import PIPELINE_VERSION, Verdict

SYSTEMS = ("bumpcheck", "always_safe", "semver_rule")
LABELS = ("BROKE", "OK")
RULE_ORDER = tuple(f"R{index}" for index in range(11)) + ("E1",)
BOOTSTRAP_RESAMPLES = 1000
BOOTSTRAP_SEED = 0


def wilson(k: int, n: int, *, z: float = 1.96) -> tuple[float, float] | None:
    if n <= 0:
        return None
    p = k / n
    denominator = 1 + z * z / n
    center = (p + z * z / (2 * n)) / denominator
    margin = z * math.sqrt(p * (1 - p) / n + z * z / (4 * n * n)) / denominator
    return max(0.0, center - margin), min(1.0, center + margin)


def format_rate(k: int, n: int) -> str:
    interval = wilson(k, n)
    if interval is None:
        return "0/0 (n/a)"
    low, high = interval
    return f"{k}/{n} = {100 * k / n:.1f}% [{100 * low:.1f}, {100 * high:.1f}]"


def _verdict(record: dict[str, Any], system: str) -> Verdict:
    verdicts = record.get("verdicts")
    if not isinstance(verdicts, dict):
        return "UNKNOWN"
    value = verdicts.get(system)
    return value if value in {"SAFE", "REVIEW", "LIKELY_BREAKING", "UNKNOWN"} else "UNKNOWN"


def _version_pair(
    record: dict[str, Any], candidates: dict[str, dict[str, Any]]
) -> tuple[str | None, str | None]:
    candidate = candidates.get(str(record.get("case_id") or ""))
    if isinstance(candidate, dict):
        old = candidate.get("old_version")
        new = candidate.get("new_version")
        if isinstance(old, str) and isinstance(new, str):
            return old, new
    diagnostics = record.get("diagnostics")
    if isinstance(diagnostics, dict):
        bumps = diagnostics.get("bumps")
        if isinstance(bumps, list) and bumps and isinstance(bumps[0], dict):
            old = bumps[0].get("old_version")
            new = bumps[0].get("new_version")
            if isinstance(old, str) and isinstance(new, str):
                return old, new
    return None, None


def _versions_available(record: dict[str, Any], candidates: dict[str, dict[str, Any]]) -> bool:
    old, new = _version_pair(record, candidates)
    if old is None or new is None:
        return False
    try:
        Version(old)
        Version(new)
    except InvalidVersion:
        return False
    return True


def _with_computed_baselines(
    records: list[dict[str, Any]], candidates: dict[str, dict[str, Any]]
) -> list[dict[str, Any]]:
    selected: list[dict[str, Any]] = []
    for record in records:
        old, new = _version_pair(record, candidates)
        stored = record.get("verdicts")
        verdicts = dict(stored) if isinstance(stored, dict) else {}
        verdicts["always_safe"] = "SAFE"
        verdicts["semver_rule"] = semver_rule(old, new)
        joined = dict(record)
        joined["verdicts"] = verdicts
        selected.append(joined)
    return selected


def _is_break_detected(record: dict[str, Any], system: str) -> bool:
    return _verdict(record, system) in {"REVIEW", "LIKELY_BREAKING"}


def _rate_row(name: str, records: list[dict[str, Any]], predicate) -> str:
    k = sum(1 for record in records if predicate(record))
    return f"| {name} | {format_rate(k, len(records))} |"


def _metric_counts(records: list[dict[str, Any]], system: str) -> list[tuple[str, int, int]]:
    scored = [record for record in records if record.get("label") in {"BROKE", "OK"}]
    broke = [record for record in scored if record.get("label") == "BROKE"]
    safe_all = [record for record in scored if _verdict(record, system) == "SAFE"]
    safe_ok = [record for record in safe_all if record.get("label") == "OK"]
    non_abstained = [record for record in scored if _verdict(record, system) != "UNKNOWN"]
    correct_non_abstained = sum(
        1
        for record in non_abstained
        if (record.get("label") == "BROKE" and _is_break_detected(record, system))
        or (record.get("label") == "OK" and _verdict(record, system) == "SAFE")
    )
    return [
        (
            "false-safe rate",
            sum(1 for record in broke if _verdict(record, system) == "SAFE"),
            len(broke),
        ),
        (
            "breakage recall",
            sum(1 for record in broke if _is_break_detected(record, system)),
            len(broke),
        ),
        ("SAFE precision", len(safe_ok), len(safe_all)),
        (
            "abstention rate (UNKNOWN)",
            sum(1 for record in scored if _verdict(record, system) == "UNKNOWN"),
            len(scored),
        ),
        (
            "LIKELY_BREAKING-only recall",
            sum(1 for record in broke if _verdict(record, system) == "LIKELY_BREAKING"),
            len(broke),
        ),
        ("non-abstained accuracy", correct_non_abstained, len(non_abstained)),
    ]


def _system_metrics(records: list[dict[str, Any]], system: str) -> list[tuple[str, str]]:
    return [(name, format_rate(k, n)) for name, k, n in _metric_counts(records, system)]


def _percentile(values: list[float], fraction: float) -> float:
    position = (len(values) - 1) * fraction
    low = int(position)
    high = min(low + 1, len(values) - 1)
    weight = position - low
    return values[low] * (1 - weight) + values[high] * weight


def stratified_bootstrap_interval(
    records: list[dict[str, Any]],
    metric: Callable[[list[dict[str, Any]]], float | None],
    *,
    resamples: int = BOOTSTRAP_RESAMPLES,
    seed: int = BOOTSTRAP_SEED,
    confidence: float = 0.95,
) -> tuple[float, float] | None:
    """Percentile bootstrap interval, stratified by split and label."""
    if not records or resamples <= 0:
        return None
    strata: dict[tuple[str, str], list[int]] = {}
    for index, record in enumerate(records):
        key = (str(record.get("split") or ""), str(record.get("label") or ""))
        strata.setdefault(key, []).append(index)
    keys = sorted(strata)
    rng = random.Random(seed)
    values: list[float] = []
    for _ in range(resamples):
        sample: list[dict[str, Any]] = []
        for key in keys:
            bucket = strata[key]
            sample.extend(records[bucket[rng.randrange(len(bucket))]] for _ in bucket)
        value = metric(sample)
        if value is not None:
            values.append(value)
    if not values:
        return None
    values.sort()
    alpha = (1 - confidence) / 2
    return _percentile(values, alpha), _percentile(values, 1 - alpha)


def _metric_value(records: list[dict[str, Any]], system: str, metric_name: str) -> float | None:
    for name, k, n in _metric_counts(records, system):
        if name == metric_name:
            return None if n == 0 else k / n
    return None


def _bootstrap_rate_cell(
    records: list[dict[str, Any]],
    system: str,
    metric_name: str,
    *,
    resamples: int = BOOTSTRAP_RESAMPLES,
    seed: int = BOOTSTRAP_SEED,
) -> str:
    counts = {name: (k, n) for name, k, n in _metric_counts(records, system)}
    k, n = counts[metric_name]
    if n == 0:
        return "0/0 (n/a)"
    interval = stratified_bootstrap_interval(
        records,
        lambda sample: _metric_value(sample, system, metric_name),
        resamples=resamples,
        seed=seed,
    )
    if interval is None:
        return f"{k}/{n} = {100 * k / n:.1f}% (n/a)"
    low, high = interval
    return f"{k}/{n} = {100 * k / n:.1f}% [{100 * low:.1f}, {100 * high:.1f}]"


def _correctness_rows(records: list[dict[str, Any]]) -> list[list[str]]:
    broke = [record for record in records if record.get("label") == "BROKE"]
    ok = [record for record in records if record.get("label") == "OK"]
    rows: list[list[str]] = []
    for name, group, flag_index in (
        ("verdict-correct (BROKE)", broke, 0),
        ("reason-correct recall (BROKE)", broke, 1),
        ("reason-correct rate (OK)", ok, 1),
    ):
        k = 0
        for record in group:
            flags = correctness_flags(record)
            if flags[flag_index] is True:
                k += 1
        rows.append([name, format_rate(k, len(group))])
    return rows


def _table(headers: list[str], rows: list[list[str]]) -> str:
    lines = ["| " + " | ".join(headers) + " |", "| " + " | ".join("---" for _ in headers) + " |"]
    lines.extend("| " + " | ".join(row) + " |" for row in rows)
    return "\n".join(lines)


def _fingerprints(records: list[dict[str, Any]]) -> list[str]:
    ids: list[str] = []
    for record in records:
        fingerprint = record.get("fingerprint")
        if isinstance(fingerprint, dict) and isinstance(fingerprint.get("id"), str):
            if fingerprint["id"] not in ids:
                ids.append(fingerprint["id"])
    return ids


def _fired_rules(record: dict[str, Any], system: str) -> set[str]:
    if system == "bumpcheck":
        return set(_rules_fired(record))
    fired = record.get("fired_rule_ids")
    if not isinstance(fired, dict):
        return set()
    values = fired.get(system)
    if not isinstance(values, list):
        return set()
    return {str(value) for value in values}


def _rule_counts(records: list[dict[str, Any]]) -> list[list[str]]:
    scored = [record for record in records if record.get("label") in {"BROKE", "OK"}]
    rules: set[str] = set()
    for record in scored:
        rules.update(_fired_rules(record, "bumpcheck"))
    rows: list[list[str]] = []
    for rule in sorted(rules):
        fires = [record for record in scored if rule in _fired_rules(record, "bumpcheck")]
        tp = sum(1 for record in fires if record.get("label") == "BROKE")
        fp = sum(1 for record in fires if record.get("label") == "OK")
        rows.append([rule, str(len(fires)), str(tp), str(fp)])
    return rows


def _rule_label_rows(records: list[dict[str, Any]], split: str) -> list[list[str]]:
    scored = [
        record
        for record in records
        if record.get("label") in LABELS
        and (split == "all" or str(record.get("split") or "dev") == split)
    ]
    rows: list[list[str]] = []
    for rule in RULE_ORDER:
        fires = [record for record in scored if rule in _fired_rules(record, "bumpcheck")]
        broke = sum(1 for record in fires if record.get("label") == "BROKE")
        ok = sum(1 for record in fires if record.get("label") == "OK")
        rows.append([rule, str(broke), str(ok)])
    return rows


def _grouped_rates(records: list[dict[str, Any]], key: str) -> list[list[str]]:
    groups: dict[str, list[dict[str, Any]]] = {}
    for record in records:
        if record.get("label") not in {"BROKE", "OK"}:
            continue
        value = str(record.get(key) or "none")
        groups.setdefault(value, []).append(record)
    rows: list[list[str]] = []
    for value in sorted(groups):
        group = groups[value]
        broke = [record for record in group if record.get("label") == "BROKE"]
        cells = [value, str(len(broke)), str(len(group) - len(broke))]
        for system in SYSTEMS:
            cells.append(
                format_rate(
                    sum(1 for record in broke if _verdict(record, system) == "SAFE"), len(broke)
                )
            )
        rows.append(cells)
    return rows


def _category_rows(
    records: list[dict[str, Any]], *, resamples: int = BOOTSTRAP_RESAMPLES
) -> list[list[str]]:
    groups: dict[str, list[dict[str, Any]]] = {}
    for record in records:
        if record.get("label") not in {"BROKE", "OK"}:
            continue
        value = str(record.get("break_category") or "none")
        groups.setdefault(value, []).append(record)
    rows: list[list[str]] = []
    for value in sorted(groups):
        group = groups[value]
        broke = [record for record in group if record.get("label") == "BROKE"]
        cells = [value, str(len(broke)), str(len(group) - len(broke))]
        for system in SYSTEMS:
            cells.append(
                format_rate(
                    sum(1 for record in broke if _verdict(record, system) == "SAFE"),
                    len(broke),
                )
            )
        for system in SYSTEMS:
            cells.append(
                _bootstrap_rate_cell(group, system, "breakage recall", resamples=resamples)
            )
        rows.append(cells)
    return rows


def _category_imbalance_warning(records: list[dict[str, Any]]) -> str | None:
    broke = [record for record in records if record.get("label") == "BROKE"]
    if not broke:
        return None
    counts = Counter(str(record.get("break_category") or "none") for record in broke)
    category, count = sorted(counts.items(), key=lambda item: (-item[1], item[0]))[0]
    share = count / len(broke)
    if share > 0.6:
        return (
            f"> Warning: break category {category!r} is {100 * share:.1f}% of BROKE cases "
            "(more than 60%)."
        )
    return None


def _sampling_mix(candidates: dict[str, dict[str, Any]]) -> str:
    sampled_counts = Counter(
        str(candidate.get("sampled_by") or "any") for candidate in candidates.values()
    )
    sampled_order = ("any", "failure", "success")
    return ", ".join(
        [f"{key}={sampled_counts.get(key, 0)}" for key in sampled_order]
        + [
            f"{key}={sampled_counts[key]}"
            for key in sorted(sampled_counts)
            if key not in sampled_order
        ]
    )


def _benchmark_header_details(
    base: Path, candidates: dict[str, dict[str, Any]], labels: dict[tuple[str, int], Any]
) -> list[str]:
    try:
        freeze = load_freeze(base)
    except FreezeError:
        freeze = None
    benchmark_version = f"freeze v{freeze.get('version')}" if freeze is not None else "unfrozen"
    pipeline_version = (
        str(freeze.get("pipeline_version")) if freeze is not None else PIPELINE_VERSION
    )
    agreement = compute_agreement(labels)
    kappa = agreement["kappa"]
    kappa_text = "n/a" if kappa is None else f"{kappa:.3f}"
    annotators = sorted({label.annotator for label in labels.values() if label.annotator})
    annotator_text = ", ".join(annotators) if annotators else "unspecified"
    generated = datetime.now(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")
    early_round2 = any(
        getattr(label, "round", 1) >= 2 and is_early_relabel(label) for label in labels.values()
    )
    lines = [
        f"- benchmark version: {benchmark_version}",
        f"- pipeline version: {pipeline_version}",
        f"- generated at: {generated}",
        f"- sampling: {_sampling_mix(candidates)}",
        f"- labels: labeled={len(labels)}; annotators={annotator_text}; "
        f"round-2 pairs={agreement['n']}; kappa={kappa_text}",
        "- noisy-label warning: human labels are noisy; treat small differences as uncertain "
        "unless round-2 relabel agreement supports them.",
    ]
    if early_round2:
        lines.append("- early-relabel warning: round-2 labels recorded before the 7-day wait.")
    return lines


def _load_excluded(path: Path) -> list[dict[str, Any]]:
    if not path.is_file():
        return []
    records: list[dict[str, Any]] = []
    for line in path.read_text(encoding="utf-8").splitlines():
        if not line.strip():
            continue
        try:
            payload = json.loads(line)
        except ValueError:
            continue
        if isinstance(payload, dict):
            records.append(payload)
    return records


def _join_current_labels(
    records: list[dict[str, Any]],
    labels: dict[tuple[str, int], Any],
) -> tuple[list[dict[str, Any]], int]:
    truths = _label_records(labels)
    selected: list[dict[str, Any]] = []
    ignored = 0
    for record in records:
        case_id = str(record.get("case_id") or "")
        truth = truths.get(case_id)
        if truth is None:
            ignored += 1
            continue
        current_label = str(truth["label"])
        current_category = truth["break_category"]
        changed = (
            record.get("label") != current_label or record.get("break_category") != current_category
        )
        if changed:
            ignored += 1
        joined = dict(record)
        joined["label"] = current_label
        joined["break_category"] = current_category
        if truth.get("disputed"):
            joined["rounds"] = truth["rounds"]
        selected.append(joined)
    return selected, ignored


def _known_gap_sections(records: list[dict[str, Any]]) -> list[str]:
    gaps: dict[str, list[dict[str, Any]]] = {}
    for record in records:
        if record.get("label") != "BROKE" or _verdict(record, "bumpcheck") != "SAFE":
            continue
        category = str(record.get("break_category") or "none")
        gaps.setdefault(category, []).append(record)
    lines: list[str] = []
    for category in sorted(gaps):
        lines.extend([f"## Known gap: {category} breaks", ""])
        for record in gaps[category]:
            verdict = _verdict(record, "bumpcheck")
            rules = ", ".join(sorted(_fired_rules(record, "bumpcheck"))) or "none"
            lines.append(f"- {record.get('case_id')}: BumpCheck said {verdict} (rules: {rules}).")
        lines.append("")
    return lines


def render_report(
    directory: Path,
    records: list[dict[str, Any]],
    *,
    split: str,
    candidates_path: Path | None = None,
    labels_path: Path | None = None,
    excluded_path: Path | None = None,
    resamples: int = BOOTSTRAP_RESAMPLES,
) -> str:
    base = Path(directory)
    candidates = load_candidates(candidates_path or base / "candidates.jsonl")
    labels = load_labels(labels_path or base / "labels.jsonl")
    excluded = _load_excluded(excluded_path or base / "excluded.jsonl")
    split_records = [record for record in records if split == "all" or record.get("split") == split]
    joined, ignored = _join_current_labels(split_records, labels)
    selected = _with_computed_baselines(joined, candidates)
    scored = [record for record in selected if record.get("label") in LABELS]
    broke = [record for record in scored if record.get("label") == "BROKE"]
    disputed = [record for record in selected if record.get("label") == "DISPUTED"]
    fingerprints = _fingerprints(selected)
    unavailable_versions = sum(
        1 for record in scored if not _versions_available(record, candidates)
    )

    lines = [f"# Benchmark report (split: {split})", ""]
    lines.extend(_benchmark_header_details(base, candidates, labels))
    lines.append("")
    if len(broke) < 30:
        lines.extend(["> n is small; do not quote these numbers publicly", ""])
    if len(fingerprints) > 1:
        lines.extend([f"> Warning: mixed fingerprints: {', '.join(fingerprints)}", ""])
    category_warning = _category_imbalance_warning(scored)
    if category_warning:
        lines.extend([category_warning, ""])
    lines.extend(
        [
            f"versions unavailable for {unavailable_versions} of {len(scored)} cases "
            "(baselines counted SAFE)",
            "",
            "Definitions: false-safe rate = BROKE cases with verdict SAFE / all BROKE cases; "
            "breakage recall = BROKE cases with REVIEW or LIKELY_BREAKING / all BROKE cases; "
            "SAFE precision = OK cases among SAFE verdicts; abstention rate (UNKNOWN) = UNKNOWN "
            "verdicts / all BROKE and OK cases; LIKELY_BREAKING-only recall uses only "
            "LIKELY_BREAKING. Non-abstained accuracy = correct BROKE/OK verdicts among cases "
            "with a non-UNKNOWN verdict. Every rate is shown as raw k/n with a 95% Wilson "
            "interval. Bootstrap intervals are stratified by split and label, use a fixed "
            f"seed 0 and {resamples} resamples; per-category recall columns use those bootstrap "
            "intervals. "
            "Baselines are computed here from the same current-labeled cases: always_safe is "
            "SAFE by construction; semver_rule uses baselines.semver_rule, defined as "
            "'Review major bumps, plus minor bumps while the major version is zero.' Old/new "
            "versions come from candidates.jsonl, falling back to stored result diagnostics; "
            "unavailable or invalid versions default to SAFE. Stored baseline verdicts in "
            "results.jsonl are not used. Reason-correct recall requires verdict_correct and "
            "reason_correct on a BROKE result, matching its break_category to the fired rule.",
            "",
        ]
    )
    gap_lines = _known_gap_sections(selected)
    if gap_lines:
        lines.extend(gap_lines)
    else:
        lines.extend(["## Known gaps", "", "_No false-safe BROKE cases in this split._", ""])

    metric_names = [name for name, _ in _system_metrics(selected, SYSTEMS[0])]
    rows: list[list[str]] = []
    for index, name in enumerate(metric_names):
        rows.append([name, *[_system_metrics(selected, system)[index][1] for system in SYSTEMS]])
    lines.extend(["## Headline metrics", "", _table(["metric", *SYSTEMS], rows), ""])
    bootstrap_names = [name for name, _, _ in _metric_counts(scored, SYSTEMS[0])]
    bootstrap_rows = [
        [
            name,
            *[
                _bootstrap_rate_cell(scored, system, name, resamples=resamples)
                for system in SYSTEMS
            ],
        ]
        for name in bootstrap_names
    ]
    lines.extend(
        [
            "## Bootstrap confidence intervals "
            f"(95%, stratified by split and label; seed=0; B={resamples})",
            "",
            _table(["metric", *SYSTEMS], bootstrap_rows),
            "",
        ]
    )
    lines.extend(
        [
            "## Verdict and reason correctness (BumpCheck)",
            "",
            _table(["metric", "rate"], _correctness_rows(selected)),
            "",
        ]
    )

    lines.extend(
        [
            "## Abstention rate by label",
            "",
            _table(
                ["label", *SYSTEMS],
                [
                    [
                        label,
                        *[
                            _system_metrics(
                                [record for record in selected if record.get("label") == label],
                                system,
                            )[3][1]
                            for system in SYSTEMS
                        ],
                    ]
                    for label in LABELS
                ],
            ),
            "",
        ]
    )

    error_kinds = [
        str(record.get("error_kind"))
        for record in selected
        if record.get("error_kind") not in (None, "", "none")
    ]
    error_counts = Counter(error_kinds)
    lines.extend(
        [
            "## Errors and disputed labels",
            "",
            f"errors: {len(error_kinds)} of {len(scored)} evaluated",
            "",
            "Reported separately (never counted as SAFE): "
            + (
                ", ".join(f"{kind}={count}" for kind, count in sorted(error_counts.items()))
                or "none"
            ),
            "",
        ]
    )
    if disputed:
        lines.extend(
            [
                "Disputed cases excluded from metrics: "
                + ", ".join(str(record.get("case_id")) for record in disputed),
                "",
            ]
        )
    else:
        lines.extend(["Disputed cases excluded from metrics: none", ""])
    lines.extend(
        [
            f"Ignored result rows (unlabeled or label/category changed): {ignored}",
            "",
        ]
    )

    rule_rows = _rule_counts(selected)
    lines.extend(
        [
            "## Rules",
            "",
            _table(["rule", "fires", "TP (BROKE)", "FP (OK)"], rule_rows)
            if rule_rows
            else "_No rules fired._",
            "",
            "## Rules by label",
            "",
        ]
    )
    all_joined, _ = _join_current_labels(records, labels)
    for name in ("dev", "test", "all"):
        lines.extend(
            [
                f"### {name}",
                "",
                _table(["rule", "BROKE", "OK"], _rule_label_rows(all_joined, name)),
                "",
            ]
        )

    category_rows = _category_rows(selected, resamples=resamples)
    lines.extend(
        [
            "## Break categories",
            "",
            _table(
                [
                    "category",
                    "BROKE",
                    "OK",
                    "bumpcheck false-safe",
                    "always_safe false-safe",
                    "semver_rule false-safe",
                    "bumpcheck recall",
                    "always_safe recall",
                    "semver_rule recall",
                ],
                category_rows,
            )
            if category_rows
            else "_No labeled cases._",
            "",
        ]
    )

    for heading, key in (("Sampling source", "sampled_by"), ("Split", "split")):
        rows = _grouped_rates(selected, key)
        lines.extend(
            [
                f"## Slices by {heading}",
                "",
                _table(
                    [
                        key,
                        "BROKE",
                        "OK",
                        "bumpcheck false-safe",
                        "always_safe false-safe",
                        "semver_rule false-safe",
                    ],
                    rows,
                )
                if rows
                else "_No labeled cases._",
                "",
            ]
        )

    exclusion_counts = Counter(str(item.get("reason") or "other") for item in excluded)
    sampled_mix = _sampling_mix(candidates)
    round2 = any(round_number >= 2 for _, round_number in labels)
    lines.extend(
        [
            "## Selection bias",
            "",
            f"Loaded candidates: {len(candidates)}; scored cases in this split: {len(scored)}.",
            "",
            "Sampled-by mix: " + sampled_mix,
            "",
            "Failure-sampled candidates inflate the BROKE share, so overall rates and accuracy "
            "from this enriched benchmark must not be quoted; only false-safe among BROKE is "
            "meaningful here.",
            "",
            "Exclusion reason counts: "
            + (
                ", ".join(f"{key}={value}" for key, value in sorted(exclusion_counts.items()))
                or "none"
            ),
            "",
            "`parse_mismatch` and `not_single_package` exclusions remain undiagnosed. Labels "
            "are single-annotator round 1 unless round 2 exists"
            + (" (round 2 labels are present)." if round2 else "."),
            "",
        ]
    )
    return "\n".join(lines)


def write_report(
    directory: Path,
    records: list[dict[str, Any]],
    *,
    split: str,
    resamples: int = BOOTSTRAP_RESAMPLES,
) -> str:
    text = render_report(directory, records, split=split, resamples=resamples)
    path = Path(directory) / "eval" / "report.md"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8", newline="\n")
    return text
