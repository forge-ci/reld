"""Unit & adversarial HTTP tests for .github/scripts/forge_artifact_transfer.py (forge-ci/forge-ci.com#81)."""

from __future__ import annotations

import argparse
import hashlib
import http.server
import importlib.util
import io
import json
import re
import stat
import sys
import tarfile
import threading
import time
from dataclasses import dataclass
from pathlib import Path

import pytest


@dataclass(frozen=True)
class DaemonHandoffRecord:
    key: str
    content_type: str | None
    ttl_secs: str | None
    priority: str | None


REPO_ROOT = Path(__file__).resolve().parents[2]
SCRIPT_PATH = REPO_ROOT / ".github" / "scripts" / "forge_artifact_transfer.py"
SPEC = importlib.util.spec_from_file_location("forge_artifact_transfer", SCRIPT_PATH)
assert SPEC and SPEC.loader
MOD = importlib.util.module_from_spec(SPEC)
sys.modules["forge_artifact_transfer"] = MOD
SPEC.loader.exec_module(MOD)


def test_default_daemon_url_env_precedence(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("FORGE_ARTIFACT_UPLOADER_URL", raising=False)
    monkeypatch.delenv("FORGE_ARTIFACT_DAEMON_URL", raising=False)
    assert MOD._default_daemon_url() is None

    monkeypatch.setenv("FORGE_ARTIFACT_DAEMON_URL", "http://127.0.0.1:7891")
    assert MOD._default_daemon_url() == "http://127.0.0.1:7891"

    monkeypatch.setenv("FORGE_ARTIFACT_UPLOADER_URL", "http://172.17.0.1:7891")
    assert MOD._default_daemon_url() == "http://172.17.0.1:7891"


def test_pack_and_safe_extract_preserves_exec_bit_and_blocks_traversal(
    tmp_path: Path,
) -> None:
    dist = tmp_path / "dist"
    pkg = dist / "package"
    pkg.mkdir(parents=True)
    bin_path = pkg / "soldr"
    bin_path.write_bytes(b"#!/bin/sh\necho hi\n")
    bin_path.chmod(0o755)
    archive_path = dist / "macos-arm64-tests.tar.zst"
    archive_path.write_bytes(b"zstd-payload" * 100)

    out_tar = tmp_path / "bundle.tar"
    MOD.pack_tar(dist, [pkg, archive_path], out_tar)

    extracted = tmp_path / "extracted"
    MOD.safe_extract_tar(out_tar, extracted)
    assert (extracted / "package" / "soldr").read_bytes() == bin_path.read_bytes()
    assert (
        extracted / "macos-arm64-tests.tar.zst"
    ).read_bytes() == archive_path.read_bytes()
    if bin_path.stat().st_mode & stat.S_IXUSR:
        assert (extracted / "package" / "soldr").stat().st_mode & stat.S_IXUSR

    # Adversarial tar with path traversal MUST be rejected!
    evil_tar = tmp_path / "evil.tar"
    with tarfile.open(evil_tar, "w") as tf:
        info = tarfile.TarInfo(name="../../escape.txt")
        data = b"pwned"
        info.size = len(data)
        tf.addfile(info, io.BytesIO(data))
    with pytest.raises(ValueError, match="traversal"):
        MOD.safe_extract_tar(evil_tar, tmp_path / "safe_dst")


def test_direct_upload_and_daemon_handoff_and_stalled_stream_and_r2_redirect_fetch(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    stored: dict[str, bytes] = {}
    digests: dict[str, str] = {}
    daemon_requests: list[DaemonHandoffRecord] = []
    serve_stream_first = {"active": True}

    class Handler(http.server.BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: object) -> None:
            return

        def do_PUT(self) -> None:
            length = int(self.headers.get("Content-Length", "0"))
            body = self.rfile.read(length)
            sha = hashlib.sha256(body).hexdigest()

            if self.path.startswith("/v1/handoff/"):
                key = self.path.removeprefix("/v1/handoff/")
                daemon_requests.append(
                    DaemonHandoffRecord(
                        key=key,
                        content_type=self.headers.get("Content-Type"),
                        ttl_secs=self.headers.get("X-Artifact-Ttl-Secs"),
                        priority=self.headers.get("X-Artifact-Priority"),
                    )
                )
                assert self.headers.get("Content-Type") == "application/x-tar"
                assert self.headers.get("X-Artifact-Sha256") == sha
                stored[key] = body
                digests[key] = sha
                resp = json.dumps(
                    {
                        "key": key,
                        "size_bytes": len(body),
                        "sha256": sha,
                        "state": "queued",
                    }
                ).encode()
                self.send_response(202)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(resp)))
                self.end_headers()
                self.wfile.write(resp)
                return

            key = self.path.removeprefix("/v1/upload/")
            assert self.headers.get("X-Artifact-Sha256") == sha
            stored[key] = body
            digests[key] = sha
            resp = json.dumps(
                {
                    "key": key,
                    "size_bytes": len(body),
                    "sha256": sha,
                    "state": "ready",
                }
            ).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(resp)))
            self.end_headers()
            self.wfile.write(resp)

        def do_POST(self) -> None:
            key = self.path.removeprefix("/v1/lease/")
            if serve_stream_first["active"]:
                serve_stream_first["active"] = False
                resp = json.dumps(
                    {
                        "mode": "stream_lease",
                        "key": key,
                        "lease_id": "lease-1",
                        "stream_url": f"/v1/stream/{key}?lease=lease-1",
                        "sha256": digests[key],
                    }
                ).encode()
            else:
                assert isinstance(self.server, http.server.HTTPServer)
                resp = json.dumps(
                    {
                        "mode": "redirect_r2",
                        "key": key,
                        "url": (f"http://127.0.0.1:{self.server.server_port}/r2/{key}"),
                        "size_bytes": len(stored[key]),
                        "sha256": digests[key],
                    }
                ).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(resp)))
            self.end_headers()
            self.wfile.write(resp)

        def do_GET(self) -> None:
            if self.path.startswith("/v1/stream/"):
                key = self.path.removeprefix("/v1/stream/").split("?")[0]
                data = stored[key]
                self.send_response(200)
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                # Simulate stalled streaming chunks!
                mid = len(data) // 2
                self.wfile.write(data[:mid])
                self.wfile.flush()
                time.sleep(0.05)
                self.wfile.write(data[mid:])
                self.wfile.flush()
            elif self.path.startswith("/r2/"):
                key = self.path.removeprefix("/r2/")
                data = stored[key]
                self.send_response(200)
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)
            else:
                self.send_response(404)
                self.end_headers()

    srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    port = srv.server_address[1]
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    try:
        dist = tmp_path / "dist"
        dist.mkdir()
        (dist / "bin.dat").write_bytes(b"cross-compiled-payload" * 500)
        key = "soldr/999/1/test.tar"
        base_url = f"http://127.0.0.1:{port}"

        # Handoff 1: direct upload
        ho_direct = argparse.Namespace(
            key=key,
            paths=[str(dist / "bin.dat")],
            base_dir=str(dist),
            daemon_url=None,
            cache_url=base_url,
            token="up-tok",
            ttl_secs=3600,
            force_python=True,
        )
        assert MOD.cmd_handoff(ho_direct) == 0
        out_direct = capsys.readouterr().out.strip()
        assert re.fullmatch(
            rf"\[forge-artifact\] action=handoff mode=direct "
            rf"key={re.escape(key)} handoff_ms=\d+ bytes={len(stored[key])} "
            rf"sha256_ok=true",
            out_direct,
        ), f"unexpected direct handoff telemetry: {out_direct!r}"

        # Handoff 2: streaming PUT /v1/handoff/{key} to host daemon with high priority
        daemon_key = "soldr/999/1/daemon.tar"
        ho_daemon = argparse.Namespace(
            key=daemon_key,
            paths=[str(dist / "bin.dat")],
            base_dir=str(dist),
            daemon_url=base_url,
            cache_url=base_url,
            token="up-tok",
            ttl_secs=3600,
            priority="high",
            force_python=True,
        )
        assert MOD.cmd_handoff(ho_daemon) == 0
        assert daemon_requests == [
            DaemonHandoffRecord(
                key=daemon_key,
                content_type="application/x-tar",
                ttl_secs="3600",
                priority="high",
            )
        ]
        out_daemon = capsys.readouterr().out.strip()
        assert re.fullmatch(
            rf"\[forge-artifact\] action=handoff mode=daemon "
            rf"key={re.escape(daemon_key)} handoff_ms=\d+ "
            rf"bytes={len(stored[daemon_key])} sha256_ok=true",
            out_daemon,
        ), f"unexpected daemon handoff telemetry: {out_daemon!r}"

        # Fetch 1: stalled live stream lease
        out1 = tmp_path / "out1"
        fe1 = argparse.Namespace(
            key=key,
            out=str(out1),
            extract=True,
            daemon_url=None,
            cache_url=base_url,
            token="dl-tok",
            wait_secs=5,
            force_python=True,
        )
        assert MOD.cmd_fetch(fe1) == 0
        assert (out1 / "bin.dat").read_bytes() == (dist / "bin.dat").read_bytes()
        out_stream = capsys.readouterr().out.strip()
        assert re.fullmatch(
            rf"\[forge-artifact\] action=fetch mode=stream-spool "
            rf"key={re.escape(key)} fetch_ms=\d+ bytes={len(stored[key])} "
            rf"sha256_ok=true",
            out_stream,
        ), f"unexpected stream fetch telemetry: {out_stream!r}"

        # Fetch 2: direct R2 redirect
        out2 = tmp_path / "out2"
        fe2 = argparse.Namespace(
            key=key,
            out=str(out2),
            extract=True,
            daemon_url=None,
            cache_url=base_url,
            token="dl-tok",
            wait_secs=5,
            force_python=True,
        )
        assert MOD.cmd_fetch(fe2) == 0
        assert (out2 / "bin.dat").read_bytes() == (dist / "bin.dat").read_bytes()
        out_r2 = capsys.readouterr().out.strip()
        assert re.fullmatch(
            rf"\[forge-artifact\] action=fetch mode=redirect-r2 "
            rf"key={re.escape(key)} fetch_ms=\d+ bytes={len(stored[key])} "
            rf"sha256_ok=true",
            out_r2,
        ), f"unexpected redirect-r2 fetch telemetry: {out_r2!r}"
    finally:
        srv.shutdown()
        srv.server_close()


