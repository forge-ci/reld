import importlib.util
import json
import re
import struct
import sys
from pathlib import Path
from types import ModuleType, SimpleNamespace

import pytest

from ci import (
    ci_summary,
    nightly_report,
    release_manifest,
    sign_windows_release,
    windows_ci,
)

WORKFLOW = Path(__file__).parents[2] / ".github" / "workflows" / "ci.yml"
REPO_ROOT = WORKFLOW.parents[2]


def _load_planner(script_name: str) -> ModuleType:
    mod_name = f"_reld_planner_{script_name.removesuffix('.py')}"
    existing = sys.modules.get(mod_name)
    if existing is not None:
        return existing
    script = REPO_ROOT / ".github" / "scripts" / script_name
    spec = importlib.util.spec_from_file_location(mod_name, script)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[mod_name] = module
    spec.loader.exec_module(module)
    return module


def test_release_manifest_uses_immutable_download_urls_and_exact_platforms():
    assets = [
        {
            "name": f"reld-v0.2.0-{triple}.{'zip' if 'windows' in triple else 'tar.gz'}",
            "size": 123,
            "sha256": f"{index:064x}",
        }
        for index, triple in enumerate(release_manifest.PLATFORMS, start=1)
    ]

    document = release_manifest.release_document(
        repository="zackees/reld",
        tag="v0.2.0",
        published_at="2026-09-21T00:00:00Z",
        assets=assets,
    )

    assert document["$schema"] == release_manifest.SCHEMA
    assert document["kind"] == "Release"
    assert document["version"] == "0.2.0"
    assert document["source"]["ref"] == "v0.2.0"
    assert {entry["platform"]["os"] for entry in document["platforms"]} == {
        "linux",
        "windows",
        "darwin",
    }
    for entry in document["platforms"]:
        url = entry["asset"]["urls"][0]
        assert url.startswith(
            "https://github.com/zackees/reld/releases/download/v0.2.0/"
        )
        assert entry["asset"]["sha256"] in {asset["sha256"] for asset in assets}


def test_release_site_workflow_deploys_a_catalog_from_published_releases(
    tmp_path: Path,
):
    workflow = (REPO_ROOT / ".github" / "workflows" / "release-site.yml").read_text(
        encoding="utf-8"
    )
    assert "workflows: [Release]" in workflow
    assert "types: [completed]" in workflow
    assert (
        "# ci-plan: .github/scripts/release_site_plan.py::ReleaseSitePlan" in workflow
    )
    assert "fromJSON(needs.plan.outputs.plan || '{}').should_build" in workflow
    assert "gh api --paginate --slurp" in workflow
    assert (
        "actions/upload-pages-artifact@56afc609e74202658d3ffba0e8f6dda462b719fa"
        in workflow
    )
    assert "actions/deploy-pages@d6db90164ac5ed86f2b6aed7e0febac5b3c0c03e" in workflow

    assets = [
        {
            "name": f"reld-v0.2.0-{triple}.{'zip' if 'windows' in triple else 'tar.gz'}",
            "size": 123,
            "digest": f"sha256:{index:064x}",
        }
        for index, triple in enumerate(release_manifest.PLATFORMS, start=1)
    ]
    # This is the exact nested shape emitted by `gh api --paginate --slurp`.
    releases = [
        [
            {
                "tag_name": "v0.2.0",
                "published_at": "2026-09-21T00:00:00Z",
                "assets": assets,
            }
        ]
    ]
    releases_path = tmp_path / "releases.json"
    releases_path.write_text(json.dumps(releases), encoding="utf-8")
    output_dir = tmp_path / "site"
    release_manifest.build_catalog(
        SimpleNamespace(
            repository="zackees/reld",
            releases_json=releases_path,
            online_url="https://zackees.github.io/reld/manifest.json",
            template=REPO_ROOT / "site" / "index.html",
            output_dir=output_dir,
        )
    )
    catalog = json.loads((output_dir / "manifest.json").read_text(encoding="utf-8"))
    assert catalog["channels"]["latest-stable"] == "0.2.0"
    assert (output_dir / "index.html").is_file()


def test_catalog_allows_an_older_release_to_have_a_smaller_platform_matrix():
    def github_assets(version: str, triples: list[str]) -> list[dict[str, object]]:
        return [
            {
                "name": f"reld-v{version}-{triple}.{'zip' if 'windows' in triple else 'tar.gz'}",
                "size": 123,
                "digest": f"sha256:{index:064x}",
            }
            for index, triple in enumerate(triples, start=1)
        ]

    releases = [
        {
            "tag_name": "v0.2.0",
            "published_at": "2026-09-21T00:00:00Z",
            "assets": github_assets("0.2.0", list(release_manifest.PLATFORMS)),
        },
        {
            "tag_name": "v0.1.0",
            "published_at": "2026-09-17T00:00:00Z",
            "assets": github_assets("0.1.0", ["x86_64-unknown-linux-gnu"]),
        },
    ]

    catalog = release_manifest.catalog_document(
        repository="zackees/reld",
        releases=releases,
        online_url="https://zackees.github.io/reld/manifest.json",
    )

    assert [release["version"] for release in catalog["releases"]] == ["0.2.0", "0.1.0"]
    assert len(catalog["releases"][1]["platforms"]) == 1


