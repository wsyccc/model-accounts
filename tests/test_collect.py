# -*- coding: utf-8 -*-
"""One tick of the quota-reporting scheduled job (`src/model_accounts/collect.py`; spec `docs/design/quota.md` §3-5).

All IO is fake: the codex quota read, agy output, Claude probe, redemption and DMs are injected via `collect.Deps`; the DB is a subclass of `ledgerkit.RecordingCli`.
The agy output shape follows `agy -p /usage --output-format json` as measured on friday 2026-12-01 (numbers changed). Expected values written by hand.
Each case names "which production change turns it red" (Break: ...).
"""
from __future__ import annotations

import json
import os
import re
import sys

import pytest

_REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
for _p in (os.path.join(_REPO, "src"), os.path.join(_REPO, "tests")):
    if _p not in sys.path:
        sys.path.insert(0, _p)

import fakehost  # noqa: E402
import ledgerkit  # noqa: E402
from model_accounts import codexauto as A  # noqa: E402
from model_accounts import collect as CO  # noqa: E402
from model_accounts import ledger as L  # noqa: E402
from model_accounts import voucher as V  # noqa: E402

NOW = 1_900_000_000.0
H = 3600.0

AGY_USAGE = json.dumps({
    "conversation_id": "", "status": "SUCCESS", "num_turns": 0,
    "usage": {"input_tokens": 0, "output_tokens": 0, "total_tokens": 0},
    "command": {"name": "usage", "data": {"groups": [
        {"name": "Gemini Models", "buckets": [
            {"id": "gemini-weekly", "window": "weekly", "remaining_fraction": 1, "reset_time": "2030-03-24T00:00:00Z"},
            {"id": "gemini-5h", "window": "5h", "remaining_fraction": 0.25, "reset_time": "2030-03-17T20:00:00Z"}]},
        {"name": "Claude and GPT models", "buckets": [
            {"id": "3p-weekly", "window": "weekly", "remaining_fraction": 0.76, "reset_time": "2030-03-20T00:00:00Z"},
            {"id": "3p-5h", "window": "5h", "remaining_fraction": 1, "reset_time": "1970-01-01T00:00:00Z"}]}]}}})
AGY_CREDITS = json.dumps({"num_turns": 0, "command": {"name": "credits", "data": {"remaining_credits": 0}}})


class _Acct(A.Account):
    @property
    def logged_in(self):
        return True


def _codex_result(*, week=30.0, reached=None, vouchers=()):
    return {"ordinaryUsageAllowed": reached is None, "rateLimits": {
        "limitId": "codex", "rateLimitReachedType": reached, "credits": {"hasCredits": True, "unlimited": False,
                                                                         "balance": None},
        "primary": {"usedPercent": 10, "windowDurationMins": 300, "resetsAt": NOW + 2 * H},
        "secondary": {"usedPercent": week, "windowDurationMins": 10080, "resetsAt": NOW + 3 * 86400}},
        "rateLimitResetCredits": {"credits": [{"id": i, "status": "available", "grantedAt": NOW - 86400 * 29,
                                               "expiresAt": e} for i, e in vouchers]}}


class _Cli(ledgerkit.RecordingCli):
    """Fake ledger: `quota_reading` / `limit_state` queries return `rows`; events are returned by the kinds named in the query (successful claims are **fed back** too:
    in the real ledger the executor's own claim is readable on the next tick -- two must-fix findings in review round 2 slipped through because the fake did not feed them back); claims return `claim_ok`."""

    def __init__(self, *, quota=(), limits=(), events=(), claim_ok=True, **kw):
        super().__init__(version=2, **kw)
        self.quota, self.limits, self.events, self.claim_ok = list(quota), list(limits), list(events), claim_ok
        self.claimed = []

    def query(self, before, sql, **kw):
        if "'mine'" in sql:
            self.claimed.append(before[0])
            if self.claim_ok:
                m = re.search(r"VALUES \(\$(q\w+)\$(.*?)\$\1\$, to_timestamp\(\$(q\w+)\$(.*?)\$\3\$::double precision\), "
                              r"\$(q\w+)\$(.*?)\$\5\$, \$(q\w+)\$(.*?)\$\7\$", before[0])
                det = re.search(r"\$(q\w+)\$(\{.*?\})\$\1\$::jsonb\) ON CONFLICT", before[0])
                if m:
                    self.events.append({"name": m.group(6), "at": float(m.group(4)), "account": m.group(8),
                                        "host": "fake-machine", "detail": json.loads(det.group(2)) if det else {}})
            return [{"mine": self.claim_ok}]
        if "FROM model_accounts.quota_reading" in sql:
            return self.quota
        if "FROM model_accounts.limit_state" in sql:
            return self.limits
        if "FROM model_accounts.event" in sql:
            m = re.search(r"at >= to_timestamp\(\$(q\w+)\$(.*?)\$\1\$", sql)
            since = float(m.group(2)) if m else 0.0
            return [e for e in self.events if "$%s$" % e["name"] in sql and float(e.get("at") or 0) >= since]
        return super().query(before, sql, **kw)


