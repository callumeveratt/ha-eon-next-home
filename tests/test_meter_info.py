"""Tests for the smart meter details (diagnostic entities and meter devices)."""

from __future__ import annotations

import copy
import time
from datetime import timedelta
from unittest.mock import PropertyMock, patch

import pytest
from homeassistant.core import HomeAssistant
from homeassistant.helpers import area_registry as ar
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.update_coordinator import UpdateFailed
from homeassistant.util import dt as dt_util
from pytest_homeassistant_custom_component.common import (
    MockConfigEntry,
    async_fire_time_changed,
)
from test_energy import ACCOUNT, EV_DATA, TARIFFS, _no_sleep

from custom_components.eon_next_home.const import DOMAIN
from custom_components.eon_next_home.meter_info import parse_meter_info


def _device(
    kind: str,
    manufacturer: str,
    model: str,
    firmware: str,
    status: str = "COMMISSIONED",
) -> dict:
    return {
        "type": kind,
        "status": status,
        "manufacturer": manufacturer,
        "model": model,
        "firmwareVersion": firmware,
    }


ESME = _device("ESME", "1063 - Landis and Gyr", "00010001", "10203040")
GSME = _device("GSME", "1063 - Landis and Gyr", "00020001", "50607080")


# SMETS2 meters with a CAD and an IHD on the HAN
def _agreement(key: str, mpxn: str, export: bool = False) -> dict:
    return {"meterPoint": {key: mpxn}, "tariff": {"isExport": export}}


METER_INFO = {
    "account": {
        "electricityAgreements": [_agreement("mpan", "1200000000001")],
        "gasAgreements": [_agreement("mprn", "9000000001")],
        "properties": [
            {
                "electricityMeterPoints": [
                    {
                        "mpan": "1200000000001",
                        "meters": [
                            {
                                "serialNumber": "21E0000001",
                                "meterType": "S2A",
                                "smartDevices": [
                                    {
                                        **ESME,
                                        "paymentMode": "CREDIT",
                                        "deviceNetwork": {
                                            "smartDevices": [
                                                _device(
                                                    "CAD",
                                                    "1309 - Kraken Technologies Ltd",
                                                    "CADLite",
                                                    "",
                                                    "NOT_APPLICABLE",
                                                ),
                                                GSME,
                                                ESME,
                                                _device(
                                                    "CHF",
                                                    "1086 - Toshiba",
                                                    "60410100",
                                                    "00090003",
                                                ),
                                                _device(
                                                    "PPMID",
                                                    "1090 - Green Energy Options",
                                                    "00070100",
                                                    "05100000",
                                                ),
                                            ]
                                        },
                                    }
                                ],
                            }
                        ],
                    }
                ],
                "gasMeterPoints": [
                    {
                        "mprn": "9000000001",
                        "meters": [
                            {
                                "serialNumber": "E6S00000012345",
                                "mechanism": "S2",
                                "smartDevices": [{**GSME, "paymentMode": "CREDIT"}],
                            }
                        ],
                    }
                ],
            }
        ],
    },
    "smartMeterDataPreferences": {"readingFrequency": "HALF_HOURLY"},
}


@pytest.fixture(autouse=True)
def _integration(recorder_mock, enable_custom_integrations):
    """The integration needs the recorder (statistics) and must be loadable.

    The consumption import's pauses between pages are skipped so setup is quick.
    """
    with patch("custom_components.eon_next_home.energy.asyncio.sleep", _no_sleep):
        yield


@pytest.fixture
def entity_registry_enabled_by_default():
    """Create the diagnostic entities enabled, as if the user had turned them on."""
    with patch(
        "homeassistant.helpers.entity.Entity.entity_registry_enabled_default",
        new_callable=PropertyMock,
        return_value=True,
    ):
        yield


