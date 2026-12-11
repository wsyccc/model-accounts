"""Unit tests for parsing the reset instant from rate-limit banners -- `model_accounts.ratelimit.parse_reset_instant` (in the
dev-harness era it was called via `pod_watcher._parse_rate_limit_reset`).

Why this is the highest-value test: it decides "after hitting a usage-window limit, when do we retry". Getting it wrong →
either busy-retrying and burning quota, or idling for a whole day. am/pm, the 12 o'clock boundary and time zones in banner
text are all handled here. Time determinism: the function uses `datetime.now(...)` internally, so the returned UTC instant is
**converted back to the source zone** to assert the "wall-clock hour:minute" (independent of the date), then the semantics.

Step 1 of the move (2026-11-30) only moved **the parsing half** (design model-accounts.md §10.1); the tests for the clamping /
backoff in `_rate_limit_wait_until` and "pod_watcher delegates instead of copying" test the watcher and stay in dev-harness.
"""
from __future__ import annotations

import os
import sys
from datetime import datetime, timedelta, timezone

_REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
_SRC = os.path.join(_REPO_ROOT, "src")
if _SRC not in sys.path:
    sys.path.insert(0, _SRC)

try:
    import pytest  # noqa: E402
except ModuleNotFoundError:
    pytest = None  # type: ignore[assignment]

from model_accounts import ratelimit as RL  # noqa: E402

try:
    from zoneinfo import ZoneInfo

    _HAVE_ZONEINFO = True
except Exception:  # pragma: no cover - zoneinfo always exists (3.9+); just in case
    _HAVE_ZONEINFO = False

_VAN = "America/Los_Angeles"


def _wallclock_hm(dt_utc: datetime, tzname: str):
    """Convert a UTC instant to tzname and return (hour, minute). Independent of the test date → deterministic assertions."""
    return (dt_utc.astimezone(ZoneInfo(tzname)).hour, dt_utc.astimezone(ZoneInfo(tzname)).minute)


# --------------------------------------------------------------------------- #
# _parse_rate_limit_reset -- am/pm conversion, the 12 o'clock boundary, time zones, parse failures
# --------------------------------------------------------------------------- #
def test_parse_typical_banner_with_tz():
    """Typical banner: resets 4pm (America/Los_Angeles) → 16:00 **today** on the source zone's wall clock.

    Note (2026-08-12, decision B): **no longer rolls to tomorrow**, so this can no longer assert "must be after now" -- that
      was exactly the removed line `target += timedelta(days=1)`. Handling passed vs. not-yet-passed is now the job of
      `_rate_limit_wait_until` (see the backoff tests).
    """
    txt = "You've hit your session limit · resets 4pm (America/Los_Angeles)"
    r = RL.parse_reset_instant(txt)
    assert r is not None
    assert r.tzinfo is not None  # returns a tz-aware UTC instant
    assert _wallclock_hm(r, _VAN) == (16, 0)
    # Note: the date must be **today in the source zone** (goes red if the day roll comes back): 16:00 within now±1 day, same calendar day.
    assert r.astimezone(ZoneInfo(_VAN)).date() == datetime.now(ZoneInfo(_VAN)).date(), \
        "the parsed instant must not roll to another date"


def test_elapsed_reset_time_does_not_roll_to_tomorrow():
    """Load-bearing (the core): when the banner's instant has **already passed**, never roll to tomorrow.

    Mutation anchor: add back the line `if target <= now_tz: target += 1 day` in `_parse_rate_limit_reset` and this goes red
    immediately (the result jumps to tomorrow → 10-20+ hours from now).
    Build a wall-clock time that "has definitely passed": the whole hour **1 hour before now** in the source zone.
    """
    now_van = datetime.now(ZoneInfo(_VAN))
    # "today 00:00" is always <= now; the earlier whole hour (now-1h) is also today when hour>=1.
    hh = now_van.hour - 1 if now_van.hour >= 1 else 0
    r = RL.parse_reset_instant("resets %d:00 (America/Los_Angeles)" % hh)
    assert r is not None
    ahead_s = (r - datetime.now(timezone.utc)).total_seconds()
    assert ahead_s <= 60, f"a passed reset instant must stay in the past (actually {ahead_s / 3600:.2f}h ahead = day roll is back)"


