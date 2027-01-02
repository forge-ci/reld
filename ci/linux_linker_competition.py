"""Correctness-gated Linux ELF linker competition evidence.

This module deliberately has no third-party dependencies.  It consumes the checked Clang
corpus lock, provisions checked external-linker archives, establishes artifact identities, and
records interleaved direct-link wall/RSS samples in per-trial cgroup-v2 subtrees.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import random
import select
import shutil
import statistics
import subprocess
import sys
import tarfile
import threading
import time
import urllib.request
from collections.abc import Callable, Mapping, Sequence
from dataclasses import asdict, dataclass
from enum import Enum
from pathlib import Path
from typing import Protocol, TypedDict

_REPO_ROOT = Path(__file__).resolve().parents[1]
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

from ci import host_platform  # noqa: E402
from ci._env import EnvKey, EnvSnapshot, child_env, snapshot  # noqa: E402
from ci.benchmark_assets import sha256_file  # noqa: E402
from ci.clang_link_replay import (  # noqa: E402
    CORPUS_TOKEN,
    OUTPUT_TOKEN,
    ReplayError,
    acquire_archive,
    extract_and_verify,
    link_recipe,
    load_lock,
    native_oracle,
)

LOCK_SCHEMA_VERSION = 1


class ContenderId(Enum):
    BFD = "bfd"
    LLD = "lld"
    MOLD = "mold"
    WILD = "wild"
    BASELINE = "baseline"
    CANDIDATE = "candidate"


class MetricName(Enum):
    WALL_SECONDS = "wall_seconds"
    PEAK_RSS_KIB = "peak_rss_kib"


class RunPhase(Enum):
    WARMUP = "warmup"
    SAMPLE = "sample"


EXTERNAL_CONTENDERS = (
    ContenderId.BFD.value,
    ContenderId.LLD.value,
    ContenderId.MOLD.value,
    ContenderId.WILD.value,
)
CONTENDER_ORDER = (
    *EXTERNAL_CONTENDERS,
    ContenderId.BASELINE.value,
    ContenderId.CANDIDATE.value,
)
CONTENDER_LABELS = {
    ContenderId.BFD.value: "GNU bfd",
    ContenderId.LLD.value: "LLD",
    ContenderId.MOLD.value: "mold",
    ContenderId.WILD.value: "Wild",
    ContenderId.BASELINE.value: "reld baseline",
    ContenderId.CANDIDATE.value: "reld candidate",
}
RUNNER_ENV_KEYS = (
    EnvKey.BASELINE_SHA,
    EnvKey.CI,
    EnvKey.GITHUB_ACTIONS,
    EnvKey.GITHUB_RUN_ATTEMPT,
    EnvKey.GITHUB_RUN_ID,
    EnvKey.GITHUB_SHA,
    EnvKey.IMAGE_OS,
    EnvKey.IMAGE_VERSION,
    EnvKey.RUNNER_ARCH,
    EnvKey.RUNNER_ENVIRONMENT,
    EnvKey.RUNNER_OS,
)
RUNNER_ENV_ALLOWLIST = tuple(key.value for key in RUNNER_ENV_KEYS)
RECIPE_ENV_ALLOWLIST = frozenset(
    {"LANG", "LC_ALL", "LC_MESSAGES", "LC_NUMERIC", "PATH", "SOURCE_DATE_EPOCH", "TZ"}
)
WILLIAMS_ROWS = (
    (0, 1, 5, 2, 4, 3),
    (1, 2, 0, 3, 5, 4),
    (2, 3, 1, 4, 0, 5),
    (3, 4, 2, 5, 1, 0),
    (4, 5, 3, 0, 2, 1),
    (5, 0, 4, 1, 3, 2),
)
MIN_SAMPLES = 12
MIN_WARMUPS = 2
RSS_BACKEND = "cgroup-v2-proc-vmrss-sum"
WALL_CLOCK_BACKEND = "time.perf_counter"
BOOTSTRAP_ITERATIONS = 20_000
LAUNCHER_READY_TIMEOUT_SECONDS = 30
RSS_SELF_TEST_ALLOCATION_BYTES = 16 * 1024 * 1024
RSS_SELF_TEST_SLEEP_SECONDS = 1.0
RSS_SELF_TEST_LOWER_KIB = RSS_SELF_TEST_ALLOCATION_BYTES * 2 * 3 // (4 * 1024)
RSS_SELF_TEST_UPPER_KIB = RSS_SELF_TEST_ALLOCATION_BYTES * 2 // 1024 + 96 * 1024
_CGROUP_LAUNCHER = (
    "import os\n"
    "import sys\n"
    "with open(sys.argv[1], 'w', encoding='ascii') as cgroup_procs:\n"
    "    cgroup_procs.write(f'{os.getpid()}\\n')\n"
    "os.write(int(sys.argv[2]), b'R')\n"
    "os.close(int(sys.argv[2]))\n"
    "if os.read(int(sys.argv[3]), 1) != b'G':\n"
    "    raise SystemExit(125)\n"
    "os.close(int(sys.argv[3]))\n"
    "os.execvpe(sys.argv[4], sys.argv[4:], os.environ)\n"
)
_RSS_SELF_TEST_CHILD = (
    "import sys\n"
    "allocation = bytearray(int(sys.argv[1]))\n"
    "for index in range(0, len(allocation), 4096):\n"
    "    allocation[index] = 1\n"
    "import time\n"
    "time.sleep(float(sys.argv[2]))\n"
)
_RSS_SELF_TEST_PARENT = (
    "from pathlib import Path\n"
    "import os\n"
    "import subprocess\n"
    "import sys\n"
    "import time\n"
    "allocation = bytearray(int(sys.argv[1]))\n"
    "for index in range(0, len(allocation), 4096):\n"
    "    allocation[index] = 1\n"
    "child = subprocess.Popen([sys.executable, '-c', sys.argv[3], sys.argv[1], sys.argv[2]])\n"
    "Path(sys.argv[4]).write_text(f'{os.getpid()} {child.pid}\\n', encoding='ascii')\n"
    "time.sleep(float(sys.argv[2]))\n"
    "raise SystemExit(child.wait())\n"
)


class CompetitionError(RuntimeError):
    """A lock, correctness gate, cgroup collector, or statistics contract failed."""


@dataclass(frozen=True)
class ComparatorRecipe:
    remove_arguments: tuple[str, ...]
    extra_arguments: tuple[str, ...]


@dataclass(frozen=True)
class ComparatorEntry:
    url: str
    archive_sha256: str
    binary_path: str
    binary_sha256: str
    version_argv: tuple[str, ...]
    version_stdout: str
    version_stderr: str
    recipe: ComparatorRecipe


@dataclass(frozen=True)
class ComparatorLock:
    schema_version: int
    comparators: Mapping[str, ComparatorEntry]


@dataclass(frozen=True)
class MedianSummary:
    median: float
    median_absolute_deviation: float
    min: float
    max: float
    bootstrap_95_ci: list[float]


@dataclass(frozen=True)
class PairedMetricDelta:
    improvement_fraction: float
    bootstrap_95_ci: list[float]


@dataclass(frozen=True)
class SampleMetricBackend:
    wall_seconds: str
    peak_rss_kib: str


@dataclass(frozen=True)
class CompetitionSample:
    contender: str
    round: int
    position: int
    order: list[str]
    wall_seconds: float
    peak_rss_kib: float
    cgroup_memory_peak_bytes: int
    cgroup_cpu_usec: int
    metric_backend: SampleMetricBackend
    output_sha256: str


@dataclass(frozen=True)
class RssSelfTestResult:
    allocation_bytes_per_process: int
    peak_rss_kib: int
    lower_bound_kib: int
    upper_bound_kib: int


@dataclass(frozen=True)
class MountInfo:
    mount_point: str
    filesystem: str
    source: str
    mount_options: str
    super_options: str


@dataclass(frozen=True)
class ContenderIdentity:
    sha256: str
    artifacts: list[str]


class RecipeLike(Protocol):
    @property
    def arguments(self) -> Sequence[str]: ...

    @property
    def cwd(self) -> str: ...

    @property
    def environment(self) -> Mapping[str, str]: ...


class ContenderIdentityJson(TypedDict):
    sha256: str
    artifacts: list[str]


class IdentityGateJson(TypedDict):
    reld_identity: ContenderIdentityJson
    comparators: dict[str, ContenderIdentityJson]


class DesignMetadataJson(TypedDict):
    name: str
    contenders: int
    blocks: int


class WarmupEntryJson(TypedDict):
    round: int
    order: list[str]


class RoundEntryJson(TypedDict):
    round: int
    block: int
    order: list[str]


class RoundPlanJson(TypedDict):
    seed: int
    design: DesignMetadataJson
    warmups: list[WarmupEntryJson]
    rounds: list[RoundEntryJson]


class PairedMetricDeltaJson(TypedDict):
    improvement_fraction: float
    bootstrap_95_ci: list[float]


class HostUnameJson(TypedDict):
    sysname: str
    release: str
    version: str
    machine: str


class HostInfoJson(TypedDict):
    uname: HostUnameJson
    cpu_model: str | None
    cpu_count: int | None
    sched_affinity: list[int]
    cpuset_effective: str | None
    memtotal_kib: int | None
    loadavg: str
    pressure: dict[str, dict[str, dict[str, float | int]]]


class CommandRecordJson(TypedDict):
    argv: list[str]
    cwd: str
    environment: dict[str, str]


class CgroupInfoJson(TypedDict):
    path: str
    controllers: list[str]
    subtree_control: list[str]


class HostProvenanceJson(TypedDict):
    runner_image_env: dict[str, str]
    runtime: dict[str, str]
    host: HostInfoJson
    filesystems: dict[str, dict[str, str] | None]
    cgroup: CgroupInfoJson
    commands: dict[str, CommandRecordJson]


@dataclass(frozen=True)
class RoundEntry:
    round: int
    block: int
    order: tuple[str, ...]


@dataclass(frozen=True)
class WarmupEntry:
    round: int
    order: tuple[str, ...]


@dataclass(frozen=True)
class DesignMetadata:
    name: str
    contenders: int
    blocks: int


def _sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _require_sha256(value: object, field: str) -> str:
    if (
        not isinstance(value, str)
        or len(value) != 64
        or any(c not in "0123456789abcdef" for c in value)
    ):
        raise CompetitionError(f"{field} must be a lowercase SHA-256 digest")
    if value == "0" * 64:
        raise CompetitionError(f"{field} must not be an unpublished placeholder digest")
    return value


def _require_string(value: object, field: str, *, empty: bool = False) -> str:
    if not isinstance(value, str) or (not empty and not value):
        raise CompetitionError(
            f"{field} must be {'a string' if empty else 'a non-empty string'}"
        )
    return value


def parse_comparator_lock(lock: object) -> ComparatorLock:
    if (
        not isinstance(lock, Mapping)
        or lock.get("schema_version") != LOCK_SCHEMA_VERSION
    ):
        raise CompetitionError(f"schema_version must be {LOCK_SCHEMA_VERSION}")
    comparators = lock.get("comparators")
    if (
        not isinstance(comparators, Mapping)
        or tuple(comparators) != EXTERNAL_CONTENDERS
    ):
        raise CompetitionError(
            "comparators must contain exactly bfd, lld, mold, wild in fixed order"
        )
    parsed_entries: dict[str, ComparatorEntry] = {}
    for label, entry in comparators.items():
        if not isinstance(entry, Mapping):
            raise CompetitionError(f"comparators.{label} must be an object")
        url = _require_string(entry.get("url"), f"comparators.{label}.url")
        if (
            not url.startswith("https://")
            or "/releases/download/" not in url
            or "/latest/" in url
        ):
            raise CompetitionError(
                f"comparators.{label}.url must be an immutable release URL"
            )
        archive_sha256 = _require_sha256(
            entry.get("archive_sha256"), f"comparators.{label}.archive_sha256"
        )
        binary_path = _require_string(
            entry.get("binary_path"), f"comparators.{label}.binary_path"
        )
        if binary_path.startswith("/") or ".." in Path(binary_path).parts:
            raise CompetitionError(
                f"comparators.{label}.binary_path must be relative and safe"
            )
        binary_sha256 = _require_sha256(
            entry.get("binary_sha256"), f"comparators.{label}.binary_sha256"
        )
        argv = entry.get("version_argv")
        if (
            not isinstance(argv, list)
            or not argv
            or not all(isinstance(value, str) for value in argv)
        ):
            raise CompetitionError(
                f"comparators.{label}.version_argv must be a non-empty string array"
            )
        version_stdout = _require_string(
            entry.get("version_stdout"),
            f"comparators.{label}.version_stdout",
            empty=True,
        )
        version_stderr = _require_string(
            entry.get("version_stderr"),
            f"comparators.{label}.version_stderr",
            empty=True,
        )
        recipe = entry.get("recipe")
        if (
            not isinstance(recipe, Mapping)
            or recipe.get("remove_arguments") != ["--no-fork"]
            or recipe.get("extra_arguments") != []
        ):
            raise CompetitionError(
                f"comparators.{label}.recipe must be the exact default-fork recipe"
            )
        parsed_entries[str(label)] = ComparatorEntry(
            url=url,
            archive_sha256=archive_sha256,
            binary_path=binary_path,
            binary_sha256=binary_sha256,
            version_argv=tuple(argv),
            version_stdout=version_stdout,
            version_stderr=version_stderr,
            recipe=ComparatorRecipe(
                remove_arguments=("--no-fork",),
                extra_arguments=(),
            ),
        )
    return ComparatorLock(
        schema_version=LOCK_SCHEMA_VERSION,
        comparators=parsed_entries,
    )


def validate_comparator_lock(lock: object) -> dict[str, object]:
    parse_comparator_lock(lock)
    assert isinstance(lock, dict)
    return lock


def load_comparator_lock(path: Path) -> dict[str, object]:
    try:
        return validate_comparator_lock(json.loads(path.read_text(encoding="utf-8")))
    except (OSError, json.JSONDecodeError) as error:
        raise CompetitionError(
            f"unable to read comparator lock {path}: {error}"
        ) from error


def _download(url: str) -> bytes:
    request = urllib.request.Request(
        url, headers={"User-Agent": "reld-linux-linker-competition/1"}
    )
    with urllib.request.urlopen(request, timeout=120) as response:  # nosec B310: checked lock URL
        return response.read()


def _safe_extract(archive_path: Path, destination: Path) -> None:
    try:
        with tarfile.open(archive_path, "r:*") as archive:
            root = destination.resolve()
            for member in archive.getmembers():
                target = (root / member.name).resolve()
                if root != target and root not in target.parents:
                    raise CompetitionError(
                        f"unsafe comparator archive member: {member.name}"
                    )
            # Member paths above and the tarfile data filter make extraction intentionally safe.
            archive.extractall(destination, filter="data")
    except (tarfile.TarError, OSError) as error:
        raise CompetitionError(
            f"unable to extract comparator archive {archive_path}: {error}"
        ) from error


def provision_comparators(  # noqa: C901
    lock: Mapping[str, object],
    output_dir: Path,
    *,
    fetch: Callable[[str], bytes] = _download,
) -> dict[str, Path]:
    """Fetch each pinned archive, verify every byte, and expose a fixed label path."""
    parsed = parse_comparator_lock(lock)
    output_dir.mkdir(parents=True, exist_ok=True)
    result: dict[str, Path] = {}
    for label in EXTERNAL_CONTENDERS:
        entry = parsed.comparators[label]
        data = fetch(entry.url)
        actual = _sha256_bytes(data)
        if actual != entry.archive_sha256:
            raise CompetitionError(
                f"{label} archive SHA-256 mismatch: expected {entry.archive_sha256}, got {actual}"
            )
        archive = output_dir / f".{label}.{os.getpid()}.archive"
        staging = output_dir / f".{label}.{os.getpid()}.extract"
        destination = output_dir / label
        installed = False
        verified = False
        archive.write_bytes(data)
        try:
            if staging.exists():
                shutil.rmtree(staging)
            staging.mkdir()
            _safe_extract(archive, staging)
            source = (staging / entry.binary_path).resolve()
            if not source.is_file() or not source.is_relative_to(staging.resolve()):
                raise CompetitionError(
                    f"{label} archive lacks checked binary {entry.binary_path}"
                )
            if sha256_file(source) != entry.binary_sha256:
                raise CompetitionError(f"{label} binary SHA-256 mismatch")
            if destination.is_symlink() or destination.is_file():
                destination.unlink()
            elif destination.exists():
                shutil.rmtree(destination)
            os.replace(staging, destination)
            installed = True
            binary = destination / entry.binary_path
            completed = subprocess.run(
                [binary, *entry.version_argv], capture_output=True, check=False
            )
            if (
                completed.returncode
                or completed.stdout.decode("utf-8", "replace") != entry.version_stdout
                or completed.stderr.decode("utf-8", "replace") != entry.version_stderr
            ):
                raise CompetitionError(f"{label} exact version output mismatch")
            result[label] = binary
            verified = True
        finally:
            archive.unlink(missing_ok=True)
            if staging.exists():
                shutil.rmtree(staging)
            if installed and not verified:
                shutil.rmtree(destination)
    return result


def first_differing_offset(left: Path, right: Path) -> int | None:
    offset = 0
    with left.open("rb") as left_file, right.open("rb") as right_file:
        while True:
            a, b = left_file.read(1 << 20), right_file.read(1 << 20)
            for index, (one, two) in enumerate(zip(a, b)):
                if one != two:
                    return offset + index
            if len(a) != len(b):
                return offset + min(len(a), len(b))
            if not a:
                return None
            offset += len(a)


def identity_gate(
    contenders: dict[str, Path],
    *,
    link: Callable[[str, Path], None],
    native_oracle: Callable[[Path], bool],
    artifact_dir: Path,
    output_path: Path,
) -> IdentityGateJson:
    """Prove baseline/candidate equivalence and external self-determinism before timing."""
    if tuple(contenders) != CONTENDER_ORDER:
        raise CompetitionError(
            "identity contenders must use fixed bfd,lld,mold,wild,baseline,candidate order"
        )
    artifact_dir.mkdir(parents=True, exist_ok=True)
    artifacts: dict[str, list[Path]] = {}
    for label in (
        ContenderId.BASELINE.value,
        ContenderId.CANDIDATE.value,
        *EXTERNAL_CONTENDERS,
    ):
        paths: list[Path] = []
        for run in (1, 2):
            output_path.unlink(missing_ok=True)
            link(label, output_path)
            if (
                not output_path.is_file()
                or output_path.stat().st_size == 0
                or not native_oracle(output_path)
            ):
                raise CompetitionError(
                    f"{label} identity run {run} failed exact native oracle"
                )
            retained = artifact_dir / f"{label}-{run}"
            shutil.copyfile(output_path, retained)
            paths.append(retained)
        artifacts[label] = paths
    hashes = {
        label: [sha256_file(path) for path in paths]
        for label, paths in artifacts.items()
    }
    reference = artifacts[ContenderId.BASELINE.value][0]
    for label in (ContenderId.BASELINE.value, ContenderId.CANDIDATE.value):
        for path in artifacts[label]:
            difference = first_differing_offset(reference, path)
            if difference is not None:
                failure = {
                    "first_differing_offset": difference,
                    "sha256": hashes,
                    "reference": str(reference),
                    "contender": str(path),
                }
                (artifact_dir / "identity-failure.json").write_text(
                    json.dumps(failure, indent=2) + "\n", encoding="utf-8"
                )
                raise CompetitionError(
                    f"reld raw artifact mismatch at first differing offset {difference}"
                )
    external: dict[str, ContenderIdentityJson] = {}
    for label in EXTERNAL_CONTENDERS:
        if hashes[label][0] != hashes[label][1]:
            raise CompetitionError(f"{label} failed two-run self-determinism")
        ext_identity = ContenderIdentity(
            sha256=hashes[label][0],
            artifacts=[str(path) for path in artifacts[label]],
        )
        external[label] = {
            "sha256": ext_identity.sha256,
            "artifacts": ext_identity.artifacts,
        }
    reld_identity = ContenderIdentity(
        sha256=hashes[ContenderId.BASELINE.value][0],
        artifacts=[
            str(path)
            for label in (ContenderId.BASELINE.value, ContenderId.CANDIDATE.value)
            for path in artifacts[label]
        ],
    )
    return {
        "reld_identity": {
            "sha256": reld_identity.sha256,
            "artifacts": reld_identity.artifacts,
        },
        "comparators": external,
    }


def round_plan(*, samples: int, warmups: int, seed: int) -> RoundPlanJson:
    if warmups < MIN_WARMUPS:
        raise CompetitionError(f"at least two warmups are required (got {warmups})")
    if samples < MIN_SAMPLES or samples % len(CONTENDER_ORDER):
        raise CompetitionError(
            "measured rounds must be at least 12 and divisible by 6 for the Williams design"
        )
    rng = random.Random(seed)
    warmup_labels = list(CONTENDER_ORDER)
    rng.shuffle(warmup_labels)
    rounds: list[RoundEntry] = []
    for block in range(samples // len(CONTENDER_ORDER)):
        labels = list(CONTENDER_ORDER)
        rng.shuffle(labels)
        rows = list(WILLIAMS_ROWS)
        rng.shuffle(rows)
        for row in rows:
            rounds.append(
                RoundEntry(
                    round=len(rounds),
                    block=block,
                    order=tuple(labels[index] for index in row),
                )
            )
    design = DesignMetadata(
        name="seeded-even-n-williams",
        contenders=len(CONTENDER_ORDER),
        blocks=samples // len(CONTENDER_ORDER),
    )
    warmup_entries = [
        WarmupEntry(
            round=index,
            order=tuple(
                warmup_labels[index % len(warmup_labels) :]
                + warmup_labels[: index % len(warmup_labels)]
            ),
        )
        for index in range(warmups)
    ]
    return {
        "seed": seed,
        "design": {
            "name": design.name,
            "contenders": design.contenders,
            "blocks": design.blocks,
        },
        "warmups": [
            {"round": entry.round, "order": list(entry.order)}
            for entry in warmup_entries
        ],
        "rounds": [
            {"round": entry.round, "block": entry.block, "order": list(entry.order)}
            for entry in rounds
        ],
    }


def _bootstrap_median_ci(values: list[float], *, seed: int) -> list[float]:
    if not values:
        raise CompetitionError("bootstrap requires non-empty samples")
    rng = random.Random(seed)
    medians = []
    for _ in range(BOOTSTRAP_ITERATIONS):
        medians.append(statistics.median(rng.choices(values, k=len(values))))
    medians.sort()
    return [
        medians[int(BOOTSTRAP_ITERATIONS * 0.025)],
        medians[min(BOOTSTRAP_ITERATIONS - 1, int(BOOTSTRAP_ITERATIONS * 0.975))],
    ]


def _median_summary(values: list[float], *, seed: int) -> dict[str, object]:
    if not values:
        raise CompetitionError("cannot summarize empty measurements")
    median = statistics.median(values)
    summary = MedianSummary(
        median=median,
        median_absolute_deviation=statistics.median(
            abs(value - median) for value in values
        ),
        min=min(values),
        max=max(values),
        bootstrap_95_ci=_bootstrap_median_ci(values, seed=seed),
    )
    return asdict(summary)


def _stable_seed(*parts: str) -> int:
    return int.from_bytes(
        hashlib.sha256("\0".join(parts).encode("utf-8")).digest()[:8], "big"
    )


def _bootstrap_improvement(
    baseline: list[float], candidate: list[float], *, seed: int
) -> list[float]:
    if (
        len(baseline) != len(candidate)
        or not baseline
        or any(value <= 0 for value in baseline + candidate)
    ):
        raise CompetitionError(
            "paired bootstrap requires equal strictly positive samples"
        )
    rng = random.Random(seed)
    values = []
    for _ in range(BOOTSTRAP_ITERATIONS):
        picks = rng.choices(range(len(baseline)), k=len(baseline))
        values.append(
            1
            - statistics.median(candidate[index] for index in picks)
            / statistics.median(baseline[index] for index in picks)
        )
    values.sort()
    return [
        values[int(BOOTSTRAP_ITERATIONS * 0.025)],
        values[min(BOOTSTRAP_ITERATIONS - 1, int(BOOTSTRAP_ITERATIONS * 0.975))],
    ]


def _sample_metric_float(sample: Mapping[str, object], metric: MetricName) -> float:
    raw = sample.get(metric.value)
    if not isinstance(raw, (int, float)) or isinstance(raw, bool):
        raise CompetitionError(f"sample {metric.value} must be numeric")
    return float(raw)


def paired_comparison(
    baseline: Sequence[Mapping[str, object]],
    candidate: Sequence[Mapping[str, object]],
    *,
    seed: int,
) -> dict[str, PairedMetricDeltaJson]:
    base: dict[int, Mapping[str, object]] = {}
    cand: dict[int, Mapping[str, object]] = {}
    for sample in baseline:
        round_id = sample.get("round")
        if not isinstance(round_id, int) or isinstance(round_id, bool):
            raise CompetitionError("paired comparisons require integer round ids")
        base[round_id] = sample
    for sample in candidate:
        round_id = sample.get("round")
        if not isinstance(round_id, int) or isinstance(round_id, bool):
            raise CompetitionError("paired comparisons require integer round ids")
        cand[round_id] = sample
    if (
        set(base) != set(cand)
        or len(base) != len(baseline)
        or len(cand) != len(candidate)
    ):
        raise CompetitionError(
            "paired comparisons require the same round ids exactly once"
        )
    result: dict[str, PairedMetricDeltaJson] = {}
    for metric in (MetricName.WALL_SECONDS, MetricName.PEAK_RSS_KIB):
        baseline_values = [
            _sample_metric_float(base[round_id], metric) for round_id in sorted(base)
        ]
        candidate_values = [
            _sample_metric_float(cand[round_id], metric) for round_id in sorted(base)
        ]
        delta = PairedMetricDelta(
            improvement_fraction=1
            - statistics.median(candidate_values) / statistics.median(baseline_values),
            bootstrap_95_ci=_bootstrap_improvement(
                baseline_values, candidate_values, seed=seed
            ),
        )
        result[metric.value] = {
            "improvement_fraction": delta.improvement_fraction,
            "bootstrap_95_ci": delta.bootstrap_95_ci,
        }
    return result


def validate_sample(sample: object) -> dict[str, object]:
    if not isinstance(sample, dict):
        raise CompetitionError("sample must be an object")
    if sample.get("contender") not in CONTENDER_ORDER:
        raise CompetitionError("sample contender is invalid")
    if not isinstance(sample.get("round"), int) or not isinstance(
        sample.get("position"), int
    ):
        raise CompetitionError("sample round and position are required integers")
    order = sample.get("order")
    if (
        not isinstance(order, list)
        or len(order) != len(CONTENDER_ORDER)
        or set(order) != set(CONTENDER_ORDER)
    ):
        raise CompetitionError(
            "sample order must be an exact fixed-contender permutation"
        )
    if (
        sample["position"] < 0
        or sample["position"] >= len(CONTENDER_ORDER)
        or order[sample["position"]] != sample["contender"]
    ):
        raise CompetitionError("sample position must select its contender from order")
    for field in (
        MetricName.WALL_SECONDS.value,
        MetricName.PEAK_RSS_KIB.value,
        "cgroup_memory_peak_bytes",
        "cgroup_cpu_usec",
    ):
        if not isinstance(sample.get(field), (int, float)) or sample[field] <= 0:
            raise CompetitionError(f"sample {field} must be positive")
    backend = sample.get("metric_backend")
    if (
        not isinstance(backend, dict)
        or backend.get(MetricName.WALL_SECONDS.value) != WALL_CLOCK_BACKEND
        or backend.get(MetricName.PEAK_RSS_KIB.value) != RSS_BACKEND
    ):
        raise CompetitionError("sample must use validated whole-tree RSS backend")
    _require_sha256(sample.get("output_sha256"), "sample output_sha256")
    return sample


def _read_cpu_usec(path: Path) -> int:
    for line in (path / "cpu.stat").read_text(encoding="utf-8").splitlines():
        key, value = line.split()
        if key == "usage_usec":
            return int(value)
    raise CompetitionError("cgroup cpu.stat has no usage_usec")


def _read_vmrss_kib(pid: str) -> int:
    try:
        for line in (
            Path("/proc")
            .joinpath(pid, "status")
            .read_text(encoding="utf-8")
            .splitlines()
        ):
            if line.startswith("VmRSS:"):
                return int(line.split()[1])
    except (FileNotFoundError, ProcessLookupError):
        return 0
    return 0


def cgroup_launcher_command(
    cgroup: Path, ready_fd: int, go_fd: int, command: list[str]
) -> list[str]:
    """Use a fresh stdlib process to attach itself before execing the measured linker."""
    if not command:
        raise CompetitionError("cannot launch an empty linker command")
    return [
        sys.executable,
        "-c",
        _CGROUP_LAUNCHER,
        str(cgroup / "cgroup.procs"),
        str(ready_fd),
        str(go_fd),
        *command,
    ]


def _close_fd(descriptor: int | None) -> None:
    if descriptor is not None:
        try:
            os.close(descriptor)
        except OSError:
            pass


@dataclass
class CgroupLauncher:
    """A cgroup-attached process held before exec until measurement begins."""

    process: subprocess.Popen[bytes]
    go_fd: int | None

    @classmethod
    def start(
        cls, cgroup: Path, command: list[str], *, cwd: Path, environment: dict[str, str]
    ) -> CgroupLauncher:
        ready_read, ready_write = os.pipe()
        go_read, go_write = os.pipe()
        process: subprocess.Popen[bytes] | None = None
        try:
            process = subprocess.Popen(
                cgroup_launcher_command(cgroup, ready_write, go_read, command),
                cwd=cwd,
                env=child_env(environment),
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                pass_fds=(ready_write, go_read),
            )
        except OSError as error:
            raise CompetitionError(
                f"unable to launch cgroup handshake process: {error}"
            ) from error
        finally:
            _close_fd(ready_write)
            _close_fd(go_read)
        try:
            readable, _, _ = select.select(
                [ready_read], [], [], LAUNCHER_READY_TIMEOUT_SECONDS
            )
            if not readable:
                raise CompetitionError(
                    "cgroup launcher did not become ready before the measurement timeout"
                )
            ready = os.read(ready_read, 1)
            if ready != b"R":
                stdout, stderr = process.communicate()
                raise CompetitionError(
                    "cgroup launcher exited before readiness: "
                    f"returncode={process.returncode}, stdout={stdout!r}, stderr={stderr!r}"
                )
        except BaseException:
            _close_fd(go_write)
            if process.poll() is None:
                process.terminate()
            process.communicate()
            raise
        finally:
            _close_fd(ready_read)
        return cls(process, go_write)

    def release(self) -> None:
        if self.go_fd is None:
            raise CompetitionError("cgroup launcher was released more than once")
        go_fd, self.go_fd = self.go_fd, None
        try:
            os.write(go_fd, b"G")
        except OSError as error:
            raise CompetitionError(
                f"unable to release ready cgroup launcher: {error}"
            ) from error
        finally:
            _close_fd(go_fd)

    def terminate(self) -> None:
        _close_fd(self.go_fd)
        self.go_fd = None
        if self.process.poll() is None:
            self.process.terminate()
        self.process.communicate()


def _launcher_has_execed_target(
    launcher_pid: int,
    python_executable: Path,
    *,
    readlink: Callable[[str], str] = os.readlink,
) -> bool:
    try:
        executable = Path(readlink(f"/proc/{launcher_pid}/exe")).resolve()
    except OSError:
        return False
    return executable != python_executable.resolve()


@dataclass
class TargetRssSampler:
    """Exclude launcher startup RSS until its target exec is observed in procfs."""

    cgroup: Path
    launcher_pid: int
    python_executable: Path
    readlink: Callable[[str], str] = os.readlink
    tree_sampler: Callable[[Path], tuple[set[str], int]] | None = None
    target_exec_observed: bool = False
    target_pids: set[str] | None = None
    peak_rss_kib: int = 0

    def observe(self) -> None:
        if not self.target_exec_observed:
            self.target_exec_observed = _launcher_has_execed_target(
                self.launcher_pid, self.python_executable, readlink=self.readlink
            )
            if not self.target_exec_observed:
                return
        sampler = self.tree_sampler or _summed_vmrss_kib
        pids, summed_rss_kib = sampler(self.cgroup)
        if self.target_pids is None:
            self.target_pids = set()
        self.target_pids.update(pids)
        self.peak_rss_kib = max(self.peak_rss_kib, summed_rss_kib)


@dataclass
class TrialCgroup:
    path: Path

    @classmethod
    def create(cls, root: Path, label: str) -> TrialCgroup:
        if not root.is_dir() or not (root / "cgroup.controllers").is_file():
            raise CompetitionError("cgroup root is not a delegated cgroup-v2 directory")
        controllers = (root / "cgroup.controllers").read_text(encoding="utf-8").split()
        enabled = (root / "cgroup.subtree_control").read_text(encoding="utf-8").split()
        if (
            "memory" not in controllers
            or "cpu" not in controllers
            or "memory" not in enabled
            or "cpu" not in enabled
        ):
            raise CompetitionError(
                "cgroup root must delegate enabled memory and cpu controllers"
            )
        path = root / f"reld-link-{label}-{os.getpid()}-{time.time_ns()}"
        path.mkdir()
        for field in ("cgroup.procs", "memory.peak", "cpu.stat"):
            if not (path / field).exists():
                path.rmdir()
                raise CompetitionError(f"trial cgroup lacks {field}")
        (path / "memory.peak").write_text("0\n", encoding="utf-8")
        return cls(path)

    def close(self) -> None:
        if (self.path / "cgroup.procs").read_text(encoding="utf-8").strip():
            raise CompetitionError(
                f"trial cgroup still contains processes: {self.path}"
            )
        self.path.rmdir()

    def run(
        self, command: list[str], *, cwd: Path, environment: dict[str, str]
    ) -> tuple[subprocess.CompletedProcess[bytes], float, float, int, int]:
        stop = threading.Event()

        def sample() -> None:
            while not stop.is_set():
                sampler.observe()
                time.sleep(0.002)

        cpu_before = _read_cpu_usec(self.path)
        monitor = threading.Thread(target=sample, daemon=True)
        launcher = CgroupLauncher.start(
            self.path, command, cwd=cwd, environment=environment
        )
        sampler = TargetRssSampler(
            self.path, launcher.process.pid, Path(sys.executable)
        )
        try:
            monitor.start()
            # The launcher is cgroup-attached and blocked at this point; do not charge Python
            # startup or cgroup setup to the direct linker wall-clock transaction.
            started = time.perf_counter()
            launcher.release()
            stdout, stderr = launcher.process.communicate()
            elapsed = time.perf_counter() - started
        except BaseException:
            launcher.terminate()
            raise
        finally:
            stop.set()
            monitor.join()
        # One final sample catches a short process that ended before the monitor's first tick.
        sampler.observe()
        if not sampler.target_exec_observed:
            raise CompetitionError(
                "whole-tree RSS sampler did not observe target exec before trial exit"
            )
        if not sampler.target_pids or sampler.peak_rss_kib <= 0:
            raise CompetitionError(
                "whole-tree RSS sampler observed no resident target/descendant process"
            )
        completed = subprocess.CompletedProcess(
            command, launcher.process.returncode, stdout, stderr
        )
        return (
            completed,
            elapsed,
            float(sampler.peak_rss_kib),
            int((self.path / "memory.peak").read_text(encoding="utf-8")),
            _read_cpu_usec(self.path) - cpu_before,
        )


def _summed_vmrss_kib(cgroup: Path) -> tuple[set[str], int]:
    pids = set((cgroup / "cgroup.procs").read_text(encoding="utf-8").split())
    return pids, sum(_read_vmrss_kib(pid) for pid in pids)


def _validate_rss_probe(
    *, parent_pid: str, child_pid: str, observed_pids: set[str], peak_rss_kib: int
) -> None:
    if not {parent_pid, child_pid}.issubset(observed_pids):
        raise CompetitionError(
            "RSS self-test did not observe both parent and child in the trial cgroup"
        )
    if not RSS_SELF_TEST_LOWER_KIB <= peak_rss_kib <= RSS_SELF_TEST_UPPER_KIB:
        raise CompetitionError(
            "RSS self-test summed VmRSS outside the validated allocation range "
            f"[{RSS_SELF_TEST_LOWER_KIB}, {RSS_SELF_TEST_UPPER_KIB}] KiB: {peak_rss_kib} KiB"
        )


def validate_rss_measurement(cgroup_root: Path, workdir: Path) -> dict[str, int]:
    """Fail closed unless the live cgroup sampler sees both known-allocation processes."""
    pid_file = workdir / f"rss-self-test-{os.getpid()}-{time.time_ns()}.pids"
    trial = TrialCgroup.create(cgroup_root, "rss-self-test")
    launcher: CgroupLauncher | None = None
    try:
        command = [
            sys.executable,
            "-c",
            _RSS_SELF_TEST_PARENT,
            str(RSS_SELF_TEST_ALLOCATION_BYTES),
            str(RSS_SELF_TEST_SLEEP_SECONDS),
            _RSS_SELF_TEST_CHILD,
            str(pid_file),
        ]
        launcher = CgroupLauncher.start(
            trial.path, command, cwd=workdir, environment=snapshot()
        )
        launcher.release()
        deadline = time.monotonic() + LAUNCHER_READY_TIMEOUT_SECONDS
        while (
            not pid_file.is_file()
            and launcher.process.poll() is None
            and time.monotonic() < deadline
        ):
            time.sleep(0.002)
        if not pid_file.is_file():
            stdout, stderr = launcher.process.communicate()
            raise CompetitionError(
                f"RSS self-test did not publish parent/child PIDs: {stdout!r} {stderr!r}"
            )
        parent_pid, child_pid = pid_file.read_text(encoding="ascii").split()
        observed_pids: set[str] = set()
        peak_rss_kib = 0
        while launcher.process.poll() is None:
            pids, summed_rss_kib = _summed_vmrss_kib(trial.path)
            observed_pids.update(pids)
            peak_rss_kib = max(peak_rss_kib, summed_rss_kib)
            time.sleep(0.002)
        stdout, stderr = launcher.process.communicate()
        if launcher.process.returncode != 0 or stdout or stderr:
            raise CompetitionError(
                f"RSS self-test command failed: {stdout!r} {stderr!r}"
            )
        _validate_rss_probe(
            parent_pid=parent_pid,
            child_pid=child_pid,
            observed_pids=observed_pids,
            peak_rss_kib=peak_rss_kib,
        )
        return asdict(
            RssSelfTestResult(
                allocation_bytes_per_process=RSS_SELF_TEST_ALLOCATION_BYTES,
                peak_rss_kib=peak_rss_kib,
                lower_bound_kib=RSS_SELF_TEST_LOWER_KIB,
                upper_bound_kib=RSS_SELF_TEST_UPPER_KIB,
            )
        )
    finally:
        if launcher is not None and launcher.process.poll() is None:
            launcher.terminate()
        pid_file.unlink(missing_ok=True)
        trial.close()


def _expand(value: str, corpus: Path, output: Path) -> str:
    return value.replace(CORPUS_TOKEN, str(corpus)).replace(OUTPUT_TOKEN, str(output))


def _native_oracle(
    output: Path,
    lock: Mapping[str, object],
    corpus: Path,
    cwd: Path,
    environment: Mapping[str, str],
) -> bool:
    oracle = native_oracle(lock)
    completed = subprocess.run(
        [_expand(arg, corpus, output) for arg in oracle.arguments],
        cwd=cwd,
        env=child_env(environment),
        capture_output=True,
        check=False,
    )
    return (
        completed.returncode == oracle.exit_code
        and completed.stdout == oracle.stdout
        and completed.stderr == oracle.stderr
    )


def _direct_command(
    lock: Mapping[str, object], linker: Path, corpus: Path, output: Path
) -> tuple[list[str], Path, dict[str, str]]:
    recipe = link_recipe(lock)
    # The corpus's no-fork switch is a diagnostic-control flag. Competition measures default
    # product mode, so remove it for every contender and record the resulting argv.
    return _direct_command_from_recipe(recipe, linker, corpus, output)


@dataclass(frozen=True)
class WorkloadArchive:
    url: str | None
    sha256: str
    bytes: int


@dataclass(frozen=True)
class WorkloadSummary:
    id: str
    source_tag: str
    source_repository: str
    source_peeled_commit: str
    platform: str
    archive: WorkloadArchive


def workload_from_corpus_lock(lock: Mapping[str, object]) -> dict[str, object]:
    """Expose checked corpus provenance directly instead of making a renderer infer it."""
    source = lock["source"]
    archive = lock["archive"]
    if not isinstance(source, Mapping) or not isinstance(archive, Mapping):
        raise CompetitionError("corpus lock must contain source and archive objects")
    tag = str(source["tag"])
    raw_url = archive.get("url")
    raw_bytes = archive["bytes"]
    if not isinstance(raw_bytes, int) or isinstance(raw_bytes, bool):
        raise CompetitionError("corpus lock archive.bytes must be an integer")
    summary = WorkloadSummary(
        id=f"{tag}-clang-final-link",
        source_tag=tag,
        source_repository=str(source["repository"]),
        source_peeled_commit=str(source["peeled_commit"]),
        platform=str(lock["platform"]),
        archive=WorkloadArchive(
            url=str(raw_url) if isinstance(raw_url, str) else None,
            sha256=str(archive["sha256"]),
            bytes=raw_bytes,
        ),
    )
    return asdict(summary)


def _cpu_model(cpuinfo: str) -> str | None:
    for line in cpuinfo.splitlines():
        key, separator, value = line.partition(":")
        if separator and key.strip() in {"model name", "Hardware"}:
            return value.strip()
    return None


def _memtotal_kib(meminfo: str) -> int | None:
    for line in meminfo.splitlines():
        key, separator, value = line.partition(":")
        if key == "MemTotal" and separator:
            fields = value.split()
            if len(fields) >= 2 and fields[1] == "kB" and fields[0].isdigit():
                return int(fields[0])
    return None


def _pressure_snapshot(pressure: str) -> dict[str, dict[str, float | int]]:
    snapshot: dict[str, dict[str, float | int]] = {}
    for line in pressure.splitlines():
        fields = line.split()
        if not fields:
            continue
        values: dict[str, float | int] = {}
        for field in fields[1:]:
            key, separator, value = field.partition("=")
            if separator and key in {"avg10", "avg60", "avg300", "total"}:
                values[key] = int(value) if key == "total" else float(value)
        if fields[0] in {"some", "full"} and values:
            snapshot[fields[0]] = values
    return snapshot


def _mount_for_path(mountinfo: str, path: Path) -> dict[str, str] | None:
    resolved = str(path.resolve())
    matches: list[MountInfo] = []
    for line in mountinfo.splitlines():
        fields = line.split()
        if "-" not in fields:
            continue
        dash = fields.index("-")
        if len(fields) <= dash + 3 or len(fields) < 6:
            continue
        mount_point = fields[4].replace("\\040", " ")
        if resolved == mount_point or resolved.startswith(
            mount_point.rstrip("/") + "/"
        ):
            matches.append(
                MountInfo(
                    mount_point=mount_point,
                    filesystem=fields[dash + 1],
                    source=fields[dash + 2],
                    mount_options=fields[5],
                    super_options=fields[dash + 3],
                )
            )
    if not matches:
        return None
    best = max(matches, key=lambda match: len(match.mount_point))
    return asdict(best)


def _allowlisted_recipe_environment(environment: dict[str, str]) -> dict[str, str]:
    unexpected = set(environment) - RECIPE_ENV_ALLOWLIST
    if unexpected:
        raise CompetitionError(
            f"recipe environment includes non-allowlisted keys: {sorted(unexpected)}"
        )
    return {key: environment[key] for key in sorted(environment)}


def _optional_read(path: Path, read_text: Callable[[Path], str]) -> str | None:
    try:
        return read_text(path)
    except OSError:
        return None


def capture_host_provenance(
    *,
    corpus: Path,
    workdir: Path,
    cgroup_root: Path,
    output_path: Path,
    recipe: RecipeLike,
    contenders: dict[str, Path],
    read_text: Callable[[Path], str] = lambda path: path.read_text(encoding="utf-8"),
) -> HostProvenanceJson:
    """Capture bounded, non-secret runtime evidence immediately before measurement work."""
    uname = os.uname()
    try:
        affinity = sorted(os.sched_getaffinity(0))
    except (AttributeError, OSError):
        affinity = []
    mountinfo = read_text(Path("/proc/self/mountinfo"))
    commands: dict[str, CommandRecordJson] = {}
    for label in CONTENDER_ORDER:
        argv, cwd, environment = _direct_command_from_recipe(
            recipe, contenders[label], corpus, output_path
        )
        commands[label] = {
            "argv": argv,
            "cwd": str(cwd),
            "environment": _allowlisted_recipe_environment(environment),
        }
    env_snap = EnvSnapshot.capture()
    return {
        "runner_image_env": env_snap.pick(RUNNER_ENV_KEYS),
        "runtime": {
            "python_version": sys.version,
            "python_implementation": sys.implementation.name,
        },
        "host": {
            "uname": {
                "sysname": uname.sysname,
                "release": uname.release,
                "version": uname.version,
                "machine": uname.machine,
            },
            "cpu_model": _cpu_model(read_text(Path("/proc/cpuinfo"))),
            "cpu_count": os.cpu_count(),
            "sched_affinity": affinity,
            "cpuset_effective": (
                _optional_read(cgroup_root / "cpuset.cpus.effective", read_text) or ""
            ).strip()
            or None,
            "memtotal_kib": _memtotal_kib(read_text(Path("/proc/meminfo"))),
            "loadavg": read_text(Path("/proc/loadavg")).strip(),
            "pressure": {
                name: _pressure_snapshot(read_text(Path("/proc/pressure") / name))
                for name in ("cpu", "memory", "io")
            },
        },
        "filesystems": {
            "corpus": _mount_for_path(mountinfo, corpus),
            "workdir": _mount_for_path(mountinfo, workdir),
        },
        "cgroup": {
            "path": str(cgroup_root),
            "controllers": read_text(cgroup_root / "cgroup.controllers").split(),
            "subtree_control": read_text(
                cgroup_root / "cgroup.subtree_control"
            ).split(),
        },
        "commands": commands,
    }


def _direct_command_from_recipe(
    recipe: RecipeLike, linker: Path, corpus: Path, output: Path
) -> tuple[list[str], Path, dict[str, str]]:
    arguments = [
        _expand(arg, corpus, output) for arg in recipe.arguments if arg != "--no-fork"
    ]
    return [str(linker), *arguments], corpus / recipe.cwd, dict(recipe.environment)


def artifact_comparison_policy() -> dict[str, object]:
    """Declare the only artifact-equivalence reference without conflating performance peers."""
    return {
        "artifact_reference": ContenderId.BASELINE.value,
        "baseline": {
            "artifact_reference": True,
            "role": "exact pre-change reld artifact reference",
        },
        "wild": {
            "role": "external performance comparator only",
            "artifact_reference": False,
            "artifact_equivalence_claim": False,
            "disclaimer": (
                "Wild is an external performance comparator only. Exact pre-change reld baseline "
                "is the artifact reference; no Wild/reld equivalence claim is made because reld "
                "intentionally changed build-ID/output-layout policy in PR #76."
            ),
        },
    }


def build_report(
    *,
    contenders: dict[str, Path],
    raw_samples: Sequence[Mapping[str, object]],
    identity: Mapping[str, object],
    plan: Mapping[str, object],
    provenance: Mapping[str, object],
    workload: Mapping[str, object],
) -> dict[str, object]:
    """Build the renderer-facing schema from validated, correctness-gated trial evidence."""
    if tuple(contenders) != CONTENDER_ORDER:
        raise CompetitionError("contenders must use fixed competition order")
    validated_samples = [validate_sample(sample) for sample in raw_samples]
    samples_by_contender = {
        label: [sample for sample in validated_samples if sample["contender"] == label]
        for label in CONTENDER_ORDER
    }
    if any(not samples for samples in samples_by_contender.values()):
        raise CompetitionError("every contender needs measured raw samples")
    contender_entries: dict[str, dict[str, object]] = {}
    for label in CONTENDER_ORDER:
        samples = samples_by_contender[label]
        contender_entries[label] = {
            "label": CONTENDER_LABELS[label],
            "path": str(contenders[label]),
            "sha256": sha256_file(contenders[label]),
            "summaries": {
                metric.value: _median_summary(
                    [_sample_metric_float(sample, metric) for sample in samples],
                    seed=_stable_seed("summary", label, metric.value),
                )
                for metric in (MetricName.WALL_SECONDS, MetricName.PEAK_RSS_KIB)
            },
        }
    candidate_samples = samples_by_contender[ContenderId.CANDIDATE.value]
    comparisons = [
        {
            "reference": label,
            "candidate": ContenderId.CANDIDATE.value,
            "metrics": paired_comparison(
                samples_by_contender[label],
                candidate_samples,
                seed=_stable_seed("comparison", label, ContenderId.CANDIDATE.value),
            ),
        }
        for label in (*EXTERNAL_CONTENDERS, ContenderId.BASELINE.value)
    ]
    policy = artifact_comparison_policy()
    return {
        "schema_version": 2,
        "contender_order": list(CONTENDER_ORDER),
        "contenders": contender_entries,
        "comparisons": comparisons,
        "raw_samples": validated_samples,
        "workload": dict(workload),
        "artifact_comparison_policy": policy,
        "identity": dict(identity),
        "provenance": {**provenance, "artifact_comparison_policy": policy},
        "metric_scope": {
            MetricName.WALL_SECONDS.value: "direct linker transaction, default fork mode",
            MetricName.PEAK_RSS_KIB.value: "maximum summed VmRSS of target/descendant PIDs after observed launcher exec in a unique cgroup-v2 trial; validated by parent+child allocation preflight",
            "cgroup_memory_peak_bytes": "diagnostic; not labelled RSS",
            "cgroup_cpu_usec": "whole-tree cgroup-v2 CPU diagnostic",
        },
        "plan": dict(plan),
    }


def _atomic_write(path: Path, content: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(f".{path.name}.{os.getpid()}.{time.time_ns()}.tmp")
    try:
        with temporary.open("w", encoding="utf-8") as handle:
            handle.write(content)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, path)
    except BaseException:
        temporary.unlink(missing_ok=True)
        raise


def write_evidence(report: Mapping[str, object], report_path: Path) -> None:
    """Write renderer report and uploaded evidence sidecars without partial JSON files."""
    raw_samples = report.get("raw_samples")
    provenance = report.get("provenance")
    if not isinstance(raw_samples, list) or not isinstance(provenance, dict):
        raise CompetitionError("report lacks raw_samples or provenance evidence")
    _atomic_write(
        report_path.with_name("raw-samples.jsonl"),
        "".join(
            json.dumps(sample, sort_keys=True, separators=(",", ":")) + "\n"
            for sample in raw_samples
        ),
    )
    _atomic_write(
        report_path.with_name("provenance.json"),
        json.dumps(provenance, indent=2, sort_keys=True) + "\n",
    )
    _atomic_write(report_path, json.dumps(report, indent=2, sort_keys=True) + "\n")


def run_replay(args: argparse.Namespace) -> dict[str, object]:  # noqa: C901
    if not host_platform.is_linux():
        raise CompetitionError("Linux competitive replay is Linux-only")
    if (
        args.samples < MIN_SAMPLES
        or args.samples % len(CONTENDER_ORDER)
        or args.warmups < MIN_WARMUPS
    ):
        round_plan(samples=args.samples, warmups=args.warmups, seed=103)
    corpus_lock = load_lock(args.corpus_lock)
    comparator_lock = load_comparator_lock(args.comparator_lock)
    workdir = args.workdir.resolve()
    workdir.mkdir(parents=True, exist_ok=True)
    rss_self_test = validate_rss_measurement(args.cgroup_root.resolve(), workdir)
    archive = acquire_archive(
        corpus_lock, archive_override=None, destination=workdir / "corpus.tar.zst"
    )
    corpus = workdir / "corpus"
    extract_and_verify(corpus_lock, archive, corpus)
    external = provision_comparators(comparator_lock, args.comparators_dir.resolve())
    contenders = {
        **external,
        ContenderId.BASELINE.value: args.baseline.resolve(),
        ContenderId.CANDIDATE.value: args.candidate.resolve(),
    }
    if tuple(contenders) != CONTENDER_ORDER or any(
        not value.is_file() for value in contenders.values()
    ):
        raise CompetitionError("all fixed contender executables must exist")
    recipe = link_recipe(corpus_lock)
    environment = dict(recipe.environment)
    cwd = corpus / recipe.cwd
    operation_output = workdir / "link-output"
    host_provenance = capture_host_provenance(
        corpus=corpus,
        workdir=workdir,
        cgroup_root=args.cgroup_root.resolve(),
        output_path=operation_output,
        recipe=recipe,
        contenders=contenders,
    )

    def link(label: str, output: Path) -> None:
        command, _, env = _direct_command(
            corpus_lock, contenders[label], corpus, output
        )
        completed = subprocess.run(
            command, cwd=cwd, env=child_env(env), capture_output=True, check=False
        )
        if (
            completed.returncode != 0
            or completed.stdout != recipe.stdout
            or completed.stderr != recipe.stderr
        ):
            raise CompetitionError(f"{label} link failed exact link-output oracle")

    identity = identity_gate(
        contenders,
        link=link,
        native_oracle=lambda output: _native_oracle(
            output, corpus_lock, corpus, cwd, environment
        ),
        artifact_dir=workdir / "identity-artifacts",
        output_path=operation_output,
    )
    plan = round_plan(samples=args.samples, warmups=args.warmups, seed=103)
    reld_id = identity["reld_identity"]
    comp_ids = identity["comparators"]
    assert isinstance(reld_id, dict) and isinstance(comp_ids, dict)
    expected_hashes: dict[str, str] = {}
    for label in CONTENDER_ORDER:
        if label in {ContenderId.BASELINE.value, ContenderId.CANDIDATE.value}:
            expected_hashes[label] = str(reld_id["sha256"])
        else:
            expected_hashes[label] = str(comp_ids[label]["sha256"])
    samples: list[dict[str, object]] = []
    warmups_rows = plan["warmups"]
    sample_rows = plan["rounds"]
    assert isinstance(warmups_rows, list) and isinstance(sample_rows, list)
    for phase, rows in (
        (RunPhase.WARMUP, warmups_rows),
        (RunPhase.SAMPLE, sample_rows),
    ):
        for row in rows:
            assert isinstance(row, dict)
            row_round = int(row["round"])
            row_order = [str(item) for item in row["order"]]
            for position, label in enumerate(row_order):
                output = operation_output
                output.unlink(missing_ok=True)
                trial = TrialCgroup.create(
                    args.cgroup_root.resolve(), f"{phase.value}-{row_round}-{label}"
                )
                try:
                    command, command_cwd, command_env = _direct_command(
                        corpus_lock, contenders[label], corpus, output
                    )
                    completed, wall, rss, memory_peak, cpu = trial.run(
                        command, cwd=command_cwd, environment=command_env
                    )
                    if (
                        completed.returncode
                        or completed.stdout != recipe.stdout
                        or completed.stderr != recipe.stderr
                    ):
                        raise CompetitionError(
                            f"{label} timed link failed exact link-output oracle"
                        )
                    actual_hash = sha256_file(output)
                    if actual_hash != expected_hashes[label] or not _native_oracle(
                        output, corpus_lock, corpus, cwd, environment
                    ):
                        raise CompetitionError(
                            f"{label} timed output failed identity/native oracle"
                        )
                    if phase is RunPhase.SAMPLE:
                        sample = asdict(
                            CompetitionSample(
                                contender=label,
                                round=row_round,
                                position=position,
                                order=row_order,
                                wall_seconds=wall,
                                peak_rss_kib=rss,
                                cgroup_memory_peak_bytes=memory_peak,
                                cgroup_cpu_usec=cpu,
                                metric_backend=SampleMetricBackend(
                                    wall_seconds=WALL_CLOCK_BACKEND,
                                    peak_rss_kib=RSS_BACKEND,
                                ),
                                output_sha256=actual_hash,
                            )
                        )
                        validate_sample(sample)
                        samples.append(sample)
                finally:
                    output.unlink(missing_ok=True)
                    trial.close()
    return build_report(
        contenders=contenders,
        raw_samples=samples,
        identity=identity,
        plan=plan,
        provenance={
            "corpus_lock": {
                "path": str(args.corpus_lock.resolve()),
                "sha256": sha256_file(args.corpus_lock),
            },
            "comparator_lock": {
                "path": str(args.comparator_lock.resolve()),
                "sha256": sha256_file(args.comparator_lock),
            },
            "execution": {
                "removed_recipe_arguments": ["--no-fork"],
                "effective_output_path": str(operation_output),
                "metric_backends": {
                    "wall_seconds": WALL_CLOCK_BACKEND,
                    "peak_rss_kib": RSS_BACKEND,
                },
                "cgroup_root": str(args.cgroup_root.resolve()),
                "rss_self_test": rss_self_test,
            },
            "host": host_provenance,
        },
        workload=workload_from_corpus_lock(corpus_lock),
    )


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="ci.linux_linker_competition")
    commands = parser.add_subparsers(dest="command", required=True)
    validate = commands.add_parser("validate-lock")
    validate.add_argument("--lock", type=Path, required=True)
    provision = commands.add_parser("provision")
    provision.add_argument("--lock", type=Path, required=True)
    provision.add_argument("--output-dir", type=Path, required=True)
    self_test = commands.add_parser("self-test")
    self_test.add_argument("--cgroup-root", type=Path, required=True)
    self_test.add_argument("--workdir", type=Path, required=True)
    replay = commands.add_parser("replay")
    replay.add_argument("--corpus-lock", type=Path, required=True)
    replay.add_argument("--comparator-lock", type=Path, required=True)
    replay.add_argument("--baseline", type=Path, required=True)
    replay.add_argument("--candidate", type=Path, required=True)
    replay.add_argument("--comparators-dir", type=Path, required=True)
    replay.add_argument("--cgroup-root", type=Path, required=True)
    replay.add_argument("--workdir", type=Path, required=True)
    replay.add_argument("--report", type=Path, required=True)
    replay.add_argument("--samples", type=int, default=MIN_SAMPLES)
    replay.add_argument("--warmups", type=int, default=MIN_WARMUPS)
    args = parser.parse_args(argv)
    try:
        if args.command == "validate-lock":
            validate_comparator_lock(load_comparator_lock(args.lock))
            return 0
        if args.command == "provision":
            provision_comparators(load_comparator_lock(args.lock), args.output_dir)
            return 0
        if args.command == "self-test":
            args.workdir.mkdir(parents=True, exist_ok=True)
            print(
                json.dumps(
                    validate_rss_measurement(
                        args.cgroup_root.resolve(), args.workdir.resolve()
                    ),
                    sort_keys=True,
                )
            )
            return 0
        report = run_replay(args)
        write_evidence(report, args.report)
        return 0
    except (
        CompetitionError,
        ReplayError,
        OSError,
        subprocess.SubprocessError,
    ) as error:
        parser.exit(1, f"linux linker competition failed: {error}\n")


if __name__ == "__main__":
    raise SystemExit(main())
