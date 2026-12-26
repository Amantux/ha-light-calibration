"""End-to-end check in a real Home Assistant core, with simulated lamps and sensor.

Run: docker run --rm -v "<this folder>:/work" --entrypoint python3 \
       ghcr.io/home-assistant/home-assistant:stable /work/tests/simulate.py

Lamps have different LED wavelengths, strengths and dimming curves. The sensor has
its own per-band error and noise. Errors are judged on the true light output, not
on what the sensor thinks.
"""

import asyncio

import random
import shutil
import sys
import tempfile
from math import exp
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from custom_components.light_calibration import calibration, color_model as cm  # noqa: E402

from homeassistant import config_entries, loader  # noqa: E402
from homeassistant.components.light import ColorMode, LightEntity  # noqa: E402
from homeassistant.core import HomeAssistant  # noqa: E402
from homeassistant.helpers import (  # noqa: E402
    area_registry, category_registry, device_registry, entity, entity_registry,
    floor_registry, frame, issue_registry, label_registry, restore_state, translation,
)
from homeassistant.setup import async_setup_component  # noqa: E402
from homeassistant.util import color as color_util  # noqa: E402

random.seed(4)

calibration.SETTLE_SECONDS = 0.02
calibration.READ_TIMEOUT = 3
calibration.POLL_SECONDS = 0.01


def led(nm, power, sigma=9):
    return lambda w: power * exp(-0.5 * ((w - nm) / sigma) ** 2)


def white(blue, phosphor, power):
    return lambda w: power * (
        blue * exp(-0.5 * ((w - 451) / 10) ** 2) + exp(-0.5 * ((w - phosphor) / 50) ** 2)
    )


class Lamp(LightEntity):
    _attr_should_poll = False

    def __init__(self, name, modes, leds, gamma, interlock=False):
        self._attr_name = self._attr_unique_id = name
        self._attr_supported_color_modes = modes
        self._attr_color_mode = next(iter(modes))
        self._attr_min_color_temp_kelvin, self._attr_max_color_temp_kelvin = 2200, 6500
        self._attr_is_on = False
        self.leds, self.gamma, self.interlock = leds, gamma, interlock
        self.levels = [0.0] * len(leds)

    async def async_turn_on(self, **kw):
        if "brightness" in kw:
            self._attr_brightness = kw["brightness"]
        b = (self._attr_brightness or 255) / 255
        n = len(self.leds)
        mix = None
        for key in ("rgb_color", "rgbw_color", "rgbww_color"):
            if key in kw:
                mix = [v / 255 for v in kw[key]]
        if "xy_color" in kw or "hs_color" in kw:
            rgb = (color_util.color_xy_to_RGB(*kw["xy_color"]) if "xy_color" in kw
                   else color_util.color_hs_to_RGB(*kw["hs_color"]))
            mix = [v / 255 for v in rgb]
        if "color_temp_kelvin" in kw:
            cool = (kw["color_temp_kelvin"] - 2200) / 4300
            mix = [0, 0, 0, cool, 1 - cool]
        if mix:
            mix = mix + [0] * (n - len(mix))
            if self.interlock and max(mix[:3]) > 0:
                mix[3:] = [0] * (n - 3)
            self.mix = mix
        self.levels = [(m * b) ** self.gamma for m in self.mix]
        self._attr_is_on = True
        self.async_write_ha_state()

    async def async_turn_off(self, **kw):
        self.levels = [0.0] * len(self.leds)
        self._attr_is_on = False
        self.async_write_ha_state()

    def spectrum(self, w):
        return sum(lv * f(w) for lv, f in zip(self.levels, self.leds)) if self._attr_is_on else 0


