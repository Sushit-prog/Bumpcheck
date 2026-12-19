# Bench regression dataset

Committed, synthetic offline regression-gate dataset for CI. It has 15 cases
(5 `BROKE`, 10 `OK`) and all cases are `split=dev`. The test split is evaluated
only on demand before a release, never in CI.

## Snapshot contents

Each snapshot under `snapshots/` contains only the files the evaluation
pipeline reads:

- `manifest.json`
- `old-lock.txt` and `new-lock.txt`
- `old/metadata.json` and `new/metadata.json`
- one synthetic wheel per side
- the minimum `repo/` files needed for usage tracing or project Python detection

The snapshot fixtures in `tests/fixtures/offline_regressions/` contain only
hand-written API diffs and repository source, not snapshot trees. The cases here
are therefore synthetic equivalents of those fixtures and of the R8/R10 design
cases. Every wheel and repository file is original to BumpCheck; no
third-party source code is copied into this directory. The dataset is covered
by the repository's MIT license.

## Cases

| case_id | label | expected verdict | source note | license |
|---|---|---|---|---|
| regression/removed-symbol-used#1 | BROKE | LIKELY_BREAKING | synthetic; removed function imported and called (R4) | MIT, original to BumpCheck |
| regression/param-rename-used#3 | BROKE | LIKELY_BREAKING | synthetic equivalent of `offline_regressions/idna_removed_label` exact-keyword case (R4) | MIT, original to BumpCheck |
| regression/python-support-tightened#4 | BROKE | LIKELY_BREAKING | synthetic equivalent of `offline_regressions/python_version_support` R8 design case | MIT, original to BumpCheck |
| regression/required-param-added-used#5 | BROKE | LIKELY_BREAKING | synthetic; required parameter added and existing call misses it (R4) | MIT, original to BumpCheck |
| regression/dependency-conflict#17 | BROKE | LIKELY_BREAKING | synthetic equivalent of the R10 dependency-conflict design case (R10 overrides R5) | MIT, original to BumpCheck |
| regression/removed-symbol-unused#7 | OK | SAFE | synthetic equivalent of `offline_regressions/idna_removed_label` no-usage case (R7) | MIT, original to BumpCheck |
| regression/no-api-change#8 | OK | SAFE | synthetic; public API unchanged (R2) | MIT, original to BumpCheck |
| regression/optional-param-added#9 | OK | SAFE | synthetic; optional parameter added (R2/R7) | MIT, original to BumpCheck |
| regression/python-support-unchanged#10 | OK | SAFE | synthetic; `requires_python` unchanged (R2) | MIT, original to BumpCheck |
| regression/new-symbol-added-unused#11 | OK | SAFE | synthetic; additive API change only (R2) | MIT, original to BumpCheck |
| regression/dep-satisfied-no-use#12 | OK | SAFE | synthetic equivalent of the R10 satisfied-pin case (R7) | MIT, original to BumpCheck |
| regression/zero-scan-unknown#13 | OK | UNKNOWN | synthetic equivalent of `offline_regressions` zero-scan R9 case | MIT, original to BumpCheck |
| regression/removed-symbol-unused-attr#14 | OK | SAFE | synthetic; removed attribute exists but is not used (R7) | MIT, original to BumpCheck |
| regression/added-required-param-no-call#15 | OK | SAFE | synthetic; required parameter added but symbol is not called (R7) | MIT, original to BumpCheck |
| regression/removed-keyword-other-used#16 | OK | REVIEW | synthetic equivalent of `offline_regressions/idna_removed_label` non-matching-keyword case (R5) | MIT, original to BumpCheck |

`OK` means the bump is not labeled as broken. An `OK` case can still have a
`REVIEW` or `UNKNOWN` verdict; `expected_verdicts` in `gate-policy.json` pins
the current pipeline verdict for every case.

## Refreshing expected verdicts

Generate the verdicts from the current pipeline. Do not hand-edit them to force
the gate to pass:

```bash
uv run bumpcheck bench eval --dir bench/regression --split dev --force --jobs 1
uv run python -c "import json; rows=[json.loads(l) for l in open('bench/regression/eval/results.jsonl', encoding='utf-8')]; print(json.dumps({r['case_id']:r['verdicts']['bumpcheck'] for r in sorted(rows, key=lambda r:r['case_id'])}, indent=2))"
```

Review the printed verdicts, then update `expected_verdicts` in
`gate-policy.json` to match.
