"""The assignment prompt helpers: local date/time conversion and queue guards."""
import pathlib
import sys

import pytest

sys.path.insert(0, str(pathlib.Path(__file__).parent.parent))

import assignments
from dates import to_local_instant
from scheduling import ask_for_instant, schedule_after_upload


def answers(*values):
    replies = iter(values)
    return lambda _question: next(replies)


def test_ask_for_instant_keeps_prefilled_defaults_and_converts_local_to_utc():
    chosen = ask_for_instant(answers("", ""), "2026-12-01", "22:00", None)

    assert chosen == to_local_instant("2026-12-01", "22:00")


def test_ask_for_instant_takes_the_date_from_a_flag_and_only_prompts_for_time():
    chosen = ask_for_instant(answers("09:30"), "2026-12-01", "22:00",
                             date_text="12/02/2026")

    assert chosen == to_local_instant("12/02/2026", "09:30")


def test_schedule_after_upload_refuses_a_second_active_job_for_the_same_trunk():
    assignments.schedule(deck_id=412, deck_name="D", trunk_id=87,
                         trunk_name="BTCL TNT TRUNK", run_at="2026-12-01T00:00:00Z")

    with pytest.raises(ValueError, match="already queued"):
        schedule_after_upload(
            object(), deck_id=412, deck_name="D",
            trunk={"id": 87, "name": "BTCL TNT TRUNK"},
            effective_date="2026-12-01", ask=answers("y"),
            assign_date="12/01/2026", now="2026-11-30T00:00:00Z")


def test_schedule_after_upload_skips_when_non_interactive_cannot_confirm():
    result = schedule_after_upload(
        object(), deck_id=412, deck_name="D",
        trunk={"id": 87, "name": "BTCL TNT TRUNK"},
        effective_date="2026-12-01", ask=None, now="2026-11-30T00:00:00Z")

    assert result is None
