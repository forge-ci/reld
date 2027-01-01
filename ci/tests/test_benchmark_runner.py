import json
import os
import statistics
from io import StringIO
from pathlib import Path

import pytest

import ci.benchmark_runner as runner_module
from ci.benchmark_runner import (
    BENCHMARK_PACKAGE,
    CONFIGURATIONS,
    DEFAULT_MANIFEST,
    BenchmarkError,
    ExecutableOracle,
    LinkCommand,
    Linker,
    _discard_verified_output,
    _parse_phase_timings,
    _validate_executable,
    assert_output_mode_improvement,
    assert_significant_workload,
    benchmark_environment,
    benchmark_linkers_round_robin,
    benchmark_replay,
    cargo_capture_command,
    parse_print_link_args,
    prune_capture_artifacts,
    reld_output_mode_linkers,
    replace_output,
    replay_command,
    startup_probe_command,
)


def test_configurations_are_exactly_the_three_public_lto_rows():
    assert [
        (configuration.label, configuration.profile) for configuration in CONFIGURATIONS
    ] == [
        ("no-LTO", "linkbench-no-lto"),
        ("ThinLTO", "linkbench-thin-lto"),
        ("full-LTO", "linkbench-full-lto"),
    ]


def test_profiles_use_default_codegen_units():
    manifest = DEFAULT_MANIFEST.read_text(encoding="utf-8")

    assert "codegen-units" not in manifest


def test_cargo_capture_command_builds_the_idiomatic_project_once():
    command = cargo_capture_command(
        cargo="soldr cargo",
        manifest=Path("ci/e2e/link-workload/Cargo.toml"),
        profile="linkbench-thin-lto",
        target_dir=Path("target/link-benchmark"),
    )

    assert command == [
        "soldr",
        "cargo",
        "rustc",
        "--locked",
        "--manifest-path",
        str(Path("ci/e2e/link-workload/Cargo.toml")),
        "--package",
        "linkbench-app",
        "--profile",
        "linkbench-thin-lto",
        "--target-dir",
        str(Path("target/link-benchmark")),
        "--",
        "-C",
        "save-temps=yes",
        "--print",
        "link-args",
    ]


def test_linux_capture_uses_clang_without_gccs_synthetic_lto_plugin():
    command = cargo_capture_command(
        cargo="soldr cargo",
        manifest=Path("ci/e2e/link-workload/Cargo.toml"),
        profile="linkbench-no-lto",
        target_dir=Path("target/link-benchmark"),
        linker="clang",
    )

    separator = command.index("--")
    assert command[separator + 1 : separator + 3] == ["-C", "linker=clang"]
    assert "plugin" not in " ".join(command)


def test_capture_timeout_is_reported_as_benchmark_failure(tmp_path: Path, monkeypatch):
    def time_out(*args, **kwargs):
        del args, kwargs
        raise runner_module.subprocess.TimeoutExpired(["cargo"], timeout=12)

    monkeypatch.setattr(runner_module.subprocess, "run", time_out)
    with pytest.raises(BenchmarkError, match="no-LTO compilation/capture exceeded 12s"):
        runner_module.capture_final_link(
            CONFIGURATIONS[0],
            cargo="soldr cargo",
            manifest=tmp_path / "Cargo.toml",
            target_dir=tmp_path / "target",
            environment={},
            log=StringIO(),
            timeout_seconds=12,
        )


