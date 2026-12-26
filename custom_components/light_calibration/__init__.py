"""Light Calibration: a measured color correction on top of any light."""

from __future__ import annotations

import voluptuous as vol

from homeassistant.config_entries import ConfigEntry
from homeassistant.const import Platform
from homeassistant.core import HomeAssistant, ServiceCall
from homeassistant.helpers import config_validation as cv
from homeassistant.helpers.typing import ConfigType

from .calibration import CalibrationData
from .const import DOMAIN

PLATFORMS = [Platform.LIGHT, Platform.NUMBER]

CONFIG_SCHEMA = cv.config_entry_only_config_schema(DOMAIN)

CALIBRATE_SENSOR_SCHEMA = vol.Schema(
    {
        vol.Required("sensor"): cv.entity_id,
        vol.Required("kelvin"): vol.All(vol.Coerce(int), vol.Range(min=2000, max=7000)),
    }
)


async def async_setup(hass: HomeAssistant, config: ConfigType) -> bool:
    data = CalibrationData(hass)
    await data.async_load()
    hass.data[DOMAIN] = data

    async def calibrate_sensor(call: ServiceCall) -> None:
        await data.async_calibrate_sensor(call.data["sensor"], call.data["kelvin"])

    hass.services.async_register(
        DOMAIN, "calibrate_sensor", calibrate_sensor, schema=CALIBRATE_SENSOR_SCHEMA
    )
    return True


async def async_setup_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
    return True


async def async_unload_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    return await hass.config_entries.async_unload_platforms(entry, PLATFORMS)


async def async_remove_entry(hass: HomeAssistant, entry: ConfigEntry) -> None:
    data: CalibrationData = hass.data[DOMAIN]
    data.profiles.pop(entry.entry_id, None)
    data.trims.pop(entry.entry_id, None)
    await data.async_save()
