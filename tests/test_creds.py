# -*- coding: utf-8 -*-
"""The account pool's credential layer (`src/model_accounts/creds.py`; spec `docs/design/claude-token.md` §6).

Reads of the two source-of-truth tables (`tokenstore.fetch` / `codexstore.fetch_client`) are replaced by fakes returning hand-written rows; the copy goes to `tmp_path`; no DB.
Each test states which production change turns it red (Break: ...).
"""
from __future__ import annotations

import json
import os
import stat
import sys

_REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
for _p in (os.path.join(_REPO, "src"), os.path.join(_REPO, "tests")):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from model_accounts import codexstore as CS  # noqa: E402
from model_accounts import creds as CR  # noqa: E402
from model_accounts import token as T  # noqa: E402
from model_accounts import tokenstore as S  # noqa: E402

NOW = 1_900_000_000.0
TOK = "sk-ant-oat01-" + "Cc3" * 20
ACC = "eyJhbGciOiJub25lIn0." + "Dd4" * 20
RT = "rt." + "Ee5" * 20


def _rows():
    claude = [{"account": "claude", "token": TOK, "fingerprint": T.fingerprint(TOK), "check_state": "ok", "rev": 3},
              {"account": "claude_all", "token": TOK + "x", "fingerprint": T.fingerprint(TOK), "rev": 1}]
    codex = [{"account": "codex_a", "access_token": ACC, "account_id": "acct-1", "access_exp": NOW + 3600,
              "refresh_token": RT, "id_token": "id." + "Ff6" * 10}]
    return claude, codex


def test_parse_rows_drops_fingerprint_mismatch_and_never_keeps_refresh_token():
    # Break: corrupt rows with mismatched fingerprints are accepted (running with a bad token) / codex rows carry refresh_token into the local copy (would burn the refresh machine's copy).
    c, x = _rows()
    out = CR.parse_rows(c, x)
    assert list(out["claude"]) == ["claude"] and out["claude"]["claude"]["fp"] == T.fingerprint(TOK)
    assert "refresh_token" not in out["codex"]["codex_a"] and RT not in json.dumps(out)


def test_get_caches_0600_and_falls_back_to_copy_with_note_when_store_unreachable(tmp_path, monkeypatch):
    # Break: the copy is not 0600 / hits the DB within the TTL / raises when unreachable (callers' account picking crashes) or fails silently.
    c, x = _rows()
    calls = []
    monkeypatch.setattr(S, "fetch", lambda cli, with_token=False: (calls.append(1), c)[1])
    monkeypatch.setattr(CS, "fetch_client", lambda cli: x)
    clock = [NOW]
    cr = CR.Creds(path=str(tmp_path / "creds.json"), cli_factory=object, now=lambda: clock[0])
    assert cr.claude_tokens() == {"claude": TOK}
    assert stat.S_IMODE(os.stat(cr.path).st_mode) == 0o600
    clock[0] += 60
    cr.get()
    assert len(calls) == 1
    clock[0] += CR.CACHE_TTL_S + 1

    def boom(cli, with_token=False):
        raise RuntimeError("connect failed password=" + TOK)
    monkeypatch.setattr(S, "fetch", boom)
    assert cr.claude_tokens() == {"claude": TOK}
    assert "NAS store unreachable" in cr.note and TOK not in cr.note


def test_codex_row_is_checked_against_the_real_access_fp_column():
    # Break (review): checks a nonexistent `fingerprint` column (codexstore's column is access_fp) -> corrupt rows with mismatched fingerprints are accepted.
    c, x = _rows()
    bad = [dict(x[0], access_fp=T.fingerprint(ACC + "z"))]
    assert CR.parse_rows(c, bad)["codex"] == {}
    good = [dict(x[0], access_fp=T.fingerprint(ACC))]
    assert list(CR.parse_rows(c, good)["codex"]) == ["codex_a"]
