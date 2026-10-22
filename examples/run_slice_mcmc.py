"""Run the offline SliceMCMC YAML example using local HEP Operas evaluation.

No Redis, Workers or Jarvis sampler registration is used. This runner is an
optional local companion. For the native Worker workflow, use
SliceMCMC.eggbox.task.yaml with Jarvis sampler load and Jarvis run.
"""

from __future__ import annotations

import argparse
import csv
import json
import math
import runpy
from pathlib import Path

import numpy as np
import yaml


class EggboxExample:
    def __init__(self, path):
        # These dependencies belong to this example; the SDK never imports HEP.
        from jarvishep2.likelihood import LogLikelihoodEvaluator
        from jarvishep2.mapper import MapperPipeline
        from jarvishep2.operas import OperasModule

        self.path = Path(path).expanduser().resolve()
        self.card = yaml.safe_load(self.path.read_text(encoding="utf-8"))
        if not isinstance(self.card, dict) or set(self.card) != {"Prototype", "Sampling", "Operas"}:
            raise ValueError("expected an offline Prototype/Sampling/Operas card")
        prototype = self.card["Prototype"]
        self.budget = prototype["max_evaluations"]
        if isinstance(self.budget, bool) or not isinstance(self.budget, int):
            raise ValueError("Prototype.max_evaluations must be an integer")
        if not 1 <= self.budget <= 20000:
            raise ValueError("this example requires 1 <= max_evaluations <= 20000")
        sampling = self.card["Sampling"]
        if sampling["Method"] != "SliceMCMC":
            raise ValueError("this runner only supports the offline SliceMCMC prototype")
        if set(sampling) != {"Method", "Bounds", "Variables", "LogLikelihood"}:
            raise ValueError("unsupported Sampling keys in the offline example")
        bounds = dict(sampling["Bounds"])
        self.seed = bounds.pop("seed", 7)
        if set(bounds) - {"chains", "steps", "burn_in", "max_trials", "on_failure"}:
            raise ValueError("unknown offline SliceMCMC Bounds option")
        self.options = bounds
        self.mapper = MapperPipeline.from_config(self.card)
        self.names = self.mapper.variable_names
        if tuple(self.names) != ("x", "y"):
            raise ValueError("the Eggbox example requires Variables x and y, in that order")
        if any(v["distribution"]["type"] != "Flat" for v in sampling["Variables"]):
            raise ValueError("this example uses continuous Flat variables")
        modules = self.card["Operas"]["Modules"]
        if len(modules) != 1 or modules[0]["operator"] != "helper.eggbox2d":
            raise ValueError("this example requires the Jarvis-Operas helper.eggbox2d operator")
        self.opera = OperasModule(modules[0]["name"], modules[0])
        self.opera.preload()
        self.likelihood = LogLikelihoodEvaluator(sampling["LogLikelihood"])
        self.prototype = runpy.run_path(str(Path(__file__).with_name("SliceMCMC.py")))
        # Validate setup/options without asking for or evaluating any points.
        self.prototype["OfflineSession"](dimension=2, seed=self.seed,
                                         max_evaluations=self.budget, options=self.options)
        self.output = (self.path.parent / prototype["output"]).resolve()

    def evaluate(self, u):
        params = self.mapper.map(u)
        observables = {**params, **self.opera.execute(params, {})}
        score = float(self.likelihood.evaluate(observables)["LogL"])
        if not math.isfinite(score):
            raise ValueError("Eggbox must return a finite logL")
        return score

    def run(self):
        return self.prototype["run_demo"](
            self.evaluate, dimension=2, seed=self.seed,
            max_evaluations=self.budget, options=self.options,
        )

    def save(self, run, output=None):
        directory = Path(output).expanduser().resolve() if output else self.output
        # Keep previous manual runs intact; --output selects another directory.
        directory.mkdir(parents=True, exist_ok=False)
        fields = ["chain", "step", "u_x", "u_y", "x", "y", "logL"]
        with (directory / "chain.csv").open("w", encoding="utf-8", newline="") as handle:
            writer = csv.DictWriter(handle, fieldnames=fields)
            writer.writeheader()
            for row in run["draws"]:
                writer.writerow({"chain": row["chain"], "step": row["step"],
                                 "u_x": row["u"][0], "u_y": row["u"][1],
                                 **self.mapper.map(np.array(row["u"])), "logL": row["logL"]})
        summary = {
            "experimental": True, "hep_adapter": False, "card": str(self.path),
            "operator": self.opera.operator, "max_evaluations": self.budget,
            "evaluations": run["evaluations"], "retained_draws": len(run["draws"]),
            "stop_reason": run["stop_reason"], "output": str(directory),
        }
        outputs = [("summary.json", summary), ("checkpoint.json", run["checkpoint"])]
        for filename, payload in outputs:
            (directory / filename).write_text(json.dumps(payload, indent=2, allow_nan=False) + "\n")
        return summary


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("card", type=Path, help="Offline SliceMCMC Eggbox YAML")
    parser.add_argument(
        "--check", action="store_true", help="Validate without sampling or writing results"
    )
    parser.add_argument("--output", type=Path, help="New output directory for this run")
    args = parser.parse_args(argv)
    try:
        model = EggboxExample(args.card)
        if args.check:
            print(json.dumps({"ok": True, "offline": True, "operator": model.opera.operator,
                              "max_evaluations": model.budget, "samples_evaluated": 0}))
            return 0
        output = args.output.expanduser().resolve() if args.output else model.output
        if output.exists():
            raise FileExistsError(
                f"output already exists: {output}; choose a new --output directory"
            )
        print(json.dumps(model.save(model.run(), args.output), indent=2))
        return 0
    except (ImportError, OSError, KeyError, TypeError, ValueError, RuntimeError) as exc:
        parser.exit(2, f"Offline SliceMCMC example: {exc}\n")


if __name__ == "__main__":
    raise SystemExit(main())