def test_catalog_channel_uses_highest_version_when_an_older_version_was_published_later():
    def github_assets(version: str) -> list[dict[str, object]]:
        return [
            {
                "name": f"reld-v{version}-{triple}.{'zip' if 'windows' in triple else 'tar.gz'}",
                "size": 123,
                "digest": f"sha256:{index:064x}",
            }
            for index, triple in enumerate(release_manifest.PLATFORMS, start=1)
        ]

    catalog = release_manifest.catalog_document(
        repository="zackees/reld",
        releases=[
            {
                "tag_name": "v0.2.0",
                "published_at": "2026-09-21T00:00:00Z",
                "assets": github_assets("0.2.0"),
            },
            {
                "tag_name": "v0.1.0",
                "published_at": "2026-09-22T00:00:00Z",
                "assets": github_assets("0.1.0"),
            },
        ],
        online_url="https://zackees.github.io/reld/manifest.json",
    )

    assert catalog["channels"]["latest-stable"] == "0.2.0"
    assert [release["version"] for release in catalog["releases"]] == ["0.1.0", "0.2.0"]


def test_catalog_rejects_a_historical_release_with_no_recognized_archives():
    complete_assets = [
        {
            "name": f"reld-v0.2.0-{triple}.{'zip' if 'windows' in triple else 'tar.gz'}",
            "size": 123,
            "digest": f"sha256:{index:064x}",
        }
        for index, triple in enumerate(release_manifest.PLATFORMS, start=1)
    ]
    releases = [
        {
            "tag_name": "v0.2.0",
            "published_at": "2026-09-21T00:00:00Z",
            "assets": complete_assets,
        },
        {
            "tag_name": "v0.1.0",
            "published_at": "2026-09-17T00:00:00Z",
            "assets": [
                {"name": "SHA256SUMS", "size": 123, "digest": f"sha256:{1:064x}"}
            ],
        },
    ]

    try:
        release_manifest.catalog_document(
            repository="zackees/reld",
            releases=releases,
            online_url="https://zackees.github.io/reld/manifest.json",
        )
    except ValueError as error:
        assert "no recognized reld archives" in str(error)
    else:
        raise AssertionError(
            "historical stable releases without reld archives must be rejected"
        )


def test_github_asset_with_no_digest_is_rejected():
    release = {
        "assets": [
            {
                "name": "reld-v0.2.0-x86_64-unknown-linux-gnu.tar.gz",
                "size": 123,
                "digest": None,
            }
        ]
    }

    try:
        release_manifest._github_assets(release)
    except ValueError as error:
        assert "did not provide a SHA-256 digest" in str(error)
    else:
        raise AssertionError("missing GitHub asset digest must be rejected")


def test_toolchains_pin_the_msrv_and_the_fleet_nightly():
    rust_toolchain = (REPO_ROOT / "rust-toolchain.toml").read_text(encoding="utf-8")
    manifest = (REPO_ROOT / "Cargo.toml").read_text(encoding="utf-8")
    workflow_texts = [
        (REPO_ROOT / ".github" / "workflows" / name).read_text(encoding="utf-8")
        for name in ("ci.yml", "linker-modes.yml", "stress.yml", "benchmark-stats.yml")
    ]

    assert 'rust-version = "1.98.1"' in manifest
    assert 'channel = "nightly-2026-11-13"' in rust_toolchain
    assert "RUST_VERSION: 1.98.1" in workflow_texts[0]
    assert all(
        "18f0487477426dce244608110aa2660c2893deb7 # 1.98.1" in text
        for text in workflow_texts
    )


def test_ci_caches_linux_reference_linkers():
    text = WORKFLOW.read_text()

    # Linker downloads are cache-gated via actions/cache keyed on pinned versions.
    assert "actions/cache@" in text
    assert "reld-linker-cache" in text
    assert (
        "key: linkers-${{ runner.os }}-${{ runner.arch }}-mold${{ env.MOLD_VERSION }}"
        in text
    )

    # The heavy download work is delegated to the Python cache-gated script.
    assert "uv run --no-sync python ci/linker_setup.py" in text
    assert "--cache-dir" in text
    assert "--install-debs" in text
    assert "--link-clang" in text
    assert '--arch "${{ matrix.arch }}"' in text


