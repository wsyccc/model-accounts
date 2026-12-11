# -*- coding: utf-8 -*-
"""model_accounts.pool -- the pool's **single entry point** for callers (the names from dev-harness design
`docs/design/model-accounts.md` §4.1).

Design doc `docs/design/pick.md` (area `pick`). This module only **forwards**; all rules live in the per-family modules
(⛔ don't add decisions here):

    from model_accounts import pool
    c = pool.pick("claude", caller="gideon/runner", model="claude-opus-5-5", allow_paid=True,
                  token_source="store", config_dir="/…/claude-home/dispatch")      # → Choice / Wait(claudepool)
    pool.report(c, pool.classify_output(output_tail, rc=rc, is_error=is_error, account=c.account))
    pool.report(c, pool.classify_session(pool.classify_transcript(transcript_path)))  # long sessions: judge from the transcript tail
    pool.write_env_file(c, path)                                                    # the new env is handed over only via a 0600 file
    pool.carry_session(old_config_dir=…, new_config_dir=…, cwd=…, session_id=…)    # on failover, carry the transcript along

Families (`FAMILIES`): `claude` -> `claudepool`; `codex` -> `codexpool`; `agy` -> `agypool` (parameters: each module's `pick`).

**Per-task picking** (v0.5.0, design doc `docs/design/pick.md`; decisions n1 / n2 / n3 of 2026-12-06): the tool provides a
"model + reasoning effort" order (`modelorder`) + a `Task`; `pick_for` switches accounts within each model and judges whether the
remaining quota is enough to finish (`taskcost`) -> `Ticket` / `Wait` / `Undefined` / `External`; afterwards `finish` (report +
record a sample). This module only orchestrates: failover rules live in the family modules, "enough" lives in `taskcost`.
"""
from __future__ import annotations

from typing import Any, Mapping, Optional

FAMILIES = ("claude", "codex", "agy")


def _mod(family: str):
    if family == "claude":
        from model_accounts import claudepool as M  # noqa: PLC0415
    elif family == "codex":
        from model_accounts import codexpool as M  # noqa: PLC0415
    elif family == "agy":
        from model_accounts import agypool as M  # noqa: PLC0415
    else:
        raise ValueError("family %r is not in %r" % (family, FAMILIES))
    return M


def family_of(account: str) -> str:
    """Account id -> family (`claude:…` / `claude-api:…` -> claude; `codex:…` / `codex-api:…` -> codex; `agy:…` / `agy-api:…`
    -> agy).
    ⚠ When `agy:google` comes back as the Claude family's agy cell, `report` routes it by the Choice's module, not by this."""
    head = str(account or "").split(":", 1)[0]
    fam = head[:-4] if head.endswith("-api") else head
    if fam not in FAMILIES:
        raise ValueError("cannot tell which family account id %r belongs to" % (account,))
    return fam


def pick(family: str, **kw: Any):
    """Pick an account -> that family's `Choice` / `Wait` (arguments passed through to `<family>pool.pick`)."""
    return _mod(family).pick(**kw)


def report(choice: Any, outcome: Any, **kw: Any) -> dict:
    """Report the result of running the account handed out by `pick`. `choice` = what `pick` returned (or an account id string);
    `outcome` = an outcome word or a full `classify_*` verdict.
    The `token_fp` / `key_sha` carried on the Choice are passed along automatically (⛔ a late failure must not be recorded
    against whatever credential is current "now")."""
    from model_accounts import claudepool as CP  # noqa: PLC0415
    if isinstance(choice, CP.Choice):
        kw.setdefault("token_fp", choice.token_fp)
        kw.setdefault("key_sha", choice.key_sha)
        return CP.report(choice.account, outcome, **kw)
    account = getattr(choice, "account", choice)
    key_sha = getattr(choice, "key_sha", "")
    fam = family_of(str(account))
    if fam == "claude":
        return CP.report(str(account), outcome, **kw)
    oc = outcome.get("outcome") if isinstance(outcome, Mapping) else outcome
    if oc in ("transient", "failed"):
        return {"account": account, "outcome": oc, "action": "none", "until": None}
    if key_sha:
        kw.setdefault("key_sha", key_sha)
    return _mod(fam).report(str(account), oc, **kw)


def classify_output(text: str, *, rc=None, is_error: bool = False, account: str = "") -> dict:
    """Output of one claude call -> verdict (`claudepool.classify_output`)."""
    from model_accounts import claudepool as CP  # noqa: PLC0415
    return CP.classify_output(text, rc=rc, is_error=is_error, account=account)


def classify_transcript(path: str, *, now=None):
    """Session transcript -> which state it stopped in and when it recovers (`sessionstate.session_state`; the merged version of
    dev-harness and Gideon `dev/quota.py`)."""
    from model_accounts import sessionstate as S  # noqa: PLC0415
    return S.session_state(path, now=now)


def classify_session(state) -> dict:
    """A `classify_transcript` verdict -> a verdict `report` accepts (`claudepool.classify_session`)."""
    from model_accounts import claudepool as CP  # noqa: PLC0415
    return CP.classify_session(state)


def write_env_file(choice: Any, path: str) -> None:
    """Write the Choice's full env (including token / key) to a 0600 file (`envout.write_env_file`; ⛔ never to stdout)."""
    from model_accounts import envout  # noqa: PLC0415
    envout.write_env_file(path, choice.full_env())


def carry_session(*, old_config_dir: str, new_config_dir: str, cwd: str, session_id: str,
                  env: Optional[Mapping[str, str]] = None) -> dict:
    """On failover, move the session transcript into the new account's config directory (`carryover.carry`; never raises,
    `carried=False` when it can't)."""
    from model_accounts import carryover  # noqa: PLC0415
    return carryover.carry(old_config_dir=old_config_dir, new_config_dir=new_config_dir, cwd=cwd,
                           session_id=session_id, env=env)


def status(family: str, **kw: Any):
    """Current state of each account (read-only; arguments passed through to `<family>pool.status`)."""
    return _mod(family).status(**kw)


