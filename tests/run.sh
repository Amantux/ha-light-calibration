#!/bin/sh
# Runs every check at the same time, each in its own container.
here="$(cd "$(dirname "$0")/.." && (pwd -W 2>/dev/null || pwd))"
out="$(mktemp -d)"
for run in a_rgbww b_rgbww c_rgbw d_bulb e_interlock f_whites brightness brightness_only \
  "parts b_rgbww" "parts c_rgbw" "parts d_bulb" "parts e_interlock" \
  "tuning b_rgbww" "tuning c_rgbw" "tuning d_bulb" "tuning e_interlock"; do
  (MSYS_NO_PATHCONV=1 docker run --rm --cpus 1 -v "$here:/work:ro" --entrypoint python3 \
    ghcr.io/home-assistant/home-assistant:stable -u -B /work/tests/simulate.py $run \
    > "$out/$run" 2>&1; echo "exit code $?" >> "$out/$run") &
done
wait
cat "$out"/*
