# -*- coding: utf-8 -*-
"""model_accounts.credit —— the credit lots under each API key: estimate balances, "spend gifted credit early before it expires", order within the paid tier, reminders.

Spec `docs/design/legs.md` §7 (dev-harness design `docs/design/model-accounts.md` §2.5 / §2.6 / §13.3; decision 2026-11-30, item 6:
a monthly gift less than 7 days from expiry, or a yearly one less than 30 days, that at the last two weeks' usage would still be left over at expiry → promoted ahead of subscription accounts; stop once only "the larger of 10% of the lot and 2 USD" remains;
if the balance has not been refreshed for 7 days, do not spend early and remind the owner to refresh).

## Where the data comes from
- Each lot (ledger table `credit`, `ledger.credit_rec`): entered by hand (`model-accounts credit set`) or by a reader (a browser agent on another host reads the three vendors' billing pages → the same command
  with `--source billing_page`; the reader lives on the dev-harness side). **The estimated balance is not stored**: = last reported balance − spend recorded for this key in ledger `usage` since then.
- Account picking is a hot path: ⛔ no DB connection; it reads a local copy (`mirror_path`, written by `sync`; dev-harness refreshes it right after `ledger flush`). Copy too old (`MIRROR_MAX_AGE_S`)
  = estimate unreliable → **no early spending** (iron rule 7: "undecidable" must not look like "yes"); the paid tier still follows the "allow paid" switch as usual.

## Criteria (pure functions; the numbers are the chosen recommended values, written as constants below; each lot can override `early_days` / `margin_usd` in `detail`)
- `judge(lot, spends, now)` evaluates lot by lot (only lots with `credit_kind=gift`, `status=active`, a balance and an expiry time, in USD, can be "spent early"):
  · days to expiry ≤ early window (lifetime > `LONG_LIVED_DAYS` uses `EARLY_DAYS_LONG`, otherwise `EARLY_DAYS_SHORT`; unknown lifetime uses the short one = start early spending later, conservative);
  · estimated balance − average daily spend over the last `SPEND_WINDOW_DAYS` days × days left > safety margin (`margin`) — at normal usage some would be left at expiry;
  · estimated balance > safety margin (stop at the margin, to avoid overspending real money);
  · balance trustworthy: last reported balance is no older than `STALE_DAYS` days, and no "insufficient balance" was hit after the report (a hit = this key was also spent somewhere we cannot see).
- `paid_order(...)`: order within one vendor's paid tier (design §2.5, 1→4); `promoted(...)`: which keys rank ahead of the subscription tier right now.
- **Monthly renewing grants** (decision 2026-12-06, n4 item 2: Claude grants 200 USD on the 28th of every month): recognized by `cycle_of` — `cycle_day` registered, or the start/end dates read from the billing page fall on the same day of month
  exactly one calendar month apart (⛔ no hard-coded vendor/day). A recognized lot: lifetime is one month (early window = `EARLY_DAYS_SHORT`, i.e. "the last 7 days of the month"), and `next_grant_at` gives the next grant date;
  current period expired and the next one not read yet → that lot does not count (all lots like that = same as nothing registered, used as postpaid, n5).
- **Numbers for the dashboard** (n4 item 3): `face_view` — face value / used / remaining / expiry date / next grant date; remaining carries its source (reported / estimated) and time.
- No lot registered at all = used as postpaid (limits are configured on the vendor platform; reaffirmed 2026-12-06 n5, ⛔ do not change it to "spend gifts only").
- The "allow paid" switch only governs **spending real money / touching credit that is not urgent**; promoted near-expiry gift credit is not governed by it (unused, it expires anyway).
"""
from __future__ import annotations

import json
import math
import os
import time
from datetime import datetime, timezone
from typing import Dict, Iterable, List, Mapping, Optional, Sequence, Tuple

