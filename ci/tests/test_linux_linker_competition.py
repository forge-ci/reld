"""Focused contract tests for the Linux competitive linker replay."""

from __future__ import annotations

import hashlib
import io
import json
import os
import tarfile
import time
from argparse import Namespace
from itertools import pairwise
from pathlib import Path

import pytest

from ci import linux_linker_competition as competition
from ci.clang_link_replay import LinkRecipe


def _sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _lock(entries: dict[str, dict[str, object]]) -> dict[str, object]:
    return {"schema_version": 1, "comparators": entries}


def _entry(
    *, archive: bytes = b"archive", binary: bytes = b"binary"
) -> dict[str, object]:
    return {
        "url": "https://example.invalid/releases/download/v1/tool.tar.gz",
        "archive_sha256": _sha(archive),
        "binary_path": "bin/tool",
        "binary_sha256": _sha(binary),
        "version_argv": ["--version"],
        "version_stdout": "tool 1.0\n",
        "version_stderr": "",
        "recipe": {"remove_arguments": ["--no-fork"], "extra_arguments": []},
    }


def _archive(path: Path, member: str, payload: bytes) -> bytes:
    with tarfile.open(path, "w:gz") as archive:
        info = tarfile.TarInfo(member)
        info.mode = 0o755
        info.size = len(payload)
        archive.addfile(info, io.BytesIO(payload))
    return path.read_bytes()


def _archive_tree(path: Path, members: dict[str, tuple[bytes, int]]) -> bytes:
    with tarfile.open(path, "w:gz") as archive:
        for member, (payload, mode) in members.items():
            info = tarfile.TarInfo(member)
            info.mode = mode
            info.size = len(payload)
            archive.addfile(info, io.BytesIO(payload))
    return path.read_bytes()


def _raw_sample(label: str, *, round_id: int, position: int) -> dict[str, object]:
    return {
        "contender": label,
        "round": round_id,
        "position": position,
        "order": list(competition.CONTENDER_ORDER),
        "wall_seconds": 1.0 + position / 10 + round_id / 100,
        "peak_rss_kib": 100.0 + position + round_id,
        "cgroup_memory_peak_bytes": 200 + position + round_id,
        "cgroup_cpu_usec": 300 + position + round_id,
        "metric_backend": {
            "wall_seconds": competition.WALL_CLOCK_BACKEND,
            "peak_rss_kib": competition.RSS_BACKEND,
        },
        "output_sha256": "a" * 64,
    }


def _renderer_report(tmp_path: Path) -> dict[str, object]:
    tmp_path.mkdir(parents=True, exist_ok=True)
    contenders: dict[str, Path] = {}
    for label in competition.CONTENDER_ORDER:
        path = tmp_path / label
        path.write_bytes(label.encode())
        contenders[label] = path
    raw_samples = [
        _raw_sample(label, round_id=round_id, position=position)
        for round_id in range(12)
        for position, label in enumerate(competition.CONTENDER_ORDER)
    ]
    return competition.build_report(
        contenders=contenders,
        raw_samples=raw_samples,
        identity={"reld_identity": {"sha256": "a" * 64}, "comparators": {}},
        plan=competition.round_plan(samples=12, warmups=2, seed=103),
        provenance={"corpus_lock": {"sha256": "b" * 64}},
        workload={"id": "llvmorg-22.1.8-clang-final-link"},
    )


def test_comparator_lock_requires_all_fixed_contenders_and_immutable_fields() -> None:
    entries = {name: _entry() for name in competition.EXTERNAL_CONTENDERS}
    competition.validate_comparator_lock(_lock(entries))

    floating = _lock(entries)
    floating["comparators"] = dict(entries)
    floating["comparators"]["bfd"] = {
        **_entry(),
        "url": "https://example.invalid/latest/tool.tar.gz",
    }
    with pytest.raises(competition.CompetitionError, match="immutable release URL"):
        competition.validate_comparator_lock(floating)

    missing = _lock({name: _entry() for name in competition.EXTERNAL_CONTENDERS[:-1]})
    with pytest.raises(competition.CompetitionError, match="must contain exactly"):
        competition.validate_comparator_lock(missing)

    placeholders = _lock(
        {
            name: {**_entry(), "archive_sha256": "0" * 64}
            for name in competition.EXTERNAL_CONTENDERS
        }
    )
    with pytest.raises(competition.CompetitionError, match="unpublished placeholder"):
        competition.validate_comparator_lock(placeholders)

    bad_recipe = _lock(
        {
            name: {
                **_entry(),
                "recipe": {"remove_arguments": [], "extra_arguments": ["--threads=99"]},
            }
            for name in competition.EXTERNAL_CONTENDERS
        }
    )
    with pytest.raises(competition.CompetitionError, match="exact default-fork recipe"):
        competition.validate_comparator_lock(bad_recipe)


