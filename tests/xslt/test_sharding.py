"""Deterministic conformance shards preserve the complete selected case set."""

from __future__ import annotations

import pytest
from tests.xslt.baseline import Baseline, restrict_baseline
from tests.xslt.catalog import load_catalog
from tests.xslt.ci_contract_support import REPO_ROOT
from tests.xslt.selection import select_cases, shard_cases
from tests.xslt.suite import SUITE_PROFILES

CORPUS = REPO_ROOT / "tests" / "xslt" / "corpus" / "catalog.xml"
requires_corpus = pytest.mark.skipif(
    not CORPUS.is_file(),
    reason="initialize the pinned XSLT corpus submodule",
)


@requires_corpus
def test_two_shards_are_disjoint_complete_and_stable() -> None:
    catalog = load_catalog(CORPUS)
    for profile in SUITE_PROFILES.values():
        selected = select_cases(catalog, profile.feature_profile)
        first = shard_cases(selected, "1/2")
        second = shard_cases(selected, "2/2")

        assert first == selected[0::2]
        assert second == selected[1::2]
        assert len(first) + len(second) == len(selected)
        assert not {case.name for case in first} & {case.name for case in second}
        assert shard_cases(selected, "1/2") == first


@requires_corpus
def test_four_shards_are_disjoint_complete_and_stable() -> None:
    catalog = load_catalog(CORPUS)
    for profile in SUITE_PROFILES.values():
        selected = select_cases(catalog, profile.feature_profile)
        shards = [shard_cases(selected, f"{index}/4") for index in range(1, 5)]

        assert shards == [selected[index::4] for index in range(4)]
        assert sum(map(len, shards)) == len(selected)
        assert len({case.name for shard in shards for case in shard}) == len(selected)
        assert shards == [shard_cases(selected, f"{index}/4") for index in range(1, 5)]


@requires_corpus
def test_default_shard_runs_every_case() -> None:
    catalog = load_catalog(CORPUS)
    selected = select_cases(catalog, SUITE_PROFILES["xslt10"].feature_profile)
    assert shard_cases(selected, None) == selected


@pytest.mark.parametrize("value", ["", "1", "0/2", "3/2", "1/0", "a/2", "1/2/3"])
def test_invalid_shard_is_rejected(value: str) -> None:
    with pytest.raises(ValueError, match="PYXSD_XSLT_SHARD"):
        shard_cases((), value)


def test_recorded_baseline_is_restricted_to_the_same_shard() -> None:
    recorded = Baseline(
        {"profile": "xslt30"},
        {"first": "pass", "second": "fail", "third": "timeout"},
    )
    assert restrict_baseline(recorded, {"first", "third"}) == Baseline(
        {"profile": "xslt30"},
        {"first": "pass", "third": "timeout"},
    )


def test_full_gate_shards_execution_and_recorded_baseline() -> None:
    source = (REPO_ROOT / "tests" / "test_xslt_suite.py").read_text(encoding="utf-8")
    assert "cases = shard_cases(" in source
    assert "recorded = restrict_baseline(" in source
