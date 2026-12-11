# -*- coding: utf-8 -*-
"""model_accounts.enginecarry -- carry a session's context across when it **switches engine between claude and agy**.

Spec: `docs/design/account-failover.md` §5.12 (the decision logic lives only in this module; the spec just points here).

## Motivation
When a pod runs out of both Claude subscription accounts halfway through and moves to agy's free Opus, losing the conversation memory is not acceptable.
=> Switching to agy (and handing back to claude when agy runs out) must let the new session pick up the old context, just like switching between claude accounts does (`carryover` moves the transcript).

## Why not "move the file"
Between claude accounts the transcript format is identical, so copying it into the new account's directory is enough for `--resume` (`carryover`). Across engines that does not work (measured 2026-11-30, agy 1.5.20):
- agy stores sessions in `~/.gemini/antigravity-cli/conversations/<id>.db` (sqlite; steps are **schema-less protobuf**), so a claude transcript cannot be written into it;
  agy also has no import command (`agy conversations` only offers list / clean / compact);
- claude cannot read anything agy writes.
=> What we carry is a **transcript digest**: the old session rendered as text (the opening task -- or, if compacted, the last compaction summary -- plus the most recent exchanges, tool results clipped),
prepended to the new session's **first turn** (`carry_block` + `compose`). Every later turn `--resume`s that new session, so the digest stays in its context
-- instead of "go re-read TASK.md", the context is handed over directly.

## Two sources (both already exist; this module records nothing of its own)
- claude transcript: `<config_dir>/projects/<encoded cwd>/<sid>.jsonl` (located via `carryover.find_source`, then a fallback search by sid under every account's projects);
  parsing + redaction are delegated to the host (slot `transcript_flow`, dev-harness = `cardlinks.flowparse.parse`); the last compaction summary (`isCompactSummary`) becomes the head.
- agy transcript: written by agy itself at `~/.gemini/<agy dir>/brain/<session>/.system_generated/logs/transcript_full.jsonl` (one file per session;
  `chunks/` holds the same content split up. Checked 2026-11-30: a 3.7MB / 1167-line engine=agy pod session = the sum of 37 chunks).
  Step types: `USER_INPUT` (body wrapped in `<USER_REQUEST>`) / `PLANNER_RESPONSE` (answer `content` + `tool_calls`) / `GENERIC` (tool output,
  matched in order to the preceding tool calls; `status` ERROR carries `error`) / `SYSTEM_MESSAGE` (hook injection, not carried) / `CHECKPOINT` (agy's compaction summary, becomes the head).
  Redaction goes through the host slot `text_redact` (dev-harness = `cardlinks.flowparse.redact`).

## Callers (three; the wiring lives on the caller side)
- claude -> agy: the shim `agyshim`, when `fresh_ok` drops the claude session's `--resume` (`dropped_key` from `agyleg.translate`) -> `claude_carry`.
- agy -> claude (pool): when the shim falls back to real claude and the session to continue is an agy session (`plan["conv"]`) -> `agy_carry`; when `agyleg.route` sees that the agy session
  cannot be continued, it also switches to the shim's "straight back to claude" leg (env `agyleg.CARRY_FROM_ENV`) -- the body goes via stdin, never argv (Linux caps a single arg at 128KB).
- agy -> claude (engine=agy pod handoff, claude's first turn after `agyauto.plan_handoff_to_claude`): `podwatcher.agyrunner.apply_handoff_carry`.

## Invariants (must not regress)
- **Never raises**: if nothing can be carried, return `text=""` + a one-line `why`, and the caller falls back to the old behaviour ("where to re-read the context") -- switching engine matters more than carrying context
  (same as `carryover` constraint 3).
- The switch is **the same one** as `carryover` (`ACCOUNT_SESSION_CARRYOVER=0` = carry nothing on account switch or engine switch): by design these are the same thing.
- Redaction: if the host did not inject those two slots -> carry nothing (never fall back to sending raw text).
- Total digest length is capped at `max_chars` (env `DIGEST_CHARS_ENV`): the head takes at most `HEAD_SHARE`, the rest is filled from newest backwards; entries that do not fit are dropped whole and the drop count is noted.
"""
from __future__ import annotations

