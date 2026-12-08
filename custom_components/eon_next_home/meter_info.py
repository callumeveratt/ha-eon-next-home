"""Smart meter details: make, model, firmware and how E.ON Next collects readings.

These change rarely (a firmware update, a meter exchange, a new in-home
display), so they are fetched once at setup and then once a day.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from datetime import timedelta
from typing import Any

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers.entity import EntityCategory
from homeassistant.helpers.update_coordinator import (
    CoordinatorEntity,
    DataUpdateCoordinator,
    UpdateFailed,
)

from .const import ATTRIBUTION, DOMAIN
from .coordinator import EonNextEVCoordinator
from .energy import FUELS, EonNextTariffCoordinator, meter_identifier

_LOGGER = logging.getLogger(__name__)

METER_INFO_SCAN_INTERVAL = timedelta(hours=24)
# After a failure, so a new install doesn't have bare meter devices for a day
METER_INFO_RETRY_INTERVAL = timedelta(hours=1)

_SMART_DEVICE_FIELDS = "type status manufacturer model firmwareVersion"

QUERY_METER_INFO = f"""
query GetMeterInfo($accountNumber: String!) {{
  account(accountNumber: $accountNumber) {{
    electricityAgreements(active: true) {{
      meterPoint {{ mpan }}
      tariff {{ ... on TariffType {{ isExport }} }}
    }}
    gasAgreements(active: true) {{
      meterPoint {{ mprn }}
    }}
    properties {{
      electricityMeterPoints {{
        mpan
        meters(includeInactive: false) {{
          serialNumber
          meterType
          smartDevices {{
            {_SMART_DEVICE_FIELDS}
            paymentMode
            deviceNetwork {{ smartDevices {{ {_SMART_DEVICE_FIELDS} }} }}
          }}
        }}
      }}
      gasMeterPoints {{
        mprn
        meters(includeInactive: false) {{
          serialNumber
          mechanism
          smartDevices {{ {_SMART_DEVICE_FIELDS} paymentMode }}
        }}
      }}
    }}
  }}
}}
"""

# Asked on its own, so an error here doesn't lose the meter details
QUERY_DATA_PREFERENCES = """
query GetDataPreferences($accountNumber: String!) {
  smartMeterDataPreferences(accountNumber: $accountNumber) {
    readingFrequency
  }
}
"""

# The smart device type that is the meter itself, per fuel (GBCS device types)
_METER_DEVICE_TYPES = {"electricity": "ESME", "gas": "GSME"}
# Consumer access device: a third-party reader on the meter's home area network
_CAD = "CAD"


@dataclass(frozen=True)
class SmartDevice:
    """One device on the smart meter's home area network (HAN)."""

    type: str | None
    status: str | None
    manufacturer: str | None
    model: str | None
    firmware: str | None


@dataclass(frozen=True)
class MeterDetails:
    """The active meter for one fuel."""

    fuel: str
    mpxn: str | None  # MPAN for electricity, MPRN for gas
    serial_number: str | None
    smets: str | None  # SMETS1 / SMETS2, or E.ON's own code if unrecognised
    device: SmartDevice | None  # the meter's own smart device, if it is smart
    payment_mode: str | None


@dataclass
class MeterInfo:
    """Everything the meter information coordinator knows."""

    meters: dict[str, MeterDetails] = field(default_factory=dict)
    # Everything on the electricity meter's home area network
    network: list[SmartDevice] = field(default_factory=list)
    reading_frequency: str | None = None

    @property
    def consumer_access_device(self) -> SmartDevice | None:
        """The paired consumer access device, if there is one."""
        return next((d for d in self.network if d.type == _CAD), None)


def _manufacturer(value: Any) -> str | None:
    """'1063 - Landis and Gyr' -> 'Landis and Gyr' (drops the GBCS manufacturer id)."""
    if not isinstance(value, str) or not value.strip():
        return None
    return value.split(" - ", 1)[-1].strip()


def _text(value: Any) -> str | None:
    return value.strip() if isinstance(value, str) and value.strip() else None


def _smets(code: Any) -> str | None:
    """Electricity meterType (e.g. S2A) or gas mechanism (e.g. S2) -> SMETS version."""
    code = _text(code)
    if code is None:
        return None
    for prefix, version in (("S2", "SMETS2"), ("S1", "SMETS1")):
        if code.upper().startswith(prefix):
            return version
    return code


