"""Shrink-only ratchet against raw environment access (ENV-02, forge-ci/ci.yml#768).

Scan tracked Rust and Python sources for raw process-environment reads/writes and
unchecked child-process environment mutations outside the reviewed typed adapters.

Counted, per file:

* Rust (`*.rs`, comments and string literals masked): `env::var(`, `env::var_os(`,
  `env::vars(`, `env::vars_os(`, `env::set_var(`, `env::remove_var(`, and child
  builders `.env(`, `.envs(`, `.env_remove(`, `.env_clear(`.
* Python (`*.py`, AST): `os.environ`, `os.getenv`, `os.putenv`, `os.unsetenv`,
  those names imported from `os`, and `env=` keywords unless built via `ci._env`
  (directly or through an unmodified local).

Usage:
    python ci/env_access_ratchet.py [--base-ref origin/main] [--list]
"""

from __future__ import annotations

import argparse
import ast
import re
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path, PurePosixPath

ADAPTERS = frozenset(
    {
        # Reviewed Rust typed env adapter.
        "crates/reld-core/src/env.rs",
        # Reviewed Python typed env adapter.
        "ci/_env.py",
    }
)
EXCLUDED_DIR_NAMES = {"target", ".venv", "__pycache__", "external_test_suites"}

RUST_PROCESS_ENV_RE = re.compile(
    r"\benv\s*::\s*(?:var|var_os|vars|vars_os|set_var|remove_var)\s*\("
)
RUST_CHILD_ENV_RE = re.compile(r"\.\s*(?:env|envs|env_remove|env_clear)\s*\(")
RUST_MASK_RE = re.compile(
    r'//[^\n]*|/\*.*?\*/|b?r(#*)".*?"\1|b?"(?:\\.|[^"\\])*"|b?\'(?:\\.|[^\'\\])\'',
    re.DOTALL,
)
PY_OS_ENV_NAMES = frozenset({"environ", "getenv", "putenv", "unsetenv"})
PY_ADAPTER_HELPERS = frozenset({"snapshot", "child_env", "to_dict"})


def mask_rust(source: str) -> str:
    """Blank comments and string/char literals, keeping newlines."""
    return RUST_MASK_RE.sub(lambda match: re.sub(r"[^\n]", " ", match.group(0)), source)


def rust_count(source: str) -> int:
    masked = mask_rust(source)
    return len(RUST_PROCESS_ENV_RE.findall(masked)) + len(
        RUST_CHILD_ENV_RE.findall(masked)
    )


def _adapter_call(
    value: ast.AST,
    module_aliases: set[str],
    helper_aliases: set[str],
) -> bool:
    if isinstance(value, ast.IfExp):
        body_ok = (
            isinstance(value.body, ast.Constant) and value.body.value is None
        ) or _adapter_call(value.body, module_aliases, helper_aliases)
        else_ok = (
            isinstance(value.orelse, ast.Constant) and value.orelse.value is None
        ) or _adapter_call(value.orelse, module_aliases, helper_aliases)
        return body_ok and else_ok
    if not isinstance(value, ast.Call):
        return False
    if isinstance(value.func, ast.Name) and value.func.id in helper_aliases:
        return True
    if (
        isinstance(value.func, ast.Attribute)
        and value.func.attr in PY_ADAPTER_HELPERS
        and isinstance(value.func.value, ast.Name)
        and value.func.value.id in module_aliases
    ):
        return True
    return isinstance(value.func, ast.Attribute) and value.func.attr == "to_dict"