class FakeKraken:
    """Answers setup's queries; meter info can be changed or made to fail."""

    def __init__(self) -> None:
        self.meter_info: dict | Exception = copy.deepcopy(METER_INFO)
        self.meter_info_calls = 0
        self.preferences_error: Exception | None = None

    async def query(self, _self, query: str, variables: dict | None = None) -> dict:
        if "GetEVData" in query:
            return EV_DATA
        if "GetTariffs" in query:
            return TARIFFS
        if "GetDataPreferences" in query:
            if self.preferences_error:
                raise self.preferences_error
            return {"smartMeterDataPreferences": {"readingFrequency": "HALF_HOURLY"}}
        if "GetMeterInfo" in query:
            self.meter_info_calls += 1
            if isinstance(self.meter_info, Exception):
                raise self.meter_info
            return self.meter_info
        if "GetMeasurements" in query:
            return {
                "property": {
                    "measurements": {"pageInfo": {"hasNextPage": False}, "edges": []}
                }
            }
        return {}


def _patch(fake: FakeKraken):
    return patch(
        "custom_components.eon_next_home.coordinator.EonNextEVCoordinator.async_graphql_query",
        new=lambda self, q, v=None: fake.query(self, q, v),
    )


def _entry(hass: HomeAssistant) -> MockConfigEntry:
    entry = MockConfigEntry(
        domain=DOMAIN,
        unique_id=ACCOUNT,
        data={
            "api_key": "sk_live_test",
            "token": "t",
            "token_expiry": int(time.time()) + 3600 * 24 * 365,
            "account_number": ACCOUNT,
        },
    )
    entry.add_to_hass(hass)
    return entry


async def _start(hass: HomeAssistant, entry: MockConfigEntry, fake: FakeKraken) -> None:
    with _patch(fake):
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done(wait_background_tasks=True)


async def _setup(hass: HomeAssistant, fake: FakeKraken) -> MockConfigEntry:
    entry = _entry(hass)
    await _start(hass, entry, fake)
    return entry


def _entity_id(hass: HomeAssistant, unique_id: str, platform: str = "sensor") -> str:
    entity_id = er.async_get(hass).async_get_entity_id(platform, DOMAIN, unique_id)
    assert entity_id, unique_id
    return entity_id


def _meter_device(hass: HomeAssistant, fuel: str) -> dr.DeviceEntry:
    return _device_with(hass, f"{ACCOUNT}_{fuel}_meter")


def _device_with(hass: HomeAssistant, identifier: str) -> dr.DeviceEntry:
    # Searched through the entry's devices: the registry's lookup methods are
    # deprecated and their replacements need a newer Home Assistant than the
    # integration supports
    entry = hass.config_entries.async_entries(DOMAIN)[0]
    device = next(
        (
            d
            for d in dr.async_entries_for_config_entry(
                dr.async_get(hass), entry.entry_id
            )
            if (DOMAIN, identifier) in d.identifiers
        ),
        None,
    )
    assert device, identifier
    return device


def test_parse_meter_info() -> None:
    """Manufacturer ids are dropped, meter types become SMETS versions, the CAD is found."""
    info = parse_meter_info(METER_INFO)
    elec, gas = info.meters["electricity"], info.meters["gas"]
    assert elec.mpxn == "1200000000001"
    assert elec.smets == "SMETS2"
    assert elec.device.manufacturer == "Landis and Gyr"
    assert elec.device.firmware == "10203040"
    assert elec.payment_mode == "CREDIT"
    assert gas.mpxn == "9000000001"
    assert gas.smets == "SMETS2"
    assert gas.device.model == "00020001"
    assert info.reading_frequency == "HALF_HOURLY"
    assert [d.type for d in info.network] == ["CAD", "GSME", "ESME", "CHF", "PPMID"]
    cad = info.consumer_access_device
    assert (cad.manufacturer, cad.model, cad.firmware) == (
        "Kraken Technologies Ltd",
        "CADLite",
        None,
    )