import glob
import json
import os
import re
from typing import Callable, Iterable, List, Mapping, Optional, Sequence, Tuple

#: Upper bound on digest length (characters). Opus context inside agy is far larger (measured: an agy session reached cache_read ~ 510k tokens before compaction);
#: on the claude side it is the new session's first-turn input; ~120k chars ~ 30k-60k tokens.
DIGEST_CHARS_ENV = "ACCOUNT_SESSION_CARRYOVER_DIGEST_CHARS"
DEFAULT_DIGEST_CHARS = 120000
#: Max share of the total taken by the head (task / compaction summary); measured compaction summaries are ~23k-25k chars (agy CHECKPOINT).
HEAD_SHARE = 0.3
#: Per-entry clip lengths (characters).
CLIP_PROMPT = 6000
CLIP_TEXT = 4000
CLIP_TOOL_IN = 600
CLIP_TOOL_OUT = 1200
#: How much of a claude transcript to read (bytes): above this, read the first `TRANSCRIPT_HEAD_BYTES` + the tail for the rest (line-aligned). Largest measured ~ 38MB.
TRANSCRIPT_MAX_BYTES = 48 * 1024 * 1024
TRANSCRIPT_HEAD_BYTES = 2 * 1024 * 1024

#: Subdirectories under agy's home that hold sessions (the CLI uses the first; same set as `nassync.sessions.AGY_SUBDIRS`).
AGY_SUBDIRS = ("antigravity-cli", "antigravity", "antigravity-ide")
AGY_TRANSCRIPTS = ("transcript_full.jsonl", "transcript.jsonl")

ENGINE_CLAUDE = "Claude"
ENGINE_AGY = "agy (Antigravity)"
#: Why the engine switched (spliced into the text the agent sees; closed vocabulary).
WHY_CLAUDE_OUT = "both Claude subscription accounts ran out of quota"
WHY_AGY_OUT = "agy's free Claude quota ran out (or agy is not usable on this machine right now)"
WHY_AGY_HANDOFF = "agy ran out of quota and the pod was handed back to Claude"

_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")
_STAMP_RE = re.compile(r"^(Created|Completed) At: ")


# ───────────────────────── switch / limit ─────────────────────────
def enabled(env: Optional[Mapping[str, str]] = None) -> bool:
    """**The same switch** as transcript carry-over on account switch (`carryover.ENABLED_ENV`)."""
    from model_accounts import carryover as _CO  # noqa: PLC0415
    return _CO.enabled(env)


def max_chars(env: Optional[Mapping[str, str]] = None) -> int:
    """Upper bound on digest length; not a positive integer -> default (never let a broken env become 0 = never carry)."""
    env = os.environ if env is None else env
    try:
        n = int(str(env.get(DIGEST_CHARS_ENV, "")).strip() or DEFAULT_DIGEST_CHARS)
    except (TypeError, ValueError):
        n = DEFAULT_DIGEST_CHARS
    return n if n > 0 else DEFAULT_DIGEST_CHARS


def safe_id(s: str) -> bool:
    """Whether a session id is safe to build a path from (no `/`, wildcards, or `..`)."""
    return bool(_ID_RE.match(str(s or ""))) and ".." not in str(s)


# ───────────────────────── rendering (pure functions) ─────────────────────────
def clip(s: str, n: int) -> str:
    s = str(s or "")
    return s if len(s) <= n else s[:n] + " …[+%d chars]" % (len(s) - n)


