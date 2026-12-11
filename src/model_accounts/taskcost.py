# -*- coding: utf-8 -*-
"""model_accounts.taskcost -- "is the remaining quota enough to finish this task": estimates, in-flight reservations, samples (design decision n1, 2026-12-06).

Spec `docs/design/pick.md` §3-§6. This module only deals with **quantities**: how many usage percentage points a task will spend on a meter (`METERS`), and whether the account has enough left;
which account to pick, rate limits / cooldowns / evidence strength still belong to each family's module (`claudepool` / `codexpool` / `agypool`); orchestration is in `pool.pick_for`.

- Estimate `estimate`: uses **historical samples only** (before/after reading deltas of similar tasks), layered fine to coarse (call site x category x size -> ... -> model x reasoning effort only); takes the first layer
    with at least `MIN_SAMPLES`, using the `QUANTILE` quantile, max'd with the lower bounds of truncated samples; no layer has enough -> max of whatever exists (`sparse`) -> max over the whole meter
    (`meter-max`) -> meter never sampled = `none` (never invent a constant; decision D2).
- Enough? `enough`: pure function; under uniform consumption, computes the share to be spent before the window resets (§3).
- In-flight tickets and samples: local `state/model-accounts-taskcost.json` (env `STATE_ENV`; flock + atomic write); each sample is shadow-written to the NAS ledger (event `task.cost`).
    Tickets and samples contain no credentials (only account ids, readings, estimates, token **usage** counts).

**Token basis** (decisions D3 / D4, spec `docs/design/pick-calibration.md`): samples also carry the tokens the task actually spent (`finish(usage=)`)
and the API-equivalent dollars at list price (`plans.usd`). Estimation first estimates tokens (`estimate_tokens`, meter-independent: samples from account switches and paid keys all count),
then multiplies by this account's "window percentage points per API-equivalent dollar" (`rates`, self-calibrated from samples; own account -> same plan -> other plans scaled by multiplier, `rate_for`)
to get window percentages; windows that can't be converted fall back to percentage history (above; cross-plan samples scaled by `plan_factor`). Finally multiplied by the correction factor from the daily calibration summary
(`taskcalib.factor_for`; the ticket records the pre-factor `raw`, which the next calibration compares to actual, so the factor does not compound).
"""
from __future__ import annotations

import contextlib
import json
import math
import os
import shutil
import time
import uuid
from typing import Callable, Dict, List, Mapping, Optional, Sequence

STATE_ENV = "MODEL_ACCOUNTS_TASKCOST_STATE"
STATE_NAME = "model-accounts-taskcost.json"
#: How long a finished paid ticket's spend is held locally (credit mirror counts as fresh for at most this long = `credit.MIRROR_MAX_AGE_S`; after that the mirror is either synced or too stale to gate on money).
SETTLED_KEEP_S = 6 * 3600
#: Paid keys whose credit mirror **can see `pick_for` ticket spend**: only these release a finished spend at mirror sync time (dev-review v0.6.1 #6).
#: **None in this version** (dev-review v0.6.1 round 2 #7): the Claude API leg only records spend for sessions started via the overlay (env carries `apileg.MARK_ENV`);
#: `claude-api:claude` picked by `pick_for` doesn't carry it -> the mirror never has this spend; codex / agy key spend never enters the ledger.
#: Once `finish` really writes usage with amounts to the ledger, add that key here (adding it earlier = released on the next sync, same credit handed out twice).
SPEND_IN_MIRROR: frozenset = frozenset()
#: Keys whose spend the mirror can't see: a finished spend stays held until the key's **next balance report** (billing-page reader, once a day);
#: at most this long (= `credit.STALE_DAYS`: if the balance hasn't refreshed for that long, credit no longer gates on money anyway).
SETTLED_KEEP_UNMIRRORED_S = 7 * 86400
#: Minimum complete tasks in a layer for a quantile estimate (fewer -> go one layer coarser).
MIN_SAMPLES = 3
#: "Percentage points per dollar" is used only once it accumulates this many points (readings have percentage-point granularity: if the segments sum to less, k's relative error is too large,
#: possibly 0 -> estimated 0 = hits the limit halfway; fall back to percentage history, review M5).
RATE_MIN_PCT = 10.0
#: Estimation quantile (nearest rank; conservative: most similar tasks fit).
QUANTILE = 0.8
#: How long before an in-flight ticket stops counting as reserved (caller crashed without `finish`; longer than the longest pod run, decision D5).
TICKET_TTL_S = 24 * 3600
#: Keep only this many recent local samples (storage cap, not an estimation parameter).
MAX_SAMPLES = 4000
#: Before/after "reset instants" within this many seconds = same window (server-reported reset instants jitter by a few seconds).
RESET_SLACK_S = 300
LOCK_TIMEOUT_S = 5.0
#: Meter (`<family>/<tier>`) -> its windows. Paid tiers have no window (absent from the table = no enough-check, decision D4).
METERS: Dict[str, tuple] = {
    "claude/subscription": ("5h", "7d"),
    "claude/agy": ("5h@claude_gpt", "7d@claude_gpt"),
    "agy/subscription": ("5h@gemini", "7d@gemini"),
    "codex/subscription": ("primary", "secondary"),
}
#: Estimation layers (fine to coarse; each = task fields that must match).
LEVELS = (("site", "category", "size"), ("site", "category"), ("site",), ())


class StateBusy(RuntimeError):
    """In-flight ledger lock not acquired / not writable."""


def meter_of(family: str, tier: str) -> str:
    return "%s/%s" % (family, tier)


# ───────────────────────── ledger ─────────────────────────
def state_path(env: Optional[Mapping[str, str]] = None) -> str:
    env = os.environ if env is None else env
    forced = str(env.get(STATE_ENV) or "").strip()
    if forced:
        return os.path.abspath(os.path.expanduser(forced))
    from model_accounts import paths as _paths  # noqa: PLC0415
    return os.path.join(_paths.host_root(env), "state", STATE_NAME)


