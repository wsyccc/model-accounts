# -*- coding: utf-8 -*-
"""model_accounts.ledgermirror -- "what does this local observation mean" -> ledger records (pure functions, zero IO).

Spec: `docs/design/ledger.md` §3 (table of what each observation point records). Call sites are always `ledger.shadow(lambda: <function here>(...))`:
local state is written first as before; this only translates **the same fact** into `ledger` records (shadow write); it translates facts only and adds no new judgment --
pool thresholds (caller-supplied parameters such as `ACCOUNT_SESSION_MAX_PCT`) never go into `limit`; readings go into `quota` as-is (the read flip applies thresholds later).

Each function returns a list of records (may be empty = this observation says nothing, e.g. the probe did not run).
"""
from __future__ import annotations

from typing import List, Mapping, Optional

from model_accounts import ledger as L

#: codex window length (minutes) -> ledger window name (same notation as Claude's quota-header `5h` / `7d`, so HA can display them uniformly).
CODEX_WINDOW_NAMES = {300: "5h", 10080: "7d"}
#: limitId of the default quota group (no suffix); other (per-model) groups get `@<limitId>` appended to the window name.
CODEX_DEFAULT_LIMIT_ID = "codex"
#: The two standard windows in Claude quota headers; the server not returning one = this account has no such window (Max accounts have no 5h, design §13.3) -> recorded as "unreadable + reason", never 0.
CLAUDE_STD_WINDOWS = ("5h", "7d")
NO_WINDOW_REASON = "server did not return this window (not in the quota headers)"


def _future(ts, now: float) -> Optional[float]:
    try:
        f = float(ts)
    except (TypeError, ValueError):
        return None
    return f if f > now else None


# ───────────────────────── Claude quota-header probe (after `balance._probe_quota` really sent a request) ─────────────────────────
def claude_probe(account: str, r: Mapping, *, token_fp: str, now: float, caller: str) -> List[dict]:
    """One real probe (`r` returned by `quotahdr.request`) -> readings (one per window) + server says limited / 401 / allowed.

    · the request did not run (`http_status` not an int) -> empty (unreadable says nothing; iron rule 7: "undecidable" must not look like "passed");
    · 401 -> `auth_failed` (with the token fingerprint: a new token voids it automatically);
    · quota headers present: server refuses (HTTP 429 / overall status rejected / with no overall status, some window rejected; same rule as `quotahdr.decide`)
      -> `rate_limited` until the server's reset time; otherwise = the server allows right now -> `clear` (positive evidence `probe`);
    · no quota headers (and not 401) -> empty."""
    from model_accounts import quotahdr as Q  # noqa: PLC0415
    st = r.get("http_status") if isinstance(r, Mapping) else None
    if not isinstance(st, int) or isinstance(st, bool):
        return []
    aid = L.claude_id(account)
    ident = ("token:" + L.fp8(token_fp)) if token_fp else ""
    if st == 401:
        return [L.limit_rec(aid, state=L.ST_AUTH_FAILED, at=now, fp=token_fp, caller=caller,
                            note="quota probe HTTP 401 (setup-token rejected)")]
    info = Q.parse(r.get("headers") or {})
    if not info["present"]:
        return []
    out: List[dict] = []
    wins = info["windows"]
    common = {"unified_status": info["status"], "overage_status": info["overage_status"],
              "representative_claim": info["representative_claim"], "http_status": st}
    for name in sorted(set(wins) | set(CLAUDE_STD_WINDOWS)):
        w = wins.get(name)
        if w is None:
            out.append(L.quota_rec(aid, window=name, source="C2", at=now, caller=caller, used_pct=None,
                                   null_reason=NO_WINDOW_REASON, identity=ident, raw=common))
            continue
        util = w.get("utilization")
        pct = round(float(util) * 100.0, 2) if isinstance(util, float) and util >= 0 else None
        out.append(L.quota_rec(aid, window=name, source="C2", at=now, caller=caller, used_pct=pct,
                               null_reason="" if pct is not None else "no usage number for this window in the quota headers",
                               resets_at=_future(w.get("reset"), 0.0), identity=ident,
                               raw=dict(common, status=w.get("status") or "",
                                        surpassed_threshold=w.get("surpassed_threshold"))))
    rejected_wins = sorted(n for n, w in wins.items() if w.get("status") == Q.ST_REJECTED)
    rejected = st == 429 or info["status"] == Q.ST_REJECTED or (not info["status"] and bool(rejected_wins))
    if rejected:
        ra = info["reset"]
        if ra is None:
            cands = [wins[n]["reset"] for n in rejected_wins if isinstance(wins[n].get("reset"), float)]
            ra = max(cands) if cands else None
        until = _future(ra, now)
        out.append(L.limit_rec(aid, state=L.ST_RATE_LIMITED, at=now, until=until,
                               until_source="header" if until else "", fp=token_fp, caller=caller,
                               note="quota headers: %s (blocked on %s)" % (info["status"] or ("HTTP %d" % st),
                                                        ",".join(rejected_wins) or "?")))
    elif 200 <= st < 300:            # only a 2xx (the server really accepted the request) counts as positive evidence; non-2xx with headers but no refusal = undecidable, never clear
        out.append(L.clear_rec(aid, at=now, evidence="probe", caller=caller))
    return out


