# -*- coding: utf-8 -*-
"""model_accounts.credguide -- the **step-by-step Lark guide** for the owner when a credential is about to expire / has expired (added 2026-10-25;
spec `docs/design/cred-expiry-guide.md`).

> Requirement: the owner renews credentials personally with a script; when expiry is detected, send a guide on Lark explaining what to run and where to paste the key.

Three credentials (all stored on the NAS, distributed to every machine automatically after renewal): Claude setup-token (`account-token mint` / `put`), codex accounts (`account-token codex login`),
Figma read-only token (`figmax token put`). Every guide has the same six sections (`SECTIONS`): which credential / which machine detected it / where to get a new one / which command on which machine /
where to paste / what happens after pasting. **The owner renews personally; no browser-automated renewal**.

Callers: `authalert.notify(..., guide=...)` (the single auth-alert outlet) -- once the throttle lets it through, the alert still goes to Bark, and **the guide is sent as a separate Lark DM**
(`guide` of `authalert.deliver`). Each of the three alert sites attaches a guide only for "the kinds the owner must renew" (claude health check judged invalid / token missing when starting an agent,
the codex kinds that need re-login, Figma token problems and imminent expiry); "cannot query / cannot reach the NAS" kinds get none (renewing would not fix them; their text gives troubleshooting commands instead).

This module only assembles text (pure functions, command lines injected via `paste_line`; do not start processes / send messages here). The single source of truth for the commands is each CLI
(`bin/account-token`, `bin/figmax`); this only references their entry names; locked by `tests/test_credguide.py` (every command in a guide must be a real verb).
"""
from __future__ import annotations

from typing import Callable, List, Optional, Sequence

KIND_CLAUDE = "claude"     # Claude setup-token
KIND_CODEX = "codex"       # codex account (ChatGPT login)
KIND_FIGMA = "figma"       # Figma read-only personal token
KINDS = (KIND_CLAUDE, KIND_CODEX, KIND_FIGMA)

#: Titles of the six sections (order = output order; locked to appear section by section).
SECTIONS = ("Which credential", "Detected on", "Where to get a new one", "Which command on which machine", "Where to paste", "What happens after pasting")

#: Which machine does the browser-authorization step (the one at the owner's hand; same rule as `authalert`'s fix commands).
BROWSER_MACHINE = "mac"

#: Renewal commands (entry name = the real CLI verb; `{acct}` is filled with the account name).
CMD_CLAUDE_MINT = "bin/account-token mint {acct}"
CMD_CLAUDE_PUT = "bin/account-token put {acct}"
CMD_CODEX_LOGIN = "bin/account-token codex login {acct}"
CMD_CODEX_LOGIN_DEVICE = "bin/account-token codex login {acct} --device-auth"


def _title(kind: str, accounts: Sequence[str]) -> str:
    names = " / ".join(a for a in accounts if a)
    return {KIND_CLAUDE: "Claude setup-token", KIND_CODEX: "codex account", KIND_FIGMA: "Figma read-only token"}[kind] + (
        " (account %s)" % names if names else "")


