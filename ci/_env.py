"""Typed environment access for reld CI and workflow scripts (ENV-01..06, forge-ci/ci.yml#768).

Every process-environment read and child-process environment construction in Python
routes through :class:`EnvKey` rather than raw ``os.environ`` lookups. The enum
members stay in exact 1-to-1 sync with ``docs/env.json`` (enforced by unit tests).

Note: :class:`EnvKey` is intentionally a plain :class:`enum.Enum` (not a ``str``
subclass) so raw strings cannot be confused with typed keys.

This module is the single reviewed Python adapter exempted by
``ci/env_access_ratchet.py``.
"""

from __future__ import annotations

import os
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from enum import Enum
from typing import TypeVar, overload

_T = TypeVar("_T")

_TRUTHY_FLAGS = frozenset({"1", "true", "yes", "on"})
_FALSY_FLAGS = frozenset({"0", "false", "no", "off"})


class EnvKey(Enum):
    """Closed enum of every environment variable registered in ``docs/env.json``."""

    ACTIONS_ID_TOKEN_REQUEST_TOKEN = "ACTIONS_ID_TOKEN_REQUEST_TOKEN"
    ACTIONS_ID_TOKEN_REQUEST_URL = "ACTIONS_ID_TOKEN_REQUEST_URL"
    BASELINE_SHA = "BASELINE_SHA"
    CARGO_COMMAND = "CARGO_COMMAND"
    CARGO_FEATURE_PLUGINS = "CARGO_FEATURE_PLUGINS"
    CARGO_MANIFEST_DIR = "CARGO_MANIFEST_DIR"
    CARGO_TARGET_AARCH64_APPLE_DARWIN_LINKER = (
        "CARGO_TARGET_AARCH64_APPLE_DARWIN_LINKER"
    )
    CARGO_TARGET_AARCH64_APPLE_DARWIN_RUSTFLAGS = (
        "CARGO_TARGET_AARCH64_APPLE_DARWIN_RUSTFLAGS"
    )
    CARGO_TARGET_DIR = "CARGO_TARGET_DIR"
    CARGO_TARGET_X86_64_PC_WINDOWS_MSVC_LINKER = (
        "CARGO_TARGET_X86_64_PC_WINDOWS_MSVC_LINKER"
    )
    CARGO_TERM_COLOR = "CARGO_TERM_COLOR"
    CC = "CC"
    CI = "CI"
    CLANG = "CLANG"
    CLICOLOR_FORCE = "CLICOLOR_FORCE"
    COLLECT_GCC = "COLLECT_GCC"
    COLLECT_GCC_OPTIONS = "COLLECT_GCC_OPTIONS"
    DYLD_FALLBACK_LIBRARY_PATH = "DYLD_FALLBACK_LIBRARY_PATH"
    FORGE_ARTIFACT_CACHE_URL = "FORGE_ARTIFACT_CACHE_URL"
    FORGE_ARTIFACT_DAEMON_URL = "FORGE_ARTIFACT_DAEMON_URL"
    FORGE_ARTIFACT_DOWNLOAD_TOKEN = "FORGE_ARTIFACT_DOWNLOAD_TOKEN"
    FORGE_ARTIFACT_PURGE_TOKEN = "FORGE_ARTIFACT_PURGE_TOKEN"
    FORGE_ARTIFACT_UPLOADER_URL = "FORGE_ARTIFACT_UPLOADER_URL"
    FORGE_ARTIFACT_UPLOAD_TOKEN = "FORGE_ARTIFACT_UPLOAD_TOKEN"
    FORGE_ARTIFACT_USE_OIDC = "FORGE_ARTIFACT_USE_OIDC"
    GH_TOKEN = "GH_TOKEN"
    GITHUB_ACTIONS = "GITHUB_ACTIONS"
    GITHUB_PATH = "GITHUB_PATH"
    GITHUB_REF = "GITHUB_REF"
    GITHUB_REPOSITORY = "GITHUB_REPOSITORY"
    GITHUB_RUN_ATTEMPT = "GITHUB_RUN_ATTEMPT"
    GITHUB_RUN_ID = "GITHUB_RUN_ID"
    GITHUB_SHA = "GITHUB_SHA"
    GITHUB_STEP_SUMMARY = "GITHUB_STEP_SUMMARY"
    GITHUB_WORKSPACE = "GITHUB_WORKSPACE"
    IN_SOLDR_PID = "IN_SOLDR_PID"
    IN_SOLDR_ROLE = "IN_SOLDR_ROLE"
    IMAGE_OS = "ImageOS"
    IMAGE_VERSION = "ImageVersion"
    LD_LIBRARY_PATH = "LD_LIBRARY_PATH"
    LIBRARY_PATH = "LIBRARY_PATH"
    LINKER_DIFF_FOCUS_FUNCTION = "LINKER_DIFF_FOCUS_FUNCTION"
    LLD_VERSION = "LLD_VERSION"
    MSVC_LINK_VERSION = "MSVC_LINK_VERSION"
    NEXTEST = "NEXTEST"
    NIX_DONT_SET_RPATH = "NIX_DONT_SET_RPATH"
    NIX_LDFLAGS = "NIX_LDFLAGS"
    NIX_STORE = "NIX_STORE"
    NO_COLOR = "NO_COLOR"
    OUT_DIR = "OUT_DIR"
    PATH = "PATH"
    PHASE1_NEXTEST_ARCHIVE = "PHASE1_NEXTEST_ARCHIVE"
    PROGRAM_FILES = "ProgramFiles"
    RELD_BENCHMARK_PAGES_URL = "RELD_BENCHMARK_PAGES_URL"
    RELD_BENCHMARK_PUBLISH_OUTCOME = "RELD_BENCHMARK_PUBLISH_OUTCOME"
    RELD_BENCHMARK_RAW_BASE_URL = "RELD_BENCHMARK_RAW_BASE_URL"
    RELD_BRIDGE_LINKER = "RELD_BRIDGE_LINKER"
    RELD_DHAT_OUTPUT = "RELD_DHAT_OUTPUT"
    RELD_DIFFTEST_INJECT_BUG = "RELD_DIFFTEST_INJECT_BUG"
    RELD_DIFFTEST_RELD = "RELD_DIFFTEST_RELD"
    RELD_ENGINE = "RELD_ENGINE"
    RELD_EXTERNAL_LINKER = "RELD_EXTERNAL_LINKER"
    RELD_EXTERNAL_TESTS = "RELD_EXTERNAL_TESTS"
    RELD_FILES_PER_GROUP = "RELD_FILES_PER_GROUP"
    RELD_FORCE_SFRAME_BACKTRACE = "RELD_FORCE_SFRAME_BACKTRACE"
    RELD_IGNORE_SKIP = "RELD_IGNORE_SKIP"
    RELD_INVOCATION_LOG = "RELD_INVOCATION_LOG"
    RELD_LIB_DEPLOY_VERBOSE = "RELD_LIB_DEPLOY_VERBOSE"
    RELD_LLVM_LD = "RELD_LLVM_LD"
    RELD_LOG = "RELD_LOG"
    RELD_LOG_ENGINE = "RELD_LOG_ENGINE"
    RELD_MALFUNCTION = "RELD_MALFUNCTION"
    RELD_NO_AUTO = "RELD_NO_AUTO"
    RELD_NO_DEPLOY_LIBS = "RELD_NO_DEPLOY_LIBS"
    RELD_NO_DEPLOY_SHARED_LIB = "RELD_NO_DEPLOY_SHARED_LIB"
    RELD_PERFETTO_OUT = "RELD_PERFETTO_OUT"
    RELD_PRINT_ALLOCATIONS = "RELD_PRINT_ALLOCATIONS"
    RELD_REFERENCE_LINKER = "RELD_REFERENCE_LINKER"
    RELD_RUNTIME_DIR = "RELD_RUNTIME_DIR"
    RELD_SAVE_BASE = "RELD_SAVE_BASE"
    RELD_SAVE_DIR = "RELD_SAVE_DIR"
    RELD_SAVE_PLUGIN_OUTPUTS = "RELD_SAVE_PLUGIN_OUTPUTS"
    RELD_SAVE_SKIP_LINKING = "RELD_SAVE_SKIP_LINKING"
    RELD_SKIP_SFRAME_BACKTRACE = "RELD_SKIP_SFRAME_BACKTRACE"
    RELD_TEST_BUILD_DIR = "RELD_TEST_BUILD_DIR"
    RELD_TEST_CONFIG = "RELD_TEST_CONFIG"
    RELD_TEST_CROSS = "RELD_TEST_CROSS"
    RELD_TEST_IGNORE_FORMAT = "RELD_TEST_IGNORE_FORMAT"
    RELD_TEST_PRINT_TIMING = "RELD_TEST_PRINT_TIMING"
    RELD_TEST_RECORD = "RELD_TEST_RECORD"
    RELD_UNSUPPORTED = "RELD_UNSUPPORTED"
    RELD_VALIDATE_OUTPUT = "RELD_VALIDATE_OUTPUT"
    RELD_VERIFY_ALLOCATIONS = "RELD_VERIFY_ALLOCATIONS"
    RELD_WRITE_LAYOUT = "RELD_WRITE_LAYOUT"
    RELD_WRITE_TRACE = "RELD_WRITE_TRACE"
    RUNNER_ARCH = "RUNNER_ARCH"
    RUNNER_ENVIRONMENT = "RUNNER_ENVIRONMENT"
    RUNNER_NAME = "RUNNER_NAME"
    RUNNER_OS = "RUNNER_OS"
    RUNNER_TEMP = "RUNNER_TEMP"
    RUSTUP_TOOLCHAIN = "RUSTUP_TOOLCHAIN"
    SOLDR_LINKER = "SOLDR_LINKER"
    TERM = "TERM"
    VC_TOOLS_INSTALL_DIR = "VCToolsInstallDir"