def test_parse_with_minutes():
    """resets 4:30pm → 16:30 (minutes are parsed too; 12h→24h conversion is correct)."""
    r = RL.parse_reset_instant("resets 4:30pm (America/Los_Angeles)")
    assert r is not None
    assert _wallclock_hm(r, _VAN) == (16, 30)


def test_parse_12am_boundary():
    """12am boundary: must be midnight (0:00), not 12:00."""
    r = RL.parse_reset_instant("resets 12am (America/Los_Angeles)")
    assert r is not None
    assert _wallclock_hm(r, _VAN) == (0, 0)


def test_parse_12pm_boundary():
    """12pm boundary: must be noon (12:00), not +12 → 24/0."""
    r = RL.parse_reset_instant("resets 12pm (America/Los_Angeles)")
    assert r is not None
    assert _wallclock_hm(r, _VAN) == (12, 0)


def test_parse_am_normal():
    """9am → 09:00 (am and not 12: hour unchanged)."""
    r = RL.parse_reset_instant("resets 9am (America/Los_Angeles)")
    assert r is not None
    assert _wallclock_hm(r, _VAN) == (9, 0)


def _local_hm(dt_utc: datetime, tzname: str):
    """Convert a UTC instant to the `tzname` zone and return (hour, minute). The tzname here is set into `TZ` **by the test
    itself**, so the expected value is not derived from the code under test."""
    return _wallclock_hm(dt_utc, tzname)


def test_parse_24h_no_ampm(monkeypatch):
    """resets 16 (no am/pm) → read as 24h, **local** 16:00 (hour taken as-is, no +12)."""
    monkeypatch.setenv("TZ", "Asia/Shanghai")
    r = RL.parse_reset_instant("resets 16")
    assert r is not None
    assert _local_hm(r, "Asia/Shanghai") == (16, 0)


def test_parse_without_tz_is_read_in_the_local_zone_not_utc(monkeypatch):
    """Load-bearing (the core of the 2026-08-21 fix): a banner **without a time zone** → read in **the machine's local zone**,
    ⛔ not UTC.

    claude prints the banner **on this machine**, so the time is the local wall clock (samples in the `accounts/ratelimit.py`
    docstring: all ≈700 lines with a zone are the machine's own zone; the zone-less form comes from Anthropic's official docs).
    The old implementation read it as UTC, so under PDT `resets 4pm` became "15 hours ahead" → clamped to a full 6-hour wasted
    wait by the 6h cap, and the direction of the error drifts with local time -- that is how the full suite suddenly went red
    on 2026-08-21.

    This lock is **independent of the test machine's real zone**: `TZ` is set by this test, checking two very different zones;
    regressing to UTC reads the Shanghai case as 08:00 and the Kolkata case as 21:30 → red immediately.
    """
    for tzname in ("Asia/Shanghai", "Asia/Kolkata"):
        monkeypatch.setenv("TZ", tzname)
        r = RL.parse_reset_instant("You've hit your session limit · resets 4pm")
        assert r is not None
        assert _local_hm(r, tzname) == (16, 0), \
            "zone-less banner under %s was read as %s (regressed to UTC?)" % (tzname, r)


def test_parse_case_insensitive(monkeypatch):
    """Case-insensitive: 'Reset 4PM' still parses (re.IGNORECASE), and PM converts to 16 (local wall clock)."""
    monkeypatch.setenv("TZ", "Asia/Shanghai")
    r = RL.parse_reset_instant("Reset 4PM")
    assert r is not None
    assert _local_hm(r, "Asia/Shanghai") == (16, 0)


def test_parse_unknown_timezone_falls_back_to_local(monkeypatch):
    """Unknown zone name → the ZoneInfo error is swallowed → fall back to **the machine's local zone** (no crash, not None,
    not UTC).

    The direction is deliberate: the banner is printed locally, so when the zone name is unrecognized "the local zone" is
    always closer to the truth than UTC.
    """
    monkeypatch.setenv("TZ", "Asia/Shanghai")
    r = RL.parse_reset_instant("resets 4pm (Not/A_Real_Zone)")
    assert r is not None
    assert _local_hm(r, "Asia/Shanghai") == (16, 0)


