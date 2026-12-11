# -*- coding: utf-8 -*-
"""model_accounts.agyshim — `bin/claude-agy`: a **claude-shaped shim** that runs one call on the claude pool's agy leg (rules live in `model_accounts.agyleg`).

Swapped in only by `agyleg.route` (argv[0] replaced with this shim, the rest unchanged; the real claude is in env `agyleg.REAL_CLAUDE_ENV`). It:
1. Translates the claude command line into agy's via `agyleg.translate`; the prompt (positional arg, or what the caller pipes on stdin) is handed to agy **via stdin**
   (`--input-format stream-json`, one line `{"event":"user","message":{"content":…}}`, verified 2026-11-30 against agy 1.5.20;
   never in argv — Linux caps a single argument at 128KB);
2. Translates agy's stream-json back into the claude shape the caller asked for (`--output-format text|json|stream-json`; `session_id` = the id the caller
   knows, `modelUsage` keys = the concrete claude model), so the caller's parsing / rate-limit logic needs no change;
3. agy quota exhausted / auth lost **before any output was emitted** → record it (`agyleg.mark_exhausted` / `mark_not_logged_in`) → immediately run the next tier
   (`agyleg.api_fallback_env`: API leg or subscription unchanged) on the real claude with the same command and prompt; the caller sees an ordinary claude run.
   Hit after output was already emitted → return a claude-shaped error result as-is (original text keeps agy's quota wording, which the caller's rate-limit leg recognizes) + record exhaustion.
4. Context carry-over on engine switch (rules / rendering in `model_accounts.enginecarry`): when a claude session's `--resume` is dropped to start a new agy session,
   an excerpt of that claude session is prepended to the prompt fed to agy; when falling back to the real claude while the session to resume is an agy session (immediate fallback / `route` decided it cannot be resumed,
   env `agyleg.CARRY_FROM_ENV`), an excerpt of that agy session + the prompt go via stdin to a new claude session. Cannot carry → old behavior.
Do not lose the caller's work: if any step of this shim blows up, fall back to the real claude.
"""
from __future__ import annotations

import json
import os
import signal
import subprocess
import sys
import threading
import time
from typing import Callable, Dict, List, Optional

from model_accounts import agyauto, agyleg as L


def _err(s: str) -> None:
    try:
        sys.stderr.write(s + "\n")
        sys.stderr.flush()
    except Exception:  # noqa: BLE001
        pass


# ───────────────────────── agy output → claude shape (pure functions) ─────────────────────────
def claude_result(r: dict, *, session_id: str, model: str, agy_model: str, ok: bool, failure_kind: str,
                  texts: List[str], conv: str) -> dict:
    """agy `result` object → the claude `--output-format json` result object (cost is always 0: free quota)."""
    r = r if isinstance(r, dict) else {}
    u = r.get("usage") if isinstance(r.get("usage"), dict) else {}
    text = str(r.get("response") or "".join(texts) or "")
    err = str(r.get("error") or "")
    dur = int(float(r.get("duration_seconds") or 0) * 1000)
    inp, outp, cache = int(u.get("input_tokens") or 0), int(u.get("output_tokens") or 0), int(u.get("cache_read_tokens") or 0)
    d = {"type": "result", "subtype": "success" if ok else "error_during_execution", "is_error": not ok,
         "duration_ms": dur, "duration_api_ms": dur, "num_turns": int(r.get("num_turns") or 0),
         "result": text.rstrip() if ok else ("agy: " + (err or text.rstrip() or failure_kind or "error")),
         "session_id": session_id, "total_cost_usd": 0.0,
         "usage": {"input_tokens": inp, "output_tokens": outp, "cache_read_input_tokens": cache,
                   "cache_creation_input_tokens": 0},
         "modelUsage": {model: {"inputTokens": inp, "outputTokens": outp, "cacheReadInputTokens": cache,
                                "cacheCreationInputTokens": 0, "costUSD": 0.0}} if model else {},
         "engine": "agy", "agy": {"conversation_id": conv, "model": agy_model, "failure_kind": failure_kind}}
    if "structured_output" in r:
        d["structured_output"] = r["structured_output"]
    if not ok:
        d["errors"] = [err] if err else []
    return d


