# -*- coding: utf-8 -*-
"""model_accounts.taskcalib -- estimate self-learning: "estimated vs actually spent" per task, a daily calibration summary
md, and correction factors (design addendum 2026-12-06).

Spec `docs/design/pick-calibration.md` §6-§7 (area `pick`). Requirement (paraphrased): after a task finishes, check whether
the estimate made at the time matched the actual consumption; summarise daily whether estimates ran high or low and why,
as markdown; every later estimate must read it first (hard gate), so the estimator learns by itself.

- **Pairs** (`pairs`): in a finished task (assembled by `taskcost.units`), the first segment's ticket records the estimate
  at pick time (`est.raw` = the value **before** the correction factor), compared with the window percentage points the
  task actually spent (one ratio per window, the max = the bottleneck window) and with API-equivalent USD. Tasks truncated
  by hitting a limit only count as "at least" and are listed separately.
- **Attribution** (`TAGS`): each pair gets tags by deterministic rules (what the estimate was based on, whether there was
  concurrency, whether it was resumed across segments, whether the plan was assumed, whether the caller gave a size,
  whether it is a seed); the summary groups ratios by tag -- "why high / why low" is answered by numbers first; the
  narrative section (optional, `narrator`) only puts the numbers into words.
- **Correction factors** (`factors`): grouped per `FACTOR_LEVELS` from fine to coarse; groups with at least `MIN_PAIRS`
  tasks take the `taskcost.QUANTILE` quantile of their ratios, clamped to [`FACTOR_MIN`, `FACTOR_MAX`] -- the estimator
  already aims at that quantile, so an accurate estimator yields a factor of about 1; persistent underestimates -> factor
  > 1. The estimator reads it (`factor_for`); the ticket records `raw` before multiplication and the next calibration
  compares against `raw`, so it never drifts by compounding.
- **Output**: `write_summary(out_dir)` writes `calibration-<date>.md` + `calibration.json` (factors, name of the latest md,
  percentage points per USD); the estimator reads from the directory named by env `CALIB_DIR_ENV` (`load_factors`; not
  wired -> no multiplication, and the basis says "calibration not wired"). The hard gate is in `calibgate`.
"""
from __future__ import annotations

import json
import math
import os
import statistics
import time
from typing import Callable, Dict, List, Mapping, Optional, Sequence

CALIB_DIR_ENV = "MODEL_ACCOUNTS_CALIBRATION_DIR"
FACTORS_NAME = "calibration.json"
MD_PREFIX = "calibration-"
#: Minimum number of finished tasks in a group before it gets a correction factor.
MIN_PAIRS = 5
#: Bounds of the correction factor (one or two extreme tasks must not blow estimates up / down absurdly).
FACTOR_MIN = 0.25
FACTOR_MAX = 4.0
#: Max age of the calibration document (`generated_at` in `calibration.json`) that still counts: the server writes one
#: daily, 3 days without update = the scheduled calibration job stopped -> the estimator stops multiplying and the
#: read-the-summary gate blocks (#5; keeping old factors / summaries = self-learning silently stopped).
MAX_AGE_S = 3 * 86400
#: actual / estimate < OVER = overestimated; > UNDER = underestimated; in between = accurate.
OVER = 0.8
UNDER = 1.25
#: Correction factor grouping (fine to coarse; the first group with enough samples wins).
FACTOR_LEVELS = (("site", "category", "model", "effort"), ("model", "effort"), ())
#: The summary has one table per dimension.
DIMENSIONS = ("site", "category", "model", "effort", "plan", "meter")
#: Attribution tag -> one-line description (rules in `_tags`).
TAGS = {
    "no-history": "no history for this category at pick time (basis none); only \"already used up\" was blocked",
    "sparse": "too few samples of this kind; took the max of a handful",
    "meter-max": "no samples for this model x effort; took the max of any task on this meter (high)",
    "tokens": "estimated in tokens, then converted to window percentages",
    "overlap": "other tasks ran on the same account meanwhile: actual includes their usage (high)",
    "resumed": "resumed after hitting a limit; several segments stitched into one",
    "plan-assumed": "some account's plan unregistered or this window's multiple unpublished; converted at 1x",
    "no-size": "caller gave no size (S / M / L); estimated at a coarser level",
    "seed": "cold-start seed (imported history), not recorded by this package",
}