DAY = 86400.0
#: Monthly kind (short-lived): start early spending when fewer than this many days remain before expiry.
EARLY_DAYS_SHORT = 7
#: Yearly / 90-day new-user kind (long-lived): start early spending when fewer than this many days remain before expiry.
EARLY_DAYS_LONG = 30
#: A lot whose start-to-expiry span exceeds this many days = long-lived (a monthly lot ≈ 30 days; 90-day / 12-month ones count as long).
LONG_LIVED_DAYS = 45
#: Safety margin = the larger of `MARGIN_FRACTION` of the lot and `MARGIN_MIN_USD` USD (estimates have error; the last bit is left alone).
MARGIN_FRACTION = 0.10
MARGIN_MIN_USD = 2.0
#: "Normal usage" = average daily spend over this many recent days.
SPEND_WINDOW_DAYS = 14
#: Last reported balance older than this many days = estimate unreliable (no early spending; remind the owner to refresh).
STALE_DAYS = 7
#: Fewer than this many days to expiry and money still expected to be left → DM "already prioritizing it, expect X left".
REMIND_DAYS = 3
#: Local credit copy not refreshed for this long → treated as unreliable (no early spending). The flush timer ticks every few minutes; 6 hours = dozens of failed refreshes.
MIRROR_MAX_AGE_S = 6 * 3600
MIRROR_NAME = "credit-mirror.json"

TIER_PROMOTED = 1      # near-expiry gift credit that normal usage will not use up
TIER_GIFT = 2          # other gift credit (earliest expiry first)
TIER_PURCHASED = 3     # purchased credit (earliest expiry first)
TIER_POSTPAID = 4      # real money (postpaid) / keys with no lot registered


def _f(v) -> Optional[float]:
    if v is None or isinstance(v, bool):
        return None
    try:
        x = float(v)
    except (TypeError, ValueError):
        return None
    return x if math.isfinite(x) else None


def _detail(lot: Mapping) -> Mapping:
    d = lot.get("detail")
    return d if isinstance(d, Mapping) else {}


def cycle_end(cycle_day: int, now: float) -> float:
    """A billing cycle starts on day `cycle_day` of each month (UTC midnight) → end of the cycle containing now (= start of the next one). Pure function."""
    t = datetime.fromtimestamp(now, tz=timezone.utc)
    y, m = t.year, t.month
    start = datetime(y, m, cycle_day, tzinfo=timezone.utc)
    if t >= start:
        y, m = (y + 1, 1) if m == 12 else (y, m + 1)
    return datetime(y, m, cycle_day, tzinfo=timezone.utc).timestamp()


def expires_of(lot: Mapping, now: float) -> Optional[float]:
    """When this lot expires: the registered time if any; a per-period automatic grant (`cycle_day`) without a registered expiry → the end of the current period."""
    e = _f(lot.get("expires_at"))
    if e is not None:
        return e
    cd = lot.get("cycle_day")
    if isinstance(cd, int) and not isinstance(cd, bool) and 1 <= cd <= 28:
        return cycle_end(cd, now)
    return None


def _add_months(ts: float, n: int, day: int) -> float:
    """UTC time `ts` moved forward `n` calendar months onto day `day` (month lacks that day → end of month), time of day unchanged. Pure function."""
    import calendar  # noqa: PLC0415
    t = datetime.fromtimestamp(ts, tz=timezone.utc)
    y, m = t.year + (t.month - 1 + n) // 12, (t.month - 1 + n) % 12 + 1
    return t.replace(year=y, month=m, day=min(day, calendar.monthrange(y, m)[1])).timestamp()


def cycle_of(lot: Mapping) -> Optional[dict]:
    """Is this lot a "monthly renewing grant" → `{every: "month", day, basis}`; not recognized → None (⛔ do not guess monthly). Pure function.
    `basis`: `cycle_day` = the day of month was registered; `dates` = inferred from the start/end dates read off the billing page (same day of month, exactly one calendar month apart,
    e.g. Claude starts 2026-11-28, expires 2026-12-28 → the 28th of each month; decided 2026-12-06 n4: "infer the period from the billing-page dates, do not hard-code it")."""
    cd = lot.get("cycle_day")
    if isinstance(cd, int) and not isinstance(cd, bool) and 1 <= cd <= 28:
        return {"every": "month", "day": cd, "basis": "cycle_day"}
    s, e = _f(lot.get("starts_at")), _f(lot.get("expires_at"))
    if s is None or e is None or e <= s:
        return None
    ds = datetime.fromtimestamp(s, tz=timezone.utc)
    if _add_months(s, 1, ds.day) == e:
        return {"every": "month", "day": ds.day, "basis": "dates"}
    return None


