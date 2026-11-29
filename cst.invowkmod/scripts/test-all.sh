#!/usr/bin/env bash
# SPDX-License-Identifier: MPL-2.0
set -euo pipefail
e2e_args=(--tier 1 --tier 2)
[[ "${INVOWK_FLAG_ALLOW_PRIVILEGED:-false}" == "true" ]] && e2e_args+=(--allow-privileged)
# Stop before the long unit and lint runs if tier 2 is not allowed here.
python3 -I -B tests/e2e/run.py "${e2e_args[@]}" --check-only
# The fast gates: the same task CI runs.
invowk cmd check
[[ "${INVOWK_FLAG_KEEP_LOGS:-false}" == "true" ]] && e2e_args+=(--keep-logs)
[[ "${INVOWK_FLAG_REBUILD:-false}" == "true" ]] && e2e_args+=(--rebuild)
python3 -I -B tests/e2e/run.py "${e2e_args[@]}"
