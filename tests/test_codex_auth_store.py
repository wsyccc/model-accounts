# -*- coding: utf-8 -*-
"""codex auth single source of truth = the NAS (package 34): adversarial tests for criteria / pull-and-write /
the single refresh point / codex_auto integration.

Design doc docs/design/codex-auth-store.md. Never connects to the NAS or touches the real ~/.codex*: the NAS is an
injected fake store, codex is a fake app-server script, and CODEX_HOME / state dirs all live in tmp. Tokens are always
fake values (shaped like JWT / rt.).
"""
from __future__ import annotations

import base64
import datetime
import json
import os
import stat
import sys
import time

import pytest

_REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
_LIB = os.path.join(_REPO, "src")
if _LIB not in sys.path:
    sys.path.insert(0, _LIB)

from model_accounts import codexauth as A  # noqa: E402
from model_accounts import codexcli as C  # noqa: E402
from model_accounts import codexrefresh as R  # noqa: E402
from model_accounts import codexsync as Y  # noqa: E402
from model_accounts import token as T  # noqa: E402
from model_accounts import tokenstore as S  # noqa: E402

NOW = 1_800_000_000.0
DAY = 86400.0


def jwt(**claims) -> str:
    def b(d):
        return base64.urlsafe_b64encode(json.dumps(d).encode()).rstrip(b"=").decode()
    return "%s.%s.sig" % (b({"alg": "none"}), b(claims))


def access(tag: str, left_s: float, now: float = NOW) -> str:
    return jwt(iat=int(now - 100), exp=int(now + left_s), tag=tag)


def fields(tag: str, left_s: float = 10 * DAY, rt: str = "rt.aaaaaaaaaaaaaaaaaaaa-1", now: float = NOW) -> dict:
    return {"id_token": jwt(email="owner@example.com", iat=int(now)), "access_token": access(tag, left_s, now),
            "refresh_token": rt, "account_id": "acct-1", "last_refresh": "2026-10-12T00:00:00Z"}


def write(home, doc):
    os.makedirs(home, exist_ok=True)
    with open(os.path.join(home, "auth.json"), "w", encoding="utf-8") as f:
        json.dump(doc, f)


# ───────────────────────── Criteria ─────────────────────────
def test_access_only_file_is_usable_only_while_its_access_token_is_alive(tmp_path):
    """Break: the criterion regresses to "does auth.json exist" -> an expired managed copy is treated as usable -> red."""
    f = fields("A", left_s=2 * DAY)
    proj = A.client_projection(id_token=f["id_token"], access_token=f["access_token"], account_id="acct-1")
    write(str(tmp_path / "h"), proj)
    assert A.check(str(tmp_path / "h"), now=NOW).kind == A.KIND_ACCESS_ONLY
    assert A.check(str(tmp_path / "h"), now=NOW).ok
    later = NOW + 2 * DAY - 60          # 60 s left < MIN_USABLE_LEFT_S
    v = A.check(str(tmp_path / "h"), now=later)
    assert (v.ok, v.kind) == (False, A.KIND_EXPIRED)


def test_classify_keys_on_auth_mode_not_on_whether_a_refresh_token_is_present():
    """codex decides whether to refresh by mode only (measured E2): even with a stray refresh_token in the
    chatgptAuthTokens mode it is judged as the managed copy (by access time left)."""
    f = fields("A", left_s=-10)
    doc = {"auth_mode": A.MODE_ACCESS_ONLY, "tokens": dict(f)}
    assert A.classify(doc, now=NOW).kind == A.KIND_EXPIRED
    login = {"auth_mode": A.MODE_LOGIN, "tokens": dict(f)}
    v = A.classify(login, now=NOW)
    assert (v.ok, v.kind) == (True, A.KIND_LOGIN) and v.refresh_fp == T.fingerprint(f["refresh_token"])
    assert A.classify({}, now=NOW).kind == A.KIND_OTHER_MODE and A.classify({}, now=NOW).ok
    assert A.classify({"auth_mode": A.MODE_ACCESS_ONLY, "tokens": {"access_token": f["access_token"]}},
                      now=NOW).kind == A.KIND_BAD_SHAPE


