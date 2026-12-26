"""The calibrated light: takes any Home Assistant color and corrects it for one lamp."""

from __future__ import annotations

from math import ceil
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
from homeassistant.helpers import (
    config_validation as cv,
    entity_platform,
    entity_registry as er,
)
from homeassistant.helpers.device_registry import DeviceEntryType, DeviceInfo
from homeassistant.helpers.event import async_track_state_change_event
from homeassistant.helpers.restore_state import RestoreEntity
from homeassistant.util import color as color_util, dt as dt_util

from .calibration import CalibrationData
from .color_model import (
    ChannelModel,
    ColorBoxModel,
    Vec,
    color_error,
    kelvin_to_xy,
    refine_color,
    trim_color,
    uv_to_xy,
    xy_to_uv,
    xyz_to_xy,
)
from .const import (
    ALIGN_BOTH,
    ALIGN_BRIGHTNESS,
    ALIGN_COLOR,
    CONF_ALIGN,
    CONF_BRIGHTNESS_GROUP,
    CONF_MAX_KELVIN,
    CONF_MIN_KELVIN,
    CONF_MODES,
    CONF_SOURCE,
    CONF_WHITES,
    DEFAULT_MAX_KELVIN,
    DEFAULT_MIN_KELVIN,
    DOMAIN,
    TRIM_BRIGHTNESS,
    TRIM_COLOR_PINK,
    TRIM_COLOR_WARM,
    TRIM_WHITE_PINK,
    TRIM_WHITE_WARM,
    WHITES_BALANCED,
)

LEDS_ALL, LEDS_RGB, LEDS_WHITE = "all", "rgb", "white"
CHANNEL_COUNT = {"rgb": 3, "rgbw": 4, "rgbww": 5}
CURVE_STEPS = (0.05, 0.1, 0.25, 0.5, 0.75, 1.0)
# If all LEDs together miss the prediction by more than this, the lamp does not
# really drive its LEDs independently.
MAX_MIX_ERROR = 0.03
# The second pass corrects what the first one missed, and stops at this error.
REFINE_PASSES = 3
REFINE_GOAL = 0.0015
REFINE_MIN_GAIN = 0.001  # smaller improvements may just be sensor noise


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
        {
            vol.Optional("leds", default=LEDS_ALL): vol.In([LEDS_ALL, LEDS_RGB, LEDS_WHITE]),
            vol.Optional("method", default="auto"): vol.In(["auto", "channels", "colors"]),
            vol.Optional("refine", default=True): cv.boolean,
        },
        "async_calibrate",
    )
    platform.async_register_entity_service("refine", None, "async_refine")
    platform.async_register_entity_service(
        "verify", None, "async_verify", supports_response=SupportsResponse.OPTIONAL
    )


