# -*- coding: utf-8 -*-
"""model_accounts.plans -- which plan each account is on, how plans relate in size, and each model's official API
price list (design decisions D3 / D4, 2026-12-06).

Spec: `docs/design/pick-calibration.md` §2 (area `pick`). This module only records **facts + sources**; the decisions live
where they are used (`taskcost` conversions, `pool` deciding whether a key is paid):

- **Prices `PRICES`**: the standard-tier price (USD per million tokens) from each vendor's official pricing page; sources in
  `SOURCES`, transcription date in `FETCHED`. Reasoning tokens are billed at the output price (all three pricing pages say
  so). A task's tokens -> **API-equivalent USD** (`usd`) is the package-wide unit of "usage": different models and token
  kinds (input / output / cache read / cache write / reasoning) are folded into one number by their official relative
  prices, and subscription-window percentages are self-calibrated against it (`taskcost.rates`).
- **Plans `PLANS`**: vendors only publish **relative multiples** (Max = 5 x Pro; Ultra (formerly Max 20x) = 10 x Pro per
  week, with no 5-hour limit for verified accounts; Business is the same tier as Plus; Google AI Pro only says "high,
  generous quota").
  Do not invent numbers: no vendor publishes an exact token quota for a subscription => `published_tokens` is always None.
  `scale` = multiple relative to the vendor's first tier, None when no multiple is published; when a window's multiple
  differs from `scale` (or is not published for that window) -> write it in `scales[window]` (`scale_of(account, window)`
  checks that first).
- **Account plans `ACCOUNT_PLANS`**: measured facts win; every row carries evidence. If it cannot be measured, write
  `plan: None` + evidence + who should verify it (do not guess).
  Plan not registered / multiple unknown -> cross-account conversion treats them as "same plan" and says so in the
  estimate's basis (`taskcost.plan_factor`), never silently.

When prices or plans change: edit here + the `FETCHED` / evidence dates, then release (the pool holds the single source of
truth; callers do not copy it).
"""
from __future__ import annotations

import math
from typing import Dict, Mapping, Optional

#: Date the pricing and plan pages were transcribed (official pages read online; URLs in `SOURCES`). The `claude-ultra`
#: page was transcribed on 2026-12-06.
FETCHED = "2026-12-05"
#: Date the account owner reported the plans (the two Claude accounts: a setup-token cannot read the plan, so the owner
#: read it off the billing page).
OWNER_TOLD = "2026-12-05"
SOURCES: Dict[str, str] = {
    "anthropic-pricing": "https://platform.claude.com/docs/en/about-claude/pricing",
    "openai-pricing": "https://developers.openai.com/api/docs/pricing",
    "gemini-pricing": "https://ai.google.dev/gemini-api/docs/pricing",
    "claude-max": "https://support.claude.com/en/articles/11049741-what-is-the-max-plan",
    "claude-ultra": "https://support.claude.com/en/articles/17728952",
    "codex-pricing": "https://developers.openai.com/codex/pricing",
    "antigravity-plans": "https://antigravity.google/docs/plans",
}
#: Token kinds (the `usage` accepted by `finish` only recognises these keys; reasoning tokens use the output price).
TOKEN_KINDS = ("input", "output", "reasoning", "cache_read", "cache_write")
#: Model -> standard-tier price (USD per million tokens). Vendors without a separate `cache_write` price (OpenAI / Google
#: do not charge cache writes separately) use the input price.
PRICES: Dict[str, dict] = {
    # Anthropic pricing page, "Model pricing" table: Input / Output / 5m writes / 1h writes / Hits; cache_write uses 5m.
    "claude-opus-5-5": {"input": 4.0, "output": 20.0, "cache_write": 5.0, "cache_read": 0.20, "src": "anthropic-pricing"},
    "claude-sonnet-5-5": {"input": 2.0, "output": 10.0, "cache_write": 2.5, "cache_read": 0.10, "src": "anthropic-pricing"},
    "claude-fable-5-2": {"input": 8.0, "output": 40.0, "cache_write": 10.0, "cache_read": 0.20, "src": "anthropic-pricing"},
    # OpenAI pricing page, Standard tier, gpt-5.5 (< 272K context): Input / Cached input / Output.
    "gpt-5.5": {"input": 5.0, "output": 30.0, "cache_write": 5.0, "cache_read": 0.50, "src": "openai-pricing"},
    # Gemini API pricing page, Paid Tier: Input / Output (incl. thinking) / Context caching.
    "gemini-4-neon": {"input": 3.0, "output": 15.0, "cache_write": 3.0, "cache_read": 0.15, "src": "gemini-pricing"},
}
#: Plans. `scale` = multiple relative to the vendor's first tier (official wording in `quote`); `published_tokens` =
#: officially published token quota (none is published -> None).
PLANS: Dict[str, dict] = {
    "claude-pro": {"family": "claude", "scale": 1.0, "published_tokens": None, "src": "claude-max",
                   "quote": "Max plan page: Get five times the Pro plan's usage every five hours and every week"},
    "claude-max": {"family": "claude", "scale": 5.0, "published_tokens": None, "src": "claude-max",
                   "quote": "The Max plan includes five times the Pro plan's usage every five hours and every week ($100/month; "
                            "commonly called \"Max 5x\")"},
    # Formerly Max 20x: renamed Ultra in 2026-12, multiple changed to "10 x Pro per week, no 5-hour limit for verified
    # accounts" (not the 20 in the old name). No multiple is published for the 5-hour window (unverified accounts get a
    # "temporary limit") -> `scales["5h"] = None`: cross-account 5h conversion treats it as "multiple unknown" and says so.
    "claude-ultra": {"family": "claude", "scale": 10.0, "scales": {"7d": 10.0, "5h": None}, "published_tokens": None,
                     "src": "claude-ultra",
                     "quote": "What changed from Max 20x? The Max 20x plan is now called the Ultra plan. … Ultra includes 10 times "
                              "the Pro plan's usage every week and has no five-hour limit, for verified accounts ($200/month)"},
    "chatgpt-plus": {"family": "codex", "scale": 1.0, "published_tokens": None, "src": "codex-pricing",
                     "quote": "local messages per five-hour period for Plus and Standard Business: both columns identical per model (only message-count ranges)"},
    "chatgpt-business": {"family": "codex", "scale": 1.0, "published_tokens": None, "src": "codex-pricing",
                         "quote": "Same page: Standard Business is the same tier as Plus; chatgpt_plan_type=team in the id_token means "
                                  "Business (formerly Team)"},
    "google-ai-pro": {"family": "agy", "scale": None, "published_tokens": None, "src": "antigravity-plans",
                      "quote": "A high, generous quota, refreshed every five hours until the weekly limit is reached (no numbers published)"},
}
#: Account -> plan + evidence (no tokens/secrets in evidence; unmeasurable -> `plan: None` + who should verify).
ACCOUNT_PLANS: Dict[str, dict] = {
    "claude:claude": {"plan": "claude-ultra", "checked": OWNER_TOLD,
                      "evidence": "reported by the account owner on 2026-12-05 (billing page): Claude Max 20x "
                                  "(officially renamed Ultra; multiple per the `claude-ultra` page)"},
    "claude:claude_all": {"plan": "claude-max", "checked": OWNER_TOLD,
                          "evidence": "reported by the account owner on 2026-12-05 (billing page): Claude Max 5x "
                                      "(= Max on the official page, 5 x Pro)"},
    "codex:codex": {"plan": "chatgpt-business", "checked": FETCHED,
                    "evidence": "id_token claim chatgpt_plan_type=team in local ~/.codex/auth.json (claims only, no token)"},
    "codex:codex_a": {"plan": "chatgpt-business", "checked": FETCHED,
                         "evidence": "id_token claim chatgpt_plan_type=team in local ~/.codex_a/auth.json"},
    "codex:codex_b": {"plan": "chatgpt-business", "checked": FETCHED,
                         "evidence": "id_token claim chatgpt_plan_type=team in local ~/.codex_b/auth.json"},
    "agy:google": {"plan": "google-ai-pro", "checked": FETCHED,
                   "evidence": "task brief of 2026-12-06: \"agy is on Google AI Pro\""},
}


