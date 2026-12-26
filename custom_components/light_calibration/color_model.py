"""Color math for light calibration. Pure Python, no Home Assistant imports.

Two lamp models are provided:

* ChannelModel: the lamp exposes its LEDs (RGB, RGBW, RGBWW). Each LED is measured
  alone, then any color is solved as a mix of LEDs.
* ColorBoxModel: the lamp only accepts a color or a color temperature. A grid of
  requests is measured and the lamp's error is interpolated and cancelled.
"""

from __future__ import annotations

from functools import lru_cache
from itertools import combinations
from math import exp, hypot, log
from typing import Any

BANDS = ("415nm", "445nm", "480nm", "515nm", "555nm", "590nm", "630nm", "680nm")
# AS7341 filter centre and full width at half maximum, in nm.
_FILTERS = (
    (415, 26), (445, 30), (480, 36), (515, 39),
    (555, 39), (590, 40), (630, 50), (680, 52),
)
_WAVELENGTHS = range(380, 751, 5)

Vec = list[float]


# --- Basic colorimetry ------------------------------------------------------


def _lobe(x: float, mean: float, left: float, right: float) -> float:
    t = (x - mean) / (left if x < mean else right)
    return exp(-0.5 * t * t)


def cie_1931(nm: float) -> Vec:
    """CIE 1931 observer (Wyman, Sloan and Shirley 2013 fit)."""
    return [
        1.056 * _lobe(nm, 599.8, 37.9, 31.0)
        + 0.362 * _lobe(nm, 442.0, 16.0, 26.7)
        - 0.065 * _lobe(nm, 501.1, 20.4, 26.2),
        0.821 * _lobe(nm, 568.8, 46.9, 40.5) + 0.286 * _lobe(nm, 530.9, 16.3, 31.1),
        1.217 * _lobe(nm, 437.0, 11.8, 36.0) + 0.681 * _lobe(nm, 459.0, 26.0, 13.8),
    ]


def planck(nm: float, kelvin: float) -> float:
    """Blackbody power, scaled to 1 at 560 nm."""

    def power(wavelength: float) -> float:
        return wavelength**-5 / (exp(1.4388e7 / (wavelength * kelvin)) - 1)

    return power(nm) / power(560)


_OBSERVER = list(zip(*(cie_1931(nm) for nm in _WAVELENGTHS), strict=True))
_FILTER_RESPONSE = [
    [exp(-0.5 * ((nm - centre) / (fwhm / 2.3548)) ** 2) for nm in _WAVELENGTHS]
    for centre, fwhm in _FILTERS
]


def _weigh(spectrum, curves) -> Vec:
    powers = [spectrum(nm) for nm in _WAVELENGTHS]
    return [sum(p * w for p, w in zip(powers, curve, strict=True)) for curve in curves]


def spectrum_to_xyz(spectrum) -> Vec:
    return _weigh(spectrum, _OBSERVER)


def spectrum_to_bands(spectrum) -> Vec:
    """What an ideal AS7341 would report for a spectrum."""
    return _weigh(spectrum, _FILTER_RESPONSE)


def xyz_to_xy(xyz: Vec) -> tuple[float, float]:
    total = sum(xyz)
    if total <= 0:
        raise ValueError("No light was measured")
    return xyz[0] / total, xyz[1] / total


def xy_to_xyz(xy: tuple[float, float], luminance: float = 1.0) -> Vec:
    x, y = xy
    y = max(y, 1e-4)
    return [x * luminance / y, luminance, max(0.0, 1 - x - y) * luminance / y]


@lru_cache(maxsize=512)
def kelvin_to_xy(kelvin: int) -> tuple[float, float]:
    return xyz_to_xy(spectrum_to_xyz(lambda nm: planck(nm, kelvin)))


def xy_to_uv(xy: tuple[float, float]) -> tuple[float, float]:
    """CIE 1976 u'v', where equal distances look about equally different."""
    d = -2 * xy[0] + 12 * xy[1] + 3
    return 4 * xy[0] / d, 9 * xy[1] / d


def uv_to_xy(uv: tuple[float, float]) -> tuple[float, float]:
    d = 6 * uv[0] - 16 * uv[1] + 12
    return 9 * uv[0] / d, 4 * uv[1] / d


def color_error(a: tuple[float, float], b: tuple[float, float]) -> float:
    """Distance in CIE 1976 u'v'. About 0.003 is just visible side by side."""
    (u1, v1), (u2, v2) = xy_to_uv(a), xy_to_uv(b)
    return hypot(u1 - u2, v1 - v2)