def test_native_handoff_normalizes_base_dir_paths_and_emits_telemetry(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    dist = tmp_path / "dist"
    (dist / "package").mkdir(parents=True)
    (dist / "package" / "soldr").write_bytes(b"bin")
    (dist / "foo-tests.tar.zst").write_bytes(b"zst")
    monkeypatch.chdir(tmp_path)
    # Deterministic regardless of whether the host has forge-artifact v0.3/v0.4.
    monkeypatch.setattr(
        MOD, "_native_subcommand_supports_flag", lambda _n, _s, _f: False
    )

    args = argparse.Namespace(
        key="soldr/1/1/foo.tar",
        base_dir="dist",
        paths=[
            "dist/package",
            "dist/foo-tests.tar.zst",
            str(dist / "package"),
            "already-relative.bin",
        ],
        daemon_url="http://172.17.0.1:7891",
        cache_url="https://artifacts.forge-ci.com",
        token="up-tok",
        ttl_secs=86400,
        force_python=False,
    )
    cmd = MOD._build_native_handoff_cmd("/usr/local/bin/forge-artifact", args)
    assert cmd == [
        "/usr/local/bin/forge-artifact",
        "handoff",
        "--key",
        "soldr/1/1/foo.tar",
        "--cache-url",
        "https://artifacts.forge-ci.com",
        "--base-dir",
        "dist",
        "--path",
        "package",
        "--path",
        "foo-tests.tar.zst",
        "--path",
        "package",
        "--path",
        "already-relative.bin",
        "--daemon-url",
        "http://172.17.0.1:7891",
        "--token",
        "up-tok",
        "--fallback-direct",
        "--ttl-secs",
        "86400",
    ]

    recorded_cmds: list[list[str]] = []

    def fake_run_daemon(run_cmd: list[str]) -> object:
        recorded_cmds.append(run_cmd)
        payload = json.dumps(
            {
                "via": "daemon",
                "job_id": "j1",
                "key": "soldr/1/1/foo.tar",
                "size_bytes": 12345,
                "sha256": "abc",
                "registered": True,
                "status": "queued",
            }
        )
        print(payload)
        return MOD.NativeRunResult(returncode=0, stdout=payload, elapsed_ms=42)

    monkeypatch.setattr(MOD, "_run_native_cmd", fake_run_daemon)
    assert MOD._run_native_handoff("/usr/local/bin/forge-artifact", args) == 0
    assert len(recorded_cmds) == 1
    out = capsys.readouterr().out
    assert (
        "[forge-artifact] action=handoff mode=daemon "
        "key=soldr/1/1/foo.tar handoff_ms=42 bytes=12345 sha256_ok=true"
    ) in out

    def fake_run_direct(run_cmd: list[str]) -> object:
        recorded_cmds.append(run_cmd)
        payload = json.dumps(
            {
                "via": "direct_upload",
                "key": "soldr/1/1/foo.tar",
                "size_bytes": 6789,
                "sha256": "def",
            }
        )
        print(payload)
        return MOD.NativeRunResult(returncode=0, stdout=payload, elapsed_ms=99)

    monkeypatch.setattr(MOD, "_run_native_cmd", fake_run_direct)
    assert MOD._run_native_handoff("/usr/local/bin/forge-artifact", args) == 0
    out_direct = capsys.readouterr().out
    assert (
        "[forge-artifact] action=handoff mode=direct "
        "key=soldr/1/1/foo.tar handoff_ms=99 bytes=6789 sha256_ok=true"
    ) in out_direct


def test_native_fetch_emits_structured_telemetry(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    args = argparse.Namespace(
        key="soldr/1/1/foo.tar",
        out=str(tmp_path / "artifact"),
        extract=True,
        cache_url="https://artifacts.forge-ci.com",
        token="dl-tok",
        wait_secs=90,
        force_python=False,
    )

    def fake_stream(run_cmd: list[str]) -> object:
        assert run_cmd[:3] == ["/usr/local/bin/forge-artifact", "fetch", "--key"]
        payload = json.dumps(
            {
                "key": "soldr/1/1/foo.tar",
                "mode": "stream_lease",
                "size_bytes": 54321,
                "sha256": "abc",
                "output_path": str(tmp_path / "artifact"),
            }
        )
        print(payload)
        return MOD.NativeRunResult(returncode=0, stdout=payload, elapsed_ms=150)

    monkeypatch.setattr(MOD, "_run_native_cmd", fake_stream)
    assert MOD._run_native_fetch("/usr/local/bin/forge-artifact", args) == 0
    out_stream = capsys.readouterr().out
    assert (
        "[forge-artifact] action=fetch mode=stream-spool "
        "key=soldr/1/1/foo.tar fetch_ms=150 bytes=54321 sha256_ok=true"
    ) in out_stream

    def fake_r2(run_cmd: list[str]) -> object:
        payload = json.dumps(
            {
                "key": "soldr/1/1/foo.tar",
                "mode": "r2_direct",
                "size_bytes": 98765,
                "sha256": "def",
                "output_path": str(tmp_path / "artifact"),
            }
        )
        print(payload)
        return MOD.NativeRunResult(returncode=0, stdout=payload, elapsed_ms=210)

    monkeypatch.setattr(MOD, "_run_native_cmd", fake_r2)
    assert MOD._run_native_fetch("/usr/local/bin/forge-artifact", args) == 0
    out_r2 = capsys.readouterr().out
    assert (
        "[forge-artifact] action=fetch mode=redirect-r2 "
        "key=soldr/1/1/foo.tar fetch_ms=210 bytes=98765 sha256_ok=true"
    ) in out_r2

    def fake_lan(run_cmd: list[str]) -> object:
        payload = json.dumps(
            {
                "key": "soldr/1/1/foo.tar",
                "mode": "local_lan",
                "size_bytes": 77777,
                "sha256": "ghi",
                "output_path": str(tmp_path / "artifact"),
            }
        )
        print(payload)
        return MOD.NativeRunResult(returncode=0, stdout=payload, elapsed_ms=12)

    monkeypatch.setattr(MOD, "_run_native_cmd", fake_lan)
    assert MOD._run_native_fetch("/usr/local/bin/forge-artifact", args) == 0
    out_lan = capsys.readouterr().out
    assert (
        "[forge-artifact] action=fetch mode=local-lan "
        "key=soldr/1/1/foo.tar fetch_ms=12 bytes=77777 sha256_ok=true"
    ) in out_lan


def test_native_priority_and_daemon_url_forwarding_probes_help(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    dist = tmp_path / "dist"
    dist.mkdir()
    (dist / "package.tar.zst").write_bytes(b"pkg")
    monkeypatch.chdir(tmp_path)

    ho_args = argparse.Namespace(
        key="soldr/1/1/foo.tar",
        base_dir="dist",
        paths=["dist/package.tar.zst"],
        daemon_url="http://172.17.0.1:7891",
        cache_url="https://artifacts.forge-ci.com",
        token="up-tok",
        ttl_secs=86400,
        priority="high",
        force_python=False,
    )
    # v0.3.0 binary: --priority absent -> omitted cleanly
    cmd_v03 = MOD._build_native_handoff_cmd(
        "/usr/local/bin/forge-artifact",
        ho_args,
        supports_priority=False,
        supports_compress=False,
    )
    assert "--priority" not in cmd_v03

    # v0.4.0 binary: --priority supported, --compress absent -> only --priority forwarded
    cmd_v04 = MOD._build_native_handoff_cmd(
        "/usr/local/bin/forge-artifact",
        ho_args,
        supports_priority=True,
        supports_compress=False,
    )
    assert cmd_v04[-2:] == ["--priority", "high"]
    assert "--compress" not in cmd_v04

    # Fetch --daemon-url forwarding follows the same v0.3 vs v0.4 probe
    fe_args = argparse.Namespace(
        key="soldr/1/1/foo.tar",
        out=str(tmp_path / "artifact"),
        extract=True,
        daemon_url="http://172.17.0.1:7891",
        cache_url="https://artifacts.forge-ci.com",
        token="dl-tok",
        wait_secs=90,
        force_python=False,
    )
    fe_v03 = MOD._build_native_fetch_cmd(
        "/usr/local/bin/forge-artifact", fe_args, supports_daemon_url=False
    )
    assert "--daemon-url" not in fe_v03
    fe_v04 = MOD._build_native_fetch_cmd(
        "/usr/local/bin/forge-artifact", fe_args, supports_daemon_url=True
    )
    assert fe_v04[-2:] == ["--daemon-url", "http://172.17.0.1:7891"]

    # Exercise real subprocess --help probe via a tiny shell stub (PY-003 safe)
    stub_v04 = tmp_path / "forge-artifact-v04"
    stub_v04.write_text(
        "#!/bin/sh\necho '  --priority <PRIORITY>'\necho '  --daemon-url <URL>'\n",
        encoding="utf-8",
    )
    stub_v04.chmod(0o755)
    assert MOD._native_subcommand_supports_flag(str(stub_v04), "handoff", "--priority")
    assert MOD._native_subcommand_supports_flag(str(stub_v04), "fetch", "--daemon-url")

    stub_v03 = tmp_path / "forge-artifact-v03"
    stub_v03.write_text("#!/bin/sh\necho '  --key <KEY>'\n", encoding="utf-8")
    stub_v03.chmod(0o755)
    assert not MOD._native_subcommand_supports_flag(
        str(stub_v03), "handoff", "--priority"
    )
    assert not MOD._native_subcommand_supports_flag(
        str(stub_v03), "fetch", "--daemon-url"
    )


def test_local_lan_fetch_fast_path_hit_and_fallbacks(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    dist = tmp_path / "dist"
    dist.mkdir()
    payload_file = dist / "bin.dat"
    payload_file.write_bytes(b"lan-fast-path-payload" * 400)
    tar_path = tmp_path / "packed.tar"
    MOD.pack_tar(dist, [payload_file], tar_path)
    tar_bytes = tar_path.read_bytes()
    tar_sha = hashlib.sha256(tar_bytes).hexdigest()

    key = "soldr/42/1/soldr-ci-e2e-linux-x64-musl.tar"
    local_hits: list[str] = []
    lease_hits: list[str] = []
    lan_mode = {"state": "hit"}

    class Handler(http.server.BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: object) -> None:
            return

        def do_GET(self) -> None:
            if self.path.startswith("/v1/local/"):
                req_key = self.path.removeprefix("/v1/local/")
                local_hits.append(req_key)
                if lan_mode["state"] == "hit":
                    self.send_response(200)
                    self.send_header("Content-Length", str(len(tar_bytes)))
                    self.send_header("X-Artifact-Sha256", tar_sha)
                    self.end_headers()
                    self.wfile.write(tar_bytes)
                elif lan_mode["state"] == "bad_sha":
                    self.send_response(200)
                    self.send_header("Content-Length", str(len(tar_bytes)))
                    self.send_header("X-Artifact-Sha256", "0" * 64)
                    self.end_headers()
                    self.wfile.write(tar_bytes)
                else:
                    self.send_response(404)
                    self.end_headers()
                return
            if self.path.startswith("/r2/"):
                self.send_response(200)
                self.send_header("Content-Length", str(len(tar_bytes)))
                self.end_headers()
                self.wfile.write(tar_bytes)
                return
            self.send_response(404)
            self.end_headers()

        def do_POST(self) -> None:
            req_key = self.path.removeprefix("/v1/lease/")
            lease_hits.append(req_key)
            assert isinstance(self.server, http.server.HTTPServer)
            resp = json.dumps(
                {
                    "mode": "redirect_r2",
                    "key": req_key,
                    "url": f"http://127.0.0.1:{self.server.server_port}/r2/{req_key}",
                    "size_bytes": len(tar_bytes),
                    "sha256": tar_sha,
                }
            ).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(resp)))
            self.end_headers()
            self.wfile.write(resp)

    srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    port = srv.server_address[1]
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    try:
        base_url = f"http://127.0.0.1:{port}"
        monkeypatch.setenv("FORGE_ARTIFACT_UPLOADER_URL", base_url)

        # Case 1: 200 OK local-lan hit via env var; never touches /v1/lease/
        out_hit = tmp_path / "out_hit"
        fe_hit = argparse.Namespace(
            key=key,
            out=str(out_hit),
            extract=True,
            cache_url=base_url,
            token="dl-tok",
            wait_secs=5,
            force_python=True,
        )
        assert MOD.cmd_fetch(fe_hit) == 0
        assert (out_hit / "bin.dat").read_bytes() == payload_file.read_bytes()
        assert local_hits == [key]
        assert lease_hits == []
        out_line = capsys.readouterr().out.strip()
        assert re.fullmatch(
            rf"\[forge-artifact\] action=fetch mode=local-lan "
            rf"key={re.escape(key)} fetch_ms=\d+ bytes={len(tar_bytes)} "
            rf"sha256_ok=true",
            out_line,
        ), f"unexpected local-lan fetch telemetry: {out_line!r}"

        # Case 2: 404 miss on /v1/local/{key} falls through seamlessly to cache
        lan_mode["state"] = "miss"
        out_miss = tmp_path / "out_miss"
        fe_miss = argparse.Namespace(
            key=key,
            out=str(out_miss),
            extract=True,
            daemon_url=base_url,
            cache_url=base_url,
            token="dl-tok",
            wait_secs=5,
            force_python=True,
        )
        assert MOD.cmd_fetch(fe_miss) == 0
        assert (out_miss / "bin.dat").read_bytes() == payload_file.read_bytes()
        assert lease_hits == [key]
        out_miss_line = capsys.readouterr().out.strip()
        assert "mode=redirect-r2" in out_miss_line

        # Case 3: SHA-256 mismatch on /v1/local/{key} falls back cleanly to cache
        lan_mode["state"] = "bad_sha"
        out_bad = tmp_path / "out_bad"
        fe_bad = argparse.Namespace(
            key=key,
            out=str(out_bad),
            extract=True,
            daemon_url=base_url,
            cache_url=base_url,
            token="dl-tok",
            wait_secs=5,
            force_python=True,
        )
        assert MOD.cmd_fetch(fe_bad) == 0
        assert (out_bad / "bin.dat").read_bytes() == payload_file.read_bytes()
        assert len(lease_hits) == 2
        captured = capsys.readouterr()
        assert "local-lan SHA-256 mismatch" in captured.err
        assert "mode=redirect-r2" in captured.out
    finally:
        srv.shutdown()
        srv.server_close()


def test_reld_ci_wires_forge_artifact_oidc_with_fail_open_fallback() -> None:
    ci = (REPO_ROOT / ".github" / "workflows" / "ci.yml").read_text(encoding="utf-8")
    ci_toml = (REPO_ROOT / "ci.toml").read_text(encoding="utf-8")

    def job_block(job_id: str) -> str:
        start = ci.index(f"  {job_id}:\n")
        next_job = re.search(r"\n  [a-z0-9-]+:\n", ci[start + 1 :])
        end = start + 1 + next_job.start() if next_job else len(ci)
        return ci[start:end]

    cross = job_block("phase1-cross-build")
    assert "contents: read" in cross
    assert "id-token: write" in cross
    assert "https://artifacts.forge-ci.com" in cross
    assert ".github/scripts/forge_artifact_transfer.py handoff" in cross
    assert "--oidc" in cross
    assert "--compress auto" in cross
    assert "--ttl-secs 21600" in cross
    assert (
        'key="reld/${GITHUB_RUN_ID}/${GITHUB_RUN_ATTEMPT}/${{ matrix.artifact }}.tar"'
        in cross
    )
    assert "steps.forge_artifact_handoff.outputs.uploaded != 'true'" in cross
    assert "actions/upload-artifact@v4" in cross

    native = job_block("phase1-native-run")
    assert "contents: read" in native
    assert "id-token: write" in native
    assert "https://artifacts.forge-ci.com" in native
    assert ".github/scripts/forge_artifact_transfer.py fetch" in native
    assert "--oidc" in native
    assert "--extract" in native
    assert "--dest phase1-package" in native
    # A consumer-only retry on attempt 2 still needs the producer's attempt 1.
    # Each matrix row must expose its own output regardless of completion order.
    artifacts = set(re.findall(r"^ +artifact: (.+)$", cross, re.MULTILINE))
    assert artifacts == {"phase1-tests-windows-msvc", "phase1-tests-macos-arm64"}
    assert artifacts == set(re.findall(r"^ +artifact: (.+)$", native, re.MULTILINE))
    for artifact in artifacts:
        expected = (
            f"{artifact}: "
            + "${{ steps.forge_artifact_handoff.outputs."
            + artifact
            + " }}"
        )
        assert expected in cross
    assert 'echo "${{ matrix.artifact }}=$GITHUB_RUN_ATTEMPT"' in cross
    assert (
        "PRODUCER_ATTEMPT: ${{ needs.phase1-cross-build.outputs[matrix.artifact] }}"
        in native
    )
    assert "if: needs.phase1-cross-build.outputs[matrix.artifact] != ''" in native
    assert "${GITHUB_RUN_ATTEMPT}" not in native
    assert (
        'key="reld/${GITHUB_RUN_ID}/${PRODUCER_ATTEMPT}/${{ matrix.artifact }}.tar"'
        in native
    )
    assert "steps.forge_artifact_fetch.outputs.fetched != 'true'" in native
    assert "actions/download-artifact@v4" in native

    assert '"phase1-cross-build"' in ci_toml
    assert '"phase1-native-run"' in ci_toml


def test_reld_phase1_package_layout_and_fetch_dest_alias(tmp_path: Path) -> None:
    parsed = MOD._build_parser().parse_args(
        [
            "fetch",
            "--oidc",
            "--extract",
            "--dest",
            "phase1-package",
            "--key",
            "reld/123/1/phase1-tests-windows-msvc.tar",
        ]
    )
    assert parsed.out == "phase1-package"
    assert parsed.oidc is True
    assert parsed.extract is True

    pkg = tmp_path / "package"
    pkg.mkdir()
    (pkg / "phase1-tests.tar.zst").write_bytes(b"nextest-archive-payload")
    (pkg / "reld.exe").write_bytes(b"MZ-reld")
    (pkg / "reld-link.exe").write_bytes(b"MZ-reld-link")

    out_tar = tmp_path / "phase1.tar"
    MOD.pack_tar(
        pkg,
        [Path("phase1-tests.tar.zst"), Path("reld.exe"), Path("reld-link.exe")],
        out_tar,
    )

    dest = tmp_path / "phase1-package"
    MOD.safe_extract_tar(out_tar, dest)
    assert (dest / "phase1-tests.tar.zst").read_bytes() == b"nextest-archive-payload"
    assert (dest / "reld.exe").read_bytes() == b"MZ-reld"
    assert (dest / "reld-link.exe").read_bytes() == b"MZ-reld-link"


def test_native_compress_forwarding_and_v04_fallback(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    dist = tmp_path / "dist"
    dist.mkdir()
    (dist / "package.tar").write_bytes(b"pkg")
    monkeypatch.chdir(tmp_path)

    parsed_default = MOD._build_parser().parse_args(
        ["handoff", "--key", "soldr/1/1/a.tar", "--path", "dist/package.tar"]
    )
    assert parsed_default.compress == "auto"

    parsed_zstd = MOD._build_parser().parse_args(
        [
            "handoff",
            "--key",
            "soldr/1/1/a.tar",
            "--path",
            "dist/package.tar",
            "--compress",
            "zstd",
        ]
    )
    assert parsed_zstd.compress == "zstd"

    ho_args = argparse.Namespace(
        key="soldr/1/1/foo.tar",
        base_dir="dist",
        paths=["dist/package.tar"],
        daemon_url="http://172.17.0.1:7891",
        cache_url="https://artifacts.forge-ci.com",
        token="up-tok",
        ttl_secs=86400,
        priority="normal",
        compress="auto",
        force_python=False,
    )
    # v0.4.0 binary: --compress absent -> omitted cleanly
    cmd_v04 = MOD._build_native_handoff_cmd(
        "/usr/local/bin/forge-artifact",
        ho_args,
        supports_priority=True,
        supports_compress=False,
    )
    assert "--compress" not in cmd_v04

    # v0.5.0+ binary: --compress supported -> forwarded with value
    cmd_v05 = MOD._build_native_handoff_cmd(
        "/usr/local/bin/forge-artifact",
        ho_args,
        supports_priority=True,
        supports_compress=True,
    )
    assert cmd_v05[-2:] == ["--compress", "auto"]

    ho_none = argparse.Namespace(**{**vars(ho_args), "compress": "none"})
    cmd_none = MOD._build_native_handoff_cmd(
        "/usr/local/bin/forge-artifact",
        ho_none,
        supports_priority=True,
        supports_compress=True,
    )
    assert cmd_none[-2:] == ["--compress", "none"]

    # Exercise real subprocess --help probe for v0.4 vs v0.5 stubs
    stub_v04 = tmp_path / "forge-artifact-v04"
    stub_v04.write_text("#!/bin/sh\necho '  --priority <PRIORITY>'\n", encoding="utf-8")
    stub_v04.chmod(0o755)
    assert not MOD._native_subcommand_supports_flag(
        str(stub_v04), "handoff", "--compress"
    )

    stub_v05 = tmp_path / "forge-artifact-v05"
    stub_v05.write_text(
        "#!/bin/sh\necho '  --priority <PRIORITY>'\necho '  --compress <MODE>'\n",
        encoding="utf-8",
    )
    stub_v05.chmod(0o755)
    assert MOD._native_subcommand_supports_flag(str(stub_v05), "handoff", "--compress")


def test_direct_r2_handoff_telemetry_normalization(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    cases = [
        {"via": "direct_r2", "size_bytes": 1111},
        {"via": "direct-r2", "size_bytes": 2222},
        {"mode": "direct_r2", "size_bytes": 3333},
        {"mode": "direct-r2", "size_bytes": 4444},
        {"via": "direct_upload", "mode": "direct_r2", "size_bytes": 5555},
    ]
    for payload in cases:
        telem = MOD._parse_native_handoff_telemetry(json.dumps(payload), "direct")
        assert telem.mode == "direct-r2", payload
        assert telem.size_bytes == payload["size_bytes"]

    monkeypatch.setattr(
        MOD, "_native_subcommand_supports_flag", lambda _n, _s, _f: False
    )
    args = argparse.Namespace(
        key="soldr/80/1/r2.tar",
        base_dir=None,
        paths=["a.bin"],
        daemon_url=None,
        cache_url="https://artifacts.forge-ci.com",
        token="up-tok",
        ttl_secs=86400,
        force_python=False,
    )

    def fake_run_r2(_cmd: list[str]) -> object:
        payload = json.dumps(
            {"via": "direct_r2", "key": "soldr/80/1/r2.tar", "size_bytes": 424242}
        )
        print(payload)
        return MOD.NativeRunResult(returncode=0, stdout=payload, elapsed_ms=77)

    monkeypatch.setattr(MOD, "_run_native_cmd", fake_run_r2)
    assert MOD._run_native_handoff("/usr/local/bin/forge-artifact", args) == 0
    out = capsys.readouterr().out
    assert (
        "[forge-artifact] action=handoff mode=direct-r2 "
        "key=soldr/80/1/r2.tar handoff_ms=77 bytes=424242 sha256_ok=true"
    ) in out


@dataclass
class _OidcMockState:
    oidc_requests: list[tuple[str, str | None]]
    exchange_jwts: list[str]
    auth_headers: list[str | None]
    expected_req_token: str = "gh-oidc-req-secret"
    issued_jwt: str = "eyJhbGciOiJSUzI1NiJ9.mock-jwt.sig"
    exchanged_token: str = "fo1.run-scoped-ephemeral-secret"
    fail_oidc: bool = False
    fail_exchange: bool = False
    purge_status: int = 200
    purge_paths: list[str] | None = None


class _OidcMockServer(http.server.ThreadingHTTPServer):
    state: _OidcMockState


class _OidcMockHandler(http.server.BaseHTTPRequestHandler):
    def log_message(self, format: str, *args: object) -> None:
        return

    def _state(self) -> _OidcMockState:
        assert isinstance(self.server, _OidcMockServer)
        return self.server.state

    def _send_json(self, status: int, body: dict[str, object]) -> None:
        raw = json.dumps(body).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def do_GET(self) -> None:
        st = self._state()
        if not self.path.startswith("/gh-oidc"):
            self._send_json(404, {"error": "not found"})
            return
        st.oidc_requests.append((self.path, self.headers.get("Authorization")))
        if st.fail_oidc:
            self._send_json(500, {"error": "oidc unavailable"})
            return
        if self.headers.get("Authorization") != f"Bearer {st.expected_req_token}":
            self._send_json(401, {"error": "unauthorized"})
            return
        self._send_json(200, {"value": st.issued_jwt})

    def do_POST(self) -> None:
        st = self._state()
        length = int(self.headers.get("Content-Length", "0"))
        raw = self.rfile.read(length)
        if self.path != "/v1/auth/oidc":
            self._send_json(404, {"error": "not found"})
            return
        if st.fail_exchange:
            self._send_json(403, {"error": "invalid oidc jwt"})
            return
        payload = json.loads(raw.decode("utf-8"))
        st.exchange_jwts.append(payload["token"])
        self._send_json(200, {"token": st.exchanged_token})

    def do_PUT(self) -> None:
        st = self._state()
        length = int(self.headers.get("Content-Length", "0"))
        body = self.rfile.read(length)
        st.auth_headers.append(self.headers.get("Authorization"))
        sha = hashlib.sha256(body).hexdigest()
        self._send_json(200, {"size_bytes": len(body), "sha256": sha})

    def do_DELETE(self) -> None:
        st = self._state()
        st.auth_headers.append(self.headers.get("Authorization"))
        if st.purge_paths is not None:
            st.purge_paths.append(self.path)
        if st.purge_status != 200:
            self._send_json(st.purge_status, {"error": "purge boom"})
            return
        self._send_json(200, {"deleted": 7, "bytes_reclaimed": 1048576})


def _start_oidc_and_cache_server(
    state: _OidcMockState,
) -> tuple[_OidcMockServer, str]:
    srv = _OidcMockServer(("127.0.0.1", 0), _OidcMockHandler)
    srv.state = state
    port = srv.server_address[1]
    thread = threading.Thread(target=srv.serve_forever, daemon=True)
    thread.start()
    return srv, f"http://127.0.0.1:{port}"


def test_exchange_github_oidc_token_and_resolution_fallback(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    req_secret = "gh-oidc-req-secret"
    jwt_secret = "eyJhbGciOiJSUzI1NiJ9.mock-jwt.sig"
    fo1_secret = "fo1.run-scoped-ephemeral-secret"
    static_secret = "static-fallback-secret"

    state = _OidcMockState(
        oidc_requests=[],
        exchange_jwts=[],
        auth_headers=[],
        expected_req_token=req_secret,
        issued_jwt=jwt_secret,
        exchanged_token=fo1_secret,
    )
    srv, base_url = _start_oidc_and_cache_server(state)
    try:
        monkeypatch.setenv(
            "ACTIONS_ID_TOKEN_REQUEST_URL", f"{base_url}/gh-oidc?api-version=2.0"
        )
        monkeypatch.setenv("ACTIONS_ID_TOKEN_REQUEST_TOKEN", req_secret)
        monkeypatch.delenv("FORGE_ARTIFACT_USE_OIDC", raising=False)

        # Direct exchange helper appends &audience=<url_encoded cache_url>
        tok = MOD.exchange_github_oidc_token(f"{base_url}/")
        assert tok == fo1_secret
        assert state.exchange_jwts == [jwt_secret]
        req_path, req_auth = state.oidc_requests[-1]
        assert req_auth == f"Bearer {req_secret}"
        assert "api-version=2.0&audience=" in req_path
        assert "http%3A%2F%2F127.0.0.1%3A" in req_path

        # URL without query string uses ?audience=...
        monkeypatch.setenv("ACTIONS_ID_TOKEN_REQUEST_URL", f"{base_url}/gh-oidc")
        assert (
            MOD.exchange_github_oidc_token(base_url, audience="custom-aud")
            == fo1_secret
        )
        assert state.oidc_requests[-1][0] == "/gh-oidc?audience=custom-aud"

        # Auto-OIDC when --token is omitted and OIDC env vars are present
        dist = tmp_path / "dist"
        dist.mkdir()
        (dist / "a.bin").write_bytes(b"payload")
        ho_auto = argparse.Namespace(
            key="soldr/1/1/auto.tar",
            paths=[str(dist / "a.bin")],
            base_dir=str(dist),
            daemon_url=None,
            cache_url=base_url,
            token=None,
            oidc=False,
            ttl_secs=60,
            force_python=True,
        )
        assert MOD.cmd_handoff(ho_auto) == 0
        assert state.auth_headers[-1] == f"Bearer {fo1_secret}"

        # FORGE_ARTIFACT_USE_OIDC=1 prefers OIDC over static token
        monkeypatch.setenv("FORGE_ARTIFACT_USE_OIDC", "1")
        ho_env = argparse.Namespace(**{**vars(ho_auto), "token": static_secret})
        assert MOD.cmd_handoff(ho_env) == 0
        assert state.auth_headers[-1] == f"Bearer {fo1_secret}"

        # When OIDC fails and static token is set, gracefully fall back and never leak tokens
        state.fail_exchange = True
        ho_fallback = argparse.Namespace(
            **{**vars(ho_auto), "token": static_secret, "oidc": True}
        )
        assert MOD.cmd_handoff(ho_fallback) == 0
        assert state.auth_headers[-1] == f"Bearer {static_secret}"
        captured = capsys.readouterr()
        assert "falling back to static token" in captured.err
        combined = captured.out + captured.err
        for secret in (req_secret, jwt_secret, fo1_secret, static_secret):
            assert secret not in combined
    finally:
        srv.shutdown()
        srv.server_close()


def test_purge_prefix_success_oidc_and_best_effort(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    req_secret = "gh-oidc-req-secret"
    fo1_secret = "fo1.purge-scoped-secret"
    state = _OidcMockState(
        oidc_requests=[],
        exchange_jwts=[],
        auth_headers=[],
        expected_req_token=req_secret,
        exchanged_token=fo1_secret,
        purge_paths=[],
    )
    srv, base_url = _start_oidc_and_cache_server(state)
    try:
        monkeypatch.delenv("ACTIONS_ID_TOKEN_REQUEST_URL", raising=False)
        monkeypatch.delenv("ACTIONS_ID_TOKEN_REQUEST_TOKEN", raising=False)
        monkeypatch.delenv("FORGE_ARTIFACT_USE_OIDC", raising=False)

        # Static token purge-prefix via CLI main()
        rc = MOD.main(
            [
                "purge-prefix",
                "--cache-url",
                base_url,
                "--prefix",
                "soldr/12345/",
                "--token",
                "purge-tok",
            ]
        )
        assert rc == 0
        assert state.purge_paths == ["/v1/artifacts/prefix/soldr/12345/"]
        assert state.auth_headers[-1] == "Bearer purge-tok"
        out = capsys.readouterr().out.strip()
        assert out == (
            "[forge-artifact] action=purge-prefix mode=r2 "
            "prefix=soldr/12345/ deleted=7 bytes_reclaimed=1048576"
        )

        # OIDC purge-prefix via CLI main()
        monkeypatch.setenv("ACTIONS_ID_TOKEN_REQUEST_URL", f"{base_url}/gh-oidc")
        monkeypatch.setenv("ACTIONS_ID_TOKEN_REQUEST_TOKEN", req_secret)
        rc_oidc = MOD.main(
            [
                "purge-prefix",
                "--cache-url",
                base_url,
                "--prefix",
                "soldr/99999/",
                "--oidc",
            ]
        )
        assert rc_oidc == 0
        assert state.auth_headers[-1] == f"Bearer {fo1_secret}"
        assert "prefix=soldr/99999/ deleted=7 bytes_reclaimed=1048576" in (
            capsys.readouterr().out
        )

        # HTTP 500 without --best-effort raises
        state.purge_status = 500
        with pytest.raises(RuntimeError, match="purge-prefix HTTP 500"):
            MOD.main(
                [
                    "purge-prefix",
                    "--cache-url",
                    base_url,
                    "--prefix",
                    "soldr/12345/",
                    "--token",
                    "purge-tok",
                ]
            )

        # HTTP 500 with --best-effort logs warning and exits 0
        rc_be = MOD.main(
            [
                "purge-prefix",
                "--cache-url",
                base_url,
                "--prefix",
                "soldr/12345/",
                "--token",
                "purge-tok",
                "--best-effort",
            ]
        )
        assert rc_be == 0
        captured = capsys.readouterr()
        assert "--best-effort" in captured.err
        assert "purge-tok" not in captured.err

        # OIDC failure with --best-effort also exits 0 without leaking secrets
        state.fail_oidc = True
        rc_oidc_be = MOD.main(
            [
                "purge-prefix",
                "--cache-url",
                base_url,
                "--prefix",
                "soldr/12345/",
                "--oidc",
                "--best-effort",
            ]
        )
        assert rc_oidc_be == 0
        captured_oidc = capsys.readouterr()
        assert "--best-effort" in captured_oidc.err
        assert req_secret not in captured_oidc.err
        assert fo1_secret not in captured_oidc.err
    finally:
        srv.shutdown()
        srv.server_close()

    # After server shutdown, network connection error with --best-effort also exits 0
    rc_net_be = MOD.main(
        [
            "purge-prefix",
            "--cache-url",
            base_url,
            "--prefix",
            "soldr/12345/",
            "--token",
            "purge-tok",
            "--best-effort",
        ]
    )
    assert rc_net_be == 0
    net_err = capsys.readouterr().err
    assert "--best-effort" in net_err
    assert "purge-tok" not in net_err


def test_native_fetch_receives_oidc_resolved_token(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fo1_secret = "fo1.native-fetch-oidc-token"
    state = _OidcMockState(
        oidc_requests=[],
        exchange_jwts=[],
        auth_headers=[],
        exchanged_token=fo1_secret,
    )
    srv, base_url = _start_oidc_and_cache_server(state)
    try:
        monkeypatch.setenv("ACTIONS_ID_TOKEN_REQUEST_URL", f"{base_url}/gh-oidc")
        monkeypatch.setenv("ACTIONS_ID_TOKEN_REQUEST_TOKEN", state.expected_req_token)
        monkeypatch.delenv("FORGE_ARTIFACT_USE_OIDC", raising=False)
        monkeypatch.setattr(
            MOD.shutil, "which", lambda _name: "/usr/local/bin/forge-artifact"
        )
        monkeypatch.setattr(
            MOD, "_native_subcommand_supports_flag", lambda _n, _s, _f: False
        )
        captured_cmds: list[list[str]] = []

        def fake_native_fetch(cmd: list[str]) -> object:
            captured_cmds.append(cmd)
            payload = json.dumps({"mode": "r2_direct", "size_bytes": 123})
            return MOD.NativeRunResult(returncode=0, stdout=payload, elapsed_ms=10)

        monkeypatch.setattr(MOD, "_run_native_cmd", fake_native_fetch)
        fe_args = argparse.Namespace(
            key="soldr/1/1/x.tar",
            out=str(tmp_path / "out"),
            extract=True,
            daemon_url=None,
            cache_url=base_url,
            token=None,
            oidc=True,
            wait_secs=30,
            force_python=False,
        )
        assert MOD.cmd_fetch(fe_args) == 0
        assert len(captured_cmds) == 1
        tok_idx = captured_cmds[0].index("--token")
        assert captured_cmds[0][tok_idx + 1] == fo1_secret
    finally:
        srv.shutdown()
        srv.server_close()


@dataclass
class _DirectR2MockState:
    lock: threading.Lock
    base_url: str
    init_mode: (
        str  # "direct_r2", "relay_chunked", or HTTP status string like "404"/"501"
    )
    part_size: int
    init_requests: list[tuple[str, str | None, dict[str, object]]]
    part_puts: list[tuple[int, str | None, bytes]]
    complete_requests: list[tuple[str, str | None, dict[str, object]]]
    relay_uploads: list[tuple[str, str | None, bytes]]
    fail_part_once: set[int]


class _DirectR2MockServer(http.server.ThreadingHTTPServer):
    state: _DirectR2MockState


class _DirectR2MockHandler(http.server.BaseHTTPRequestHandler):
    def log_message(self, format: str, *args: object) -> None:
        return

    def _state(self) -> _DirectR2MockState:
        assert isinstance(self.server, _DirectR2MockServer)
        return self.server.state

    def _send_json(self, status: int, body: dict[str, object]) -> None:
        raw = json.dumps(body).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def _handle_init(self, st: _DirectR2MockState, payload: dict[str, object]) -> None:
        key = self.path.removeprefix("/v1/direct-r2/init/")
        with st.lock:
            st.init_requests.append((key, self.headers.get("Authorization"), payload))
            mode = st.init_mode
        if mode.isdigit():
            self._send_json(int(mode), {"error": f"status {mode}"})
            return
        if mode == "relay_chunked":
            self._send_json(
                200,
                {"mode": "relay_chunked", "key": key, "reason": "waiter_attached"},
            )
            return
        size_bytes = int(str(payload["size_bytes"]))
        parts: list[dict[str, object]] = []
        offset = 0
        part_num = 1
        while offset < size_bytes:
            chunk_len = min(st.part_size, size_bytes - offset)
            parts.append(
                {
                    "part_number": part_num,
                    "offset": offset,
                    "size": chunk_len,
                    "url": f"{st.base_url}/r2-part/{part_num}?X-Amz-Signature=mock",
                }
            )
            offset += chunk_len
            part_num += 1
        self._send_json(
            200,
            {
                "mode": "direct_r2",
                "key": key,
                "upload_id": "up-direct-1",
                "r2_upload_id": "r2-mp-1",
                "part_size": st.part_size,
                "parts": parts,
                "expires_at": "2099-01-01T00:00:00Z",
            },
        )

    def _handle_complete(
        self, st: _DirectR2MockState, payload: dict[str, object]
    ) -> None:
        key = self.path.removeprefix("/v1/direct-r2/complete/")
        with st.lock:
            st.complete_requests.append(
                (key, self.headers.get("Authorization"), payload)
            )
        self._send_json(
            200,
            {
                "key": key,
                "upload_id": payload["upload_id"],
                "state": "ready",
                "size_bytes": payload.get("size_bytes", 0),
                "sha256": payload.get("sha256", ""),
                "expires_at": "2099-01-01T00:00:00Z",
            },
        )

    def do_POST(self) -> None:
        st = self._state()
        length = int(self.headers.get("Content-Length", "0"))
        payload = json.loads(self.rfile.read(length).decode("utf-8"))
        if self.path.startswith("/v1/direct-r2/init/"):
            self._handle_init(st, payload)
            return
        if self.path.startswith("/v1/direct-r2/complete/"):
            self._handle_complete(st, payload)
            return
        self._send_json(404, {"error": "not found"})

    def do_PUT(self) -> None:
        st = self._state()
        length = int(self.headers.get("Content-Length", "0"))
        body = self.rfile.read(length)
        if self.path.startswith("/r2-part/"):
            part_str = self.path.removeprefix("/r2-part/").split("?")[0]
            part_num = int(part_str)
            with st.lock:
                st.part_puts.append((part_num, self.headers.get("Authorization"), body))
                should_fail = part_num in st.fail_part_once
                if should_fail:
                    st.fail_part_once.remove(part_num)
            if should_fail:
                self._send_json(503, {"error": "transient r2 hiccup"})
                return
            etag = f'"{hashlib.md5(body).hexdigest()}"'
            self.send_response(200)
            self.send_header("ETag", etag)
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        if self.path.startswith("/v1/upload/"):
            key = self.path.removeprefix("/v1/upload/")
            with st.lock:
                st.relay_uploads.append((key, self.headers.get("Authorization"), body))
            sha = hashlib.sha256(body).hexdigest()
            self._send_json(200, {"size_bytes": len(body), "sha256": sha})
            return
        self._send_json(404, {"error": "not found"})


def _start_direct_r2_server(
    *, init_mode: str = "direct_r2", part_size: int = 4096
) -> tuple[_DirectR2MockServer, _DirectR2MockState]:
    state = _DirectR2MockState(
        lock=threading.Lock(),
        base_url="",
        init_mode=init_mode,
        part_size=part_size,
        init_requests=[],
        part_puts=[],
        complete_requests=[],
        relay_uploads=[],
        fail_part_once=set(),
    )
    srv = _DirectR2MockServer(("127.0.0.1", 0), _DirectR2MockHandler)
    state.base_url = f"http://127.0.0.1:{srv.server_address[1]}"
    srv.state = state
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv, state


def test_python_direct_r2_multipart_upload_no_auth_on_presigned_and_telemetry(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    srv, state = _start_direct_r2_server(init_mode="direct_r2", part_size=4096)
    state.fail_part_once.add(2)  # Force retry + backoff on part 2
    try:
        monkeypatch.setattr(MOD, "DIRECT_R2_MIN_BYTES", 1024)
        monkeypatch.setattr(MOD, "DIRECT_R2_INITIAL_BACKOFF_SECS", 0.01)

        dist = tmp_path / "dist"
        dist.mkdir()
        (dist / "large.bin").write_bytes(b"direct-r2-multipart-payload!" * 600)

        key = "reld/90/1/hosted-bundle.tar"
        ho_args = argparse.Namespace(
            key=key,
            paths=[str(dist / "large.bin")],
            base_dir=str(dist),
            daemon_url=None,
            cache_url=state.base_url,
            token="upload-secret",
            ttl_secs=7200,
            force_python=True,
        )
        assert MOD.cmd_handoff(ho_args) == 0

        # Zero bytes went through Render relay PUT /v1/upload
        assert state.relay_uploads == []
        assert len(state.init_requests) == 1
        init_key, init_auth, init_payload = state.init_requests[0]
        assert init_key == key
        assert init_auth == "Bearer upload-secret"
        assert init_payload["content_type"] == "application/octet-stream"
        assert init_payload["ttl_secs"] == 7200

        # Presigned PUTs MUST carry ZERO Authorization header; part 2 retried once
        assert len(state.part_puts) >= 4
        part_bodies: dict[int, bytes] = {}
        for part_num, auth_hdr, body in state.part_puts:
            assert auth_hdr is None, f"presigned PUT leaked auth header: {auth_hdr!r}"
            part_bodies[part_num] = body

        reassembled = b"".join(part_bodies[n] for n in sorted(part_bodies))
        assert len(reassembled) == init_payload["size_bytes"]
        assert hashlib.sha256(reassembled).hexdigest() == init_payload["sha256"]

        # Complete request carries upload_id, r2_upload_id, sorted parts with ETags, sha256
        assert len(state.complete_requests) == 1
        comp_key, comp_auth, comp_payload = state.complete_requests[0]
        assert comp_key == key
        assert comp_auth == "Bearer upload-secret"
        assert comp_payload["upload_id"] == "up-direct-1"
        assert comp_payload["r2_upload_id"] == "r2-mp-1"
        assert comp_payload["sha256"] == init_payload["sha256"]
        expected_parts = [
            {
                "part_number": n,
                "etag": f'"{hashlib.md5(part_bodies[n]).hexdigest()}"',
            }
            for n in sorted(part_bodies)
        ]
        assert comp_payload["parts"] == expected_parts

        out = capsys.readouterr().out.strip()
        assert re.fullmatch(
            rf"\[forge-artifact\] action=handoff mode=direct-r2 "
            rf"key={re.escape(key)} handoff_ms=\d+ bytes={len(reassembled)} "
            rf"sha256_ok=true",
            out,
        ), f"unexpected direct-r2 telemetry: {out!r}"
    finally:
        srv.shutdown()
        srv.server_close()


def test_python_direct_r2_fallbacks_relay_chunked_and_http_unsupported(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    srv, state = _start_direct_r2_server(init_mode="relay_chunked", part_size=4096)
    try:
        monkeypatch.setattr(MOD, "DIRECT_R2_MIN_BYTES", 1024)
        tar_path = tmp_path / "payload.tar"
        payload = b"fallback-payload" * 200
        tar_path.write_bytes(payload)

        for idx, init_mode in enumerate(("relay_chunked", "404", "405", "501")):
            state.init_mode = init_mode
            key = f"reld/90/{idx}/fb.tar"
            res = MOD.upload_direct_streaming(
                state.base_url, "up-tok", key, tar_path, ttl_secs=3600
            )
            assert res.mode == "direct"
            assert res.size_bytes == len(payload)
            assert state.relay_uploads[-1] == (key, "Bearer up-tok", payload)
            assert state.part_puts == []
            assert state.complete_requests == []

        # Below DIRECT_R2_MIN_BYTES skips /v1/direct-r2/init completely
        init_count_before = len(state.init_requests)
        monkeypatch.setattr(MOD, "DIRECT_R2_MIN_BYTES", len(payload) + 1)
        res_small = MOD.upload_direct_streaming(
            state.base_url, "up-tok", "reld/90/small.tar", tar_path, ttl_secs=3600
        )
        assert res_small.mode == "direct"
        assert len(state.init_requests) == init_count_before

        # End-to-end cmd_handoff with relay_chunked emits mode=direct
        monkeypatch.setattr(MOD, "DIRECT_R2_MIN_BYTES", 1024)
        state.init_mode = "relay_chunked"
        ho = argparse.Namespace(
            key="reld/90/relay/ho.tar",
            paths=[str(tar_path)],
            base_dir=str(tmp_path),
            daemon_url=None,
            cache_url=state.base_url,
            token="up-tok",
            ttl_secs=3600,
            force_python=True,
        )
        assert MOD.cmd_handoff(ho) == 0
        out = capsys.readouterr().out.strip()
        assert "action=handoff mode=direct key=reld/90/relay/ho.tar" in out
    finally:
        srv.shutdown()
        srv.server_close()


def test_download_plain_retries_transient_500_and_truncation_and_fails_fast_on_403(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    payload = b"presigned-r2-artifact-body-" * 512
    expected_sha = hashlib.sha256(payload).hexdigest()
    plan: dict[str, list[str]] = {
        "/transient500": ["500", "500", "ok"],
        "/truncated": ["truncate", "ok"],
        "/forbidden": ["403", "ok"],
    }
    hit_counts: dict[str, int] = {"/transient500": 0, "/truncated": 0, "/forbidden": 0}

    class Handler(http.server.BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: object) -> None:
            return

        def do_GET(self) -> None:
            route = self.path.split("?", 1)[0]
            if route not in plan:
                self.send_response(404)
                self.end_headers()
                return
            idx = hit_counts[route]
            hit_counts[route] += 1
            action = plan[route][min(idx, len(plan[route]) - 1)]
            if action in ("500", "403"):
                body = f"error {action}".encode("utf-8")
                self.send_response(int(action))
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                return
            if action == "truncate":
                self.send_response(200)
                self.send_header("Content-Length", str(len(payload)))
                self.end_headers()
                self.wfile.write(payload[:128])
                self.wfile.flush()
                return
            self.send_response(200)
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)

    srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    port = srv.server_address[1]
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    sleeps: list[float] = []
    monkeypatch.setattr(MOD.time, "sleep", sleeps.append)
    try:
        base = f"http://127.0.0.1:{port}"
        sig_secret = "super-secret-amz-sig-xyz"

        # Case 1: Two consecutive HTTP 500s -> succeeds on attempt 3 with exact SHA-256
        out_500 = tmp_path / "r2_500.tar"
        res_500 = MOD._download_plain(
            f"{base}/transient500?X-Amz-Signature={sig_secret}", out_500, max_retries=5
        )
        assert hit_counts["/transient500"] == 3
        assert res_500 == MOD.DownloadResult(
            size_bytes=len(payload), sha256=expected_sha, mode="redirect-r2"
        )
        assert out_500.read_bytes() == payload
        assert sleeps == [0.5, 1.0]
        err = capsys.readouterr().err
        assert "HTTP 500" in err
        assert sig_secret not in err

        # Case 2: Mid-stream IncompleteRead resets file & hasher on retry
        sleeps.clear()
        out_trunc = tmp_path / "r2_trunc.tar"
        res_trunc = MOD._download_plain(f"{base}/truncated", out_trunc, max_retries=5)
        assert hit_counts["/truncated"] == 2
        assert res_trunc.sha256 == expected_sha
        assert out_trunc.read_bytes() == payload
        assert sleeps == [0.5]

        # Case 3: Non-retryable HTTP 403 fails fast with zero retries and zero sleep
        sleeps.clear()
        out_403 = tmp_path / "r2_403.tar"
        with pytest.raises(MOD.urllib.error.HTTPError) as exc_info:
            MOD._download_plain(f"{base}/forbidden", out_403, max_retries=5)
        assert exc_info.value.code == 403
        assert hit_counts["/forbidden"] == 1
        assert sleeps == []
    finally:
        srv.shutdown()
        srv.server_close()


def test_acquire_lease_polls_409_direct_r2_until_ready() -> None:
    """HTTP 409 'uploading directly to R2' must poll past wait_secs until ready."""
    calls: list[int] = []
    responses = [
        MOD.HttpResponse(
            status=409,
            body_text=(
                '{"error":"k is uploading directly to R2; retry once ready",'
                '"code":"conflict"}'
            ),
        ),
        MOD.HttpResponse(
            status=409,
            body_text=(
                '{"error":"k is uploading directly to R2; retry once ready",'
                '"code":"conflict"}'
            ),
        ),
        MOD.HttpResponse(
            status=200,
            body_text='{"mode":"r2_direct","url":"https://r2.example/k","sha256":"abc"}',
        ),
    ]

    orig_req = MOD._http_json_request

    def fake_req(
        method: str,
        url: str,
        token: str | None = None,
        payload_json: str | None = None,
        timeout: float = 30.0,
    ) -> object:
        del method, url, token, payload_json, timeout
        idx = len(calls)
        calls.append(idx)
        return responses[min(idx, len(responses) - 1)]

    MOD._http_json_request = fake_req  # type: ignore[assignment]
    try:
        lease = MOD._acquire_lease(
            "https://artifacts.example",
            "reld/1/bundle.tar",
            "tok",
            wait_secs=0,
            direct_r2_min_wait_secs=5.0,
            poll_interval_secs=0.01,
        )
        assert lease.mode == "r2_direct"
        assert lease.url == "https://r2.example/k"
        assert len(calls) == 3

        # Unrelated HTTP 409 conflicts fail fast in 1 attempt
        calls.clear()
        responses[:] = [
            MOD.HttpResponse(
                status=409, body_text='{"error":"digest mismatch","code":"conflict"}'
            )
        ]
        with pytest.raises(RuntimeError, match="lease failed HTTP 409"):
            MOD._acquire_lease(
                "https://artifacts.example",
                "reld/1/bundle.tar",
                "tok",
                wait_secs=0,
                direct_r2_min_wait_secs=5.0,
                poll_interval_secs=0.01,
            )
        assert len(calls) == 1
    finally:
        MOD._http_json_request = orig_req  # type: ignore[assignment]


def test_fetch_of_a_half_open_key_falls_back_within_the_budget(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """A lease that answers 409 "directly to R2" forever must not hold the job."""
    clock = [1000.0]
    monkeypatch.setattr(MOD.time, "monotonic", lambda: clock[0])
    monkeypatch.setattr(
        MOD.time, "sleep", lambda s: clock.__setitem__(0, clock[0] + max(s, 1.0))
    )
    monkeypatch.setattr(MOD.shutil, "which", lambda _name: None)
    monkeypatch.setattr(
        MOD,
        "_http_json_request",
        lambda *_a, **_k: MOD.HttpResponse(
            status=409,
            body_text="k is uploading directly to R2; retry once ready",
        ),
    )
    rc = MOD.main(
        [
            "fetch",
            "--key",
            "x/1/2/replay.tar",
            "--out",
            str(tmp_path / "out"),
            "--cache-url",
            "https://artifacts.invalid",
            "--token",
            "t",
        ]
    )
    assert rc != 0
    assert clock[0] - 1000.0 < 100
    assert "::warning::Forge artifact fetch gave up" in capsys.readouterr().out