class ClaudeStream:
    """Consumes agy stream-json events line by line and emits the claude shape in the caller's format (`write` is injected for tests)."""

    def __init__(self, fmt: str, *, session_key: str, model: str, write: Callable[[str], None]):
        self.fmt = fmt
        self.session_key = session_key
        self.model = model
        self.write = write
        self.conv = ""
        self.init: Dict = {}
        self.result: Optional[dict] = None
        self.texts: List[str] = []
        self._buf: Dict[int, str] = {}
        self.content = False          # agy has started working (emitted an answer / called a tool) = silent fallback no longer allowed
        self._init_sent = False

    @property
    def session_id(self) -> str:
        return self.session_key or self.conv

    def _emit(self, obj: dict) -> None:
        if self.fmt == "stream-json":
            self.write(json.dumps(obj, ensure_ascii=False) + "\n")

    def _send_init(self) -> None:
        if not self._init_sent:
            self._init_sent = True
            self._emit({"type": "system", "subtype": "init", "session_id": self.session_id, "model": self.model,
                        "cwd": self.init.get("cwd") or os.getcwd(), "tools": [], "engine": "agy"})

    def feed(self, line: str) -> None:
        s = (line or "").strip()
        if not s.startswith("{"):
            return
        try:
            obj = json.loads(s)
        except ValueError:
            return
        if not isinstance(obj, dict):
            return
        ev = obj.get("event")
        if ev == "init":
            self.conv = str(obj.get("conversation_id") or self.conv)
            self.init = obj.get("init") if isinstance(obj.get("init"), dict) else {}
        elif ev == "step_update":
            su = obj.get("step_update") if isinstance(obj.get("step_update"), dict) else {}
            self.conv = str(su.get("conversation_id") or self.conv)
            kind = str(su.get("step_type") or "")
            if kind in ("user_input", "system_message", ""):
                return
            self.content = True
            self._send_init()
            if kind == "agent_response":
                idx = int(su.get("step_index") or 0)
                self._buf[idx] = self._buf.get(idx, "") + str(su.get("text_delta") or "")
                if str(su.get("state") or "").upper() == "DONE":
                    t = self._buf.pop(idx, "")
                    if t.strip():
                        self.texts.append(t)
                        self._emit({"type": "assistant", "session_id": self.session_id,
                                    "message": {"type": "message", "role": "assistant", "model": self.model,
                                                "content": [{"type": "text", "text": t}]}})
        elif ev == "result":
            r = obj.get("result")
            if isinstance(r, dict):
                self.result = r
                self.conv = str(r.get("conversation_id") or self.conv)

    def finish(self, res: "agyauto.AgyResult", agy_model: str) -> dict:
        d = claude_result(self.result or {}, session_id=self.session_id, model=self.model, agy_model=agy_model,
                          ok=res.ok, failure_kind=res.failure_kind, texts=self.texts, conv=self.conv)
        if self.fmt == "stream-json":
            self._send_init()
            self._emit(d)
        elif self.fmt == "json":
            self.write(json.dumps(d, ensure_ascii=False) + "\n")
        elif res.ok:
            self.write(d["result"] + "\n")
        else:
            _err(d["result"])
        return d


def stdin_message(prompt: str) -> str:
    """The line fed to `agy --input-format stream-json` (shape verified 2026-11-30; a string `message` is rejected)."""
    return json.dumps({"event": "user", "message": {"content": prompt}}, ensure_ascii=False) + "\n"


def agy_argv(agy_bin: str, model: str, plan: dict) -> List[str]:
    cmd = [agy_bin, "--model", model, "--output-format", "stream-json", "--input-format", "stream-json"]
    cmd += list(plan.get("agy_flags") or [])
    if plan.get("conv"):
        cmd += ["--conversation", plan["conv"]]
    return cmd + ["-p", ""]


# ───────────────────────── IO ─────────────────────────
_CHILD: List[subprocess.Popen] = []


def _on_term(signum, _frame):
    for p in list(_CHILD):
        try:
            p.terminate()
        except Exception:  # noqa: BLE001
            pass
    sys.exit(128 + signum)