def test_projection_never_carries_a_refresh_token_and_writer_refuses_one(tmp_path):
    """Break: the projection / disk write lets a refresh_token through anywhere -> clients can refresh again -> mutual kick-outs return -> red."""
    f = fields("A")
    proj = A.client_projection(id_token=f["id_token"], access_token=f["access_token"], account_id="acct-1")
    assert proj["tokens"]["refresh_token"] == "" and proj["auth_mode"] == "chatgptAuthTokens"
    home = str(tmp_path / "x")
    p = Y.write_auth_file(home, proj)
    assert stat.S_IMODE(os.stat(p).st_mode) == 0o600
    with pytest.raises(ValueError):
        Y.write_auth_file(home, A.full_bundle(**f))
    bad = dict(proj, tokens=dict(proj["tokens"], refresh_token="rt.leak"))
    with pytest.raises(ValueError):
        Y.write_auth_file(home, bad)


def test_projection_last_refresh_is_never_null():
    """Measured on real accounts 2026-10-12: same access_token, `last_refresh: null` in the managed mode -> codex 0.162.0
    always 401s; a timestamp works. Break: the projection writes an empty last_refresh as null -> red."""
    a = access("A", DAY)
    proj = A.client_projection(id_token="x", access_token=a, account_id="acct-1", last_refresh="")
    assert proj["last_refresh"] == "2027-01-15T07:58:20.000000Z"       # = the access_token's iat (NOW - 100; NOW = 2027-01-15 08:00:00Z)
    assert A.client_projection(id_token="x", access_token="not-a-jwt", account_id="a", now=NOW)["last_refresh"] \
        == "2027-01-15T08:00:00.000000Z"
    keep = A.client_projection(id_token="x", access_token=a, account_id="a", last_refresh="2026-10-12T04:44:37Z")
    assert keep["last_refresh"] == "2026-10-12T04:44:37Z"


def test_needs_refresh_window():
    assert not A.needs_refresh(NOW + 7 * DAY, now=NOW)
    assert A.needs_refresh(NOW + 5 * DAY, now=NOW)
    assert A.needs_refresh(None, now=NOW)


# ───────────────────────── Pull ─────────────────────────
def _row(account, f, rev=1):
    """Shape of a NAS row (access_exp is the json text of a PG timestamptz)."""
    exp = datetime.datetime.fromtimestamp(A.jwt_exp(f["access_token"]), datetime.timezone.utc).isoformat()
    return {"account": account, "id_token": f["id_token"], "access_token": f["access_token"],
            "account_id": f["account_id"], "last_refresh": f["last_refresh"], "rev": rev,
            "access_fp": T.fingerprint(f["access_token"]), "access_exp": exp}


def test_pull_replaces_a_local_login_with_the_store_projection_and_is_idempotent(tmp_path):
    """Break: the pull does not replace a local login / writes a refresh_token -> red."""
    home = str(tmp_path / ".codex_a")
    write(home, A.full_bundle(**fields("LOCAL", rt="rt.localloginlocallogin-1")))
    f = fields("STORE")
    rows = [_row("codex_a", f)]
    plan = Y.pull(None, accounts=[("codex_a", home)], now=NOW, fetch=lambda c: rows)
    assert plan[0]["action"] == Y.ACT_WRITE and plan[0]["written"], plan
    doc = json.load(open(os.path.join(home, "auth.json")))
    assert doc["auth_mode"] == "chatgptAuthTokens" and doc["tokens"]["refresh_token"] == ""
    assert doc["tokens"]["access_token"] == f["access_token"]
    again = Y.pull(None, accounts=[("codex_a", home)], now=NOW, fetch=lambda c: rows)
    assert again[0]["action"] == Y.ACT_SAME and not again[0]["written"]


