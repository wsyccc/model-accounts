# -*- coding: utf-8 -*-
"""accounts.authalert -- the **single outlet for claude / codex auth alerts** (package 36; decided 2026-10-12: auth alerts all go through Bark).

Spec: `docs/design/claude-auth-token.md` §5.1 (channel / throttling / recovery), `docs/design/codex-auth-store.md` §6.

## Who goes through here
claude: cannot start for lack of a token (`accounts.token.alert_missing`), pull (account missing on the NAS / cannot pull / local copy not uploaded), the daily health check
(`tokencli.run_check` computes recovery itself and only borrows this module's `deliver`). codex: missing / expired locally, NAS copy invalid, refresh rejected, cannot pull
(`accounts.codexauth.alert`). Do not send auth alerts by calling larkx / barkpush directly anywhere else.

## Channel (`deliver`)
First `barkpush.send` pushes to the owner's phone (pushed locally on server; mac / rusty push via server, the device key never leaves server);
only if that fails, fall back to one Lark DM (ending with why Bark failed). No double sending -- the only exception: the **step-by-step guide** attached when a credential needs the owner to renew it
(`guide`, `model_accounts.credguide`, added 2026-10-25 so the owner gets a how-to on Lark) is always sent as a separate Lark message. Notification tier kind `account_auth_failed` (fault).
Body's first line is `【machine】` (`ownalert.stamp`); Bark is plain text (`**` and backticks removed so a long-press copies the command directly).

## Throttling + dedup (`notify`)
Ledger = `accounts.token._alert_state_path()` (`HARNESS_CLAUDE_AUTH_ALERT_STATE`), **every read-modify-write happens under flock** (`update_state`).
  - after the same `key` is **sent successfully**, it is not sent again within `token.ALERT_INTERVAL_S`;
  - before sending, **claim** it under the lock (`auth_claim[key] = now`): of several concurrent processes only one actually sends (backend-review's four concurrent runs no longer send four);
  - a failed send is **not recorded as success**, but the claim stays => retried only after `FAIL_BACKOFF_S` -- the first failure is not swallowed into permanent silence
    (knowledge card once-only-alert-on-top-of-throttled-sender-swallows-first-failure), and the dispatch leg holding a lock does not pay the timeout every time.
## Recovery (`recover`; decided 2026-10-15)
A successfully sent alert records its `open_keys` in `auth_open` (key -> human-readable sentence + alert time). When the caller **actually verifies that the problem is fixed** it calls
`recover(those keys)` -> split by source (`split_recovered`): **automatic recovery** (account switched / token renewed automatically / NAS reachable again) is only recorded in the daily digest,
not pushed (falls back to a push if it cannot be recorded); recovery **after the owner manually re-authorized** (that account on the NAS was put / mint / push / login'd after the alert)
pushes a "recovered" message confirming that action worked. Removed from `auth_open` only after a successful push / record (otherwise retried next time).

## Fix commands (`paste_line`)
Hard requirement (2026-09-26 / 10-12): alerts state **which machine** + **a complete line ready to paste** (with `cd <that machine's repo root> &&`).
The repo root comes from `deploy/brain-sync/fleet.json` (`ownalert.fleet_machine`); never hand-write paths in the text; login / mint that need a browser always use `on="mac"`.
"""
from __future__ import annotations

import contextlib
import os
import sys
import time
from typing import Callable, Dict, Iterable, List, Optional

from model_accounts import token as T

#: This alert's kind in the notification tiers (`lib/notifytier.py`: fault = real fault, must reach the owner).
NOTIFY_KIND = "account_auth_failed"
#: How long to wait before retrying after a failed send (seconds). Much shorter than the throttle: failures are not swallowed, but not every call pays the timeout again.
FAIL_BACKOFF_S = 15 * 60
#: Max wait for the ledger lock (seconds); not acquired -> send without the lock (better to over-report than to stay silent).
LOCK_TIMEOUT_S = 5.0
BARK_GROUP = "harness-auth"
#: Timeout for the Lark fallback message (seconds; larkxshim default 60 -- alerts are often sent synchronously in a dispatch leg holding a lock, so don't hold on too long).
LARK_TIMEOUT_S = 30

