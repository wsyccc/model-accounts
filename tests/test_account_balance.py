"""Unit tests for lib/agentkit/balance.py — drift guard for most-headroom picking + fail-open + cache TTL.

Run (repo root): python -m pytest tests/test_account_balance.py -q  |  python tests/test_account_balance.py
"""
from __future__ import annotations

import os
import sys

_REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
_LIB = os.path.join(_REPO_ROOT, "src")
if _LIB not in sys.path:
    sys.path.insert(0, _LIB)

from model_accounts import balance  # noqa: E402
from model_accounts import reserve as _RV  # noqa: E402

import pytest  # noqa: E402


@pytest.fixture(autouse=True)
def _no_reserve_lines(monkeypatch):
    """These tests cover the balancer itself (account names claude / claude_all are just names): reserve-line registrations are removed; line behavior lives in `tests/test_reserve.py`."""
    monkeypatch.setattr(_RV, "RESERVES", {})


def _check(cond, msg):
    if not cond:
        raise AssertionError(msg)


# ── pure function headroom ──
def test_headroom():
    _check(balance.headroom(3, 13) == 87, "min(97,87)=87")            # week is tighter
    _check(balance.headroom(96, 10) == 4, "session tighter → 4")
    _check(balance.headroom(None, None) is None, "both axes missing → None")
    _check(balance.headroom(50, None) == 50, "single axis → 50")
    _check(balance.headroom(0, 0) == 100, "fresh account → 100")


# ── most-headroom selection ──
def _p(account, usable=True, s=None, w=None):
    return {"account": account, "usable": usable, "session_pct": s, "week_pct": w}


def test_pick_most_headroom_basic():
    # claude_all has 87 left, claude has 4 left → pick claude_all (most remaining)
    r = balance.pick_most_headroom([_p("claude_all", s=3, w=13), _p("claude", s=96, w=10)])
    _check(r["account"] == "claude_all" and r["headroom"] == 87, f"should pick claude_all: {r}")
    # reversed: claude has more left → accounts alternate (no primary-account preference)
    r = balance.pick_most_headroom([_p("claude_all", s=96, w=10), _p("claude", s=3, w=13)])
    _check(r["account"] == "claude" and r["headroom"] == 87, f"should switch to claude: {r}")


def test_pick_tie_keeps_order():
    r = balance.pick_most_headroom([_p("claude_all", s=10, w=10), _p("claude", s=10, w=10)])
    _check(r["account"] == "claude_all", f"ties go to the earlier input: {r}")


def test_pick_skips_rate_limited():
    # claude_all rate-limited (usable False, no % from the footer), claude healthy → pick claude
    r = balance.pick_most_headroom([_p("claude_all", usable=False), _p("claude", s=20, w=20)])
    _check(r["account"] == "claude" and r["headroom"] == 80, f"avoid the rate-limited account: {r}")


def test_pick_footer_no_headroom_prefers_parsed():
    # both usable but claude_all has no % (footer), claude has % → pick claude (has headroom)
    r = balance.pick_most_headroom([_p("claude_all", s=None, w=None), _p("claude", s=40, w=40)])
    _check(r["account"] == "claude", f"accounts with headroom first: {r}")


def test_pick_all_footer_fallback_first():
    r = balance.pick_most_headroom([_p("claude_all", s=None, w=None), _p("claude", s=None, w=None)])
    _check(r["account"] == "claude_all" and r["headroom"] is None, f"no % anywhere → first in order: {r}")


def test_pick_all_limited_fallback_most_headroom():
    # all suspected rate-limited: still fall back to the most remaining (no hard block)
    r = balance.pick_most_headroom([_p("claude_all", usable=False, s=90, w=90),
                                    _p("claude", usable=False, s=20, w=20)])
    _check(r["account"] == "claude" and r["headroom"] == 80, f"all rate-limited, fall back to the most: {r}")


# ── balance orchestration: single account / fail-open / probe_fn injection ──
def _tok(home, acct):
    d = os.path.join(home, "." + acct)
    os.makedirs(d, exist_ok=True)
    with open(os.path.join(d, ".oauth-token"), "w", encoding="utf-8") as f:
        f.write("fixture-token\n")


def test_balance_single_account(tmp_home=None):
    import tempfile
    home = tempfile.mkdtemp()
    _tok(home, "claude")                          # only claude has a setup-token
    os.makedirs(os.path.join(home, ".claude_all"))  # claude_all only has a dir (= login only)
    r = balance.balance(order=["claude_all", "claude"], home=home, use_cache=False)
    _check(r["account"] == "claude", f"only one account has a token, used directly (login-only accounts do not count): {r}")