def next_grant_at(lot: Mapping, now: float) -> Optional[float]:
    """When the next grant of a monthly renewing lot arrives (= the moment the current period expires; period already past → step forward whole months to the first one after `now`); not monthly → None. Pure function."""
    c = cycle_of(lot)
    if c is None:
        return None
    e = expires_of(lot, now)
    if e is None:
        return None
    k = 0
    nxt = e
    while nxt <= now and k < 240:
        k += 1
        nxt = _add_months(e, k, c["day"])
    return nxt


def lifetime_days(lot: Mapping, now: float) -> Optional[float]:
    if isinstance(lot.get("cycle_day"), int):
        return 30.0
    s, e = _f(lot.get("starts_at")), expires_of(lot, now)
    if s is None or e is None or e <= s:
        return None
    return (e - s) / DAY


def early_days(lot: Mapping, now: float) -> float:
    o = _f(_detail(lot).get("early_days"))
    if o is not None and o >= 0:
        return o
    life = lifetime_days(lot, now)
    return float(EARLY_DAYS_LONG if life is not None and life > LONG_LIVED_DAYS else EARLY_DAYS_SHORT)


def margin(lot: Mapping) -> float:
    """Safety margin (USD): the larger of 10% of the lot's face value (no face value → last reported balance) and 2 USD; overridden by `detail.margin_usd`."""
    o = _f(_detail(lot).get("margin_usd"))
    if o is not None and o >= 0:
        return o
    base = _f(lot.get("amount"))
    if base is None:
        base = _f(lot.get("balance")) or 0.0
    return max(base * MARGIN_FRACTION, MARGIN_MIN_USD)


def spend_since(account: str, spends: Iterable[Mapping], since: float) -> Tuple[float, int]:
    """Spend (USD) recorded for this key since `since`, and the count of entries with tokens but no cost."""
    total, unknown = 0.0, 0
    for s in spends:
        if s.get("account") != account or (_f(s.get("at")) or 0.0) <= since:
            continue
        c = _f(s.get("cost_usd"))
        if c is None:
            unknown += 1
        else:
            total += max(c, 0.0)
    return total, unknown


def daily_spend(account: str, spends: Iterable[Mapping], now: float) -> float:
    total, _u = spend_since(account, spends, now - SPEND_WINDOW_DAYS * DAY)
    return total / SPEND_WINDOW_DAYS


def estimate(lot: Mapping, spends: Iterable[Mapping]) -> Optional[float]:
    """Estimated balance = last reported balance − spend recorded for this key since then (not below 0); no balance ever reported → None."""
    bal = _f(lot.get("balance"))
    if bal is None:
        return None
    used, _u = spend_since(str(lot.get("account") or ""), spends, _f(lot.get("reported_at")) or 0.0)
    return max(bal - used, 0.0)