def load(path: Optional[str] = None) -> dict:
    """In-flight tickets + samples (missing -> empty; unparseable -> empty + `unreadable`, which the caller puts in the reason; never silent)."""
    p = path or state_path()
    try:
        with open(p, encoding="utf-8") as fh:
            d = json.load(fh)
    except FileNotFoundError:
        return {"tickets": {}, "samples": [], "rate_seeds": []}
    except OSError as e:          # transiently unreadable (permissions / IO): NOT a corrupt file; update must not move it aside and replace it with an empty ledger (review)
        return {"tickets": {}, "samples": [], "rate_seeds": [],
                "unreadable": "%s: %s" % (type(e).__name__, str(e)[:120]), "io_error": True}
    except ValueError as e:
        return {"tickets": {}, "samples": [], "rate_seeds": [], "unreadable": "%s: %s" % (type(e).__name__, str(e)[:120])}
    if not isinstance(d, dict):
        return {"tickets": {}, "samples": [], "rate_seeds": [], "unreadable": "top level is not an object"}
    d.pop("malformed", None)      # judge only by the file's current shape (a marker written back earlier doesn't count: a repaired ledger must not stay "corrupt" forever, dev-review v0.6.1 #24)
    bad = [k for k, want in (("tickets", dict), ("samples", list), ("rate_seeds", list), ("settled", list))
           if k in d and not isinstance(d[k], want)]
    if not isinstance(d.get("tickets"), dict):
        d["tickets"] = {}
    for k in ("samples", "rate_seeds", "settled"):
        if not isinstance(d.get(k), list):
            d[k] = []
    if bad:                       # structurally broken keys normalized to empty: picking proceeds, but callers "publishing calibration from it" need to know (#4)
        d["malformed"] = bad
    return d


@contextlib.contextmanager
def _locked(path: str):
    import fcntl  # noqa: PLC0415
    from model_accounts._internal import flockwait  # noqa: PLC0415
    os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
    fd = os.open(path + ".lock", os.O_WRONLY | os.O_CREAT, 0o600)
    try:
        flockwait.acquire(fd, timeout=LOCK_TIMEOUT_S, lock_path=path + ".lock", error=StateBusy)
        yield
    finally:
        try:
            fcntl.flock(fd, fcntl.LOCK_UN)
        finally:
            os.close(fd)


def update(fn: Callable[[dict], object], *, path: Optional[str] = None):
    """Under flock: read -> `fn(st)` mutates in place -> atomic write-back -> return `fn`'s result."""
    from model_accounts._internal import atomicio  # noqa: PLC0415
    p = path or state_path()
    with _locked(p):
        st = load(p)
        if st.pop("io_error", None):
            raise StateBusy("in-flight ledger transiently unreadable (%s): nothing changed; not overwriting with an empty ledger" % st.get("unreadable"))
        if st.pop("unreadable", None):
            # move the unparseable copy aside as evidence (do not overwrite with an empty ledger: it may just be a partial read, a human needs to look)
            with contextlib.suppress(OSError):
                os.replace(p, "%s.unreadable-%d" % (p, int(time.time())))
        if st.pop("malformed", None):
            # keys with broken structure get normalized to empty and written back: **copy** the original as evidence (the marker is not written to the file -- once written it would be "corrupt" forever;
            # not moved: if the write-back below fails the live copy must still exist; its intact in-flight tickets must not be lost, dev-review v0.6.1 round 2 #15/#33)
            with contextlib.suppress(OSError):
                shutil.copy2(p, "%s.malformed-%d" % (p, int(time.time())))
        out = fn(st)
        st["samples"] = list(st.get("samples") or [])[-MAX_SAMPLES:]
        st["rate_seeds"] = list(st.get("rate_seeds") or [])[-MAX_SAMPLES:]
        try:
            atomicio.write_json_atomic(p, st, indent=1)
        except OSError as e:
            raise StateBusy("in-flight ledger not writable (%s: %s)" % (type(e).__name__, e)) from None
    return out


# ───────────────────────── readings ─────────────────────────
def _num(v) -> Optional[float]:
    """Finite number -> float; anything else (incl. NaN / inf: JSON read/write lets them through) -> None (NaN in a comparison turns 'not enough' into 'enough', review M4)."""
    if isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(v):
        return float(v)
    return None


def reading(used, cap, resets_at=None) -> dict:
    """One window's reading `{"used", "max", "resets_at"}` (None where unreadable)."""
    return {"used": _num(used), "max": _num(cap), "resets_at": _num(resets_at)}


def delta(before: Mapping, after: Mapping) -> Dict[str, float]:
    """Before/after readings -> points spent per window. Window reset mid-run (reset instants differ by more than `RESET_SLACK_S`) / either side unreadable -> that window is skipped. Pure."""
    out: Dict[str, float] = {}
    for w, b in (before or {}).items():
        a = (after or {}).get(w)
        if not isinstance(b, Mapping) or not isinstance(a, Mapping):
            continue
        bu, au = _num(b.get("used")), _num(a.get("used"))
        if bu is None or au is None:
            continue
        br, ar = _num(b.get("resets_at")), _num(a.get("resets_at"))
        if (br is None) != (ar is None) or (br is not None and abs(br - ar) > RESET_SLACK_S):
            continue
        if au < bu:            # within one window usage only grows; a decrease = it actually reset
            continue
        out[w] = round(au - bu, 3)
    return out


def censored_floor(before: Mapping, *, until: Optional[float]) -> Dict[str, float]:
    """Hit the limit mid-run: the window hit is the one whose reset instant matches `until` -> lower bound `cap - before reading` (spent at least that much to hit it). No match -> empty. Pure."""
    u = _num(until)
    if u is None:
        return {}
    out = {}
    for w, b in (before or {}).items():
        if not isinstance(b, Mapping):
            continue
        br, bu, cap = _num(b.get("resets_at")), _num(b.get("used")), _num(b.get("max"))
        if br is not None and bu is not None and cap is not None and abs(br - u) <= RESET_SLACK_S:
            out[w] = round(max(0.0, cap - bu), 3)
    return out


