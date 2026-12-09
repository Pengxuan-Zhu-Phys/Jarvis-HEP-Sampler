"""DNN example conformance, legacy candidate sampling and checkpointed feedback."""
from __future__ import annotations

import json

import numpy as np
import pytest
from jarvis_hep_sampler import GenerationalSession, load_plugin_file
from jarvis_hep_sampler.testing import assert_conforms

from .conftest import EXAMPLES

pytest.importorskip("torch")

OPTIONS = {
    "num_iters": 1,
    "num_init": 8,
    "num_epochs": 64,
    "learning_rate": 0.01,
    "hidden_layers": [4],
    "outputs": ["z"],
    "prop_new": 0.5,
}


class PhysicalModel:
    def __init__(self, selection=lambda physical: True):
        self.selection = selection
        self.scored = []

    def to_physical(self, u):
        return {"x": 1.0 + 4.0 * u[0], "y": 10.0 + 2.0 * u[1]}

    def selected(self, physical):
        return self.selection(physical)

    def score(self, physical, predicted_outputs):
        self.scored.append((dict(physical), dict(predicted_outputs)))
        # A flat card likelihood makes every classifier-passing candidate acceptable.
        return 0.0


def session(model, options=OPTIONS, budget=16):
    return GenerationalSession(
        load_plugin_file(EXAMPLES / "DNN.py"), seed=7, max_evaluations=budget,
        variable_names=["x", "y"], options=options, model=model,
    )


def evaluate(batch, model):
    results = []
    for p in batch:
        physical = model.to_physical(p["u"])
        fields = {"z": physical["x"] + physical["y"], "w": physical["x"] - 2 * physical["y"]}
        results.append({"id": p["id"], "status":"ok", "logL": 0.0, "fields":fields})
    return results


def test_dnn_example_conforms_and_keeps_observable_fields():
    assert_conforms(
        EXAMPLES / "DNN.py", dimension=2, point_number=40, seed=7,
        options={**OPTIONS, "num_epochs":2},
    )
    model = PhysicalModel()
    s = session(model, {**OPTIONS, "outputs":["w","z"]})
    s.prepare()
    warmup = s.ask()
    s.tell(evaluate(warmup, model)[::-1])
    adaptive = s.ask()
    assert len(adaptive) == 8 and model.scored
    assert all(set(outputs) == {"w","z"} and np.isfinite(list(outputs.values())).all()
               for _, outputs in model.scored)
    assert all(1.0 <= p["x"] <= 5.0 and 10.0 <= p["y"] <= 12.0 for p, _ in model.scored)


def test_dnn_seeded_selection_precedes_the_evaluation_quota():
    model = PhysicalModel(lambda p: p["x"] > 3.0)
    s = session(model)
    s.prepare()
    generated = s.ask()
    # v1.6.16 uses the legacy NumPy stream and rejection-samples the selection
    # before counting a warmup evaluation. The 8 accepted draws must agree.
    legacy = np.random.RandomState(7)
    expected = []
    while len(expected) < 8:
        u = legacy.random_sample(2).tolist()
        if model.selected(model.to_physical(u)):
            expected.append(u)
    assert [p["u"] for p in generated] == expected
    assert all(p["tag"]["role"] == "uniform" for p in generated)


def test_dnn_full_pool_overfill_and_barrier_resume():
    model = PhysicalModel()
    original = session(model)
    original.prepare()
    warmup = original.ask()
    original.tell(evaluate(warmup, model)[::-1])
    checkpoint = json.loads(json.dumps(original.checkpoint(), allow_nan=False))
    restored_model = PhysicalModel()
    restored = session(restored_model)
    restored.restore(checkpoint)
    actual = original.ask()
    replay = restored.ask()
    assert replay == actual
    assert len(actual) == 8
    # A flat likelihood accepts all 8 candidates in one pool. A target of 4
    # adaptives leaves no uniform top-up: the legacy sampler keeps the surplus.
    assert all(p["tag"]["role"] == "recommended" for p in actual)
    legacy = np.random.RandomState(7)
    legacy.random_sample((8,2))
    assert [p["u"] for p in actual] == legacy.random_sample((8,2)).tolist()
    assert len(model.scored) == len(restored_model.scored) == 8
    assert restored_model.scored == model.scored
    assert original.tell(evaluate(actual, model)) == restored.tell(evaluate(replay, restored_model)[::-1])
    assert original.checkpoint() == restored.checkpoint()


def test_dnn_uniform_topup_follows_the_card_scored_batch():
    class SplitScore(PhysicalModel):
        def score(self, physical, predicted_outputs):
            assert "z" in predicted_outputs
            return 0.0 if physical["x"] > 3.0 else -1e9

    model = SplitScore()
    sampler = session(model)
    sampler.prepare()
    sampler.tell(evaluate(sampler.ask(), model))
    adaptive = sampler.ask()

    # All validity labels are true. This seed gives five high-scoring survivors
    # in one eight-proposal pool. The remaining three draws are fresh uniforms.
    legacy = np.random.RandomState(7)
    legacy.random_sample((8, 2))
    pool = legacy.random_sample((8, 2))
    log_scores = np.where(1.0 + 4.0 * pool[:, 0] > 3.0, 0.0, -1e9)
    accepted = np.log(legacy.random_sample(len(pool))) < (log_scores - log_scores.max())
    assert accepted.sum() == 5
    expected = [*pool[accepted].tolist(), *legacy.random_sample((3, 2)).tolist()]
    assert [p["u"] for p in adaptive] == expected
    assert [p["tag"]["role"] for p in adaptive] == ["recommended"] * 5 + ["uniform"] * 3


def test_dnn_regression_keeps_evaluations_older_than_4096():
    model = PhysicalModel()
    options = {**OPTIONS, "num_init": 4100, "num_epochs": 1, "prop_new": 1.0}
    sampler = session(model, options, budget=4101)
    sampler.prepare()
    count = 0
    while count < 4100:
        batch = sampler.ask()
        feedback = evaluate(batch, model)
        for slot, row in enumerate(feedback):
            row["fields"]["z"] = 4100.0 if count + slot == 0 else 0.0
        sampler.tell(feedback)
        count += len(batch)
    assert count == 4100
    adaptive = sampler.ask()
    assert len(adaptive) == 1 and adaptive[0]["tag"]["role"] == "uniform"
    sampler.tell(evaluate(adaptive, model))
    # The tagged regressor centers its target on the mean of all measured z.
    # Keeping only the newest 4,096 warmup records would give zero here.
    assert sampler.state["output_models"][0]["y_mean"] == [1.0]
