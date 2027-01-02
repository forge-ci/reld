# pyright: strict
"""Set up and run the native Linux leg of phase 1.

python3 -m ci.phase1_linux toolchain --nightly N --target T --musl-target M
python3 -m ci.phase1_linux clang --archive URL --package-version V
python3 -m ci.phase1_linux linkers --arch A --lld V --mold V --wild V --clang V
python3 -m ci.phase1_linux tests
python3 -m ci.phase1_linux lto --arch A
python3 -m ci.phase1_linux llvm-ld
"""

from __future__ import annotations

import argparse
import hashlib
import platform
import subprocess
import sys
from pathlib import Path

from ci import install_driver_shims
from ci._env import EnvKey
from ci._env import require as env_require
from ci.phase1_tools import (
    Phase1Error,
    Tool,
    capture,
    cargo,
    log_tests,
    record_versions,
    run,
)
from ci.run_logged import run_logged

UBUNTU_SOURCES = Path("/etc/apt/sources.list.d/ubuntu.sources")
AZURE_MIRRORS = "mirror+file:/etc/apt/apt-mirrors.txt"
LLVM_KEY_URL = "https://apt.llvm.org/llvm-snapshot.gpg.key"
LLVM_KEY_SHA256 = "8b2a587ffd672c4687e7581dad4b2f6c1bb2ad6b480cd9771ba2ff48e0b8c75d"
LLVM_KEYRING = "/usr/share/keyrings/llvm-snapshot.gpg"
LLVM_SOURCE = (
    f"deb [signed-by={LLVM_KEYRING}] https://apt.llvm.org/noble/"
    " llvm-toolchain-noble-22 main\n"
)
APT_OPTIONS = (
    "-o",
    "Acquire::Retries=3",
    "-o",
    "Acquire::http::Timeout=15",
    "-o",
    "Acquire::https::Timeout=30",
)
BFD_VERSION = "2.42"
LINKERS = ("ld.bfd", "ld.lld", "mold", "ld.wild")
# A program that only exits with status 0, without a C library.
EXIT_ASSEMBLY = {
    "x86_64": "  mov $60, %rax\n  xor %rdi, %rdi\n  syscall\n",
    "aarch64": "  mov x8, #93\n  mov x0, #0\n  svc #0\n",
}
LTO_TESTS = (
    "wrap-lto/clang",
    "lto-integration/clang",
    "rust-integration-dynamic/lto",
    "rust-integration/linker-plugin-lto",
)
LTO_LOG = Path("lto-tests.log")


def runner_temp() -> Path:
    return Path(env_require(EnvKey.RUNNER_TEMP))


def install_toolchain(nightly: str, target: str, musl_target: str, temp: Path) -> None:
    """Install the fixtures' nightly and prove that its Cranelift backend works."""
    component = "rustc-codegen-cranelift-preview"
    run(
        ["rustup", "toolchain", "install", nightly, "--profile", "minimal"]
        + ["--target", musl_target, "--component", component]
    )
    installed = capture(["soldr", "rustup", "toolchain", "list"]).splitlines()
    if not any(line.startswith(f"{nightly}-{target}") for line in installed):
        raise Phase1Error(f"Soldr does not see the toolchain {nightly}-{target}")
    source, program = temp / "nightly-smoke.rs", temp / "nightly-smoke"
    source.write_text("fn main() {}\n", encoding="utf-8")
    run(
        ["rustup", "run", nightly, "rustc", "-Zcodegen-backend=cranelift"]
        + ["--target", musl_target, str(source), "-o", str(program)]
    )
    run([program])


def install_clang(archive: str, package_version: str, temp: Path) -> None:
    """Install the pinned clang 22 from apt.llvm.org."""
    # GitHub's Azure mirror can accept the connection and then stall while
    # fetching package indexes. Use Ubuntu's own archive, with bounded waits.
    sed = f"s|{AZURE_MIRRORS}|{archive}|"
    run(["sudo", "sed", "-i", sed, UBUNTU_SOURCES])
    key, keyring = temp / "llvm-snapshot.gpg.key", temp / "llvm-snapshot.gpg"
    run(["curl", "-fsSL", "-o", key, LLVM_KEY_URL])
    if hashlib.sha256(key.read_bytes()).hexdigest() != LLVM_KEY_SHA256:
        raise Phase1Error(f"{LLVM_KEY_URL} is not the pinned signing key")
    run(["gpg", "--dearmor", "--yes", "-o", keyring, key])
    run(["sudo", "install", "-m", "644", keyring, LLVM_KEYRING])
    source = temp / "llvm-22.list"
    source.write_text(LLVM_SOURCE, encoding="utf-8")
    run(["sudo", "install", "-m", "644", source, "/etc/apt/sources.list.d/"])
    apt = ["sudo", "apt-get", *APT_OPTIONS]
    run([*apt, "update"])
    packages = ("clang-22", "llvm-22-linker-tools")
    run([*apt, "install", "-y", *(f"{name}={package_version}" for name in packages)])


