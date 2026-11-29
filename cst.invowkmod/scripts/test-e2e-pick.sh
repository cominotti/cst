#!/usr/bin/env bash
# SPDX-License-Identifier: MPL-2.0
set -euo pipefail
tags_list="$(
	python3 -I -B tests/e2e/run.py --tier 1 --list-tests |
		awk -F'[][]' 'NF >= 2 { n = split($2, a, ","); for (i = 1; i <= n; i++) { gsub(/^[[:space:]]+|[[:space:]]+$/, "", a[i]); if (a[i] != "") print a[i] } }' |
		LC_ALL=C sort -u
)"
if [[ -z "${tags_list}" ]]; then
	echo "test e2e pick: no Tier 1 E2E tags found" >&2
	exit 1
fi
mapfile -t tag_options <<<"${tags_list}"
chosen="$(invowk tui choose --no-limit --title "Pick Tier 1 E2E tag(s)" "${tag_options[@]}")" || exit 0
[[ -z "${chosen}" ]] && exit 0
tags="$(paste -sd, - <<<"${chosen}")"
args=(--tag "${tags}")
[[ "${INVOWK_FLAG_KEEP_LOGS:-false}" == "true" ]] && args+=(--keep_logs)
[[ "${INVOWK_FLAG_REBUILD:-false}" == "true" ]] && args+=(--rebuild)
[[ "${INVOWK_FLAG_JOBS:-0}" != "0" ]] && args+=(--jobs "${INVOWK_FLAG_JOBS}")
exec invowk cmd test e2e tier1 "${args[@]}"