def test_parse_meter_info_traditional_meter_and_empty() -> None:
    """A meter with no smart devices still gives its MPRN; nothing at all gives nothing."""
    info = parse_meter_info(
        {
            "account": {
                "gasAgreements": [_agreement("mprn", "9")],
                "properties": [
                    {
                        "gasMeterPoints": [
                            {
                                "mprn": "9",
                                "meters": [
                                    {
                                        "serialNumber": "X",
                                        "mechanism": "CR",
                                        "smartDevices": [],
                                    }
                                ],
                            }
                        ]
                    }
                ],
            }
        }
    )
    gas = info.meters["gas"]
    assert (gas.mpxn, gas.smets, gas.device, gas.payment_mode) == (
        "9",
        "CR",
        None,
        None,
    )
    assert info.consumer_access_device is None
    assert info.reading_frequency is None
    assert parse_meter_info({}).meters == {}


async def test_meter_devices_replace_energy_device(hass: HomeAssistant) -> None:
    """Each fuel's tariff and readings live on its meter device; diagnostics start disabled."""
    await _setup(hass, FakeKraken())

    registry = er.async_get(hass)
    for fuel in ("electricity", "gas"):
        device = _meter_device(hass, fuel)
        assert device.name == f"E.ON Next {fuel.capitalize()} Meter"
        for key in ("current_rate", "standing_charge", "readings_up_to"):
            entity = registry.async_get(_entity_id(hass, f"{ACCOUNT}_{fuel}_{key}"))
            assert entity.device_id == device.id
        for key in ("status", "point"):
            entity = registry.async_get(
                _entity_id(hass, f"{ACCOUNT}_{fuel}_meter_{key}")
            )
            assert entity.disabled_by is er.RegistryEntryDisabler.INTEGRATION
            assert entity.entity_category == "diagnostic"
    for unique_id, platform in (
        (f"{ACCOUNT}_electricity_meter_data_frequency", "sensor"),
        (f"{ACCOUNT}_electricity_meter_consumer_access_device", "binary_sensor"),
    ):
        entity = registry.async_get(_entity_id(hass, unique_id, platform))
        assert entity.disabled_by is er.RegistryEntryDisabler.INTEGRATION
    assert (
        hass.states.get("sensor.e_on_next_electricity_meter_current_rate") is not None
    )
    # The energy device carries on, holding the account figures
    account = registry.async_get(_entity_id(hass, f"{ACCOUNT}_balance"))
    assert account.device_id == _device_with(hass, f"{ACCOUNT}_energy").id


async def test_upgrade_moves_entities_and_deletes_none(hass: HomeAssistant) -> None:
    """Entities on the energy device keep their ids and move to their meter.

    One that isn't created on this start (here the gas tariff didn't come back)
    stays in the registry, so its id and history are there when it returns.
    """
    entry = _entry(hass)
    old = dr.async_get(hass).async_get_or_create(
        config_entry_id=entry.entry_id,
        identifiers={(DOMAIN, f"{ACCOUNT}_energy")},
        name="E.ON Next Energy",
    )
    registry = er.async_get(hass)
    rate, missing = (
        registry.async_get_or_create(
            "sensor",
            DOMAIN,
            f"{ACCOUNT}_{fuel}_current_rate",
            config_entry=entry,
            device_id=old.id,
            suggested_object_id=f"e_on_next_energy_{fuel}_current_rate",
        )
        for fuel in ("electricity", "gas")
    )
    tariffs = copy.deepcopy(TARIFFS)
    tariffs["account"]["gasAgreements"] = []

    with patch.dict(TARIFFS, tariffs):
        await _start(hass, entry, FakeKraken())

    moved = registry.async_get(rate.entity_id)
    assert moved.entity_id == "sensor.e_on_next_energy_electricity_current_rate"
    assert moved.device_id == _meter_device(hass, "electricity").id
    assert hass.states.get(rate.entity_id) is not None
    assert registry.async_get(missing.entity_id).device_id == old.id