def test_provision_verifies_archive_binary_and_exact_version(tmp_path: Path) -> None:
    staged = tmp_path / "tool.tar.gz"
    payload = b"#!/bin/sh\nprintf 'tool 1.0\\n'\n"
    archive_bytes = _archive(staged, "bin/tool", payload)
    entry = _entry(archive=archive_bytes, binary=payload)
    lock = _lock({name: entry for name in competition.EXTERNAL_CONTENDERS})

    def fetch(url: str) -> bytes:
        assert url == entry["url"]
        return archive_bytes

    paths = competition.provision_comparators(lock, tmp_path / "out", fetch=fetch)
    assert tuple(paths) == competition.EXTERNAL_CONTENDERS
    assert paths["mold"].read_bytes() == payload

    bad = _lock(
        {
            name: {**entry, "binary_sha256": "1" * 64}
            for name in competition.EXTERNAL_CONTENDERS
        }
    )
    with pytest.raises(competition.CompetitionError, match="binary SHA-256 mismatch"):
        competition.provision_comparators(bad, tmp_path / "bad", fetch=fetch)


def test_provision_keeps_verified_runtime_tree_and_replaces_stale_closure(
    tmp_path: Path,
) -> None:
    first_archive = _archive_tree(
        tmp_path / "first.tar.gz",
        {
            "bin/tool": (b'#!/bin/sh\ncat "$(dirname "$0")/tool.bin"\n', 0o755),
            "bin/tool.bin": (b"tool 1.0\n", 0o644),
            "lib/obsolete": (b"old", 0o644),
        },
    )
    launcher = b'#!/bin/sh\ncat "$(dirname "$0")/tool.bin"\n'
    first_entry = _entry(archive=first_archive, binary=launcher)
    first_lock = _lock({name: first_entry for name in competition.EXTERNAL_CONTENDERS})
    paths = competition.provision_comparators(
        first_lock, tmp_path / "out", fetch=lambda url: first_archive
    )
    assert paths["mold"] == tmp_path / "out" / "mold" / "bin" / "tool"
    assert paths["mold"].stat().st_mode & 0o111
    assert (tmp_path / "out" / "mold" / "bin" / "tool.bin").read_text() == "tool 1.0\n"
    assert (tmp_path / "out" / "mold" / "lib" / "obsolete").read_text() == "old"

    second_archive = _archive_tree(
        tmp_path / "second.tar.gz",
        {"bin/tool": (launcher, 0o755), "bin/tool.bin": (b"tool 1.0\n", 0o644)},
    )
    second_entry = _entry(archive=second_archive, binary=launcher)
    second_lock = _lock(
        {name: second_entry for name in competition.EXTERNAL_CONTENDERS}
    )
    second_paths = competition.provision_comparators(
        second_lock, tmp_path / "out", fetch=lambda url: second_archive
    )
    assert second_paths["mold"].read_bytes() == launcher
    assert not (tmp_path / "out" / "mold" / "lib" / "obsolete").exists()


def test_identity_gate_requires_four_reld_bytes_and_two_per_external(
    tmp_path: Path,
) -> None:
    calls: list[str] = []
    outputs: list[Path] = []

    def link(label: str, output: Path) -> None:
        calls.append(label)
        outputs.append(output)
        output.write_bytes(
            b"reld" if label in {"baseline", "candidate"} else label.encode()
        )

    result = competition.identity_gate(
        {name: Path(name) for name in competition.CONTENDER_ORDER},
        link=link,
        native_oracle=lambda output: output.is_file(),
        artifact_dir=tmp_path,
        output_path=tmp_path / "fixed-output",
    )
    assert calls == [
        "baseline",
        "baseline",
        "candidate",
        "candidate",
        "bfd",
        "bfd",
        "lld",
        "lld",
        "mold",
        "mold",
        "wild",
        "wild",
    ]
    assert outputs == [tmp_path / "fixed-output"] * 12
    assert result["reld_identity"]["sha256"] == _sha(b"reld")
    assert result["comparators"]["wild"]["sha256"] == _sha(b"wild")


