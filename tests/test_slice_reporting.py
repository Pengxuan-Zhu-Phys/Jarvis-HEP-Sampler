"""Slice reporting exposes real algorithm counters without changing chain state."""

from copy import deepcopy
from pathlib import Path

from jarvis_hep_sampler import GenerationalSession, load_plugin_file

EXAMPLE = Path(__file__).resolve().parents[1] / "examples/SliceMCMC.py"


def session(**options):
    s = GenerationalSession.from_bounds(
        load_plugin_file(EXAMPLE),
        {"seed": 7, "max_evaluations": 13, **options},
        variable_names=["x", "y"],
    )
    s.prepare()
    return s


def advance(s):
    batch = s.ask()
    return s.tell([{"id": p["id"], "status": "ok", "logL": 0.0} for p in batch])


def test_reporting_counts_initialization_warmup_and_retained_separately():
    s = session(burn_in=2, steps=10)
    assert s.status(s.stats(0, 0))["initialized"] == 0
    advance(s)
    status = s.status(s.stats(s.candidates, s.retained))
    assert status["initialized"] == 4 and status["moves"] == status["retained"] == 0
    advance(s)
    status = s.status(s.stats(s.candidates, s.retained))
    assert status["warmup_done"] == 4 and status["warmup_total"] == 8
    assert status["retained"] == 0
    advance(s)
    advance(s)
    status = s.status(s.stats(s.candidates, s.retained))
    assert status["warmup_done"] == 8 and status["retained"] == s.retained == 1
    assert status["retained_target"] == 40 and status["completed_chains"] == 0
    assert len(status) == 8


def test_hooks_do_not_mutate_committed_state_or_reproducibility():
    first, second = session(burn_in=0), session(burn_in=0)
    for _ in range(4):
        assert advance(first) == advance(second)
        before = deepcopy(first.checkpoint())
        stats = first.stats(first.candidates, first.retained)
        first.settings_rows()
        first.summary_rows(stats)
        first.status(stats)
        assert first.checkpoint() == before == second.checkpoint()


def test_chain_details_are_bounded_and_settings_include_defaults():
    s = session(chains=32)
    rows = dict(s.summary_rows(s.stats(0, 0)))
    assert rows["additional chains"] == 16
    assert len([name for name in rows if name.startswith("chain ")]) == 16
    assert len(rows) <= 21
    assert dict(s.settings_rows())["steps"] == 1000
