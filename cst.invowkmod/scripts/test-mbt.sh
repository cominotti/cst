#!/usr/bin/env bash
# SPDX-License-Identifier: MPL-2.0
set -euo pipefail
# Named mbt_*.py, not test_*.py: the unit suite's discovery (standard library only) never imports them.
mods=()
if [[ "${INVOWK_FLAG_AFFECTED:-false}" == "true" ]]; then
	base=()
	[[ -n "${INVOWK_FLAG_BASE:-}" ]] && base=(--base "${INVOWK_FLAG_BASE}")
	# An assignment, not a process substitution: a git error stops the task (set -e).
	listed="$(python3 -I -B tests/run_unit.py --list-affected-mbt "${base[@]}")"
	if [[ -z "${listed}" ]]; then
		echo "mbt: no module affected"
		exit 0
	fi
	mapfile -t mods <<<"${listed}"
elif [[ -n "${INVOWK_FLAG_BASE:-}" ]]; then
	echo "test mbt: --base needs --affected" >&2
	exit 2
else
	for f in tests/mbt/mbt_*.py; do
		m="${f%.py}"
		mods+=("${m//\//.}")
	done
fi
profile="${INVOWK_FLAG_PROFILE:-${CST_MBT_PROFILE:-}}"
[[ -n "${profile}" ]] && export CST_MBT_PROFILE="${profile}"
[[ "${INVOWK_FLAG_EXAMPLES:-0}" != "0" ]] && export CST_MBT_EXAMPLES="${INVOWK_FLAG_EXAMPLES}"
seed="${INVOWK_FLAG_SEED:-${CST_MBT_SEED:-}}"
if [[ -z "${seed}" && "${profile}" == "nightly" ]]; then
	# One seed for every worker, chosen and printed here, so a failure can be replayed.
	seed="${SRANDOM}"
	echo "mbt: profile nightly, seed ${seed} (replay: invowk cmd test mbt --profile nightly --seed ${seed})"
fi
[[ -n "${seed}" ]] && export CST_MBT_SEED="${seed}"
args=(-v)
[[ "${INVOWK_FLAG_JOBS:-0}" -gt 0 ]] && args+=(--jobs "${INVOWK_FLAG_JOBS}")
exec tests/uv-dev --group mbt python3 -I -B tests/run_unit.py "${args[@]}" "${mods[@]}"