HS, XY, CT = ColorMode.HS, ColorMode.XY, ColorMode.COLOR_TEMP
LAMPS = [
    Lamp("a_rgbww", {ColorMode.RGBWW}, [led(625, 1), led(522, .8, 14), led(465, 1.1),
         white(1.1, 560, .9), white(.25, 595, .9)], 1.0),
    Lamp("b_rgbww", {ColorMode.RGBWW}, [led(632, .7), led(530, .9, 15), led(458, .8),
         white(.8, 555, .6), white(.18, 602, 1.0)], 2.2),
    Lamp("c_rgbw", {ColorMode.RGBW}, [led(620, .9), led(518, .6, 14), led(470, .9),
         white(.5, 575, .8)], 1.6),
    Lamp("d_bulb", {XY, CT}, [led(628, .6), led(526, .9, 14), led(462, 1.3),
         white(1.0, 556, .9), white(.22, 598, .9)], 1.8),
    Lamp("e_interlock", {ColorMode.RGBWW}, [led(628, .6), led(526, .9, 14), led(462, 1.3),
         white(1.0, 556, .9), white(.22, 598, .9)], 1.5, interlock=True),
    Lamp("f_whites", {CT}, [led(628, 0), led(526, 0), led(462, 0),
         white(1.3, 548, .9), white(.3, 590, .9)], 1.0),
]
GOALS = [(f"{k}K", {"color_temp_kelvin": k}, cm.kelvin_to_xy(k)) for k in (2700, 4000, 6000)]
GOALS += [(f"hs{h},{s}", {"hs_color": [h, s]}, color_util.color_hs_to_xy(h, s))
          for h, s in ((0, 60), (35, 70), (120, 50), (210, 50), (280, 50))]


async def compare_brightness(hass, source, align):
    """Put lamps in one group and compare their true luminance for the same request."""
    call, spread = hass.services.async_call, lambda v: max(v) / min(v) - 1
    lamps, copies = [x for x in LAMPS if x.name in (
        "a_rgbww", "e_interlock" if align == "brightness" else "b_rgbww", "d_bulb", "f_whites")], []
    # Real lamps differ much more in strength than in color.
    for lamp, power in zip(lamps, (1.0, 2.2, 0.6, 1.5)):
        lamp.leds = [lambda w, f=f, p=power: p * f(w) for f in lamp.leds]
    for lamp in lamps:
        flow = await hass.config_entries.flow.async_init(
            "light_calibration", context={"source": "user"},
            data={"source": lamp.entity_id, "align": align, "brightness_group": "Home"})
        await hass.async_block_till_done()
        copies.append((flow["result"], next(
            s.entity_id for s in hass.states.async_all("light")
            if s.attributes.get("source") == lamp.entity_id)))

    steps = [[] for _ in lamps]  # brightness (1..255) each lamp was last asked for
    colors = [[] for _ in lamps]  # true color of every request, per lamp

    async def luminance(index, data):
        await call("light", "turn_on", {"entity_id": copies[index][1], **data}, blocking=True)
        xyz = cm.spectrum_to_xyz(lamps[index].spectrum)
        colors[index].append(cm.xyz_to_xy(xyz))
        steps[index].append(lamps[index]._attr_brightness)
        return xyz[1]

    coarse = set()  # requests too dim for a lamp's 255 brightness steps to match

    async def compare():
        rows = {}
        for name, data, _ in GOALS:
            members = range(4) if "color_temp_kelvin" in data else range(3)
            for b in (255, 128, 40):
                rows[name, b] = [await luminance(i, {**data, "brightness": b}) for i in members]
                if min(steps[i][-1] for i in members) < 5:
                    coarse.add((name, b))
        return rows

    before = await compare()
    colors_before, colors = colors, [[] for _ in lamps]
    for (_, entity_id), lamp in zip(copies, lamps):
        source["light"] = lamp.spectrum
        await call("light_calibration", "calibrate", {"entity_id": entity_id}, blocking=True)
    coarse.clear()
    after = await compare()
    print("\nbrightness: brightest lamp compared with dimmest, before -> after")
    for key, values in after.items():
        print(f"   {key[0]:>9} @{key[1]:<3} +{spread(before[key]):.0%} -> +{spread(values):.0%}"
              f"{'  (under 5 of 255 steps, not counted)' if key in coarse else ''}")
    counted = [key for key in after if key not in coarse]
    average = [sum(spread(x[key]) for key in counted) / len(counted) for x in (before, after)]
    print(f"brightness: average difference {average[0]:.0%} -> {average[1]:.0%}"
          f" over {len(counted)} of {len(after)} requests")

    shift = max(cm.color_error(p, q) for x, y in zip(colors_before, colors) for p, q in zip(x, y))
    print(f"brightness: aligning {align}, largest color change {shift:.4f}")
    if align == "brightness":
        # The color must be left as it was. Whites on RGBWW lamps move slightly, because
        # Home Assistant does not publish those lamps' white range.
        return average[1] > 0.15 or shift > 0.015

    # Color only must give a strong lamp its full output back, still color corrected.
    entry, goal = copies[1][0], {"color_temp_kelvin": 4000, "brightness": 255}
    matched = await luminance(1, goal)
    form = await hass.config_entries.options.async_init(entry.entry_id)
    await hass.config_entries.options.async_configure(
        form["flow_id"], {"align": "color", "brightness_group": "Home"})
    await hass.async_block_till_done()
    alone = await luminance(1, goal)
    error = cm.color_error(colors[1][-1], cm.kelvin_to_xy(4000))
    print(f"color only: lamp b at full {matched:.1f} -> {alone:.1f}, color error {error:.4f}")
    return average[1] > 0.15 or alone < matched * 1.2 or error > 0.01