def test_parse_none_on_empty():
    """Empty string → None."""
    assert RL.parse_reset_instant("") is None
    assert RL.parse_reset_instant(None) is None


def test_parse_none_when_no_time():
    """Contains 'session limit' but no time → None (nothing to parse)."""
    assert RL.parse_reset_instant("session limit reached but no time given") is None


def test_parse_none_when_word_between_resets_and_number():
    """Actual behavior: the regex requires the number right after resets\\s+; 'resets at 4pm' has 'at' in between → no
    match → None.

    (If you consider this a bug, see the NOTE at the end of the file; this asserts the **actual behavior**, no fudging.)
    """
    assert RL.parse_reset_instant("resets at 4pm") is None


def test_parse_invalid_hour_returns_none():
    """99pm: .replace(hour=...) raises ValueError, swallowed by except → None (no crash)."""
    assert RL.parse_reset_instant("resets 99pm") is None


# --------------------------------------------------------------------------- #
# Frozen clock × five time zones: expected values are **all hand-computed literals**, completely independent of the test
# machine's zone / time
#
# ⚠ The tests above all use "now" as the reference -- they prove "the time is read correctly", but not "it is also read
#   correctly **in other zones / at other times**". This bug survived until 2026-08-21 precisely because **no lock ever ran
#   under a non-local zone**: run in the local morning, the UTC misreading happened to land in the past (correct); run in the
#   local evening, it landed in the future (wrong).
#   So this section **injects** both `now` and "the local zone", and every expected value is hand-computed (⛔ never compute
#   expected values with the code under test).
# --------------------------------------------------------------------------- #
#: (local zone, frozen now (UTC), banner, expected UTC instant, what this row specifically guards)
_FROZEN_ROWS = (
    ("UTC", "2026-08-21T12:00:00+00:00", "resets 4pm",
     "2026-08-21T16:00:00+00:00", "the machine is on UTC: old and new implementations agree here; kept as a control"),
    ("America/Los_Angeles", "2026-08-21T12:00:00+00:00", "resets 4pm",
     "2026-08-21T23:00:00+00:00", "PDT (-7) local 05:00 → 16:00 local = 23:00Z; reading as UTC gives 16:00Z"),
    ("Asia/Shanghai", "2026-08-21T12:00:00+00:00", "resets 4pm",
     "2026-08-21T08:00:00+00:00", "+8 local 20:00 → 16:00 local **passed 4 hours ago**; reading as UTC makes it 4 hours in the future"),
    ("Asia/Kolkata", "2026-08-21T12:00:00+00:00", "resets 4pm",
     "2026-08-21T10:30:00+00:00", "half-hour offset: a whole-hour zone table cannot produce this row"),
    ("Pacific/Chatham", "2026-08-21T12:00:00+00:00", "resets 4pm",
     "2026-08-22T03:15:00+00:00", "+12:45 and **already the next day locally**: proves \"today\" is counted in that zone, not in UTC"),
    ("America/Los_Angeles", "2026-08-22T05:00:00+00:00", "resets 11pm",
     "2026-08-22T06:00:00+00:00", "UTC has rolled over, local is still yesterday: date crossing in the other direction"),
    ("Asia/Shanghai", "2026-08-21T23:59:00+00:00", "resets 12am",
     "2026-08-21T16:00:00+00:00", "12am = 00:00 local today (not 12:00), and necessarily in the past"),
    ("Asia/Shanghai", "2026-08-21T12:00:00+00:00",
     "You've hit your session limit · resets 7pm (America/Los_Angeles)",
     "2026-08-22T02:00:00+00:00", "note: the banner's own zone **beats** the local zone: reading it as local gives 11:00Z"),
    ("Asia/Shanghai", "2026-08-21T12:00:00+00:00", "resets 1pm (UTC)",
     "2026-08-21T13:00:00+00:00", "note: the (UTC) form exists in real samples: \"always local\" would read this as 05:00Z"),
    ("Asia/Kolkata", "2026-08-21T12:00:00+00:00", "resets 4pm (Not/A_Real_Zone)",
     "2026-08-21T10:30:00+00:00", "unrecognized zone name → fall back to **local**, not to UTC"),
)