def _local_child_env(
    value: ast.AST,
    parents: dict[ast.AST, ast.AST],
    module_aliases: set[str],
    helper_aliases: set[str],
) -> bool:
    """Accept one local assignment from the typed adapter used only as ``env=``."""
    if not isinstance(value, ast.Name):
        return False
    scope: ast.AST = value
    while not isinstance(scope, (ast.FunctionDef, ast.AsyncFunctionDef)):
        if isinstance(scope, (ast.Module, ast.Lambda, ast.ClassDef)):
            return False
        scope = parents[scope]
    bound = False
    for node in ast.walk(scope):
        if isinstance(node, ast.arg) and node.arg == value.id:
            return False
        if not isinstance(node, ast.Name) or node.id != value.id:
            continue
        owner = parents[node]
        if isinstance(owner, ast.keyword) and owner.arg == "env":
            continue
        if (
            bound
            or not isinstance(owner, ast.Assign)
            or owner.targets != [node]
            or parents[owner] is not scope
            or owner.lineno >= value.lineno
            or not _adapter_call(owner.value, module_aliases, helper_aliases)
        ):
            return False
        bound = True
    return bound


def python_count(source: str) -> int:  # noqa: C901
    try:
        tree = ast.parse(source)
    except (SyntaxError, ValueError):
        return 0
    imported: set[str] = set()
    module_aliases: set[str] = set()
    helper_aliases: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom) and node.module == "os":
            for alias in node.names:
                if alias.name in PY_OS_ENV_NAMES:
                    imported.add(alias.asname or alias.name)
        elif (
            isinstance(node, ast.ImportFrom) and node.module == "ci" and not node.level
        ):
            for alias in node.names:
                if alias.name == "_env":
                    module_aliases.add(alias.asname or alias.name)
        elif (
            isinstance(node, ast.ImportFrom)
            and node.module == "ci._env"
            and not node.level
        ):
            for alias in node.names:
                if alias.name in {"snapshot", "child_env"}:
                    helper_aliases.add(alias.asname or alias.name)
    parents = {
        child: node for node in ast.walk(tree) for child in ast.iter_child_nodes(node)
    }
    found = 0
    for node in ast.walk(tree):
        if (
            isinstance(node, ast.Attribute)
            and node.attr in PY_OS_ENV_NAMES
            and isinstance(node.value, ast.Name)
            and node.value.id == "os"
        ):
            found += 1
        elif (
            isinstance(node, ast.Name)
            and node.id in imported
            and isinstance(node.ctx, ast.Load)
        ):
            found += 1
        elif isinstance(node, ast.keyword) and node.arg == "env":
            value = node.value
            if isinstance(value, ast.Constant) and value.value is None:
                continue
            if not _adapter_call(
                value, module_aliases, helper_aliases
            ) and not _local_child_env(value, parents, module_aliases, helper_aliases):
                found += 1
    return found


def count(path: str, source: str | None) -> int:
    if source is None or path in ADAPTERS:
        return 0
    suffix = PurePosixPath(path).suffix
    if suffix == ".rs":
        return rust_count(source)
    if suffix == ".py":
        return python_count(source)
    return 0


def is_scanned(path: str) -> bool:
    posix = PurePosixPath(path)
    if posix.suffix not in (".rs", ".py"):
        return False
    return not any(part in EXCLUDED_DIR_NAMES for part in posix.parts[:-1])


@dataclass(frozen=True)
class Growth:
    path: str
    base_path: str | None
    before: int
    after: int

    def describe(self) -> str:
        origin = (
            "" if self.base_path in (None, self.path) else f" (from {self.base_path})"
        )
        return (
            f"{self.path}{origin}: raw env access {self.before} -> {self.after}. "
            "Route environment reads/writes through reld_core::env or ci._env instead."
        )


class NoMergeBase(Exception):
    """The base ref is unreachable, usually in a shallow checkout."""


def _git(*args: str, cwd: Path | None = None) -> str:
    return subprocess.run(
        ["git", *args],
        cwd=cwd,
        check=True,
        capture_output=True,
        text=True,
    ).stdout


def resolve_base(base_ref: str, *, cwd: Path | None = None) -> str:
    try:
        return _git("merge-base", base_ref, "HEAD", cwd=cwd).strip()
    except subprocess.CalledProcessError as error:
        raise NoMergeBase(base_ref) from error