def _claude_prefix(plan: dict, env: Dict[str, str], note: str) -> str:
    """claude → agy: context of the claude session dropped by `fresh_ok` (`enginecarry.claude_carry`; cwd = the cwd the caller started this shim in,
    i.e. that session's cwd). Cannot carry → `note` (old behavior: the "where to re-read context" line)."""
    key = str(plan.get("dropped_key") or "")
    if not key:
        return note
    from model_accounts import enginecarry as EC  # noqa: PLC0415
    r = EC.claude_carry(key, cwd=os.getcwd(), env=env)
    if r["text"]:
        _err("[claude-agy] %s" % r["why"])
        return r["text"]
    _err("[claude-agy] context of claude session %s not carried over (%s)%s" % (key, r["why"], "; adding only the 'where to re-read context' line" if note else ""))
    return note


def _fallback(claude_argv: List[str], stdin_text: Optional[str], env: Dict[str, str], where: str, why: str, *,
              plan: Optional[dict] = None, env_ready: bool = False, kind: str = "unavailable") -> int:
    """Not using agy this time → real claude, same command, env recomputed for the next tier (API leg / subscription unchanged; `env_ready` = already computed by `route`, only strip markers).

    Resuming an agy session (`plan["conv"]`; `claude_argv` is `claude_fresh` with that `--resume` dropped) → the new claude session **carries that
    agy session's context** (`enginecarry.agy_carry`): argv becomes `claude_bare`, "context + prompt" go via stdin. Cannot carry → if
    `FRESH_NOTE_ENV` is set, add the "where to re-read context" line; otherwise unchanged (old behavior)."""
    if str(env.get(L.NO_FALLBACK_ENV) or "") == "1":
        # agy picked by the pool: never silently switch to the real claude / API key (the pool decides the next account in the caller's order); fail as-is, stating the kind
        msg = "%s %s: %s" % (L.NO_FALLBACK_TAG, kind, why)
        _err(msg)
        try:
            sys.stdout.write(msg + "\n")
            sys.stdout.flush()
        except Exception:  # noqa: BLE001
            pass
        return 1
    env2 = L.strip_marks(env) if env_ready else L.api_fallback_env(env, where=where)
    leg = "API key" if L._on_api(env2) else "subscription unchanged"
    argv, body = list(claude_argv), stdin_text
    conv = str((plan or {}).get("conv") or "")
    if conv:
        from model_accounts import enginecarry as EC  # noqa: PLC0415
        prompt = plan["prompt"] if plan.get("prompt") is not None else (stdin_text or "")
        r = EC.agy_carry(conv, env=env, current_prompt=prompt)
        pre = r["text"]
        if pre:
            _err("[claude-agy] %s" % r["why"])
        else:
            pre = env.get(L.FRESH_NOTE_ENV) or ""
            _err("[claude-agy] context of agy session %s not carried over (%s)%s" % (conv, r["why"], "; adding only the 'where to re-read context' line" if pre else ""))
        if pre:
            argv, body = list(plan.get("claude_bare") or claude_argv), EC.compose(pre, prompt)
    _err("[claude-agy] not using agy this time (%s) → running claude on the next tier (%s)" % (why, leg))
    p = subprocess.Popen(argv, env=env2, stdin=subprocess.PIPE if body is not None else None)
    _CHILD.append(p)
    if body is not None:
        try:
            p.stdin.write(body.encode("utf-8"))
            p.stdin.close()
        except BrokenPipeError:
            pass
    return p.wait()


def _record(out: "ClaudeStream", where: str, path: str) -> None:
    try:
        L.record_conv(out.session_id, out.conv, where=where, path=path)
    except Exception as e:  # noqa: BLE001
        _err("[claude-agy] session registration failed (%s: %s) — next --resume will not recognize this agy session" % (type(e).__name__, e))