def test_frozen_clock_across_timezones():
    """Load-bearing: inject now + the local zone, compare each row against a **hand-computed UTC instant**.

    Regressing to UTC interpretation → rows 2/3/4/5/6/7/10 go red; ignoring the banner's own zone → row 8 goes red;
    always treating the banner's zone as local → row 9 goes red.
    """
    from model_accounts import ratelimit as RL

    for tzname, now_iso, banner, want_iso, why in _FROZEN_ROWS:
        got = RL.parse_reset_instant(banner, now=datetime.fromisoformat(now_iso),
                                     tz=ZoneInfo(tzname))
        assert got is not None, "unparseable: %s / %s" % (tzname, banner)
        assert got == datetime.fromisoformat(want_iso), \
            "[%s] %s @%s → %s, expected %s (%s)" % (tzname, banner, now_iso, got, want_iso, why)


def test_a_naive_now_is_refused_instead_of_silently_shifting_a_whole_timezone():
    """A naive `now=` must fail immediately -- silently interpreting it as local is off by a whole zone while looking plausible."""
    from model_accounts import ratelimit as RL

    try:
        RL.parse_reset_instant("resets 4pm", now=datetime(2026, 8, 21, 12, 0))
    except ValueError:
        return
    raise AssertionError("a naive now was silently accepted -- it would be read as local, off by a whole time zone")


def test_local_tz_follows_the_machine_and_the_TZ_env(monkeypatch):
    """One check for each source of `local_tz()`: the `TZ` env var / the machine's `/etc/localtime`.

    ⚠ The second check's expected value comes from **the OS itself** (`datetime.now().astimezone()`), not from the code under
      test; on a machine really running on UTC it discriminates poorly (both sides are 0), so the first check (injected TZ)
      is the main lock.
    """
    from model_accounts import ratelimit as RL

    monkeypatch.setenv("TZ", "Asia/Kolkata")
    assert RL.local_tz().utcoffset(datetime(2026, 8, 21, 12, 0)) == timedelta(hours=5, minutes=30)
    monkeypatch.setenv("TZ", ":Asia/Shanghai")          # `TZ=:Area/City` is also valid
    assert RL.local_tz().utcoffset(datetime(2026, 8, 21, 12, 0)) == timedelta(hours=8)
    monkeypatch.setenv("TZ", "Not/A_Real_Zone")         # unrecognized → fall back to "the current offset", no crash
    assert RL.local_tz().utcoffset(datetime.now()) is not None


# --------------------------------------------------------------------------- #
# **Date forms** of the weekly-quota banner (2026-08-21)
#
# The problem: `RESET_RE` required a digit right after `resets` ⇒ `resets Aug 11 at 6am` / `resets Mon 12:00am`
#     were never recognized ⇒ fell back to the 30 min default with the backoff counter **left untouched** ⇒ a weekly quota
#     that takes days to reset was retried every 30 minutes.
# Every expected value below is **hand-computed** (offsets from IANA rules, weekdays from `date -j`), independent of the code
# under test; `now` and the local zone are both injected, **completely independent** of the test machine's clock / zone.
# --------------------------------------------------------------------------- #