def test_each_configuration_is_replayed_then_released_before_the_next_capture(
    tmp_path: Path, monkeypatch
):
    events: list[str] = []
    linker = Linker("wild", tmp_path / "wild")

    def fake_capture(configuration, **kwargs):
        del kwargs
        events.append(f"capture:{configuration.label}")
        output = tmp_path / configuration.profile / "app"
        return LinkCommand("cc", ("input.o", "-o", str(output)), output, False)

    def fake_prune(captured, *, profile_dir, log):
        del captured, log
        events.append(f"prune:{profile_dir.name}")

    def fake_oracle(output, **kwargs):
        del kwargs
        events.append(f"oracle:{output.parent.name}")
        return ExecutableOracle("OK reference\n", "")

    def fake_startup(*args, **kwargs):
        del args, kwargs
        events.append("startup")
        return 0.01

    def fake_replay(captured, selected_linker, **kwargs):
        del captured
        events.append(f"replay:{selected_linker.label}")
        kwargs["sample_sink"].append(1.0)
        kwargs["output_size_sink"].append(256 * 1024 * 1024)
        return 1.0

    def fake_release(*, profile_dir, target_dir, log):
        del target_dir
        del log
        events.append(f"release:{profile_dir.name}")

    monkeypatch.setattr(
        runner_module, "linkers_for_target", lambda target, reld: (linker,)
    )
    monkeypatch.setattr(runner_module, "benchmark_environment", lambda: {})
    monkeypatch.setattr(runner_module, "capture_final_link", fake_capture)
    monkeypatch.setattr(runner_module, "capture_executable_oracle", fake_oracle)
    monkeypatch.setattr(runner_module, "prune_capture_artifacts", fake_prune)
    monkeypatch.setattr(runner_module, "benchmark_startup", fake_startup)
    monkeypatch.setattr(runner_module, "benchmark_replay", fake_replay)
    monkeypatch.setattr(runner_module, "release_capture_artifacts", fake_release)

    runner_module.run_benchmark(
        target="x86_64-linux",
        reld=tmp_path / "reld",
        manifest=tmp_path / "Cargo.toml",
        workdir=tmp_path / "work",
        target_dir=tmp_path / "target",
        cargo="soldr cargo",
        trials=3,
        warmup=1,
        log=StringIO(),
    )

    assert events == [
        "capture:no-LTO",
        "oracle:linkbench-no-lto",
        "prune:linkbench-no-lto",
        "startup",
        "replay:wild",
        "replay:wild",
        "replay:wild",
        "replay:wild",
        "release:linkbench-no-lto",
        "capture:ThinLTO",
        "oracle:linkbench-thin-lto",
        "prune:linkbench-thin-lto",
        "replay:wild",
        "replay:wild",
        "replay:wild",
        "replay:wild",
        "release:linkbench-thin-lto",
        "capture:full-LTO",
        "oracle:linkbench-full-lto",
        "prune:linkbench-full-lto",
        "replay:wild",
        "replay:wild",
        "replay:wild",
        "replay:wild",
        "release:linkbench-full-lto",
    ]


def test_linker_trials_rotate_order_and_preserve_every_sample(
    tmp_path: Path, monkeypatch
):
    captured = LinkCommand("cc", ("main.o", "-o", "/old/app"), Path("/old/app"), False)
    linkers = tuple(
        Linker(label, tmp_path / label) for label in ("wild", "reld", "mmap")
    )
    calls: list[str] = []

    def fake_replay(captured, linker, *, sample_sink, output_size_sink, **kwargs):
        del captured, kwargs
        calls.append(linker.label)
        sample_sink.append(float(len(calls)))
        output_size_sink.append(256 * 1024 * 1024)
        return sample_sink[0]

    monkeypatch.setattr(runner_module, "benchmark_replay", fake_replay)

    medians, samples, sizes, orders = benchmark_linkers_round_robin(
        captured,
        linkers,
        oracle=ExecutableOracle("OK reference\n", ""),
        output_dir=tmp_path / "out",
        cwd=tmp_path,
        environment={},
        warmup=1,
        trials=3,
        use_driver_shim=True,
    )

    assert calls == [
        "wild",
        "reld",
        "mmap",
        "reld",
        "mmap",
        "wild",
        "mmap",
        "wild",
        "reld",
        "wild",
        "reld",
        "mmap",
    ]
    assert orders == [
        ["reld", "mmap", "wild"],
        ["mmap", "wild", "reld"],
        ["wild", "reld", "mmap"],
    ]
    assert all(len(values) == 3 for values in samples.values())
    assert all(len(values) == 3 for values in sizes.values())
    assert set(medians) == {"wild", "reld", "mmap"}


def test_four_diagnostic_contenders_each_occupy_every_round_position(
    tmp_path: Path, monkeypatch
):
    captured = LinkCommand("cc", ("main.o", "-o", "/old/app"), Path("/old/app"), False)
    linkers = tuple(
        Linker(label, tmp_path / label)
        for label in ("baseline", "default", "mmap", "buffer")
    )

    def fake_replay(captured, linker, *, sample_sink, output_size_sink, **kwargs):
        del captured, linker, kwargs
        sample_sink.append(1.0)
        output_size_sink.append(256 * 1024 * 1024)
        return 1.0

    monkeypatch.setattr(runner_module, "benchmark_replay", fake_replay)

    _, _, _, orders = benchmark_linkers_round_robin(
        captured,
        linkers,
        oracle=ExecutableOracle("OK reference\n", ""),
        output_dir=tmp_path / "out",
        cwd=tmp_path,
        environment={},
        warmup=1,
        trials=4,
        use_driver_shim=True,
    )

    for linker in linkers:
        assert {order.index(linker.label) for order in orders} == {0, 1, 2, 3}


