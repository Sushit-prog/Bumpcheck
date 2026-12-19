# Changelog

## Unreleased

### Added

- `bench gate` command and policy files for non-blocking benchmark regression checks.
- CI `regression-gate` job that evaluates the committed 15-case synthetic dev regression set and reports policy failures without blocking the build. Its false-safe, recall, and precision figures are regression-set results, not accuracy measurements.

## 0.1.3

### Added

- GitHub Action input `bumpcheck-version` (defaults to the pinned published release) so the action installs BumpCheck with `uv tool install` instead of running `uv sync` in the consumer repository.
- GitHub Action inputs `fail-on-unknown`, `cache-max-mb`, `base-path`, and `head-path`. The local paths allow non-PR smoke checks.
- Best-effort PR comments: the report is always uploaded and written to the job summary; a read-only token only produces a warning annotation.
- API-diff cache persistence via `actions/cache`, with an oldest-first size cap.
- Cached wheels are recorded with a sha256 digest and verified when read from the cache.
- Golden verdict hash for the offline regression fixtures, stored next to `PIPELINE_VERSION`.
- CI end-to-end test that installs the wheel built from the current commit.
- Post-release smoke test that installs the published wheel from PyPI.
- The action default `bumpcheck-version` is `0.1.3`. The action fails early with a clear error when `bumpcheck-version` is older than `0.1.3` because the action always passes `--fail-on-unknown`.

### Changed

- `--fail-on` now compares only `SAFE`, `REVIEW`, and `LIKELY_BREAKING`. `UNKNOWN` fails when `--fail-on-unknown` is true (default) and `--fail-on UNKNOWN` remains an alias that implies the flag.
- `PIPELINE_VERSION` bumped to `0.2.0-rules2` for the R8/R9/R10 rule additions that shipped without a version bump.
- Action checkouts use a base/head layout under `.bumpcheck/` and no longer overwrite the caller workspace.
- Third-party GitHub Actions are pinned to commit SHAs.
- The action warns and skips when the configured lockfile is missing from both checkouts, and skips when the lockfile did not change.

### Fixed

- The GitHub Action no longer requires the consumer repository to be a uv project.
- `fail-on: REVIEW` no longer silently passes an `UNKNOWN` verdict.
- Post-release `action-default` smoke now exercises the default action path outside a pull request and accepts the expected threshold failure.

## 0.1.2

- Detect dependency conflicts with R10.
- Harden archive extraction and offline regressions.
- Expose fine-grained benchmark reports.

## 0.1.1

- Initial public fixes after the first release.

## 0.1.0

- Deterministic lockfile parsing, Griffe API diffing, AST usage tracing, Python support checks, rule engine, CLI, GitHub Action, and benchmark tooling.
