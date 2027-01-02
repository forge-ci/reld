"""Steps of `.github/workflows/cross-ship.yml` (reld#59).

Linux builds the release binary for another platform, and links two small
programs with reld on the way. The Windows and macOS runners only download the
results and run them.
"""

from __future__ import annotations

import argparse
import os
import re
import shutil
import subprocess
import time
from collections.abc import Sequence
from pathlib import Path

from ci._env import EnvKey, child_env
from ci._env import get as env_get

BUILD_TIMEOUT = 40 * 60
TOOL_TIMEOUT = 5 * 60
SOLDR_BUILD = ("soldr", "build", "--package", "reld", "--release", "--locked")
RELD_BUILD = (*SOLDR_BUILD, "--bin", "reld")
PACKAGE = Path("package")
HOST_RELD = Path("target/release/reld")
MINGW_GCC = "x86_64-w64-mingw32-gcc"
FORMATS = {
    "x86_64-pc-windows-msvc": "PE32",
    "x86_64-pc-windows-gnu": "PE32",
    "aarch64-apple-darwin": "Mach-O",
}
# `-flavor gnu --version` is answered by reld itself. A plain `--version` is
# passed on to lld-link or ld64.lld and would only prove that they exist.
OWN_VERSION = re.compile(r"^Reld .*\(compatible with GNU linkers\)", re.MULTILINE)

MACHO_CLANG_TARGET = "--target=arm64-apple-macos11"  # soldr-lint-ci: allow cross-compile-surface -- the test runs the clang driver with reld as the linker under test

MINGW_SOURCE = """\
#include <stdio.h>
int main(void){puts("hello from reld (mingw)");return 0;}
"""
# There is no Apple SDK on the Linux runner, so the program declares `puts`
# itself and links against a hand-written text stub of libSystem.
MACHO_SOURCE = """\
int puts(const char *);
int main(void){puts("hello from reld (mach-o)");return 0;}
"""
LIBSYSTEM_STUB = """\
--- !tapi-tbd
tbd-version:     4
targets:         [ arm64-macos ]
install-name:    '/usr/lib/libSystem.B.dylib'
current-version: 1319
exports:
  - targets:         [ arm64-macos ]
    symbols:         [ _puts, dyld_stub_binder ]
...
"""


class CrossShipError(RuntimeError):
    """A step did not produce what the workflow promises."""


def run(
    command: Sequence[str | Path],
    *,
    timeout: int = TOOL_TIMEOUT,
    env: dict[str, str] | None = None,
) -> None:
    argv = [os.fspath(item) for item in command]
    print("+", subprocess.list2cmdline(argv), flush=True)
    subprocess.run(argv, check=True, timeout=timeout, env=env or child_env())


def output_of(command: Sequence[str | Path]) -> str:
    """Run a command and return its stdout and stderr together."""
    argv = [os.fspath(item) for item in command]
    print("+", subprocess.list2cmdline(argv), flush=True)
    result = subprocess.run(
        argv,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        timeout=TOOL_TIMEOUT,
        check=False,
    )
    print(result.stdout, flush=True)
    if result.returncode != 0:
        raise CrossShipError(f"{argv[0]} exited with {result.returncode}")
    return result.stdout


def require_format(path: Path, pattern: str) -> None:
    if not path.is_file() or path.stat().st_size == 0:
        raise CrossShipError(f"{path} is missing or empty")
    description = output_of(["file", path])
    if re.search(pattern, description) is None:
        raise CrossShipError(f"{path} is not {pattern}: {description.strip()}")


def require_log(path: Path, *needles: str) -> None:
    """The invocation log proves that reld did the link, not another linker."""
    log = path.read_text(encoding="utf-8")
    missing = [needle for needle in needles if needle not in log]
    if missing:
        raise CrossShipError(f"{path} does not contain {', '.join(missing)}")


def require_clang() -> None:
    if shutil.which("clang") is None:
        raise CrossShipError("clang not found; ubuntu-24.04 normally ships it")


def build(
    target: str, executable: str, binary: str, github_output: Path | None
) -> None:
    """Cross-compile the release binary and put it in `package/`."""
    start = time.monotonic()
    run([*SOLDR_BUILD, "--bin", binary, "--target", target], timeout=BUILD_TIMEOUT)
    release = Path("target") / target / "release"
    built = next(
        (p for p in (release / binary, release / f"{binary}.exe") if p.is_file()), None
    )
    if built is None:
        raise CrossShipError(f"no {binary} binary in {release}")
    PACKAGE.mkdir(parents=True, exist_ok=True)
    shutil.copy2(built, PACKAGE / executable)
    seconds = int(time.monotonic() - start)
    print(f"wall-seconds={seconds}")
    if github_output is not None:
        with github_output.open("a", encoding="utf-8") as handle:
            handle.write(f"wall-seconds={seconds}\n")


def verify(target: str, executable: str) -> None:
    require_format(PACKAGE / executable, FORMATS[target])


def host_reld() -> Path:
    path = HOST_RELD.resolve()
    if not os.access(path, os.X_OK):
        raise CrossShipError(f"{path} was not built")
    return path


def find_mingw_gcc() -> Path:
    """The cross compiler that Soldr provides, which clang needs to find its sysroot."""
    found = shutil.which(MINGW_GCC)
    if found:
        return Path(found)
    for root in (Path.home(), Path("/opt")):
        for directory, _, files in os.walk(root):
            candidate = Path(directory) / MINGW_GCC
            if (
                MINGW_GCC in files
                and not candidate.is_symlink()
                and os.access(candidate, os.X_OK)
            ):
                return candidate
    raise CrossShipError(
        f"could not find {MINGW_GCC} on PATH, in the home folder or /opt"
    )


