#!/usr/bin/env bash
# SPDX-License-Identifier: MPL-2.0
set -euo pipefail
modules="$(git ls-files '*test_*.py' | sed 's|[.]py$||; s|/|.|g' | LC_ALL=C sort)"
if [[ -z "${modules}" ]]; then
	echo "test pick: no unit test modules found" >&2
	exit 1
fi
chosen="$(invowk tui filter --title "Pick a unit test module" --placeholder "Type to filter..." <<<"${modules}")" || exit 0
[[ -z "${chosen}" ]] && exit 0
exec invowk cmd test module "${chosen}"