# ───────────────────────── estimation ─────────────────────────
def api_usd(s: Mapping) -> Optional[float]:
    """A segment's **API-equivalent dollars** (the only thing token-basis estimation, self-calibration and calibration pairs use). v0.6.0 paid segments recorded actual spend in `usd`
    (`usd_kind == "actual"`): when the actual price deviates from list price that skews estimates (#3) -> recompute such samples from their tokens; no tokens = None. Pure."""
    from model_accounts import plans as PL  # noqa: PLC0415
    if s.get("usd_kind") == "actual":
        return PL.usd(str(s.get("model") or ""), PL.tokens_of({k: v for k, v in (s.get("tokens") or {}).items()
                                                               if k in PL.TOKEN_KINDS and _num(v) is not None and v >= 0}))
    return _num(s.get("usd"))


def units(samples: Sequence[Mapping], *, by_meter: bool = True, head_plan: bool = False,
          attempts: bool = False) -> List[dict]:
    """Samples (one per segment) -> tasks: segments with the same task id x meter x model x effort are summed in time order and closed into a task at the `ok` segment (a later run of the same id
    = a new task); at the end, a last segment that isn't `ok` = truncated (lower bound). `by_meter=False`: join across meters (tokens are account-independent: segments from a subscription account hitting its limit
    and a paid key continuing are tokens of the same job). `head_plan=True`: each segment's window points are first scaled by `plan_factor` to the plan of **the first segment's account**, then summed
    (for calibration pairs: the ticket estimate was for the first segment's account; account switches within a meter may cross plans #6; `plan_assumed` = some segment's multiplier unknown).
    `attempts=True` (for calibration pairs, dev-review v0.6.1 #5): first split **all** segments of the same task id (across meters) at `ok` into attempts in time order,
    then group by meter x model x effort within each attempt -- otherwise in "A truncated -> B continues to finish -> later A runs again" A's two runs merge into one task,
    and B's piece is compared on its own as a head. Pure."""
    groups: Dict[tuple, List[Mapping]] = {}
    attempt: Dict[str, int] = {}
    rows = [s for s in (samples or ()) if isinstance(s, Mapping) and s.get("meter")]
    if attempts:
        rows.sort(key=lambda x: (_num(x.get("end")) or 0.0))
    for s in rows:
        tid = str(s.get("task") or "") or "ticket:" + str(s.get("ticket") or id(s))
        n = attempt.get(tid, 0) if attempts else 0
        groups.setdefault((tid, n, s["meter"] if by_meter else "*", s.get("model") or "", s.get("effort") or ""),
                          []).append(s)
        if attempts and s.get("outcome") == "ok":
            attempt[tid] = n + 1       # this attempt closes: later segments of the same id belong to the next one
    out = []
    for (_tid, _n, meter, _m, _e), segs in groups.items():
        cur: List[Mapping] = []
        for s in sorted(segs, key=lambda x: _num(x.get("end")) or 0.0):
            cur.append(s)
            if s.get("outcome") == "ok":
                out.append(_unit(meter, cur, complete=True, head_plan=head_plan))
                cur = []
        if cur:
            out.append(_unit(meter, cur, complete=False, head_plan=head_plan))
    return out


def _unit(meter: str, segs: Sequence[Mapping], *, complete: bool, head_plan: bool = False) -> dict:
    d: Dict[str, float] = {}
    tok: Dict[str, float] = {}
    usd_total, has_usd, partial, assumed = 0.0, False, False, False
    dur = 0.0
    head = segs[0]
    for s in segs:
        for w, v in (s.get("delta") or {}).items():
            if _num(v) is not None:
                f = 1.0
                if head_plan:
                    f, a = plan_factor(str(s.get("account") or ""), str(head.get("account") or ""), w)
                    assumed = assumed or a
                d[w] = d.get(w, 0.0) + float(v) * f
        for k, v in (s.get("tokens") or {}).items():
            if _num(v) is not None:
                tok[k] = tok.get(k, 0.0) + float(v)
        u = api_usd(s)
        if u is not None:
            usd_total += u
            has_usd = True
        else:
            partial = True             # some segment reported no tokens (or can't be priced): this task's dollars are only a lower bound
        dur += max(0.0, (_num(s.get("end")) or 0.0) - (_num(s.get("start")) or 0.0))
    return {"meter": meter, "site": head.get("site") or "", "category": head.get("category") or "",
            "size": head.get("size") or "", "model": head.get("model") or "", "effort": head.get("effort") or "",
            "account": head.get("account") or "", "task": head.get("task") or "", "delta": d, "tokens": tok,
            "usd": round(usd_total, 6) if has_usd else None, "usd_partial": partial and has_usd, "dur": dur,
            "complete": complete, "segments": len(segs), "plan_assumed": assumed,
            "est": head.get("est") if isinstance(head.get("est"), Mapping) else None,
            "overlap": max(int(_num(s.get("overlap")) or 0) for s in segs), "seed": head.get("seed") or "",
            "start": min((_num(s.get("start")) or 0.0) for s in segs),
            "end": max((_num(s.get("end")) or 0.0) for s in segs)}


def _quantile(vals: Sequence[float], q: float) -> float:
    xs = sorted(vals)
    return xs[max(0, min(len(xs) - 1, int(math.ceil(q * len(xs))) - 1))]