def parse_env_flag(raw: str | None) -> bool | None:
    """Canonical boolean environment-flag parser (ENV-05).

    Returns ``True`` for ``1``/``true``/``yes``/``on``, ``False`` for
    ``0``/``false``/``no``/``off`` (trimmed, case-insensitive), and ``None``
    for ``None``, empty strings, or unrecognized values.
    """
    if raw is None:
        return None
    normalized = raw.strip().lower()
    if normalized in _TRUTHY_FLAGS:
        return True
    if normalized in _FALSY_FLAGS:
        return False
    return None


@dataclass(frozen=True)
class ChildEnv:
    """Immutable child-process environment built through typed :class:`EnvKey` overrides."""

    _values: tuple[tuple[str, str], ...]

    @classmethod
    def from_base(
        cls,
        base: Mapping[str, str] | None = None,
        *,
        values: Mapping[EnvKey, str] | None = None,
        remove: Iterable[EnvKey] = (),
    ) -> ChildEnv:
        env = dict(os.environ if base is None else base)
        for key, value in (values or {}).items():
            env[key.value] = value
        for key in remove:
            env.pop(key.value, None)
        return cls(tuple(sorted(env.items())))

    def with_set(self, key: EnvKey, value: str) -> ChildEnv:
        env = dict(self._values)
        env[key.value] = value
        return ChildEnv(tuple(sorted(env.items())))

    def with_removed(self, key: EnvKey) -> ChildEnv:
        env = dict(self._values)
        env.pop(key.value, None)
        return ChildEnv(tuple(sorted(env.items())))

    def get(self, key: EnvKey, default: str | None = None) -> str | None:
        for k, v in self._values:
            if k == key.value:
                return v
        return default

    def to_dict(self) -> dict[str, str]:
        return dict(self._values)


