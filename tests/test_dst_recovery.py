"""Regression for E.ON omitting an autumn fold only in wide responses."""

from datetime import UTC, date, datetime, timedelta
from unittest.mock import AsyncMock, patch

import pytest
from homeassistant.helpers.update_coordinator import UpdateFailed
from homeassistant.util import dt as dt_util
from pytest_homeassistant_custom_component.components.recorder.common import (
    async_wait_recording_done,
)
from test_energy import ACCOUNT, FakeKraken, _half_hours, _hourly, _no_sleep, _setup
from test_energy_units import _consumption

from custom_components.eon_next_home.const import (
    CONF_INTERVAL_HOURLY_RECOVERY_PROGRESS,
    CONF_INTERVAL_HOURLY_RECOVERY_VERSION,
    CONF_INTERVAL_RECOVERY_PROGRESS,
    CONF_INTERVAL_RECOVERY_VERSION,
    DOMAIN,
    MAX_GAP_RECOVERY_QUERIES,
)
from custom_components.eon_next_home.energy import Reading, statistic_id

GAP = datetime(2026, 10, 25, 1, tzinfo=UTC)


def reading(start, cost=0.000455):
    return Reading(start, start + timedelta(minutes=30), 0.007, cost)


class FoldKraken(FakeKraken):
    async def query(self, owner, query, variables=None):
        result = await super().query(owner, query, variables)
        if "GetMeasurements" in query:
            start = dt_util.parse_datetime(variables["startAt"])
            end = dt_util.parse_datetime(variables["endAt"])
            if end - start > timedelta(minutes=30):
                measurements = result["property"]["measurements"]
                measurements["edges"] = [
                    e
                    for e in measurements["edges"]
                    if dt_util.parse_datetime(e["node"]["startAt"]) != GAP
                ]
        return result


@patch("custom_components.eon_next_home.energy.asyncio.sleep", _no_sleep)
@pytest.mark.parametrize("cost", [0.000455, None])
async def test_exact_fold_recovery_keeps_cost_and_deduplicates(hass, cost):
    coord = _consumption(hass)
    before, missing, after = (
        reading(GAP - timedelta(minutes=30)),
        reading(GAP, cost),
        reading(GAP + timedelta(minutes=30)),
    )
    coord._async_query_split_on_timeout = AsyncMock(
        return_value=[before, missing, missing, after]
    )
    recovered = await coord._async_recover_interval_gaps(
        "42", "electricity", [after, before, before]
    )
    assert recovered == [before, missing, after]
    coord._async_query_split_on_timeout.assert_awaited_once_with(
        "42", "electricity", GAP, GAP + timedelta(minutes=30), 1
    )
    # A repeated pass needs no supplier request or duplicate row.
    coord._async_query_split_on_timeout.reset_mock()
    assert (
        await coord._async_recover_interval_gaps("42", "electricity", recovered)
        == recovered
    )
    coord._async_query_split_on_timeout.assert_not_awaited()


@patch("custom_components.eon_next_home.energy.asyncio.sleep", _no_sleep)
async def test_absent_interval_stays_missing_and_large_gaps_are_not_scanned(hass):
    coord = _consumption(hass)
    coord._async_query_split_on_timeout = AsyncMock(return_value=[])
    rows = [
        reading(GAP - timedelta(minutes=30)),
        reading(GAP + timedelta(minutes=30)),
        reading(GAP + timedelta(days=7)),
    ]
    assert await coord._async_recover_interval_gaps("42", "electricity", rows) == rows
    assert coord._async_query_split_on_timeout.await_count == 1


@patch("custom_components.eon_next_home.energy.asyncio.sleep", _no_sleep)
async def test_recovery_request_budget(hass):
    coord = _consumption(hass)
    coord._async_query_split_on_timeout = AsyncMock(return_value=[])
    rows = [reading(GAP + timedelta(hours=i)) for i in range(30)]
    assert await coord._async_recover_interval_gaps("42", "electricity", rows) == rows
    assert coord._async_query_split_on_timeout.await_count == MAX_GAP_RECOVERY_QUERIES


@pytest.mark.parametrize(
    "day,count", [(date(2026, 3, 29), 46), (date(2026, 10, 25), 50)]
)
async def test_complete_dst_day_needs_no_extra_requests(hass, day, count):
    dt_util.set_default_time_zone(dt_util.get_time_zone("Europe/London"))
    start = dt_util.as_utc(dt_util.start_of_local_day(day))
    rows = [reading(start + timedelta(minutes=30 * i)) for i in range(count)]
    coord = _consumption(hass)
    coord._async_query_split_on_timeout = AsyncMock()
    assert await coord._async_recover_interval_gaps("42", "electricity", rows) == rows
    coord._async_query_split_on_timeout.assert_not_awaited()