async def calibrate_parts(hass, source, name):
    """Calibrate RGB and white separately, with the sensor moved in between."""
    call, failed = hass.services.async_call, False
    data = hass.data["light_calibration"]
    for lamp in [x for x in LAMPS if x.name == name]:
        flow = await hass.config_entries.flow.async_init(
            "light_calibration", context={"source": "user"},
            data={"source": lamp.entity_id, "align": "both", "brightness_group": ""})
        await hass.async_block_till_done()
        fixed = next(s.entity_id for s in hass.states.async_all("light")
                     if s.attributes.get("source") == lamp.entity_id)

        async def show():
            rows = []
            for _, request, goal in GOALS:
                await call("light", "turn_on", {"entity_id": fixed, **request, "brightness": 200},
                           blocking=True)
                xyz = cm.spectrum_to_xyz(lamp.spectrum)
                rows.append((cm.color_error(cm.xyz_to_xy(xyz), goal), xyz[1]))
            return rows

        def mean(rows):
            return sum(r[0] for r in rows) / len(rows)

        async def calibrate(leds, distance):
            source["light"] = lambda w: lamp.spectrum(w) * distance
            await call("light_calibration", "calibrate", {"entity_id": fixed, "leds": leds, "refine": False},
                       blocking=True)

        async def restart(profile):
            data.profiles[flow["result"].entry_id] = profile
            await hass.config_entries.async_reload(flow["result"].entry_id)
            await hass.async_block_till_done()

        raw = await show()
        await calibrate("all", 1.0)
        full = await show()
        results = {}
        for first, second in (("rgb", "white"), ("white", "rgb")):
            await restart(None)
            await calibrate(first, 1.0)
            one = await show()
            untouched = one[:3] if first == "rgb" else one[3:]
            same = untouched == (raw[:3] if first == "rgb" else raw[3:])
            await calibrate(second, 0.6)  # the sensor is now further away
            both = await show()
            light = max(abs(p[1] / q[1] - 1) for p, q in zip(both, full))
            results[first] = (one, both)
            print(f"parts: {lamp.name} {first} first: whites {mean(raw[:3]):.4f} -> {mean(one[:3]):.4f}"
                  f" -> {mean(both[:3]):.4f}, colors {mean(raw[3:]):.4f} -> {mean(one[3:]):.4f}"
                  f" -> {mean(both[3:]):.4f}; other part untouched {same};"
                  f" all at once {mean(full):.4f}; light differs up to {light:.0%}")
            failed |= not same or mean(both) > mean(full) + 0.003 or light > 0.1

        # A calibration saved by version 0.3 must give the same light.
        new = data.profiles[flow["result"].entry_id]
        if new["method"] == "channels":
            old = {"method": "channels", "mode": new["mode"], "whites_mix": new["whites_mix"],
                   "channels": new["rgb"] + new["white"]}
            expected = results["white"][1]
        else:
            old = {"method": "colors", "colors": new["colors"], "whites": new["whites"],
                   "curve": new["white_curve"]}
            expected = None
        await restart(old)
        upgraded = await show()
        ok = upgraded == expected if expected else mean(upgraded) <= mean(full) + 0.003
        print(f"parts: {lamp.name} calibration from version 0.3 still works: {ok}")
        failed |= not ok
        await call("light", "turn_off", {"entity_id": fixed}, blocking=True)
    return failed


