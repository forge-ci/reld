import importlib.util
import json
import sys
from pathlib import Path
from types import ModuleType

import pytest

REPO_ROOT = Path(__file__).parents[2]
WORKFLOW = REPO_ROOT / ".github" / "workflows" / "benchmark-stats.yml"
OBSOLETE_ASSET_WORKFLOW = REPO_ROOT / ".github" / "workflows" / "benchmark-assets.yml"


def _load_benchmark_plan() -> ModuleType:
    name = "_reld_benchmark_plan"
    existing = sys.modules.get(name)
    if existing is not None:
        return existing
    script = REPO_ROOT / ".github" / "scripts" / "benchmark_plan.py"
    spec = importlib.util.spec_from_file_location(name, script)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


BENCHMARK_PLAN = _load_benchmark_plan()


def test_benchmark_workflow_publishes_one_directory_per_target():
    text = WORKFLOW.read_text()

    assert "matrix:" in text
    assert "ubuntu-24.04" in text
    assert "windows-2022" in text
    assert "macos-15" in text
    assert "x86_64-linux" in text
    assert "x86_64-pc-windows-msvc" in text
    assert "aarch64-apple-darwin" not in text or "matrix.target" in text
    assert "needs: [plan, benchmark]" in text
    assert "needs: [plan, aggregate-gate]" in text
    # The per-target layout is the pipeline's, not the YAML's: the workflow only names the roots.
    assert "--input-root benchmark-input" in text
    assert "--output-root benchmark-stats" in text
    assert "github.event.repository.default_branch" in text
    assert "# ci-plan: .github/scripts/benchmark_plan.py::BenchmarkPlan" in text
    assert "# ci-plan: .github/scripts/benchmark_plan.py::AggregateGatePlan" in text
    assert not OBSOLETE_ASSET_WORKFLOW.exists()


def test_benchmark_workflow_scopes_perf_branches_to_requested_platform():
    text = WORKFLOW.read_text()

    # Iteration branches must not allocate the two unrelated hosted runners. A final
    # cross-platform run remains available explicitly and schedules continue to run all.
    assert '"perf/linux/**"' in text
    assert '"perf/windows/**"' in text
    assert '"perf/macos/**"' in text
    assert '"perf/all/**"' in text
    assert "description: Platforms to benchmark" in text
    assert "default: linux" in text
    assert "fromJSON(needs.plan.outputs.plan || '{}').run_cross_build" in text
    assert "fromJSON(needs.plan.outputs.plan || '{}').cross_drivers" in text
    assert "fromJSON(needs.plan.outputs.plan || '{}').benchmark_targets" in text
    assert "fromJSON(needs.plan.outputs.plan || '{}').run_aggregate" in text
    assert "fromJSON(needs.aggregate-gate.outputs.plan || '{}').run_aggregate" in text
    assert "Run only after an all-platform benchmark" in text


def test_benchmark_workflow_gates_expected_linker_coverage():
    text = WORKFLOW.read_text()

    # The per-platform coverage gate must run on every leg (#63): a missing expected linker
    # fails the build rather than shipping a silent n/a.
    assert "ci.benchmark_coverage" in text
    assert "Assert benchmark coverage" in text

    # Every target supplies its own front door; no permanent pending bridge path may survive.
    assert "--reld-pending" not in text
    assert "reld_pending:" not in text
    assert "'target/release/ld.reld'" in text
    assert "'target/release/reld-link.exe'" in text
    assert "'target/release/ld64.reld'" in text
    assert '--reld "$RELD_DRIVER"' in text
    assert "pwsh" not in text.lower()
    assert "powershell" not in text.lower()
    assert "uv run --no-sync python -m ci.windows_ci install-benchmark-linkers" in text
    assert "uv run --no-sync python -m ci.benchmark_runner" in text
    assert "uv run --no-sync python -m ci.free_runner_disk" in text
    assert '"GITHUB_ACTIONS=$GITHUB_ACTIONS"' in text
    assert '"RUNNER_ENVIRONMENT=$RUNNER_ENVIRONMENT"' in text
    assert "RUNNER_ENVIRONMENT: ${{ runner.environment }}" in text
    assert "--trials 3 --warmup 1" in text
    assert "--manifest ci/e2e/link-workload/Cargo.toml" in text
    assert "--output-mode-report benchmark-output/output-modes.json" in text
    assert "benchmark-output/output-modes.json" in text
    assert "sqlite-bridge" not in text
    assert (
        "--print link-args" not in text
    )  # Python owns capture/replay, not shell YAML.
    assert "will report n/a" not in text
    assert "cargo install --locked wild-linker ||" not in text
    # Reference linkers are pinned (CLAUDE.md); an unpinned install broke on 0.11.0's MSRV.
    assert "cargo install --locked wild-linker --version " in text
    assert "cargo install --locked wild-linker\n" not in text
    assert "ilammy/msvc-dev-cmd@" in text


