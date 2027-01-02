# pyright: strict
"""The steps of release.yml. Every subcommand is one step; see `--help`."""

from __future__ import annotations

import argparse
import hashlib
import shutil
import subprocess
import sys
import tarfile
import urllib.error
import urllib.request
import zipfile
from datetime import datetime, timezone
from pathlib import Path

from ci import apt_install
from ci._env import EnvKey
from ci._env import require as env_require
from ci.phase1_tools import Phase1Error, capture, run
from ci.release_manifest import PLATFORMS

STAGING = Path("staging")
LLVM_LD = Path("llvm-ld-coff")
DIST = Path("dist")
ASSETS = Path("release-assets")
EXTRACTED = Path("extracted")
MUSL = "x86_64-unknown-linux-musl"
NATIVE_VERSION = "(compatible with GNU linkers)"
IN_PROCESS = "in-process llvm-ld-coff"
FORMATS = {"windows": "PE32", "apple": "Mach-O"}
BINARIES = ("reld", "reld-link")


class ReleaseError(Phase1Error):
    """A release step found something that must not ship."""


def suffix(triple: str) -> str:
    return ".exe" if "windows" in triple else ""


def archive_name(version: str, triple: str) -> str:
    return f"reld-v{version}-{triple}.{'zip' if 'windows' in triple else 'tar.gz'}"


def require_unpublished(tag: str) -> None:
    """Fail if the release exists. Anything but a clear "no" is an error too."""
    repository = env_require(EnvKey.GITHUB_REPOSITORY)
    request = urllib.request.Request(
        f"https://api.github.com/repos/{repository}/releases/tags/{tag}",
        headers={"Authorization": f"Bearer {env_require(EnvKey.GH_TOKEN)}"},
    )
    try:
        with urllib.request.urlopen(request, timeout=30):
            pass
    except urllib.error.HTTPError as error:
        if error.code == 404:
            return
        raise
    raise ReleaseError(f"release {tag} already exists; bump the version")


def setup_musl(github_env: Path) -> None:
    """Install musl-gcc and make cc-rs compile C dependencies such as zstd with it."""
    apt_install.main(["musl-tools"])
    name = MUSL.replace("-", "_")
    with github_env.open("a", encoding="utf-8") as handle:
        handle.write(f"CC_{name}=musl-gcc\n")
        handle.write(f"CARGO_TARGET_{name.upper()}_LINKER=musl-gcc\n")


def build(triple: str, *, cross: bool) -> None:
    """Build both programs into `staging/`. Native builds are stripped here."""
    # Plain Cargo for the native targets: Soldr may choose another code generator
    # or linker, and that would change what ships.
    front = ["soldr", "build"] if cross else ["cargo", "build"]
    options = ["--package", "reld", "--bin", "reld", "--bin", "reld-link"]
    run([*front, *options, "--release", "--locked", "--target", triple])
    STAGING.mkdir(exist_ok=True)
    staged = [STAGING / f"{name}{suffix(triple)}" for name in BINARIES]
    for path in staged:
        shutil.copy2(Path("target", triple, "release", path.name), path)
    if not cross:
        run(["strip", *staged])
        return
    expected = next(text for system, text in FORMATS.items() if system in triple)
    if expected not in capture(["file", staged[0]]):
        raise ReleaseError(f"{staged[0]} is not a {expected} file")


def smoke_native(version: str, *, dry_run: bool) -> None:
    """A release must report its own version. A dry run may be built off the tag."""
    expected = "Reld " if dry_run else f"Reld {version} "
    output = capture([STAGING / "reld", "--version"])
    if not any(line.startswith(expected) for line in output.splitlines()):
        raise ReleaseError(f"reld --version does not start with {expected!r}")


def package(version: str, triple: str) -> None:
    command = [sys.executable, "ci/package_release.py", "--version", version]
    command += ["--triple", triple, f"--binary-ext={suffix(triple)}"]
    command += ["--input-dir", str(STAGING), "--output-dir", str(DIST)]
    run([*command, *(["--extra-dir", str(LLVM_LD)] if LLVM_LD.is_dir() else [])])


def unpack(version: str, triple: str) -> Path:
    """Unpack the finished archive. Return the folder inside it."""
    archive = DIST / archive_name(version, triple)
    if archive.suffix == ".zip":
        with zipfile.ZipFile(archive) as zipped:
            zipped.extractall(EXTRACTED)
    else:
        with tarfile.open(archive) as tar:
            tar.extractall(EXTRACTED, filter="data")
    return EXTRACTED / f"reld-v{version}-{triple}"


def require_bridge(program: Path) -> None:
    """The library next to the packaged program is found and used in-process."""
    output = capture([program, "--version"], values={EnvKey.RELD_LOG_ENGINE: "1"})
    for marker in ("LLD", IN_PROCESS):
        if marker not in output:
            raise ReleaseError(f"{program} --version does not mention {marker!r}")


