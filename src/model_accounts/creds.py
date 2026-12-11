# -*- coding: utf-8 -*-
"""model_accounts.creds -- the account pool's **credential layer**: read-only from the single source of truth on the NAS, cached as a local 0600 copy (replaces Gideon's `agents/creds.py`).

Spec: `docs/design/claude-token.md` §6 (the `agents/creds.py` row of dev-harness design `docs/design/model-accounts.md` §6.1).

- Source of truth: NAS PG `harness_secret.claude_tokens` (`tokenstore.fetch(with_token=True)`) and the **client columns** of `harness_secret.codex_auth`
  (`codexstore.fetch_client`: never fetches refresh_token -- without it we cannot possibly burn the refresh machine's copy).
  Login / mint / refresh are not this layer's job; it never writes the source of truth and never creates a parallel one. DB access goes through `tokenstore.cli_for` (host slots `pgcli` / `sqltext`,
  `harness_token` identity; tokens travel via stdin / stdout, never via argv / logs).
- Every row first passes a shape and fingerprint check (`fingerprint` column != fingerprint computed from the token = the row is corrupt; drop it, never run with a bad token).
- Local copy: `state/model-accounts-creds.json` under the host root (env `PATH_ENV`; 0600, atomic write). Refetched after `CACHE_TTL_S`;
  NAS unreachable -> use the existing copy and record the reason in `Creds.note` (redacted; callers print it as "why this can't be used"); no copy -> empty (no guessing).
- Versus dev-harness's existing "each machine runs `bin/account-token pull` into `~/.<account>/.oauth-token`" (`tokensync`): two ways to read, one source of truth:
  the picker `claudepool.pick(token_source="files")` uses that one, `token_source="store"` uses this layer.
"""
from __future__ import annotations

import json
import os
import time
from typing import Callable, Dict, Mapping, Optional

CACHE_TTL_S = 3600
PATH_ENV = "MODEL_ACCOUNTS_CREDS_CACHE"
FILE_NAME = "model-accounts-creds.json"
#: Which client columns to keep on the codex side (never refresh_token; locked by `tests/test_creds.py`).
CODEX_KEEP = ("id_token", "access_token", "account_id", "last_refresh", "access_exp", "refresh_state", "rev", "email")


class CredsError(RuntimeError):
    """Source of truth unreadable / returned an unexpected structure (message is redacted)."""


def path_of(env: Optional[Mapping[str, str]] = None) -> str:
    env = os.environ if env is None else env
    forced = str(env.get(PATH_ENV) or "").strip()
    if forced:
        return os.path.abspath(os.path.expanduser(forced))
    from model_accounts import paths as _paths  # noqa: PLC0415
    return os.path.join(_paths.host_root(env), "state", FILE_NAME)


def parse_rows(claude_rows, codex_rows) -> dict:
    """Rows of the two tables -> `{"claude": {account: {token, fp, check_state, rev}}, "codex": {account: {client columns..., fp}}}`. Pure function.
    Claude: accepted only if the token shape is valid and the computed fingerprint == the table's `fingerprint`; codex: accepted only with access_token, account_id, access_exp
    (if the row carries `access_fp` (codexstore's column) / `fingerprint`, it must match too)."""
    from model_accounts import codexstore as CS  # noqa: PLC0415 -- single parser for PG timestamptz text -> epoch
    from model_accounts import token as T  # noqa: PLC0415
    out: Dict[str, dict] = {"claude": {}, "codex": {}}
    for r in claude_rows or ():
        if not isinstance(r, Mapping):
            continue
        tok = str(r.get("token") or "").strip()
        if T.shape_ok(tok) and T.fingerprint(tok) == r.get("fingerprint"):
            out["claude"][str(r.get("account"))] = {"token": tok, "fp": T.fingerprint(tok),
                                                    "check_state": str(r.get("check_state") or ""), "rev": r.get("rev")}
    for r in codex_rows or ():
        if not isinstance(r, Mapping):
            continue
        acc = str(r.get("access_token") or "").strip()
        exp = r.get("access_exp")
        if not isinstance(exp, (int, float)) or isinstance(exp, bool):
            exp = CS.access_exp_epoch(dict(r))
        fp_col = r.get("access_fp") or r.get("fingerprint")      # codexstore's column is named access_fp (review)
        if fp_col and fp_col != T.fingerprint(acc):
            continue                   # table carries a fingerprint that doesn't match = corrupt row (same rule as the Claude table)
        if T.shape_ok(acc) and r.get("account_id") and isinstance(exp, (int, float)) and not isinstance(exp, bool):
            row = {k: r.get(k) for k in CODEX_KEEP if k in r}
            row.update(access_token=acc, access_exp=float(exp), fp=T.fingerprint(acc))
            out["codex"][str(r.get("account"))] = row
    return out


