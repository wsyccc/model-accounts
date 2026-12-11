# -*- coding: utf-8 -*-
"""model_accounts.host -- the host injection point (dev-harness / Gideon each inject their own implementations; the pool itself never imports any host business module).

Spec: `docs/design/accounts.md` §3 (slot list and "which slots were added / removed in the move"; in the dev-harness era this was `agentkit.host`).

## Usage
At startup the host (dev-harness = `lib/accounts/__init__.py`) calls `provide(name, loader)` once per slot; `loader` is a zero-arg function
called only on `get(name)` => injection itself is free and does not import the host's heavy modules early (same timing as the lazy in-function imports before extraction).

## Slots (`SLOTS`, the single list; locked here by `tests/test_host_slots.py`; "every slot is injected" is checked by the host's own boundary lock)
`get` without injection -> raises `HostMissing` (a subclass of `ImportError`): the existing "import failed" fallback at each call site still catches it,
**behavior = what happened before the change when that module could not be imported**. So the host must inject every slot -- dev-harness's boundary lock enforces it;
do not rely on the fallback "since it still runs": it silently changes the decision logic (e.g. without `transient_model_error`, a 529 is no longer recognized as transient overload).
"""
from __future__ import annotations

from typing import Any, Callable, Dict

#: Slot name -> what it is (the contract for host implementers). Adding a slot = edit here + inject in the host; the boundary lock forces the host to inject them all.
SLOTS: Dict[str, str] = {
    "pgcli": "NAS PG command-line client module (dev-harness: datastore.pgcli): PgCli / DatastoreError / Conflict / Unreachable / "
             "UnknownOutcome",
    "sqltext": "SQL literal escaping module (dev-harness: datastore.sqltext): lit(v)",
    "notifier": "outlet object for notifying the owner: should_dm(kind) / stamp(md) / machine_name() / fleet_repo(name) / RUN_MARK / "
                "run_line(cmd, on=) / bark(title, text, group=) / lark(text, timeout=) / digest(text, event=, source=, path=)",
    "transient_model_error": "callable(text) -> bool: predicate for upstream transient overload (529/503/Overloaded) (dev-harness: prqa.failclass)",
    "project_dir_name": "callable(abs_path) -> str: cwd -> claude projects subdirectory name (dev-harness: cclaunch.build)",
    "ledger_path": "callable(default_path) -> str: rewrites the ledger location under the probe sandbox (dev-harness: probesandbox.ledger_path)",
    "model_route": "module: PolicyViolation exception class + require(task_type, executor) (dev-harness: modelroute.route). "
                   "Since v0.6.1 nothing in the pool uses it (spawning codex processes moved back to dev-harness `codexrun`); the slot name is kept "
                   "so the host can keep injecting it without an unknown-slot error",
    "tiertable": "module: the host's model tier logic (dev-harness: its tiertable module, formerly agentkit.tiertable -- model tiers do not belong to the pool, "
                 "design model-accounts.md §5.1 keeps them in the host). The pool only uses these names: resolve(engine, spec) (tier spec -> concrete model, "
                 "taken from the host's own tier-table source of truth) / parse_spec / model_family / BUILTIN_DEFAULT_TIER / CLAUDE_FAMILIES / "
                 "CELLS / ENGINE_CLAUDE / ENGINE_CODEX. The pool fetches it via `Lazy(\"tiertable\")` only **when used** (never at import time)",
    "host_root": "callable() -> str: host root directory (where `.env`, `state/`, `bin/account-token` live; dev-harness = its repo root). "
                 "env `AGENTKIT_HOST_ROOT` takes precedence over this slot (`paths.host_root`); neither -> raise, never guess",
    "project_name": "callable() -> str: host project name (written into every NAS ledger row as \"who saw it\"; dev-harness: \"dev-harness\", Gideon: "
                    "\"gideon\"). Not injected -> the ledger gets a conspicuous placeholder (`model_accounts.ledger.project`), never a guessed project",
    "machine_name": "callable() -> str: this machine's name in the fleet (used for \"which machine detected it\" in alert bodies; dev-harness: machineid.role_name() "
                    "or machineid.hostname()). Raises / empty -> the call site writes \"unknown machine\"",
    "reauth_link": "callable(tool, account, reason, detected_on) -> str | None: when an alert asks the owner to re-login an account, the host also starts a "
                   "\"one-tap re-authorization on the phone\" session and returns the snippet merged into the alert body (URL / code); cannot start / not the host's re-auth machine -> None. "
                   "Never raises (dev-harness: reauth.hook.link_for_alert)",
    "secret_fetch": "callable(name) -> str: fetches a **plaintext** secret by name from the host's secret store (in memory only, never write to disk / print); no such row -> \"\"; "
                    "unreachable / SQL error -> raise (dev-harness: servicekeys.fetch_secret = NAS harness_secret.service_keys, "
                    "the third-tier API leg fetches `anthropic-api:claude`, decided 2026-10-22)",
    "secret_put": "callable(name, secret) -> dict: writes a key into that row of the host's secret store (overwrite), returns metadata **without plaintext** "
                  "(at least rev); cannot write -> raise (the exception message must never contain plaintext). Only for the owner's key-entry command (`model-accounts api put-key`, "
                  "read from stdin, no echo). dev-harness: servicekeys.store_put(store_cli(), secret, machine_name=..., name=name)",
    "quota_observed":"callable(account, unified, http_status, ts) -> object: after a **real account probe** (`balance._probe_quota` actually sent a request and "
                      "read the quota headers) hands the headers to the host to record an observation (dev-harness: accounts.harnesshost.quota_observed = the account-quota "
                      "snapshot time series `account-quota` ledger + quota_window rows of the shadow ledger `decider-shadow`"
                      ", both written only to the local outbox and backfilled by a scheduled job; never hits the DB on the probe hot path; "
                      "written to the sandbox dir when the probe sandbox is on). The headers contain no token; callers swallow all exceptions",
    "api_ledger": "callable(doc, uid) -> object: appends one API-leg call row to the host's append-only ledger (dev-harness: accounts.harnesshost.api_ledger_append"
                  " = the `claude-api` ledger of datastore.nasledger; written to the sandbox dir when the probe sandbox is on). Rows must never contain the key",
    "unreachable_is_failure": "callable() -> bool: whether failing to reach the host's store (NAS / DB) on this tick counts as a **failure** on this machine (decides the "
                              "exit code of pull-type scheduled jobs; dev-harness: nassync.streak.unreachable_counts_as_failure(roaming=nassync.config.roaming_here())"
                              " -- a MacBook taken out of the house does not count, always-on machines do). Never raises",
    "transcript_flow": "callable(jsonl_text) -> list[dict]: raw claude transcript -> message flow (each item role / kind / text; tool items also carry "
                       "name / summary / input / result / is_error; **already redacted**; thinking blocks / attachments / sub-agents excluded). Used to render excerpts "
                       "when switching engines with context (`model_accounts.enginecarry`) (dev-harness: cardlinks.flowparse.parse)",
    "text_redact": "callable(text) -> str: redaction before sending out (dev-harness: cardlinks.flowparse.redact; rules fail to load -> the whole text becomes a placeholder, "
                   "never falls back to the original). Used for agy transcripts / claude compaction summaries when switching engines with context",
    "fleet_run": "callable(machine, argv, *, timeout) -> dict: runs an in-repo command at the host repo root of the fleet machine named `machine` "
                 "(`argv[0]` is relative to the repo root, e.g. `bin/account-token`) -> `{rc, stdout, stderr, error, routed}`, "
                 "rc None = did not run (error says why). Never raises (dev-harness: brainpods.remote.run_host_cli; "
                 "codex rejected mid-run -> ask the refresh machine to force-refresh immediately)",
}


