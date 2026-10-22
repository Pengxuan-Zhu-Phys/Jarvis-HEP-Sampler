"""The optional Eggbox example uses installed HEP/Operas, not the SDK runtime."""

from __future__ import annotations

import csv
import json
import math
import runpy

import numpy as np
import pytest
import yaml

from .conftest import EXAMPLES

pytest.importorskip("jarvishep2", reason="offline Opera example requires Jarvis-HEP")
RUNNER = runpy.run_path(str(EXAMPLES / "run_slice_mcmc.py"))
EggboxExample = RUNNER["EggboxExample"]


@pytest.fixture
def card(tmp_path, monkeypatch):
    for key, value in {
        "JARVIS_OPERAS_CURVE_CACHE_ROOT": "curves",
        "JARVIS_OPERAS_PERSIST_FILE": "operas/legacy.json",
        "JARVIS_OPERAS_SOURCES_FILE": "operas/sources.json",
        "JARVIS_OPERAS_OVERRIDES_FILE": "operas/overrides.json",
        "JARVIS_OPERAS_USER_SOURCE_DIR": "operas/user_sources",
    }.items():
        monkeypatch.setenv(key, str(tmp_path / value))
    data = yaml.safe_load((EXAMPLES / "SliceMCMC.eggbox.offline.yaml").read_text())
    data["Prototype"]["output"] = str(tmp_path / "result")
    path = tmp_path / "eggbox.yaml"
    path.write_text(yaml.safe_dump(data))
    return path


def test_example_checks_without_evaluating_or_writing(card, monkeypatch, capsys):
    def forbidden(*args):
        raise AssertionError("--check must not evaluate or sample")
    monkeypatch.setattr(EggboxExample, "evaluate", forbidden)
    monkeypatch.setattr(EggboxExample, "run", forbidden)
    assert RUNNER["main"]([str(card), "--check"]) == 0
    assert '"samples_evaluated": 0' in capsys.readouterr().out
    assert not (card.parent / "result").exists()


def test_registry_eggbox_and_yaml_loglikelihood_match_physical_coordinates(card):
    example = EggboxExample(card)
    u = np.array([.27, .61])
    x, y = u * (10 * math.pi)
    expected = (math.sin(x) * math.cos(y) + 2.0) ** 5
    assert example.opera.operator == "helper.eggbox2d"
    assert example.evaluate(u) == pytest.approx(expected)


def test_tiny_budget_is_global_and_csv_export_never_reevaluates(card, monkeypatch):
    data = yaml.safe_load(card.read_text())
    data["Prototype"]["max_evaluations"] = 9
    data["Sampling"]["Bounds"].update(chains=2, steps=4, burn_in=0)
    card.write_text(yaml.safe_dump(data))
    example = EggboxExample(card)
    calls = []
    evaluate = example.evaluate

    def counted(u):
        calls.append(u.tolist())
        return evaluate(u)
    monkeypatch.setattr(example, "evaluate", counted)
    result = example.run()
    assert result["evaluations"] == len(calls) == 9
    assert result["stop_reason"] == "evaluation budget reached"
    summary = example.save(result)
    assert len(calls) == 9
    directory = card.parent / "result"
    rows = list(csv.DictReader((directory / "chain.csv").open()))
    assert len(rows) == len(result["draws"]) == summary["retained_draws"]
    assert json.loads((directory / "summary.json").read_text())["max_evaluations"] == 9
    assert json.loads((directory / "checkpoint.json").read_text())["session"]["candidates"] == 9
    with pytest.raises(FileExistsError):
        example.save(result)


@pytest.mark.parametrize("budget", [True, 0, 20001])
def test_invalid_or_over_limit_budgets_are_rejected(card, budget):
    data = yaml.safe_load(card.read_text())
    data["Prototype"]["max_evaluations"] = budget
    card.write_text(yaml.safe_dump(data))
    with pytest.raises(ValueError, match="max_evaluations"):
        EggboxExample(card)
