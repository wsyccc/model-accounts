# -*- coding: utf-8 -*-
"""model_accounts.quotahdr -- a claude account's session (5h) / weekly (7d) quota **right now**: send one tiny `POST /v1/messages`
and read the **response headers** `anthropic-ratelimit-unified-*` (2026-10-27). Spec: `docs/design/account-quota-probe.md`.

## Why `claude -p /usage` was replaced
With an injected setup-token (`CLAUDE_CODE_OAUTH_TOKEN`), `/usage` **does not render the quota panel**, only the cost footer -- so the
`session_pct` / `week_pct` seen by picking / switching were always None, and balancing degraded to "in order + rate limited or not": an account with 1% left was still picked.
This is not a new API change; that read path was **always** blind on the token path (old notes in the `model_accounts.probe` header).

## One request answers two questions at once (measured on rusty 2026-10-27, two accounts)
Using **the same setup-token** (= the identity and quota bucket a pod really runs with), send one line with `max_tokens=1`; **both success and 429 carry** these headers:
`-5h-utilization` / `-5h-status` / `-5h-reset` · `-7d-utilization` / `-7d-status` / `-7d-reset` /
`-7d-surpassed-threshold` · `-status` / `-representative-claim` / `-reset` / `-overage-status`。
Measured: claude 5h=0.25, 7d=0.81 (`7d-status=allowed_warning`, HTTP 200); claude_all 5h=0.0, 7d=1.0
(`7d-status=rejected`, **HTTP 429**, consistent with the weekly limit reported by the CLI).
=> one request = rate-limit verdict + remaining quota + "exhausted until when" (`-reset` is epoch seconds).
Do not rely on `GET /api/oauth/usage`: with a setup-token it returns 429 (rate_limit_error) for both accounts.

## Rules (`decide`, pure function; same shape as `model_accounts.probe.decide`, consumed as-is by `failover.quota_state` downstream)
1. The request did not run (unreachable / timeout) -> **unreadable** (reason contains "probe call failed");
2. HTTP 401 -> credential invalid (`auth_failed`; the fix text reuses `probe.AUTH_FAILED_REASON`);
3. Quota headers present: HTTP 429 / `unified-status=rejected` / (when there is no overall status) some window `rejected` -> **no quota**,
   with `reset_at` (overall `-reset` first, else the latest among the rejected windows); otherwise judged by thresholds (same wording as `probe.decide`);
4. **No quota headers** (whether 200 / 429 / 5xx / 400 ...) -> **unreadable** (`quota_unknown=True`). A 200 does not count as usable either:
   "can reply right now" is not "has quota left"; this is exactly the "usable on zero evidence" this module exists to eliminate.

Credentials **never** enter the return value / logs / cache: the return holds only the `anthropic-ratelimit-unified-*` subset of the response headers (`unified`)
   and the tail of the response body (redacted against the raw token). Recorded fixtures contain only response headers too (`tests/fixtures/quota_headers/`).
"""
from __future__ import annotations

import json
import re
import urllib.error
import urllib.request
from typing import Callable, Dict, Mapping, Optional, Tuple

API_URL = "https://api.anthropic.com/v1/messages"
ANTHROPIC_VERSION = "2023-06-01"
#: The setup-token is an OAuth credential: without this beta header the API does not accept it (measured).
OAUTH_BETA = "oauth-2025-04-20"
#: The setup-token is for Claude Code only; the first system line matches Claude Code (OAuth credentials are rejected with other system prompts).
SYSTEM_PROMPT = "You are Claude Code, Anthropic's official CLI for Claude."
MAX_TOKENS = 1
USER_AGENT = "agentkit-quota-probe/1"
HDR_PREFIX = "anthropic-ratelimit-unified-"
#: Keep only the tail of the response body (enough for error text; never store all of it).
BODY_TAIL = 600
#: Value of `quota_source` in the returned dict (status reports / logs use it to say "where the quota came from").
SOURCE = "ratelimit-headers"

WIN_SESSION = "5h"
WIN_WEEK = "7d"
ST_REJECTED = "rejected"
ST_WARNING = "allowed_warning"
#: Window headers: `<window>-<field>`. Window names look like `5h` / `7d` / `7d_opus` (per-model weekly windows, collected into `week_models` when present).
_WIN_RE = re.compile(r"^(?P<win>[0-9]+[a-z]+(?:_[a-z0-9_]+)?)-(?P<field>utilization|status|reset|surpassed-threshold)$")
_MODEL_SUFFIX_RE = re.compile(r"\[[^\]]*\]$")