class HostMissing(ImportError):
    """The host did not inject this slot. Inherits ImportError: the existing "import failed" fallbacks at call sites still catch it."""


_loaders: Dict[str, Callable[[], Any]] = {}


def provide(name: str, loader: Callable[[], Any]) -> None:
    if name not in SLOTS:
        raise KeyError(f"model_accounts.host: unknown slot {name!r} (see SLOTS for the list)")
    _loaders[name] = loader


def get(name: str) -> Any:
    """Calls the loader every time (no caching): same semantics as "import inside the function on every call" before extraction => monkeypatching / reloading
    host module attributes still takes effect. Loaders should be cheap (import_module hits sys.modules)."""
    loader = _loaders.get(name)
    if loader is None:
        raise HostMissing(f"model_accounts.host: host did not inject {name!r} ({SLOTS.get(name, 'unknown slot')})")
    return loader()


def provided() -> frozenset:
    return frozenset(_loaders)


class Lazy:
    """Module-level proxy: after `P = host.Lazy("pgcli")`, `P.PgCli` fetches the host-injected module only **when used** (import time never touches the host).
    Note: tests must not `monkeypatch.setattr(P, "x", ...)` on it: on restore the old value becomes the proxy's **own** attribute and that name stops asking the host;
    to swap the implementation, swap the injection (`host.provide`)."""

    def __init__(self, slot: str):
        self._slot = slot

    def __getattr__(self, attr: str) -> Any:
        if attr.startswith("__"):
            raise AttributeError(attr)
        return getattr(get(self._slot), attr)

    def __repr__(self) -> str:
        return f"<model_accounts.host.Lazy {self._slot}>"
