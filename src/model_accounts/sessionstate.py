# -*- coding: utf-8 -*-
"""model_accounts.sessionstate -- reads the **tail** of a Claude Code session transcript (JSONL) to decide which state the session is in right now, and when its rate limit lifts.

## Why read the transcript instead of sending a request to try (ported from Gideon `src/gideon/dev/quota.py`)
When usage limits hit, Claude Code appends a **synthetic** assistant record to the transcript (all 1944 such records in two mac config dirs over 60 days, measured 2026-10-18):

    {"type":"assistant","isApiErrorMessage":true,"error":"rate_limit","apiErrorStatus":429,
     "quotaLimits":{"status":"rejected","resetsAt":1787184000,"rateLimitType":"five_hour",…},
     "message":{"content":[{"type":"text","text":"You've hit your session limit · resets 6:10pm (America/Los_Angeles)"}]}}

`quotaLimits.resetsAt` is epoch seconds from the server -- while waiting, **not a single probe request is needed** (blind retries every 30 minutes
could burn one or two hundred attempts against a weekly quota). Note: `claude -p`'s stdout does **not** carry this field (pod logs only have the banner line); it is only in the transcript.

## Predicate priority (do not reverse)
1. `quotaLimits.resetsAt` (structured, most reliable) -- `quota_resets_at`;
2. only if absent, parse the banner -- reuses `ratelimit.parse_reset_instant` (no time zone means the **local time zone**, not UTC);
3. neither -> `None`; how long to wait is left to the caller's fallback `ratelimit.next_wait_sec(None, ...)`.

## Only the last conversation record counts
Rate-limit text gets quoted in message bodies (sessions discussing rate limits have it all the time), so only the **last** user/assistant record counts, and it must be
a synthetic `isApiErrorMessage` record; the banner pattern is `ratelimit.RATE_LIMIT_BANNER_RE` (the version with 0 false positives on 273 real logs).
Non-conversation lines such as `api-request-blob`, sidechains and `isMeta` are all skipped (knowledge card `claude-transcript-api-request-blob-echoes-tool-use`).
"""
from __future__ import annotations

import glob
import json
import os
import re
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Iterable, List, Optional

from model_accounts import ratelimit as RL

__all__ = ["ACTIVE", "ENDED", "LIMITED", "TRANSIENT", "AUTH", "FATAL", "EMPTY", "STATES",
           "SessionState", "quota_resets_at", "classify_record", "is_dialog", "last_dialog",
           "state_of_lines", "read_tail_lines", "session_state", "find_session_file", "TAIL_BYTES"]

# States (closed vocabulary; callers branch with ==; adding one requires changing autodevdispatch.relay too)
ACTIVE = "active"          # last record is a user message / tool result / unfinished assistant -- the session is working (or its process was killed while working)
ENDED = "ended"            # assistant finished a turn normally (waiting for input)
LIMITED = "limited"        # hit a usage limit; wait until it lifts
TRANSIENT = "transient"    # 529 / 503 / network / 429 without quota info -- a short wait then continue
AUTH = "auth"              # authentication failure -- waiting will not help
FATAL = "fatal"            # 400 / context too long etc. -- resuming only makes it worse
EMPTY = "empty"            # no conversation record readable
STATES = (ACTIVE, ENDED, LIMITED, TRANSIENT, AUTH, FATAL, EMPTY)

#: Verbatim permanent errors (resuming the same session would just hit them again).
FATAL_RE = re.compile(r"prompt is too long|context (?:window|length) exceeded|invalid_request_error"
                      r"|request too large|maximum context length", re.IGNORECASE)
#: Read only this many bytes from the end of the transcript (transcripts are often tens of MB; the last conversation record is always at the end).
TAIL_BYTES = 512 * 1024