def test_pull_never_overwrites_a_working_local_file_with_an_expired_store_copy(tmp_path):
    """NAS copy expired (refresher stalled) while the local copy is still alive -> remote_stale, no write. Break: removing
    this exception -> the local copy is replaced by a dead one -> red."""
    home = str(tmp_path / ".codex")
    live = fields("LIVE", left_s=3 * DAY)
    write(home, A.client_projection(id_token=live["id_token"], access_token=live["access_token"], account_id="acct-1"))
    dead = fields("DEAD", left_s=-DAY)
    plan = Y.pull(None, accounts=[("codex", home)], now=NOW, fetch=lambda c: [_row("codex", dead)])
    assert plan[0]["action"] == Y.ACT_REMOTE_STALE and not plan[0]["written"]
    assert json.load(open(os.path.join(home, "auth.json")))["tokens"]["access_token"] == live["access_token"]
    errs = C.pull_alerts(plan, machine="rusty", now=NOW)
    assert [e.kind for e in errs] == ["remote_stale"] and "account-token codex login codex" in errs[0].render()


def test_pull_alerts_expiring_and_missing():
    plan = [{"account": "codex", "action": Y.ACT_SAME, "local_kind": A.KIND_ACCESS_ONLY, "local_left_s": 2 * DAY},
            {"account": "codex_a", "action": Y.ACT_SAME, "local_kind": A.KIND_ACCESS_ONLY, "local_left_s": 8 * DAY},
            {"account": "codex_b", "action": Y.ACT_MISSING_REMOTE, "local_kind": A.KIND_LOGIN, "local_left_s": None},
            {"account": "x", "action": Y.ACT_MISSING_REMOTE, "local_kind": A.KIND_MISSING, "local_left_s": None}]
    got = {e.account: e.kind for e in C.pull_alerts(plan, machine="mac", now=NOW)}
    assert got == {"codex": "expiring", "x": "pull_missing"}, got


# ───────────────────────── Refresh: pure criteria ─────────────────────────
def test_judge_trusts_only_the_rotated_file_not_the_rpc_answer():
    """Break: switching to "did the rpc error" -> "rpc errored but already rotated" is judged a failure and the rotated
    refresh_token is lost -> red; "rpc fine but file unchanged" is judged a success -> red."""
    before = fields("A")
    rotated = A.full_bundle(**fields("B", rt="rt.bbbbbbbbbbbbbbbbbbbb-2"))
    st, _, new = R.judge(before, rotated, {"error": "workspace routing discovery unauthorized (401)"}, "")
    assert st == R.STATE_OK and new["refresh_token"] == "rt.bbbbbbbbbbbbbbbbbbbb-2"
    same = A.full_bundle(**before)
    st2, _, new2 = R.judge(before, same, {"result": {"account": {"type": "chatgpt"}}}, "")
    assert st2 == R.STATE_TRANSIENT and new2 is None


def test_judge_classifies_codex_refresh_rejections_as_auth_failed():
    before = fields("A")
    same = A.full_bundle(**before)
    err = ('\x1b[31mERROR\x1b[0m codex_login::auth::manager: Failed to refresh token status=400 Bad Request '
           'detail=TokenErrorDetail { error_code: Some("refresh_token_reused"), .. }')
    assert R.judge(before, same, {"result": {"account": None, "requiresOpenaiAuth": True}}, err)[0] == R.STATE_AUTH_FAILED
    assert R.judge(before, same, {"error": "app-server did not answer account/read"}, err)[0] == R.STATE_AUTH_FAILED
    assert R.judge(before, same, {"error": "x"}, "Failed to refresh token status=401 Unauthorized")[0] == R.STATE_AUTH_FAILED
    assert R.judge(before, same, {"error": "connection reset"}, "")[0] == R.STATE_TRANSIENT


def test_recovery_action():
    base = fields("A")
    pend = {"base_rev": 4, "base_refresh_fp": T.fingerprint(base["refresh_token"]),
            "base_access_fp": T.fingerprint(base["access_token"])}
    rotated = fields("B", rt="rt.bbbbbbbbbbbbbbbbbbbb-2")
    assert R.recovery_action(pend, None, 4) == "clear"
    assert R.recovery_action(pend, base, 4) == "clear"
    assert R.recovery_action(pend, rotated, 4) == "push"
    assert R.recovery_action(pend, rotated, 5) == "discard"


