# Light Calibration for Home Assistant

Adds a calibrated copy of each light. You pick any color in Home Assistant as usual,
and the copy works out what that lamp must be told to really show it.

## You need

- An ESP32 with an **AS7341** sensor (3V3, GND, SDA to GPIO21, SCL to GPIO22 on a classic ESP32)
- A **halogen or incandescent bulb** with its color temperature printed on it, used once
- A plain white card, a matte black tube for the sensor, and a dark room

## Install

Needs Home Assistant 2025.8 or newer.

1. Add [`esphome/color-sensor.yaml`](esphome/color-sensor.yaml) to your ESP32's ESPHome
   config and flash it.
2. In HACS, open the menu and choose **Custom repositories**. Add
   `https://github.com/Amantux/ha-light-calibration` with the type **Integration**, then
   download **Light Calibration** and restart Home Assistant.

   Without HACS, copy `custom_components/light_calibration` into the `custom_components`
   folder of your Home Assistant config instead, then restart.
3. In **Settings > Devices & services > Add integration**, add **Light Calibration** once
   for each lamp. Choose what to **Align**, and give lamps that should match in brightness
   the same **Brightness group**, for example the room name.

## Calibrate

Aim the sensor at the white card, shielded from the ESP32's own LEDs. Run these in
**Developer tools > Actions**.

1. **Sensor, once.** Light the card with only the halogen bulb, undimmed. Run
   `light_calibration.calibrate_sensor` with the 415nm sensor and the bulb's temperature.
2. **Each lamp.** Let it warm up for 10 minutes or more, then light the card with only that
   lamp. Run `light_calibration.calibrate` on the *calibrated* light. Allow 5 to 10 minutes, or about half
   that with **Second pass** switched off.
   To measure only some of the LEDs, set **LEDs** to *RGB only* or *White (CCW) only*. See below.
3. **Check.** Run `light_calibration.verify` to see the color error before and after.
   About 0.003 is just visible side by side.

Keep the sensor, card and lamp distance the same for every lamp in a brightness group, and
don't change the sensor's `gain` between them. Color doesn't depend on this, but brightness does.

Then use the calibrated lights in dashboards, scenes and automations, not the originals.
If you calibrate the sensor again, calibrate every lamp again too.

## Calibrating RGB and white separately

You can measure the RGB and white (CCW) LEDs in separate runs, or redo just one of them:

- The part you leave out keeps its earlier calibration. If it has none, it stays uncorrected
  and isn't matched in brightness.
- The sensor may move between the two runs. The lamp's other LEDs are measured briefly to
  convert the new readings, so don't recalibrate the sensor or change its `gain` in between.
- On RGBW lamps with a single white LED, whites are corrected only once both parts are done,
  because that LED needs the RGB LEDs to change its color.
- *Brightness only* needs both parts on RGBW and RGBWW lamps.

## Fine-tuning by eye

The sensor isn't perfect, so two lamps can measure the same and still look slightly
different. Each calibrated light has sliders for that on its device page:

| Slider | Changes |
|---|---|
| **White cool to warm**, **White green to pink** | Color temperatures only |
| **Color cool to warm**, **Color green to pink** | Colors only |
| **Brightness trim** | This lamp's brightness compared with the others |

Put two lamps side by side at the same setting, leave the best one alone, and adjust the
other. Changes show at once if the lamp was switched on through its calibrated light. Zero is
the measured calibration. The color sliders only work on calibrated LEDs, and do nothing when
aligning *Brightness only*. `verify` counts your adjustments as errors, because it only
knows what the sensor sees.

## How whites are made

Some lamps make white from their white LEDs or from RGB, but not from both at once. Choose
which under **Configure**:

| Whites | Result |
|---|---|
| **Balanced** (default) | White LEDs, unless they are visibly tinted and RGB can fix that while keeping at least half the brightness |
| **Brightest** | Always the white LEDs |
| **Most accurate color** | Whichever is closest, which can be much dimmer and dims the lamp's whole brightness group |

It makes no difference on lamps that mix all their LEDs. After changing it, run
`light_calibration.refine` to repeat the second pass.

## Second pass

After calibrating, a set of corrected colors is measured and whatever error is left is
corrected too. It helps lamps that only accept a color most. `light_calibration.refine`
repeats it on its own.

## Choosing what to align

| Align | Color | Brightness |
|---|---|---|
| **Color and brightness** (default) | Corrected | Matched to the lamp's group |
| **Color only** | Corrected | The lamp's own full range |
| **Brightness only** | Left as the lamp shows it | Matched to the lamp's group |

To change it, open the lamp's entry under **Light Calibration** and choose **Configure**. You
don't need to calibrate again. Lamps set to *Color only* don't hold back their group.

*Brightness only* is a poor fit for lamps that switch their white LEDs off while showing a
color: Home Assistant leaves those nearly dark for some colors, and the brightness match can be far off (76% in one test).

## Brightness groups

Lamps in a group give the same amount of light for the same color and brightness setting.
100% means the most that *every* lamp in the group can reach for that color, so one weak
lamp holds the others back. Use one group per room, and set a very weak lamp to *Color only*.
A very strong lamp matched to a very weak one gets coarse steps when dim, because lights
only have 255 brightness levels.

## If something goes wrong

| Message | Fix |
|---|---|
| Sensor is overloaded | Move it back, or lower `gain` |
| Sensor cannot see the lamp | Move it closer, or raise `gain` |
| No fresh reading | Check the ESP32 is online and each band has `force_update: true` |

## Test

`sh tests/run.sh` runs simulated lamps in the official Home Assistant image (needs Docker).
