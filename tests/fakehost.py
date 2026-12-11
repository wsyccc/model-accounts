# -*- coding: utf-8 -*-
"""fakehost -- the **fake host** for account-pool tests (a test-only fixture module; not part of the pool's interface, production code must not import it).

dev-harness tests inject dev-harness's real implementations into the host slots via `import accounts`; this repo has no host, so:
- `conftest.py`'s autouse fixture clears the injection table before each test, then injects the **side-effect-free** default slots (`defaults`):
  `host_root` -> this test's own temp dir (never this repo or a real dev-harness repo root), `machine_name` -> a fixed name,
  `tiertable` -> `FakeTiers` (knows only the names the pool uses), `transcript_flow` / `text_redact` -> pure-function fakes; restored afterwards.
- Tests needing other slots (`notifier` / `fleet_run` / `secret_fetch` ...) inject their own fakes via `fakehost.provide(monkeypatch, slot=impl)`;
  not injected = `HostMissing`, matching production behavior when the host did not inject (do not add a default notifier here for convenience: tests that forgot to inject would silently pass).
"""
from __future__ import annotations

import os
import re
import sys
from typing import Any, Dict, Optional, Tuple

_SRC = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "src")
if _SRC not in sys.path:
    sys.path.insert(0, _SRC)

from model_accounts import host  # noqa: E402

MACHINE = "fake-machine"
PROJECT = "fake-project"


class FakeTiers:
    """Fake for host slot `tiertable`: the pool only uses `resolve` / `parse_spec` / `model_family` / `BUILTIN_DEFAULT_TIER` /
    `CLAUDE_FAMILIES` / `CELLS` / `ENGINE_*` (see `model_accounts.host.SLOTS`). The table is the test's own, not anyone's real tier table."""

    ENGINE_CLAUDE = "claude"
    ENGINE_CODEX = "codex"
    ENGINE_AGY = "agy"
    CLAUDE_FAMILIES: Tuple[str, ...] = ("opus", "sonnet", "haiku", "fable")
    CELLS: Dict[str, Tuple[str, ...]] = {
        "claude": ("high", "medium", "low", "review", "plan", "opusonly"),
        "codex": ("high", "medium", "low"),
        "agy": ("high", "medium", "low"),
    }
    BUILTIN_DEFAULT_TIER: Dict[str, str] = {"claude": "high", "codex": "high", "agy": "high"}
    TABLE: Dict[Tuple[str, str], str] = {
        ("claude", "high"): "claude-opus-5-5",
        ("claude", "medium"): "claude-sonnet-5-5",
        ("claude", "low"): "claude-haiku-5-5",
        ("claude", "review"): "claude-opus-5-5",
        ("claude", "plan"): "claude-fable-5-2",
        ("claude", "opusonly"): "claude-opus-5-5",
        ("codex", "high"): "gpt-6.1-sol",
        ("codex", "medium"): "gpt-6.1-sol",
        ("codex", "low"): "gpt-6.1-sol-mini",
        ("agy", "high"): "gemini-4-neon-high",
        ("agy", "medium"): "gemini-4-neon-medium",
        ("agy", "low"): "gemini-4-neon-low",
    }
    _SPEC = re.compile(r"(high|medium|low|review|plan|opusonly)(\[[0-9a-z]{1,8}\])?")
    _FAMILY = re.compile(r"(?:claude-)?(opus|sonnet|haiku|fable)(?:[-\[].*)?", re.IGNORECASE)

    def parse_spec(self, value: Optional[str]):
        m = self._SPEC.fullmatch(str(value or "").strip())
        return (m.group(1), m.group(2) or "") if m else None

    def resolve(self, engine: str, spec: str) -> str:
        p = self.parse_spec(spec)
        if p is None:
            return spec
        return self.TABLE[(engine, p[0])] + p[1]

    def model_family(self, model: Optional[str]) -> str:
        m = self._FAMILY.fullmatch(str(model or "").strip())
        return m.group(1).lower() if m else ""


