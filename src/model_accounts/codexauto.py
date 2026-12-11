# -*- coding: utf-8 -*-
"""model_accounts.codexauto -- codex **account order, cooldown ledger, state dir, NAS credential check and failure
classification** (area `codex`, design doc `docs/design/codex.md` §3).

The name is historical (dev-harness's `codex_auto`: three-account relay + interactive terminal). Since v0.6.1 this
module keeps only the pool half:
- account order and account -> CODEX_HOME `parse_accounts`; usability `Account.logged_in`; a pass through the
  NAS-managed check before starting codex `ensure_store_auth`;
- the state dir `state_dir` (`~/.codex_auto`, borrowed by every other codex module) and the cooldown ledger
  `accounts.json` (`load_health` / `mark_limited`, shadow-written to the ledger in the same step);
- how a failed codex call is classified: `parse_codex_jsonl` -> `CodexResult` -> `failure_kind` (criteria in
  `codexquota`) / `is_rate_limited_failure`.
"Run codex once with a given account" (`run_codex` / `build_command` / sandbox profiles / model profiles) lives in
dev-harness `lib/codexrun.py`; picking / reporting live in `codexpool`.
The interactive relay, cross-account handoff prompts, sessions, the Node supervisor (`codexauto_supervisor.mjs`) and
the command-line entry point were removed in v0.6.1 (dev-harness's `bin/codex_auto` is now a thin shell over the
pool). Do not grow "start a codex process" code here again.
"""
from __future__ import annotations

import contextlib
import dataclasses
import fcntl
import json
import os
import re
import shlex
import sys
import time
from typing import Iterable

from model_accounts._internal import atomicio

#: Cooldown when quota is hit but the reset time is unreadable / credentials are broken (env
#: `CODEX_AUTO_COOLDOWN_SECONDS` overrides; used by `codexpool`).
DEFAULT_COOLDOWN_SECONDS = 6 * 60 * 60

#: The **single source of truth** for the Codex "account out of quota / rate limited" failure word list is
#: `src/model_accounts/codex_quota_markers.json`, with the criteria in `src/model_accounts/codexquota.py`
#: (consolidated in package 29: the copies reviewer / doctor / crossfamily each kept are gone). Only the old names
#: remain here for old callers.
#: Do not copy the word list here or at any call site again: on 2026-10-04 the Python copy lacked "out of credits"
#: (the Node supervisor's copy had it), so `Your workspace is out of credits.` was judged an ordinary failure -> the
#: three-account relay did not switch accounts and the dev-review cross-family leg fell back to the same family.
from model_accounts import codexquota as _quota  # noqa: E402

QUOTA_MARKERS_FILE = _quota.QUOTA_MARKERS_FILE
CODEX_QUOTA_MARKERS: tuple[str, ...] = _quota.QUOTA_MARKERS


def is_codex_quota_text(text: str | None) -> bool:
    """Is this **failed** output "this Codex account is out of quota / rate limited" -- delegates to `codexquota.is_quota_text` (single source of truth)."""
    return _quota.is_quota_text(text)


@dataclasses.dataclass(frozen=True)
class Account:
    name: str
    home: str

    @property
    def logged_in(self) -> bool:
        """Can this account start codex right now -- criterion `accounts.codexauth.check` (package 34): an expired
        NAS-managed copy (no refresh_token) does not count; a local login / another auth mode still counts. Do not
        regress to "does auth.json exist": the managed file is still there after it expires, and picking it = a
        guaranteed 401."""
        from model_accounts import codexauth  # noqa: PLC0415
        return codexauth.usable(self.home)


