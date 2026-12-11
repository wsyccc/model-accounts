# -*- coding: utf-8 -*-
"""Cloudflare 403 block page ≠ auth failure (`ratelimit.CLOUDFLARE_RE` / `sessionstate.classify_record`;
pitfall card `docs/pitfalls/failover/cloudflare-403-is-not-auth-failure.md`; criterion moved from Gideon `dev/quota.py`).

Expected values are hand-written; no network. Each test states which production change would turn it red (Break: …).
"""
from __future__ import annotations

import os
import sys

_REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
for _p in (os.path.join(_REPO, "src"), os.path.join(_REPO, "tests")):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from model_accounts import ratelimit as RL  # noqa: E402
from model_accounts import sessionstate as S  # noqa: E402

CF_PAGE = ("Failed to authenticate. API Error: 403 <!DOCTYPE html><title>Attention Required! | Cloudflare</title>"
           " Sorry, you have been blocked. Cloudflare Ray ID: 8f00aa11bb22cc33")


def test_cloudflare_block_page_is_transient_not_auth_failure():
    # Break: the block page is treated as bad credentials (cool down a good account + alert the owner to log in again) / not
    # treated as transient (retry on the same account).
    assert RL.is_cloudflare_block(CF_PAGE)
    assert RL.is_auth_failure(CF_PAGE) is False
    assert RL.is_transient_overload(CF_PAGE) is True
    assert RL.is_auth_failure("Failed to authenticate. API Error: 401 OAuth token has expired") is True


def test_transcript_api_error_with_cloudflare_is_transient_and_tagged():
    # Break: a 403 block page in the transcript is classified as AUTH / detail has no greppable marker.
    rec = {"type": "assistant", "isApiErrorMessage": True, "error": "authentication_failed", "apiErrorStatus": 403,
           "timestamp": "2026-12-05T10:00:00Z",
           "message": {"content": [{"type": "text", "text": "API Error: 403 cf-ray 8f00aa11bb22cc33-HKG"}]}}
    st = S.classify_record(rec)
    assert st.state == S.TRANSIENT and "cf-ray" in st.detail
    rec2 = dict(rec, message={"content": [{"type": "text", "text": "API Error: 403"}]}, error="Just a moment...")
    st2 = S.classify_record(rec2)
    assert st2.state == S.TRANSIENT and st2.detail.startswith(RL.CLOUDFLARE_TAG)


def test_weak_cloudflare_marker_needs_a_real_403():
    # Break (review): a 403 embedded in a hex id / a response the caller says is a 401 is treated as a Cloudflare block just
    # because it carries a cf-ray (real auth failures would never alert).
    hexid = "Failed to authenticate. API Error: 401 request req_0a403bc cf-ray: 8f00a403bb22cc33-HKG"
    assert RL.is_cloudflare_block(hexid) is False
    assert RL.is_cloudflare_block("API Error: 403 cf-ray: 8f00aa11bb22cc33-HKG") is True
    assert RL.is_cloudflare_block("API Error: 403 cf-ray: 8f00aa11bb22cc33-HKG", status=401) is False
    assert RL.is_cloudflare_block("cf-ray: 8f00aa11bb22cc33-HKG", status=403) is True
