# -*- coding: utf-8 -*-
"""model_accounts.quotaboard -- quota board: for each account and window, "which reading to show, whether it is stale, and why" (pure rule functions + one read-only ledger assembly).

Spec: `docs/design/quota.md` §1 / §3 (dev-harness design `docs/design/model-accounts.md` §13.4 / §13.7; decision U-a: HA keeps reading server `:8765`,
the Gideon exporter calls this and puts it verbatim under the `accounts` key of `/status`; HA / the exporter must not decide anything again).

## Rules (per account x window, `select`)
1. **Drop old readings from a rolled-over window first**: for the same account and window, a reading whose reset time is more than half a window earlier than the latest one (`SUPERSEDED_FRACTION` x window length) belongs to the previous window and is dropped
   (window length from `window_seconds`; skipped when the length is unknown);
2. Of the rest **the newest wins** (by capture time), primary and fallback sources alike (while an interactive session is active the statusline is second-level fresh, newer than the 2-minute probe, so it is shown);
3. **Past the reset time** -> clear the percentage, keep the old value in `before_reset`, and say "reset at HH:MM, no newer reading since" (never guess post-reset usage);
4. **Primary source silent** (judged per cell; one account's error does not taint the whole provider): the collector itself has not **run** for more than `PRIMARY_STALE_CYCLES` periods (`PRIMARY_PERIOD_S`)
   (the collector's last run in the ledger `collector` table; never judged by "is the C2 reading fresh" -- real probes while picking are also recorded as C2 and would hide a dead collector) -> `primary_stale`;
   the collector is running, but this cell has no primary-source reading for more than `PRIMARY_STALE_CYCLES` of **this account's** periods (a limited Claude account counts the window gate's 15 minutes),
   and the window gate did not deliberately skip it -> also `primary_stale`. The reason carries the collector's error for this account / why the window gate did not probe (`note`);
5. **Too old**: the displayed reading is older than `NO_DATA_AFTER_S` -> `stale`, "no newer data since" (Gideon's existing wording);
6. **A window the server does not report** (the reading itself is "unreadable + reason") -> pass the reason through; never write 0.
7. **The account-wide unreadable cell** (window name `ACCOUNT_WIDE_WINDOW`: the "unreadable + reason" recorded when one codex read fails as a whole / no credentials, not a real window)
   only means "that read failed": if the same account later reads a number in any other window (later capture time) -> this cell is over and stays off the board (`board`, rule
   `account_wide_superseded`; otherwise it would forever be the newest row of the account's "all" window and turn into a false "no newer data since" alert on HA after 6 hours).
   If it never reads successfully afterwards -> shown as usual with the reason and staleness.
8. **Reserve line** (`reserve.board_cell`, decided 2026-12-05): accounts with a registered reserve line carry `reserve_pct` / `reserved` (line <= used < 100; full = exhausted) / `reserve_note` per cell,
   and `reserve` per account (`reserved` = some cell reached the line) -- HA uses it to show "at reserve line (kept for the owner)", never "exhausted".
The API-key accounts additionally carry the credit verdict (`credit.key_view`: which paid tier, whether it is being used early; each lot `CREDIT_LOT_KEYS`: face value / used / remaining /
expiry date / next grant date, with remaining's basis `remaining_basis` + `source` and time `reported_at`).
"""
from __future__ import annotations

import time
from typing import Dict, Iterable, List, Mapping, Optional, Sequence