@dataclasses.dataclass
class CodexResult:
    returncode: int
    thread_id: str = ""
    messages: list[str] = dataclasses.field(default_factory=list)
    completed: bool = False
    failure_text: str = ""
    stdout: str = ""
    stderr: str = ""
    #: Text of the **failure events** only (`turn.failed` / `error` / failed items) -- auth rejection looks only at this
    #: (`failure_kind`). `failure_text` additionally includes the whole stderr (MCP server logs, tool output) and, on
    #: "non-zero exit with no failure events", the whole stdout (including agent prose).
    failure_events: str = ""
    #: Fingerprint of the local access_token when this codex run started (read by the spawner -- dev-harness
    #: `codexrun.run_codex` -- before starting the process; this is what gets reported on a runtime rejection. Do not
    #: re-read the disk afterwards -- the scheduled pull may have swapped in a good copy meanwhile, and reporting that
    #: = asking the refresher to force-refresh a good account).
    access_fp: str = ""

    @property
    def text(self) -> str:
        return "\n\n".join(x.strip() for x in self.messages if x.strip()).strip()

    @property
    def ok(self) -> bool:
        return self.returncode == 0 and self.completed


def _positive_int(name: str, default: int, *, allow_zero: bool = False) -> int:
    try:
        value = int((os.environ.get(name) or "").strip())
    except ValueError:
        return default
    if value < 0 or (value == 0 and not allow_zero):
        return default
    return value



def parse_accounts(raw: str | None = None, *, home: str | None = None) -> list[Account]:
    """Parse deterministic ``name=CODEX_HOME`` entries.

    Commas and shell whitespace are accepted as separators so paths can be
    quoted.  The default exactly matches the owner's three terminal aliases.
    """
    base_home = os.path.abspath(os.path.expanduser(home or os.path.expanduser("~")))
    if raw is None:
        raw = os.environ.get("CODEX_AUTO_ACCOUNTS")
    if not (raw or "").strip():
        return [
            Account("codex", os.path.join(base_home, ".codex")),
            Account("codex_a", os.path.join(base_home, ".codex_a")),
            Account("codex_b", os.path.join(base_home, ".codex_b")),
        ]
    out: list[Account] = []
    seen: set[str] = set()
    for token in shlex.split(raw.replace(",", " ")):
        if "=" not in token:
            raise ValueError(f"account entry is missing name=path: {token!r}")
        name, path = token.split("=", 1)
        name, path = name.strip(), path.strip()
        if not re.fullmatch(r"[A-Za-z0-9_.-]+", name):
            raise ValueError(f"invalid account name: {name!r}")
        if not path:
            raise ValueError(f"account {name} has an empty CODEX_HOME")
        if name in seen:
            raise ValueError(f"duplicate account name: {name}")
        seen.add(name)
        path = os.path.abspath(os.path.expandvars(os.path.expanduser(path)))
        out.append(Account(name, path))
    if not out:
        raise ValueError("CODEX_AUTO_ACCOUNTS has no usable accounts")
    return out


#: Error when no account is usable at all (package 34: the login entry point is `bin/account-token codex login`; one
#: login is written to the NAS and every machine pulls it automatically).
NO_ACCOUNT_ERROR = ("no usable Codex account (auth.json missing / broken / NAS-managed copy expired); "
                    "see `bin/account-token codex status` for why, log in with `bin/account-token codex login <account>`")


def ensure_store_auth(accounts: list[Account]) -> None:
    """NAS-managed check before starting codex (package 34): switch `HARNESS_CODEX_AUTH_STORE` off = no-op; on = pull
    missing / nearly expired accounts on demand, and accounts still unusable afterwards fail loudly (stderr +
    throttled DM). Never raises -- account selection still goes by `Account.logged_in`."""
    try:
        from model_accounts import codexcli  # noqa: PLC0415
        codexcli.ensure_local([(a.name, a.home) for a in accounts])
    except Exception as exc:  # noqa: BLE001
        print(f"[codex_auto] NAS credential check skipped ({type(exc).__name__}: {exc})", file=sys.stderr)



def state_dir() -> str:
    raw = os.environ.get("CODEX_AUTO_STATE_DIR", "~/.codex_auto")
    return os.path.abspath(os.path.expandvars(os.path.expanduser(raw)))