def judge(lot: Mapping, spends: Sequence[Mapping], now: float, *, limit_hit_at: Optional[float] = None) -> dict:
    """How a credit lot looks right now → `{promote, usable, reliable, est, margin, days_left, projected_left, reason, reminders}`. Pure function.

    `limit_hit_at` = last time this key hit "insufficient balance / limit reached" (local `apikeys` state; a hit **after** the last balance report = estimate unreliable).
    `usable` = this lot is still worth touching (estimated balance > safety margin); `promote`: see the module header. Reminders (`reminders`) are text only; whether/when to send is the caller's job."""
    acct = str(lot.get("account") or "")
    est = estimate(lot, spends)
    mg = margin(lot)
    exp = expires_of(lot, now)
    days_left = (exp - now) / DAY if exp is not None else None
    rep = _f(lot.get("reported_at"))
    stale = rep is None or now - rep > STALE_DAYS * DAY
    hit_after = limit_hit_at is not None and (rep is None or limit_hit_at > rep)
    reliable = not stale and not hit_after
    daily = daily_spend(acct, spends, now)
    projected = (est - daily * days_left) if (est is not None and days_left is not None) else None
    out = {"account": acct, "lot": lot.get("lot"), "kind": lot.get("credit_kind"), "est": est, "margin": mg,
           "days_left": days_left, "projected_left": projected, "daily": daily, "reliable": reliable,
           "expires_at": exp, "promote": False, "usable": est is not None and est > mg, "reason": "", "reminders": []}
    out.update(face_view(lot, spends, now))
    rem: List[dict] = out["reminders"]
    if lot.get("status") not in (None, "active"):
        out.update(usable=False, reason="this lot is already %s" % lot.get("status"))
        return out
    if exp is not None and exp <= now:
        out.update(usable=False, reason="expired (%s)" % _day(exp))
        return out
    if lot.get("credit_kind") != "gift" or str(lot.get("currency") or "USD") != "USD":
        out["reason"] = "not a gifted USD credit; no early spending"
        return out
    if est is None or days_left is None:
        out["reason"] = "no balance reported / expiry unknown; no early spending"
        return out
    used_since = spend_since(acct, spends, rep or 0.0)[0]
    if stale:
        out["reason"] = "balance was reported %s (more than %d days ago); estimate unreliable, no early spending" % (_day(rep) if rep else "?", STALE_DAYS)
        if used_since > 0:
            rem.append({"kind": "refresh_balance", "text": "%s: gifted credit balance not refreshed for %d days while the key is in use; please refresh the balance"
                                                           % (acct, STALE_DAYS)})
        return out
    if hit_after:
        out.update(usable=False, reason="hit \"insufficient balance / limit reached\" after the balance report: this key was spent elsewhere too, estimate unreliable")
        rem.append({"kind": "refresh_balance", "text": "%s: estimated %.2f USD left yet hit insufficient balance; the key is used elsewhere too, please refresh the balance"
                                                       % (acct, est)})
        return out
    if est <= mg:
        out["reason"] = "estimated balance %.2f ≤ safety margin %.2f; this lot is left alone" % (est, mg)
        rem.append({"kind": "at_margin", "text": "%s: gifted credit estimated at only %.2f USD left (safety margin %.2f); pausing its use"
                                                 % (acct, est, mg)})
        return out
    window = early_days(lot, now)
    if days_left > window:
        out["reason"] = "%.1f days to expiry (> %g days); ranked by normal usage" % (days_left, window)
        return out
    if projected is None or projected <= mg:
        out["reason"] = "at the last %d days' usage (%.2f/day) it will be used up before expiry; no need to spend early" % (SPEND_WINDOW_DAYS, daily)
        return out
    out.update(promote=True, reason="%.1f days to expiry and %.2f USD would be left at normal usage → promoted ahead of subscription accounts, until only %.2f remains"
                                    % (days_left, projected, mg))
    if days_left <= REMIND_DAYS:
        rem.append({"kind": "promoting", "text": "%s: gifted credit expires %s; already prioritizing it, expect %.2f USD left"
                                                 % (acct, _day(exp), projected)})
    return out


def face_view(lot: Mapping, spends: Sequence[Mapping], now: float) -> dict:
    """The numbers the dashboard / HA shows (decision 2026-12-06 n4 item 3): face / used / remaining / expiry date / next grant date, each with source and time. Pure function.
    `remaining_basis`: `reported` = exactly the balance reported from the billing page / by hand (via `source`, at `reported_at`);
    `estimated` = reported balance − spend recorded in the ledger since then (`spent_since`); `unknown` = no balance ever reported.
    `used` = face − remaining (face or remaining unknown → None, ⛔ not 0)."""
    acct = str(lot.get("account") or "")
    bal, face, rep = _f(lot.get("balance")), _f(lot.get("amount")), _f(lot.get("reported_at"))
    spent, _u = spend_since(acct, spends, rep or 0.0) if bal is not None else (0.0, 0)
    est = None if bal is None else max(bal - spent, 0.0)
    basis = "unknown" if bal is None else ("estimated" if spent > 0 else "reported")
    cyc = cycle_of(lot)
    return {"face": face, "balance": bal, "remaining": est, "remaining_basis": basis, "spent_since": spent,
            "used": (max(face - est, 0.0) if face is not None and est is not None else None),
            "reported_at": rep, "source": lot.get("source"), "currency": lot.get("currency") or "USD",
            "expires_at": expires_of(lot, now), "cycle": cyc, "next_grant_at": next_grant_at(lot, now)}


def _day(ts: Optional[float]) -> str:
    return time.strftime("%Y-%m-%d", time.localtime(ts)) if ts else "?"


