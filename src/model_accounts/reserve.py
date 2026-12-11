# -*- coding: utf-8 -*-
"""model_accounts.reserve -- an account's "reserve line": once a window's usage reaches the line, the pool stops handing
this account to any automated task (the remainder is kept for the owner's own use).

Spec `docs/design/pick.md` §2a (area `pick`). Origin: design decision of 2026-12-05 (task q-poolnext n2, effective for
both dev-harness and Gideon): "claude:claude (Max 20x): once 7-day weekly usage is >= 90%, stop handing it to any
automated task (treat as unavailable, move to the next entry in the order); keep it for the owner. claude:claude_all
(Max 5x): may be used up, no reserve line."

## Rules (the only copy in the pool; callers / other modules do not re-implement them)
- **Registry** `RESERVES[account id] = {"windows": {window: percent}, "by", "why"}` (default = no reserve line). Window names
  match the readings: Claude `5h` / `7d`; `7d` also covers the per-model weekly axes (`7d_<model>`, `week_models` in the
  quota headers) -- any weekly axis reaching the line counts as reaching it.
- **Reached** `hit(account, decision)`: used **>=** line (the decision says ">= 90%"). A decision has the shape of
  `quotahdr.decide` / `probe.decide` (`session_pct` / `week_pct` / `week_models` / `resets`). `hit` does not judge windows
  with no number (neither "reached" nor "not reached"); `apply` treats them as "cannot probe".
- **When picking** `apply(account, decision)`: if the decision was not already unusable and the line is reached ->
  `usable=False` + `reserved` (which window, how much used, the line, reset time) + a reason starting with `REASON_PREFIX` +
  `reset_at` = that window's reset time. `failover.quota_state` therefore lands in the "no quota" bucket (unusable for
  automated tasks), and the display layer can tell "reserve line reached" from "exhausted" via `reserved`. Decisions that
  were already unusable (rate limited / used up / auth failure) are returned unchanged: those are harder facts.
  A window with a registered line whose **usage cannot be read** (`unread`) -> `usable=False` + `quota_unknown=True` +
  `reserve_unknown` (= the "cannot probe" state: `failover.quota_state` says unknown, picking ranks it after confirmed
  usable accounts, `pick_for` probes live first); never treated as "below the line" (dev-review v0.6.1 #22).
  Hooked into `claudepool._sub_choice` (generic Claude picking), `pool._fresh_probe` (D1 live probe), and
  `balance.probe_account` (the legacy dev-harness interface: pick-account / switching / read-only inspection all go
  through it).
- **Enough to finish?** `cap(account, window, limit)` = min(limit, line): `pool._enough` lowers the reading's limit to the
  line before judging => "used + estimate > line" = not enough (using `taskcost.enough`'s constant-rate rule: the part
  after a window resets before the task finishes still counts toward the next window).
- **Board** `board_cell(account, window, cell)`: cells with a registered line get `reserve_pct`, `reserved` (line <= used <
  100; fully used is "exhausted", not "reserve line reached"), and `reserve_note` when reached (HA / Gideon only display
  it; do not re-judge in templates).

## Which families
Families in `FAMILIES`: **all** their picking entry points honour the reserve line (Claude: `claudepool` / `pool.pick_for` /
`balance` / `failover`). Other families (codex `codexpool.pick`, agy `agypool.pick`) **do not yet** check it when picked
directly, only via `cap` when going through `pool.pick_for` -- so the registry may only list accounts of these families
(locked by `tests/test_reserve.py`; registering an account not honoured by every entry point = silently ineffective).
"""
from __future__ import annotations

from typing import Dict, Mapping, Optional

#: Reserve lines (account id -> window -> percent). By default there is none: not in the table = may be used up
#: (claude_all deliberately has none).
RESERVES: Dict[str, dict] = {
    "claude:claude": {"windows": {"7d": 90.0}, "by": "decision 2026-12-05",
                      "why": "the Max 20x account: at 90% weekly usage the rest is kept for the owner, "
                             "no more automated tasks"},
}
#: Families whose every picking entry point honours reserve lines (the registry may only list their accounts).
FAMILIES = ("claude",)
#: Prefix of the decision `reason` when the line is reached (lets display / logs tell "reserve line reached" from
#: "exhausted").
REASON_PREFIX = "reserve line reached"


def lines(account: str) -> Dict[str, float]:
    """Account -> `{window: line}` (not registered -> empty)."""
    row = RESERVES.get(str(account or "")) or {}
    return {str(w): float(v) for w, v in (row.get("windows") or {}).items()}


def _base(window: str) -> str:
    """`7d_opus` -> `7d`; `7d@gemini` -> `7d` (per-model weekly axes and grouped windows map to one window name)."""
    return str(window or "").split("@", 1)[0].split("_", 1)[0]


