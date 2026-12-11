# -*- coding: utf-8 -*-
"""model_accounts.agypool — account picking for the agy family (agy's own Gemini models): agy login → agy's Gemini API key.

Manual: `docs/design/legs.md` §8 (dev-harness design `docs/design/model-accounts.md` §2.3). By design, all four machines sign agy in to the same Google account
⇒ there is a single login quota; agy's key = a Google AI Studio Gemini API key ⇒ it can only run Gemini and is never a Claude fallback.
Caller: dev-harness's engine=agy pod (engine selection stays in dev-harness; this module only answers "login or key?"). agy's bundled Opus (slot ② of the Claude family) is still `agyleg`.

## Ladder (`pick`)
① Login: one zero-cost read of `agy -p /usage` (`collect.parse_agy_usage`; 1.4 s) — any Gemini-group window at 100% with a future reset time = this slot is unusable
   until that time; unreadable = undecidable → still try login first (never treated as exhausted nor as available — if a run hits the limit, agy reports a quota error and the caller `report`s it);
② Key: paid allowed, key present on the NAS, not blocked in the local ledger (`apikeys`) → env `GEMINI_API_KEY` (handed over only via a 0600 env file).
Exception: if the key holds gift credit that will expire before normal usage can spend it (`credit.promoted`) → the key goes before login (regardless of "paid allowed"; `no_keys` still applies).
"""
from __future__ import annotations

import os
import time
from typing import Callable, Dict, Mapping, Optional, Sequence

from model_accounts import apikeys as K
from model_accounts import ledger as L
from model_accounts.codexpool import TIER_PAID, TIER_SUB, Choice, Wait

FAMILY = "agy"
API_ACCOUNT = "agy-api:gemini"
#: Which quota group the login slot checks (agy's own models = the Gemini group; the Claude / GPT group is agy's bundled Opus and belongs to `agyleg`).
GROUP = "gemini"
#: Usage at or above this percentage = the group is full (agy reports the remaining fraction; full means 0 left).
FULL_PCT = 100.0


def read_usage(*, runner: Optional[Callable] = None) -> dict:
    """One zero-cost read of `/usage` → result of `collect.parse_agy_usage` (`ok` / `readings` / `error`). Never raises."""
    from model_accounts import agyauto  # noqa: PLC0415
    from model_accounts import collect as CO  # noqa: PLC0415
    binary = agyauto.agy_binary()
    if not binary:
        return {"ok": False, "readings": [], "error": "agy is not installed on this machine"}
    env = {k: v for k, v in os.environ.items() if k != "GEMINI_API_KEY"}
    r = (runner or CO._run)([binary, "-p", "/usage", "--output-format", "json"], env)
    if r.get("rc") != 0:
        return {"ok": False, "readings": [], "error": "agy /usage rc=%s" % r.get("rc")}
    return CO.parse_agy_usage(r.get("stdout") or "")


def login_blocked(usage: Mapping, *, now: float) -> Optional[float]:
    """Until when the Gemini group is full (not full / unreadable → None). Pure function."""
    if not usage.get("ok"):
        return None
    full = [float(r["resets_at"]) for r in usage.get("readings") or []
            if str(r.get("window") or "").endswith("@" + GROUP) and r.get("used_pct") is not None
            and float(r["used_pct"]) >= FULL_PCT and r.get("resets_at") and float(r["resets_at"]) > now]
    return max(full) if full else None


