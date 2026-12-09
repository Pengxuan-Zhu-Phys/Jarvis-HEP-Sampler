"""Observable-driven active learning, following the Jarvis-HEP 1.6.16 DNN sampler.

One validity classifier and one regressor per configured observable train on the
entire evaluation history in physical coordinates. The host supplies the card's
prior transform, selection and log-likelihood. Accepted candidates from complete
batches are queued before random points fill any remaining evaluation slots.
"""

from __future__ import annotations

import base64
import math
import os

import numpy as np

PLUGIN = {
    "api_version": 1,
    "method": "DNN",
    "version": "1.0.1",
    "profile": "generational",
    "state_version": 2,
    "proposal_model": True,
    "statistical": True,
    "description": "Active learning with a validity classifier and observable regressors.",
    "feedback_return": {"mode": "all_flat", "include_logl": True},
}

OPTIONS_SCHEMA = {
    "type": "object",
    "additionalProperties": False,
    "properties": {
        "num_iters": {"type": "integer", "minimum": 1},
        "num_init": {"type": "integer", "minimum": 1},
        "num_epochs": {"type": "integer", "minimum": 1},
        "learning_rate": {"type": "number", "minimum": 0},
        "hidden_layers": {
            "type": "array",
            "minItems": 1,
            "items": {"type": "integer", "minimum": 1},
        },
        "outputs": {"type": "array", "minItems": 1, "uniqueItems": True, "items": {"type": "string", "minLength": 1}},
        "prop_new": {"type": "number", "minimum": 0, "maximum": 1},
    },
}

_SDK_BATCH_LIMIT = 4096
_CLASSIFIER_WIDTH = 100
_TORCH = None
_BOOTED = False


def _integer(name, value, minimum):
    if isinstance(value, bool) or not isinstance(value, int) or value < minimum:
        raise ValueError(f"{name} must be an integer >= {minimum}")
    return value


def _number(name, value, low, high=None):
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
        raise ValueError(f"{name} must be a finite number")
    if value < low or (high is not None and value > high):
        raise ValueError(f"{name} is outside [{low}, {high}]")
    return float(value)


def _layers(value):
    if not isinstance(value, (list, tuple)) or not value:
        raise ValueError("hidden_layers must contain at least one width")
    return [_integer("hidden_layers", item, 1) for item in value]


def _outputs(value):
    if (not isinstance(value, (list, tuple)) or not value
            or any(not isinstance(item, str) or not item.strip() for item in value)
            or len(set(value)) != len(value)):
        raise ValueError("outputs must be a nonempty list of distinct observable names")
    return [str(item) for item in value]


def _config(options):
    hidden = _layers(options.get("hidden_layers", (16,)))
    return {
        "num_iters": _integer("num_iters", options.get("num_iters", 2), 1),
        "num_init": _integer("num_init", options.get("num_init", 16), 1),
        "num_epochs": _integer("num_epochs", options.get("num_epochs", 1000), 1),
        "learning_rate": _number("learning_rate", options.get("learning_rate", 1e-3), 0),
        "hidden_layers": hidden,
        "outputs": _outputs(options.get("outputs", ("z",))),
        "prop_new": _number("prop_new", options.get("prop_new", 0.1), 0, 1),
    }


def _torch():
    """Import torch once, then force a single deterministic CPU thread."""
    global _TORCH, _BOOTED
    if _TORCH is None:
        os.environ.setdefault("OMP_NUM_THREADS", "1")
        os.environ.setdefault("MKL_NUM_THREADS", "1")
        try:
            import torch
        except Exception as exc:
            raise RuntimeError(
                "DNN example requires PyTorch. Install it with: pip install torch"
            ) from exc
        _TORCH = torch
    if not _BOOTED:
        try:
            _TORCH.set_num_interop_threads(1)
        except RuntimeError:
            pass
        _TORCH.set_num_threads(1)
        _TORCH.use_deterministic_algorithms(True)
        mkldnn = getattr(_TORCH.backends, "mkldnn", None)
        if mkldnn is not None:
            mkldnn.enabled = False
        _BOOTED = True
    return _TORCH