def guide(kind: str, *, accounts: Sequence[str] = (), machine: str, state: str, paste_line: Callable[..., str],
          expected_email: Callable[[str, str], str] = lambda tool, acct: "", figma_steps: Sequence[str] = (),
          figma_cmd: str = "") -> str:
    """-> one Lark markdown guide (pure function).

    `accounts`: accounts to renew (claude / codex; not used for figma). `machine`: which machine detected it. `state`: one-sentence status ("credential invalid", "expires within 7 days" ...).
    `paste_line(cmd, on=machine)`: a directly pasteable command line (`authalert.paste_line`, with `cd <that machine's repo root> &&`).
    `expected_email(tool, account)`: the required login account (`model_accounts.identity.expected`; empty if unregistered).
    `figma_steps` / `figma_cmd`: the steps to generate a Figma token and the command to store it (source of truth in `figmax.creds`, passed in by the caller; do not copy them here)."""
    if kind not in KINDS:
        raise ValueError("unknown credential %r (only %s)" % (kind, " / ".join(KINDS)))
    accts = [a for a in accounts if a]
    if kind in (KIND_CLAUDE, KIND_CODEX) and not accts:
        raise ValueError("the %s guide needs account names" % kind)
    lines: List[str] = ["📋 **Step-by-step guide · %s**" % _title(kind, accts)]

    def sec(i: int, body: str) -> None:
        lines.append("%d) **%s**: %s" % (i + 1, SECTIONS[i], body))

    sec(0, "%s -- %s" % (_title(kind, accts), state or "needs renewal"))
    sec(1, "%s (found during its daily health check / when starting an agent; other machines are most likely affected too -- there is only one copy of the credential, on the NAS)" % (machine or "unknown machine"))
    if kind == KIND_CLAUDE:
        who = ", ".join("account %s uses %s" % (a, expected_email("claude", a)) if expected_email("claude", a) else "account %s" % a
                       for a in accts)
        sec(2, "No need to look anything up on the web: the command below starts `claude setup-token`, which opens a browser for you to authorize (the Anthropic account for %s); "
               "after authorizing, the terminal prints a long token." % who)
        sec(3, "One per account (opens a browser to authorize, so run it on %s):" % BROWSER_MACHINE)
        for a in accts:
            lines.append("   " + paste_line(CMD_CLAUDE_MINT.format(acct=a), on=BROWSER_MACHINE))
        sec(4, "Same terminal -- when it prompts for the token, paste it and press Enter (no echo; seeing nothing is normal). "
               "If you already have a token (generated elsewhere), use `%s` instead and paste it when prompted." % CMD_CLAUDE_PUT.format(acct=accts[0]))
    elif kind == KIND_CODEX:
        who = ", ".join("account %s uses %s" % (a, expected_email("codex", a)) if expected_email("codex", a) else "account %s" % a
                       for a in accts)
        sec(2, "No need to look anything up on the web: the command below starts `codex login`; log in with the ChatGPT account in the browser (%s; a wrong account is rejected and nothing is written)." % who)
        sec(3, "One per account (opens a browser to log in, so run it on %s):" % BROWSER_MACHINE)
        for a in accts:
            lines.append("   " + paste_line(CMD_CODEX_LOGIN.format(acct=a), on=BROWSER_MACHINE))
        sec(4, "No pasting needed -- after the browser login it returns to the terminal automatically. If the browser cannot return to the terminal (remote / no GUI), use `%s` instead "
               "and paste the code the terminal prints into the web page it gives." % CMD_CODEX_LOGIN_DEVICE.format(acct=accts[0]))
    else:
        sec(2, "Generate a new personal token on the Figma website:")
        lines.extend("   " + s for s in figma_steps)
        sec(3, paste_line(figma_cmd, on=BROWSER_MACHINE) if figma_cmd else "(see `bin/figmax token --help` for the command that stores the token)")
        sec(4, "When prompted, paste the token starting with `figd_` from the Figma page and press Enter (no echo). If the expiry chosen on the generation page is not 90 days, "
               "change the 90 in the command to that number of days.")
    if kind == KIND_CODEX:
        sec(5, "It first **verifies the login email** (wrong account is rejected, not a single byte written); only if it matches is this login **written to the NAS** -- the other machines pull "
               "the managed copy automatically on their next tick (no need to log in on every machine), after which the refresh machine renews it. Once fixed, this alert closes itself (and one \"recovered\" push follows).")
    else:
        sec(5, "It first runs an **automatic health check** (one real API call); only if that passes does it write locally + **write it to the NAS** -- the other machines pull it automatically on their next tick, no need to repeat on every machine; "
               "if the check fails it says why on the spot and writes nothing. Once fixed, this alert closes itself (recovery after the replacement pushes one more \"recovered\" message).")
    return "\n".join(lines)


def claude_guide(accounts: Sequence[str], *, machine: str, state: str) -> str:
    """Guide for the Claude setup-token (wired to the real `paste_line` / required accounts). Never raises: cannot assemble -> empty string (the alert is still sent, just without a guide)."""
    try:
        from model_accounts import authalert as AA, identity as ID  # noqa: PLC0415
        return guide(KIND_CLAUDE, accounts=accounts, machine=machine, state=state, paste_line=AA.paste_line,
                     expected_email=ID.expected)
    except Exception:  # noqa: BLE001
        return ""


def codex_guide(accounts: Sequence[str], *, machine: str, state: str) -> str:
    try:
        from model_accounts import authalert as AA, identity as ID  # noqa: PLC0415
        return guide(KIND_CODEX, accounts=accounts, machine=machine, state=state, paste_line=AA.paste_line,
                     expected_email=ID.expected)
    except Exception:  # noqa: BLE001
        return ""


def figma_guide(*, machine: str, state: str, steps: Sequence[str], cmd: str,
                paste_line: Optional[Callable[..., str]] = None) -> str:
    try:
        if paste_line is None:
            from model_accounts import authalert as AA  # noqa: PLC0415
            paste_line = AA.paste_line
        return guide(KIND_FIGMA, machine=machine, state=state, paste_line=paste_line, figma_steps=steps, figma_cmd=cmd)
    except Exception:  # noqa: BLE001
        return ""