def _layered(values_of: Callable[[Mapping], Optional[float]], same: Sequence[Mapping], allu: Sequence[Mapping],
             want: Mapping[str, str]) -> Optional[dict]:
    """Estimate a quantity (a window's usage / duration) by layers -> `{"value", "basis", "n", "level"}`; nothing at all -> None."""
    first = None
    for lv, keys in enumerate(LEVELS, start=1):
        pool_ = [u for u in same if all(u[k] == want[k] for k in keys) and values_of(u) is not None]
        if pool_ and first is None:
            first = (lv, pool_)
        done = [values_of(u) for u in pool_ if u["complete"]]
        if len(done) >= MIN_SAMPLES:
            floor = [values_of(u) for u in pool_ if not u["complete"]]
            return {"value": round(max([_quantile(done, QUANTILE)] + floor), 3), "basis": "quantile",
                    "n": len(done), "level": lv}
    if first is not None:
        lv, pool_ = first
        return {"value": round(max(values_of(u) for u in pool_), 3), "basis": "sparse", "n": len(pool_), "level": lv}
    vals = [values_of(u) for u in allu if values_of(u) is not None]
    if vals:
        return {"value": round(max(vals), 3), "basis": "meter-max", "n": len(vals), "level": 0}
    return None


def plan_factor(src: str, dst: str, window: Optional[str] = None) -> tuple:
    """Window percentage spent on account `src` -> scale factor on account `dst` -> `(factor, assumed?)` (D3). Same account / no `dst` -> (1, False);
    both plans' multipliers registered (`plans.scale_of(account, window)`: uses a per-window multiplier if the plan defines one, e.g. Ultra's 5h is unpublished) -> `src multiplier / dst multiplier`;
    either side unknown -> (1, True) (treated as same plan, noted in the estimate basis). Pure."""
    from model_accounts import plans as PL  # noqa: PLC0415
    if not dst or not src or src == dst:
        return 1.0, False
    a, b = PL.scale_of(src, window), PL.scale_of(dst, window)
    if a is None or b is None:
        return 1.0, PL.plan_of(src) != PL.plan_of(dst) or PL.plan_of(src) is None
    return a / b, False


def estimate_tokens(samples: Sequence[Mapping], *, site: str, category: str, size: str, model: str,
                    effort: str) -> dict:
    """Estimated tokens for this task -> `{"tokens": {kind: count}, "usd", "basis", "n", "level"}` (`usd` = API-equivalent dollars, `plans.usd` basis).
    Account-independent (any sample with the same model x effort counts; segments joined into tasks by task id); layers as in `estimate`; no token samples -> `basis="none"`. Pure."""
    from model_accounts import plans as PL  # noqa: PLC0415
    allu = [dict(u, complete=u["complete"] and not u["usd_partial"])     # some segment without tokens = lower bound (review #25)
            for u in units(samples, by_meter=False) if u["model"] == model and u["usd"] is not None]
    same = [u for u in allu if u["effort"] == effort]
    want = {"site": site or "", "category": category or "", "size": size or ""}
    r = _layered(lambda u: u["usd"], same, allu, want)
    toks: Dict[str, float] = {}
    for k in PL.TOKEN_KINDS:
        rk = _layered(lambda u, k=k: u["tokens"].get(k), same, allu, want)
        if rk is not None:
            toks[k] = round(rk["value"])
    if r is None:
        return {"tokens": toks, "usd": None, "basis": "none", "n": 0, "level": 0}
    return {"tokens": toks, "usd": r["value"], "basis": r["basis"], "n": r["n"], "level": r["level"]}


def rates(samples: Sequence[Mapping], seeds: Sequence[Mapping] = ()) -> Dict[str, dict]:
    """Self-calibration: window percentage points per API-equivalent dollar -> `{"<account>|<window>": {"k", "n", "usd"}, "plan:<plan>|<window>": ...}`. Pure.
    Only clean segments: `ok`, no concurrency on the same account (`overlap == 0`), `usd` present and > 0, window has a before/after delta; plus seeds imported by `task seed`
    (`{"kind": "rate", "account", "window", "pct", "usd"}`). k = sum(points) / sum(dollars) (ratio of totals: big tasks weigh more; readings have percentage-point granularity,
    small tasks have large relative error). Whether there is enough data is decided by `rate_for`."""
    from model_accounts import plans as PL  # noqa: PLC0415
    acc: Dict[str, List[float]] = {}

    def add(account: str, w: str, pct, usd) -> None:
        p, u = _num(pct), _num(usd)
        if not account or not w or p is None or u is None or u <= 0 or p < 0:
            return
        plan = PL.plan_of(account)
        for key in ["%s|%s" % (account, w)] + (["plan:%s|%s" % (plan, w)] if plan else []):
            box = acc.setdefault(key, [0.0, 0.0, 0.0])
            box[0] += p
            box[1] += u
            box[2] += 1
    for s in samples or ():
        if not isinstance(s, Mapping) or s.get("outcome") != "ok" or int(_num(s.get("overlap")) or 0) > 0:
            continue
        for w, v in (s.get("delta") or {}).items():
            add(str(s.get("account") or ""), str(w), v, api_usd(s))
    for r in seeds or ():
        if isinstance(r, Mapping):
            add(str(r.get("account") or ""), str(r.get("window") or ""), r.get("pct"), r.get("usd"))
    return {k: {"k": round(v[0] / v[1], 6), "n": int(v[2]), "usd": round(v[1], 4), "pct": round(v[0], 3)}
            for k, v in acc.items() if v[1] > 0}


def _rate_ok(row) -> bool:
    return (isinstance(row, Mapping) and _num(row.get("k")) is not None and row["k"] > 0
            and int(_num(row.get("n")) or 0) >= MIN_SAMPLES and (_num(row.get("pct")) or 0.0) >= RATE_MIN_PCT)


def merge_rates(local: Mapping, shared: Optional[Mapping]) -> Dict[str, dict]:
    """Locally computed rate table + the fleet-wide one from the server's daily calibration (`rates` in `calibration.json`) -> per key, take the one with more segments. Pure."""
    out = dict(local or {})
    for k, v in (shared or {}).items() if isinstance(shared, Mapping) else ():
        if isinstance(v, Mapping) and _num(v.get("k")) is not None and int(_num(v.get("n")) or 0) > int((out.get(k) or {}).get("n") or 0):
            out[k] = dict(v)
    return out


