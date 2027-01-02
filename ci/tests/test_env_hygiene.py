"""Unit tests for typed env registry, flag parsing, and shrink-only env ratchet (ENV-01..06)."""

from __future__ import annotations

import json
import re
import subprocess
import sys
from pathlib import Path

import pytest

from ci import _env as typed_env
from ci import env_access_ratchet as ratchet
from ci._env import ChildEnv, EnvKey, EnvSnapshot, env_flag, parse_env_flag

REPO_ROOT = Path(__file__).resolve().parents[2]
ENV_JSON = REPO_ROOT / "docs" / "env.json"
RUST_ENV_RS = REPO_ROOT / "crates" / "reld-core" / "src" / "env.rs"

REQUIRED_FIELDS = {"name", "symbol", "type", "owner", "visibility", "default", "help"}


def test_env_key_is_plain_enum_not_str_subclass() -> None:
    assert not issubclass(EnvKey, str)


def test_docs_env_json_syncs_with_python_and_rust_env_keys() -> None:
    doc = json.loads(ENV_JSON.read_text(encoding="utf-8"))
    assert set(doc) == {"keys"}
    entries = doc["keys"]
    assert isinstance(entries, list) and entries

    names: list[str] = []
    symbols: list[str] = []
    for entry in entries:
        assert set(entry) == REQUIRED_FIELDS, f"unexpected keys in {entry}"
        assert entry["type"] in {"string", "bool", "int", "path"}
        assert entry["owner"] in {"reld", "foreign"}
        assert entry["visibility"] in {"public", "internal"}
        assert isinstance(entry["help"], str) and entry["help"].strip()
        names.append(entry["name"])
        symbols.append(entry["symbol"])

    assert names == sorted(names), "docs/env.json must be sorted alphabetically by name"
    assert len(set(names)) == len(names), "duplicate env key names in docs/env.json"
    assert len(set(symbols)) == len(symbols), "duplicate symbols in docs/env.json"

    python_names = [member.value for member in EnvKey]
    assert python_names == names, "ci._env.EnvKey drifted from docs/env.json"

    rust_src = RUST_ENV_RS.read_text(encoding="utf-8")
    rust_matches = re.findall(r'Self::([A-Za-z0-9_]+)\s*=>\s*\{?\s*"([^"]+)"', rust_src)
    # Match the `name(self)` arm table (the first block of Self::Variant => "ENV_NAME").
    name_block_pairs = rust_matches[: len(names)]
    expected_pairs = list(zip(symbols, names))
    assert name_block_pairs == expected_pairs, (
        "crates/reld-core/src/env.rs EnvKey::name() drifted from docs/env.json"
    )


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("1", True),
        ("true", True),
        ("TRUE", True),
        ("Yes", True),
        (" on ", True),
        ("0", False),
        ("false", False),
        ("FALSE", False),
        ("No", False),
        (" off ", False),
        ("", None),
        ("   ", None),
        (None, None),
        ("maybe", None),
        ("2", None),
    ],
)
def test_parse_env_flag_canonical_table(raw: str | None, expected: bool | None) -> None:
    assert parse_env_flag(raw) is expected


def test_env_flag_and_snapshot_and_child_env() -> None:
    snap = EnvSnapshot.from_mapping(
        {
            "FORGE_ARTIFACT_USE_OIDC": " YES ",
            "RELD_LLVM_LD": "off",
            "GITHUB_SHA": "abc123",
        }
    )
    assert env_flag(EnvKey.FORGE_ARTIFACT_USE_OIDC, env_snapshot=snap) is True
    assert env_flag(EnvKey.RELD_LLVM_LD, default=True, env_snapshot=snap) is False
    assert env_flag(EnvKey.CI, default=False, env_snapshot=snap) is False
    assert env_flag(EnvKey.CI, default=True, env_snapshot=snap) is True
    assert snap.get(EnvKey.GITHUB_SHA) == "abc123"
    assert snap.require(EnvKey.GITHUB_SHA) == "abc123"
    with pytest.raises(KeyError):
        snap.require(EnvKey.GH_TOKEN)

    child = (
        ChildEnv.from_base({"PATH": "/bin", "RELD_LOG_ENGINE": "0"})
        .with_set(EnvKey.RELD_LOG_ENGINE, "1")
        .with_removed(EnvKey.PATH)
    )
    rendered = child.to_dict()
    assert rendered == {"RELD_LOG_ENGINE": "1"}
    assert typed_env.child_env({"A": "1"}, values={EnvKey.CI: "true"}) == {
        "A": "1",
        "CI": "true",
    }


