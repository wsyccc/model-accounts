# -*- coding: utf-8 -*-
"""Adversarial tests for: codex auth rejected (401) at runtime -> the refresher force-refreshes immediately -> if that
fails, go to re-authorization.

Design doc docs/design/codex-auth-store.md §5.2. Never connects to the NAS, never uses ssh, never touches the real
~/.codex*: the NAS is a fake store; the refresher / pull / alerts / process spawning are all injected fakes; CODEX_HOME
and state dirs all live in tmp; tokens are always fake values. `Break:` on each test = which production change would turn
it red; expectations are always hand-written (measured text copied verbatim from codex-cli 0.163.0 output on the mac,
2026-10-19).
"""
from __future__ import annotations

import base64
import json
import os
import stat
import sys
import time
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]
if str(REPO / "src") not in sys.path:
    sys.path.insert(0, str(REPO / "src"))

import fakehost  # noqa: E402 -- account-pool repo: fake host (in dev-harness this is `import accounts`, which injects the real host)
from model_accounts import codexauto as CA  # noqa: E402
from model_accounts import codexquota as Q  # noqa: E402
from model_accounts import codexauth as A  # noqa: E402
from model_accounts import codexcli as C  # noqa: E402
from model_accounts import codexrefresh as R  # noqa: E402
from model_accounts import codexrejected as RJ  # noqa: E402
from model_accounts import token as T  # noqa: E402

DAY = 86400.0
#: The real `probe_token` (the autouse fixture `no_real_probe` replaces the module's one with "undecidable"; tests of the
#: verification criterion itself use this one + an injected reader).
REAL_PROBE_TOKEN = RJ.probe_token

#: Measured text (verbatim): managed profile + an access_token the server rejects; the last two stdout lines of
#: `codex exec --json` and one stderr line.
REAL_EXEC_STDOUT = (
    '{"type":"error","message":"workspace routing discovery unauthorized (401)"}\n'
    '{"type":"turn.failed","error":{"message":"workspace routing discovery unauthorized (401)"}}\n')
REAL_EXEC_STDERR = (
    "2026-10-20T01:17:51.903114Z ERROR codex_models_manager::manager: failed to refresh available models: unexpected "
    "status 401 Unauthorized: Could not parse your authentication token. Please try signing in again., url: "
    "https://chatgpt.com/backend-api/codex/models?client_version=0.163.0, cf-ray: a4d42f6df9254a4c-SEA, request id: "
    "req_example0000000000000000000001, auth error: 401, auth error code: unauthorized_unknown\n")
def jwt(**claims) -> str:
    def b(d):
        return base64.urlsafe_b64encode(json.dumps(d).encode()).rstrip(b"=").decode()
    return "%s.%s.sig" % (b({"alg": "none"}), b(claims))


def access(tag: str, left_s: float = 9 * DAY) -> str:
    now = time.time()
    return jwt(iat=int(now - 100), exp=int(now + left_s), tag=tag)


def write_managed(home, token: str) -> str:
    """Write a NAS-managed profile locally (no refresh_token) -> its fingerprint."""
    os.makedirs(home, exist_ok=True)
    doc = A.client_projection(id_token=jwt(email="o@example.com"), access_token=token, account_id="acct-1")
    with open(os.path.join(home, "auth.json"), "w", encoding="utf-8") as f:
        json.dump(doc, f)
    return T.fingerprint(token)


@pytest.fixture
def state(tmp_path, monkeypatch):
    monkeypatch.setenv("CODEX_AUTO_STATE_DIR", str(tmp_path / "state"))
    return tmp_path / "state"


@pytest.fixture
def switch_on(monkeypatch):
    monkeypatch.setattr(A, "switch_on", lambda *a, **k: True)


@pytest.fixture(autouse=True)
def no_real_probe(monkeypatch):
    """Tests never really start codex app-server to verify a token (that is a network request). Default "undecidable" =
    report anyway (the pre-verification path); tests of the verification step pass `probe=` themselves."""
    monkeypatch.setattr(RJ, "probe_token", lambda home, **k: (RJ.PROBE_UNKNOWN, "not really verified in tests"))


# ══════════════════════════ Criteria: measured text + single word list ══════════════════════════

def test_real_401_output_classifies_as_auth_not_quota():
    """Break: the auth word list does not recognize the measured text (or the quota list swallows unauthorized) -> a
    runtime rejection no longer triggers a force refresh -> red."""
    res = CA.parse_codex_jsonl(REAL_EXEC_STDOUT, REAL_EXEC_STDERR, 1)
    assert Q.classify_failure(res.failure_text, returncode=1) == Q.FAIL_AUTH
    assert CA.is_rate_limited_failure(res) is False
    # must also be recognized from the turn.failed line alone (callers whose stderr was swallowed)
    assert Q.classify_failure("workspace routing discovery unauthorized (401)", returncode=1) == Q.FAIL_AUTH


def test_quota_text_is_never_reported_as_auth():
    """Break: auth judged before quota -> out-of-quota is taken as bad credentials and a healthy account is force-refreshed."""
    assert Q.classify_failure("You've hit your usage limit. 401 unauthorized later", returncode=1) == Q.FAIL_QUOTA


#: The failure event is an ordinary failure; stderr has a 401 log line from another component (an MCP server) -- not
#: codex's own credentials being rejected.
MCP_401_STDERR = "2026-10-26T01:00:00Z WARN codex_mcp::client: github: 401 Unauthorized while listing tools\n"
TOOL_CRASH_STDOUT = '{"type":"turn.failed","error":{"message":"tool crashed: exit status 2"}}\n'
#: Non-zero exit with no failure events at all: the whole stdout is agent prose (which happens to mention 403 Forbidden).
PROSE_STDOUT = ('{"type":"item.completed","item":{"type":"agent_message","text":"The API answered 403 Forbidden for '
                'that bucket, so I stopped."}}\n')


def test_auth_is_judged_on_failure_events_only_not_whole_stderr_or_stdout():
    """Auth rejection looks only at **failure events**. Expectations hand-written.
    Changes that turn it red: `failure_kind` uses the whole `failure_text` (incl. stderr / the fallback whole stdout) for
    auth; `classify_failure` ignores `auth_text`; `parse_codex_jsonl` does not collect failure events separately into
    `failure_events`."""
    mcp = CA.parse_codex_jsonl(TOOL_CRASH_STDOUT, MCP_401_STDERR, 1)
    assert "401 Unauthorized" in mcp.failure_text                      # the whole failure text really does contain that line
    assert CA.failure_kind(mcp) == Q.FAIL_ERROR
    prose = CA.parse_codex_jsonl(PROSE_STDOUT, "", 1)
    assert "403 Forbidden" in prose.failure_text and prose.failure_events == ""
    assert CA.failure_kind(prose) == Q.FAIL_ERROR
    real = CA.parse_codex_jsonl(REAL_EXEC_STDOUT, REAL_EXEC_STDERR, 1)
    assert real.failure_events and CA.failure_kind(real) == Q.FAIL_AUTH