def rate_for(table: Mapping, account: str, window: str) -> Optional[dict]:
    """Account x window "points per dollar" -> `{"k", "n", "via"}`; used only with >= `MIN_SAMPLES` segments, >= `RATE_MIN_PCT` accumulated points, and k > 0:
    own account -> accounts on the same plan combined ->
    other plans of the same family scaled by multiplier (only if both multipliers are registered) -> None (no conversion: this window falls back to percentage history). Pure."""
    from model_accounts import plans as PL  # noqa: PLC0415
    own = (table or {}).get("%s|%s" % (account, window))
    if _rate_ok(own):
        return {"k": own["k"], "n": own["n"], "via": "own account"}
    plan = PL.plan_of(account)
    if plan:
        row = (table or {}).get("plan:%s|%s" % (plan, window))
        if _rate_ok(row):
            return {"k": row["k"], "n": row["n"], "via": "same plan %s" % plan}
    me = PL.scale_of(account, window)
    fam = (PL.PLANS.get(plan) or {}).get("family") if plan else None
    if me is None or fam is None:
        return None
    best = None
    for p2, meta in sorted(PL.PLANS.items()):
        row = (table or {}).get("plan:%s|%s" % (p2, window))
        sc = PL.plan_scale(p2, window)
        if p2 == plan or meta.get("family") != fam or sc is None or not _rate_ok(row):
            continue
        if best is None or row["n"] > best["n"]:
            best = {"k": round(row["k"] * sc / me, 6), "n": row["n"],
                    "via": "plan %s scaled by %g/%g" % (p2, sc, me)}
    return best


def estimate(samples: Sequence[Mapping], *, site: str, category: str, size: str, meter: str, model: str,
             effort: str, account: str = "", rate_table: Optional[Mapping] = None,
             factors: Optional[Mapping] = None) -> dict:
    """-> `{"need": {window: points}, "raw", "dur": seconds | None, "basis", "n", "level", "windows": {window: basis}, "tokens", "factor",
    "plan_assumed"}`. Pure. Each window is estimated **independently** (few samples in one window don't drag down the others):
    1) token basis (`account` given, `estimate_tokens` has a value, `rate_for` can convert) -> basis `tokens`;
    2) otherwise percentage history (layered; cross-account samples scaled by `plan_factor` to `account`'s plan).
    `raw` = value before the correction factor (`factors` = correction table from the daily calibration summary, `taskcalib.factor_for`); `basis` = the common basis if all windows agree,
    otherwise `mixed`, none at all = `none`."""
    from model_accounts import taskcalib as CAL  # noqa: PLC0415
    assumed = False
    segs = list(samples or ())
    if account:
        # scale each segment from **its own** account's plan to `account` before joining (segments from limit-hit account switches may cross plans, review M8)
        segs = []
        for s in samples or ():
            if not isinstance(s, Mapping) or s.get("meter") != meter:
                continue
            delta = {}
            for w, v in (s.get("delta") or {}).items():
                if _num(v) is None:
                    continue
                f, a = plan_factor(str(s.get("account") or ""), account, w)   # per-window multiplier (Ultra 5h != 7d)
                assumed = assumed or a
                delta[w] = v * f
            segs.append(dict(s, delta=delta))
    allu = [u for u in units(segs) if u["meter"] == meter]
    same = [u for u in allu if u["model"] == model and u["effort"] == effort]
    want = {"site": site or "", "category": category or "", "size": size or ""}
    tok = estimate_tokens(samples, site=site, category=category, size=size, model=model, effort=effort)
    raw: Dict[str, float] = {}
    per: Dict[str, dict] = {}
    for w in METERS.get(meter, ()):
        rt = rate_for(rate_table or {}, account, w) if account and tok["usd"] is not None else None
        if rt is not None:
            raw[w] = round(tok["usd"] * rt["k"], 3)
            per[w] = {"basis": "tokens", "n": tok["n"], "level": tok["level"], "tok_basis": tok["basis"],
                      "rate_n": rt["n"], "via": rt["via"]}
            continue
        r = _layered(lambda u, w=w: (u["delta"].get(w) if _num(u["delta"].get(w)) is not None else None),
                     same, allu, want)
        if r is not None:
            raw[w] = r["value"]
            per[w] = {k: r[k] for k in ("basis", "n", "level")}
    d = _layered(lambda u: u["dur"] if u["dur"] > 0 and u["complete"] else None, same, allu, want)
    fac = CAL.factor_for(factors, site=site, category=category, model=model, effort=effort)
    need = {w: round(v * fac["value"], 3) for w, v in raw.items()} if fac else dict(raw)
    bases = {v["basis"] for v in per.values()}
    basis = "none" if not per else (bases.pop() if len(bases) == 1 else "mixed")
    head = max(per.values(), key=lambda v: v["n"]) if per else {"n": 0, "level": 0}
    return {"need": need, "raw": raw, "dur": d["value"] if d and d["basis"] == "quantile" else None, "basis": basis,
            "n": head["n"], "level": head["level"], "windows": per, "tokens": tok, "factor": fac,
            "plan_assumed": bool(assumed)}