# ───────────────────────── per-task picking (design doc docs/design/pick.md) ─────────────────────────
import dataclasses as _dc  # noqa: E402
import time as _time  # noqa: E402
from typing import Dict as _Dict, List as _List, Sequence as _Seq  # noqa: E402

from model_accounts.modelorder import Candidate, OrderError, parse_chain  # noqa: E402,F401
from model_accounts.claudepool import PER_ACCOUNT  # noqa: E402,F401

#: Max attempts within one cell to move to the next account after "not enough" / "cannot tell" (guards against spinning when
#: a family's picker ignores avoid; each family has far fewer accounts than this).
MAX_TRIES_PER_TIER = 12
#: Per-family parameters `pick_for` accepts (⛔ any other key = usage error, raises ValueError, never silently swallowed).
CLAUDE_OPTS = ("token_source", "config_dir", "argv", "order", "env", "probe_fn", "key_fetch", "mirror", "key_state",
               "state", "creds", "agy_usable", "no_keys")
CODEX_OPTS = ("accounts", "snapshot_fn", "health", "key_fetch", "mirror", "key_state", "no_keys")
AGY_OPTS = ("key_fetch", "key_state", "mirror", "no_keys")


@_dc.dataclass(frozen=True)
class Task:
    site: str                         # call site (`<project>/<site>`)
    category: str                     # category (closed vocabulary defined by the caller)
    size: str = ""                    # size ("" if unknown)
    id: str = ""                      # task id (reuse it when resuming the same work; estimates stitch segments by it)


@_dc.dataclass
class Ticket:
    id: str
    choice: Any                       # that family's Choice (⛔ contains secret_env: don't print it, use public())
    candidate: Candidate
    index: int                        # index in the order (0-based)
    tier: str
    meter: str
    need: _Dict[str, float]
    dur: Optional[float]
    basis: str
    why: str
    blind: bool = False
    readings: _Dict[str, dict] = _dc.field(default_factory=dict)
    skipped: _Dict[str, str] = _dc.field(default_factory=dict)
    # when it was picked (if the in-flight ledger lost this ticket, finish uses it as the "start time"; success only clears
    # cooldowns recorded before it)
    start: Optional[float] = None
    probed: bool = False              # readings were unreadable, one live probe was done (D1)
    tokens: _Dict[str, float] = _dc.field(default_factory=dict)   # tokens estimated for this task (`taskcost.estimate_tokens`)
    usd: Optional[float] = None       # estimated API-equivalent dollars (paid keys are judged against credit with it)
    calibration: str = ""             # where the correction factor came from / why none was applied (`taskcalib.load_factors` note)

    def public(self) -> dict:
        return {"kind": "ticket", "id": self.id, "start": self.start, "choice": self.choice.public(), "model": self.candidate.model,
                "effort": self.candidate.effort, "index": self.index, "tier": self.tier, "meter": self.meter,
                "need": dict(self.need), "dur": self.dur, "basis": self.basis, "why": self.why, "blind": self.blind,
                "readings": dict(self.readings), "skipped": dict(self.skipped), "probed": self.probed,
                "tokens": dict(self.tokens), "usd": self.usd, "calibration": self.calibration}


@_dc.dataclass
class Wait:
    until: Optional[float]
    reasons: _Dict[str, str]

    def public(self) -> dict:
        return {"kind": "wait", "until": self.until, "reasons": dict(self.reasons)}


@_dc.dataclass
class Undefined:
    site: str
    category: str
    why: str

    def public(self) -> dict:
        return {"kind": "undefined", "site": self.site, "category": self.category, "why": self.why}


@_dc.dataclass
class External:
    candidate: Candidate
    index: int
    why: str

    def public(self) -> dict:
        return {"kind": "external", "model": self.candidate.model, "effort": self.candidate.effort,
                "index": self.index, "why": self.why}


def _check_opts(name: str, opts: Optional[Mapping], allowed: _Seq[str]) -> dict:
    o = dict(opts or {})
    bad = sorted(set(o) - set(allowed))
    if bad:
        raise ValueError("%s= has unknown keys %r (known: %s)" % (name, bad, ", ".join(allowed)))
    return o


def _claude_readings(d: Mapping, model: str = "") -> _Dict[str, dict]:
    """A `quotahdr.decide` verdict (or a subscription Choice.evidence) -> readings for the two windows. `7d` takes the most-used
    of the all-model weekly axis and **this model's** weekly axis (`7d_<family>` in `week_models`, where the family name appears
    in the model id; unknown model -> all count, err on the tight side), with its own reset time
    -- when the per-model weekly axis is tighter, looking only at the all-model one lets the task push itself over the line
    (dev-review v0.6.1 #21; the reserve line also applies to this one)."""
    from model_accounts import probe as P  # noqa: PLC0415
    from model_accounts import taskcost as TC  # noqa: PLC0415
    rs = d.get("resets") or {}
    m = str(model or "").lower()
    wk = [("7d", d.get("week_pct"))]
    wm = d.get("week_models") if isinstance(d.get("week_models"), Mapping) else {}
    for k, v in sorted(wm.items()):
        name = str(k) if str(k).startswith("7d") else "7d_%s" % k
        fam = name[3:].lower()
        if not m or (fam and fam in m):
            wk.append((name, v))
    nums = [(w, float(v)) for w, v in wk if isinstance(v, (int, float)) and not isinstance(v, bool)]
    w7, v7 = max(nums, key=lambda x: x[1]) if nums else ("7d", None)
    return {"5h": TC.reading(d.get("session_pct"), P.DEFAULT_SESSION_MAX_PCT, rs.get("5h")),
            "7d": TC.reading(v7, P.DEFAULT_WEEK_MAX_PCT, rs.get(w7) if rs.get(w7) is not None else rs.get("7d"))}


def _agy_readings(usage: Mapping, group: str) -> _Dict[str, dict]:
    from model_accounts import taskcost as TC  # noqa: PLC0415
    out = {}
    for r in (usage or {}).get("readings") or []:
        w = str(r.get("window") or "")
        if w.endswith("@" + group):
            out[w] = TC.reading(r.get("used_pct"), 100.0, r.get("resets_at"))
    return out