def _unicode_safe(text: str) -> str:
    r"""Combine escaped UTF-16 surrogate pairs and replace lone surrogates.

    Codex JSONL can legally spell non-BMP characters as ``\ud83e\uddf5``.  Python's
    JSON decoder preserves those as surrogate code points, which cannot be written
    by a strict UTF-8 encoder until they are normalized.
    """
    if not isinstance(text, str):
        return text
    try:
        text.encode("utf-8")
        return text
    except UnicodeEncodeError:
        return text.encode("utf-16", "surrogatepass").decode("utf-16", "replace")


def _json_safe(obj):
    if isinstance(obj, str):
        return _unicode_safe(obj)
    if isinstance(obj, list):
        return [_json_safe(x) for x in obj]
    if isinstance(obj, tuple):
        return [_json_safe(x) for x in obj]
    if isinstance(obj, dict):
        return {_unicode_safe(str(k)): _json_safe(v) for k, v in obj.items()}
    return obj


def _load_json(path: str) -> dict:
    try:
        with open(path, encoding="utf-8") as fh:
            obj = json.load(fh)
        return obj if isinstance(obj, dict) else {}
    except (OSError, ValueError):
        return {}


def _ensure_private_dir(path: str) -> None:
    os.makedirs(path, mode=0o700, exist_ok=True)
    os.chmod(path, 0o700)


def _save_private_json(path: str, obj: dict) -> None:
    _ensure_private_dir(os.path.dirname(path))
    atomicio.write_json_atomic(path, _json_safe(obj), ensure_ascii=False, indent=2,
                               trailing_newline=True, fsync=True, mode=0o600)



def _health_path(root: str | None = None) -> str:
    return os.path.join(root or state_dir(), "accounts.json")


@contextlib.contextmanager
def _health_lock(root: str | None = None):
    path = _health_path(root) + ".lock"
    _ensure_private_dir(os.path.dirname(path))
    fh = open(path, "a+", encoding="utf-8")  # atomicio: ok(advisory lock inode; never parsed)
    try:
        fcntl.flock(fh.fileno(), fcntl.LOCK_EX)
        yield
    finally:
        fcntl.flock(fh.fileno(), fcntl.LOCK_UN)
        fh.close()


def load_health(root: str | None = None) -> dict:
    with _health_lock(root):
        obj = _load_json(_health_path(root))
    accounts = obj.get("accounts")
    return {"version": 1, "accounts": accounts if isinstance(accounts, dict) else {}}


def _update_health(account: str, *, limited_until: float, reason: str = "",
                   root: str | None = None) -> None:
    with _health_lock(root):
        path = _health_path(root)
        obj = _load_json(path)
        accounts = obj.get("accounts") if isinstance(obj.get("accounts"), dict) else {}
        ts = time.time()
        accounts[account] = {
            "limited_until": float(limited_until),
            "last_reason": (reason or "")[-2000:],
            "updated_at": ts,
        }
        _save_private_json(path, {"version": 1, "accounts": accounts})
    _ledger_health(account, limited_until, reason, ts)


def _ledger_health(account: str, limited_until: float, reason: str, ts: float) -> None:
    """Shadow-write the same cooldown / clear into the NAS ledger (`ledgermirror.codex_health`). The observation time
    is the moment recorded under the lock (`ts`): taking the time again outside the lock could invert the order in
    the ledger vs. the local ledger when two processes change the same account one after the other (found in
    dev-review). Never raises (done outside the lock, so the cooldown ledger lock is not held longer)."""
    try:
        from model_accounts import ledger as _L  # noqa: PLC0415
        from model_accounts import ledgermirror as _M  # noqa: PLC0415
        _L.shadow(lambda: _M.codex_health(account, limited_until, reason or "", now=ts,
                                          caller="codexauto._update_health"))
    except Exception:  # noqa: BLE001
        pass


def mark_limited(account: str, *, until: float, reason: str = "", root: str | None = None) -> None:
    """Cool an account down until `until` (epoch seconds; 0 = clear). Used by `codexpool.report` on a quota hit /
    broken credentials (the dev-harness `modelcall` codex leg and the `bin/codex_auto` shell both go through it) --
    this is the only local cooldown ledger."""
    _update_health(account, limited_until=until, reason=reason, root=root)