TRIM_RANGE = 0.02  # u'v' distance at the end of a slider


def trim_color(xy: tuple[float, float], warm: float, pink: float) -> tuple[float, float]:
    """Shift a color by eye. warm and pink run from -100 to 100."""
    if not warm and not pink:
        return xy
    (u1, v1), (u2, v2) = (xy_to_uv(kelvin_to_xy(k)) for k in (4500, 3500))
    length = hypot(u2 - u1, v2 - v1)
    wu, wv = (u2 - u1) / length, (v2 - v1) / length
    # Pink is at right angles to warm, away from green.
    pu, pv = (wv, -wu) if wv > 0 else (-wv, wu)
    u, v = xy_to_uv(xy)
    scale = TRIM_RANGE / 100
    return uv_to_xy(
        (u + scale * (warm * wu + pink * pu), v + scale * (warm * wv + pink * pv))
    )


def refine_color(xy: tuple[float, float], points: list[Vec]) -> tuple[float, float]:
    """Shift a target by the leftover errors measured near it.

    points: [[u', v', shift in u', shift in v'], ...]
    """
    if not points:
        return xy
    u, v = xy_to_uv(xy)
    weights = du = dv = 0.0
    for pu, pv, shift_u, shift_v in points:
        weight = 1 / ((u - pu) ** 2 + (v - pv) ** 2 + 1e-6) ** 2
        weights += weight
        du += weight * shift_u
        dv += weight * shift_v
    return uv_to_xy((u + du / weights, v + dv / weights))


def _solve(matrix: list[Vec], rhs: Vec) -> Vec | None:
    """Solve a small linear system. Returns None if it is singular."""
    n = len(rhs)
    rows = [list(row) + [value] for row, value in zip(matrix, rhs, strict=True)]
    for col in range(n):
        pivot = max(range(col, n), key=lambda r: abs(rows[r][col]))
        if abs(rows[pivot][col]) < 1e-12:
            return None
        rows[col], rows[pivot] = rows[pivot], rows[col]
        for r in range(n):
            if r != col:
                factor = rows[r][col] / rows[col][col]
                rows[r] = [a - factor * b for a, b in zip(rows[r], rows[col], strict=True)]
    return [rows[i][n] / rows[i][i] for i in range(n)]


# --- Sensor -----------------------------------------------------------------


@lru_cache(maxsize=1)
def _bands_to_xyz_matrix() -> list[Vec]:
    """Fit the 8 bands to CIE XYZ over a range of LED-like spectra."""
    spectra = []
    for centre in range(440, 661, 5):
        for sigma in (8, 14):
            spectra.append(lambda nm, c=centre, s=sigma: exp(-0.5 * ((nm - c) / s) ** 2))
    for blue in (0.15, 0.4, 0.8, 1.2):
        for phosphor in (550, 570, 590, 610):
            for _ in range(3):  # whites matter most, so weight them up
                spectra.append(
                    lambda nm, b=blue, p=phosphor: b * exp(-0.5 * ((nm - 452) / 10) ** 2)
                    + exp(-0.5 * ((nm - p) / 52) ** 2)
                )
    for kelvin in (2700, 4000, 6500):
        spectra.append(lambda nm, k=kelvin: planck(nm, k))

    samples = []
    for spectrum in spectra:
        xyz, bands = spectrum_to_xyz(spectrum), spectrum_to_bands(spectrum)
        scale = sum(xyz)
        samples.append(([b / scale for b in bands], [v / scale for v in xyz]))

    normal = [[sum(b[i] * b[j] for b, _ in samples) for j in range(8)] for i in range(8)]
    ridge = 1e-5 * sum(normal[i][i] for i in range(8)) / 8
    for i in range(8):
        normal[i][i] += ridge
    return [
        _solve(normal, [sum(b[i] * xyz[axis] for b, xyz in samples) for i in range(8)])
        for axis in range(3)
    ]


def sensor_gains(readings: Vec, kelvin: float) -> Vec:
    """Per-band correction from a reading of a light with a known, smooth spectrum."""
    if min(readings) <= 0:
        raise ValueError("Every band must see some light")
    expected = spectrum_to_bands(lambda nm: planck(nm, kelvin))
    return [e / r for e, r in zip(expected, readings, strict=True)]


