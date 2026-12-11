# -*- coding: utf-8 -*-
"""model_accounts.windowgate -- the "window gate" for the Claude quota-header probe: should this account be probed this tick (pure function).

Spec: `docs/design/quota.md` §4 (dev-harness design `docs/design/model-accounts.md` §13.3; decision U-b, 2026-11-30:
"every 2 minutes while a window is open, no probe when no window is open and nobody is using it, 15 minutes after hitting the limit").

## Why a gate
The probe is a real request (`max_tokens=1`) and may **open** a 5-hour / weekly window that was not open -- that would be making a "pre-warm" decision on the owner's behalf
(dev-harness `docs/design/decider-shadow.md` §13 is evaluating whether to pre-warm; the collector must not preempt that). Measurements cannot tell whether the probe opens a window, so the design assumes it does.

## Rules (`decide`)
1. This account is at the limit right now (`rejected_until` in the future) -> the numbers will not change before the reset, only guard against early recovery: once per `PROBE_REJECTED_S`;
2. Otherwise look at each window of this account **that has a reset time** (latest reading from any source):
   · all still open (reset time in the future) -> once per `PROBE_PERIOD_S`;
   · some window past its reset time -> probe as usual only if usage evidence was seen **after** it; otherwise no probe (the board says "reset at HH:MM, unused since" -- a fact, not 0);
   · no reading with a reset time at all: usage evidence seen -> probe as usual; never seen -> no probe (knowing nothing, wait for someone to use it / a fallback report to bring the first reading).
3. Usage evidence = records of the pool handing this account out, fallback reports from any machine, real probes while picking, rate-limit hits -- **the collector's own probes do not count** (filtering is the caller's job, `collect`).
A window the server does not report (Max accounts have no 5-hour window) has no reset time and does not take part in rule 2 (never treat it as "window closed").
"""
from __future__ import annotations

import time
from typing import Iterable, Mapping, Optional, Sequence

#: How often to probe while a window is open (decision U-b).
PROBE_PERIOD_S = 120
#: How often to probe after hitting the limit (only guards against early recovery).
PROBE_REJECTED_S = 900
#: How far back usage evidence counts (one week = length of the weekly window): older "someone used it" says nothing about now; never opens the gate on it.
EVIDENCE_MAX_AGE_S = 7 * 86400


def _hm(ts: float) -> str:
    return time.strftime("%m-%d %H:%M", time.localtime(ts))


def decide(*, readings: Sequence[Mapping], evidence_at: Iterable[float], last_probe_at: Optional[float],
           rejected_until: Optional[float], now: float) -> dict:
    """-> `{probe, eligible, interval, reason, next_at}`. `eligible` = the gate is open (regardless of whether the period has elapsed); `probe` = probe this tick.

    `readings`: latest reading per window of this account (any source; needs `window` / `resets_at`); `evidence_at`: times of usage evidence
    (excluding the collector's own probes); `last_probe_at`: when the collector last probed this account (never = None)."""
    ev = sorted(float(e) for e in evidence_at if e is not None and now - float(e) <= EVIDENCE_MAX_AGE_S)
    interval = PROBE_PERIOD_S
    if rejected_until is not None and rejected_until > now:
        interval = PROBE_REJECTED_S
        eligible, reason = True, "at the limit (resets %s): once every %d s, only to catch early recovery" % (_hm(rejected_until), PROBE_REJECTED_S)
    else:
        known = [r for r in readings if isinstance(r.get("resets_at"), (int, float)) and r["resets_at"] > 0]
        closed = [r for r in known if r["resets_at"] <= now]
        if closed:
            last_reset = max(float(r["resets_at"]) for r in closed)
            names = ",".join(sorted(str(r.get("window")) for r in closed))
            if any(e > last_reset for e in ev):
                eligible, reason = True, "%s reset at %s, used since: probe as usual" % (names, _hm(last_reset))
            else:
                eligible, reason = False, "%s reset at %s, unused since: no probe (the probe would open a window)" % (names, _hm(last_reset))
        elif known:
            eligible, reason = True, "all windows open: once every %d s" % PROBE_PERIOD_S
        elif ev:
            eligible, reason = True, "no reading with a reset time yet, but usage seen: probe as usual"
        else:
            eligible, reason = False, "no reading at all and no usage seen: no probe (the probe would open a window)"
    due = last_probe_at is None or now - float(last_probe_at) >= interval
    return {"probe": eligible and due, "eligible": eligible, "interval": interval, "reason": reason,
            "next_at": None if last_probe_at is None else float(last_probe_at) + interval}
