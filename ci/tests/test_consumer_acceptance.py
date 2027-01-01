import json
import subprocess
from pathlib import Path

import pytest

from ci.consumer_acceptance import (
    CMAKE_LINK_RULES,
    CPP_FIXTURE,
    HOSTS,
    PCRE2_COMMIT,
    PCRE2_TEST_TOOLS,
    RUST_CRATE_VERSION,
    AcceptanceError,
    cmake_environment,
    prepare_pcre2_tests,
    require_exact_output,
    require_logged_outputs,
    require_logged_rust_binary,
    require_tool,
    rust_command,
    rust_environment,
)

REPO_ROOT = Path(__file__).resolve().parents[2]
WORKFLOW = REPO_ROOT / ".github" / "workflows" / "linker-artifacts.yml"


def test_external_consumers_are_immutably_pinned() -> None:
    assert RUST_CRATE_VERSION == "0.13.0"
    assert len(PCRE2_COMMIT) == 40
    assert all(character in "0123456789abcdef" for character in PCRE2_COMMIT)
    assert PCRE2_TEST_TOOLS.is_file()


@pytest.mark.parametrize("platform", ["linux", "macos", "windows"])
def test_rust_link_selection_is_final_only(platform, tmp_path, monkeypatch):
    host = HOSTS[platform]
    linker = tmp_path / "linker with spaces" / "reld"
    monkeypatch.setenv("CARGO_ENCODED_RUSTFLAGS", "-Clinker=stale")
    monkeypatch.setenv("RUSTFLAGS", "-Clinker=stale")
    env = rust_environment(host, tmp_path, tmp_path / "log.jsonl")
    assert env["CARGO_TARGET_DIR"] == str(tmp_path)
    assert env["RELD_INVOCATION_LOG"] == str(tmp_path / "log.jsonl")
    assert "CARGO_ENCODED_RUSTFLAGS" not in env
    assert "RUSTFLAGS" not in env
    assert all(str(linker) not in value for value in env.values())

    command = rust_command(host, linker, tmp_path)
    repeated = rust_command(host, linker, tmp_path)
    separator = command.index("--")
    assert command[:separator] == repeated[:separator]
    assert command[separator:] != repeated[separator:]
    assert command[:3] == ["soldr", "cargo", "rustc"]
    assert "--locked" in command
    assert command[command.index("--target") + 1] == host.target
    assert command[command.index("--target-dir") + 1] == str(tmp_path)
    final = command[command.index("--") + 1 :]
    if platform == "windows":
        assert f"-Clinker={linker}" in final
    else:
        assert "-Clinker=clang" in final
        assert f"-Clink-arg=-fuse-ld={linker}" in final


def test_tool_lookup_preserves_proxy_executable_name() -> None:
    assert Path(require_tool("python")).name.casefold().startswith("python")