def bands_to_xyz(readings: Vec, gains: Vec) -> Vec:
    corrected = [r * g for r, g in zip(readings, gains, strict=True)]
    return [
        max(0.0, sum(m * c for m, c in zip(row, corrected, strict=True)))
        for row in _bands_to_xyz_matrix()
    ]


# --- Lamp models ------------------------------------------------------------

# A tint in the white LEDs beyond this is worth fixing with the color LEDs.
MAX_WHITE_ERROR = 0.012
# But not if it costs more brightness than this: color LEDs are often much weaker.
MIN_WHITE_BRIGHTNESS = 0.5
# Errors this close together cannot be told apart by eye.
SAME_COLOR = 0.001


def _use_white_leds(
    mode: str, white: tuple[float, float], color: tuple[float, float]
) -> bool:
    """Choose between white and color LEDs from the (error, luminance) of each."""
    if mode == "brightest":
        return True
    if mode == "accurate":
        return white[0] <= color[0] + SAME_COLOR
    return (
        white[0] <= MAX_WHITE_ERROR
        or color[0] > white[0] / 2
        or color[1] < MIN_WHITE_BRIGHTNESS * white[1]
    )


def _clean_curve(curve) -> list[tuple[float, float]]:
    """A dimming curve that starts at zero and never goes down."""
    points = [(0.0, 0.0)]
    for drive, output in sorted(curve):
        points.append((drive, max(output, points[-1][1])))
    return points


def _lookup(points, value: float, key: int) -> float:
    """Read a curve: key 0 turns drive into output, key 1 output into drive."""
    value = min(max(value, 0.0), points[-1][key])
    if value == 0:
        return 0.0
    for a, b in zip(points, points[1:], strict=False):
        if value <= b[key]:
            low, high = a[1 - key], b[1 - key]
            if min(*a, *b) > 0 and b[key] > a[key]:
                # Dimming follows a power law, so interpolate the logarithms.
                t = log(value / a[key]) / log(b[key] / a[key])
                return low * (high / low) ** t
            span = b[key] - a[key]
            return low + (value - a[key]) / span * (high - low) if span > 0 else low
    return points[-1][1 - key]


