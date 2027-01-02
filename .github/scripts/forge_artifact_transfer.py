#!/usr/bin/env python3
"""Cross-platform Forge CI streaming artifact transfer helper (forge-ci/forge-ci.com#81, #90).

Zero third-party dependencies (Python 3 stdlib only) so it runs identically on:
- Self-hosted Linux x86_64 Dell runners (streams packed `.tar` to local
  `forge-artifact daemon` via `PUT /v1/handoff/{key}` in <1s, or falls back to
  direct-to-R2 / direct streaming upload to `artifacts.forge-ci.com`)
- GitHub-hosted Linux, macOS, and Windows runners (authenticates via GitHub Actions
  OIDC exchange at `POST /v1/auth/oidc` with zero static secrets, uploads large
  artifacts via Direct-to-R2 presigned multipart or direct streaming, and fetches
  via presigned Cloudflare R2 URL / live cut-through stream with SHA-256 verification).
"""

from __future__ import annotations

import argparse
import concurrent.futures
import hashlib
import http.client
import json
import os
import shutil
import ssl
import subprocess
import sys
import tarfile
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import asdict, dataclass
from enum import Enum
from pathlib import Path
from typing import Protocol

_REPO_ROOT = Path(__file__).resolve().parents[2]
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

from ci._env import EnvKey, env_flag  # noqa: E402
from ci._env import get as env_get  # noqa: E402


class Priority(Enum):
    HIGH = "high"
    NORMAL = "normal"
    LOW = "low"


class CompressMode(Enum):
    AUTO = "auto"
    ZSTD = "zstd"
    NONE = "none"


class UploadMode(Enum):
    DIRECT = "direct"
    DIRECT_R2 = "direct-r2"
    DAEMON = "daemon"


class FetchMode(Enum):
    REDIRECT_R2 = "redirect-r2"
    STREAM_SPOOL = "stream-spool"
    LOCAL_LAN = "local-lan"


class LeaseMode(Enum):
    REDIRECT_R2 = "redirect_r2"
    STREAM_LEASE = "stream_lease"


class TransferCommand(Enum):
    HANDOFF = "handoff"
    FETCH = "fetch"
    PURGE_PREFIX = "purge-prefix"


class _ReadableStream(Protocol):
    def read(self, size: int = ...) -> bytes: ...
    def close(self) -> None: ...


CHUNK_SIZE = 64 * 1024
VALID_PRIORITIES = tuple(p.value for p in Priority)
DEFAULT_PRIORITY = Priority.NORMAL.value
VALID_COMPRESS_MODES = tuple(c.value for c in CompressMode)
DEFAULT_COMPRESS = CompressMode.AUTO.value
LOCAL_LAN_PROBE_TIMEOUT_SECS = 2.0
LOCAL_LAN_STREAM_TIMEOUT_SECS = 120.0
OIDC_TIMEOUT_SECS = 10.0
DIRECT_R2_MIN_BYTES = 8 * 1024 * 1024
DIRECT_R2_MAX_WORKERS = 3
DIRECT_R2_MAX_PART_RETRIES = 3
DIRECT_R2_INITIAL_BACKOFF_SECS = 0.25
DIRECT_R2_MAX_BACKOFF_SECS = 30.0
DOWNLOAD_PLAIN_MAX_RETRIES = 5
DOWNLOAD_PLAIN_INITIAL_BACKOFF_SECS = 0.5
DOWNLOAD_PLAIN_MAX_BACKOFF_SECS = 8.0
DOWNLOAD_PLAIN_RETRYABLE_STATUSES = frozenset({429, 500, 502, 503, 504})


@dataclass(frozen=True)
class FileDigest:
    size_bytes: int
    sha256: str


@dataclass(frozen=True)
class HttpResponse:
    status: int
    body_text: str


@dataclass(frozen=True)
class DaemonHandoffResult:
    size_bytes: int
    sha256: str


@dataclass(frozen=True)
class UploadResult:
    size_bytes: int
    sha256: str
    mode: str = UploadMode.DIRECT.value


@dataclass(frozen=True)
class DirectR2InitPayload:
    size_bytes: int
    sha256: str
    content_type: str = "application/octet-stream"
    ttl_secs: int | None = None

    def to_json(self) -> str:
        raw = asdict(self)
        if self.ttl_secs is None:
            raw.pop("ttl_secs", None)
        return json.dumps(raw)


@dataclass(frozen=True)
class DirectR2CompletePayload:
    upload_id: str
    r2_upload_id: str
    parts: tuple[DirectR2CompletedPart, ...]
    sha256: str
    size_bytes: int

    def to_json(self) -> str:
        return json.dumps(asdict(self))


@dataclass(frozen=True)
class DirectR2Part:
    part_number: int
    offset: int
    size: int
    url: str


@dataclass(frozen=True)
class DirectR2Session:
    upload_id: str
    r2_upload_id: str
    parts: tuple[DirectR2Part, ...]


@dataclass(frozen=True)
class DirectR2CompletedPart:
    part_number: int
    etag: str


@dataclass(frozen=True)
class StreamAttempt:
    redirect_url: str | None
    response: _ReadableStream | None


@dataclass(frozen=True)
class DownloadResult:
    size_bytes: int
    sha256: str
    mode: str


@dataclass(frozen=True)
class LocalLanFetchResult:
    size_bytes: int
    sha256: str


@dataclass(frozen=True)
class LeaseResponse:
    mode: str
    url: str | None
    stream_url: str | None
    sha256: str | None


@dataclass(frozen=True)
class NativeRunResult:
    returncode: int
    stdout: str
    elapsed_ms: int


@dataclass(frozen=True)
class NativeTelemetry:
    mode: str
    size_bytes: int


@dataclass(frozen=True)
class PurgePrefixResult:
    deleted: int
    bytes_reclaimed: int


def _default_daemon_url() -> str | None:
    return (
        env_get(EnvKey.FORGE_ARTIFACT_UPLOADER_URL)
        or env_get(EnvKey.FORGE_ARTIFACT_DAEMON_URL)
        or None
    )


def _default_use_oidc() -> bool:
    return env_flag(EnvKey.FORGE_ARTIFACT_USE_OIDC)


def _oidc_env_available() -> bool:
    return bool(
        _optional_str(env_get(EnvKey.ACTIONS_ID_TOKEN_REQUEST_URL))
        and _optional_str(env_get(EnvKey.ACTIONS_ID_TOKEN_REQUEST_TOKEN))
    )


def sha256_file(path: Path) -> FileDigest:
    h = hashlib.sha256()
    total = 0
    with path.open("rb") as f:
        while True:
            chunk = f.read(CHUNK_SIZE)
            if not chunk:
                break
            h.update(chunk)
            total += len(chunk)
    return FileDigest(size_bytes=total, sha256=h.hexdigest())


def pack_tar(base_dir: Path | None, paths: list[Path], out_tar: Path) -> None:
    with tarfile.open(out_tar, "w") as tf:
        for p in paths:
            abs_p = p if p.is_absolute() else ((base_dir / p) if base_dir else p)
            if not abs_p.exists():
                raise FileNotFoundError(f"artifact path does not exist: {abs_p}")
            if base_dir is not None:
                try:
                    arcname = abs_p.relative_to(base_dir).as_posix()
                except ValueError:
                    arcname = abs_p.name
            else:
                arcname = abs_p.name
            tf.add(abs_p, arcname=arcname, recursive=True)