_SENT = "auth_sent"
_CLAIM = "auth_claim"
_OPEN = "auth_open"


def _notifier():
    """The host-injected notification outlet (dev-harness: `accounts.harnesshost.Notifier` = a thin forwarder to notifytier / ownalert / barkpush / larkxshim /
    notifydigest that looks those modules up **at call time** => tests' patches on them still take effect). Not injected -> `HostMissing`."""
    from model_accounts import host as _host  # noqa: PLC0415
    return _host.get("notifier")


def _err(s: str) -> None:
    try:
        sys.stderr.write(s + "\n")
    except Exception:  # noqa: BLE001
        pass


# ───────────────────────── Ledger (flock-serialized read-modify-write) ─────────────────────────
@contextlib.contextmanager
def _locked(path: str):
    fh = None
    try:
        os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
        fh = open(path + ".lock", "a+", encoding="utf-8")  # atomicio: ok(flock anchor, never read as data)
        from model_accounts._internal import flockwait  # noqa: PLC0415
        flockwait.acquire(fh.fileno(), timeout=LOCK_TIMEOUT_S, lock_path=path + ".lock")
    except Exception as e:  # noqa: BLE001 -- carry on if the lock fails (better one extra alert than an alert that can't be sent)
        _err("[auth-alert] could not lock the alert ledger (%s: %s); doing an unlocked read-modify-write this time" % (type(e).__name__, e))
    try:
        yield
    finally:
        if fh is not None:
            fh.close()


def update_state(fn: Callable[[dict], object], *, path: Optional[str] = None):
    """Under flock: read -> `fn(state)` mutates in place -> atomic write back; returns `fn`'s return value. A failed write only reports."""
    path = path or T._alert_state_path()
    with _locked(path):
        st = T._load_state(path)
        out = fn(st)
        try:
            from model_accounts._internal import atomicio  # noqa: PLC0415
            atomicio.write_json_atomic(path, st)
        except Exception as e:  # noqa: BLE001
            _err("[auth-alert] could not write the alert ledger (%s); may report twice" % e)
        return out


def _sub(st: dict, name: str) -> dict:
    v = st.get(name)
    if not isinstance(v, dict):
        v = {}
        st[name] = v
    return v


def claim(st: dict, key: str, now: float, *, interval: float = T.ALERT_INTERVAL_S,
          backoff: float = FAIL_BACKOFF_S) -> bool:
    """Pure predicate + in-place claim: should I send this time. Sent successfully and `interval` not elapsed -> no;
    someone else (or my previous attempt) claimed it / failed and `backoff` not elapsed -> no; otherwise claim it and return True."""
    sent, cl = _sub(st, _SENT), _sub(st, _CLAIM)
    if not T.due(sent, key, now, interval):
        return False
    if not T.due(cl, key, now, backoff):
        return False
    cl[key] = now
    return True


# ───────────────────────── Text ─────────────────────────
def paste_line(cmd: str, *, on: Optional[str] = None) -> str:
    """One line: which machine's terminal to run it in + `cd <that machine's repo root> && <cmd>` (complete, pasteable). `on` omitted = this machine. Never raises."""
    try:
        N = _notifier()
        target = (on or "").strip() or N.machine_name()
        repo = N.fleet_repo(target)
        if not repo and not on:
            repo = T._repo()
        if repo:
            import shlex  # noqa: PLC0415
            return "%s %s terminal (paste and run): `cd %s && %s`" % (N.RUN_MARK, target, shlex.quote(repo), cmd)
        return "%s %s (machine not in the fleet roster, repo root unknown; cd to the agent-dev-harness repo root first): `%s`" % (
            N.RUN_MARK, target, cmd)
    except Exception:  # noqa: BLE001
        return "run at the agent-dev-harness repo root on %s: `%s`" % (on or "this machine", cmd)


def to_plain(md: str) -> str:
    """Lark markdown -> Bark plain text (strip `**` and backticks: when the owner long-presses to copy a command it must not include backticks)."""
    return (md or "").replace("**", "").replace("`", "")