def _deps(tmp_path, *, codex=None, reads=None, claude_request=None, notify=None, consume=None, runs=None):
    sent = {"notify": [], "consume": [], "agy_env": [], "probes": []}
    seq = list(reads or [])

    def codex_read(home):
        if seq:
            return seq.pop(0)
        return {"ok": True, "error": "", "result": codex or _codex_result()}

    def agy_run(argv, env):
        sent["agy_env"].append(dict(env))
        out = AGY_USAGE if "/usage" in argv else AGY_CREDITS
        return (runs or {}).get(argv[2], {"rc": 0, "stdout": out, "stderr": ""})

    def creq(account, token):
        sent["probes"].append(account)
        return (claude_request or (lambda a, t: {"http_status": 200, "headers": {}, "error": ""}))(account, token)

    def cons(home, cid):
        sent["consume"].append(cid)
        return (consume or (lambda h, c: {"ok": True, "outcome": "reset", "error": ""}))(home, cid)

    deps = CO.Deps(codex_read=codex_read, agy_run=agy_run, claude_request=creq, consume=cons,
                   notify=lambda text, kind=CO.NOTIFY_KIND: sent["notify"].append(text) or {"ok": True},
                   sleep=lambda s: None, clock=lambda: NOW,
                   accounts=lambda: [_Acct("codex", str(tmp_path / ".codex"))],
                   agy_bin=lambda: "/bin/agy", claude_accounts=lambda: ["claude"],
                   token_of=lambda a: "sk-ant-oat01-" + "T" * 40)
    return deps, sent


@pytest.fixture(autouse=True)
def _slots(monkeypatch, tmp_path):
    fakehost.provide(monkeypatch, pgcli=ledgerkit.fake_pg_module(), sqltext=ledgerkit.fake_sqltext())
    monkeypatch.setenv(CO.STATE_ENV, str(tmp_path / "collect-state.json"))
    monkeypatch.setenv("GEMINI_API_KEY", "AIza" + "G" * 35)


# Break: agy's remaining fraction not converted to used% / `1970-01-01` taken as a real reset time / window names not like `7d@gemini` / a read that started a turn still counted as success.
def test_parse_agy_usage_matches_the_real_shape():
    got = CO.parse_agy_usage(AGY_USAGE)
    rows = {r["window"]: r for r in got["readings"]}
    assert got["ok"] and set(rows) == {"7d@gemini", "5h@gemini", "7d@claude_gpt", "5h@claude_gpt"}
    assert rows["5h@gemini"]["used_pct"] == 75.0 and rows["7d@claude_gpt"]["used_pct"] == 24.0
    assert rows["5h@claude_gpt"]["resets_at"] is None and rows["7d@gemini"]["resets_at"] == 1_900_540_800.0
    bad = json.loads(AGY_USAGE)
    bad["num_turns"] = 1
    assert CO.parse_agy_usage(json.dumps(bad))["ok"] is False
    assert CO.parse_agy_usage("not json")["ok"] is False
    assert CO.parse_agy_credits(AGY_CREDITS) == 0.0