@dataclass(frozen=True)
class SessionState:
    state: str
    at: Optional[datetime] = None          # time of the last conversation record (UTC)
    resets_at: Optional[datetime] = None   # only for LIMITED: when it lifts (UTC); unreadable = None
    limit_type: str = ""                   # five_hour / seven_day ... (from quotaLimits)
    detail: str = ""                       # banner / original error text (truncated)
    uuid: str = ""                         # uuid of the last conversation record -- to tell "has there been progress since"


def _ts(rec: dict) -> Optional[datetime]:
    v = rec.get("timestamp")
    if not isinstance(v, str):
        return None
    try:
        d = datetime.fromisoformat(v.replace("Z", "+00:00"))
    except ValueError:
        return None
    return d if d.tzinfo else None


def _text(rec: dict) -> str:
    msg = rec.get("message")
    c = msg.get("content") if isinstance(msg, dict) else None
    if isinstance(c, str):
        return c
    if isinstance(c, list):
        return "\n".join(str(x.get("text") or "") for x in c if isinstance(x, dict) and x.get("type") == "text")
    return ""


def quota_resets_at(rec: Any) -> Optional[datetime]:
    """The **structured** lift time in a synthetic rate-limit record (`quotaLimits.resetsAt`, epoch seconds -> UTC); missing / bad value -> `None`. Pure function."""
    if not isinstance(rec, dict):
        return None
    q = rec.get("quotaLimits")
    ra = q.get("resetsAt") if isinstance(q, dict) else None
    if isinstance(ra, bool) or not isinstance(ra, (int, float)) or not ra > 0:
        return None
    try:
        return datetime.fromtimestamp(float(ra), tz=timezone.utc)
    except (OverflowError, OSError, ValueError):
        return None


def _is_limit(rec: dict, text: str) -> bool:
    """Is this synthetic error record a **usage limit** (the kind where you wait for the lift time).

    Does not just look at `error == "rate_limit"` / 429: a 429 without quota info and without a banner is short-term throttling, handled as TRANSIENT with a short wait
    (falling back to a 30-minute rate-limit wait would be a loss). Real usage limits always carry `quotaLimits` (measured 1944/1944) or a banner."""
    q = rec.get("quotaLimits")
    if isinstance(q, dict) and (q.get("status") == "rejected" or quota_resets_at(rec) is not None):
        return True
    return RL.is_rate_limit_banner(text)


