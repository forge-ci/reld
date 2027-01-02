# pyright: strict
"""Build the allocator experiment's exact binaries, then measure or compare them.

* `archives`: write the two pinned source trees as tar files.
* `benchmark`: build the system-allocator baseline and the candidate, then run
  the correctness-gated timing in `ci/allocator_benchmark.py`.
* `profiles`: collect sampled and exact heap profiles. These runs are for
  diagnosis and are never timing evidence.
* `equivalence`: prove that every allocator mode links identical bytes.
"""

from __future__ import annotations

import argparse
import hashlib
import re
import shutil
import subprocess
import sys
import tempfile
from collections.abc import Mapping, Sequence
from contextlib import ExitStack
from dataclasses import dataclass
from pathlib import Path

from ci._env import child_env, snapshot
from ci.allocator_benchmark import PROFILER_ENV_VARS
from ci.allocator_source_cleanup import cleanup
from ci.source_pair import output, write_checksums

REPO_ROOT = Path(__file__).resolve().parents[1]
TIMEOUT = 3 * 60 * 60
TOOLCHAIN = "1.98.1"
FEATURES = "fork,plugins,zstd"
CLANG_VERSION = "Debian clang version 14.0.6"
PROFILING_FEATURE = re.compile(
    r'mimalloc-pprof feature "pprof"|mimalloc-pprof/(pprof|dhat)'
)
BUILD_ENV_VARS = (
    "RUSTFLAGS",
    "CARGO_ENCODED_RUSTFLAGS",
    "RUSTC",
    "RUSTC_WRAPPER",
    "RUSTC_WORKSPACE_WRAPPER",
    "CC",
    "CFLAGS",
    "CXX",
    "CXXFLAGS",
    "CARGO_BUILD_RUSTFLAGS",
    "CARGO_TARGET_DIR",
)
PROFILE_FEATURES = {
    "default": FEATURES,
    "pprof": f"{FEATURES},mimalloc-pprof-profile",
    "dhat": f"{FEATURES},mimalloc-pprof-dhat",
}
EXIT_ZERO = (
    ".global _start\n.text\n_start:\n  mov $60, %rax\n  xor %rdi, %rdi\n  syscall\n"
)


class PipelineError(RuntimeError):
    """The evidence would not be valid."""


@dataclass(frozen=True)
class Source:
    """One pinned commit, its tree, and the checksum of its tar archive."""

    name: str
    revision: str
    tree: str
    archive_sha256: str

    def write_archive(self, path: Path) -> None:
        tree = output(
            "git", "-C", str(REPO_ROOT), "rev-parse", f"{self.revision}^{{tree}}"
        )
        if tree.strip() != self.tree:
            raise PipelineError(
                f"{self.revision} has an unexpected tree: {tree.strip()}"
            )
        if not path.is_file():
            path.parent.mkdir(parents=True, exist_ok=True)
            arguments = ("archive", "--format=tar", f"--output={path}", self.revision)
            output("git", "-C", str(REPO_ROOT), *arguments)
        actual = hashlib.sha256(path.read_bytes()).hexdigest()
        if actual != self.archive_sha256:
            raise PipelineError(f"{path} has checksum {actual}")


CANDIDATE = Source(
    "source-e0868677",
    "e08686773514edf0b30a88e5950a6071d3caf373",
    "7162acc8005911d79aa85397a20a6744d27a09b8",
    "53ba911ffc1ffe65e806c47b066064cae76ab461d97a156b4a4e86fa37f3211f",
)
BASELINE = Source(
    "source-e2d6be5a",
    "e2d6be5ae31350862c562d24da01e2147cd5c125",
    "24bb072b12b3e2e49dfe8e729195f51bc5f8e93d",
    "e05a472ad5c2dcc4b3e3e2293c1332f255efd491bc256557c454b3c856fda640",
)


@dataclass(frozen=True)
class Toolchain:
    """The pinned compiler, run with nothing inherited from the caller."""

    cargo_bin: Path
    rustup_home: Path
    state: Path
    home: Path

    def environment(self) -> dict[str, str]:
        return {
            "PATH": f"{self.cargo_bin}:/usr/bin:/bin",
            "HOME": str(self.home),
            "CARGO_HOME": str(self.state / "cargo-home"),
            "RUSTUP_HOME": str(self.rustup_home),
            "RUSTUP_TOOLCHAIN": TOOLCHAIN,
            "CC": "/usr/bin/clang",
            "CXX": "/usr/bin/clang++",
            "SOURCE_DATE_EPOCH": "0",
        }

    def prepare(self) -> None:
        host = f"{TOOLCHAIN}-x86_64-unknown-linux-gnu"
        rustc = self.rustup_home / "toolchains" / host / "bin/rustc"
        if shutil.which("cargo") != str(self.cargo_bin / "cargo"):
            raise PipelineError(f"cargo on PATH is not {self.cargo_bin / 'cargo'}")
        if not rustc.is_file():
            raise PipelineError(f"{rustc} is missing")
        self.home.mkdir(parents=True, exist_ok=True)
        (self.state / "cargo-home").mkdir(parents=True, exist_ok=True)

    def run(self, *command: str, target_dir: Path | None = None) -> None:
        environment = self.environment()
        if target_dir is not None:
            environment["CARGO_TARGET_DIR"] = str(target_dir)
        print("+", *command, flush=True)
        subprocess.run(
            command,
            check=True,
            timeout=TIMEOUT,
            cwd=REPO_ROOT,
            env=child_env(environment),
        )

    def build(self, source: Path, target_dir: Path, features: str) -> Path:
        manifest = str(source / "Cargo.toml")
        command = ["cargo", "build", "--locked", "--release", "--no-default-features"]
        command += ["--features", features, "--manifest-path", manifest]
        self.run(*command, "-p", "reld", "--bin", "reld", target_dir=target_dir)
        return target_dir / "release" / "reld"


