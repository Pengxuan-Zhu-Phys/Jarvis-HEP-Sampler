"""Random-coordinate slice sampling as a Jarvis-HEP generational plugin.

Load with ``Jarvis sampler load examples/SliceMCMC.py``, then run the native
``SliceMCMC.eggbox.task.yaml``. Jarvis Workers evaluate Opera/calculators and
return logL through the SDK ask/tell contract. Running this file directly is
also supported as a small local Gaussian demonstration.

Original full-domain shrinkage implementation on [0,1], based on Neal,
"Slice Sampling" (2003), https://arxiv.org/abs/physics/0009028.
Rejected trials and burn-in are evaluations, not posterior draws. The target
in unit space is exp(logL(u)); HEP Variables supply the prior transformation.
"""

from __future__ import annotations

import json
import math
from collections.abc import Callable

import numpy as np

from jarvis_hep_sampler import GenerationalSession, load_plugin_file

PLUGIN = {
    "api_version": 1,
    "method": "SliceMCMC",
    "version": "1.0.1",
    "profile": "generational",
    "state_version": 1,
    "statistical": True,
    "description": "Random-coordinate slice sampling with Worker log-likelihood feedback.",
    "feedback_return": {"mode": "minimal", "include_logl": True},
}


def _json_copy(value):
    """Snapshot only strict JSON; no pickle objects or non-finite state."""
    return json.loads(json.dumps(value, allow_nan=False))


def _integer(name, value, minimum):
    if isinstance(value, bool) or not isinstance(value, int) or value < minimum:
        raise ValueError(f"{name} must be an integer >= {minimum}")
    return value


OPTIONS_SCHEMA = {
    "type": "object", "additionalProperties": False,
    "properties": {
        "chains": {"type": "integer", "minimum": 1, "maximum": 4096},
        "steps": {"type": "integer", "minimum": 1},
        "burn_in": {"type": "integer", "minimum": 0},
        "max_trials": {"type": "integer", "minimum": 1},
        "on_failure": {"enum": ["halt", "reject"]},
    },
}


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
                    "u": list(u), "logL": float(score), "source_id": result["id"],
                })
        elif u[chain["axis"]] < chain["u"][chain["axis"]]:
            chain["left"] = u[chain["axis"]]
        else:
            chain["right"] = u[chain["axis"]]
    return state


def transitions(state, context):
    """Only completed transitions after warmup enter the posterior chain."""
    return state["emitted"]


def stop_reason(state, stats):
    target = state["burn_in"] + state["steps"]
    if all(chain["moves"] >= target for chain in state["chains"]):
        return "chains complete"
    return "evaluation budget reached" if stats.candidates >= stats.point_number else None


def status(state, stats):
    """Small monitoring snapshot; trial throughput is not MCMC acceptance."""
    chains = state["chains"]
    burn, target = state["burn_in"], state["steps"]
    moves = [chain["moves"] for chain in chains]
    return {
        "chains": len(chains),
        "initialized": sum(chain["u"] is not None for chain in chains),
        "warmup_done": sum(min(value, burn) for value in moves),
        "warmup_total": burn * len(chains),
        "retained": sum(max(0, value - burn) for value in moves),
        "retained_target": target * len(chains),
        "completed_chains": sum(value >= burn + target for value in moves),
        "moves": sum(moves),
    }


def checkpoint(state):
    return dict(state)


def resume(setup, saved):
    return saved


def settings_rows(setup, state):
    return [("chains", len(state["chains"])), ("steps", state["steps"]),
            ("burn_in", state["burn_in"]), ("max_trials", state["max_trials"]),
            ("on_failure", state["on_failure"])]


def summary_rows(state, stats):
    info = status(state, stats)
    rows = [("initialized chains", f"{info['initialized']} / {info['chains']}"),
            ("warmup transitions", f"{info['warmup_done']} / {info['warmup_total']}"),
            ("retained transitions", f"{info['retained']} / {info['retained_target']}"),
            ("completed chains", info["completed_chains"])]
    for index, chain in enumerate(state["chains"][:16]):
        moves = chain["moves"]
        if chain["u"] is None:
            detail = "initializing"
        elif moves < state["burn_in"]:
            detail = f"warmup {moves}/{state['burn_in']}"
        else:
            detail = f"retained {moves - state['burn_in']}/{state['steps']}"
        rows.append((f"chain {index}", detail))
    if len(state["chains"]) > 16:
        rows.append(("additional chains", len(state["chains"]) - 16))
    return rows


class OfflineSession(GenerationalSession):
    """Convenience wrapper for the local demo; uses the same public SDK as HEP."""

    def __init__(self, *, dimension=2, seed=7, max_evaluations=100000, options=None, _initialize=True):
        super().__init__(load_plugin_file(__file__), seed=seed,
                         max_evaluations=max_evaluations,
                         variable_names=[f"x{i}" for i in range(dimension)], options=options)
        if _initialize:
            self.prepare()

    def checkpoint(self):
        from jarvis_hep_sampler.options import thaw_options
        return {"configuration": {"dimension": self.dimension, "seed": self.seed,
                                   "max_evaluations": self.max_evaluations,
                                   "options": thaw_options(self.options)},
                "session": super().checkpoint(), "state": self.state}

    @classmethod
    def restore(cls, checkpoint):
        session = cls(**checkpoint["configuration"], _initialize=False)
        GenerationalSession.restore(session, checkpoint["session"])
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
        "experimental": False, "hep_adapter": True,
        "draws": len(points), "evaluations": run["evaluations"],
        "mean": points.mean(axis=0).tolist(), "variance": points.var(axis=0).tolist(),
        "stop_reason": run["stop_reason"],
    }))