@patch("custom_components.eon_next_home.energy.asyncio.sleep", _no_sleep)
@pytest.mark.parametrize("mode", ["both", "half_hourly"])
async def test_existing_history_is_repaired_once_and_totals_are_idempotent(
    recorder_mock, hass, enable_custom_integrations, freezer, mode
):
    dt_util.set_default_time_zone(dt_util.get_time_zone("Europe/London"))
    freezer.move_to("2026-12-08T12:00:00Z")
    start = datetime(2026, 10, 24, 23, tzinfo=UTC)
    end = datetime(2026, 12, 7, tzinfo=UTC)
    count = int((end - start) / timedelta(minutes=30))
    fake = FoldKraken()
    fake.readings["electricity"] = _half_hours(start, count, 0.007, 6.5)

    # Reproduce an already-completed interval store with the real wide-query gap.
    async def old_import(self, property_id, fuel, rows):
        return rows

    with patch(
        "custom_components.eon_next_home.energy.EonNextConsumptionCoordinator._async_recover_interval_gaps",
        old_import,
    ):
        entry = await _setup(hass, fake, {"consumption_storage": mode})
    coord = hass.data[DOMAIN][entry.entry_id].consumption
    assert (
        len((await coord.intervals.async_query_day(date(2026, 10, 25)))["intervals"])
        == 49
    )
    data = dict(entry.data)
    data.pop(CONF_INTERVAL_RECOVERY_VERSION, None)
    data.pop(CONF_INTERVAL_HOURLY_RECOVERY_VERSION, None)
    hass.config_entries.async_update_entry(entry, data=data)
    real_query = fake.query

    async def fail_second_chunk(owner, query, variables=None):
        if (
            "GetMeasurements" in query
            and variables["first"] > 1
            and dt_util.parse_datetime(variables["startAt"])
            >= datetime(2026, 10, 31, 22, 30, tzinfo=UTC)
        ):
            raise UpdateFailed("test interruption")
        return await real_query(owner, query, variables)

    with patch.object(
        coord._ev,
        "async_graphql_query",
        new=lambda q, v=None: fail_second_chunk(coord._ev, q, v),
    ):
        await coord.async_refresh()
    assert not coord.last_update_success
    assert CONF_INTERVAL_RECOVERY_VERSION not in entry.data
    progress_key = (
        CONF_INTERVAL_HOURLY_RECOVERY_PROGRESS
        if mode == "both"
        else CONF_INTERVAL_RECOVERY_PROGRESS
    )
    assert entry.data[progress_key] == "2026-10-31T23:00:00+00:00"
    assert (
        len((await coord.intervals.async_query_day(date(2026, 10, 25)))["intervals"])
        == 50
    )
    # Next refresh resumes the repair; an older missing interval was recoverable
    # even though the normal current-data overlap starts in December.
    with patch.object(
        coord._ev,
        "async_graphql_query",
        new=lambda q, v=None: fake.query(coord._ev, q, v),
    ):
        await coord.async_refresh()
        assert coord.last_update_success
        assert entry.data[CONF_INTERVAL_RECOVERY_VERSION] == 1
        assert progress_key not in entry.data
        day = await coord.intervals.async_query_day(date(2026, 10, 25))
        assert day["usage_complete"] and day["cost_complete"]
        assert day["kwh"] == pytest.approx(50 * 0.007)
        assert day["cost"] == pytest.approx(50 * 0.007 * 0.065)
        assert any(
            r["local_start"] == "2026-10-25T01:00:00+00:00" for r in day["intervals"]
        )
        await coord.async_refresh()
        assert await coord.intervals.async_query_day(date(2026, 10, 25)) == day
    await async_wait_recording_done(hass)
    kwh = await _hourly(hass, statistic_id(ACCOUNT, "electricity", "consumption"))
    costs = await _hourly(hass, statistic_id(ACCOUNT, "electricity", "cost"))
    if mode == "both":
        assert kwh[-1]["sum"] == pytest.approx(round(count * 0.007, 3))
        assert costs[-1]["sum"] == pytest.approx(round(count * 0.007 * 0.065, 4))
    else:
        assert kwh == costs == []