def _num(v) -> Optional[float]:
    """Finite number -> float; anything else (incl. NaN / inf) -> None (review M4)."""
    if isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(v):
        return float(v)
    return None


def _tags(u: Mapping) -> List[str]:
    est = u.get("est") or {}
    out = []
    per = est.get("windows") or {}
    bases = {str(v.get("basis")) for v in per.values()} if per else {str(est.get("basis") or "none")}
    for b, tag in (("none", "no-history"), ("sparse", "sparse"), ("meter-max", "meter-max"), ("tokens", "tokens")):
        if b in bases:
            out.append(tag)
    if int(_num(u.get("overlap")) or 0) > 0:
        out.append("overlap")
    if int(_num(u.get("segments")) or 1) > 1:
        out.append("resumed")
    if est.get("plan_assumed") or u.get("plan_assumed"):
        out.append("plan-assumed")
    if not u.get("size"):
        out.append("no-size")
    if u.get("seed"):
        out.append("seed")
    return out


def pairs(samples: Sequence[Mapping]) -> List[dict]:
    """Each task with an estimate -> `{...task fields, "ratio", "ratios", "ratio_usd", "raw", "actual", "complete", "tags",
    "end"}`. Pure function.
    `ratio` = the max over windows of "actual / estimate (before correction)" (no comparable window -> None); truncated
    tasks have `complete=False` (the ratio is only a lower bound).
    **A resumed tail is not paired** (review round 2, must 2): when a task hits a limit and resumes on another meter /
    model / effort, that tail's ticket records the estimate for the *whole* task while the actual covers only the rest ->
    comparing them would learn "underestimate" as "overestimate". So the truncated part (head) is paired as a lower bound
    as usual; the resumed parts after it (tails) are not paired, their USD is added back to the head (USD is additive
    across meters), and the head's USD ratio is complete only when the tails finished and no segment lacks tokens."""
    from model_accounts import plans as PL  # noqa: PLC0415
    from model_accounts import taskcost as TC  # noqa: PLC0415
    # actuals use the plan of the first segment's account (the ticket's estimate was made for it, #6); split by attempt
    # before grouping (dev-review v0.6.1 #5)
    us = TC.units(samples, head_plan=True, attempts=True)
    tails: Dict[int, List[dict]] = {}
    is_tail = set()
    by_task: Dict[str, List[int]] = {}
    for i, u in enumerate(us):
        if u["task"]:
            by_task.setdefault(u["task"], []).append(i)
    for idxs in by_task.values():
        idxs.sort(key=lambda i: (us[i]["start"], us[i]["end"]))
        head = None
        for i in idxs:
            if head is not None and us[i]["start"] >= us[head]["start"] and (
                    us[i]["meter"], us[i]["model"], us[i]["effort"]) != (us[head]["meter"], us[head]["model"], us[head]["effort"]):
                tails.setdefault(head, []).append(us[i])
                is_tail.add(i)
                if us[i]["complete"]:
                    head = None        # the resume finished: this task is closed; the same id running again = a new task
                continue
            head = i if not us[i]["complete"] else None
    out = []
    for i, u in enumerate(us):
        est = u.get("est")
        if i in is_tail or not isinstance(est, Mapping):
            continue
        raw = est.get("raw") if isinstance(est.get("raw"), Mapping) else (est.get("need") or {})
        ratios = {}
        for w, e in raw.items():
            ev, av = _num(e), _num(u["delta"].get(w))
            if ev is not None and ev > 0 and av is not None:
                ratios[w] = round(av / ev, 4)
        eu = _num(est.get("usd"))
        chain = [u] + tails.get(i, [])
        usd_all = sum(float(x["usd"]) for x in chain if _num(x.get("usd")) is not None)   # units already hold API-equivalent USD (`api_usd`)
        has_usd = any(_num(x.get("usd")) is not None for x in chain)
        usd_complete = bool(chain[-1]["complete"]) and not any(x.get("usd_partial") or _num(x.get("usd")) is None
                                                               for x in chain)
        ratio_usd = round(usd_all / eu, 4) if eu and eu > 0 and has_usd else None
        # windows that were actually spent but not covered by the estimate (missing or 0): listed separately even when
        # other windows have ratios (never hidden behind them, review round 2 #21)
        spent = any((_num(v) or 0.0) > 0 and not (_num(raw.get(w)) or 0.0) > 0 for w, v in u["delta"].items())
        out.append({"task": u["task"], "site": u["site"], "category": u["category"], "size": u["size"],
                    "model": u["model"], "effort": u["effort"], "meter": u["meter"], "account": u["account"],
                    "plan": PL.plan_of(u["account"]) or "(unregistered)", "raw": dict(raw), "actual": dict(u["delta"]),
                    "usd_est": eu, "usd": round(usd_all, 6) if has_usd else None, "ratios": ratios,
                    "ratio": max(ratios.values()) if ratios else None, "ratio_usd": ratio_usd,
                    "complete": bool(u["complete"]), "usd_complete": usd_complete,
                    "tags": _tags(u) + (["resumed"] if tails.get(i) and "resumed" not in _tags(u) else []),
                    "basis": est.get("basis") or "none", "zero_est": spent,
                    "end": u["end"]})
    return out


