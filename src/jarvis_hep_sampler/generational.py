"""Pure ask/tell execution; no host, queue, filesystem or likelihood dependency.

The host evaluates proposals and supplies exactly one terminal result per ID.
Only complete barriers can be checkpointed. Interrupted generations replay from
that barrier with the same generation stream. See FEEDBACK_MCMC_DESIGN in Books.
"""

from __future__ import annotations

import json
import math
from collections.abc import Mapping, Sequence
from typing import Any

from jarvis_hep_sampler.contexts import GenerationContext, GenerationSetupContext
from jarvis_hep_sampler.errors import (
    PluginConfigError,
    PluginLoadError,
    PluginOutputError,
)
from jarvis_hep_sampler.log import SamplerLog
from jarvis_hep_sampler.metadata import GENERATIONAL
from jarvis_hep_sampler.options import freeze_options, parse_reserved, split_bounds, thaw_options
from jarvis_hep_sampler.output import check_point
from jarvis_hep_sampler.session import IndependentSession
from jarvis_hep_sampler.streams import generation_stream

MAX_GENERATION = 4096
MAX_EMPTY_GENERATIONS = 32
MAX_STATE_BYTES = 8 * 1024 * 1024
MAX_TAG_BYTES = 65536


def json_copy(value: Any, *, limit: int = MAX_STATE_BYTES) -> Any:
    """Strict JSON data, string keys, finite numbers and bounded serialized size."""
    plain = thaw_options(freeze_options({"value": value}))["value"]
    encoded = json.dumps(plain, allow_nan=False, sort_keys=True, separators=(",", ":"))
    if len(encoded.encode("utf-8")) > limit:
        raise ValueError(f"JSON value exceeds {limit} bytes")
    return json.loads(encoded)


