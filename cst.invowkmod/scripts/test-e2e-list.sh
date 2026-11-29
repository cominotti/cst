#!/usr/bin/env bash
# SPDX-License-Identifier: MPL-2.0
set -euo pipefail
args=(--tier 1 --list-tests)
[[ -n "${INVOWK_FLAG_MATCH:-}" ]] && args+=(--match "${INVOWK_FLAG_MATCH}")
[[ -n "${INVOWK_FLAG_TAG:-}" ]] && args+=(--tag "${INVOWK_FLAG_TAG}")
exec python3 -I -B tests/e2e/run.py "${args[@]}"