class CalibratedLight(LightEntity, RestoreEntity):
    """A light that shows the requested color instead of the lamp's idea of it."""

    _attr_should_poll = False
    _attr_has_entity_name = True
    _attr_supported_features = LightEntityFeature.TRANSITION

    def __init__(self, data: CalibrationData, entry: ConfigEntry, source: str) -> None:
        self._data = data
        self._source = source
        self._profile_id = entry.entry_id
        self._align: str = entry.options.get(CONF_ALIGN, ALIGN_BOTH)
        self._group: str = entry.options.get(CONF_BRIGHTNESS_GROUP, "")
        if self._align == ALIGN_COLOR:
            self._group = ""
        self._source_modes = {ColorMode(mode) for mode in entry.data[CONF_MODES]}
        self._has_white_leds = color_temp_supported(self._source_modes) or bool(
            self._source_modes & {ColorMode.RGBWW, ColorMode.RGBW}
        )
        self._busy = False
        self._attr_unique_id = entry.entry_id
        self._attr_name = None  # the device's name
        self._attr_device_info = DeviceInfo(
            identifiers={(DOMAIN, entry.entry_id)},
            name=entry.title,
            entry_type=DeviceEntryType.SERVICE,
        )
        self._label = entry.title
        self._whites: str = entry.options.get(CONF_WHITES, WHITES_BALANCED)
        self._last_command: dict[str, Any] | None = None
        self._sent_at = dt_util.utcnow()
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
        self.async_on_remove(lambda: self._data.members.pop(self._profile_id, None))
        self._data.lights[self._profile_id] = self
        self.async_on_remove(lambda: self._data.lights.pop(self._profile_id, None))
        if (last := await self.async_get_last_state()) is not None:
            attributes = last.attributes
            self._attr_brightness = attributes.get(ATTR_BRIGHTNESS) or 255
            if attributes.get(ATTR_COLOR_MODE) == ColorMode.XY and attributes.get(ATTR_XY_COLOR):
                self._set_target(xy=tuple(attributes[ATTR_XY_COLOR]))
            elif attributes.get(ATTR_COLOR_TEMP_KELVIN):
                self._set_target(kelvin=attributes[ATTR_COLOR_TEMP_KELVIN])

        @callback
        def source_changed(event) -> None:
            # Events can arrive late, so judge by the states they carry, and ignore a
            # switch-off from before the last command.
            old, new = event.data["old_state"], event.data["new_state"]
            went_off = old and old.state == STATE_ON and not (new and new.state == STATE_ON)
            if went_off and (new is None or new.last_updated >= self._sent_at):
                self._data.driven.discard(self._profile_id)
            if not self._busy:
                self._sync_source()
                self.async_write_ha_state()

        self.async_on_remove(
            async_track_state_change_event(self.hass, self._source, source_changed)
        )
        self._sync_source()
        if not self._attr_is_on:
            self._data.driven.discard(self._profile_id)
        # Settings may just have changed, so bring lights that are on up to date.
        self.hass.async_create_task(self._data.async_refresh(self._profile_id))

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
            "calibrated_leds": [
                name for name in (LEDS_RGB, LEDS_WHITE) if self._has_part(name)
            ],
            "align": self._align,
            "whites": self._whites,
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
            raise HomeAssistantError(f"{self._label} is being measured")
        self._attr_brightness = kwargs.get(ATTR_BRIGHTNESS, self._attr_brightness) or 255
        self._set_target(kwargs.get(ATTR_XY_COLOR), kwargs.get(ATTR_COLOR_TEMP_KELVIN))
        extra = {k: kwargs[k] for k in (ATTR_TRANSITION,) if k in kwargs}
        command = await self._current_command()
        self._sent_at = dt_util.utcnow()
        await self._send(command | extra)
        self._last_command = command
        self._data.driven.add(self._profile_id)
        self._attr_is_on = True
        self.async_write_ha_state()

    async def _current_command(self) -> dict[str, Any]:
        # Solving a new color takes a moment per lamp, so keep it off the event loop.
        return await self.hass.async_add_executor_job(
            self._command,
            self._attr_xy_color,
            self._attr_color_temp_kelvin,
            self._attr_brightness,
        )

    async def async_refresh(self) -> None:
        """Send the current color again if a setting changed what it takes to show it.

        Only for a lamp that was switched on through this light. Otherwise it may be
        showing something else on purpose.
        """
        if self._busy or self._profile_id not in self._data.driven:
            return
        command = await self._current_command()
        if command != self._last_command and self._profile_id in self._data.driven:
            self._last_command = command
            await self._send(command)

    async def async_turn_off(self, **kwargs: Any) -> None:
        if self._busy:
            raise HomeAssistantError(f"{self._label} is being measured")
        extra = {k: kwargs[k] for k in (ATTR_TRANSITION,) if k in kwargs}
        self._data.driven.discard(self._profile_id)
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
        full = self._full_luminance(xy, kelvin)
        if full is None:  # these LEDs are not calibrated
            asked = round(brightness * self._trim_gain())
            return self._uncorrected(xy, kelvin, min(255, max(1, asked)))
        goal = self._goal_luminance(xy, kelvin, brightness)
        level = goal / full
        if self._align == ALIGN_BRIGHTNESS:
            if isinstance(model, ChannelModel):
                drives = self._uncorrected_drives(xy, kelvin)
                scale = model.dimming(drives, goal)
                if xy is None:
                    # Home Assistant applies brightness twice when it converts a
                    # temperature for an RGBWW light, so send the LED values instead.
                    return self._channel_command([d * scale for d in drives])
                return self._uncorrected(xy, None, max(1, round(255 * scale)))
            kind = "kelvin" if xy is None and model.whites else "xy"
            asked = max(1, round(255 * model.brightness(level, kind)))
            return self._uncorrected(xy, kelvin, asked)

        return self._corrected(self._aim(xy, kelvin), xy is None, level)

    def _corrected(
        self, target: tuple[float, float], white: bool, level: float
    ) -> dict[str, Any]:
        """Command that shows a target at a share (0..1) of its full luminance."""
        model = self._model
        if isinstance(model, ChannelModel):
            return self._channel_command(model.drive(target, white, level))
        kind, value, _ = model.request(target, white)
        asked = max(1, round(255 * model.brightness(level, kind)))
        if kind == "kelvin":
            return self._uncorrected(None, value, asked)
        return self._uncorrected(value, None, asked)

    def _trim(self, key: str) -> float:
        return self._data.trims.get(self._profile_id, {}).get(key, 0)

    def _trim_gain(self) -> float:
        return 1 + self._trim(TRIM_BRIGHTNESS) / 100

    def _aim(
        self, xy: tuple[float, float] | None, kelvin: int | None
    ) -> tuple[float, float]:
        """The color to solve for, after the sliders and the second pass."""
        if xy is None:
            target = trim_color(
                kelvin_to_xy(kelvin),
                self._trim(TRIM_WHITE_WARM),
                self._trim(TRIM_WHITE_PINK),
            )
        else:
            target = trim_color(
                tuple(xy), self._trim(TRIM_COLOR_WARM), self._trim(TRIM_COLOR_PINK)
            )
        return refine_color(target, self._refinement(xy is None))

    def _refinement(self, white: bool) -> list[Vec]:
        """Second-pass shifts, unless whites were made another way at that time."""
        refined = (self._data.profiles.get(self._profile_id) or {}).get("refined")
        if refined is None or (white and refined["mode"] != self._whites):
            return []
        return refined["white" if white else "color"]

    def _uncorrected_drives(
        self, xy: tuple[float, float] | None, kelvin: int | None
    ) -> Vec:
        """LED drives that Home Assistant itself would use for a color."""
        low, high = self._attr_min_color_temp_kelvin, self._attr_max_color_temp_kelvin
        if xy is None and self._channel_mode == "rgbww":
            values = color_util.color_temperature_to_rgbww(kelvin, 255, low, high)
        else:
            if xy is None:
                xy = color_util.color_hs_to_xy(*color_util.color_temperature_to_hs(kelvin))
            values = color_util.color_xy_to_RGB(*xy)
            if self._channel_mode == "rgbww":
                values = color_util.color_rgb_to_rgbww(*values, low, high)
            elif self._channel_mode == "rgbw":
                values = color_util.color_rgb_to_rgbw(*values)
        return [value / 255 for value in values]

    def _has_part(self, leds: str) -> bool:
        """Whether the color or the white LEDs have been measured."""
        model = self._model
        if isinstance(model, ChannelModel):
            return bool(model.rgb if leds == LEDS_RGB else model.white)
        if isinstance(model, ColorBoxModel):
            return bool(model.colors if leds == LEDS_RGB else model.whites)
        return False

    def _is_calibrated(self, xy: tuple[float, float] | None) -> bool:
        """Whether a color, or a color temperature if xy is None, can be corrected."""
        if xy is not None or not self._has_white_leds:
            return self._has_part(LEDS_RGB)
        # A single white LED can only make other whites together with the color LEDs.
        single = isinstance(self._model, ChannelModel) and len(self._model.white) == 1
        return self._has_part(LEDS_WHITE) and (not single or self._has_part(LEDS_RGB))

    def _full_luminance(
        self, xy: tuple[float, float] | None, kelvin: int | None
    ) -> float | None:
        """This lamp's luminance for a color at 100%, or None if that isn't calibrated."""
        model = self._model
        if not self._is_calibrated(xy):
            return None
        if self._align != ALIGN_BRIGHTNESS:
            return model.max_luminance(self._aim(xy, kelvin), xy is None)
        if isinstance(model, ChannelModel):
            return model.luminance(self._uncorrected_drives(xy, kelvin))
        if xy is None and model.whites:
            return model.white_luminance(kelvin)
        if xy is None:
            xy = color_util.color_hs_to_xy(*color_util.color_temperature_to_hs(kelvin))
        return model.color_luminance(tuple(xy))

    def _goal_luminance(
        self, xy: tuple[float, float] | None, kelvin: int | None, brightness: int
    ) -> float | None:
        """Luminance wanted for a brightness, or None if that isn't calibrated."""
        full = self._full_luminance(xy, kelvin)
        if full is None:
            return None
        limit = full
        if self._group:
            shared = self._data.shared_luminance(self._group, xy, kelvin)
            limit = full if shared is None else shared
        return min(full, limit * self._trim_gain() * brightness / 255)

    def _offered_luminance(
        self, xy: tuple[float, float] | None, kelvin: int | None
    ) -> float | None:
        """What this lamp can offer its group, keeping room to be trimmed brighter."""
        full = self._full_luminance(xy, kelvin)
        return None if full is None else full / max(1.0, self._trim_gain())

    def _channel_command(self, drives: Vec) -> dict[str, Any]:
        """Send the strongest LED as brightness and the rest relative to it.

        Brightness is rounded up and the LEDs make up the difference, which gives much
        finer steps when dim.
        """
        drives = drives + [0.0] * (CHANNEL_COUNT[self._channel_mode] - len(drives))
        brightness = max(1, ceil(255 * max(drives) - 1e-6))
        return {
            f"{self._channel_mode}_color": [
                min(255, round(255 * 255 * d / brightness)) for d in drives
            ],
            ATTR_BRIGHTNESS: brightness,
        }

    # --- Measurement ---------------------------------------------------------

    def _profile(self) -> dict | None:
        """The stored calibration, converted if version 0.3 or older wrote it."""
        profile = self._data.profiles.get(self._profile_id)
        if profile is not None and "channels" in profile:
            leds = profile["channels"]
            return {
                "method": "channels",
                "mode": profile["mode"],
                "rgb": leds[:3],
                "white": leds[3:],
                "whites_mix": profile.get("whites_mix", True),
            }
        if profile is not None and "curve" in profile:
            curve = profile["curve"]
            return {**profile, "color_curve": curve, "white_curve": curve}
        return profile

    def _load_profile(self) -> None:
        profile = self._profile()
        if profile is None:
            self._model = None
        elif profile["method"] == "channels":
            self._channel_mode = profile["mode"]
            self._model = ChannelModel(
                profile["rgb"], profile["white"], profile["whites_mix"], self._whites
            )
        else:
            self._model = ColorBoxModel(
                profile["colors"],
                profile["whites"],
                profile["color_curve"],
                profile["white_curve"],
                self._whites,
            )
        self._data.members.pop(self._profile_id, None)
        if self._model is not None and self._group:
            self._data.members[self._profile_id] = (self._group, self._offered_luminance)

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

    async def async_calibrate(self, method: str, leds: str, refine: bool) -> None:
        """Measure this lamp, or only its color or white LEDs, and store the result."""
        mode = self._pick_channel_mode()
        if method == "channels" and mode is None:
            raise HomeAssistantError("This light does not offer control of each LED")
        if leds == LEDS_RGB and not color_supported(self._source_modes):
            raise HomeAssistantError("This light has no color LEDs")
        if leds == LEDS_WHITE and not self._has_white_leds:
            raise HomeAssistantError("This light has no separate white LEDs")

        # When only one part is measured, keep the other part.
        old = self._profile() if leds != LEDS_ALL else None
        if old is not None:
            # Leftover errors change with the new part, so they are measured again.
            old = {key: value for key, value in old.items() if key != "refined"}
        use_channels = mode is not None and method != "colors"
        if old is not None and method == "auto":
            use_channels = old["method"] == "channels"
        if old is not None and use_channels != (old["method"] == "channels"):
            old = None  # the two methods cannot be combined

        async def measure(dark: Vec) -> dict:
            if use_channels:
                force = method == "channels"
                profile = await self._measure_channels(mode, dark, force, leds, old)
                if profile is not None:
                    return profile
            return await self._measure_colors(dark, leds, old)

        async def measure_and_refine(dark: Vec) -> None:
            self._data.profiles[self._profile_id] = await measure(dark)
            await self._data.async_save()
            self._load_profile()
            if refine:
                await self._refine(dark)

        await self._with_sensor(measure_and_refine)
        await self._data.async_refresh(self._profile_id)
        done = {
            LEDS_ALL: self._label,
            LEDS_RGB: f"RGB on {self._label}",
            LEDS_WHITE: f"White on {self._label}",
        }[leds]
        persistent_notification.async_create(
            self.hass,
            f"{done} is calibrated. Run light_calibration.verify to check the result.",
            "Light Calibration",
            f"{DOMAIN}_{self._profile_id}",
        )

    async def async_refine(self) -> None:
        """Repeat the second pass without measuring the LEDs again."""
        if self._model is None:
            raise HomeAssistantError("Calibrate this light first")
        await self._with_sensor(self._refine)
        await self._data.async_refresh(self._profile_id)

    async def _refine(self, dark: Vec) -> None:
        """Measure corrected colors, and aim off by whatever error is left."""
        refined: dict[str, Any] = {"mode": self._whites, "white": [], "color": []}
        low, high = self._attr_min_color_temp_kelvin, self._attr_max_color_temp_kelvin
        targets = []
        if self._is_calibrated(None):
            targets += [
                (True, kelvin_to_xy(round(low + (high - low) * step / 5))) for step in range(6)
            ]
        if self._is_calibrated((0.3, 0.3)) and ColorMode.XY in self.supported_color_modes:
            targets += [
                (False, color_util.color_hs_to_xy(hue, saturation))
                for saturation in (45, 85)
                for hue in range(0, 360, 45)
            ]
        for white, target in targets:
            goal = xy_to_uv(target)
            shift = best = (0.0, 0.0)
            best_error = float("inf")
            for _ in range(REFINE_PASSES):
                aim = uv_to_xy((goal[0] + shift[0], goal[1] + shift[1]))
                xyz = await self._measure(self._corrected(aim, white, 0.8), dark)
                got = xyz_to_xy(xyz)
                error = color_error(got, target)
                if error > best_error - REFINE_MIN_GAIN:
                    break  # no clear gain, so this is as close as the lamp gets
                best, best_error = shift, error
                if error < REFINE_GOAL:
                    break
                measured = xy_to_uv(got)
                shift = (
                    shift[0] + goal[0] - measured[0],
                    shift[1] + goal[1] - measured[1],
                )
            refined["white" if white else "color"].append([*goal, *best])
        profile = {**self._data.profiles[self._profile_id], "refined": refined}
        self._data.profiles[self._profile_id] = profile
        await self._data.async_save()

    async def _setup_change(self, command: dict, before: float, dark: Vec) -> float:
        """Factor that converts new readings to the units of an earlier calibration.

        The sensor may have moved since then, so a light measured that time is
        measured again.
        """
        return before / (await self._measure(command, dark))[1]

    async def _measure_channels(
        self, mode: str, dark: Vec, force: bool, leds: str, old: dict | None
    ) -> dict | None:
        count = CHANNEL_COUNT[mode]

        def only(index: int) -> dict[str, Any]:
            return {f"{mode}_color": [255 if i == index else 0 for i in range(count)]}

        rgb = old["rgb"] if old and leds == LEDS_WHITE else []
        white = old["white"] if old and leds == LEDS_RGB else []
        factor = 1.0
        if rgb or white:
            reference, led = (1, rgb[1]) if rgb else (3, white[0])
            factor = await self._setup_change(
                only(reference) | {ATTR_BRIGHTNESS: 255}, led["xyz"][1], dark
            )

        measured = {}
        first, last = {LEDS_RGB: (0, 3), LEDS_WHITE: (3, count)}.get(leds, (0, count))
        for index in range(first, last):
            curve = []
            for step in reversed(CURVE_STEPS):
                xyz = await self._measure(
                    only(index) | {ATTR_BRIGHTNESS: round(255 * step)},
                    dark,
                    need_signal=step == 1.0,
                )
                if step == 1.0:
                    full = xyz
                # Total signal rather than Y, which is weak for blue.
                curve.append([round(255 * step) / 255, min(1.0, sum(xyz) / sum(full))])
            measured[index] = {"xyz": [v * factor for v in full], "curve": curve[::-1]}
        rgb = rgb or [measured[i] for i in range(3) if i in measured]
        white = white or [measured[i] for i in range(3, count) if i in measured]

        whites_mix = True
        if len(rgb) + len(white) == count and not force:
            together = await self._measure(
                {f"{mode}_color": [255] * count, ATTR_BRIGHTNESS: 255}, dark
            )
            expected = [sum(led["xyz"][i] for led in rgb + white) for i in range(3)]
            if color_error(xyz_to_xy(together), xyz_to_xy(expected)) > MAX_MIX_ERROR:
                if count == 3:
                    return None
                # Typically the white LEDs switch off when a color LED is on. Then only
                # red, green and blue can be mixed.
                whites_mix = False
        return {
            "method": "channels",
            "mode": mode,
            "rgb": rgb,
            "white": white,
            "whites_mix": whites_mix,
        }

    async def _measure_colors(self, dark: Vec, leds: str, old: dict | None) -> dict:
        profile = old or {
            "method": "colors",
            "colors": [],
            "color_curve": [],
            "whites": [],
            "white_curve": [],
        }
        factor = 1.0
        if leds == LEDS_WHITE and profile["colors"]:
            x, y, _, _, before = profile["colors"][0]
            factor = await self._setup_change(
                self._uncorrected((x, y), None, 255), before, dark
            )
        elif leds == LEDS_RGB and profile["whites"]:
            kelvin, _, _, before = profile["whites"][len(profile["whites"]) // 2]
            factor = await self._setup_change(
                self._uncorrected(None, kelvin, 255), before, dark
            )

        new: dict[str, list[Vec]] = {}
        if leds != LEDS_WHITE and color_supported(self._source_modes):
            requests = [(0, 0)]
            requests += [(hue, 25) for hue in range(0, 360, 60)]
            requests += [(hue, 50) for hue in range(0, 360, 30)]
            requests += [(hue, 75) for hue in range(0, 360, 30)]
            requests += [(hue, 100) for hue in range(0, 360, 20)]
            colors = []
            for hs in requests:
                xy = color_util.color_hs_to_xy(*hs)
                xyz = await self._measure(self._uncorrected(xy, None, 255), dark)
                colors.append([*xy, *xyz_to_xy(xyz), xyz[1] * factor])
            new["colors"] = colors
            new["color_curve"] = await self._measure_curve(
                (colors[0][0], colors[0][1]), None, colors[0][4] / factor, dark
            )
        if leds != LEDS_RGB and self._has_white_leds:
            low, high = self._attr_min_color_temp_kelvin, self._attr_max_color_temp_kelvin
            whites = []
            for step in range(7):
                kelvin = round(low + (high - low) * step / 6)
                xyz = await self._measure(self._uncorrected(None, kelvin, 255), dark)
                whites.append([kelvin, *xyz_to_xy(xyz), xyz[1] * factor])
            new["whites"] = whites
            middle = whites[len(whites) // 2]
            new["white_curve"] = await self._measure_curve(
                None, middle[0], middle[3] / factor, dark
            )
        return profile | new

    async def _measure_curve(
        self, xy: tuple[float, float] | None, kelvin: int | None, full: float, dark: Vec
    ) -> list[Vec]:
        """How a lamp's output follows its brightness setting."""
        curve = [[1.0, 1.0]]
        for step in CURVE_STEPS[:-1]:
            brightness = round(255 * step)
            xyz = await self._measure(
                self._uncorrected(xy, kelvin, brightness), dark, need_signal=False
            )
            curve.append([brightness / 255, min(1.0, xyz[1] / full)])
        return curve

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

        if self._model is not None:
            targets = [t for t in targets if self._is_calibrated(t[1])]
        if not targets:
            raise HomeAssistantError(
                "Nothing to check yet. This light also needs its RGB LEDs calibrated"
            )

        async def measure(dark: Vec) -> list[dict[str, Any]]:
            rows = []
            for name, xy, kelvin in targets:
                goal = xy if xy is not None else kelvin_to_xy(kelvin)
                row: dict[str, Any] = {"color": name}
                for key, build in (("before", self._uncorrected), ("after", self._command)):
                    xyz = await self._measure(build(xy, kelvin, 200), dark)
                    row[key] = round(color_error(xyz_to_xy(xyz), goal), 4)
                if (wanted := self._goal_luminance(xy, kelvin, 200)) is not None:
                    row["brightness_error_percent"] = round(100 * (xyz[1] / wanted - 1), 1)
                rows.append(row)
            return rows

        rows = await self._with_sensor(measure)
        return {
            "average_before": round(sum(r["before"] for r in rows) / len(rows), 4),
            "average_after": round(sum(r["after"] for r in rows) / len(rows), 4),
            "colors": rows,
        }