def smoke_windows(version: str, triple: str, *, signed: bool) -> None:
    """Run the reld.exe of the archive that `publish` ships."""
    directory = unpack(version, triple)
    reld = directory / "reld.exe"
    # reld's own code answers this one. A plain --version goes to lld-link.
    own = capture([reld, "-flavor", "gnu", "--version"])
    if not own.startswith("Reld ") or NATIVE_VERSION not in own:
        raise ReleaseError("reld's own code did not answer -flavor gnu --version")
    require_bridge(reld)
    if signed:
        require_valid_signatures(directory)


def require_valid_signatures(directory: Path) -> None:
    """Windows' own verdict on the chain, timestamp and hash of every program."""
    files = sorted(
        path for path in directory.rglob("*") if path.suffix in {".exe", ".dll"}
    )
    if not files:
        raise ReleaseError(f"no Windows programs in {directory}")
    bad: list[str] = []
    for path in files:
        quoted = str(path).replace("'", "''")
        query = f"(Get-AuthenticodeSignature -LiteralPath '{quoted}').Status"
        status = capture(["pwsh", "-NoProfile", "-Command", query]).strip()
        if status != "Valid":
            bad.append(f"{path.name}: {status}")
    if bad:
        raise ReleaseError(f"no valid Authenticode signature: {'; '.join(bad)}")


def verify_assets(version: str) -> None:
    """Exactly one archive for every platform, and nothing else."""
    expected = {archive_name(version, triple) for triple in PLATFORMS}
    found = {path.name for path in ASSETS.iterdir()}
    print("\n".join(sorted(found)))
    if expected != found:
        missing, extra = sorted(expected - found), sorted(found - expected)
        raise ReleaseError(f"missing archives: {missing}; unexpected files: {extra}")


def write_checksums() -> None:
    """The format of `sha256sum`, sorted by file name."""
    lines = [
        f"{hashlib.sha256(path.read_bytes()).hexdigest()}  {path.name}\n"
        for path in sorted(ASSETS.iterdir())
    ]
    (ASSETS / "SHA256SUMS").write_text("".join(lines), encoding="utf-8")
    print("".join(lines))


def write_manifest(tag: str) -> None:
    now = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    command = [sys.executable, "ci/release_manifest.py", "release"]
    command += ["--repository", env_require(EnvKey.GITHUB_REPOSITORY), "--tag", tag]
    command += ["--published-at", now, "--assets-dir", str(ASSETS)]
    run([*command, "--output", str(ASSETS / "manifest.json")])


def publish(tag: str, version: str) -> None:
    assets = [str(path) for path in sorted(ASSETS.iterdir())]
    release = ["gh", "release"]
    exists = not subprocess.run([*release, "view", tag], capture_output=True).returncode
    if exists:
        run([*release, "upload", tag, *assets, "--clobber"])
    else:
        notes = (
            f"reld {version}\n\n"
            "See README.md ('Installing') for the asset naming/layout contract."
        )
        title = ["--title", f"reld {version}", "--notes", notes]
        run([*release, "create", tag, *assets, *title])
    flags = ["--latest", "--draft=false", "--prerelease=false"]
    run([*release, "edit", tag, *flags])


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    options = {
        "unpublished": ("--tag",),
        "musl": ("--github-env",),
        "build-native": ("--triple",),
        "build-cross": ("--triple",),
        "smoke-native": ("--version", "--dry-run"),
        "package": ("--version", "--triple"),
        "smoke-llvm-ld": ("--version", "--triple"),
        "smoke-windows": ("--version", "--triple", "--signed"),
        "verify-assets": ("--version",),
        "checksums": (),
        "manifest": ("--tag",),
        "publish": ("--tag", "--version"),
    }
    for name, required in options.items():
        command = commands.add_parser(name)
        for option in required:
            command.add_argument(option, required=True)
    return parser


def dispatch(args: argparse.Namespace) -> None:
    steps = {
        "unpublished": lambda: require_unpublished(args.tag),
        "musl": lambda: setup_musl(Path(args.github_env)),
        "build-native": lambda: build(args.triple, cross=False),
        "build-cross": lambda: build(args.triple, cross=True),
        # Anything but a plain "false" is a dry run, like in release_plan.py.
        "smoke-native": lambda: smoke_native(
            args.version, dry_run=args.dry_run != "false"
        ),
        "package": lambda: package(args.version, args.triple),
        "smoke-llvm-ld": lambda: require_bridge(
            unpack(args.version, args.triple) / "reld-link"
        ),
        # Anything but a plain "false" asks for signatures.
        "smoke-windows": lambda: smoke_windows(
            args.version, args.triple, signed=args.signed != "false"
        ),
        "verify-assets": lambda: verify_assets(args.version),
        "checksums": write_checksums,
        "manifest": lambda: write_manifest(args.tag),
        "publish": lambda: publish(args.tag, args.version),
    }
    steps[args.command]()


def main(argv: list[str] | None = None) -> int:
    try:
        dispatch(build_parser().parse_args(argv))
    except (Phase1Error, subprocess.CalledProcessError, OSError) as error:
        print(f"::error::{error}")
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