def _codex_readings(row: Mapping) -> _Dict[str, dict]:
    """codex snapshot (`windows` of Choice.evidence, or `parsed.windows` of a `codexquota.snapshot` row) -> the `primary` /
    `secondary` windows: for same-named windows across limit groups, take the most-used one with **its own** reset time
    (⛔ never pair "max usage" with "earliest reset" -- that judges an account with an almost-full weekly quota as enough)."""
    from model_accounts import codexquota as CQ  # noqa: PLC0415
    from model_accounts import taskcost as TC  # noqa: PLC0415
    wins = row.get("windows")
    if wins is None:
        wins = (row.get("parsed") or {}).get("windows") or []
    cap = CQ.reserve_pct()
    out: _Dict[str, dict] = {}
    groups: _Dict[str, dict] = {}
    for name in TC.METERS["codex/subscription"]:
        cands = [w for w in wins if isinstance(w, Mapping) and w.get("name") == name
                 and isinstance(w.get("used_pct"), (int, float))]
        if cands:
            w = max(cands, key=lambda x: float(x["used_pct"]))
            out[name] = TC.reading(w["used_pct"], cap, w.get("resets_at"))
        for w in sorted(cands, key=lambda x: float(x["used_pct"])):
            groups["%s@%s" % (name, w.get("limit_id") or "?")] = TC.reading(w["used_pct"], cap, w.get("resets_at"))
    if len({k.split("@", 1)[1] for k in groups}) > 1:
        out.update(groups)              # several limit groups: each judged separately (`_enough`; review M3); the merged two cells are only for samples
    return out


def _enough(meter: str, rd: Mapping, est: Mapping, *, reserved: Mapping, now: float, account: str = "") -> dict:
    """Orchestrates `taskcost.enough`: when codex readings have several limit groups (`primary@<group>` …) -> judge **each group
    separately** (any group decidably not enough = not enough; ⛔ don't merge same-named windows across groups into one cell
    -- with group A heavily used but resetting soon and group B slightly less used but resetting much later, the merged cell
    judges B as enough, review M3).
    If `account` has a registered reserve line (`reserve.py`) -> those windows' caps are first lowered to the line:
    "used + estimate > line" = not enough (decided 2026-12-05)."""
    from model_accounts import reserve as RV  # noqa: PLC0415
    from model_accounts import taskcost as TC  # noqa: PLC0415
    if account and RV.lines(account):
        rd = {w: (dict(r, max=RV.cap(account, w, TC._num(r.get("max"))), reserve=RV.line(account, w))
                  if isinstance(r, Mapping) and RV.line(account, w) is not None else r) for w, r in rd.items()}
    windows = TC.METERS[meter]
    lids = sorted({k.split("@", 1)[1] for k in rd if "@" in k and k.split("@", 1)[0] in windows}) \
        if meter == "codex/subscription" else []
    if not lids:
        return TC.enough(rd, est["need"], windows=windows, dur=est["dur"], reserved=reserved, now=now)
    vs = [(lid, TC.enough({w: rd["%s@%s" % (w, lid)] for w in windows if ("%s@%s" % (w, lid)) in rd}, est["need"],
                          windows=windows, dur=est["dur"], reserved=reserved, now=now)) for lid in lids]
    bad = [(lid, v) for lid, v in vs if v["ok"] is False]
    if bad:
        us = [v["until"] for _l, v in bad]
        return {"ok": False, "why": "; ".join("group %s: %s" % (lid, v["why"]) for lid, v in bad),
                "until": max(us) if all(u is not None for u in us) else None}
    unk = [(lid, v) for lid, v in vs if v["ok"] is None]
    if unk:
        return {"ok": None, "why": "; ".join("group %s: %s" % (lid, v["why"]) for lid, v in unk), "until": None}
    return {"ok": True, "why": "", "until": None}


class _Ctx:
    """Shared state within one `pick_for`: agy `/usage` is read only once."""

    def __init__(self, readers: Optional[Mapping]):
        self.readers = dict(readers or {})
        self._usage = None

    def agy_usage(self, *, fresh: bool = False) -> Mapping:
        if fresh:
            self._usage = None
        if self._usage is None:
            from model_accounts import agypool as AP  # noqa: PLC0415
            fn = self.readers.get("agy_usage") or AP.read_usage
            try:
                self._usage = fn() or {}
            except Exception as e:  # noqa: BLE001
                self._usage = {"ok": False, "readings": [], "error": "unreadable (%s)" % type(e).__name__}
        return self._usage


def _readings_of(family: str, tier: str, choice: Any, ctx: _Ctx, model: str = "") -> _Dict[str, dict]:
    if tier == "paid":
        return {}
    if family == "claude" and tier == "subscription":
        return _claude_readings(getattr(choice, "evidence", {}) or {}, model)
    if family == "claude" and tier == "agy":
        return _agy_readings(ctx.agy_usage(), "claude_gpt")
    if family == "agy":
        return _agy_readings(ctx.agy_usage(), "gemini")
    if family == "codex":
        return _codex_readings(getattr(choice, "evidence", {}) or {})
    return {}


def _pin_argv(argv: _Seq[str], model: str, effort: str) -> _List[str]:
    """Replace `--model` / `--effort` in the claude command line with this cell's (agy-style accounts are translated from the
    command line: ⛔ don't let it run a different model / effort from the caller's command line)."""
    out: _List[str] = [str(argv[0])]
    skip = False
    rest = list(argv)[1:]
    for i, a in enumerate(rest):
        if skip:
            skip = False
            continue
        if a == "--":                  # after `--` comes the prompt / positional args: keep as-is (⛔ don't strip a --model inside the prompt as an option)
            out.extend(rest[i:])
            break
        if a in ("--model", "--effort"):
            skip = True
            continue
        if a.startswith("--model=") or a.startswith("--effort="):
            continue
        out.append(a)
    return out[:1] + ["--model", model, "--effort", effort] + out[1:]