async def test_upgrade_carries_area_and_labels_to_meters(
    hass: HomeAssistant,
) -> None:
    """New meter devices start where the energy device was.

    Only when they're created: what the user changes afterwards stays.
    """
    entry = _entry(hass)
    devices = dr.async_get(hass)
    old = devices.async_get_or_create(
        config_entry_id=entry.entry_id,
        identifiers={(DOMAIN, f"{ACCOUNT}_energy")},
        name="E.ON Next Energy",
    )
    # A real area, as Home Assistant puts its name into new entity ids
    area = ar.async_get(hass).async_create("Utility").id
    devices.async_update_device(old.id, area_id=area, labels={"bills"})

    await _start(hass, entry, FakeKraken())

    for fuel in ("electricity", "gas"):
        meter = _meter_device(hass, fuel)
        assert (meter.area_id, meter.labels) == (area, {"bills"})
        assert meter.name == f"E.ON Next {fuel.capitalize()} Meter"
        # Placed after the entities were named, so ids match a fresh install's
        for key in ("current_rate", "meter_status"):
            entity_id = _entity_id(hass, f"{ACCOUNT}_{fuel}_{key}")
            assert entity_id.startswith(f"sensor.e_on_next_{fuel}_meter_")

    devices.async_update_device(
        _meter_device(hass, "electricity").id, area_id=None, labels=set()
    )
    devices.async_update_device(_meter_device(hass, "gas").id, area_id="garage")
    with _patch(FakeKraken()):
        assert await hass.config_entries.async_reload(entry.entry_id)
        await hass.async_block_till_done(wait_background_tasks=True)

    electricity = _meter_device(hass, "electricity")
    assert (electricity.area_id, electricity.labels) == (None, set())
    assert _meter_device(hass, "gas").area_id == "garage"


async def test_meter_devices_and_diagnostics(
    hass: HomeAssistant, entity_registry_enabled_by_default
) -> None:
    """Each meter is a device with its make, model and firmware; diagnostics hang off it."""
    fake = FakeKraken()
    await _setup(hass, fake)

    elec = _meter_device(hass, "electricity")
    assert (
        elec.manufacturer,
        elec.model,
        elec.model_id,
        elec.sw_version,
        elec.serial_number,
    ) == (
        "Landis and Gyr",
        "SMETS2",
        "00010001",
        "10203040",
        "21E0000001",
    )
    assert _meter_device(hass, "gas").sw_version == "50607080"

    status = hass.states.get(_entity_id(hass, f"{ACCOUNT}_electricity_meter_status"))
    assert status.state == "commissioned"
    assert status.attributes["smets_version"] == "SMETS2"
    assert status.attributes["payment_mode"] == "credit"
    assert status.attributes["network_devices"][0] == {
        "type": "CAD",
        "status": "not_applicable",
        "manufacturer": "Kraken Technologies Ltd",
        "model": "CADLite",
        "firmware": None,
    }
    gas_status = hass.states.get(_entity_id(hass, f"{ACCOUNT}_gas_meter_status"))
    assert gas_status.state == "commissioned"
    assert "network_devices" not in gas_status.attributes

    frequency = hass.states.get(
        _entity_id(hass, f"{ACCOUNT}_electricity_meter_data_frequency")
    )
    assert frequency.state == "half_hourly"

    cad = hass.states.get(
        _entity_id(
            hass, f"{ACCOUNT}_electricity_meter_consumer_access_device", "binary_sensor"
        )
    )
    assert cad.state == "on"
    assert cad.attributes["model"] == "CADLite"
    mpan = hass.states.get(_entity_id(hass, f"{ACCOUNT}_electricity_meter_point"))
    assert mpan.state == "1200000000001"