# ───────────────────────── rate-limit banner (`failover.note_reset`) ─────────────────────────
def claude_banner(account: str, reset_at, *, now: float, caller: str) -> List[dict]:
    """A real run hit a rate limit (reset time from the banner / transcript, unparseable = None) -> `rate_limited`."""
    from model_accounts import failover as F  # noqa: PLC0415 -- the same "reset time -> epoch" parser
    if not account:
        return []
    until = _future(F._epoch(reset_at), now)
    return [L.limit_rec(L.claude_id(account), state=L.ST_RATE_LIMITED, at=now, until=until,
                        until_source="banner" if until else "", caller=caller, note="real run hit a rate limit")]


# ───────────────────────── API-leg local state (`apileg.update` before/after diff) ─────────────────────────
def _marks(st: Mapping) -> dict:
    m = st.get("marks") if isinstance(st, Mapping) else None
    return {a: v for a, v in (m or {}).items() if isinstance(a, str) and isinstance(v, Mapping)} if isinstance(m, Mapping) else {}


def _sub(st: Mapping, name: str) -> dict:
    v = st.get(name) if isinstance(st, Mapping) else None
    return dict(v) if isinstance(v, Mapping) else {}


def apileg_diff(before: Mapping, after: Mapping, *, now: float, caller: str) -> List[dict]:
    """Before and after one read-modify-write of `state/claude-api-leg.json` -> records. Only **what changed** is translated (rewriting the same content is not recorded again).

    · `marks[account]` newly set / renewed (`at` changed) with a **fact** source (`apileg.MARK_SRC_FACTS`: hit a banner / switched over and hit it again) -> that subscription account
      `rate_limited` until its reset time (none = None); the two kinds judged by caller thresholds in the probe are not recorded (the probe records server facts itself); removed -> `clear` (`recheck`);
    · `api_limit` newly set / renewed -> API-key account `account_limit` until the retry time (`regain` if the raw error gave a recovery date, else `recheck`); removed -> `clear`;
    · `key.bad_sha` newly set -> `key_invalid` on scope `key:<first 8 of sha>` (blocks only that key; recorded separately from the account cap); removed / changed -> clear the old cell."""
    from model_accounts import apileg as AL  # noqa: PLC0415
    out: List[dict] = []
    b, a = _marks(before), _marks(after)
    for acct, m in sorted(a.items()):
        if b.get(acct, {}).get("at") == m.get("at") and acct in b:
            continue
        if AL.legacy_mark_src(m) not in AL.MARK_SRC_FACTS:
            continue
        at = float(m.get("at") or now)
        until = _future(m.get("reset_at"), at)
        out.append(L.limit_rec(L.claude_id(acct), state=L.ST_RATE_LIMITED, at=at, until=until,
                               until_source="apileg" if until else "", caller=caller, note=m.get("why") or ""))
    for acct in sorted(set(b) - set(a)):
        out.append(L.clear_rec(L.claude_id(acct), at=now, evidence="recheck", caller=caller))
    api = L.claude_api_id(AL.KEY_ACCOUNT)
    bl, al = _sub(before, "api_limit"), _sub(after, "api_limit")
    if al and (al.get("last_at") != bl.get("last_at") or al.get("retry_at") != bl.get("retry_at")):
        at = float(al.get("last_at") or now)
        until = _future(al.get("retry_at"), at)
        regain = AL.limit_until(str(al.get("why") or "")) is not None
        out.append(L.limit_rec(api, state=L.ST_ACCOUNT_LIMIT, at=at, until=until,
                               until_source=("regain" if regain else "recheck") if until else "",
                               fp=str(al.get("key_sha") or ""), caller=caller, note=al.get("why") or ""))
    elif bl and not al:
        out.append(L.clear_rec(api, at=now, evidence="recheck", caller=caller))
    bk, ak = str(_sub(before, "key").get("bad_sha") or ""), str(_sub(after, "key").get("bad_sha") or "")
    if bk and bk != ak:
        out.append(L.clear_rec(api, at=now, evidence="recheck", scopes=("key:" + L.fp8(bk),), caller=caller))
    if ak and ak != bk:
        out.append(L.limit_rec(api, state=L.ST_KEY_INVALID, at=float(_sub(after, "key").get("bad_at") or now),
                               scope="key:" + L.fp8(ak), fp=ak, caller=caller, note=_sub(after, "key").get("bad_why") or ""))
    return out