def safe_extract_tar(tar_path: Path, dest_dir: Path) -> None:
    dest_dir.mkdir(parents=True, exist_ok=True)
    dest_resolved = dest_dir.resolve()
    with tarfile.open(tar_path, "r") as tf:
        for member in tf.getmembers():
            target = (dest_dir / member.name).resolve()
            if (
                not str(target).startswith(str(dest_resolved) + os.sep)
                and target != dest_resolved
            ):
                raise ValueError(f"refusing path traversal tar entry: {member.name}")
        if sys.version_info >= (3, 12):
            tf.extractall(dest_dir, filter="tar")
        else:
            tf.extractall(dest_dir)


def _open_http_conn(
    parsed: urllib.parse.ParseResult, timeout: float
) -> http.client.HTTPConnection:
    host = parsed.hostname or "127.0.0.1"
    if parsed.scheme == "https":
        port = parsed.port or 443
        return http.client.HTTPSConnection(
            host, port, timeout=timeout, context=ssl.create_default_context()
        )
    port = parsed.port or 80
    return http.client.HTTPConnection(host, port, timeout=timeout)


def _http_json_request(
    method: str,
    url: str,
    token: str | None = None,
    payload_json: str | None = None,
    timeout: float = 30.0,
) -> HttpResponse:
    data = payload_json.encode("utf-8") if payload_json is not None else None
    headers = {"Accept": "application/json"}
    if data is not None:
        headers["Content-Type"] = "application/json"
    if token:
        headers["Authorization"] = f"Bearer {token}"
    req = urllib.request.Request(url, data=data, method=method, headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read().decode("utf-8", "replace")
            return HttpResponse(status=resp.status, body_text=raw)
    except urllib.error.HTTPError as e:
        raw = e.read().decode("utf-8", "replace")
        return HttpResponse(status=e.code, body_text=raw)


def _optional_str(value: object) -> str | None:
    return value if isinstance(value, str) and value else None


def _optional_int(value: object) -> int | None:
    return value if isinstance(value, int) and not isinstance(value, bool) else None


def _first_int(mapping: dict[object, object], *keys: str) -> int:
    for key in keys:
        val = _optional_int(mapping.get(key))
        if val is not None:
            return val
    return 0


def _extract_json_str_field(body_text: str, field: str, context: str) -> str:
    try:
        parsed: object = json.loads(body_text) if body_text.strip() else {}
    except json.JSONDecodeError as exc:
        raise RuntimeError(f"{context} returned invalid JSON") from exc
    if not isinstance(parsed, dict):
        raise RuntimeError(f"{context} returned non-object JSON")
    value = _optional_str(parsed.get(field))
    if value is None:
        raise RuntimeError(f"{context} missing '{field}'")
    return value


def _build_oidc_request_url(base_req_url: str, audience: str) -> str:
    if base_req_url.endswith(("?", "&")):
        sep = ""
    elif "?" in base_req_url:
        sep = "&"
    else:
        sep = "?"
    query = urllib.parse.urlencode({"audience": audience})
    return f"{base_req_url}{sep}{query}"


def exchange_github_oidc_token(
    cache_url: str,
    audience: str | None = None,
    timeout_s: float = OIDC_TIMEOUT_SECS,
) -> str:
    """Exchange a GitHub Actions OIDC JWT for a run-scoped `fo1.*` bearer token."""
    req_url = _optional_str(env_get(EnvKey.ACTIONS_ID_TOKEN_REQUEST_URL))
    req_token = _optional_str(env_get(EnvKey.ACTIONS_ID_TOKEN_REQUEST_TOKEN))
    if not req_url or not req_token:
        raise RuntimeError(
            "GitHub Actions OIDC environment variables "
            "ACTIONS_ID_TOKEN_REQUEST_URL and ACTIONS_ID_TOKEN_REQUEST_TOKEN "
            "are required"
        )
    base = cache_url.rstrip("/")
    resolved_audience = audience if audience else base
    oidc_url = _build_oidc_request_url(req_url, resolved_audience)
    try:
        oidc_resp = _http_json_request(
            "GET", oidc_url, token=req_token, timeout=timeout_s
        )
    except urllib.error.URLError as exc:
        raise RuntimeError(f"GitHub OIDC token request failed: {exc.reason}") from exc
    if not (200 <= oidc_resp.status < 300):
        raise RuntimeError(f"GitHub OIDC token request failed: HTTP {oidc_resp.status}")
    jwt = _extract_json_str_field(oidc_resp.body_text, "value", "GitHub OIDC response")

    exchange_url = f"{base}/v1/auth/oidc"
    try:
        exchange_resp = _http_json_request(
            "POST",
            exchange_url,
            payload_json=json.dumps({"token": jwt}),
            timeout=timeout_s,
        )
    except urllib.error.URLError as exc:
        raise RuntimeError(f"OIDC token exchange failed: {exc.reason}") from exc
    if not (200 <= exchange_resp.status < 300):
        raise RuntimeError(f"OIDC token exchange failed: HTTP {exchange_resp.status}")
    return _extract_json_str_field(
        exchange_resp.body_text, "token", "OIDC exchange response"
    )


def _resolve_auth_token(args: argparse.Namespace) -> str | None:
    static_token = _optional_str(getattr(args, "token", None))
    use_oidc = bool(getattr(args, "oidc", False)) or _default_use_oidc()
    should_try_oidc = _oidc_env_available() and (use_oidc or not static_token)
    if not should_try_oidc:
        return static_token
    try:
        return exchange_github_oidc_token(args.cache_url)
    except Exception as exc:
        if static_token:
            print(
                f"forge-artifact: OIDC token exchange failed ({exc}); "
                "falling back to static token",
                file=sys.stderr,
            )
            return static_token
        raise


def _stream_put_file(
    url: str,
    tar_path: Path,
    headers: dict[str, str],
    timeout: float,
) -> HttpResponse:
    parsed = urllib.parse.urlparse(url)
    conn = _open_http_conn(parsed, timeout=timeout)
    path = parsed.path + (f"?{parsed.query}" if parsed.query else "")
    try:
        conn.putrequest("PUT", path)
        for k, v in headers.items():
            conn.putheader(k, v)
        conn.endheaders()
        with tar_path.open("rb") as f:
            while True:
                chunk = f.read(CHUNK_SIZE)
                if not chunk:
                    break
                conn.send(chunk)
        resp = conn.getresponse()
        body = resp.read().decode("utf-8", "replace")
        return HttpResponse(status=resp.status, body_text=body)
    finally:
        conn.close()


def _parse_direct_r2_part(item: object, file_size: int) -> DirectR2Part:
    if not isinstance(item, dict):
        raise RuntimeError("direct-r2/init part entry must be a JSON object")
    part_number = _optional_int(item.get("part_number"))
    offset = _optional_int(item.get("offset"))
    size = _optional_int(item.get("size"))
    url = _optional_str(item.get("url"))
    if (
        part_number is None
        or part_number < 1
        or offset is None
        or offset < 0
        or size is None
        or size <= 0
        or offset + size > file_size
        or url is None
    ):
        raise RuntimeError(f"invalid direct-r2 part descriptor: {item!r}")
    return DirectR2Part(part_number=part_number, offset=offset, size=size, url=url)


def _init_direct_r2_session(
    base: str,
    token: str | None,
    key: str,
    file_digest: FileDigest,
    ttl_secs: int | None,
) -> DirectR2Session | None:
    payload = DirectR2InitPayload(
        size_bytes=file_digest.size_bytes,
        sha256=file_digest.sha256,
        ttl_secs=ttl_secs,
    )
    resp = _http_json_request(
        "POST",
        f"{base}/v1/direct-r2/init/{key.lstrip('/')}",
        token=token,
        payload_json=payload.to_json(),
        timeout=30.0,
    )
    if resp.status in (404, 405, 501):
        return None
    if not (200 <= resp.status < 300):
        raise RuntimeError(f"direct-r2/init HTTP {resp.status}: {resp.body_text}")
    parsed: object = json.loads(resp.body_text) if resp.body_text.strip() else {}
    if not isinstance(parsed, dict):
        raise RuntimeError(f"invalid direct-r2/init JSON: {resp.body_text}")
    mode = _optional_str(parsed.get("mode"))
    if mode != "direct_r2":
        return None
    upload_id = _optional_str(parsed.get("upload_id"))
    r2_upload_id = _optional_str(parsed.get("r2_upload_id"))
    raw_parts = parsed.get("parts")
    if (
        not upload_id
        or not r2_upload_id
        or not isinstance(raw_parts, list)
        or not raw_parts
    ):
        raise RuntimeError(f"invalid direct-r2/init response: {resp.body_text}")
    parts = tuple(
        _parse_direct_r2_part(item, file_digest.size_bytes) for item in raw_parts
    )
    return DirectR2Session(
        upload_id=upload_id,
        r2_upload_id=r2_upload_id,
        parts=parts,
    )


def _put_direct_r2_part_once(
    tar_path: Path, part: DirectR2Part
) -> tuple[int, str | None, str]:
    parsed = urllib.parse.urlparse(part.url)
    conn = _open_http_conn(parsed, timeout=300.0)
    path = parsed.path + (f"?{parsed.query}" if parsed.query else "")
    try:
        # CRITICAL: zero Authorization header on presigned R2 URLs!
        conn.putrequest("PUT", path)
        conn.putheader("Content-Length", str(part.size))
        conn.endheaders()
        with tar_path.open("rb") as f:
            f.seek(part.offset)
            remaining = part.size
            while remaining > 0:
                chunk = f.read(min(CHUNK_SIZE, remaining))
                if not chunk:
                    raise RuntimeError(
                        f"short read on direct-r2 part {part.part_number}"
                    )
                conn.send(chunk)
                remaining -= len(chunk)
        resp = conn.getresponse()
        body = resp.read().decode("utf-8", "replace")
        raw_etag = resp.getheader("ETag")
        etag = (
            raw_etag.strip() if isinstance(raw_etag, str) and raw_etag.strip() else None
        )
        return resp.status, etag, body
    finally:
        conn.close()


def _attempt_direct_r2_part_put(
    tar_path: Path, part: DirectR2Part
) -> tuple[DirectR2CompletedPart | None, str | None]:
    try:
        status, etag, body = _put_direct_r2_part_once(tar_path, part)
    except (OSError, http.client.HTTPException) as exc:
        return None, f"network error: {exc}"
    if 200 <= status < 300:
        if etag:
            return DirectR2CompletedPart(part_number=part.part_number, etag=etag), None
        return None, "missing ETag header"
    if status in (400, 403, 404, 413):
        raise RuntimeError(f"direct-r2 part {part.part_number} HTTP {status}: {body}")
    return None, f"HTTP {status}: {body}"


def _upload_direct_r2_part(
    tar_path: Path,
    part: DirectR2Part,
    *,
    max_retries: int | None = None,
    initial_backoff: float | None = None,
) -> DirectR2CompletedPart:
    retries = DIRECT_R2_MAX_PART_RETRIES if max_retries is None else max_retries
    backoff = (
        DIRECT_R2_INITIAL_BACKOFF_SECS if initial_backoff is None else initial_backoff
    )
    last_err = "unknown error"
    for attempt in range(retries + 1):
        done, err = _attempt_direct_r2_part_put(tar_path, part)
        if done is not None:
            return done
        last_err = err or last_err
        if attempt < retries:
            time.sleep(backoff)
            backoff = min(backoff * 2.0, DIRECT_R2_MAX_BACKOFF_SECS)
    raise RuntimeError(
        f"direct-r2 part {part.part_number} failed after {retries} retries: {last_err}"
    )


def _upload_direct_r2_parts_concurrent(
    tar_path: Path,
    parts: tuple[DirectR2Part, ...],
    *,
    max_workers: int | None = None,
) -> list[DirectR2CompletedPart]:
    workers = DIRECT_R2_MAX_WORKERS if max_workers is None else max_workers
    worker_count = max(1, min(workers, len(parts)))
    completed: list[DirectR2CompletedPart] = []
    with concurrent.futures.ThreadPoolExecutor(max_workers=worker_count) as pool:
        futures = [
            pool.submit(_upload_direct_r2_part, tar_path, part) for part in parts
        ]
        try:
            for fut in concurrent.futures.as_completed(futures):
                completed.append(fut.result())
        except Exception:
            for fut in futures:
                fut.cancel()
            raise
    completed.sort(key=lambda p: p.part_number)
    return completed


def _complete_direct_r2_upload(
    base: str,
    token: str | None,
    key: str,
    session: DirectR2Session,
    completed_parts: list[DirectR2CompletedPart],
    file_digest: FileDigest,
) -> UploadResult:
    payload = DirectR2CompletePayload(
        upload_id=session.upload_id,
        r2_upload_id=session.r2_upload_id,
        parts=tuple(completed_parts),
        sha256=file_digest.sha256,
        size_bytes=file_digest.size_bytes,
    )
    resp = _http_json_request(
        "POST",
        f"{base}/v1/direct-r2/complete/{key.lstrip('/')}",
        token=token,
        payload_json=payload.to_json(),
        timeout=300.0,
    )
    if not (200 <= resp.status < 300):
        raise RuntimeError(f"direct-r2/complete HTTP {resp.status}: {resp.body_text}")
    parsed_body: object = json.loads(resp.body_text) if resp.body_text.strip() else {}
    if isinstance(parsed_body, dict):
        remote_sha = _optional_str(parsed_body.get("sha256"))
        if remote_sha and remote_sha.lower() != file_digest.sha256.lower():
            raise RuntimeError(
                f"upload SHA-256 mismatch: expected {file_digest.sha256}, "
                f"server reported {remote_sha}"
            )
    return UploadResult(
        size_bytes=file_digest.size_bytes,
        sha256=file_digest.sha256,
        mode=UploadMode.DIRECT_R2.value,
    )


def _try_upload_direct_r2(
    base: str,
    token: str | None,
    key: str,
    tar_path: Path,
    ttl_secs: int | None,
    file_digest: FileDigest,
    *,
    min_bytes: int | None = None,
) -> UploadResult | None:
    threshold = DIRECT_R2_MIN_BYTES if min_bytes is None else min_bytes
    if threshold <= 0 or file_digest.size_bytes < threshold:
        return None
    session = _init_direct_r2_session(base, token, key, file_digest, ttl_secs)
    if session is None:
        return None
    completed_parts = _upload_direct_r2_parts_concurrent(tar_path, session.parts)
    return _complete_direct_r2_upload(
        base, token, key, session, completed_parts, file_digest
    )


def upload_direct_streaming(
    cache_url: str,
    token: str | None,
    key: str,
    tar_path: Path,
    ttl_secs: int | None,
    digest: FileDigest | None = None,
    *,
    direct_r2_min_bytes: int | None = None,
) -> UploadResult:
    file_digest = digest if digest is not None else sha256_file(tar_path)
    base = cache_url.rstrip("/")
    direct_r2_res = _try_upload_direct_r2(
        base,
        token,
        key,
        tar_path,
        ttl_secs,
        file_digest,
        min_bytes=direct_r2_min_bytes,
    )
    if direct_r2_res is not None:
        return direct_r2_res

    headers = {
        "Content-Type": "application/octet-stream",
        "Content-Length": str(file_digest.size_bytes),
        "X-Artifact-Sha256": file_digest.sha256,
        "X-Artifact-Size": str(file_digest.size_bytes),
    }
    if token:
        headers["Authorization"] = f"Bearer {token}"
    if ttl_secs is not None:
        headers["X-Artifact-Ttl-Secs"] = str(ttl_secs)

    resp = _stream_put_file(
        f"{base}/v1/upload/{key.lstrip('/')}",
        tar_path,
        headers=headers,
        timeout=600.0,
    )
    if not (200 <= resp.status < 300):
        raise RuntimeError(f"direct upload HTTP {resp.status}: {resp.body_text}")
    parsed_body: object = json.loads(resp.body_text) if resp.body_text.strip() else {}
    if isinstance(parsed_body, dict):
        remote_sha = _optional_str(parsed_body.get("sha256"))
        if remote_sha and remote_sha.lower() != file_digest.sha256.lower():
            raise RuntimeError(
                f"upload SHA-256 mismatch: expected {file_digest.sha256}, "
                f"server reported {remote_sha}"
            )
    return UploadResult(
        size_bytes=file_digest.size_bytes,
        sha256=file_digest.sha256,
        mode="direct",
    )


def _normalize_native_path(base_dir: Path, raw_path: str) -> str:
    """Strip `base_dir` prefix for native `forge-artifact` (which joins `base_dir.join(p)`)."""
    candidate = Path(raw_path)
    try:
        return candidate.relative_to(base_dir).as_posix()
    except ValueError:
        pass
    resolved_base = base_dir.resolve()
    resolved_candidate = (
        candidate.resolve()
        if candidate.is_absolute()
        else (Path.cwd() / candidate).resolve()
    )
    if resolved_candidate.exists():
        try:
            return resolved_candidate.relative_to(resolved_base).as_posix()
        except ValueError:
            pass
    return raw_path


def _native_subcommand_supports_flag(native: str, subcmd: str, flag: str) -> bool:
    """Return True if ``<native> <subcmd> --help`` advertises ``flag``.

    Uses a temporary file rather than a subprocess pipe (PY-003) and fails
    closed (False) when the binary is absent or older (v0.3.0 vs v0.4.0+).
    """
    try:
        with tempfile.TemporaryFile(mode="w+b") as out_file:
            proc = subprocess.run(
                [native, subcmd, "--help"],
                stdout=out_file,
                stderr=subprocess.STDOUT,
                check=False,
                timeout=5.0,
            )
            out_file.seek(0)
            help_text = out_file.read().decode("utf-8", "replace")
    except (OSError, subprocess.TimeoutExpired):
        return False
    return proc.returncode == 0 and flag in help_text


def _maybe_append_native_flag(
    cmd: list[str],
    native: str,
    subcmd: str,
    flag: str,
    value: str,
    supported: bool | None = None,
) -> None:
    can_forward = (
        supported
        if supported is not None
        else _native_subcommand_supports_flag(native, subcmd, flag)
    )
    if can_forward:
        cmd += [flag, value]


def _build_native_handoff_cmd(
    native: str,
    args: argparse.Namespace,
    *,
    supports_priority: bool | None = None,
    supports_compress: bool | None = None,
    token: str | None = None,
) -> list[str]:
    cmd = [native, "handoff", "--key", args.key, "--cache-url", args.cache_url]
    base_dir = Path(args.base_dir) if args.base_dir else None
    if base_dir is not None:
        cmd += ["--base-dir", str(args.base_dir)]
    for p in args.paths:
        raw_p = str(p)
        norm_p = (
            _normalize_native_path(base_dir, raw_p) if base_dir is not None else raw_p
        )
        cmd += ["--path", norm_p]
    if args.daemon_url:
        cmd += ["--daemon-url", args.daemon_url]
    resolved_token = (
        token if token is not None else _optional_str(getattr(args, "token", None))
    )
    if resolved_token:
        cmd += ["--token", resolved_token, "--fallback-direct"]
    if args.ttl_secs is not None:
        cmd += ["--ttl-secs", str(args.ttl_secs)]
    priority = _optional_str(getattr(args, "priority", None)) or DEFAULT_PRIORITY
    _maybe_append_native_flag(
        cmd, native, "handoff", "--priority", priority, supported=supports_priority
    )
    compress = _optional_str(getattr(args, "compress", None)) or DEFAULT_COMPRESS
    _maybe_append_native_flag(
        cmd, native, "handoff", "--compress", compress, supported=supports_compress
    )
    return cmd


def _run_native_cmd(cmd: list[str]) -> NativeRunResult:
    start = time.monotonic()
    # Only a fetch has a budget; its native client reports no progress to us.
    timeout = None if _fetch_clock is None else FETCH_TOTAL_SECS
    with tempfile.TemporaryFile(mode="w+b") as stdout_file:
        try:
            proc = subprocess.run(cmd, stdout=stdout_file, check=False, timeout=timeout)
        except subprocess.TimeoutExpired as exc:
            raise FetchDeadlineExceeded(
                f"native fetch not done after {exc.timeout:.0f}s"
            ) from None
        elapsed_ms = int((time.monotonic() - start) * 1000)
        stdout_file.seek(0)
        raw_stdout = stdout_file.read().decode("utf-8", "replace")
    if raw_stdout:
        sys.stdout.write(raw_stdout)
        if not raw_stdout.endswith("\n"):
            sys.stdout.write("\n")
        sys.stdout.flush()
    return NativeRunResult(
        returncode=proc.returncode,
        stdout=raw_stdout,
        elapsed_ms=elapsed_ms,
    )


def _parse_last_json_object(stdout: str) -> object:
    text = stdout.strip()
    if not text:
        return None
    try:
        return json.loads(text)
    except json.JSONDecodeError:
        pass
    for idx in (text.rfind("\n{"), text.find("{")):
        if idx >= 0:
            candidate = text[idx:].lstrip()
            try:
                return json.loads(candidate)
            except json.JSONDecodeError:
                continue
    return None


def _normalize_handoff_mode(
    via: str | None, raw_mode: str | None, default_mode: str
) -> str:
    if via in ("direct_r2", "direct-r2") or raw_mode in ("direct_r2", "direct-r2"):
        return UploadMode.DIRECT_R2.value
    if via == "daemon":
        return UploadMode.DAEMON.value
    if via in ("direct_upload", "direct"):
        return UploadMode.DIRECT.value
    return default_mode


def _parse_native_handoff_telemetry(stdout: str, default_mode: str) -> NativeTelemetry:
    parsed = _parse_last_json_object(stdout)
    if isinstance(parsed, dict):
        via = _optional_str(parsed.get("via"))
        raw_mode = _optional_str(parsed.get("mode"))
        mode = _normalize_handoff_mode(via, raw_mode, default_mode)
        size_bytes = _optional_int(parsed.get("size_bytes")) or 0
        return NativeTelemetry(mode=mode, size_bytes=size_bytes)
    return NativeTelemetry(mode=default_mode, size_bytes=0)


def _parse_native_fetch_telemetry(stdout: str) -> NativeTelemetry:
    parsed = _parse_last_json_object(stdout)
    if isinstance(parsed, dict):
        raw_mode = _optional_str(parsed.get("mode"))
        if raw_mode in ("r2_direct", "redirect_r2", "redirect-r2"):
            mode = FetchMode.REDIRECT_R2.value
        elif raw_mode in ("stream_lease", "stream_spool", "stream-spool"):
            mode = FetchMode.STREAM_SPOOL.value
        elif raw_mode in ("local_lan", "local-lan"):
            mode = FetchMode.LOCAL_LAN.value
        else:
            mode = raw_mode or FetchMode.REDIRECT_R2.value
        size_bytes = _optional_int(parsed.get("size_bytes")) or 0
        return NativeTelemetry(mode=mode, size_bytes=size_bytes)
    return NativeTelemetry(mode=FetchMode.REDIRECT_R2.value, size_bytes=0)


def _run_native_handoff(
    native: str, args: argparse.Namespace, *, token: str | None = None
) -> int:
    cmd = _build_native_handoff_cmd(native, args, token=token)
    res = _run_native_cmd(cmd)
    if res.returncode == 0:
        default_mode = "daemon" if args.daemon_url else "direct"
        telem = _parse_native_handoff_telemetry(res.stdout, default_mode)
        print(
            f"[forge-artifact] action=handoff mode={telem.mode} "
            f"key={args.key} handoff_ms={res.elapsed_ms} "
            f"bytes={telem.size_bytes} sha256_ok=true"
        )
    return res.returncode


def _try_daemon_handoff(
    daemon_url: str,
    key: str,
    tmp_tar: Path,
    ttl_secs: int | None,
    digest: FileDigest,
    priority: str = DEFAULT_PRIORITY,
) -> DaemonHandoffResult | None:
    handoff_url = f"{daemon_url.rstrip('/')}/v1/handoff/{key.lstrip('/')}"
    headers = {
        "Content-Type": "application/x-tar",
        "Content-Length": str(digest.size_bytes),
        "X-Artifact-Sha256": digest.sha256,
        "X-Artifact-Priority": priority,
    }
    if ttl_secs is not None:
        headers["X-Artifact-Ttl-Secs"] = str(ttl_secs)

    try:
        resp = _stream_put_file(
            handoff_url,
            tmp_tar,
            headers=headers,
            timeout=120.0,
        )
        if resp.status in (200, 202):
            size_bytes = digest.size_bytes
            if resp.body_text.strip():
                try:
                    parsed: object = json.loads(resp.body_text)
                except json.JSONDecodeError:
                    parsed = None
                if isinstance(parsed, dict):
                    reported_size = _optional_int(parsed.get("size_bytes"))
                    if reported_size is not None:
                        size_bytes = reported_size
                    remote_sha = _optional_str(parsed.get("sha256"))
                    if remote_sha and remote_sha.lower() != digest.sha256.lower():
                        raise RuntimeError(
                            f"daemon SHA-256 mismatch: expected {digest.sha256}, "
                            f"daemon reported {remote_sha}"
                        )
            return DaemonHandoffResult(size_bytes=size_bytes, sha256=digest.sha256)
        print(
            f"forge-artifact: daemon returned HTTP {resp.status}: {resp.body_text}",
            file=sys.stderr,
        )
    except Exception as exc:
        print(
            f"forge-artifact: daemon handoff failed ({exc}); "
            "falling back to direct upload",
            file=sys.stderr,
        )
    return None


def cmd_handoff(args: argparse.Namespace) -> int:
    token = _resolve_auth_token(args)
    native = shutil.which("forge-artifact")
    if native and not args.force_python:
        return _run_native_handoff(native, args, token=token)

    start = time.monotonic()
    with tempfile.NamedTemporaryFile(
        prefix="forge-artifact-", suffix=".tar", delete=False
    ) as tf:
        tmp_tar = Path(tf.name)
    try:
        pack_tar(
            Path(args.base_dir) if args.base_dir else None,
            [Path(p) for p in args.paths],
            tmp_tar,
        )
        digest = sha256_file(tmp_tar)
        if args.daemon_url:
            priority = (
                _optional_str(getattr(args, "priority", None)) or DEFAULT_PRIORITY
            )
            daemon_res = _try_daemon_handoff(
                args.daemon_url,
                args.key,
                tmp_tar,
                args.ttl_secs,
                digest,
                priority=priority,
            )
            if daemon_res is not None:
                elapsed_ms = int((time.monotonic() - start) * 1000)
                print(
                    f"[forge-artifact] action=handoff mode=daemon "
                    f"key={args.key} handoff_ms={elapsed_ms} "
                    f"bytes={daemon_res.size_bytes} sha256_ok=true"
                )
                return 0
        upload_res = upload_direct_streaming(
            args.cache_url,
            token,
            args.key,
            tmp_tar,
            args.ttl_secs,
            digest=digest,
        )
        elapsed_ms = int((time.monotonic() - start) * 1000)
        print(
            f"[forge-artifact] action=handoff mode={upload_res.mode} "
            f"key={args.key} handoff_ms={elapsed_ms} "
            f"bytes={upload_res.size_bytes} sha256_ok=true"
        )
        return 0
    finally:
        tmp_tar.unlink(missing_ok=True)


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):  # type: ignore[override]
        return None