def test_benchmark_workflow_reports_and_guards_generated_artifacts():
    text = WORKFLOW.read_text()

    assert "Report per-target timings and metadata" in text
    assert "--metadata-output benchmark-output/metadata.json" in text
    assert "python -m ci.benchmark_pipeline" in text
    assert "--summary-only" in text
    assert "--check-readme README.md" in text
    assert "--verify-current-outputs benchmark-stats" in text
    assert "Report benchmark publication outcome" in text
    assert "GITHUB_STEP_SUMMARY" in text
    assert "permissions:\n  contents: read" in text
    assert "    permissions:\n      contents: write" in text


def test_freshness_watchdog_runs_after_failures_only_on_schedule_or_default_branch():
    text = WORKFLOW.read_text()

    assert "freshness:" in text
    assert "needs: [plan, benchmark, aggregate]" in text
    assert (
        "!cancelled() && fromJSON(needs.plan.outputs.plan || '{}').run_freshness"
        in text
    )
    assert "--check-remote-freshness" in text
    assert '--remote-base-url "$RELD_BENCHMARK_RAW_BASE_URL"' in text
    assert '--expected-sha "$GITHUB_SHA"' in text


def test_benchmark_workflow_provisions_uv_and_has_no_bare_python_invocations():
    text = WORKFLOW.read_text()

    assert text.count("astral-sh/setup-uv@") == 3
    assert text.count("uv sync --no-install-project --extra dev") == 3
    assert "uv run --no-project" not in text
    for line in text.splitlines():
        stripped = line.strip()
        assert not stripped.startswith(("python ", "python3 "))


def test_benchmark_workflow_cross_builds_windows_and_macos_drivers():
    text = WORKFLOW.read_text()

    # reld#168: the Windows and macOS legs must not compile the product themselves. The
    # front door is cross-built once on cheap ubuntu runners (mirrors cross-ship.yml) and
    # shipped in as an artifact; only the Linux leg still builds natively.
    assert "cross-build-benchmark-driver:" in text
    assert "needs: [plan, cross-build-benchmark-driver]" in text
    assert "./.github/actions/soldr" in text
    assert "soldr build --package reld --bin ${{ matrix.bin }}" in text
    assert BENCHMARK_PLAN.WINDOWS_DRIVER.bin == "reld-link"
    assert BENCHMARK_PLAN.MACOS_DRIVER.bin == "reld"
    assert BENCHMARK_PLAN.WINDOWS_DRIVER.artifact == "benchmark-driver-windows-msvc"
    assert BENCHMARK_PLAN.MACOS_DRIVER.artifact == "benchmark-driver-macos-arm64"
    assert "name: benchmark-driver-windows-msvc" in text
    assert "name: benchmark-driver-macos-arm64" in text

    # The old on-host product builds for Windows/macOS must be gone; the Linux leg's own
    # native build (no --bin flag) is untouched and must not be matched by these checks.
    assert "uv run --no-sync python -m ci.windows_ci build-benchmark-driver" not in text
    assert "Build Windows COFF reld front door" not in text
    assert "Build macOS Mach-O reld front door" not in text
    assert "$CARGO_COMMAND build --release -p reld --bin reld" not in text
    assert "Download Windows COFF reld front door" in text
    assert "Download macOS Mach-O reld front door" in text
    assert "actions/download-artifact@" in text
    assert text.count("if-no-files-found: error") == 3