# Break: a tick does not write the three providers' readings / credits / collector status to the ledger and flush immediately / probes Claude with no readings and no usage (opens a window) /
# runs agy with GEMINI_API_KEY set (/usage exits 2).
def test_tick_writes_everything_and_flushes(tmp_path):
    deps, sent = _deps(tmp_path)
    cli = _Cli()
    rep = CO.tick(cli, deps=deps)
    assert CO.tick_rc(rep) == 0, rep
    assert rep["flush"]["ok"] and rep["written"] == rep["records"]
    assert sent["probes"] == [] and "no probe" in rep["collectors"]["claude"]["detail"]["accounts"]["claude:claude"]["reason"]
    assert all("GEMINI_API_KEY" not in e for e in sent["agy_env"])
    sql = "\n".join(s for script in cli.scripts for s in script)
    for needle in ("model_accounts.collector", "fake-machine:codex-read", "fake-machine:agy-usage",
                   "fake-machine:claude-probe", "7d@gemini", "ai-credits", "workspace"):
        assert needle in sql, needle


# Break: Claude not probed while readings show all windows open / probe results not recorded / probe call site is not `collect.claude` (the window gate would count it as usage evidence).
def test_claude_probes_when_windows_are_open(tmp_path):
    deps, sent = _deps(tmp_path, claude_request=lambda a, t: {"http_status": 200, "error": "", "headers": {
        "anthropic-ratelimit-unified-status": "allowed",
        "anthropic-ratelimit-unified-7d-utilization": "0.42", "anthropic-ratelimit-unified-7d-reset": str(int(NOW + 86400)),
        "anthropic-ratelimit-unified-7d-status": "allowed"}})
    cli = _Cli(quota=[{"account": "claude:claude", "window": "7d", "source": "C2", "resets_at": NOW + 86400,
                       "captured_at": NOW - 300, "caller": "balance._probe_quota"}])
    rep = CO.tick(cli, only=("claude",), deps=deps)
    assert sent["probes"] == ["claude"] and CO.tick_rc(rep) == 0
    sql = "\n".join(s for script in cli.scripts for s in script)
    assert "collect.claude" in sql and "42.0" in sql
    rep = CO.tick(_Cli(quota=cli.quota), only=("claude",), deps=deps)        # just probed: period not elapsed, no new probe
    assert sent["probes"] == ["claude"]


# Break: redeeming without claiming first / redeeming without getting the claim / DMing "redeemed" without verifying / not recording the voucher as used.
def test_voucher_redeem_claims_consumes_verifies_and_notifies(tmp_path):
    soon = NOW + 5 * H
    before = _codex_result(week=100.0, reached="workspace_member_credits_depleted", vouchers=[("vA", soon)])
    after = _codex_result(week=0.0, vouchers=[("vB", NOW + 20 * 86400)])
    deps, sent = _deps(tmp_path, reads=[{"ok": True, "error": "", "result": before},
                                        {"ok": True, "error": "", "result": after}])
    cli = _Cli()
    rep = CO.tick(cli, only=("codex",), deps=deps)
    assert sent["consume"] == ["vA"] and len(cli.claimed) == 2
    assert V.CLAIM_PREFIX + "vA" in cli.claimed[0] and CO.DONE_PREFIX + "vA" in cli.claimed[1]   # result written to the DB synchronously
    assert "voucher.redeemed" in cli.claimed[1]
    assert len(sent["notify"]) == 1 and "codex" in sent["notify"][0] and "has 1 left" in sent["notify"][0]
    assert CO.tick_rc(rep) == 0
    deps, sent = _deps(tmp_path, reads=[{"ok": True, "error": "", "result": before}])
    rep = CO.tick(_Cli(claim_ok=False), only=("codex",), deps=deps)
    assert sent["consume"] == [] and sent["notify"] == []
    assert rep["collectors"]["codex"]["detail"]["vouchers"][0]["skipped"] == "someone else is already redeeming this voucher (or it already has a result)"


# Break: redeemed but failed verification still reported as "redeemed" / no DM to the owner on failure.
def test_voucher_that_does_not_verify_is_reported_as_failed(tmp_path):
    before = _codex_result(week=100.0, reached="r", vouchers=[("vA", NOW + 5 * H)])
    deps, sent = _deps(tmp_path, reads=[{"ok": True, "error": "", "result": before},
                                        {"ok": True, "error": "", "result": before}])
    CO.tick(_Cli(), only=("codex",), deps=deps)
    assert sent["consume"] == ["vA"] and len(sent["notify"]) == 1 and "redemption failed" in sent["notify"][0]