# ───────────────────────── agy-leg local state (`agyleg.update` before/after diff) ─────────────────────────
def agy_diff(before: Mapping, after: Mapping, *, now: float, machine: str, caller: str) -> List[dict]:
    """Before and after one read-modify-write of `state/claude-agy-leg.json` -> records (one agy account id for the whole fleet, `ledger.AGY_ACCOUNT`).

    · `exhausted` newly set -> `quota_exhausted` until its retry time (that is **this machine's recheck time**, source `recheck`); removed -> `clear`;
      `exhausted_groups[<group>]` translated the same way, scope `family:<group>` (the Gemini group used up blocks only that group);
    · `catalog` refreshed (`at` changed): not logged in -> this machine's cell (scope `host:<machine>`) `not_logged_in`; logged in -> `clear` this machine's cell.
      Installed or not / directory read failures say nothing about login state and are not recorded."""
    from model_accounts import agyleg as AG  # noqa: PLC0415
    out: List[dict] = []
    be, ae = _sub(before, "exhausted"), _sub(after, "exhausted")
    if ae and ae.get("at") != be.get("at"):
        at = float(ae.get("at") or now)
        until = _future(ae.get("until"), at)
        out.append(L.limit_rec(L.AGY_ACCOUNT, state=L.ST_EXHAUSTED, at=at, until=until,
                               until_source="recheck" if until else "", caller=caller, note=ae.get("why") or ""))
    elif be and not ae:
        out.append(L.clear_rec(L.AGY_ACCOUNT, at=now, evidence="recheck", caller=caller))
    # per-group exhaustion (`agyleg.QUOTA_GROUPS`) -> scope `family:<group>` (blocks only that group, separate from the whole-account record)
    bg, ag = _sub(before, "exhausted_groups"), _sub(after, "exhausted_groups")
    for g in sorted(set(bg) | set(ag)):
        b1 = bg.get(g) if isinstance(bg.get(g), Mapping) else {}
        a1 = ag.get(g) if isinstance(ag.get(g), Mapping) else {}
        if a1 and a1.get("at") != b1.get("at"):
            at = float(a1.get("at") or now)
            until = _future(a1.get("until"), at)
            out.append(L.limit_rec(L.AGY_ACCOUNT, state=L.ST_EXHAUSTED, at=at, until=until, scope="family:%s" % g,
                                   until_source="recheck" if until else "", caller=caller, note=a1.get("why") or ""))
        elif b1 and not a1:
            out.append(L.clear_rec(L.AGY_ACCOUNT, at=now, evidence="recheck", scopes=("family:%s" % g,), caller=caller))
    bc, ac = _sub(before, "catalog"), _sub(after, "catalog")
    if ac and ac.get("at") != bc.get("at"):
        at = float(ac.get("at") or now)
        scope = "host:%s" % (str(machine or "").split() or ["?"])[0]
        if ac.get("ok") is True:
            out.append(L.clear_rec(L.AGY_ACCOUNT, at=at, evidence="catalog", scopes=(scope,), caller=caller))
        elif ac.get("why") == AG.WHY_NOT_LOGGED_IN:
            out.append(L.limit_rec(L.AGY_ACCOUNT, state=L.ST_NOT_LOGGED_IN, at=at, scope=scope, caller=caller,
                                   note=ac.get("detail") or "agy models says not logged in"))
    return out