def _family_pick(family: str, tier: str, cand: Candidate, *, caller: str, opts: Mapping, avoid, now: float,
                 ctx: _Ctx):
    if family == "claude":
        from model_accounts import claudepool as CP  # noqa: PLC0415
        return CP.pick(caller=caller, model=cand.model, allow_paid=(tier == "paid"), tiers=(tier,),
                       avoid=sorted(avoid), record=False, now=now, **opts)
    if family == "codex":
        from model_accounts import codexpool as XP  # noqa: PLC0415
        return XP.pick(caller=caller, allow_paid=(tier == "paid"), tiers=(tier,), avoid=sorted(avoid), record=False,
                       now=now, **opts)
    from model_accounts import agypool as AP  # noqa: PLC0415
    o = dict(opts)
    if avoid:
        # agy has only one login / one key: once tried there is no next one; exception: an about-to-expire key promoted in the
        # login query was judged not enough (by money) -> ask again for the login without keys
        if tier == "paid" or set(avoid) != {AP.API_ACCOUNT} or o.get("no_keys"):
            return None
        o["no_keys"] = True
    return AP.pick(caller=caller, allow_paid=(tier == "paid"), tiers=(tier,), record=False, now=now,
                   usage=ctx.agy_usage(), **o)


def pick_for(task: Task, order: Optional[_Seq[Candidate]], *, caller: str, claude: Optional[Mapping] = None,
             codex: Optional[Mapping] = None, agy: Optional[Mapping] = None, start: int = 0,
             now: Optional[float] = None, path: Optional[str] = None, readers: Optional[Mapping] = None):
    """Pick an account following the tool's order and judge whether the remaining quota is enough to finish this task
    -> `Ticket` / `Wait` / `Undefined` / `External` (design doc pick.md §2).

    `order`: the tool-defined "model + reasoning effort" order (result of `modelorder.resolve`); None / empty -> `Undefined`
    (⛔ the pool never guesses for the tool).
    `claude=` / `codex=` / `agy=`: parameters for that family's picker (if the order has a Claude model,
    `claude={"token_source", "config_dir"}` is required).
    `start`: cell index to start from (after an `External` whose cell the caller failed to run itself, continue from the next)."""
    from model_accounts import ledger as L  # noqa: PLC0415
    from model_accounts import taskcost as TC  # noqa: PLC0415
    now = _time.time() if now is None else now
    if not str(caller or "").strip():
        raise ValueError("caller is required")
    if not str(task.site or "").strip() or not str(task.category or "").strip():
        raise ValueError("Task.site and Task.category are required")
    if not order:
        return Undefined(site=task.site, category=task.category,
                         why="call site %s (category %s) has no model order defined: the pool won't guess; the owner must define it" % (task.site, task.category))
    opts = {"claude": _check_opts("claude", claude, CLAUDE_OPTS), "codex": _check_opts("codex", codex, CODEX_OPTS),
            "agy": _check_opts("agy", agy, AGY_OPTS)}
    if any(c.family == "claude" for c in order) and not {"token_source", "config_dir"} <= set(opts["claude"]):
        raise ValueError("the order has a Claude model: claude= must give token_source and config_dir")
    from model_accounts import taskcalib as CAL  # noqa: PLC0415
    ctx = _Ctx(readers)
    st = TC.load(path)
    samples = st.get("samples") or []
    if readers and "factors" in readers:
        factors, calib_note = readers["factors"], "correction factors supplied by the caller"
    else:
        factors, calib_note = CAL.load_factors()
    # points per dollar: computed from local samples + seeds, merged with the fleet-wide one from server's daily calibration
    # (`calibration.json` rates); whichever has more segments wins
    rate_table = TC.merge_rates(TC.rates(samples, st.get("rate_seeds") or []), (factors or {}).get("rates"))
    reasons: _Dict[str, str] = {}
    if st.get("unreadable"):
        reasons["in-flight ledger"] = "unreadable (%s); treated as no in-flight tickets or samples this time" % st["unreadable"]
    untils: _List[Optional[float]] = []
    blind = None
    # (account, meter) -> live-probe verdict within this pick_for (reused, not re-probed, when the same cell reappears for the
    # next model)
    probed: _Dict[tuple, dict] = {}
    ests: _Dict[str, dict] = {}

    def est_of(cand: Candidate, meter: str, account: str) -> dict:
        k = "%s|%s|%s|%s" % (meter, cand.model, cand.effort, account)
        if k not in ests:
            ests[k] = TC.estimate(samples, site=task.site, category=task.category, size=task.size, meter=meter,
                                  model=cand.model, effort=cand.effort, account=account, rate_table=rate_table,
                                  factors=factors)
        return ests[k]

    def give(cand, idx, tier, meter, r, est, rd, why, is_blind, was_probed=False, money=None):
        return _give(task, cand, idx, tier, meter, r, est, rd, why, is_blind, reasons, caller, now, path, L, ctx,
                     probed=was_probed, calibration=calib_note, money=money)

    for idx in range(max(0, start), len(order)):
        cand = order[idx]
        fam = cand.family
        if fam == "local":
            return External(candidate=cand, index=idx, why="cell %d %s is not handled by the pool (local model); the caller runs it "
                            "itself; if that fails, come back with start=%d" % (idx + 1, cand.model, idx + 1))
        fopts = dict(opts[fam])
        if fam == "claude" and fopts.get("argv"):
            fopts["argv"] = _pin_argv(fopts["argv"], cand.model, cand.effort)
        for tier in cand.tier_list():
            tag = "%d.%s %s/%s" % (idx + 1, cand.model, cand.effort, tier)
            avoid: set = set()
            for _try in range(MAX_TRIES_PER_TIER):
                r = _family_pick(fam, tier, cand, caller=caller, opts=fopts, avoid=avoid, now=now, ctx=ctx)
                if r is None:
                    break
                if not hasattr(r, "account"):
                    for k, v in (getattr(r, "reasons", {}) or {}).items():
                        if k not in avoid:
                            reasons["%s %s" % (tag, k)] = str(v)
                    untils.append(getattr(r, "until", None))
                    break
                got = str(getattr(r, "tier", "") or tier)            # about-to-expire credit can return a paid key in the subscription cell: record by its real tier
                meter = TC.meter_of(fam, got)
                key = "%s %s" % (tag, r.account)
                if got == "agy" and fam == "claude":
                    want = ("%s-%s" % (cand.model, cand.effort)).lower()
                    have = str((getattr(r, "evidence", {}) or {}).get("agy_model") or "").lower()
                    if have != want:
                        reasons[key] = "agy catalog has no %s (only %s): ⛔ no effort downgrade" % (want, have or "others")
                        break
                if meter not in TC.METERS:
                    if blind is not None and not getattr(r, "promoted", False):
                        break                  # an undecidable subscription / login came earlier: try it first, ⛔ don't spend money first (D1)
                    est = est_of(cand, meter, r.account)
                    money = _paid_money(r.account, est, factors, task, cand, fopts, readers, now, st=st)
                    if money["ok"] is False:
                        reasons[key] = "not enough: %s" % money["why"]
                        avoid.add(r.account)
                        continue
                    t = give(cand, idx, got, meter, r, est, {}, "paid: " + money["why"], False, money=money)
                    if t is not None:
                        return t
                    reasons[key] = "just taken by another task"
                    avoid.add(r.account)
                    continue
                est = est_of(cand, meter, r.account)
                rd = _readings_of(fam, got, r, ctx, cand.model)
                v = _enough(meter, rd, est, reserved=TC.reserved(st, r.account, meter, now=now), now=now,
                                account=r.account)
                was_probed = False
                if v["ok"] is None or _unreadable(meter, rd):
                    # D1: readings unreadable (a window with an estimate is unreadable / no window readable on cold start)
                    # -> do one live probe first, then judge; the live-probe verdict first passes that family's
                    # usability rules (rate-limited / exhausted / auth failure = no), ⛔ not just the percentages (review B1)
                    was_probed = True
                    # cache per "account x meter": agy:google hosts two independent quotas, the Claude group and the Gemini group
                    # (review round 2 #20)
                    fr = probed.get((r.account, meter))
                    if fr is None:
                        fr = probed[(r.account, meter)] = _fresh_probe(fam, got, r, ctx, fopts, readers, cand, now)
                    if fr["state"] == "blocked":
                        v = {"ok": False, "why": "live probe: %s" % fr["why"], "until": fr["until"]}
                    else:
                        rd = dict(rd, **fr["readings"])
                        v = _enough(meter, rd, est, reserved=TC.reserved(st, r.account, meter, now=now), now=now,
                                account=r.account)
                        if v["ok"] and _unreadable(meter, rd):
                            v = {"ok": None, "until": None,
                                 "why": "still no window readable after one live probe (%s; even without history a reading is "
                                        "needed to know whether it is full)" % (fr["why"] or "?")}
                if v["ok"]:
                    t = give(cand, idx, got, meter, r, est, rd,
                             ("enough: " if est["need"] else "") + ("(after one live probe) " if was_probed else "") + TC.describe(est),
                             False, was_probed)
                    if t is not None:
                        return t
                    reasons[key] = "just taken by another task (in-flight reservations changed)"
                elif v["ok"] is None:
                    reasons[key] = "cannot tell whether it is enough (%s%s)" % (v["why"], "; after one live probe" if was_probed else "")
                    if blind is None:
                        blind = (cand, idx, got, meter, r, est, rd, was_probed)
                else:
                    reasons[key] = "not enough: %s (%s)" % (v["why"], TC.describe(est))
                    untils.append(v["until"])
                avoid.add(r.account)
    if blind is not None:
        cand, idx, tier, meter, r, est, rd, was_probed = blind
        t = give(cand, idx, tier, meter, r, est, rd, "no account in the whole order is decidably enough; trying this undecidable one first "
                 "(⛔ not treated as enough)", True,
                 was_probed)
        if t is not None:
            return t
    known = [u for u in untils if isinstance(u, (int, float)) and u > now]
    w = Wait(until=min(known) if known else None, reasons=reasons)
    L.shadow(lambda: [L.event_rec("pick.wait", at=now, caller="pool.pick_for",
                                  detail={"site": task.site[:80], "category": task.category[:40], "until": w.until})])
    return w