def test_balance_no_account_fallback_first():
    import tempfile
    home = tempfile.mkdtemp()  # none logged in
    r = balance.balance(order=["claude_all", "claude"], home=home, use_cache=False)
    _check(r["account"] == "claude_all", f"no logged-in account → first in order: {r}")


def test_balance_injected_probe_picks_headroom():
    import tempfile
    home = tempfile.mkdtemp()
    _tok(home, "claude")
    _tok(home, "claude_all")
    fake = {"claude_all": _p("claude_all", s=3, w=13), "claude": _p("claude", s=96, w=10)}
    r = balance.balance(order=["claude_all", "claude"], home=home, use_cache=False,
                        probe_fn=lambda a: fake[a])
    _check(r["account"] == "claude_all" and r["headroom"] == 87, f"injected probe most-headroom: {r}")


# ── cache TTL ──
def test_cache_ttl():
    cache = {"claude": {"usage_out": "Current session: 5% used\nCurrent week (all models): 9% used\n", "ts": 1000.0}}
    # fresh (now-ts <= ttl) → hit
    hit = balance.cache_get(cache, "claude", ttl=90, now=1050.0)
    _check(hit is not None, "50s < 90s TTL should hit")
    # stale → miss
    _check(balance.cache_get(cache, "claude", ttl=90, now=1200.0) is None, "200s > 90s should be stale")
    # missing key → miss
    _check(balance.cache_get(cache, "claude_all", ttl=90, now=1000.0) is None, "missing key should miss")
    # missing usage_out → miss (not a valid cache entry)
    _check(balance.cache_get({"claude": {"ts": 1000.0}}, "claude", ttl=90, now=1000.0) is None, "no usage_out should miss")


def test_cache_roundtrip(tmp_path=None):
    import tempfile
    d = tempfile.mkdtemp()
    p = os.path.join(d, "account-usage.json")
    balance.save_cache(p, {"claude": {"usage_out": "x", "ts": 5.0}})
    c = balance.load_cache(p)
    _check(c["claude"]["usage_out"] == "x", f"cache roundtrip: {c}")
    _check(balance.load_cache(os.path.join(d, "nope.json")) == {}, "missing file → {}")


# ── The probe's **auth identity** (2026-08-12; this section guards against a "fix" that nearly caused an incident) ─────────────────
#
#   Measured (one host, same CLAUDE_CONFIG_DIR=~/.claude_all, same prompt):
#     A. with CLAUDE_CODE_OAUTH_TOKEN (= how the pod actually runs) → You've hit your session limit  ← still rate-limited
#     B. without the token                                          → OK                            ← usable
#   ⇒ `.oauth-token` and the config dir's login credentials are **two identities with two independent quota buckets**.
#   So "don't inject the token for a read-only probe" (to make `/usage` render the panel) = **probing an account the pod is not using**;
#   it would read someone else's 89% and confidently switch → the real run still uses the rate-limited token. **Worse than not knowing.**
PANEL_OUT = ("You are currently using your subscription to power your Claude Code usage\n\n"
             "Current session: 12% used · resets Aug 12 at 6pm\n"
             "Current week (all models): 57% used · resets Aug 15 at 6pm\n")


def _home_with_token(account="claude", token="sk-ant-oat01-FAKE"):
    import tempfile
    home = tempfile.mkdtemp()
    cfg = os.path.join(home, "." + account)
    os.makedirs(cfg, exist_ok=True)
    if token:
        with open(os.path.join(cfg, ".oauth-token"), "w", encoding="utf-8") as f:
            f.write(token + "\n")
    return home


