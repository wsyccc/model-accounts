# -*- coding: utf-8 -*-
"""accounts.tokensync -- each machine **pulls** setup-tokens from the NAS into local `~/.<account>/.oauth-token` (phase 1).

Spec: `docs/design/claude-auth-token.md` §4.

- Predicate `plan_pull(remote, local, wanted)` (pure function): compares by **fingerprint**; equal = leave alone; different / missing locally = write;
  account not on the NAS = `missing_remote` (keep the local one if present, do not delete -- deleting credentials is not a decision automation should make).
- **"Is the local copy a new token not yet uploaded" is decided only by the provenance sidecar, never by clocks** (package 36): every token-file write also writes
  `<config dir>/.oauth-token.origin.json` = `{fp, source: store|local, rev}` (pull writes = NAS revision rev; put / mint wrote only
  locally = local + the NAS rev seen at write time). Comparing local file mtime against the NAS `minted_at` was fooled by clock skew / `cp -p` / races between a pull and another machine's mint
  into a permanent `local_newer` (new NAS tokens could never be pulled again) -- removed.
- Disk write `write_token_file`: same-dir tmp + `os.replace` (`atomicio`), **umask 077 + mode 600 + fsync**;
  creates the config dir (700) if missing. Never prints the token, only the fingerprint.
- Which accounts: `ACCOUNT_ORDER` (default `accounts.balance.DEFAULT_ORDER`) ∩ those on the NAS.
"""
from __future__ import annotations

import json
import os
import time
from typing import Dict, Iterable, List, Mapping, Optional

from model_accounts import token as T

ACT_SAME = "same"
ACT_WRITE = "write"
ACT_MISSING_REMOTE = "missing_remote"
#: The local copy is a new token that put / mint wrote only locally and has not uploaded, and the NAS copy has not changed since -> do not overwrite; alert + suggest push
#: (dev-review round 1: after `put --no-push` / a failed write-back, the every-30-minutes pull would overwrite the new token with the old one).
ACT_LOCAL_NEWER = "local_newer"
#: The NAS copy has been judged invalid by the health check and the local copy differs -> do not overwrite a live token with a dead one.
ACT_REMOTE_DEAD = "remote_dead"
#: Provenance sidecar (relative to the token file).
ORIGIN_SUFFIX = ".origin.json"
SRC_STORE = "store"
SRC_LOCAL = "local"


def plan_pull(remote: Mapping[str, str], local: Mapping[str, str], wanted: Iterable[str], *,
              remote_rev: Optional[Mapping[str, int]] = None,
              local_origin: Optional[Mapping[str, dict]] = None,
              remote_state: Optional[Mapping[str, str]] = None) -> List[dict]:
    """-> one `{account, action, remote_fp, local_fp}` per wanted account (pure function; inputs are only fingerprints / rev / provenance / health state, never tokens).

    `remote` / `local`: {account: fingerprint}; no local file / unreadable = absent from `local` (or value "").
    When fingerprints differ and a local copy exists:
      - the NAS copy's health state is `auth_failed` -> `remote_dead`;
      - the local provenance sidecar says "this copy was written locally (source=local) and its fingerprint is the current one", and the NAS rev has not passed the rev seen at write time
        (or the NAS was unknown at write time) -> `local_newer`;
      - otherwise (no sidecar / sidecar fingerprint mismatch = replaced by hand / came from the NAS / NAS changed since) -> write (the NAS is the central source of truth).
    """
    remote_rev = remote_rev or {}
    local_origin = local_origin or {}
    remote_state = remote_state or {}
    out = []
    for a in wanted:
        rfp = remote.get(a) or ""
        lfp = local.get(a) or ""
        if not rfp:
            act = ACT_MISSING_REMOTE
        elif rfp == lfp:
            act = ACT_SAME
        elif lfp and remote_state.get(a) == "auth_failed":
            act = ACT_REMOTE_DEAD
        elif lfp and _unpushed_local(local_origin.get(a), lfp, remote_rev.get(a)):
            act = ACT_LOCAL_NEWER
        else:
            act = ACT_WRITE
        out.append({"account": a, "action": act, "remote_fp": rfp, "local_fp": lfp})
    return out


def _unpushed_local(origin, lfp: str, rrev) -> bool:
    if not isinstance(origin, dict) or origin.get("source") != SRC_LOCAL or origin.get("fp") != lfp:
        return False
    base = origin.get("rev")
    if base is None or rrev is None:
        return True
    try:
        return int(rrev) <= int(base)
    except (TypeError, ValueError):
        return True