def test_identity_gate_retains_first_offset_on_candidate_delta(tmp_path: Path) -> None:
    def link(label: str, output: Path) -> None:
        output.write_bytes(b"abc" if label != "candidate" else b"axc")

    with pytest.raises(competition.CompetitionError, match="first differing offset 1"):
        competition.identity_gate(
            {name: Path(name) for name in competition.CONTENDER_ORDER},
            link=link,
            native_oracle=lambda output: True,
            artifact_dir=tmp_path,
            output_path=tmp_path / "fixed-output",
        )
    assert {path.name for path in tmp_path.iterdir()} >= {
        "baseline-1",
        "baseline-2",
        "candidate-1",
        "candidate-2",
        "identity-failure.json",
    }
    assert (
        json.loads((tmp_path / "identity-failure.json").read_text())[
            "first_differing_offset"
        ]
        == 1
    )


def test_seeded_williams_round_plan_requires_two_warmups_twelve_rounds_and_balances_order_effects() -> (
    None
):
    with pytest.raises(competition.CompetitionError, match="at least two warmups"):
        competition.round_plan(samples=12, warmups=1, seed=103)
    with pytest.raises(
        competition.CompetitionError, match="at least 12 and divisible by 6"
    ):
        competition.round_plan(samples=10, warmups=2, seed=103)
    with pytest.raises(
        competition.CompetitionError, match="at least 12 and divisible by 6"
    ):
        competition.round_plan(samples=13, warmups=2, seed=103)
    plan = competition.round_plan(samples=12, warmups=2, seed=103)
    assert plan["design"] == {
        "name": "seeded-even-n-williams",
        "contenders": 6,
        "blocks": 2,
    }
    assert len(plan["warmups"]) == 2
    assert len(plan["rounds"]) == 12
    for contender in competition.CONTENDER_ORDER:
        positions = [row["order"].index(contender) for row in plan["rounds"]]
        assert [positions.count(position) for position in range(6)] == [2] * 6
    earlier = {
        (left, right): 0
        for index, left in enumerate(competition.CONTENDER_ORDER)
        for right in competition.CONTENDER_ORDER[index + 1 :]
    }
    carryover = {
        (left, right): 0
        for left in competition.CONTENDER_ORDER
        for right in competition.CONTENDER_ORDER
        if left != right
    }
    for row in plan["rounds"]:
        order = row["order"]
        for left, right in earlier:
            earlier[left, right] += order.index(left) < order.index(right)
        for left, right in pairwise(order):
            carryover[left, right] += 1
    assert set(earlier.values()) == {6}
    assert set(carryover.values()) == {2}


def test_paired_bootstrap_is_deterministic_and_never_pools_mismatched_rounds() -> None:
    baseline = [
        {"round": n, "wall_seconds": 10.0, "peak_rss_kib": 100.0} for n in range(10)
    ]
    candidate = [
        {"round": n, "wall_seconds": 8.0, "peak_rss_kib": 90.0} for n in range(10)
    ]
    first = competition.paired_comparison(baseline, candidate, seed=103)
    second = competition.paired_comparison(baseline, candidate, seed=103)
    assert first == second
    assert first["wall_seconds"]["improvement_fraction"] == pytest.approx(0.2)
    with pytest.raises(competition.CompetitionError, match="same round ids"):
        competition.paired_comparison(baseline, candidate[:-1], seed=103)


def test_sample_validation_requires_whole_tree_metrics_and_identity_hash() -> None:
    sample = {
        "contender": "candidate",
        "round": 0,
        "position": competition.CONTENDER_ORDER.index("candidate"),
        "order": list(competition.CONTENDER_ORDER),
        "wall_seconds": 0.1,
        "peak_rss_kib": 1.0,
        "cgroup_memory_peak_bytes": 2,
        "cgroup_cpu_usec": 3,
        "metric_backend": {
            "wall_seconds": competition.WALL_CLOCK_BACKEND,
            "peak_rss_kib": competition.RSS_BACKEND,
        },
        "output_sha256": "a" * 64,
    }
    competition.validate_sample(sample)
    sample["metric_backend"] = {
        "wall_seconds": competition.WALL_CLOCK_BACKEND,
        "peak_rss_kib": "gnu-time-parent",
    }
    with pytest.raises(competition.CompetitionError, match="whole-tree"):
        competition.validate_sample(sample)
    sample["metric_backend"] = {
        "wall_seconds": competition.WALL_CLOCK_BACKEND,
        "peak_rss_kib": competition.RSS_BACKEND,
    }
    sample["position"] = 0
    with pytest.raises(competition.CompetitionError, match="position"):
        competition.validate_sample(sample)


