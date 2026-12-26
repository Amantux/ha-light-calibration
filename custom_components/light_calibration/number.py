"""Sliders to fine-tune a calibrated light by eye."""

from __future__ import annotations

from homeassistant.components.light import color_supported
from homeassistant.components.number import NumberEntity, NumberMode
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import PERCENTAGE, EntityCategory
from homeassistant.core import HomeAssistant
from homeassistant.helpers.device_registry import DeviceInfo

from .calibration import CalibrationData
from .const import (
    CONF_MODES,
    DOMAIN,
    TRIM_BRIGHTNESS,
    TRIM_COLOR_PINK,
    TRIM_COLOR_WARM,
    TRIM_WHITE_PINK,
    TRIM_WHITE_WARM,
)


async def async_setup_entry(
    hass: HomeAssistant, entry: ConfigEntry, async_add_entities
) -> None:
    keys = [TRIM_WHITE_WARM, TRIM_WHITE_PINK]
    if color_supported(entry.data[CONF_MODES]):
        keys += [TRIM_COLOR_WARM, TRIM_COLOR_PINK]
    keys.append(TRIM_BRIGHTNESS)
    async_add_entities(TrimNumber(hass.data[DOMAIN], entry, key) for key in keys)


class TrimNumber(NumberEntity):
    """One by-eye adjustment. Zero leaves the calibration as measured."""

    _attr_should_poll = False
    _attr_has_entity_name = True
    _attr_entity_category = EntityCategory.CONFIG
    _attr_mode = NumberMode.SLIDER
    _attr_native_step = 1

    def __init__(self, data: CalibrationData, entry: ConfigEntry, key: str) -> None:
        self._data = data
        self._light_id = entry.entry_id
        self._key = key
        self._attr_translation_key = key
        self._attr_unique_id = f"{entry.entry_id}_{key}"
        self._attr_device_info = DeviceInfo(identifiers={(DOMAIN, entry.entry_id)})
        limit = 50 if key == TRIM_BRIGHTNESS else 100
        self._attr_native_min_value, self._attr_native_max_value = -limit, limit
        if key == TRIM_BRIGHTNESS:
            self._attr_native_unit_of_measurement = PERCENTAGE

    @property
    def native_value(self) -> float:
        return self._data.trims.get(self._light_id, {}).get(self._key, 0)

    async def async_set_native_value(self, value: float) -> None:
        self._data.trims.setdefault(self._light_id, {})[self._key] = value
        self.async_write_ha_state()
        await self._data.async_save()
        await self._data.async_refresh(self._light_id)