# ───────────────────────── Refresh: full flow for one account (fake store + fake driver) ─────────────────────────
class FakeStore:
    def __init__(self, f, rev=3, lease_ok=True, cas_raises=False):
        self.f, self.rev, self.lease_ok, self.cas_raises = dict(f), rev, lease_ok, cas_raises
        self.calls = []

    def access_exp_epoch(self, row):
        return A.jwt_exp(self.f["access_token"])

    def meta(self):
        return {"account": "codex", "rev": self.rev, "lease_by": ""}

    def fetch_meta(self, cli):
        return [self.meta()]

    def claim_lease(self, cli, account, rev, *, machine):
        self.calls.append(("claim", rev))
        return self.lease_ok and rev == self.rev

    def fetch_full(self, cli, account):
        self.calls.append(("full",))
        return dict(self.f, account=account, rev=self.rev)

    def cas_refreshed(self, cli, account, base_rev, new, *, machine, updated_by="refresh"):
        self.calls.append(("cas", base_rev, updated_by))
        if self.cas_raises:
            raise S.StoreError("Unreachable: NAS unreachable", "unreachable")
        if base_rev != self.rev:
            return None
        self.f, self.rev = dict(new), self.rev + 1
        return {"rev": self.rev}

    def record_refresh(self, cli, account, rev, state, detail, *, machine):
        self.calls.append(("record", state))
        return True

    @staticmethod
    def scrub(text):
        from model_accounts import codexstore as CS
        return CS.scrub(text)


def rotating_driver(new_rt="rt.cccccccccccccccccccc-3", tag="C"):
    def drive(home):
        doc = json.load(open(os.path.join(home, "auth.json")))
        doc["tokens"]["refresh_token"] = new_rt
        doc["tokens"]["access_token"] = access(tag, 10 * DAY)
        with open(os.path.join(home, "auth.json"), "w") as fh:
            json.dump(doc, fh)
        return {"result": {"account": {"type": "chatgpt"}}}, ""
    drive.calls = 0
    return drive


@pytest.fixture
def state(tmp_path, monkeypatch):
    monkeypatch.setenv("CODEX_AUTO_STATE_DIR", str(tmp_path / "state"))
    return tmp_path / "state"


def test_fresh_store_copy_is_not_touched(state):
    st = FakeStore(fields("A", left_s=9 * DAY))
    called = []
    out = R.refresh_one(None, st.meta(), machine="server", now=NOW, store=st,
                        driver=lambda h: called.append(h) or ({}, ""))
    assert out["action"] == "fresh" and not called and st.calls == []


def test_no_lease_means_the_refresh_token_is_never_used(state):
    """Break: refreshing without the lease -> two places use the same refresh_token at once (mutual kick-out) -> red."""
    st = FakeStore(fields("A", left_s=DAY), lease_ok=False)
    called = []
    out = R.refresh_one(None, st.meta(), machine="server", now=NOW, store=st,
                        driver=lambda h: called.append(h) or ({}, ""))
    assert out["action"] == "lease_busy" and not called
    assert ("full",) not in st.calls


def test_rotation_is_written_back_with_cas_and_the_private_copy_is_wiped(state):
    st = FakeStore(fields("A", left_s=DAY))
    out = R.refresh_one(None, st.meta(), machine="server", now=NOW, store=st, driver=rotating_driver())
    assert out["action"] == "refreshed", out
    assert st.f["refresh_token"] == "rt.cccccccccccccccccccc-3" and ("cas", 3, "refresh") in st.calls
    d = R.account_dir("codex")
    assert not os.path.exists(os.path.join(d, "auth.json")) and not os.path.exists(os.path.join(d, "pending.json"))