async def tuning(hass, source, name):
    """Second pass, white choice, sliders and automatic updates."""
    call, failed = hass.services.async_call, False
    lamps = [next(x for x in LAMPS if x.name == n) for n in (name, "a_rgbww")]
    entries, copies = [], []
    for lamp in lamps:
        flow = await hass.config_entries.flow.async_init(
            "light_calibration", context={"source": "user"},
            data={"source": lamp.entity_id, "align": "both", "brightness_group": "Home"})
        await hass.async_block_till_done()
        entries.append(flow["result"].entry_id)
        copies.append(next(s.entity_id for s in hass.states.async_all("light")
                           if s.attributes.get("source") == lamp.entity_id))

    def seen(i):
        xyz = cm.spectrum_to_xyz(lamps[i].spectrum)
        return cm.xyz_to_xy(xyz), xyz[1]

    async def show(i, request, brightness=200):
        await call("light", "turn_on",
                   {"entity_id": copies[i], **request, "brightness": brightness}, blocking=True)
        return seen(i)

    async def errors():
        rows = [cm.color_error((await show(0, r))[0], goal) for _, r, goal in GOALS]
        return sum(rows[:3]) / 3, sum(rows[3:]) / 5

    async def options(**changes):
        form = await hass.config_entries.options.async_init(entries[0])
        await hass.config_entries.options.async_configure(
            form["flow_id"], {"align": "both", "brightness_group": "Home", **changes})
        await hass.async_block_till_done()

    async def trim(i, key, value):
        entity_id = entity_registry.async_get(hass).async_get_entity_id(
            "number", "light_calibration", f"{entries[i]}_{key}")
        await call("number", "set_value", {"entity_id": entity_id, "value": value}, blocking=True)
        return seen(0), seen(1)

    def check(label, ok, detail=""):
        nonlocal failed
        failed |= not ok
        print(f"tuning: {name} {'ok  ' if ok else 'FAIL'} {label} {detail}")

    for i, lamp in enumerate(lamps):
        source["light"] = lamp.spectrum
        await call("light_calibration", "calibrate",
                   {"entity_id": copies[i], "refine": False}, blocking=True)
    source["light"] = lamps[0].spectrum
    once = await errors()
    await call("light", "turn_off", {"entity_id": copies[1]}, blocking=True)
    await call("light_calibration", "refine", {"entity_id": copies[0]}, blocking=True)
    twice = await errors()
    check("second pass (true error, whites and colors)",
          twice[0] <= once[0] + .001 and twice[1] <= once[1] + .001,
          f"{once[0]:.4f} {once[1]:.4f} -> {twice[0]:.4f} {twice[1]:.4f}")

    result = {}
    white = {"color_temp_kelvin": 5500}
    for mode in ("brightest", "balanced", "accurate"):
        await options(whites=mode, brightness_group="")
        await call("light_calibration", "refine", {"entity_id": copies[0]}, blocking=True)
        xy, light = await show(0, white, 255)
        result[mode] = (cm.color_error(xy, cm.kelvin_to_xy(5500)), light)
    check("whites (error, light)",
          result["accurate"][0] <= result["brightest"][0] + .001
          and result["brightest"][1] >= result["accurate"][1] * .97,
          ", ".join(f"{k} {v[0]:.4f} {v[1]:.1f}" for k, v in result.items()))

    # Sliders act at once on a lamp that is on, and on others in its group.
    await options(whites="accurate")
    neutral = {"color_temp_kelvin": 4000}
    color = {"hs_color": [210, 50]}
    await show(1, neutral)
    (u, v), y = cm.xy_to_uv((await show(0, neutral))[0]), seen(0)[1]
    if lamps[0]._attr_supported_color_modes != {CT}:
        moved = cm.xy_to_uv((await trim(0, "white_warm", 50))[0][0])
        check("warmer slider", .006 < moved[0] - u + moved[1] - v < .02,
              f"u'v' moved {moved[0]-u:+.4f} {moved[1]-v:+.4f}")
        await trim(0, "white_warm", 0)
        moved = cm.xy_to_uv((await trim(0, "white_pink", 50))[0][0])
        check("pinker slider", moved[0] > u + .003 and moved[1] < v - .002,
              f"u'v' moved {moved[0]-u:+.4f} {moved[1]-v:+.4f}")
        before_color = (await show(0, color))[0]
        await trim(0, "white_pink", 0)
        check("white slider leaves colors alone", seen(0)[0] == before_color)
        await show(0, neutral)
    back = seen(0)
    check("zero restores", cm.color_error(back[0], cm.uv_to_xy((u, v))) < .0005)
    mine, other = await trim(0, "brightness", -20)
    check("20% dimmer", abs(mine[1] / y - .8) < .05, f"{mine[1] / y:.2f}")
    await trim(0, "brightness", 0)
    ratio = seen(0)[1] / seen(1)[1]
    for i in (0, 1):
        mine, other = await trim(i, "brightness", 25)
        now = mine[1] / other[1] / ratio
        want = 1.25 if i == 0 else .8
        check(f"25% brighter, lamp {i + 1} of 2", abs(now / want - 1) < .06,
              f"ratio {now:.2f}, wanted {want}")
        await trim(i, "brightness", 0)

    # Quick switching through the copy must not stop it following the sliders.
    await call("light", "turn_off", {"entity_id": copies[0]}, blocking=True)
    start = await show(0, neutral)
    await asyncio.sleep(.1)
    mine, _ = await trim(0, "brightness", -20)
    check("still adjusts after quick off and on", abs(mine[1] / start[1] - .8) < .05)
    await trim(0, "brightness", 0)

    # A lamp switched on without its calibrated copy must be left alone.
    await call("light", "turn_off", {"entity_id": copies[0]}, blocking=True)
    await call("light", "turn_on", {"entity_id": lamps[0].entity_id, "brightness": 77,
                                    **neutral}, blocking=True)
    start = seen(0)
    await trim(0, "brightness", -30)
    check("leaves a lamp it did not switch on", seen(0) == start)
    return failed