def _open_stream_once(
    opener: urllib.request.OpenerDirector,
    url: str,
    token: str | None,
    offset: int,
) -> StreamAttempt:
    headers: dict[str, str] = {}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    if offset > 0:
        headers["Range"] = f"bytes={offset}-"
    req = urllib.request.Request(url, headers=headers)
    try:
        return StreamAttempt(
            redirect_url=None, response=opener.open(req, timeout=FETCH_STALL_SECS)
        )
    except urllib.error.HTTPError as e:
        if e.code in (302, 307) and e.headers.get("Location"):
            return StreamAttempt(redirect_url=e.headers["Location"], response=None)
        detail = e.read().decode("utf-8", "replace")
        raise RuntimeError(f"stream download HTTP {e.code}: {detail}") from e


def _stream_download(
    url: str,
    dest_file: Path,
    token: str | None,
    max_retries: int = 5,
) -> DownloadResult:
    offset = 0
    hasher = hashlib.sha256()
    opener = urllib.request.build_opener(_NoRedirect())
    attempts = 0
    mode = "wb"
    while True:
        _check_fetch_deadline()
        try:
            attempt = _open_stream_once(opener, url, token, offset)
            if attempt.redirect_url is not None:
                return _download_plain(attempt.redirect_url, dest_file)
            resp = attempt.response
            if resp is None:
                raise RuntimeError("stream download returned neither redirect nor body")
            try:
                with dest_file.open(mode) as f:
                    mode = "ab"
                    while True:
                        chunk = resp.read(CHUNK_SIZE)
                        if not chunk:
                            break
                        _fetch_progress()
                        f.write(chunk)
                        hasher.update(chunk)
                        offset += len(chunk)
                return DownloadResult(
                    size_bytes=offset,
                    sha256=hasher.hexdigest(),
                    mode=FetchMode.STREAM_SPOOL.value,
                )
            finally:
                resp.close()
        except RuntimeError:
            raise
        except Exception:
            if attempts >= max_retries:
                raise
            attempts += 1
            time.sleep(0.25 * attempts)