def test_ci_cross_compiles_release_on_linux():
    text = WORKFLOW.read_text()

    # Release cross-compile of the Windows target on a Linux runner, via the
    # blessed soldr front door (matches cross-ship.yml's proven shape).
    assert "cross-release:" in text
    assert "./.github/actions/soldr" in text
    assert "cross-targets: ${{ matrix.target }}" in text
    assert "bash ci/static_gate.sh cross-release" in text
    static_gate = (REPO_ROOT / "ci" / "static_gate.sh").read_text()
    assert "soldr build --package reld --bin reld --release --locked" in static_gate
    assert "x86_64-pc-windows-gnu" in text

    # The mingw-w64 toolchain is no longer hand-provisioned on the runner --
    # soldr's catalogue owns compiler/linker/SDK/sysroot selection instead.
    assert "gcc-mingw-w64-x86-64" not in text
    assert "CC_x86_64_pc_windows_gnu" not in text
    assert "CXX_x86_64_pc_windows_gnu" not in text
    assert "AR_x86_64_pc_windows_gnu" not in text
    assert "CARGO_TARGET_X86_64_PC_WINDOWS_GNU_LINKER" not in text


def test_ci_leaves_benchmarking_to_the_canonical_dispatched_workflow():
    text = WORKFLOW.read_text()

    # benchmark-stats.yml owns the only benchmark matrix. Keeping the retired synthetic smoke
    # here would reintroduce size scenarios and make the strict LTO coverage gate fail PR CI.
    assert "reld-bench" not in text
    assert "benchmark-smoke" not in text
    assert "small (16 units)" not in text
    assert "medium (128 units)" not in text
    assert "large (512 units)" not in text


def test_ci_uses_bash_to_invoke_python_for_every_windows_msvc_script():
    text = WORKFLOW.read_text()

    assert "pwsh" not in text.lower()
    assert "powershell" not in text.lower()
    assert "Tee-Object" not in text
    assert "$env:" not in text
    for command in (
        "verify-msvc-linkers",
        "native-tests",
        "sqlite-bridge",
        "self-host",
    ):
        assert (
            f"shell: bash\n        run: uv run --no-sync python -m ci.windows_ci {command}"
            in text
        )


def test_ci_provisions_uv_and_has_no_bare_python_script_invocations():
    text = WORKFLOW.read_text()

    # Hygiene and each Python test consumer provision their own uv.
    assert text.count("astral-sh/setup-uv@") == 4
    assert text.count("uv sync --no-install-project --extra dev") == 3
    assert "uv run --no-project" not in text
    for line in text.splitlines():
        stripped = line.strip()
        assert not stripped.startswith(("python ", "python3 "))


def _job_blocks(text: str) -> dict[str, str]:
    """Split ci.yml's `jobs:` section into name -> block-text, keyed by job id."""

    lines = text.splitlines()
    job_header = re.compile(r"^  ([a-z0-9-]+):$")
    starts: list[tuple[str, int]] = []
    for index, line in enumerate(lines):
        match = job_header.match(line)
        if match:
            starts.append((match.group(1), index))

    blocks: dict[str, str] = {}
    for position, (name, start) in enumerate(starts):
        end = starts[position + 1][1] if position + 1 < len(starts) else len(lines)
        blocks[name] = "\n".join(lines[start:end])
    return blocks


def test_phase1_msvc_and_macos_compile_on_linux_and_only_replay_on_target():
    text = WORKFLOW.read_text()
    blocks = _job_blocks(text)

    cross_build = blocks["phase1-cross-build"]
    assert "runs-on: ubuntu-24.04" in cross_build
    assert "./.github/actions/soldr" in cross_build
    # soldr pin policy: setup-soldr's default is the only soldr pin.
    assert "\n          version:" not in cross_build
    assert "soldr cargo nextest archive" in cross_build
    assert "x86_64-pc-windows-msvc" in cross_build
    assert "aarch64-apple-darwin" in cross_build
    assert "x86_64-pc-windows-gnu" not in cross_build

    native_run = blocks["phase1-native-run"]
    assert "needs: [ci-mode, phase1-cross-build]" in native_run
    assert "name: Phase 1 / ${{ matrix.name }}" in native_run
    assert "actions/download-artifact@" in native_run
    assert "cargo nextest run --archive-file" in native_run
    assert "--workspace-remap" in native_run
    assert "ci.windows_ci native-tests" in native_run
    assert "os: macos-15" in native_run, (
        "macos-14 is retired 2026-11-02; phase1-native-run must not use it"
    )
    assert "os: macos-14" not in native_run
    assert "cargo build --workspace" not in native_run
    assert "$CARGO_COMMAND build --workspace" not in native_run
    assert "$CARGO_COMMAND test" not in native_run

    native = blocks["phase1-native"]
    plan = _load_planner("ci_plan.py").compute_ci_plan(
        event_name="schedule", ref="refs/heads/main"
    )
    names = [leg.name for leg in plan.phase1_matrix]
    assert "windows-gnu x86_64" in names
    assert "linux-gnu x86_64" in names
    assert "$CARGO_COMMAND build --workspace --all-targets --target" in native
    assert "windows-msvc" not in native
    assert "macos-14" not in native

    assert 'NEXTEST_VERSION: "0.9.140"' in text
    assert f'PHASE1_NATIVE_FILTER: "{windows_ci.PHASE1_NATIVE_FILTER}"' in text