async def main():
    config = Path(tempfile.mkdtemp())
    shutil.copytree(ROOT / "custom_components", config / "custom_components")
    hass = HomeAssistant(str(config))
    loader.async_setup(hass)
    hass.config_entries = config_entries.ConfigEntries(hass, {})
    entity.async_setup(hass)
    frame.async_setup(hass)
    translation.async_setup(hass)
    await hass.config_entries.async_initialize()
    for registry in (area_registry, category_registry, device_registry, entity_registry,
                     floor_registry, issue_registry, label_registry):
        if hasattr(registry, "async_setup"):
            registry.async_setup(hass)
        result = registry.async_load(hass)
        if asyncio.iscoroutine(result):
            await result
    await restore_state.async_load(hass)
    assert await async_setup_component(hass, "homeassistant", {})
    assert await async_setup_component(hass, "light", {})
    await hass.data["light"].async_add_entities(LAMPS)

    source = {"light": lambda w: cm.planck(w, 2800) * .6}
    band_error = [random.uniform(.4, 2.2) for _ in cm.BANDS]

    async def sensor():
        while True:
            for band, error, value in zip(cm.BANDS, band_error, cm.spectrum_to_bands(source["light"])):
                reading = (value * error * 300 + 15) * random.gauss(1, .003)
                hass.states.async_set(f"sensor.cal_{band}", str(round(reading)), force_update=True)
            await asyncio.sleep(.03)

    task = asyncio.create_task(sensor())
    call = hass.services.async_call
    assert await async_setup_component(hass, "light_calibration", {})
    await call("light_calibration", "calibrate_sensor",
               {"sensor": "sensor.cal_415nm", "kelvin": 2800}, blocking=True)

    async def true_error(lamp, entity_id, data, goal):
        await call("light", "turn_on", {"entity_id": entity_id, **data}, blocking=True)
        return cm.color_error(cm.xyz_to_xy(cm.spectrum_to_xyz(lamp.spectrum)), goal)

    if sys.argv[1:] in (["brightness"], ["brightness_only"]):
        try:
            return await compare_brightness(hass, source, "both" if sys.argv[1] == "brightness" else "brightness")
        finally:
            task.cancel()
            await hass.async_stop(force=True)

    if sys.argv[1:2] == ["parts"]:
        try:
            return await calibrate_parts(hass, source, sys.argv[2])
        finally:
            task.cancel()
            await hass.async_stop(force=True)

    if sys.argv[1:2] == ["tuning"]:
        try:
            return await tuning(hass, source, sys.argv[2])
        finally:
            task.cancel()
            await hass.async_stop(force=True)

    failed = False
    wanted = sys.argv[1:]
    for lamp in [x for x in LAMPS if not wanted or x.name in wanted]:
        flow = await hass.config_entries.flow.async_init(
            "light_calibration", context={"source": "user"}, data={"source": lamp.entity_id, "align": "both", "brightness_group": "Home"})
        assert flow["type"] == "create_entry", flow
        await hass.async_block_till_done()
        fixed = next(s.entity_id for s in hass.states.async_all("light")
                     if s.attributes.get("source") == lamp.entity_id)
        goals = GOALS if lamp.name != "f_whites" else GOALS[:3]
        source["light"] = lamp.spectrum
        before = {(n, b): await true_error(lamp, fixed, {**d, "brightness": b}, g)
                  for n, d, g in goals for b in (200, 60)}
        await call("light_calibration", "calibrate", {"entity_id": fixed}, blocking=True)
        after = {(n, b): await true_error(lamp, fixed, {**d, "brightness": b}, g)
                 for n, d, g in goals for b in (200, 60)}
        report = await call("light_calibration", "verify", {"entity_id": fixed},
                            blocking=True, return_response=True)
        avg = [sum(x.values()) / len(x) for x in (before, after)]
        print(f"\n{lamp.name}: {hass.states.get(fixed).attributes['calibration']}"
              f"  true error {avg[0]:.4f} -> {avg[1]:.4f}"
              f"  (verify says {report[fixed]['average_before']} -> {report[fixed]['average_after']})")
        for key in before:
            print(f"   {key[0]:>9} @{key[1]:<3} {before[key]:.4f} -> {after[key]:.4f}")
        failed |= avg[1] >= avg[0]
        await call("light", "turn_off", {"entity_id": fixed}, blocking=True)
        assert hass.states.get(lamp.entity_id).state == "off"
        assert hass.states.get(fixed).state == "off"
    task.cancel()
    await hass.async_stop(force=True)
    return failed


async def guarded():
    """Run main, and say where it was if it gets stuck."""
    task = asyncio.create_task(main())
    done, _ = await asyncio.wait({task}, timeout=180)
    if not done:
        task.print_stack()
        sys.exit("Timed out")
    return task.result()


if __name__ == "__main__":
    xy = cm.kelvin_to_xy(2856)
    assert cm.color_error(xy, (0.4476, 0.4074)) < 0.003, xy  # CIE illuminant A
    sys.exit(asyncio.run(guarded()))
