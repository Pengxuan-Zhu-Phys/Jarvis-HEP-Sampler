"""Experimental, offline coordinate slice sampler and draft ask/tell driver.

Run ``python examples/SliceMCMC.py``. This is NOT a loadable SDK plug-in:
``generational`` execution and HEP feedback adaptation are not implemented yet.
The draft protocol and planned HEP integration are documented in Jarvis-Books:
Docs/Jarvis-HEP-Sampler/FEEDBACK_MCMC_DESIGN.md.

Original implementation of full-domain shrinkage on [0, 1], based on Neal,
"Slice Sampling" (2003), https://arxiv.org/abs/physics/0009028.
Every accepted coordinate update is a chain transition. Rejected trial points
are likelihood evaluations, not posterior draws. The target in unit space is
exp(logL(u)); HEP's future Variables transform supplies the configured prior.
"""

from __future__ import annotations

import json
import math
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from typing import Any

import numpy as np

from jarvis_hep_sampler.contexts import SetupContext
from jarvis_hep_sampler.log import SamplerLog
from jarvis_hep_sampler.output import check_point
from jarvis_hep_sampler.streams import generation_stream

# Draft metadata only. The public loader deliberately rejects this profile.
PLUGIN = {
    "api_version": 1,
    "method": "SliceMCMC",
    "version": "0.1.0",
    "profile": "generational",
    "state_version": 1,
    "statistical": True,
    "description": "Experimental offline random-coordinate slice sampling.",
    "feedback_return": {"mode": "minimal", "include_logl": True},
}


def _json_copy(value):
    """Snapshot only strict JSON; no pickle objects or non-finite state."""
    return json.loads(json.dumps(value, allow_nan=False))


def _integer(name, value, minimum):
    if isinstance(value, bool) or not isinstance(value, int) or value < minimum:
        raise ValueError(f"{name} must be an integer >= {minimum}")
    return value


@dataclass(frozen=True)
class DraftContext:
    """Local prototype type; not a supported SDK context or frozen API."""

    generation: int
    dimension: int
    remaining: int
    options: Mapping[str, Any]


def init_state(setup):
    options = setup.options
    count = _integer("chains", options.get("chains", 4), 1)
    steps = _integer("steps", options.get("steps", 1000), 1)
    burn = _integer("burn_in", options.get("burn_in", 200), 0)
    limit = _integer("max_trials", options.get("max_trials", 10000), 1)
    policy = options.get("on_failure", "halt")
    if policy not in {"halt", "reject"}:
        raise ValueError("on_failure must be halt or reject")
    return {
        "chains": [{"u": None, "logL": None, "moves": 0, "phase": "init"}
                   for _ in range(count)],
        "dimension": setup.dimension,
        "steps": steps,
        "burn_in": burn,
        "max_trials": limit,
        "on_failure": policy,
        "next_chain": 0,
        "emitted": [],
    }


def ask(state, context, rng):
    """Return the post-ask JSON state AND proposals, or None when finished.

    The explicit returned state preserves the random slice height, bracket and
    axis used to generate each proposal. Neither input state nor globals mutate.
    """
    state = _json_copy(state)
    state["emitted"] = []
    proposals = []
    chains = state["chains"]
    target = state["burn_in"] + state["steps"]
    for offset in range(len(chains)):
        index = (state["next_chain"] + offset) % len(chains)
        chain = chains[index]
        if chain["moves"] >= target:
            continue
        if len(proposals) >= context.remaining:
            break
        if chain["phase"] == "init":
            u = rng.random(context.dimension).tolist()
        else:
            if chain["phase"] == "start":
                chain.update(
                    phase="shrink", axis=int(rng.integers(context.dimension)),
                    level=chain["logL"] + math.log(max(float(rng.random()), 1e-300)),
                    left=0.0, right=1.0, trials=0,
                )
            if chain["trials"] >= state["max_trials"]:
                raise RuntimeError("slice trial limit reached; no truncated step is accepted")
            u = list(chain["u"])
            u[chain["axis"]] = float(rng.uniform(chain["left"], chain["right"]))
            chain["trials"] += 1
        proposals.append({"u": u, "tag": {"chain": index}})
    if not proposals:
        return None
    state["next_chain"] = (proposals[-1]["tag"]["chain"] + 1) % len(chains)
    return {"state": state, "proposals": proposals}


def tell(state, context, results):
    """Consume one ordered terminal result for every proposal, including rejects."""
    state = _json_copy(state)
    state["emitted"] = []
    for result in results:
        status = result["status"]
        if status not in {"ok", "failed", "selection_rejected"}:
            raise ValueError(f"unknown terminal status: {status}")
        if status == "failed" and state["on_failure"] == "halt":
            raise RuntimeError("likelihood evaluation failed; chain state has not advanced")
        score = result["logL"] if status == "ok" else -math.inf
        if isinstance(score, bool) or not isinstance(score, (int, float)):
            raise ValueError("ok feedback must include a real logL")
        if math.isnan(score) or score == math.inf:
            raise ValueError("NaN and +inf logL are invalid")
        chain_id = result["tag"]["chain"]
        chain = state["chains"][chain_id]
        u = result["u"]
        if chain["phase"] == "init":
            if math.isfinite(score):
                chain.update(u=list(u), logL=float(score), phase="start")
            continue
        if score >= chain["level"]:
            chain.update(u=list(u), logL=float(score), phase="start", moves=chain["moves"] + 1)
            if chain["moves"] > state["burn_in"]:
                state["emitted"].append({
                    "chain": chain_id, "step": chain["moves"] - state["burn_in"],
                    "u": list(u), "logL": float(score),
                })
        elif u[chain["axis"]] < chain["u"][chain["axis"]]:
            chain["left"] = u[chain["axis"]]
        else:
            chain["right"] = u[chain["axis"]]
    return state