# ───────────────────────── codex cooldown (`codexauto._update_health`) ─────────────────────────
def codex_health(account: str, limited_until: float, reason: str, *, now: float, caller: str) -> List[dict]:
    """codex account cooling down until `limited_until` (0 = released) -> records. Cooldown reason looks like an auth failure (`codexquota.is_auth_text`) -> `auth_failed`,
    else `rate_limited`; the until is the local cooldown (source `cooldown`). Released = a real reply came back on this account (`reply`)."""
    from model_accounts import codexquota as CQ  # noqa: PLC0415
    aid = L.codex_id(account)
    try:
        lu = float(limited_until or 0)
    except (TypeError, ValueError):
        return []
    if lu <= 0:
        return [L.clear_rec(aid, at=now, evidence="reply", caller=caller)]
    if lu <= now:
        return []
    state = L.ST_AUTH_FAILED if CQ.is_auth_text(reason) else L.ST_RATE_LIMITED
    return [L.limit_rec(aid, state=state, at=now, until=lu, until_source="cooldown", caller=caller,
                        note=str(reason or ""))]   # do not truncate here first: a cut inside a key lets the remaining body escape redaction (redact first, then truncate, `ledger._note`)


# ───────────────────────── codex zero-token quota read (accounts really read by `codexquota.snapshot`) ─────────────────────────
def codex_window_name(w: Mapping) -> str:
    mins = w.get("window_mins")
    base = CODEX_WINDOW_NAMES.get(mins) if isinstance(mins, int) else None
    if base is None:
        base = ("%dm" % mins) if isinstance(mins, int) else str(w.get("name") or "window")
    lid = str(w.get("limit_id") or "")
    return base if lid in ("", CODEX_DEFAULT_LIMIT_ID) else "%s@%s" % (base, lid)


def codex_quota(account: str, parsed: Optional[Mapping], *, ok: bool, error: str, read_at: float,
                caller: str) -> List[dict]:
    """One real read of an account (`account/rateLimits/read`) -> one reading per window; unreadable -> one "unreadable + reason" (window name `all`)."""
    aid = L.codex_id(account)
    if not ok or not parsed:
        return [L.quota_rec(aid, window="all", source="X1", at=read_at, caller=caller, used_pct=None,
                            null_reason="quota unreadable: %s" % (error or "app-server returned no quota"))]
    common = {"reached": parsed.get("reached"), "ordinary_allowed": parsed.get("ordinary_allowed"),
              "spend_reached": parsed.get("spend_reached")}
    out: List[dict] = []
    seen = set()
    for w in parsed.get("windows") or []:
        if not isinstance(w, Mapping):
            continue
        name = codex_window_name(w)
        if name in seen:
            continue
        seen.add(name)
        pct = w.get("used_pct")
        out.append(L.quota_rec(aid, window=name, source="X1", at=read_at, caller=caller,
                               used_pct=pct if isinstance(pct, (int, float)) else None,
                               null_reason="" if isinstance(pct, (int, float)) else "app-server gave no usage percentage for this window",
                               resets_at=_future(w.get("resets_at"), 0.0), identity="codex-home",
                               raw=dict(common, limit_id=w.get("limit_id"), name=w.get("name"),
                                        window_mins=w.get("window_mins"))))
    if not out:
        out.append(L.quota_rec(aid, window="all", source="X1", at=read_at, caller=caller, used_pct=None,
                               null_reason="quota returned but without any window", raw=common))
    return out


# ───────────────────────── API-leg usage / alerts ─────────────────────────
def api_usage(doc: Mapping, uid: str, *, now: float, caller: str) -> List[dict]:
    """The row dev-harness writes to the NAS `claude-api` ledger (`apileg.ledger_append`) -> the same row into the ledger `usage` (same uid)."""
    from model_accounts import apileg as AL  # noqa: PLC0415
    return [L.usage_rec(L.claude_api_id(AL.KEY_ACCOUNT), uid=uid, at=now, caller=caller, doc=dict(doc or {}))]


def auth_alert(key: str, title: str, *, now: float, caller: str) -> List[dict]:
    """An auth alert was actually sent (`authalert.notify`) -> one event (shadow period: trace only; dedup is still handled by the local throttle ledger)."""
    return [L.event_rec("auth_alert.sent", at=now, caller=caller,
                        detail={"key": str(key or "")[:200], "title": str(title or "")[:200]})]