def key_view(account: str, lots: Sequence[Mapping], spends: Sequence[Mapping], now: float, *,
             limit_hit_at: Optional[float] = None) -> dict:
    """All lots of one key → `{tier, promote, usable, sort, judged, reason}`. Pure function.
    tier: a promoted gift → 1; a gift still usable → 2; a purchased lot still usable → 3; a postpaid lot / no lot registered at all → 4 (real money; limits set on the vendor platform);
    all registered lots are monthly renewing and all expired this period (next one not read yet) → same as nothing registered, 4 (decision 2026-12-06 n5: nothing registered = used as postpaid);
    lots registered but every one at the margin / expired, and no postpaid lot → unusable (`usable=False`). sort = within a tier, earliest expiry first."""
    mine = [lot for lot in lots if lot.get("account") == account and lot.get("credit_kind") in ("gift", "purchased", "postpaid")]
    judged = [judge(lot, spends, now, limit_hit_at=limit_hit_at) for lot in mine]
    if not mine:
        return {"account": account, "tier": TIER_POSTPAID, "promote": False, "usable": True, "sort": math.inf,
                "judged": [], "reason": "no credit lot registered: treated as postpaid (limits configured on the vendor platform)"}
    if all(j["cycle"] is not None and j["expires_at"] is not None and j["expires_at"] <= now for j in judged) and not any(
            lot.get("credit_kind") == "postpaid" for lot in mine):
        return {"account": account, "tier": TIER_POSTPAID, "promote": False, "usable": True, "sort": math.inf,
                "judged": judged, "reason": "the monthly renewing lot expired this period and the next one (from %s) has not been read yet: same as nothing registered, treated as postpaid (limits configured on the vendor platform)"
                                            % _day(max(j["expires_at"] for j in judged))}
    prom = [j for j in judged if j["promote"]]
    if prom:
        first = min(prom, key=lambda j: j["expires_at"] or math.inf)
        return {"account": account, "tier": TIER_PROMOTED, "promote": True, "usable": True,
                "sort": first["expires_at"] or math.inf, "judged": judged, "reason": first["reason"]}
    for tier, kind in ((TIER_GIFT, "gift"), (TIER_PURCHASED, "purchased")):
        live = [j for j in judged if j["kind"] == kind and j["usable"]]
        if live:
            first = min(live, key=lambda j: j["expires_at"] or math.inf)
            return {"account": account, "tier": tier, "promote": False, "usable": True,
                    "sort": first["expires_at"] or math.inf, "judged": judged,
                    "reason": "%s credit estimated at %.2f left" % ("gifted" if kind == "gift" else "purchased", first["est"] or 0.0)}
    if any(lot.get("credit_kind") == "postpaid" and lot.get("status") in (None, "active") for lot in mine):
        return {"account": account, "tier": TIER_POSTPAID, "promote": False, "usable": True, "sort": math.inf,
                "judged": judged, "reason": "postpaid (real money; limits configured on the vendor platform)"}
    return {"account": account, "tier": None, "promote": False, "usable": False, "sort": math.inf, "judged": judged,
            "reason": "every registered lot is at its safety margin / expired / unreliable: not using this key for now (" +
                      "; ".join(str(j["reason"]) for j in judged) + ")"}


def paid_order(accounts: Sequence[str], lots: Sequence[Mapping], spends: Sequence[Mapping], now: float, *,
               limit_hits: Optional[Mapping[str, float]] = None) -> List[dict]:
    """Several keys of one vendor's paid tier → `key_view` list ordered by design §2.5, 1→4 (unusable ones last; callers skip them). Pure function."""
    hits = limit_hits or {}
    views = [key_view(a, lots, spends, now, limit_hit_at=hits.get(a)) for a in accounts]
    idx = {a: i for i, a in enumerate(accounts)}
    return sorted(views, key=lambda v: (0 if v["usable"] else 1, v["tier"] or 9, v["sort"], idx[v["account"]]))


# ───────────────────────── Local copy (the account-picking hot path reads only this) ─────────────────────────
def mirror_path(d: Optional[str] = None) -> str:
    """Local credit copy: same dir as the ledger pending queue (`ledger.outbox_dir`; host root unknown → raises `paths.HostRootUnset`)."""
    from model_accounts import ledger as _L  # noqa: PLC0415
    return os.path.join(d or _L.outbox_dir(), MIRROR_NAME)