def test_windows_consumer_environment_drops_unix_locale(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("LC_ALL", "C.UTF-8")

    env = cmake_environment(Path("reld-link.exe"), host=HOSTS["windows"])

    assert "LC_ALL" not in env


def test_windows_pcre2_suite_uses_committed_binary_safe_helpers(tmp_path: Path) -> None:
    script = tmp_path / "RunGrepTest.bat"
    script.write_text(
        "set printf=cscript //nologo printf.js\n"
        "set trnull=cscript //nologo trnull.js\n",
        encoding="utf-8",
    )

    prepare_pcre2_tests(HOSTS["windows"], tmp_path)

    updated = script.read_text(encoding="utf-8")
    assert "powershell.exe" in updated
    assert str(PCRE2_TEST_TOOLS) in updated


def test_invocation_log_must_match_expected_output_and_route(tmp_path: Path) -> None:
    output = tmp_path / "build" / "consumer.exe"
    log = tmp_path / "invocations.jsonl"
    record = {
        "schema": 1,
        "status": "success",
        "engine": "lld-link",
        "route_kind": "bridge",
        "working_directory": str(output.parent),
        "output": output.name,
    }
    log.write_text(json.dumps(record) + "\n", encoding="utf-8")

    require_logged_outputs(log, HOSTS["windows"], [output], "consumer")

    with pytest.raises(AcceptanceError, match="no successful reld invocation"):
        require_logged_outputs(log, HOSTS["linux"], [output], "consumer")


def test_exact_execution_output_rejects_stderr() -> None:
    passing = subprocess.CompletedProcess([], 0, stdout="ok\n", stderr="")
    require_exact_output(passing, stdout="ok\n", description="fixture")

    noisy = subprocess.CompletedProcess([], 0, stdout="ok\n", stderr="warning\n")
    with pytest.raises(AcceptanceError, match="output mismatch"):
        require_exact_output(noisy, stdout="ok\n", description="fixture")


def test_missing_invocation_log_is_a_hard_failure(tmp_path: Path) -> None:
    with pytest.raises(AcceptanceError, match="did not create"):
        require_logged_outputs(
            tmp_path / "missing.jsonl",
            HOSTS["linux"],
            [tmp_path / "consumer"],
            "consumer",
        )


def test_rust_link_proof_matches_the_hashed_output_cargo_requested(
    tmp_path: Path,
) -> None:
    host = HOSTS["windows"]
    target_dir = tmp_path / "target"
    output = target_dir / host.target / "release" / "deps" / "xsv-deadbeef.exe"
    output.parent.mkdir(parents=True)
    output.write_bytes(b"linked")
    log = tmp_path / "rust-invocations.jsonl"
    log.write_text(
        json.dumps(
            {
                "schema": 1,
                "status": "success",
                "engine": "lld-link",
                "route_kind": "bridge",
                "working_directory": str(tmp_path),
                "output": str(output),
            }
        )
        + "\n",
        encoding="utf-8",
    )

    assert require_logged_rust_binary(log, host, target_dir) == output.resolve()


def test_cmake_override_puts_reld_selection_last() -> None:
    rules = CMAKE_LINK_RULES.read_text(encoding="utf-8")

    assert "CMAKE_C_LINK_EXECUTABLE" in rules
    assert "CMAKE_CXX_LINK_EXECUTABLE" in rules
    for line in rules.splitlines():
        if "<CMAKE_" in line and "LINK_LIBRARIES" in line:
            assert line.index("<LINK_LIBRARIES>") < line.index(
                "-fuse-ld=${RELD_LINKER_SELECTOR}"
            )


def test_cpp_fixture_exercises_cross_translation_unit_mangling() -> None:
    header = (CPP_FIXTURE / "include" / "reld_mangled.hpp").read_text(encoding="utf-8")
    implementation = (CPP_FIXTURE / "src" / "mangled.cpp").read_text(encoding="utf-8")
    consumer = (CPP_FIXTURE / "src" / "main.cpp").read_text(encoding="utf-8")

    assert "namespace reld::consumer::abi" in header
    assert "extern template int weighted_sum<int>" in header
    assert "virtual int render" in header
    assert "long fold(long left, long right)" in header
    assert "template int weighted_sum<int>" in implementation
    assert "formatter->render(weighted) == 142" in consumer


def test_three_platform_artifact_workflow_runs_consumer_acceptance() -> None:
    workflow = WORKFLOW.read_text(encoding="utf-8")

    assert "runner: ubuntu-24.04" in workflow
    assert "runner: macos-15" in workflow
    assert "runner: windows-2022" in workflow
    setup = workflow.split("uses: forge-ci/setup-soldr@v0", 1)[1].split("\n      -", 1)[
        0
    ]
    assert "cache: true" in setup
    assert "cache-preset: full" in setup
    assert 'built="${CARGO_TARGET_DIR:-target}/' in workflow
    assert "prebuild-deps: none" in workflow
    assert (
        'soldr cargo build --locked --release --target "${{ matrix.target }}" '
        '--package reld --bin "${{ matrix.binary }}"'
    ) in workflow
    assert workflow.count("binary: reld\n") == 2
    assert "binary: reld-link" in workflow
    assert 'msvc_link="${VCToolsInstallDir}bin/Hostx64/x64/link.exe"' in workflow
    assert "CARGO_TARGET_X86_64_PC_WINDOWS_MSVC_LINKER=$msvc_link" in workflow
    assert "uv run --no-project python -m ci.consumer_acceptance" in workflow
    assert workflow.index("name: Build linker") < workflow.index(
        "name: Link and run pinned Rust, C, and C++ consumers"
    )
    assert "consumer-invocations-${{ matrix.name }}" in workflow


def test_acceptance_compares_logging_off_and_on_artifact_bytes() -> None:
    source = (REPO_ROOT / "ci" / "consumer_acceptance.py").read_text(encoding="utf-8")

    assert "baseline = executable.read_bytes()" in source
    assert "logging-disabled linker output is not self-deterministic" in source
    assert "logging-enabled linker output is not self-deterministic" in source
    assert "RELD_INVOCATION_LOG changed the linked artifact bytes" in source


def test_dependency_policy_requires_explicit_developer_approval() -> None:
    design = (REPO_ROOT / "DESIGN.md").read_text(encoding="utf-8")
    agents = (REPO_ROOT / "AGENTS.md").read_text(encoding="utf-8")

    assert "requires explicit developer approval" in " ".join(design.split())
    assert "requires explicit developer approval" in " ".join(agents.split())
    assert "Agents must not update" in agents