class ChannelModel:
    """A lamp whose LEDs can be driven one at a time.

    rgb and white list the measured LEDs, and either may be empty. Each LED is
    {"xyz": full-power color, "curve": [[drive, output], ...]}, both 0..1.
    whites_mix: False if the white LEDs switch off whenever a color LED is on.
    """

    def __init__(
        self, rgb: list[dict], white: list[dict], whites_mix: bool, mode: str
    ) -> None:
        self.rgb, self.white = rgb, white
        self._mode = mode
        self._whites_mix = whites_mix
        # One slot per LED in the order lamps expect, with gaps for unmeasured ones.
        self._leds: list[dict | None] = [*(rgb or [None] * 3), *white]
        self._curves = [_clean_curve(led["curve"]) if led else None for led in self._leds]
        self._mixable = range(0 if not rgb else len(self._leds) if whites_mix else 3)
        if rgb:
            # A neutral color inside the gamut, used to pull in unreachable colors.
            self._anchor = xyz_to_xy(
                [sum(self._leds[c]["xyz"][i] for c in self._mixable) for i in range(3)]
            )
        self._solved: dict[tuple, tuple[Vec, float]] = {}

    def _mix(self, xy: tuple[float, float]) -> tuple[Vec, float] | None:
        """Brightest LED mix for a color and its luminance, or None if unreachable."""
        target = xy_to_xyz(xy)
        best, best_score = None, 0.0
        for trio in combinations(self._mixable, 3):
            matrix = [[self._leds[c]["xyz"][axis] for c in trio] for axis in range(3)]
            levels = _solve(matrix, target)
            if levels is None or min(levels) < -1e-6 or max(levels) <= 0:
                continue
            peak = max(levels)
            mix = [0.0] * len(self._leds)
            for channel, level in zip(trio, levels, strict=True):
                mix[channel] = max(0.0, level) / peak
            # 1/peak is the luminance reached with the strongest LED at full power.
            if 1 / peak > best_score:
                best, best_score = mix, 1 / peak
        return None if best is None else (best, best_score)

    def _mix_nearest(self, xy: tuple[float, float]) -> tuple[Vec, float]:
        """The mix for a color, or for the closest reachable color towards white."""
        mix = self._mix(xy)
        if mix is None:
            low, high = 0.0, 1.0  # share of the anchor color mixed in
            ax, ay = self._anchor
            for _ in range(14):
                mid = (low + high) / 2
                trial = self._mix((xy[0] + (ax - xy[0]) * mid, xy[1] + (ay - xy[1]) * mid))
                if trial is None:
                    low = mid
                else:
                    high, mix = mid, trial
        if mix is None:
            raise ValueError("The measured channels cannot be mixed")
        return mix

    def _mix_whites(self, xy: tuple[float, float]) -> tuple[float, Vec, float]:
        """(error, mix, luminance) closest to xy using only the white LEDs."""
        first, last = self.white[0]["xyz"], self.white[-1]["xyz"]
        best = (float("inf"), [], 0.0)
        for step in range(101):
            share = step / 100
            peak = max(share, 1 - share)
            a, b = (1 - share) / peak, share / peak
            xyz = [a * p + b * q for p, q in zip(first, last, strict=True)]
            error = color_error(xyz_to_xy(xyz), xy)
            if error < best[0]:
                best = (error, [0.0, 0.0, 0.0, a, b], xyz[1])
        return best

    def _solve_color(self, xy: tuple[float, float], white: bool) -> tuple[Vec, float]:
        key = (xy, white)
        if key not in self._solved:
            if len(self._solved) > 500:
                self._solved.clear()
            self._solved[key] = self._choose(xy, white)
        return self._solved[key]

    def _choose(self, xy: tuple[float, float], white: bool) -> tuple[Vec, float]:
        separate = not self.rgb or not self._whites_mix
        if white and separate and len(self.white) == 2:
            # The white LEDs work alone here, so weigh them against the color LEDs.
            error, mix, luminance = self._mix_whites(xy)
            if not self.rgb:
                return mix, luminance
            color = self._mix_nearest(xy)
            if _use_white_leds(self._mode, (error, luminance), (0.0, color[1])):
                return mix, luminance
            return color
        return self._mix_nearest(xy)

    def max_luminance(self, xy: tuple[float, float], white: bool = False) -> float:
        """Luminance of a color at full power, in sensor units."""
        return self._solve_color(xy, white)[1]

    def drive(self, xy: tuple[float, float], white: bool, level: float) -> Vec:
        """Channel drives (0..1) for a color at a share (0..1) of its full output."""
        mix, _ = self._solve_color(xy, white)
        return [
            _lookup(curve, share * level, 1) if curve else 0.0
            for curve, share in zip(self._curves, mix, strict=True)
        ]

    def luminance(self, drives: Vec) -> float | None:
        """Luminance of any drives (0..1), or None if it needs an unmeasured LED."""
        if not self._whites_mix and max(drives[:3]) > 0:
            drives = drives[:3]
        total = 0.0
        for index, drive in enumerate(drives):
            if drive <= 0:
                continue
            if index >= len(self._leds) or self._leds[index] is None:
                return None
            total += _lookup(self._curves[index], drive, 0) * self._leds[index]["xyz"][1]
        return total

    def dimming(self, drives: Vec, luminance: float) -> float:
        """Factor (0..1) to scale drives by so that they give a luminance."""
        low, high = 0.0, 1.0
        for _ in range(16):
            mid = (low + high) / 2
            if self.luminance([d * mid for d in drives]) < luminance:
                low = mid
            else:
                high = mid
        return high