def _download_plain_once(url: str, dest_file: Path) -> DownloadResult:
    hasher = hashlib.sha256()
    total = 0
    with (
        urllib.request.urlopen(url, timeout=FETCH_STALL_SECS) as resp,
        dest_file.open("wb") as f,
    ):
        raw_cl = resp.headers.get("Content-Length")
        expected_len = int(raw_cl) if raw_cl and raw_cl.isdigit() else None
        while True:
            chunk = resp.read(CHUNK_SIZE)
            if not chunk:
                break
            _fetch_progress()
            f.write(chunk)
            hasher.update(chunk)
            total += len(chunk)
        if expected_len is not None and total != expected_len:
            raise http.client.IncompleteRead(b"", expected_len - total)
    return DownloadResult(
        size_bytes=total,
        sha256=hasher.hexdigest(),
        mode="redirect-r2",
    )


def _download_plain(
    url: str,
    dest_file: Path,
    max_retries: int = DOWNLOAD_PLAIN_MAX_RETRIES,
) -> DownloadResult:
    for attempt in range(max_retries + 1):
        _check_fetch_deadline()
        try:
            return _download_plain_once(url, dest_file)
        except urllib.error.HTTPError as exc:
            if (
                exc.code not in DOWNLOAD_PLAIN_RETRYABLE_STATUSES
                or attempt >= max_retries
            ):
                raise
            reason = f"HTTP {exc.code}"
        except (
            urllib.error.URLError,
            TimeoutError,
            OSError,
            http.client.HTTPException,
        ) as exc:
            if attempt >= max_retries:
                raise
            reason = f"{type(exc).__name__}: {exc}"
        delay = min(
            DOWNLOAD_PLAIN_MAX_BACKOFF_SECS,
            DOWNLOAD_PLAIN_INITIAL_BACKOFF_SECS * (2**attempt),
        )
        print(
            f"forge-artifact: presigned download attempt {attempt + 1}/{max_retries + 1} "
            f"failed ({reason}); retrying in {delay:.1f}s",
            file=sys.stderr,
        )
        time.sleep(delay)
    raise AssertionError("unreachable")