#: Prefix for "the probe did not run" -- must match `failover._PROBE_FAILED` verbatim (that side treats it as unknown; locked by `tests/test_account_quota_probe.py`).
PROBE_FAILED = "probe call failed"
#: Start of the reason when there are no quota headers (never reword it into something containing "usable").
NO_HEADERS = "quota unreadable"


# ───────────────────────── pure functions ─────────────────────────
def unified_headers(headers: Optional[Mapping[str, str]]) -> Dict[str, str]:
    """Response headers -> keep only `anthropic-ratelimit-unified-*` (keys lowercased). This is the **only** part allowed into cache / fixtures."""
    out: Dict[str, str] = {}
    for k, v in (headers or {}).items():
        kl = str(k).strip().lower()
        if kl.startswith(HDR_PREFIX):
            out[kl] = str(v).strip()
    return out


def _num(v) -> Optional[float]:
    try:
        f = float(str(v).strip())
    except (TypeError, ValueError):
        return None
    return f if f == f else None          # NaN → None


def parse(headers: Optional[Mapping[str, str]]) -> dict:
    """Quota headers -> `{present, status, reset, representative_claim, overage_status, windows}`.

    `windows = {window: {utilization, status, reset, surpassed_threshold}}`; utilization is a **0-1 fraction** (verbatim),
    reset is epoch seconds (float). Unrecognized headers are not dropped; they stay verbatim in `unified_headers`.
    """
    u = unified_headers(headers)
    out = {"present": bool(u), "status": "", "reset": None, "representative_claim": "",
           "overage_status": "", "windows": {}}
    for k, v in u.items():
        rest = k[len(HDR_PREFIX):]
        m = _WIN_RE.match(rest)
        if m:
            w = out["windows"].setdefault(m.group("win"), {"utilization": None, "status": "", "reset": None,
                                                           "surpassed_threshold": None})
            f = m.group("field")
            if f == "utilization":
                w["utilization"] = _num(v)
            elif f == "status":
                w["status"] = v.lower()
            elif f == "reset":
                w["reset"] = _num(v)
            else:
                w["surpassed_threshold"] = _num(v)
            continue
        if rest == "status":
            out["status"] = v.lower()
        elif rest == "reset":
            out["reset"] = _num(v)
        elif rest == "representative-claim":
            out["representative_claim"] = v
        elif rest == "overage-status":
            out["overage_status"] = v.lower()
    return out


def pct(utilization) -> Optional[int]:
    """0-1 usage -> integer **used** percentage (rounded); unreadable -> None (never falls back to 0 / 100)."""
    f = _num(utilization)
    if f is None or f < 0:
        return None
    return int(round(f * 100))


def api_model(model: str) -> str:
    """CLI model spelling -> API model id: strip CLI suffixes such as `[1m]` (the API does not accept them; long context is a beta header the probe does not need)."""
    return _MODEL_SUFFIX_RE.sub("", str(model or "").strip())


def _fmt_ts(ts: Optional[float]) -> str:
    if not isinstance(ts, (int, float)):
        return "reset time unreadable"
    from datetime import datetime  # noqa: PLC0415
    return "resets " + datetime.fromtimestamp(ts).astimezone().strftime("%m-%d %H:%M %Z")


def _body_error(body: str) -> str:
    """`error.type: error.message` from the response body (unparseable -> raw tail)."""
    try:
        d = json.loads(body or "")
        e = d.get("error") if isinstance(d, dict) else None
        if isinstance(e, dict):
            return ("%s: %s" % (e.get("type") or "?", e.get("message") or "")).strip()[:200]
    except (TypeError, ValueError):
        pass
    return str(body or "").strip()[-200:]