@patch("custom_components.eon_next_home.energy.asyncio.sleep", _no_sleep)
@pytest.mark.parametrize("offset", [-30, 0])
async def test_recovery_at_weekly_boundary_without_double_counting(hass, offset):
    start = datetime(2026, 10, 18, tzinfo=UTC)
    end = start + timedelta(days=14)
    missing = start + timedelta(days=7, minutes=offset)
    all_rows = [reading(start + timedelta(minutes=30 * i)) for i in range(14 * 48)]
    coord = _consumption(hass)
    coord.intervals = object()  # Opt-in path; this iterator does not access disk.
    coord._async_find_first_reading = AsyncMock(return_value=start)

    async def query(prop, fuel, a, b, limit):
        return [
            r
            for r in all_rows
            if a <= r.start < b
            and (b - a == timedelta(minutes=30) or r.start != missing)
        ]

    coord._async_query_split_on_timeout = query
    chunks = [
        rows async for _, rows in coord._async_iter_readings("electricity", start, end)
    ]
    actual = [r for batch in chunks for r in batch]
    assert len(actual) == 14 * 48
    assert len({(r.start, r.end) for r in actual}) == 14 * 48
    assert sum(r.kwh for r in actual) == pytest.approx(14 * 48 * 0.007)
    assert sum(r.start == missing for r in actual) == 1


@patch("custom_components.eon_next_home.energy.asyncio.sleep", _no_sleep)
async def test_both_replays_recorder_after_a_half_hour_only_repair(hass):
    from test_energy_units import _batches, _entry, _instance

    from custom_components.eon_next_home import energy

    entry = _entry(hass, statistics_version=2, interval_recovery_version=1)
    hass.config_entries.async_update_entry(
        entry, options={"consumption_storage": "both"}
    )
    coord = _consumption(hass, entry=entry)
    now = datetime(2026, 12, 8, tzinfo=UTC)
    latest = datetime(2026, 12, 6, 23, tzinfo=UTC)
    await coord.intervals.async_upsert(
        "electricity", [reading(latest)], latest + timedelta(minutes=30)
    )
    await coord.intervals.async_complete("electricity", now)
    stat = statistic_id(ACCOUNT, "electricity", "consumption")
    instance, _ = _instance({stat: [{"start": latest.timestamp()}]})
    coord._async_sums_before = AsyncMock(return_value={})
    coord._async_iter_readings = _batches()
    with (
        patch.object(energy, "get_instance", return_value=instance),
        patch.object(energy.dt_util, "utcnow", return_value=now),
    ):
        await coord._async_import_fuel("electricity", False)
    horizon = (now - timedelta(days=730)).replace(
        hour=0, minute=0, second=0, microsecond=0
    )
    coord._async_iter_readings.assert_called_once_with("electricity", horizon, now)
    assert entry.data[CONF_INTERVAL_HOURLY_RECOVERY_VERSION] == 1


async def test_repair_checkpoint_waits_for_recorder_commit(hass):
    import asyncio
    from unittest.mock import MagicMock

    from test_energy_units import _batches, _entry, _instance

    from custom_components.eon_next_home import energy

    entry = _entry(hass, statistics_version=2)
    hass.config_entries.async_update_entry(
        entry, options={"consumption_storage": "both"}
    )
    coord = _consumption(hass, entry=entry)
    now = datetime(2026, 12, 8, tzinfo=UTC)
    stat = statistic_id(ACCOUNT, "electricity", "consumption")
    instance, _ = _instance(
        {stat: [{"start": datetime(2026, 12, 6, tzinfo=UTC).timestamp()}]}
    )
    coord._async_sums_before = AsyncMock(return_value={})
    coord._async_iter_readings = _batches((GAP + timedelta(days=1), [reading(GAP)]))
    coord._write_statistics = MagicMock()
    entered = asyncio.Event()
    release = asyncio.Event()

    async def commit():
        entered.set()
        await release.wait()

    instance.async_block_till_done = AsyncMock(side_effect=commit)
    with (
        patch.object(energy, "get_instance", return_value=instance),
        patch.object(energy.dt_util, "utcnow", return_value=now),
    ):
        task = asyncio.create_task(coord._async_import_fuel("electricity", False))
        try:
            await asyncio.wait_for(entered.wait(), 5)
            coord._write_statistics.assert_called_once()
            assert CONF_INTERVAL_HOURLY_RECOVERY_PROGRESS not in entry.data
            assert CONF_INTERVAL_HOURLY_RECOVERY_VERSION not in entry.data
        finally:
            release.set()
            await task
    instance.async_block_till_done.assert_awaited_once()
    assert entry.data[CONF_INTERVAL_HOURLY_RECOVERY_VERSION] == 1
