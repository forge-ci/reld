"""Validate and replay the immutable Linux LLVM/Clang final-link corpus.

This is intentionally separate from :mod:`ci.benchmark_runner`: the published benchmark matrix
builds a small project on every supported platform, while this runner consumes one large,
precompiled Linux corpus.  Archive acquisition, extraction, native execution, and evidence
writing are outside every measured interval.  Only the final linker process is timed.

The repository does not contain a placeholder URL or digest.  Until a real corpus is published,
pass its lock with ``--lock`` and its local archive with ``--archive``.  A published lock may name
an immutable GitHub Release URL, in which case ``--archive`` is optional.
"""

from __future__ import annotations

import argparse
import json
import math
import platform
import shutil
import subprocess
import sys
import time
import urllib.parse
import urllib.request
from collections.abc import Callable, Mapping
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from enum import Enum
from pathlib import Path, PurePosixPath

_REPO_ROOT = Path(__file__).resolve().parents[1]
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

from ci import host_platform  # noqa: E402
from ci._env import child_env  # noqa: E402
from ci.benchmark_assets import extract_archive, sha256_file  # noqa: E402

LOCK_SCHEMA_VERSION = 1
OUTPUT_TOKEN = "{OUTPUT}"
CORPUS_TOKEN = "{CORPUS}"
TARGET_SECONDS = 30.0
IDENTITY_RUNS_PER_SIDE = 2
WARMUP_RUNS = 1
CHUNK = 1 << 20


class ReplayError(RuntimeError):
    """The corpus lock, artifact gate, native oracle, or replay failed."""


class ReplayStatus(Enum):
    PASSED = "passed"
    FAILED = "failed"


class ContenderRole(Enum):
    BASELINE = "baseline"
    CANDIDATE = "candidate"


@dataclass(frozen=True)
class SourceProvenance:
    repository: str
    tag: str
    tag_object: str
    peeled_commit: str


@dataclass(frozen=True)
class BuilderProvenance:
    image: str
    packages: tuple[str, ...]
    configure_argv: tuple[str, ...]
    build_argv: tuple[str, ...]
    toolchain: Mapping[str, str]


@dataclass(frozen=True)
class ArchiveSpec:
    sha256: str
    bytes: int
    url: str | None


@dataclass(frozen=True)
class LockedFile:
    path: str
    sha256: str
    bytes: int


@dataclass(frozen=True)
class ReplayContract:
    target_seconds: float
    warmup_runs: int
    identity_runs_per_side: int


@dataclass(frozen=True)
class NativeOracle:
    arguments: tuple[str, ...]
    exit_code: int
    stdout: bytes
    stderr: bytes


@dataclass(frozen=True)
class LinkRecipe:
    arguments: tuple[str, ...]
    cwd: str
    environment: dict[str, str]
    stdout: bytes
    stderr: bytes


@dataclass(frozen=True)
class IdentityFailure:
    status: str
    reason: str
    reference: str
    contender: str
    first_differing_offset: int
    sha256: dict[str, str]


@dataclass(frozen=True)
class IdentityGateResult:
    status: str
    sha256: dict[str, str]
    artifacts: list[str]


@dataclass(frozen=True)
class BinaryDigest:
    path: str
    sha256: str


@dataclass(frozen=True)
class RunnerMetadata:
    platform: str
    machine: str
    python: str


@dataclass(frozen=True)
class CorpusLock:
    schema_version: int
    platform: str
    source: SourceProvenance
    builder: BuilderProvenance
    archive: ArchiveSpec
    recipe: LinkRecipe
    response_files: tuple[str, ...]
    oracle: NativeOracle
    replay: ReplayContract
    files: tuple[LockedFile, ...]


def _require_mapping(value: object, name: str) -> Mapping[str, object]:
    if not isinstance(value, Mapping):
        raise ReplayError(f"{name} must be an object")
    return value


def _require_list(value: object, name: str) -> list[object]:
    if not isinstance(value, list):
        raise ReplayError(f"{name} must be an array")
    return value


def _require_string(value: object, name: str, *, allow_empty: bool = False) -> str:
    if not isinstance(value, str) or (not allow_empty and not value):
        suffix = " a string" if allow_empty else " a non-empty string"
        raise ReplayError(f"{name} must be{suffix}")
    return value


