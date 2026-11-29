#!/usr/bin/env bash
# SPDX-License-Identifier: MPL-2.0
set -euo pipefail
# Derived from the repository (tests/test_distribution.py checks each
# one is a known kind), so a new script is linted without a list edit.
mapfile -t scripts < <(python3 -I -B tests/shell_files.py)
if [[ "${#scripts[@]}" -eq 0 ]]; then
	echo "test lint: tests/shell_files.py found no shell file" >&2
	exit 1
fi
# One file per bash -n: with several, bash parses the first and takes the rest as its arguments.
for script in "${scripts[@]}"; do
	bash -n "${script}"
done
if command -v shellcheck >/dev/null 2>&1; then
	shellcheck -S warning -x "${scripts[@]}"
else
	toolbox run -c devbox shellcheck -S warning -x "${scripts[@]}"
fi