@pytest.mark.parametrize(
    "head_seconds,passes", [(0.75, True), (0.95, False), (1.2, False), (1.02, False)]
)
def test_linux_output_mode_report_retains_metadata_samples_sizes_and_phases(
    tmp_path: Path, monkeypatch, capsys, head_seconds, passes
):
    report_path = tmp_path / "output-modes.json"
    baseline_reld = tmp_path / "baseline-reld"
    baseline_reld.write_bytes(b"baseline")
    wild = Linker("wild", tmp_path / "wild")

    def fake_capture(configuration, **kwargs):
        del kwargs
        output = tmp_path / configuration.profile / "app"
        return LinkCommand("clang", ("input.o", "-o", str(output)), output, False)

    def fake_round_robin(captured, linkers, **kwargs):
        del captured
        trial_count = kwargs["trials"]
        samples = {
            linker.label: (
                [head_seconds] * trial_count
                if linker.label == "default"
                else [1.0] * trial_count
            )
            for linker in linkers
        }
        sizes = {linker.label: [256 * 1024 * 1024] * trial_count for linker in linkers}
        orders = [[linker.label for linker in linkers]] * trial_count
        return (
            {
                linker.label: statistics.median(samples[linker.label])
                for linker in linkers
            },
            samples,
            sizes,
            orders,
        )

    monkeypatch.setattr(
        runner_module, "linkers_for_target", lambda target, reld: (wild,)
    )
    monkeypatch.setattr(runner_module, "benchmark_environment", lambda: {})
    monkeypatch.setattr(
        runner_module, "_linux_filesystem_type", lambda path, environment: "ext4"
    )
    monkeypatch.setattr(runner_module, "capture_final_link", fake_capture)
    monkeypatch.setattr(
        runner_module,
        "capture_executable_oracle",
        lambda *args, **kwargs: ExecutableOracle("OK reference\n", ""),
    )
    monkeypatch.setattr(
        runner_module, "prune_capture_artifacts", lambda *args, **kwargs: None
    )
    monkeypatch.setattr(
        runner_module, "release_capture_artifacts", lambda **kwargs: None
    )
    monkeypatch.setattr(
        runner_module, "benchmark_startup", lambda *args, **kwargs: 0.01
    )
    monkeypatch.setattr(
        runner_module, "benchmark_linkers_round_robin", fake_round_robin
    )
    monkeypatch.setattr(
        runner_module,
        "capture_reld_phase_trace",
        lambda *args, **kwargs: (
            {
                "Create output file": 0.02,
                "Compute build ID": 0.05,
                "Write data to file": 0.7,
                "Flush and unmap output file": 0.01,
            },
            256 * 1024 * 1024,
            "phase trace",
        ),
    )

    def run():
        return runner_module.run_benchmark(
            target="x86_64-linux",
            reld=tmp_path / "reld",
            manifest=tmp_path / "Cargo.toml",
            workdir=tmp_path / "work",
            target_dir=tmp_path / "target",
            cargo="soldr cargo",
            trials=3,
            warmup=1,
            log=StringIO(),
            output_mode_report=report_path,
            baseline_reld=baseline_reld,
        )

    if passes:
        assert "## Link Benchmark: x86_64-linux" in run()
    else:
        with pytest.raises(BenchmarkError):
            run()
    output = capsys.readouterr().out
    assert "improved -" not in output
    direction = "improved" if head_seconds < 1 else "regressed"
    for configuration in CONFIGURATIONS:
        assert f"{configuration.label}: HEAD {direction}" in output
        assert f"HEAD {head_seconds:.4f}s; baseline 1.0000s" in output
    report = json.loads(report_path.read_text(encoding="utf-8"))
    assert report["performance_gate"]["status"] == ("passed" if passes else "failed")
    assert report["status"] == "measured"
    assert report["metadata"]["filesystem"] == "ext4"
    assert report["metadata"]["timing_scope"] == "captured final native link only"
    assert set(report["configurations"]) == {"no-LTO", "ThinLTO", "full-LTO"}
    no_lto = report["configurations"]["no-LTO"]
    assert set(no_lto["modes"]) == {"baseline", "default", "mmap", "buffer"}
    assert no_lto["trials_per_mode"] == 4
    assert no_lto["modes"]["default"]["samples_seconds"] == [head_seconds] * 4
    assert no_lto["modes"]["default"]["output_sizes_bytes"] == [256 * 1024 * 1024] * 4
    assert no_lto["modes"]["default"]["phase_seconds"]["Write data to file"] == 0.7