def test_phase1_native_runs_aarch64_acceptance_on_a_native_arm_runner():
    text = WORKFLOW.read_text()
    native = _job_blocks(text)["phase1-native"]

    # The aarch64 leg is a native ubuntu-24.04-arm runner (mirrors release.yml),
    # not an emulated/cross-compiled leg, targeting the arm64 Ubuntu ports archive.
    plan = _load_planner("ci_plan.py").compute_ci_plan(
        event_name="schedule", ref="refs/heads/main"
    )
    [arm] = [leg for leg in plan.phase1_matrix if leg.name == "linux-gnu aarch64"]
    assert arm.os == "ubuntu-24.04-arm"
    assert arm.target == "aarch64-unknown-linux-gnu"
    assert arm.musl_target == "aarch64-unknown-linux-musl"
    assert "ports.ubuntu.com/ubuntu-ports" in arm.ubuntu_archive
    assert "--job linux-gnu-aarch64" in native

    # It runs the wild ELF acceptance suite (reld#194's scope) and the LTO
    # reference fixtures, parameterized on matrix.arch rather than hard-coded
    # to x86_64.
    assert (
        "$CARGO_COMMAND test -p reld --test acceptance 2>&1 | tee acceptance-tests.log"
        in native
    )
    assert "elf/${{ matrix.arch }}/wrap-lto/clang" in native
    assert "elf/x86_64/wrap-lto/clang" not in native


def test_phase1_x86_64_linux_summary_is_unchanged():
    text = WORKFLOW.read_text()

    # The x86_64 leg's published summary arguments are byte-for-byte unchanged
    # by the aarch64 leg's addition (only the cache key differs, per its own test).
    assert (
        "ci/phase1_summary.py --job linux-gnu\n"
        "          --log platform-tests.log --log acceptance-tests.log --log difftest.log"
    ) in text
    assert "--minimum-run 507" in text
    assert (
        "--exact-log-total difftest.log=100 --exact-log-total external-tests.log=407"
        in text
    )


def test_phase1_summary_only_relaxes_missing_log_validation_after_failure():
    text = WORKFLOW.read_text()

    # The always() summary steps need GitHub's prior-step state explicitly: the summary script
    # cannot infer whether an absent log was skipped because an earlier step failed. Status
    # functions are legal in a step `if`, not in a step `env` expression.
    assert 'PHASE1_UPSTREAM_FAILED: "false"' in text
    assert "if: failure()" in text
    assert "PHASE1_UPSTREAM_FAILED=true" in text
    assert "PHASE1_UPSTREAM_FAILED: ${{ failure() }}" not in text
    assert text.count("--upstream-failed") == 5


def test_lint_job_consolidates_soldr_lint_and_skips_the_registry_layer():
    blocks = _job_blocks(WORKFLOW.read_text())
    lint = blocks["lint"]
    assert "./.github/actions/soldr" in lint
    assert "soldr lint --check --locked" in lint
    assert "needs.ci-mode.outputs.skip_lint != 'true'" in lint
    assert 'cargo-registry-cache: "false"' in lint
    policy = (REPO_ROOT / "ci-attestations.yml").read_text()
    assert "run: [bash, ci/static_gate.sh, lint]" in policy
    assert "rust/all/lint: {lane: rust}" in policy
    script = (REPO_ROOT / "ci/static_gate.sh").read_text()
    attested = script.split("  lint)", 1)[1].split(";;", 1)[0]
    assert 'bash "$0" dependencies' in attested
    assert 'bash "$0" hygiene' in attested
    for command in (
        "soldr lint --check --only fmt",
        "soldr lint --check --only dylint --locked --no-default-features",
    ):
        assert command in attested and command in lint
    for retired in ("hygiene", "dylint", "compile"):
        assert retired not in blocks, (
            f"legacy sharded lint job {retired!r} must stay collapsed into lint"
        )


def test_ci_summary_blocks_on_every_unsuccessful_conclusion_except_maintenance_jobs():
    jobs = [{"name": f"job {c}", "conclusion": c} for c in sorted(ci_summary.BLOCKING)]
    jobs += [
        {"name": "Python", "conclusion": "success"},
        {"name": "Phase 1 / macos arm64", "conclusion": "skipped"},
        {"name": "CI summary", "conclusion": None},
        {"name": "Cancel superseded queue runs", "conclusion": "failure"},
        {"name": "Cache janitor", "conclusion": "cancelled"},
    ]
    blocked = ci_summary.blockers(jobs)
    assert blocked == sorted((f"job {c}", c) for c in ci_summary.BLOCKING), blocked


def test_ci_summary_gate_runs_always_on_pr_and_queue_and_exempts_only_real_jobs():
    text = WORKFLOW.read_text()
    block = _job_blocks(text)["ci-summary"]
    assert "name: CI summary" in block
    assert "if: ${{ always() }}" in block
    assert "actions: read" in block and "contents: read" in block
    assert "run: python3 -m ci.ci_summary" in block
    names = set(re.findall(r"^    name: (.+)$", text, re.MULTILINE))
    missing = ci_summary.EXEMPT - names
    assert not missing, f"exempted job names not in ci.yml: {missing}"


