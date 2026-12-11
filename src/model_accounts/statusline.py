# -*- coding: utf-8 -*-
"""model_accounts.statusline -- quota fallback push from the Claude Code statusline (C4), identifying the account by token; plus an installer into each machine's settings.json.

Spec: `docs/design/quota.md` §8 (dev-harness design `docs/design/model-accounts.md` §13.8; decision U-d, 2026-11-30: "move it into the pool, install on all four machines (including friday),
identify accounts by token fingerprint"). Ported from Gideon `services/ai_usage_exporter/claude_statusline.py` / `install_statusline.py` (read-only look at rusty @ b885c300):
the reading (`clean_limits`), wrapping the original statusline command (`run_inner`, temp files instead of pipes) and its own line (`own_line`) are copied as-is; **what changed**:
- **Identification**: if the session env has `CLAUDE_CODE_OAUTH_TOKEN` -> match the token fingerprint against this machine's setup-tokens (what is actually spent is that token's quota);
  only otherwise is the login email in `.claude.json` used (against `identity.EXPECTED`). `ANTHROPIC_API_KEY` in env = a session on a paid key, not subscription quota -> not reported.
  The login identity and the setup-token identity of the same config directory can be two different accounts (dev-harness `account-failover.md` §3.6), so the token wins; never identify by directory name.
  Unrecognized -> this one is not reported (the reason is noted in local state); never guess.
- **Destination**: no POST to the Gideon exporter; it writes to the pool ledger instead (local outbox, source `C4`); each machine's flush job sends it to the NAS.
- **Throttling** (`due`): record only when the numbers change (reset times compared to the minute) or more than `KEEPALIVE_S` since the last record -- the statusline calls this on every render, so it must not append every time.

No exception may ever break the statusline display (the outermost layer of `main` catches everything; a recording failure only leaves a note in local state). Stdlib only, must run on 3.9.
"""
from __future__ import annotations

import copy
import hashlib
import json
import math
import os
import shlex
import subprocess
import sys
import tempfile
import time
from datetime import datetime
from typing import Callable, Dict, List, Mapping, Optional, Tuple

#: Recording throttle: even if the numbers do not change, add at most one record per this many seconds (so "N minutes ago" in HA is true).
KEEPALIVE_S = 300
INNER_TIMEOUT_S = 8.0
#: Max seconds to wait for the throttle-state lock before recording (on the statusline render path; must not stall).
LOCK_TIMEOUT_S = 1.0
MAX_OUTPUT = 16384
WINDOWS = {"five_hour": "5h", "seven_day": "7d"}
#: Plausible upper bound for resets_at (year 3000): non-finite / out-of-range values are treated as absent (copied from Gideon's `finite_epoch`).
EPOCH_MAX = 32503680000.0
#: Recognizes a statusLine command we installed (the installer uses it for idempotence / uninstall).
MARK = "quota statusline"
#: File name of Gideon's push script (only removed at install time with `--unwrap-gideon`, keeping the original command it wraps).
GIDEON_PUSHER = "claude_statusline.py"
BACKUP_TAG = "bak-model-accounts"
STATE_PREFIX = "statusline-"


# ───────────────────────── readings (pure functions) ─────────────────────────
def _finite(v) -> Optional[float]:
    if isinstance(v, bool) or not isinstance(v, (int, float)):
        return None
    try:
        f = float(v)
    except (OverflowError, ValueError):
        return None
    return f if math.isfinite(f) else None


def _epoch(v) -> Optional[float]:
    if isinstance(v, str):
        try:
            v = datetime.fromisoformat(v.replace("Z", "+00:00")).timestamp()
        except (ValueError, OverflowError, OSError):
            return None
    f = _finite(v)
    return f if f is not None and 0 < f < EPOCH_MAX else None