def pick(*, caller: str, allow_paid: bool, no_keys: bool = False, now: Optional[float] = None,
         usage: Optional[Mapping] = None, key_fetch: Optional[Callable[[str], str]] = None,
         key_state: Optional[Mapping] = None, mirror: Optional[Mapping] = None,
         tiers: Optional[Sequence[str]] = None, record: bool = True) -> object:
    """→ `codexpool.Choice` (`home` empty: agy does not switch accounts by directory) or `codexpool.Wait`. Never raises.
    `tiers`: only try these slots (`subscription` = login / `paid` = Gemini API key; None = the whole ladder; soon-to-expire credit follows the login slot).
    `record=False`: do not write the pick event to the ledger (used when `pool.pick_for` probes slots)."""
    want = set(tiers) if tiers is not None else {TIER_SUB, TIER_PAID}
    now = time.time() if now is None else now
    if not str(caller or "").strip():
        raise ValueError("caller is required")
    usage = read_usage() if usage is None else usage
    skipped: Dict[str, str] = {}
    blocked_until = login_blocked(usage, now=now)
    kstate = {} if no_keys else (K.load() if key_state is None else key_state)
    prom = {}
    if not no_keys:
        from model_accounts import credit as _C  # noqa: PLC0415
        prom = _C.promoted(FAMILY, now=now, mirror=mirror, key_state=kstate)

    def key_choice(promoted_view) -> Optional[Choice]:
        why = K.blocked(API_ACCOUNT, now=now, state=kstate)
        if not why and not promoted_view:
            from model_accounts import credit as _C2  # noqa: PLC0415
            why = _C2.paid_gate(API_ACCOUNT, now=now, mirror=mirror, key_state=kstate)
        if why:
            skipped[API_ACCOUNT] = why
            return None
        try:
            key = K.fetch(API_ACCOUNT, now=now, fetcher=key_fetch)
        except Exception as e:  # noqa: BLE001
            skipped[API_ACCOUNT] = "cannot fetch key (%s)" % K.scrub("%s: %s" % (type(e).__name__, e))[:200]
            return None
        if not key:
            skipped[API_ACCOUNT] = "no %s row on the NAS (key not stored yet: `model-accounts api put-key %s`)" % (
                K.spec(API_ACCOUNT).row, API_ACCOUNT)
            return None
        ksha = K.sha8(key)
        why = K.blocked(API_ACCOUNT, key_sha=ksha, now=now, state=kstate)
        if why:
            skipped[API_ACCOUNT] = why
            return None
        reason = ("soon-to-expire gift credit promoted ahead of login: %s" % promoted_view.get("reason")) if promoted_view else \
            "agy login Gemini quota exhausted, using the Gemini API key instead (sha256 %s…, pay-as-you-go; Gemini only)" % ksha
        return Choice(account=API_ACCOUNT, name="gemini", tier=TIER_PAID, home="", why=reason, env={},
                      skipped=dict(skipped), promoted=bool(promoted_view), key_sha=ksha,
                      secret_env={K.spec(API_ACCOUNT).env: key})

    choice = key_choice(prom[API_ACCOUNT]) if API_ACCOUNT in prom and TIER_SUB in want else None
    if choice is None and blocked_until is None and TIER_SUB in want:
        why = "agy login (Gemini group quota not full)" if usage.get("ok") else \
            "agy login (quota unreadable: %s — try anyway; not treated as exhausted)" % usage.get("error")
        choice = Choice(account=L.AGY_ACCOUNT, name="google", tier=TIER_SUB, home="", why=why,
                        env={K.spec(API_ACCOUNT).env: ""}, skipped=dict(skipped))
    if choice is None and blocked_until is not None:
        skipped[L.AGY_ACCOUNT] = "Gemini group quota exhausted until %s" % time.strftime("%m-%d %H:%M", time.localtime(blocked_until))
    if choice is None and allow_paid and not no_keys and TIER_PAID in want:
        choice = key_choice(None)
    if choice is None:
        if not no_keys and not allow_paid and API_ACCOUNT not in skipped:
            skipped[API_ACCOUNT] = "caller does not allow paid usage"
        return Wait(until=blocked_until if TIER_SUB in want else None, reasons=skipped)
    if record:
        L.shadow(lambda: [L.event_rec("pick", at=now, caller="agypool.pick", account=choice.account,
                                      detail={"tier": choice.tier, "for": str(caller)[:80],
                                              "promoted": choice.promoted})])
    return choice


def report(account: str, outcome: str, *, text: str = "", now: Optional[float] = None,
           key_fetch: Optional[Callable[[str], str]] = None, key_sha: str = "") -> dict:
    """Report the result of a run on a slot. Login slot → not recorded (the next pick re-reads `/usage`; the server's copy is the truth);
    key slot → out of money / hit the limit records `account_limit`, a rejected key is marked bad by sha, success clears an active block (`apikeys`)."""
    if outcome not in ("ok", "limited", "auth_failed"):
        raise ValueError("invalid outcome %r" % (outcome,))
    now = time.time() if now is None else now
    if account != API_ACCOUNT:
        return {"account": account, "outcome": outcome, "action": "none",
                "why": "the login slot's quota is defined by agy /usage; the next pick re-reads it"}
    key = "" if key_sha else K.fetch(API_ACCOUNT, now=now, fetcher=key_fetch)   # if a sha is given, record against the key used for that run (see codexpool.report)
    if not key and not key_sha:
        return {"account": API_ACCOUNT, "outcome": outcome, "action": "none", "error": "this key is not on the NAS"}
    if outcome == "ok":
        if K.blocked(API_ACCOUNT, now=now, state=K.load()):
            K.clear_limit(API_ACCOUNT, now=now, caller="agypool.report")
            return {"account": API_ACCOUNT, "outcome": outcome, "action": "cleared"}
        return {"account": API_ACCOUNT, "outcome": outcome, "action": "none"}
    kind = K.ST_ACCOUNT_LIMIT if outcome == "limited" else K.ST_KEY_INVALID
    row = K.mark(API_ACCOUNT, kind, key_sha=key_sha or K.sha8(key), why=K.scrub(text, key), now=now, caller="agypool.report")
    return {"account": API_ACCOUNT, "outcome": outcome, "action": kind, "until": row.get("limit_until")}