def test_reld_phase_trace_parser_requires_dominant_output_phases():
    output = """\
│ ├──     2.00 Create output file
│ ├──    12.50 Compute build ID
│ ├──   625.25 Write data to file
│ └──     8.00 Flush and unmap output file
"""

    assert _parse_phase_timings(output) == {
        "Create output file": 0.002,
        "Compute build ID": 0.0125,
        "Write data to file": 0.62525,
        "Flush and unmap output file": 0.008,
    }

    with pytest.raises(BenchmarkError, match="omitted required phases"):
        _parse_phase_timings("12.50 Compute build ID\n")

    legacy = output.replace("│ ├──     2.00 Create output file\n", "")
    assert "Create output file" not in _parse_phase_timings(
        legacy, require_creation=False
    )


def test_release_capture_artifacts_rejects_outside_directory(tmp_path: Path):
    target_dir = tmp_path / "target"
    outside = tmp_path / "linkbench-no-lto"
    outside.mkdir()
    sentinel = outside / "sentinel"
    sentinel.write_text("keep", encoding="utf-8")

    with pytest.raises(
        BenchmarkError, match="refusing to release unsafe capture profile"
    ):
        runner_module.release_capture_artifacts(
            profile_dir=outside,
            target_dir=target_dir,
            log=StringIO(),
        )

    assert sentinel.read_text(encoding="utf-8") == "keep"


def test_default_workload_replaces_startup_dominated_sqlite_bridge():
    assert DEFAULT_MANIFEST.as_posix().endswith("ci/e2e/link-workload/Cargo.toml")
    assert BENCHMARK_PACKAGE == "linkbench-app"


def test_workload_is_deterministic_for_exact_executable_oracles():
    audit = DEFAULT_MANIFEST.parent / "crates" / "app" / "src" / "audit.rs"
    source = audit.read_text(encoding="utf-8")

    assert "Uuid::from_u128" in source
    assert "Uuid::new_v4" not in source


def test_compiled_policy_is_target_calibrated_for_significant_final_links():
    rules = DEFAULT_MANIFEST.parent / "crates" / "app" / "src" / "rules.rs"

    # The first exact-SHA macOS run measured 160 MiB at only 0.3169s under full LTO,
    # while the bridged reld front door needed 0.1539s to start. Keep enough real,
    # runtime-consumed policy data for the strict <=10% fixed-startup gate.
    source = rules.read_text(encoding="utf-8")
    assert '#[cfg(target_os = "macos")]' in source
    assert "928 * 1024 * 1024" in source
    assert '#[cfg(not(target_os = "macos"))]' in source
    assert "256 * 1024 * 1024" in source


def test_benchmark_platform_routes_are_exhaustive():
    source = (
        Path(__file__).parents[2]
        / "crates"
        / "reld-testkit"
        / "src"
        / "bin"
        / "reld-bench.rs"
    ).read_text(encoding="utf-8")

    # Routes follow the compiler's target (reld#137 keeps host cfg out of the testkit). Keep
    # the three supported routes explicit rather than treating every other target as Linux:
    # an unrecognized compiler target is an error, and no match falls through with `_`.
    assert "cfg_select!" not in source
    assert "CompilerTarget::Other => bail!(" in source
    for route in ("Windows", "Apple", "Linux"):
        assert source.count(f"BenchPlatform::{route} =>") >= 2
    assert "_ =>" not in source


def test_startup_probe_is_target_correct(tmp_path: Path):
    linker = Linker("reference", tmp_path / "linker")

    assert startup_probe_command("x86_64-linux", linker) == [
        str(linker.path),
        "--version",
    ]
    assert startup_probe_command("aarch64-apple-darwin", linker) == [
        str(linker.path),
        "-v",
    ]
    assert startup_probe_command("x86_64-pc-windows-msvc", linker) == [
        str(linker.path),
        "/?",
    ]


def test_output_mode_diagnostics_force_the_native_reld_engine(tmp_path: Path):
    modes = reld_output_mode_linkers(
        tmp_path / "ld.reld", tmp_path / "baseline-reld", 4
    )

    assert [mode.label for mode in modes] == ["baseline", "default", "mmap", "buffer"]
    assert all("-Wl,--engine=reld" in mode.driver_arguments for mode in modes)
    assert all("-Wl,--threads=4" in mode.driver_arguments for mode in modes)
    assert "-Wl,--mmap-output-file" in modes[0].driver_arguments
    assert "-Wl,--mmap-output-file" in modes[2].driver_arguments
    assert "-Wl,--no-mmap-output-file" in modes[3].driver_arguments