SIGNING_PUBLISHER = "Zachary Vorhies"
SIGNED_PAYLOAD = (
    b"\x30\x82"
    + SIGNING_PUBLISHER.encode()
    + sign_windows_release.RFC3161_TIMESTAMP_OID
)


def _pe(cert: bytes | None = None, *, pe32_plus: bool = True) -> bytes:
    """A minimal PE whose security directory points at a WIN_CERTIFICATE over ``cert``."""
    pe_offset = 0x40
    image = bytearray(0x200)
    image[0:2] = b"MZ"
    struct.pack_into("<I", image, 0x3C, pe_offset)
    image[pe_offset : pe_offset + 4] = b"PE\0\0"
    optional = pe_offset + 24
    struct.pack_into("<H", image, optional, 0x20B if pe32_plus else 0x10B)
    if cert is not None:
        blob = struct.pack("<IHH", 8 + len(cert), 0x0200, 0x0002) + cert
        directories = optional + (112 if pe32_plus else 96)
        struct.pack_into("<II", image, directories + 4 * 8, len(image), len(blob))
        image += blob
    return bytes(image)


@pytest.mark.parametrize(
    ("image", "problem"),
    [
        (_pe(), "no Authenticode signature"),
        (
            _pe(b"CN=Someone Else" + sign_windows_release.RFC3161_TIMESTAMP_OID),
            "publisher",
        ),
        (_pe(SIGNING_PUBLISHER.encode()), "timestamp"),
        (_pe(SIGNED_PAYLOAD), None),
        (_pe(SIGNED_PAYLOAD, pe32_plus=False), None),
    ],
)
def test_authenticode_check_requires_a_timestamped_signature_by_the_publisher(
    image, problem
):
    found = sign_windows_release.signature_problem(image, SIGNING_PUBLISHER)
    if problem is None:
        assert found is None
    else:
        assert found is not None and problem in found


def test_signing_verify_fails_on_any_unsigned_shipped_pe(tmp_path: Path):
    staging, llvm = tmp_path / "staging", tmp_path / "llvm-ld-coff"
    staging.mkdir()
    llvm.mkdir()
    (staging / "reld.exe").write_bytes(_pe(SIGNED_PAYLOAD))
    (staging / "reld-link.exe").write_bytes(_pe(SIGNED_PAYLOAD))
    (llvm / "llvm_ld.dll").write_bytes(_pe())
    (llvm / "LICENSE.TXT").write_text("not a PE")
    with pytest.raises(sign_windows_release.SigningError, match="llvm_ld.dll"):
        sign_windows_release.verify_dirs([staging, llvm], SIGNING_PUBLISHER)
    empty = tmp_path / "empty"
    empty.mkdir()
    with pytest.raises(sign_windows_release.SigningError, match="no Windows PE"):
        sign_windows_release.verify_dirs([staging, empty], SIGNING_PUBLISHER)


def test_jsign_command_pins_artifact_signing_and_keeps_the_token_off_argv():
    config = sign_windows_release.SigningConfig(
        sign_windows_release.endpoint_host("https://eus.codesigning.azure.net/"),
        "acct",
        "prof",
        SIGNING_PUBLISHER,
    )
    command = sign_windows_release.jsign_command(
        Path("jsign.jar"), config, [Path("reld.exe")]
    )
    flags = {
        flag: command[command.index(flag) + 1]
        for flag in (
            "--storetype",
            "--keystore",
            "--alias",
            "--storepass",
            "--alg",
            "--tsaurl",
            "--tsmode",
        )
    }
    assert flags == {
        "--storetype": "TRUSTEDSIGNING",
        "--keystore": "eus.codesigning.azure.net",
        "--alias": "acct/prof",
        "--storepass": f"env:{sign_windows_release.TOKEN_ENV}",
        "--alg": "SHA-256",
        "--tsaurl": "http://timestamp.acs.microsoft.com",
        "--tsmode": "RFC3161",
    }
    assert (
        sign_windows_release.publisher_common_name(
            "CN=Zachary Vorhies, O=Zachary Vorhies, C=US"
        )
        == SIGNING_PUBLISHER
    )
    with pytest.raises(sign_windows_release.SigningError):
        sign_windows_release.endpoint_host("https://example.com/")


