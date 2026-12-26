#!/bin/sh
# Runs every check, each in its own Home Assistant container, several at a time.
# Usage: [JOBS=16] sh tests/run.sh [Home Assistant version, default stable]
here="$(cd "$(dirname "$0")/.." && (pwd -W 2>/dev/null || pwd))"
export here version="${1:-stable}" out="$(mktemp -d)" MSYS_NO_PATHCONV=1
printf '%s\n' a_rgbww b_rgbww c_rgbw d_bulb e_interlock f_whites brightness brightness_only \
  "parts b_rgbww" "parts c_rgbw" "parts d_bulb" "parts e_interlock" \
  "tuning b_rgbww" "tuning c_rgbw" "tuning d_bulb" "tuning e_interlock" |
  tr '\n' '\0' | xargs -0 -P "${JOBS:-16}" -I RUN sh -c '
    docker run --rm --cpus 1 -v "$here:/work:ro" --entrypoint python3 \
      "ghcr.io/home-assistant/home-assistant:$version" -u -B /work/tests/simulate.py $1 \
      > "$out/$1" 2>&1
    echo "exit code $?" >> "$out/$1"' sh RUN
cat "$out"/*
passed="$(cat "$out"/* | grep -c '^exit code 0$')"
echo "$passed of 16 checks passed on Home Assistant $version"
[ "$passed" = 16 ]