def test_published_linux_reld_forces_the_native_engine(tmp_path: Path, monkeypatch):
    monkeypatch.setattr(
        runner_module, "_required_tool", lambda *names: tmp_path / names[0]
    )

    reld = next(
        linker
        for linker in runner_module.linkers_for_target(
            "x86_64-linux", tmp_path / "reld"
        )
        if linker.label == "reld"
    )

    assert reld.driver_arguments == ("-Wl,--engine=reld",)


def test_paired_output_mode_gate_pools_rows_and_rejects_any_regression():
    def report(improvements: dict[str, float]) -> dict[str, object]:
        return {
            "status": "measured",
            "configurations": {
                configuration.label: {
                    "modes": {
                        "baseline": {"median_seconds": 1.0},
                        "default": {
                            "median_seconds": 1.0 - improvements[configuration.label]
                        },
                        "mmap": {"median_seconds": 1.0},
                    }
                }
                for configuration in CONFIGURATIONS
            },
        }

    passing = report({"no-LTO": 0.12, "ThinLTO": 0.11, "full-LTO": 0.10})
    assert_output_mode_improvement(passing)
    assert passing["configurations"]["no-LTO"][
        "head_vs_baseline_improvement_fraction"
    ] == pytest.approx(0.12)

    # Measured locally (12 rotating trials): ThinLTO alone is 7.8% inside ~6-10% MAD noise,
    # but the pooled improvement is ~18%, so the honest gate passes.
    measured = report({"no-LTO": 0.147, "ThinLTO": 0.078, "full-LTO": 0.298})
    assert_output_mode_improvement(measured)
    assert measured["head_vs_baseline_geomean_improvement_fraction"] == pytest.approx(
        0.181, abs=0.002
    )

    # The #78 buffered default made every row slower than the baseline: still red.
    regressed = report({"no-LTO": -0.337, "ThinLTO": -0.353, "full-LTO": -0.046})
    with pytest.raises(BenchmarkError, match=r"ThinLTO: HEAD regressed 35\.3%"):
        assert_output_mode_improvement(regressed)

    # One row slower than baseline fails even when the pooled mean clears 10%.
    one_slow = report({"no-LTO": 0.30, "ThinLTO": -0.02, "full-LTO": 0.30})
    with pytest.raises(BenchmarkError, match=r"ThinLTO: HEAD regressed 2\.0%"):
        assert_output_mode_improvement(one_slow)

    # Marginal improvements everywhere still miss the pooled 10% claim.
    marginal = report({"no-LTO": 0.05, "ThinLTO": 0.05, "full-LTO": 0.05})
    with pytest.raises(BenchmarkError, match=r"geometric mean: HEAD improved 5\.0%"):
        assert_output_mode_improvement(marginal)


def test_old_sqlite_bridge_is_red_and_significant_workload_is_green():
    startups = {"bfd": 0.010, "lld": 0.008, "mold": 0.006, "wild": 0.005, "reld": 0.095}
    old_links = {
        "no-LTO": {"wild": 0.0204},
        "ThinLTO": {"wild": 0.0251},
        "full-LTO": {"wild": 0.0172},
    }

    with pytest.raises(BenchmarkError, match="startup-dominated"):
        assert_significant_workload("x86_64-linux", startups, old_links)

    significant_links = {
        "no-LTO": {"wild": 1.10},
        "ThinLTO": {"wild": 1.05},
        "full-LTO": {"wild": 1.20},
    }
    assert_significant_workload("x86_64-linux", startups, significant_links)


def test_capture_pruning_preserves_referenced_native_inputs(tmp_path: Path):
    profile = tmp_path / "linkbench-no-lto"
    profile.mkdir()
    retained = profile / "app.rcgu.o"
    retained.write_bytes(b"native object")
    stale_bitcode = profile / "app.pre-lto.bc"
    stale_bitcode.write_bytes(b"temporary bitcode")
    stale_metadata = profile / "dependency.rmeta"
    stale_metadata.write_bytes(b"temporary metadata")
    cargo_output = profile / "linkbench-app"
    cargo_output.write_bytes(b"captured executable")
    command = LinkCommand(
        "cc", (str(retained), "-o", str(cargo_output)), cargo_output, False
    )

    prune_capture_artifacts(command, profile_dir=profile, log=StringIO())

    assert retained.is_file()
    assert not stale_bitcode.exists()
    assert not stale_metadata.exists()
    assert not cargo_output.exists()