def test_report_uses_the_renderer_canonical_contender_summary_and_comparison_schema(
    tmp_path: Path,
) -> None:
    report = _renderer_report(tmp_path)

    assert report["contender_order"] == list(competition.CONTENDER_ORDER)
    assert list(report["contenders"]) == list(competition.CONTENDER_ORDER)
    assert set(report) >= {
        "contender_order",
        "contenders",
        "comparisons",
        "raw_samples",
        "workload",
        "artifact_comparison_policy",
        "identity",
        "provenance",
        "metric_scope",
    }
    assert report["workload"]["id"] == "llvmorg-22.1.8-clang-final-link"
    policy = report["artifact_comparison_policy"]
    assert policy == report["provenance"]["artifact_comparison_policy"]
    assert policy["artifact_reference"] == "baseline"
    assert policy["baseline"]["artifact_reference"] is True
    assert policy["wild"] == {
        "role": "external performance comparator only",
        "artifact_reference": False,
        "artifact_equivalence_claim": False,
        "disclaimer": (
            "Wild is an external performance comparator only. Exact pre-change reld baseline "
            "is the artifact reference; no Wild/reld equivalence claim is made because reld "
            "intentionally changed build-ID/output-layout policy in PR #76."
        ),
    }
    for label, contender in report["contenders"].items():
        assert contender["label"] == competition.CONTENDER_LABELS[label]
        assert set(contender) == {"label", "path", "sha256", "summaries"}
        for metric in ("wall_seconds", "peak_rss_kib"):
            summary = contender["summaries"][metric]
            assert set(summary) == {
                "median",
                "median_absolute_deviation",
                "min",
                "max",
                "bootstrap_95_ci",
            }
            lower, upper = summary["bootstrap_95_ci"]
            assert lower <= summary["median"] <= upper
            assert summary["min"] <= lower <= upper <= summary["max"]
    assert [comparison["reference"] for comparison in report["comparisons"]] == [
        *competition.EXTERNAL_CONTENDERS,
        "baseline",
    ]
    for comparison in report["comparisons"]:
        assert set(comparison) == {"reference", "candidate", "metrics"}
        assert comparison["candidate"] == "candidate"
        assert set(comparison["metrics"]) == {"wall_seconds", "peak_rss_kib"}
    sample = report["raw_samples"][0]
    assert set(sample) >= {
        "round",
        "position",
        "contender",
        "wall_seconds",
        "peak_rss_kib",
        "output_sha256",
        "metric_backend",
        "order",
        "cgroup_memory_peak_bytes",
        "cgroup_cpu_usec",
    }


def test_write_evidence_creates_atomic_renderer_sidecars_with_jsonl_parity(
    tmp_path: Path,
) -> None:
    report = _renderer_report(tmp_path / "binaries")
    report_path = tmp_path / "evidence" / "report.json"
    competition.write_evidence(report, report_path)

    assert json.loads(report_path.read_text()) == report
    raw_samples = [
        json.loads(line)
        for line in (report_path.parent / "raw-samples.jsonl").read_text().splitlines()
    ]
    assert raw_samples == report["raw_samples"]
    assert (
        json.loads((report_path.parent / "provenance.json").read_text())
        == report["provenance"]
    )
    assert not list(report_path.parent.glob(".*.tmp"))


def test_cgroup_launcher_blocks_target_until_ready_measurement_release(
    tmp_path: Path,
) -> None:
    cgroup = tmp_path / "trial"
    cgroup.mkdir()
    (cgroup / "cgroup.procs").touch()
    marker = tmp_path / "target-started"
    command = [
        competition.sys.executable,
        "-c",
        "from pathlib import Path; import sys, time; Path(sys.argv[1]).write_text(str(time.perf_counter()))",
        str(marker),
    ]
    launcher = competition.CgroupLauncher.start(
        cgroup, command, cwd=tmp_path, environment=dict(os.environ)
    )
    try:
        assert (cgroup / "cgroup.procs").read_text().strip() == str(
            launcher.process.pid
        )
        assert not marker.exists()
        time.sleep(0.02)
        assert not marker.exists()
        measurement_started = time.perf_counter()
        launcher.release()
        stdout, stderr = launcher.process.communicate(timeout=3)
    finally:
        launcher.terminate()
    assert launcher.process.returncode == 0
    assert stdout == b""
    assert stderr == b""
    assert float(marker.read_text()) >= measurement_started