def _try_local_lan_fetch(
    daemon_url: str,
    key: str,
    dest_file: Path,
    *,
    probe_timeout: float = LOCAL_LAN_PROBE_TIMEOUT_SECS,
    stream_timeout: float = LOCAL_LAN_STREAM_TIMEOUT_SECS,
) -> LocalLanFetchResult | None:
    """Probe the local host daemon's LAN cache (`GET /v1/local/{key}`).

    Uses a tight 2s probe timeout so unreachable or cold daemons fall through
    immediately to `artifacts.forge-ci.com`, then raises the socket timeout
    once `200 OK` headers arrive so large tar streams complete cleanly.
    """
    local_url = f"{daemon_url.rstrip('/')}/v1/local/{key.lstrip('/')}"
    parsed = urllib.parse.urlparse(local_url)
    path = parsed.path + (f"?{parsed.query}" if parsed.query else "")
    conn = _open_http_conn(parsed, timeout=probe_timeout)
    try:
        conn.request("GET", path)
        resp = conn.getresponse()
        if resp.status != 200:
            resp.read(4096)
            return None
        if conn.sock is not None:
            conn.sock.settimeout(stream_timeout)
        expected_sha = _optional_str(resp.getheader("X-Artifact-Sha256"))
        hasher = hashlib.sha256()
        total = 0
        with dest_file.open("wb") as f:
            while True:
                chunk = resp.read(CHUNK_SIZE)
                if not chunk:
                    break
                _fetch_progress()
                f.write(chunk)
                hasher.update(chunk)
                total += len(chunk)
        actual_sha = hasher.hexdigest()
        if expected_sha and expected_sha.lower() != actual_sha.lower():
            raise RuntimeError(
                f"local-lan SHA-256 mismatch: expected {expected_sha}, got {actual_sha}"
            )
        return LocalLanFetchResult(size_bytes=total, sha256=actual_sha)
    except Exception as exc:
        print(
            f"forge-artifact: local-lan fetch failed ({exc}); "
            "falling back to artifact cache",
            file=sys.stderr,
        )
        return None
    finally:
        conn.close()