@pytest.mark.parametrize(
    (
        "event_name",
        "ref",
        "ref_name",
        "platforms_input",
        "expected_cross",
        "expected_targets",
        "expected_aggregate",
        "expected_default",
        "expected_freshness",
    ),
    [
        (
            "schedule",
            "refs/heads/main",
            "main",
            "",
            (BENCHMARK_PLAN.WINDOWS_DRIVER, BENCHMARK_PLAN.MACOS_DRIVER),
            ("x86_64-linux", "x86_64-pc-windows-msvc", "aarch64-apple-darwin"),
            True,
            True,
            True,
        ),
        (
            "workflow_dispatch",
            "refs/heads/main",
            "main",
            "linux",
            (),
            ("x86_64-linux",),
            False,
            True,
            False,
        ),
        (
            "workflow_dispatch",
            "refs/heads/main",
            "main",
            "windows",
            (BENCHMARK_PLAN.WINDOWS_DRIVER,),
            ("x86_64-pc-windows-msvc",),
            False,
            True,
            False,
        ),
        (
            "workflow_dispatch",
            "refs/heads/main",
            "main",
            "macos",
            (BENCHMARK_PLAN.MACOS_DRIVER,),
            ("aarch64-apple-darwin",),
            False,
            True,
            False,
        ),
        (
            "workflow_dispatch",
            "refs/heads/main",
            "main",
            "all",
            (BENCHMARK_PLAN.WINDOWS_DRIVER, BENCHMARK_PLAN.MACOS_DRIVER),
            ("x86_64-linux", "x86_64-pc-windows-msvc", "aarch64-apple-darwin"),
            True,
            True,
            True,
        ),
        (
            "workflow_dispatch",
            "refs/heads/feat/test",
            "feat/test",
            "all",
            (BENCHMARK_PLAN.WINDOWS_DRIVER, BENCHMARK_PLAN.MACOS_DRIVER),
            ("x86_64-linux", "x86_64-pc-windows-msvc", "aarch64-apple-darwin"),
            True,
            False,
            False,
        ),
        (
            "push",
            "refs/heads/perf/linux/exp",
            "perf/linux/exp",
            "",
            (),
            ("x86_64-linux",),
            False,
            False,
            False,
        ),
        (
            "push",
            "refs/heads/perf/windows/exp",
            "perf/windows/exp",
            "",
            (BENCHMARK_PLAN.WINDOWS_DRIVER,),
            ("x86_64-pc-windows-msvc",),
            False,
            False,
            False,
        ),
        (
            "push",
            "refs/heads/perf/macos/exp",
            "perf/macos/exp",
            "",
            (BENCHMARK_PLAN.MACOS_DRIVER,),
            ("aarch64-apple-darwin",),
            False,
            False,
            False,
        ),
        (
            "push",
            "refs/heads/perf/all/exp",
            "perf/all/exp",
            "",
            (BENCHMARK_PLAN.WINDOWS_DRIVER, BENCHMARK_PLAN.MACOS_DRIVER),
            ("x86_64-linux", "x86_64-pc-windows-msvc", "aarch64-apple-darwin"),
            True,
            False,
            False,
        ),
    ],
)
def test_benchmark_plan_matrix_and_gates(
    event_name: str,
    ref: str,
    ref_name: str,
    platforms_input: str,
    expected_cross: tuple[object, ...],
    expected_targets: tuple[str, ...],
    expected_aggregate: bool,
    expected_default: bool,
    expected_freshness: bool,
) -> None:
    plan = BENCHMARK_PLAN.compute_benchmark_plan(
        event_name=event_name,
        ref=ref,
        ref_name=ref_name,
        default_branch="main",
        platforms_input=platforms_input,
    )
    assert plan.run_cross_build is bool(expected_cross)
    assert plan.cross_drivers == expected_cross
    assert plan.run_benchmark is True
    assert plan.benchmark_targets == expected_targets
    assert plan.run_aggregate is expected_aggregate
    assert plan.is_default_branch is expected_default
    assert plan.run_freshness is expected_freshness


@pytest.mark.parametrize(
    ("requested", "result", "expected"),
    [
        (True, "success", True),
        (True, "failure", False),
        (True, "cancelled", False),
        (True, "skipped", False),
        (False, "success", False),
    ],
)
def test_aggregate_gate_plan(requested: bool, result: str, expected: bool) -> None:
    gate = BENCHMARK_PLAN.compute_aggregate_gate_plan(
        run_aggregate_requested=requested,
        benchmark_result=result,
    )
    assert gate.run_aggregate is expected


def test_benchmark_plan_cli_writes_github_output(tmp_path: Path) -> None:
    out = tmp_path / "github_output.txt"
    rc = BENCHMARK_PLAN.main(
        [
            "plan",
            "--event-name",
            "schedule",
            "--ref",
            "refs/heads/main",
            "--ref-name",
            "main",
            "--default-branch",
            "main",
            "--github-output",
            str(out),
        ]
    )
    assert rc == 0
    line = out.read_text(encoding="utf-8").strip()
    assert line.startswith("plan=")
    payload = json.loads(line.removeprefix("plan="))
    assert payload["run_cross_build"] is True
    assert payload["run_aggregate"] is True
    assert payload["run_freshness"] is True
    assert len(payload["cross_drivers"]) == 2
    assert len(payload["benchmark_targets"]) == 3

    gate_out = tmp_path / "gate_output.txt"
    rc_gate = BENCHMARK_PLAN.main(
        [
            "aggregate-gate",
            "--run-aggregate",
            "true",
            "--benchmark-result",
            "success",
            "--github-output",
            str(gate_out),
        ]
    )
    assert rc_gate == 0
    gate_payload = json.loads(
        gate_out.read_text(encoding="utf-8").strip().removeprefix("plan=")
    )
    assert gate_payload == {"run_aggregate": True}