#: (local zone, frozen now, banner, hand-computed UTC expectation, what this row specifically guards)
_DATED_ROWS = (
    ("America/Los_Angeles", "2026-08-07T12:00:00+00:00",
     "You've hit your weekly limit · resets Aug 11 at 6am (America/Los_Angeles)",
     "2026-08-11T13:00:00+00:00", "the most common form in the samples (199 lines): month+day+at+time+zone"),
    ("America/Los_Angeles", "2026-08-07T12:00:00+00:00",
     "You've hit your weekly limit · resets Aug 11, 1pm (UTC)",
     "2026-08-11T13:00:00+00:00", "comma-separated + (UTC): same instant, a different parsing path"),
    ("Asia/Shanghai", "2026-08-07T12:00:00+00:00",
     "You've hit your weekly limit · resets Aug 8 at 6pm (America/Los_Angeles)",
     "2026-08-09T01:00:00+00:00", "note: with a date, the banner's own zone still **beats** local (reading as local gives 08-08T10:00Z)"),
    ("Asia/Kolkata", "2026-08-07T12:00:00+00:00",
     "You've hit your weekly limit · resets Aug 16 at 4pm",
     "2026-08-16T10:30:00+00:00", "note: dated but **no zone** → local (regressing to UTC gives 16:00Z)"),
    ("UTC", "2027-01-01T02:00:00+00:00", "resets Dec 31 at 11pm (UTC)",
     "2026-12-31T23:00:00+00:00", "note: year crossing **backwards**: no year in the banner; trying only now's year gives 2027-12-31"),
    ("UTC", "2026-12-31T20:00:00+00:00", "resets Jan 2 at 6am (UTC)",
     "2027-01-02T06:00:00+00:00", "note: year crossing **forwards**: trying only now's year gives 2026-01-02 (364 days back)"),
    ("Asia/Shanghai", "2026-08-07T12:00:00+00:00",
     "You've hit your weekly limit · resets Mon 12:00am",
     "2026-08-09T16:00:00+00:00", "weekday form: local Fri 20:00 → nearest Monday = local 08-10 00:00 (+8)"),
    ("UTC", "2026-08-10T12:00:00+00:00", "resets Mon 12:00am",
     "2026-08-10T00:00:00+00:00",
     "note: today is Monday and the time has passed → **take the one just passed** (\"always future\" would give 08-17)"),
    ("UTC", "2026-08-12T18:00:00+00:00", "resets Mon 12:00am",
     "2026-08-10T00:00:00+00:00",
     "note: Wednesday → last Monday (2.75 days ago) is closer than next Monday (4.25 days ahead): without the `base-7d` candidate it gives 08-17"),
)


def test_dated_and_weekday_banners_across_frozen_clocks():
    """Load-bearing: the three date forms of the weekly-quota banner × frozen clocks × hand-computed UTC expectations.

    ⛔ Do not remove the date part of `RESET_RE` again -- that was exactly the bug (everything returned None).
    """
    from model_accounts import ratelimit as RL

    for tzname, now_iso, banner, want_iso, why in _DATED_ROWS:
        got = RL.parse_reset_instant(banner, now=datetime.fromisoformat(now_iso),
                                     tz=ZoneInfo(tzname))
        assert got is not None, "unparseable (this is exactly the bug): %s / %s" % (tzname, banner)
        assert got == datetime.fromisoformat(want_iso), \
            "[%s] %s @%s → %s, expected %s (%s)" % (tzname, banner, now_iso, got, want_iso, why)


#: **Real-machine samples** (mac `~/.pm2/logs` + `~/Library/Logs` + `~/.claude/projects`, raw text captured 2026-08-21).
#: Copied verbatim, not invented; expected values are still hand-computed (now frozen at 2026-08-07T12:00Z, local zone pinned
#: to Los Angeles).
#: How they were captured: `grep -rhoE "You'?ve hit your (session|weekly|…) limit[^A-Za-z0-9]{0,4}(resets|Limit resets)…"`.
_CORPUS_ROWS = (
    ("You've hit your weekly limit · resets Aug 11 at 6am (America/Los_Angeles)", "2026-08-11T13:00:00+00:00"),
    ("You've hit your weekly limit · resets Aug 4 at 6am (America/Los_Angeles)", "2026-08-04T13:00:00+00:00"),
    ("You've hit your weekly limit · resets Jul 28 at 6am (America/Los_Angeles)", "2026-07-28T13:00:00+00:00"),
    ("You've hit your weekly limit · resets Aug 11, 1pm (UTC)", "2026-08-11T13:00:00+00:00"),
    ("You've hit your weekly limit · resets Aug 16 at 4pm (America/Los_Angeles)", "2026-08-16T23:00:00+00:00"),
    ("You've hit your weekly limit · resets Aug 18 at 6am (America/Los_Angeles)", "2026-08-18T13:00:00+00:00"),
    ("You've hit your weekly limit · resets Mon 12:00am", "2026-08-10T07:00:00+00:00"),
    ("You've hit your session limit · resets Jun 28 at 12:59am (America/Los_Angeles)", "2026-06-28T07:59:00+00:00"),
    ("You've hit your session limit · resets Aug 16 at 8:59pm (America/Los_Angeles)", "2026-08-17T03:59:00+00:00"),
    # ↓ old forms (no date) -- locked as well: this change **must not** affect them
    ("You've hit your weekly limit · resets 6am (America/Los_Angeles)", "2026-08-07T13:00:00+00:00"),
    ("You've hit your session limit · resets 4pm (America/Los_Angeles)", "2026-08-07T23:00:00+00:00"),
    ("You've hit your session limit · resets 3:45pm", "2026-08-07T22:45:00+00:00"),
    ("You've hit your session limit · resets 12:30pm (America/Los_Angeles)", "2026-08-07T19:30:00+00:00"),
    ("You've hit your session limit · resets 2:30am (America/Los_Angeles)", "2026-08-07T09:30:00+00:00"),
)