def reject_contamination(environment: Mapping[str, str], names: Sequence[str]) -> None:
    found = sorted(name for name in names if name in environment)
    if found:
        raise PipelineError(f"environment contamination: {', '.join(found)}")


def unpack(archive: Path, prefix: str, state: Path, cleanups: ExitStack) -> Path:
    """Unpack into a new folder whose name `allocator_source_cleanup` accepts."""
    state.mkdir(parents=True, exist_ok=True)
    while True:
        # mkdtemp can use `_`, which the cleanup's name check refuses.
        source = Path(tempfile.mkdtemp(prefix=f"{prefix}.", dir=state))
        if source.name.removeprefix(f"{prefix}.").isalnum():
            break
        source.rmdir()
    cleanups.callback(cleanup, [source])
    output("tar", "-xf", str(archive), "-C", str(source))
    return source


def require_clang() -> None:
    version = output("clang", "--version").splitlines()[0]
    if version != CLANG_VERSION:
        raise PipelineError(f"expected {CLANG_VERSION}, found {version}")


def write_archives(candidate: Path, baseline: Path, checksums: Path) -> None:
    CANDIDATE.write_archive(candidate)
    BASELINE.write_archive(baseline)
    checksums.parent.mkdir(parents=True, exist_ok=True)
    write_checksums([candidate, baseline], checksums)


def benchmark(
    toolchain: Toolchain,
    candidate: Path,
    baseline: Path,
    result: Path,
    extra: list[str],
) -> None:
    state = toolchain.state
    require_clang()
    CANDIDATE.write_archive(candidate)
    BASELINE.write_archive(baseline)
    inherited = snapshot()
    reject_contamination(inherited, [*PROFILER_ENV_VARS, *BUILD_ENV_VARS])
    toolchain.prepare()
    with ExitStack() as cleanups:
        baseline_source = unpack(baseline, f"baseline-{BASELINE.name}", state, cleanups)
        candidate_source = unpack(
            candidate, f"candidate-{CANDIDATE.name}", state, cleanups
        )
        for source, tree in (
            (baseline_source, BASELINE.tree),
            (candidate_source, CANDIDATE.tree),
        ):
            (source / ".reld-source-tree").write_text(f"{tree}\n", encoding="utf-8")
        old = toolchain.build(baseline_source, state / "baseline-target", FEATURES)
        new = toolchain.build(candidate_source, state / "candidate-target", FEATURES)
        proof = state / "candidate-feature-tree.txt"
        manifest = str(candidate_source / "Cargo.toml")
        command = ["cargo", "tree", "--locked", "--manifest-path", manifest]
        features = subprocess.run(
            [*command, "-p", "reld", "-e", "features"],
            check=True,
            stdout=subprocess.PIPE,
            text=True,
            timeout=TIMEOUT,
            env=child_env(toolchain.environment()),
        ).stdout
        proof.write_text(features, encoding="utf-8")
        if PROFILING_FEATURE.search(features):
            raise PipelineError("profiling feature present in authoritative candidate")
        workload = candidate_source / "ci/e2e/link-workload/Cargo.toml"
        arguments = {
            "--baseline": old,
            "--candidate": new,
            "--feature-proof": proof,
            "--source-revision": CANDIDATE.revision,
            "--source-tree": CANDIDATE.tree,
            "--source-archive": candidate,
            "--baseline-archive": baseline,
            "--manifest": workload,
            "--output": result,
        }
        flat = [str(part) for pair in arguments.items() for part in pair]
        toolchain.run("python3", "-m", "ci.allocator_benchmark", *flat, *extra)
    print(f"allocator benchmark evidence: {result}")


