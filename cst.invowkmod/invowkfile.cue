// SPDX-License-Identifier: MPL-2.0
import "list"

default_shell: "/bin/bash"
workdir: ".."
invowk_version: ">=0.20.0"

// Explicit host environment allowlists by task concern (zero findings at `invowk audit --severity info`).
_env_base: [
	"PATH",
	"HOME",
	"USER",
	"LOGNAME",
	"TMPDIR",
	"LANG",
	"LC_ALL",
	"LC_CTYPE",
	"TERM",
	"COLORTERM",
	"NO_COLOR",
	"CLICOLOR",
	"CLICOLOR_FORCE",
	"XDG_CACHE_HOME",
	"XDG_CONFIG_HOME",
	"XDG_DATA_HOME",
	"XDG_RUNTIME_DIR",
	"CI",
	"GITHUB_ACTIONS",
]
_env_invowk: ["INVOWK_CONFIG", "INVOWK_NO_CWD"]
_env_network: [
	"HTTP_PROXY",
	"HTTPS_PROXY",
	"NO_PROXY",
	"http_proxy",
	"https_proxy",
	"no_proxy",
	"SSL_CERT_FILE",
	"SSL_CERT_DIR",
	"REQUESTS_CA_BUNDLE",
	"CURL_CA_BUNDLE",
]
// Never include in `test workflows` or `ci uv-audit` (tests/test_workflow_audit.py forbids UV_*/ZIZMOR_* there).
_env_uv_cache: ["UV_CACHE_DIR"]
_env_toolbox: ["DBUS_SESSION_BUS_ADDRESS", "CONTAINER_HOST", "TOOLBOX_PATH"]
_env_mbt: ["CST_TEST_JOBS", "CST_MBT_PROFILE", "CST_MBT_EXAMPLES", "CST_MBT_SEED", "HYPOTHESIS_PROFILE"]
_env_docker: [
	"DOCKER_HOST",
	"DOCKER_CONFIG",
	"DOCKER_CONTEXT",
	"DOCKER_TLS_VERIFY",
	"DOCKER_CERT_PATH",
	"DOCKER_BUILDKIT",
	"CONTAINER_HOST",
	"CONTAINERS_CONF",
	"CONTAINERS_STORAGE_CONF",
	"CST_E2E_BUILD_CACHE_FROM",
	"CST_E2E_ALLOW_PRIVILEGED",
	"CST_E2E_KEEP_LOGS",
]
_env_quint: ["JAVA_HOME", "NODE_OPTIONS", "NPM_CONFIG_CACHE"]
_env_cst_host: [
	"XDG_STATE_HOME",
	"DBUS_SESSION_BUS_ADDRESS",
	"WAYLAND_DISPLAY",
	"DISPLAY",
	"PULSE_SERVER",
	"SUDO_USER",
	"CST_PROG",
	"CST_NAME",
	"CST_DOCTOR_CONTAINER",
	"CST_DOCTOR_ROOT",
	"CST_DOCTOR_NOW",
	"CST_PERF_ROOT",
	"CST_TOOLCHAINS_HERE",
	"CST_TOOLCHAINS_NOW",
	"JOURNAL_STREAM",
	"CARGO_HOME",
	"RUSTUP_HOME",
	"RUSTC_WRAPPER",
	"SCCACHE_DIR",
	"SCCACHE_CACHE_SIZE",
	"CARGO_NET_OFFLINE",
	"UV_CACHE_DIR",
	"TZ",
	"XDG_DATA_DIRS",
]
_watch_ignore: ["**/.git/**", "**/__pycache__/**", "tests/e2e/.artifacts/**"]
_watch_python: [
	"**/*.py",
	"pyproject.toml",
	"bluetooth/bt-*",
	"btrfs/btrfs-*",
	"btrfs/chrome-cache",
	"btrfs/cst-pending-alerts",
	"btrfs/docker-*",
	"cpu/cpu-*",
	"cpu/game-profile",
	"cpu/vm-pin",
	"desktop/cst-desktop",
	"doctor/cst-doctor",
	"perf/cst-perf",
	"sync/cst-sync",
	"tests/mutation/cst-mutation",
	"tests/quint/cst-quint",
	"toolchains/cst-toolchains",
	"vm/cst-vm",
]

depends_on: {
	tools: [
		{alternatives: ["python3"]},
		{alternatives: ["bash"]},
	]
}

