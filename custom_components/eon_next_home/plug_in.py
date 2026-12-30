"""Which sensors can't serve as the plug-in sensor."""

from __future__ import annotations

from homeassistant.components.sensor import ATTR_STATE_CLASS, SensorDeviceClass
from homeassistant.const import ATTR_DEVICE_CLASS, ATTR_UNIT_OF_MEASUREMENT
from homeassistant.core import HomeAssistant, State
from homeassistant.helpers.entity import entity_sources


def is_measurement(hass: HomeAssistant, state: State) -> bool:
    """Whether the sensor gives a figure or a time rather than a cable's state.

    A power or energy sensor, say, changes all the time while a car charges, so
    as the plug-in sensor it would keep E.ON polled every few minutes.
    """
    return (
        ATTR_UNIT_OF_MEASUREMENT in state.attributes
        or ATTR_STATE_CLASS in state.attributes
        or state.attributes.get(ATTR_DEVICE_CLASS)
        # uptime by name: older Home Assistant versions have no constant for it
        in (SensorDeviceClass.TIMESTAMP, SensorDeviceClass.DATE, "uptime")
        # Home Assistant's own clock sensors have nothing in their attributes
        # to tell them by
        or entity_sources(hass).get(state.entity_id, {}).get("domain") == "time_date"
    )