def _require_int(value: object, name: str, *, minimum: int = 0) -> int:
    if not isinstance(value, int) or isinstance(value, bool) or value < minimum:
        raise ReplayError(f"{name} must be an integer >= {minimum}")
    return value


def _require_sha256(value: object, name: str) -> str:
    digest = _require_string(value, name)
    if len(digest) != 64 or any(
        character not in "0123456789abcdef" for character in digest
    ):
        raise ReplayError(f"{name} must be a lowercase SHA-256 digest")
    return digest


def _require_git_oid(value: object, name: str) -> str:
    oid = _require_string(value, name)
    if len(oid) != 40 or any(character not in "0123456789abcdef" for character in oid):
        raise ReplayError(f"{name} must be a full lowercase 40-character Git object ID")
    return oid


def _safe_relative_path(value: object, name: str, *, allow_dot: bool = False) -> str:
    raw = _require_string(value, name)
    path = PurePosixPath(raw)
    if path.is_absolute() or ".." in path.parts or "\\" in raw:
        raise ReplayError(
            f"{name} must be a safe POSIX path relative to the corpus root"
        )
    if (raw == "." and not allow_dot) or (raw != "." and str(path) != raw):
        raise ReplayError(f"{name} must be a normalized POSIX relative path")
    return raw


def _require_string_map(value: object, name: str) -> dict[str, str]:
    mapping = _require_mapping(value, name)
    result: dict[str, str] = {}
    for key, item in mapping.items():
        if not isinstance(key, str) or not key:
            raise ReplayError(f"{name} keys must be non-empty strings")
        result[key] = _require_string(item, f"{name}.{key}", allow_empty=True)
    return result


