# -*- coding: utf-8 -*-
"""model_accounts.identity -- which login account each pool account is **required** to use (decided 2026-10-05) + the check predicate (pure function).

Why: on 2026-10-05 rusty's `codex` account turned out to be logged in as alex.personal@example.com (= the same person as codex_a) => on rusty,
switching codex -> codex_a switched back to the same quota, and **nothing showed it**. Check the email once after login before writing to the NAS; wrong logins are rejected.

Used by: `codexcli.store_login` (before writing a codex login to the NAS), `reauth` (phone re-authorization wrap-up / the "identity correct?" column of the per-machine status table).
Do not copy this email table anywhere else -- changing a login account = change it here (after the decision is made).
"""
from __future__ import annotations

from typing import Dict, Optional, Tuple

#: (tool, account) -> required login email. Unregistered accounts = not checked (undecidable; neither treated as a match nor as a mismatch).
EXPECTED: Dict[Tuple[str, str], str] = {
    ("codex", "codex"): "alex@acme.example",
    ("codex", "codex_a"): "alex.personal@example.com",
    ("codex", "codex_b"): "sam@example.com",
    ("claude", "claude"): "alex@example.com",
    ("claude", "claude_all"): "alex@acme.example",
}


def expected(tool: str, account: str) -> str:
    """The required email; unregistered -> `""`."""
    return EXPECTED.get((str(tool or ""), str(account or "")), "")


def verdict(tool: str, account: str, email: str) -> Tuple[Optional[bool], str]:
    """Is the login identity correct -> `(True|False|None, one sentence)`. None = undecidable (no required email registered / login email unreadable).

    Comparison is case-insensitive and trims whitespace (email domains are case-insensitive anyway; in practice providers ignore case in the local part too)."""
    want = expected(tool, account)
    got = str(email or "").strip()
    if not want:
        return None, "account %s has no required login email registered (model_accounts.identity.EXPECTED); not checked" % account
    if not got:
        return None, "could not read this login's email, cannot check (required: %s)" % want
    if got.lower() == want.lower():
        return True, "login identity correct (%s)" % got
    return False, "logged in as %s, but account %s must log in with %s" % (got, account, want)