def main(argv: Optional[List[str]] = None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    env = dict(os.environ)
    real = env.get(L.REAL_CLAUDE_ENV) or "claude"
    where = env.get(L.SITE_ENV) or "?"
    claude_argv = [real] + args
    for sig in (signal.SIGTERM, signal.SIGINT, signal.SIGHUP):
        try:
            signal.signal(sig, _on_term)
        except (ValueError, OSError):
            pass
    stdin_text: Optional[str] = None
    carry_from = env.get(L.CARRY_FROM_ENV) or ""
    try:
        path = L.state_path(env)
        plan = L.translate(claude_argv, conv_of=lambda k: L.conv_lookup(k, path=path) or carry_from,
                           has_agent=L.plugin_has_agent, fresh_ok=bool(env.get(L.FRESH_NOTE_ENV)))
        if plan.get("prompt") is None and not sys.stdin.isatty():
            stdin_text = sys.stdin.read()
        fresh_argv = plan.get("claude_fresh") or claude_argv
        if carry_from:
            # `route` already decided the agy session cannot be resumed and computed env for the next tier → skip agy: new real-claude session + carried context
            return _fallback(fresh_argv, stdin_text, env, where, "agy session %s cannot be resumed" % carry_from, plan=plan,
                             env_ready=True)
        if not plan["ok"]:
            return _fallback(claude_argv, stdin_text, env, where, plan["why"])
        claude_model = L.claude_model_of(plan["model_spec"])
        u = L.usable(env=env, path=path, group=L.quota_group(claude_model))   # only check "exhausted" for this model's group
        model = L.agy_model(claude_model, plan["effort"], u["models"]) if u["ok"] else ""
        if not model:
            return _fallback(fresh_argv, stdin_text, env, where, "agy leg unavailable (%s)" % (u["why"] or "model not in catalog"),
                             plan=plan)
        prompt = plan["prompt"] if plan["prompt"] is not None else (stdin_text or "")
        if plan.get("dropped_resume"):
            # claude → agy: carry the dropped claude session's context; only if that fails fall back to the "where to re-read context" line
            prompt = _claude_prefix(plan, env, env.get(L.FRESH_NOTE_ENV) or "") + prompt
        cmd = agy_argv(u["bin"], model, plan)
        run_env = L.strip_marks(env)
        run_env["HARNESS_ENGINE"] = "agy"
        run_env["HARNESS_AGY_HEADLESS"] = "1"
    except Exception as e:  # noqa: BLE001
        return _fallback(claude_argv, stdin_text, env, where, "shim could not decide (%s: %s)" % (type(e).__name__, e),
                         env_ready=bool(carry_from))

    out = ClaudeStream(plan["fmt"], session_key=plan.get("session_key") or "", model=claude_model,
                       write=lambda s: (sys.stdout.write(s), sys.stdout.flush()))
    t0 = time.time()
    p = subprocess.Popen(cmd, env=run_env, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                         text=True, encoding="utf-8", errors="replace")
    _CHILD.append(p)
    err_chunks: List[str] = []
    th = threading.Thread(target=lambda: err_chunks.append(p.stderr.read() or ""), daemon=True)
    th.start()
    try:
        p.stdin.write(stdin_message(prompt))
        p.stdin.close()
    except BrokenPipeError:
        pass
    lines: List[str] = []
    recorded = ""
    for line in p.stdout:
        lines.append(line)
        out.feed(line)
        if out.conv and out.conv != recorded:
            # Register as soon as agy reports a session id (do not wait for completion): agy has no turn cap, so this round is bounded only by the caller's wall clock —
            # if that kills the process group, the end of the run is never reached, yet the caller's next `--resume` of its id must continue this agy session.
            recorded = out.conv
            _record(out, where, path)
    rc = p.wait()
    th.join(timeout=5)
    stderr = "".join(err_chunks)
    res = agyauto.classify_result(rc, "".join(lines), stderr)
    if not res.ok and res.failure_kind in (agyauto.FAIL_QUOTA, agyauto.FAIL_AUTH):
        why = "; ".join(res.errors)[-300:] or stderr.strip()[-300:] or res.failure_kind
        try:
            if res.failure_kind == agyauto.FAIL_QUOTA:
                # Record per group: Gemini hitting the limit must not block agy-hosted Opus (independent quotas); unknown group = whole leg
                L.mark_exhausted(why, env=env, path=path, group=L.quota_group(model))
            else:
                L.mark_not_logged_in(why, env=env, path=path)
        except Exception as e:  # noqa: BLE001
            _err("[claude-agy] state not recorded (%s: %s)" % (type(e).__name__, e))
        if not out.content:
            return _fallback(fresh_argv, stdin_text, env, where, "agy %s:%s" % (res.failure_kind, why[:160]), plan=plan,
                             kind="quota" if res.failure_kind == agyauto.FAIL_QUOTA else "auth")
    if out.conv and out.conv != recorded:
        _record(out, where, path)
    out.finish(res, model)
    _err("[claude-agy] %s ran on agy %s (%.0fs, session %s)" % (where, model, time.time() - t0, out.conv or "?"))
    return 0 if res.ok else (rc or 1)


if __name__ == "__main__":
    sys.exit(main())
