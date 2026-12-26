"""The calibrated light: takes any Home Assistant color and corrects it for one lamp."""

from __future__ import annotations

from typing import Any

import voluptuous as vol

from homeassistant.components import persistent_notification
from homeassistant.components.light import (
    ATTR_BRIGHTNESS,
    ATTR_COLOR_MODE,
    ATTR_COLOR_TEMP_KELVIN,
    ATTR_TRANSITION,
    ATTR_XY_COLOR,
    DOMAIN as LIGHT_DOMAIN,
    ColorMode,
    LightEntity,
    LightEntityFeature,
    color_supported,
    color_temp_supported,
)
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import (
    ATTR_ENTITY_ID,
    SERVICE_TURN_OFF,
    SERVICE_TURN_ON,
    STATE_ON,
    STATE_UNAVAILABLE,
)
from homeassistant.core import HomeAssistant, SupportsResponse, callback
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import entity_platform, entity_registry as er
from homeassistant.helpers.event import async_track_state_change_event
from homeassistant.helpers.restore_state import RestoreEntity
from homeassistant.util import color as color_util

from .calibration import CalibrationData
from .color_model import (
    ChannelModel,
    ColorBoxModel,
    Vec,
    color_error,
    kelvin_to_xy,
    xyz_to_xy,
)
from .const import (
    CONF_BRIGHTNESS_GROUP,
    CONF_MAX_KELVIN,
    CONF_MIN_KELVIN,
    CONF_MODES,
    CONF_SOURCE,
    DEFAULT_MAX_KELVIN,
    DEFAULT_MIN_KELVIN,
    DOMAIN,
)

CHANNEL_COUNT = {"rgb": 3, "rgbw": 4, "rgbww": 5}
CURVE_STEPS = (0.05, 0.1, 0.25, 0.5, 0.75, 1.0)
# If all LEDs together miss the prediction by more than this, the lamp does not
# really drive its LEDs independently.
MAX_MIX_ERROR = 0.03


async def async_setup_entry(
    hass: HomeAssistant, entry: ConfigEntry, async_add_entities
) -> None:
    source = er.async_resolve_entity_id(er.async_get(hass), entry.data[CONF_SOURCE])
    if source is None:
        raise HomeAssistantError("The original light no longer exists")
    async_add_entities([CalibratedLight(hass.data[DOMAIN], entry, source)])

    platform = entity_platform.async_get_current_platform()
    platform.async_register_entity_service(
        "calibrate",
        {vol.Optional("method", default="auto"): vol.In(["auto", "channels", "colors"])},
        "async_calibrate",
    )
    platform.async_register_entity_service(
        "verify", None, "async_verify", supports_response=SupportsResponse.OPTIONAL
    )