# ───────────────────────── Channel ─────────────────────────
#: The sentence appended to the Bark message when there is a guide (the guide itself goes only to Lark: it is long and has commands to copy).
GUIDE_POINTER = "📋 A step-by-step guide (which command on which machine, where to paste) was sent to you on Lark."


def deliver(title: str, md: str, *, send=None, bark=None, group: str = BARK_GROUP, guide: str = "") -> dict:
    """Bark first, fall back to a Lark DM only if that fails. -> `{"ok": bool, "via": "bark"|"lark"|"bark+lark"|"", "reason": ...}`. Never raises.

    `guide` (`model_accounts.credguide`): the step-by-step guide when a credential needs the owner to renew it -- **sent as a separate Lark DM** (whether or not Bark succeeded;
    the owner wants the guide on Lark); the Bark message only gets `GUIDE_POINTER` appended. If Bark fails, they are merged into one Lark message (never two).
    ok = at least one of Bark or Lark arrived; if the guide message fails, one stderr line is printed (the alert itself already reached the owner's phone)."""
    N = _notifier()
    if not N.should_dm(NOTIFY_KIND):
        return {"ok": True, "via": "", "reason": "tier says no DM"}
    try:
        body = N.stamp(md)
    except Exception:  # noqa: BLE001
        body = md
    plain = to_plain(body) + ("\n\n" + GUIDE_POINTER if guide else "")
    try:
        if bark is None:
            res = N.bark(title, plain, group=group)   # written as a method call: faultdecl recognizes callers of this outlet by `.bark(`
        else:
            res = bark(title, plain, group=group)
    except Exception as e:  # noqa: BLE001
        res = {"ok": False, "reason": "%s: %s" % (type(e).__name__, e)}
    bark_ok = isinstance(res, dict) and bool(res.get("ok"))
    if bark_ok and not guide:
        return {"ok": True, "via": "bark", "reason": ""}
    why = "" if bark_ok else ((res or {}).get("reason") if isinstance(res, dict) else str(res))
    if not bark_ok:
        _err("[auth-alert] Bark push failed (%s) -> falling back to Lark DM" % why)
    if bark_ok:          # with a guide: Bark already arrived, the Lark message carries only the guide (title names which alert it belongs to)
        text = "%s\n\n%s" % (title, guide)
    else:
        text = "%s\n\n%s%s\n\n(Bark push failed: %s)" % (title, body, ("\n\n" + guide) if guide else "", why)
    try:
        if send is None:
            def send(text):
                return N.lark(text, timeout=LARK_TIMEOUT_S)
        out = send(text)
        ok = bool(out.get("ok", True)) if isinstance(out, dict) else out is not False
    except Exception as e:  # noqa: BLE001
        if bark_ok:
            _err("[auth-alert] alert pushed via Bark, but the step-by-step guide Lark DM was not sent (%s: %s)" % (type(e).__name__, e))
            return {"ok": True, "via": "bark", "reason": "guide not sent: %s" % type(e).__name__}
        _err("[auth-alert] neither Bark nor Lark DM was sent (%s: %s)" % (type(e).__name__, e))
        return {"ok": False, "via": "", "reason": "%s; Lark: %s" % (why, type(e).__name__)}
    if bark_ok:
        if not ok:
            _err("[auth-alert] alert pushed via Bark, but the step-by-step guide Lark DM was not sent")
        return {"ok": True, "via": "bark+lark" if ok else "bark", "reason": "" if ok else "guide not sent"}
    return {"ok": ok, "via": "lark" if ok else "", "reason": "" if ok else str(why)}


def reauth_block(tool: str, account: str, reason: str = "", detected_on: str = "") -> str:
    """When "this account needs the owner to log in again", the snippet from the phone re-authorization session the host starts along the way (URL / code; via the
    `reauth_link` slot of `model_accounts.host`). Host did not inject / not on the re-auth machine / cannot start -> `""` (the alert still carries the computer-side fix). Never raises."""
    try:
        from model_accounts import host as _host  # noqa: PLC0415
        fn = _host.get("reauth_link")
    except Exception:  # noqa: BLE001 -- HostMissing: the host lacks this capability
        return ""
    try:
        return str(fn(tool, account, reason, detected_on) or "")
    except Exception as e:  # noqa: BLE001
        _err("[auth-alert] re-authorization URL not generated (%s: %s); sending the alert anyway" % (type(e).__name__, e))
        return ""


