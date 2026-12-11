# -*- coding: utf-8 -*-
"""model_accounts.modelorder -- a tool's "model order definition": a chain of **model + reasoning effort** entries
(design decision n2, 2026-12-06).

Spec `docs/design/pick.md` §1 / §7. The pool only picks within this chain: inside each entry it switches accounts (a
subscription account for that model / the same model hosted by agy / an API key). It never falls back to a model the tool
did not list, never adds models on its own, never downgrades. Tool has no definition -> `resolve` returns None and
`pool.pick_for` returns `Undefined` (the caller asks the owner via Lark, waits for the reply, edits the definition file
**in its own repo** accordingly, commits, and resumes; the pool does not guess for it).

Definition file (JSON, lives in the **caller's repo**, not in the pool repo): `{"version": 1, "sites": {"<site>[#<category>]":
{"chain": ["<model> <effort>", ...], "at": ..., "by": ..., "note": ...}}}`. Reading and writing both live here (`load` /
`resolve` / `set_chain`) so that "owner replies -> definition updated" is deterministic: the raw reply goes to
`parse_chain`; if it parses it is written, otherwise the reason goes back to the owner (no guessing).
"""
from __future__ import annotations

import dataclasses
import json
import re
import time
from typing import Dict, List, Mapping, Optional, Sequence, Tuple

VERSION = 1
#: Max wait for the lock when writing the definition file (not acquired -> `OrderError`, nothing written).
LOCK_TIMEOUT_S = 5.0
#: Reasoning efforts (closed vocabulary: parsing uses it to split "model" from "effort"; how each vendor uses the word is
#: the caller's business, the pool records it verbatim).
EFFORTS = ("none", "minimal", "low", "medium", "high", "xhigh", "max")
#: Model id prefix -> family. `local:` = a model outside the pool (local Qwen etc.); `pick_for` returns `External` so the
#: caller runs it itself.
FAMILY_PREFIXES: Tuple[Tuple[str, str], ...] = (("claude-", "claude"), ("gpt-", "codex"), ("codex-", "codex"),
                                                ("gemini-", "agy"), ("local:", "local"))
#: Per family, the order in which accounts are tried within one entry (`Candidate.tiers` empty = this list; set = only
#: those, in the given order).
FAMILY_TIERS: Dict[str, Tuple[str, ...]] = {"claude": ("subscription", "agy", "paid"),
                                            "codex": ("subscription", "paid"),
                                            "agy": ("subscription", "paid"),
                                            "local": ()}
#: Rules for common shorthand in owner replies -> concrete model id (only these; anything else is unrecognised -> ask
#: back, no guessing).
_CLAUDE_FAMS = ("opus", "sonnet", "haiku", "fable", "mythos")
#: Chain separators: arrows / semicolons / the full-width CJK comma (U+FF0C, which owner replies may contain), and ASCII
#: commas **outside brackets** (the comma in `[subscription,paid]` does not split).
_SEP = re.compile("\\s*(?:->|\u2192|=>|;|\uff0c|,(?![^\\[\\]]*\\]))\\s*")


class OrderError(ValueError):
    """Malformed definition / unrecognised model (the message is shown to the owner as-is)."""


@dataclasses.dataclass(frozen=True)
class Candidate:
    model: str                        # concrete model id (`claude-opus-5-5` / `gpt-5.5` / `gemini-…` / `local:<name>`)
    effort: str                       # reasoning effort (one of `EFFORTS`)
    tiers: Tuple[str, ...] = ()       # which account tiers this entry may use (empty = `FAMILY_TIERS[family]`)

    @property
    def family(self) -> str:
        return family_of_model(self.model)

    def tier_list(self) -> Tuple[str, ...]:
        return tuple(self.tiers) or FAMILY_TIERS[self.family]

    def text(self) -> str:
        return "%s %s%s" % (self.model, self.effort, (" [%s]" % ",".join(self.tiers)) if self.tiers else "")


def family_of_model(model: str) -> str:
    """Concrete model id -> family (`FAMILY_PREFIXES`). Unrecognised -> `OrderError` (no guessing). Pure function."""
    low = str(model or "").strip().lower()
    for pre, fam in FAMILY_PREFIXES:
        if low.startswith(pre) and len(low) > len(pre):
            return fam
    raise OrderError("cannot tell which family model %r belongs to (known prefixes: %s)" % (model, " / ".join(p for p, _f in FAMILY_PREFIXES)))