def test_every_warmup_and_trial_executable_is_verified_outside_timing(
    tmp_path: Path, monkeypatch
):
    original_output = tmp_path / "cargo-output"
    captured = LinkCommand(
        "cc", ("main.o", "-o", str(original_output)), original_output, False
    )
    output_dir = tmp_path / "replays"
    validations: list[Path] = []

    def fake_run(command, *, cwd, environment):
        del cwd, environment
        output = Path(command[command.index("-o") + 1])
        output.parent.mkdir(parents=True, exist_ok=True)
        output.write_bytes(b"executable")
        return runner_module.subprocess.CompletedProcess([], 0, "", "")

    oracle = ExecutableOracle("OK reference\n", "")

    def fake_validate(output, *, oracle: ExecutableOracle, cwd, environment):
        del cwd, environment
        assert oracle == ExecutableOracle("OK reference\n", "")
        assert output.is_file()
        validations.append(output)

    monkeypatch.setattr(runner_module, "_run_link", fake_run)
    monkeypatch.setattr(runner_module, "_validate_executable", fake_validate)

    benchmark_replay(
        captured,
        Linker("test", tmp_path / "ld.test"),
        oracle=oracle,
        output_dir=output_dir,
        cwd=tmp_path,
        environment={},
        warmup=2,
        trials=3,
        use_driver_shim=False,
    )

    assert [path.name for path in validations] == [
        "app-test-warmup-0",
        "app-test-warmup-1",
        "app-test-trial-0",
        "app-test-trial-1",
        "app-test-trial-2",
    ]
    assert all(not path.exists() for path in validations)


def test_executable_oracle_requires_exact_reference_behavior(
    tmp_path: Path, monkeypatch
):
    output = tmp_path / "linked-output"
    output.write_bytes(b"executable")
    oracle = ExecutableOracle("OK trusted-fingerprint\n", "")
    responses = iter(
        [
            runner_module.subprocess.CompletedProcess(
                [], 0, oracle.stdout, oracle.stderr
            ),
            runner_module.subprocess.CompletedProcess([], 0, "OK but-wrong\n", ""),
        ]
    )

    monkeypatch.setattr(
        runner_module, "_run_executable", lambda *args, **kwargs: next(responses)
    )

    _validate_executable(output, oracle=oracle, cwd=tmp_path, environment={})
    with pytest.raises(BenchmarkError, match="differed from Cargo's reference"):
        _validate_executable(output, oracle=oracle, cwd=tmp_path, environment={})


def test_locked_windows_output_is_quarantined_without_delete_retries(
    tmp_path: Path, monkeypatch
):
    output = tmp_path / "app-reld.exe"
    output.write_bytes(b"verified executable")
    real_unlink = Path.unlink
    delete_attempts = 0

    def locked_once(path, *args, **kwargs):
        nonlocal delete_attempts
        if path == output:
            delete_attempts += 1
            raise PermissionError(32, "being used by another process", str(path))
        return real_unlink(path, *args, **kwargs)

    monkeypatch.setattr(runner_module.sys, "platform", "win32")
    monkeypatch.setattr(Path, "unlink", locked_once)

    quarantine = _discard_verified_output(output)

    assert delete_attempts == 1
    assert not output.exists()
    quarantined = list(tmp_path.glob(".app-reld.exe.trash-*"))
    assert len(quarantined) == 1
    assert quarantine == quarantined[0]