def link_mingw(out: Path = Path("mingw-hello")) -> None:
    """Link a Windows program on Linux with reld (reld#184)."""
    run(RELD_BUILD, timeout=BUILD_TIMEOUT)
    linker = host_reld()
    gcc = find_mingw_gcc()
    require_clang()
    out.mkdir(parents=True, exist_ok=True)
    (out / "hello.c").write_text(MINGW_SOURCE, encoding="utf-8")
    # Soldr's mingw package keeps its headers and import libraries in a place
    # clang does not look, so name them when that layout is present.
    sysroot = gcc.parent.parent / "x86_64-w64-mingw32" / "sysroot" / "usr"
    flags: list[str | Path] = []
    if (sysroot / "include").is_dir():
        flags = ["-isystem", sysroot / "include", f"-L{sysroot / 'lib'}"]
    log = (out / "invocations.jsonl").resolve()
    run(
        [
            "clang",
            "--target=x86_64-w64-mingw32",
            f"--ld-path={linker}",
            *flags,
            out / "hello.c",
            "-o",
            out / "hello.exe",
        ],
        env=child_env(
            values={
                EnvKey.PATH: os.pathsep.join(
                    [str(gcc.parent), env_get(EnvKey.PATH, "")]
                ),
                EnvKey.RELD_LOG_ENGINE: "1",
                EnvKey.RELD_INVOCATION_LOG: str(log),
            }
        ),
    )
    require_format(out / "hello.exe", r"PE32\+")
    require_log(log, '"engine":"lld-mingw"')


def link_macho(out: Path = Path("macho-hello")) -> None:
    """Link a macOS program on Linux with reld (reld#192)."""
    # setup-soldr's Apple preparation exports linker flags that Cargo would also
    # apply to this host build.
    run(
        ["env", "-u", "CARGO_ENCODED_RUSTFLAGS", "-u", "RUSTFLAGS", *RELD_BUILD],
        timeout=BUILD_TIMEOUT,
    )
    linker = host_reld()
    require_clang()
    out.mkdir(parents=True, exist_ok=True)
    (out / "hello.c").write_text(MACHO_SOURCE, encoding="utf-8")
    (out / "libSystem.tbd").write_text(LIBSYSTEM_STUB, encoding="utf-8")
    clang = ["clang", MACHO_CLANG_TARGET]
    run([*clang, "-c", out / "hello.c", "-o", out / "hello.o"])
    log = (out / "invocations.jsonl").resolve()
    # `-fuse-ld=lld` tells clang that the linker takes lld's flags, so it passes
    # `-platform_version`. clang consumes the flag; reld never sees it.
    run(
        [
            *clang,
            "-fuse-ld=lld",
            f"--ld-path={linker}",
            "-nostdlib",
            out / "hello.o",
            out / "libSystem.tbd",
            "-o",
            out / "hello",
        ],
        env=child_env(
            values={
                EnvKey.RELD_LOG_ENGINE: "1",
                EnvKey.RELD_INVOCATION_LOG: str(log),
            }
        ),
    )
    require_format(out / "hello", r"Mach-O 64-bit.*arm64")
    require_log(log, '"engine":"ld64.lld"', '"reason":"target:mach-o"')


def smoke(executable: str, *, bridge: bool) -> None:
    """Run the downloaded binary on the system it was built for."""
    exe = (PACKAGE / executable).resolve()
    exe.chmod(0o755)
    if OWN_VERSION.search(output_of([exe, "-flavor", "gnu", "--version"])) is None:
        raise CrossShipError("reld's own code did not answer -flavor gnu --version")
    # Passing the link on to lld-link is part of the Windows product.
    if bridge and "LLD" not in output_of([exe, "--version"]):
        raise CrossShipError("reld --version does not mention LLD")


def run_hello(program: Path, expected: str) -> None:
    """Run a program that reld linked on Linux."""
    program.chmod(0o755)
    if expected not in output_of([program.resolve()]):
        raise CrossShipError(f"{program} did not print {expected!r}")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    for name in ("build", "verify"):
        command = commands.add_parser(name)
        command.add_argument("--target", required=True, choices=sorted(FORMATS))
        command.add_argument("--executable", required=True)
        if name == "build":
            command.add_argument("--bin", default="reld", choices=("reld", "reld-link"))
            command.add_argument("--github-output", type=Path)
    commands.add_parser("link-mingw")
    commands.add_parser("link-macho")
    command = commands.add_parser("smoke")
    command.add_argument("--executable", required=True)
    command.add_argument("--bridge", action="store_true")
    command = commands.add_parser("run-hello")
    command.add_argument("--program", type=Path, required=True)
    command.add_argument("--expect", required=True)
    args = parser.parse_args(argv)
    try:
        if args.command == "build":
            build(args.target, args.executable, args.bin, args.github_output)
        elif args.command == "verify":
            verify(args.target, args.executable)
        elif args.command == "link-mingw":
            link_mingw()
        elif args.command == "link-macho":
            link_macho()
        elif args.command == "smoke":
            smoke(args.executable, bridge=args.bridge)
        else:
            run_hello(args.program, args.expect)
    except (CrossShipError, subprocess.SubprocessError, OSError) as error:
        print(f"::error::{error}")
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
