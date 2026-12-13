# Changelog

Release history of the `Jarvis-HEP-Sampler` distribution (import package
`jarvis_hep_sampler`, CLI `jsampler`). User guides and API documentation are
available in
[Jarvis-Books `Docs/Jarvis-HEP-Sampler/`](https://github.com/Pengxuan-Zhu-Phys/Jarvis-Books/blob/main/Docs/Jarvis-HEP-Sampler/README.md).

## 1.2.2 — 2026-12-13
### Added

- The source distribution includes a generational DNN sampler in
  `examples/DNN.py` and an EggBox task card in `examples/DNN.eggbox.task.yaml`.
  Use Jarvis-HEP 2.1.4 or later for the scan. Install PyTorch separately, then
  `jsampler load examples/DNN.py` and set `Sampling.Method: DNN`.
  The plugin follows the 1.6.16 full-history observable regression and batch
  recommendation method. A generational plugin can request `proposal_model`
  to use the host’s variable mapping, selection, and card likelihood.
  The offline checker exercises this interface with a toy observable and
  verifies checkpoint recovery in a fresh process.

## 1.2.1

- Add optional `checkpoint(state)` and `resume(setup, saved)` hooks to both
  sampler profiles. Define both for resumable scans, or omit both for ordinary
  runs. The SDK validates and copies checkpoint dictionaries, including
  numerical NumPy arrays, and invokes the restore hook in a fresh session.
- Show `supports_checkpoint` in sampler info. The offline checker skips resume
  for plugins without hooks and checks the resumed tail when hooks are present.
- Generational plugins can provide `best_fit(state)` to report a best point
  from committed state. The session validates its score and coordinates, and
  `jsampler check` checks the optional hook.
- Accept `-V` as an alias for `--version`.
- Provide host contract 4 for the HEP checkpoint process integration.

## 1.2.0 — 2026-10-27
### Added

- SliceMCMC 1.0.1 reports initialized chains, warmup transitions, retained/target
  transitions and bounded per-chain progress through the existing settings,
  status and summary hooks. The sampling algorithm and state format are unchanged;
  existing scans continue to use their saved source copies.

- Public `generational` plugins with `GenerationalSession`, read-only generation
  contexts, `init_state`, `ask`, `tell`, and optional posterior `transitions`.
  The SDK validates strict JSON state/tags, unit-cube proposals, complete ordered
  terminal results and barrier checkpoints. Missing scores, malformed results,
  budget overruns and unbounded empty generations fail explicitly.
- `examples/SliceMCMC.py` is now a loadable random-coordinate slice sampler.
  `examples/SliceMCMC.eggbox.task.yaml` runs the real `helper.eggbox2d` Opera
  through HEP Workers with a global 20,000-trial ceiling. Posterior chain output
  is separate from trial evaluations. The direct Python demonstration and local
  `.offline.yaml` companion remain available.
- `jsampler init --profile generational` creates a working Metropolis template,
  including repeated chain states for rejected transitions. `jsampler check`
  checks generational plugins against an explicitly identified toy Gaussian,
  including determinism and checkpoint restoration in a fresh Python process;
  it does not execute user card calculators or Operas.

### Changed

- Provide `LatinHypercube` as an external sampler in
  [`examples/LatinHypercube.py`](https://github.com/Pengxuan-Zhu-Phys/Jarvis-HEP-Sampler/blob/main/examples/LatinHypercube.py),
  with a complete Eggbox task card in `examples/LatinHypercube.task.yaml`.
  These replace `MyLatinHypercube.py` and `MyLatinHypercube.task.yaml`.
- Remove `LatinHypercube` from the reserved method names. Its method name,
  plug-in version, sampling algorithm, seed streams and `centered` option
  match the former sampler bundled with Jarvis-HEP.

### Compatibility and upgrade notes

- Jarvis-HEP 2.1.1 requires this SDK's 1.2.0 release or newer.
  Install or upgrade the SDK before loading the example; earlier SDKs reject
  `LatinHypercube` as a reserved name.
- Host contract 3 adds the generational session interface; plugin API and
  random-stream protocol remain 1. Native feedback plugins require HEP 2.1.1
  or newer. Upgrade both packages before loading SliceMCMC. Use its `.task.yaml`
  with `Jarvis run`; the `.offline.yaml` is for the standalone companion only.
- Generational Bounds require `max_evaluations`, which counts every proposal,
  including selection rejects. Retained chain length is a separate algorithm
  option. Explicit `-inf` is valid zero density; calculation failures carry
  a separate terminal status and halt SliceMCMC unless `on_failure: reject`.
- For a new scan, obtain the example files, run
  `jsampler load examples/LatinHypercube.py` (or `Jarvis sampler load`), and
  set `Sampling.Method: LatinHypercube`. Update scripts referring to the old
  `MyLatinHypercube` example paths and method name.
- Existing bound scans keep their saved source and identity. Resume them
  with `Jarvis run <card> --resume`; do not rewrite their method, saved source
  or checkpoint to point at this example. Existing registrations named
  `MyLatinHypercube` remain valid.

## 1.1.1 — 2026-10-18

### Fixed

- Correct the installation version and host compatibility information on the
  PyPI project page. Documentation links work when opened from PyPI.

## 1.1.0 — 2026-10-18

Required by Jarvis-HEP 2.1.0 (host contract 2).

- `HOST_CONTRACT_VERSION = 2` marks the host-facing interface. Plug-in
  `API_VERSION` and the stream protocol stay 1.
- Reserved method names are enforced only where an external plug-in enters:
  `jsampler init`, registry `load` and `check_plugin` call the new
  `check_external_method_name`. `check_method_name` and `parse_metadata` now
  check syntax and structure only; their `reserved_names` and
  `trusted_builtin_method` keywords are removed. Loaders take an optional
  `metadata_validator` hook, run before options schemas and hooks.
- `jsampler check` exits 2 for a reserved name and 1 for algorithm output or
  repeatability failures.
- `jarvis_hep_sampler.cli.main(..., catalog=CatalogExtension(...))` lets a host
  add data to `list` and `info` (`augment_list`, `resolve_info`,
  `list_sections`); parsing, errors and text/JSON rendering stay in the SDK.
  Existing JSON fields are unchanged.
- Find the plug-in guide and SDK reference in
  [Jarvis-Books](https://github.com/Pengxuan-Zhu-Phys/Jarvis-Books/blob/main/Docs/Jarvis-HEP-Sampler/README.md).

## 1.0.3 — 2026-10-16

- Jarvis-HEP's built-in and shipped plug-in method names
  (`RESERVED_METHOD_NAMES`) are reserved, whatever the letter case.
- `jsampler check` takes a sampler file only and checks the method name before
  the options schema, `prepare` or drawing points. For a loaded method,
  `jsampler info <Method>` shows its source file.
- `jsampler list` and `info` show registered external methods.
- Human output, help and errors use rich panels and tables like `Jarvis`;
  `--json` prints one JSON object; `-v` prints a plain version line. Errors and
  exit codes are consistent with the Jarvis CLI.

## 1.0.2 — 2026-10-15

- README install pin matches the package version.

## 1.0.1 — 2026-10-15

- `jsampler` command, with `-v` for the package version.
- Self-contained: `jsampler` manages only samplers in its own registry
  (`~/.jarvis/samplers`) and reads task cards with PyYAML. The package does not
  import Jarvis-HEP.

## 1.0.0 — 2026-10-15

- First release of the independent plug-in SDK. API version, stream protocol
  and registry format are 1.
