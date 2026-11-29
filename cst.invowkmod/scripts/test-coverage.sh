#!/usr/bin/env bash
# SPDX-License-Identifier: MPL-2.0
set -euo pipefail
out="${INVOWK_FLAG_OUT-}"
if [[ -z "${out}" ]]; then
	# The cache folder every dev tool uses (tests/xdg_cache.py); -I leaves the checkout off sys.path.
	base="$(python3 -I -B -c 'import os, sys; sys.path.insert(0, os.getcwd()); from tests.xdg_cache import NO_CACHE_BASE, cache_base; base = cache_base(os.environ); print(base) if base else sys.exit(f"test coverage: {NO_CACHE_BASE}")')"
	out="${base}/cst-coverage/$(date +%Y%m%d-%H%M%S)"
fi
if [[ "${out}" != /* ]]; then
	echo "test coverage: --out must be an absolute path (outside the checkout)" >&2
	exit 2
fi
repo="$(pwd -P)"
# Judged before anything is created: a refused folder is never made.
out="$(realpath -m -- "${out}")"
if [[ "${out}/" == "${repo}/"* ]]; then
	echo "test coverage: ${out} is inside the checkout; give a folder outside it" >&2
	exit 2
fi
mkdir -p "${out}"
# coverage runs the suite on uv's Python without -B: keep __pycache__ out of the checkout.
export PYTHONDONTWRITEBYTECODE=1
cov=(tests/uv-dev --group coverage coverage)
data="--data-file=${out}/coverage.data"
"${cov[@]}" run "${data}" tests/run_unit.py --jobs 1
"${cov[@]}" report "${data}" >"${out}/report.txt"
"${cov[@]}" json "${data}" -q -o "${out}/coverage.json"
"${cov[@]}" html "${data}" -q -d "${out}/html"
echo "test coverage: reports in ${out} (report.txt, coverage.json, html/index.html)"
python3 -I -B tests/coverage_floors.py "${out}/coverage.json" | tee "${out}/floors.txt"
