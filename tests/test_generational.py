"""Public state machine, protocol validation and generational CLI contract."""

from __future__ import annotations

import copy
import json
from pathlib import Path

import pytest

from jarvis_hep_sampler import GenerationalSession, load_plugin_file, load_plugin_source
from jarvis_hep_sampler.errors import PluginError, PluginOutputError, PluginResumeMismatch
from jarvis_hep_sampler.template import render_template
from jarvis_hep_sampler.testing import check_plugin

SLICE = Path(__file__).resolve().parents[1] / "examples" / "SliceMCMC.py"


def session(source=None, budget=19, options=None):
    plugin = (
        load_plugin_source(source.encode(), origin="test_plugin.py")
        if source
        else load_plugin_file(SLICE)
    )
    value = GenerationalSession(
        plugin, seed=7, max_evaluations=budget, variable_names=["x", "y"], options=options or {}
    )
    value.prepare()
    return value


def result(batch, score=0.0):
    return [{"id": p["id"], "status": "ok", "logL": score} for p in batch]


def test_public_session_barrier_restores_and_replays_pending():
    s = session(options={"burn_in": 0})
    s.tell(result(s.ask()))
    checkpoint = json.loads(json.dumps(s.checkpoint(), allow_nan=False))
    proposals = s.ask()
    with pytest.raises(PluginError, match="barrier"):
        s.checkpoint()
    restored = GenerationalSession(
        s.plugin, seed=s.seed, max_evaluations=s.max_evaluations,
        variable_names=s.setup.variable_names, options={"burn_in": 0},
    )
    assert not restored.can_checkpoint
    restored.restore(checkpoint)
    assert restored.ask() == proposals
    assert restored.tell(result(proposals)[::-1]) == s.tell(result(proposals))
    assert restored.checkpoint() == s.checkpoint()


def test_optional_model_is_rebound_after_a_json_checkpoint():
    class Model:
        def to_physical(self, u): return {"x": 2*u[0]}
        def selected(self, physical): return physical["x"] > 0
        def score(self, physical, predicted_outputs): return physical["x"] - predicted_outputs["z"]

    plugin = load_plugin_source(
        b'PLUGIN={"api_version":1,"method":"ModelProbe","version":"1","profile":"generational","proposal_model":True}\n'
        b'def init_state(setup): return {"x":setup.model.to_physical([0.25])["x"]}\n'
        b'def ask(state, context, rng):\n'
        b'    physical=context.model.to_physical([0.25])\n'
        b'    assert context.model.selected(physical) and context.model.score(physical, {"z": 0.25})==0.25\n'
        b'    return {"state":state,"proposals":[{"u":[0.25]}]}\n'
        b'def tell(state, context, results): return state\n'
        b'def checkpoint(state): return state\n'
        b'def resume(setup, saved): return saved\n', origin="model-probe.py",
    )
    options = dict(seed=7,max_evaluations=2,variable_names=["x"])
    with pytest.raises(PluginError, match="requires a host proposal model"):
        GenerationalSession(plugin, **options)
    first = GenerationalSession(plugin, model=Model(), **options)
    first.prepare()
    first.tell(result(first.ask()))
    saved = json.loads(json.dumps(first.checkpoint(), allow_nan=False))
    second = GenerationalSession(plugin, model=Model(), **options)
    second.restore(saved)
    assert second.ask() == first.ask()


@pytest.mark.parametrize(
    "mutate",
    [
        lambda r: r.pop(),
        lambda r: r.append(r[0]),
        lambda r: r[0].update(id="unknown"),
        lambda r: r[0].update(logL=True),
        lambda r: r[0].update(logL=None),
        lambda r: r[0].update(logL=float("nan")),
        lambda r: r[0].update(logL=float("inf")),
        lambda r: r[0].update(status="Completed"),
        lambda r: r[0].update(status="failed"),
    ],
)
def test_protocol_errors_never_commit(mutate):
    s = session()
    before = s.state
    batch = s.ask()
    results = result(batch)
    mutate(results)
    with pytest.raises(PluginError):
        s.tell(results)
    assert s.state == before and s.candidates == 0
    s.tell(result(batch))
    assert s.candidates == 4


