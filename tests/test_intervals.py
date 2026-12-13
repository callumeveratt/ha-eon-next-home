"""Half-hour persistence, DST and disabled-recorder regression tests."""

from datetime import UTC, date, datetime, timedelta
from unittest.mock import AsyncMock, patch

import pytest
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.update_coordinator import UpdateFailed
from homeassistant.util import dt as dt_util
from test_energy import FakeKraken, _half_hours, _no_sleep, _setup

from custom_components.eon_next_home.const import DOMAIN
from custom_components.eon_next_home.energy import Reading
from custom_components.eon_next_home.intervals import IntervalStore


@pytest.mark.parametrize(
    ("day", "count"), [(date(2026, 3, 29), 46), (date(2026, 10, 25), 50)]
)
async def test_dst_and_idempotent_reconciliation(hass, day, count):
    dt_util.set_default_time_zone(dt_util.get_time_zone("Europe/London"))
    start = dt_util.as_utc(dt_util.start_of_local_day(day))
    rows = [
        Reading(
            start + timedelta(minutes=30 * i),
            start + timedelta(minutes=30 * (i + 1)),
            0.5,
            0.0325,
            "p1",
        )
        for i in range(count)
    ]
    store = IntervalStore(hass, "test")
    end = rows[-1].end
    await store.async_upsert("electricity", rows, end)
    await store.async_upsert("electricity", rows, end)
    result = await store.async_query_day(day)
    assert len(result["intervals"]) == count
    assert result["expected_intervals_per_property"] == count
    assert result["missing_intervals"] == {"p1": []}
    assert result["usage_complete"]
    assert result["cost_complete"]
    assert result["kwh"] == count * 0.5
    assert result["cost"] == pytest.approx(count * 0.0325)
    assert all(r["effective_p_per_kwh"] == 6.5 for r in result["intervals"])
    # A newly constructed object recovers persisted data, including both folds.
    restored = await IntervalStore(hass, "test").async_query_day(day)
    assert restored == result
    if count == 50:
        labels = [r["local_start"] for r in result["intervals"]]
        assert any("01:00:00+01:00" in v for v in labels)
        assert any("01:00:00+00:00" in v for v in labels)


async def test_pending_zero_gaps_and_property_identity(hass):
    dt_util.set_default_time_zone(dt_util.get_time_zone("Europe/London"))
    start = datetime(2026, 12, 8, 8, tzinfo=UTC)
    end = start + timedelta(minutes=30)
    rows = [Reading(start, end, 0, 0, "p1"), Reading(start, end, 1, None, "p2")]
    store = IntervalStore(hass, "test")
    await store.async_upsert("electricity", rows, end)
    result = await store.async_query_day(start.date())
    assert result["cost"] is None
    assert not result["usage_complete"]
    assert not result["cost_complete"]
    assert result["known_cost"] == 0
    assert result["pending_cost_count"] == 1
    assert result["intervals"][0]["effective_p_per_kwh"] is None
    assert len(result["missing_intervals"]["p1"]) == 47
    await store.async_upsert("electricity", [Reading(start, end, 1, 0.065, "p2")], end)
    result = await store.async_query_day(start.date())
    assert len(result["intervals"]) == 2
    assert result["cost"] == 0.065
    assert result["pending_cost_count"] == 0
    empty = await store.async_query_day(date(2025, 11, 25))
    assert empty["has_readings"] is False
    assert empty["kwh"] is None
    assert empty["cost"] is None


async def test_completeness_includes_properties_without_any_rows(hass):
    dt_util.set_default_time_zone(dt_util.get_time_zone("Europe/London"))
    day = date(2026, 12, 8)
    start = dt_util.as_utc(dt_util.start_of_local_day(day))
    rows = [
        Reading(
            start + timedelta(minutes=30 * i),
            start + timedelta(minutes=30 * (i + 1)),
            0.5,
            0.0325,
            "present",
        )
        for i in range(48)
    ]
    store = IntervalStore(hass, "test")
    await store.async_upsert("electricity", rows, rows[-1].end)

    result = await store.async_query_day(day, ["present", "missing"])

    assert not result["usage_complete"]
    assert not result["cost_complete"]
    assert len(result["missing_intervals"]["missing"]) == 48


