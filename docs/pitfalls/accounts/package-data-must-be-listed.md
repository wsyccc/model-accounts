# Non-.py files in the package (marker-list json etc.) are left out of the wheel unless listed in package-data: callers installing by tag hit FileNotFoundError on first read

Also-in: devtools

## Symptom
- 2026-11-30, pool migration step 1, building a wheel from `src/model_accounts/` (`pip wheel .`): all 40 `.py` files were
  there, but `agy_quota_markers.json` `codex_auth_markers.json` `codex_quota_markers.json` `codexauto_supervisor.mjs` were
  **all missing**. The full in-repo test suite stayed green (tests import straight from `src/`, where the files sit
  right next to the code).
- A caller installing by tag (Gideon, step 4) would crash the first time it reached `agyauto.load_markers()` / the
  `codexquota` marker list / codex_auto starting the Node supervisor.

## Root cause
setuptools' `packages.find` only collects Python packages; non-.py files must be listed in
`[tool.setuptools.package-data]` or come in via MANIFEST / a VCS plugin. These pool files are read at runtime next to
`__file__` (`agyauto._MARKERS_PATH`, `codexquota.QUOTA_MARKERS_FILE`, `codexauto` starting the supervisor).
dev-harness's pinned read-only copy copies the whole directory without going through a wheel, so only the
package-installing side hits this.
(v0.6.1 removed the Node supervisor `.mjs`; the package now ships only the three marker-list json files, and the glob
was narrowed to `*.json`.)

## Rule
- Putting any non-.py file into `src/model_accounts/` -> there must also be a glob covering it in `pyproject.toml`'s
  `[tool.setuptools.package-data]`.
- Machine gate: `tests/test_package_data.py` (offline: reads that section with `tomllib` and checks every file against
  the globs; the file list is hand-written in the test, so a new extension goes red).
- To check by eye before a release: copy `src/` `pyproject.toml` `README.md` into a temp directory, run
  `pip wheel . --no-deps`, and list it with `python -m zipfile -l` (do not build the wheel in the work tree: it leaves
  `build/` and `*.egg-info` behind).

## Locks
- Lock: tests/test_package_data.py::test_every_non_python_file_in_the_package_is_shipped

## Source
- Pool migration step 1 (wheel file list checked on friday + smoke install into a fresh venv), 2026-11-30.