def test_write_back_failure_keeps_the_rotated_token_and_next_run_pushes_it(state):
    """Break: deleting the local copy when the write-back fails -> the only rotated refresh_token is lost (the NAS one is already revoked) -> red."""
    st = FakeStore(fields("A", left_s=DAY), cas_raises=True)
    with pytest.raises(S.StoreError):
        R.refresh_one(None, st.meta(), machine="server", now=NOW, store=st, driver=rotating_driver())
    d = R.account_dir("codex")
    assert os.path.exists(os.path.join(d, "pending.json"))
    assert stat.S_IMODE(os.stat(os.path.join(d, "auth.json")).st_mode) == 0o600
    st.cas_raises = False
    never = []
    out = R.refresh_one(None, st.meta(), machine="server", now=NOW, store=st,
                        driver=lambda h: never.append(h) or ({}, ""))
    assert out["action"] == "recovered" and not never, out
    assert st.f["refresh_token"] == "rt.cccccccccccccccccccc-3" and ("cas", 3, "recover") in st.calls


def test_rejected_refresh_records_auth_failed_and_alerts_with_login_fix(state):
    st = FakeStore(fields("A", left_s=DAY))

    def reused(home):
        return ({"result": {"account": None, "requiresOpenaiAuth": True}},
                'Failed to refresh token status=400 detail=TokenErrorDetail { error_code: Some("refresh_token_reused") }')
    out = R.refresh_one(None, st.meta(), machine="server", now=NOW, store=st, driver=reused)
    assert out["state"] == R.STATE_AUTH_FAILED and ("record", R.STATE_AUTH_FAILED) in st.calls
    errs = R.alerts_for([out], machine="server")
    assert len(errs) == 1 and errs[0].store_dead
    text = errs[0].render()
    assert "server" in text and "codex" in text and "bin/account-token codex login codex" in text
    assert "codex pull" not in text      # the NAS copy is dead: pulling is useless, only login is offered


def test_write_back_failure_in_refresh_all_is_reported_with_the_real_remaining_time(state):
    """A write-back failure (self-heals: next tick's recover) must not DM immediately just because "time left is unknown"."""
    st = FakeStore(fields("A", left_s=5.9 * DAY), cas_raises=True)
    res = R.refresh_all(None, accounts=["codex"], machine="server", now=NOW, store=st, driver=rotating_driver())
    assert res[0]["action"] == "error" and 5.8 * DAY < res[0]["left_s"] < 6 * DAY, res
    assert "rt." not in res[0]["detail"] or "rt.<redacted>" in res[0]["detail"]
    assert R.alerts_for(res, machine="server") == []


def test_login_from_home_uploads_and_swaps_this_machine_to_the_projection(monkeypatch, tmp_path):
    monkeypatch.setenv(A.ENV_SWITCH, "on")
    live = tmp_path / ".codex_a"
    write(str(live), A.full_bundle(**fields("OLD", rt="rt.oldoldoldoldoldoldold-1")))
    monkeypatch.setenv("CODEX_AUTO_ACCOUNTS", "codex_a=%s" % live)
    fresh = tmp_path / "fresh-login"
    f = fields("NEW", rt="rt.newnewnewnewnewnewnew-1")
    write(str(fresh), A.full_bundle(**f))
    from model_accounts import codexstore as CS
    from model_accounts import identity as ID
    # This locks the upload / projection-swap mechanism; the fixture email is the fake owner@example.com -- an empty
    # prescribed-email table = no identity check ("logged into another account is refused" is locked by
    # tests/test_phone_reauth.py::test_codex_login_refuses_wrong_identity)
    monkeypatch.setattr(ID, "EXPECTED", {})
    monkeypatch.setattr(S, "cli_for", lambda *a, **k: "cli")
    monkeypatch.setattr(CS, "fetch_meta", lambda cli: [{"account": "codex_a", "email": "owner@example.com"}])
    put = []
    monkeypatch.setattr(CS, "put_login", lambda cli, acct, flds, machine: put.append((acct, flds)) or {"rev": 2})
    assert C.main(["login", "codex_a", "--from-home", str(fresh)]) == 0
    assert put == [("codex_a", f)]
    doc = json.load(open(live / "auth.json"))
    assert doc["auth_mode"] == A.MODE_ACCESS_ONLY and doc["tokens"]["refresh_token"] == ""
    assert doc["tokens"]["access_token"] == f["access_token"]
    assert json.load(open(fresh / "auth.json"))["tokens"]["refresh_token"] == ""   # the refresh_token in the source dir is stripped too
    write(str(fresh), A.full_bundle(**f))
    # wrong account (email differs from the one on the NAS) -> refused
    monkeypatch.setattr(CS, "fetch_meta", lambda cli: [{"account": "codex_a", "email": "someone-else@example.com"}])
    put.clear()
    assert C.main(["login", "codex_a", "--from-home", str(fresh)]) == 3 and put == []