def _est_snapshot(est: Mapping) -> dict:
    """The estimate at pick time, recorded on the ticket (`finish` writes it into the sample; daily calibration compares it with
    actuals; `raw` = the value before correction factors)."""
    tok = est.get("tokens") or {}
    fac = est.get("factor") or None
    return {"need": dict(est.get("need") or {}), "raw": dict(est.get("raw") or est.get("need") or {}),
            "basis": est.get("basis") or "none",
            "windows": {w: {"basis": v.get("basis")} for w, v in (est.get("windows") or {}).items()},
            "factor": dict(fac) if fac else None, "plan_assumed": bool(est.get("plan_assumed")),
            "tokens": dict(tok.get("tokens") or {}), "usd": tok.get("usd")}


def _unreadable(meter: str, rd: Mapping) -> bool:
    """**None** of this cell's windows is readable (even on cold start a reading is needed to know whether it is full, D1 / D2).
    Some windows unreadable without an estimate doesn't count (that family simply doesn't report that window)."""
    from model_accounts import taskcost as TC  # noqa: PLC0415
    for w in TC.METERS.get(meter, ()):
        r = rd.get(w)
        if isinstance(r, Mapping) and TC._num(r.get("used")) is not None and TC._num(r.get("max")) is not None:
            return False
    return True