def parse_lock(lock: Mapping[str, object]) -> CorpusLock:
    """Validate and parse the immutable-corpus lock into a frozen :class:`CorpusLock`."""
    if lock.get("schema_version") != LOCK_SCHEMA_VERSION:
        raise ReplayError(f"schema_version must be {LOCK_SCHEMA_VERSION}")
    if lock.get("platform") != "x86_64-unknown-linux-gnu":
        raise ReplayError("platform must be exactly 'x86_64-unknown-linux-gnu'")

    source_raw = _require_mapping(lock.get("source"), "source")
    source = SourceProvenance(
        repository=_require_string(source_raw.get("repository"), "source.repository"),
        tag=_require_string(source_raw.get("tag"), "source.tag"),
        tag_object=_require_git_oid(source_raw.get("tag_object"), "source.tag_object"),
        peeled_commit=_require_git_oid(
            source_raw.get("peeled_commit"), "source.peeled_commit"
        ),
    )

    builder_raw = _require_mapping(lock.get("builder"), "builder")
    image = _require_string(builder_raw.get("image"), "builder.image")
    image_digest = image.rsplit("@sha256:", 1)[1] if "@sha256:" in image else ""
    if len(image_digest) != 64 or any(
        character not in "0123456789abcdef" for character in image_digest
    ):
        raise ReplayError("builder.image must pin an image by @sha256 digest")
    packages_raw = _require_list(builder_raw.get("packages"), "builder.packages")
    if not packages_raw:
        raise ReplayError(
            "builder.packages must record at least one exact package version"
        )
    packages: list[str] = []
    for index, raw_package in enumerate(packages_raw):
        package = _require_string(raw_package, f"builder.packages[{index}]")
        if "=" not in package:
            raise ReplayError(
                f"builder.packages[{index}] must include an exact version with '='"
            )
        packages.append(package)
    configure_argv_raw = _require_list(
        builder_raw.get("configure_argv"), "builder.configure_argv"
    )
    if not configure_argv_raw:
        raise ReplayError("builder.configure_argv must not be empty")
    configure_argv = tuple(
        _require_string(value, f"builder.configure_argv[{index}]")
        for index, value in enumerate(configure_argv_raw)
    )
    build_argv_raw = _require_list(builder_raw.get("build_argv"), "builder.build_argv")
    if not build_argv_raw:
        raise ReplayError("builder.build_argv must not be empty")
    build_argv = tuple(
        _require_string(value, f"builder.build_argv[{index}]")
        for index, value in enumerate(build_argv_raw)
    )
    toolchain = _require_string_map(builder_raw.get("toolchain"), "builder.toolchain")
    if not toolchain:
        raise ReplayError(
            "builder.toolchain must record the exact compiler and linker versions"
        )
    builder = BuilderProvenance(
        image=image,
        packages=tuple(packages),
        configure_argv=configure_argv,
        build_argv=build_argv,
        toolchain=toolchain,
    )

    archive_raw = _require_mapping(lock.get("archive"), "archive")
    archive_sha256 = _require_sha256(archive_raw.get("sha256"), "archive.sha256")
    archive_bytes = _require_int(archive_raw.get("bytes"), "archive.bytes", minimum=1)
    url_raw = archive_raw.get("url")
    archive_url: str | None = None
    if url_raw is not None:
        archive_url = _require_string(url_raw, "archive.url")
        parsed = urllib.parse.urlparse(archive_url)
        if (
            parsed.scheme != "https"
            or parsed.netloc != "github.com"
            or "/releases/download/" not in parsed.path
        ):
            raise ReplayError(
                "archive.url must be an immutable HTTPS GitHub Release asset URL"
            )
    archive = ArchiveSpec(sha256=archive_sha256, bytes=archive_bytes, url=archive_url)

    link_raw = _require_mapping(lock.get("link"), "link")
    arguments_raw = _require_list(link_raw.get("arguments"), "link.arguments")
    if not arguments_raw:
        raise ReplayError(
            "link.arguments must contain the exact captured linker argument vector"
        )
    arguments = tuple(
        _require_string(argument, f"link.arguments[{index}]", allow_empty=True)
        for index, argument in enumerate(arguments_raw)
    )
    if "--no-fork" not in arguments:
        raise ReplayError(
            "link.arguments must include '--no-fork' for link-process-only timing"
        )
    if sum(argument.count(OUTPUT_TOKEN) for argument in arguments) != 1:
        raise ReplayError(f"link.arguments must contain {OUTPUT_TOKEN!r} exactly once")
    for argument in arguments:
        scrubbed = argument.replace(OUTPUT_TOKEN, "").replace(CORPUS_TOKEN, "")
        if "{" in scrubbed or "}" in scrubbed:
            raise ReplayError(
                f"link.arguments contains an unsupported template token: {argument!r}"
            )
    link_cwd = _safe_relative_path(link_raw.get("cwd"), "link.cwd", allow_dot=True)
    link_env = _require_string_map(link_raw.get("environment"), "link.environment")
    link_stdout = _require_string(
        link_raw.get("stdout_utf8"), "link.stdout_utf8", allow_empty=True
    )
    link_stderr = _require_string(
        link_raw.get("stderr_utf8"), "link.stderr_utf8", allow_empty=True
    )
    recipe = LinkRecipe(
        arguments=arguments,
        cwd=link_cwd,
        environment=link_env,
        stdout=link_stdout.encode("utf-8"),
        stderr=link_stderr.encode("utf-8"),
    )

    response_files_raw = _require_list(
        link_raw.get("response_files"), "link.response_files"
    )
    response_files = tuple(
        _safe_relative_path(path, f"link.response_files[{index}]")
        for index, path in enumerate(response_files_raw)
    )
    response_paths = set(response_files)
    if len(response_paths) != len(response_files):
        raise ReplayError("link.response_files contains a duplicate path")

    oracle_raw = _require_mapping(lock.get("oracle"), "oracle")
    oracle_arguments_raw = _require_list(
        oracle_raw.get("arguments"), "oracle.arguments"
    )
    if not oracle_arguments_raw:
        raise ReplayError("oracle.arguments must not be empty")
    oracle_arguments = tuple(
        _require_string(argument, f"oracle.arguments[{index}]", allow_empty=True)
        for index, argument in enumerate(oracle_arguments_raw)
    )
    if sum(argument.count(OUTPUT_TOKEN) for argument in oracle_arguments) != 1:
        raise ReplayError(
            f"oracle.arguments must contain {OUTPUT_TOKEN!r} exactly once"
        )
    for argument in oracle_arguments:
        scrubbed = argument.replace(OUTPUT_TOKEN, "").replace(CORPUS_TOKEN, "")
        if "{" in scrubbed or "}" in scrubbed:
            raise ReplayError(
                f"oracle.arguments contains an unsupported template token: {argument!r}"
            )
    oracle = NativeOracle(
        arguments=oracle_arguments,
        exit_code=_require_int(oracle_raw.get("exit_code"), "oracle.exit_code"),
        stdout=_require_string(
            oracle_raw.get("stdout_utf8"), "oracle.stdout_utf8", allow_empty=True
        ).encode("utf-8"),
        stderr=_require_string(
            oracle_raw.get("stderr_utf8"), "oracle.stderr_utf8", allow_empty=True
        ).encode("utf-8"),
    )

    replay_raw = _require_mapping(lock.get("replay"), "replay")
    if replay_raw.get("target_seconds") != TARGET_SECONDS:
        raise ReplayError(f"replay.target_seconds must be exactly {TARGET_SECONDS}")
    if replay_raw.get("warmup_runs") != WARMUP_RUNS:
        raise ReplayError(f"replay.warmup_runs must be exactly {WARMUP_RUNS}")
    if replay_raw.get("identity_runs_per_side") != IDENTITY_RUNS_PER_SIDE:
        raise ReplayError(
            f"replay.identity_runs_per_side must be exactly {IDENTITY_RUNS_PER_SIDE}"
        )
    replay_contract = ReplayContract(
        target_seconds=TARGET_SECONDS,
        warmup_runs=WARMUP_RUNS,
        identity_runs_per_side=IDENTITY_RUNS_PER_SIDE,
    )

    files_raw = _require_list(lock.get("files"), "files")
    if not files_raw:
        raise ReplayError("files must contain the complete input closure")
    file_paths: set[str] = set()
    locked_files: list[LockedFile] = []
    for index, raw_file in enumerate(files_raw):
        item = _require_mapping(raw_file, f"files[{index}]")
        path = _safe_relative_path(item.get("path"), f"files[{index}].path")
        if path in file_paths:
            raise ReplayError(f"files contains duplicate path {path!r}")
        file_paths.add(path)
        locked_files.append(
            LockedFile(
                path=path,
                sha256=_require_sha256(item.get("sha256"), f"files[{index}].sha256"),
                bytes=_require_int(item.get("bytes"), f"files[{index}].bytes"),
            )
        )
    missing_responses = sorted(response_paths - file_paths)
    if missing_responses:
        raise ReplayError(
            f"response files are absent from the input closure: {missing_responses}"
        )
    return CorpusLock(
        schema_version=LOCK_SCHEMA_VERSION,
        platform="x86_64-unknown-linux-gnu",
        source=source,
        builder=builder,
        archive=archive,
        recipe=recipe,
        response_files=response_files,
        oracle=oracle,
        replay=replay_contract,
        files=tuple(locked_files),
    )