def test_valid_minus_infinity_is_not_a_calculation_failure():
    s = session(budget=1)
    s.tell(result(s.ask(), -float("inf")))
    assert s.candidates == 1 and s.state["chains"][0]["u"] is None
    assert s.ask() is None


@pytest.mark.parametrize(
    "field,value", [("candidates", 30), ("identity", "different"), ("state", None)]
)
def test_modified_checkpoint_is_rejected(field, value):
    s = session()
    checkpoint = s.checkpoint()
    checkpoint[field] = value
    with pytest.raises(PluginResumeMismatch):
        session().restore(checkpoint)


def test_checkpoint_cannot_cross_scientific_settings():
    checkpoint = session().checkpoint()
    with pytest.raises(PluginResumeMismatch):
        session(budget=20).restore(checkpoint)


BASE = """
PLUGIN = {"api_version":1, "method":"TestGeneration", "version":"1",
          "profile":"generational", "state_version":1}
def init_state(setup): return {"n": 0}
def tell(state, context, results): return {"n": state["n"] + 1}
"""


@pytest.mark.parametrize(
    "body",
    [
        'return {"state": state, "proposals": [{"u":[2,0]}]}',
        'return {"state": state, "proposals": [{"u":[0,0]}]*2}',
        'return {"state": {"n": float("inf")}, "proposals": []}',
        'return {"state": state, "proposals": [{"u":[0,0],"tag":{1:"bad"}}]}',
        'return [{"u":[0,0]}]',
    ],
)
def test_invalid_ask_output(body):
    s = session(BASE + "\ndef ask(state, context, rng):\n    " + body, budget=1)
    with pytest.raises(PluginError):
        s.ask()
    assert s.state == {"n": 0}


def test_empty_generations_have_a_finite_guard():
    s = session(
        BASE + '\ndef ask(state, context, rng): return {"state":state,"proposals":[]}', budget=1
    )
    for _ in range(32):
        assert s.ask() == []
        s.tell([])
    with pytest.raises(PluginOutputError, match="empty generations"):
        s.ask()
    assert s.candidates == 0


@pytest.mark.parametrize(
    "point",
    [
        '{"logL": True, "u": [0, 1], "physical": None}',
        '{"logL": 0, "u": [0, 2], "physical": None}',
        '{"logL": 0, "u": [0, 1], "physical": [2]}',
        '{"logL": 0, "u": [0, 1], "physical": [2, float("inf")]}',
    ],
)
def test_best_fit_rejects_invalid_score_and_coordinates(point):
    s = session(
        BASE + "\ndef ask(state, context, rng): return None\n"
        f"def best_fit(state): return {point}\n"
    )
    with pytest.raises(PluginOutputError):
        s.best_fit()


def test_plugin_mutation_does_not_change_committed_state():
    source = (
        BASE
        + """
def ask(state, context, rng):
    state["n"] = 99
    raise RuntimeError("mutated then failed")
"""
    )
    s = session(source)
    with pytest.raises(PluginError):
        s.ask()
    assert s.state == {"n": 0}


def test_metropolis_template_keeps_repeated_rejected_states():
    s = session(render_template("ExampleMetropolis", profile="generational"), budget=3)
    s.tell(result(s.ask(), 0.0))
    old = copy.deepcopy(s.state["u"])
    events = s.tell(result(s.ask(), -float("inf")))
    assert events[0]["u"] == old
    assert events[0]["step"] == 1


def test_slice_and_template_conformance_in_fresh_process(tmp_path):
    template = tmp_path / "ExampleMetropolis.py"
    template.write_text(render_template("ExampleMetropolis", profile="generational"))
    for plugin in [SLICE, template]:
        report = check_plugin(plugin, dimension=2, point_number=81)
        assert report.ok, report.rows()
        assert "toy Gaussian" in str(report.rows())
        assert next(item for item in report.items if item.name == "resume").skipped == (plugin != SLICE)