def describe(est: Mapping) -> str:
    per = est.get("windows") or {}
    if not per:
        return "no history; cannot tell whether it fits"

    def one(v: Mapping) -> str:
        b = v.get("basis")
        if b == "tokens":
            return "estimated by tokens (%d similar tasks, %s; points per dollar: %s, %d segments)" % (v.get("n") or 0, v.get("tok_basis"),
                                                                     v.get("via") or "", v.get("rate_n") or 0)
        if b == "quantile":
            return "%d similar tasks, P%d (layer %d)" % (v.get("n") or 0, int(QUANTILE * 100), v.get("level") or 0)
        if b == "sparse":
            return "only %d similar tasks, took the max (layer %d)" % (v.get("n") or 0, v.get("level") or 0)
        return "no similar tasks; took the max any task spent on this meter (%d tasks)" % (v.get("n") or 0)
    texts = {w: one(v) for w, v in per.items()}
    if len(set(texts.values())) == 1:
        out = next(iter(texts.values()))
    else:
        out = ";".join("%s:%s" % (w, t) for w, t in sorted(texts.items()))
    fac = est.get("factor")
    if fac:
        out += "; calibration correction ×%.2f (%s, %d tasks)" % (fac["value"], fac["key"], fac["n"])
    if est.get("plan_assumed"):
        out += "; some accounts have no registered plan or the window multiplier is unpublished; cross-account scaled at 1x"
    return out


# ───────────────────────── enough? ─────────────────────────
def enough(readings: Mapping, need: Mapping, *, windows: Sequence[str], dur: Optional[float],
           reserved: Optional[Mapping] = None, now: float) -> dict:
    """-> `{"ok": True | False | None, "why", "until"}`. Pure; method in spec §3. **Every window of this meter is checked** (`windows`):
    - any window **known to be insufficient** -> False (even if other windows are unreadable): windows with an estimate use §3's uniform-rate rule; without an estimate (no history) only "already full" counts;
    - otherwise, a window with an estimate but unreadable readings -> None (undecidable);
    - otherwise True. Windows with neither estimate nor reading are not judged (no history, decision D2). `until` = when all blocking windows have reset (remaining after reset = cap)."""
    reserved = reserved or {}
    whys, untils, unknown = [], [], []
    for w in windows:
        r = (readings or {}).get(w)
        used = _num(r.get("used")) if isinstance(r, Mapping) else None
        cap = _num(r.get("max")) if isinstance(r, Mapping) else None
        nd = _num((need or {}).get(w))
        if used is None or cap is None:
            if nd is not None:
                unknown.append(w)
            continue
        ra = _num(r.get("resets_at"))
        res = float(_num(reserved.get(w)) or 0.0)
        rem = cap - used - res
        # the cap is the account's reserve line (lowered by `pool._enough` via `reserve.cap`; readings carry `reserve`) -> say so in the reason; never let "at reserve line" read as "exhausted"
        line = _num(r.get("reserve"))
        tag = " (capped at reserve line %g%%)" % line if line is not None else ""
        if nd is None:
            if rem <= 0:
                whys.append(("%s at reserve line %g%% (used %.0f%%, in flight %.0f%%)" % (w, line, used, res)) if line is not None
                            else "%s fully used (%.0f%%, in flight %.0f%%)" % (w, used, res))
                untils.append(ra if ra is not None and ra > now else None)
            continue
        frac = 1.0
        if ra is not None and dur and dur > 0:
            frac = max(0.0, min(1.0, (ra - now) / float(dur)))
        front = nd * frac
        if rem < front or nd - front > cap:
            whys.append("%s has %.0f%% left%s (in flight %.0f%%), estimate needs %.0f%%" % (w, max(rem, 0.0), tag, res, nd))
            untils.append(ra if ra is not None and ra > now and nd <= cap else None)
    if whys:
        known = [u for u in untils if u is not None]
        return {"ok": False, "why": ";".join(whys),
                "until": max(known) if known and len(known) == len(untils) else None}
    if unknown:
        return {"ok": None, "why": "window %s readings unreadable" % ",".join(unknown), "until": None}
    return {"ok": True, "why": "", "until": None}


# ───────────────────────── in-flight tickets ─────────────────────────
def open_tickets(st: Mapping, *, now: float) -> Dict[str, dict]:
    return {k: v for k, v in ((st.get("tickets") or {}) if isinstance(st, Mapping) else {}).items()
            if isinstance(v, Mapping) and now - float(_num(v.get("start")) or 0.0) < TICKET_TTL_S}


def reserved(st: Mapping, account: str, meter: str, *, now: float, exclude: str = "") -> Dict[str, float]:
    """Sum of other in-flight tickets' estimates on the same account and meter (expired ones excluded). Pure."""
    out: Dict[str, float] = {}
    for k, t in open_tickets(st, now=now).items():
        if k == exclude or t.get("account") != account or t.get("meter") != meter:
            continue
        for w, v in (t.get("need") or {}).items():
            if _num(v) is not None:
                out[w] = out.get(w, 0.0) + float(v)
    return out


def settled_keep(account: str) -> float:
    """Max local retention for a finished spend (keys whose mirror sees spend = `SETTLED_KEEP_S`, others = `SETTLED_KEEP_UNMIRRORED_S`)."""
    return SETTLED_KEEP_S if account in SPEND_IN_MIRROR else SETTLED_KEEP_UNMIRRORED_S


def reserved_usd(st: Mapping, account: str, *, now: float, exclude: str = "",
                 synced_at: Optional[float] = None, reported_at: Optional[float] = None) -> float:
    """Dollars on the same paid key not yet reflected in the credit mirror (pure): reserved by other in-flight tickets (`usd_hold` set by `pool._give`; expired excluded) +
    finished but not yet deducted in the mirror (`settled`: the amount `record_close` recorded). When it counts as "deducted":
    - keys whose mirror sees spend (`SPEND_IN_MIRROR`): mirror sync time `synced_at` is later than it;
    - keys whose mirror can't (codex / agy; spend never enters the ledger): the key's next balance report `reported_at` is later than it (a mirror sync doesn't count: the mirror never has this spend);
    time unknown -> everything within the retention period (`settled_keep`) counts. Treating money as returned the moment a ticket closes = same credit handed out twice (review round 2 must 5)."""
    held = sum(float(_num(t.get("usd_hold")) or 0.0) for k, t in open_tickets(st, now=now).items()
               if k != exclude and t.get("account") == account)
    since = _num(synced_at) if account in SPEND_IN_MIRROR else _num(reported_at)
    keep = settled_keep(account)
    for x in (st.get("settled") or []) if isinstance(st, Mapping) else ():
        at = _num(x.get("at")) if isinstance(x, Mapping) else None
        if at is None or x.get("account") != account or now - at >= keep or (since is not None and at <= since):
            continue
        held += float(_num(x.get("usd")) or 0.0)
    return round(held, 6)