def _model_id(words: Sequence[str]) -> str:
    """Model words -> concrete id. `claude-…` / `gpt-…` / `gemini-…` / `local:…` verbatim; `opus 5.5` -> `claude-opus-5-5`;
    `gpt 5.5` -> `gpt-5.5`."""
    if len(words) == 1:
        family_of_model(words[0])
        return words[0]
    if len(words) == 2 and words[0] in _CLAUDE_FAMS and re.fullmatch(r"\d+(?:\.\d+)?", words[1]):
        return "claude-%s-%s" % (words[0], words[1].replace(".", "-"))
    if len(words) == 2 and words[0] == "gpt" and re.fullmatch(r"\d+(?:\.\d+)?", words[1]):
        return "gpt-%s" % words[1]
    raise OrderError("unrecognised model %r: write a concrete id (e.g. claude-opus-5-5 / gpt-5.5 / gemini-<…>)" % " ".join(words))


def parse_entry(text: str) -> Candidate:
    """`"<model> <effort> [tier,tier]"` -> `Candidate`. Pure function; malformed -> `OrderError`."""
    raw = str(text or "").strip()
    tiers: Tuple[str, ...] = ()
    m = re.search(r"\[([^\]]*)\]\s*$", raw)
    if m:
        tiers = tuple(t.strip() for t in m.group(1).split(",") if t.strip())
        raw = raw[:m.start()].strip()
    words = raw.lower().split()
    if len(words) < 2 or words[-1] not in EFFORTS:
        raise OrderError("%r must be written as \"<model> <effort>\", effort being one of %s" % (text, "/".join(EFFORTS)))
    model = _model_id(words[:-1])
    c = Candidate(model=model, effort=words[-1], tiers=tiers)
    bad = [t for t in tiers if t not in FAMILY_TIERS[c.family]]
    if bad:
        raise OrderError("%s has no %s account tier (only %s)" % (model, ",".join(bad), ",".join(FAMILY_TIERS[c.family])))
    return c


def parse_chain(text) -> List[Candidate]:
    """A chain (`"opus 5.5 high -> gpt 5.5 high"` or an already-split list) -> `[Candidate]`. Empty / duplicate ->
    `OrderError`. Pure function."""
    parts = [p for p in (_SEP.split(str(text)) if isinstance(text, str) else list(text)) if str(p).strip()]
    if not parts:
        raise OrderError("the order is empty")
    out = [parse_entry(p) for p in parts]
    seen = set()
    for c in out:
        if (c.model, c.effort) in seen:
            raise OrderError("%s %s is listed twice" % (c.model, c.effort))
        seen.add((c.model, c.effort))
    return out


def load(path: str) -> dict:
    """Definition file -> `{"version", "sites"}`. No file = empty table (no site defined); unreadable -> `OrderError`
    (never treated as an empty table)."""
    try:
        with open(path, encoding="utf-8") as fh:
            d = json.load(fh)
    except FileNotFoundError:
        return {"version": VERSION, "sites": {}}
    except (OSError, ValueError) as e:
        raise OrderError("cannot parse definition file %s (%s)" % (path, type(e).__name__)) from None
    if not isinstance(d, dict) or not isinstance(d.get("sites"), dict):
        raise OrderError("definition file %s is not shaped like {version, sites}" % path)
    return d


def resolve(table: Mapping, site: str, category: str = "") -> Optional[List[Candidate]]:
    """Site (+ category) -> order; looks up `<site>#<category>` first, then `<site>`. Undefined -> None. Malformed row ->
    `OrderError`."""
    sites = (table or {}).get("sites") or {}
    for key in (("%s#%s" % (site, category)) if category else None, site):
        if key and key in sites:
            row = sites[key]
            chain = row.get("chain") if isinstance(row, Mapping) else row
            return parse_chain(chain)
    return None


def set_chain(path: str, site: str, chain_text, *, by: str, note: str = "", now: Optional[float] = None) -> dict:
    """Write one site's order into the definition file (validated by `parse_chain` first, normalised form written;
    atomic write) -> the row written."""
    import fcntl  # noqa: PLC0415
    import os  # noqa: PLC0415
    from model_accounts._internal import atomicio, flockwait  # noqa: PLC0415
    if not str(site or "").strip():
        raise OrderError("site is required")
    chain = parse_chain(chain_text)
    row = {"chain": [c.text() for c in chain], "at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(now)),
           "by": str(by or "")[:80], "note": str(note or "")[:300]}
    os.makedirs(os.path.dirname(os.path.abspath(path)) or ".", exist_ok=True)
    fd = os.open(path + ".lock", os.O_WRONLY | os.O_CREAT, 0o600)
    try:
        flockwait.acquire(fd, timeout=LOCK_TIMEOUT_S, lock_path=path + ".lock", error=OrderError)
        d = load(path)                 # read -> modify -> atomic write under the lock (concurrent sets never drop a row)
        d["version"] = VERSION
        d["sites"][site] = row
        d["sites"] = dict(sorted(d["sites"].items()))
        atomicio.write_text_atomic(path, json.dumps(d, ensure_ascii=False, indent=1) + "\n")
    finally:
        try:
            fcntl.flock(fd, fcntl.LOCK_UN)
        finally:
            os.close(fd)
    return row