def test_windows_round_robin_does_not_reuse_locked_trial_output(
    tmp_path: Path, monkeypatch
):
    captured = LinkCommand(
        r"C:\VS\link.exe",
        ("main.obj", r"/OUT:C:\capture\app.exe"),
        Path(r"C:\capture\app.exe"),
        True,
    )
    attempted: list[Path] = []

    def fake_run(command, *, cwd, environment):
        del cwd, environment
        response_file = Path(command[1][1:])
        output_line = next(
            line.strip('"')
            for line in response_file.read_text(encoding="utf-8").splitlines()
            if line.strip('"').upper().startswith("/OUT:")
        )
        output = Path(output_line[5:])
        if output.exists():
            return runner_module.subprocess.CompletedProcess(
                command,
                1104,
                "",
                f"LINK : fatal error LNK1104: cannot open file '{output}'",
            )
        output.parent.mkdir(parents=True, exist_ok=True)
        output.write_bytes(b"executable")
        attempted.append(output)
        return runner_module.subprocess.CompletedProcess(command, 0, "", "")

    monkeypatch.setattr(runner_module, "_run_link", fake_run)
    monkeypatch.setattr(
        runner_module, "_validate_executable", lambda *args, **kwargs: None
    )
    # Reproduce the Windows fallback when the verified executable remains locked and cannot move.
    monkeypatch.setattr(runner_module, "_discard_verified_output", lambda output: None)

    benchmark_linkers_round_robin(
        captured,
        (Linker("link.exe"),),
        oracle=ExecutableOracle("OK reference\n", ""),
        output_dir=tmp_path / "published",
        cwd=tmp_path,
        environment={},
        warmup=0,
        trials=2,
        use_driver_shim=False,
    )

    assert len(attempted) == 2
    assert len(set(attempted)) == 2


def test_quarantine_cleanup_runs_after_all_timed_links(tmp_path: Path, monkeypatch):
    original_output = tmp_path / "cargo-output"
    captured = LinkCommand(
        "cc", ("main.o", "-o", str(original_output)), original_output, False
    )
    events: list[str] = []

    def fake_run(command, *, cwd, environment):
        del cwd, environment
        output = Path(command[command.index("-o") + 1])
        output.parent.mkdir(parents=True, exist_ok=True)
        output.write_bytes(b"executable")
        events.append(f"link:{output.name}")
        return runner_module.subprocess.CompletedProcess([], 0, "", "")

    def fake_validate(output, *, oracle, cwd, environment):
        del oracle, cwd, environment
        events.append(f"validate:{output.name}")

    def fake_discard(output):
        events.append(f"quarantine:{output.name}")
        return output.with_name(f".{output.name}.trash")

    def fake_reclaim(paths):
        events.append("reclaim:" + ",".join(path.name for path in paths))

    monkeypatch.setattr(runner_module, "_run_link", fake_run)
    monkeypatch.setattr(runner_module, "_validate_executable", fake_validate)
    monkeypatch.setattr(runner_module, "_discard_verified_output", fake_discard)
    monkeypatch.setattr(runner_module, "_reclaim_quarantines", fake_reclaim)

    benchmark_replay(
        captured,
        Linker("reld", tmp_path / "reld-link.exe"),
        oracle=ExecutableOracle("OK reference\n", ""),
        output_dir=tmp_path / "replays",
        cwd=tmp_path,
        environment={},
        warmup=1,
        trials=3,
        use_driver_shim=False,
    )

    assert events[-1].startswith("reclaim:")
    assert sum(event.startswith("link:") for event in events[:-1]) == 4


def test_cargo_capture_command_rejects_shell_fragments():
    with pytest.raises(BenchmarkError, match="must be soldr cargo"):
        cargo_capture_command(
            cargo="cargo --locked",
            manifest=Path("Cargo.toml"),
            profile="linkbench-no-lto",
            target_dir=Path("target/link-benchmark"),
        )


def test_parse_print_link_args_decodes_rust_escaped_windows_paths():
    output = 'compiler chatter\n"C:\\\\VS\\\\link.exe" "/NOLOGO" "C:\\\\target\\\\app.o" "/OUT:C:\\\\target\\\\app.exe"\n'

    command = parse_print_link_args(output, windows=True)

    assert command == LinkCommand(
        executable=r"C:\VS\link.exe",
        arguments=("/NOLOGO", r"C:\target\app.o", r"/OUT:C:\target\app.exe"),
        output=Path(r"C:\target\app.exe"),
        windows=True,
    )


def test_parse_print_link_args_reads_unix_driver_command():
    output = 'LC_ALL="C" PATH="/toolchain/bin:/usr/bin" VSLANG="1033" "cc" "main.o" "-Wl,--gc-sections" "-o" "/tmp/app"\n'

    command = parse_print_link_args(output, windows=False)

    assert command.output == Path("/tmp/app")
    assert command.executable == "cc"


def test_parse_print_link_args_handles_macos_environment_removals():
    output = 'env -u IPHONEOS_DEPLOYMENT_TARGET -u SDKROOT LC_ALL="C" PATH="/toolchain/bin:/usr/bin" VSLANG="1033" ZERO_AR_DATE="1" "cc" "symbols.o" "libapp.rlib" "-arch" "arm64" "-o" "/tmp/app"\n'

    command = parse_print_link_args(output, windows=False)

    assert command.executable == "cc"
    assert command.arguments[0] == "symbols.o"
    assert command.output == Path("/tmp/app")