#: Hand-written ordering corpus: (text, expected "quota?", expected "auth rejected?"). Entries 3 and 4 are the shapes on
#: which, before 2026-10-26, Python (with its extra `ratelimit.should_failover` regex leg) disagreed with the Node
#: supervisor of the time.
PARITY_CORPUS = [
    ("workspace routing discovery unauthorized (401)", False, True),
    ("You've hit your usage limit. Upgrade to Pro", True, False),
    ("You've hit your weekly limit · resets 3pm (America/Los_Angeles); 401 unauthorized", False, True),
    ("upstream answered 429; unauthorized", False, True),
    ("unexpected status 429 Too Many Requests: unauthorized", True, False),
    ("exceeded retry limit: rate_limit_exceeded (401 unauthorized)", True, False),
    ("tool crashed: exit status 2", False, False),
]


def test_quota_is_judged_before_auth_on_the_hand_written_corpus():
    """"Quota first" -- word list only, one rule (do not add the `ratelimit.should_failover` regex leg back).
    Expectations hand-written (`PARITY_CORPUS`). Changes that turn it red: `is_quota_text` adds `should_failover` back
    (entries 3 and 4 judged quota); the order switched to auth first."""
    for text, quota, auth in PARITY_CORPUS:
        py_kind = Q.classify_failure(text, returncode=1)
        assert (Q.is_quota_text(text), py_kind == Q.FAIL_AUTH) == (quota, auth), text


def test_python_reads_its_word_lists_from_the_shared_files():
    """Break: the Python side inlines its own word list (even a superset of the file -- the extra entries were unknown
    to Node). The expectation reads the files directly, not through the module under test."""
    auth = json.loads((REPO / "src" / "model_accounts" / "codex_auth_markers.json").read_text(encoding="utf-8"))["markers"]
    quota = json.loads((REPO / "src" / "model_accounts" / "codex_quota_markers.json").read_text(encoding="utf-8"))["markers"]
    assert list(Q.AUTH_MARKERS) == [m.lower() for m in auth]
    assert list(Q.QUOTA_MARKERS) == list(quota)


# ══════════════════════════ Refresher side: criteria (pure) ══════════════════════════

@pytest.mark.parametrize("store_fp,rejected,record,now,want", [
    ("aaa", "bbb", None, 1000.0, "already_rotated"),
    ("aaa", "aaa", None, 1000.0, "force"),
    ("aaa", "aaa", {"minted_fp": "aaa", "minted_at": 1000.0 - 3600}, 1000.0, "rejected_after_refresh"),
    ("aaa", "aaa", {"minted_fp": "aaa", "minted_at": 1000.0 - 7 * 3600}, 1000.0, "force"),
    ("aaa", "aaa", {"rejected_fp": "aaa", "at": 1000.0 - 60}, 1000.0, "throttled"),
    ("aaa", "aaa", {"rejected_fp": "aaa", "at": 1000.0 - 11 * 60}, 1000.0, "force"),
    ("aaa", "aaa", {"rejected_fp": "zzz", "at": 1000.0 - 60}, 1000.0, "force"),
    # boundaries (hand-written: retry window 600s, re-mint window 21600s; windows are half-open [start, start + length))
    ("aaa", "aaa", {"rejected_fp": "aaa", "at": 100000.0 - 599}, 100000.0, "throttled"),
    ("aaa", "aaa", {"rejected_fp": "aaa", "at": 100000.0 - 600}, 100000.0, "force"),
    ("aaa", "aaa", {"minted_fp": "aaa", "minted_at": 100000.0 - 21599}, 100000.0, "rejected_after_refresh"),
    ("aaa", "aaa", {"minted_fp": "aaa", "minted_at": 100000.0 - 21600}, 100000.0, "force"),
], ids=["store-newer", "plain", "minted-1h", "minted-7h", "retry-1m", "retry-11m", "other-fp",
        "retry-edge-in", "retry-edge-out", "minted-edge-in", "minted-edge-out"])
def test_rejected_action_table(store_fp, rejected, record, now, want):
    """Break: force-refreshing although the NAS already rotated (refreshing away a copy nobody reported as bad) /
    refreshing again when the copy just rotated in for a rejection is rejected again (spinning rotation) / no rate limit
    after a transient failure / window math wrong (incl. `<` written as `<=`, window length off by one second).
    Expectations hand-written (windows: retry 10 minutes, re-mint 6 hours)."""
    assert R.rejected_action(store_fp, rejected, record, now) == want


def test_rejected_record_keeps_the_minted_token_when_a_later_refresh_fails():
    """Break: a failed force refresh forgets the copy previously "rotated in because of a rejection" -> when that copy is
    rejected again it is treated as a new case and refreshed."""
    prev = {"minted_fp": "new1", "minted_at": 500.0}
    rec = R.rejected_record(prev, {"action": "failed", "state": "transient"}, "new1", 900.0)
    assert rec["minted_fp"] == "new1" and rec["minted_at"] == 500.0 and rec["rejected_fp"] == "new1"
    rec = R.rejected_record(prev, {"action": "refreshed", "access_fp": "new2"}, "new1", 900.0)
    assert rec["minted_fp"] == "new2" and rec["minted_at"] == 900.0


# ══════════════════════════ Refresher side: flow (fake NAS + fake app-server) ══════════════════════════

class FakeStore:
    """The NAS row (one account). `meta()` carries access_fp -- the refresher judges "is the rejected copy this NAS copy"
    by it alone; it carries `refresh_state` / `refresh_detail` (same-named columns of the real table,
    `codexstore._META`): `record_refresh` writes by rev and `cas_refreshed` resets to ok, like the real table."""

    def __init__(self, token: str, rev: int = 3):
        self.f = {"id_token": jwt(email="o@example.com"), "access_token": token, "refresh_token": "rt.aaaaaaaaaaaaaaaaaaaa-1",
                  "account_id": "acct-1", "last_refresh": "2026-10-12T00:00:00Z"}
        self.rev = rev
        self.state, self.detail = "ok", ""
        self.calls = []

    def access_exp_epoch(self, row):
        return A.jwt_exp(self.f["access_token"])

    def meta(self):
        return {"account": "codex", "rev": self.rev, "lease_by": "", "access_fp": T.fingerprint(self.f["access_token"]),
                "refresh_state": self.state, "refresh_detail": self.detail}

    def fetch_meta(self, cli):
        return [self.meta()]

    def claim_lease(self, cli, account, rev, *, machine):
        self.calls.append(("claim", rev))
        return rev == self.rev

    def fetch_full(self, cli, account):
        return dict(self.f, account=account, rev=self.rev)

    def cas_refreshed(self, cli, account, base_rev, new, *, machine, updated_by="refresh"):
        self.calls.append(("cas", base_rev))
        if base_rev != self.rev:
            return None
        self.f, self.rev = dict(new), self.rev + 1
        self.state, self.detail = "ok", ""
        return {"rev": self.rev}

    def record_refresh(self, cli, account, rev, state, detail, *, machine):
        self.calls.append(("record", state))
        if rev != self.rev:
            return False
        self.state, self.detail = state, detail
        return True


def rotating(tag: str):
    def drive(home):
        doc = json.load(open(os.path.join(home, "auth.json")))
        doc["tokens"]["refresh_token"] = "rt.cccccccccccccccccccc-" + tag
        doc["tokens"]["access_token"] = access(tag)
        with open(os.path.join(home, "auth.json"), "w") as fh:
            json.dump(doc, fh)
        drive.calls += 1
        return {"result": {"account": {"type": "chatgpt"}}}, ""
    drive.calls = 0
    return drive