def test_env_access_ratchet_red_then_green_rust_and_python() -> None:
    # RED: raw Rust env::var + child .env() triggers growth.
    raw_rust = 'fn f() { let _ = std::env::var("FOO"); cmd.env("BAR", "1"); }\n'
    typed_rust = (
        "use crate::env::{CommandEnvExt as _, EnvKey};\n"
        'fn f() { let _ = crate::env::get_string(EnvKey::Path); cmd.env_key(EnvKey::Path, "1"); }\n'
    )
    assert ratchet.rust_count(raw_rust) == 2
    assert ratchet.rust_count(typed_rust) == 0

    red_rust = ratchet.evaluate_pairs(
        [("crates/reld-core/src/example.rs", "crates/reld-core/src/example.rs")],
        read_before={"crates/reld-core/src/example.rs": typed_rust},
        read_after={"crates/reld-core/src/example.rs": raw_rust},
    )
    assert len(red_rust) == 1
    assert red_rust[0].before == 0 and red_rust[0].after == 2

    # GREEN: migrating raw Rust to typed adapter shrinks count and passes.
    green_rust = ratchet.evaluate_pairs(
        [("crates/reld-core/src/example.rs", "crates/reld-core/src/example.rs")],
        read_before={"crates/reld-core/src/example.rs": raw_rust},
        read_after={"crates/reld-core/src/example.rs": typed_rust},
    )
    assert green_rust == []

    # RED: raw Python os.environ / os.getenv / unchecked env= triggers growth.
    raw_py = (
        "import os, subprocess\n"
        'x = os.environ.get("FOO")\n'
        'y = os.getenv("BAR")\n'
        'subprocess.run(["echo"], env={"A": "1"})\n'
    )
    typed_py = (
        "import subprocess\n"
        "from ci._env import EnvKey, child_env, get\n"
        "x = get(EnvKey.PATH)\n"
        'subprocess.run(["echo"], env=child_env(values={EnvKey.CI: "1"}))\n'
    )
    assert ratchet.python_count(raw_py) == 3
    assert ratchet.python_count(typed_py) == 0

    red_py = ratchet.evaluate_pairs(
        [("ci/example.py", "ci/example.py")],
        read_before={"ci/example.py": typed_py},
        read_after={"ci/example.py": raw_py},
    )
    assert len(red_py) == 1
    assert red_py[0].before == 0 and red_py[0].after == 3

    # GREEN: migrating raw Python to ci._env shrinks count and passes.
    green_py = ratchet.evaluate_pairs(
        [("ci/example.py", "ci/example.py")],
        read_before={"ci/example.py": raw_py},
        read_after={"ci/example.py": typed_py},
    )
    assert green_py == []

    # Reviewed adapters themselves are exempt.
    assert ratchet.count("crates/reld-core/src/env.rs", raw_rust) == 0
    assert ratchet.count("ci/_env.py", raw_py) == 0


def test_ci_scripts_importing_ci_package_work_when_invoked_by_path() -> None:
    """A `ci/*.py` script importing `ci.*` works by path, or is only run with `-m`.

    Running by path needs a `sys.path` edit. A script without one must not be
    called by path in any workflow.
    """
    workflows = "\n".join(
        path.read_text(encoding="utf-8")
        for path in sorted((REPO_ROOT / ".github").rglob("*.yml"))
    )
    ci_dir = REPO_ROOT / "ci"
    checked: list[str] = []
    for script in sorted(ci_dir.glob("*.py")):
        if script.name.startswith("_"):
            continue
        source = script.read_text(encoding="utf-8")
        if not re.search(r"^(?:from|import)\s+ci\b", source, re.MULTILINE):
            continue
        if "sys.path" not in source:
            assert f"ci/{script.name}" not in workflows, (
                f"run {script.name} as `python3 -m ci.{script.stem}`"
            )
            continue
        checked.append(script.name)
        probe = (
            "import importlib.util, pathlib, sys; "
            f"p = pathlib.Path({str(script)!r}); "
            "sys.path[0] = str(p.parent); "
            "spec = importlib.util.spec_from_file_location('probe_mod', p); "
            "assert spec and spec.loader; "
            "mod = importlib.util.module_from_spec(spec); "
            "sys.modules['probe_mod'] = mod; "
            "spec.loader.exec_module(mod)"
        )
        result = subprocess.run(
            [sys.executable, "-E", "-c", probe],
            cwd=REPO_ROOT,
            capture_output=True,
            text=True,
            check=False,
        )
        assert result.returncode == 0, (
            f"direct path import of ci/{script.name} failed (exit {result.returncode}):\n"
            f"{result.stderr}"
        )
    assert checked, "expected at least one ci/*.py script importing ci.*"