def decide(*, http_status: Optional[int], headers: Optional[Mapping[str, str]], body: str = "",
           error: str = "", session_max: int, week_max: int) -> dict:
    """Result of one quota request -> verdict dict (same shape as `probe.decide`, plus `quota_source` / `http_status` / `unified` /
    `reset_at` / `resets` / `quota_unknown`). Rules in the "Rules" section of the module header."""
    from model_accounts import probe as P  # noqa: PLC0415
    u = unified_headers(headers)
    info = parse(u)
    base = {"session_pct": None, "week_pct": None, "week_models": {}, "quota_source": SOURCE,
            "http_status": http_status, "unified": u, "reset_at": None, "resets": {}}
    if http_status is None:
        return {**base, "usable": False, "quota_unknown": True,
                "reason": "%s (quota request did not run: %s)" % (PROBE_FAILED, error or "unknown cause")}
    if http_status == 401:
        return {**base, "usable": False, "auth_failed": True,
                "reason": "%s [HTTP 401 %s]" % (P.AUTH_FAILED_REASON, _body_error(body))}
    if not info["present"]:
        if http_status >= 500:
            why = "%s HTTP %d (upstream error / overloaded: %s)" % (PROBE_FAILED, http_status, _body_error(body))
        else:
            why = ("%s: HTTP %d but no anthropic-ratelimit-unified-* in the response headers (%s) -- not treated as usable"
                   % (NO_HEADERS, http_status, _body_error(body) if http_status != 200 else "it replied, but reported no quota"))
        return {**base, "usable": False, "quota_unknown": True, "reason": why}
    wins = info["windows"]
    sess = pct((wins.get(WIN_SESSION) or {}).get("utilization"))
    week = pct((wins.get(WIN_WEEK) or {}).get("utilization"))
    models = {w: pct(x.get("utilization")) for w, x in sorted(wins.items())
              if w.startswith(WIN_WEEK + "_") and pct(x.get("utilization")) is not None}
    resets = {w: x["reset"] for w, x in wins.items() if isinstance(x.get("reset"), float)}
    v = {**base, "session_pct": sess, "week_pct": week, "week_models": models, "resets": resets}
    axes = {"session": sess, "week_all": week, "week_models": dict(models)}
    rejected_wins = sorted(w for w, x in wins.items() if x.get("status") == ST_REJECTED)
    rejected = (http_status == 429 or info["status"] == ST_REJECTED
                or (not info["status"] and bool(rejected_wins)))
    if rejected:
        ra = info["reset"]
        if ra is None:
            cands = [resets[w] for w in rejected_wins if w in resets]
            ra = max(cands) if cands else None
        which = ",".join(rejected_wins) or info["representative_claim"] or "?"
        return {**v, "usable": False, "reset_at": ra,
                "reason": "rate limit hit (response header unified-status=%s, blocked on %s; %s; %s)"
                          % (info["status"] or ("HTTP %d" % http_status), which, _fmt_ts(ra), P.describe_axes(axes))}
    if sess is not None and sess > session_max:
        return {**v, "usable": False, "reset_at": resets.get(WIN_SESSION),
                "reason": "current session %d%% > %d%%" % (sess, session_max)}
    if week is not None and week > week_max:
        return {**v, "usable": False, "reset_at": resets.get(WIN_WEEK),
                "reason": "current week(all) %d%% > %d%%" % (week, week_max)}
    for label, p in sorted(models.items()):
        if p > week_max:
            return {**v, "usable": False, "reset_at": resets.get(label),
                    "reason": "current week(%s) %d%% > %d%%" % (label, p, week_max)}
    warn = sorted(w for w, x in wins.items() if x.get("status") == ST_WARNING)
    tail = (" ⚠ %s past the warning line (status=%s)" % (",".join(warn), ST_WARNING)) if warn else ""
    if not P.any_known(axes):
        return {**v, "usable": False, "quota_unknown": True,
                "reason": "%s: quota headers present but no 5h / 7d usage numbers (%s) -- not treated as usable" % (NO_HEADERS, ",".join(sorted(u)))}
    return {**v, "usable": True, "reason": "usable (%s)%s" % (P.describe_axes(axes), tail)}


# ───────────────────────── side effect: really send one request ─────────────────────────
Transport = Callable[[str, Dict[str, str], bytes, float], Tuple[int, Dict[str, str], str]]


def urllib_transport(url: str, headers: Dict[str, str], data: bytes, timeout: float) -> Tuple[int, Dict[str, str], str]:
    """Stdlib network exit -> `(HTTP status, response headers, response body text)`; 4xx/5xx are returned too (429 also carries quota headers), network errors raise."""
    req = urllib.request.Request(url, data=data, headers=headers, method="POST")
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:  # noqa: S310 -- fixed api.anthropic.com
            return int(r.status), dict(r.headers.items()), r.read(65536).decode("utf-8", "replace")
    except urllib.error.HTTPError as e:
        try:
            body = e.read(65536).decode("utf-8", "replace")
        except Exception:  # noqa: BLE001
            body = ""
        return int(e.code), dict(e.headers.items()) if e.headers is not None else {}, body


#: Test seam: value = path to a JSON file with `{"status": 200, "headers": {...}, "body": "..."}` (or `{"<account token fingerprint>": {...}}`
#: keyed per account); when set, **no network**, the file is replayed (subprocesses honor it too -- env is inherited). Fixtures record **response headers** only (never request headers / tokens).
FAKE_ENV = "AGENTKIT_QUOTA_FAKE"


