from pathlib import Path

WORKFLOW = Path(__file__).parents[2] / ".github" / "workflows" / "benchmark-stats.yml"
OBSOLETE_ASSET_WORKFLOW = (
    Path(__file__).parents[2] / ".github" / "workflows" / "benchmark-assets.yml"
)


def test_benchmark_workflow_publishes_one_directory_per_target():
    text = WORKFLOW.read_text()

    assert "matrix:" in text
    assert "ubuntu-24.04" in text
    assert "windows-2022" in text
    assert "macos-15" in text
    assert "x86_64-linux" in text
    assert "x86_64-pc-windows-msvc" in text
    assert "aarch64-apple-darwin" in text
    assert "needs: benchmark" in text
    # The per-target layout is the pipeline's, not the YAML's: the workflow only names the roots.
    assert "--input-root benchmark-input" in text
    assert "--output-root benchmark-stats" in text
    assert "github.event.repository.default_branch" in text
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
    assert "startsWith(github.ref_name, 'perf/windows/')" in text
    assert "startsWith(github.ref_name, 'perf/macos/')" in text
    assert "startsWith(github.ref_name, 'perf/all/')" in text
    assert "inputs.platforms == 'all'" in text
    assert "inputs.platforms == 'windows'" in text
    assert "inputs.platforms == 'macos'" in text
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
    assert "needs: [benchmark, aggregate]" in text
    assert "always()" in text
    assert "github.event_name == 'schedule'" in text
    assert "--check-remote-freshness" in text
    assert '--remote-base-url "$RELD_BENCHMARK_RAW_BASE_URL"' in text
    assert '--expected-sha "$GITHUB_SHA"' in text


def test_benchmark_workflow_provisions_uv_and_has_no_bare_python_invocations():
    text = WORKFLOW.read_text()

    assert text.count("astral-sh/setup-uv@") == 3
    assert text.count("uv sync --extra dev") == 3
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
    assert "needs: cross-build-benchmark-driver" in text
    assert "zackees/setup-soldr@main" in text
    assert "soldr build --package reld --bin ${{ matrix.bin }}" in text
    assert '"bin":"reld-link"' in text
    assert '"bin":"reld"' in text
    assert "benchmark-driver-windows-msvc" in text
    assert "benchmark-driver-macos-arm64" in text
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
    assert "actions/download-artifact@v4" in text
    assert text.count("if-no-files-found: error") == 3