def notify(key: str, title: str, md: str, *, open_keys: Optional[Dict[str, str]] = None,
           now: Optional[float] = None, send=None, bark=None, interval: float = T.ALERT_INTERVAL_S,
           path: Optional[str] = None, reauth: Optional[tuple] = None, guide: str = "") -> bool:
    """Throttle + dedup + send (Bark -> Lark) + record "pending recovery". Returns whether it was actually delivered this time. Never raises.

    `open_keys`: {recovery key: human-readable sentence}; recorded in `auth_open` after a successful send, reported as "recovered" when the caller calls `recover`.
    `reauth`: `(tool, account, reason, detected_on)` -- given only when this alert's fix is "log in again"; the phone re-authorization session (`reauth_block`)
    is started only **after the throttle lets it through**; never for throttled attempts (otherwise every tick would start a session nobody looks at).
    `guide`: the step-by-step guide for renewing a credential (`model_accounts.credguide`; sent as a separate Lark message, see `deliver`) -- same throttle as the alert, never spammed on its own."""
    now = time.time() if now is None else now
    try:
        if not update_state(lambda st: claim(st, key, now, interval=interval), path=path):
            return False
    except Exception as e:  # noqa: BLE001
        _err("[auth-alert] throttle undecidable (%s); sending anyway" % e)
    if reauth:
        blk = reauth_block(*reauth)
        if blk:
            md = "%s\n\n%s" % (md, blk)
    res = deliver(title, md, send=send, bark=bark, guide=guide)
    if not res.get("ok"):
        return False                       # claim stays = retry after FAIL_BACKOFF_S (not permanently silent)
    _ledger_sent(key, title, now)

    def _done(st):
        _sub(st, _SENT)[key] = now
        _sub(st, _CLAIM).pop(key, None)
        op = _sub(st, _OPEN)
        for k, label in (open_keys or {}).items():
            op[k] = {"label": label, "at": now}
    try:
        update_state(_done, path=path)
    except Exception as e:  # noqa: BLE001
        _err("[auth-alert] sent, but the ledger was not updated (%s); may report twice" % e)
    return True


def _ledger_sent(key: str, title: str, now: float) -> None:
    """The alert was actually sent -> shadow-write an event into the NAS ledger (`ledgermirror.auth_alert`; dedup is still handled by the local throttle ledger). Never raises."""
    try:
        from model_accounts import ledger as _L  # noqa: PLC0415
        from model_accounts import ledgermirror as _M  # noqa: PLC0415
        _L.shadow(lambda: _M.auth_alert(key, title, now=now, caller="authalert.notify"))
    except Exception:  # noqa: BLE001
        pass


def open_keys(prefix: str = "", *, path: Optional[str] = None) -> Dict[str, dict]:
    st = T._load_state(path or T._alert_state_path())
    op = st.get(_OPEN) if isinstance(st.get(_OPEN), dict) else {}
    return {k: v for k, v in op.items() if k.startswith(prefix)}


#: Recovery source (decided 2026-10-15):
#:   - automatic recovery (account switched / token renewed automatically / NAS reachable again ...) -> **not pushed**, only goes into the daily digest (event `fault_recovered`,
#:     the same as `faultpersist.KIND_RECOVERED`; the digest tier lives in `lib/notifytier.py`); falls back to a push only if the digest ledger cannot be written;
#:   - recovery **after the owner manually re-authorized** -> push one "recovered" message confirming that action worked.
SRC_AUTO = "auto"
SRC_MANUAL = "manual"
DIGEST_EVENT = "fault_recovered"
DIGEST_SOURCE = "authalert"


def key_account(key: str):
    """Recovery key -> `(tool, account)`; unrecognized -> None. Key shape `<claude|codex>|<machine>|<account>|<what>`
    (`token.recover_key` / `tokencli._key` / `codexauth.recover_key`); accounts starting with `_` are non-account keys such as "NAS store"."""
    parts = str(key or "").split("|")
    if len(parts) < 3 or parts[0] not in ("claude", "codex") or not parts[2] or parts[2].startswith("_"):
        return None
    return parts[0], parts[2]


