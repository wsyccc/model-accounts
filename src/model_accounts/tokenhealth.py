# -*- coding: utf-8 -*-
"""accounts.tokenhealth -- **daily health check** of setup-tokens (phase 1).

Spec: `docs/design/claude-auth-token.md` §5.

Send one very short message per token; four possible verdicts (`classify`, pure function; marker lists are **reused** from `accounts.ratelimit`, not duplicated):
  - `ok`          -- it replied (rc 0);
  - `quota`       -- hit the rate-limit banner (credential is fine, quota is just exhausted; heals itself when quota resets, **no DM**);
  - `auth_failed` -- credential invalid (`ratelimit.is_auth_failure`: Not logged in / 401 OAuth token invalid /
                     Failed to authenticate ...) -> **DM the owner**: which account + a pasteable regenerate command + which machine to run it on;
  - `unknown`     -- any other failure (timeout / claude cannot start / unrecognized output) -> also DM (iron rule 8: anything unrecognized speaks up).
Note: the check uses a **temporary empty config dir** + injects only the token: it tests the token itself and can never be "rescued" into a false ok by the machine's login credentials.
Model passed explicitly (iron rule 4): `ACCOUNT_PROBE_MODEL` -> default `accounts.balance.DEFAULT_PROBE_MODEL` (same tier as the failover probe).
"""
from __future__ import annotations

import os
import shutil
import subprocess
import tempfile
from typing import Callable, Dict, List, Optional

ST_OK = "ok"
ST_QUOTA = "quota"
ST_AUTH = "auth_failed"
ST_UNKNOWN = "unknown"
#: Verdicts that DM the owner (quota heals itself, not reported).
DM_STATES = (ST_AUTH, ST_UNKNOWN)
PROBE_PROMPT = "reply with exactly: ok"
DEFAULT_TIMEOUT = 90


def classify(output: str, rc: int) -> str:
    """Health-check output -> one of the four verdicts (pure function). Order: auth failure > rate limit > rc 0 > everything else."""
    from model_accounts import ratelimit as RL  # noqa: PLC0415
    text = output or ""
    if RL.is_auth_failure(text):
        return ST_AUTH
    if RL.is_rate_limited(text):
        return ST_QUOTA
    if rc == 0:
        return ST_OK
    return ST_UNKNOWN


def probe_env(token: str, config_dir: str, base: Optional[dict] = None) -> Dict[str, str]:
    """Health-check subprocess env (pure function): strip leaked claude vars (`model_accounts.childenv.should_strip`) + temp config dir + inject only this token
    + the unattended env set (`childenv.HEADLESS_EXPORT`)."""
    from model_accounts import childenv  # noqa: PLC0415 -- the single strip predicate (podspawn uses it too)
    src = dict(os.environ if base is None else base)
    env = {k: v for k, v in src.items() if not childenv.should_strip(k)}
    # strip all other credentials / endpoints: the check must test only this token (dev-review round 1 nit)
    for k in ("ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN", "ANTHROPIC_BASE_URL"):
        env.pop(k, None)
    env["CLAUDE_CONFIG_DIR"] = config_dir
    env["CLAUDE_CODE_OAUTH_TOKEN"] = token
    return childenv.headless_overlay(env)      # health check / upgrade probe are both unattended `claude -p`


def default_model(env: Optional[dict] = None) -> str:
    from model_accounts import balance as B  # noqa: PLC0415
    env = os.environ if env is None else env
    return (env.get("ACCOUNT_PROBE_MODEL") or "").strip() or B.DEFAULT_PROBE_MODEL


def probe_token(token: str, *, model: Optional[str] = None, timeout: int = DEFAULT_TIMEOUT,
                claude_bin: Optional[str] = None, run: Optional[Callable] = None) -> dict:
    """Actually send one message -> `{state, detail, rc}` (detail redacted, <=300 chars). `run` is injectable (tests)."""
    from model_accounts import tokenstore as S  # noqa: PLC0415
    run = run or subprocess.run
    claude = claude_bin or shutil.which("claude") or os.path.expanduser("~/.local/bin/claude")
    cfg = tempfile.mkdtemp(prefix="claude-token-check-")
    try:
        from model_accounts import host as _host  # noqa: PLC0415
        _tiers = _host.Lazy("tiertable")  # tier spec -> concrete model; tier logic lives in the host (slot tiertable)
        cmd = [claude, "-p", "--model", _tiers.resolve(_tiers.ENGINE_CLAUDE, model or default_model()), PROBE_PROMPT]
        try:
            r = run(cmd, capture_output=True, text=True, timeout=timeout, env=probe_env(token, cfg),
                    stdin=subprocess.DEVNULL)
            out, rc = (r.stdout or "") + (r.stderr or ""), r.returncode
        except subprocess.TimeoutExpired:
            out, rc = "health check timed out (%ss)" % timeout, 124
        except OSError as e:
            out, rc = "could not start claude: %s" % e, 127
    finally:
        shutil.rmtree(cfg, ignore_errors=True)
    state = classify(out, rc)
    return {"state": state, "rc": rc, "detail": S.scrub(out.strip()[-300:], [token])}


def dm_text(bad: List[dict], *, machine: str) -> str:
    """Accounts to DM about -> one message body (the first-line machine name is stamped by the outlet)."""
    try:
        from model_accounts import host as _host  # noqa: PLC0415 -- notifier injected by dev-harness (ownalert.run_line)
        _N = _host.get("notifier")

        def runl(cmd):
            return _N.run_line(cmd, on="mac")
    except Exception:  # noqa: BLE001
        def runl(cmd):
            return "`%s`" % cmd
    lines = ["🔑 claude setup-token daily health check (ran on %s): %d account(s) need attention." % (machine, len(bad))]
    for b in bad:
        what = "**credential invalid**" if b["state"] == ST_AUTH else "**check inconclusive** (unrecognized failure; treat as invalid and take a look first)"
        lines.append("- account **%s** (fingerprint %s): %s -- tail of the output: %s" % (b["account"], b.get("fingerprint") or "?",
                                                            what, (b.get("detail") or "")[-160:]))
        lines.append("  Regenerate (interactive, needs browser authorization; run on any machine that can open a browser, usually mac; written back to the NAS after minting, "
                     "every machine pulls it on its next tick):")
        lines.append("  " + runl("bin/account-token mint %s" % b["account"]))
    lines.append("Automation will **fail loudly** on these accounts until they are fixed (never falls back to login); accounts that merely ran out of quota are not listed (they heal themselves).")
    return "\n".join(lines)