def test_probe_env_matches_the_real_run_env():
    """★★★ Load-bearing (④, the most important one in this round): **the probe must use the same auth path as the real run**.

    The criterion is not "looks about the same" but verbatim equality: the two auth keys of `balance.probe_env(a)` ==
    the same two keys of `apply_env(base, switch_env(a))` from the real run. Both sides are sourced from `read_token`.
    ⛔ Mutation-tested: removing the token injection from `probe_env` (to make `/usage` render the panel) → this goes red.
       That is exactly the fix disproved on 2026-08-12: the probe would read **another identity's** quota."""
    from model_accounts import failover as F
    base = {"PATH": "/usr/bin", "CLAUDE_CODE_OAUTH_TOKEN": "sk-ant-oat01-OTHER",
            "CLAUDE_CONFIG_DIR": "/somewhere/else", "CLAUDECODE": "1"}
    from model_accounts import token as T
    home = _home_with_token("claude")                                            # has a token file
    pe = balance.probe_env("claude", base=base, home=home)
    real = F.apply_env(base, F.switch_env("claude", home=home))
    for k in ("CLAUDE_CONFIG_DIR", "CLAUDE_CODE_OAUTH_TOKEN"):
        _check(pe.get(k) == real.get(k),
               f"claude({home}) {k}: probe={pe.get(k)!r} real={real.get(k)!r} — identity mismatch = the probe is meaningless")
    _check("CLAUDECODE" not in pe, "inherited markers like CLAUDECODE must be stripped before spawning")
    # no token file: **both sides raise** (⛔ no longer jointly "drop the key = fall back to login")
    empty = _home_with_token("claude", token="")
    for fn in (lambda: balance.probe_env("claude", base=base, home=empty),
               lambda: F.switch_env("claude", home=empty)):
        try:
            fn()
            _check(False, "an account without a token must raise TokenMissing")
        except T.TokenMissing:
            pass


def test_probe_env_never_inherits_another_accounts_token():
    """★★ Load-bearing (the other half of the previous test): an inherited `CLAUDE_CODE_OAUTH_TOKEN` must be **stripped first**.

    pr-qa's `pick_claude_account.sh` exports this key. Not stripping it = probing this account with **another account's** credentials,
    and the result describes that other account — and this error **leaves no trace** (it looks exactly like a normal probe)."""
    base = {"CLAUDE_CODE_OAUTH_TOKEN": "sk-ant-oat01-OTHER"}
    # ① the account has its own token → it must use its own
    pe = balance.probe_env("claude", base=base, home=_home_with_token("claude"))
    _check(pe["CLAUDE_CODE_OAUTH_TOKEN"] == "sk-ant-oat01-FAKE", pe["CLAUDE_CODE_OAUTH_TOKEN"])
    # ② the account has no token file → raises TokenMissing; only with the fallback valve on does it take the old "drop the key" path —
    #    in **neither** case may the inherited token be reused (that would probe with someone else's identity)
    from model_accounts import token as T
    try:
        balance.probe_env("claude", base=base, home=_home_with_token("claude", token=""))
        _check(False, "missing token file must raise")
    except T.TokenMissing:
        pass
    orig = T.fallback_on
    T.fallback_on = lambda *a, **k: True
    try:
        pe2 = balance.probe_env("claude", base=base, home=_home_with_token("claude", token=""))
    finally:
        T.fallback_on = orig
    _check("CLAUDE_CODE_OAUTH_TOKEN" not in pe2, f"under the fallback valve with no token file the key must be dropped: {pe2}")


def test_run_claude_uses_probe_env():
    """★ Wiring: `_run_claude` really spawns with `probe_env` (locking only the pure function would miss "is it wired up")."""
    import subprocess as _sp
    home = _home_with_token("claude_all")
    seen = {}

    def _fake_run(cmd, **kw):
        seen.update(kw.get("env") or {})
        return _sp.CompletedProcess(cmd, 0, PANEL_OUT, "")

    orig_run, orig_env = _sp.run, os.environ.get("CLAUDE_CODE_OAUTH_TOKEN")
    _sp.run = _fake_run
    os.environ["CLAUDE_CODE_OAUTH_TOKEN"] = "sk-ant-oat01-OTHER"
    try:
        balance._run_claude("claude_all", ["/usage"], home=home, model="opus[1m]", timeout=5)
        _check(seen.get("CLAUDE_CODE_OAUTH_TOKEN") == "sk-ant-oat01-FAKE",
               f"the probe subprocess must carry **this account's own** token: {seen.get('CLAUDE_CODE_OAUTH_TOKEN')!r}")
        _check(seen.get("CLAUDE_CONFIG_DIR") == os.path.join(home, ".claude_all"), seen.get("CLAUDE_CONFIG_DIR"))
    finally:
        _sp.run = orig_run
        if orig_env is None:
            os.environ.pop("CLAUDE_CODE_OAUTH_TOKEN", None)
        else:
            os.environ["CLAUDE_CODE_OAUTH_TOKEN"] = orig_env


if __name__ == "__main__":
    fns = [v for k, v in sorted(globals().items()) if k.startswith("test_") and callable(v)]
    for fn in fns:
        fn()
        print(f"ok  {fn.__name__}")
    print(f"\nall {len(fns)} account-balance tests passed")
