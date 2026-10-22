# Changelog

Release history of the `Jarvis-HEP-Sampler` distribution (import package
`jarvis_hep_sampler`, CLI `jsampler`). User guides and API documentation are
available in
[Jarvis-Books `Docs/Jarvis-HEP-Sampler/`](https://github.com/Pengxuan-Zhu-Phys/Jarvis-Books/blob/main/Docs/Jarvis-HEP-Sampler/README.md).

## Unreleased

### Added

- An experimental offline `examples/SliceMCMC.py` example implementing
  random-coordinate slice sampling, with a draft ask/tell driver, explicit
  terminal feedback and JSON checkpoints at generation barriers. It accepts
  a user-supplied log-density callback and returns retained chain states
  separately from trial evaluations. It is not loadable with `jsampler` and
  does not yet consume real Jarvis-HEP Worker feedback. See the
  [feedback MCMC design](https://github.com/Pengxuan-Zhu-Phys/Jarvis-Books/blob/main/Docs/Jarvis-HEP-Sampler/FEEDBACK_MCMC_DESIGN.md).

- An offline Eggbox Opera card, `examples/SliceMCMC.eggbox.offline.yaml`, and
  `examples/run_slice_mcmc.py`. The runner uses Jarvis-Operas `helper.eggbox2d`
  and local HEP mapping/likelihood evaluation with a 20,000 total-trial cap.
  `--check` validates without sampling; manual runs save retained chain draws,
  a summary and a final checkpoint separately from the evaluation budget.
  This card is not accepted by `Jarvis run` and does not enable sampler load.

### Changed

- Provide `LatinHypercube` as an external sampler in
  [`examples/LatinHypercube.py`](https://github.com/Pengxuan-Zhu-Phys/Jarvis-HEP-Sampler/blob/main/examples/LatinHypercube.py),
  with a complete Eggbox task card in `examples/LatinHypercube.task.yaml`.
  These replace `MyLatinHypercube.py` and `MyLatinHypercube.task.yaml`.
- Remove `LatinHypercube` from the reserved method names. Its method name,
  plug-in version, sampling algorithm, seed streams and `centered` option
  match the former sampler bundled with Jarvis-HEP.

### Compatibility and upgrade notes

- Jarvis-HEP 2.1.1 and later require this SDK's 1.1.2 release or newer.
  Install or upgrade the SDK before loading the example; earlier SDKs reject
  `LatinHypercube` as a reserved name.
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
