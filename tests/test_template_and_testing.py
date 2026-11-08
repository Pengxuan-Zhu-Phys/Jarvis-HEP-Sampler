from __future__ import annotations

import ast
import logging
from pathlib import Path

import numpy as np
import pytest

from jarvis_hep_sampler.errors import PluginLoadError
from jarvis_hep_sampler.log import SamplerLog, format_table
from jarvis_hep_sampler.template import render_template, write_template
from jarvis_hep_sampler.testing import (
    assert_conforms,
    check_plugin,
    reference_stream,
    run_offline,
)

from .conftest import EXAMPLES


def test_template_renders_valid_python():
    text = render_template("MySampler")
    ast.parse(text)
    assert '"method": "MySampler"' in text
    assert "__METHOD__" not in text


def test_template_checks_the_name():
    with pytest.raises(PluginLoadError):
        render_template("my_sampler")
    with pytest.raises(PluginLoadError, match="built-in"):
        render_template("Grid", reserved_names=["Grid"])
    with pytest.raises(PluginLoadError, match="no template"):
        render_template("MySampler", profile="unknown")


def test_write_template_never_overwrites(tmp_path):
    path = write_template("MySampler", tmp_path)
    assert path == tmp_path / "MySampler.py"
    with pytest.raises(FileExistsError, match="already exists"):
        write_template("MySampler", tmp_path)
    assert write_template("Other", tmp_path / "sub" / "o.py").exists()


def test_generated_template_conforms(tmp_path):
    path = write_template("MySampler", tmp_path)
    report = assert_conforms(path, dimension=3, options={"upper": 0.25})
    assert report.method == "MySampler"
    run = run_offline(path, dimension=3, point_number=50, options={"upper": 0.25})
    assert run.points.max() <= 0.25


@pytest.mark.parametrize("centered", [False, True])
def test_latin_hypercube_example(centered):
    run = run_offline(
        EXAMPLES / "LatinHypercube.py",
        variable_names=["mass", "coupling", "mixing"],
        point_number=200,
        seed=7,
        options={"centered": centered},
    )
    strata = np.floor(run.points * 200).astype(int)
    for column in strata.T:
        assert sorted(column) == list(range(200))
    assert run.settings_rows == [("centered", centered)]
    assert run.stop_reason == "point_number reached"
    assert_conforms(EXAMPLES / "LatinHypercube.py", dimension=2, options={"centered": centered})