def _fresh_probe(family: str, tier: str, choice: Any, ctx: "_Ctx", fopts: Mapping, readers: Optional[Mapping],
                 cand: Candidate, now: float) -> dict:
    """D1: one live probe when readings are unreadable (design doc `docs/design/pick-calibration.md` §3)
    -> `{"state", "readings", "why", "until"}`. ⛔ Never raises.
    `state`: `ok` (read, and that family judges it usable) / `blocked` (that family judges it unusable: rate-limited,
    exhausted, auth failure -- not given, `until` = recovery time) / `unknown` (probe inconclusive).
    Usability **reuses that family's rules** (⛔ no separate copy): Claude `failover.quota_state`; codex snapshot row `state`
    (`codexquota`); agy: any window in the group fully used.
    Claude subscription: really sends one very short message and reads the quota headers (`claudepool.read_now`, bypassing the
    cache; it opens the window if not yet open, trade-off in the design doc);
    agy (Claude group / Gemini group): another zero-quota read of `/usage`; codex: another zero-token snapshot read
    (`codexquota.snapshot(ttl=0)`)."""
    rs = readers or {}
    unk = {"state": "unknown", "readings": {}, "why": "", "until": None}
    try:
        if family == "claude" and tier == "subscription":
            from model_accounts import claudepool as CP  # noqa: PLC0415
            from model_accounts import failover as F  # noqa: PLC0415
            if not {"token_source", "config_dir"} <= set(fopts):
                return dict(unk, why="no token_source / config_dir given, cannot probe")
            name = str(getattr(choice, "name", "") or str(choice.account).split(":", 1)[1])
            d = CP.read_now(name, token_source=fopts["token_source"], config_dir=fopts["config_dir"], model=cand.model,
                            creds=fopts.get("creds"), probe_fn=rs.get("claude_now") or fopts.get("probe_fn"))
            from model_accounts import reserve as RV  # noqa: PLC0415
            d = RV.apply(str(choice.account), d)          # at the reserve line = unusable for automated tasks (decided 2026-12-05)
            why = str(d.get("reason") or "")[:200]
            state = F.quota_state(d)
            if state == F.QUOTA_EXHAUSTED:
                ra = F._epoch(d.get("reset_at"))
                return {"state": "blocked", "readings": {}, "why": why or "no quota", "until": ra if ra and ra > now else None,
                        "reserved": RV.is_reserved(d)}
            if state == F.QUOTA_UNKNOWN:
                return dict(unk, why=why or "quota probe inconclusive")
            return {"state": "ok", "readings": _claude_readings(d, cand.model), "why": why, "until": None}
        if family in ("claude", "agy") and (family == "agy" or tier == "agy"):
            group = "gemini" if family == "agy" else "claude_gpt"
            u = ctx.agy_usage(fresh=True)
            if not u.get("ok"):
                return dict(unk, why=str(u.get("error") or "agy /usage unreadable")[:200])
            rd = _agy_readings(u, group)
            full = [float(x["resets_at"]) for x in rd.values() if x.get("used") is not None and x["used"] >= x["max"]
                    and x.get("resets_at") and float(x["resets_at"]) > now]
            if full:
                return {"state": "blocked", "readings": rd, "why": "agy group %s is fully used" % group, "until": max(full)}
            return {"state": "ok" if rd else "unknown", "readings": rd, "why": "" if rd else "no %s group in /usage" % group,
                    "until": None}
        if family == "codex":
            from model_accounts import codexquota as CQ  # noqa: PLC0415
            fn = rs.get("codex_now")
            if fn is None:
                fn = lambda n, h: (CQ.snapshot([(n, h)], ttl=0) or {}).get(n) or {}  # noqa: E731
            row = fn(str(choice.account).split(":", 1)[1], getattr(choice, "home", "") or "") or {}
            why = str(row.get("reason") or "")[:200]
            if row.get("state") == CQ.STATE_EXHAUSTED:
                ra = row.get("resets_at")
                return {"state": "blocked", "readings": {}, "why": why or "quota exhausted",
                        "until": float(ra) if isinstance(ra, (int, float)) and ra > now else None}
            rd = _codex_readings(row)
            if row.get("state") != CQ.STATE_AVAILABLE or not rd:
                return dict(unk, why=why or "snapshot read no quota")
            return {"state": "ok", "readings": rd, "why": why, "until": None}
    except Exception as e:  # noqa: BLE001
        return dict(unk, why="live probe failed (%s)" % type(e).__name__)
    return dict(unk, why="no live-probe method for this kind of account")