#: Primary source per provider (numbering from design §13.2; all other sources are fallbacks).
PRIMARY_SOURCES = {"claude": "C2", "codex": "X1", "agy": "A1"}
#: Collector name of each primary source (`<machine>:<this>` in the ledger `collector`; the same name `collect` writes).
COLLECTOR_OF_SOURCE = {"C2": "claude-probe", "X1": "codex-read", "A1": "agy-usage"}
#: Length of one primary-source period (the server job ticks every 2 minutes, design §13.3).
PRIMARY_PERIOD_S = 120
#: No reading for more than this many periods = primary source silent (= 6 minutes, design §13.4).
PRIMARY_STALE_CYCLES = 3
#: Displayed reading older than this = "no newer data since" (design §13.4, Gideon's existing wording).
NO_DATA_AFTER_S = 6 * 3600
#: Reset time earlier than the latest one by this many window lengths = a reading from the previous window.
SUPERSEDED_FRACTION = 0.5
WINDOW_SECONDS = {"5h": 5 * 3600, "7d": 7 * 86400}
#: Window name of the cell recorded when the whole account is unreadable (what `ledgermirror.codex_quota` / `collect.collect_codex` write; locked by
#: `tests/test_quota_board.py::test_account_wide_error_cell_is_dropped_once_a_later_read_succeeds`)。
ACCOUNT_WIDE_WINDOW = "all"
#: Fields given for each credit lot of each key on the board (`credit.judge` + `credit.face_view`; decision 2026-12-06 n4 item 3: face value / used / remaining /
#: expiry date / next grant date, with source and time). HA / Gideon only display these; templates never compute used / next grant themselves.
CREDIT_LOT_KEYS = ("lot", "kind", "currency", "face", "used", "remaining", "remaining_basis", "balance", "spent_since",
                   "reported_at", "source", "expires_at", "next_grant_at", "cycle", "est", "reliable", "promote", "reason")


def family(account: str) -> str:
    return str(account or "").split(":", 1)[0]


def window_seconds(name: str) -> Optional[int]:
    """Window name -> window length in seconds (`7d@gemini` uses the part before `@`; `300m` style in minutes); unknown -> None."""
    base = str(name or "").split("@", 1)[0]
    if base in WINDOW_SECONDS:
        return WINDOW_SECONDS[base]
    if base.endswith("m") and base[:-1].isdigit():
        return int(base[:-1]) * 60
    return None


def _f(v) -> Optional[float]:
    if v is None or isinstance(v, bool):
        return None
    try:
        return float(v)
    except (TypeError, ValueError):
        return None


def _hm(ts: Optional[float]) -> str:
    return time.strftime("%m-%d %H:%M", time.localtime(ts)) if ts else "?"