def _smart_device(node: dict[str, Any]) -> SmartDevice:
    return SmartDevice(
        type=_text(node.get("type")),
        status=_text(node.get("status")),
        manufacturer=_manufacturer(node.get("manufacturer")),
        model=_text(node.get("model")),
        firmware=_text(node.get("firmwareVersion")),
    )


def _parse_meter(
    fuel: str, mpxn: str | None, meter: dict[str, Any]
) -> tuple[MeterDetails, list[SmartDevice]]:
    """Return the meter's details and the devices on its home area network."""
    nodes = meter.get("smartDevices") or []
    own = next(
        (n for n in nodes if n.get("type") == _METER_DEVICE_TYPES[fuel]),
        nodes[0] if nodes else None,
    )
    network = [
        _smart_device(n)
        for n in ((own or {}).get("deviceNetwork") or {}).get("smartDevices") or []
    ]
    details = MeterDetails(
        fuel=fuel,
        mpxn=_text(mpxn),
        serial_number=_text(meter.get("serialNumber")),
        smets=_smets(meter.get("meterType") or meter.get("mechanism")),
        device=_smart_device(own) if own else None,
        payment_mode=_text((own or {}).get("paymentMode")),
    )
    return details, network


def _supplied_points(account: dict[str, Any], key: str, id_key: str) -> set[str]:
    """The MPANs or MPRNs on the active import agreements."""
    return {
        (a.get("meterPoint") or {}).get(id_key)
        for a in account.get(key) or []
        if not (a.get("tariff") or {}).get("isExport")
    } - {None}


def parse_meter_info(data: dict[str, Any]) -> MeterInfo:
    """Turn the GetMeterInfo answer into MeterInfo.

    Only meter points with an active import agreement count: the account can also
    list an export point, or the meters of a home since moved out of. Uses the
    first active meter found on them for each fuel.
    """
    info = MeterInfo(
        reading_frequency=_text(
            (data.get("smartMeterDataPreferences") or {}).get("readingFrequency")
        )
    )
    account = data.get("account") or {}
    for fuel, agreements_key, points_key, id_key in (
        ("electricity", "electricityAgreements", "electricityMeterPoints", "mpan"),
        ("gas", "gasAgreements", "gasMeterPoints", "mprn"),
    ):
        supplied = _supplied_points(account, agreements_key, id_key)
        for prop in account.get("properties") or []:
            for point in prop.get(points_key) or []:
                if point.get(id_key) not in supplied:
                    continue
                for meter in point.get("meters") or []:
                    if fuel in info.meters:
                        break
                    details, network = _parse_meter(fuel, point.get(id_key), meter)
                    info.meters[fuel] = details
                    if network and not info.network:
                        info.network = network
    return info


def meter_fuels(
    coordinator: EonNextMeterInfoCoordinator, supplied: list[str]
) -> list[str]:
    """Fuels to create meter entities for: the meters found, else the fuels supplied."""
    found = list(coordinator.data.meters) if coordinator.data else []
    return found or list(supplied)


def device_identifiers(hass: HomeAssistant, entry: ConfigEntry) -> set[tuple[str, str]]:
    """The identifiers of the devices this entry has now."""
    devices = dr.async_entries_for_config_entry(dr.async_get(hass), entry.entry_id)
    return {i for d in devices for i in d.identifiers}


def place_new_meter_devices(
    hass: HomeAssistant,
    entry: ConfigEntry,
    account_number: str,
    existing: set[tuple[str, str]],
) -> None:
    """Give newly created meter devices the energy device's area and labels.

    A meter's entities used to be on the energy device, so without this they'd
    drop out of its area and labels on upgrade. `existing` is what
    device_identifiers returned before the platforms were set up: a device that
    was already there is left as the user has it. Call after the platforms are
    set up, so the new entity ids don't take the area's name.
    """
    registry = dr.async_get(hass)
    devices = dr.async_entries_for_config_entry(registry, entry.entry_id)
    energy = next(
        (d for d in devices if (DOMAIN, f"{account_number}_energy") in d.identifiers),
        None,
    )
    if energy is None:
        return
    new = {meter_identifier(account_number, fuel) for fuel in FUELS} - existing
    for meter in devices:
        if new & meter.identifiers:
            registry.async_update_device(
                meter.id, area_id=energy.area_id, labels=energy.labels
            )