cmds: [
	{
		// The one entry point for people, agents and CI (fast-gates and nightly run it).
		name:        "check"
		category:    "check"
		description: "Run every fast gate: invowk validate and audit, test lint, test pylint, test types, test workflows, test unit (the docs gate is in the unit suite)"
		depends_on: {
			tools: [
				{alternatives: ["invowk"]},
				{alternatives: ["git"]},
				{alternatives: ["shellcheck", "toolbox"]},
				{alternatives: ["uv"]},
			]
			cmds: [
				{alternatives: ["test lint"]},
				{alternatives: ["test pylint"]},
				{alternatives: ["test types"]},
				{alternatives: ["test workflows"]},
				{alternatives: ["test unit"]},
			]
			capabilities: [{alternatives: ["unprivileged"]}]
		}
		implementations: [{
			platforms: [{name: "linux"}]
			runtimes: [{
				name:              "native"
				env_inherit_mode:  "allow"
				env_inherit_allow: list.Concat([_env_base, _env_invowk, _env_toolbox, _env_network, _env_uv_cache, ["CST_TEST_JOBS"]])
			}]
			timeout: "20m"
			script: {content: """
				set -euo pipefail
				# Each gate by its own task (one copy of each script list and step).
				invowk validate cst.invowkmod
				invowk audit --severity info cst.invowkmod
				invowk cmd test lint
				invowk cmd test pylint
				invowk cmd test types
				invowk cmd test workflows
				invowk cmd test unit
				"""}
		}]
	},
	{
		name:        "fmt"
		category:    "check"
		description: "Apply ruff's safe fixes (ruff check --fix), then format every Python file (ruff format), through uv (tests/uv-dev)"
		depends_on: {
			tools: [{alternatives: ["uv"]}]
			capabilities: [{alternatives: ["unprivileged"]}]
		}
		implementations: [{
			platforms: [{name: "linux"}]
			runtimes: [{
				name:              "native"
				env_inherit_mode:  "allow"
				env_inherit_allow: list.Concat([_env_base, _env_network, _env_uv_cache])
			}]
			script: {content: """
				set -euo pipefail
				# Fixes first: a fix can change a line the formatter would then rewrite.
				tests/uv-dev ruff check --fix
				tests/uv-dev ruff format
				"""}
		}]
	},
	{
		name:        "test unit"
		category:    "test"
		description: "Run all unit tests in parallel across CPU cores (with a socket as stdin, see tests/run_unit.py) without generating __pycache__"
		depends_on: {
			tools:        [{alternatives: ["git"]}]
			capabilities: [{alternatives: ["unprivileged"]}]
		}
		flags: [
			{name: "jobs", type: "int", default_value: "0", validation: "^[0-9]+$", description: "Worker processes (0 = auto: CST_TEST_JOBS, else one per CPU of the affinity; 1 = single-process)"},
		]
		implementations: [{
			platforms: [{name: "linux"}]
			runtimes: [{
				name:              "native"
				env_inherit_mode:  "allow"
				env_inherit_allow: list.Concat([_env_base, ["CST_TEST_JOBS"]])
			}]
			timeout: "15m"
			script: {content: """
				set -euo pipefail
				args=(-v)
				[[ "${INVOWK_FLAG_JOBS:-0}" -gt 0 ]] && args+=(--jobs "${INVOWK_FLAG_JOBS}")
				exec python3 -I -B tests/run_unit.py "${args[@]}"
				"""}
		}]
	},
	{
		name:        "test arch"
		category:    "test"
		description: "Run the static gate modules only (tests/run_unit.py --gates: architecture, budgets, entry points, manifest, Python and shell lists, docs)"
		depends_on: {
			tools:        [{alternatives: ["git"]}]
			capabilities: [{alternatives: ["unprivileged"]}]
		}
		watch: {
			patterns: list.Concat([_watch_python, ["**/*.md", "**/*.sh", "**/*.bash", "cst.invowkmod/**", ".github/**"]])
			debounce: "500ms"
			ignore:   _watch_ignore
		}
		implementations: [{
			platforms: [{name: "linux"}]
			runtimes: [{
				name:              "native"
				env_inherit_mode:  "allow"
				env_inherit_allow: _env_base
			}]
			timeout: "5m"
			script: {content: "python3 -I -B tests/run_unit.py -v --gates"}
		}]
	},
	{
		name:        "test affected"
		category:    "test"
		description: "Run only the unit test modules statically affected by changes (plus static gates; falls back to the full suite for cst_core or shared files), then the affected tests/mbt modules (invowk cmd test mbt --affected, only when there are some)"
		depends_on: {
			tools: [
				{alternatives: ["git"]},
				{alternatives: ["invowk"]},
			]
			cmds: [
				{alternatives: ["test mbt"]},
			]
			capabilities: [{alternatives: ["unprivileged"]}]
		}
		flags: [
			{name: "base", description: "Git ref to diff against (default: merge-base with main, or HEAD)"},
			{name: "list", type: "bool", default_value: "false", description: "List selected modules without running tests"},
			{name: "jobs", type: "int", default_value: "0", validation: "^[0-9]+$", description: "Worker processes (0 = auto: CST_TEST_JOBS, else one per CPU of the affinity; 1 = single-process)"},
		]
		watch: {
			patterns: list.Concat([_watch_python, ["cst.invowkmod/**"]])
			debounce: "500ms"
			ignore:   _watch_ignore
		}
		implementations: [{
			platforms: [{name: "linux"}]
			runtimes: [{
				name:              "native"
				env_inherit_mode:  "allow"
				env_inherit_allow: list.Concat([_env_base, _env_invowk, _env_network, _env_uv_cache, _env_mbt])
			}]
			timeout: "15m"
			script: {file: "scripts/test-affected.sh"}
		}]
	},
	{
		name:        "test module"
		category:    "test"
		description: "Run one unit test module, class or method through tests/run_unit.py (so the socket-stdin gate still applies)"
		depends_on: {
			capabilities: [{alternatives: ["unprivileged"]}]
		}
		args: [
			{name: "name", description: "A unittest name, e.g. vm.tests.test_vm or vm.tests.test_vm.PartsTest.test_disks_nvram_tpm", required: true},
		]
		watch: {
			patterns: list.Concat([_watch_python, ["cst.invowkmod/**"]])
			debounce: "500ms"
			ignore:   _watch_ignore
		}
		implementations: [{
			platforms: [{name: "linux"}]
			runtimes: [{
				name:              "native"
				env_inherit_mode:  "allow"
				env_inherit_allow: list.Concat([_env_base, ["CST_TEST_JOBS"]])
			}]
			script: {content: """
				set -euo pipefail
				exec python3 -I -B tests/run_unit.py -v "${INVOWK_ARG_NAME}"
				"""}
		}]
	},
	{
		name:        "test pick"
		category:    "test"
		description: "Interactively fuzzy-pick a unit test module (invowk tui filter) and run it through tests/run_unit.py"
		depends_on: {
			tools: [
				{alternatives: ["invowk"]},
				{alternatives: ["git"]},
			]
			cmds: [
				{alternatives: ["test module"]},
			]
			capabilities: [
				{alternatives: ["tty"]},
				{alternatives: ["unprivileged"]},
			]
		}
		implementations: [{
			platforms: [{name: "linux"}]
			runtimes: [{
				name:              "native"
				env_inherit_mode:  "allow"
				env_inherit_allow: list.Concat([_env_base, _env_invowk, ["CST_TEST_JOBS"]])
			}]
			script: {file: "scripts/test-pick.sh"}
		}]
	},
	{
		name:        "test docs"
		category:    "test"
		description: "Run the docs gate alone (tests/test_docs.py: links and anchors, the AGENTS.md index, skills and rules)"
		depends_on: {
			tools:        [{alternatives: ["git"]}]
			capabilities: [{alternatives: ["unprivileged"]}]
		}
		watch: {
			patterns: ["**/*.md", ".agents/**", "tests/test_docs.py"]
			debounce: "500ms"
			ignore:   _watch_ignore
		}
		implementations: [{
			platforms: [{name: "linux"}]
			runtimes: [{
				name:              "native"
				env_inherit_mode:  "allow"
				env_inherit_allow: _env_base
			}]
			script: {content: "python3 -I -B tests/run_unit.py -v tests.test_docs"}
		}]
	},
	{
		name:        "test license"
		category:    "test"
		description: "Run the license header gate alone (tests/test_license_headers.py: the SPDX line in every file, the exemptions, LICENSE's notice)"
		depends_on: {
			tools:        [{alternatives: ["git"]}]
			capabilities: [{alternatives: ["unprivileged"]}]
		}
		watch: {
			patterns: ["**/*"]
			debounce: "500ms"
			ignore:   _watch_ignore
		}
		implementations: [{
			platforms: [{name: "linux"}]
			runtimes: [{
				name:              "native"
				env_inherit_mode:  "allow"
				env_inherit_allow: _env_base
			}]
			script: {content: "python3 -I -B tests/run_unit.py -v tests.test_license_headers"}
		}]
	},
	{
		name:        "fix license"
		category:    "check"
		description: "List the files that lack the SPDX license header (dry run); with --apply, insert it (tests/license_headers.py; a second run changes nothing)"
		depends_on: {
			tools:        [{alternatives: ["git"]}]
			capabilities: [{alternatives: ["unprivileged"]}]
		}
		flags: [
			{name: "apply", type: "bool", default_value: "false", description: "Insert the header instead of only listing the files"},
		]
		implementations: [{
			platforms: [{name: "linux"}]
			runtimes: [{
				name:              "native"
				env_inherit_mode:  "allow"
				env_inherit_allow: _env_base
			}]
			script: {content: """
				set -euo pipefail
				if [[ "${INVOWK_FLAG_APPLY:-false}" == "true" ]]; then
					exec python3 -I -B tests/license_headers.py --apply
				fi
				exec python3 -I -B tests/license_headers.py
				"""}
		}]
	},
	{
		name:        "fix budgets"
		category:    "check"
		description: "List the budget, ceiling and allow-list entries the code is below (dry run); with --apply, lower them to the measured values (tests/fix_budgets.py; never raises or adds an entry; RUFF_BUDGETS is measured through uv)"
		depends_on: {
			tools: [{alternatives: ["uv"]}]
			capabilities: [{alternatives: ["unprivileged"]}]
		}
		flags: [
			{name: "apply", type: "bool", default_value: "false", description: "Rewrite the tables instead of only listing the entries"},
		]
		implementations: [{
			platforms: [{name: "linux"}]
			runtimes: [{
				name:              "native"
				env_inherit_mode:  "allow"
				env_inherit_allow: list.Concat([_env_base, _env_network, _env_uv_cache])
			}]
			script: {content: """
				set -euo pipefail
				if [[ "${INVOWK_FLAG_APPLY:-false}" == "true" ]]; then
					exec python3 -I -B tests/fix_budgets.py --apply
				fi
				exec python3 -I -B tests/fix_budgets.py
				"""}
		}]
	},
	{
		name:        "test lint"
		category:    "test"
		description: "Run bash -n and shellcheck on every shell file of the checkout (the list tests/shell_files.py prints)"
		depends_on: {
			tools: [
				{alternatives: ["git"]},
				{alternatives: ["shellcheck", "toolbox"]},
			]
			capabilities: [{alternatives: ["unprivileged"]}]
		}
		watch: {
			patterns: [
				"**/*.sh",
				"**/*.bash",
				"cst.invowkmod/scripts/**",
				"tests/shell_files.py",
				"cst",
				"btrfs/btrfs-notify",
				"btrfs/btrfs-snapshot",
				"btrfs/btrfs-stall-watch",
				"toolchains/rustc-wrapper",
				"tests/uv-dev",
			]
			debounce: "500ms"
			ignore:   _watch_ignore
		}
		implementations: [{
			platforms: [{name: "linux"}]
			runtimes: [{
				name:              "native"
				env_inherit_mode:  "allow"
				env_inherit_allow: list.Concat([_env_base, _env_toolbox])
			}]
			script: {file: "scripts/test-lint.sh"}
		}]
	},
	{
		name:        "test pylint"
		category:    "test"
		description: "Run ruff's linter (the rules in pyproject.toml), its format check and the ruff budgets (tests/ruff_budget.py) on every Python file, through uv (tests/uv-dev)"
		depends_on: {
			tools: [{alternatives: ["uv"]}]
			capabilities: [{alternatives: ["unprivileged"]}]
		}
		watch: {
			patterns: _watch_python
			debounce: "500ms"
			ignore:   _watch_ignore
		}
		implementations: [{
			platforms: [{name: "linux"}]
			runtimes: [{
				name:              "native"
				env_inherit_mode:  "allow"
				env_inherit_allow: list.Concat([_env_base, _env_network, _env_uv_cache])
			}]
			script: {content: """
				set -euo pipefail
				tests/uv-dev ruff check
				tests/uv-dev ruff format --check
				python3 -I -B tests/ruff_budget.py
				"""}
		}]
	},
	{
		name:        "test types"
		category:    "test"
		description: "Run ty on the ty gate list and ruff's annotation rules (ANN) on every Python file, through uv (tests/uv-dev)"
		depends_on: {
			tools: [{alternatives: ["uv"]}]
			capabilities: [{alternatives: ["unprivileged"]}]
		}
		watch: {
			patterns: _watch_python
			debounce: "500ms"
			ignore:   _watch_ignore
		}
		implementations: [{
			platforms: [{name: "linux"}]
			runtimes: [{
				name:              "native"
				env_inherit_mode:  "allow"
				env_inherit_allow: list.Concat([_env_base, _env_network, _env_uv_cache])
			}]
			script: {content: """
				set -euo pipefail
				# --group mbt: ty resolves the imports of tests/mbt (hypothesis) only when the
				# group is in the tools' environment. Without it a fresh environment (CI) fails
				# with import-not-found, while one that once had the group passes.
				tests/uv-dev --group mbt ty check
				tests/uv-dev ruff check --select ANN
				"""}
		}]
	},
	{
		name:        "test workflows"
		category:    "test"
		description: "Run zizmor offline on the workflows, the actions and dependabot.yml of .github, with the exceptions in .github/zizmor.yml (a file it cannot read fails), through uv (tests/uv-dev)"
		depends_on: {
			tools: [{alternatives: ["uv"]}]
			capabilities: [{alternatives: ["unprivileged"]}]
		}
		implementations: [{
			platforms: [{name: "linux"}]
			runtimes: [{
				name:              "native"
				env_inherit_mode:  "allow"
				env_inherit_allow: list.Concat([_env_base, _env_network])
			}]
			script: {content: "tests/uv-dev zizmor --offline --strict-collection --config .github/zizmor.yml .github"}
		}]
	},
	{
		// Slow (a second unit run): the nightly runs it, `check` does not. See docs/dev-tools.md, "Coverage".
		name:        "test coverage"
		category:    "test"
		description: "Run the unit suite under coverage.py (statements and branches), write the reports and check COVERAGE_FLOORS of tests/coverage_floors.py (domain and application layers), through uv (tests/uv-dev)"
		flags: [
			{name: "out", validation: "^/", description: "A folder outside the checkout for the data and the reports (default: a new folder under ~/.cache/cst-coverage/)"},
		]
		depends_on: {
			tools: [
				{alternatives: ["uv"]},
				{alternatives: ["git"]},
			]
			capabilities: [{alternatives: ["unprivileged"]}]
		}
		implementations: [{
			platforms: [{name: "linux"}]
			runtimes: [{
				name:              "native"
				env_inherit_mode:  "allow"
				env_inherit_allow: list.Concat([_env_base, _env_network, _env_uv_cache])
			}]
			timeout: "20m"
			script: {file: "scripts/test-coverage.sh"}
		}]
	},
	{
		// Not part of `check`: CI runs it as a step of its own (ci profile) and in the nightly (nightly profile).
		// See docs/dev-tools.md, "Property and model-based tests".
		name:        "test mbt"
		category:    "test"
		description: "Run the Hypothesis property and state-machine tests of tests/mbt (mbt_*.py) through tests/run_unit.py, on uv's Python with the mbt group (tests/uv-dev)"
		flags: [
			{name: "profile", validation: "^(dev|ci|nightly)$", description: "dev (random, example database under ~/.cache/cst-mbt/), ci (derandomized, no database) or nightly (random, 500 examples, a seed printed); default: ci under CI, else dev"},
			{name: "examples", type: "int", default_value: "0", validation: "^[0-9]+$", description: "Examples per test (0 = the profile's: 100, or 500 for nightly)"},
			{name: "seed", validation: "^[0-9]+$", description: "Seed every test (replays a nightly run: its log prints the seed); default: CST_MBT_SEED, else none (nightly: a new one, printed)"},
			{name: "jobs", type: "int", default_value: "0", validation: "^[0-9]+$", description: "Worker processes (0 = auto: CST_TEST_JOBS, else one per CPU of the affinity; 1 = single-process)"},
			{name: "affected", type: "bool", default_value: "false", description: "Only the modules the change affects (tests/run_unit.py --list-affected-mbt)"},
			{name: "base", description: "With --affected: the git ref to diff against (default: merge-base with main, or HEAD)"},
		]
		depends_on: {
			tools: [
				{alternatives: ["uv"]},
				{alternatives: ["git"]},
			]
			capabilities: [{alternatives: ["unprivileged"]}]
		}
		implementations: [{
			platforms: [{name: "linux"}]
			runtimes: [{
				name:              "native"
				env_inherit_mode:  "allow"
				env_inherit_allow: list.Concat([_env_base, _env_network, _env_uv_cache, _env_mbt])
			}]
			timeout: "10m"
			script: {file: "scripts/test-mbt.sh"}
		}]
	},
	{
		// Optional and slow: `test all` and CI do not run it. See docs/dev-tools.md, "Mutation testing".
		name:        "test mutation"
		category:    "test"
		description: "Mutation-test one Python helper with cosmic-ray, on a throwaway copy, inside a bubblewrap sandbox (tests/mutation/cst-mutation, through uv)"
		args: [
			{name: "helper", description: "The Python file to mutate, relative to the top of the checkout, e.g. swap/domain.py", required: true},
			{name: "test_module", description: "The unittest module that tests it, e.g. swap.tests.test_swap", required: true},
		]
		flags: [
			{name: "base", description: "Mutate the lines changed since this git ref (what happens without --all or --functions, with main)"},
			{name: "all", type: "bool", default_value: "false", description: "Mutate the whole file"},
			{name: "functions", description: "Mutate only these functions: comma-separated def names (methods and nested defs count)"},
			{name: "out", description: "A new or empty folder for the session and the reports (default: a new folder under ~/.cache/cst-mutation/)"},
			{name: "timeout", type: "int", default_value: "60", validation: "^[1-9][0-9]*$", description: "Seconds per mutant before it counts as killed"},
		]
		depends_on: {
			tools: [
				{alternatives: ["uv"]},
				{alternatives: ["bwrap"]},
				{alternatives: ["git"]},
			]
			capabilities: [{alternatives: ["unprivileged"]}]
		}
		implementations: [{
			platforms: [{name: "linux"}]
			runtimes: [{
				name:              "native"
				env_inherit_mode:  "allow"
				env_inherit_allow: list.Concat([_env_base, _env_network, _env_uv_cache])
			}]
			timeout: "30m"
			script: {content: """
				set -euo pipefail
				args=("${INVOWK_ARG_HELPER}" "${INVOWK_ARG_TEST_MODULE}" --timeout "${INVOWK_FLAG_TIMEOUT:-60}")
				[[ -n "${INVOWK_FLAG_BASE:-}" ]] && args+=(--base "${INVOWK_FLAG_BASE}")
				[[ "${INVOWK_FLAG_ALL:-false}" == "true" ]] && args+=(--all)
				[[ -n "${INVOWK_FLAG_FUNCTIONS:-}" ]] && args+=(--functions "${INVOWK_FLAG_FUNCTIONS}")
				[[ -n "${INVOWK_FLAG_OUT:-}" ]] && args+=(--out "${INVOWK_FLAG_OUT}")
				exec tests/uv-dev --group mutation python3 -I -B tests/mutation/cst-mutation "${args[@]}"
				"""}
		}]
	},
	{
		// Optional: `check` does not run it; CI runs it when the module or the spec changes, and in the nightly.
		// See docs/dev-tools.md, "Model checking with Quint (optional)".
		name:        "test quint"
		category:    "test"
		description: "Model-check the Quint specs with TLC (every instance, every property), or write their traces again (--traces); pinned quint, Apalache and evaluator, checked by SHA-256, in ~/.cache/cst-quint (tests/quint/cst-quint)"
		flags: [
			{name: "instance", description: "Only this instance (a module of the spec, such as nocow_ab)"},
			{name: "spec", description: "Check this file instead of the checked-in spec (a planted copy, say)"},
			{name: "traces", type: "bool", default_value: "false", description: "Write the checked-in traces again (simulator and Apalache), then run the replay"},
			{name: "keep", type: "bool", default_value: "false", description: "Keep the work folder under ~/.cache/cst-quint/work"},
		]
		depends_on: {
			tools: [
				{alternatives: ["node"]},
				{alternatives: ["npm"]},
				{alternatives: ["java"]},
				{alternatives: ["curl"]},
			]
			capabilities: [{alternatives: ["unprivileged"]}]
		}
		implementations: [{
			platforms: [{name: "linux"}]
			runtimes: [{
				name:              "native"
				env_inherit_mode:  "allow"
				env_inherit_allow: list.Concat([_env_base, _env_network, _env_quint])
			}]
			timeout: "20m"
			script: {content: """
				set -euo pipefail
				args=()
				[[ -n "${INVOWK_FLAG_INSTANCE:-}" ]] && args+=(--instance "${INVOWK_FLAG_INSTANCE}")
				[[ -n "${INVOWK_FLAG_SPEC:-}" ]] && args+=(--spec "${INVOWK_FLAG_SPEC}")
				[[ "${INVOWK_FLAG_TRACES:-false}" == "true" ]] && args+=(--traces)
				[[ "${INVOWK_FLAG_KEEP:-false}" == "true" ]] && args+=(--keep)
				exec nice -n 10 /usr/bin/python3 -I -B tests/quint/cst-quint "${args[@]}"
				"""}
		}]
	},
	{
		name:        "test e2e list"
		category:    "test"
		description: "List matching Tier 1 E2E tests without requiring Docker (tests/e2e/run.py --tier 1 --list-tests)"
		depends_on: {
			capabilities: [{alternatives: ["unprivileged"]}]
		}
		flags: [
			{name: "match", description: "Substring or glob pattern(s) on test name, comma-separated (e.g. test_02,test_157)"},
			{name: "tag", description: "Semantic tag(s), comma-separated (smoke, btrfs, cpu, bluetooth, swap, toolchains, vm, doctor, install, nas)"},
		]
		implementations: [{
			platforms: [{name: "linux"}]
			runtimes: [{
				name:              "native"
				env_inherit_mode:  "allow"
				env_inherit_allow: _env_base
			}]
			script: {file: "scripts/test-e2e-list.sh"}
		}]
	},
	{
		name:        "test e2e tier1"
		category:    "test"
		description: "Run Docker Layer 1 E2E suite (systemd PID 1, toolchains, bluetooth/wp, restic+SFTP, alerts, doctor)"
		depends_on: {
			tools: [{alternatives: ["docker"]}]
			capabilities: [{alternatives: ["containers"]}]
		}
		flags: [
			{name: "keep_logs", type: "bool", default_value: "false", description: "Preserve collected journald/systemd artifacts even on success"},
			{name: "rebuild", type: "bool", default_value: "false", description: "Force rebuild of E2E Docker images"},
			{name: "match", description: "Substring or glob pattern(s) on test name, comma-separated (e.g. test_02,test_157)"},
			{name: "tag", description: "Semantic tag(s), comma-separated (smoke, btrfs, cpu, bluetooth, swap, toolchains, vm, doctor, install, nas)"},
			{name: "shard", validation: "^[1-9][0-9]*/[1-9][0-9]*$", description: "Run only shard I/N (e.g. 1/3)"},
			{name: "jobs", type: "int", default_value: "0", validation: "^[0-9]+$", description: "Parallel Tier 1 containers (0 = auto, 1 = single container; forbidden > 1 with --shard)"},
			{name: "list_tests", type: "bool", default_value: "false", description: "List matching Tier 1 tests without starting Docker (use 'test e2e list' when Docker is unavailable)"},
		]
		implementations: [{
			platforms: [{name: "linux"}]
			runtimes: [{
				name:              "native"
				env_inherit_mode:  "allow"
				env_inherit_allow: list.Concat([_env_base, _env_docker, _env_network])
			}]
			timeout: "20m"
			script: {file: "scripts/test-e2e-tier1.sh"}
		}]
	},
	{
		name:        "test e2e pick"
		category:    "test"
		description: "Interactively pick one or more Tier 1 E2E tags (invowk tui choose --no-limit) and run them"
		depends_on: {
			tools: [
				{alternatives: ["invowk"]},
				{alternatives: ["docker"]},
			]
			cmds: [
				{alternatives: ["test e2e tier1"]},
			]
			capabilities: [
				{alternatives: ["tty"]},
				{alternatives: ["containers"]},
			]
		}
		flags: [
			{name: "keep_logs", type: "bool", default_value: "false", description: "Preserve collected journald/systemd artifacts even on success"},
			{name: "rebuild", type: "bool", default_value: "false", description: "Force rebuild of E2E Docker images"},
			{name: "jobs", type: "int", default_value: "0", validation: "^[0-9]+$", description: "Parallel Tier 1 containers (0 = auto, 1 = single container)"},
		]
		implementations: [{
			platforms: [{name: "linux"}]
			runtimes: [{
				name:              "native"
				env_inherit_mode:  "allow"
				env_inherit_allow: list.Concat([_env_base, _env_invowk, _env_docker, _env_network])
			}]
			timeout: "20m"
			script: {file: "scripts/test-e2e-pick.sh"}
		}]
	},
	{
		name:        "test e2e tier2"
		category:    "test"
		description: "Run Docker Layer 2 E2E suite (--privileged loopback btrfs RAID1, DinD, cgroups v2, Polkit; needs --allow_privileged or CST_E2E_ALLOW_PRIVILEGED=1)"
		depends_on: {
			tools: [{alternatives: ["docker"]}]
			capabilities: [{alternatives: ["containers"]}]
			filepaths: [{alternatives: ["/dev/loop-control"]}]
		}
		flags: [
			{name: "keep_logs", type: "bool", default_value: "false", description: "Preserve collected journald/systemd artifacts even on success"},
			{name: "rebuild", type: "bool", default_value: "false", description: "Force rebuild of E2E Docker images"},
			{name: "allow_privileged", type: "bool", default_value: "false", description: "Opt in to tier 2's --privileged container, which sees this machine's block devices (same as CST_E2E_ALLOW_PRIVILEGED=1; meant for disposable CI runners and VMs)"},
		]
		implementations: [{
			platforms: [{name: "linux"}]
			runtimes: [{
				name:              "native"
				env_inherit_mode:  "allow"
				env_inherit_allow: list.Concat([_env_base, _env_docker, _env_network])
			}]
			timeout: "30m"
			script: {content: """
				set -euo pipefail
				args=(--tier 2)
				[[ "${INVOWK_FLAG_KEEP_LOGS:-false}" == "true" ]] && args+=(--keep-logs)
				[[ "${INVOWK_FLAG_REBUILD:-false}" == "true" ]] && args+=(--rebuild)
				[[ "${INVOWK_FLAG_ALLOW_PRIVILEGED:-false}" == "true" ]] && args+=(--allow-privileged)
				exec python3 -I -B tests/e2e/run.py "${args[@]}"
				"""}
		}]
	},
	{
		name:        "test all"
		category:    "test"
		description: "Run the fast gates (check), then the Docker Layer 1 and Docker Layer 2 E2E suites (Layer 2 needs --allow_privileged or CST_E2E_ALLOW_PRIVILEGED=1)"
		depends_on: {
			tools: [
				{alternatives: ["invowk"]},
				{alternatives: ["git"]},
				{alternatives: ["docker"]},
				{alternatives: ["shellcheck", "toolbox"]},
				{alternatives: ["uv"]},
			]
			cmds: [
				{alternatives: ["check"]},
			]
			capabilities: [
				{alternatives: ["containers"]},
				{alternatives: ["unprivileged"]},
			]
			filepaths: [{alternatives: ["/dev/loop-control"]}]
		}
		flags: [
			{name: "keep_logs", type: "bool", default_value: "false", description: "Preserve collected journald/systemd artifacts even on success"},
			{name: "rebuild", type: "bool", default_value: "false", description: "Force rebuild of E2E Docker images"},
			{name: "allow_privileged", type: "bool", default_value: "false", description: "Opt in to tier 2's --privileged container, which sees this machine's block devices (same as CST_E2E_ALLOW_PRIVILEGED=1; meant for disposable CI runners and VMs)"},
		]
		implementations: [{
			platforms: [{name: "linux"}]
			runtimes: [{
				name:              "native"
				env_inherit_mode:  "allow"
				env_inherit_allow: list.Concat([_env_base, _env_invowk, _env_toolbox, _env_docker, _env_network, _env_uv_cache, ["CST_TEST_JOBS"]])
			}]
			timeout: "50m"
			script: {file: "scripts/test-all.sh"}
		}]
	},
	{
		name:        "ci audit"
		category:    "ci"
		description: "Run invowk audit --severity info as JSON into a report file, and add its summary to the GitHub job summary when there is one (.github/scripts/audit_summary.py)"
		depends_on: {
			tools: [{alternatives: ["invowk"]}]
		}
		flags: [
			{name: "report", default_value: "audit-report.json", description: "Where to write the JSON report (relative to the top of the checkout, or absolute)"},
		]
		implementations: [{
			platforms: [{name: "linux"}]
			runtimes: [{
				name:              "native"
				env_inherit_mode:  "allow"
				env_inherit_allow: list.Concat([_env_base, _env_invowk, ["GITHUB_STEP_SUMMARY"]])
			}]
			script: {content: """
				set -euo pipefail
				report="${INVOWK_FLAG_REPORT:-audit-report.json}"
				rc=0
				invowk audit --format json --severity info cst.invowkmod > "${report}" || rc=$?
				python3 -I -B .github/scripts/audit_summary.py "${report}" "${rc}"
				exit "${rc}"
				"""}
		}]
	},
	{
		// Needs the network (the vulnerability database): the nightly runs it, `check` does not.
		name:        "ci uv-audit"
		category:    "ci"
		description: "Check every package of uv.lock (all dependency groups) against the known vulnerabilities, with uv audit --locked (needs the network; the nightly runs it)"
		depends_on: {
			tools: [{alternatives: ["uv"]}]
			capabilities: [{alternatives: ["internet"]}]
		}
		implementations: [{
			platforms: [{name: "linux"}]
			runtimes: [{
				name:              "native"
				env_inherit_mode:  "allow"
				env_inherit_allow: list.Concat([_env_base, _env_network])
			}]
			timeout: "5m"
			script: {content: "uv audit --locked --preview-features audit-command"}
		}]
	},
	{
		// Intentionally native+docker rather than runtime: "container": Fedora SELinux :z relabels the
		// checkout (disallowed by FastGatesTaskTest), while selinux_label: "none" fails invowk audit
		// without operator container.selinux_labeling: "disabled" in config.cue; native also preserves
		// exact 1:1 parity with ci.yml's /repo:ro + runuser -u ci invocation.
		name:        "ci fast-gates"
		category:    "ci"
		description: "Run CI's fast-gates (invowk cmd check, and optionally test mbt --profile ci) locally in a Fedora 45 Docker container as the non-root ci user, mounting the checkout read-only"
		depends_on: {
			tools: [
				{alternatives: ["docker"]},
				{alternatives: ["invowk"]},
			]
			capabilities: [{alternatives: ["containers"]}]
		}
		flags: [
			{name: "mbt", type: "bool", default_value: "false", description: "Also run invowk cmd test mbt --profile ci (as CI fast-gates does)"},
			{name: "rebuild", type: "bool", default_value: "false", description: "Rebuild the local cst-ci-fast-gates:local Docker image"},
			{name: "jobs", type: "int", default_value: "0", validation: "^[0-9]+$", description: "Worker processes for unit/mbt tests inside the container (0 = auto / CST_TEST_JOBS)"},
		]
		implementations: [{
			platforms: [{name: "linux"}]
			runtimes: [{
				name:              "native"
				env_inherit_mode:  "allow"
				env_inherit_allow: list.Concat([_env_base, _env_docker, _env_network, ["CST_TEST_JOBS"]])
			}]
			timeout: "25m"
			script: {file: "scripts/ci-fast-gates.sh"}
		}]
	},
	{
		name:        "ci pin-invowk"
		category:    "ci"
		description: "Print the archive and binary SHA256 pins for .github/actions/setup-invowk (downloads to a temp dir; verifies cosign)"
		depends_on: {
			capabilities: [{alternatives: ["internet"]}]
		}
		args: [
			{name: "version", validation: "^v[0-9]+\\.[0-9]+\\.[0-9]+$|^v[0-9]+\\.[0-9]+\\.[0-9]+-[0-9A-Za-z.-]+$", description: "Exact invowk release tag, e.g. v0.20.0", required: true},
		]
		flags: [
			{name: "skip_cosign", type: "bool", default_value: "false", description: "Skip the cosign check of checksums.txt when cosign is not installed (prints a warning; do not commit pins made this way unchecked)"},
		]
		implementations: [{
			platforms: [{name: "linux"}]
			runtimes: [{
				name:              "native"
				env_inherit_mode:  "allow"
				env_inherit_allow: list.Concat([_env_base, _env_network])
			}]
			timeout: "5m"
			script: {content: """
				set -euo pipefail
				args=("${INVOWK_ARG_VERSION}")
				[[ "${INVOWK_FLAG_SKIP_COSIGN:-false}" == "true" ]] && args+=(--skip-cosign)
				exec python3 -I -B .github/scripts/pin_invowk.py "${args[@]}"
				"""}
		}]
	},
	{
		name:        "cst doctor"
		category:    "cst"
		description: "Run cst read-only workstation doctor (all flags passed through to ./cst doctor)"
		passthrough: true
		depends_on: {
			capabilities: [{alternatives: ["unprivileged"]}]
		}
		implementations: [{
			platforms: [{name: "linux"}]
			runtimes: [{
				name:              "native"
				env_inherit_mode:  "allow"
				env_inherit_allow: list.Concat([_env_base, _env_cst_host])
			}]
			script: {content: """
				exec ./cst doctor "$@"
				"""}
		}]
	},
	{
		name:        "cst status"
		category:    "cst"
		description: "Show consolidated read-only status across cst modules (all flags passed through to ./cst status)"
		passthrough: true
		implementations: [{
			platforms: [{name: "linux"}]
			runtimes: [{
				name:              "native"
				env_inherit_mode:  "allow"
				env_inherit_allow: list.Concat([_env_base, _env_cst_host])
			}]
			script: {content: """
				exec ./cst status "$@"
				"""}
		}]
	},
	{
		name:        "cst perf"
		category:    "cst"
		description: "Run cst read-only responsiveness snapshot and bottleneck diagnosis (all flags passed through to ./cst perf)"
		passthrough: true
		depends_on: {
			capabilities: [{alternatives: ["unprivileged"]}]
		}
		implementations: [{
			platforms: [{name: "linux"}]
			runtimes: [{
				name:              "native"
				env_inherit_mode:  "allow"
				env_inherit_allow: list.Concat([_env_base, _env_cst_host])
			}]
			script: {content: """
				exec ./cst perf "$@"
				"""}
		}]
	},
	{
		name:        "cst sync plan"
		category:    "cst"
		description: "Dry-run refresh plan for installed CST components (./cst sync plan; read-only; all flags passed through)"
		passthrough: true
		depends_on: {
			capabilities: [{alternatives: ["unprivileged"]}]
		}
		implementations: [{
			platforms: [{name: "linux"}]
			runtimes: [{
				name:              "native"
				env_inherit_mode:  "allow"
				env_inherit_allow: list.Concat([_env_base, _env_cst_host])
			}]
			script: {content: """
				exec ./cst sync plan "$@"
				"""}
		}]
	},
]