def test_cgroup_launcher_reports_immediate_readiness_failure_output(
    tmp_path: Path,
) -> None:
    cgroup = tmp_path / "missing-cgroup-procs"

    with pytest.raises(
        competition.CompetitionError, match=r"exited before readiness: returncode=1"
    ) as error:
        competition.CgroupLauncher.start(
            cgroup,
            [competition.sys.executable, "-c", "raise SystemExit(0)"],
            cwd=tmp_path,
            environment=dict(os.environ),
        )
    assert "FileNotFoundError" in str(error.value)
    assert "measurement timeout" not in str(error.value)


def test_target_rss_sampler_excludes_pre_exec_python_and_includes_post_exec_tree() -> (
    None
):
    executable = iter(["/checked/python", "/checked/linker"])
    sampled: list[Path] = []
    sampler = competition.TargetRssSampler(
        Path("/cgroup"),
        42,
        Path("/checked/python"),
        readlink=lambda path: next(executable),
        tree_sampler=lambda cgroup: (sampled.append(cgroup) or ({"42", "43"}, 1234)),
    )
    sampler.observe()
    assert sampler.target_exec_observed is False
    assert sampler.peak_rss_kib == 0
    assert sampled == []
    sampler.observe()
    assert sampler.target_exec_observed is True
    assert sampler.target_pids == {"42", "43"}
    assert sampler.peak_rss_kib == 1234
    assert sampled == [Path("/cgroup")]


def test_rss_self_test_rejects_missing_descendant_or_out_of_range_peak() -> None:
    parent_pid, child_pid = "10", "11"
    competition._validate_rss_probe(
        parent_pid=parent_pid,
        child_pid=child_pid,
        observed_pids={parent_pid, child_pid},
        peak_rss_kib=competition.RSS_SELF_TEST_LOWER_KIB,
    )
    with pytest.raises(competition.CompetitionError, match="both parent and child"):
        competition._validate_rss_probe(
            parent_pid=parent_pid,
            child_pid=child_pid,
            observed_pids={parent_pid},
            peak_rss_kib=competition.RSS_SELF_TEST_LOWER_KIB,
        )
    with pytest.raises(competition.CompetitionError, match="allocation range"):
        competition._validate_rss_probe(
            parent_pid=parent_pid,
            child_pid=child_pid,
            observed_pids={parent_pid, child_pid},
            peak_rss_kib=competition.RSS_SELF_TEST_UPPER_KIB + 1,
        )


def test_workload_from_checked_corpus_lock_is_explicit_for_renderer() -> None:
    workload = competition.workload_from_corpus_lock(
        {
            "platform": "x86_64-unknown-linux-gnu",
            "source": {
                "tag": "llvmorg-22.1.8",
                "repository": "https://github.com/llvm/llvm-project.git",
                "peeled_commit": "a" * 40,
            },
            "archive": {
                "url": "https://example.invalid/corpus.tar.zst",
                "sha256": "b" * 64,
                "bytes": 42,
            },
        }
    )
    assert workload == {
        "id": "llvmorg-22.1.8-clang-final-link",
        "source_tag": "llvmorg-22.1.8",
        "source_repository": "https://github.com/llvm/llvm-project.git",
        "source_peeled_commit": "a" * 40,
        "platform": "x86_64-unknown-linux-gnu",
        "archive": {
            "url": "https://example.invalid/corpus.tar.zst",
            "sha256": "b" * 64,
            "bytes": 42,
        },
    }


