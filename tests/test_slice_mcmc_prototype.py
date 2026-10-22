"""Offline science and recovery checks for the explicitly experimental example."""

from __future__ import annotations

import json
import math
import runpy

import numpy as np
import pytest

from jarvis_hep_sampler.errors import PluginError
from jarvis_hep_sampler.loader import load_plugin_file

from .conftest import EXAMPLES

PROTOTYPE = runpy.run_path(str(EXAMPLES / "SliceMCMC.py"))
OfflineSession = PROTOTYPE["OfflineSession"]
run_demo = PROTOTYPE["run_demo"]


def feedback(batch, *, reverse=False):
    rows = [{"id": p["id"], "status": "ok",
             "logL": -30 * sum((x - .4) ** 2 for x in p["u"])} for p in batch]
    return rows[::-1] if reverse else rows


def drain(session, *, reverse=False):
    draws = []
    while (batch := session.ask()) is not None:
        draws.extend(session.tell(feedback(batch, reverse=reverse)))
    return draws


def test_slice_is_a_loadable_generational_plugin():
    plugin = load_plugin_file(EXAMPLES / "SliceMCMC.py")
    assert plugin.metadata.profile == "generational"
    assert "transitions" in plugin.hooks


@pytest.mark.parametrize("target", ["uniform", "gaussian", "beta"])
def test_slice_chain_moments_match_known_targets(target):
    if target == "uniform":
        def density(u):
            return 0.0
        mean, variance = .5, 1 / 12
    elif target == "gaussian":
        def density(u):
            return -.5 * sum(((u - .5) / .12) ** 2)
        # Truncation at >4 sigma changes variance by less than this test's tolerance.
        mean, variance = .5, .12 ** 2
    else:
        def density(u):
            if np.any((u <= 0) | (u >= 1)):
                return -math.inf
            return float(np.sum(np.log(u) + 4 * np.log1p(-u)))  # Beta(2, 5)
        mean, variance = 2 / 7, 10 / (49 * 8)
    run = run_demo(density, options={"chains": 4, "steps": 1500, "burn_in": 300})
    assert run["stop_reason"] == "chains complete"
    points = np.array([row["u"] for row in run["draws"]])
    assert points.shape == (6000, 2)
    assert np.all((0 <= points) & (points <= 1))
    np.testing.assert_allclose(points.mean(axis=0), mean, atol=.018)
    np.testing.assert_allclose(points.var(axis=0), variance, atol=.006)
    for chain in range(4):
        assert [row["step"] for row in run["draws"] if row["chain"] == chain] == list(
            range(1, 1501)
        )
    assert run["evaluations"] >= 4 * (1500 + 300 + 1)


def test_shuffled_feedback_and_barrier_restore_reproduce_exact_draws():
    settings = {"steps": 25, "burn_in": 5}
    reference = OfflineSession(options=settings)
    expected = drain(reference)
    session = OfflineSession(options=settings)
    head = []
    for _ in range(17):
        head.extend(session.tell(feedback(session.ask(), reverse=True)))
    checkpoint = json.loads(json.dumps(session.checkpoint(), allow_nan=False))
    restored = OfflineSession.restore(checkpoint)
    assert head + drain(restored, reverse=True) == expected
    assert restored.checkpoint() == reference.checkpoint()


def test_interrupted_generation_replays_from_previous_barrier():
    session = OfflineSession(options={"steps": 10, "burn_in": 2})
    for _ in range(9):
        session.tell(feedback(session.ask()))
    checkpoint = session.checkpoint()
    proposals = session.ask()
    with pytest.raises(PluginError, match="committed barrier"):
        session.checkpoint()
    with pytest.raises(PluginError, match="complete generation"):
        session.ask()
    restored = OfflineSession.restore(checkpoint)
    assert restored.ask() == proposals
    assert restored.tell(feedback(proposals, reverse=True)) == session.tell(feedback(proposals))
    assert drain(restored) == drain(session)


@pytest.mark.parametrize("kind", ["missing", "duplicate", "unknown"])
def test_invalid_result_sets_cannot_commit_a_partial_generation(kind):
    session = OfflineSession()
    original = session.checkpoint()
    batch = session.ask()
    rows = feedback(batch)
    if kind == "missing":
        rows.pop()
    elif kind == "duplicate":
        rows.append(rows[0])
    else:
        rows[0]["id"] = "not-a-proposal"
    with pytest.raises(PluginError, match="feedback"):
        session.tell(rows)
    assert session.state == original["state"]
    assert session.candidates == 0 and session.generation == 0
    session.tell(feedback(batch))
    assert session.generation == 1


@pytest.mark.parametrize("score", [None, True, math.nan, math.inf])
def test_missing_or_invalid_likelihood_is_never_zero_or_an_accepted_state(score):
    session = OfflineSession()
    batch = session.ask()
    rows = feedback(batch)
    rows[0]["logL"] = score
    with pytest.raises(PluginError, match="logL"):
        session.tell(rows)
    assert all(chain["u"] is None for chain in session.state["chains"])
    assert session.generation == 0


def test_failed_evaluation_halts_without_advancing_state():
    session = OfflineSession()
    batch = session.ask()
    rows = feedback(batch)
    rows[-1] = {"id": rows[-1]["id"], "status": "failed"}
    with pytest.raises(PluginError, match="evaluation failed"):
        session.tell(rows)
    assert all(chain["u"] is None for chain in session.state["chains"])
    assert session.candidates == 0


def test_all_selection_rejections_terminate_at_the_exact_budget():
    def should_not_evaluate(u):
        raise AssertionError("selection rejection must not evaluate a likelihood")
    run = run_demo(should_not_evaluate, max_evaluations=13, selection=lambda u: False)
    assert run["draws"] == [] and run["evaluations"] == 13
    assert run["stop_reason"] == "evaluation budget reached"
    assert all(chain["u"] is None for chain in run["checkpoint"]["state"]["chains"])


def test_failed_points_can_only_be_rejected_by_an_explicit_policy():
    def failure(u):
        raise RuntimeError("calculator failed")
    run = run_demo(failure, max_evaluations=9, options={"on_failure": "reject"})
    assert run["draws"] == [] and run["evaluations"] == 9
    assert run["stop_reason"] == "evaluation budget reached"


def test_slice_trial_limit_halts_instead_of_accepting_an_unfinished_step():
    session = OfflineSession(options={"chains": 1, "max_trials": 1})
    batch = session.ask()
    session.tell([{"id": batch[0]["id"], "status": "ok", "logL": 0.0}])
    batch = session.ask()
    session.tell([{"id": batch[0]["id"], "status": "ok", "logL": -math.inf}])
    with pytest.raises(PluginError, match="no truncated step"):
        session.ask()
    assert session.state["chains"][0]["moves"] == 0


def test_boolean_evaluator_output_is_not_coerced_to_a_log_density():
    with pytest.raises(PluginError, match="evaluation failed"):
        run_demo(lambda u: True, max_evaluations=1)