def validate_lock(lock: Mapping[str, object]) -> None:
    """Validate the complete immutable-corpus contract without touching the network."""
    parse_lock(lock)


def load_lock(path: Path) -> dict[str, object]:
    if not path.is_file():
        raise ReplayError(
            f"corpus lock does not exist: {path}; pass --lock for a real captured corpus"
        )
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as error:
        raise ReplayError(f"unable to read corpus lock {path}: {error}") from error
    if not isinstance(raw, dict):
        raise ReplayError("lock must be an object")
    validate_lock(raw)
    return raw


def _download_archive(url: str, destination: Path) -> None:
    request = urllib.request.Request(
        url, headers={"User-Agent": "reld-clang-link-replay/1"}
    )
    try:
        with (
            urllib.request.urlopen(request) as response,
            destination.open("wb") as output,
        ):  # noqa: S310
            shutil.copyfileobj(response, output, length=CHUNK)
    except OSError as error:
        raise ReplayError(
            f"unable to download corpus archive {url}: {error}"
        ) from error


def acquire_archive(
    lock: Mapping[str, object], *, archive_override: Path | None, destination: Path
) -> Path:
    """Resolve a local override or immutable release URL, then verify size and SHA-256."""
    parsed = parse_lock(lock)
    archive = parsed.archive
    if archive_override is not None:
        source = archive_override.resolve()
        if not source.is_file():
            raise ReplayError(f"corpus archive does not exist: {source}")
    else:
        url = archive.url
        if not url:
            raise ReplayError(
                "corpus archive is not published in this lock; pass --archive with the locally "
                "built archive (the lock must still contain its real SHA-256 and byte size)"
            )
        destination.parent.mkdir(parents=True, exist_ok=True)
        _download_archive(url, destination)
        source = destination

    actual_bytes = source.stat().st_size
    if actual_bytes != archive.bytes:
        raise ReplayError(
            f"archive byte-size mismatch for {source}: expected {archive.bytes}, got {actual_bytes}"
        )
    actual_sha256 = sha256_file(source)
    if actual_sha256 != archive.sha256:
        raise ReplayError(
            f"archive SHA-256 mismatch for {source}: expected {archive.sha256}, "
            f"got {actual_sha256}"
        )
    return source