def _build_native_fetch_cmd(
    native: str,
    args: argparse.Namespace,
    *,
    supports_daemon_url: bool | None = None,
    token: str | None = None,
) -> list[str]:
    cmd = [
        native,
        "fetch",
        "--key",
        args.key,
        "--out",
        str(args.out),
        "--cache-url",
        args.cache_url,
        "--wait-secs",
        str(args.wait_secs),
    ]
    if args.extract:
        cmd.append("--extract")
    resolved_token = (
        token if token is not None else _optional_str(getattr(args, "token", None))
    )
    if resolved_token:
        cmd += ["--token", resolved_token]
    daemon_url = _optional_str(getattr(args, "daemon_url", None))
    if daemon_url:
        _maybe_append_native_flag(
            cmd,
            native,
            "fetch",
            "--daemon-url",
            daemon_url,
            supported=supports_daemon_url,
        )
    return cmd


def _run_native_fetch(
    native: str,
    args: argparse.Namespace,
    *,
    supports_daemon_url: bool | None = None,
    token: str | None = None,
) -> int:
    cmd = _build_native_fetch_cmd(
        native, args, supports_daemon_url=supports_daemon_url, token=token
    )
    res = _run_native_cmd(cmd)
    if res.returncode == 0:
        telem = _parse_native_fetch_telemetry(res.stdout)
        print(
            f"[forge-artifact] action=fetch mode={telem.mode} "
            f"key={args.key} fetch_ms={res.elapsed_ms} "
            f"bytes={telem.size_bytes} sha256_ok=true"
        )
    return res.returncode


def _finalize_fetched_tar(tmp_tar: Path, out_path: Path, extract: bool) -> None:
    if extract:
        safe_extract_tar(tmp_tar, out_path)
    else:
        out_path.parent.mkdir(parents=True, exist_ok=True)
        shutil.move(str(tmp_tar), str(out_path))


