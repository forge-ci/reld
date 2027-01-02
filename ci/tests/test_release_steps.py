"""Tests for the scripts behind release.yml and linker-artifacts.yml."""

from __future__ import annotations

import sys
import urllib.error
from email.message import Message
from pathlib import Path

import pytest

from ci import host_platform, linker_artifacts, release_steps
from ci.phase1_tools import Phase1Error
from ci.release_manifest import PLATFORMS
from ci.release_steps import ReleaseError

LINUX = "x86_64-unknown-linux-gnu"
WINDOWS = "x86_64-pc-windows-msvc"


@pytest.fixture(autouse=True)
def workdir(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.chdir(tmp_path)
    return tmp_path


@pytest.mark.parametrize("code", [404, 500, None])
def test_only_a_clear_no_allows_publishing(
    monkeypatch: pytest.MonkeyPatch, code: int | None
) -> None:
    def urlopen(request, timeout):
        assert request.full_url.endswith("/repos/o/r/releases/tags/v1")
        if code is None:
            return open(__file__, encoding="utf-8")
        raise urllib.error.HTTPError(request.full_url, code, "", Message(), None)

    monkeypatch.setenv("GITHUB_REPOSITORY", "o/r")
    monkeypatch.setenv("GH_TOKEN", "t")
    monkeypatch.setattr(release_steps.urllib.request, "urlopen", urlopen)
    command = ["unpublished", "--tag", "v1"]
    assert release_steps.main(command) == (0 if code == 404 else 1)


@pytest.mark.parametrize(
    ("triple", "cross", "front", "names"),
    [
        (LINUX, False, ["cargo", "build"], ["reld", "reld-link"]),
        (WINDOWS, True, ["soldr", "build"], ["reld.exe", "reld-link.exe"]),
    ],
)
def test_build_stages_both_programs(
    monkeypatch: pytest.MonkeyPatch,
    workdir: Path,
    triple: str,
    cross: bool,
    front: list[str],
    names: list[str],
) -> None:
    release = workdir / "target" / triple / "release"
    release.mkdir(parents=True)
    for name in names:
        (release / name).write_bytes(b"x")
    commands: list[list[str]] = []
    monkeypatch.setattr(release_steps, "run", commands.append)
    monkeypatch.setattr(release_steps, "capture", lambda command: "PE32+ executable")
    release_steps.build(triple, cross=cross)
    assert commands[0][:2] == front
    assert {"--release", "--locked", triple} <= set(commands[0])
    assert sorted(path.name for path in Path("staging").iterdir()) == sorted(names)
    assert [command[0] for command in commands[1:]] == ([] if cross else ["strip"])


def test_cross_build_of_the_wrong_format_is_refused(
    monkeypatch: pytest.MonkeyPatch, workdir: Path
) -> None:
    release = workdir / "target" / WINDOWS / "release"
    release.mkdir(parents=True)
    for name in ("reld.exe", "reld-link.exe"):
        (release / name).write_bytes(b"x")
    monkeypatch.setattr(release_steps, "run", lambda command: None)
    monkeypatch.setattr(release_steps, "capture", lambda command: "ELF 64-bit")
    with pytest.raises(ReleaseError, match="not a PE32 file"):
        release_steps.build(WINDOWS, cross=True)


def test_a_release_must_report_its_own_version(monkeypatch: pytest.MonkeyPatch) -> None:
    output = "Reld 1.2.3 abc (compatible with GNU linkers)"
    monkeypatch.setattr(release_steps, "capture", lambda command: output)
    release_steps.smoke_native("1.2.3", dry_run=False)
    release_steps.smoke_native("9", dry_run=True)
    with pytest.raises(ReleaseError):
        release_steps.smoke_native("1.2", dry_run=False)


def test_every_platform_is_required_and_nothing_else_ships() -> None:
    assets = Path("release-assets")
    assets.mkdir()
    for triple in PLATFORMS:
        (assets / release_steps.archive_name("1", triple)).write_bytes(b"x")
    release_steps.verify_assets("1")
    (assets / "notes.txt").touch()
    with pytest.raises(ReleaseError, match="notes.txt"):
        release_steps.verify_assets("1")
    (assets / "notes.txt").unlink()
    (assets / release_steps.archive_name("1", LINUX)).unlink()
    with pytest.raises(ReleaseError, match="missing archives"):
        release_steps.verify_assets("1")


def test_checksums_have_the_sha256sum_format() -> None:
    assets = Path("release-assets")
    assets.mkdir()
    for name in ("b", "a"):
        (assets / name).write_bytes(b"")
    release_steps.write_checksums()
    empty = "e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855"
    text = (assets / "SHA256SUMS").read_text(encoding="utf-8")
    assert text == f"{empty}  a\n{empty}  b\n"


def test_one_bad_signature_fails_the_smoke_test(
    monkeypatch: pytest.MonkeyPatch, workdir: Path
) -> None:
    for name in ("reld.exe", "llvm_ld.dll", "NOTICE"):
        (workdir / name).touch()
    monkeypatch.setattr(release_steps, "capture", lambda command: "Valid\r\n")
    release_steps.require_valid_signatures(workdir)
    monkeypatch.setattr(
        release_steps,
        "capture",
        lambda command: "NotSigned" if "llvm_ld" in command[-1] else "Valid",
    )
    with pytest.raises(ReleaseError, match="llvm_ld.dll: NotSigned$"):
        release_steps.require_valid_signatures(workdir)
    (workdir / "empty").mkdir()
    with pytest.raises(ReleaseError, match="no Windows programs"):
        release_steps.require_valid_signatures(workdir / "empty")


@pytest.mark.parametrize("signed", ["true", "false", ""])
def test_signatures_are_checked_unless_the_plan_says_no(
    monkeypatch: pytest.MonkeyPatch, signed: str
) -> None:
    calls: list[bool] = []
    monkeypatch.setattr(
        release_steps,
        "smoke_windows",
        lambda version, triple, signed: calls.append(signed),
    )
    options = ["--version", "1", "--triple", WINDOWS, "--signed", signed]
    assert release_steps.main(["smoke-windows", *options]) == 0
    assert calls == [signed != "false"]


def test_target_contract() -> None:
    text = '{"canonicalTarget": "a", "supportedOperations": ["build"], "more": 1}'
    capabilities = linker_artifacts.parse_capabilities(text)
    linker_artifacts.check_contract("a", capabilities)
    with pytest.raises(Phase1Error, match="prepared a"):
        linker_artifacts.check_contract("b", capabilities)
    capabilities["supportedOperations"] = []
    with pytest.raises(Phase1Error, match="cannot build"):
        linker_artifacts.check_contract("a", capabilities)


def test_native_builds_use_the_hosts_own_linker(workdir: Path) -> None:
    linux = linker_artifacts.native_environment(LINUX, "")
    assert linux["CARGO_TARGET_X86_64_UNKNOWN_LINUX_GNU_LINKER"] == "cc"
    assert "SDKROOT" not in linux
    assert linker_artifacts.native_environment("aarch64-apple-darwin", "")[
        "SDKROOT"
    ] == ("")
    link = workdir / "vc/bin/Hostx64/x64/link.exe"
    with pytest.raises(Phase1Error, match="is missing"):
        linker_artifacts.native_environment(WINDOWS, f"{workdir}/vc/")
    link.parent.mkdir(parents=True)
    link.touch()
    windows = linker_artifacts.native_environment(WINDOWS, f"{workdir}/vc/")
    linker = windows["CARGO_TARGET_X86_64_PC_WINDOWS_MSVC_LINKER"]
    assert Path(linker) == link
    assert windows["CC_x86_64_pc_windows_msvc"] == ""
    for values in (linux, windows):
        assert values["SOLDR_LINKER"] == "default"
        assert values["RUSTFLAGS"] == values["CARGO_ENCODED_RUSTFLAGS"] == ""


@pytest.mark.skipif(host_platform.is_windows(), reason="runs a script")
def test_a_downloaded_linker_is_made_executable(
    monkeypatch: pytest.MonkeyPatch, workdir: Path
) -> None:
    program = workdir / "reld"
    program.write_text(f"#!{sys.executable}\n", encoding="utf-8")
    linker_artifacts.smoke_host("linux", program)
    monkeypatch.setattr(linker_artifacts, "capture", lambda command: "ELF")
    with pytest.raises(Phase1Error, match="not an arm64 Mach-O"):
        linker_artifacts.smoke_host("macos", program)
