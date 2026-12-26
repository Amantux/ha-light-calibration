"""Constants for Light Calibration."""

DOMAIN = "light_calibration"

CONF_SOURCE = "source"
CONF_MODES = "source_modes"
CONF_MIN_KELVIN = "min_kelvin"
CONF_MAX_KELVIN = "max_kelvin"
CONF_BRIGHTNESS_GROUP = "brightness_group"
CONF_ALIGN = "align"

ALIGN_BOTH = "both"
ALIGN_COLOR = "color"
ALIGN_BRIGHTNESS = "brightness"

CONF_WHITES = "whites"

WHITES_BALANCED = "balanced"
WHITES_BRIGHTEST = "brightest"
WHITES_ACCURATE = "accurate"

# By-eye adjustments, each a slider.
TRIM_WHITE_WARM = "white_warm"
TRIM_WHITE_PINK = "white_pink"
TRIM_COLOR_WARM = "color_warm"
TRIM_COLOR_PINK = "color_pink"
TRIM_BRIGHTNESS = "brightness"

DEFAULT_BRIGHTNESS_GROUP = "Home"

DEFAULT_MIN_KELVIN = 2000
DEFAULT_MAX_KELVIN = 6500