#: Entries in the samples that **must still not parse** (all placeholder templates from our own code / docs, not real banners).
#: They must keep returning None -- parsing them = deciding how long to wait from an invented time.
_CORPUS_UNPARSABLE = (
    "You've hit your usage limit. Limit resets %d%s",
    "You've hit your session limit · resets {hh}{ampm} (America/Los_Angeles)",
    "You've hit your session limit · resets <t>",
    "resets at 4pm",
    "resets around 4pm",
)


def test_real_machine_banner_corpus_all_parses():
    """Load-bearing: replay the real-machine samples one by one. Missing a form = that family falls back to wasted 30 min retries."""
    from model_accounts import ratelimit as RL

    now = datetime.fromisoformat("2026-08-07T12:00:00+00:00")
    for banner, want_iso in _CORPUS_ROWS:
        got = RL.parse_reset_instant(banner, now=now, tz=ZoneInfo(_VAN))
        assert got == datetime.fromisoformat(want_iso), \
            "sample line misparsed: %s → %s, expected %s" % (banner, got, want_iso)
    for junk in _CORPUS_UNPARSABLE:
        assert RL.parse_reset_instant(junk, now=now, tz=ZoneInfo(_VAN)) is None, \
            "a placeholder template was parsed as a real time: %s" % junk


def test_a_dated_banner_no_longer_falls_back_to_the_thirty_minute_default():
    """Load-bearing (the core of that fix): spell out what changed against the **old behavior**.

    Put the bug back (`RESET_RE` without the date part) → `parsed is None` → the first two assertions go red at once.
    """
    from model_accounts import ratelimit as RL

    now = datetime.fromisoformat("2026-08-07T12:00:00+00:00")
    parsed = RL.parse_reset_instant(
        "You've hit your weekly limit · resets Aug 11 at 6am (America/Los_Angeles)",
        now=now, tz=ZoneInfo(_VAN))
    assert parsed is not None
    wait, nxt = RL.next_wait_sec((parsed - now).total_seconds(), 3)
    assert (wait, nxt) == (21600, 0), "a dated banner should take the \"future\" branch (wait up to the 6h cap + reset the counter)"
    # ↓ the old behavior spelled out as a control: 30 minutes, with the backoff counter **untouched** (still 30 minutes on the 4th hit)
    assert RL.next_wait_sec(None, 3) == (1800, 3)


def test_the_six_hour_ceiling_is_kept_on_purpose_for_weekly_limits():
    """Note: this is a **judgement call**, and the answer is locked here: a weekly quota may take days, and we **still** clamp
    to 6 hours.

    Rationale (fully written up in the module docstring): the cap exists because "the banner is unreliable"; the cost of
    clamping is bounded (one fast-failing call), the cost of not clamping is unbounded (a pod sleeping for days unnoticed).
    The win does not need the cap lifted: 30 min → 6 h already means 11/12 fewer retries.
    ⛔ Whoever removes the `MAX_WAIT_SEC` clamp from the "future" branch turns this red.
    """
    from model_accounts import ratelimit as RL

    now = datetime.fromisoformat("2026-08-07T12:00:00+00:00")
    parsed = RL.parse_reset_instant("resets Aug 11 at 6am (America/Los_Angeles)",
                                    now=now, tz=ZoneInfo(_VAN))
    ahead = (parsed - now).total_seconds()
    assert ahead > 4 * 24 * 3600 - 3600, "the fixture itself must really point 4 days ahead, or this does not lock the cap"
    assert RL.next_wait_sec(ahead)[0] == 21600      # hand-written literal: 6 hours
    assert RL.MAX_WAIT_SEC == 21600


