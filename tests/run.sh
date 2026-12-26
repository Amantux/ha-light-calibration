#!/bin/sh
# Runs every simulated lamp at the same time, each in its own container.
here="$(cd "$(dirname "$0")/.." && (pwd -W 2>/dev/null || pwd))"
out="$(mktemp -d)"
for lamp in a_rgbww b_rgbww c_rgbw d_bulb e_interlock f_whites brightness brightness_only; do
  (MSYS_NO_PATHCONV=1 docker run --rm --cpus 1 -v "$here:/work:ro" --entrypoint python3 \
    ghcr.io/home-assistant/home-assistant:stable -u -B /work/tests/simulate.py $lamp \
    > "$out/$lamp" 2>&1; echo "exit code $?" >> "$out/$lamp") &
done
wait
cat "$out"/*