DIRECT_R2_READY_MIN_WAIT_SECS = 180.0


# soldr run 53125980816: the consumer of a half-open key (forge-ci/soldr) printed nothing for ten
# minutes although `actions/download-artifact` was available. 90 s without a byte
# (waiting on an in-flight upload counts) ends the fetch. The overall limit has to
# be generous: healthy fetches of the 346 MB e2e archive took up to 566 s
# (soldr, 2026-12-29), and a committed handoff leaves no GitHub copy to fall back to.
FETCH_STALL_SECS = 90.0
FETCH_TOTAL_SECS = 900.0


class FetchDeadlineExceeded(RuntimeError):
    """The artifact cache is too slow to be worth waiting for."""


class _FetchClock:
    def __init__(self) -> None:
        self.started = self.progressed = time.monotonic()

    def check(self) -> None:
        now = time.monotonic()
        if now - self.progressed > FETCH_STALL_SECS:
            raise FetchDeadlineExceeded(f"no data for {FETCH_STALL_SECS:.0f}s")
        if now - self.started > FETCH_TOTAL_SECS:
            raise FetchDeadlineExceeded(f"not done after {FETCH_TOTAL_SECS:.0f}s")

    def progress(self) -> None:
        self.progressed = time.monotonic()
        self.check()


_fetch_clock: _FetchClock | None = None


def _check_fetch_deadline() -> None:
    if _fetch_clock is not None:
        _fetch_clock.check()


def _fetch_progress() -> None:
    if _fetch_clock is not None:
        _fetch_clock.progress()


def _is_direct_r2_inflight_conflict(resp: HttpResponse) -> bool:
    if resp.status != 409:
        return False
    body = resp.body_text.lower()
    return "directly to r2" in body or "retry once ready" in body


def _should_retry_lease(
    resp: HttpResponse,
    now: float,
    not_found_deadline: float,
    direct_r2_deadline: float,
) -> bool:
    if resp.status in (404, 429, 500, 502, 503, 504) and now < not_found_deadline:
        return True
    return _is_direct_r2_inflight_conflict(resp) and now < direct_r2_deadline


def _acquire_lease(
    base: str,
    key: str,
    token: str | None,
    wait_secs: int,
    *,
    direct_r2_min_wait_secs: float = DIRECT_R2_READY_MIN_WAIT_SECS,
    poll_interval_secs: float = 0.5,
) -> LeaseResponse:
    lease_url = f"{base}/v1/lease/{key.lstrip('/')}"
    start = time.monotonic()
    not_found_deadline = start + float(wait_secs)
    direct_r2_deadline = start + max(float(wait_secs), direct_r2_min_wait_secs)
    last_wait_log = 0.0
    while True:
        _check_fetch_deadline()
        resp = _http_json_request("POST", lease_url, token=token, timeout=20.0)
        now = time.monotonic()
        if not _is_direct_r2_inflight_conflict(resp):
            _fetch_progress()
        if _should_retry_lease(resp, now, not_found_deadline, direct_r2_deadline):
            if _is_direct_r2_inflight_conflict(resp) and now - last_wait_log >= 15.0:
                print(
                    f"[forge-artifact] waiting for in-flight direct-to-R2 upload "
                    f"key={key} elapsed_s={int(now - start)}"
                )
                last_wait_log = now
            time.sleep(poll_interval_secs)
            continue
        if not (200 <= resp.status < 300):
            raise RuntimeError(f"lease failed HTTP {resp.status}: {resp.body_text}")
        try:
            parsed: object = json.loads(resp.body_text) if resp.body_text else {}
        except json.JSONDecodeError as exc:
            raise RuntimeError(
                f"lease returned invalid JSON: {resp.body_text}"
            ) from exc
        if not isinstance(parsed, dict):
            raise RuntimeError(f"lease failed HTTP {resp.status}: {resp.body_text}")
        mode = _optional_str(parsed.get("mode"))
        if mode is None:
            raise RuntimeError(f"lease missing mode: {resp.body_text}")
        return LeaseResponse(
            mode=mode,
            url=_optional_str(parsed.get("url")),
            stream_url=_optional_str(parsed.get("stream_url")),
            sha256=_optional_str(parsed.get("sha256")),
        )


def _head_sha256(base: str, key: str, token: str | None) -> str | None:
    req = urllib.request.Request(
        f"{base}/v1/artifacts/{key.lstrip('/')}",
        method="HEAD",
        headers={"Authorization": f"Bearer {token}"} if token else {},
    )
    try:
        with urllib.request.urlopen(req, timeout=15.0) as resp:
            return resp.headers.get("X-Artifact-Sha256")
    except Exception:
        return None


def _resolve_fetch_daemon_url(args: argparse.Namespace) -> str | None:
    if hasattr(args, "daemon_url"):
        return _optional_str(args.daemon_url)
    return _default_daemon_url()


def _try_local_lan_fetch_and_extract(
    daemon_url: str,
    args: argparse.Namespace,
    start: float,
) -> bool:
    out_path = Path(args.out)
    with tempfile.NamedTemporaryFile(
        prefix="forge-artifact-lan-", suffix=".tar", delete=False
    ) as tf:
        tmp_tar = Path(tf.name)
    try:
        lan_res = _try_local_lan_fetch(daemon_url, args.key, tmp_tar)
        if lan_res is None:
            return False
        _finalize_fetched_tar(tmp_tar, out_path, args.extract)
        elapsed_ms = int((time.monotonic() - start) * 1000)
        print(
            f"[forge-artifact] action=fetch mode=local-lan "
            f"key={args.key} fetch_ms={elapsed_ms} "
            f"bytes={lan_res.size_bytes} sha256_ok=true"
        )
        return True
    finally:
        tmp_tar.unlink(missing_ok=True)


def _download_from_lease(
    base: str,
    lease: LeaseResponse,
    args: argparse.Namespace,
    tmp_tar: Path,
    *,
    token: str | None = None,
) -> DownloadResult:
    resolved_token = (
        token if token is not None else _optional_str(getattr(args, "token", None))
    )
    expected_sha = lease.sha256
    if lease.mode == LeaseMode.REDIRECT_R2.value:
        if lease.url is None:
            raise RuntimeError("redirect_r2 lease missing url")
        dl = _download_plain(lease.url, tmp_tar)
    elif lease.mode == LeaseMode.STREAM_LEASE.value:
        if lease.stream_url is None:
            raise RuntimeError("stream_lease lease missing stream_url")
        surl = lease.stream_url
        if not surl.startswith(("http://", "https://")):
            surl = f"{base}{surl}"
        dl = _stream_download(surl, tmp_tar, token=resolved_token)
        if not expected_sha:
            expected_sha = _head_sha256(base, args.key, resolved_token)
    else:
        raise RuntimeError(f"unknown lease mode: {lease.mode}")

    if expected_sha and expected_sha.lower() != dl.sha256.lower():
        raise RuntimeError(
            f"SHA-256 mismatch: expected {expected_sha}, got {dl.sha256}"
        )
    return dl