def _finite(value):
    return isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value)


def _scale(values):
    array = np.asarray(values, dtype=np.float64)
    if array.ndim == 1:
        array = array.reshape(-1, 1)
    mean = np.mean(array, axis=0)
    std = np.std(array, axis=0)
    std = np.where(std == 0, 1.0, std)
    return mean, std


def _blob(tensor):
    array = tensor.detach().cpu().numpy().astype("<f4", copy=False)
    return {"data": base64.b64encode(array.tobytes()).decode("ascii"), "shape": list(array.shape)}


def _tensor(blob, torch):
    values = np.frombuffer(base64.b64decode(blob["data"]), dtype="<f4")
    return torch.tensor(values.copy(), dtype=torch.float32).reshape(blob["shape"])


def _pack_state_dict(state, torch):
    packed = {}
    for key, value in state.items():
        if torch.is_tensor(value):
            packed[str(key)] = _blob(value)
        elif isinstance(value, dict):
            packed[str(key)] = _pack_state_dict(value, torch)
        elif isinstance(value, (list, tuple)):
            packed[str(key)] = [
                _blob(item) if torch.is_tensor(item) else item for item in value
            ]
        else:
            packed[str(key)] = value
    return packed


def _unpack_state_dict(packed, torch):
    unpacked = {}
    for key, value in packed.items():
        parsed = int(key) if key.isdigit() else key
        if isinstance(value, dict) and "data" in value and "shape" in value:
            unpacked[parsed] = _tensor(value, torch)
        elif isinstance(value, dict):
            unpacked[parsed] = _unpack_state_dict(value, torch)
        elif isinstance(value, list):
            unpacked[parsed] = [
                _tensor(item, torch) if isinstance(item, dict) and "data" in item else item
                for item in value
            ]
        else:
            unpacked[parsed] = value
    return unpacked


def _export_rng(torch):
    return base64.b64encode(torch.get_rng_state().numpy().tobytes()).decode("ascii")


def _restore_rng(torch, values):
    data = np.frombuffer(base64.b64decode(values), dtype=np.uint8).copy()
    torch.set_rng_state(torch.from_numpy(data))


class _Net:
    """One normalized network. Weights and Adam state are plain JSON."""

    def __init__(self, layers, learning_rate, *, classifier):
        torch = _torch()
        nn = torch.nn
        modules = []
        pairs = list(zip(layers, layers[1:]))
        for index, (left, right) in enumerate(pairs):
            modules.append(nn.Linear(left, right))
            if index == len(pairs) - 1:
                if classifier:
                    modules.append(nn.Sigmoid())
                continue
            modules.append(nn.ReLU())
            if not classifier:
                modules.append(nn.Dropout(0.1))
        self.classifier = classifier
        self.model = nn.Sequential(*modules)
        self.loss_fn = nn.BCELoss() if classifier else nn.MSELoss()
        self.optimizer = torch.optim.Adam(self.model.parameters(), lr=learning_rate)
        width = layers[0]
        self.x_mean = np.zeros((1, width))
        self.x_std = np.ones((1, width))
        self.y_mean = np.zeros((1, 1))
        self.y_std = np.ones((1, 1))

    def train(self, x, y, epochs):
        torch = _torch()
        self.model.train()
        self.x_mean, self.x_std = _scale(x)
        target = np.asarray(y, dtype=np.float64).reshape(-1, 1)
        if self.classifier:
            self.y_mean, self.y_std = np.zeros((1, 1)), np.ones((1, 1))
            scaled_y = target
        else:
            self.y_mean, self.y_std = _scale(target)
            scaled_y = (target - self.y_mean) / self.y_std
        scaled_x = (np.asarray(x, dtype=np.float64) - self.x_mean) / self.x_std
        inputs = torch.tensor(scaled_x, dtype=torch.float32)
        labels = torch.tensor(scaled_y, dtype=torch.float32)
        for _ in range(epochs):
            predicted = self.model(inputs)
            loss = self.loss_fn(predicted, labels)
            self.optimizer.zero_grad()
            loss.backward()
            self.optimizer.step()

    def predict(self, x):
        torch = _torch()
        self.model.eval()
        scaled = (np.asarray(x, dtype=np.float64) - self.x_mean) / self.x_std
        with torch.no_grad():
            predicted = self.model(torch.tensor(scaled, dtype=torch.float32)).cpu().numpy()
        if self.classifier:
            return predicted.reshape(-1)
        return (predicted * self.y_std + self.y_mean).reshape(-1)

    def export(self):
        torch = _torch()
        return {
            "x_mean": np.asarray(self.x_mean, dtype=float).reshape(-1).tolist(),
            "x_std": np.asarray(self.x_std, dtype=float).reshape(-1).tolist(),
            "y_mean": np.asarray(self.y_mean, dtype=float).reshape(-1).tolist(),
            "y_std": np.asarray(self.y_std, dtype=float).reshape(-1).tolist(),
            "model": _pack_state_dict(self.model.state_dict(), torch),
            "optimizer": _pack_state_dict(self.optimizer.state_dict(), torch),
        }

    def restore(self, payload):
        if not payload:
            return
        torch = _torch()
        self.model.load_state_dict(_unpack_state_dict(payload["model"], torch))
        self.optimizer.load_state_dict(_unpack_state_dict(payload["optimizer"], torch))
        self.x_mean = np.asarray(payload["x_mean"], dtype=float).reshape(1, -1)
        self.x_std = np.asarray(payload["x_std"], dtype=float).reshape(1, -1)
        self.y_mean = np.asarray(payload["y_mean"], dtype=float).reshape(1, -1)
        self.y_std = np.asarray(payload["y_std"], dtype=float).reshape(1, -1)