def test_rejected_token_is_force_refreshed_now_even_far_from_the_refresh_point(state):
    """Break: the rejection path does not force-refresh (judges fresh by the scheduled refresh's time left) / after
    refreshing it does not record "this copy was rotated in because of a rejection".
    9 days left = far from REFRESH_AHEAD_S (6 days): the scheduled tick would never refresh it -- exactly the gap this
    feature closes."""
    old = access("OLD", 9 * DAY)
    st = FakeStore(old)
    drv = rotating("NEW")
    out = R.refresh_rejected(None, "codex", T.fingerprint(old), machine="server", reported_by="rusty",
                             store=st, driver=drv, wait_s=0)
    assert out["rejected"] == "force" and out["action"] == "refreshed" and drv.calls == 1, out
    assert out["access_fp"] == T.fingerprint(st.f["access_token"]) != T.fingerprint(old)
    led = json.load(open(R.rejected_ledger_path()))
    assert led["codex"]["minted_fp"] == T.fingerprint(st.f["access_token"])
    assert stat.S_IMODE(os.stat(R.rejected_ledger_path()).st_mode) == 0o600
    assert R.rejected_alerts(out, machine="server") == []
    # another machine reports the same old copy a bit later: the NAS already rotated -> no refresh
    again = R.refresh_rejected(None, "codex", T.fingerprint(old), machine="server", store=st, driver=drv, wait_s=0)
    assert again["action"] == "already_rotated" and drv.calls == 1
    # the freshly rotated copy is rejected again -> no refresh, **NAS records auth_failed**, the usual store_dead alert
    # (with phone re-authorization; login is the only fix offered)
    newer = R.refresh_rejected(None, "codex", out["access_fp"], machine="server", reported_by="mac", store=st,
                               driver=drv, wait_s=0)
    assert newer["action"] == "rejected_after_refresh" and drv.calls == 1
    assert newer["state"] == R.STATE_AUTH_FAILED and st.state == R.STATE_AUTH_FAILED, (newer, st.state)
    errs = R.rejected_alerts(newer, machine="server")
    assert [e.kind for e in errs] == ["store_dead"] and errs[0].kind in A.RELOGIN_KINDS
    assert "mac" in errs[0].reason and "bin/account-token codex login codex" in errs[0].render()


def test_a_rejected_copy_is_never_called_recovered_by_the_next_routine_tick(state):
    """Regression (found in review): after the runtime-rejection path alerted, the **next scheduled tick** saw this copy
    was far from its refresh point and judged `fresh` => `recovered_keys` turned the alert into "auth recovered by
    itself, no action needed" and cleared the 6-hour throttle => the next rejection alerted again = flip-flopping
    pushes; the NAS `refresh_state` was still ok => the phone re-authorization scan ignored it too. Expectations
    hand-written.

    Changes that turn it red: `refresh_rejected` does not write "freshly rotated copy rejected again" to the NAS;
    `refresh_one` still judges an auth_failed / transient copy `fresh`; `rejected_action` ignores the NAS's
    auth_failed verdict (force-refreshing again every 10 minutes)."""
    old = access("OLD", 9 * DAY)
    st = FakeStore(old)
    drv = rotating("NEW")
    out = R.refresh_rejected(None, "codex", T.fingerprint(old), machine="server", store=st, driver=drv, wait_s=0)
    newer = R.refresh_rejected(None, "codex", out["access_fp"], machine="server", reported_by="mac", store=st,
                               driver=drv, wait_s=0)
    assert newer["action"] == "rejected_after_refresh" and st.state == R.STATE_AUTH_FAILED
    rk = A.recover_key("server", "codex", A.SCOPE_REFRESH)
    # next scheduled tick: this copy is 9 days from its refresh point -- must not be judged healthy or clear the
    # recovery key; alert as before (store_dead, no repeat within the throttle)
    tick = R.refresh_all(None, accounts=["codex"], machine="server", store=st, driver=drv)
    assert [r["action"] for r in tick] == ["dead"] and drv.calls == 1, tick
    assert rk not in R.recovered_keys(tick, machine="server")
    assert [e.kind for e in R.alerts_for(tick, machine="server")] == ["store_dead"]
    # the same copy reported again: already judged dead -> no more force refreshes (previously every 10 minutes, unbounded)
    again = R.refresh_rejected(None, "codex", out["access_fp"], machine="server", reported_by="rusty", store=st,
                               driver=drv, wait_s=0)
    assert again["action"] == R.REJ_DEAD and drv.calls == 1, again
    assert [e.kind for e in R.rejected_alerts(again, machine="server")] == ["store_dead"]
    # the owner logs in again (rev changes, state resets to unchecked) -> next tick judges fresh, only now is it cleared
    st.f["access_token"], st.rev, st.state = access("RELOGIN", 9 * DAY), st.rev + 1, "unchecked"
    tick = R.refresh_all(None, accounts=["codex"], machine="server", store=st, driver=drv)
    assert [r["action"] for r in tick] == ["fresh"] and rk in R.recovered_keys(tick, machine="server")


def test_a_transient_forced_refresh_is_retried_by_the_next_tick_not_called_fresh(state):
    """Found in review: a copy whose force refresh failed transiently (NAS records transient) must not be judged
    `fresh` by the next scheduled tick just because it is far from its refresh point (that would turn the "force
    refresh failed" alert into recovered) -- instead it is really refreshed once, and cleared only on success.
    Expectations hand-written."""
    old = access("OLD", 9 * DAY)
    st = FakeStore(old)

    def flaky(home):
        return {"error": "app-server did not answer account/read (timeout or exit)"}, "connection reset"
    out = R.refresh_rejected(None, "codex", T.fingerprint(old), machine="server", store=st, driver=flaky, wait_s=0)
    assert out["action"] == "failed" and st.state == R.STATE_TRANSIENT, (out, st.state)
    drv = rotating("NEW")
    tick = R.refresh_all(None, accounts=["codex"], machine="server", store=st, driver=drv)
    assert [r["action"] for r in tick] == ["refreshed"] and drv.calls == 1, tick
    assert A.recover_key("server", "codex", A.SCOPE_REFRESH) in R.recovered_keys(tick, machine="server")


def test_refresh_rejected_by_openai_goes_down_the_existing_reauth_path(state):
    """Break: a rejected force refresh is not recorded as auth_failed the usual way (NAS refresh_state unchanged -> the
    scan never starts re-authorization), or the alert is not store_dead."""
    old = access("OLD", 9 * DAY)
    st = FakeStore(old)

    def revoked(home):
        return ({"result": {"account": None, "requiresOpenaiAuth": True}},
                'Failed to refresh token status=400 error_code: Some("refresh_token_invalidated")')
    out = R.refresh_rejected(None, "codex", T.fingerprint(old), machine="server", store=st, driver=revoked, wait_s=0)
    assert out["state"] == R.STATE_AUTH_FAILED and ("record", R.STATE_AUTH_FAILED) in st.calls
    errs = R.rejected_alerts(out, machine="server")
    assert len(errs) == 1 and errs[0].store_dead and errs[0].kind == "store_dead"
    assert errs[0].kind in A.RELOGIN_KINDS          # => the alert exit also starts a phone re-authorization session