def test_transient_failure_alerts_only_when_close_to_expiry():
    far = {"account": "codex", "action": "failed", "state": R.STATE_TRANSIENT, "left_s": 5.5 * DAY, "detail": "x"}
    near = dict(far, left_s=4 * DAY)
    assert R.alerts_for([far], machine="server") == []
    assert [e.kind for e in R.alerts_for([near], machine="server")] == ["refresh_transient"]


# ───────────────────────── Refresh: real stdio driver + fake codex app-server ─────────────────────────
FAKE_APP_SERVER = r'''#!%(py)s
import json, os, sys, time
mode = os.environ.get("FAKE_MODE", "rotate")
home = os.environ["CODEX_HOME"]
for line in sys.stdin:
    m = json.loads(line)
    if m.get("method") == "initialize":
        print(json.dumps({"id": m["id"], "result": {"userAgent": "fake"}}), flush=True)
    elif m.get("method") == "account/read":
        assert m["params"] == {"refreshToken": True}
        if mode == "hang":
            time.sleep(60)
        if mode == "rotate":
            p = os.path.join(home, "auth.json")
            d = json.load(open(p))
            d["tokens"]["refresh_token"] = "rt.dddddddddddddddddddd-4"
            json.dump(d, open(p, "w"))
            print(json.dumps({"method": "account/updated", "params": {}}), flush=True)
            print(json.dumps({"id": m["id"], "result": {"account": {"type": "chatgpt"}}}), flush=True)
        else:
            sys.stderr.write('ERROR Failed to refresh token status=400 detail=TokenErrorDetail '
                             '{ error_code: Some("refresh_token_reused") }\n')
            sys.stderr.flush()
            print(json.dumps({"id": m["id"], "result": {"account": None, "requiresOpenaiAuth": True}}), flush=True)
'''


@pytest.fixture
def fake_codex(tmp_path, monkeypatch):
    p = tmp_path / "fake-codex"
    p.write_text(FAKE_APP_SERVER % {"py": sys.executable}, encoding="utf-8")
    p.chmod(0o755)
    monkeypatch.setenv("CODEX_AUTO_CODEX_BIN", str(p))
    return p


def test_stdio_driver_against_fake_app_server(state, fake_codex, monkeypatch):
    """Really goes through `drive_app_server` (spawn, JSON-RPC exchange, shutdown) + judge."""
    st = FakeStore(fields("A", left_s=DAY))
    monkeypatch.setenv("FAKE_MODE", "rotate")
    out = R.refresh_one(None, st.meta(), machine="server", now=NOW, store=st)
    assert out["action"] == "refreshed" and st.f["refresh_token"] == "rt.dddddddddddddddddddd-4", out
    st2 = FakeStore(fields("A", left_s=DAY))
    monkeypatch.setenv("FAKE_MODE", "reused")
    out2 = R.refresh_one(None, st2.meta(), machine="server", now=NOW, store=st2)
    assert out2["state"] == R.STATE_AUTH_FAILED, out2


def test_stdio_driver_times_out_instead_of_hanging(tmp_path, fake_codex, monkeypatch):
    monkeypatch.setenv("FAKE_MODE", "hang")
    home = tmp_path / "h"
    home.mkdir()
    write(str(home), A.full_bundle(**fields("A")))
    t0 = time.monotonic()
    rpc, _ = R.drive_app_server(str(home), timeout=3)
    assert "error" in rpc and time.monotonic() - t0 < 15