class GenerationalSession(IndependentSession):
    """Validated, deterministic state machine shared by HEP and SDK checks.

    init_state(setup) -> JSON state
    ask(state, context, rng) -> {state, proposals: [{u, tag}]} | None
    tell(post_ask_state, context, ordered_results) -> JSON state
    transitions(state, context) -> [{chain, step, u, logL, source_id?}] (optional)
    best_fit(state) -> {logL, u, physical} | None (optional)

    State arguments are isolated copies. ID, u and tag in results always come
    from the original ask, never from an evaluator's untrusted replacement.
    """

    def __init__(self, plugin, *, seed, max_evaluations, variable_names, options=None, log=None, model=None):
        if plugin.metadata.profile != GENERATIONAL:
            raise PluginLoadError(
                "GenerationalSession needs profile 'generational'", method=plugin.method
            )
        settings = parse_reserved({"seed": seed, "max_evaluations": max_evaluations}, GENERATIONAL)
        names = tuple(str(name) for name in variable_names)
        if not names:
            raise PluginConfigError("a sampler needs at least one variable", method=plugin.method)
        self.plugin = plugin
        self.log = log if log is not None else SamplerLog(plugin.method)
        self.options = freeze_options(options)
        if plugin.metadata.proposal_model and not all(
            callable(getattr(model, name, None)) for name in ("to_physical", "selected", "score")
        ):
            raise PluginConfigError(
                "this plugin requires a host proposal model with to_physical(), selected() and score(); "
                "use a supporting host or supply model= when constructing the session",
                method=plugin.method,
            )
        self.setup = GenerationSetupContext(
            settings.seed, settings.max_evaluations, len(names), names, self.options, self.log,
            model if plugin.metadata.proposal_model else None,
        )
        self.hook_errors = []
        self._failed_hooks = set()
        self._plan = None
        self._prepared = False
        self._block = None
        self.generation = 0
        self.candidates = 0
        self._pending = None
        self._asked_state = None
        self._empty_generations = 0
        self._last_steps = {}
        self.retained = 0
        self.finished = False

    @classmethod
    def from_bounds(cls, plugin, bounds, *, variable_names, log=None, model=None):
        reserved, options = split_bounds(bounds, GENERATIONAL)
        settings = parse_reserved(reserved, GENERATIONAL)
        return cls(
            plugin,
            seed=settings.seed,
            max_evaluations=settings.max_evaluations,
            variable_names=variable_names,
            options=options,
            log=log,
            model=model,
        )

    @property
    def max_evaluations(self):
        return self.setup.max_evaluations

    @property
    def state(self):
        return json_copy(self._plan)

    @property
    def plan(self):
        return self.state

    def _context(self):
        return GenerationContext(
            self.generation,
            self.dimension,
            self.max_evaluations - self.candidates,
            self.setup.variable_names,
            self.options,
            self.log,
            self.setup.model,
        )

    def _invoke(self, name, *args):
        try:
            return self.plugin.functions[name](*args)
        except Exception as exc:
            raise PluginOutputError(
                f"{name}() failed: {type(exc).__name__}: {exc}",
                method=self.method,
                source=str(self.plugin.source_path),
            ) from exc

    def _json(self, value, *, limit=MAX_STATE_BYTES):
        try:
            return json_copy(value, limit=limit)
        except (ValueError, TypeError, PluginConfigError, RecursionError) as exc:
            raise PluginOutputError(f"invalid JSON state/tag: {exc}", method=self.method) from exc

    def prepare(self):
        super().prepare()
        self._plan = self._json(self._invoke("init_state", self.setup))

    def ask(self):
        if not self.prepared:
            raise RuntimeError("prepare() must precede ask()")
        if self._pending is not None:
            raise PluginOutputError(
                "tell the complete generation before asking again", method=self.method
            )
        if self.finished or self.candidates >= self.max_evaluations:
            return None
        raw = self._invoke(
            "ask", self.state, self._context(), generation_stream(self.seed, self.generation)
        )
        if raw is None:
            self.finished = True
            return None
        if not isinstance(raw, Mapping) or set(raw) != {"state", "proposals"}:
            raise PluginOutputError(
                "ask must return {state, proposals} or None", method=self.method
            )
        proposals = raw["proposals"]
        if not isinstance(proposals, (list, tuple)) or len(proposals) > min(
            MAX_GENERATION, self._context().remaining
        ):
            raise PluginOutputError(
                "ask exceeds remaining budget or 4096 proposals per generation", method=self.method
            )
        asked = self._json(raw["state"])
        pending = []
        for offset, proposal in enumerate(proposals):
            if (
                not isinstance(proposal, Mapping)
                or set(proposal) - {"u", "tag"}
                or "u" not in proposal
            ):
                raise PluginOutputError(
                    "proposal must contain u and optional tag", method=self.method
                )
            u = check_point(
                proposal["u"],
                dimension=self.dimension,
                candidate_index=self.candidates + offset,
                method=self.method,
            )
            pending.append(
                {
                    "id": f"{self.generation}:{offset}",
                    "u": u.tolist(),
                    "tag": self._json(proposal.get("tag"), limit=MAX_TAG_BYTES),
                }
            )
        if not pending and self._empty_generations >= MAX_EMPTY_GENERATIONS:
            raise PluginOutputError(
                "too many consecutive empty generations (limit 32)", method=self.method
            )
        self._asked_state, self._pending = asked, pending
        return self._json(pending)

    def tell(self, results: Sequence[Mapping[str, Any]]):
        if self._pending is None:
            raise PluginOutputError("ask must precede tell", method=self.method)
        wanted = {proposal["id"] for proposal in self._pending}
        by_id = {}
        if not isinstance(results, (list, tuple)):
            raise PluginOutputError("terminal results must be a sequence", method=self.method)
        for item in results:
            if not isinstance(item, Mapping) or not isinstance(item.get("id"), str):
                raise PluginOutputError("terminal result needs a string ID", method=self.method)
            key = item.get("id")
            if key not in wanted or key in by_id:
                raise PluginOutputError("unknown or duplicate feedback ID", method=self.method)
            status, score = item.get("status"), item.get("logL")
            if not isinstance(status, str) or status not in {"ok", "failed", "selection_rejected"}:
                raise PluginOutputError("unknown terminal status", method=self.method)
            if status == "ok":
                if (
                    isinstance(score, bool)
                    or not isinstance(score, (int, float))
                    or math.isnan(score)
                    or score == math.inf
                ):
                    raise PluginOutputError(
                        "ok feedback needs a real logL (finite or -inf)", method=self.method
                    )
            elif score is not None:
                raise PluginOutputError(
                    "failed/rejected feedback must have logL=None", method=self.method
                )
            by_id[key] = {
                "status": status,
                "logL": score,
                "fields": self._json(item.get("fields", {}), limit=MAX_TAG_BYTES),
            }
        if set(by_id) != wanted:
            raise PluginOutputError("missing terminal feedback", method=self.method)
        ordered = [{**self._json(proposal), **by_id[proposal["id"]]} for proposal in self._pending]
        context = self._context()
        state = self._json(self._invoke("tell", self._json(self._asked_state), context, ordered))
        events, steps = [], dict(self._last_steps)
        if self.plugin.function("transitions"):
            raw = self._invoke("transitions", self._json(state), context)
            if not isinstance(raw, (list, tuple)) or len(raw) > MAX_GENERATION:
                raise PluginOutputError(
                    "transitions must return at most 4096 events", method=self.method
                )
            for event in raw:
                if not isinstance(event, Mapping):
                    raise PluginOutputError("transition must be a mapping", method=self.method)
                chain, step = event.get("chain"), event.get("step")
                if (
                    isinstance(chain, bool)
                    or not isinstance(chain, (int, str))
                    or len(str(chain)) > 64
                    or isinstance(step, bool)
                    or not isinstance(step, int)
                    or step <= steps.get(str(chain), 0)
                ):
                    raise PluginOutputError(
                        "transitions need a chain and increasing positive step", method=self.method
                    )
                u = check_point(
                    event.get("u"),
                    dimension=self.dimension,
                    candidate_index=self.candidates,
                    method=self.method,
                )
                score = event.get("logL")
                if (
                    isinstance(score, bool)
                    or not isinstance(score, (int, float))
                    or math.isnan(score)
                    or score == math.inf
                ):
                    raise PluginOutputError(
                        "transition logL must be finite or -inf", method=self.method
                    )
                source = event.get("source_id")
                if source is not None and source not in wanted:
                    raise PluginOutputError(
                        "transition source_id must belong to this generation", method=self.method
                    )
                events.append(
                    {
                        "chain": chain,
                        "step": step,
                        "u": u.tolist(),
                        "logL": float(score),
                        "source_id": source,
                    }
                )
                steps[str(chain)] = step
        # Atomic commit: no partial tell or event validation can alter committed state.
        self._plan, self._last_steps = state, steps
        self.candidates += len(self._pending)
        self._empty_generations = self._empty_generations + 1 if not self._pending else 0
        self.generation += 1
        self.retained += len(events)
        self._pending = self._asked_state = None
        return events

    @property
    def can_checkpoint(self):
        return super().can_checkpoint and self._pending is None

    def _checkpoint_progress(self):
        return {
            "generation": self.generation,
            "candidates": self.candidates,
            "empty_generations": self._empty_generations,
            "last_steps": dict(self._last_steps),
            "retained": self.retained,
            "finished": self.finished,
        }

    def _validate_checkpoint_progress(self, data):
        for key in ("generation", "candidates", "empty_generations", "retained"):
            if type(data[key]) is not int or data[key] < 0:
                raise ValueError(f"invalid {key}")
        if (data["candidates"] > self.max_evaluations
                or data["empty_generations"] > MAX_EMPTY_GENERATIONS):
            raise ValueError("checkpoint exceeds budget/empty generation limit")
        if not isinstance(data["last_steps"], dict) or type(data["finished"]) is not bool:
            raise ValueError("invalid transition cursors/finished flag")
        if any(type(step) is not int or step < 1 for step in data["last_steps"].values()):
            raise ValueError("invalid chain step")

    def _resume_plan(self, saved):
        return self._json(super()._resume_plan(saved))

    def _restore_checkpoint_progress(self, data):
        self._last_steps = data["last_steps"]
        self.generation, self.candidates = data["generation"], data["candidates"]
        self._empty_generations, self.retained = data["empty_generations"], data["retained"]
        self.finished = data["finished"]
        self._pending = self._asked_state = None

    def best_fit(self) -> dict[str, Any] | None:
        """Return a named best-fit point from the committed sampler state."""
        if self.plugin.function("best_fit") is None:
            return None
        if not self.prepared or self._pending is not None:
            raise PluginOutputError("best_fit requires a committed state", method=self.method)
        result = self._json(self._invoke("best_fit", self.state), limit=MAX_TAG_BYTES)
        if result is None:
            return None
        if not isinstance(result, dict) or set(result) != {"logL", "u", "physical"}:
            raise PluginOutputError(
                "best_fit must return {logL, u, physical} or None", method=self.method
            )
        if type(result["logL"]) not in (int, float):
            raise PluginOutputError("best_fit logL must be a finite number", method=self.method)
        u = check_point(result["u"], dimension=self.dimension, method=self.method)
        physical = result["physical"]
        if physical is not None and (
            not isinstance(physical, list)
            or len(physical) != self.dimension
            or any(type(value) not in (int, float) for value in physical)
        ):
            raise PluginOutputError(
                "best_fit physical must be a finite coordinate vector or None", method=self.method
            )
        names = self.setup.variable_names
        return {
            "logL": result["logL"],
            "unit_coordinates": dict(zip(names, u.tolist(), strict=True)),
            "parameters": dict(zip(names, physical, strict=True)) if physical is not None else None,
        }

    def stop_reason(self, stats):
        reason = self._call_hook(
            "stop_reason",
            None,
            self._plan,
            stats,
            normalize=lambda value: str(value) if value else None,
        )
        return reason or (
            "evaluation budget reached"
            if self.candidates >= self.max_evaluations
            else "sampler complete"
            if self.finished
            else None
        )