def test_release_signs_windows_pes_before_packaging_and_smoke_requires_valid():
    jobs = _job_blocks(
        (REPO_ROOT / ".github" / "workflows" / "release.yml").read_text()
    )
    cross = jobs["build-cross"]
    assert "id-token: write" in cross and "contents: read" in cross
    order = [
        cross.index("ci/fetch_llvm_ld.py"),
        cross.index("azure/login@a457da9ea143d694b1b9c7c869ebb04ebe844ef5"),
        cross.index("sign_windows_release.py sign --dir staging --dir llvm-ld-coff"),
        cross.index("ci/package_release.py"),
    ]
    assert order == sorted(order), (
        "Windows PEs must be signed after the llvm-ld lock check and before packaging"
    )
    assert "Get-AuthenticodeSignature" in jobs["smoke-windows"]
    assert "-ne 'Valid'" in jobs["smoke-windows"]
    assert (
        "# ci-plan: .github/scripts/release_plan.py::ReleasePlan" in jobs["preflight"]
    )
    assert "fromJSON(needs.preflight.outputs.plan || '{}').sign" in cross
    assert (
        "fromJSON(needs.preflight.outputs.plan || '{}').sign" in jobs["smoke-windows"]
    )


@pytest.mark.parametrize(
    ("event_name", "ref", "expected_reuse", "expected_janitor"),
    [
        ("push", "refs/heads/main", True, True),
        ("push", "refs/heads/other", False, True),
        ("merge_group", "refs/heads/gh-readonly-queue/main/pr-1-abc", False, True),
        ("workflow_dispatch", "refs/heads/main", False, True),
        ("pull_request", "refs/pull/42/merge", False, False),
    ],
)
def test_ci_plan_computes_downstream_gates(
    event_name: str,
    ref: str,
    expected_reuse: bool,
    expected_janitor: bool,
) -> None:
    mod = _load_planner("ci_plan.py")
    plan = mod.compute_ci_plan(event_name=event_name, ref=ref)
    assert plan.run_reuse_decision is expected_reuse
    assert plan.run_cache_janitor is expected_janitor


@pytest.mark.parametrize(
    (
        "event_name",
        "workflow_run_event",
        "input_dry_run",
        "input_pr",
        "wf_pr",
        "expected_run",
        "expected_dry_run",
        "expected_pr",
    ),
    [
        ("workflow_run", "pull_request", "", "", "123", True, False, "123"),
        ("workflow_run", "push", "", "", "", False, False, ""),
        ("workflow_run", "merge_group", "", "", "", False, False, ""),
        ("schedule", "", "", "", "", True, False, ""),
        ("workflow_dispatch", "", "true", "45", "", True, True, "45"),
        ("workflow_dispatch", "", "false", "", "", True, False, ""),
    ],
)
def test_auto_queue_plan_routes_events_and_inputs(
    event_name: str,
    workflow_run_event: str,
    input_dry_run: str,
    input_pr: str,
    wf_pr: str,
    expected_run: bool,
    expected_dry_run: bool,
    expected_pr: str,
) -> None:
    mod = _load_planner("auto_queue_plan.py")
    plan = mod.compute_auto_queue_plan(
        event_name=event_name,
        workflow_run_event=workflow_run_event,
        input_dry_run=input_dry_run,
        input_pr=input_pr,
        workflow_run_pr_number=wf_pr,
    )
    assert plan.should_run is expected_run
    assert plan.dry_run is expected_dry_run
    assert plan.pr_number == expected_pr


@pytest.mark.parametrize(
    ("ref", "default_branch", "expected_publish"),
    [
        ("refs/heads/main", "main", True),
        ("refs/heads/feat/x", "main", False),
        ("refs/heads/main", "", False),
    ],
)
def test_corpus_plan_gates_default_branch_publication(
    ref: str, default_branch: str, expected_publish: bool
) -> None:
    mod = _load_planner("corpus_plan.py")
    plan = mod.compute_corpus_plan(ref=ref, default_branch=default_branch)
    assert plan.should_publish is expected_publish


@pytest.mark.parametrize(
    ("event_name", "conclusion", "wf_event", "expected_build"),
    [
        ("workflow_dispatch", "", "", True),
        ("workflow_run", "success", "push", True),
        ("workflow_run", "success", "workflow_dispatch", True),
        ("workflow_run", "success", "pull_request", False),
        ("workflow_run", "failure", "push", False),
        ("workflow_run", "cancelled", "workflow_dispatch", False),
    ],
)
def test_release_site_plan_gates_release_handoff(
    event_name: str,
    conclusion: str,
    wf_event: str,
    expected_build: bool,
) -> None:
    mod = _load_planner("release_site_plan.py")
    plan = mod.compute_release_site_plan(
        event_name=event_name,
        workflow_run_conclusion=conclusion,
        workflow_run_event=wf_event,
    )
    assert plan.should_build is expected_build