def verify_input_closure(lock: Mapping[str, object], corpus_root: Path) -> None:
    """Require every archived regular file, and no unrecorded file, to match the lock."""
    parsed = parse_lock(lock)
    expected = {item.path: item for item in parsed.files}
    actual: dict[str, Path] = {}
    for path in corpus_root.rglob("*"):
        if path.is_symlink():
            raise ReplayError(f"corpus input closure contains a symlink: {path}")
        if path.is_file():
            relative = path.relative_to(corpus_root).as_posix()
            actual[relative] = path
    missing = sorted(set(expected) - set(actual))
    extra = sorted(set(actual) - set(expected))
    if missing or extra:
        raise ReplayError(
            f"corpus input closure differs from lock: missing={missing}, extra={extra}"
        )
    for relative, item in expected.items():
        path = actual[relative]
        actual_bytes = path.stat().st_size
        if actual_bytes != item.bytes:
            raise ReplayError(
                f"input byte-size mismatch for {relative}: expected {item.bytes}, got {actual_bytes}"
            )
        actual_sha256 = sha256_file(path)
        if actual_sha256 != item.sha256:
            raise ReplayError(
                f"input SHA-256 mismatch for {relative}: expected {item.sha256}, "
                f"got {actual_sha256}"
            )


def extract_and_verify(
    lock: Mapping[str, object], archive: Path, corpus_root: Path
) -> None:
    if corpus_root.exists() and any(corpus_root.iterdir()):
        raise ReplayError(
            f"refusing to extract over non-empty corpus directory: {corpus_root}"
        )
    corpus_root.mkdir(parents=True, exist_ok=True)
    try:
        extract_archive(archive, corpus_root)
    except (OSError, subprocess.SubprocessError, SystemExit) as error:
        raise ReplayError(
            f"unable to extract corpus archive {archive}: {error}"
        ) from error
    verify_input_closure(lock, corpus_root)


def _expand(argument: str, *, corpus_root: Path, output: Path) -> str:
    return argument.replace(CORPUS_TOKEN, str(corpus_root)).replace(
        OUTPUT_TOKEN, str(output)
    )


def link_recipe(lock: Mapping[str, object]) -> LinkRecipe:
    return parse_lock(lock).recipe


def native_oracle(lock: Mapping[str, object]) -> NativeOracle:
    return parse_lock(lock).oracle


def _run_native_oracle(
    output: Path,
    *,
    oracle: NativeOracle,
    corpus_root: Path,
    cwd: Path,
    environment: Mapping[str, str],
) -> None:
    command = [
        _expand(argument, corpus_root=corpus_root, output=output)
        for argument in oracle.arguments
    ]
    try:
        completed = subprocess.run(
            command,
            cwd=cwd,
            env=child_env(environment),
            capture_output=True,
            check=False,
        )
    except OSError as error:
        raise ReplayError(
            f"unable to execute native oracle for {output}: {error}"
        ) from error
    if (
        completed.returncode != oracle.exit_code
        or completed.stdout != oracle.stdout
        or completed.stderr != oracle.stderr
    ):
        raise ReplayError(
            f"native oracle mismatch for {output}: expected exit/stdout/stderr "
            f"{oracle.exit_code}/{oracle.stdout!r}/{oracle.stderr!r}, got "
            f"{completed.returncode}/{completed.stdout!r}/{completed.stderr!r}"
        )


def _link_and_validate(
    linker: Path,
    output: Path,
    *,
    recipe: LinkRecipe,
    oracle: NativeOracle,
    corpus_root: Path,
    clock: Callable[[], float] = time.perf_counter,
) -> float:
    """Run one fixed final link and exact native oracle, timing only the linker subprocess."""
    output.unlink(missing_ok=True)
    cwd = corpus_root / recipe.cwd
    arguments = [
        _expand(argument, corpus_root=corpus_root, output=output)
        for argument in recipe.arguments
    ]
    command = [str(linker), *arguments]
    started = clock()
    try:
        completed = subprocess.run(
            command,
            cwd=cwd,
            env=child_env(recipe.environment),
            capture_output=True,
            check=False,
        )
    except OSError as error:
        raise ReplayError(f"unable to execute linker {linker}: {error}") from error
    elapsed = clock() - started
    if (
        completed.returncode != 0
        or completed.stdout != recipe.stdout
        or completed.stderr != recipe.stderr
    ):
        raise ReplayError(
            f"link failed exact exit/stdout/stderr validation for {linker}: "
            f"{completed.returncode}/{completed.stdout!r}/{completed.stderr!r}"
        )
    if not output.is_file() or output.stat().st_size == 0:
        raise ReplayError(f"linker produced no non-empty output: {output}")
    _run_native_oracle(
        output,
        oracle=oracle,
        corpus_root=corpus_root,
        cwd=cwd,
        environment=recipe.environment,
    )
    return elapsed