def _classifier_layers(dimension):
    width = _CLASSIFIER_WIDTH
    return [dimension, width, width, width, width, 1]


def _regressor_layers(dimension, hidden):
    return [dimension, *hidden, 1]


def _networks(config, dimension):
    """Initialization order in 1.6.16: regressors in card order, then classifier."""
    rate = config["learning_rate"]
    layers = _regressor_layers(dimension, config["hidden_layers"])
    regressors = [_Net(layers, rate, classifier=False) for _ in config["outputs"]]
    classifier = _Net(_classifier_layers(dimension), rate, classifier=True)
    return regressors, classifier


def _save_numpy(rng):
    _, keys, pos, has_gaussian, cached = rng.get_state()
    return [base64.b64encode(keys.astype("<u4").tobytes()).decode("ascii"),
            int(pos), int(has_gaussian), float(cached)]


def _numpy_rng(saved):
    keys, pos, has_gaussian, cached = saved
    rng = np.random.RandomState(0)
    rng.set_state(("MT19937", np.frombuffer(base64.b64decode(keys), dtype="<u4"),
                   pos, has_gaussian, cached))
    return rng


def _matrix(rows):
    return np.array([
        [*row["physical"], row["valid"], *row["outputs"]] for row in rows
    ], dtype="<f8")


def _archive_rows(state):
    """Losslessly retain prior batches inside JSON without packing every row as a dict."""
    if state["rows"]:
        data = _matrix(state["rows"])
        state["history"].append(base64.b64encode(data.tobytes()).decode("ascii"))
        state["rows"] = []


def _training_matrix(state):
    width = state["dimension"] + 1 + len(state["config"]["outputs"])
    history = [np.frombuffer(base64.b64decode(block), dtype="<f8").reshape(-1, width)
               for block in state["history"]]
    if state["rows"]:
        history.append(_matrix(state["rows"]))
    return np.concatenate(history)


