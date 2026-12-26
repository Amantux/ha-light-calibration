"""Stored calibration data and access to the ESP32 color sensor."""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from datetime import timedelta
from typing import Any

from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.storage import Store
from homeassistant.util import dt as dt_util

from .color_model import (
    BANDS,
    Vec,
    bands_to_xyz,
    sensor_gains,
)
from .const import DOMAIN

SETTLE_SECONDS = 2.5
READ_TIMEOUT = 30
POLL_SECONDS = 0.1
SATURATED = 60000
MIN_SIGNAL = 100


type LuminanceFunction = Callable[[tuple[float, float] | None, int | None], float | None]


class CalibrationData:
    """Sensor correction and lamp profiles, shared by every calibrated light."""

    def __init__(self, hass: HomeAssistant) -> None:
        self.hass = hass
        self.lock = asyncio.Lock()  # one sensor, so one measurement at a time
        self.sensors: list[str] = []
        self.gains: Vec = []
        self.profiles: dict[str, dict] = {}
        self.trims: dict[str, dict[str, float]] = {}
        # Every loaded light, and those last switched on through this integration.
        self.lights: dict[str, Any] = {}
        self.driven: set[str] = set()
        # For every light that takes part in brightness matching: its group, and a
        # function giving the most luminance it can offer for a color, if known.
        self.members: dict[str, tuple[str, LuminanceFunction]] = {}
        self._store: Store[dict] = Store(hass, 1, DOMAIN)

    async def async_load(self) -> None:
        stored = await self._store.async_load() or {}
        self.sensors = stored.get("sensors", [])
        self.gains = stored.get("gains", [])
        self.profiles = stored.get("profiles", {})
        self.trims = stored.get("trims", {})

    async def async_save(self) -> None:
        await self._store.async_save(
            {
                "sensors": self.sensors,
                "gains": self.gains,
                "profiles": self.profiles,
                "trims": self.trims,
            }
        )

    async def async_refresh(self, light_id: str) -> None:
        """Update a light, and the lights whose brightness may depend on it."""
        for other_id, light in list(self.lights.items()):
            if other_id == light_id or other_id in self.members:
                await light.async_refresh()

    async def async_read_bands(self, sensors: list[str] | None = None) -> Vec:
        """Wait for the light to settle, then return a fresh reading of every band."""
        sensors = sensors or self.sensors
        fresh_after = dt_util.utcnow() + timedelta(seconds=SETTLE_SECONDS)
        try:
            async with asyncio.timeout(READ_TIMEOUT):
                while True:
                    states = [self.hass.states.get(entity_id) for entity_id in sensors]
                    if all(s is not None and s.last_reported >= fresh_after for s in states):
                        break
                    await asyncio.sleep(POLL_SECONDS)
        except TimeoutError as err:
            raise HomeAssistantError(
                "No fresh reading from the color sensor. Check that the ESP32 is online "
                "and that every band has force_update: true"
            ) from err
        try:
            readings = [float(s.state) for s in states]
        except ValueError as err:
            raise HomeAssistantError("The color sensor is unavailable") from err
        if max(readings) >= SATURATED:
            raise HomeAssistantError(
                "The color sensor is overloaded. Move it further away or lower its gain"
            )
        return readings

    async def async_calibrate_sensor(self, sensor: str, kelvin: int) -> None:
        """Learn the sensor's error from a halogen bulb or other smooth light source."""
        if BANDS[0] not in sensor:
            raise HomeAssistantError(f"Choose the {BANDS[0]} sensor")
        sensors = [sensor.replace(BANDS[0], band) for band in BANDS]
        async with self.lock:
            rows = [await self.async_read_bands(sensors) for _ in range(3)]
            readings = [sum(column) / len(rows) for column in zip(*rows, strict=True)]
            if min(readings) < 20:
                raise HomeAssistantError(
                    "Some bands see almost no light. Move the reference light closer"
                )
            self.sensors = sensors
            self.gains = sensor_gains(readings, kelvin)
            await self.async_save()

    async def async_read_xyz(self, dark: Vec, need_signal: bool = True) -> Vec:
        readings = await self.async_read_bands()
        net = [max(0.0, r - d) for r, d in zip(readings, dark, strict=True)]
        if need_signal and max(net) < MIN_SIGNAL:
            raise HomeAssistantError(
                "The sensor cannot see the lamp. Move it closer or raise its gain"
            )
        return bands_to_xyz(net, self.gains)

    def shared_luminance(
        self, group: str, xy: tuple[float, float] | None, kelvin: int | None
    ) -> float | None:
        """Luminance every lamp in a group can reach for a color."""
        limits = [
            full_luminance(xy, kelvin)
            for name, full_luminance in list(self.members.values())
            if name == group
        ]
        return min((limit for limit in limits if limit is not None), default=None)