def _fake_transport(path: str, token: str) -> Transport:
    """Replay one response from the file `FAKE_ENV` points at (unreadable / wrong shape -> raise, landing in the "did not run" bucket)."""
    from model_accounts import token as _T  # noqa: PLC0415

    def _t(url, headers, data, timeout):
        with open(path, encoding="utf-8") as f:
            d = json.load(f)
        top = d if isinstance(d, dict) else {}
        if isinstance(d, dict) and "status" not in d and "raise" not in d:   # keyed per account: key = token fingerprint (never the raw token as key)
            d = d.get(_T.fingerprint(token)) or d.get("*")
        if top.get("_calls_log"):
            # call log (only for tests counting "how many probes / which accounts"): one line `<label> :: quota-probe`, never the token
            with open(str(top["_calls_log"]), "a", encoding="utf-8") as f:
                f.write("%s :: quota-probe\n" % ((d or {}).get("label") if isinstance(d, dict) else "?"))
        if not isinstance(d, dict):
            raise ValueError("%s has no replay for this token (and no \"*\")" % FAKE_ENV)
        if d.get("raise"):                                  # the "refuse every send" mode (what the conftest seal baseline pins)
            raise OSError(str(d["raise"]))
        if "status" not in d:
            raise ValueError("%s replay is missing status" % FAKE_ENV)
        return int(d["status"]), dict(d.get("headers") or {}), str(d.get("body") or "")
    return _t


def _test_refusal(env: Mapping[str, str]) -> str:
    """A test process (and its subprocesses: `PYTEST_CURRENT_TEST` is inherited) with no replay injected -> refuse to send, return the reason; otherwise "".

    Note: why block here (real incident 2026-10-27): the `account-failover status --probe` subprocess started by `tests/test_account_failover_status.py`
      **really hit api.anthropic.com** with a fixture's fake token (got 401) -- conftest's outbound seal is installed only in the test process itself
      and cannot reach the subprocess's urllib. Do not delete: without it tests send real requests (with a real token present = really burns a message)."""
    if env.get("PYTEST_CURRENT_TEST") and not env.get(FAKE_ENV):
        return "test processes must not really send quota requests (PYTEST_CURRENT_TEST is set, %s not injected)" % FAKE_ENV
    return ""


def request(token: str, *, model: str, timeout: float, transport: Optional[Transport] = None,
            env: Optional[Mapping[str, str]] = None) -> dict:
    """Really send one `max_tokens=1` message with `token` -> `{http_status: int|None, headers: {quota headers}, body: tail, error}`.

    The return value has **no** request headers and no token: `headers` keeps only the quota-header subset, `body` / `error` are redacted against the raw token.
    `model` must be a concrete model (the caller resolves tiers first; the `[1m]` suffix is stripped here).
    `transport` explicitly injected > env `AGENTKIT_QUOTA_FAKE` replay > refuse in test processes > real network (`urllib_transport`).
    """
    import os  # noqa: PLC0415
    from model_accounts import tokenhealth as _TH  # noqa: PLC0415 -- only one copy of the liveness-probe message
    from model_accounts import tokenstore as _S  # noqa: PLC0415
    env = os.environ if env is None else env
    if transport is None:
        if env.get(FAKE_ENV):
            transport = _fake_transport(env[FAKE_ENV], token)
        else:
            why = _test_refusal(env)
            if why:
                return {"http_status": None, "headers": {}, "body": "", "error": why}
    payload = {"model": api_model(model), "max_tokens": MAX_TOKENS, "system": SYSTEM_PROMPT,
               "messages": [{"role": "user", "content": _TH.PROBE_PROMPT}]}
    hdrs = {"Authorization": "Bearer " + token, "anthropic-version": ANTHROPIC_VERSION,
            "anthropic-beta": OAUTH_BETA, "content-type": "application/json", "user-agent": USER_AGENT}
    try:
        st, h, b = (transport or urllib_transport)(API_URL, hdrs, json.dumps(payload).encode("utf-8"), float(timeout))
    except Exception as e:  # noqa: BLE001 -- unreachable / timeout / blocked by the outbound gate = did not run (unreadable); never raised to picking
        return {"http_status": None, "headers": {}, "body": "",
                "error": _S.scrub("%s: %s" % (type(e).__name__, e), [token])[:300]}
    return {"http_status": int(st), "headers": unified_headers(h),
            "body": _S.scrub(str(b or "")[-BODY_TAIL:], [token]), "error": ""}