def origin_path(token_file: str) -> str:
    return token_file + ORIGIN_SUFFIX


def read_origin(token_file: str) -> Optional[dict]:
    try:
        with open(origin_path(token_file), encoding="utf-8") as f:
            d = json.load(f)
        return d if isinstance(d, dict) else None
    except (OSError, ValueError):
        return None


def write_origin(token_file: str, *, fp: str, source: str, rev=None) -> None:
    """Write the provenance sidecar (600, atomic). Failing only makes the next pull judge "unknown provenance -> NAS wins"; does not raise."""
    try:
        from model_accounts._internal import atomicio  # noqa: PLC0415
        old = os.umask(0o077)
        try:
            atomicio.write_json_atomic(origin_path(token_file),
                                       {"fp": fp, "source": source, "rev": rev, "at": time.time()}, mode=0o600)
        finally:
            os.umask(old)
    except Exception:  # noqa: BLE001
        pass


def _epoch(ts) -> Optional[float]:
    """PG timestamptz json text -> epoch seconds; unrecognized -> None."""
    if not ts:
        return None
    try:
        from datetime import datetime  # noqa: PLC0415
        s = str(ts).replace("Z", "+00:00")
        return datetime.fromisoformat(s).timestamp()
    except (TypeError, ValueError):
        return None


def write_token_file(path: str, token: str) -> str:
    """Atomically write the token file: umask 077, mode 600, fsync; creates the parent dir (700) if missing. Raises on failure (never swallows)."""
    if not T.shape_ok(token):
        raise ValueError("bad token shape (empty / inner whitespace), refusing to write %s" % path)
    from model_accounts._internal import atomicio  # noqa: PLC0415
    parent = os.path.dirname(path)
    old = os.umask(0o077)
    try:
        if parent and not os.path.isdir(parent):
            os.makedirs(parent, mode=0o700, exist_ok=True)
        atomicio.write_text_atomic(path, token + "\n", fsync=True, mode=0o600)
    finally:
        os.umask(old)
    return path


def local_fingerprints(accounts: Iterable[str], home: Optional[str] = None) -> Dict[str, str]:
    """Fingerprints of each local account's token file (missing / unreadable / bad shape -> absent from the result)."""
    out = {}
    for a in accounts:
        v = T.check(account=a, home=home)
        if v.ok:
            out[a] = v.fp
    return out


def pull(cli, *, order: Iterable[str], home: Optional[str] = None, dry_run: bool = False,
         fetch=None) -> List[dict]:
    """One pull pass: returns each account's action + result (`written` / `error`). `fetch(cli)->rows` (with tokens) is injectable."""
    from model_accounts import tokenstore as S  # noqa: PLC0415
    fetch = fetch or (lambda c: S.fetch(c, with_token=True))
    rows = fetch(cli)
    by_acct = {r["account"]: r for r in rows if r.get("account")}
    order = list(order)
    remote_fp = {a: (by_acct[a].get("fingerprint") or T.fingerprint(by_acct[a].get("token") or ""))
                 for a in order if a in by_acct}
    local_fp = local_fingerprints(order, home)
    origins = {a: read_origin(T.token_path(T.config_dir_of(a, home))) for a in local_fp}
    plan = plan_pull(remote_fp, local_fp, order,
                     remote_rev={a: by_acct[a].get("rev") for a in remote_fp if by_acct[a].get("rev") is not None},
                     local_origin={a: o for a, o in origins.items() if o},
                     remote_state={a: by_acct[a].get("check_state") or "" for a in remote_fp})
    for item in plan:
        item["written"] = False
        if item["action"] != ACT_WRITE or dry_run:
            continue
        tok = by_acct[item["account"]].get("token") or ""
        if T.fingerprint(tok) != item["remote_fp"]:
            item["error"] = "the NAS token does not match its fingerprint column (fingerprint column %s, content %s) -- not writing" % (
                item["remote_fp"], T.fingerprint(tok))
            continue
        path = T.token_path(T.config_dir_of(item["account"], home))
        try:
            write_token_file(path, tok)
            write_origin(path, fp=item["remote_fp"], source=SRC_STORE, rev=by_acct[item["account"]].get("rev"))
            item["written"] = True
            item["path"] = path
        except Exception as e:  # noqa: BLE001 -- one account failing to write does not affect the others; report as is
            item["error"] = "%s: %s" % (type(e).__name__, e)
    return plan