def split_recovered(opened: Dict[str, dict], manual_at) -> Dict[str, List[str]]:
    """**Pure predicate**: split reported recovery keys into two piles by source -> `{SRC_MANUAL: [...], SRC_AUTO: [...]}`.

    Manual = this account had a manual owner re-authorization **after the alert was sent** (time from `manual_at(tool, account)` > alert time
    `auth_open[key].at`). Everything else counts as automatic (including undecidable: `manual_at` raises / returns None / key has no recognizable account / no alert time) --
    undecidable goes to "digest, no push"; it is still visible in the digest and never lost."""
    out = {SRC_MANUAL: [], SRC_AUTO: []}
    for k in sorted(opened):
        v = opened[k] if isinstance(opened[k], dict) else {}
        src = SRC_AUTO
        ka = key_account(k)
        try:
            at = float(v.get("at") or 0)
            m = manual_at(*ka) if (ka and manual_at and at) else None
            if m is not None and float(m) > at:
                src = SRC_MANUAL
        except Exception:  # noqa: BLE001
            src = SRC_AUTO
        out[src].append(k)
    return out


def store_manual_at():
    """Default reader for "when did the owner last manually re-authorize" -> `fn(tool, account) -> epoch | None` (each tool queries the DB only once per recover).

    - claude: NAS `claude_tokens.minted_at` (written only by `account-token put / mint / push`, all run manually by the owner) + the write time of
      `source=local` in the local token provenance sidecar (when the NAS switch is off, put / mint only write locally);
    - codex: `updated_at` of the NAS-managed row with `updated_by='login'` (written by `codex-auth login`; automatic refreshes write refresh, which does not count).
    Cannot query -> None (= undecidable, treated as automatic). Never raises."""
    cache: Dict[str, Dict[str, float]] = {}

    def _claude() -> Dict[str, float]:
        out: Dict[str, float] = {}
        try:
            from model_accounts import tokenstore as S, tokensync as Y  # noqa: PLC0415
            if S.switch_on():
                for r in S.fetch(S.cli_for()):
                    e = Y._epoch(r.get("minted_at"))
                    if e:
                        out[r.get("account")] = e
        except Exception as e:  # noqa: BLE001
            _err("[auth-alert] deciding recovery source: the NAS claude table cannot be queried (%s); recording as automatic recovery in the digest" % type(e).__name__)
        return out

    def _codex() -> Dict[str, float]:
        out: Dict[str, float] = {}
        try:
            from model_accounts import codexauth as CA, codexstore as CS, tokenstore as TS, tokensync as Y  # noqa: PLC0415
            if CA.switch_on():
                for r in CS.fetch_meta(TS.cli_for()):
                    e = Y._epoch(r.get("updated_at"))
                    if e and r.get("updated_by") == "login":
                        out[r.get("account")] = e
        except Exception as e:  # noqa: BLE001
            _err("[auth-alert] deciding recovery source: the NAS codex table cannot be queried (%s); recording as automatic recovery in the digest" % type(e).__name__)
        return out

    def _local_claude(account: str) -> Optional[float]:
        try:
            from model_accounts import tokensync as Y  # noqa: PLC0415
            o = Y.read_origin(T.token_path(T.config_dir_of(account))) or {}
            return float(o["at"]) if o.get("source") == Y.SRC_LOCAL and o.get("at") else None
        except Exception:  # noqa: BLE001
            return None

    def fn(tool: str, account: str) -> Optional[float]:
        if tool not in cache:
            cache[tool] = _claude() if tool == "claude" else _codex() if tool == "codex" else {}
        cands = [cache[tool].get(account)]
        if tool == "claude":
            cands.append(_local_claude(account))
        cands = [c for c in cands if c]
        return max(cands) if cands else None
    return fn