def classify_record(rec: dict, *, now: Optional[datetime] = None) -> SessionState:
    """One conversation record (type user / assistant) -> state. Pure function. `now` is only used for the banner fallback parse (aware)."""
    at = _ts(rec)
    uuid = str(rec.get("uuid") or "")
    if rec.get("type") == "user":
        return SessionState(ACTIVE, at=at, uuid=uuid)
    text = _text(rec)
    if rec.get("isApiErrorMessage"):
        err = str(rec.get("error") or "")
        status = rec.get("apiErrorStatus")
        if _is_limit(rec, text):
            resets = quota_resets_at(rec)
            if resets is None:
                try:
                    resets = RL.parse_reset_instant(text, now=now)
                except Exception:  # noqa: BLE001 -- cannot compute = unreadable, never guess
                    resets = None
            q = rec.get("quotaLimits") if isinstance(rec.get("quotaLimits"), dict) else {}
            return SessionState(LIMITED, at=at, resets_at=resets, limit_type=str(q.get("rateLimitType") or ""),
                                detail=text[:300], uuid=uuid)
        from model_accounts import apileg as _AL  # noqa: PLC0415 -- the API account-limit markers live only there
        if _AL.is_api_account_limit(err + " " + text, status=status):
            # The third-tier API leg hit an Anthropic account limit (balance / spend cap / billing): it is a 400 or 402, not FATAL (that would mark the dispatch blocked)
            # and not TRANSIENT (short wait then retry = hammering requests); wait it out like a rate limit; lift time unreadable -> the caller falls back to `next_wait_sec(None)` (decided 2026-10-22).
            return SessionState(LIMITED, at=at, detail=(text or err)[:300], uuid=uuid, limit_type="api_account")
        if RL.is_cloudflare_block(text, status=status) or RL.is_cloudflare_block(err, status=status):
            # Cloudflare block page: the CLI wraps it as 403 "Failed to authenticate", which is NOT a bad credential -> transient (predicate ported from Gideon dev/quota.py,
            # checked before auth; if detail has no recognizable marker, `CLOUDFLARE_TAG` is added so downstream greps find it).
            raw = (text or err)[:300]
            return SessionState(TRANSIENT, at=at, uuid=uuid,
                                detail=raw if (RL.CLOUDFLARE_RE.search(raw) or RL.CLOUDFLARE_WEAK_RE.search(raw))
                                else ("%s:%s" % (RL.CLOUDFLARE_TAG, raw))[:300])
        if status == 401 or err in ("authentication_failed", "auth") or RL.AUTH_FAILURE_RE.search(text):
            return SessionState(AUTH, at=at, detail=text[:300], uuid=uuid)
        if status in (400, 413) or FATAL_RE.search(text) or FATAL_RE.search(err):
            return SessionState(FATAL, at=at, detail=(text or err)[:300], uuid=uuid)
        return SessionState(TRANSIENT, at=at, detail=(text or err)[:300], uuid=uuid)
    msg = rec.get("message") if isinstance(rec.get("message"), dict) else {}
    if msg.get("stop_reason") in ("end_turn", "stop_sequence", "max_tokens"):
        return SessionState(ENDED, at=at, detail=text[-300:], uuid=uuid)
    return SessionState(ACTIVE, at=at, uuid=uuid)


def is_dialog(rec: Any) -> bool:
    """Is this a main-line conversation record (user / assistant; not sidechain, not isMeta, has a message)."""
    if not isinstance(rec, dict) or rec.get("type") not in ("user", "assistant"):
        return False
    if rec.get("isSidechain") or rec.get("isMeta"):
        return False
    return isinstance(rec.get("message"), dict)


def last_dialog(lines: Iterable[Any]) -> Optional[dict]:
    last = None
    for rec in lines or ():
        if is_dialog(rec):
            last = rec
    return last


def state_of_lines(lines: Iterable[Any], *, now: Optional[datetime] = None) -> SessionState:
    """Transcript lines (list of dicts) -> state of the last conversation record. Pure function."""
    rec = last_dialog(lines)
    return classify_record(rec, now=now) if rec is not None else SessionState(EMPTY)


def read_tail_lines(path: str, max_bytes: int = TAIL_BYTES) -> List[dict]:
    """Read the jsonl tail -> list of dicts (the first line, cut mid-way, is dropped); unreadable -> `[]` (never raises)."""
    try:
        size = os.path.getsize(path)
        with open(path, "rb") as fh:
            if size > max_bytes:
                fh.seek(size - max_bytes)
                fh.readline()
            raw = fh.read()
    except OSError:
        return []
    out = []
    for line in raw.decode("utf-8", errors="replace").splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            d = json.loads(line)
        except ValueError:
            continue
        if isinstance(d, dict):
            out.append(d)
    return out


def session_state(path: str, *, now: Optional[datetime] = None) -> SessionState:
    return state_of_lines(read_tail_lines(path), now=now)


def find_session_file(session_id: str, config_dir: str) -> Optional[str]:
    """`<config_dir>/projects/*/<sid>.jsonl` (direct glob, does not rely on the cwd encoding rules; with multiple hits take the newest)."""
    if not session_id or not config_dir:
        return None
    hits = glob.glob(os.path.join(glob.escape(config_dir), "projects", "*", glob.escape(session_id) + ".jsonl"))

    def _m(p):
        try:
            return os.path.getmtime(p)
        except OSError:
            return -1.0
    hits.sort(key=_m, reverse=True)
    return hits[0] if hits else None