class CalibratedLight(LightEntity, RestoreEntity):
    """A light that shows the requested color instead of the lamp's idea of it."""

    _attr_should_poll = False
    _attr_supported_features = LightEntityFeature.TRANSITION

    def __init__(self, data: CalibrationData, entry: ConfigEntry, source: str) -> None:
        self._data = data
        self._source = source
        self._profile_id = entry.entry_id
        self._group: str = entry.options.get(CONF_BRIGHTNESS_GROUP, "")
        self._source_modes = {ColorMode(mode) for mode in entry.data[CONF_MODES]}
        self._busy = False
        self._attr_unique_id = entry.entry_id
        self._attr_name = entry.title
        self._attr_brightness = 255

        has_color = color_supported(self._source_modes)
        has_white = color_temp_supported(self._source_modes)
        self._attr_supported_color_modes = {ColorMode.COLOR_TEMP}
        self._attr_color_mode = ColorMode.COLOR_TEMP
        self._attr_color_temp_kelvin = 2700
        if has_color:
            self._attr_supported_color_modes.add(ColorMode.XY)
        # Lamps with a color range can mix whites themselves, outside their own limits.
        self._attr_min_color_temp_kelvin = (
            entry.data[CONF_MIN_KELVIN] if has_white else DEFAULT_MIN_KELVIN
        )
        self._attr_max_color_temp_kelvin = (
            entry.data[CONF_MAX_KELVIN] if has_white else DEFAULT_MAX_KELVIN
        )
        self._model: ChannelModel | ColorBoxModel | None = None
        self._channel_mode: str | None = None

    # --- State ---------------------------------------------------------------

    async def async_added_to_hass(self) -> None:
        self._load_profile()
        self.async_on_remove(lambda: self._data.models.pop(self._profile_id, None))
        if (last := await self.async_get_last_state()) is not None:
            attributes = last.attributes
            self._attr_brightness = attributes.get(ATTR_BRIGHTNESS) or 255
            if attributes.get(ATTR_COLOR_MODE) == ColorMode.XY and attributes.get(ATTR_XY_COLOR):
                self._set_target(xy=tuple(attributes[ATTR_XY_COLOR]))
            elif attributes.get(ATTR_COLOR_TEMP_KELVIN):
                self._set_target(kelvin=attributes[ATTR_COLOR_TEMP_KELVIN])

        @callback
        def source_changed(_event) -> None:
            if not self._busy:
                self._sync_source()
                self.async_write_ha_state()

        self.async_on_remove(
            async_track_state_change_event(self.hass, self._source, source_changed)
        )
        self._sync_source()

    @callback
    def _sync_source(self) -> None:
        state = self.hass.states.get(self._source)
        self._attr_available = state is not None and state.state != STATE_UNAVAILABLE
        self._attr_is_on = state is not None and state.state == STATE_ON

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        method = {ChannelModel: "channels", ColorBoxModel: "colors"}.get(type(self._model))
        return {
            "source": self._source,
            "calibration": method or "not calibrated",
            "brightness_group": self._group or None,
        }

    def _set_target(
        self, xy: tuple[float, float] | None = None, kelvin: int | None = None
    ) -> None:
        if xy is not None and ColorMode.XY in self.supported_color_modes:
            self._attr_color_mode = ColorMode.XY
            self._attr_xy_color = xy
            self._attr_color_temp_kelvin = None
        elif kelvin is not None:
            self._attr_color_mode = ColorMode.COLOR_TEMP
            self._attr_xy_color = None
            self._attr_color_temp_kelvin = kelvin

    # --- Control -------------------------------------------------------------

    async def async_turn_on(self, **kwargs: Any) -> None:
        if self._busy:
            raise HomeAssistantError(f"{self.name} is being measured")
        self._attr_brightness = kwargs.get(ATTR_BRIGHTNESS, self._attr_brightness) or 255
        self._set_target(kwargs.get(ATTR_XY_COLOR), kwargs.get(ATTR_COLOR_TEMP_KELVIN))
        extra = {k: kwargs[k] for k in (ATTR_TRANSITION,) if k in kwargs}
        # Solving a new color takes a moment per lamp, so keep it off the event loop.
        command = await self.hass.async_add_executor_job(
            self._command,
            self._attr_xy_color,
            self._attr_color_temp_kelvin,
            self._attr_brightness,
        )
        await self._send(command | extra)
        self._attr_is_on = True
        self.async_write_ha_state()

    async def async_turn_off(self, **kwargs: Any) -> None:
        if self._busy:
            raise HomeAssistantError(f"{self.name} is being measured")
        extra = {k: kwargs[k] for k in (ATTR_TRANSITION,) if k in kwargs}
        await self._call(SERVICE_TURN_OFF, extra)
        self._attr_is_on = False
        self.async_write_ha_state()

    async def _call(self, service: str, data: dict[str, Any]) -> None:
        await self.hass.services.async_call(
            LIGHT_DOMAIN,
            service,
            {ATTR_ENTITY_ID: self._source, **data},
            blocking=True,
            context=self._context,
        )

    async def _send(self, command: dict[str, Any]) -> None:
        await self._call(SERVICE_TURN_ON, command)

    @staticmethod
    def _uncorrected(
        xy: tuple[float, float] | None, kelvin: int | None, brightness: int
    ) -> dict[str, Any]:
        color = {ATTR_COLOR_TEMP_KELVIN: kelvin} if xy is None else {ATTR_XY_COLOR: xy}
        return color | {ATTR_BRIGHTNESS: brightness}

    def _command(
        self, xy: tuple[float, float] | None, kelvin: int | None, brightness: int
    ) -> dict[str, Any]:
        """Translate a wanted color into what this lamp must be told."""
        model = self._model
        if model is None:
            return self._uncorrected(xy, kelvin, brightness)
        white = xy is None
        target = kelvin_to_xy(kelvin) if white else tuple(xy)
        # Aim for a share of what the whole group can reach, not of this lamp's best.
        level = self._goal_luminance(target, white, brightness) / model.max_luminance(
            target, white
        )
        if isinstance(model, ChannelModel):
            return self._channel_command(model.drive(target, level))
        kind, value, _ = model.request(target, white)
        asked = max(1, round(255 * model.brightness(level)))
        if kind == "kelvin":
            return self._uncorrected(None, value, asked)
        return self._uncorrected(value, None, asked)

    def _goal_luminance(
        self, target: tuple[float, float], white: bool, brightness: int
    ) -> float:
        """Luminance wanted for a brightness, in sensor units."""
        full = self._model.max_luminance(target, white)
        if self._group:
            shared = self._data.shared_luminance(self._group, target, white)
            full = min(full, shared) if shared is not None else full
        return full * brightness / 255

    def _channel_command(self, drives: Vec) -> dict[str, Any]:
        """Send the strongest LED as brightness and the rest relative to it."""
        drives = drives + [0.0] * (CHANNEL_COUNT[self._channel_mode] - len(drives))
        peak = max(max(drives), 1 / 255)
        return {
            f"{self._channel_mode}_color": [round(255 * d / peak) for d in drives]
            if max(drives) > 0
            else [255] * len(drives),
            ATTR_BRIGHTNESS: max(1, round(255 * peak)),
        }

    # --- Measurement ---------------------------------------------------------

    def _load_profile(self) -> None:
        profile = self._data.profiles.get(self._profile_id)
        if profile is None:
            self._model = None
        elif profile["method"] == "channels":
            self._channel_mode = profile["mode"]
            self._model = ChannelModel(profile["channels"])
        else:
            self._model = ColorBoxModel(
                profile["colors"], profile["whites"], profile["curve"]
            )
        if self._model is None:
            self._data.models.pop(self._profile_id, None)
        else:
            self._data.models[self._profile_id] = (self._group, self._model)

    async def _with_sensor(self, measure) -> Any:
        """Run a measurement with exclusive use of the sensor, then restore the lamp."""
        if not self._data.gains:
            raise HomeAssistantError(
                "Run the light_calibration.calibrate_sensor action first"
            )
        async with self._data.lock:
            was_on = self._attr_is_on
            self._busy = True
            try:
                await self._call(SERVICE_TURN_OFF, {ATTR_TRANSITION: 0})
                dark = await self._data.async_read_bands()
                return await measure(dark)
            finally:
                self._busy = False
                if was_on:
                    await self._send(
                        self._command(
                            self._attr_xy_color,
                            self._attr_color_temp_kelvin,
                            self._attr_brightness,
                        )
                    )
                else:
                    await self._call(SERVICE_TURN_OFF, {})
                self._sync_source()
                self.async_write_ha_state()

    async def _measure(self, command: dict, dark: Vec, need_signal: bool = True) -> Vec:
        await self._send(command | {ATTR_TRANSITION: 0})
        return await self._data.async_read_xyz(dark, need_signal)

    def _pick_channel_mode(self) -> str | None:
        for mode in (ColorMode.RGBWW, ColorMode.RGBW):
            if mode in self._source_modes:
                return mode.value
        # With a color temperature mode there are white LEDs that RGB cannot reach.
        if self._source_modes == {ColorMode.RGB}:
            return ColorMode.RGB.value
        return None

    async def async_calibrate(self, method: str) -> None:
        """Measure this lamp and store its correction."""
        mode = self._pick_channel_mode()
        if method == "channels" and mode is None:
            raise HomeAssistantError("This light does not offer control of each LED")

        async def measure(dark: Vec) -> dict:
            if mode is not None and method != "colors":
                profile = await self._measure_channels(mode, dark, method == "channels")
                if profile is not None:
                    return profile
            return await self._measure_colors(dark)

        self._data.profiles[self._profile_id] = await self._with_sensor(measure)
        await self._data.async_save()
        self._load_profile()
        if self._attr_is_on:
            await self.async_turn_on()
        self.async_write_ha_state()
        persistent_notification.async_create(
            self.hass,
            f"{self.name} is calibrated. Run light_calibration.verify to check the result.",
            "Light Calibration",
            f"{DOMAIN}_{self._profile_id}",
        )

    async def _measure_channels(self, mode: str, dark: Vec, force: bool) -> dict | None:
        count = CHANNEL_COUNT[mode]
        channels = []
        for index in range(count):
            color = [255 if i == index else 0 for i in range(count)]
            curve = []
            for step in reversed(CURVE_STEPS):
                xyz = await self._measure(
                    {f"{mode}_color": color, ATTR_BRIGHTNESS: round(255 * step)},
                    dark,
                    need_signal=step == 1.0,
                )
                if step == 1.0:
                    full = xyz
                # Total signal rather than Y, which is weak for blue.
                curve.append([round(255 * step) / 255, min(1.0, sum(xyz) / sum(full))])
            channels.append({"xyz": full, "curve": curve[::-1]})

        together = await self._measure(
            {f"{mode}_color": [255] * count, ATTR_BRIGHTNESS: 255}, dark
        )
        expected = [sum(c["xyz"][i] for c in channels) for i in range(3)]
        mix_error = color_error(xyz_to_xy(together), xyz_to_xy(expected))
        if mix_error > MAX_MIX_ERROR and not force:
            if count == 3:
                return None
            # Typically the white LEDs switch off when a color LED is on. Mix every
            # color from red, green and blue, which do work together.
            channels = channels[:3]
        return {"method": "channels", "mode": mode, "channels": channels}

    async def _measure_colors(self, dark: Vec) -> dict:
        colors: list[Vec] = []
        whites: list[Vec] = []
        if color_supported(self._source_modes):
            requests = [(0, 0)]
            requests += [(hue, 25) for hue in range(0, 360, 60)]
            requests += [(hue, 50) for hue in range(0, 360, 30)]
            requests += [(hue, 75) for hue in range(0, 360, 30)]
            requests += [(hue, 100) for hue in range(0, 360, 20)]
            for hs in requests:
                xy = color_util.color_hs_to_xy(*hs)
                xyz = await self._measure(self._uncorrected(xy, None, 255), dark)
                colors.append([*xy, *xyz_to_xy(xyz), xyz[1]])
        if color_temp_supported(self._source_modes):
            low, high = self._attr_min_color_temp_kelvin, self._attr_max_color_temp_kelvin
            for step in range(7):
                kelvin = round(low + (high - low) * step / 6)
                xyz = await self._measure(self._uncorrected(None, kelvin, 255), dark)
                whites.append([kelvin, *xyz_to_xy(xyz), xyz[1]])

        if whites:
            kelvin, full = whites[len(whites) // 2][0], whites[len(whites) // 2][3]
            request = (None, kelvin)
        else:
            request, full = ((colors[0][0], colors[0][1]), None), colors[0][4]
        curve = [[1.0, 1.0]]
        for step in CURVE_STEPS[:-1]:
            brightness = round(255 * step)
            xyz = await self._measure(
                self._uncorrected(*request, brightness), dark, need_signal=False
            )
            curve.append([brightness / 255, min(1.0, xyz[1] / full)])
        return {"method": "colors", "colors": colors, "whites": whites, "curve": curve}

    async def async_verify(self) -> dict[str, Any]:
        """Measure some colors with and without the correction."""
        targets: list[tuple[str, tuple[float, float] | None, int | None]] = [
            (f"{k} K", None, k)
            for k in (2700, 4000, 6000)
            if self._attr_min_color_temp_kelvin <= k <= self._attr_max_color_temp_kelvin
        ]
        if ColorMode.XY in self.supported_color_modes:
            targets += [
                (f"hue {h}, saturation {s}", color_util.color_hs_to_xy(h, s), None)
                for h, s in ((0, 60), (35, 70), (120, 50), (210, 50), (280, 50))
            ]

        async def measure(dark: Vec) -> list[dict[str, Any]]:
            rows = []
            for name, xy, kelvin in targets:
                goal = xy if xy is not None else kelvin_to_xy(kelvin)
                row: dict[str, Any] = {"color": name}
                for key, build in (("before", self._uncorrected), ("after", self._command)):
                    xyz = await self._measure(build(xy, kelvin, 200), dark)
                    row[key] = round(color_error(xyz_to_xy(xyz), goal), 4)
                if self._model is not None:
                    wanted = self._goal_luminance(tuple(goal), xy is None, 200)
                    row["brightness_error_percent"] = round(100 * (xyz[1] / wanted - 1), 1)
                rows.append(row)
            return rows

        rows = await self._with_sensor(measure)
        return {
            "average_before": round(sum(r["before"] for r in rows) / len(rows), 4),
            "average_after": round(sum(r["after"] for r in rows) / len(rows), 4),
            "colors": rows,
        }