def _dispatch_native_fetch(
    native: str,
    daemon_url: str | None,
    args: argparse.Namespace,
    start: float,
    *,
    token: str | None = None,
) -> int:
    if daemon_url:
        if _native_subcommand_supports_flag(native, "fetch", "--daemon-url"):
            return _run_native_fetch(
                native, args, supports_daemon_url=True, token=token
            )
        if _try_local_lan_fetch_and_extract(daemon_url, args, start):
            return 0
    return _run_native_fetch(native, args, supports_daemon_url=False, token=token)


def cmd_fetch(args: argparse.Namespace) -> int:
    global _fetch_clock
    _fetch_clock = _FetchClock()
    try:
        return _fetch_one(args)
    except FetchDeadlineExceeded as exc:
        lost = time.monotonic() - _fetch_clock.started
        print(
            f"::warning::Forge artifact fetch gave up ({exc}); lost {lost:.0f}s. "
            f"Falling back to actions/download-artifact. key={args.key}",
            flush=True,
        )
        return 1
    finally:
        _fetch_clock = None


def _fetch_one(args: argparse.Namespace) -> int:
    start = time.monotonic()
    daemon_url = _resolve_fetch_daemon_url(args)
    native = shutil.which("forge-artifact")
    if native and not args.force_python:
        token = _resolve_auth_token(args)
        return _dispatch_native_fetch(native, daemon_url, args, start, token=token)

    if daemon_url and _try_local_lan_fetch_and_extract(daemon_url, args, start):
        return 0

    token = _resolve_auth_token(args)
    base = args.cache_url.rstrip("/")
    lease = _acquire_lease(base, args.key, token, args.wait_secs)
    out_path = Path(args.out)

    with tempfile.NamedTemporaryFile(
        prefix="forge-artifact-dl-", suffix=".tar", delete=False
    ) as tf:
        tmp_tar = Path(tf.name)
    try:
        dl = _download_from_lease(base, lease, args, tmp_tar, token=token)
        _finalize_fetched_tar(tmp_tar, out_path, args.extract)
        elapsed_ms = int((time.monotonic() - start) * 1000)
        print(
            f"[forge-artifact] action=fetch mode={dl.mode} "
            f"key={args.key} fetch_ms={elapsed_ms} "
            f"bytes={dl.size_bytes} sha256_ok=true"
        )
        return 0
    finally:
        tmp_tar.unlink(missing_ok=True)


def purge_prefix(
    cache_url: str,
    prefix: str,
    token: str | None,
    timeout_s: float = 30.0,
) -> PurgePrefixResult:
    base = cache_url.rstrip("/")
    purge_url = f"{base}/v1/artifacts/prefix/{prefix.lstrip('/')}"
    resp = _http_json_request("DELETE", purge_url, token=token, timeout=timeout_s)
    if not (200 <= resp.status < 300):
        raise RuntimeError(f"purge-prefix HTTP {resp.status}: {resp.body_text}")
    deleted = 0
    bytes_reclaimed = 0
    if resp.body_text.strip():
        try:
            parsed: object = json.loads(resp.body_text)
        except json.JSONDecodeError:
            parsed = None
        if isinstance(parsed, dict):
            deleted = _first_int(
                parsed,
                "deleted",
                "deleted_r2_objects",
                "deleted_entries",
                "deleted_count",
            )
            bytes_reclaimed = _first_int(
                parsed, "bytes_reclaimed", "reclaimed_bytes", "freed_bytes"
            )
    return PurgePrefixResult(deleted=deleted, bytes_reclaimed=bytes_reclaimed)


def cmd_purge_prefix(args: argparse.Namespace) -> int:
    best_effort = bool(getattr(args, "best_effort", False))
    try:
        token = _resolve_auth_token(args)
        res = purge_prefix(args.cache_url, args.prefix, token)
    except Exception as exc:
        if best_effort:
            print(
                f"forge-artifact: purge-prefix failed for {args.prefix} "
                f"({exc}); ignoring (--best-effort)",
                file=sys.stderr,
            )
            return 0
        raise
    print(
        f"[forge-artifact] action=purge-prefix mode=r2 "
        f"prefix={args.prefix} deleted={res.deleted} "
        f"bytes_reclaimed={res.bytes_reclaimed}"
    )
    return 0


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Forge CI streaming artifact cache client"
    )
    sub = parser.add_subparsers(dest="cmd", required=True)
    default_cache_url = env_get(
        EnvKey.FORGE_ARTIFACT_CACHE_URL, "https://artifacts.forge-ci.com"
    )

    p_ho = sub.add_parser(TransferCommand.HANDOFF.value)
    p_ho.add_argument("--key", required=True)
    p_ho.add_argument("--path", dest="paths", action="append", required=True)
    p_ho.add_argument("--base-dir")
    p_ho.add_argument("--daemon-url", default=_default_daemon_url())
    p_ho.add_argument("--cache-url", default=default_cache_url)
    p_ho.add_argument("--token", default=env_get(EnvKey.FORGE_ARTIFACT_UPLOAD_TOKEN))
    p_ho.add_argument("--oidc", action="store_true")
    p_ho.add_argument("--ttl-secs", type=int, default=86400)
    p_ho.add_argument(
        "--priority",
        choices=VALID_PRIORITIES,
        default=DEFAULT_PRIORITY,
    )
    p_ho.add_argument(
        "--compress",
        choices=VALID_COMPRESS_MODES,
        default=DEFAULT_COMPRESS,
    )
    p_ho.add_argument("--force-python", action="store_true")

    p_fe = sub.add_parser(TransferCommand.FETCH.value)
    p_fe.add_argument("--key", required=True)
    p_fe.add_argument("--out", "--dest", dest="out", required=True)
    p_fe.add_argument("--extract", action="store_true")
    p_fe.add_argument("--daemon-url", default=_default_daemon_url())
    p_fe.add_argument("--cache-url", default=default_cache_url)
    p_fe.add_argument("--token", default=env_get(EnvKey.FORGE_ARTIFACT_DOWNLOAD_TOKEN))
    p_fe.add_argument("--oidc", action="store_true")
    p_fe.add_argument("--wait-secs", type=int, default=90)
    p_fe.add_argument("--force-python", action="store_true")

    p_purge = sub.add_parser(TransferCommand.PURGE_PREFIX.value)
    p_purge.add_argument("--cache-url", default=default_cache_url)
    p_purge.add_argument("--prefix", required=True)
    p_purge.add_argument(
        "--token",
        default=(
            env_get(EnvKey.FORGE_ARTIFACT_PURGE_TOKEN)
            or env_get(EnvKey.FORGE_ARTIFACT_UPLOAD_TOKEN)
        ),
    )
    p_purge.add_argument("--oidc", action="store_true")
    p_purge.add_argument("--best-effort", action="store_true")
    return parser


def main(argv: list[str] | None = None) -> int:
    args = _build_parser().parse_args(argv)
    try:
        command = TransferCommand(args.cmd)
    except ValueError:
        return 2
    if command is TransferCommand.HANDOFF:
        return cmd_handoff(args)
    if command is TransferCommand.FETCH:
        return cmd_fetch(args)
    if command is TransferCommand.PURGE_PREFIX:
        return cmd_purge_prefix(args)
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