def _key(keys: Sequence[str], row: Mapping) -> str:
    return "|".join("%s=%s" % (k, row.get(k) or "") for k in keys) or "*"


def _clamp(v: float) -> float:
    return round(max(FACTOR_MIN, min(FACTOR_MAX, v)), 4)


def factors(prs: Sequence[Mapping], *, field: str = "ratio") -> Dict[str, dict]:
    """Pairs -> correction factor table `{group key: {"factor", "n", "median"}}` (`field` = `ratio` window percentages /
    `ratio_usd` USD). Pure function.
    Uses finished tasks + truncated tasks whose lower-bound ratio is already > 1 (the true ratio can only be larger:
    counting the lower bound is conservative, and never drops the strongest "underestimate" signal, review #21)."""
    from model_accounts import taskcost as TC  # noqa: PLC0415
    out: Dict[str, dict] = {}
    for keys in FACTOR_LEVELS:
        groups: Dict[str, List[float]] = {}
        for p in prs:
            v = _num(p.get(field))
            done = p.get("usd_complete", p.get("complete")) if field == "ratio_usd" else p.get("complete")
            if v is not None and (done or v > 1.0):
                groups.setdefault(_key(keys, p), []).append(v)
        for k, vs in groups.items():
            if len(vs) >= MIN_PAIRS:
                out[k] = {"factor": _clamp(TC._quantile(vs, TC.QUANTILE)), "n": len(vs),
                          "median": round(statistics.median(vs), 4)}
    return out


def factor_for(doc: Optional[Mapping], *, site: str, category: str, model: str, effort: str,
               field: str = "factors") -> Optional[dict]:
    """How much this task should be multiplied by according to the factor document (result of `load_factors`) ->
    `{"value", "key", "n"}`; no group with enough samples / not wired -> None. Pure function."""
    table = (doc or {}).get(field) if isinstance(doc, Mapping) else None
    if not isinstance(table, Mapping):
        return None
    row = {"site": site or "", "category": category or "", "model": model or "", "effort": effort or ""}
    for keys in FACTOR_LEVELS:
        k = _key(keys, row)
        hit = table.get(k)
        if isinstance(hit, Mapping) and _num(hit.get("factor")) is not None and hit["factor"] > 0:
            # the file is written elsewhere: clamp back to [FACTOR_MIN, FACTOR_MAX] (a hand-edited / corrupt cell must not
            # scale estimates absurdly, review #37)
            return {"value": _clamp(float(hit["factor"])), "key": k, "n": int(_num(hit.get("n")) or 0)}
    return None