def item_line(it: Mapping) -> str:
    """One message-flow item -> one paragraph of the digest; items not carried -> "". Item shape = that of `cardlinks.flowparse.parse` (agy side: `agy_items` builds the same)."""
    role, kind = it.get("role"), it.get("kind")
    if kind == "compact":
        return "[the session was compacted here; what came before is summarised at the top]"
    if role == "user":
        txt = str(it.get("text") or "").strip()
        return "[user%s] %s" % (" command" if kind == "command" else "", clip(txt, CLIP_PROMPT)) if txt else ""
    if kind == "tool":
        shown = str(it.get("input") or it.get("summary") or "").strip()
        s = "[tool %s] %s" % (it.get("name") or "?", clip(shown, CLIP_TOOL_IN))
        res = str(it.get("result") or "").strip()
        if res or it.get("is_error"):
            s += "\n  -> %s%s" % ("(error) " if it.get("is_error") else "", clip(res, CLIP_TOOL_OUT))
        return s
    if kind == "note":
        txt = str(it.get("text") or "").strip()
        return clip(txt, CLIP_TOOL_OUT) if txt else ""
    if role == "assistant":
        txt = str(it.get("text") or "").strip()
        return "[assistant] %s" % clip(txt, CLIP_TEXT) if txt else ""
    return ""


def render(head: str, items: Sequence[Mapping], limit: int) -> dict:
    """Head + message flow -> digest. -> `{"text", "total", "kept", "omitted", "head"}`.

    Head = `head` (compaction summary); if absent -> the first user entry of the flow (removed from the flow to avoid duplication). The head takes at most `HEAD_SHARE * limit`;
    the remaining budget is filled from the **newest** entry backwards; entries that do not fit are dropped whole (never cut in half) and the count is stated."""
    rows = list(items or ())
    head = str(head or "").strip()
    head_label = "summary of the earlier part of the session (written when it was compacted)"
    if not head:
        for i, it in enumerate(rows):
            if it.get("role") == "user" and str(it.get("text") or "").strip():
                head = str(it.get("text")).strip()
                head_label = "the session's opening instruction"
                rows = rows[:i] + rows[i + 1:]
                break
    head_txt = clip(head, max(0, int(limit * HEAD_SHARE))) if head else ""
    lines = [ln for ln in (item_line(it) for it in rows) if ln]
    budget = max(0, limit - len(head_txt))
    tail: List[str] = []
    used = 0
    for ln in reversed(lines):
        if used + len(ln) + 1 > budget:
            break
        tail.append(ln)
        used += len(ln) + 1
    tail.reverse()
    omitted = len(lines) - len(tail)
    parts = []
    if head_txt:
        parts.append("=== %s ===\n%s" % (head_label, head_txt))
    if omitted:
        parts.append("[... %d earlier entr%s omitted to fit ...]" % (omitted, "y" if omitted == 1 else "ies"))
    if tail:
        parts.append("=== most recent activity, oldest first ===\n" + "\n".join(tail))
    return {"text": "\n\n".join(parts), "total": len(lines), "kept": len(tail), "omitted": omitted,
            "head": bool(head_txt)}


def carry_block(digest: str, *, src_engine: str, dst_engine: str, src_id: str, why: str) -> str:
    """The text for the new session's first turn (digest + how to use it). Pure; `compose` prepends it to this turn's body."""
    return ("[CONTEXT CARRIED OVER FROM YOUR PREVIOUS SESSION]\n"
            "You are continuing work that was already in progress in an earlier %s session (%s). It moved because %s; "
            "from now on the work runs on %s, which cannot resume that session natively. Below is a digest of that "
            "session's transcript: "
            "its opening instruction (or the summary written when it was compacted) followed by the most recent activity, "
            "with older entries and long tool output trimmed. Treat it as your own memory of the work so far: do not redo "
            "steps it shows as finished, and continue from where it stopped. Where the digest and the files on disk / git "
            "disagree, the files on disk are the truth.\n"
            "<<<CARRIED-TRANSCRIPT\n%s\nCARRIED-TRANSCRIPT>>>\n\n"
            "The instruction for this turn follows.\n\n") % (src_engine, src_id or "?", why, dst_engine, digest)


def compose(block: str, prompt: str) -> str:
    """Digest block + this turn's body (the provenance label is a substring check, need not come first; `harnessmark.mark` is idempotent, so marking again downstream does not duplicate)."""
    return (block or "") + (prompt or "")


