#!/usr/bin/env bash
# SPDX-License-Identifier: MPL-2.0
set -euo pipefail
args=(--tier 1)
[[ "${INVOWK_FLAG_KEEP_LOGS:-false}" == "true" ]] && args+=(--keep-logs)
[[ "${INVOWK_FLAG_REBUILD:-false}" == "true" ]] && args+=(--rebuild)
[[ -n "${INVOWK_FLAG_MATCH:-}" ]] && args+=(--match "${INVOWK_FLAG_MATCH}")
[[ -n "${INVOWK_FLAG_TAG:-}" ]] && args+=(--tag "${INVOWK_FLAG_TAG}")
if [[ -n "${INVOWK_FLAG_SHARD:-}" ]]; then
	args+=(--shard "${INVOWK_FLAG_SHARD}")
	[[ "${INVOWK_FLAG_JOBS:-0}" != "0" ]] && args+=(--jobs "${INVOWK_FLAG_JOBS}")
else
	args+=(--jobs "${INVOWK_FLAG_JOBS:-0}")
fi
[[ "${INVOWK_FLAG_LIST_TESTS:-false}" == "true" ]] && args+=(--list-tests)
exec python3 -I -B tests/e2e/run.py "${args[@]}"