def test_replace_output_handles_unix_and_msvc_forms(tmp_path: Path):
    unix = LinkCommand("cc", ("main.o", "-o", "/old/app"), Path("/old/app"), False)
    windows = LinkCommand(
        "link.exe",
        ("main.obj", "/OUT:C:\\old\\app.exe"),
        Path(r"C:\old\app.exe"),
        True,
    )

    unix_output = tmp_path / "unix-app"
    windows_output = tmp_path / "windows-app.exe"
    assert replace_output(unix, unix_output).arguments[-1] == str(unix_output)
    assert (
        replace_output(windows, windows_output).arguments[-1]
        == f"/OUT:{windows_output}"
    )


def test_replay_command_selects_driver_linker_on_unix(tmp_path: Path):
    captured = LinkCommand(
        "clang",
        ("main.o", "-fuse-ld=lld", "-o", "/old/app"),
        Path("/old/app"),
        False,
    )

    argv, response = replay_command(
        captured,
        linker="reld",
        linker_path=tmp_path / "ld.reld",
        output=tmp_path / "app",
        response_file=tmp_path / "args.rsp",
        driver_linker_dir=tmp_path / "reld-driver",
    )

    assert argv[0] == "clang"
    assert f"-B{tmp_path / 'reld-driver'}" in argv
    assert "-fuse-ld=lld" not in argv
    assert response is None


def test_replay_command_preserves_macos_flavor_bearing_linker_path(tmp_path: Path):
    captured = LinkCommand(
        "clang",
        ("main.o", "-B/rust/gcc-ld", "-fuse-ld=lld", "-o", "/old/app"),
        Path("/old/app"),
        False,
    )
    ld64_reld = tmp_path / "ld64.reld"

    argv, response = replay_command(
        captured,
        linker="reld",
        linker_path=ld64_reld,
        output=tmp_path / "app",
        response_file=tmp_path / "args.rsp",
    )

    assert f"-fuse-ld={ld64_reld}" in argv
    assert not any(argument.startswith("-B") for argument in argv)
    assert response is None


def test_replay_command_uses_response_file_for_windows(tmp_path: Path):
    captured = LinkCommand(
        "link.exe",
        ("one.obj", "two.obj", "/OUT:C:\\old\\app.exe"),
        Path(r"C:\old\app.exe"),
        True,
    )
    response_file = tmp_path / "args.rsp"

    argv, response = replay_command(
        captured,
        linker="lld",
        linker_path=tmp_path / "lld-link.exe",
        output=tmp_path / "app.exe",
        response_file=response_file,
    )

    assert argv == [str(tmp_path / "lld-link.exe"), f"@{response_file}"]
    assert response is not None
    assert "/OUT:" in response
    assert "one.obj" in response


def test_non_windows_benchmark_environment_is_inherited(
    monkeypatch: pytest.MonkeyPatch,
):
    monkeypatch.setattr("ci.benchmark_runner.sys.platform", "linux")
    monkeypatch.setenv("RELD_BENCHMARK_TEST", "present")

    assert benchmark_environment()["RELD_BENCHMARK_TEST"] == "present"
    assert benchmark_environment() is not os.environ


@pytest.mark.parametrize(
    "head,baseline,expected",
    [
        (0.3889, 0.5198, "improved 25.2% over baseline"),
        (0.3558, 0.4813, "improved 26.1% over baseline"),
        (0.5198, 0.3889, "regressed 33.7% versus baseline"),
        (0.4813, 0.3558, "regressed 35.3% versus baseline"),
        (0.3907, 0.3735, "regressed 4.6% versus baseline"),
    ],
)
def test_gate_labels_direction_and_operand_order(head, baseline, expected):
    report = {
        "status": "measured",
        "configurations": {
            config.label: {
                "modes": {
                    "default": {"median_seconds": head},
                    "baseline": {"median_seconds": baseline},
                }
            }
            for config in CONFIGURATIONS
        },
    }
    log = StringIO()
    try:
        assert_output_mode_improvement(report, log=log)
    except BenchmarkError as error:
        assert "improved -" not in str(error)
    for config in CONFIGURATIONS:
        assert (
            f"{config.label}: HEAD {expected} (HEAD {head:.4f}s; baseline {baseline:.4f}s; required row improvement 0%)"
            in log.getvalue()
        )
    assert "improved -" not in log.getvalue()
