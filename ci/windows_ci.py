"""Python entry points for Windows CI steps.

GitHub Actions invokes this module from Bash. Keeping the platform orchestration here makes the
Windows checks locally testable and avoids embedding a second scripting language in ``ci.yml``.
"""

from __future__ import annotations

import argparse
import os
import subprocess
import sys
from collections.abc import Sequence
from pathlib import Path

_REPO_ROOT = Path(__file__).resolve().parents[1]
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

from ci._env import EnvKey, child_env  # noqa: E402
from ci._env import get as env_get  # noqa: E402
from ci.rust import cargo_argv, fresh_link_args  # noqa: E402

WINDOWS_TARGET = "x86_64-pc-windows-msvc"

# nextest filterset reproducing the tests the native legs ran under `cargo test` before reld#130:
# `-p reld-layout-schema -p reld-diff -p reld-testkit --all-targets`, `-p reld-core --lib`,
# `-p reld --bins`, and `-p reld --test integration -- acceptance_policy_tests`.
PHASE1_NATIVE_FILTER = (
    "package(reld-layout-schema) | package(reld-diff) | package(reld-testkit)"
    " | (package(reld-core) & kind(lib))"
    " | (package(reld) & (kind(bin) | (binary(integration) & test(/^acceptance_policy_tests::/))))"
)
# The acceptance corpus is only listed on the native legs (was `--test acceptance -- --list`).
PHASE1_ACCEPTANCE_LIST_FILTER = "package(reld) & binary(acceptance)"
PHASE1_ARCHIVE_ENV = "PHASE1_NEXTEST_ARCHIVE"


class WindowsCiError(RuntimeError):
    """A Windows CI contract was not satisfied."""


def _cargo(*args: str) -> list[str]:
    command = env_get(EnvKey.CARGO_COMMAND, "soldr cargo")
    return [*cargo_argv(command, WindowsCiError), *args]


def _run(
    args: Sequence[str],
    *,
    cwd: Path | None = None,
    env: dict[str, str] | None = None,
) -> str:
    run_env = None if env is None else child_env(env)
    completed = subprocess.run(
        list(args),
        cwd=cwd,
        env=run_env,
        check=False,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        encoding="utf-8",
        errors="replace",
    )
    sys.stdout.write(completed.stdout)
    if completed.returncode:
        rendered = subprocess.list2cmdline(list(args))
        raise WindowsCiError(f"command exited with {completed.returncode}: {rendered}")
    return completed.stdout


def _run_logged(
    args: Sequence[str],
    log: Path,
    *,
    append: bool = False,
    cwd: Path | None = None,
    env: dict[str, str] | None = None,
) -> str:
    rendered = subprocess.list2cmdline(list(args))
    chunks = []
    run_env = None if env is None else child_env(env)
    with log.open("a" if append else "w", encoding="utf-8", newline="") as handle:
        process = subprocess.Popen(
            list(args),
            cwd=cwd,
            env=run_env,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            encoding="utf-8",
            errors="replace",
        )
        assert process.stdout is not None
        for line in process.stdout:
            sys.stdout.write(line)
            handle.write(line)
            chunks.append(line)
        return_code = process.wait()
    if return_code:
        raise WindowsCiError(f"command exited with {return_code}: {rendered}")
    return "".join(chunks)


def _required_env(key: EnvKey) -> str:
    value = env_get(key)
    if not value:
        raise WindowsCiError(f"required environment variable {key.value} is missing")
    return value


def _workspace() -> Path:
    return Path(_required_env(EnvKey.GITHUB_WORKSPACE)).resolve()


def _runner_temp() -> Path:
    return Path(_required_env(EnvKey.RUNNER_TEMP)).resolve()


def _require_file(path: Path, description: str) -> Path:
    if not path.is_file():
        raise WindowsCiError(f"{description} not found at {path}")
    return path


def _nextest_archive_args() -> list[str]:
    archive = _require_file(
        Path(_required_env(EnvKey.PHASE1_NEXTEST_ARCHIVE)).resolve(),
        "phase-1 nextest archive",
    )
    return ["--archive-file", str(archive), "--workspace-remap", str(_workspace())]


def _capture_allow_failure(args: Sequence[str]) -> str:
    completed = subprocess.run(
        list(args),
        check=False,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        encoding="utf-8",
        errors="replace",
    )
    sys.stdout.write(completed.stdout)
    return completed.stdout


def _msvc_linker() -> Path:
    """Resolve MSVC's linker without colliding with Git Bash's GNU ``link.exe``."""

    tools = Path(_required_env(EnvKey.VC_TOOLS_INSTALL_DIR))
    return _require_file(
        tools / "bin" / "HostX64" / "x64" / "link.exe", "MSVC link.exe"
    )


def _msvc_path_env() -> dict[str, str]:
    linker = _msvc_linker()
    linker_dir = str(linker.parent)
    inherited = env_get(EnvKey.PATH)
    merged_path = os.pathsep.join((linker_dir, inherited)) if inherited else linker_dir
    return child_env(
        values={
            EnvKey.PATH: merged_path,
            EnvKey.CARGO_TARGET_X86_64_PC_WINDOWS_MSVC_LINKER: str(linker),
        }
    )