def test_reference_stream_with_selection_and_resume(uniform_plugin):
    def keep(u: np.ndarray) -> bool:
        return bool(u[0] < 0.5)

    full = list(
        reference_stream(uniform_plugin, point_number=40, seed=2, dimension=2, selection=keep)
    )
    assert [p.accepted_index for p in full] == list(range(len(full)))
    assert all(p.u[0] < 0.5 for p in full)
    cut = full[len(full) // 2]
    tail = list(
        reference_stream(
            uniform_plugin,
            point_number=40,
            seed=2,
            dimension=2,
            selection=keep,
            start_candidate=cut.candidate_index,
            start_accepted=cut.accepted_index,
        )
    )
    expected = full[len(full) // 2 :]
    assert [(p.candidate_index, p.accepted_index) for p in tail] == [
        (p.candidate_index, p.accepted_index) for p in expected
    ]
    assert all(np.array_equal(a.u, b.u) for a, b in zip(tail, expected, strict=True))


def test_selection_rejecting_everything_ends_normally(uniform_plugin):
    run = run_offline(uniform_plugin, point_number=25, dimension=1, selection=lambda u: False)
    assert (run.candidates, run.accepted) == (25, 0)
    assert run.points.shape == (0, 1)
    assert run.stop_reason == "point_number reached"


def test_check_reports_failures_without_raising(write_plugin):
    bad = write_plugin(
        """
PLUGIN = {"api_version": 1, "method": "Bad", "version": "1", "profile": "independent"}

def draw(context, rng, plan):
    return [2.0] * context.dimension
""",
        "Bad.py",
    )
    report = check_plugin(bad, dimension=2)
    assert not report.ok
    assert report.failures()[0].name == "draw"
    assert "outside [0, 1]" in report.failures()[0].detail
    with pytest.raises(AssertionError, match="does not conform"):
        assert_conforms(bad, dimension=2)


def test_check_catches_hidden_state(write_plugin):
    stateful = write_plugin(
        """
import numpy as np

PLUGIN = {"api_version": 1, "method": "Stateful", "version": "1", "profile": "independent"}
_GLOBAL = np.random.default_rng()

def draw(context, rng, plan):
    return _GLOBAL.random(context.dimension)
""",
        "Stateful.py",
    )
    report = check_plugin(stateful, dimension=2)
    assert [item.name for item in report.failures()] == ["repeatability"]


def test_check_reports_load_errors(tmp_path: Path):
    report = check_plugin(tmp_path / "missing.py", dimension=1)
    assert report.items[0].name == "method" and report.items[0].skipped
    assert [item.name for item in report.failures()] == ["load"]
    assert not report.ok


def test_check_reimports_module_constants(write_plugin):
    path = write_plugin('''
import numpy as np
PLUGIN = {"api_version":1,"method":"ImportRandom","version":"1","profile":"independent"}
OFFSET = np.random.default_rng().random()
def draw(context, rng, plan):
    return [OFFSET] * context.dimension
''', "ImportRandom.py")
    report = check_plugin(path, dimension=1, point_number=5)
    assert [item.name for item in report.failures()] == ["repeatability"]


def test_check_uses_a_fresh_interpreter(write_plugin):
    path = write_plugin('''
import os
PLUGIN = {"api_version":1,"method":"ProcessLocal","version":"1","profile":"independent"}
def draw(context, rng, plan):
    return [os.getpid() / 1e9] * context.dimension
def checkpoint(state):
    return {}
def resume(setup, saved):
    return None
''', "ProcessLocal.py")
    report = check_plugin(path, dimension=1, point_number=5)
    assert [item.name for item in report.failures()] == ["resume"]


def test_block_points_have_an_independent_indexed_reference(write_plugin):
    path = write_plugin('''
PLUGIN = {"api_version":1,"method":"IndexedBlock","version":"1",
          "profile":"independent","block_size":4}
def draw_block(context, rng, plan):
    return [[(context.block_index * context.block_size + row) / context.point_number]
            for row in range(context.block_size)]
''', "IndexedBlock.py")
    assert_conforms(path, dimension=1, point_number=11)
    actual = run_offline(path, dimension=1, point_number=11)
    assert np.array_equal(actual.points[:, 0], np.arange(11) / 11)


def test_check_blocked_plugin(blocked_plugin):
    report = assert_conforms(blocked_plugin, dimension=2, point_number=10)
    assert report.items[0].name == "method"
    assert "block_size 4" in report.items[1].detail


def test_log_facade(caplog):
    log = SamplerLog("Demo")
    with caplog.at_level(logging.DEBUG, logger="jarvis_hep_sampler.Demo"):
        log.step("Demo Step ->", [("generation", 3), ("accepted", "40%")])
        log.adjust("scale", 0.1, 0.05, "acceptance too low")
        log.saved("Chain file", "/tmp/chain.csv")
        log.info("value %d", 5)
    messages = [record.getMessage() for record in caplog.records]
    assert messages[0].splitlines()[0] == "Demo Step ->"
    assert "generation | 3" in messages[0]
    assert messages[1] == "scale: 0.1 -> 0.05 (acceptance too low)"
    assert messages[2] == "Chain file saved to /tmp/chain.csv"
    assert messages[3] == "value 5"
    assert [record.levelno for record in caplog.records] == [
        logging.INFO,
        logging.WARNING,
        logging.WARNING,
        logging.INFO,
    ]


def test_log_facade_uses_the_given_backend():
    calls = []

    class Backend:
        def emit(self, level, message):
            calls.append(("emit", level, message))

        def emit_table(self, level, title, rows):
            calls.append(("table", level, title, list(rows)))

    log = SamplerLog("Demo", Backend())
    log.step("T", [("a", 1)])
    log.warning("w")
    assert calls == [("table", logging.INFO, "T", [("a", 1)]), ("emit", logging.WARNING, "w")]


def test_format_table_matches_the_jarvis_layout():
    assert format_table("Title ->", [("key", 1), ("longer key", "v")]).splitlines() == [
        "Title ->",
        "Field      | Value",
        "---------- | -----",
        "key        | 1",
        "longer key | v",
    ]


def test_optional_hooks_restore_array_plan_without_prepare(write_plugin):
    from jarvis_hep_sampler import IndependentSession, load_plugin_file
    from jarvis_hep_sampler.errors import PluginLoadError

    source = """
import numpy as np
PLUGIN = {"api_version": 1, "method": "ArrayPlan", "version": "1", "profile": "independent"}
def prepare(setup):
    return {"points": setup.rng().random((setup.point_number, setup.dimension))}
def draw(context, rng, plan):
    return plan["points"][context.candidate_index]
def checkpoint(state):
    return state
def resume(setup, saved):
    return saved
"""
    plugin = load_plugin_file(write_plugin(source, "ArrayPlan.py"))
    fresh = IndependentSession(plugin, seed=7, point_number=7, variable_names=["x"])
    fresh.prepare()
    point = fresh.point(4)
    snapshot = fresh.checkpoint()
    fresh.plan["points"][:] = 0
    resumed = IndependentSession(plugin, seed=7, point_number=7, variable_names=["x"])
    resumed.restore(snapshot)
    np.testing.assert_array_equal(resumed.point(4), point)
    resumed.plan["points"][:] = 0
    np.testing.assert_array_equal(snapshot["state"]["points"][4], point)

    path = write_plugin(source.split("def resume")[0], "Incomplete.py")
    with pytest.raises(PluginLoadError, match="define both checkpoint"):
        load_plugin_file(path)
    bad = source.replace("return state", "return {'object': object()}")
    report = check_plugin(write_plugin(bad, "InvalidSnapshot.py"), dimension=1)
    assert [item.name for item in report.failures()] == ["resume"]