# Break: with the ledger unreadable, still redeeming (no claim) / still probing Claude (window gate undecidable) / the tick reported as success.
def test_ledger_unreachable_reads_but_does_not_act(tmp_path):
    before = _codex_result(week=100.0, reached="r", vouchers=[("vA", NOW + 5 * H)])
    deps, sent = _deps(tmp_path, codex=before)

    class Down(_Cli):
        def query(self, before_, sql, **kw):
            raise ledgerkit.Unreachable("ssh: timed out")
    rep = CO.tick(Down(plan=[ledgerkit.Unreachable("x")] * 3), deps=deps)
    assert sent["consume"] == [] and sent["probes"] == [] and rep["ledger_error"]
    assert rep["collectors"]["codex"]["ok"] is True and rep["collectors"]["claude"]["ok"] is False
    assert CO.tick_rc(rep) == 1
    assert len(ledgerkit.outbox_records()) + len(L.parse_lines(L.read_lines(os.path.join(
        os.environ[L.ENV_DIR], L.INFLIGHT)))[0]) == rep["records"]                  # nothing lost, kept for the next send


# Break: dry-run wrote to the ledger / redeemed a voucher / sent a probe.
def test_dry_run_reads_but_writes_nothing(tmp_path):
    before = _codex_result(week=100.0, reached="r", vouchers=[("vA", NOW + 5 * H)])
    deps, sent = _deps(tmp_path, codex=before)
    cli = _Cli(quota=[{"account": "claude:claude", "window": "7d", "source": "C4", "resets_at": NOW + 86400,
                       "captured_at": NOW - 30, "caller": "statusline"}])
    rep = CO.tick(cli, dry_run=True, deps=deps)
    assert sent["consume"] == [] and sent["probes"] == [] and cli.scripts == [] and ledgerkit.outbox_records() == []
    assert rep["collectors"]["codex"]["detail"]["vouchers"][0]["action"] == V.ACT_REDEEM
    assert rep["collectors"]["claude"]["detail"]["accounts"]["claude:claude"]["probe"] is True
    assert CO.tick_rc(rep) == 0


# Break: a voucher claimed but not finished (process died mid-redemption) stuck forever as "someone else is redeeming" / a claim from another machine resumed locally / resuming one that already has a result.
def test_orphaned_claim_from_this_host_is_resumed_with_the_same_key(tmp_path):
    before = _codex_result(week=100.0, reached="r", vouchers=[("vA", NOW + 5 * H)])
    after = _codex_result(week=0.0, vouchers=[])

    class Orphan(_Cli):
        def __init__(self, *, host, age, done=False, **kw):
            super().__init__(claim_ok=False, **kw)
            self.host, self.age, self.done = host, age, done

        def query(self, before_, sql, **kw):
            if "claim_key = " in sql and "'uid', uid" in sql:
                if CO.DONE_PREFIX in sql or CO.FAILED_PREFIX in sql:
                    return [{"uid": "x", "at": NOW - 1, "host": self.host}] if self.done else []
                return [{"uid": "old", "at": NOW - self.age, "host": self.host, "name": "voucher.claim", "detail": {}}]
            return super().query(before_, sql, **kw)
    for host, age, done, want in (("fake-machine", CO.RESUME_AFTER_S + 5, False, ["vA"]),
                                  ("other-machine", CO.RESUME_AFTER_S + 5, False, []),
                                  ("fake-machine", 30, False, []),
                                  ("fake-machine", CO.RESUME_AFTER_S + 5, True, [])):
        deps, sent = _deps(tmp_path, reads=[{"ok": True, "error": "", "result": before},
                                            {"ok": True, "error": "", "result": after}])
        CO.tick(Orphan(host=host, age=age, done=done), only=("codex",), deps=deps)
        assert sent["consume"] == want, (host, age, done)


# Break: only one of three accounts read (and it is at the limit), treated as "all three at the limit", redeeming a voucher nowhere near expiry (unreadable != at the limit).
def test_partial_read_never_counts_as_all_blocked(tmp_path):
    blocked = _codex_result(week=100.0, reached="r", vouchers=[("far", NOW + 20 * 86400)])
    deps, sent = _deps(tmp_path, reads=[{"ok": True, "error": "", "result": blocked},
                                        {"ok": False, "error": "app-server failed to start", "result": None}])
    deps.accounts = lambda: [_Acct("codex", str(tmp_path / ".codex")), _Acct("codex_a", str(tmp_path / ".k"))]
    rep = CO.tick(_Cli(events=[{"name": "pick.wait", "at": NOW - 60, "detail": {"family": "codex"}}]),
                  only=("codex",), deps=deps)
    assert sent["consume"] == [] and rep["collectors"]["codex"]["detail"]["vouchers"] == []