def test_host_provenance_parses_bounded_host_evidence_and_equivalent_operation_templates(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    for key, value in {
        "GITHUB_SHA": "candidate-sha",
        "GITHUB_RUN_ID": "123",
        "GITHUB_RUN_ATTEMPT": "2",
        "RUNNER_ENVIRONMENT": "github-hosted",
        "BASELINE_SHA": "baseline-sha",
    }.items():
        monkeypatch.setenv(key, value)
    corpus = tmp_path / "corpus"
    workdir = tmp_path / "workdir"
    cgroup = tmp_path / "cgroup"
    corpus.mkdir()
    workdir.mkdir()
    cgroup.mkdir()
    contenders = {label: tmp_path / label for label in competition.CONTENDER_ORDER}
    fixtures = {
        "/proc/cpuinfo": "processor : 0\nmodel name : Test CPU\n",
        "/proc/meminfo": "MemTotal:       12345 kB\n",
        "/proc/loadavg": "1.00 2.00 3.00 4/5 6\n",
        "/proc/self/mountinfo": "24 1 0:20 / / rw,relatime - ext4 /dev/test rw\n",
        "/proc/pressure/cpu": "some avg10=0.01 avg60=0.02 avg300=0.03 total=4\n",
        "/proc/pressure/memory": "some avg10=0.00 avg60=0.00 avg300=0.00 total=5\nfull avg10=0.00 avg60=0.00 avg300=0.00 total=6\n",
        "/proc/pressure/io": "some avg10=0.00 avg60=0.00 avg300=0.00 total=7\n",
        str(cgroup / "cpuset.cpus.effective"): "0-3\n",
        str(cgroup / "cgroup.controllers"): "cpu memory\n",
        str(cgroup / "cgroup.subtree_control"): "cpu memory\n",
    }
    provenance = competition.capture_host_provenance(
        corpus=corpus,
        workdir=workdir,
        cgroup_root=cgroup,
        output_path=workdir / "link-output",
        recipe=LinkRecipe(
            arguments=("--no-fork", "-o", "{OUTPUT}", "@{CORPUS}/link.rsp"),
            cwd=".",
            environment={"LANG": "C", "LC_ALL": "C", "PATH": "/usr/bin:/bin"},
            stdout=b"",
            stderr=b"",
        ),
        contenders=contenders,
        read_text=lambda path: fixtures[str(path)],
    )
    assert provenance["host"]["cpu_model"] == "Test CPU"
    assert provenance["host"]["memtotal_kib"] == 12345
    assert provenance["host"]["pressure"]["memory"]["full"]["total"] == 6
    assert {
        key: provenance["runner_image_env"][key]
        for key in (
            "GITHUB_SHA",
            "GITHUB_RUN_ID",
            "GITHUB_RUN_ATTEMPT",
            "RUNNER_ENVIRONMENT",
            "BASELINE_SHA",
        )
    } == {
        "GITHUB_SHA": "candidate-sha",
        "GITHUB_RUN_ID": "123",
        "GITHUB_RUN_ATTEMPT": "2",
        "RUNNER_ENVIRONMENT": "github-hosted",
        "BASELINE_SHA": "baseline-sha",
    }
    assert provenance["cgroup"] == {
        "path": str(cgroup),
        "controllers": ["cpu", "memory"],
        "subtree_control": ["cpu", "memory"],
    }
    commands = provenance["commands"]
    assert [commands[label]["argv"][1:] for label in competition.CONTENDER_ORDER] == [
        commands["bfd"]["argv"][1:]
    ] * len(competition.CONTENDER_ORDER)
    assert {commands[label]["cwd"] for label in competition.CONTENDER_ORDER} == {
        str(corpus)
    }
    assert {
        json.dumps(commands[label]["environment"], sort_keys=True)
        for label in competition.CONTENDER_ORDER
    } == {
        json.dumps(
            {"LANG": "C", "LC_ALL": "C", "PATH": "/usr/bin:/bin"}, sort_keys=True
        )
    }
    with pytest.raises(competition.CompetitionError, match="non-allowlisted"):
        competition._allowlisted_recipe_environment({"SECRET": "nope"})


def test_replay_runs_rss_self_test_before_expensive_corpus_acquisition(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setattr(competition.sys, "platform", "linux")
    monkeypatch.setattr(competition, "load_lock", lambda path: {})
    monkeypatch.setattr(competition, "load_comparator_lock", lambda path: {})
    calls: list[str] = []

    def fail_closed(cgroup_root: Path, workdir: Path) -> dict[str, int]:
        calls.append("self-test")
        raise competition.CompetitionError("intentional self-test stop")

    monkeypatch.setattr(competition, "validate_rss_measurement", fail_closed)
    monkeypatch.setattr(
        competition,
        "acquire_archive",
        lambda **kwargs: pytest.fail("must not acquire corpus first"),
    )
    with pytest.raises(
        competition.CompetitionError, match="intentional self-test stop"
    ):
        competition.run_replay(
            Namespace(
                samples=12,
                warmups=2,
                corpus_lock=tmp_path / "corpus.lock",
                comparator_lock=tmp_path / "comparators.lock",
                workdir=tmp_path / "workdir",
                cgroup_root=tmp_path / "cgroup",
            )
        )
    assert calls == ["self-test"]