def verify_msvc_linkers() -> None:
    link_output = _capture_allow_failure([str(_msvc_linker())])
    lld_output = _run(["lld-link", "--version"])
    expected_msvc = _required_env(EnvKey.MSVC_LINK_VERSION)
    expected_lld = _required_env(EnvKey.LLD_VERSION)
    if expected_msvc not in link_output:
        raise WindowsCiError("link.exe version drift")
    if expected_lld not in lld_output:
        raise WindowsCiError("lld-link version drift")

    link_lines = link_output.splitlines()[:2]
    lld_lines = lld_output.splitlines()[:1]
    Path("versions.txt").write_text("\n".join([*link_lines, *lld_lines]) + "\n")

    source = _runner_temp() / "smoke.c"
    source.write_text("int main(void) { return 0; }\n", encoding="utf-8")
    _run(
        ["cl.exe", "/nologo", str(source), f"/Fe:{source.with_name('smoke-link.exe')}"]
    )
    _run(
        [
            "clang-cl.exe",
            "/nologo",
            "-fuse-ld=lld",
            str(source),
            f"/Fe:{source.with_name('smoke-lld.exe')}",
        ]
    )


def install_benchmark_linkers() -> None:
    _run(["choco", "install", "llvm", "--no-progress", "--yes"])
    program_files = Path(env_get(EnvKey.PROGRAM_FILES, r"C:\Program Files"))
    llvm_bin = program_files / "LLVM" / "bin"
    _require_file(llvm_bin / "clang.exe", "clang.exe")
    _require_file(llvm_bin / "lld-link.exe", "lld-link.exe")
    _msvc_linker()  # Fail setup immediately if the pinned Visual Studio toolset is incomplete.
    github_path = Path(_required_env(EnvKey.GITHUB_PATH))
    with github_path.open("a", encoding="utf-8", newline="") as handle:
        handle.write(str(llvm_bin) + "\n")


def native_tests() -> None:
    """Replay the phase-1 nextest archive that the phase1-cross-build job compiled on Linux.

    Windows no longer compiles anything here: it downloads ``phase1-tests.tar.zst`` and reruns
    the archived binaries in-place so the native leg only exercises the platform, not the build.
    """

    env = _msvc_path_env()
    archive_args = _nextest_archive_args()
    commands = [
        _cargo(
            "nextest",
            "run",
            *archive_args,
            "--profile",
            "ci",
            "--no-fail-fast",
            "--color",
            "never",
            "-E",
            PHASE1_NATIVE_FILTER,
        ),
        _cargo(
            "nextest",
            "list",
            *archive_args,
            "--color",
            "never",
            "-E",
            PHASE1_ACCEPTANCE_LIST_FILTER,
        ),
    ]
    log = Path("platform-tests.log")
    for index, command in enumerate(commands):
        _run_logged(command, log, append=index > 0, env=child_env(env))


def sqlite_bridge() -> None:
    workspace = _workspace()
    reld = _require_file(
        workspace / "target" / "debug" / "reld-link.exe", "reld-link.exe"
    )
    project = workspace / "ci" / "e2e" / "sqlite-bridge"
    _run(
        _cargo(
            "rustc",
            "--locked",
            "-p",
            "app",
            "--bin",
            "app",
            "--target-dir",
            str(project / "target"),
            "--",
            f"-Clinker={reld}",
            *fresh_link_args(),
        ),
        cwd=project,
    )
    output = _run([str(project / "target/debug/app.exe")], cwd=project)
    if "OK" not in output:
        raise WindowsCiError("sqlite-bridge e2e output did not contain OK marker")
    if "linked SQLite" not in output:
        raise WindowsCiError(
            "sqlite-bridge e2e output did not contain 'linked SQLite' marker"
        )


def self_host() -> None:
    workspace = _workspace()
    reld_link = _require_file(
        workspace / "target" / "debug" / "reld-link.exe", "reld-link.exe"
    )
    _run(
        _cargo(
            "rustc",
            "--locked",
            "-p",
            "reld",
            "--bin",
            "reld",
            "--target-dir",
            str(workspace / "target"),
            "--",
            f"-Clinker={reld_link}",
            *fresh_link_args(),
        )
    )
    reld = _require_file(workspace / "target" / "debug" / "reld.exe", "reld.exe")
    output = _run([str(reld), "--version"])
    # On COFF, the generic executable is a linker-driver front door: --version
    # deliberately reaches the pinned lld-link bridge. Executing it successfully
    # and observing that backend marker proves the self-linked PE executable works.
    if "LLD" not in output:
        raise WindowsCiError(
            "self-linked reld --version output missing LLD bridge marker"
        )


COMMANDS = {
    "verify-msvc-linkers": verify_msvc_linkers,
    "install-benchmark-linkers": install_benchmark_linkers,
    "native-tests": native_tests,
    "sqlite-bridge": sqlite_bridge,
    "self-host": self_host,
}


def _utf8_console() -> None:
    """Make stdout and stderr UTF-8 with replacement, whatever the console's code page.

    A Windows runner's Python defaults stdout to cp1252. `_run_logged` echoes child output line by
    line, and nextest prints characters cp1252 cannot encode, so the echo itself raised
    `UnicodeEncodeError` and killed the job mid-run (reld#130) — after the child had succeeded.
    The child pipe was already decoded leniently; this makes the other end of the echo match.
    """
    for stream in (sys.stdout, sys.stderr):
        reconfigure = getattr(stream, "reconfigure", None)
        if reconfigure is not None:
            reconfigure(encoding="utf-8", errors="replace")


def main(argv: list[str] | None = None) -> int:
    _utf8_console()
    parser = argparse.ArgumentParser(prog="ci.windows_ci")
    parser.add_argument("command", choices=COMMANDS)
    args = parser.parse_args(argv)
    try:
        COMMANDS[args.command]()
    except WindowsCiError as error:
        print(f"windows CI failed: {error}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