def calib_dir(env: Optional[Mapping[str, str]] = None) -> str:
    env = os.environ if env is None else env
    v = str(env.get(CALIB_DIR_ENV) or "").strip()
    return os.path.abspath(os.path.expanduser(v)) if v else ""


def stale_reason(doc: Optional[Mapping], *, now: float) -> str:
    """Calibration document too old / no generation time -> reason; fresh -> "". A generation time in the future (clock
    skew) counts as fresh. Pure function."""
    ga = _num((doc or {}).get("generated_at")) if isinstance(doc, Mapping) else None
    if ga is None:
        return "%s has no generation time (generated_at)" % FACTORS_NAME
    if now - ga > MAX_AGE_S:
        return "the latest one was generated %.1f days ago (%s; limit %d days)" % (
            (now - ga) / 86400.0, (doc or {}).get("day") or "?", MAX_AGE_S // 86400)
    return ""


def read_index(d: str) -> Optional[dict]:
    """`FACTORS_NAME` in the calibration directory (unreadable / not an object -> None)."""
    try:
        with open(os.path.join(d, FACTORS_NAME), encoding="utf-8") as fh:
            doc = json.load(fh)
    except (OSError, ValueError):
        return None
    return doc if isinstance(doc, dict) else None


def load_factors(env: Optional[Mapping[str, str]] = None, *, now: Optional[float] = None) -> tuple:
    """-> `(document | None, note)`: env `CALIB_DIR_ENV` unset -> not wired; no `FACTORS_NAME` in the directory yet -> never
    summarised; unparseable -> the note says why; too old (`stale_reason`) -> no multiplication, the note says "stale".
    Never raises (no factors = no multiplication; estimation proceeds and the basis says so)."""
    d = calib_dir(env)
    if not d:
        return None, "calibration directory not wired (env %s unset)" % CALIB_DIR_ENV
    p = os.path.join(d, FACTORS_NAME)
    try:
        with open(p, encoding="utf-8") as fh:
            doc = json.load(fh)
    except FileNotFoundError:
        return None, "no %s in the calibration directory yet (never summarised)" % FACTORS_NAME
    except (OSError, ValueError) as e:
        return None, "cannot read %s (%s)" % (p, type(e).__name__)
    if not isinstance(doc, dict):
        return None, "%s: top level is not an object" % p
    old = stale_reason(doc, now=time.time() if now is None else now)
    if old:
        return None, "calibration stale, not applied: %s (has the scheduled calibration job stopped?)" % old
    return doc, "calibration %s" % (doc.get("day") or "?")


def latest_md_state(d: str) -> tuple:
    """Latest summary in the calibration directory -> one of three states `(state, path or reason)` (review M2: "broken" is
    never merged into "none yet"): `("ok", absolute path)` / `("none", reason)` = never summarised (no `calibration.json`
    and no summary md) / `("broken", reason)` = index present but unparseable, missing the md name, pointing to a missing
    md, or summary mds present while the index is gone."""
    state, v, _doc = latest(d)
    return state, v


def latest(d: str) -> tuple:
    """Like `latest_md_state`, plus the index document from **the same** read (only in the `ok` state, else None) --
    freshness must be judged with it; do not read again (if calibrate replaced it in between, the new index's generation
    time would vouch for the old summary, dev-review v0.6.1 #17)."""
    jp = os.path.join(d, FACTORS_NAME)
    try:
        with open(jp, encoding="utf-8") as fh:
            doc = json.load(fh)
    except FileNotFoundError:
        try:
            mds = [n for n in os.listdir(d) if n.startswith(MD_PREFIX) and n.endswith(".md")]
        except OSError as e:
            return "broken", "cannot list %s (%s)" % (d, type(e).__name__), None
        if mds:                        # summaries present, index gone (deleted / not synced): never "not summarised yet"
            return "broken", "%s has %d summaries but no %s" % (d, len(mds), FACTORS_NAME), None
        return "none", "%s has no %s yet (never summarised)" % (d, FACTORS_NAME), None
    except (OSError, ValueError) as e:
        return "broken", "cannot read %s (%s)" % (jp, type(e).__name__), None
    name = doc.get("md") if isinstance(doc, dict) else None
    if not isinstance(name, str) or not name.strip():
        return "broken", "%s does not name the latest summary (md)" % jp, None
    p = os.path.join(d, os.path.basename(name))
    if not os.path.isfile(p):
        return "broken", "%s points to %s, which is missing" % (jp, p), None
    return "ok", p, doc


def latest_md(d: str) -> Optional[str]:
    """Absolute path of the latest summary (not `ok` -> None; use `latest_md_state` to tell "none yet" from "broken")."""
    state, v = latest_md_state(d)
    return v if state == "ok" else None


# ───────────────────────── summary ─────────────────────────
def _stats(vs: Sequence[float]) -> dict:
    from model_accounts import taskcost as TC  # noqa: PLC0415
    if not vs:
        return {"n": 0}
    return {"n": len(vs), "median": round(statistics.median(vs), 3), "p": round(TC._quantile(vs, TC.QUANTILE), 3),
            "over": sum(1 for v in vs if v < OVER), "ok": sum(1 for v in vs if OVER <= v <= UNDER),
            "under": sum(1 for v in vs if v > UNDER)}


def summarize(samples: Sequence[Mapping], *, now: float, rate_seeds: Sequence[Mapping] = (),
              since: Optional[float] = None) -> dict:
    """-> summary (pure function): `recent` = ratio statistics of tasks finished after `since` (default: the last day),
    grouped by dimension / attribution tag, with representative samples; `factors` / `usd_factors` = correction factors
    from all samples; `rates` = percentage points per USD."""
    from model_accounts import taskcost as TC  # noqa: PLC0415
    since = now - 86400 if since is None else since
    allp = pairs(samples)
    recent = [p for p in allp if p["end"] >= since]
    done = [p for p in recent if p["complete"] and p["ratio"] is not None]
    by_dim = {}
    for dim in DIMENSIONS:
        g: Dict[str, List[float]] = {}
        for p in done:
            g.setdefault(str(p.get(dim) or "(empty)"), []).append(p["ratio"])
        by_dim[dim] = {k: _stats(v) for k, v in sorted(g.items())}
    by_tag: Dict[str, dict] = {}
    for t in TAGS:
        vs = [p["ratio"] for p in done if t in p["tags"]]
        if vs:
            by_tag[t] = _stats(vs)
    worst_over = sorted(done, key=lambda p: p["ratio"])[:3]
    worst_under = sorted(done, key=lambda p: -p["ratio"])[:3]
    no_est = sum(1 for s in samples or () if isinstance(s, Mapping) and _num(s.get("end")) is not None
                 and float(s["end"]) >= since and not isinstance(s.get("est"), Mapping))
    return {"now": now, "since": since, "recent_n": len(recent), "done_n": len(done),
            "censored": [p for p in recent if not p["complete"]][:10],
            "censored_n": sum(1 for p in recent if not p["complete"]), "no_est_n": no_est,
            "zero_est": [p for p in recent if p.get("zero_est")][:10],
            "zero_est_n": sum(1 for p in recent if p.get("zero_est")),
            "overall": _stats([p["ratio"] for p in done]),
            "usd": _stats([p["ratio_usd"] for p in recent if p.get("usd_complete") and p["ratio_usd"] is not None]),
            "by_dim": by_dim, "by_tag": by_tag, "worst_over": worst_over, "worst_under": worst_under,
            "factors": factors(allp), "usd_factors": factors(allp, field="ratio_usd"),
            "rates": TC.rates(samples, rate_seeds)}


def _row(name: str, st: Mapping) -> str:
    if not st.get("n"):
        return "| %s | 0 | — | — | — | — | — |" % name
    return "| %s | %d | %.2f | %.2f | %d | %d | %d |" % (name.replace("|", "\\|"), st["n"], st["median"], st["p"],
                                                         st["over"], st["ok"], st["under"])


def _one(p: Mapping) -> str:
    return "- `%s` %s / %s / %s %s (%s): estimated %s -> actual %s, ratio %.2f; tags %s" % (
        p.get("task") or "?", p.get("site"), p.get("category"), p.get("model"), p.get("effort"), p.get("plan"),
        json.dumps(p.get("raw"), ensure_ascii=False), json.dumps(p.get("actual"), ensure_ascii=False),
        p.get("ratio") or 0.0, ", ".join(p.get("tags") or []) or "none")


def render_md(sm: Mapping, *, day: str, narrative: str = "") -> str:
    """Summary -> markdown (for agents: any agent that estimates task size / quota reads the latest one first; hard gate
    `calibgate`)."""
    from model_accounts import taskcost as TC  # noqa: PLC0415
    hdr = "| Group | Tasks | Median actual/est | P%d | Over (<%.2f) | Accurate | Under (>%.2f) |" % (int(TC.QUANTILE * 100), OVER, UNDER)
    sep = "|---|---|---|---|---|---|---|"
    L = ["# Estimate calibration summary %s" % day, "",
         "> Generated by `model-accounts task calibrate` (`model_accounts.taskcalib`; every number is computed by code; "
         "spec `docs/design/pick-calibration.md`).",
         "> Ratio = actual / estimate (the estimate is the pick-time value **before** the correction factor; window "
         "percentages use the bottleneck window). < %.2f = overestimated, > %.2f = underestimated." % (OVER, UNDER),
         "> **Read this whole file before estimating task size / quota**: see whether your category has recently been "
         "over- or under-estimated and why, then estimate.", "",
         "## 1. Overview (finished after %s)" % time.strftime("%Y-%m-%d %H:%M", time.localtime(sm["since"])), "",
         "- %d finished, %d with a comparable estimate; %d truncated by a limit (only \"at least\" is known, a strong "
         "underestimate signal); segments with no estimate at pick time (no history): %d."
         % (sm["recent_n"], sm["done_n"], sm["censored_n"], sm["no_est_n"]),
         "- Estimated 0 (or window not estimated) but actually spent: %d (ratio undefined, not in the table above, but "
         "they are underestimates: see §4)." % sm.get("zero_est_n", 0), ""]
    L += [hdr, sep, _row("all (window %)", sm["overall"]), _row("all (API-equivalent USD)", sm["usd"]), ""]
    o = sm["overall"]
    if o.get("n"):
        verdict = "overestimated" if o["median"] < OVER else ("underestimated" if o["median"] > UNDER else "roughly accurate")
        L += ["Verdict: median ratio %.2f -> **%s**." % (o["median"], verdict), ""]
    else:
        L += ["Verdict: no comparable tasks in this period (not enough samples, no conclusion).", ""]
    L += ["## 2. By dimension", ""]
    for dim in DIMENSIONS:
        rows = sm["by_dim"].get(dim) or {}
        if rows:
            L += ["### %s" % dim, "", hdr, sep] + [_row(k, v) for k, v in rows.items()] + [""]
    L += ["## 3. Why high / why low (attribution tags)", "", hdr, sep]
    L += [_row("%s: %s" % (t, TAGS[t]), v) for t, v in sm["by_tag"].items()] or ["| (none) | 0 | — | — | — | — | — |"]
    L += ["", "## 4. Representative samples", "", "Most overestimated:"] + ([_one(p) for p in sm["worst_over"]] or ["- (none)"])
    L += ["", "Most underestimated:"] + ([_one(p) for p in sm["worst_under"]] or ["- (none)"])
    if sm.get("zero_est"):
        L += ["", "Estimated 0 but actually spent (windows the estimate did not cover):"] + [_one(dict(p, ratio=0.0)) for p in sm["zero_est"]]
    if sm["censored"]:
        L += ["", "Truncated by a limit (spent at least this much):"] + [_one(dict(p, ratio=p["ratio"] or 0.0)) for p in sm["censored"]]
    L += ["", "## 5. Correction factors (all samples; this is the table the estimator multiplies by, `calibration.json`)", "",
          "Factor = the group's P%d ratio (the estimator aims at \"most tasks fit\", so a quantile rather than the median): "
          "factor > 1 = this group keeps being underestimated, and the estimator scales it up. Truncated tasks whose "
          "lower-bound ratio is already > 1 are counted at the lower bound." % int(TC.QUANTILE * 100), "",
          "| Group | Tasks | Median | Factor |", "|---|---|---|---|"]
    L += ["| %s | %d | %.2f | %.2f |" % (k.replace("|", "\\|"), v["n"], v["median"], v["factor"])
          for k, v in sorted(sm["factors"].items())] or ["| (no group with %d tasks yet) | — | — | — |" % MIN_PAIRS]
    L += ["", "## 6. Window percentage points per 1 USD of API-equivalent usage (self-calibrated; token conversion)", "",
          "| Account or plan · window | Segments | Points per USD | Total USD |", "|---|---|---|---|"]
    L += ["| %s | %d | %.4f | %.2f |" % (k.replace("|", " · "), v["n"], v["k"], v["usd"]) for k, v in sorted(sm["rates"].items())] \
        or ["| (no samples with tokens yet) | — | — | — |"]
    L += ["", "## 7. Narrative", "", narrative.strip() or "(no narrative: `--narrator-cmd` not configured, or it failed -- the "
                                                          "numbers above are still valid)", ""]
    return "\n".join(L)


def write_summary(out_dir: str, samples: Sequence[Mapping], *, now: float, rate_seeds: Sequence[Mapping] = (),
                  narrator: Optional[Callable[[str], str]] = None) -> dict:
    """Write `calibration-<local date>.md` and `calibration.json` (atomic) -> `{"md", "json", "day", "narrative", "done_n"}`
    (`narrative` = narrative status "yes / not configured / not generated (reason)").
    `narrator(md body) -> narrative` (a local model is recommended; raises / returns empty -> the narrative section says
    "not generated" + reason; a failed narrative never prevents the summary)."""
    from model_accounts._internal import atomicio  # noqa: PLC0415
    if not str(out_dir or "").strip():
        raise ValueError("out_dir is required (where the summary goes: somewhere every caller can read)")
    os.makedirs(out_dir, exist_ok=True)
    day = time.strftime("%Y-%m-%d", time.localtime(now))
    sm = summarize(samples, now=now, rate_seeds=rate_seeds)
    md = render_md(sm, day=day)
    note, narrated = "", "not configured"
    if narrator is not None:
        try:
            note = str(narrator(md) or "").strip()
            narrated = "yes" if note else "not generated (empty reply)"
            note = note or "(narrative not generated: narrator returned empty)"
        except Exception as e:  # noqa: BLE001
            note = "(narrative not generated: %s)" % type(e).__name__
            narrated = "not generated (%s)" % type(e).__name__
        md = render_md(sm, day=day, narrative=note)
    name = "%s%s.md" % (MD_PREFIX, day)
    mdp = os.path.join(out_dir, name)
    atomicio.write_text_atomic(mdp, md)
    doc = {"generated_at": now, "day": day, "md": name, "factors": sm["factors"], "usd_factors": sm["usd_factors"],
           "rates": sm["rates"], "done_n": sm["done_n"]}
    jp = os.path.join(out_dir, FACTORS_NAME)
    atomicio.write_json_atomic(jp, doc, indent=1)
    return {"md": mdp, "json": jp, "day": day, "narrative": narrated, "done_n": sm["done_n"]}