@pytest.mark.parametrize(
    (
        "event_name",
        "ref_name",
        "ref_type",
        "input_tag",
        "input_dry_run",
        "tag_exists",
        "expected_ref",
        "expected_dry_run",
        "expected_sign",
    ),
    [
        ("push", "v0.2.4", "tag", "", "", False, "v0.2.4", False, True),
        ("pull_request", "feat/x", "branch", "", "", True, "deadbeef", True, False),
        (
            "workflow_dispatch",
            "main",
            "branch",
            "",
            "true",
            True,
            "v0.2.4",
            True,
            True,
        ),
        (
            "workflow_dispatch",
            "main",
            "branch",
            "v0.2.4",
            "false",
            False,
            "deadbeef",
            False,
            True,
        ),
    ],
)
def test_release_plan_resolves_tag_dry_run_and_signing(
    event_name: str,
    ref_name: str,
    ref_type: str,
    input_tag: str,
    input_dry_run: str,
    tag_exists: bool,
    expected_ref: str,
    expected_dry_run: bool,
    expected_sign: bool,
) -> None:
    mod = _load_planner("release_plan.py")
    plan = mod.compute_release_plan(
        cargo_version="0.2.4",
        event_name=event_name,
        ref_name=ref_name,
        ref_type=ref_type,
        sha="deadbeef",
        input_tag=input_tag,
        input_dry_run=input_dry_run,
        tag_exists_locally=tag_exists,
    )
    assert plan.version == "0.2.4"
    assert plan.tag == "v0.2.4"
    assert plan.checkout_ref == expected_ref
    assert plan.dry_run is expected_dry_run
    assert plan.sign is expected_sign


def test_release_plan_rejects_tag_version_mismatch_and_writes_output(
    tmp_path: Path,
) -> None:
    mod = _load_planner("release_plan.py")
    with pytest.raises(ValueError, match="does not match"):
        mod.compute_release_plan(
            cargo_version="0.2.4",
            event_name="push",
            ref_name="v9.9.9",
            ref_type="tag",
            sha="deadbeef",
        )
    cargo = tmp_path / "Cargo.toml"
    cargo.write_text('[workspace.package]\nversion = "0.2.4"\n', encoding="utf-8")
    out = tmp_path / "github_output.txt"
    rc = mod.main(
        [
            "--cargo-toml",
            str(cargo),
            "--event-name",
            "pull_request",
            "--sha",
            "abc123",
            "--github-output",
            str(out),
        ]
    )
    assert rc == 0
    payload = json.loads(out.read_text(encoding="utf-8").strip().removeprefix("plan="))
    assert payload == {
        "checkout_ref": "abc123",
        "dry_run": True,
        "sign": False,
        "tag": "v0.2.4",
        "version": "0.2.4",
    }


def test_soldr_checks_drain_stdout_under_pipefail():
    # grep -q can close a live Soldr pipe on its first match. On Linux arm64
    # the rustup passthrough then failed with EPIPE despite a matching version.
    checks = [
        line.strip()
        for line in WORKFLOW.read_text(encoding="utf-8").splitlines()
        if line.lstrip().startswith("soldr ") and "| grep " in line
    ]
    assert any(line.startswith("soldr rustup toolchain list ") for line in checks)
    for line in checks:
        assert "grep -q" not in line and "--quiet" not in line, line
        assert line.endswith(">/dev/null"), line


# --- GEN-047: product builds and native matrices leave PR and merge queue ------------------

HOSTED_NATIVE_JOBS = ("phase1-cross-build", "phase1-native-run", "cross-release")
PR_REQUIRED = (
    "CI mode",
    "Python",
    "Phase 1 / linux-gnu x86_64",
)
NATIVE_REQUIRED = (
    "Dylint unit and UI tests",
    "Phase 1 / linux-gnu aarch64",
    "Phase 1 / windows-gnu x86_64",
    "Phase 1 cross build (linux -> windows-msvc)",
    "Phase 1 cross build (linux -> macos-arm64)",
    "Phase 1 / windows-msvc x86_64",
    "Phase 1 / macos arm64",
    "Cross release (linux -> x86_64-pc-windows-gnu)",
)


@pytest.mark.parametrize(
    ("event_name", "full_matrix", "native"),
    [
        ("pull_request", False, False),
        ("merge_group", False, False),
        ("push", False, False),
        ("workflow_dispatch", False, True),
        ("schedule", False, True),
        ("push", True, True),
        ("workflow_dispatch", True, True),
        ("schedule", True, True),
        ("something_else", False, False),
    ],
)
def test_no_hosted_native_matrix_job_is_planned_for_pr_or_queue(
    event_name: str, full_matrix: bool, native: bool
) -> None:
    mod = _load_planner("ci_plan.py")
    plan = mod.compute_ci_plan(
        event_name=event_name, ref="refs/heads/x", full_matrix=full_matrix
    )
    assert plan.run_native_matrix is native
    legs = [leg.os for leg in plan.phase1_matrix]
    expected = ["ubuntu-24.04"]
    if native:
        expected += ["ubuntu-24.04-arm", "windows-2022"]
    assert legs == expected
    assert plan.required_jobs == PR_REQUIRED + (NATIVE_REQUIRED if native else ())