def test_transient_failure_alerts_now_and_waits_before_retrying(state):
    """Break: a transient failure waits based on days left (that machine is being rejected right now and nobody knows) /
    refreshing every time with no rate limit."""
    old = access("OLD", 9 * DAY)
    st = FakeStore(old)
    calls = []

    def flaky(home):
        calls.append(home)
        return {"error": "app-server did not answer account/read (timeout or exit)"}, "connection reset"
    out = R.refresh_rejected(None, "codex", T.fingerprint(old), machine="server", reported_by="rusty", store=st,
                             driver=flaky, wait_s=0)
    assert out["action"] == "failed" and out["state"] == R.STATE_TRANSIENT
    assert [e.kind for e in R.rejected_alerts(out, machine="server")] == ["rejected_refresh_transient"]
    again = R.refresh_rejected(None, "codex", T.fingerprint(old), machine="server", store=st, driver=flaky, wait_s=0)
    assert again["action"] == "throttled" and len(calls) == 1
    assert R.rejected_alerts(again, machine="server") == []


def test_refresh_cli_rejected_leg_prints_one_json_line_and_refuses_off_host(monkeypatch, capsys, switch_on):
    """Break: `--json` output is not a single JSON line (the reporter cannot read the outcome) / it really refreshes
    when not on the refresher. The host-gate leg injects **refusing stubs**: if the gate breaks this goes red on the
    spot, without really connecting to the NAS or starting a refresh."""
    import model_accounts.tokenstore as S
    monkeypatch.setattr(C, "_machine", lambda: "rusty")
    monkeypatch.setattr(R, "refresh_rejected", lambda *a, **k: pytest.fail("must not refresh when not on the refresher"))
    monkeypatch.setattr(S, "cli_for", lambda *a, **k: pytest.fail("must not connect to the NAS when not on the refresher"))
    rc = C.main(["refresh", "--account", "codex", "--rejected-fp", "abc", "--reported-by", "mac", "--json"])
    out = capsys.readouterr().out.strip().splitlines()
    assert rc == 2 and len(out) == 1 and json.loads(out[0])["action"] == "wrong_host"
    assert RJ.needs_local_alert("wrong_host") is True        # reporter: the refresher did not take over => local alert
    monkeypatch.setattr(C, "_machine", lambda: "server")
    seen = {}

    def fake_rr(cli, account, fp, *, machine, reported_by=""):
        seen.update(account=account, fp=fp, machine=machine, by=reported_by)
        return {"account": account, "rejected": "force", "action": "refreshed", "access_fp": "f2"}
    monkeypatch.setattr(R, "refresh_rejected", fake_rr)
    monkeypatch.setattr(C, "_accounts", lambda a: [("codex", "/nonexistent")])
    monkeypatch.setattr(S, "cli_for", lambda *a, **k: None)
    rc = C.main(["refresh", "--account", "codex", "--rejected-fp", "abc", "--reported-by", "mac", "--json"])
    out = capsys.readouterr().out.strip().splitlines()
    assert rc == 0 and len(out) == 1 and json.loads(out[0])["action"] == "refreshed"
    assert seen == {"account": "codex", "fp": "abc", "machine": "server", "by": "mac"}


# ══════════════════════════ Reporter (the rejected machine) ══════════════════════════

@pytest.mark.parametrize("switch,kind,fp,record,want", [
    (False, A.KIND_ACCESS_ONLY, "f1", None, "off"),
    (True, A.KIND_LOGIN, "f1", None, "unmanaged"),
    (True, A.KIND_EXPIRED, "f1", None, "unmanaged"),
    (True, A.KIND_ACCESS_ONLY, "", None, "unmanaged"),
    (True, A.KIND_ACCESS_ONLY, "f1", {"fp": "f1", "at": 1000.0 - 60}, "dedup"),
    (True, A.KIND_ACCESS_ONLY, "f1", {"fp": "f1", "at": 1000.0 - 11 * 60}, "report"),
    (True, A.KIND_ACCESS_ONLY, "f1", {"fp": "f0", "at": 1000.0 - 60}, "report"),
    # boundaries (hand-written: dedup window 600s, half-open) + the window counts from the **end** of the previous report
    (True, A.KIND_ACCESS_ONLY, "f1", {"fp": "f1", "at": 1000.0 - 599}, "dedup"),
    (True, A.KIND_ACCESS_ONLY, "f1", {"fp": "f1", "at": 1000.0 - 600}, "report"),
    (True, A.KIND_ACCESS_ONLY, "f1", {"fp": "f1", "at": 1000.0 - 700, "done_at": 1000.0 - 100}, "dedup"),
    (True, A.KIND_ACCESS_ONLY, "f1", {"fp": "f1", "at": 1000.0 - 900, "done_at": 1000.0 - 600}, "report"),
], ids=["off", "own-login", "expired", "no-token", "dedup", "window-over", "new-token", "edge-in", "edge-out",
        "from-done", "from-done-over"])
def test_plan_report_table(switch, kind, fp, record, want):
    """Break: reporting with the switch off / bothering the refresher for a self-logged-in account (codex refreshes it
    itself) / dedup window math wrong (incl. still counting from the claim time)."""
    assert RJ.plan_report(switch_on=switch, local_kind=kind, rejected_fp=fp, record=record, now=1000.0) == want


def test_report_window_and_refresher_throttle_line_up():
    """Review nit "the two dedup windows start at different points (real retry ~20 minutes)": the reporter claims at T0,
    the refresher waits 150s for its refresh lock, records the force-refresh time at T0+150 and replies at T0+250. A
    report one full window after the previous report ended (T0+850) must get force on the refresher side (not
    throttled, wasting another window). Numbers hand-written. Change that turns it red: the dedup window counting
    from the claim time again (reporting at T0+600 -> lands right on the refresher's throttled before T0+750)."""
    t0 = 100000.0
    rec = {"fp": "f1", "at": t0, "done_at": t0 + 250}
    kw = dict(switch_on=True, local_kind=A.KIND_ACCESS_ONLY, rejected_fp="f1", record=rec)
    assert RJ.plan_report(now=t0 + 600, **kw) == "dedup"
    assert RJ.plan_report(now=t0 + 850, **kw) == "report"
    assert R.rejected_action("f1", "f1", {"rejected_fp": "f1", "at": t0 + 150}, t0 + 850) == "force"


def _alerts():
    got = []
    return got, (lambda err: got.append(err) or True)


def test_report_just_pulls_when_the_store_already_has_another_token(state, switch_on, tmp_path):
    """Break: asking the refresher although the NAS already rotated (pointless, and it would count as a new rejection)."""
    home = tmp_path / "h"
    fp = write_managed(home, access("OLD"))
    asked, (got, alert) = [], _alerts()

    def pull(account, h):
        write_managed(h, access("NEW"))
        return ""
    out = RJ.report("codex", str(home), notify=True, pull=pull, ask=lambda *a, **k: asked.append(a) or {},
                    alert=alert)
    assert out["action"] == "pulled_newer" and out["healed"] is True and out["rejected_fp"] == fp
    assert asked == [] and got == []