class ColorBoxModel:
    """A lamp that only accepts colors and/or color temperatures.

    colors: [[requested x, y, measured x, y, luminance], ...]
    whites: [[requested kelvin, measured x, y, luminance], ...]
    Either may be empty. Each has its own curve: [[brightness, output], ...], both 0..1.
    """

    def __init__(
        self,
        colors: list[Vec],
        whites: list[Vec],
        color_curve: list[Vec],
        white_curve: list[Vec],
        mode: str,
    ) -> None:
        self._mode = mode
        self.colors = colors
        self.whites = sorted(whites)
        self._curves = {"xy": _clean_curve(color_curve), "kelvin": _clean_curve(white_curve)}
        self._requests: dict[tuple, tuple[str, Any, float]] = {}

    def _fit(self, xy: tuple[float, float], columns: tuple[int, ...]) -> Vec:
        """Expected result of a request: planes fitted to the nearest measurements."""
        normal = [[0.0] * 3 for _ in range(3)]
        right = [[0.0] * 3 for _ in columns]
        for sample in self.colors:
            ox, oy = sample[0] - xy[0], sample[1] - xy[1]
            weight = 1 / ((ox * ox + oy * oy) ** 2 + 1e-9)
            row = (1.0, ox, oy)
            for i in range(3):
                for column, side in zip(columns, right, strict=True):
                    side[i] += weight * row[i] * sample[column]
                for j in range(3):
                    normal[i][j] += weight * row[i] * row[j]
        fits = [_solve(normal, side) for side in right]
        if any(fit is None for fit in fits):
            nearest = min(self.colors, key=lambda c: hypot(c[0] - xy[0], c[1] - xy[1]))
            return [nearest[column] for column in columns]
        return [fit[0] for fit in fits]

    def predict(self, xy: tuple[float, float]) -> tuple[float, float]:
        x, y = self._fit(xy, (2, 3))
        return x, y

    def _find_color(self, xy: tuple[float, float]) -> tuple[float, tuple[float, float], float]:
        """(error, color to ask for, full luminance) for the best way to show xy."""
        nearest = min(self.colors, key=lambda c: color_error((c[2], c[3]), xy))
        best = (nearest[0], nearest[1])
        best_error = color_error((nearest[2], nearest[3]), xy)
        step = 0.04
        while step > 0.0005 and best_error > 0.0005:
            trials = [
                (best[0] + dx * step, best[1] + dy * step)
                for dx in (-1, 0, 1)
                for dy in (-1, 0, 1)
                if dx or dy
            ]
            # Stay within real colors.
            trials = [t for t in trials if t[0] > 0.1 and t[1] > 0.03 and sum(t) < 1]
            scored = [(color_error(self.predict(t), xy), t) for t in trials]
            error, trial = min(scored, default=(best_error, best))
            if error < best_error:
                best, best_error = trial, error
            else:
                step /= 2
        return best_error, best, self.color_luminance(best)

    def _find_white(self, xy: tuple[float, float]) -> tuple[float, int, float]:
        """(error, kelvin to ask for, full luminance) closest to xy."""
        options = []
        for a, b in zip(self.whites, self.whites[1:] or self.whites, strict=False):
            for step in range(21):
                kelvin, x, y, luminance = (
                    p + (q - p) * step / 20 for p, q in zip(a, b, strict=True)
                )
                options.append((color_error((x, y), xy), round(kelvin), luminance))
        # Several settings can be equally close, so take the brightest of those. That
        # also keeps sensor noise from changing the choice between calibrations.
        limit = min(options)[0] + SAME_COLOR
        return max((o for o in options if o[0] <= limit), key=lambda o: o[2])

    def request(self, xy: tuple[float, float], white: bool) -> tuple[str, Any, float]:
        """("kelvin" or "xy", value to ask for, full luminance) to show xy."""
        key = (xy, white)
        if key not in self._requests:
            if len(self._requests) > 500:
                self._requests.clear()
            self._requests[key] = self._choose(xy, white)
        return self._requests[key]

    def _choose(self, xy: tuple[float, float], white: bool) -> tuple[str, Any, float]:
        if self.whites and (white or not self.colors):
            error, kelvin, luminance = self._find_white(xy)
            if not self.colors:
                return "kelvin", kelvin, luminance
            miss, color, color_luminance = self._find_color(xy)
            if _use_white_leds(self._mode, (error, luminance), (miss, color_luminance)):
                return "kelvin", kelvin, luminance
            return "xy", color, color_luminance
        _, color, luminance = self._find_color(xy)
        return "xy", color, luminance

    def max_luminance(self, xy: tuple[float, float], white: bool = False) -> float:
        """Luminance of a color at full power, in sensor units."""
        return self.request(xy, white)[2]

    def color_luminance(self, xy: tuple[float, float]) -> float:
        """Full luminance when the lamp is asked for xy without correction."""
        measured = [c[4] for c in self.colors]
        return min(max(self._fit(xy, (4,))[0], min(measured)), max(measured))

    def white_luminance(self, kelvin: float) -> float:
        """Full luminance when the lamp is asked for a temperature without correction."""
        kelvin = min(max(kelvin, self.whites[0][0]), self.whites[-1][0])
        for a, b in zip(self.whites, self.whites[1:], strict=False):
            if kelvin <= b[0] and b[0] > a[0]:
                return a[3] + (b[3] - a[3]) * (kelvin - a[0]) / (b[0] - a[0])
        return self.whites[-1][3]

    def brightness(self, level: float, kind: str) -> float:
        """Brightness to ask for (0..1) to get a share (0..1) of full output."""
        return _lookup(self._curves[kind], level, 1)
