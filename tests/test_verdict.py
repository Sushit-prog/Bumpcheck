from __future__ import annotations

from bumpcheck.verdict import should_fail


def test_fail_on_compares_safe_review_and_likely_breaking() -> None:
    assert not should_fail("SAFE", "REVIEW")
    assert should_fail("REVIEW", "REVIEW")
    assert should_fail("LIKELY_BREAKING", "REVIEW")
    assert not should_fail("SAFE", "LIKELY_BREAKING")
    assert not should_fail("REVIEW", "LIKELY_BREAKING")
    assert should_fail("LIKELY_BREAKING", "LIKELY_BREAKING")


def test_unknown_fails_only_when_fail_on_unknown_is_true() -> None:
    assert should_fail("UNKNOWN", "LIKELY_BREAKING", fail_on_unknown=True)
    assert should_fail("UNKNOWN", "REVIEW", fail_on_unknown=True)
    assert not should_fail("UNKNOWN", "LIKELY_BREAKING", fail_on_unknown=False)
    assert not should_fail("UNKNOWN", "REVIEW", fail_on_unknown=False)


def test_unknown_threshold_is_an_alias_for_review_and_the_flag() -> None:
    assert should_fail("UNKNOWN", "UNKNOWN", fail_on_unknown=False)
    assert should_fail("REVIEW", "UNKNOWN", fail_on_unknown=False)
    assert should_fail("LIKELY_BREAKING", "UNKNOWN", fail_on_unknown=False)
    assert not should_fail("SAFE", "UNKNOWN", fail_on_unknown=False)