def scrub(text: str) -> str:
    from model_accounts import codexstore as CS  # noqa: PLC0415 -- one redactor for the JWT / rt. / sk-ant- shapes
    return CS.scrub(str(text or ""))


class Creds:
    """Local copy + refetch from the source of truth on demand (same usage as Gideon's `Creds`: `get(force=False)` -> both providers' credentials; `note` = reason the last refetch failed).

    `cli_factory()` -> DB client (default `tokenstore.cli_for()`, host slot `pgcli`); tests inject a fake. The copy is written via atomic rename;
    two processes refetching concurrently at worst fetch twice. The return value contains tokens: do not print or log it."""

    def __init__(self, *, path: Optional[str] = None, ttl: float = CACHE_TTL_S,
                 cli_factory: Optional[Callable[[], object]] = None, now: Callable[[], float] = time.time):
        self._path = path
        self.ttl = ttl
        self.cli_factory = cli_factory
        self.now = now
        self.note = ""

    @property
    def path(self) -> str:
        return self._path or path_of()

    def load(self) -> Optional[dict]:
        try:
            with open(self.path, encoding="utf-8") as fh:
                d = json.load(fh)
        except (OSError, ValueError):
            return None
        return d if isinstance(d, dict) and isinstance(d.get("fetched_at"), (int, float)) else None

    def fetch(self) -> dict:
        """Refetch once from the source of truth -> write the copy -> return. Unreadable -> `CredsError` (redacted)."""
        from model_accounts import codexstore as CS  # noqa: PLC0415
        from model_accounts import tokenstore as S  # noqa: PLC0415
        from model_accounts._internal import atomicio  # noqa: PLC0415
        try:
            cli = self.cli_factory() if self.cli_factory else S.cli_for()
            claude_rows = S.fetch(cli, with_token=True)
            codex_rows = CS.fetch_client(cli)
        except Exception as e:  # noqa: BLE001 -- host did not inject pgcli / unreachable / SQL error: all become CredsError (after redaction)
            raise CredsError(scrub("%s: %s" % (type(e).__name__, e))[:300]) from None
        data = parse_rows(claude_rows, codex_rows)
        data["fetched_at"] = self.now()
        try:
            atomicio.write_text_atomic(self.path, json.dumps(data, ensure_ascii=False), mode=0o600)
        except OSError as e:
            self.note = "could not write local copy (%s); using the in-memory data this time" % type(e).__name__
        return data

    def get(self, force: bool = False) -> dict:
        """Current credentials. Copy expired / `force` -> refetch first; on failure use the existing copy (possibly empty) and record why in `note`. Never raises."""
        cache = self.load()
        if not force and cache and 0 <= self.now() - float(cache["fetched_at"]) < self.ttl:
            self.note = ""
            return cache
        try:
            data = self.fetch()
            if not self.note.startswith("could not write local copy"):
                self.note = ""
            return data
        except CredsError as e:
            self.note = ("NAS store unreachable (%s), using local copy" % e) if cache else ("NAS store unreachable (%s), and no local copy either" % e)
            return cache or {"claude": {}, "codex": {}, "fetched_at": 0}

    def claude_tokens(self, force: bool = False) -> Dict[str, str]:
        """`{account name: setup-token}` (the mapping shape `claudepool.pick(token_source=...)` takes directly). Do not print."""
        return {n: str((r or {}).get("token") or "") for n, r in (self.get(force=force).get("claude") or {}).items()}