def _paid_money(account: str, est: Mapping, factors: Optional[Mapping], task: Task, cand: Candidate, fopts: Mapping,
                readers: Optional[Mapping], now: float, *, st: Optional[Mapping] = None) -> dict:
    """Is a paid key enough to finish (D4, decided 2026-12-06: judge by tokens) -> `{"ok": True | False | None, "why", "usd"}`.
    Estimated tokens are converted to dollars at official prices (`taskcost.estimate_tokens` + the `plans.usd` basis, then
    multiplied by the dollar correction factor from the calibration summary) and judged against this key's credit:
    - credit registered (granted / purchased) -> the balance above the safety margin (sum of `est − margin` over every usable
      dollar lot in `credit.key_view`) minus dollars on the same key not yet in the credit mirror (reserved by in-flight
      tickets + finished but not yet synced, `taskcost.reserved_usd`, D5) < estimated dollars -> not enough
      (`room` and the mirror sync time are recorded on the ticket and re-checked inside the lock, `_give`);
    - not registered / post-paid fallback (n5: use it) / credit mirror missing or too old / non-dollar lots (can't convert)
      -> not blocked by money (`ok=None`, reason stated);
    - dollars can't be estimated (no token samples / price not registered) -> not blocked by money (stated); the credit
      headroom gate still applies (inside that family's picker). ⛔ Never raises."""
    from model_accounts import taskcalib as CAL  # noqa: PLC0415
    from model_accounts import taskcost as TC  # noqa: PLC0415
    tok = est.get("tokens") or {}
    usd = tok.get("usd")
    if usd is None:
        return {"ok": None, "usd": None, "why": "cannot estimate dollars (no token samples for this kind, or no price registered for %s); "
                "falling back to the credit headroom gate" % cand.model}
    fac = CAL.factor_for(factors, site=task.site, category=task.category, model=cand.model, effort=cand.effort,
                         field="usd_factors")
    if fac:
        usd = round(usd * fac["value"], 4)
    try:
        from model_accounts import credit as CR  # noqa: PLC0415
        mirror = (readers or {}).get("credit_mirror") or fopts.get("mirror") or CR.load_mirror(now=now)
        if not mirror.get("ok"):
            return {"ok": None, "usd": usd, "why": "estimated at $%.2f; credit mirror missing / too old, used as post-paid" % usd}
        v = CR.key_view(account, mirror.get("lots") or [], mirror.get("spends") or [], now)
    except Exception as e:  # noqa: BLE001
        return {"ok": None, "usd": usd, "why": "estimated at $%.2f; credit unreadable (%s), falling back to the credit headroom gate"
                % (usd, type(e).__name__)}
    lots = {str(lot.get("lot")): lot for lot in mirror.get("lots") or [] if lot.get("account") == account}
    if v.get("tier") == CR.TIER_POSTPAID or not v.get("judged"):
        return {"ok": None, "usd": usd, "why": "estimated at $%.2f; %s" % (usd, v.get("reason") or "post-paid")}
    if any(lot.get("credit_kind") == "postpaid" and lot.get("status") in (None, "active") for lot in lots.values()):
        return {"ok": None, "usd": usd, "why": "estimated at $%.2f; post-paid fallback exists, used as-is (limits configured on the platform)" % usd}
    usable = [j for j in v["judged"] if j.get("usable") and isinstance(j.get("est"), (int, float))]
    if any(str((lots.get(str(j.get("lot"))) or {}).get("currency") or "USD") != "USD" for j in usable):
        return {"ok": None, "usd": usd, "why": "estimated at $%.2f; non-dollar credit can't be converted, falling back to the credit headroom gate"
                % usd}
    room = sum(max(0.0, float(j["est"]) - float(j.get("margin") or 0.0)) for j in usable)
    age = TC._num(mirror.get("age_s"))
    synced_at = now - age if age is not None else None
    reps = [TC._num(lot.get("reported_at")) for lot in lots.values()]
    reported_at = max([r for r in reps if r is not None], default=None)     # this key's latest balance report (keys whose spend the mirror can't see are released by it)
    reserved_usd = TC.reserved_usd(st or {}, account, now=now, synced_at=synced_at, reported_at=reported_at)
    left = room - reserved_usd
    if left < usd:
        return {"ok": False, "usd": usd, "room": room,
                "why": "credit above the safety margin is only about $%.2f (in-flight reserved $%.2f); this task is "
                       "estimated at $%.2f" % (room, reserved_usd, usd)}
    return {"ok": True, "usd": usd, "room": room, "synced_at": synced_at, "reported_at": reported_at,
            "why": "credit has $%.2f left (above the safety margin, in-flight reserved $%.2f); this task is estimated "
                   "at $%.2f" % (room, reserved_usd, usd)}


def _give(task: Task, cand: Candidate, idx: int, tier: str, meter: str, choice: Any, est: Mapping, rd: Mapping,
          why: str, blind: bool, reasons: Mapping, caller: str, now: float, path: Optional[str], L,
          ctx: Optional["_Ctx"] = None, *, probed: bool = False, calibration: str = "",
          money: Optional[Mapping] = None) -> Optional[Ticket]:
    """Record an in-flight ticket (re-judge "enough" inside the lock against current in-flight tickets; losing to a concurrent
    pick -> None) -> `Ticket`."""
    from model_accounts import taskcost as TC  # noqa: PLC0415
    tid = TC.new_ticket_id()
    # the family picker couldn't tell (`Choice.blind`), but the D1 live probe read it and judged enough -> no longer blind
    # (the undecidable path passes blind=True itself)
    blind = bool(blind or (getattr(choice, "blind", False) and not probed))

    usd_hold = (money or {}).get("usd") if (money or {}).get("room") is not None else None

    def check(st) -> bool:
        if meter not in TC.METERS:
            # paid key judged by money: re-check inside the lock against dollars reserved by other in-flight tickets now
            # (two processes picking the same key at once won't hand out the same credit twice)
            if usd_hold is None:
                return True
            return float(money["room"]) - TC.reserved_usd(st, choice.account, now=now, synced_at=money.get("synced_at"),
                                                          reported_at=money.get("reported_at")) >= float(usd_hold)
        v = _enough(meter, rd, est, reserved=TC.reserved(st, choice.account, meter, now=now), now=now,
                    account=choice.account)
        # a blind account (quota unknown): still tried when undecidable (D2), but if in-flight tickets make it **known** not
        # enough inside the lock (another process just took it) -> not given either (review M2)
        return v["ok"] is not False if blind else bool(v["ok"])
    ok = TC.record_open({"id": tid, "account": choice.account, "family": cand.family, "tier": tier, "meter": meter,
                         "model": cand.model, "effort": cand.effort, "before": dict(rd), "need": dict(est["need"]),
                         "start": now, "blind": blind, "home": getattr(choice, "home", "") or "",
                         "token_fp": getattr(choice, "token_fp", "") or "", "key_sha": getattr(choice, "key_sha", "") or "",
                         "task": {"site": task.site, "category": task.category, "size": task.size, "id": task.id},
                         "probed": bool(probed), "est": _est_snapshot(est), "usd_hold": usd_hold},
                        path=path, now=now, check=check)
    if not ok:
        return None
    tok = est.get("tokens") or {}
    t = Ticket(id=tid, choice=choice, candidate=cand, index=idx, tier=tier, meter=meter, need=dict(est["need"]),
               dur=est["dur"], basis=est["basis"], why=why, blind=blind, readings=dict(rd), skipped=dict(reasons),
               start=now, probed=bool(probed), tokens=dict(tok.get("tokens") or {}),
               usd=(money or {}).get("usd") if (money or {}).get("usd") is not None else tok.get("usd"),
               calibration=calibration)
    L.shadow(lambda: [L.event_rec("pick", at=now, caller="pool.pick_for", account=choice.account,
                                  detail={"tier": tier, "for": str(caller)[:80], "site": task.site[:80],
                                          "model": cand.model, "effort": cand.effort, "basis": est["basis"],
                                          "blind": blind, "promoted": bool(getattr(choice, "promoted", False))})])
    return t


