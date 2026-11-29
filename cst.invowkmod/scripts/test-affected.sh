#!/usr/bin/env bash
# SPDX-License-Identifier: MPL-2.0
set -euo pipefail
base=()
[[ -n "${INVOWK_FLAG_BASE:-}" ]] && base=(--base "${INVOWK_FLAG_BASE}")
if [[ "${INVOWK_FLAG_LIST:-false}" == "true" ]]; then
	exec python3 -I -B tests/run_unit.py --list-affected "${base[@]}"
fi
jobs=()
[[ "${INVOWK_FLAG_JOBS:-0}" != "0" ]] && jobs=(--jobs "${INVOWK_FLAG_JOBS}")
python3 -I -B tests/run_unit.py -v --affected "${jobs[@]}" "${base[@]}"
# The tests/mbt modules need uv: asked for only when the change affects one, so a
# change that affects none runs without uv, as the unit tests do.
mbt="$(python3 -I -B tests/run_unit.py --list-affected-mbt "${base[@]}")"
if [[ -n "${mbt}" ]]; then
	invowk cmd test mbt --affected "${jobs[@]}" "${base[@]}"
fi