def changed_files(
    base: str, *, cwd: Path | None = None
) -> list[tuple[str, str | None]]:
    raw = _git(
        "diff", "--name-status", "-M", "--diff-filter=AMR", base, "HEAD", cwd=cwd
    )
    pairs: list[tuple[str, str | None]] = []
    for line in raw.splitlines():
        fields = line.split("\t")
        status = fields[0]
        if status.startswith("R") and len(fields) == 3:
            pairs.append((fields[2], fields[1]))
        elif status == "A" and len(fields) == 2:
            pairs.append((fields[1], None))
        elif status == "M" and len(fields) == 2:
            pairs.append((fields[1], fields[1]))
    return sorted(pair for pair in pairs if is_scanned(pair[0]))


def read_worktree(path: str, *, root: Path | None = None) -> str | None:
    target = Path(path) if root is None else root / path
    try:
        return target.read_bytes().decode("utf-8", errors="replace")
    except OSError:
        return None


def read_at_ref(ref: str, path: str, *, cwd: Path | None = None) -> str | None:
    try:
        blob = subprocess.run(
            ["git", "show", f"{ref}:{path}"],
            cwd=cwd,
            check=True,
            capture_output=True,
        ).stdout
    except subprocess.CalledProcessError:
        return None
    return blob.decode("utf-8", errors="replace")


def evaluate_pairs(
    files: list[tuple[str, str | None]],
    *,
    read_before: dict[str, str | None],
    read_after: dict[str, str | None],
) -> list[Growth]:
    """Pure comparison helper for shrink-only ratchet checks and unit tests."""
    growth: list[Growth] = []
    for path, base_path in files:
        after = count(path, read_after.get(path))
        before = (
            0 if base_path is None else count(base_path, read_before.get(base_path))
        )
        if after > before:
            growth.append(Growth(path, base_path, before, after))
    return growth


def evaluate(base_ref: str, *, cwd: Path | None = None) -> tuple[list[Growth], int]:
    base = resolve_base(base_ref, cwd=cwd)
    files = changed_files(base, cwd=cwd)
    growth: list[Growth] = []
    for path, base_path in files:
        after = count(path, read_worktree(path, root=cwd))
        before = (
            0
            if base_path is None
            else count(base_path, read_at_ref(base, base_path, cwd=cwd))
        )
        if after > before:
            growth.append(Growth(path, base_path, before, after))
    return growth, len(files)


def inventory(*, cwd: Path | None = None) -> list[tuple[str, int]]:
    rows: list[tuple[str, int]] = []
    for path in _git("ls-files", cwd=cwd).splitlines():
        if is_scanned(path):
            found = count(path, read_worktree(path, root=cwd))
            if found:
                rows.append((path, found))
    rows.sort(key=lambda row: (-row[1], row[0]))
    return rows


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--base-ref", default=None)
    parser.add_argument("--list", dest="list_all", action="store_true")
    args = parser.parse_args(argv)

    if args.list_all or not args.base_ref:
        rows = inventory()
        print(
            f"env_access_ratchet: {sum(n for _, n in rows)} raw sites in {len(rows)} files"
        )
        for path, found in rows:
            print(f"  {found:5d} {path}")
        if rows and not args.list_all:
            print("env_access_ratchet: FAIL (ENV-02)", file=sys.stderr)
            return 1
        return 0

    try:
        growth, checked = evaluate(args.base_ref)
    except NoMergeBase:
        print(
            f"env_access_ratchet: no merge base with {args.base_ref}; skipping diff check.",
            file=sys.stderr,
        )
        return 0
    if not growth:
        print(f"env_access_ratchet: {checked} changed file(s) checked, no growth.")
        return 0
    print("env_access_ratchet: FAIL (ENV-02, forge-ci/ci.yml#768)", file=sys.stderr)
    for item in growth:
        print(f"  - {item.describe()}", file=sys.stderr)
    return 1


if __name__ == "__main__":
    sys.exit(main())
