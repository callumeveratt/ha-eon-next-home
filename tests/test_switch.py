"""Tests for the Boost Charge switch state."""

from __future__ import annotations

from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from custom_components.eon_next_home.switch import EonNextEVBoostChargeSwitch


def _switch(dispatches: list[dict]) -> EonNextEVBoostChargeSwitch:
    coordinator = SimpleNamespace(
        account_number="A-1234",
        device_info=None,
        data={"plannedDispatches": dispatches},
    )
    return EonNextEVBoostChargeSwitch(coordinator)  # type: ignore[arg-type]


def test_is_on_when_a_boost_dispatch_is_planned() -> None:
    assert _switch([{"meta": {"source": "bump-charge"}}]).is_on is True


def test_is_off_when_dispatch_source_is_null() -> None:
    """A dispatch whose meta.source is None counts as not boost, rather than raising."""
    assert _switch([{"meta": {"source": None}}]).is_on is False


@pytest.mark.parametrize(
    ("end", "on"),
    [
        ("2026-12-16T01:30:00+00:00", True),  # still running
        ("2026-12-16T02:00:00+01:00", False),  # ends this instant
        ("2026-12-16T00:59:00+00:00", False),  # over
        ("2026-12-16T00:59:00", True),  # no time zone: can't tell it's over
        (None, True),
        ("2026-13-45T00:59:00+00:00", True),  # an impossible date
        (1797382740, True),  # not text
    ],
)
def test_a_boost_that_has_ended_does_not_count(end, on) -> None:
    """The last plan is kept through a brief rate limit, ended boost and all."""
    switch = _switch([{"end": end, "meta": {"source": "bump-charge"}}])
    now = datetime(2026, 12, 16, 1, 0, tzinfo=UTC)
    with patch(
        "custom_components.eon_next_home.switch.dt_util.utcnow", return_value=now
    ):
        assert switch.is_on is on