def select(readings: Sequence[Mapping], *, now: float, primary: str = "", primary_note: str = "",
           collector_run_at: Optional[float] = None, period: float = PRIMARY_PERIOD_S, gate_skipped: bool = False) -> dict:
    """All readings for one account and window (latest per source) -> the cell to display. Pure function.
    `collector_run_at` = last run of the primary-source collector (none = never ran); `period` = this account's primary-source period (limited Claude accounts = the window gate's slow period);
    `gate_skipped` = the window gate deliberately did not probe this account this tick; `primary_note` = the collector's error for this account / why the window gate did not probe (goes into the reason / `note`)."""
    rows = [r for r in readings if _f(r.get("captured_at")) is not None]
    if not rows:
        return {"used_pct": None, "null_reason": "no readings at all", "stale": True, "stale_reason": "no readings at all",
                "primary_stale": bool(primary), "source": None, "captured_at": None}
    win = str(rows[0].get("window") or "")
    wl = window_seconds(win)
    resets = [_f(r.get("resets_at")) for r in rows if _f(r.get("resets_at"))]
    if wl and resets:
        cut = max(resets) - SUPERSEDED_FRACTION * wl
        rows = [r for r in rows if _f(r.get("resets_at")) is None or _f(r.get("resets_at")) >= cut]
    best = max(rows, key=lambda r: (_f(r.get("captured_at")), str(r.get("source") or "")))
    cap = _f(best.get("captured_at"))
    pct = _f(best.get("used_pct"))
    ra = _f(best.get("resets_at"))
    out = {"used_pct": pct, "null_reason": best.get("null_reason") or None, "resets_at": ra, "captured_at": cap,
           "host": best.get("host") or "", "source": best.get("source"), "identity": best.get("identity") or "",
           "before_reset": None, "stale": False, "stale_reason": None, "primary_stale": False}
    raw = best.get("raw") if isinstance(best.get("raw"), Mapping) else {}
    if "remaining_fraction" in raw:
        out["remaining_fraction"] = raw.get("remaining_fraction")
    if ra is not None and ra <= now and pct is not None:
        out.update(used_pct=None, before_reset=pct,
                   null_reason="reset at %s, no newer reading since (post-reset usage is not guessed)" % _hm(ra))
    reasons = []
    run_limit = PRIMARY_PERIOD_S * PRIMARY_STALE_CYCLES
    limit = max(float(period or PRIMARY_PERIOD_S), PRIMARY_PERIOD_S) * PRIMARY_STALE_CYCLES
    if primary:
        prim = [_f(r.get("captured_at")) for r in readings if r.get("source") == primary and _f(r.get("captured_at"))]
        last = max(prim) if prim else None
        tail = ":%s" % primary_note if primary_note else ""
        if collector_run_at is None or now - collector_run_at > run_limit:
            out["primary_stale"] = True
            reasons.append("primary source %s collector %s%s" % (primary, "never ran" if collector_run_at is None else
                                                  "not run for %d minutes" % int((now - collector_run_at) // 60), tail))
        elif not gate_skipped and (last is None or now - last > limit):
            out["primary_stale"] = True
            reasons.append("primary source %s %s%s" % (primary, "never read" if last is None else
                                             "no reading for %d minutes" % int((now - last) // 60), tail))
        elif primary_note:
            out["note"] = primary_note
    if cap is not None and now - cap > NO_DATA_AFTER_S:
        out["stale"] = True
        reasons.append("no newer data since (latest is %d hours old, %s)" % (int((now - cap) // 3600), best.get("source")))
    out["stale_reason"] = ";".join(reasons) or None
    return out


def account_wide_superseded(rows: Sequence[Mapping], others: Sequence[Mapping]) -> bool:
    """Readings `rows` of the account-wide cell (`ACCOUNT_WIDE_WINDOW`) vs readings `others` of the same account's other windows -> whether this cell is over
    (another window has a reading captured later than this cell's latest = a successful read since). Pure function."""
    last = max((_f(r.get("captured_at")) or 0.0 for r in rows), default=0.0)
    return any((_f(o.get("captured_at")) or 0.0) > last for o in others)


def _collector_view(collectors: Iterable[Mapping], account: str, source: str) -> tuple:
    """The primary-source collector (the most recently run across machines) -> `(last run, this account's period, window gate deliberately skipped this account this tick, reason for this account)`."""
    suffix = COLLECTOR_OF_SOURCE.get(source)
    if not suffix:
        return None, PRIMARY_PERIOD_S, False, ""
    notes = []
    runs = []
    skipped = False
    period = float(PRIMARY_PERIOD_S)
    for c in collectors:
        if not str(c.get("name") or "").endswith(":" + suffix):
            continue
        if _f(c.get("last_run_at")) is not None:
            runs.append(_f(c.get("last_run_at")))
        det = c.get("detail") if isinstance(c.get("detail"), Mapping) else {}
        gate = ((det.get("accounts") or {}).get(account) or {}) if isinstance(det.get("accounts"), Mapping) else {}
        if _f(gate.get("interval")):
            period = max(period, float(gate["interval"]))
        if gate.get("reason") and not gate.get("probe"):
            notes.append("window gate: %s" % gate["reason"])
            skipped = skipped or gate.get("eligible") is False
        if gate.get("ok") is False and c.get("error"):
            notes.append("collector %s failed for this account: %s" % (c.get("name"), c.get("error")))
    return (max(runs) if runs else None), period, skipped, ";".join(notes)


def board(raw: Mapping, *, now: Optional[float] = None, spends: Sequence[Mapping] = ()) -> dict:
    """Raw ledger rows (shape of `ledgerdb.read_board`) -> the whole board (shape from design §13.7). Pure function."""
    now = time.time() if now is None else now
    from model_accounts import apikeys as _K  # noqa: PLC0415
    from model_accounts import credit as _C  # noqa: PLC0415
    from model_accounts import reserve as _RV  # noqa: PLC0415
    quota = [r for r in raw.get("quota") or [] if isinstance(r, Mapping)]
    collectors = [c for c in raw.get("collectors") or [] if isinstance(c, Mapping)]
    credits = [c for c in raw.get("credits") or [] if isinstance(c, Mapping)]
    limits = [x for x in raw.get("limits") or [] if isinstance(x, Mapping)]
    accounts: Dict[str, dict] = {}

    def acct(a: str) -> dict:
        return accounts.setdefault(a, {"windows": {}, "limits": [], "credits": []})

    groups: Dict[tuple, List[Mapping]] = {}
    for r in quota:
        groups.setdefault((str(r.get("account")), str(r.get("window"))), []).append(r)
    for (a, w), rs in sorted(groups.items()):
        if w == ACCOUNT_WIDE_WINDOW and account_wide_superseded(
                rs, [r for (a2, w2), rs2 in groups.items() if a2 == a and w2 != w for r in rs2]):
            continue
        prim = PRIMARY_SOURCES.get(family(a), "")
        run_at, period, skipped, note = _collector_view(collectors, a, prim)
        # reserve line (`reserve.board_cell`): cells carry `reserve_pct` / `reserved`, HA shows "at reserve line" rather than "exhausted" (templates do not decide again)
        acct(a)["windows"][w] = _RV.board_cell(a, w, select(rs, now=now, primary=prim, primary_note=note,
                                                            collector_run_at=run_at, period=period, gate_skipped=skipped))
    for a, row in accounts.items():
        ls = _RV.lines(a)
        if ls:
            hits = sorted(w for w, c in row["windows"].items() if c.get("reserved"))
            row["reserve"] = {"lines": ls, "reserved": bool(hits), "windows": hits,
                              "note": row["windows"][hits[0]]["reserve_note"] if hits else None}
    for x in limits:
        until = _f(x.get("until_at"))
        if until is not None and until <= now:
            continue
        acct(str(x.get("account")))["limits"].append({"scope": x.get("scope"), "state": x.get("state"), "until": until,
                                                       "until_source": x.get("until_source"), "host": x.get("host"),
                                                       "note": x.get("note")})
    for c in credits:
        acct(str(c.get("account")))["credits"].append(dict(c))
    for a, sp in _K.KEYS.items():
        if any(c.get("account") == a for c in credits) or a in accounts:
            v = _C.key_view(a, credits, spends, now)
            acct(a)["credit_est"] = {"tier": v["tier"], "promote": v["promote"], "usable": v["usable"],
                                     "reason": v["reason"],
                                     "lots": [{k: j.get(k) for k in CREDIT_LOT_KEYS} for j in v["judged"]]}
    cols = {str(c.get("name")): {k: c.get(k) for k in ("last_run_at", "last_ok_at", "ok", "error", "host")}
            for c in collectors}
    return {"generated_at": now, "collectors": cols, "accounts": accounts}


def load(cli, *, now: Optional[float] = None) -> dict:
    """Read a board from the DB (read-only, never probes). Unreachable -> the host pgcli exception propagates (the caller reports it honestly; never return an empty board pretending there is no data)."""
    from model_accounts import apikeys as _K  # noqa: PLC0415
    from model_accounts import credit as _C  # noqa: PLC0415
    from model_accounts import ledgerdb as _D  # noqa: PLC0415
    now = time.time() if now is None else now
    raw = _D.read_board(cli)
    try:
        spends = _D.read_usage_spend(cli, accounts=list(_K.KEYS), since=now - 400 * _C.DAY)
        basis = ""
    except Exception as e:  # noqa: BLE001 -- the read-only role (harness_ro) cannot read the usage table: credit estimate uses only the reported balance, flagged
        spends, basis = [], "cannot read spend (%s): estimated credit balance = the most recently reported balance, later spend not deducted" % type(e).__name__
    b = board(raw, now=now, spends=spends)
    if basis:
        b["credit_note"] = basis
    return b