# Break: rate-limit / 401 observations from the collector's own probes counted as "someone is using it" -> the window gate feeds itself and probes even when no window is open / probe returns an HTTP error yet "collection succeeded".
def test_gate_ignores_the_collectors_own_observations_and_http_errors_are_failures(tmp_path):
    raw = {"quota": [{"account": "claude:claude", "window": "5h", "source": "C2", "resets_at": NOW - 600,
                      "captured_at": NOW - 7200, "caller": "collect.claude"}],
           "limits": [{"account": "claude:claude", "scope": "all", "state": "auth_failed", "until_at": None,
                       "observed_at": NOW - 60, "caller": "collect.claude"}]}
    g = CO.gate_inputs("claude:claude", raw, [], now=NOW)
    assert g["evidence_at"] == []
    raw["limits"][0]["caller"] = "balance._probe_quota"
    assert CO.gate_inputs("claude:claude", raw, [], now=NOW)["evidence_at"] == [NOW - 60]
    deps, sent = _deps(tmp_path, claude_request=lambda a, t: {"http_status": 500, "headers": {}, "error": "boom"})
    cli = _Cli(quota=[{"account": "claude:claude", "window": "7d", "source": "C4", "resets_at": NOW + 86400,
                       "captured_at": NOW - 30, "caller": "statusline"}])
    rep = CO.tick(cli, only=("claude",), deps=deps)
    assert sent["probes"] == ["claude"] and rep["collectors"]["claude"]["ok"] is False and "HTTP 500" in \
        rep["collectors"]["claude"]["error"]


# Break: credit reminders computed but never sent (design §2.5 / §13.3a) / several per day for the same lot and kind / sent in dry-run too.
def test_credit_reminders_are_sent_once_a_day(tmp_path):
    lot = {"account": "codex-api:codex_a", "lot": "g", "credit_kind": "gift", "status": "active", "currency": "USD",
           "balance": 40.0, "amount": 50.0, "expires_at": NOW + 2 * 86400, "reported_at": NOW - 3600}

    class Credits(_Cli):
        def query(self, before_, sql, **kw):
            if "FROM model_accounts.credit" in sql:
                return [lot]
            if "FROM model_accounts.usage" in sql:
                return []
            return super().query(before_, sql, **kw)
    deps, sent = _deps(tmp_path)
    rep = CO.tick(Credits(), only=("credit",), deps=deps)
    assert CO.tick_rc(rep) == 0 and len(sent["notify"]) == 1 and "expect" in sent["notify"][0]
    deps, sent = _deps(tmp_path)
    CO.tick(Credits(claim_ok=False), only=("credit",), deps=deps)
    assert sent["notify"] == []
    deps, sent = _deps(tmp_path)
    rep = CO.tick(Credits(), only=("credit",), dry_run=True, deps=deps)
    assert sent["notify"] == [] and rep["collectors"]["credit"]["detail"]["reminders"][0]["kind"] == "promoting"


# Break: bounds look only at events and do not know "this is the voucher's own claim" -> a voucher whose process died mid-redemption cannot be resumed for 5 hours (round 2 must-fix).
def test_resume_is_not_blocked_by_the_orphans_own_claim(tmp_path):
    before = _codex_result(week=100.0, reached="r", vouchers=[("vA", NOW + 20 * 60)])
    after = _codex_result(week=0.0, vouchers=[])
    orphan = {"name": "voucher.claim", "at": NOW - CO.RESUME_AFTER_S - 5, "account": "codex:codex", "host": "fake-machine",
              "detail": {"voucher": "vA"}}

    class Orphan(_Cli):
        def query(self, before_, sql, **kw):
            if "claim_key = " in sql and "'uid', uid" in sql:
                if CO.DONE_PREFIX in sql or CO.FAILED_PREFIX in sql:
                    return []
                return [{"uid": "old", "at": orphan["at"], "host": "fake-machine", "name": "voucher.claim", "detail": {}}]
            return super().query(before_, sql, **kw)
    deps, sent = _deps(tmp_path, reads=[{"ok": True, "error": "", "result": before},
                                        {"ok": True, "error": "", "result": after}])
    rep = CO.tick(Orphan(events=[orphan], claim_ok=False), only=("codex",), deps=deps)
    assert sent["consume"] == ["vA"], rep["collectors"]["codex"]["detail"]["vouchers"]