def test_report_asks_the_refresher_then_pulls_the_new_token(state, switch_on, tmp_path, monkeypatch):
    """Break: not asking the refresher / asking without the rejected copy's fingerprint / not pulling again after the
    refresher rotated (this machine still holds the rejected copy)."""
    monkeypatch.setattr(T, "_machine", lambda: "rusty")
    home = tmp_path / "h"
    fp = write_managed(home, access("OLD"))
    asked, pulls, (got, alert) = [], [], _alerts()

    def ask(account, rejected_fp, *, reported_by):
        asked.append((account, rejected_fp, reported_by))
        return {"account": account, "rejected": "force", "action": "refreshed"}

    def pull(account, h):
        pulls.append(account)
        if len(pulls) == 2:                 # first pull: the NAS still has the rejected copy; the second pull after the refresher rotated gets the new one
            write_managed(h, access("NEW"))
        return ""
    out = RJ.report("codex", str(home), pull=pull, ask=ask, alert=alert)
    assert asked == [("codex", fp, "rusty")]
    assert out["action"] == "refreshed" and out["healed"] is True and len(pulls) == 2 and got == []
    led = json.load(open(RJ.ledger_path()))
    assert led["codex"]["fp"] == fp and led["codex"]["outcome"] == "refreshed"
    assert led["codex"]["done_at"] >= led["codex"]["at"]          # start of the next dedup window = end of this report


#: Refresher outcomes meaning "the NAS now has a newer copy" (hand-written, not taken from `RJ.PULL_AFTER`).
STORE_HAS_NEWER = ["refreshed", "already_rotated", "recovered", "recover_superseded", "superseded"]


@pytest.mark.parametrize("action", STORE_HAS_NEWER)
def test_report_pulls_again_whenever_the_refresher_says_the_store_has_a_newer_copy(state, switch_on, tmp_path, action):
    """Removing already_rotated from `REFRESHER_HANDLED` / `PULL_AFTER` once passed everything -- one case per "the NAS
    already has a newer copy" outcome: pull again, this machine is healed, no alert. Change that turns it red: removing
    any of them from `PULL_AFTER` (no re-pull -> the rejected copy stays -> judged unhandled and alerted)."""
    home = tmp_path / "h"
    write_managed(home, access("OLD"))
    pulls, (got, alert) = [], _alerts()

    def pull(account, h):
        pulls.append(account)
        if len(pulls) == 2:
            write_managed(h, access("NEW"))
        return ""
    out = RJ.report("codex", str(home), pull=pull, ask=lambda *a, **k: {"action": action}, alert=alert)
    assert out["action"] == action and out["healed"] is True and len(pulls) == 2 and got == [], out


def test_report_retries_the_pull_once_then_alerts_when_the_new_copy_never_lands(state, switch_on, tmp_path,
                                                                                monkeypatch):
    """The refresher rotated, but this machine's second pull did not land (NAS unreachable / cannot write) -> pull once
    more; still failing = local alert, whose first fix step is **pull on this machine** (not another force refresh on
    the refresher). Previously it only recorded `pull_error` without alerting. Expectations hand-written.
    Changes that turn it red: no re-pull; no alert; the fix is still the "refresher force refresh" line."""
    monkeypatch.setattr(T, "_machine", lambda: "rusty")
    home = tmp_path / "h"
    write_managed(home, access("OLD"))
    pulls, (got, alert) = [], _alerts()
    out = RJ.report("codex", str(home), pull=lambda a, h: pulls.append(a) or "cannot write the NAS copy locally: Permission denied",
                    ask=lambda *a, **k: {"action": "refreshed"}, alert=alert)
    assert len(pulls) == 3 and out["healed"] is False and out.get("unreported") is True, out
    assert len(got) == 1 and got[0].kind == "reject_unreported" and "Permission denied" in got[0].reason
    assert got[0].fixes()[0] == ("bin/account-token codex pull --account codex", "rusty")


@pytest.mark.parametrize("reply,fix", [
    ({"action": "unreachable", "detail": "ssh: connect timed out"},
     "bin/account-token codex refresh --force --account codex --notify"),
    ({"action": "off", "detail": "switch is off on the refresher"},
     "HARNESS_CODEX_AUTH_STORE=on bin/account-token codex refresh --force --account codex --notify"),
    ({"action": "something_new"}, "bin/account-token codex refresh --force --account codex --notify"),
], ids=["unreachable", "off", "unknown"])
def test_report_alerts_locally_when_the_refresher_did_not_take_it(state, switch_on, tmp_path, reply, fix):
    """Break: silence when the refresher is unreachable (nobody handles this rejection) / the fix lacks the "force refresh
    on the refresher" line / an unrecognized new outcome treated as handled / with the switch off on the refresher the
    fix just copies "force refresh" (switch off = no-op, running it does nothing). Expectations hand-written."""
    home = tmp_path / "h"
    write_managed(home, access("OLD"))
    got, alert = _alerts()
    out = RJ.report("codex", str(home), pull=lambda a, h: "", ask=lambda *a, **k: dict(reply), alert=alert)
    assert out.get("unreported") is True and out["healed"] is False
    assert len(got) == 1 and got[0].kind == "reject_unreported"
    cmd, on = got[0].fixes()[0]
    assert cmd == fix and on == "server"


def test_the_off_fix_really_turns_the_switch_on_for_that_one_command():
    """The prefix of the "switch off" fix really makes that one refresher command see the switch as on (process env
    beats .env; criterion `codexauth.switch_on`). Break: the prefix uses another key / `switch_on` lets .env win."""
    cmd = A.fix_commands("codex", machine="rusty", kind="reject_unreported", cause="off")[0][0]
    key, val = cmd.split(" ", 1)[0].split("=", 1)
    assert A.switch_on(env={key: val}, repo="/nonexistent") is True


@pytest.mark.parametrize("action", ["throttled", "rejected_after_refresh", "already_dead", "busy", "lease_busy",
                                    "failed", "missing_remote", "store_unreachable"])
def test_report_stays_quiet_when_the_refresher_took_it(state, switch_on, tmp_path, action):
    """Break: the refresher already took over (alerts itself / retries rate-limited) and this machine still alerts --
    the same event pushed twice."""
    home = tmp_path / "h"
    write_managed(home, access("OLD"))
    got, alert = _alerts()
    out = RJ.report("codex", str(home), pull=lambda a, h: "", ask=lambda *a, **k: {"action": action}, alert=alert)
    assert out["action"] == action and got == [] and not out.get("unreported")


def test_unreported_alert_has_its_own_recover_key_and_only_a_handled_report_closes_it(state, switch_on, tmp_path,
                                                                                        monkeypatch):
    """Regression (found in review, local side): `reject_unreported` used to hang off the client recovery key, whose
    recovery criterion is "the local copy is not expired" -- and the rejected token is precisely one that is not
    expired => the next scheduled pull marked it "recovered" and cleared the throttle. Now it lives on the
    `SCOPE_REJECTED` side and is cleared by `report` only when the refresher took over / the NAS has another copy.
    Expectations hand-written.

    Changes that turn it red: `recover_key` does not switch sides for this kind; `report` does not clear after the
    refresher took over / clears even when nobody took over."""
    monkeypatch.setattr(T, "_machine", lambda: "rusty")
    home = tmp_path / "h"
    write_managed(home, access("OLD"))
    got, alert = _alerts()
    recovered = []
    rec = lambda keys, **kw: recovered.extend(keys) or []                    # noqa: E731
    out = RJ.report("codex", str(home), pull=lambda a, h: "", ask=lambda *a, **k: {"action": "unreachable"},
                    alert=alert, recover=rec)
    assert out.get("unreported") is True and len(got) == 1
    assert got[0].recover_key() == "codex|rusty|codex|rejected", got[0].recover_key()
    assert recovered == []                                                    # nobody took over => not cleared
    # the local scheduled pull's recovery keys (client side) cannot touch it
    from model_accounts import codexcli as CC  # noqa: PLC0415
    assert got[0].recover_key() not in CC.pull_recovered([{"account": "codex"}], [], machine="rusty")
    # on the next rejection the refresher takes over => cleared
    RJ.settle("codex", out["rejected_fp"], "x")
    led = RJ.load_ledger()
    led["codex"]["at"] = led["codex"]["done_at"] = 0.0          # past the dedup window (counted from the end of the previous report)
    RJ._write_ledger(led)
    out2 = RJ.report("codex", str(home), pull=lambda a, h: "", ask=lambda *a, **k: {"action": "throttled"},
                     alert=alert, recover=rec)
    assert out2["action"] == "throttled" and recovered == ["codex|rusty|codex|rejected"], (out2, recovered)