def profiles(toolchain: Toolchain, candidate: Path, result: Path) -> None:
    state = toolchain.state
    CANDIDATE.write_archive(candidate)
    toolchain.prepare()
    binaries = state / "bin"
    binaries.mkdir(parents=True, exist_ok=True)
    with ExitStack() as cleanups:
        source = unpack(candidate, CANDIDATE.name, state, cleanups)
        arguments: list[str] = []
        for mode, features in PROFILE_FEATURES.items():
            built = toolchain.build(source, state / "build", features)
            binary = binaries / f"reld-{mode}"
            shutil.copy2(built, binary)
            arguments += [f"--{mode}", str(binary)]
        workload = source / "ci/e2e/link-workload/Cargo.toml"
        arguments += ["--output", str(result), "--output-dir", str(state / "evidence")]
        arguments += ["--manifest", str(workload)]
        toolchain.run("python3", "-m", "ci.allocator_profile_runner", *arguments)
    print(f"diagnostic allocator profiles: {result}")


def require_same(first: Path, second: Path) -> None:
    if first.read_bytes() != second.read_bytes():
        raise PipelineError(f"{first.name} and {second.name} differ")


def equivalence(system: Path, target_dir: Path) -> None:
    """Link a tiny program twice with every allocator and compare the bytes."""
    if not system.is_file():
        raise PipelineError(f"no pre-change reld executable at {system}")
    environment = {
        name: value
        for name, value in snapshot().items()
        if name not in PROFILER_ENV_VARS
    }
    with tempfile.TemporaryDirectory(prefix="reld-allocator-equivalence-") as directory:
        work = Path(directory)
        source, program = work / "main.s", work / "main.o"
        source.write_text(EXIT_ZERO, encoding="utf-8")
        output("clang", "-c", str(source), "-o", str(program))
        linkers = {"system": Path(shutil.copy2(system, work / "reld-system"))}
        for mode, feature in (
            ("default", ""),
            ("pprof", "mimalloc-pprof-profile"),
            ("dhat", "mimalloc-pprof-dhat"),
        ):
            command = ["soldr", "cargo", "build", "--locked", "-p", "reld"]
            command += ["--bin", "reld", "--features", feature]
            subprocess.run(command, check=True, timeout=TIMEOUT, cwd=REPO_ROOT)
            built = target_dir / "debug" / "reld"
            linkers[mode] = Path(shutil.copy2(built, work / f"reld-{mode}"))

        def link(mode: str, name: str, item: Path) -> int:
            variables = {
                **environment,
                "RELD_DHAT_OUTPUT": str(work / f"{name}.dhat.json"),
            }
            command = [str(linkers[mode]), "-static", "-o", str(work / name), str(item)]
            return subprocess.run(
                command, check=False, timeout=TIMEOUT, env=child_env(variables)
            ).returncode

        results: list[Path] = []
        for mode in linkers:
            for run in (1, 2):
                name = f"{mode}-{run}"
                if link(mode, name, program) != 0:
                    raise PipelineError(f"{name} did not link")
                output(str(work / name))
                results.append(work / name)
        for other in results[1:]:
            require_same(results[0], other)
        write_checksums(results, work / "checksums")
        if link("dhat", "failed-link", work / "does-not-exist.o") == 0:
            raise PipelineError("a link with a missing input must fail")
        if not (work / "failed-link.dhat.json").stat().st_size:
            raise PipelineError("the failed link wrote no heap profile")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    for name in ("archives", "benchmark", "profiles"):
        command = commands.add_parser(name)
        command.add_argument("--source-archive", type=Path, required=True)
        if name != "profiles":
            command.add_argument("--baseline-archive", type=Path, required=True)
        if name == "archives":
            command.add_argument("--checksums", type=Path, required=True)
            continue
        command.add_argument("--output", type=Path, required=True)
        command.add_argument(
            "--cargo-bin", type=Path, default=Path("/usr/local/cargo/bin")
        )
        command.add_argument(
            "--rustup-home", type=Path, default=Path("/usr/local/rustup")
        )
    command = commands.add_parser("equivalence")
    command.add_argument("--system-baseline", type=Path, required=True)
    command.add_argument("--target-dir", type=Path, default=Path("/bosn/target"))
    args, extra = parser.parse_known_args(argv)
    if extra and args.command != "benchmark":
        parser.error(f"unknown arguments: {extra}")
    try:
        if args.command == "archives":
            write_archives(args.source_archive, args.baseline_archive, args.checksums)
            return 0
        if args.command == "equivalence":
            equivalence(args.system_baseline, args.target_dir)
            return 0
        toolchain = Toolchain(
            cargo_bin=args.cargo_bin,
            rustup_home=args.rustup_home,
            state=REPO_ROOT / "target" / f"allocator-{args.command}",
            home=Path(f"/tmp/reld-allocator-{args.command}-home"),
        )
        result = args.output.resolve()
        if args.command == "benchmark":
            archives = (args.source_archive, args.baseline_archive)
            benchmark(toolchain, *archives, result, extra)
        else:
            profiles(toolchain, args.source_archive, result)
    except (PipelineError, subprocess.SubprocessError, OSError) as error:
        print(f"::error::{error}")
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