@dataclass(frozen=True)
class EnvSnapshot:
    """Immutable snapshot of process environment variables."""

    _entries: tuple[tuple[str, str], ...]

    @classmethod
    def capture(cls) -> EnvSnapshot:
        return cls(tuple(sorted(os.environ.items())))

    @classmethod
    def from_mapping(cls, mapping: Mapping[str, str]) -> EnvSnapshot:
        return cls(tuple(sorted((str(k), str(v)) for k, v in mapping.items())))

    def _lookup(self, key: EnvKey) -> str | None:
        for k, v in self._entries:
            if k == key.value:
                return v
        return None

    @overload
    def get(self, key: EnvKey) -> str | None: ...

    @overload
    def get(self, key: EnvKey, default: str) -> str: ...

    @overload
    def get(self, key: EnvKey, default: None) -> str | None: ...

    @overload
    def get(self, key: EnvKey, default: _T) -> str | _T: ...

    def get(self, key: EnvKey, default: object = None) -> object:
        value = self._lookup(key)
        return default if value is None else value

    def require(self, key: EnvKey) -> str:
        value = self._lookup(key)
        if value is None:
            raise KeyError(key.value)
        return value

    def is_set(self, key: EnvKey) -> bool:
        return self._lookup(key) is not None

    def flag_opt(self, key: EnvKey) -> bool | None:
        return parse_env_flag(self._lookup(key))

    def flag(self, key: EnvKey, *, default: bool = False) -> bool:
        parsed = self.flag_opt(key)
        return default if parsed is None else parsed

    def pick(self, keys: Iterable[EnvKey]) -> dict[str, str]:
        result: dict[str, str] = {}
        for key in keys:
            value = self._lookup(key)
            if value is not None:
                result[key.value] = value
        return result

    def to_dict(self) -> dict[str, str]:
        return dict(self._entries)

    def child_env(
        self,
        *,
        values: Mapping[EnvKey, str] | None = None,
        remove: Iterable[EnvKey] = (),
    ) -> ChildEnv:
        return ChildEnv.from_base(self.to_dict(), values=values, remove=remove)