def new_ticket_id() -> str:
    return uuid.uuid4().hex[:16]


def record_open(ticket: Mapping, *, path: Optional[str] = None, now: float,
                check: Optional[Callable[[Mapping], bool]] = None) -> bool:
    """Record a ticket in the in-flight ledger (tickets must not contain tokens / keys: callers pass only account id, readings, estimate, task fields).
    `check(st)`: re-check enough-ness against current in-flight tickets **under the same lock** (when two processes pick the same account, the later one loses here); False -> not recorded, returns False."""
    def _f(st):
        st["tickets"] = {k: v for k, v in open_tickets(st, now=now).items()}
        if check is not None and not check(st):
            return False
        others = 0
        for t in st["tickets"].values():
            if t.get("account") == ticket.get("account"):
                others += 1
                t["overlap"] = int(t.get("overlap") or 0) + 1      # the later ticket also marks the earlier one as concurrent (review #23)
        st["tickets"][ticket["id"]] = dict(ticket, overlap=others)
        return True
    return bool(update(_f, path=path))


def get_ticket(ticket_id: str, *, path: Optional[str] = None) -> Optional[dict]:
    t = (load(path).get("tickets") or {}).get(ticket_id)
    return dict(t) if isinstance(t, Mapping) else None


def record_close(ticket_id: str, *, outcome: str, after: Optional[Mapping], until: Optional[float],
                 path: Optional[str] = None, now: float, usage: Optional[Mapping] = None,
                 cost_usd: Optional[float] = None) -> Optional[dict]:
    """Close a ticket; `ok` / `limited` record a sample (`limited` = truncated: max of before/after delta and the limit-hit window's lower bound) -> that sample (not recorded -> None).
    `usage` = tokens actually spent in this segment (`plans.TOKEN_KINDS`; misspelled keys -> ValueError, ticket stays open); `cost_usd` = money actually spent by a paid key in this segment
    (read by the caller from output; recorded as the sample's `cost_usd` and used for credit settlement, NOT into `usd`: `usd` is always API-equivalent dollars via `plans.usd`;
    token-basis estimation only uses that, #3). No window computable, no tokens and no spend -> not recorded (empty samples would turn "no history" into "undecidable")."""
    from model_accounts import plans as PL  # noqa: PLC0415
    tokens = PL.tokens_of(usage)
    box: Dict[str, Optional[dict]] = {"s": None}

    money = _num(cost_usd)
    money = money if money is not None and money >= 0 else None

    def _f(st):
        t = (st.get("tickets") or {}).pop(ticket_id, None)
        st["tickets"] = open_tickets(st, now=now)          # also prune expired tickets
        st["settled"] = [x for x in st.get("settled") or [] if isinstance(x, Mapping)
                         and now - float(_num(x.get("at")) or 0.0) < settled_keep(str(x.get("account") or ""))]
        if isinstance(t, Mapping) and _num(t.get("usd_hold")) is not None:
            # paid ticket gated on money: this spend stays held until the credit mirror syncs (record actual spend if known, else the reserved amount; regardless of outcome, spent is spent)
            st["settled"].append({"account": t.get("account"), "at": now,
                                  "usd": money if money is not None else float(t["usd_hold"])})
        if not isinstance(t, Mapping) or outcome not in ("ok", "limited"):
            return
        metered = t.get("meter") in METERS
        if not metered and not tokens and money is None:
            return
        d = delta(t.get("before") or {}, after or {}) if metered else {}
        if metered and outcome == "limited":
            for w, v in censored_floor(t.get("before") or {}, until=until).items():
                d[w] = max(d.get(w, 0.0), v)
        if not d and not tokens and money is None:
            return                     # no window computable (unreadable after the run / all reset mid-run) and no tokens: do not record an empty sample
        others = sum(1 for k, x in (st.get("tickets") or {}).items() if x.get("account") == t.get("account"))
        task = t.get("task") or {}
        s = {"ticket": ticket_id, "task": task.get("id") or "", "site": task.get("site") or "",
             "category": task.get("category") or "", "size": task.get("size") or "", "meter": t.get("meter"),
             "model": t.get("model") or "", "effort": t.get("effort") or "", "account": t.get("account") or "",
             "plan": PL.plan_of(str(t.get("account") or "")) or "", "start": t.get("start"), "end": now, "delta": d,
             "outcome": outcome, "overlap": max(int(t.get("overlap") or 0), others), "tokens": tokens,
             "usd": PL.usd(str(t.get("model") or ""), tokens), "usd_kind": "api-equivalent",
             "cost_usd": round(money, 6) if money is not None else None}
        if isinstance(t.get("est"), Mapping):
            s["est"] = dict(t["est"])
        st.setdefault("samples", []).append(s)
        box["s"] = s
    update(_f, path=path)
    s = box["s"]
    if s is not None:
        from model_accounts import ledger as L  # noqa: PLC0415
        L.shadow(lambda: [L.event_rec("task.cost", at=now, caller="pool.finish", account=s["account"],
                                      detail={k: s.get(k) for k in SHADOW_KEYS})])
    return s


#: Sample fields shadow-written to ledger event `task.cost` (daily calibration can aggregate all machines' samples from the ledger: `model-accounts task calibrate --from-ledger`).
SHADOW_KEYS = ("ticket", "task", "site", "category", "size", "meter", "model", "effort", "plan", "start", "end", "delta",
               "outcome", "overlap", "tokens", "usd", "usd_kind", "cost_usd", "est")