def _is_limited(account: str, health: dict, now: float | None = None) -> bool:
    row = (health.get("accounts") or {}).get(account) or {}
    try:
        return float(row.get("limited_until") or 0) > (now if now is not None else time.time())
    except (TypeError, ValueError):
        return False


def _flatten_strings(obj) -> Iterable[str]:
    if isinstance(obj, str):
        yield _unicode_safe(obj)
    elif isinstance(obj, dict):
        for value in obj.values():
            yield from _flatten_strings(value)
    elif isinstance(obj, list):
        for value in obj:
            yield from _flatten_strings(value)


def parse_event_line(raw: str) -> dict | None:
    try:
        event = json.loads(raw)
    except ValueError:
        return None
    return _json_safe(event) if isinstance(event, dict) else None


def parse_codex_jsonl(stdout: str, stderr: str, returncode: int) -> CodexResult:
    stdout, stderr = _unicode_safe(stdout or ""), _unicode_safe(stderr or "")
    result = CodexResult(returncode=returncode, stdout=stdout, stderr=stderr)
    failures: list[str] = []
    events: list[str] = []          # failure events only (auth rejection looks only at these, see `CodexResult.failure_events`)
    for raw in (stdout or "").splitlines():
        event = parse_event_line(raw)
        if event is None:
            if raw.strip():
                failures.append(raw.strip())
            continue
        kind = str(event.get("type") or "")
        if kind == "thread.started":
            result.thread_id = str(event.get("thread_id") or "")
        elif kind == "turn.completed":
            result.completed = True
        elif kind in {"turn.failed", "error"}:
            events.extend(_flatten_strings(event))
            failures.extend(_flatten_strings(event))
        elif kind == "item.completed":
            item = event.get("item") or {}
            if isinstance(item, dict) and item.get("type") == "agent_message":
                text = item.get("text")
                if isinstance(text, str) and text.strip():
                    result.messages.append(text)
            elif isinstance(item, dict) and item.get("type") in {"error", "failure"}:
                events.extend(_flatten_strings(item))
                failures.extend(_flatten_strings(item))
    if stderr:
        failures.append(stderr)
    if returncode != 0 and not failures:
        failures.append(stdout)
    result.failure_text = "\n".join(x for x in failures if x)[-8000:]
    result.failure_events = "\n".join(x for x in events if x)[-8000:]
    return result


def failure_kind(result: CodexResult) -> str:
    """One **failed** codex call -> `codexquota.FAIL_*` (shared by the dev-harness `modelcall` codex leg and the codex
    upgrade probe; criteria in `codexquota.classify_failure`; `result` only needs the `CodexResult` fields). Quota /
    timeout / cancel look at the whole failure text; **auth rejection looks only at failure events**
    (`failure_events`, failed turns only) -- MCP logs, tool output and agent prose in the whole stderr / stdout would
    trip the broad word list and be judged rejected => a healthy account gets force-refreshed. Pure."""
    return _quota.classify_failure(result.failure_text or result.stderr or result.stdout,
                                   returncode=result.returncode, auth_text=result.failure_events)


def is_rate_limited_failure(result: CodexResult) -> bool:
    """Only inspect failed turns; successful prose mentioning rate limits is not a signal."""
    if result.ok:
        return False
    return is_codex_quota_text(result.failure_text or result.stderr or result.stdout)


#: Error for `python -m model_accounts.codexauto` (dev-harness's old forwarding layer `python -m codexauto` lands here
#: too): the command-line entry point was removed in v0.6.1.
REMOVED_CLI = ("[codexauto] the command-line entry point (three-account relay / interactive terminal) was removed in "
               "v0.6.1: manual use = the dev-harness `bin/codex_auto` thin shell; picking an account = "
               "`model-accounts codex pick`; running codex once = dev-harness `lib/codexrun.py`")


if __name__ == "__main__":
    sys.stderr.write(REMOVED_CLI + "\n")
    sys.exit(2)                 # no silent rc 0: old callers must learn this path is gone (rule 7)