async def test_daily_refresh_without_entities(
    hass: HomeAssistant, caplog: pytest.LogCaptureFixture
) -> None:
    """A firmware update shows on the device without a restart, with no entity listening."""
    fake = FakeKraken()
    await _setup(hass, fake)
    calls = fake.meter_info_calls

    point = fake.meter_info["account"]["properties"][0]["electricityMeterPoints"][0]
    point["meters"][0]["smartDevices"][0]["firmwareVersion"] = "10203041"

    with _patch(fake):
        async_fire_time_changed(hass, dt_util.utcnow() + timedelta(hours=1))
        await hass.async_block_till_done()
        assert fake.meter_info_calls == calls  # not polled hourly
        async_fire_time_changed(hass, dt_util.utcnow() + timedelta(hours=25))
        await hass.async_block_till_done()

    assert fake.meter_info_calls == calls + 1
    assert _meter_device(hass, "electricity").sw_version == "10203041"
    # Whatever keeps the polling going must be callable: HA calls it each refresh
    assert "TypeError" not in caplog.text


async def test_daily_refresh_updates_device(
    hass: HomeAssistant, entity_registry_enabled_by_default
) -> None:
    """A firmware update shows on the device without a restart; a CAD unpairing turns off."""
    fake = FakeKraken()
    await _setup(hass, fake)
    calls = fake.meter_info_calls

    point = fake.meter_info["account"]["properties"][0]["electricityMeterPoints"][0]
    smart = point["meters"][0]["smartDevices"][0]
    smart["firmwareVersion"] = "10203041"
    smart["deviceNetwork"]["smartDevices"] = smart["deviceNetwork"]["smartDevices"][1:]

    with _patch(fake):
        async_fire_time_changed(hass, dt_util.utcnow() + timedelta(hours=1))
        await hass.async_block_till_done()
        assert fake.meter_info_calls == calls  # not polled hourly
        async_fire_time_changed(hass, dt_util.utcnow() + timedelta(hours=25))
        await hass.async_block_till_done()

    assert fake.meter_info_calls == calls + 1
    assert _meter_device(hass, "electricity").sw_version == "10203041"
    cad = _entity_id(
        hass, f"{ACCOUNT}_electricity_meter_consumer_access_device", "binary_sensor"
    )
    assert hass.states.get(cad).state == "off"
    assert hass.states.get(cad).attributes.get("model") is None


async def test_meter_info_failure_does_not_block_setup(
    hass: HomeAssistant, entity_registry_enabled_by_default
) -> None:
    """If the meter query fails, setup carries on and the diagnostics are unavailable."""
    fake = FakeKraken()
    fake.meter_info = UpdateFailed("KT-CT-0000")
    entry = await _setup(hass, fake)

    assert entry.state.value == "loaded"
    # Entities still exist for the supplied fuels, so they recover on the next poll
    status = _entity_id(hass, f"{ACCOUNT}_electricity_meter_status")
    assert hass.states.get(status).state == "unavailable"
    assert (
        hass.states.get(
            _entity_id(hass, f"{ACCOUNT}_electricity_meter_data_frequency")
        ).state
        == "unavailable"
    )
    # Live data still works
    assert (
        hass.states.get("sensor.e_on_next_electricity_meter_current_rate") is not None
    )

    fake.meter_info = copy.deepcopy(METER_INFO)
    with _patch(fake):
        async_fire_time_changed(hass, dt_util.utcnow() + timedelta(hours=25))
        await hass.async_block_till_done()
    assert hass.states.get(status).state == "commissioned"
    assert _meter_device(hass, "electricity").manufacturer == "Landis and Gyr"


def _first_meter(fake: FakeKraken) -> dict:
    point = fake.meter_info["account"]["properties"][0]["electricityMeterPoints"][0]
    return point["meters"][0]


async def _next_day(hass: HomeAssistant, fake: FakeKraken) -> None:
    with _patch(fake):
        async_fire_time_changed(hass, dt_util.utcnow() + timedelta(hours=25))
        await hass.async_block_till_done()


