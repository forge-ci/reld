# pyright: strict
"""The static checks that CI and the local attestation share.

python3 -m ci.static_gate lint|dependencies|hygiene|py-static|cross-release
"""

from __future__ import annotations

import argparse
import subprocess
import sys
from collections.abc import Sequence
from pathlib import Path

from ci._env import EnvKey, child_env
from ci._env import get as env_get

REPO_ROOT = Path(__file__).resolve().parents[1]
DYLINT_DIR = REPO_ROOT / "dylints/ban_platform_cfg_outside_boundary"
CROSS_TARGET = "x86_64-pc-windows-gnu"
PYRIGHTER = (
    "https://github.com/forge-ci/pyrighter/releases/download/v0.3.0/"
    "pyrighter-0.3.0-py3-none-any.whl"
)


def run(command: Sequence[str], *remove: EnvKey, cwd: Path = REPO_ROOT) -> None:
    print("+", *command, flush=True)
    subprocess.run(command, check=True, cwd=cwd, env=child_env(remove=remove))


def dependencies() -> None:
    run([sys.executable, "ci/check_dependencies.py"])


def hygiene() -> None:
    run(["soldr", "lint", "--check", "--locked"], EnvKey.RUSTUP_TOOLCHAIN)
    run(["soldr", "cargo", "deny", "check", "licenses"])


def lint() -> None:
    dependencies()
    hygiene()
    fmt = ["soldr", "lint", "--check", "--only", "fmt"]
    run(fmt, EnvKey.RUSTUP_TOOLCHAIN, cwd=DYLINT_DIR)
    dylint = ["soldr", "lint", "--check", "--only", "dylint", "--locked"]
    run([*dylint, "--no-default-features"], EnvKey.RUSTUP_TOOLCHAIN)


def py_static() -> None:
    run(["soldr", "lint", "python", "--check"], EnvKey.RUSTUP_TOOLCHAIN)
    uvx = ["uvx", "--with", "pillow", "--with", "pytest", "--from", PYRIGHTER]
    lock = ["--baselinemode", "lock"]
    # `soldr lint python` does not run `extra` (forge-ci/soldr#5777).
    run([*uvx, "pyrighter", *lock])  # ci-lint: allow GEN-039 forge-ci/soldr#5777


def cross_release() -> None:
    build = ["soldr", "build", "--package", "reld", "--bin", "reld", "--release"]
    # Like the workflow's `linker: platform-default`, which leaves it to Cargo.
    run([*build, "--locked", "--target", CROSS_TARGET], EnvKey.SOLDR_LINKER)
    target_dir = REPO_ROOT / (env_get(EnvKey.CARGO_TARGET_DIR) or "target")
    binary = target_dir / CROSS_TARGET / "release/reld.exe"
    described = subprocess.run(
        ["file", "-b", str(binary)], check=True, capture_output=True, text=True
    ).stdout
    print(f"{binary}: {described}")
    if "PE32" not in described:
        raise RuntimeError(f"{binary} is not a Windows program")


COMMANDS = {
    "lint": lint,
    "dependencies": dependencies,
    "hygiene": hygiene,
    "py-static": py_static,
    "cross-release": cross_release,
}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("command", choices=COMMANDS)
    try:
        COMMANDS[parser.parse_args(argv).command]()
    except subprocess.CalledProcessError as error:
        return error.returncode or 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