def finish(ticket, outcome, *, claude: Optional[Mapping] = None, now: Optional[float] = None,
           path: Optional[str] = None, readers: Optional[Mapping] = None, usage: Optional[Mapping] = None,
           cost_usd: Optional[float] = None) -> dict:
    """The account handed out by `pick_for` has finished -> ① first call that family's `report` (cooldown / evidence / key
    ledger, rules unchanged) ② read the quota after the run, record the before/after delta as a sample, close the ticket.
    `ticket` = a `Ticket` or its id (wrap-up from another process); `outcome` = an outcome word or a full `classify_*` verdict.
    `claude=`: `{"token_source", "config_dir"[, "creds", "probe_fn"]}` (subscription accounts need a live probe of the
    post-run quota; auth failures need the credential re-fetched for comparison).
    `usage` = tokens actually spent in this segment (`plans.TOKEN_KINDS`: input / output / reasoning / cache_read /
    cache_write; token-based estimates and self-calibration depend on it, design doc `docs/design/pick-calibration.md`);
    `cost_usd` = money actually spent on a paid key in this segment (pass it if known).
    ① can't be written (cooldown ledger lock unavailable) -> raises, ⛔ ticket stays open (the caller retries finish, nothing
    is lost). Ticket not in the in-flight ledger (expired / picked on another machine) but a `Ticket` in hand -> still
    reported, just no sample; only an id -> `ValueError`."""
    from model_accounts import claudepool as CP  # noqa: PLC0415
    from model_accounts import taskcost as TC  # noqa: PLC0415
    now = _time.time() if now is None else now
    copts = dict(claude or {})
    tid = ticket.id if isinstance(ticket, Ticket) else str(ticket)
    row = TC.get_ticket(tid, path=path)
    if row is None and not isinstance(ticket, Ticket):
        raise ValueError("no ticket %r in the in-flight ledger (already finished / expired / not picked on this machine)" % tid)
    if row is None:
        c0 = ticket.choice
        row = {"account": c0.account, "family": ticket.candidate.family, "tier": ticket.tier, "meter": ticket.meter,
               "start": ticket.start, "token_fp": getattr(c0, "token_fp", ""), "key_sha": getattr(c0, "key_sha", ""),
               "missing": True}
    from model_accounts import plans as PL  # noqa: PLC0415
    PL.tokens_of(usage)                # report misspelled keys first (⛔ don't find out only after reporting that the sample can't be recorded)
    c = dict(outcome) if isinstance(outcome, Mapping) else {"outcome": outcome}
    oc = c.get("outcome")
    if oc not in CP.OUTCOMES:
        raise ValueError("outcome %r is not in %r" % (oc, CP.OUTCOMES))
    if row.get("family") == "claude":
        # all three Claude-family account kinds (including agy-hosted Opus `agy:google`) report to claudepool: ⛔ don't route by
        # account id prefix to agypool
        kw = {k: copts[k] for k in ("token_source", "config_dir", "creds") if k in copts}
        rep = CP.report(row["account"], c, token_fp=row.get("token_fp") or "", key_sha=row.get("key_sha") or "",
                        since=row.get("start"), now=now, **kw)
    else:
        rep = report(row["account"], c, key_sha=row.get("key_sha") or "", now=now, text=str(c.get("why") or ""))
        # known limit: codex / agy reports clear on success by their original rules (ignoring since), pick.md §10.1
    if row.get("missing"):
        return {"ticket": tid, "report": rep, "sample": None, "after": {}, "note": "ticket not in the in-flight ledger: reported, no sample recorded"}
    after: _Dict[str, dict] = {}
    if oc in ("ok", "limited") and row.get("meter") in TC.METERS:
        after = _read_after(row, copts, readers)
    until = c.get("until") if c.get("until") is not None else rep.get("until")
    sample = TC.record_close(tid, outcome=oc, after=after, until=until, path=path, now=now, usage=usage,
                             cost_usd=cost_usd)
    return {"ticket": tid, "report": rep, "sample": sample, "after": after}


def _read_after(row: Mapping, copts: Mapping, readers: Optional[Mapping]) -> _Dict[str, dict]:
    """Read once more after the run (live probe for subscriptions, agy `/usage`, fresh codex snapshot). Unreadable -> empty
    (the sample records only readable windows; none at all -> no sample)."""
    ctx = _Ctx(readers)
    fam, tier, acc = row.get("family"), row.get("tier"), str(row.get("account") or "")
    try:
        if fam == "claude" and tier == "subscription":
            from model_accounts import claudepool as CP  # noqa: PLC0415
            if not {"token_source", "config_dir"} <= set(copts):
                return {}
            d = CP.read_now(acc.split(":", 1)[1], token_source=copts["token_source"], config_dir=copts["config_dir"],
                            model=row.get("model") or "", creds=copts.get("creds"),
                            probe_fn=(readers or {}).get("claude_now") or copts.get("probe_fn"))
            return _claude_readings(d, str(row.get("model") or "")) if not d.get("quota_unknown") else {}
        if fam == "claude" and tier == "agy":
            return _agy_readings(ctx.agy_usage(), "claude_gpt")
        if fam == "agy":
            return _agy_readings(ctx.agy_usage(), "gemini")
        if fam == "codex":
            fn = (readers or {}).get("codex_now")
            if fn is None:
                from model_accounts import codexquota as CQ  # noqa: PLC0415
                fn = lambda n, h: (CQ.snapshot([(n, h)], ttl=0) or {}).get(n) or {}  # noqa: E731
            return _codex_readings(fn(acc.split(":", 1)[1], row.get("home") or ""))
    except Exception:  # noqa: BLE001
        return {}
    return {}