def _train(state):
    config = state["config"]
    dimension = state["dimension"]
    data = _training_matrix(state)
    x = np.asfortranarray(data[:, :dimension])
    epochs = config["num_epochs"]
    torch = _torch()
    # Net constructors consume random weights. Restore the saved dropout stream
    # after reconstructing the modules and before the first optimizer update.
    with torch.random.fork_rng(devices=[]):
        regressors, classifier = _networks(config, dimension)
        classifier.restore(state["classifier"])
        for net, saved in zip(regressors, state["output_models"]):
            net.restore(saved)
        _restore_rng(torch, state["torch_rng"])
        classifier.train(x, data[:, dimension], epochs)
        for index, (name, net) in enumerate(zip(config["outputs"], regressors)):
            y = data[:, dimension + 1 + index]
            observed = np.isfinite(y)
            if not observed.any():
                raise ValueError(f"DNN has no finite feedback for observable {name!r}")
            if observed.all():
                net.train(x, y, epochs)
            else:
                net.train(np.asfortranarray(x[observed]), y[observed], epochs)
        state["classifier"] = classifier.export()
        state["output_models"] = [net.export() for net in regressors]
        state["torch_rng"] = _export_rng(torch)
    return regressors, classifier


def _physical_vector(model, unit, names):
    physical = model.to_physical(unit)
    try:
        vector = [float(physical[name]) for name in names]
    except (KeyError, TypeError, ValueError) as exc:
        raise ValueError("DNN requires a real physical coordinate for every sampled variable") from exc
    if not all(math.isfinite(value) for value in vector):
        raise ValueError("DNN requires finite physical coordinates")
    return physical, vector


def _draw(rng, context):
    # A point rejected by the card selection uses RNG but no worker evaluation.
    while True:
        unit = rng.rand(context.dimension).tolist()
        physical, vector = _physical_vector(context.model, unit, context.variable_names)
        if context.model.selected(physical):
            return unit, physical, vector


def _recommend(rng, context, config, regressors, classifier):
    quota = config["num_init"]
    target = int((1.0 - config["prop_new"]) * quota)
    queue = []
    while len(queue) < target:
        pool = [_draw(rng, context) for _ in range(quota)]
        x = np.asfortranarray([row[2] for row in pool])
        indices = np.flatnonzero(classifier.predict(x) > 0.5)
        if not indices.size:
            raise ValueError("DNN validity classifier rejected an entire candidate batch")
        chosen = np.asfortranarray(x[indices])
        predictions = [net.predict(chosen) for net in regressors]
        scores = []
        for i, index in enumerate(indices):
            observables = {name: float(values[i]) for name, values in zip(config["outputs"], predictions)}
            scores.append(float(context.model.score(pool[index][1], observables)))
        scores = np.asarray(scores, dtype=np.float64)
        if np.any(np.isnan(scores) | np.isposinf(scores)) or not np.isfinite(scores).any():
            raise ValueError("DNN predicted card likelihood needs a finite batch maximum and no NaN or +inf")
        with np.errstate(divide="ignore"):
            accepted = np.log(rng.rand(len(indices))) < scores - scores.max()
        # Preserve the whole final accepted batch. Up to quota of its queued
        # points are evaluated; a fresh uniform draw fills each unfilled slot.
        queue.extend(pool[index][0] for index in indices[accepted])
    return queue[:quota]


def init_state(setup):
    if getattr(setup, "model", None) is None:
        raise ValueError("DNN requires the scan's physical transform, selection and likelihood model")
    config = _config(setup.options)
    # The scalar RandomState API accepts uint32. Wider SDK seeds retain all
    # their bits through SeedSequence; legacy-compatible scalar seeds are exact.
    seed = int(setup.seed)
    numpy_seed = seed if seed < 2**32 else np.random.SeedSequence(seed).generate_state(4)
    torch_seed = seed if seed < 2**64 else int(np.random.SeedSequence(seed).generate_state(1, dtype=np.uint64)[0])
    torch = _torch()
    with torch.random.fork_rng(devices=[]):
        torch.manual_seed(torch_seed)
        regressors, classifier = _networks(config, setup.dimension)
        torch_rng = _export_rng(torch)
    return {
        "config": config,
        "dimension": setup.dimension,
        "iteration": 0,
        "collected": 0,
        "need_train": False,
        "queue": [],
        "rows": [],
        "history": [],
        "total_rows": 0,
        "classifier": classifier.export(),
        "output_models": [net.export() for net in regressors],
        "torch_rng": torch_rng,
        "numpy_rng": _save_numpy(np.random.RandomState(numpy_seed)),
        "best_logL": None,
        "best_u": None,
        "emitted": [],
        "step": 0,
    }