class FakeNotifier:
    """Fake for host slot `notifier`: shaped per the contract in `model_accounts.host.SLOTS["notifier"]`, **records only, never sends**.
    `bark_ok` / `lark_ok` control whether the two outlets succeed or fail; `dm` controls `should_dm`. Recorded: `barks` / `larks` / `digests`."""

    RUN_MARK = "▶ Run on"   # shaped like dev-harness `ownalert.RUN_MARK` (the pool uses it to recognize "this part is a command line")

    def __init__(self, *, bark_ok: bool = True, lark_ok: bool = True, dm: bool = True,
                 fleet: Optional[Dict[str, str]] = None):
        self.bark_ok, self.lark_ok, self.dm = bark_ok, lark_ok, dm
        self.fleet = dict(fleet or {})      # machine name -> that machine's host repo root (`fleet_repo`; dev-harness = fleet roster)
        self.barks: list = []
        self.larks: list = []
        self.digests: list = []

    def should_dm(self, kind) -> bool:
        return self.dm

    def stamp(self, md: str) -> str:
        """Shaped like dev-harness `ownalert.stamp`: prefixes the first line with `【machine】`, idempotent."""
        if not md or md.lstrip().startswith("【"):
            return md
        return "【%s】 %s" % (MACHINE, md.lstrip())

    def machine_name(self) -> str:
        return MACHINE

    def fleet_repo(self, name: str):
        return self.fleet.get(name)

    def run_line(self, cmd: str, *, on=None) -> str:
        """Shaped like dev-harness `ownalert.run_line`, the "paste into the local terminal" variant: `▶ Run on <machine> terminal (paste and run):` + the command in backticks."""
        cmd = (cmd or "").strip()
        return "%s %s terminal (paste and run):\n`%s`" % (self.RUN_MARK, (on or "").strip() or MACHINE, cmd) if cmd else ""

    def bark(self, title: str, text: str, *, group: str):
        self.barks.append({"title": title, "body": text, "group": group})
        return {"ok": True} if self.bark_ok else {"ok": False, "reason": "fake bark rejected (test)"}

    def lark(self, text: str, *, timeout: float):
        self.larks.append(text)
        return self.lark_ok

    def digest(self, text: str, *, event: str, source: str, path: Optional[str] = None):
        self.digests.append({"text": text, "event": event, "source": source})
        return {"ok": True}


#: Shapes the fake redactor recognizes (the test's own, not anyone's real list): common API key / token prefixes followed by a long run.
_SECRET = re.compile(r"\b(?:sk-[A-Za-z0-9_-]{16,}|ghp_[A-Za-z0-9]{20,}|xox[abp]-[A-Za-z0-9-]{10,})")


def fake_redact(text: str) -> str:
    """Fake for host slot `text_redact`: replaces strings matched by `_SECRET` with `[REDACTED]`."""
    return _SECRET.sub("[REDACTED]", str(text or ""))


def _blocks(content):
    return content if isinstance(content, list) else [{"type": "text", "text": content}] if content else []


def fake_transcript_flow(jsonl_text: str) -> list:
    """Minimal fake for host slot `transcript_flow` (dev-harness = `cardlinks.flowparse.parse`): claude transcript -> message flow, shaped per
    the keys `model_accounts.enginecarry.item_line` consumes; redacted (`fake_redact`); side chains / thinking blocks are excluded."""
    items, tools = [], {}
    for line in str(jsonl_text or "").splitlines():
        try:
            d = __import__("json").loads(line)
        except ValueError:
            continue
        if not isinstance(d, dict) or d.get("isSidechain") or d.get("type") not in ("user", "assistant"):
            continue
        msg = d.get("message") if isinstance(d.get("message"), dict) else {}
        for b in _blocks(msg.get("content")):
            if not isinstance(b, dict):
                continue
            t = b.get("type")
            if t == "text" and str(b.get("text") or "").strip():
                items.append({"role": d["type"], "kind": "text", "text": fake_redact(b["text"])})
            elif t == "tool_use":
                it = {"role": "assistant", "kind": "tool", "name": b.get("name") or "?",
                      "input": fake_redact(__import__("json").dumps(b.get("input"), ensure_ascii=False)),
                      "result": "", "is_error": False}
                tools[b.get("id")] = it
                items.append(it)
            elif t == "tool_result" and b.get("tool_use_id") in tools:
                c = b.get("content")
                out = c if isinstance(c, str) else " ".join(str(x.get("text") or "") for x in _blocks(c)
                                                            if isinstance(x, dict))
                tools[b["tool_use_id"]].update(result=fake_redact(out), is_error=bool(b.get("is_error")))
    return items


def defaults(host_root: str) -> Dict[str, Any]:
    """Side-effect-free default slots (values, not loaders): host root, machine name, project name, fake tier table, fake transcript parser + fake redactor (pure functions)."""
    return {"host_root": lambda: host_root, "machine_name": lambda: MACHINE, "project_name": lambda: PROJECT,
            "tiertable": FakeTiers(),
            "transcript_flow": fake_transcript_flow, "text_redact": fake_redact}


def reset(monkeypatch, host_root: str) -> None:
    """Clear the injection table (restored by monkeypatch afterwards) and inject `defaults`."""
    monkeypatch.setattr(host, "_loaders", {})
    for name, value in defaults(host_root).items():
        host.provide(name, (lambda v=value: v))


def provide(monkeypatch, **slots: Any) -> None:
    """Inject fake slots: `provide(monkeypatch, notifier=FakeNotifier())`. The value goes to `host.get` as is (the loader returns it every time).
    The `monkeypatch` parameter only reminds callers that the injection table is restored by conftest's autouse fixture after each test."""
    del monkeypatch
    for name, value in slots.items():
        host.provide(name, (lambda v=value: v))