async def test_store_isolated_when_account_changes(hass):
    dt_util.set_default_time_zone(dt_util.get_time_zone("Europe/London"))
    start = datetime(2026, 12, 8, 12, tzinfo=UTC)
    day = start.date()
    reading = Reading(start, start + timedelta(minutes=30), 1, 0.2, "p1")
    first = IntervalStore(hass, "same-entry", "account-a")
    second = IntervalStore(hass, "same-entry", "account-b")
    await first.async_upsert("electricity", [reading], reading.end)

    assert first.path != second.path
    assert (await first.async_query_day(day))["has_readings"]
    assert not (await second.async_query_day(day))["has_readings"]


@patch("custom_components.eon_next_home.energy.asyncio.sleep", _no_sleep)
async def test_disabled_hourly_keeps_sensors_and_store(
    recorder_mock, hass, enable_custom_integrations, freezer
):
    dt_util.set_default_time_zone(dt_util.get_time_zone("Europe/London"))
    freezer.move_to("2026-12-08T12:00:00+00:00")
    fake = FakeKraken()
    fake.readings["electricity"] = _half_hours(
        datetime(2026, 12, 6, tzinfo=UTC), 96, 0.5, 6.5
    )
    # Recorder dependency may load, but disabled import must never access it.
    with (
        patch(
            "custom_components.eon_next_home.energy.EonNextConsumptionCoordinator._write_statistics"
        ) as write,
        patch(
            "custom_components.eon_next_home.energy.get_instance",
            side_effect=AssertionError("recorder accessed"),
        ),
    ):
        entry = await _setup(hass, fake, {"consumption_storage": "half_hourly"})
        data = hass.data[DOMAIN][entry.entry_id]
        assert data.consumption.last_update_success
        assert "statistics_version" not in entry.data
        assert "backfill_progress" not in entry.data
        assert data.consumption.previous_day["electricity"].kwh == 24
        assert (
            hass.states.get(
                er.async_get(hass).async_get_entity_id(
                    "binary_sensor",
                    DOMAIN,
                    f"{data.ev.account_number}_electricity_readings_stale",
                )
            ).state
            == "off"
        )
        result = await data.consumption.intervals.async_query_day(date(2026, 12, 7))
        assert len(result["intervals"]) == 48
        assert result["readings_through"] == "2026-12-08T00:00:00+00:00"
        assert result["backfill_complete"]
        with patch.object(
            data.ev,
            "async_graphql_query",
            new=lambda q, v=None: fake.query(data.ev, q, v),
        ):
            await data.consumption.async_refresh()
        assert (await data.consumption.intervals.async_query_day(date(2026, 12, 7)))[
            "kwh"
        ] == 24
        write.assert_not_called()


async def test_transaction_rollback_and_cursor(hass):
    dt_util.set_default_time_zone(dt_util.get_time_zone("Europe/London"))
    store = IntervalStore(hass, "test")
    start = datetime(2026, 12, 8, tzinfo=UTC)
    await store.async_upsert(
        "electricity",
        [Reading(start, start + timedelta(minutes=30), 1, None, "p")],
        start,
    )
    import sqlite3

    with pytest.raises(sqlite3.IntegrityError):
        await store.async_upsert(
            "electricity",
            [Reading(start, start + timedelta(minutes=30), None, None, "p")],
            start + timedelta(days=1),
        )
    status = await store.async_status("electricity")
    assert status["cursor"] == start.isoformat()
    assert (await store.async_query_day(start.date()))["kwh"] == 1


async def test_websocket_query(hass, hass_ws_client, hass_admin_user):
    from types import SimpleNamespace

    from custom_components.eon_next_home.intervals import async_register_interval_query

    store = IntervalStore(hass, "test")
    reconcile = AsyncMock()
    hass.data[DOMAIN] = {
        "test": SimpleNamespace(
            consumption=SimpleNamespace(intervals=store, async_reconcile_day=reconcile),
            tariffs=SimpleNamespace(property_ids=[]),
        )
    }
    async_register_interval_query(hass)
    client = await hass_ws_client(hass)
    await client.send_json(
        {
            "id": 1,
            "type": f"{DOMAIN}/electricity_intervals",
            "config_entry_id": "test",
            "date": "2026-12-08",
            "refresh": True,
        }
    )
    response = await client.receive_json()
    assert response["success"]
    assert response["result"]["has_readings"] is False
    reconcile.assert_awaited_once_with(date(2026, 12, 8))
    await client.send_json(
        {
            "id": 2,
            "type": f"{DOMAIN}/electricity_intervals",
            "config_entry_id": "test",
            "date": "garbage",
        }
    )
    assert (await client.receive_json())["error"]["code"] == "invalid_date"


