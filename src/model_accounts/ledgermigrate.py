# -*- coding: utf-8 -*-
"""model_accounts.ledgermigrate -- `model-accounts ledger migrate-local`: collect the **not yet expired** entries from local state files into the ledger.

Spec: `docs/design/ledger.md` §2 (rollout order) / §7 (commands) (dev-harness design `docs/design/model-accounts.md` §3.4: no big historical migration, run once at cut-over).
Run `--execute` only after the owner has run `deploy/ledger/admin.sql` and `ledger db init --execute` (while the ledger does not exist, flush sends nothing,
and the records stay in the local outbox; nothing is lost).

- **Idempotent**: everything collected is limit / clear / quota (the NAS side merges by observation time, so replays change nothing); safe to re-run; expired entries are dropped.
- **Reads local files only**: reads each state file (with the same readers: `apileg.read` / `agyleg.read` / `codexauto.load_health` / `codexquota._load` /
  `balance.load_cache`) and never modifies them (the old files keep being read; they are deleted after the read flip).
- Does NOT collect `account_reset_at` from pod `state.json` (`failover.RESET_KEY`): that ledger mixes banner facts (`note_reset`) with times judged by the probe against caller thresholds
  (`note_probed`) and cannot be told apart; collecting it would promote threshold judgments into fleet-wide limits (found in review); it expires within hours, and the banner half
  is also present in the API leg's marks (`src=banner`).

One `collect_*` per source (pure reads + the same translation as `ledgermirror`); `collect` aggregates and filters by "not yet expired" (`keep`).
"""
from __future__ import annotations

import time
from typing import Dict, List, Optional

from model_accounts import ledger as L
from model_accounts import ledgermirror as M

CALLER = "ledgermigrate"


def keep(rec: dict, now: float) -> bool:
    """Keep this one or not (pure rule): a limit whose until has passed, a reading past its reset time, an old unreadable reading -> drop; clear is kept (it only clears older ones)."""
    k = rec.get("kind")
    if k == "limit":
        return rec.get("until") is None or float(rec["until"]) > now
    if k == "quota":
        if rec.get("used_pct") is None:
            return False
        return rec.get("resets_at") is None or float(rec["resets_at"]) > now
    return k == "clear"


def collect_apileg(now: float) -> List[dict]:
    """API-leg state. Only the two fact kinds of exhaustion marks are collected (`apileg.MARK_SRC_FACTS`; marks without `src` from before v0.3.0 are inferred from `why`, `legacy_mark_src`);
    marks with an unrecognized source are not collected but must be reported (never dropped silently, iron rule 7)."""
    from model_accounts import apileg as AL  # noqa: PLC0415
    st = AL.read()
    marks = st.get("marks") if isinstance(st.get("marks"), dict) else {}
    unknown = sorted(a for a, m in marks.items() if isinstance(m, dict) and not AL.legacy_mark_src(m))
    recs = M.apileg_diff({}, st, now=now, caller=CALLER + ".apileg")
    if unknown:
        raise Skipped(recs, "exhaustion marks of these accounts have an unrecognized source (no src, and why is not a known legacy text), not collected: %s" % ", ".join(unknown))
    return recs


class Skipped(Exception):
    """A source was read, but part of it was not collected (must be reported): carries the part that was kept."""

    def __init__(self, recs: List[dict], why: str):
        super().__init__(why)
        self.recs = recs


def collect_agy(now: float) -> List[dict]:
    from model_accounts import agyleg as AG  # noqa: PLC0415
    st = AG.read()
    recs = M.agy_diff({}, st, now=now, machine=L.machine(), caller=CALLER + ".agy")
    c = st.get("catalog") if isinstance(st.get("catalog"), dict) else {}
    fresh = now - float(c.get("at") or 0) < AG.NOT_READY_TTL_S
    # the "not logged in" cell is collected only while the local directory cache is fresh (past the TTL the machine re-reads it when needed; the ledger does not decide for it)
    return [r for r in recs if not (r["kind"] == "limit" and r["state"] == L.ST_NOT_LOGGED_IN and not fresh)]


def collect_codex_health(now: float) -> List[dict]:
    from model_accounts import codexauto as CA  # noqa: PLC0415
    out: List[dict] = []
    for acct, row in sorted((CA.load_health().get("accounts") or {}).items()):
        if not isinstance(row, dict):
            continue
        at = float(row.get("updated_at") or now)
        out += M.codex_health(acct, row.get("limited_until") or 0, str(row.get("last_reason") or ""), now=at,
                              caller=CALLER + ".codex_health")
    return out


def collect_codex_quota(now: float) -> List[dict]:
    from model_accounts import codexquota as CQ  # noqa: PLC0415
    cache = CQ._load(CQ._snapshot_path(None))
    out: List[dict] = []
    for acct, row in sorted(cache.items()):
        if not isinstance(row, dict) or not row.get("read_at"):
            continue
        out += M.codex_quota(acct, row.get("parsed"), ok=not row.get("error"), error=str(row.get("error") or ""),
                             read_at=float(row["read_at"]), caller=CALLER + ".codex_quota")
    return out


def collect_claude_cache(now: float) -> List[dict]:
    from model_accounts import balance as B  # noqa: PLC0415
    out: List[dict] = []
    for acct, e in sorted(B.load_cache(B.cache_file()).items()):
        if not isinstance(e, dict) or not isinstance(e.get("unified"), dict) or not e.get("ts"):
            continue
        hs = e.get("http_status") if isinstance(e.get("http_status"), int) else 200
        out += M.claude_probe(acct, {"http_status": hs, "headers": e["unified"]}, token_fp="",
                              now=float(e["ts"]), caller=CALLER + ".claude_cache")
    return out


SOURCES = (("apileg", collect_apileg), ("agy", collect_agy), ("codex_health", collect_codex_health),
           ("codex_quota", collect_codex_quota), ("claude_cache", collect_claude_cache))


def collect(*, now: Optional[float] = None) -> Dict[str, object]:
    """-> {"records": [...], "by_source": {source: {"found", "kept", "error"}}}. A source that blows up / is partly not collected -> error recorded, the others are still collected."""
    now = time.time() if now is None else now
    recs: List[dict] = []
    by: Dict[str, dict] = {}
    for name, fn in SOURCES:
        why = ""
        try:
            got = fn(now)
        except Skipped as e:
            got, why = e.recs, L.scrub(str(e))[:300]
        except Exception as e:  # noqa: BLE001 -- one broken source does not block the others; reported honestly
            by[name] = {"found": 0, "kept": 0, "error": L.scrub("%s: %s" % (type(e).__name__, e))[:300]}
            continue
        kept = [r for r in got if keep(r, now)]
        by[name] = {"found": len(got), "kept": len(kept), "error": why}
        recs += kept
    return {"records": recs, "by_source": by, "now": now}


def summary_lines(res: Dict[str, object]) -> List[str]:
    out = []
    for name, b in (res.get("by_source") or {}).items():  # type: ignore[union-attr]
        out.append("  %-13s found %d, kept %d%s" % (name, b["found"], b["kept"], "; ⚠ %s" % b["error"] if b["error"] else ""))
    for r in res.get("records") or []:  # type: ignore[union-attr]
        what = r.get("state") or r.get("window") or r.get("evidence") or ""
        until = r.get("until") or r.get("resets_at")
        out.append("    %-6s %-22s %-16s %s" % (r["kind"], r["account"], what,
                                                 ("until " + time.strftime("%m-%d %H:%M", time.localtime(until))) if until else ""))
    return out