@overload
def get(key: EnvKey) -> str | None: ...


@overload
def get(key: EnvKey, default: str) -> str: ...


@overload
def get(key: EnvKey, default: None) -> str | None: ...


@overload
def get(key: EnvKey, default: _T) -> str | _T: ...


def get(key: EnvKey, default: object = None) -> object:
    """Typed ``os.environ.get(key.value, default)``."""
    return os.environ.get(key.value, default)


def require(key: EnvKey) -> str:
    """Typed ``os.environ[key.value]``."""
    return os.environ[key.value]


def is_set(key: EnvKey) -> bool:
    """Typed ``key.value in os.environ``."""
    return key.value in os.environ


def env_flag(
    key: EnvKey,
    *,
    default: bool = False,
    env_snapshot: EnvSnapshot | None = None,
) -> bool:
    """Read a typed boolean environment variable using :func:`parse_env_flag`."""
    if env_snapshot is not None:
        return env_snapshot.flag(key, default=default)
    parsed = parse_env_flag(os.environ.get(key.value))
    return default if parsed is None else parsed


def snapshot() -> dict[str, str]:
    """Return a mutable copy of the current process environment."""
    return dict(os.environ)


def child_env(
    base: Mapping[str, str] | None = None,
    *,
    values: Mapping[EnvKey, str] | None = None,
    remove: Iterable[EnvKey] = (),
) -> dict[str, str]:
    """Build a child-process environment dict with typed overrides and removals."""
    return ChildEnv.from_base(base, values=values, remove=remove).to_dict()


__all__ = [
    "ChildEnv",
    "EnvKey",
    "EnvSnapshot",
    "child_env",
    "env_flag",
    "get",
    "is_set",
    "parse_env_flag",
    "require",
    "snapshot",
]