@pytest.mark.parametrize("amount", [None, "not-a-number", "NaN", "Infinity"])
def test_missing_or_invalid_supplier_cost_is_pending(amount):
    from custom_components.eon_next_home.energy import _parse_reading

    row = _half_hours(datetime(2026, 12, 8, 8, tzinfo=UTC), 1, 0.5, 6.5)[0]
    row["metaData"]["statistics"][1]["costInclTax"]["estimatedAmount"] = amount
    assert _parse_reading(row).cost is None


async def test_non_admin_cannot_refresh(
    hass, hass_ws_client, hass_read_only_access_token
):
    from types import SimpleNamespace

    from custom_components.eon_next_home.intervals import async_register_interval_query

    store = IntervalStore(hass, "test")
    reconcile = AsyncMock()
    hass.data[DOMAIN] = {
        "test": SimpleNamespace(
            consumption=SimpleNamespace(intervals=store, async_reconcile_day=reconcile)
        )
    }
    async_register_interval_query(hass)
    client = await hass_ws_client(hass, access_token=hass_read_only_access_token)
    await client.send_json(
        {
            "id": 1,
            "type": f"{DOMAIN}/electricity_intervals",
            "config_entry_id": "test",
            "date": "2026-12-08",
            "refresh": True,
        }
    )
    result = await client.receive_json()
    assert result["error"]["code"] == "unauthorized"
    reconcile.assert_not_awaited()


async def test_manual_reconciliation_does_not_advance_backfill_cursor(hass):
    store = IntervalStore(hass, "test")
    start = datetime(2025, 11, 26, tzinfo=UTC)
    await store.async_upsert("electricity", [], start)
    future = datetime(2026, 12, 8, 8, tzinfo=UTC)
    await store.async_upsert(
        "electricity",
        [Reading(future, future + timedelta(minutes=30), 1, None, "p")],
        None,
    )
    assert (await store.async_status("electricity"))["cursor"] == start.isoformat()


@pytest.mark.parametrize("mode", [None, "hourly", "half_hourly", "both"])
@patch("custom_components.eon_next_home.energy.asyncio.sleep", _no_sleep)
async def test_storage_modes(
    recorder_mock, hass, enable_custom_integrations, freezer, mode
):
    """Default mode never creates a store; each explicit mode writes only its destinations."""
    from pytest_homeassistant_custom_component.components.recorder.common import (
        async_wait_recording_done,
    )
    from test_energy import ACCOUNT, _hourly

    from custom_components.eon_next_home.energy import statistic_id

    dt_util.set_default_time_zone(dt_util.get_time_zone("Europe/London"))
    freezer.move_to("2026-12-08T12:00:00+00:00")
    fake = FakeKraken()
    fake.readings["electricity"] = _half_hours(
        datetime(2026, 12, 6, tzinfo=UTC), 48, 0.5, 6.5
    )
    options = {"consumption_storage": mode} if mode else {}
    with patch(
        "custom_components.eon_next_home.energy.IntervalStore", wraps=IntervalStore
    ) as factory:
        entry = await _setup(hass, fake, options)
    await async_wait_recording_done(hass)
    consumption = hass.data[DOMAIN][entry.entry_id].consumption
    hourly = await _hourly(hass, statistic_id(ACCOUNT, "electricity", "consumption"))
    assert len(hourly) == (0 if mode == "half_hourly" else 24)
    assert consumption.previous_day["electricity"].kwh == 24
    if mode in (None, "hourly"):
        factory.assert_not_called()
        assert consumption.intervals is None
        with pytest.raises(UpdateFailed, match="Half-hour storage is disabled"):
            await consumption.async_reconcile_day(date(2026, 12, 6))
    else:
        factory.assert_called_once()
        day = await consumption.intervals.async_query_day(date(2026, 12, 6))
        assert len(day["intervals"]) == 48
        assert day["kwh"] == 24