def plan_of(account: str) -> Optional[str]:
    """Account id -> plan id (not registered / not measurable -> None)."""
    row = ACCOUNT_PLANS.get(str(account or ""))
    return row.get("plan") if row else None


def plan_scale(plan: Optional[str], window: Optional[str] = None) -> Optional[float]:
    """Plan -> multiple relative to the vendor's first tier. If a window is given (`7d` / `5h@gemini`: the part before `@`)
    and the plan has its own `scales[window]` -> use that cell (None there = no official multiple for that window -> None).
    Unknown plan / not published -> None. Pure function."""
    meta = PLANS.get(plan or "") or {}
    scales = meta.get("scales") or {}
    base = str(window or "").split("@", 1)[0]
    v = scales[base] if window and base in scales else meta.get("scale")
    return float(v) if isinstance(v, (int, float)) and not isinstance(v, bool) else None


def scale_of(account: str, window: Optional[str] = None) -> Optional[float]:
    """Account -> its plan's multiple relative to the vendor's first tier (`plan_scale`; unknown plan / no official
    multiple -> None)."""
    p = plan_of(account)
    return plan_scale(p, window) if p else None


def tokens_of(usage: Optional[Mapping]) -> Dict[str, float]:
    """Caller-supplied token usage -> keep only non-negative numbers under `TOKEN_KINDS` (any other key -> ValueError: never
    silently swallow a misspelled key)."""
    if usage is not None and not isinstance(usage, Mapping):
        raise ValueError("token usage must be an object (keys %s)" % ", ".join(TOKEN_KINDS))
    out: Dict[str, float] = {}
    for k, v in (usage or {}).items():
        if k not in TOKEN_KINDS:      # never echo the caller's key / value in errors (rule 9: who knows what the typo holds)
            raise ValueError("token usage has an unknown key (known: %s)" % ", ".join(TOKEN_KINDS))
        if isinstance(v, bool) or not isinstance(v, (int, float)) or not math.isfinite(v) or v < 0:
            raise ValueError("token usage %s is not a non-negative finite number" % k)
        out[k] = float(v)
    return out


def usd(model: str, tokens: Optional[Mapping]) -> Optional[float]:
    """A set of tokens -> API-equivalent USD at this model's official prices (price not registered / no tokens -> None).
    Pure function."""
    p = PRICES.get(str(model or ""))
    if not p or not tokens:
        return None
    total = 0.0
    for k, v in tokens.items():
        if k not in TOKEN_KINDS or isinstance(v, bool) or not isinstance(v, (int, float)):
            continue
        rate = p["output"] if k == "reasoning" else p[k]
        total += float(v) * float(rate) / 1e6
    return round(total, 6)


def table() -> dict:
    """The whole registry (for `model-accounts task plans`; facts and sources only, no credentials)."""
    return {"fetched": FETCHED, "sources": dict(SOURCES), "prices": {k: dict(v) for k, v in PRICES.items()},
            "plans": {k: dict(v) for k, v in PLANS.items()},
            "accounts": {k: dict(v) for k, v in ACCOUNT_PLANS.items()}}