def test_second_report_of_the_same_token_is_deduped(state, switch_on, tmp_path):
    """Break: the same rejected token reported by several processes / failures each (one ssh each, the refresher judging
    every time)."""
    home = tmp_path / "h"
    write_managed(home, access("OLD"))
    asked = []

    def ask(*a, **k):
        asked.append(a)
        return {"action": "throttled"}
    first = RJ.report("codex", str(home), pull=lambda a, h: "", ask=ask, alert=lambda e: True)
    second = RJ.report("codex", str(home), pull=lambda a, h: "", ask=ask, alert=lambda e: True)
    assert first["action"] == "throttled" and second["action"] == "dedup" and len(asked) == 1
    assert RJ.on_auth_failure("codex", str(home), fp=first["rejected_fp"],
                              spawner=lambda *a: pytest.fail("report process started inside the dedup window"))["why"] == "dedup"


#: Measured (codex-cli 0.163.0, 2026-10-26): the error returned by `account/rateLimits/read` for a managed-profile token
#: the server rejects (verbatim).
REAL_PROBE_ERROR = ("failed to fetch codex rate limits: GET https://chatgpt.com/backend-api/wham/usage failed: 401 "
                    "Unauthorized; content-type=text/plain; body={\n  \"error\": {\n    \"message\": \"Could not parse your "
                    "authentication token. Please try signing in again.\",\n    \"type\": null,\n    \"code\": "
                    "\"unauthorized_unknown\",\n    \"param\": null\n  },\n  \"status\": 401\n}")
RATE_RESULT = {"rateLimits": {"limitId": "codex", "primary": {"usedPercent": 12, "windowDurationMins": 300,
                                                              "resetsAt": 1900000000}}}


@pytest.mark.parametrize("reply,want", [
    ({"ok": False, "result": None, "error": REAL_PROBE_ERROR}, "rejected"),
    ({"ok": True, "result": RATE_RESULT, "error": ""}, "accepted"),
    ({"ok": True, "result": {"weird": 1}, "error": ""}, "unknown"),
    ({"ok": False, "result": None, "error": "cannot start codex: No such file"}, "unknown"),
], ids=["real-401", "rate-limits", "odd-shape", "cannot-start"])
def test_probe_token_judges_the_measured_shapes(reply, want):
    """Break: any quota-read error counts as rejected (force-refreshing on a failed start / timeout too) / an
    unrecognized shape counts as "accepted by the server" / the measured 401 text is not recognized. Expectations
    hand-written; the 401 text is copied verbatim from the measurement."""
    assert REAL_PROBE_TOKEN("/nonexistent", reader=lambda home: dict(reply))[0] == want
    boom = REAL_PROBE_TOKEN("/nonexistent", reader=lambda home: (_ for _ in ()).throw(OSError("x")))
    assert boom[0] == "unknown"


def test_report_verifies_the_token_is_really_rejected_before_asking_the_refresher(state, switch_on, tmp_path):
    """A reporter asking for a force refresh without verifying "this token is really rejected" = one substring false
    positive escalates into a real rotation (a second false positive within 6 hours marks the account dead).
    Now: the server accepts this copy (zero-token quota read succeeded) -> `not_rejected`, the refresher is not asked,
    no alert; the same copy reported again after the window (previous outcome not_rejected) = second strike, no
    re-verification, report anyway; verification says rejected / undecidable -> report anyway. Expectations
    hand-written. Changes that turn it red: asking without verifying; asking although verification accepted;
    verifying again on the second strike (if verification keeps disagreeing with the 401, it would never report =
    silence)."""
    home = tmp_path / "h"
    write_managed(home, access("OLD"))
    asked, probed, (got, alert) = [], [], _alerts()

    def ask(*a, **k):
        asked.append(a)
        return {"action": "throttled"}

    def probe(h):
        probed.append(h)
        return RJ.PROBE_ACCEPTED, "quota read"
    first = RJ.report("codex", str(home), pull=lambda a, h: "", ask=ask, alert=alert, probe=probe)
    assert first["action"] == "not_rejected" and first["probe"] == "accepted" and asked == [] and got == []
    assert len(probed) == 1
    second = RJ.report("codex", str(home), pull=lambda a, h: "", ask=ask, alert=alert, probe=probe,
                       now=time.time() + 601)
    assert second["probe"] == "second_strike" and len(asked) == 1 and len(probed) == 1, second
    for verdict in ("rejected", "unknown"):
        led = RJ.load_ledger()
        led["codex"]["done_at"] = led["codex"]["at"] = 0.0
        led["codex"]["outcome"] = "throttled"
        RJ._write_ledger(led)
        n = len(asked)
        out = RJ.report("codex", str(home), pull=lambda a, h: "", ask=ask, alert=alert,
                        probe=lambda h, v=verdict: (v, "x"))
        assert out["probe"] == verdict and len(asked) == n + 1, out


def test_report_that_crashes_alerts_instead_of_only_logging(state, switch_on, tmp_path, monkeypatch):
    """(Rule 8): the report process itself fails -> previously only `action=error` went to the log; nobody handled the
    rejection and the owner never knew. Now a local `reject_unreported` alert (fix = force-refresh it on the
    refresher), and the ledger records error. Expectations hand-written.
    Changes that turn it red: no alert in the except branch / the alert's fix is not the force-refresh line."""
    monkeypatch.setattr(T, "_machine", lambda: "rusty")
    home = tmp_path / "h"
    write_managed(home, access("OLD"))
    got, alert = _alerts()

    def ask(*a, **k):
        raise RuntimeError("host slot blew up")
    out = RJ.report("codex", str(home), pull=lambda a, h: "", ask=ask, alert=alert)
    assert out["action"] == "error" and out["unreported"] is True and "host slot blew up" in out["detail"]
    assert len(got) == 1 and got[0].kind == "reject_unreported" and "host slot blew up" in got[0].reason
    assert got[0].fixes()[0] == ("bin/account-token codex refresh --force --account codex --notify", "server")
    assert RJ.load_ledger()["codex"]["outcome"] == "error"