# ───────────────────────── claude transcript ─────────────────────────
def claude_config_dirs(env: Optional[Mapping[str, str]] = None, home: Optional[str] = None) -> List[str]:
    """Config dirs that may hold the claude transcript (this run's `CLAUDE_CONFIG_DIR` first, then accounts in order, finally `~/.claude`; existing only, deduped, order kept)."""
    env = os.environ if env is None else env
    home = home or os.path.expanduser("~")
    cands = [str(env.get("CLAUDE_CONFIG_DIR") or "").strip()]
    try:
        from model_accounts import balance as _B  # noqa: PLC0415
        cands += [_B.config_dir(a, home) for a in _B.env_order()]
    except Exception:  # noqa: BLE001
        pass
    cands.append(os.path.join(home, ".claude"))
    out: List[str] = []
    for c in cands:
        if not c:
            continue
        n = os.path.normpath(os.path.expanduser(c))
        if n not in out and os.path.isdir(n):
            out.append(n)
    return out


def find_claude_transcript(session_id: str, cwd: str, dirs: Sequence[str]) -> str:
    """-> path of this claude session's transcript ("" if not found). First an exact lookup by cwd (`carryover.find_source`, realpath and as-given),
    then a fallback search by sid under every account's `projects/*/` (session ids are uuids, globally unique; found even when the cwd encoding does not match)."""
    if not safe_id(session_id):
        return ""
    from model_accounts import carryover as _CO  # noqa: PLC0415
    for d in dirs:
        p = _CO.find_source(d, cwd, session_id)
        if p:
            return p
    hits: List[str] = []
    for d in dirs:
        hits += [h for h in glob.glob(os.path.join(glob.escape(d), "projects", "*", glob.escape(session_id) + ".jsonl"))
                 if os.path.isfile(h)]
    if not hits:
        return ""
    return max(hits, key=os.path.getmtime)


def read_capped(path: str, cap: int = TRANSCRIPT_MAX_BYTES, head: int = TRANSCRIPT_HEAD_BYTES) -> str:
    """Read a transcript (<= cap: whole file; above: first `head` bytes + the tail for the rest, both line-aligned, never a partial line)."""
    size = os.path.getsize(path)
    with open(path, "rb") as fh:
        if size <= cap:
            data = fh.read()
        else:
            h = fh.read(head)
            h = h[:h.rfind(b"\n") + 1]
            fh.seek(size - (cap - head))
            t = fh.read()
            t = t[t.find(b"\n") + 1:]
            data = h + t
    return data.decode("utf-8", "replace")


def _blocks_text(content) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return "\n".join(str(b.get("text") or "") for b in content
                         if isinstance(b, dict) and b.get("type") == "text")
    return ""


#: How many lines back from the compaction boundary to search for the start of the "preserved verbatim" segment (measured: it sits a few lines before the boundary -- the last tool call + result).
PRESERVED_LOOKBACK = 2000


def _loads(ln: str) -> Optional[dict]:
    try:
        d = json.loads(ln)
    except ValueError:
        return None
    return d if isinstance(d, dict) else None


def _preserved_lines(lines: List[str], summary_at: int) -> List[str]:
    """The segment the last compaction **kept verbatim** (from the boundary line's `compactMetadata.preservedSegment.headUuid` up to just before the boundary line).
    Checked on a 38MB transcript (2026-11-30): the last tool call + result before the boundary are kept verbatim and logically follow the summary (`anchorUuid` = summary).
    Not recognised -> []."""
    for b in range(summary_at - 1, max(-1, summary_at - 50), -1):
        if '"compact_boundary"' not in lines[b]:
            continue
        d = _loads(lines[b]) or {}
        seg = (d.get("compactMetadata") or {}).get("preservedSegment") if isinstance(d.get("compactMetadata"), dict) else None
        head = seg.get("headUuid") if isinstance(seg, dict) else None
        if not isinstance(head, str) or not head:
            return []
        for j in range(b - 1, max(-1, b - PRESERVED_LOOKBACK), -1):
            if head in lines[j] and (_loads(lines[j]) or {}).get("uuid") == head:
                return lines[j:b]
        return []
    return []