async def test_detail_left_out_keeps_its_value(hass: HomeAssistant) -> None:
    """E.ON omitting the smart device for a day doesn't blank the meter device."""
    fake = FakeKraken()
    await _setup(hass, fake)

    _first_meter(fake)["smartDevices"] = []
    await _next_day(hass, fake)

    elec = _meter_device(hass, "electricity")
    assert (elec.manufacturer, elec.model_id, elec.sw_version) == (
        "Landis and Gyr",
        "00010001",
        "10203040",
    )


async def test_exchanged_meter_keeps_nothing_of_the_old_one(
    hass: HomeAssistant,
) -> None:
    """A new serial number replaces every detail, including ones not yet known."""
    fake = FakeKraken()
    await _setup(hass, fake)

    meter = _first_meter(fake)
    meter["serialNumber"] = "22E0000002"
    meter["smartDevices"] = []
    await _next_day(hass, fake)

    elec = _meter_device(hass, "electricity")
    assert (elec.serial_number, elec.manufacturer, elec.sw_version) == (
        "22E0000002",
        None,
        None,
    )


def _point(id_key: str, mpxn: str, serial: str) -> dict:
    return {id_key: mpxn, "meters": [{"serialNumber": serial}]}


def test_only_meters_on_an_active_import_agreement() -> None:
    """Export points and an old home's meters, listed first, are passed over."""
    old_home = {
        "electricityMeterPoints": [_point("mpan", "OLD", "S-OLD")],
        "gasMeterPoints": [_point("mprn", "OLD-GAS", "G-OLD")],
    }
    home = {
        "electricityMeterPoints": [
            _point("mpan", "EXPORT", "S-EXPORT"),
            _point("mpan", "IMPORT", "S-IMPORT"),
        ]
    }
    info = parse_meter_info(
        {
            "account": {
                "electricityAgreements": [
                    _agreement("mpan", "EXPORT", export=True),
                    _agreement("mpan", "IMPORT"),
                ],
                "gasAgreements": [],
                "properties": [old_home, home],
            }
        }
    )
    assert list(info.meters) == ["electricity"]
    assert info.meters["electricity"].serial_number == "S-IMPORT"


async def test_failed_meter_query_is_retried_within_the_hour(
    hass: HomeAssistant,
) -> None:
    """A new install gets its meter details an hour later, not a day later."""
    fake = FakeKraken()
    fake.meter_info = UpdateFailed("KT-CT-0000")
    await _setup(hass, fake)
    assert _meter_device(hass, "electricity").manufacturer is None

    fake.meter_info = copy.deepcopy(METER_INFO)
    with _patch(fake):
        async_fire_time_changed(hass, dt_util.utcnow() + timedelta(minutes=61))
        await hass.async_block_till_done()
    assert _meter_device(hass, "electricity").manufacturer == "Landis and Gyr"

    # Back to daily once it has worked
    calls = fake.meter_info_calls
    with _patch(fake):
        async_fire_time_changed(hass, dt_util.utcnow() + timedelta(minutes=125))
        await hass.async_block_till_done()
    assert fake.meter_info_calls == calls


async def test_data_preferences_error_keeps_the_meter_details(
    hass: HomeAssistant, entity_registry_enabled_by_default
) -> None:
    """The frequency is unknown, but the meters are still described."""
    fake = FakeKraken()
    fake.preferences_error = UpdateFailed("KT-CT-0000")
    await _setup(hass, fake)

    assert _meter_device(hass, "electricity").manufacturer == "Landis and Gyr"
    frequency = _entity_id(hass, f"{ACCOUNT}_electricity_meter_data_frequency")
    assert hass.states.get(frequency).state == "unknown"

    fake.preferences_error = None
    with _patch(fake):
        async_fire_time_changed(hass, dt_util.utcnow() + timedelta(minutes=61))
        await hass.async_block_till_done()
    assert hass.states.get(frequency).state == "half_hourly"