def test_a_report_that_could_not_start_is_rerun_by_the_next_pull_tick(state, tmp_path, monkeypatch):
    """(Rule 8): a report process that failed to start (this process's `spawn_report` / the Node supervisor) previously
    only wrote to stderr. Now it is recorded as pending, and the scheduled pull tick's `retry_unstarted` re-runs it
    once (once per account and copy; other accounts' records left as is; deleted after the retry). Expectations
    hand-written. Changes that turn it red: not recording a failed start; retries not collected per account; not
    deleted after the retry (re-reported every tick)."""
    monkeypatch.setattr(A, "switch_on", lambda *a, **k: True)
    # really spawn once: the intermediate process cannot start the command (interpreter missing) -> rc 1 (subprocess
    # is not stubbed; this is the production path)
    monkeypatch.setattr(RJ, "rejected_command", lambda: [str(tmp_path / "no-such-python"), "tool", "--account"])
    assert RJ.spawn_report("codex", "f1") is False
    assert RJ.spawn_report("codex", "f1") is False                 # the same copy twice: re-run only once
    assert RJ.record_unstarted("codex_b", "t9", "ENOENT", by="supervisor")
    ran = []
    out = RJ.retry_unstarted({"codex": "/h/codex"},
                             report_fn=lambda a, h, fp, notify: ran.append((a, h, fp, notify)) or {"action": "refreshed"})
    assert ran == [("codex", "/h/codex", "f1", True)]
    assert [r["action"] for r in out] == ["refreshed"] and "rc 1" in out[0]["retried_unstarted"], out
    left = [json.loads(open(os.path.join(RJ.unstarted_dir(), fn), encoding="utf-8").read())
            for fn in sorted(os.listdir(RJ.unstarted_dir()))]
    assert [(r["account"], r["fp"], r["by"]) for r in left] == [("codex_b", "t9", "supervisor")]
    assert RJ.retry_unstarted({"codex": "/h/codex"}, report_fn=lambda *a, **k: pytest.fail("already re-run")) == []
    RJ.retry_unstarted({"codex_b": "/h/t"}, report_fn=lambda a, h, fp, notify: {"action": "throttled"})
    assert os.listdir(RJ.unstarted_dir()) == []
    assert not os.path.exists(RJ.unstarted_path())                 # new code no longer writes the legacy-shape jsonl


def test_a_record_written_while_the_collector_is_taking_is_not_lost(state, monkeypatch):
    """(The exact moment of real concurrency): writers do not take the ledger lock (Node cannot flock). A real
    `record_unstarted` is injected **after the taker has read and before it touches the disk** (the moment it first
    deletes / rewrites a file): before the change, the shared jsonl was "read -> deleted / rewritten whole", wiping the
    just-appended line with it (the second take finds nothing); with one file per record, the taker deletes only the
    file it read and the new record waits for the next take. Expectations hand-written. Break: the taker goes back to
    "read the whole thing, then rewrite / delete the shared file", or deletes files in the directory it did not read
    (e.g. clearing the whole spool)."""
    from model_accounts._internal import atomicio
    assert RJ.record_unstarted("codex", "f1", "ENOENT", by="supervisor")
    fired = []

    def inject():
        if not fired:
            fired.append(1)
            assert RJ.record_unstarted("codex", "f2", "EAGAIN", by="supervisor")

    real_unlink, real_write = os.unlink, atomicio.write_text_atomic

    def unlink(path, *a, **k):
        inject()
        return real_unlink(path, *a, **k)

    def write(path, *a, **k):
        if str(path).startswith(str(state)) and "unstarted" in str(path) and not str(path).endswith(".json"):
            inject()                                                  # legacy shape: the moment of the whole-file rewrite (does not intercept a new record's own write)
        return real_write(path, *a, **k)

    monkeypatch.setattr(os, "unlink", unlink)
    monkeypatch.setattr(atomicio, "write_text_atomic", write)
    first = RJ.take_unstarted(["codex"])
    monkeypatch.setattr(os, "unlink", real_unlink)
    monkeypatch.setattr(atomicio, "write_text_atomic", real_write)
    second = RJ.take_unstarted(["codex"])
    assert fired == [1]
    assert sorted(r["fp"] for r in first + second) == ["f1", "f2"]
    assert RJ.take_unstarted(["codex"]) == []


def test_take_skips_half_written_records_and_sets_aside_unreadable_ones(state, capsys):
    """+ Rule 8: dot-prefixed temp names in the spool (half written) must not be read as records nor deleted (the writer
    is about to rename it); a `.json` file that cannot be read -> renamed aside (so it is not hit every tick) with a
    stderr message, never dropped silently. Expectations hand-written.
    Break: the taker reads the directory with `*` (reading half-written JSON) / deletes temp names / skips bad files
    silently or deletes them outright."""
    assert RJ.record_unstarted("codex", "ok1", "ENOENT")
    d = RJ.unstarted_dir()
    with open(os.path.join(d, ".0000000000001-1-x.json.1.tmp"), "w", encoding="utf-8") as fh:
        fh.write('{"account": "codex", "fp": "half')
    with open(os.path.join(d, "0000000000002-1-bad.json"), "w", encoding="utf-8") as fh:
        fh.write("{not json")
    with open(os.path.join(d, "0000000000003-1-noacct.json"), "w", encoding="utf-8") as fh:
        fh.write('{"fp": "x"}')
    got = RJ.take_unstarted(["codex"])
    assert [r["fp"] for r in got] == ["ok1"]
    assert sorted(os.listdir(d)) == [".0000000000001-1-x.json.1.tmp", "0000000000002-1-bad.json.bad",
                                     "0000000000003-1-noacct.json.bad"]
    err = capsys.readouterr().err
    assert "0000000000002-1-bad.json.bad" in err and "0000000000003-1-noacct.json.bad" in err


def test_take_still_drains_the_legacy_jsonl_from_supervisors_started_before_the_change(state):
    """Transition: Node supervisors started before the code change still append to the old
    `auth-rejected-unstarted.jsonl` -- the taker must still collect it (only these accounts' lines, others left as is)
    and merge it with the spool's record for the same account and copy. Expectations hand-written.
    Break: removing the legacy-shape branch (pending retries recorded by old supervisors are never re-run) / taking
    other accounts' lines."""
    os.makedirs(str(state), exist_ok=True)
    with open(RJ.unstarted_path(), "w", encoding="utf-8") as fh:
        fh.write(json.dumps({"at": 1, "account": "codex", "fp": "old", "why": "ENOENT", "by": "supervisor"}) + "\n")
        fh.write(json.dumps({"at": 2, "account": "codex_b", "fp": "t", "why": "ENOENT", "by": "supervisor"}) + "\n")
        fh.write(json.dumps({"at": 3, "account": "codex", "fp": "same", "why": "legacy", "by": "supervisor"}) + "\n")
    assert RJ.record_unstarted("codex", "same", "spool", by="python")
    got = {(r["fp"], r["why"]) for r in RJ.take_unstarted(["codex"])}
    assert got == {("old", "ENOENT"), ("same", "spool")}
    left = [json.loads(x) for x in open(RJ.unstarted_path(), encoding="utf-8").read().splitlines()]
    assert [(r["account"], r["fp"]) for r in left] == [("codex_b", "t")]


