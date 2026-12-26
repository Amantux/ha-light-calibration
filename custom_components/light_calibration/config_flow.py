"""Config flow for Light Calibration: one entry per lamp."""

from __future__ import annotations

from typing import Any

import voluptuous as vol

from homeassistant.components.light import (
    ATTR_MAX_COLOR_TEMP_KELVIN,
    ATTR_MIN_COLOR_TEMP_KELVIN,
    ATTR_SUPPORTED_COLOR_MODES,
    ColorMode,
    color_supported,
    color_temp_supported,
)
from homeassistant.config_entries import (
    ConfigEntry,
    ConfigFlow,
    ConfigFlowResult,
    OptionsFlow,
    OptionsFlowWithReload,
)
from homeassistant.core import callback
from homeassistant.helpers import entity_registry as er, selector

from .const import (
    CONF_BRIGHTNESS_GROUP,
    CONF_MAX_KELVIN,
    CONF_MIN_KELVIN,
    CONF_MODES,
    CONF_SOURCE,
    DEFAULT_BRIGHTNESS_GROUP,
    DEFAULT_MAX_KELVIN,
    DEFAULT_MIN_KELVIN,
    DOMAIN,
)


def _group_field(value: str) -> dict:
    """An optional text field, which may be cleared to turn matching off."""
    return {
        vol.Optional(
            CONF_BRIGHTNESS_GROUP, description={"suggested_value": value}
        ): selector.TextSelector()
    }


def _group_options(user_input: dict[str, Any]) -> dict[str, str]:
    return {CONF_BRIGHTNESS_GROUP: user_input.get(CONF_BRIGHTNESS_GROUP, "").strip()}


class LightCalibrationConfigFlow(ConfigFlow, domain=DOMAIN):
    """Choose the lamp to put a calibration on."""

    VERSION = 1

    @staticmethod
    @callback
    def async_get_options_flow(config_entry: ConfigEntry) -> OptionsFlow:
        return LightCalibrationOptionsFlow()

    async def async_step_user(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        errors: dict[str, str] = {}
        if user_input is not None:
            entity_id = user_input[CONF_SOURCE]
            entry = er.async_get(self.hass).async_get(entity_id)
            state = self.hass.states.get(entity_id)
            attributes = state.attributes if state else {}
            modes = attributes.get(ATTR_SUPPORTED_COLOR_MODES) or []
            if entry and entry.platform == DOMAIN:
                errors["base"] = "already_calibrated"
            elif not (color_supported(modes) or color_temp_supported(modes)):
                errors["base"] = "no_color"
            else:
                source = entry.id if entry else entity_id
                await self.async_set_unique_id(source)
                self._abort_if_unique_id_configured()
                return self.async_create_entry(
                    title=f"{state.name} calibrated",
                    data={
                        CONF_SOURCE: source,
                        CONF_MODES: [str(ColorMode(mode)) for mode in modes],
                        CONF_MIN_KELVIN: attributes.get(ATTR_MIN_COLOR_TEMP_KELVIN)
                        or DEFAULT_MIN_KELVIN,
                        CONF_MAX_KELVIN: attributes.get(ATTR_MAX_COLOR_TEMP_KELVIN)
                        or DEFAULT_MAX_KELVIN,
                    },
                    options=_group_options(user_input),
                )
        return self.async_show_form(
            step_id="user",
            data_schema=vol.Schema(
                {
                    vol.Required(CONF_SOURCE): selector.EntitySelector(
                        selector.EntitySelectorConfig(domain="light")
                    ),
                    **_group_field(DEFAULT_BRIGHTNESS_GROUP),
                }
            ),
            errors=errors,
        )


class LightCalibrationOptionsFlow(OptionsFlowWithReload):
    """Change which lamps this one matches in brightness."""

    async def async_step_init(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        if user_input is not None:
            return self.async_create_entry(data=_group_options(user_input))
        group = self.config_entry.options.get(CONF_BRIGHTNESS_GROUP, "")
        return self.async_show_form(
            step_id="init", data_schema=vol.Schema(_group_field(group))
        )