def compile_stdin(source: str, *arguments: str | Path) -> None:
    command = ["clang", *map(str, arguments)]
    print("+", *command, flush=True)
    subprocess.run(command, input=source, text=True, check=True)


def smoke_linkers(arch: str, temp: Path) -> None:
    """Link and run a program with every reference linker."""
    fixture = "int fixture(void) { return 0; }\n"
    plugin = ("-shared", "-nostdlib", "-flto", "-x", "c", "-", "-fuse-ld=bfd")
    compile_stdin(fixture, *plugin, "-o", temp / "plugin-smoke.so")
    crel = ("-c", "-x", "c", "-", "-Wa,--crel,--allow-experimental-crel")
    compile_stdin(fixture, *crel, "-o", temp / "crel-smoke.o")
    source, smoke_object = temp / "smoke.S", temp / "smoke.o"
    header = ".global _start\n.text\n_start:\n"
    source.write_text(header + EXIT_ASSEMBLY[arch], encoding="utf-8")
    run(["clang", "-c", source, "-o", smoke_object])
    for linker in LINKERS:
        program = temp / f"smoke-{linker}"
        run([linker, "-e", "_start", smoke_object, "-o", program])
        run([program])


def native_tests() -> None:
    run(cargo("build", "--workspace", "--all-targets"))
    if install_driver_shims.main(["debug"]):
        raise Phase1Error("the driver shims were not installed")
    libraries = ("-p", "reld-layout-schema", "-p", "reld-diff", "-p", "reld-testkit")
    log_tests(
        [
            cargo("test", *libraries, "--all-targets"),
            cargo("test", "-p", "reld-core", "--lib"),
            cargo("test", "-p", "reld", "--bins"),
            cargo("test", "-p", "reld", "--test", "integration"),
        ]
    )


def lto_tests(arch: str) -> list[str]:
    """Run every LTO fixture, also after a failure. Return the ones that failed."""
    failed: list[str] = []
    for index, name in enumerate(LTO_TESTS):
        test = f"elf/{arch}/{name}"
        command = cargo("test", "-p", "reld", "--test", "acceptance", "--", test)
        if run_logged([*command, "--exact"], LTO_LOG, append=index > 0):
            failed.append(test)
    return failed


def llvm_ld() -> None:
    """Link a Windows program in-process and compare it with the lld-link subprocess's."""
    python = sys.executable
    triple = f"{platform.machine()}-unknown-linux-gnu"
    directory = "target/llvm-ld-coff"
    run([python, "ci/fetch_llvm_ld.py", "--triple", triple, "--dest", directory])
    run(
        [python, "ci/llvm_ld_e2e.py", "--reld-link", "target/debug/reld-link"]
        + ["--library", f"{directory}/libllvm_ld.so", "--clang", "clang"]
    )


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    toolchain = commands.add_parser("toolchain")
    for name in ("--nightly", "--target", "--musl-target"):
        toolchain.add_argument(name, required=True)
    clang = commands.add_parser("clang")
    for name in ("--archive", "--package-version"):
        clang.add_argument(name, required=True)
    linkers = commands.add_parser("linkers")
    linkers.add_argument("--arch", choices=sorted(EXIT_ASSEMBLY), required=True)
    for name in ("--lld", "--mold", "--wild", "--clang"):
        linkers.add_argument(name, required=True)
    commands.add_parser("tests")
    lto = commands.add_parser("lto")
    lto.add_argument("--arch", choices=sorted(EXIT_ASSEMBLY), required=True)
    commands.add_parser("llvm-ld")
    return parser


def dispatch(args: argparse.Namespace) -> None:
    if args.command == "toolchain":
        install_toolchain(args.nightly, args.target, args.musl_target, runner_temp())
    elif args.command == "clang":
        install_clang(args.archive, args.package_version, runner_temp())
    elif args.command == "linkers":
        expected = (BFD_VERSION, args.lld, args.mold, args.wild, args.clang)
        names = (*LINKERS, "clang")
        record_versions(
            Tool((name, "--version"), version)
            for name, version in zip(names, expected, strict=True)
        )
        smoke_linkers(args.arch, runner_temp())
    elif args.command == "tests":
        native_tests()
    elif args.command == "lto":
        failed = lto_tests(args.arch)
        if failed:
            raise Phase1Error(f"failed: {', '.join(failed)}")
    else:
        llvm_ld()


def main(argv: list[str] | None = None) -> int:
    try:
        dispatch(build_parser().parse_args(argv))
    except (Phase1Error, subprocess.CalledProcessError) as error:
        print(f"::error::{error}")
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