def test_pull_with_notify_reruns_the_unstarted_reports(state, monkeypatch):
    """Wiring: each machine's scheduled pull tick (`account-token codex pull --notify`) really calls the retry, passing
    this tick's account -> home map. Break: cmd_pull does not call `retry_unstarted` / calls it without --notify too
    (a manual pull would ssh to the refresher)."""
    from model_accounts import codexsync as Y, tokenstore as S
    monkeypatch.setattr(A, "switch_on", lambda *a, **k: True)
    monkeypatch.setattr(S, "cli_for", lambda *a, **k: None)
    monkeypatch.setattr(Y, "pull", lambda cli, accounts, **k: [])
    monkeypatch.setattr(C, "_accounts", lambda a: [("codex", "/h/codex"), ("codex_b", "/h/t")])
    monkeypatch.setattr(A, "recover", lambda *a, **k: [])
    seen = []
    monkeypatch.setattr(RJ, "retry_unstarted", lambda homes, notify: seen.append((homes, notify)) or [])
    assert C.main(["pull"]) == 0 and seen == []
    assert C.main(["pull", "--notify"]) == 0
    assert seen == [({"codex": "/h/codex", "codex_b": "/h/t"}, True)]


DETACH_PROBE = r'''import json, os, sys
with open(os.environ["DETACH_OUT"], "w") as fh:
    json.dump({"argv": sys.argv[1:], "sid": os.getsid(0), "ppid": os.getppid(), "cwd": os.getcwd()}, fh)
'''


def test_spawn_report_detaches_into_its_own_session_from_the_host_root(state, tmp_path, monkeypatch):
    """Review nits "the detach implementation has no test" + "spawn_report passes no cwd": really spawn once (the
    command is replaced by a small script that only records its own situation). Expected: returns True right away;
    the process has its own session (the caller's session ending cannot take it down), is not the caller's child
    (double fork), cwd = host repo root (the caller's cwd may be a deleted worktree); argv ends with the account +
    `--fp <fingerprint>`. Expectations hand-written / from this process's own os calls.
    Changes that turn it red: dropping the double fork (plain Popen) / dropping start_new_session / no cwd / no --fp."""
    from model_accounts import paths
    script = tmp_path / "probe.py"
    script.write_text(DETACH_PROBE, encoding="utf-8")
    out = tmp_path / "detached.json"
    monkeypatch.setenv("DETACH_OUT", str(out))
    monkeypatch.setattr(RJ, "rejected_command", lambda: [sys.executable, str(script), "codex", "rejected", "--account"])
    monkeypatch.chdir(tmp_path)
    assert RJ.spawn_report("codex", "f00d") is True
    deadline, got = time.time() + 20, None
    while got is None and time.time() < deadline:
        try:
            got = json.loads(out.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            time.sleep(0.05)
    assert got is not None, "the detached process did not run within 20s"
    assert got["argv"] == ["codex", "rejected", "--account", "codex", "--fp", "f00d"]
    assert got["sid"] != os.getsid(0) and got["ppid"] != os.getpid()
    assert os.path.realpath(got["cwd"]) == os.path.realpath(paths.host_root())
    assert not os.path.exists(RJ.unstarted_dir()) and not os.path.exists(RJ.unstarted_path())

def test_ask_refresher_routes_local_on_the_refresher_and_ssh_elsewhere(monkeypatch):
    """Break: the refresher itself goes through ssh / other machines bypass the host slot / the command drops the
    rejected copy's fingerprint / no outcome is treated as success. The non-refresher legs inject a **refusing stub**
    `run`: if the host criterion gets inverted this goes red on the spot, without really starting this repo's refresh CLI."""
    seen = {}
    no_local = lambda *a, **k: pytest.fail("not the refresher: must not start the refresh CLI locally")  # noqa: E731

    class P:
        returncode, stdout, stderr = 0, 'noise\n{"action": "refreshed", "rejected": "force"}\n', ""

    def run(argv, **kw):
        seen["local"] = argv
        return P()
    out = RJ.ask_refresher("codex", "abc", reported_by="server", machine="server", run=run,
                           fleet_run=lambda *a, **k: pytest.fail("the refresher itself must not go through ssh"))
    assert out["action"] == "refreshed" and out["via"] == "local"
    assert seen["local"][1].endswith(os.path.join("bin", "account-token"))
    assert seen["local"][2:] == ["codex", "refresh", "--account", "codex", "--rejected-fp", "abc",
                                 "--reported-by", "server", "--json", "--notify"]

    def fleet_run(machine, argv, *, timeout):
        seen["remote"] = (machine, argv)
        return {"rc": 0, "stdout": '{"action": "already_rotated"}\n', "stderr": "", "error": "", "routed": "ssh"}
    out = RJ.ask_refresher("codex", "abc", reported_by="rusty", machine="rusty", fleet_run=fleet_run, run=no_local)
    assert out["action"] == "already_rotated" and seen["remote"][0] == "server"
    assert seen["remote"][1][:3] == ["bin/account-token", "codex", "refresh"] and "abc" in seen["remote"][1]
    out = RJ.ask_refresher("codex", "abc", reported_by="rusty", machine="rusty", run=no_local,
                           fleet_run=lambda *a, **k: {"rc": None, "error": "cannot reach server"})
    assert out["action"] == "unreachable" and "cannot reach" in out["detail"]
    out = RJ.ask_refresher("codex", "abc", reported_by="rusty", machine="rusty", run=no_local,
                           fleet_run=lambda *a, **k: {"rc": 1, "stdout": "Traceback …", "stderr": "boom"})
    assert out["action"] == "unreachable"


# ══════════════════════════ Trigger point ══════════════════════════

def test_on_auth_failure_gates_before_spawning(state, tmp_path, monkeypatch):
    """Break: starting a report process with the switch off / for a self-logged-in account (a wasted process that also
    bothers the refresher)."""
    home = tmp_path / "h"
    write_managed(home, access("X"))
    boom = lambda *a: pytest.fail("must not spawn")  # noqa: E731
    monkeypatch.setattr(A, "switch_on", lambda *a, **k: False)
    assert RJ.on_auth_failure("codex", str(home), fp="f1", spawner=boom) == {"spawned": False, "why": "off"}
    monkeypatch.setattr(A, "switch_on", lambda *a, **k: True)
    with open(os.path.join(home, "auth.json"), "w") as f:
        json.dump({"auth_mode": "chatgpt", "tokens": {"access_token": access("L"), "refresh_token": "rt.x",
                                                      "account_id": "a"}}, f)
    assert RJ.on_auth_failure("codex", str(home), fp="f1", spawner=boom)["why"] == "unmanaged"
    fp = write_managed(home, access("Y"))
    # the caller did not pass "the copy used this time" -> do not report the on-disk copy read now (it may be a freshly
    # swapped-in good token)
    assert RJ.on_auth_failure("codex", str(home), fp="", spawner=boom)["why"] == "no_fp"
    got = []
    assert RJ.on_auth_failure("codex", str(home), fp="used-fp",
                              spawner=lambda a, f: got.append((a, f)) or True)["spawned"] is True
    assert got == [("codex", "used-fp")] and fp != "used-fp"


def test_reject_unreported_fix_is_a_forced_refresh_on_the_refresher():
    """Break: the fix for the "refresher not reached" alert regresses to "pull locally" (a pull cannot get anything
    new: the NAS holds exactly the rejected copy)."""
    fixes = A.fix_commands("codex_b", machine="rusty", kind="reject_unreported")
    assert fixes == [("bin/account-token codex refresh --force --account codex_b --notify", "server"),
                     ("bin/account-token codex login codex_b", "mac")]
    assert A.fix_commands("codex_b", machine="rusty")[0] == ("bin/account-token codex pull --account codex_b",
                                                                "rusty")