def ask(state, context, rng):
    # The SDK passes an isolated state. V1.6.16 uses one continuous MT19937
    # stream for proposals, selection redraws, acceptance and uniform fills.
    rng = _numpy_rng(state["numpy_rng"])
    config = state["config"]
    if state["need_train"]:
        regressors, classifier = _train(state)
        state["iteration"] += 1
        state["collected"] = 0
        state["queue"] = _recommend(rng, context, config, regressors, classifier)
        state["need_train"] = False
    count = min(config["num_init"] - state["collected"], context.remaining, _SDK_BATCH_LIMIT)
    if count <= 0:
        return None
    queue = state["queue"]
    batch = queue[:count]
    state["queue"] = queue[len(batch):]
    proposals = [{"u": unit, "tag": {"role": "recommended", "iteration": state["iteration"]}}
                 for unit in batch]
    for _ in range(count - len(batch)):
        unit, _, _ = _draw(rng, context)
        proposals.append({"u": unit, "tag": {"role": "uniform", "iteration": state["iteration"]}})
    state["numpy_rng"] = _save_numpy(rng)
    state["emitted"] = []
    return {"state": state, "proposals": proposals}


def tell(state, context, results):
    state["emitted"] = []
    _archive_rows(state)
    names = state["config"]["outputs"]
    for result in results:
        status = result["status"]
        if status == "selection_rejected":
            raise ValueError("DNN proposal passed its preselection but the host rejected its selection")
        score = result["logL"] if status == "ok" and _finite(result["logL"]) else None
        fields = result.get("fields") or {}
        observed = []
        for name in names:
            raw = fields.get(name)
            if score is not None and not _finite(raw):
                raise ValueError(f"DNN missing finite observable {name!r} in successful worker feedback")
            observed.append(float(raw) if _finite(raw) else None)
        unit = list(result["u"])
        _, physical = _physical_vector(context.model, unit, context.variable_names)
        state["rows"].append({"physical": physical, "valid": score is not None, "outputs": observed})
        state["collected"] += 1
        state["total_rows"] += 1
        if score is not None:
            if state["best_logL"] is None or score > state["best_logL"]:
                state["best_logL"] = float(score)
                state["best_u"] = unit
            state["step"] += 1
            state["emitted"].append({
                "chain": 0, "step": state["step"], "u": unit,
                "logL": float(score), "source_id": result["id"],
            })
    if state["collected"] == state["config"]["num_init"] and state["iteration"] < state["config"]["num_iters"]:
        state["need_train"] = True
    return state


def transitions(state, context):
    return state["emitted"]


def checkpoint(state):
    return dict(state)


def resume(setup, saved):
    return saved


def best_fit(state):
    if state["best_u"] is None:
        return None
    return {"logL": state["best_logL"], "u": state["best_u"], "physical": None}


def settings_rows(setup, state):
    config = state["config"]
    return [
        ("num_iters", config["num_iters"]),
        ("num_init", config["num_init"]),
        ("num_epochs", config["num_epochs"]),
        ("learning_rate", config["learning_rate"]),
        ("hidden_layers", ",".join(str(item) for item in config["hidden_layers"])),
        ("outputs", ",".join(config["outputs"])),
        ("prop_new", config["prop_new"]),
    ]


def stop_reason(state, stats):
    config = state["config"]
    if state["iteration"] >= config["num_iters"] and state["collected"] >= config["num_init"]:
        return "iterations complete"
    return None


def status(state, stats):
    return {
        "iteration": state["iteration"],
        "collected": state["collected"],
        "rows": state["total_rows"],
        "best_logL": state["best_logL"] if state["best_logL"] is not None else "n/a",
    }


def summary_rows(state, stats):
    info = status(state, stats)
    return [
        ("iteration", f"{info['iteration']} / {state['config']['num_iters']}"),
        ("training rows", info["rows"]),
        ("best logL", info["best_logL"]),
    ]