def first_differing_offset(left: Path, right: Path) -> int | None:
    """Return the first raw-byte difference, including the common-prefix EOF offset."""
    offset = 0
    with left.open("rb") as left_handle, right.open("rb") as right_handle:
        while True:
            left_chunk = left_handle.read(CHUNK)
            right_chunk = right_handle.read(CHUNK)
            common = min(len(left_chunk), len(right_chunk))
            for index in range(common):
                if left_chunk[index] != right_chunk[index]:
                    return offset + index
            if len(left_chunk) != len(right_chunk):
                return offset + common
            if not left_chunk:
                return None
            offset += len(left_chunk)


def _write_json(path: Path, value: Mapping[str, object]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps(value, indent=2, sort_keys=True) + "\n", encoding="utf-8"
    )


def _identity_gate(
    baseline: Path,
    candidate: Path,
    *,
    lock: Mapping[str, object],
    corpus_root: Path,
    output: Path,
    artifact_dir: Path,
) -> dict[str, object]:
    parsed = parse_lock(lock)
    recipe = parsed.recipe
    oracle = parsed.oracle
    artifacts: list[Path] = []
    artifact_dir.mkdir(parents=True, exist_ok=True)
    for role, linker in (
        (ContenderRole.BASELINE, baseline),
        (ContenderRole.CANDIDATE, candidate),
    ):
        for run in range(1, IDENTITY_RUNS_PER_SIDE + 1):
            _link_and_validate(
                linker,
                output,
                recipe=recipe,
                oracle=oracle,
                corpus_root=corpus_root,
            )
            retained = artifact_dir / f"{role.value}-{run}"
            shutil.copyfile(output, retained)
            artifacts.append(retained)

    reference = artifacts[0]
    hashes = {path.name: sha256_file(path) for path in artifacts}
    for contender in artifacts[1:]:
        difference = first_differing_offset(reference, contender)
        if difference is not None:
            failure = IdentityFailure(
                status=ReplayStatus.FAILED.value,
                reason="raw artifact mismatch",
                reference=str(reference),
                contender=str(contender),
                first_differing_offset=difference,
                sha256=hashes,
            )
            _write_json(artifact_dir / "identity-failure.json", asdict(failure))
            raise ReplayError(
                f"raw artifact mismatch at offset {difference}: {reference} vs {contender}; "
                f"all four artifacts and {artifact_dir / 'identity-failure.json'} were retained"
            )
    result = IdentityGateResult(
        status=ReplayStatus.PASSED.value,
        sha256=hashes,
        artifacts=[str(path) for path in artifacts],
    )
    return asdict(result)


