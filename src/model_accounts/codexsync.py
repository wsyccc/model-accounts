# -*- coding: utf-8 -*-
"""accounts.codexsync -- each machine **pulls** codex credentials from the NAS into the local
`<CODEX_HOME>/auth.json` (package 34).

Design doc: `docs/design/codex-auth-store.md` §4.

- What is written is always `codexauth.client_projection` (`chatgptAuthTokens` mode, empty refresh_token) => codex on
  this machine **cannot** initiate a refresh; a running codex re-reads from disk on a 401 and naturally picks up the
  freshly pulled copy (measured E3).
- Criterion `plan_pull` (pure): compare by access_token **fingerprint**; equal -> leave it; different / missing
  locally / broken / local login -> write. Exception `remote_stale`: the NAS copy has expired while the local one
  still works -> never overwrite a live copy with a dead one (the caller raises the alert).
- The account -> CODEX_HOME mapping comes only from `codexauto.parse_accounts()` (`CODEX_AUTO_ACCOUNTS` / the default
  three accounts); do not repeat it here.
- Disk writes: temp file in the same directory + `os.replace` (`atomicio`), umask 077, mode 600, fsync; the
  directory is created (700) if missing.
"""
from __future__ import annotations

import os
import time
from typing import Iterable, List, Mapping, Optional

from model_accounts import codexauth as A
from model_accounts import token as T

ACT_SAME = "same"
ACT_WRITE = "write"
ACT_MISSING_REMOTE = "missing_remote"
ACT_REMOTE_STALE = "remote_stale"


def plan_pull(remote: Mapping[str, dict], local: Mapping[str, A.Verdict], wanted: Iterable[str], *,
              now: Optional[float] = None) -> List[dict]:
    """-> one `{account, action, remote_fp, local_fp, local_kind}` per wanted account (pure).

    `remote`: {account: {"access_fp": ..., "access_exp": epoch|None}}; `local`: {account: Verdict}.
    """
    now = time.time() if now is None else now
    out = []
    for a in wanted:
        r = remote.get(a)
        v = local.get(a)
        lfp = v.access_fp if v else ""
        lkind = v.kind if v else A.KIND_MISSING
        if not r:
            act = ACT_MISSING_REMOTE
        else:
            rexp = r.get("access_exp")
            remote_dead = rexp is None or rexp - now <= A.MIN_USABLE_LEFT_S
            if v and v.kind == A.KIND_ACCESS_ONLY and lfp == r.get("access_fp"):
                act = ACT_SAME
            elif remote_dead and v is not None and v.ok:
                act = ACT_REMOTE_STALE
            elif v and v.kind == A.KIND_EXPIRED and lfp == r.get("access_fp"):
                act = ACT_SAME          # both sides hold the same copy and both expired: writing is pointless (the caller raises the alert)
            else:
                act = ACT_WRITE
        out.append({"account": a, "action": act, "remote_fp": (r or {}).get("access_fp") or "",
                    "local_fp": lfp, "local_kind": lkind})
    return out


def write_auth_file(home: str, doc: dict) -> str:
    """Atomically write `<home>/auth.json`: umask 077, mode 600, fsync; the directory is created (700) if missing. Raises on failure (never swallowed)."""
    from model_accounts._internal import atomicio  # noqa: PLC0415
    tokens = doc.get("tokens") or {}
    if doc.get("auth_mode") != A.MODE_ACCESS_ONLY or tokens.get("refresh_token"):
        raise ValueError("refusing to write an auth.json with a refresh_token / non-managed mode to a client (%s)" % home)
    path = A.auth_path(home)
    old = os.umask(0o077)
    try:
        if not os.path.isdir(home):
            os.makedirs(home, mode=0o700, exist_ok=True)
        atomicio.write_json_atomic(path, doc, indent=2, fsync=True, mode=0o600)
    finally:
        os.umask(old)
    return path


def accounts_map(names: Optional[Iterable[str]] = None) -> List[tuple]:
    """[(account, CODEX_HOME)]; if `names` is given, only those (keeping `parse_accounts` order)."""
    from model_accounts import codexauto  # noqa: PLC0415
    accts = codexauto.parse_accounts()
    wanted = set(names) if names else None
    return [(a.name, a.home) for a in accts if wanted is None or a.name in wanted]


def pull(cli, *, accounts: List[tuple], dry_run: bool = False, now: Optional[float] = None,
         fetch=None) -> List[dict]:
    """One pull pass: each account's action + result (`written` / `error` / `local_left_s`). `fetch(cli)->rows` is injectable."""
    from model_accounts import codexstore as CS  # noqa: PLC0415
    now = time.time() if now is None else now
    rows = (fetch or CS.fetch_client)(cli)
    by = {r["account"]: r for r in rows if r.get("account")}
    homes = dict(accounts)
    remote = {a: {"access_fp": by[a].get("access_fp") or T.fingerprint(by[a].get("access_token") or ""),
                  "access_exp": CS.access_exp_epoch(by[a])} for a in homes if a in by}
    local = {a: A.check(h, now=now) for a, h in homes.items()}
    plan = plan_pull(remote, local, [a for a, _ in accounts], now=now)
    for it in plan:
        it["written"] = False
        it["home"] = homes[it["account"]]
        v = local[it["account"]]
        it["local_left_s"] = v.left_s(now)
        if it["action"] != ACT_WRITE or dry_run:
            continue
        r = by[it["account"]]
        if T.fingerprint(r.get("access_token") or "") != it["remote_fp"]:
            it["error"] = "the access_token on the NAS does not match its fingerprint column -- not writing"
            continue
        doc = A.client_projection(id_token=r.get("id_token") or "", access_token=r.get("access_token") or "",
                                  account_id=r.get("account_id") or "", last_refresh=r.get("last_refresh") or "")
        try:
            write_auth_file(it["home"], doc)
            it["written"] = True
            it["local_left_s"] = (remote[it["account"]]["access_exp"] or now) - now
            it["before_fp"], it["local_fp"] = it["local_fp"], it["remote_fp"]
        except Exception as e:  # noqa: BLE001 -- one account failing to write does not affect the others; report as is
            it["error"] = "%s: %s" % (type(e).__name__, e)
    return plan