def settle(tool: str, account: str, *, path: Optional[str] = None) -> List[str]:
    """Close, **without pushing**, the keys this account (`key_account(key) == (tool, account)`) has reported and that await recovery (with their throttle) -> the keys closed.

    For phone re-authorization (`reauth`): after a successful re-authorization that side already pushed a receipt with the result (= the "recovery after the owner manually re-authorized"
    message), so having `recover` push another "recovered" would say the same thing twice. Only touches the local ledger. Never raises."""
    try:
        want = (tool, account)

        def _clear(st):
            op, sent = _sub(st, _OPEN), _sub(st, _SENT)
            gone = [k for k in list(op) if key_account(k) == want]
            for k in gone:
                op.pop(k, None)
            for s in list(sent):
                if key_account(s) == want:
                    sent.pop(s, None)
            return gone
        return sorted(update_state(_clear, path=path) or [])
    except Exception as e:  # noqa: BLE001
        _err("[auth-alert] error closing \"pending recovery\" (%s: %s)" % (type(e).__name__, e))
        return []


def record_recovered_digest(text: str, *, path: Optional[str] = None) -> bool:
    """Record automatic recovery in the daily digest -> whether it was recorded. Never raises (if not recorded the caller falls back to a push)."""
    try:
        _notifier().digest(text, event=DIGEST_EVENT, source=DIGEST_SOURCE, path=path)
        return True
    except Exception as e:  # noqa: BLE001
        _err("[auth-alert] automatic recovery not recorded in the daily digest (%s: %s); falling back to a push" % (type(e).__name__, e))
        return False


def recovered_lines(keys, opened: Dict[str, dict], *, machine: str, src: str) -> List[str]:
    head = ("✅ After your manual re-authorization, auth has recovered (verified on %s) -- that action worked, nothing more to do." % machine
            if src == SRC_MANUAL else "Auth recovered on its own (verified on %s; account switched / renewed automatically / NAS reachable again), nothing to do." % machine)
    lines = [head]
    for k in sorted(keys):
        v = opened.get(k) if isinstance(opened.get(k), dict) else {}
        lines.append("· %s" % (v.get("label") or k))
    return lines


def recover(keys: Iterable[str], *, title: str, machine: str, now: Optional[float] = None, send=None, bark=None,
            path: Optional[str] = None, manual_at=None, digest_path: Optional[str] = None) -> List[str]:
    """`keys` = recovery keys the caller **actually verified as fixed this time**. Those with reported alerts (in `auth_open`) are split by source (`split_recovered`):
    fixed after a manual re-authorization -> combined into one "recovered" push; fixed automatically -> only recorded in the daily digest (falls back to a push if that fails).
    Removed only after a successful push / record (together with their throttle, so if it breaks again it can be reported immediately); the rest stay for next time. Returns the keys closed this time. Never raises.

    `manual_at(tool, account) -> epoch|None` defaults to `store_manual_at()` (queries the NAS); tests inject it."""
    try:
        keys = set(keys)
        opened = {k: v for k, v in open_keys(path=path).items() if k in keys}
        if not opened:
            return []
        groups = split_recovered(opened, manual_at if manual_at is not None else store_manual_at())
        done: List[str] = []
        auto = groups[SRC_AUTO]
        push = list(groups[SRC_MANUAL])
        if auto:
            text = "\n".join(recovered_lines(auto, opened, machine=machine, src=SRC_AUTO))
            if record_recovered_digest(text, path=digest_path):
                done += auto
            else:
                push += auto                    # digest not recorded -> fall back to a push (notifytier rule 2)
        if push:
            src = SRC_MANUAL if set(push) <= set(groups[SRC_MANUAL]) else SRC_AUTO
            if deliver(title, "\n".join(recovered_lines(push, opened, machine=machine, src=src)),
                       send=send, bark=bark).get("ok"):
                done += push
        if not done:
            return []

        def _clear(st):
            op, sent = _sub(st, _OPEN), _sub(st, _SENT)
            for k in done:
                op.pop(k, None)
            for s in list(sent):
                if any(s.startswith(k + "|") or s == k for k in done):
                    sent.pop(s, None)
        update_state(_clear, path=path)
        return sorted(done)
    except Exception as e:  # noqa: BLE001
        _err("[auth-alert] recovery notification error (%s: %s); will report next time" % (type(e).__name__, e))
        return []