def run_replay(
    lock: Mapping[str, object],
    *,
    baseline: Path,
    candidate: Path,
    corpus_root: Path,
    workdir: Path,
    report_path: Path,
    max_replays: int = 10_000,
) -> dict[str, object]:
    """Gate two baseline/two candidate outputs, then time ~30 seconds of candidate links."""
    parsed = parse_lock(lock)
    if not host_platform.is_linux():
        raise ReplayError("the immutable Clang corpus replay is Linux-only")
    for role, linker in (
        (ContenderRole.BASELINE, baseline),
        (ContenderRole.CANDIDATE, candidate),
    ):
        if not linker.is_file():
            raise ReplayError(f"{role.value} linker does not exist: {linker}")
    if max_replays < 1:
        raise ReplayError("max_replays must be positive")
    verify_input_closure(lock, corpus_root)

    output_dir = workdir / "output"
    output_dir.mkdir(parents=True, exist_ok=True)
    output = output_dir / "clang"
    identity = _identity_gate(
        baseline,
        candidate,
        lock=lock,
        corpus_root=corpus_root,
        output=output,
        artifact_dir=workdir / "identity-artifacts",
    )

    recipe = parsed.recipe
    oracle = parsed.oracle
    calibration_seconds = _link_and_validate(
        candidate,
        output,
        recipe=recipe,
        oracle=oracle,
        corpus_root=corpus_root,
    )
    if not math.isfinite(calibration_seconds) or calibration_seconds <= 0:
        raise ReplayError(f"invalid warmup calibration duration: {calibration_seconds}")
    replay_count = max(1, round(TARGET_SECONDS / calibration_seconds))
    if replay_count > max_replays:
        raise ReplayError(
            f"calibration requested {replay_count} replays, exceeding --max-replays={max_replays}"
        )

    samples: list[float] = []
    for _ in range(replay_count):
        samples.append(
            _link_and_validate(
                candidate,
                output,
                recipe=recipe,
                oracle=oracle,
                corpus_root=corpus_root,
            )
        )
    report: dict[str, object] = {
        "schema_version": 1,
        "status": ReplayStatus.PASSED.value,
        "timing_scope": "final linker subprocess only",
        "target_seconds": TARGET_SECONDS,
        "warmup_runs": WARMUP_RUNS,
        "calibration_seconds": calibration_seconds,
        "fixed_replay_count": replay_count,
        "sample_seconds": samples,
        "timed_total_seconds": sum(samples),
        "identity": identity,
        "baseline": asdict(
            BinaryDigest(path=str(baseline), sha256=sha256_file(baseline))
        ),
        "candidate": asdict(
            BinaryDigest(path=str(candidate), sha256=sha256_file(candidate))
        ),
        "corpus_archive_sha256": parsed.archive.sha256,
        "source": lock["source"],
        "builder": lock["builder"],
        "link_arguments": list(recipe.arguments),
        "link_environment": recipe.environment,
        "native_oracle_after_every_link": True,
        "runner": asdict(
            RunnerMetadata(
                platform=platform.platform(),
                machine=platform.machine(),
                python=sys.version,
            )
        ),
        "completed_at": datetime.now(timezone.utc).isoformat(),
    }
    _write_json(report_path, report)
    return report


def _cmd_validate(args: argparse.Namespace) -> int:
    lock = parse_lock(load_lock(args.lock))
    print(
        f"valid Clang corpus lock: {args.lock} "
        f"({len(lock.files)} files, archive {lock.archive.sha256})"
    )
    return 0


def _cmd_replay(args: argparse.Namespace) -> int:
    lock = load_lock(args.lock)
    parsed = parse_lock(lock)
    workdir = args.workdir.resolve()
    corpus_root = workdir / "corpus"
    archive_url = parsed.archive.url
    archive_name = (
        Path(urllib.parse.urlparse(archive_url).path).name
        if archive_url
        else "clang-link-corpus.tar.zst"
    )
    archive = acquire_archive(
        lock,
        archive_override=args.archive,
        destination=workdir / "download" / archive_name,
    )
    extract_and_verify(lock, archive, corpus_root)
    report = run_replay(
        lock,
        baseline=args.baseline.resolve(),
        candidate=args.candidate.resolve(),
        corpus_root=corpus_root,
        workdir=workdir,
        report_path=args.report.resolve(),
        max_replays=args.max_replays,
    )
    print(
        f"artifact gate passed; {report['fixed_replay_count']} link-only samples totaled "
        f"{report['timed_total_seconds']:.3f}s; evidence: {args.report}"
    )
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    subparsers = parser.add_subparsers(dest="command", required=True)

    validate = subparsers.add_parser("validate-lock")
    validate.add_argument("--lock", type=Path, required=True)
    validate.set_defaults(func=_cmd_validate)

    replay = subparsers.add_parser("replay")
    replay.add_argument("--lock", type=Path, required=True)
    replay.add_argument(
        "--archive",
        type=Path,
        help="local archive override; required while lock.archive.url is unpublished",
    )
    replay.add_argument("--baseline", type=Path, required=True)
    replay.add_argument("--candidate", type=Path, required=True)
    replay.add_argument("--workdir", type=Path, required=True)
    replay.add_argument("--report", type=Path, required=True)
    replay.add_argument("--max-replays", type=int, default=10_000)
    replay.set_defaults(func=_cmd_replay)

    args = parser.parse_args(argv)
    try:
        return args.func(args)
    except ReplayError as error:
        parser.exit(1, f"clang link replay failed: {error}\n")


if __name__ == "__main__":
    raise SystemExit(main())