@patch("custom_components.eon_next_home.energy.asyncio.sleep", _no_sleep)
async def test_switching_modes_keeps_history_and_backfills_independently(
    recorder_mock, hass, enable_custom_integrations, freezer
):
    from pytest_homeassistant_custom_component.components.recorder.common import (
        async_wait_recording_done,
    )
    from test_energy import ACCOUNT, _hourly

    from custom_components.eon_next_home.energy import statistic_id

    dt_util.set_default_time_zone(dt_util.get_time_zone("Europe/London"))
    freezer.move_to("2026-12-08T12:00:00+00:00")
    fake = FakeKraken()
    fake.readings["electricity"] = _half_hours(
        datetime(2026, 12, 1, tzinfo=UTC), 48 * 7, 0.5, 6.5
    )
    entry = await _setup(hass, fake)  # Existing installations stay hourly only.
    with patch(
        "custom_components.eon_next_home.coordinator.EonNextEVCoordinator.async_graphql_query",
        new=lambda self, q, v=None: fake.query(self, q, v),
    ):
        for mode in ("half_hourly", "hourly", "both"):
            hass.config_entries.async_update_entry(
                entry, options={"consumption_storage": mode}
            )
            await hass.async_block_till_done(wait_background_tasks=True)
            await async_wait_recording_done(hass)
            consumption = hass.data[DOMAIN][entry.entry_id].consumption
            # Switching modes never deletes the original recorder history.
            hourly = await _hourly(
                hass, statistic_id(ACCOUNT, "electricity", "consumption")
            )
            assert len(hourly) == 24 * 7
            assert hourly[-1]["sum"] == 24 * 7
            if mode == "hourly":
                assert consumption.intervals is None
            else:
                # The oldest day is outside recorder's normal recent overlap.
                day = await consumption.intervals.async_query_day(date(2026, 12, 1))
                assert day["kwh"] == 24
                assert len(day["intervals"]) == 48


@pytest.mark.parametrize(
    ("options", "expected"),
    [
        ({}, "hourly"),
        ({"hourly_statistics": False}, "half_hourly"),
        ({"hourly_statistics": True}, "both"),
        ({"hourly_statistics": False, "consumption_storage": "hourly"}, "hourly"),
    ],
)
def test_prototype_options_migrate_without_overriding_new_selection(options, expected):
    from custom_components.eon_next_home.const import consumption_storage_mode

    assert consumption_storage_mode(options) == expected


async def test_query_cannot_enable_disabled_store(hass, hass_ws_client):
    from types import SimpleNamespace

    from custom_components.eon_next_home.intervals import async_register_interval_query

    reconcile = AsyncMock()
    hass.data[DOMAIN] = {
        "test": SimpleNamespace(
            consumption=SimpleNamespace(intervals=None, async_reconcile_day=reconcile)
        )
    }
    async_register_interval_query(hass)
    client = await hass_ws_client(hass)
    await client.send_json(
        {
            "id": 1,
            "type": f"{DOMAIN}/electricity_intervals",
            "config_entry_id": "test",
            "date": "2026-12-08",
            "refresh": True,
        }
    )
    assert (await client.receive_json())["error"]["code"] == "storage_disabled"
    reconcile.assert_not_awaited()


@patch("custom_components.eon_next_home.energy.asyncio.sleep", _no_sleep)
async def test_reenabling_both_fills_a_long_disabled_gap(
    recorder_mock, hass, enable_custom_integrations, freezer
):
    from pytest_homeassistant_custom_component.components.recorder.common import (
        async_wait_recording_done,
    )

    dt_util.set_default_time_zone(dt_util.get_time_zone("Europe/London"))
    freezer.move_to("2026-12-02T12:00:00+00:00")
    fake = FakeKraken()
    start = datetime(2026, 12, 1, tzinfo=UTC)
    fake.readings["electricity"] = _half_hours(start, 48, 0.5, 6.5)
    entry = await _setup(hass, fake, {"consumption_storage": "both"})
    original = hass.data[DOMAIN][entry.entry_id].consumption.intervals
    freezer.move_to("2026-12-12T12:00:00+00:00")
    fake.readings["electricity"] = _half_hours(start, 48 * 11, 0.5, 6.5)
    with patch(
        "custom_components.eon_next_home.coordinator.EonNextEVCoordinator.async_graphql_query",
        new=lambda self, q, v=None: fake.query(self, q, v),
    ):
        hass.config_entries.async_update_entry(
            entry, options={"consumption_storage": "hourly"}
        )
        await hass.async_block_till_done(wait_background_tasks=True)
        await async_wait_recording_done(hass)
        assert not (await original.async_query_day(date(2026, 12, 2)))["has_readings"]
        hass.config_entries.async_update_entry(
            entry, options={"consumption_storage": "both"}
        )
        await hass.async_block_till_done(wait_background_tasks=True)
        consumption = hass.data[DOMAIN][entry.entry_id].consumption
        day = await consumption.intervals.async_query_day(date(2026, 12, 2))
        assert day["kwh"] == 24
        assert len(day["intervals"]) == 48