def sync(cli, *, d: Optional[str] = None, now: Optional[float] = None) -> dict:
    """Ledger → local copy (every credit lot + paid-key spend over the last `SPEND_WINDOW_DAYS` days and since each lot's balance report). Cannot connect → raises (caller reports)."""
    from model_accounts import ledgerdb as _D  # noqa: PLC0415
    from model_accounts import apikeys as _K  # noqa: PLC0415
    from model_accounts._internal import atomicio  # noqa: PLC0415
    now = time.time() if now is None else now
    lots = _D.read_credits(cli)
    reported = [_f(x.get("reported_at")) for x in lots if _f(x.get("reported_at")) is not None]
    since = min([now - SPEND_WINDOW_DAYS * DAY] + reported)
    spends = _D.read_usage_spend(cli, accounts=list(_K.KEYS), since=since)
    doc = {"version": 1, "synced_at": now, "lots": lots, "spends": spends}
    path = mirror_path(d)
    atomicio.write_text_atomic(path, json.dumps(doc, ensure_ascii=False) + "\n", mode=0o600)
    return {"path": path, "lots": len(lots), "spends": len(spends)}


def load_mirror(*, d: Optional[str] = None, now: Optional[float] = None) -> dict:
    """→ `{ok, lots, spends, age_s, why}`; missing / unreadable / too old → `ok=False` (callers treat it as "unreliable": no early spending). ⛔ Never raises."""
    now = time.time() if now is None else now
    try:
        with open(mirror_path(d), encoding="utf-8") as fh:
            doc = json.load(fh)
    except Exception as e:  # noqa: BLE001 —— host root unknown / no file / unreadable: all mean "no copy"
        return {"ok": False, "lots": [], "spends": [], "age_s": None, "why": "no local credit copy (%s)" % type(e).__name__}
    if not isinstance(doc, dict):
        return {"ok": False, "lots": [], "spends": [], "age_s": None, "why": "credit copy unreadable"}
    age = now - (_f(doc.get("synced_at")) or 0.0)
    lots = [x for x in doc.get("lots") or [] if isinstance(x, dict)]
    spends = [x for x in doc.get("spends") or [] if isinstance(x, dict)]
    if age > MIRROR_MAX_AGE_S or age < -300:
        return {"ok": False, "lots": lots, "spends": spends, "age_s": age,
                "why": "credit copy not refreshed for %.0f minutes (limit %d minutes): estimate unreliable" % (age / 60, MIRROR_MAX_AGE_S // 60)}
    return {"ok": True, "lots": lots, "spends": spends, "age_s": age, "why": ""}


def promoted(family: str, *, now: Optional[float] = None, mirror: Optional[Mapping] = None,
             key_state: Optional[Mapping] = None) -> Dict[str, dict]:
    """Keys of this vendor that should rank ahead of the subscription tier right now → `{account id: key_view}`. Copy unreliable → empty (⛔ no early spending). ⛔ Never raises."""
    try:
        from model_accounts import apikeys as _K  # noqa: PLC0415
        now = time.time() if now is None else now
        mirror = load_mirror(now=now) if mirror is None else mirror
        if not mirror.get("ok"):
            return {}
        accts = [k.account for k in _K.keys_of(family)]
        hits = {a: _f(((key_state or {}).get(a) or {}).get("limit_at")) for a in accts}
        views = paid_order(accts, mirror["lots"], mirror["spends"], now,
                           limit_hits={a: h for a, h in hits.items() if h is not None})
        return {v["account"]: v for v in views if v["promote"] and v["usable"]}
    except Exception:  # noqa: BLE001
        return {}


def paid_gate(account: str, *, now: Optional[float] = None, mirror: Optional[Mapping] = None,
              key_state: Optional[Mapping] = None) -> str:
    """Should the paid tier (not the "spend early" path) skip this key → reason (empty = do not skip). Copy fresh and every lot registered for this key is at its safety margin /
    expired / unreliable (`key_view.usable=False`) → skip (design §2.5: "estimated balance already at the safety margin → not using this key for now").
    Copy missing / too old → do not skip (nothing registered = postpaid, limits configured on the vendor platform; ⛔ do not close the paid tier just because credit is invisible). ⛔ Never raises."""
    try:
        now = time.time() if now is None else now
        mirror = load_mirror(now=now) if mirror is None else mirror
        if not mirror.get("ok"):
            return ""
        hit = _f(((key_state or {}).get(account) or {}).get("limit_at"))
        v = key_view(account, mirror["lots"], mirror["spends"], now, limit_hit_at=hit)
        return "" if v["usable"] else v["reason"]
    except Exception:  # noqa: BLE001
        return ""