def test_native_jobs_are_gated_on_the_typed_plan_and_required_names_exist() -> None:
    text = WORKFLOW.read_text()
    blocks = _job_blocks(text)
    gate = "if: ${{ fromJSON(needs.ci-mode.outputs.plan || '{}').run_native_matrix }}"
    for job in ("phase1-cross-build", "cross-release", "dylint-tests"):
        assert gate in blocks[job], f"{job} must be planned off PR and queue"
    # Skipped with its producer through the implicit success() condition.
    assert "needs: [ci-mode, phase1-cross-build]" in blocks["phase1-native-run"]
    assert (
        "include: ${{ fromJSON(needs.ci-mode.outputs.plan || '{}').phase1_matrix }}"
        in (blocks["phase1-native"])
    )
    templates = ("Phase 1 / ", "Phase 1 cross build ", "Cross release ")
    names = set(re.findall(r"^    name: (.+)$", text, re.MULTILINE))
    for required in PR_REQUIRED + NATIVE_REQUIRED:
        assert required in names or required.startswith(templates), required


@pytest.mark.parametrize("conclusion", ["skipped", "cancelled", "failure", None])
def test_ci_summary_requires_every_planned_job_to_succeed(conclusion) -> None:
    jobs = [ci_summary.JobWire(name=name, conclusion="success") for name in PR_REQUIRED]
    assert ci_summary.unproven(jobs, PR_REQUIRED) == []
    jobs[-1]["conclusion"] = conclusion
    assert ci_summary.unproven(jobs, PR_REQUIRED) == [PR_REQUIRED[-1]]
    assert ci_summary.unproven(jobs[:-1], PR_REQUIRED) == [PR_REQUIRED[-1]]


def test_ci_summary_accepts_reusable_workflow_job_names() -> None:
    jobs = [
        ci_summary.JobWire(name=f"Full matrix / {n}", conclusion="success")
        for n in PR_REQUIRED
    ]
    assert ci_summary.unproven(jobs, PR_REQUIRED) == []


def test_ci_summary_requires_lint_unless_an_attestation_skipped_it() -> None:
    plan = json.dumps({"required_jobs": list(PR_REQUIRED)})
    assert ci_summary.parse_required_jobs(plan, skip_lint="") == (*PR_REQUIRED, "Lint")
    assert ci_summary.parse_required_jobs(plan, skip_lint="true") == PR_REQUIRED
    for broken in ("", "{}", "not json", '{"required_jobs": []}'):
        with pytest.raises(ValueError):
            ci_summary.parse_required_jobs(broken, skip_lint="true")


def test_release_requires_the_full_matrix_for_the_released_commit() -> None:
    release = (WORKFLOW.parent / "release.yml").read_text()
    jobs = _job_blocks(release)
    matrix = jobs["full-matrix"]
    assert "uses: ./.github/workflows/ci.yml" in matrix
    assert "full_matrix: true" in matrix
    assert (
        "ref: ${{ fromJSON(needs.preflight.outputs.plan || '{}').checkout_ref }}"
        in matrix
    )
    assert "full-matrix" in jobs["publish"].split("steps:")[0]
    checkouts = WORKFLOW.read_text().count("uses: actions/checkout@")
    pinned = WORKFLOW.read_text().count("ref: ${{ inputs.ref")
    # The three forge-ci/ci.yml checkouts pin their own commit; the gate and the
    # two maintenance jobs run the scripts that match the workflow itself.
    assert pinned == checkouts - 6


@pytest.mark.parametrize(
    ("needs", "failed"),
    [
        ({"publish": {"result": "success"}, "x": {"result": "skipped"}}, []),
        (
            {"full-matrix": {"result": "failure"}},
            ["release.yml job `full-matrix`: failure"],
        ),
        (
            {"publish": {"result": "cancelled"}},
            ["release.yml job `publish`: cancelled"],
        ),
    ],
)
def test_nightly_report_names_every_job_that_did_not_pass(needs, failed) -> None:
    assert (
        nightly_report.failures(nightly_report.parse_needs(json.dumps(needs))) == failed
    )


def test_nightly_report_reads_the_latest_scheduled_run_of_other_lanes() -> None:
    runs = json.dumps([{"conclusion": "timed_out", "url": "https://example/1"}])
    assert nightly_report.failures(nightly_report.parse_runs("a.yml", runs)) == [
        "a.yml (https://example/1): timed_out"
    ]
    assert nightly_report.parse_runs("a.yml", "[]") == ()
    issues = json.dumps([{"number": 7, "title": nightly_report.TITLE}])
    assert nightly_report.parse_open_issue(issues) == 7
    assert nightly_report.parse_open_issue("[]") is None
    for name in nightly_report.OTHER_NIGHTLIES:
        assert "schedule:" in (WORKFLOW.parent / name).read_text(), name


def test_release_plan_nightly_builds_its_own_commit_without_publishing() -> None:
    plan = _load_planner("release_plan.py").compute_release_plan(
        cargo_version="0.2.4",
        event_name="schedule",
        ref_name="main",
        ref_type="branch",
        sha="deadbeef",
        tag_exists_locally=True,
    )
    assert (plan.checkout_ref, plan.dry_run, plan.sign) == ("deadbeef", True, False)