def test_a_bare_clock_banner_still_has_exactly_one_candidate():
    """Note: do not let the new "pick the closest candidate" rule leak into **bare times** -- that would overturn decision B.

    A bare time has only one candidate, "today": `resets 11pm` read at 00:30 local must still mean **today 23:00**
    (= 22.5 hours ahead, clamped to 6 h); ⛔ it must not be taken over by "yesterday 23:00 is closer".
    """
    from model_accounts import ratelimit as RL

    now = datetime.fromisoformat("2026-08-07T00:30:00+00:00")   # machine on UTC: local is also 00:30
    got = RL.parse_reset_instant("resets 11pm", now=now, tz=ZoneInfo("UTC"))
    assert got == datetime.fromisoformat("2026-08-07T23:00:00+00:00")


def test_an_impossible_date_is_dropped_instead_of_crashing_or_guessing():
    """`resets Feb 30 at 6am` / `resets Aug 11 at 99pm` → None (that candidate is dropped; no guessing, no crash)."""
    from model_accounts import ratelimit as RL

    now = datetime.fromisoformat("2026-08-07T12:00:00+00:00")
    assert RL.parse_reset_instant("resets Feb 30 at 6am (UTC)", now=now, tz=ZoneInfo("UTC")) is None
    assert RL.parse_reset_instant("resets Aug 11 at 99pm (UTC)", now=now, tz=ZoneInfo("UTC")) is None
    # Leap day: 2026 is not a leap year → the 2024/2028 candidates are not within ±1 year either → unparseable
    assert RL.parse_reset_instant("resets Feb 29 at 6am (UTC)", now=now, tz=ZoneInfo("UTC")) is None


# --------------------------------------------------------------------------- #
# Plain-python entry point (runs without pytest; simulates monkeypatch itself)
# --------------------------------------------------------------------------- #
class _MiniMonkeypatch:
    def __init__(self):
        self._attrs = []
        self._env = []

    def setattr(self, obj, name, val):
        self._attrs.append((obj, name, getattr(obj, name)))
        setattr(obj, name, val)

    def setenv(self, key, val):
        """Note: required: the time-zone tests switch zones via `setenv("TZ", ...)` (see `ratelimit.local_tz` for why TZ is
        read first). Without it, running `python tests/test_rate_limit_parse.py` would raise AttributeError."""
        self._env.append((key, os.environ.get(key)))
        os.environ[key] = val

    def undo(self):
        for obj, name, old in reversed(self._attrs):
            setattr(obj, name, old)
        for key, old in reversed(self._env):
            if old is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = old


def _run_without_pytest() -> int:
    import inspect

    if not _HAVE_ZONEINFO:
        print("SKIP: zoneinfo unavailable, skipping (these tests depend on time-zone conversion)")
        return 0
    failed = 0
    for name, fn in sorted(globals().items()):
        if not (name.startswith("test_") and callable(fn)):
            continue
        params = inspect.signature(fn).parameters
        kwargs = {}
        mp = None
        try:
            if "monkeypatch" in params:
                mp = _MiniMonkeypatch()
                kwargs["monkeypatch"] = mp
            fn(**kwargs)
            print(f"  PASS {name}")
        except Exception as e:  # noqa: BLE001
            failed += 1
            print(f"  FAIL {name}: {type(e).__name__}: {e}")
        finally:
            if mp is not None:
                mp.undo()
    print(f"\n{'ALL GREEN' if failed == 0 else f'{failed} FAILED'}")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(_run_without_pytest())

# NOTE (deviations in actual behavior, recorded honestly, not fudged):
#   1) The regex r"resets?\s+(\d{1,2})..." requires the number **right after** resets/reset, so a banner written as
#      "resets at 4pm" / "resets around 4pm" fails to parse → None → the 30 min fallback. Current banners are measured as
#      "resets 4pm", so this is fine; but if Anthropic adds a preposition to the wording, it silently degrades to 30 min waits.
#   2) "resets 16" (24h form, no am/pm) is read as 16:00, but values >12 like "resets 13".."resets 23" are only correct
#      because "no am/pm means no +12"; a real "resets 1" without am/pm would be read as **1 am** rather than 1 pm. Banners
#      actually carry am/pm, so production is unaffected; recorded for reference.