class EonNextMeterInfoCoordinator(DataUpdateCoordinator[MeterInfo]):
    """Fetches the smart meters' details once a day."""

    def __init__(
        self,
        hass: HomeAssistant,
        entry: ConfigEntry,
        ev: EonNextEVCoordinator,
        tariffs: EonNextTariffCoordinator,
    ) -> None:
        """Initialise the coordinator."""
        super().__init__(
            hass,
            _LOGGER,
            name=f"{DOMAIN}_meter_info",
            update_interval=METER_INFO_SCAN_INTERVAL,
        )
        self._entry = entry
        self._ev = ev
        self.tariffs = tariffs
        self.account_number = ev.account_number
        # Meter devices are created by the tariff entities, so they start with
        # the details known at the time
        tariffs.meter_info = self

    async def _async_update_data(self) -> MeterInfo:
        """Fetch the meters and keep their devices' details current."""
        variables = {"accountNumber": self.account_number}
        self.update_interval = METER_INFO_SCAN_INTERVAL
        try:
            meters = await self._ev.async_graphql_query(QUERY_METER_INFO, variables)
        except UpdateFailed:
            self.update_interval = METER_INFO_RETRY_INTERVAL
            raise
        try:
            preferences = await self._ev.async_graphql_query(
                QUERY_DATA_PREFERENCES, variables
            )
        except UpdateFailed as err:
            _LOGGER.debug("Couldn't read the data frequency: %s", err)
            self.update_interval = METER_INFO_RETRY_INTERVAL
            last = self.data.reading_frequency if self.data else None
            preferences = {"smartMeterDataPreferences": {"readingFrequency": last}}
        info = parse_meter_info({**meters, **preferences})
        self._sync_devices(info)
        return info

    def device_details(self, fuel: str) -> dict[str, Any]:
        """The meter's make, model, firmware and serial for its device."""
        return self._device_details((self.data.meters if self.data else {}).get(fuel))

    @staticmethod
    def _device_details(meter: MeterDetails | None) -> dict[str, Any]:
        device = meter.device if meter else None
        return {
            "manufacturer": device.manufacturer if device else None,
            "model": meter.smets if meter else None,
            "model_id": device.model if device else None,
            "sw_version": device.firmware if device else None,
            "serial_number": meter.serial_number if meter else None,
        }

    def _sync_devices(self, info: MeterInfo) -> None:
        """Update existing meter devices (e.g. after a firmware update or meter exchange).

        Entities only pass DeviceInfo when first added, so without this a change
        would not show until Home Assistant restarts.
        """
        registry = dr.async_get(self.hass)
        devices = dr.async_entries_for_config_entry(registry, self._entry.entry_id)
        for fuel in FUELS:
            identifier = meter_identifier(self.account_number, fuel)
            device = next((d for d in devices if identifier in d.identifiers), None)
            if device is None or fuel not in info.meters:
                continue
            details = self._device_details(info.meters[fuel])
            if details["serial_number"] in (None, device.serial_number):
                # Same meter: a detail E.ON left out this time keeps its value.
                # A new serial is a new meter, so nothing of the old one stays.
                details = {k: v for k, v in details.items() if v is not None}
            if any(getattr(device, k) != v for k, v in details.items()):
                registry.async_update_device(device.id, **details)


class EonNextMeterEntity(CoordinatorEntity[EonNextMeterInfoCoordinator]):
    """A diagnostic entity on one fuel's meter device, disabled by default."""

    _attr_attribution = ATTRIBUTION
    _attr_entity_category = EntityCategory.DIAGNOSTIC
    _attr_entity_registry_enabled_default = False
    _attr_has_entity_name = True

    def __init__(
        self, coordinator: EonNextMeterInfoCoordinator, fuel: str, key: str
    ) -> None:
        """Initialise the entity."""
        super().__init__(coordinator)
        self.fuel = fuel
        self._attr_unique_id = f"{coordinator.account_number}_{fuel}_meter_{key}"
        self._attr_device_info = coordinator.tariffs.meter_device_info(fuel)

    @property
    def meter(self) -> MeterDetails | None:
        """This fuel's meter, if E.ON Next reported one."""
        return (self.coordinator.data.meters if self.coordinator.data else {}).get(
            self.fuel
        )

    @property
    def available(self) -> bool:
        """Unavailable if the meter is no longer reported."""
        return super().available and self.meter is not None