def split_at_last_compact(text: str) -> Tuple[str, str]:
    """Raw claude transcript -> (body of the last compaction summary, the verbatim-preserved segment + lines after the summary). Never compacted -> ("", raw). Pure.
    `--resume` itself only reads from the last compaction; content before the summary (except the preserved segment) is invisible to claude too -- do not render it again."""
    lines = (text or "").split("\n")
    for i in range(len(lines) - 1, -1, -1):
        ln = lines[i]
        if '"isCompactSummary"' not in ln:
            continue
        d = _loads(ln)
        if not (d and d.get("isCompactSummary") and d.get("type") == "user" and not d.get("isSidechain")):
            continue
        msg = d.get("message") if isinstance(d.get("message"), dict) else {}
        return _blocks_text(msg.get("content")).strip(), "\n".join(_preserved_lines(lines, i) + lines[i + 1:])
    return "", text or ""


def _host(name: str) -> Callable:
    from model_accounts import host as _H  # noqa: PLC0415
    return _H.get(name)


def _none(why: str, **kw) -> dict:
    d = {"text": "", "why": why, "src": "", "chars": 0, "kept": 0, "total": 0}
    d.update(kw)
    return d


def claude_carry(session_id: str, *, cwd: str, env: Optional[Mapping[str, str]] = None, home: Optional[str] = None,
                 dirs: Optional[Sequence[str]] = None, limit: Optional[int] = None, why: str = WHY_CLAUDE_OUT) -> dict:
    """claude session -> the text for the new agy session's first turn. -> `{"text", "why", "src", "chars", "kept", "total"}`; **never raises**."""
    try:
        if not enabled(env):
            return _none("context carry-over on account switch is disabled (ACCOUNT_SESSION_CARRYOVER=0)")
        if not safe_id(session_id):
            return _none("no usable claude session id")
        ds = list(dirs) if dirs is not None else claude_config_dirs(env, home)
        src = find_claude_transcript(session_id, cwd, ds)
        if not src:
            return _none("no transcript for claude session %s under any account's projects (searched %s)" % (session_id, ", ".join(ds) or "none"))
        summary, rest = split_at_last_compact(read_capped(src))
        items = _host("transcript_flow")(rest)
        if summary:
            summary = _host("text_redact")(summary)
        d = render(summary, items, limit or max_chars(env))
        if not d["text"].strip():
            return _none("the transcript of claude session %s has nothing to carry" % session_id, src=src)
        text = carry_block(d["text"], src_engine=ENGINE_CLAUDE, dst_engine=ENGINE_AGY, src_id=session_id, why=why)
        return {"text": text, "why": "carried claude session %s (%d chars, latest %d/%d entries%s)" % (
            session_id, len(d["text"]), d["kept"], d["total"], ", incl. compaction summary" if summary else ""),
            "src": src, "chars": len(d["text"]), "kept": d["kept"], "total": d["total"]}
    except Exception as e:  # noqa: BLE001 -- failing to carry means not carrying; never let the engine switch blow up with it
        return _none("reading the claude transcript failed (%s: %s)" % (type(e).__name__, e))


# ───────────────────────── agy transcript ─────────────────────────
def agy_transcript_path(conv: str, home: Optional[str] = None) -> str:
    """agy session -> the transcript agy wrote itself (`transcript_full.jsonl` preferred); not found -> ""."""
    if not safe_id(conv):
        return ""
    home = home or os.path.expanduser("~")
    for sub in AGY_SUBDIRS:
        logs = os.path.join(home, ".gemini", sub, "brain", conv, ".system_generated", "logs")
        for name in AGY_TRANSCRIPTS:
            p = os.path.join(logs, name)
            if os.path.isfile(p):
                return p
    return ""


def _user_request(content: str) -> str:
    s = str(content or "")
    a, b = s.find("<USER_REQUEST>"), s.find("</USER_REQUEST>")
    if a >= 0 and b > a:
        return s[a + len("<USER_REQUEST>"):b].strip()
    return s.strip()


def _strip_stamps(content: str) -> str:
    lines = str(content or "").split("\n")
    i = 0
    while i < len(lines) and _STAMP_RE.match(lines[i]):
        i += 1
    return "\n".join(lines[i:]).strip()