def line(account: str, window: str) -> Optional[float]:
    """This account's reserve line for this window (not registered -> None)."""
    ls = lines(account)
    w = str(window or "")
    return ls.get(w, ls.get(_base(w)))


def cap(account: str, window: str, limit: Optional[float]) -> Optional[float]:
    """Limit used to judge "enough": min(original limit, reserve line) (not registered -> original limit; original limit
    unknown -> the line)."""
    ln = line(account, window)
    if ln is None:
        return limit
    return ln if limit is None else min(float(limit), ln)


def _num(v) -> Optional[float]:
    if v is None or isinstance(v, bool) or not isinstance(v, (int, float)):
        return None
    return float(v)


def _why(account: str) -> str:
    row = RESERVES.get(str(account or "")) or {}
    return "%s:%s" % (row.get("by") or "?", row.get("why") or "kept for the owner")


def hit(account: str, decision: Optional[Mapping]) -> Optional[dict]:
    """The window in the decision that reached its reserve line (the most used one) -> `{"window", "used", "line",
    "reset_at", "why"}`; not reached / not registered -> None. Pure function."""
    if not lines(account) or not isinstance(decision, Mapping):
        return None
    d = decision
    resets = d.get("resets") if isinstance(d.get("resets"), Mapping) else {}
    wm = d.get("week_models") if isinstance(d.get("week_models"), Mapping) else {}
    axes = [("5h", d.get("session_pct")), ("7d", d.get("week_pct"))]
    axes += [(str(k) if str(k).startswith("7d") else "7d_%s" % k, v) for k, v in sorted(wm.items())]
    best = None
    for w, v in axes:
        used, ln = _num(v), line(account, w)
        if used is None or ln is None or used < ln:
            continue
        if best is None or used > best["used"]:
            ra = _num(resets.get(w))
            if ra is None:
                ra = _num(resets.get(_base(w)))
            best = {"window": w, "used": used, "line": ln, "reset_at": ra,
                    "why": "%s: %s used %g%% >= %g%%, no more automated tasks (%s)" % (REASON_PREFIX, w, used, ln,
                                                                                    _why(account))}
    return best


def unread(account: str, decision: Optional[Mapping]) -> list:
    """Windows with a registered line whose usage is missing from the decision (`7d` checks `week_pct` and `week_models`,
    `5h` checks `session_pct`). Pure function."""
    if not isinstance(decision, Mapping):
        return sorted(lines(account))
    wm = decision.get("week_models") if isinstance(decision.get("week_models"), Mapping) else {}
    have = {"5h": [decision.get("session_pct")], "7d": [decision.get("week_pct"), *wm.values()]}
    return [w for w in sorted(lines(account)) if not any(_num(v) is not None for v in have.get(_base(w), []))]


def apply(account: str, decision: Optional[Mapping]) -> dict:
    """Run a picking decision through the reserve lines -> new decision (the original is not modified). Already unusable /
    below the line -> unchanged (a copy); a lined window with unreadable usage -> "cannot probe" (`quota_unknown`, see the
    module docstring). Pure function."""
    d = dict(decision or {})
    if d.get("usable") is False or d.get("ok") is False:
        return d
    h = hit(account, d)
    if h is None:
        miss = unread(account, d)
        if miss:
            d.update(usable=False, quota_unknown=True, reserve_unknown=miss,
                     reason="reserve line undecidable: usage of %s unreadable (original decision: %s) -- treated as "
                            "\"cannot probe\", never as below the line"
                            % ("/".join(miss), str(d.get("reason") or "usable")[:120]))
        return d
    d.update(usable=False, reserved=h, reason=h["why"], reset_at=h["reset_at"])
    return d


def is_reserved(decision: Optional[Mapping]) -> bool:
    """Whether this decision is "reserve line reached" (as opposed to exhausted)."""
    return isinstance(decision, Mapping) and isinstance(decision.get("reserved"), Mapping)


def board_cell(account: str, window: str, cell: Mapping) -> dict:
    """Board cell (result of `quotaboard.select`) -> with reserve info: `reserve_pct` (when registered), `reserved`
    (used >= line), `reserve_note`. Pure function."""
    out = dict(cell)
    ln = line(account, window)
    if ln is None:
        return out
    used = _num(out.get("used_pct"))
    out["reserve_pct"] = ln
    out["reserved"] = bool(used is not None and ln <= used < 100)     # fully used = exhausted, never "reserve line reached"
    if out["reserved"]:
        out["reserve_note"] = "%s: used %g%% >= %g%%, no more automated tasks (%s)" % (REASON_PREFIX, used, ln, _why(account))
    return out


def table() -> dict:
    """The whole registry (for `model-accounts task plans`)."""
    return {k: {"windows": dict(v.get("windows") or {}), "by": v.get("by"), "why": v.get("why")}
            for k, v in RESERVES.items()}