#: The two seed row shapes (`import_seed`; spec `docs/design/pick-calibration.md` §5).
SEED_KINDS = ("task", "rate")
_SEED_TASK_KEYS = ("site", "category", "meter", "model", "effort", "account", "start", "end")


class _SeedBad(ValueError):
    """Reason a seed row is bad (field names and rules only, never caller-supplied values: iron rule 9)."""


def _seed_str(r: Mapping, k: str) -> str:
    v = r.get(k)
    if not isinstance(v, str) or not v.strip():
        raise _SeedBad("%s must be a non-empty string" % k)
    return v


def _seed_nonneg(r: Mapping, k: str, *, required: bool) -> Optional[float]:
    v = r.get(k)
    if v is None and not required:
        return None
    n = _num(v)
    if n is None or n < 0:
        raise _SeedBad("%s must be a finite number >= 0" % k)
    return n


def _seed_rec(r: Mapping, kind: str, uid: str, source: str) -> dict:
    """One seed row -> record to store in the in-flight ledger (bad -> `_SeedBad`). Each field's type is validated (one bad row in the ledger = every later pick raises)."""
    from model_accounts import plans as PL  # noqa: PLC0415
    if kind == "rate":
        rec = {"uid": uid, "seed": source, "account": _seed_str(r, "account"), "window": _seed_str(r, "window"),
               "pct": _seed_nonneg(r, "pct", required=True), "usd": _seed_nonneg(r, "usd", required=True)}
        if not rec["usd"]:
            raise _SeedBad("usd must be > 0")
        return rec
    rec = {k: _seed_str(r, k) for k in _SEED_TASK_KEYS if k not in ("start", "end")}
    if rec["meter"] not in METERS and not rec["meter"].endswith("/paid"):
        raise _SeedBad("meter must be one of %s or <family>/paid" % " / ".join(METERS))
    if r.get("outcome") not in ("ok", "limited"):
        raise _SeedBad("outcome must be ok / limited")
    for k in ("start", "end"):
        rec[k] = _seed_nonneg(r, k, required=True)
    for k in ("size", "task"):
        if r.get(k) is not None and not isinstance(r.get(k), str):
            raise _SeedBad("%s must be a string" % k)
    if not isinstance(r.get("tokens") or {}, Mapping) or not isinstance(r.get("delta") or {}, Mapping):
        raise _SeedBad("tokens / delta must be objects")
    try:
        tokens = PL.tokens_of(r.get("tokens"))
    except ValueError as e:                # tokens_of's message never includes values
        raise _SeedBad(str(e)) from None
    d = {}
    for w, v in (r.get("delta") or {}).items():
        if not isinstance(w, str) or _num(v) is None or v < 0:
            raise _SeedBad("each delta entry must be \"window name -> finite number >= 0\"")
        d[w] = float(v)
    if not d and not tokens:
        raise _SeedBad("neither delta nor tokens present")
    usd = _seed_nonneg(r, "usd", required=False)
    overlap = _seed_nonneg(r, "overlap", required=False)
    rec.update(outcome=r["outcome"], uid=uid, seed=source, ticket="seed:" + uid, task=r.get("task") or "seed:" + uid,
               size=r.get("size") or "", delta=d, tokens=tokens, overlap=int(overlap or 0),
               plan=PL.plan_of(rec["account"]) or "",
               usd=usd if usd is not None else PL.usd(rec["model"], tokens), usd_kind="api-equivalent")
    return rec


def import_seed(rows: Sequence[Mapping], *, source: str, path: Optional[str] = None, dry_run: bool = False) -> dict:
    """Import historical seeds (D2: cold-start history computed from the dev-harness `account-quota` ledger x turn index) -> `{"task", "rate", "dup", "bad": [reasons...]}`.
    Each row must have `uid` (re-importing the same uid = skipped, idempotent) and `kind` (`SEED_KINDS`):
    - `task`: one finished task = one sample (`_SEED_TASK_KEYS` and `outcome` (ok / limited) required, no defaults; at least one of `delta` / `tokens`);
    - `rate`: a segment "this account's window rose by N points while spending M API-equivalent dollars" (`account` `window` `pct` `usd`).
    Bad rows go into `bad` one by one (never silently dropped; good rows are still imported; the caller checks `bad` to decide whether to fix and re-import)."""
    if not str(source or "").strip():
        raise ValueError("source is required (where this seed batch came from)")
    good: List[tuple] = []
    bad: List[str] = []
    for i, r in enumerate(rows or ()):
        if not isinstance(r, Mapping):
            bad.append("line %d is not an object" % (i + 1))
            continue
        if r.get("_bad"):
            bad.append(str(r["_bad"]))
            continue
        uid, kind = (r["uid"] if isinstance(r.get("uid"), str) else ""), r.get("kind")
        if not uid or kind not in SEED_KINDS:
            bad.append("line %d missing uid or kind not in %r" % (i + 1, SEED_KINDS))
            continue
        try:
            rec = _seed_rec(r, kind, uid, source)
        except _SeedBad as e:
            bad.append("line %d: %s" % (i + 1, e))
            continue
        except Exception as e:  # noqa: BLE001 -- never echo Python exception text (it would carry caller-supplied values verbatim, iron rule 9)
            bad.append("line %d: malformed (%s)" % (i + 1, type(e).__name__))
            continue
        good.append((kind, rec))
    out = {"task": 0, "rate": 0, "dup": 0, "bad": bad}

    def _f(st):
        seen = {str(x.get("uid")) for x in list(st.get("samples") or []) + list(st.get("rate_seeds") or [])
                if isinstance(x, Mapping) and x.get("uid")}
        for kind, rec in good:
            if rec["uid"] in seen:
                out["dup"] += 1
                continue
            seen.add(rec["uid"])
            st.setdefault("samples" if kind == "task" else "rate_seeds", []).append(rec)
            out[kind] += 1
    if dry_run:
        st0 = load(path)
        _f(st0)
    else:
        update(_f, path=path)
    return out