def agy_items(lines: Iterable[str]) -> Tuple[str, List[dict]]:
    """Lines of agy's `transcript_full.jsonl` -> (last compaction summary, message flow after it). Pure; item shape follows `cardlinks.flowparse`."""
    head = ""
    items: List[dict] = []
    pending: List[dict] = []
    for raw in lines:
        s = (raw or "").strip()
        if not s.startswith("{"):
            continue
        try:
            d = json.loads(s)
        except ValueError:
            continue
        if not isinstance(d, dict):
            continue
        typ = str(d.get("type") or "")
        status = str(d.get("status") or "").upper()
        content = d.get("content") if isinstance(d.get("content"), str) else ""
        if typ == "CHECKPOINT":
            head, items, pending = content.strip(), [], []
        elif typ == "USER_INPUT":
            txt = _user_request(content)
            if txt:
                items.append({"role": "user", "kind": "prompt", "text": txt})
            pending = []
        elif typ == "SYSTEM_MESSAGE":
            continue
        elif typ == "PLANNER_RESPONSE":
            if content.strip():
                items.append({"role": "assistant", "kind": "text", "text": content.strip()})
            for tc in d.get("tool_calls") or ():
                if not isinstance(tc, dict):
                    continue
                args = tc.get("args")
                it = {"role": "assistant", "kind": "tool", "name": str(tc.get("name") or "?"),
                      "input": json.dumps(args, ensure_ascii=False) if args is not None else ""}
                items.append(it)
                pending.append(it)
        elif typ == "GENERIC":
            err = status == "ERROR"
            out = str(d.get("error") or "") if err and d.get("error") else _strip_stamps(content)
            if status == "RUNNING":
                out = "(still running in the background) " + out
            if pending:
                tgt = pending.pop(0)
                tgt["result"], tgt["is_error"] = out, err
            elif out:
                items.append({"role": "assistant", "kind": "tool", "name": "?", "input": "", "result": out,
                              "is_error": err})
        elif content.strip():
            items.append({"role": "system", "kind": "note", "text": "[agy %s] %s" % (typ or "?", content.strip())})
    return head, items


def _redact_items(items: List[dict], red: Callable[[str], str]) -> List[dict]:
    out = []
    for it in items:
        it = dict(it)
        for k in ("text", "input", "result"):
            if it.get(k):
                it[k] = red(str(it[k]))
        out.append(it)
    return out


def agy_carry(conv: str, *, env: Optional[Mapping[str, str]] = None, home: Optional[str] = None,
              limit: Optional[int] = None, why: str = WHY_AGY_OUT, current_prompt: str = "") -> dict:
    """agy session -> the text for the new claude session's first turn. -> same as `claude_carry`; **never raises**.

    `current_prompt`: the prompt this turn was meant for agy, which agy recorded but never answered (the shim fell back on the spot) -> drop that same user entry
    from the end of the digest (it follows verbatim as this turn's body; it must not appear twice)."""
    try:
        if not enabled(env):
            return _none("context carry-over on account switch is disabled (ACCOUNT_SESSION_CARRYOVER=0)")
        src = agy_transcript_path(conv, home)
        if not src:
            return _none("no transcript for agy session %s on this machine" % (conv or "?"))
        with open(src, encoding="utf-8", errors="replace") as fh:
            head, items = agy_items(fh)
        cur = str(current_prompt or "").strip()
        if cur and items and items[-1].get("role") == "user" and str(items[-1].get("text") or "").strip() == cur:
            items = items[:-1]
        red = _host("text_redact")
        items = _redact_items(items, red)
        if head:
            head = red(head)
        d = render(head, items, limit or max_chars(env))
        if not d["text"].strip():
            return _none("the transcript of agy session %s has nothing to carry" % conv, src=src)
        text = carry_block(d["text"], src_engine=ENGINE_AGY, dst_engine=ENGINE_CLAUDE, src_id=conv, why=why)
        return {"text": text, "why": "carried agy session %s (%d chars, latest %d/%d entries%s)" % (
            conv, len(d["text"]), d["kept"], d["total"], ", incl. compaction summary" if head else ""),
            "src": src, "chars": len(d["text"]), "kept": d["kept"], "total": d["total"]}
    except Exception as e:  # noqa: BLE001
        return _none("reading the agy transcript failed (%s: %s)" % (type(e).__name__, e))
