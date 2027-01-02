# pyright: strict
"""The steps of linker-artifacts.yml.

python -m ci.linker_artifacts contract --target TRIPLE --capabilities JSON
python -m ci.linker_artifacts native-env --target TRIPLE --github-env FILE
python -m ci.linker_artifacts build --target TRIPLE --binary NAME --executable FILE
python -m ci.linker_artifacts smoke --executable FILE
python -m ci.linker_artifacts host --system linux|macos|windows --executable FILE
"""

from __future__ import annotations

import argparse
import json
import shutil
import subprocess
import sys
from pathlib import Path
from typing import TypedDict

from ci._env import EnvKey
from ci._env import get as env_get
from ci.phase1_tools import Phase1Error, capture, run

PACKAGE = Path("package")
MSVC = "x86_64-pc-windows-msvc"
# The program that links a native host build, without Soldr's cross settings.
NATIVE_LINKERS = {
    "aarch64-apple-darwin": "clang",
    "x86_64-unknown-linux-gnu": "cc",
}


class Capabilities(TypedDict):
    """The part of Setup Soldr's `target-capabilities-json` that is checked."""

    canonicalTarget: str
    supportedOperations: list[str]


def parse_capabilities(text: str) -> Capabilities:  # pyrighter: edge
    raw = json.loads(text)
    return Capabilities(
        canonicalTarget=raw["canonicalTarget"],
        supportedOperations=raw["supportedOperations"],
    )


def check_contract(target: str, capabilities: Capabilities) -> None:
    if capabilities["canonicalTarget"] != target:
        raise Phase1Error(f"Soldr prepared {capabilities['canonicalTarget']}")
    if "build" not in capabilities["supportedOperations"]:
        raise Phase1Error(f"Soldr cannot build {target}")


def native_environment(target: str, vc_tools: str) -> dict[str, str]:
    """Settings that undo Setup Soldr's cross toolchain for a native build."""
    name = target.replace("-", "_")
    if target == MSVC:
        linker = f"{vc_tools}bin/Hostx64/x64/link.exe"
        if not Path(linker).is_file():
            raise Phase1Error(f"{linker} is missing")
    else:
        linker = NATIVE_LINKERS[target]
    values = {
        "CARGO_ENCODED_RUSTFLAGS": "",
        "RUSTFLAGS": "",
        "SOLDR_LINKER": "default",
        f"CARGO_TARGET_{name.upper()}_LINKER": linker,
        f"CARGO_TARGET_{name.upper()}_RUSTFLAGS": "",
    }
    if target == MSVC:
        values |= {f"CC_{name}": "", f"CXX_{name}": ""}
    elif "apple" in target:
        values["SDKROOT"] = ""
    return values


def build(target: str, binary: str, executable: str) -> None:
    command = ["soldr", "cargo", "build", "--locked", "--release", "--target", target]
    run([*command, "--package", "reld", "--bin", binary])
    PACKAGE.mkdir(exist_ok=True)
    shutil.copy2(Path("target", target, "release", executable), PACKAGE)


def smoke_host(system: str, program: Path) -> None:
    """Run the downloaded linker.

    On macOS reld hands every invocation to ld64.lld, so it cannot print its own
    version. There, check that the file is a program for this processor.
    """
    # Artifacts lose the executable bit.
    program.chmod(0o755)
    if system != "macos":
        run([program.resolve(), "--version"])
        return
    described = capture(["file", program])
    if "Mach-O" not in described or "arm64" not in described:
        raise Phase1Error(f"{program} is not an arm64 Mach-O file")


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    options = {
        "contract": ("--target", "--capabilities"),
        "native-env": ("--target", "--github-env"),
        "build": ("--target", "--binary", "--executable"),
        "smoke": ("--executable",),
        "host": ("--system", "--executable"),
    }
    for name, required in options.items():
        command = commands.add_parser(name)
        for option in required:
            command.add_argument(option, required=True)
    return parser


def dispatch(args: argparse.Namespace) -> None:
    if args.command == "contract":
        check_contract(args.target, parse_capabilities(args.capabilities))
    elif args.command == "native-env":
        vc_tools = env_get(EnvKey.VC_TOOLS_INSTALL_DIR) or ""
        values = native_environment(args.target, vc_tools)
        with Path(args.github_env).open("a", encoding="utf-8") as handle:
            handle.writelines(f"{name}={value}\n" for name, value in values.items())
    elif args.command == "build":
        build(args.target, args.binary, args.executable)
    elif args.command == "smoke":
        run([(PACKAGE / args.executable).resolve(), "--version"])
    else:
        smoke_host(args.system, PACKAGE / args.executable)


def main(argv: list[str] | None = None) -> int:
    try:
        dispatch(build_parser().parse_args(argv))
    except (Phase1Error, subprocess.CalledProcessError, OSError) as error:
        print(f"::error::{error}")
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