def clean_limits(raw) -> Dict[str, dict]:
    """`rate_limits` from stdin -> `{five_hour|seven_day: {used_percentage, resets_at}}`; only finite numbers in 0-1000 are accepted."""
    out: Dict[str, dict] = {}
    if not isinstance(raw, Mapping):
        return out
    for key in WINDOWS:
        item = raw.get(key)
        if not isinstance(item, Mapping):
            continue
        used = _finite(item.get("used_percentage"))
        if used is None or not 0 <= used <= 1000:
            continue
        out[key] = {"used_percentage": used, "resets_at": _epoch(item.get("resets_at"))}
    return out


def own_line(data: Mapping) -> str:
    model = data.get("model")
    name = (model.get("display_name") if isinstance(model, Mapping) else None) or "Claude"
    limits = clean_limits(data.get("rate_limits"))
    parts = ["%s %.0f%%" % (WINDOWS[k], limits[k]["used_percentage"]) for k in WINDOWS if k in limits]
    return "[%s]" % name + ((" " + " | ".join(parts)) if parts else "")


def signature(account: str, limits: Mapping[str, Mapping]) -> str:
    """Only changed numbers count as a new record; reset times are compared to the minute (small jitter in the same window is not a change)."""
    parts = [account]
    for k in WINDOWS:
        it = limits.get(k) or {}
        ra = it.get("resets_at")
        parts.append("%s:%s:%s" % (k, it.get("used_percentage"), int(ra // 60) if ra else ""))
    return "|".join(parts)


def due(sig: str, state: Mapping, now: float) -> bool:
    return sig != state.get("sig") or now - float(state.get("at") or 0) >= KEEPALIVE_S


# ───────────────────────── identification ─────────────────────────
def identify(env: Mapping[str, str], *, token_accounts: Mapping[str, str],
             login_email: Callable[[], str]) -> Tuple[str, str, str]:
    """Whose quota this session spends -> `(account name, how identity was proven, reason if unrecognized)`; unrecognized -> empty name.
    `token_accounts` = fingerprint of each local account's setup-token -> account name (`token.fingerprint`); `login_email` = reads the `.claude.json` login email (called only when needed)."""
    from model_accounts import identity as _I  # noqa: PLC0415
    from model_accounts import token as _T  # noqa: PLC0415
    tok = str(env.get("CLAUDE_CODE_OAUTH_TOKEN") or "")
    if tok:
        fp = _T.fingerprint(tok)
        name = token_accounts.get(fp, "")
        return (name, "token:" + fp[:8], "") if name else ("", "", "the session's setup-token (fingerprint %s…) belongs to no account on this machine" % fp[:8])
    if env.get("ANTHROPIC_API_KEY") or env.get("ANTHROPIC_AUTH_TOKEN"):
        return "", "", "the session uses an API key (paid tier), not subscription quota"
    email = str(login_email() or "").strip().lower()
    if not email:
        return "", "", "the session has no token and no login email could be read from the config directory"
    hits = sorted(acct for (tool, acct), want in _I.EXPECTED.items() if tool == "claude" and want.lower() == email)
    if len(hits) != 1:
        return "", "", "login email %s matches no registered Claude account (or more than one)" % email
    return hits[0], "login:" + email, ""


def _config_dir(env: Mapping[str, str]) -> str:
    raw = env.get("CLAUDE_CONFIG_DIR")
    return os.path.expanduser(raw) if raw else os.path.join(os.path.expanduser("~"), ".claude")


def login_email_of(env: Mapping[str, str]) -> str:
    """Login email of the config directory (`oauthAccount.emailAddress` in `.claude.json`; without CLAUDE_CONFIG_DIR, looks at `~/.claude.json` and
    `~/.claude/.claude.json`; if the two disagree = unreadable)."""
    if env.get("CLAUDE_CONFIG_DIR"):
        paths = [os.path.join(_config_dir(env), ".claude.json")]
    else:
        home = os.path.expanduser("~")
        paths = [os.path.join(home, ".claude.json"), os.path.join(home, ".claude", ".claude.json")]
    found = set()
    for p in paths:
        try:
            with open(p, encoding="utf-8") as fh:
                acct = json.load(fh).get("oauthAccount")
        except (OSError, ValueError, AttributeError):
            continue
        if isinstance(acct, Mapping) and acct.get("emailAddress"):
            found.add(str(acct["emailAddress"]).strip().lower())
    return found.pop() if len(found) == 1 else ""


def token_accounts() -> Dict[str, str]:
    """Fingerprint of each local Claude account's setup-token -> account name (order `balance.env_order`; accounts whose token cannot be read are left out)."""
    from model_accounts import balance as _B  # noqa: PLC0415
    from model_accounts import token as _T  # noqa: PLC0415
    out = {}
    for acct in _B.env_order():
        tok = _B.read_token(acct)
        if tok:
            out[_T.fingerprint(tok)] = acct
    return out


# ───────────────────────── the original statusline command ─────────────────────────
def run_inner(inner: str, raw: str, *, timeout: float = INNER_TIMEOUT_S) -> Optional[str]:
    """Pass the same stdin verbatim to the original statusline command and show its output. stdin / stdout go through temp files and only wait for the command itself to exit (no pipes waiting for EOF:
    dev-harness's usage-wrapper.sh puts telemetry in a background subshell that inherits stdout, so reading through a pipe would wait for it to finish -- learned in Gideon)."""
    try:
        with tempfile.TemporaryFile() as fin, tempfile.TemporaryFile() as fout:
            fin.write(raw.encode("utf-8", "replace"))
            fin.seek(0)
            proc = subprocess.Popen(["/bin/sh", "-c", inner], stdin=fin, stdout=fout, stderr=subprocess.DEVNULL,
                                    close_fds=True)
            try:
                code = proc.wait(timeout=timeout)
            except subprocess.TimeoutExpired:
                proc.kill()
                try:
                    proc.wait(timeout=1)
                except subprocess.TimeoutExpired:
                    pass
                code = None
            fout.seek(0)
            out = fout.read(MAX_OUTPUT).decode("utf-8", "replace")
    except (OSError, subprocess.SubprocessError):
        return None
    if code != 0 and not out:
        return None
    return out


# ───────────────────────── recording ─────────────────────────
def records(account: str, limits: Mapping[str, Mapping], *, now: float, proof: str) -> List[dict]:
    from model_accounts import ledger as _L  # noqa: PLC0415
    return [_L.quota_rec(_L.claude_id(account), window=WINDOWS[k], source="C4", at=now, caller="statusline",
                         used_pct=float(it["used_percentage"]), resets_at=it.get("resets_at"), identity=proof,
                         raw={"used_percentage": it["used_percentage"]})
            for k, it in sorted(limits.items())]


def _state_file(env: Mapping[str, str]) -> str:
    """Throttle state: one per (config directory x session token) -- sessions with different tokens in the same directory spend different accounts' quota, so they must not share "what was last recorded"."""
    from model_accounts import ledger as _L  # noqa: PLC0415
    tok = str(env.get("CLAUDE_CODE_OAUTH_TOKEN") or "")
    seed = os.path.realpath(_config_dir(env)) + "|" + (hashlib.sha256(tok.encode("utf-8")).hexdigest()[:8] if tok else "")
    key = hashlib.sha1(seed.encode("utf-8")).hexdigest()[:12]
    return os.path.join(_L.outbox_dir(), STATE_PREFIX + key + ".json")


def ship(data: Mapping, env: Mapping[str, str], *, now: float,
         ident: Optional[Callable[[], Tuple[str, str, str]]] = None) -> str:
    """Whether this render should record -> what was done (`no_rate_limits` / `not_due` / `unidentified` / `recorded` / `record_failed`)."""
    from model_accounts import ledger as _L  # noqa: PLC0415
    from model_accounts._internal import atomicio  # noqa: PLC0415
    limits = clean_limits(data.get("rate_limits"))
    if not limits:
        return "no_rate_limits"
    from model_accounts._internal import flockwait  # noqa: PLC0415
    path = _state_file(env)
    os.makedirs(os.path.dirname(path), mode=0o700, exist_ok=True)
    with open(path + ".lock", "a+", encoding="utf-8") as lk:  # atomicio: ok (flock anchor, not read as data)
        try:
            flockwait.acquire(lk.fileno(), timeout=LOCK_TIMEOUT_S, lock_path=path + ".lock")
        except Exception:  # noqa: BLE001 -- lock not acquired: this render does not record (the next one will; never stall the statusline)
            return "lock_busy"
        try:
            with open(path, encoding="utf-8") as fh:
                st = json.load(fh)
        except (OSError, ValueError):
            st = {}
        st = st if isinstance(st, dict) else {}
        if float(st.get("at") or 0) > now:
            return "not_due"                       # an older render that got the lock late must not overwrite the newer one
        quick = signature(str(st.get("account") or ""), limits)
        if st.get("account") and not due(quick, st, now):
            return "not_due"
        name, proof, why = (ident or (lambda: identify(env, token_accounts=token_accounts(),
                                                       login_email=lambda: login_email_of(env))))()
        if not name:
            atomicio.write_json_atomic(path, dict(st, why=why, why_at=now), mode=0o600)
            return "unidentified"
        sig = signature(name, limits)
        if not due(sig, st if st.get("account") == name else {}, now):
            return "not_due"
        n = _L.record(records(name, limits, now=now, proof=proof))
        atomicio.write_json_atomic(path, {"account": name, "sig": sig, "at": now, "why": "" if n else "not recorded into the local queue"},
                                   mode=0o600)
        return "recorded" if n else "record_failed"


def main(argv: Optional[List[str]] = None, *, stdin=None, stdout=None, env: Optional[Mapping[str, str]] = None,
         clock: Callable[[], float] = time.time) -> int:
    """`model-accounts quota statusline [--inner '<original command>']`: read stdin once -> display (the original command's output or our own line) -> record if due. Always rc 0."""
    stdin = stdin or sys.stdin
    stdout = stdout or sys.stdout
    env = os.environ if env is None else env
    argv = list(argv or [])
    inner = ""
    if "--inner" in argv:
        i = argv.index("--inner")
        inner = argv[i + 1] if i + 1 < len(argv) else ""
    raw = ""
    try:
        raw = stdin.read(MAX_OUTPUT * 4)
        data = json.loads(raw) if raw.strip() else {}
        data = data if isinstance(data, dict) else {}
    except Exception:  # noqa: BLE001
        data = {}
    try:
        shown = run_inner(inner, raw) if inner else None
        stdout.write(shown if shown is not None else own_line(data) + "\n")
        stdout.flush()
    except Exception:  # noqa: BLE001
        pass
    try:
        ship(data, env, now=clock())
    except Exception:  # noqa: BLE001 -- a recording failure must never break the statusline
        pass
    return 0


# ───────────────────────── installer (each machine's settings.json) ─────────────────────────
def split_existing(command: Optional[str], *, unwrap_gideon: bool = False) -> Tuple[bool, str, str]:
    """Existing statusLine command -> (installed by us?, the original command to wrap, reason if unsure). Pure function.
    Someone else's command is wrapped whole as the original command; for ours take its `--inner`; with `unwrap_gideon`, Gideon's push is removed, keeping only the original command it wraps."""
    if not command:
        return False, "", ""
    try:
        toks = shlex.split(command)
    except ValueError:
        return (MARK in command), "", "cannot parse the statusLine command, check it by hand"
    joined = " ".join(toks)
    if MARK in joined:
        if "--inner" in toks:
            i = toks.index("--inner")
            if i + 2 != len(toks):
                return True, "", "our command has something else after --inner, check it by hand"
            inner = toks[i + 1]
            if unwrap_gideon:           # we were installed first (wrapping Gideon's push); once Gideon reads from the pool, remove the Gideon layer
                _o, inner, problem = split_existing(inner, unwrap_gideon=True)
                return True, inner, problem
            return True, inner, ""
        return True, "", ""
    if unwrap_gideon and any(t.endswith(GIDEON_PUSHER) for t in toks):
        if "--inner" in toks:
            i = toks.index("--inner")
            return False, toks[i + 1] if i + 1 < len(toks) else "", ""
        return False, "", ""
    return False, command, ""


def plan_settings(settings: Mapping, command: str, *, uninstall: bool = False,
                  unwrap_gideon: bool = False) -> Tuple[Optional[dict], dict]:
    """-> (new settings or None = no change needed, explanation). Pure function. `command` = the command prefix that runs our statusline (supplied by the host)."""
    line = settings.get("statusLine")
    info = {"before": None, "after": None, "changed": False, "problem": ""}
    if line is not None and (not isinstance(line, Mapping) or line.get("type", "command") != "command"):
        info["problem"] = "statusLine is not of type command, check it by hand"
        return None, info
    cur = line.get("command") if isinstance(line, Mapping) and isinstance(line.get("command"), str) else None
    info["before"] = info["after"] = cur
    ours, inner, problem = split_existing(cur, unwrap_gideon=unwrap_gideon)
    if problem:
        info["problem"] = problem
        return None, info
    new = copy.deepcopy(dict(settings))
    if uninstall:
        if not ours:
            return None, info
        if inner:
            new["statusLine"] = dict(new["statusLine"], command=inner)
        else:
            new.pop("statusLine", None)
        info.update(after=inner or None, changed=True)
        return new, info
    want = command + ((" --inner " + shlex.quote(inner)) if inner else "")
    info["after"] = want
    if cur == want:
        return None, info
    sl = dict(new.get("statusLine") or {}) if isinstance(new.get("statusLine"), Mapping) else {}
    sl.update(type="command", command=want)
    new["statusLine"] = sl
    info["changed"] = True
    return new, info


def install(config_dir: str, command: str, *, uninstall: bool = False, unwrap_gideon: bool = False,
            dry_run: bool = False, now: Optional[float] = None) -> dict:
    """Change one config directory's `settings.json` (no such directory -> untouched). Backs up `settings.json.<BACKUP_TAG>-<timestamp>` before writing, replaces atomically, reads back to verify;
    re-running with the same arguments changes nothing (idempotent). -> `{config_dir, changed, before, after, backup, problem}`."""
    from model_accounts._internal import atomicio  # noqa: PLC0415
    now = time.time() if now is None else now
    cfg = os.path.expanduser(config_dir)
    out = {"config_dir": cfg, "changed": False, "before": None, "after": None, "backup": "", "problem": ""}
    if not os.path.isdir(cfg):
        out["problem"] = "no such config directory"
        return out
    path = os.path.join(cfg, "settings.json")
    try:
        with open(path, encoding="utf-8") as fh:
            original = fh.read()
        settings = json.loads(original) if original.strip() else {}
    except FileNotFoundError:
        original, settings = None, {}
    except (OSError, ValueError) as e:
        out["problem"] = "settings.json is unparseable (%s), check it by hand" % type(e).__name__
        return out
    if not isinstance(settings, dict):
        out["problem"] = "settings.json is not a JSON object, check it by hand"
        return out
    new, info = plan_settings(settings, command, uninstall=uninstall, unwrap_gideon=unwrap_gideon)
    out.update(before=info["before"], after=info["after"], problem=info["problem"])
    if new is None or dry_run:
        out["changed"] = bool(new is not None)
        return out
    if original is not None:
        stamp = time.strftime("%Y%m%d-%H%M%S", time.localtime(now))
        backup = "%s.%s-%s" % (path, BACKUP_TAG, stamp)
        atomicio.write_text_atomic(backup, original, mode=0o600)
        out["backup"] = backup
    atomicio.write_text_atomic(path, json.dumps(new, ensure_ascii=False, indent=2) + "\n", mode=0o600)
    with open(path, encoding="utf-8") as fh:
        back = json.load(fh)
    if back != new:
        out["problem"] = "read-back after writing does not match, see backup %s" % out["backup"]
        return out
    out["changed"] = True
    return out