# Break: a voucher was just claimed (redeemed) in the ledger, and the same account redeems another one this tick (the 5-hour interval not computed from claims in the real ledger).
def test_a_claim_in_the_ledger_counts_toward_the_gap(tmp_path):
    before = _codex_result(week=100.0, reached="r", vouchers=[("vB", NOW + 5 * H)])
    deps, sent = _deps(tmp_path, reads=[{"ok": True, "error": "", "result": before}])
    prior = {"name": "voucher.claim", "at": NOW - H, "account": "codex:codex", "host": "fake-machine",
             "detail": {"voucher": "vA"}}
    rep = CO.tick(_Cli(events=[prior]), only=("codex",), deps=deps)
    assert sent["consume"] == [] and rep["collectors"]["codex"]["detail"]["vouchers"][0]["action"] == V.ACT_BOUND


# Break: a failed redemption blocks only for the lookback window (24 hours), after which a second voucher is redeemed automatically; still blocked after the owner releases it.
def test_a_failed_redemption_blocks_until_the_owner_releases(tmp_path):
    before = _codex_result(week=100.0, reached="r", vouchers=[("vB", NOW + 5 * H)])
    old_fail = {"name": "voucher.failed", "at": NOW - 3 * 86400, "account": "codex:codex", "host": "x",
                "detail": {"voucher": "vA"}}
    deps, sent = _deps(tmp_path, reads=[{"ok": True, "error": "", "result": before}])
    rep = CO.tick(_Cli(events=[old_fail]), only=("codex",), deps=deps)
    assert sent["consume"] == [] and "voucher-release" in rep["collectors"]["codex"]["detail"]["vouchers"][0]["why"]
    release = {"name": "voucher.release", "at": NOW - 86400, "account": "codex:codex", "host": "x", "detail": {}}
    deps, sent = _deps(tmp_path, reads=[{"ok": True, "error": "", "result": before},
                                        {"ok": True, "error": "", "result": _codex_result(week=0.0)}])
    CO.tick(_Cli(events=[old_fail, release]), only=("codex",), deps=deps)
    assert sent["consume"] == ["vB"]


# Break: the voucher DM was not sent yet "collection succeeded" is reported (the owner would not know about the redemption / failure).
def test_a_failed_notification_fails_the_collector(tmp_path):
    before = _codex_result(week=100.0, reached="r", vouchers=[("vA", NOW + 5 * H)])
    deps, sent = _deps(tmp_path, reads=[{"ok": True, "error": "", "result": before},
                                        {"ok": True, "error": "", "result": _codex_result(week=0.0)}])
    deps.notify = lambda text, kind=CO.NOTIFY_KIND: {"ok": False, "why": "lark timeout"}
    rep = CO.tick(_Cli(), only=("codex",), deps=deps)
    assert rep["collectors"]["codex"]["ok"] is False and "DM was not sent" in rep["collectors"]["codex"]["error"]



# Break (2026-12-02 server log showed "voucher None notify:" x3, which was actually the DM really sent after a redemption): the DM entry printed with the same "account action: reason"
# template again (looks like an empty DM to None) / no reason when not sent / the account entries lose their result.
def test_voucher_log_lines_tell_the_dm_apart_from_the_per_account_entries(tmp_path):
    before = _codex_result(week=100.0, reached="r", vouchers=[("vA", NOW + 5 * H)])
    deps, sent = _deps(tmp_path, reads=[{"ok": True, "error": "", "result": before},
                                        {"ok": True, "error": "", "result": _codex_result(week=0.0)}])
    rep = CO.tick(_Cli(), only=("codex",), deps=deps)
    lines = [CO.voucher_log_line(v) for v in rep["collectors"]["codex"]["detail"]["vouchers"]]
    assert len(lines) == 2 and lines[0].startswith("voucher codex redeem:") and "→ redeemed" in lines[0]
    assert lines[1] == "voucher DM to owner: sent" and len(sent["notify"]) == 1 and sent["notify"][0].strip()
    assert all("None" not in x for x in lines)
    assert CO.voucher_log_line({"action": "notify", "ok": False, "why": "lark timeout"}) == "voucher DM to owner: not sent (lark timeout)"
