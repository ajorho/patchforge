"""Scheduler cron evaluation.

These guard the two failure modes found when the loop was first written: a
schedule that can never fire (because the search base was ``now``), and a
background-thread TypeError from comparing an aware datetime to a naive one.
Both fail silently — the only symptom is "nothing ever runs" — so they get
tests rather than a comment.
"""
from __future__ import annotations

import datetime as dt

import pytest

from app.services.scheduler import _cron_due, next_fire


def test_every_minute_fires_within_the_tick():
    now = dt.datetime(2026, 12, 28, 2, 5, 30)
    assert _cron_due("* * * * *", None, now) is True


def test_does_not_fire_twice_in_the_same_tick():
    """A second tick 30 s later must not repeat the 02:05 run."""
    now = dt.datetime(2026, 12, 28, 2, 5, 30)
    assert _cron_due("* * * * *", dt.datetime(2026, 12, 28, 2, 5, 0), now) is False


def test_fires_on_the_boundary_it_should():
    last = dt.datetime(2026, 12, 28, 2, 4, 30)
    now = dt.datetime(2026, 12, 28, 2, 5, 30)
    assert _cron_due("* * * * *", last, now) is True


def test_weekly_cron_is_not_due_now():
    now = dt.datetime(2026, 12, 28, 2, 5, 30)
    assert _cron_due("0 3 * * 6", None, now) is False


def test_invalid_cron_is_skipped_not_raised():
    assert _cron_due("not a cron", None, dt.datetime.now()) is False
    assert _cron_due("", None, dt.datetime.now()) is False


def test_no_typeerror_from_aware_trigger_times():
    """The real-world call path: APScheduler returns aware datetimes."""
    assert _cron_due("* * * * *", None, dt.datetime.now()) is True


def test_next_fire_is_reported_for_a_valid_cron():
    value = next_fire("0 2 * * 6")
    assert value is not None and "T" in value


def test_next_fire_is_none_for_junk():
    assert next_fire("every tuesday") is None