# ───────────────────────── CLI gates ─────────────────────────
def test_refresh_refuses_to_run_off_the_refresher_machine(monkeypatch, capsys):
    """Break: removing the host gate -> two machines both refresh -> red."""
    monkeypatch.setenv(A.ENV_SWITCH, "on")
    monkeypatch.setattr(T, "_machine", lambda: "rusty")
    touched = []
    monkeypatch.setattr(S, "cli_for", lambda *a, **k: touched.append(1))
    assert C.main(["refresh"]) == 2 and not touched
    assert "--any-host" in capsys.readouterr().err


def test_switch_off_is_zero_action(monkeypatch):
    monkeypatch.setenv(A.ENV_SWITCH, "off")
    monkeypatch.setattr(S, "cli_for", lambda *a, **k: (_ for _ in ()).throw(AssertionError("must not connect to the DB")))
    assert C.main(["pull"]) == 0 and C.main(["refresh"]) == 0


def test_login_from_a_live_account_home_is_refused(monkeypatch, tmp_path, capsys):
    """--from-home pointing at an account dir in use = that machine would still refresh with the same refresh_token -> mutual kick-out."""
    monkeypatch.setenv(A.ENV_SWITCH, "on")
    home = tmp_path / ".codex"
    write(str(home), A.full_bundle(**fields("A")))
    monkeypatch.setenv("CODEX_AUTO_ACCOUNTS", "codex=%s" % home)
    monkeypatch.setattr(S, "cli_for", lambda *a, **k: object())
    from model_accounts import codexstore as CS
    monkeypatch.setattr(CS, "fetch_meta", lambda cli: [])
    put = []
    monkeypatch.setattr(CS, "put_login", lambda *a, **k: put.append(a))
    assert C.main(["login", "codex", "--from-home", str(home)]) == 3 and not put


# ───────────────────────── codex_auto integration ─────────────────────────
def test_codexauto_skips_an_expired_store_copy(tmp_path):
    """Break: `Account.logged_in` regresses to "does the file exist" -> an expired managed copy is picked -> guaranteed 401 -> red."""
    from model_accounts import codexauto
    f = fields("A", left_s=-DAY, now=time.time())
    home = str(tmp_path / "h")
    write(home, A.client_projection(id_token=f["id_token"], access_token=f["access_token"], account_id="acct-1"))
    assert codexauto.Account("codex", home).logged_in is False
    g = fields("B", left_s=DAY, now=time.time())
    write(home, A.client_projection(id_token=g["id_token"], access_token=g["access_token"], account_id="acct-1"))
    assert codexauto.Account("codex", home).logged_in is True


def test_ensure_local_pulls_only_stale_accounts_and_alerts_the_rest(tmp_path, monkeypatch):
    monkeypatch.setenv(A.ENV_SWITCH, "on")
    now = time.time()
    good, bad = str(tmp_path / "good"), str(tmp_path / "bad")
    f = fields("G", left_s=8 * DAY, now=now)
    write(good, A.client_projection(id_token=f["id_token"], access_token=f["access_token"], account_id="acct-1"))
    pulled, alerted = [], []
    monkeypatch.setattr(S, "cli_for", lambda *a, **k: "cli")
    monkeypatch.setattr(Y, "pull", lambda cli, accounts, now=None, **k: pulled.append([a for a, _ in accounts]) or [])
    monkeypatch.setattr(A, "alert", lambda err, **k: alerted.append((err.account, err.kind)))
    C.ensure_local([("codex", good), ("codex_a", bad)], now=now)
    assert pulled == [["codex_a"]] and alerted == [("codex_a", A.KIND_MISSING)]


def test_ensure_local_is_zero_action_with_switch_off(tmp_path, monkeypatch):
    monkeypatch.setenv(A.ENV_SWITCH, "off")
    monkeypatch.setattr(Y, "pull", lambda *a, **k: (_ for _ in ()).throw(AssertionError("must not pull")))
    C.ensure_local([("codex", str(tmp_path / "none"))])
