#!/usr/bin/env python3
"""Local unified lint entrypoint backed by `soldr lint` and `zccache fp`.

Runs `soldr lint --check` (Rust fmt + clippy + dylint, Python ruff +
basedpyright) with client-side two-layer fingerprint caching via
`zccache fp --cache-file .cache/soldr-lint-fp.json`. Pass `--no-cache` to
bypass the fingerprint cache.
"""

from __future__ import annotations

import argparse
import shutil
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
CACHE_FILE = ROOT / ".cache" / "soldr-lint-fp.json"
FP_EXCLUDES: tuple[str, ...] = (
    ".git",
    ".cache",
    ".bosn-state",
    ".extern-repos",
    ".pytest_cache",
    ".ruff_cache",
    ".tmp",
    ".venv",
    "__pycache__",
    "benchmark-output",
    "benchmark-stats",
    "dist",
    "external_test_suites",
    "out",
    "target",
)


def _fp_base() -> list[str]:
    return ["zccache", "fp", "--cache-file", str(CACHE_FILE)]


def _fp_check() -> int | None:
    if shutil.which("zccache") is None:
        return None
    CACHE_FILE.parent.mkdir(parents=True, exist_ok=True)
    cmd = [*_fp_base(), "check", "--root", str(ROOT)]
    for entry in FP_EXCLUDES:
        cmd.extend(["--exclude", entry])
    return subprocess.run(cmd, cwd=ROOT, check=False).returncode


def _fp_mark(passed: bool) -> None:
    if shutil.which("zccache") is None:
        return
    action = "mark-success" if passed else "mark-failure"
    subprocess.run([*_fp_base(), action], cwd=ROOT, check=False)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Run unified soldr lint with zccache fp caching."
    )
    parser.add_argument(
        "--no-cache",
        action="store_true",
        help="Bypass the client-side zccache fp fingerprint cache.",
    )
    args, extra = parser.parse_known_args(argv)

    if shutil.which("soldr") is None:
        print("soldr not on PATH; cannot run lint", file=sys.stderr)
        return 1

    use_cache = not args.no_cache and not extra
    if use_cache:
        fp_rc = _fp_check()
        if fp_rc == 1:
            print(
                "soldr lint: cache hit (zccache fp — no changes since last pass)",
                flush=True,
            )
            return 0

    cmd = ["soldr", "lint", "--check", *extra]
    rc = subprocess.run(cmd, cwd=ROOT, check=False).returncode
    if use_cache:
        _fp_mark(rc == 0)
    return rc


if __name__ == "__main__":
    raise SystemExit(main())