class OfflineSession:
    """Draft barrier driver for this example only; no HEP/Redis imports.

    Results may arrive in any order. IDs are assigned by the driver. A barrier
    commits only after every ID has exactly one terminal result. Checkpointing
    is allowed only at barriers; an interrupted generation replays from its
    preceding snapshot using the same generation stream.
    """

    def __init__(self, *, dimension=2, seed=7, max_evaluations=100000, options=None):
        self.dimension = _integer("dimension", dimension, 1)
        self.seed = _integer("seed", seed, 0)
        self.max_evaluations = _integer("max_evaluations", max_evaluations, 1)
        self.options = _json_copy(options or {})
        setup = SetupContext(seed, max_evaluations, dimension,
                             tuple(f"x{i}" for i in range(dimension)),
                             self.options, SamplerLog("SliceMCMC"))
        self.state = init_state(setup)
        self.generation = 0
        self.candidates = 0
        self._pending = None
        self._asked_state = None

    def _context(self):
        return DraftContext(self.generation, self.dimension,
                            self.max_evaluations - self.candidates, self.options)

    def ask(self):
        if self._pending is not None:
            raise RuntimeError("tell the complete pending generation before asking again")
        if self.candidates >= self.max_evaluations:
            return None
        batch = ask(self.state, self._context(), generation_stream(self.seed, self.generation))
        if batch is None:
            return None
        self._asked_state = _json_copy(batch["state"])
        self._pending = []
        for offset, proposal in enumerate(batch["proposals"]):
            u = check_point(proposal["u"], dimension=self.dimension,
                            candidate_index=self.candidates + offset, method="SliceMCMC")
            self._pending.append({"id": f"{self.generation}:{offset}", "u": u.tolist(),
                                  "tag": _json_copy(proposal["tag"])})
        return _json_copy(self._pending)

    def tell(self, results: Sequence[Mapping[str, Any]]):
        if self._pending is None:
            raise RuntimeError("ask must precede tell")
        by_id = {}
        wanted = {item["id"] for item in self._pending}
        for item in results:
            key = item["id"]
            if key not in wanted or key in by_id:
                raise ValueError("feedback contains an unknown or duplicate proposal id")
            by_id[key] = item
        if set(by_id) != wanted:
            raise ValueError("feedback is missing terminal results")
        ordered = [{**proposal, "status": by_id[proposal["id"]]["status"],
                    "logL": by_id[proposal["id"]].get("logL")}
                   for proposal in self._pending]
        state = tell(self._asked_state, self._context(), ordered)
        self.state = _json_copy(state)
        self.candidates += len(ordered)
        self.generation += 1
        self._pending = self._asked_state = None
        return _json_copy(self.state["emitted"])

    def checkpoint(self):
        if self._pending is not None:
            raise RuntimeError("checkpoint is only allowed at a committed barrier")
        return _json_copy({
            "prototype_version": 1, "dimension": self.dimension, "seed": self.seed,
            "max_evaluations": self.max_evaluations, "options": self.options,
            "generation": self.generation, "candidates": self.candidates, "state": self.state,
        })

    @classmethod
    def restore(cls, checkpoint):
        data = _json_copy(checkpoint)
        if data["prototype_version"] != 1:
            raise ValueError("unsupported prototype checkpoint")
        session = cls(dimension=data["dimension"], seed=data["seed"],
                      max_evaluations=data["max_evaluations"], options=data["options"])
        session.generation = data["generation"]
        session.candidates = data["candidates"]
        session.state = data["state"]
        return session


def run_demo(
    loglikelihood: Callable[[np.ndarray], float] | None = None,
    *, dimension=2, seed=7, max_evaluations=100000, options=None, selection=None,
):
    """Run offline against a user-supplied log density on the unit cube.

    With no callback, use a truncated Gaussian centred at 0.5, sigma 0.12.
    Callback exceptions become failed terminal results (default policy: halt).
    Returned ``draws`` are chain states after warmup, NOT the evaluation cloud.
    """
    if loglikelihood is None:
        def loglikelihood(u):
            return float(-0.5 * np.sum(((u - 0.5) / 0.12) ** 2))
    session = OfflineSession(dimension=dimension, seed=seed,
                             max_evaluations=max_evaluations, options=options)
    draws = []
    while (batch := session.ask()) is not None:
        results = []
        for proposal in batch:
            u = np.array(proposal["u"])
            if selection is not None and not selection(u):
                status, score = "selection_rejected", None
            else:
                try:
                    raw = loglikelihood(u)
                    if isinstance(raw, (bool, np.bool_)):
                        raise ValueError("a boolean is not a log density")
                    score = float(raw)
                    status = "ok"
                except Exception:
                    status, score = "failed", None
            results.append({"id": proposal["id"], "status": status, "logL": score})
        draws.extend(session.tell(results))
    target = session.state["steps"] + session.state["burn_in"]
    complete = all(chain["moves"] >= target for chain in session.state["chains"])
    return {
        "draws": draws, "evaluations": session.candidates,
        "stop_reason": "chains complete" if complete else "evaluation budget reached",
        "checkpoint": session.checkpoint(),
    }


if __name__ == "__main__":
    run = run_demo()
    points = np.array([draw["u"] for draw in run["draws"]])
    print(json.dumps({
        "experimental": True, "hep_adapter": False,
        "draws": len(points), "evaluations": run["evaluations"],
        "mean": points.mean(axis=0).tolist(), "variance": points.var(axis=0).tolist(),
        "stop_reason": run["stop_reason"],
    }))
