#!/usr/bin/env python3
"""Persistent ASMR.one Marked → Apple Music automation.

The normal no-argument entrypoint is supervised and stays alive across empty queues,
recoverable failures, and incomplete batches. Unknown/pending cloud states are polled
until confirmed; only explicit terminal track errors may isolate one track for review.
Local files and durable state are preserved until upload confirmation.
"""
from __future__ import annotations

import argparse
import copy
import errno
import fcntl
import hashlib
import json
import logging
import os
import random
import re
import shutil
import struct
import subprocess
import sys
import time
import tomllib
import urllib.error
import urllib.parse
import urllib.request
import wave
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from pathlib import Path
from typing import Any

PROJECT_DIR = Path(__file__).resolve().parent
if str(PROJECT_DIR) not in sys.path:
    sys.path.insert(0, str(PROJECT_DIR))
try:
    import config as USER_CONFIG
except Exception as exc:
    raise SystemExit(f"无法读取同目录 config.py：{exc}")

HOME = Path.home()
MANAGER_CONFIG = HOME / "Library/Application Support/asmrmanager/config.toml"
ASMRONE_CONFIG = HOME / "Library/Application Support/asmrone/config.toml"
STATE_DIR = HOME / "Library/Application Support/asmr-marked-automation"
STATE_FILE = STATE_DIR / "state.json"
MUSIC_MANIFEST_FILE = STATE_DIR / "apple_music_tracks.json"
LOG_DIR = HOME / "Library/Logs"
LOG_FILE = LOG_DIR / "ASMRMarkedAutomation.log"
BATCH_LOG_FILE = LOG_DIR / "ASMRMarkedBatch.log"
LOCK_FILE = STATE_DIR / "run.lock"
TARGET_EXPECTED = Path(USER_CONFIG.TARGET_PATH).expanduser()
LEGACY_STAGING_CONFIGURED = Path(
    getattr(USER_CONFIG, "STAGING_PATH", TARGET_EXPECTED / ".asmr-staging")
).expanduser()
STAGING_EXPECTED = TARGET_EXPECTED / ".asmr-staging"
LEGACY_STAGING_PATHS = tuple(dict.fromkeys((
    LEGACY_STAGING_CONFIGURED,
    HOME / "Music/.asmr-staging",
)))
DOWNLOADS_EXPECTED = HOME / "Downloads"
ORIGINAL_WAV_ARCHIVE = Path(USER_CONFIG.LEGACY_WAV_ARCHIVE_PATH).expanduser()
PLAYLIST_ID = str(USER_CONFIG.PLAYLIST_ID)
PLAYLIST_NAME = str(USER_CONFIG.PLAYLIST_NAME)
RATING = int(USER_CONFIG.CLOUD_RATING)
LIMIT_BYTES = int(float(USER_CONFIG.CAPACITY_LIMIT_GB) * 1_000_000_000)
MIN_FREE_DISK_GB = max(1.0, float(getattr(USER_CONFIG, "MIN_FREE_DISK_GB", 8)))
MIN_FREE_DISK_BYTES = int(MIN_FREE_DISK_GB * 1_000_000_000)
APPLE_SYNC_FILE_LIMIT_MB = float(getattr(USER_CONFIG, "APPLE_SYNC_FILE_LIMIT_MB", 2048))
APPLE_SYNC_FILE_LIMIT_BYTES = int(APPLE_SYNC_FILE_LIMIT_MB * 1024 * 1024)
PAGE_SIZE = int(USER_CONFIG.PAGE_SIZE)
POLL_SECONDS = int(USER_CONFIG.ARIA2_POLL_SECONDS)
DOWNLOAD_TIMEOUT_SECONDS = int(USER_CONFIG.DOWNLOAD_TIMEOUT_HOURS * 3600)
DOWNLOAD_RECOVERY_ATTEMPTS = max(0, int(getattr(USER_CONFIG, "DOWNLOAD_RECOVERY_ATTEMPTS", 0)))
DOWNLOAD_RECOVERY_BACKOFF_SECONDS = max(1, int(getattr(USER_CONFIG, "DOWNLOAD_RECOVERY_BACKOFF_SECONDS", 10)))
# Recovery policy confirmed by the user: one work-wide probe round every 10 seconds,
# up to 100 rounds. A successful probe starts/resumes only that exact audio file.
DOWNLOAD_RESOURCE_PROBE_ATTEMPTS = 100
DOWNLOAD_RESOURCE_PROBE_INTERVAL_SECONDS = 10
ARIA2_TASK_PAGE_SIZE = 100
# ASMR.one is rate-limited independently of the local download process. Pace every
# CLI/API request and retry only safe read operations or idempotent PUT updates.
ASMRONE_MIN_REQUEST_INTERVAL_SECONDS = max(
    0.0, float(getattr(USER_CONFIG, "ASMRONE_MIN_REQUEST_INTERVAL_SECONDS", 1.2))
)
ASMRONE_RETRY_BASE_SECONDS = max(1.0, float(getattr(USER_CONFIG, "ASMRONE_RETRY_BASE_SECONDS", 15)))
ASMRONE_RETRY_MAX_SECONDS = max(
    ASMRONE_RETRY_BASE_SECONDS,
    float(getattr(USER_CONFIG, "ASMRONE_RETRY_MAX_SECONDS", 600)),
)
# 0 means unlimited retries for transient failures; Ctrl+C remains available to stop.
ASMRONE_RETRY_MAX_ATTEMPTS = max(0, int(getattr(USER_CONFIG, "ASMRONE_RETRY_MAX_ATTEMPTS", 0)))
_LAST_ASMRONE_REQUEST_MONOTONIC = 0.0
UPLOAD_POLL_SECONDS = int(USER_CONFIG.UPLOAD_POLL_SECONDS)
# Keep Apple Music's import workload small. The 2 GB cap is decimal (2,000,000,000 bytes).
# A single existing track larger than this batch target may run alone, never alongside others.
UPLOAD_BATCH_MAX_TRACKS = max(1, int(getattr(USER_CONFIG, "APPLE_MUSIC_UPLOAD_BATCH_MAX_TRACKS", 10)))
UPLOAD_BATCH_MAX_BYTES = max(
    1, int(float(getattr(USER_CONFIG, "APPLE_MUSIC_UPLOAD_BATCH_MAX_GB", 2)) * 1_000_000_000)
)
# Quit only after the library's local file tracks show a stable cloud-idle window.
MUSIC_APP_QUIT_TIMEOUT_SECONDS = 30
MUSIC_CLOUD_IDLE_POLL_SECONDS = max(UPLOAD_POLL_SECONDS, 120)
MUSIC_CLOUD_IDLE_REQUIRED_SAMPLES = 3
MUSIC_CLOUD_IDLE_QUERY_TIMEOUT_SECONDS = 180
MUSIC_APP_START_TIMEOUT_SECONDS = 60
MUSIC_APP_START_RETRY_ATTEMPTS = 5
MUSIC_APP_READY_POLL_SECONDS = 2
MUSIC_APP_READY_PROBE_TIMEOUT_SECONDS = 10
MUSIC_STATUS_QUERY_RECOVERY_ATTEMPTS = 5
MUSIC_STATUS_QUERY_RECOVERY_DELAY_SECONDS = 2
APPLE_MUSIC_ERROR_RETRY_ATTEMPTS = 3
UPLOAD_STATUS_STALL_TIMEOUT_SECONDS = 60 * 60  # advisory log interval only; never a stop condition
AUTOMATION_SUPERVISOR_IDLE_POLL_SECONDS = 60
AUTOMATION_SUPERVISOR_RETRY_BASE_SECONDS = 15
AUTOMATION_SUPERVISOR_RETRY_MAX_SECONDS = 300
APPLE_SYNC_ERROR_GRACE_MINUTES = max(1.0, float(getattr(USER_CONFIG, "APPLE_SYNC_ERROR_GRACE_MINUTES", 15)))
APPLE_SYNC_ERROR_GRACE_SECONDS = int(APPLE_SYNC_ERROR_GRACE_MINUTES * 60)

# Tracks already checked by exact local file location during this process.
# A fresh process gets one new reconciliation attempt, allowing manual re-import recovery.
_MANUAL_REVIEW_PROBED_PATHS: set[str] = set()
# Source-audio failures are isolated for this process; a fresh run retries them once.
_MANUAL_REVIEW_WORK_IDS: set[int] = set()
APPLE_SYNC_FAILED_LOCAL_LIMIT_GB = max(1.0, float(getattr(USER_CONFIG, "APPLE_SYNC_FAILED_LOCAL_LIMIT_GB", 15)))
STAGING = STAGING_EXPECTED
TARGET = TARGET_EXPECTED

# Exclude explicitly labelled no-SE and no-BGM variants (directory or filename).
NO_SE_RE = re.compile(str(USER_CONFIG.NO_SE_FILENAME_PATTERN), re.IGNORECASE)
NO_BGM_FOLDER_PATTERN = str(getattr(
    USER_CONFIG, "NO_BGM_FOLDER_PATTERN",
    r"(?:^|[/\\])(?:no[ _.-]?bgm|[^/\\]*(?:BGM|ＢＧＭ)[ _.-]*(?:なし|無し|無|无|off|cut|カット)[^/\\]*)(?:[/\\]|[_. -]|$)",
))
EXCLUDE_NO_BGM = bool(getattr(USER_CONFIG, "EXCLUDE_NO_BGM", True))
NO_BGM_RE = re.compile(NO_BGM_FOLDER_PATTERN, re.IGNORECASE)

ALLOW_MP3_FALLBACK = bool(getattr(USER_CONFIG, "ALLOW_MP3_FALLBACK", True))
DEFAULT_AUDIO_FORMAT_PRIORITY: list[list[str]] = [
    ["wav", "wave"],
    ["mp3"],
    ["flac"],
    ["aiff", "aif", "aifc"],
    ["ape", "wv", "tta", "tak"],
    ["m4a"],
    ["m4b"],
    ["aac"],
    ["ogg", "oga"],
    ["opus"],
    ["wma"],
    ["ac3", "eac3", "dts"],
    ["amr", "awb", "3ga"],
    ["caf", "au", "snd", "w64", "rf64", "voc", "8svx", "ircam", "sf", "gsm", "vox"],
    ["mpc", "shn", "ra", "rm", "mp2"],
    ["dsf", "dff"],
    ["avi"],
    ["mkv"],
    ["mp4", "mov", "webm", "m4v"],
    ["mpeg", "mpg", "vob"],
    ["ts", "mts", "m2ts"],
    ["3gp", "3g2", "flv", "wmv", "asf", "ogv", "f4v"],
]


def normalize_audio_format_priority(raw: Any) -> list[list[str]]:
    """Validate user-configured format tiers; each tier is selected exclusively."""
    if not isinstance(raw, (list, tuple)) or not raw:
        raw = DEFAULT_AUDIO_FORMAT_PRIORITY
    tiers: list[list[str]] = []
    seen: set[str] = set()
    for tier_index, tier in enumerate(raw, start=1):
        values = [tier] if isinstance(tier, str) else list(tier) if isinstance(tier, (list, tuple, set)) else []
        normalized: list[str] = []
        for value in values:
            extension = str(value).strip().lower().lstrip(".")
            if not extension:
                continue
            if not re.fullmatch(r"[a-z0-9]+", extension):
                raise SystemExit(f"config.py AUDIO_FORMAT_PRIORITY 包含不安全扩展名：{value!r}")
            if extension in seen:
                raise SystemExit(f"config.py AUDIO_FORMAT_PRIORITY 中扩展名重复：{extension}")
            seen.add(extension)
            if extension == "mp3" and not ALLOW_MP3_FALLBACK:
                continue
            normalized.append(extension)
        if normalized:
            tiers.append(normalized)
    if not tiers or "wav" not in tiers[0]:
        raise SystemExit("config.py AUDIO_FORMAT_PRIORITY 第一优先级必须包含 wav，以保留原 WAV 优先行为。")
    if ALLOW_MP3_FALLBACK and "mp3" not in seen:
        raise SystemExit("ALLOW_MP3_FALLBACK=True 时，AUDIO_FORMAT_PRIORITY 必须包含 mp3。")
    return tiers


AUDIO_FORMAT_PRIORITY = normalize_audio_format_priority(
    getattr(USER_CONFIG, "AUDIO_FORMAT_PRIORITY", DEFAULT_AUDIO_FORMAT_PRIORITY)
)
AUDIO_FORMAT_RANK = {
    f".{extension}": rank
    for rank, tier in enumerate(AUDIO_FORMAT_PRIORITY, start=1)
    for extension in tier
}
AUDIO_SUPPORTED_SUFFIXES = set(AUDIO_FORMAT_RANK)
AUDIO_M4A_PASSTHROUGH_SUFFIXES = {".m4a"}
AUDIO_MP3_PASSTHROUGH_SUFFIXES = {".mp3"}
AUDIO_LOSSLESS_CODECS = {
    "flac", "alac", "ape", "wavpack", "tta", "tak", "truehd", "mlp",
    "shorten", "shn", "dsd_lsbf", "dsd_msbf",
    "dsd_lsbf_planar", "dsd_msbf_planar",
}


def final_audio_relative_path(track: dict[str, Any]) -> Path:
    """Map a downloaded source to the final Apple Music file name."""
    relative = Path(manager_sanitize_path(str(track.get("path", ""))))
    suffix = relative.suffix.lower()
    if suffix in AUDIO_MP3_PASSTHROUGH_SUFFIXES | AUDIO_M4A_PASSTHROUGH_SUFFIXES:
        return relative
    return relative.with_suffix(".m4a")


# Defaults are also shown in the config.py example delivered with this script.
# "name" is the literal text appended to the Apple Music Comment field.
# Public builds omit private annotation matching rules.
# Add personal rules only in the local, gitignored config.py.
DEFAULT_COMMENT_TAG_RULES: dict[str, dict[str, Any]] = {}

COMMENT_TAG_RULES = getattr(USER_CONFIG, "COMMENT_TAG_RULES", DEFAULT_COMMENT_TAG_RULES)
COMMENT_APPEND_CIRCLE_NAMES = bool(getattr(USER_CONFIG, "COMMENT_APPEND_CIRCLE_NAMES", True))
COMMENT_APPEND_SOURCE_REFERENCE = bool(getattr(USER_CONFIG, "COMMENT_APPEND_SOURCE_REFERENCE", True))
# All generated Comment entries must stay in one field, separated by Chinese semicolons.
COMMENT_SEPARATOR = "；"


class CapacityReached(Exception):
    """The current local batch must be imported and released before continuing."""


class DiskSpaceFlushRequired(CapacityReached):
    """A downloaded work needs temporary disk space currently occupied by the batch."""


class TrackwiseBackpressureReached(CapacityReached):
    """Pause before starting the next audio track."""


class DiskSpaceExhausted(RuntimeError):
    """The filesystem is full; stop immediately instead of retrying resource probes."""


class DiskSpaceReserveReached(RuntimeError):
    """A storage quota/reserve was reached; stop downloads without deleting files."""


class SharedTrackCheckFailed(RuntimeError):
    """A safe shared-track duplicate check could not be completed."""


class SharedTrackDuplicateDetected(RuntimeError):
    """A cloud-only shared track already represents the same local audio."""

    def __init__(self, message: str, matches: list[dict[str, Any]] | None = None):
        super().__init__(message)
        self.matches = matches or []


class WorkSkippedForRun(Exception):
    """A single work is deferred until the next automation run; local files stay untouched."""

    def __init__(self, message: str, *, attempts: int = 0):
        super().__init__(message)
        self.attempts = max(0, int(attempts))


def setup_logging() -> None:
    LOG_DIR.mkdir(parents=True, exist_ok=True)
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(message)s",
        handlers=[logging.FileHandler(LOG_FILE, encoding="utf-8"), logging.StreamHandler(sys.stdout)],
    )


def fail(message: str) -> None:
    logging.error(message)
    raise RuntimeError(message)


def expand_path(value: str) -> Path:
    return Path(os.path.expandvars(value)).expanduser().resolve()


def read_toml(path: Path) -> dict[str, Any]:
    if not path.is_file():
        fail(f"配置文件不存在：{path}")
    with path.open("rb") as f:
        return tomllib.load(f)


def commands() -> tuple[str, str, str]:
    env_path = f"{HOME}/.local/bin:/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin"
    os.environ["PATH"] = env_path + ":" + os.environ.get("PATH", "")
    python = shutil.which("python3.12") or sys.executable
    asmr = shutil.which("asmr")
    asmrone = shutil.which("asmrone")
    aria2c = shutil.which("aria2c")
    if not asmr:
        fail("找不到 asmr 命令。请确认 pipx 的 ~/.local/bin 已安装并加入 PATH。")
    if not asmrone:
        fail("找不到 asmrone 命令。请先安装 asmrone CLI。")
    if not aria2c:
        fail("找不到 aria2c。请先运行 brew install aria2。")
    return asmr, asmrone, aria2c


def is_disk_full_error(value: Any) -> bool:
    """Recognize ENOSPC from Python, subprocess output, or wrapped CLI tracebacks."""
    if isinstance(value, OSError) and value.errno == errno.ENOSPC:
        return True
    message = str(value).casefold()
    return any(marker in message for marker in (
        "no space left on device",
        "errno 28",
        "disk is full",
        "not enough space on the device",
    ))


def run_cmd(
    args: list[str],
    *,
    input_text: str | None = None,
    timeout: int = 120,
    log_failure: bool = True,
) -> subprocess.CompletedProcess[str]:
    logging.info("执行：%s", " ".join(args))
    p = subprocess.run(
        args,
        input=input_text,
        text=True,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        timeout=timeout,
        env=os.environ.copy(),
    )
    combined_output = (p.stdout or "") + "\n" + (p.stderr or "")
    if is_disk_full_error(combined_output):
        raise DiskSpaceExhausted(
            f"外部命令遇到磁盘空间耗尽（ENOSPC）；立即停止，不再重试下载探测。"
            f"命令：{' '.join(args)}；输出：{combined_output.strip()[-1800:]}"
        )
    if p.returncode != 0 and log_failure:
        detail = combined_output.strip()
        logging.error("命令失败（退出码 %s）：%s", p.returncode, detail[-5000:])
    return p


def parse_json_output(p: subprocess.CompletedProcess[str], label: str) -> Any:
    if p.returncode != 0:
        detail = ((p.stdout or "") + "\n" + (p.stderr or "")).strip()
        fail(f"{label} 失败（退出码 {p.returncode}），详情：{detail[-1500:]}；完整日志：{LOG_FILE}")
    try:
        return json.loads(p.stdout)
    except json.JSONDecodeError as e:
        fail(f"{label} 没有返回有效 JSON：{e}；输出：{p.stdout[:1000]}")


def get_key(obj: dict[str, Any], *keys: str, default: Any = None) -> Any:
    for key in keys:
        if key in obj:
            return obj[key]
    return default


def get_work_id(work: dict[str, Any]) -> int:
    value = work.get("id")
    if value is None:
        fail(f"播放列表条目缺少作品 ID：{work}")
    return int(value)


def source_reference(work: dict[str, Any], work_id: int) -> str:
    raw = get_key(work, "source_id", "sourceId")
    if isinstance(raw, str) and re.fullmatch(r"(?:RJ|VJ|BJ)\d+", raw, re.IGNORECASE):
        return raw.upper()
    prefix = str(get_key(work, "source_type", "sourceType", default="RJ")).upper()
    if prefix not in {"RJ", "VJ", "BJ"}:
        prefix = "RJ"
    return f"{prefix}{work_id:08d}"


def pace_asmrone_request() -> None:
    """Keep requests to the same ASMR.one mirror from arriving in a burst."""
    global _LAST_ASMRONE_REQUEST_MONOTONIC
    interval = ASMRONE_MIN_REQUEST_INTERVAL_SECONDS
    if interval > 0 and _LAST_ASMRONE_REQUEST_MONOTONIC:
        elapsed = time.monotonic() - _LAST_ASMRONE_REQUEST_MONOTONIC
        remaining = interval - elapsed
        if remaining > 0:
            time.sleep(remaining)
    _LAST_ASMRONE_REQUEST_MONOTONIC = time.monotonic()


def retry_after_seconds(value: Any) -> float | None:
    """Parse Retry-After as seconds or an HTTP date."""
    if value is None:
        return None
    raw = str(value).strip()
    if not raw:
        return None
    try:
        return max(0.0, float(raw))
    except ValueError:
        pass
    try:
        dt = parsedate_to_datetime(raw)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return max(0.0, (dt - datetime.now(timezone.utc)).total_seconds())
    except Exception:
        return None


def retry_after_from_text(value: str) -> float | None:
    match = re.search(r"retry[- ]after\s*[:=]?\s*(\d+(?:\.\d+)?)", value, re.IGNORECASE)
    return float(match.group(1)) if match else None


def is_transient_asmrone_error(value: str) -> bool:
    """Recognize rate limits, temporary server failures, and network interruptions."""
    lowered = (value or "").lower()
    if not lowered.strip():
        return False
    statuses = [
        int(code)
        for code in re.findall(
            r"\bhttp(?:/\d(?:\.\d)?)?\s*(\d{3})\b|\bstatus(?:\s+code)?\s*[:=]?\s*(\d{3})\b",
            lowered,
        )
        for code in code if code
    ]
    if any(code in (401, 403) for code in statuses):
        return False
    if any(code in (408, 425, 429) or code >= 500 for code in statuses):
        return True
    markers = (
        "rate-limited", "rate limited", "rate limit", "too many requests",
        "temporarily unavailable", "temporary failure", "service unavailable",
        "bad gateway", "gateway timeout", "connection reset", "connection aborted",
        "connection refused", "remote end closed connection", "network is unreachable",
        "name or service not known", "temporary failure in name resolution",
        "timed out", "timeout", "tls handshake", "server disconnected",
        "try again later", "please retry",
    )
    return any(marker in lowered for marker in markers)


def is_auth_failure(value: Any) -> bool:
    message = str(value).lower()
    return bool(
        re.search(r"\bhttp(?:/\d(?:\.\d)?)?\s*(?:401|403)\b", message)
        or re.search(r"\bstatus(?:\s+code)?\s*[:=]?\s*(?:401|403)\b", message)
        or "unauthorized" in message
        or "forbidden" in message
    )


def is_permanent_network_error(value: Any) -> bool:
    message = str(value).lower()
    markers = (
        "certificate verify failed", "hostname mismatch", "unknown url type",
        "no host given", "unsupported url scheme", "invalid url",
    )
    return any(marker in message for marker in markers)


def retry_delay(attempt: int, retry_after: float | None = None) -> float:
    """Exponential backoff, capped at 10 minutes, with modest jitter."""
    exponent = min(max(attempt - 1, 0), 20)
    delay = min(ASMRONE_RETRY_BASE_SECONDS * (2 ** exponent), ASMRONE_RETRY_MAX_SECONDS)
    if retry_after is not None:
        delay = max(delay, min(max(0.0, retry_after), ASMRONE_RETRY_MAX_SECONDS))
    jitter = random.uniform(0.0, min(10.0, delay * 0.10)) if delay > 0 else 0.0
    return min(delay + jitter, ASMRONE_RETRY_MAX_SECONDS)


def retry_is_allowed(attempt: int) -> bool:
    return ASMRONE_RETRY_MAX_ATTEMPTS == 0 or attempt <= ASMRONE_RETRY_MAX_ATTEMPTS


def log_retry_wait(label: str, attempt: int, delay: float, detail: str) -> None:
    logging.warning(
        "%s 遇到 ASMR.one 临时限流/网络故障；第 %s 次失败，%s 秒后自动重试。"
        "退避上限=%s 秒；不会重置下载状态、重复导入或提前移除 Marked。原因：%s",
        label, attempt, int(round(delay)), int(ASMRONE_RETRY_MAX_SECONDS), detail[-500:],
    )


def run_asmrone(
    asmrone: str,
    *args: str,
    timeout: int = 180,
    input_text: str | None = None,
    log_failure: bool = True,
) -> subprocess.CompletedProcess[str]:
    # Includes mutations as well as reads: no request burst after a long download.
    pace_asmrone_request()
    return run_cmd(
        [asmrone, "--mirror", "mirror-200", *args],
        input_text=input_text,
        timeout=timeout,
        log_failure=log_failure,
    )


def run_asmrone_read(
    asmrone: str,
    *args: str,
    timeout: int = 180,
    expect_json: bool = False,
    label: str | None = None,
) -> subprocess.CompletedProcess[str]:
    """Retry safe ASMR.one CLI reads indefinitely on transient errors; never retries writes."""
    attempt = 0
    operation = label or "ASMR.one 只读请求"
    while True:
        attempt += 1
        try:
            result = run_asmrone(
                asmrone, *args, timeout=timeout, log_failure=False
            )
        except (subprocess.TimeoutExpired, OSError) as exc:
            detail = str(exc)
            if not is_transient_asmrone_error(detail):
                raise
            if not retry_is_allowed(attempt):
                raise RuntimeError(f"{operation} 超过配置的重试次数：{detail}") from exc
            delay = retry_delay(attempt)
            log_retry_wait(operation, attempt, delay, detail)
            time.sleep(delay)
            continue

        detail = (result.stdout or "") + "\n" + (result.stderr or "")
        retryable = is_transient_asmrone_error(detail)
        if result.returncode == 0:
            if expect_json:
                if not (result.stdout or "").strip():
                    retryable = True
                else:
                    try:
                        json.loads(result.stdout)
                    except json.JSONDecodeError:
                        # Some proxies return a temporary HTML/rate-limit page with exit code 0.
                        retryable = retryable or is_transient_asmrone_error(detail)
                        if not retryable:
                            return result
                    else:
                        return result
            else:
                if not retryable:
                    return result
        elif not retryable:
            logging.error(
                "%s 遇到不可自动重试的 CLI 错误（退出码 %s）：%s",
                operation, result.returncode, detail[-2000:],
            )
            return result

        if not retry_is_allowed(attempt):
            logging.error("%s 达到配置的最大重试次数 %s。", operation, ASMRONE_RETRY_MAX_ATTEMPTS)
            return result
        retry_after = retry_after_from_text(detail)
        delay = retry_delay(attempt, retry_after)
        log_retry_wait(operation, attempt, delay, detail.strip() or "CLI 返回空响应")
        time.sleep(delay)


def expected_username(manager_cfg: dict[str, Any]) -> str:
    username = str(getattr(USER_CONFIG, "ASMRONE_USERNAME", "") or manager_cfg.get("username", "")).strip()
    if not username or username.lower() == "guest":
        fail("ASMRManager 配置中的 username 不是你的个人账号；拒绝使用 guest 执行云端评分/移除。")
    return username


def ensure_asmrone_login(asmrone: str, manager_cfg: dict[str, Any]) -> str:
    username = expected_username(manager_cfg)
    who = run_asmrone_read(asmrone, "whoami", label="核验 asmrone 登录账号")
    current = who.stdout.strip().splitlines()[0].strip() if who.returncode == 0 and who.stdout.strip() else ""
    if current != username:
        password = str(getattr(USER_CONFIG, "ASMRONE_PASSWORD", "") or manager_cfg.get("password", ""))
        if not password:
            fail("asmrone 当前账号与 ASMRManager 不一致，且 ASMRManager 配置没有可用密码。请手动执行 asmrone login。")
        logging.info("asmrone 登录账号与 ASMRManager 不一致，尝试使用本机配置中的凭据重新登录（密码不会写入日志或命令行）。")
        login = run_asmrone(asmrone, "login", username, input_text=password + "\n", timeout=120)
        if login.returncode != 0:
            fail("asmrone 自动登录失败。请手动执行 asmrone login，然后重新运行。")
        who = run_asmrone_read(asmrone, "whoami", label="核验 asmrone 登录账号")
        current = who.stdout.strip().splitlines()[0].strip() if who.returncode == 0 and who.stdout.strip() else ""
    if current != username:
        fail(f"账号校验失败：期望账号与当前 asmrone 账号不一致（当前输出：{current!r}）。为避免对 guest 或其他账号写入，已停止。")
    logging.info("账号校验通过：%s", username)
    return username


def get_api_base(asmrone_cfg: dict[str, Any]) -> str:
    custom = str(get_key(asmrone_cfg, "base-url", "base_url", default="")).strip()
    if custom:
        return custom.rstrip("/")
    mirror = str(asmrone_cfg.get("mirror", "mirror-200")).lower()
    mapping = {
        "original": "https://api.asmr.one/api",
        "mirror-100": "https://api.asmr-100.com/api",
        "mirror-200": "https://api.asmr-200.com/api",
        "mirror-300": "https://api.asmr-300.com/api",
        "100": "https://api.asmr-100.com/api",
        "200": "https://api.asmr-200.com/api",
        "300": "https://api.asmr-300.com/api",
        "latest": "https://api.asmr-200.com/api",
    }
    if mirror not in mapping:
        fail(f"不支持的 asmrone mirror 配置：{mirror}")
    return mapping[mirror]


def read_bearer_token(username: str, base_url: str) -> str:
    xdg = os.environ.get("XDG_CONFIG_HOME")
    cache_root = Path(xdg).expanduser() if xdg else HOME / ".config"
    token_file = cache_root / "asmrone/tokens.json"
    if not token_file.is_file():
        fail(f"找不到 asmrone token 缓存：{token_file}。请先执行 asmrone login。")
    try:
        entries = json.loads(token_file.read_text(encoding="utf-8"))
    except Exception as e:
        fail(f"无法读取 asmrone token 缓存：{e}")
    entry = entries.get(f"{base_url}|{username}")
    if not entry:
        fail("token 缓存中没有当前账号/镜像的登录记录。请执行 asmrone login。")
    expiry = entry.get("expiresAt")
    if not entry.get("token") or not isinstance(expiry, (int, float)) or expiry <= time.time():
        fail("asmrone 登录令牌已过期或无效。请手动执行 asmrone login 后再运行。")
    return str(entry["token"])


def api_put_star_only(base_url: str, token: str, work_id: int) -> None:
    # Repeating this PUT is idempotent: it always sets the same personal rating
    # and starOnly=true explicitly preserves progress and review_text.
    api_json_request(
        base_url,
        token,
        "/review?starOnly=true",
        method="PUT",
        payload={"work_id": work_id, "rating": RATING},
        timeout=60,
    )


class APIRequestError(RuntimeError):
    def __init__(self, status: int | None, message: str):
        super().__init__(message)
        self.status = status


def api_json_request(
    base_url: str,
    token: str,
    path: str,
    *,
    method: str = "GET",
    payload: dict[str, Any] | None = None,
    timeout: int = 60,
) -> Any:
    """Paced authenticated request with persistent retry for transient failures.

    GET requests are safe to repeat. The only current write calls are PUTs that
    set an explicit, stable rating/progress value, so replaying the same payload
    is idempotent and protects the job if a response is lost after server commit.
    """
    upper_method = method.upper()
    if upper_method not in {"GET", "PUT"}:
        raise ValueError(f"api_json_request 不自动重试非幂等 HTTP 方法：{method}")
    if upper_method == "PUT" and not path.startswith("/review"):
        raise ValueError(f"api_json_request 只允许对 /review 执行可重复 PUT：{path}")
    method = upper_method
    url = base_url.rstrip("/") + path
    body = json.dumps(payload, ensure_ascii=False).encode("utf-8") if payload is not None else None
    headers = {
        "Authorization": f"Bearer {token}",
        "Accept": "application/json",
        "User-Agent": "asmr-marked-automation/2.0-resilient",
    }
    if body is not None:
        headers["Content-Type"] = "application/json"

    attempt = 0
    while True:
        attempt += 1
        pace_asmrone_request()
        req = urllib.request.Request(url, data=body, method=method, headers=headers)
        try:
            with urllib.request.urlopen(req, timeout=timeout) as response:
                raw = response.read().decode("utf-8", "replace")
                if not raw.strip():
                    if method == "GET":
                        if not retry_is_allowed(attempt):
                            raise APIRequestError(response.status, "API GET 连续返回空响应，达到最大重试次数。")
                        delay = retry_delay(attempt)
                        log_retry_wait(f"API {method} {path}", attempt, delay, "HTTP 200 空响应")
                        time.sleep(delay)
                        continue
                    return {}
                try:
                    return json.loads(raw)
                except json.JSONDecodeError as exc:
                    if is_transient_asmrone_error(raw):
                        if not retry_is_allowed(attempt):
                            raise APIRequestError(response.status, f"API 返回临时错误页且达到最大重试次数：{raw[:500]}") from exc
                        delay = retry_delay(attempt)
                        log_retry_wait(f"API {method} {path}", attempt, delay, raw)
                        time.sleep(delay)
                        continue
                    raise APIRequestError(response.status, f"API 返回非 JSON 内容：{raw[:500]}") from exc
        except urllib.error.HTTPError as exc:
            detail = exc.read().decode("utf-8", "replace")[:1000]
            if exc.code in (401, 403):
                raise APIRequestError(exc.code, f"API 认证/权限失败，HTTP {exc.code}：{detail}") from exc
            if exc.code in (408, 425, 429) or exc.code >= 500:
                if not retry_is_allowed(attempt):
                    raise APIRequestError(exc.code, f"API 请求达到最大重试次数，HTTP {exc.code}：{detail}") from exc
                retry_after = retry_after_seconds(exc.headers.get("Retry-After") if exc.headers else None)
                delay = retry_delay(attempt, retry_after)
                log_retry_wait(f"API {method} {path} HTTP {exc.code}", attempt, delay, detail)
                time.sleep(delay)
                continue
            raise APIRequestError(exc.code, f"API 请求失败，HTTP {exc.code}：{detail}") from exc
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            if is_permanent_network_error(exc):
                raise APIRequestError(None, f"API 网络配置/证书错误，停止自动重试：{exc}") from exc
            if not retry_is_allowed(attempt):
                raise APIRequestError(None, f"API 网络请求达到最大重试次数：{exc}") from exc
            delay = retry_delay(attempt)
            log_retry_wait(f"API {method} {path} 网络请求", attempt, delay, str(exc))
            time.sleep(delay)
            continue


def api_get_review_page(base_url: str, token: str, page: int, page_size: int) -> tuple[list[dict[str, Any]], int | None]:
    query = urllib.parse.urlencode({"order": "id", "sort": "asc", "page": page, "pageSize": page_size})
    payload = api_json_request(base_url, token, "/review?" + query)
    if not isinstance(payload, dict):
        raise RuntimeError(f"读取评价列表第 {page} 页时返回格式异常：{type(payload).__name__}")

    data = payload.get("data", payload)
    works_obj = data.get("works", []) if isinstance(data, dict) else []
    pagination = data.get("pagination", {}) if isinstance(data, dict) else {}
    if isinstance(works_obj, dict):
        pagination = works_obj.get("pagination", pagination)
        works = works_obj.get("works", [])
    else:
        works = works_obj
    if not isinstance(works, list) or any(not isinstance(item, dict) for item in works):
        raise RuntimeError(f"评价列表第 {page} 页的 works 字段不是有效数组。")

    total = None
    if isinstance(pagination, dict):
        raw_total = get_key(pagination, "total_count", "totalCount", "total", default=None)
        if raw_total is not None:
            try:
                total = int(raw_total)
            except (TypeError, ValueError):
                total = None
    return works, total


def api_get_work_detail(base_url: str, token: str, work_id: int) -> dict[str, Any]:
    payload = api_json_request(base_url, token, f"/work/{work_id}")
    if not isinstance(payload, dict):
        raise RuntimeError(f"作品 {work_id} 详情返回格式异常。")
    work = payload.get("work", payload)
    if not isinstance(work, dict):
        raise RuntimeError(f"作品 {work_id} 详情中缺少 work 对象。")
    return work


def progress_text(value: Any) -> str:
    if isinstance(value, dict):
        value = get_key(value, "value", "name", "status", default="")
    return str(value or "").strip().lower()


def api_put_listened_preserving_rating(
    base_url: str,
    token: str,
    work_id: int,
    rating: int,
    *,
    review_text_present: bool = False,
    review_text: Any = None,
) -> None:
    # Preserve the current personal rating and, when exposed by the API, the existing review text.
    payload: dict[str, Any] = {"work_id": work_id, "rating": rating, "progress": "listened"}
    if review_text_present:
        payload["review_text"] = review_text
    api_json_request(base_url, token, "/review?starOnly=false", method="PUT", payload=payload)


def mark_one_as_listened(
    base_url: str,
    token: str,
    work_id: int,
    *,
    expected_rating: int | None = None,
    existing_review_text_present: bool = False,
    existing_review_text: Any = None,
) -> bool:
    before = api_get_work_detail(base_url, token, work_id)
    rating = get_key(before, "user_rating", "userRating")
    if not isinstance(rating, int) or not 1 <= rating <= 5:
        raise RuntimeError(f"作品 {work_id} 没有有效的个人评分，拒绝标记听过。")
    if expected_rating is not None and rating != expected_rating:
        raise RuntimeError(f"作品 {work_id} 的个人评分已变化：预期 {expected_rating}，实际 {rating}；拒绝继续。")

    old_progress = progress_text(get_key(before, "progress"))
    note_keys = ("review_text", "reviewText")
    detail_note_present = any(key in before for key in note_keys)
    note_present = detail_note_present or existing_review_text_present
    old_note = get_key(before, *note_keys) if detail_note_present else existing_review_text
    api_put_listened_preserving_rating(
        base_url, token, work_id, rating,
        review_text_present=note_present,
        review_text=old_note,
    )
    after = api_get_work_detail(base_url, token, work_id)
    new_rating = get_key(after, "user_rating", "userRating")
    new_progress = progress_text(get_key(after, "progress"))
    if new_rating != rating:
        raise RuntimeError(f"作品 {work_id} 标记听过后评分发生变化：{rating!r} → {new_rating!r}。")
    if new_progress != "listened":
        raise RuntimeError(f"作品 {work_id} 标记听过后回读进度仍为 {new_progress!r}，未确认成功。")
    if note_present and get_key(after, *note_keys) != old_note:
        raise RuntimeError(f"作品 {work_id} 标记听过后评价文本发生变化；请检查该作品。")
    logging.info("已确认：作品 %s 的评分仍为 %s 星，收听进度已变为 listened。", work_id, rating)
    return True


def mark_all_rated_as_listened(base_url: str, token: str, *, apply: bool) -> int:
    page_size = max(50, min(200, PAGE_SIZE))
    all_works: list[dict[str, Any]] = []
    seen_ids: set[int] = set()
    page = 1
    expected_total: int | None = None

    while True:
        works, total = api_get_review_page(base_url, token, page, page_size)
        if expected_total is None and total is not None:
            expected_total = total
        if not works:
            break
        for work in works:
            raw_id = work.get("id")
            if raw_id is None:
                raise RuntimeError(f"评价列表第 {page} 页出现没有 ID 的作品：{work}")
            work_id = int(raw_id)
            if work_id in seen_ids:
                raise RuntimeError(f"评价列表分页出现重复作品 ID {work_id}；为避免漏处理，已停止。")
            seen_ids.add(work_id)
            all_works.append(work)
        if expected_total is not None and len(all_works) >= expected_total:
            break
        if len(works) < page_size:
            break
        page += 1
        if page > 10000:
            raise RuntimeError("评价列表分页超过安全上限，已停止。")

    if expected_total is not None and len(all_works) != expected_total:
        raise RuntimeError(f"评价列表分页不完整：接口总数 {expected_total}，实际读取 {len(all_works)}。")

    rated: list[dict[str, Any]] = []
    for work in all_works:
        rating = get_key(work, "user_rating", "userRating")
        if isinstance(rating, int) and 1 <= rating <= 5:
            rated.append(work)

    already_listened = [w for w in rated if progress_text(get_key(w, "progress")) == "listened"]
    pending = rated
    logging.info("评价列表读取完成：%s 部作品；其中有个人评分 %s 部；已经听过 %s 部；待标记 %s 部。",
                 len(all_works), len(rated), len(already_listened), len(pending))
    if pending:
        sample = [
            f"{get_key(w, 'source_id', 'sourceId', default=w.get('id'))}"
            f"（{get_key(w, 'user_rating', 'userRating')}星，进度={progress_text(get_key(w, 'progress')) or '未设置'}）"
            for w in pending[:20]
        ]
        logging.info("待标记示例（最多 20 部）：%s", "；".join(sample))

    if not apply:
        logging.info("预览模式：没有修改任何作品。确认数量后，使用 --mark-rated-listened --apply 执行。")
        return 0

    success = 0
    skipped = 0
    failures: list[tuple[int, str]] = []
    for index, item in enumerate(rated, start=1):
        work_id = int(item["id"])
        rating = int(get_key(item, "user_rating", "userRating"))
        logging.info("批量标记进度：%s/%s；作品 ID=%s。", index, len(pending), work_id)
        try:
            note_keys = ("review_text", "reviewText")
            item_note_present = any(key in item for key in note_keys)
            changed = mark_one_as_listened(
                base_url, token, work_id,
                expected_rating=rating,
                existing_review_text_present=item_note_present,
                existing_review_text=get_key(item, *note_keys) if item_note_present else None,
            )
            if changed:
                success += 1
            else:
                skipped += 1
        except APIRequestError as exc:
            if exc.status in (401, 403):
                raise
            failures.append((work_id, str(exc)))
            logging.error("作品 %s 标记失败，继续处理下一部：%s", work_id, exc)
        except Exception as exc:
            failures.append((work_id, str(exc)))
            logging.error("作品 %s 标记失败，继续处理下一部：%s", work_id, exc)
        time.sleep(0.25)

    logging.info("批量标记结束：成功提交 %s 部（包含原本已 listened 的作品）；失败 %s 部。", success, len(failures))
    if failures:
        fail("有作品未能确认标记成功：" + "; ".join(f"{wid}: {msg}" for wid, msg in failures[:10]))
    return 0


def playlist_list_count(asmrone: str) -> tuple[str, int | None]:
    """Read the same playlist's count from the playlist-list endpoint."""
    p = run_asmrone_read(
        asmrone,
        "playlist", "list", "--filter", "all", "--page", "1",
        "--page-size", "100", "--json",
        expect_json=True, label="读取 Marked 列表摘要",
    )
    payload = parse_json_output(p, "核对 Marked 列表摘要")
    playlists = payload.get("playlists", [])
    if not isinstance(playlists, list):
        fail("播放列表摘要 JSON 中没有有效的 playlists 列表。")
    matched = next(
        (item for item in playlists if str(item.get("id", "")) == PLAYLIST_ID),
        None,
    )
    if matched is None:
        fail("playlist list 接口没有返回目标 Marked 列表；拒绝继续。")
    name = str(matched.get("name", ""))
    if name != PLAYLIST_NAME:
        fail(f"playlist list 中目标 ID 的名称不是 {PLAYLIST_NAME!r}，实际为 {name!r}。")
    raw_count = get_key(matched, "worksCount", "works_count")
    count = int(raw_count) if isinstance(raw_count, (int, float)) else None
    if count is not None and count <= 0:
        count = None  # Some server responses leave system-list counts at zero.
    return name, count


def playlist_snapshot(asmrone: str) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    """Read a best-effort Marked snapshot while allowing the user to edit the list.

    Marked is mutable while this script is running. Offset-based pagination can
    therefore overlap or miss an item when a work is added/removed between page
    requests. The API's totalCount is only a hint, not a transaction snapshot.
    We de-duplicate by work ID, verify page 1 again, and retry a changing snapshot
    a few times. If the list keeps changing, return the latest de-duplicated view
    instead of stopping the whole automation for a harmless count mismatch.
    """
    max_consistency_passes = 3
    last_snapshot: tuple[dict[str, Any], list[dict[str, Any]], dict[str, Any]] | None = None
    last_complete_ids: tuple[int, ...] | None = None

    def validate_playlist_identity(obj: dict[str, Any], label: str) -> dict[str, Any]:
        metadata = obj.get("playlist", {})
        if not isinstance(metadata, dict):
            fail(f"{label} 返回的 playlist 元数据格式异常。")
        if str(metadata.get("id", "")) != PLAYLIST_ID:
            fail(f"{label} 的播放列表 ID 不匹配：{metadata.get('id')!r}")
        if str(metadata.get("name", "")) != PLAYLIST_NAME:
            fail(
                f"{label} 中目标 ID 对应的列表名称不是 {PLAYLIST_NAME!r}，"
                f"实际为 {metadata.get('name')!r}。拒绝执行。"
            )
        return metadata

    def parse_page_total(page_info: dict[str, Any], fallback: int) -> int:
        raw = get_key(page_info, "totalCount", "total_count", default=fallback)
        try:
            value = int(raw)
        except (TypeError, ValueError):
            return fallback
        return max(0, value)

    def parse_page_items(obj: dict[str, Any], label: str) -> tuple[list[dict[str, Any]], dict[str, Any]]:
        works_obj = obj.get("works", {})
        if not isinstance(works_obj, dict):
            fail(f"{label} 的 works 数据格式异常。")
        page_items = works_obj.get("works", [])
        if not isinstance(page_items, list) or any(not isinstance(item, dict) for item in page_items):
            fail(f"{label} 的作品数据不是有效数组。")
        page_info = works_obj.get("pagination", {})
        if not isinstance(page_info, dict):
            page_info = {}
        return page_items, page_info

    for consistency_pass in range(1, max_consistency_passes + 1):
        first = run_asmrone_read(
            asmrone,
            "playlist", "show", PLAYLIST_ID,
            "--page", "1", "--page-size", str(PAGE_SIZE), "--json",
            expect_json=True, label=f"读取 Marked 第 1 页（快照检查 {consistency_pass}）",
        )
        payload = parse_json_output(first, "获取 Marked 播放列表")
        metadata = validate_playlist_identity(payload, "Marked 第 1 页")
        first_items, first_page_info = parse_page_items(payload, "Marked 第 1 页")

        # Treat pagination metadata as hints only. Some ASMR.one responses use
        # currentPage=0 (zero-based metadata) even when we explicitly requested
        # --page 1; other responses briefly report pageSize=0 or a stale totalCount
        # while the user is editing Marked. The request arguments, not these fields,
        # define which page we are reading.
        requested_page_size = max(1, int(PAGE_SIZE))
        total = parse_page_total(first_page_info, len(first_items))
        raw_current_page = get_key(first_page_info, "currentPage", "current_page", default=None)
        raw_page_size = get_key(first_page_info, "pageSize", "page_size", default=None)
        try:
            reported_current_page = int(raw_current_page) if raw_current_page is not None else None
        except (TypeError, ValueError):
            reported_current_page = None
        try:
            reported_page_size = int(raw_page_size) if raw_page_size is not None else None
        except (TypeError, ValueError):
            reported_page_size = None
        page_size = requested_page_size
        if reported_current_page not in (None, 1):
            logging.warning(
                "ASMR.one 分页元数据 currentPage=%s 与本次请求页码 1 不一致；"
                "忽略该字段，按实际请求页码继续。",
                reported_current_page,
            )
        if reported_page_size not in (None, requested_page_size):
            logging.warning(
                "ASMR.one 分页元数据 pageSize=%s 与请求值 %s 不一致；"
                "本轮按请求值计算分页。",
                reported_page_size, requested_page_size,
            )

        # Preserve server order while collapsing duplicates caused by offset shifts.
        unique_items: dict[int, dict[str, Any]] = {}
        duplicate_ids: set[int] = set()
        for item in first_items:
            work_id = get_work_id(item)
            if work_id in unique_items:
                duplicate_ids.add(work_id)
            unique_items[work_id] = item
        first_signature = tuple(get_work_id(item) for item in first_items)
        observed_totals: set[int] = {total}

        max_pages = max(1, (total + page_size - 1) // page_size)
        # A full page is evidence that another page may exist even when totalCount
        # is stale, zero, or temporarily smaller than the live queue. Always start
        # with requested page 2; never derive the next request from currentPage.
        if len(first_items) >= page_size:
            max_pages = max(max_pages, 2)
        # We know pagination has ended only when a requested page is empty, or
        # when the final expected page is shorter than the requested page size.
        reached_end = len(first_items) < page_size and total <= len(first_items)
        page_number = 2
        while page_number <= max_pages:
            p = run_asmrone_read(
                asmrone,
                "playlist", "show", PLAYLIST_ID,
                "--page", str(page_number), "--page-size", str(page_size), "--json",
                expect_json=True, label=f"读取 Marked 第 {page_number} 页（快照检查 {consistency_pass}）",
            )
            obj = parse_json_output(p, f"读取 Marked 第 {page_number} 页")
            page_metadata = validate_playlist_identity(obj, f"Marked 第 {page_number} 页")
            page_items, page_info = parse_page_items(obj, f"Marked 第 {page_number} 页")
            page_total = parse_page_total(page_info, total)
            observed_totals.add(page_total)
            # New works can push the queue into another page while we are reading it.
            max_pages = max(max_pages, (page_total + page_size - 1) // page_size)
            if not page_items:
                reached_end = True
                break
            for item in page_items:
                work_id = get_work_id(item)
                if work_id in unique_items:
                    duplicate_ids.add(work_id)
                unique_items[work_id] = item
            # If the server returned a full page, continue at least one more page
            # even when its totalCount is stale. This also handles exact multiples
            # (e.g. exactly 2,100 items) by probing the following page for emptiness.
            if len(page_items) >= page_size:
                max_pages = max(max_pages, page_number + 1)
            elif page_number >= max_pages:
                reached_end = True
            page_number += 1
            if page_number > 10000:
                fail("Marked 分页超过安全上限 10000 页；队列结构可能异常，已停止。")

        # Re-read page 1 after the traversal. A changed count/head means the list
        # was edited during pagination, so take another pass before trusting order.
        verify_first = run_asmrone_read(
            asmrone,
            "playlist", "show", PLAYLIST_ID,
            "--page", "1", "--page-size", str(page_size), "--json",
            expect_json=True, label=f"复核 Marked 第 1 页（快照检查 {consistency_pass}）",
        )
        verify_payload = parse_json_output(verify_first, "复核 Marked 播放列表")
        verify_metadata = validate_playlist_identity(verify_payload, "Marked 第 1 页复核")
        verify_items, verify_page_info = parse_page_items(verify_payload, "Marked 第 1 页复核")
        verify_total = parse_page_total(verify_page_info, total)
        observed_totals.add(verify_total)
        verify_signature = tuple(get_work_id(item) for item in verify_items)

        result_items = list(unique_items.values())
        result_ids = tuple(get_work_id(item) for item in result_items)
        # totalCount can lag behind a live Marked edit, so it is not the sole
        # completeness test. Reaching the end of the requested-page traversal
        # is primary evidence; if metadata remains inconsistent, require two
        # consecutive complete traversals with the same ordered IDs.
        metadata_consistent = (
            total == verify_total
            and len(result_items) == verify_total
            and len(observed_totals) == 1
        )
        repeated_complete_snapshot = (
            reached_end
            and last_complete_ids is not None
            and last_complete_ids == result_ids
        )
        stable = (
            reached_end
            and first_signature == verify_signature
            and not duplicate_ids
            and (metadata_consistent or repeated_complete_snapshot)
        )
        if reached_end:
            last_complete_ids = result_ids
        snapshot_metadata = dict(verify_metadata)
        # Internal hint used by remove_work_from_marked: an unstable snapshot must
        # never be the sole evidence that a work has disappeared from Marked.
        snapshot_metadata["_snapshot_stable"] = stable
        last_snapshot = (snapshot_metadata, result_items, {
            "initial_total": total,
            "verified_total": verify_total,
            "unique_count": len(result_items),
            "duplicates": sorted(duplicate_ids),
            "observed_totals": sorted(observed_totals),
            "first_page_changed": first_signature != verify_signature,
            "reached_end": reached_end,
            "repeated_complete_snapshot": repeated_complete_snapshot,
        })

        if stable:
            logging.info(
                "采用稳定 Marked 分页快照：%s 个作品；读取期间未检测到列表变化。",
                len(result_items),
            )
            return snapshot_metadata, result_items

        logging.warning(
            "Marked 在分页读取期间发生变化（检查 %s/%s）：初始总数=%s，复核总数=%s，"
            "去重后=%s，重复 ID=%s，期间观察到总数=%s，已到列表末尾=%s；将重新读取，不会因此停止自动化。",
            consistency_pass, max_consistency_passes, total, verify_total,
            len(result_items), len(duplicate_ids), sorted(observed_totals), reached_end,
        )

    if last_snapshot is None:
        fail("无法读取 Marked 列表。")

    snapshot_metadata, result_items, details = last_snapshot
    logging.warning(
        "Marked 持续处于动态变化状态；已使用最近一次去重结果继续自动化。"
        "初始总数=%s，复核总数=%s，去重后=%s，重复 ID=%s。"
        "下一轮会重新读取最新队列。",
        details["initial_total"], details["verified_total"],
        details["unique_count"], details["duplicates"][:20],
    )
    return snapshot_metadata, result_items


def fetch_work(asmrone: str, work_id: int) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    p = run_asmrone_read(
        asmrone, "work", str(work_id), "--json", "--tracks", timeout=180,
        expect_json=True, label=f"读取作品 {work_id} 详情与音轨",
    )
    payload = parse_json_output(p, f"读取作品 {work_id} 的资料与音轨")
    work = payload.get("work", payload)
    tracks = payload.get("tracks", [])
    if not isinstance(tracks, list):
        fail(f"作品 {work_id} 的音轨信息格式异常。")
    return work, tracks


def select_audio_tracks(tracks: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Apply SE/BGM exclusions, then select all tracks from the first available format tier.

    File extension is authoritative for candidate selection. AVI/MKV/MP4 and other
    containers are accepted here; after download ffprobe must confirm an audio stream.
    This permits audio tracks wrapped in video-capable containers without importing
    video-only files or unrecognized file types.
    """
    candidates: dict[int, list[dict[str, Any]]] = {}
    for track in tracks:
        path = str(track.get("path", ""))
        if not path:
            continue
        if bool(USER_CONFIG.REQUIRE_SE) and NO_SE_RE.search(path):
            continue
        if EXCLUDE_NO_BGM and NO_BGM_RE.search(path):
            continue
        suffix = Path(path).suffix.lower()
        rank = AUDIO_FORMAT_RANK.get(suffix)
        if rank is None:
            continue
        # Do not rely solely on the upstream `kind` value: media containers such
        # as AVI can be classified inconsistently. ffprobe verifies the audio stream
        # before conversion, and only configured extensions reach this point.
        candidates.setdefault(rank, []).append(track)

    if not candidates:
        return []
    selected_rank = min(candidates)
    return candidates[selected_rank]


def manager_sanitize_path(path: str) -> str:
    # Mirrors ASMRManager's file-name sanitization for each tree segment.
    table = str.maketrans('/\\:*?"<>|', "_________")
    return "/".join(part.translate(table) for part in path.split("/"))


def expected_paths(selected: list[dict[str, Any]]) -> set[str]:
    return {manager_sanitize_path(str(t["path"])) for t in selected}


def load_recover(stage_dir: Path) -> list[dict[str, Any]]:
    recover = stage_dir / ".recover"
    if not recover.is_file():
        fail(f"缺少 .recover 文件：{recover}")
    try:
        data = json.loads(recover.read_text(encoding="utf-8"))
    except Exception as e:
        fail(f"无法解析 .recover：{e}")
    if not isinstance(data, list):
        fail(".recover 数据不是列表。")
    return data


def validate_recover(stage_dir: Path, selected: list[dict[str, Any]]) -> None:
    actual = {
        str(item.get("path", ""))
        for item in load_recover(stage_dir)
        if bool(item.get("should_download"))
    }
    expected = expected_paths(selected)
    if actual != expected:
        missing = sorted(expected - actual)
        extra = sorted(actual - expected)
        fail(
            "ASMRManager 实际筛选出的音轨与预期不一致；为避免下载错误版本，已停止。\n"
            f"缺少预期文件：{missing[:20]}\n意外纳入文件：{extra[:20]}\n"
            "请检查 config.toml 的 filename_filters。"
        )


def evaluate_manager_filename_filter(name: str, filters: list[dict[str, Any]]) -> int:
    """Mirror ASMRManager's name_should_download() for a file-name probe."""
    statuses: list[int] = []
    for rule in filters:
        if rule.get("range", "all") not in {"all", "file"}:
            continue
        pattern = str(rule.get("regex", ""))
        flags = re.IGNORECASE if rule.get("ignore_case", True) else 0
        matcher = re.fullmatch if rule.get("excat_match", False) else re.search
        regex_match = bool(matcher(pattern, name, flags))
        keep = not (regex_match ^ (rule.get("type", "exclude") == "include"))
        order = int(keep)
        if not keep and rule.get("disable_when_nothing_to_download", False):
            order = int(rule.get("disable_order", 1)) + 1
        if order == 0:
            return 0
        statuses.append(order)
    return max(statuses) if statuses else 1


def build_manager_filename_filter_blocks() -> list[str]:
    """Build ASMRManager filters from config.py's audio format priority tiers."""
    all_extensions = [extension for tier in AUDIO_FORMAT_PRIORITY for extension in tier]
    include_regex = r"\.(?:" + "|".join(re.escape(x) for x in all_extensions) + r")$"
    blocks = [
        "\n".join([
            "[[filename_filters]]",
            "regex = " + json.dumps(include_regex, ensure_ascii=False),
            'type = "include"',
            'range = "file"',
            "excat_match = false",
            "ignore_case = true",
            "disable_when_nothing_to_download = false",
            "disable_order = 1",
        ])
    ]

    # In ASMRManager, an excluded matching extension with
    # disable_when_nothing_to_download=true receives disable_order + 1.
    # Thus tier 2 gets rank 2, tier 3 rank 3, etc., preserving exclusive fallback.
    for rank, tier in enumerate(AUDIO_FORMAT_PRIORITY[1:], start=2):
        tier_regex = r"\.(?:" + "|".join(re.escape(x) for x in tier) + r")$"
        blocks.append("\n".join([
            "[[filename_filters]]",
            "regex = " + json.dumps(tier_regex, ensure_ascii=False),
            'type = "exclude"',
            'range = "file"',
            "excat_match = false",
            "ignore_case = true",
            "disable_when_nothing_to_download = true",
            f"disable_order = {rank - 1}",
        ]))

    exclusion_patterns: list[str] = []
    if bool(USER_CONFIG.REQUIRE_SE):
        exclusion_patterns.append(str(USER_CONFIG.NO_SE_FILENAME_PATTERN))
    if EXCLUDE_NO_BGM:
        exclusion_patterns.append(NO_BGM_FOLDER_PATTERN)
    exclusion_regex = (
        "(?:" + ")|(?:".join(exclusion_patterns) + ")"
        if exclusion_patterns else r"(?!)"
    )
    blocks.append("\n".join([
        "[[filename_filters]]",
        "regex = " + json.dumps(exclusion_regex, ensure_ascii=False),
        'type = "exclude"',
        'range = "all"',
        "excat_match = false",
        "ignore_case = true",
        "disable_when_nothing_to_download = false",
        "disable_order = 1",
    ]))
    return blocks


def _manager_filter_signature(rule: dict[str, Any]) -> tuple[Any, ...]:
    return (
        str(rule.get("regex", "")),
        str(rule.get("type", "exclude")),
        str(rule.get("range", "all")),
        bool(rule.get("excat_match", False)),
        bool(rule.get("ignore_case", True)),
        bool(rule.get("disable_when_nothing_to_download", False)),
        int(rule.get("disable_order", 1)),
    )


def _is_legacy_three_rule_filter(filters: list[dict[str, Any]]) -> bool:
    """Recognize the exact previous WAV/MP3 + no-SE/no-BGM layout for safe migration."""
    if len(filters) != 3:
        return False
    include_rules = [
        r for r in filters
        if r.get("type") == "include"
        and r.get("range") == "file"
        and "wav" in str(r.get("regex", "")).lower()
        and "mp3" in str(r.get("regex", "")).lower()
    ]
    mp3_fallback_rules = [
        r for r in filters
        if r.get("type") == "exclude"
        and r.get("range") == "file"
        and "mp3" in str(r.get("regex", "")).lower()
        and bool(r.get("disable_when_nothing_to_download", False))
    ]
    global_exclusions = [
        r for r in filters
        if r.get("type") == "exclude" and r.get("range", "all") == "all"
    ]
    return len(include_rules) == len(mp3_fallback_rules) == len(global_exclusions) == 1


def sync_manager_no_se_filter(config_path: Path) -> dict[str, Any]:
    """Synchronize audio extension tiers and no-SE/no-BGM exclusions into ASMRManager.

    The function only migrates either the previous known three-rule layout or the
    current generated layout. Unknown custom filters are never silently overwritten.
    """
    text = config_path.read_text(encoding="utf-8")
    matches = list(re.finditer(r"(?m)^\[\[filename_filters\]\]\s*$", text))
    parsed = tomllib.loads(text)
    filters = parsed.get("filename_filters", [])
    if not isinstance(filters, list) or not matches or len(filters) != len(matches):
        fail("ASMRManager filename_filters 结构异常；为避免覆盖自定义配置，停止。")

    blocks = build_manager_filename_filter_blocks()
    expected_parsed = tomllib.loads("\n\n".join(blocks))
    expected_filters = expected_parsed.get("filename_filters", [])
    current_is_generated = (
        len(filters) == len(expected_filters)
        and all(
            _manager_filter_signature(actual) == _manager_filter_signature(expected)
            for actual, expected in zip(filters, expected_filters)
        )
    )
    if not current_is_generated and not _is_legacy_three_rule_filter(filters):
        fail(
            "ASMRManager filename_filters 既不是旧版三规则，也不是本脚本生成的格式优先级规则。"
            "为避免覆盖你的自定义过滤条件，停止；请检查 config.toml 的 filename_filters。"
        )

    tail_start = matches[-1].end()
    next_table = re.search(r"(?m)^\[[A-Za-z_][^\]]*\]\s*$", text[tail_start:])
    segment_end = tail_start + next_table.start() if next_table else len(text)
    segment_start = matches[0].start()
    updated = text[:segment_start] + "\n\n".join(blocks) + "\n\n" + text[segment_end:]

    new_parsed = tomllib.loads(updated)
    new_filters = new_parsed.get("filename_filters", [])
    validate_manager_filename_filters(new_filters)

    if updated != text:
        backup = config_path.with_name(
            config_path.name + ".backup.audio-format-fix-" + time.strftime("%Y%m%d-%H%M%S")
        )
        shutil.copy2(config_path, backup)
        tmp = config_path.with_suffix(config_path.suffix + ".tmp")
        tmp.write_text(updated, encoding="utf-8")
        tmp.chmod(config_path.stat().st_mode & 0o777)
        os.replace(tmp, config_path)
        logging.info(
            "ASMRManager 音轨规则已更新：优先级=%s；支持扩展名=%s；no-SE/no-BGM 排除。备份：%s",
            AUDIO_FORMAT_PRIORITY, sorted(AUDIO_SUPPORTED_SUFFIXES), backup,
        )
    return new_parsed


def sync_manager_download_path(
    config_path: Path,
    expected_path: Path,
    legacy_paths: list[Path] | tuple[Path, ...],
) -> dict[str, Any]:
    """Update only ASMRManager's known legacy download_path, preserving a backup."""
    original = config_path.read_text(encoding="utf-8")
    parsed = tomllib.loads(original)
    current_value = parsed.get("download_path")
    if not isinstance(current_value, str) or not current_value.strip():
        raise RuntimeError("ASMRManager config.toml 缺少有效 download_path；保留现场并停止。")

    expected = Path(expected_path).expanduser().resolve(strict=False)
    current = expand_path(current_value).resolve(strict=False)
    if current == expected:
        return parsed

    allowed_legacy = {
        Path(path).expanduser().resolve(strict=False)
        for path in legacy_paths
    }
    if current not in allowed_legacy:
        raise RuntimeError(
            f"ASMRManager download_path={current} 既不是新暂存目录，也不是已知旧暂存目录；"
            "为避免覆盖自定义配置，停止。"
        )

    pattern = re.compile(
        r'(?m)^([ \t]*download_path[ \t]*=[ \t]*)("(?:\\.|[^"\\])*"|\'[^\'\r\n]*\')([ \t]*(?:#.*)?)$'
    )
    matches = list(pattern.finditer(original))
    if len(matches) != 1:
        raise RuntimeError(
            "无法唯一定位 ASMRManager config.toml 的 download_path 配置行；没有修改配置。"
        )
    match = matches[0]
    updated = (
        original[:match.start(2)]
        + json.dumps(str(expected), ensure_ascii=False)
        + original[match.end(2):]
    )
    new_parsed = tomllib.loads(updated)
    backup = config_path.with_name(
        config_path.name + ".backup-staging-path-" + time.strftime("%Y%m%d-%H%M%S")
    )
    if backup.exists():
        backup = config_path.with_name(
            config_path.name + ".backup-staging-path-" + str(time.time_ns())
        )
    tmp = config_path.with_name(config_path.name + ".staging-path.tmp")
    if tmp.exists():
        raise RuntimeError(f"发现旧的临时配置文件，未覆盖：{tmp}")
    shutil.copy2(config_path, backup)
    try:
        tmp.write_text(updated, encoding="utf-8")
        tmp.chmod(config_path.stat().st_mode & 0o777)
        os.replace(tmp, config_path)
    except Exception:
        tmp.unlink(missing_ok=True)
        raise
    logging.warning(
        "ASMRManager download_path 已从暂存目录切换到正式下载目录；原配置备份：%s",
        backup,
    )
    return new_parsed


def validate_manager_filename_filters(filters: list[dict[str, Any]]) -> None:
    """Validate every configured extension tier before downloads begin."""
    expected_rule_count = len(AUDIO_FORMAT_PRIORITY) + 1
    if len(filters) != expected_rule_count:
        fail(
            f"ASMRManager 音轨过滤规则数量={len(filters)}，预期={expected_rule_count}；停止下载。"
        )

    failures: list[str] = []
    for rank, tier in enumerate(AUDIO_FORMAT_PRIORITY, start=1):
        for extension in tier:
            observed = evaluate_manager_filename_filter(f"01 format-probe.{extension}", filters)
            if observed != rank:
                failures.append(f".{extension}: {observed}（预期 {rank}）")
    unknown = evaluate_manager_filename_filter("01 unsupported-format.xyz", filters)
    if unknown != 0:
        failures.append(f".xyz 未知格式: {unknown}（预期 0）")
    if failures:
        fail("ASMRManager 音轨优先级自检失败：" + "；".join(failures[:30]))

    if bool(USER_CONFIG.REQUIRE_SE):
        no_se_examples = (
            "SEなし/01.wav", "効果音なし/01.wav", "無SE/01.wav",
            "no SE/01.wav", "WITHOUT SE/01.wav",
        )
        failed = [
            name for name in no_se_examples
            if evaluate_manager_filename_filter(name, filters) != 0
        ]
        if failed:
            fail(f"ASMRManager 无 SE 过滤未通过自检：{failed}")

    if EXCLUDE_NO_BGM:
        no_bgm_examples = (
            "noBGM/01.wav", "folder/no_bgm/01.wav", "folder/No-BGM/01.wav",
            "folder/BGMなし/01.wav", "folder/ＢＧＭ 無し/01.wav",
        )
        failed = [
            path for path in no_bgm_examples
            if evaluate_manager_filename_filter(path, filters) != 0
        ]
        if failed:
            fail(f"ASMRManager no-BGM 过滤未通过自检：{failed}")

    logging.info(
        "ASMRManager 音轨过滤规则自检通过：优先级=%s；AVI/FLAC 等配置格式可选；"
        "未知格式排除；no-SE/no-BGM 路径过滤通过。",
        AUDIO_FORMAT_PRIORITY,
    )


def directory_bytes(path: Path) -> int:
    if not path.exists():
        return 0
    total_logical = 0
    total_allocated = 0
    for root, dirs, files in os.walk(path):
        dirs[:] = [d for d in dirs if not (Path(root) / d).is_symlink()]
        for filename in files:
            p = Path(root) / filename
            try:
                st = p.lstat()
            except FileNotFoundError:
                continue
            if p.is_symlink() or not p.is_file():
                continue
            total_logical += st.st_size
            total_allocated += getattr(st, "st_blocks", 0) * 512
    # Conservative: do not count less than either logical or allocated size.
    return max(total_logical, total_allocated)


def total_target_bytes(target: Path) -> int:
    """Return shared usage: formal works plus every file in the nested staging directory."""
    return directory_bytes(target)


def storage_pressure_snapshot(staging: Path | None = None) -> tuple[int, int, int]:
    """Return (retired global temp bytes, physical free bytes, shared target usage)."""
    del staging
    return (
        0,
        shutil.disk_usage(TARGET_EXPECTED).free,
        total_target_bytes(TARGET_EXPECTED),
    )


def should_pause_new_downloads(
    temporary_bytes: int,
    free_bytes: int,
    shared_bytes: int | None = None,
) -> bool:
    """Stop new downloads only at the shared-capacity or physical free-space reserve."""
    del temporary_bytes
    return (
        free_bytes < MIN_FREE_DISK_BYTES
        or (shared_bytes is not None and shared_bytes >= LIMIT_BYTES)
    )


def enforce_physical_disk_reserve(staging: Path, context: str) -> None:
    """Protect the physical disk reserve using the nearest existing ancestor."""
    probe_path = Path(staging).expanduser()
    while not probe_path.exists() and probe_path != probe_path.parent:
        probe_path = probe_path.parent
    free_bytes = shutil.disk_usage(probe_path).free
    if free_bytes < MIN_FREE_DISK_BYTES:
        raise DiskSpaceReserveReached(
            f"{context}期间物理可用空间降至 {free_bytes / 1_000_000_000:.3f} GB，"
            f"低于最低保留值 {MIN_FREE_DISK_BYTES / 1_000_000_000:.3f} GB；"
            "已停止当前 aria2 等待并保留部分文件与 .aria2 控制文件。"
        )


def is_per_work_staging_path(path: Path, target: Path | None = None) -> bool:
    """Identify paths below <TARGET>/<RJ>/.asmr-staging."""
    root = Path(target or TARGET_EXPECTED).expanduser().absolute()
    candidate = Path(path).expanduser().absolute()
    try:
        relative = candidate.relative_to(root)
    except ValueError:
        return False
    return ".asmr-staging" in relative.parts


def work_has_recoverable_assets(work_dir: Path) -> bool:
    """Detect actual audio, aria2 continuation, or recovery metadata in a work folder."""
    root = Path(work_dir)
    if root.is_symlink() or not root.is_dir():
        return False
    audio_suffixes = set(LEGACY_MANAGED_AUDIO_SUFFIXES)
    for path in root.rglob("*"):
        if path.is_symlink() or not path.is_file():
            continue
        if (
            path.name in {".recover", ".asmr-marked-commit.json"}
            or path.name.endswith(".aria2")
            or path.suffix.casefold() in audio_suffixes
        ):
            return True
    return False


def migrate_legacy_staging_workdirs(
    legacy_paths: list[Path] | tuple[Path, ...],
    target: Path,
) -> list[Path]:
    """Move old global RJ staging folders to <TARGET>/<RJ>/.asmr-staging."""
    target_root = Path(target).expanduser()
    roots: list[Path] = []
    seen_roots: set[Path] = set()
    for raw_path in legacy_paths:
        candidate = Path(raw_path).expanduser()
        key = candidate.resolve(strict=False)
        if key in seen_roots or not (candidate.exists() or candidate.is_symlink()):
            continue
        seen_roots.add(key)
        roots.append(candidate)

    if not roots:
        logging.info("未发现旧全局暂存目录，无需迁移。")
        return []

    target_root.mkdir(parents=True, exist_ok=True)
    migrated: list[Path] = []

    def move_work_folder(source: Path, source_ref: str, nested_name: str | None = None) -> None:
        if source.is_symlink() or not source.is_dir():
            raise RuntimeError(f"旧暂存作品目录不是普通目录；保留现场并停止：{source}")
        work_dir = target_root / source_ref
        if work_dir.is_symlink() or (work_dir.exists() and not work_dir.is_dir()):
            raise RuntimeError(f"正式作品目录不安全；未迁移旧暂存文件：{work_dir}")
        work_dir.mkdir(parents=True, exist_ok=True)
        work_stage = work_dir / ".asmr-staging"
        if work_stage.is_symlink() or (work_stage.exists() and not work_stage.is_dir()):
            raise RuntimeError(f"逐作品临时目录不安全；未迁移旧暂存文件：{work_stage}")
        if nested_name is None:
            destination = work_stage
            if destination.exists() or destination.is_symlink():
                raise RuntimeError(
                    f"新旧逐作品临时目录冲突；两边均保留，没有覆盖或合并：{source}；{destination}"
                )
            destination.parent.mkdir(parents=True, exist_ok=True)
        else:
            work_stage.mkdir(parents=True, exist_ok=True)
            destination = work_stage / nested_name
            if destination.exists() or destination.is_symlink():
                raise RuntimeError(
                    f"新旧逐作品 WAV 临时目录冲突；两边均保留，没有覆盖或合并：{source}；{destination}"
                )
            destination.parent.mkdir(parents=True, exist_ok=True)
        if os.stat(source).st_dev != os.stat(destination.parent).st_dev:
            raise RuntimeError(
                f"旧暂存目录与 RJ 目录不在同一文件系统，不能安全迁移：{source} -> {destination}"
            )
        moved_bytes = directory_bytes(source)
        os.rename(source, destination)
        migrated.append(destination)
        logging.warning(
            "旧全局暂存作品已迁入对应 RJ 隐藏目录：%s -> %s（%s bytes）；未覆盖或删除文件。",
            source, destination, moved_bytes,
        )

    for root in roots:
        if root.is_symlink() or not root.is_dir():
            raise RuntimeError(f"旧全局暂存根目录不是普通目录；保留现场并停止：{root}")
        entries = sorted(root.iterdir(), key=lambda value: value.name.casefold())
        for entry in entries:
            if entry.name == ".legacy-wav-migration":
                continue
            if re.fullmatch(r"(?:RJ|VJ|BJ)\d{6,}", entry.name, flags=re.IGNORECASE) and entry.is_dir() and not entry.is_symlink():
                move_work_folder(entry, entry.name)
            else:
                logging.warning("旧全局暂存根目录含有无法安全归属 RJ 的项目，原样保留：%s", entry)

        for entry in entries:
            if entry.name != ".legacy-wav-migration":
                continue
            if entry.is_symlink() or not entry.is_dir():
                raise RuntimeError(f"旧 WAV 转换临时目录不安全；保留现场并停止：{entry}")
            for work_entry in sorted(entry.iterdir(), key=lambda value: value.name.casefold()):
                if re.fullmatch(r"(?:RJ|VJ|BJ)\d{6,}", work_entry.name, flags=re.IGNORECASE) and work_entry.is_dir() and not work_entry.is_symlink():
                    move_work_folder(work_entry, work_entry.name, ".legacy-wav-migration")
                else:
                    logging.warning("旧 WAV 转换暂存中存在无法归属 RJ 的条目，原样保留：%s", work_entry)
            try:
                entry.rmdir()
            except OSError:
                pass

        try:
            root.rmdir()
            logging.info("旧全局暂存根目录已空并移除：%s", root)
        except OSError:
            logging.warning("旧全局暂存根目录仍含有无法安全归属的项目，原样保留：%s", root)
    return migrated


def ready_staged_work_items(
    items: list[dict[str, Any]],
    state: dict[str, Any],
    staging: Path,
    *,
    allow_conversion: bool,
    target: Path | None = None,
) -> list[dict[str, Any]]:
    """Return queue works with an existing formal or legacy staging folder that can safely resume."""
    target_root = target or TARGET_EXPECTED
    works = state.get("works", {}) if isinstance(state, dict) else {}
    ready: list[dict[str, Any]] = []
    for item in items:
        work_id = get_work_id(item)
        record = works.get(str(work_id), {})
        if not isinstance(record, dict):
            continue
        phase = str(record.get("phase") or "")
        safe_phases = {"converted", "tagged", "trackwise"}
        if allow_conversion:
            safe_phases.update({"new", "downloading", "downloaded", "verified", "tagging"})
        if phase not in safe_phases:
            continue
        source_ref = str(record.get("source_ref") or "")
        if not re.fullmatch(r"(?:RJ|VJ|BJ)\d{6,}", source_ref, flags=re.IGNORECASE):
            continue
        if (
            work_has_recoverable_assets(target_root / source_ref)
            or work_has_recoverable_assets(staging / source_ref)
        ):
            ready.append(item)
    return ready


def hash_wave_frames(path: Path) -> str:
    digest = hashlib.sha256()
    with wave.open(str(path), "rb") as wav:
        while True:
            block = wav.readframes(1024 * 1024)
            if not block:
                break
            digest.update(block)
    return digest.hexdigest()


def hash_mp3_audio_frames(path: Path) -> str:
    """Hash MPEG audio payload, excluding ID3v2/ID3v1/APEv2 tag blocks."""
    size = path.stat().st_size
    with path.open("rb") as f:
        start = 0
        header = f.read(10)
        if len(header) == 10 and header[:3] == b"ID3":
            tag_size = (
                ((header[6] & 0x7F) << 21)
                | ((header[7] & 0x7F) << 14)
                | ((header[8] & 0x7F) << 7)
                | (header[9] & 0x7F)
            )
            start = 10 + tag_size + (10 if header[5] & 0x10 else 0)

        end = size
        if end >= 128:
            f.seek(end - 128)
            if f.read(3) == b"TAG":
                end -= 128
        if end >= 32:
            f.seek(end - 32)
            footer = f.read(32)
            if footer[:8] == b"APETAGEX":
                ape_size = struct.unpack("<I", footer[12:16])[0]
                if 0 < ape_size <= end:
                    end -= ape_size

        if start >= end:
            fail(f"MP3 标签边界异常，无法验证音频帧：{path}")
        f.seek(start)
        remaining = end - start
        digest = hashlib.sha256()
        while remaining:
            chunk = f.read(min(1024 * 1024, remaining))
            if not chunk:
                fail(f"读取 MP3 音频帧时意外到达文件末尾：{path}")
            digest.update(chunk)
            remaining -= len(chunk)
        return digest.hexdigest()


def download_original_cover(asmrone: str, work_id: int, stage_dir: Path) -> Path:
    """Fetch the site's main cover endpoint and retry transient/partial responses."""
    cover_path = stage_dir / ".asmrone-main-cover.jpg"
    attempt = 0
    while True:
        attempt += 1
        cover_path.unlink(missing_ok=True)
        p = run_asmrone_read(
            asmrone, "cover", str(work_id), "--kind", "main", "-o", str(cover_path),
            timeout=180, label=f"下载作品 {work_id} 的主封面",
        )
        detail = ((p.stdout or "") + "\n" + (p.stderr or "")).strip()
        if p.returncode == 0 and cover_path.is_file():
            data = cover_path.read_bytes()
            if len(data) >= 100 and data.startswith(b"\xff\xd8\xff"):
                logging.info("已从 ASMR.one 主封面接口下载封面：%s（%s bytes）。", work_id, len(data))
                return cover_path
            detail = detail or f"封面文件不完整或不是 JPEG（{len(data)} bytes）"
        elif not detail:
            detail = "封面接口没有生成输出文件"

        # A transient proxy error can occasionally arrive with exit code 0.
        # Retry only when the response itself identifies a temporary failure.
        if is_transient_asmrone_error(detail) and retry_is_allowed(attempt):
            delay = retry_delay(attempt, retry_after_from_text(detail))
            log_retry_wait(f"下载作品 {work_id} 主封面", attempt, delay, detail)
            time.sleep(delay)
            continue
        fail(
            f"无法从 ASMR.one 主封面接口下载作品 {work_id} 的有效封面。"
            f"不会移入正式目录或评分。输出：{detail[-2000:]}"
        )


def genre_from_age_category(work: dict[str, Any], work_id: int) -> str:
    """Map the site's explicit age category to the user's two Apple Music genres."""
    raw = get_key(
        work,
        "age_category_string",
        "ageCategoryString",
        "age_category",
        "ageCategory",
    )
    if not isinstance(raw, str) or not raw.strip():
        fail(
            f"作品 {work_id} 缺少 ASMR.one 年龄分级字段 age_category_string；"
            "无法可靠判断 R18/R15/全年龄，停止下载与标签写入。"
        )
    category = raw.strip().casefold()
    mapping = {
        "adult": str(USER_CONFIG.GENRE_R18),
        "r15": str(USER_CONFIG.GENRE_OTHER),
        "general": str(USER_CONFIG.GENRE_OTHER),
    }
    if category not in mapping:
        fail(
            f"作品 {work_id} 的年龄分级值无法识别：{raw!r}；"
            "仅接受 adult、r15、general，避免猜测标签。"
        )
    return mapping[category]


def track_title_from_path(track: dict[str, Any], path: Path) -> str:
    """Use explicit API title when present; otherwise remove a leading track number."""
    value = track.get("title")
    if isinstance(value, str) and value.strip():
        raw = value.strip()
        cleaned_api_title = re.sub(
            r"^\s*(?:[#]?\s*)?(?:[\[【(（]\s*\d{1,3}\s*[\]】)）]|\d{1,3}[.．、_\-]|\d{1,3}\s+)\s*",
            "",
            raw,
        ).strip()
        return cleaned_api_title or raw
    stem = path.stem
    cleaned = re.sub(
        r"^\s*(?:[#]?\s*)?(?:[\[【(（]\s*\d{1,3}\s*[\]】)）]|\d{1,3}[.．、_\-]|\d{1,3}\s+)\s*",
        "",
        stem,
    ).strip()
    return cleaned or stem


def ffprobe_audio_info(ffprobe: str, path: Path) -> dict[str, Any]:
    p = subprocess.run(
        [
            ffprobe, "-v", "error", "-select_streams", "a:0",
            "-show_entries", "stream=codec_name,sample_fmt,bits_per_sample,bits_per_raw_sample,sample_rate,channels,channel_layout,duration",
            "-of", "json", str(path),
        ],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        timeout=180,
    )
    if p.returncode != 0:
        fail(f"ffprobe 无法读取音频：{path}\n{p.stderr[-2000:]}")
    try:
        data = json.loads(p.stdout)
        streams = data.get("streams", [])
        if not streams:
            raise ValueError("没有音频流")
        return streams[0]
    except Exception as e:
        fail(f"ffprobe 返回的音频信息无效：{path}：{e}")


def decoded_pcm_sha256(ffmpeg: str, path: Path) -> str:
    """Hash decoded PCM samples so the ALAC round-trip can be verified losslessly."""
    command = [
        ffmpeg, "-nostdin", "-hide_banner", "-loglevel", "error",
        "-i", str(path), "-map", "0:a:0", "-vn", "-sn", "-dn",
        "-acodec", "pcm_s32le", "-f", "s32le", "pipe:1",
    ]
    proc = subprocess.Popen(command, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
    digest = hashlib.sha256()
    assert proc.stdout is not None
    while True:
        block = proc.stdout.read(1024 * 1024)
        if not block:
            break
        digest.update(block)
    proc.stdout.close()
    code = proc.wait(timeout=3600)
    if code != 0:
        fail(f"无法解码并计算 PCM SHA-256：{path}（ffmpeg 退出码 {code}）")
    return digest.hexdigest()


def artist_tag_text(artists: list[str]) -> str:
    """Represent all performers in one Artist string for reliable Music.app import."""
    return " / ".join(dict.fromkeys(str(name).strip() for name in artists if str(name).strip()))


def composer_tag_text(circle_names: list[str] | None) -> str | None:
    """Represent ASMR.one circle/community names in Apple Music's Composer field."""
    names = _config_string_list(circle_names or [])
    return " / ".join(names) if names else None


def _normalized_match_text(value: Any) -> str:
    import unicodedata
    return unicodedata.normalize("NFC", str(value or "")).strip().casefold()


def _config_string_list(value: Any) -> list[str]:
    if isinstance(value, str):
        raw = [value]
    elif isinstance(value, (list, tuple, set)):
        raw = list(value)
    else:
        raw = []
    result: list[str] = []
    seen: set[str] = set()
    for item in raw:
        text = str(item or "").strip()
        normalized = _normalized_match_text(text)
        if text and normalized not in seen:
            result.append(text)
            seen.add(normalized)
    return result


def _names_from_circle_value(value: Any) -> list[str]:
    """Extract display names from circle fields, whether API returns strings, dicts or lists."""
    if isinstance(value, str):
        return [value.strip()] if value.strip() else []
    if isinstance(value, (list, tuple)):
        result: list[str] = []
        for item in value:
            result.extend(_names_from_circle_value(item))
        return result
    if isinstance(value, dict):
        result: list[str] = []
        for key in (
            "name", "circle_name", "circleName", "name_jp", "nameJp",
            "nameJP", "title", "display_name", "displayName",
        ):
            if key in value:
                result.extend(_names_from_circle_value(value[key]))
        return result
    return []


def get_circle_names(work: dict[str, Any]) -> list[str]:
    """Read all circle names exposed by the work-detail payload."""
    circle_keys = (
        "circle", "circles", "circle_name", "circleName", "circle_names",
        "circleNames", "circle_info", "circleInfo",
    )
    names: list[str] = []
    seen: set[str] = set()
    for key in circle_keys:
        if key not in work:
            continue
        for name in _names_from_circle_value(work[key]):
            normalized = _normalized_match_text(name)
            if name and normalized not in seen:
                names.append(name)
                seen.add(normalized)
    return names


def build_comment_additions(
    work: dict[str, Any], title: str, artists: list[str], source_ref: str
) -> tuple[list[str], list[str]]:
    """Build append-only Comment values from rules, circle names, and the work ID."""
    circles = get_circle_names(work)
    title_text = _normalized_match_text(title)
    artist_texts = [_normalized_match_text(x) for x in artists]
    circle_texts = [_normalized_match_text(x) for x in circles]
    additions: list[str] = []
    seen: set[str] = set()

    if isinstance(COMMENT_TAG_RULES, dict):
        rule_items = list(COMMENT_TAG_RULES.items())
    elif isinstance(COMMENT_TAG_RULES, (list, tuple)):
        # Backward-compatible support for the earlier [{"name": ..., ...}] form.
        rule_items = [
            (str(rule.get("name", "")), rule)
            for rule in COMMENT_TAG_RULES if isinstance(rule, dict)
        ]
    else:
        fail("config.py 的 COMMENT_TAG_RULES 必须是字典；最外层键就是要写入注释的名称。")

    for index, (raw_name, rule) in enumerate(rule_items, start=1):
        if not isinstance(rule, dict):
            fail(f"config.py 的 COMMENT_TAG_RULES 第 {index} 项规则不是字典。")
        name = str(raw_name or "").strip()
        if not name:
            fail(f"config.py 的 COMMENT_TAG_RULES 第 {index} 项缺少注释名称。")

        title_terms = _config_string_list(rule.get("title_contains", rule.get("title_keywords", [])))
        artist_terms = _config_string_list(rule.get("artist_contains", rule.get("artist_names", [])))
        circle_terms = _config_string_list(rule.get("circle_contains", rule.get("circle_names", [])))
        matched = False
        if title_terms and any(_normalized_match_text(term) in title_text for term in title_terms):
            matched = True
        if artist_terms and any(
            _normalized_match_text(term) in artist
            for term in artist_terms for artist in artist_texts
        ):
            matched = True
        if circle_terms and any(
            _normalized_match_text(term) in circle
            for term in circle_terms for circle in circle_texts
        ):
            matched = True
        if bool(rule.get("multiple_artists", False)) and len(artists) > 1:
            matched = True

        normalized_name = _normalized_match_text(name)
        if matched and normalized_name not in seen:
            additions.append(name)
            seen.add(normalized_name)

    if COMMENT_APPEND_CIRCLE_NAMES:
        for circle in circles:
            normalized = _normalized_match_text(circle)
            if normalized not in seen:
                additions.append(circle)
                seen.add(normalized)

    if COMMENT_APPEND_SOURCE_REFERENCE:
        reference = str(source_ref or "").strip().upper()
        normalized_reference = _normalized_match_text(reference)
        if reference and normalized_reference not in seen:
            additions.append(reference)
            seen.add(normalized_reference)

    # Keep the existing annotation order (rules -> circles -> work reference),
    # then append the unique voice-actor count as the final annotation.
    unique_artist_names = _config_string_list(artists)
    if unique_artist_names:
        people_count = f"人数:{len(unique_artist_names)}人"
        normalized_people_count = _normalized_match_text(people_count)
        if normalized_people_count not in seen:
            additions.append(people_count)
            seen.add(normalized_people_count)

    return additions, circles


def _normalize_comment_text(value: Any) -> str:
    """Normalize line breaks to the configured semicolon separator."""
    return re.sub(r"(?:\r\n|\r|\n)+", COMMENT_SEPARATOR, str(value or "")).strip()


def _join_comment_values(values: list[str]) -> str:
    """Keep existing comment text in its original order, using one semicolon-delimited field."""
    parts = [
        normalized
        for value in values
        if (normalized := _normalize_comment_text(value))
    ]
    return COMMENT_SEPARATOR.join(parts)


def _merge_comment_values(existing: list[str], additions: list[str]) -> tuple[list[str], list[str]]:
    """Flatten old comment values in order and append missing tokens with semicolons."""
    corpus = _join_comment_values([str(value) for value in existing])
    missing: list[str] = []
    for addition in _config_string_list(additions):
        if addition not in corpus:
            missing.append(addition)
            corpus += (COMMENT_SEPARATOR if corpus else "") + addition
    return ([corpus] if corpus else [""]), missing


def _verify_comment_append(
    old_values: list[str], current_values: list[str], additions: list[str], path: Path
) -> None:
    combined = _join_comment_values([str(value) for value in current_values])
    for old in old_values:
        normalized_old = _normalize_comment_text(old)
        if normalized_old and normalized_old not in combined:
            fail(f"注释追加验证失败：旧注释内容疑似被删改：{path}")
    for addition in additions:
        if addition not in combined:
            fail(f"注释回读验证失败：{path} 未包含新增注释 {addition!r}。")


def _append_mp4_comment_inplace(path: Path, additions: list[str]) -> None:
    """Append to the M4A ©cmt atom without deleting or replacing existing comments."""
    if not additions:
        return
    from mutagen.mp4 import MP4

    audio = MP4(path)
    if audio.tags is None:
        audio.add_tags()
    existing = [str(value) for value in audio.tags.get("©cmt", [])]
    merged, _ = _merge_comment_values(existing, additions)
    if merged != existing:
        audio.tags["©cmt"] = merged
        audio.save()
    check_tags = MP4(path).tags or {}
    current = [str(value) for value in check_tags.get("©cmt", [])]
    _verify_comment_append(existing, current, additions, path)


def _append_mp3_comment_inplace(path: Path, additions: list[str]) -> None:
    """Store all ID3 COMM text in one semicolon-delimited UTF-16 comment field."""
    from mutagen.mp3 import MP3
    from mutagen.id3 import COMM

    audio = MP3(path)
    if audio.tags is None:
        audio.add_tags()
    frames = audio.tags.getall("COMM")
    old_values = [str(value) for frame in frames for value in getattr(frame, "text", [])]
    old_corpus = _join_comment_values(old_values)
    missing = [item for item in _config_string_list(additions) if item not in old_corpus]
    merged = old_corpus
    for item in missing:
        merged += (COMMENT_SEPARATOR if merged else "") + item

    # Preserve the first default/primary comment frame's language and description,
    # but consolidate all previous comment texts in their original order. This avoids
    # Apple Music displaying separate COMM frames as separate lines.
    target = next((frame for frame in frames if not getattr(frame, "desc", "")), None)
    if target is None and frames:
        target = frames[0]
    target_lang = str(getattr(target, "lang", "eng") or "eng")
    target_desc = str(getattr(target, "desc", "") or "")
    needs_normalization = (
        len(frames) > 1
        or any(len(getattr(frame, "text", []) or []) > 1 for frame in frames)
        or any("\r" in value or "\n" in value for value in old_values)
    )

    if missing or needs_normalization:
        audio.tags.delall("COMM")
        if merged:
            # ID3v2.3 requires UTF-16 for non-Latin text.
            audio.tags.add(COMM(
                encoding=1, lang=target_lang, desc=target_desc, text=merged
            ))
        audio.save(v2_version=3)

    check = MP3(path).tags
    current_values = [
        str(value)
        for frame in (check.getall("COMM") if check else [])
        for value in getattr(frame, "text", [])
    ]
    _verify_comment_append(old_values, current_values, additions, path)


def append_mp4_comment(path: Path, additions: list[str]) -> None:
    """Append M4A comments transactionally; original file survives an interrupted write."""
    if not additions:
        return
    from mutagen.mp4 import MP4
    current = MP4(path).tags or {}
    existing = [str(value) for value in current.get("©cmt", [])]
    already_present = all(any(item in value for value in existing) for item in additions)
    already_single_line = len(existing) <= 1 and not any("\r" in value or "\n" in value for value in existing)
    if already_present and already_single_line:
        return
    temp = path.with_name(f".{path.stem}.asmr-commenting-{os.getpid()}.m4a")
    for stale in path.parent.glob(f".{path.stem}.asmr-commenting-*.m4a"):
        stale.unlink(missing_ok=True)
    try:
        shutil.copy2(path, temp)
        _append_mp4_comment_inplace(temp, additions)
        os.replace(temp, path)
    finally:
        temp.unlink(missing_ok=True)


def append_mp3_comment(path: Path, additions: list[str]) -> None:
    """Append ID3 COMM comments transactionally; original file survives an interrupted write."""
    if not additions:
        return
    from mutagen.mp3 import MP3
    current_tags = MP3(path).tags
    frames = current_tags.getall("COMM") if current_tags else []
    existing = [
        str(value)
        for frame in frames
        for value in getattr(frame, "text", [])
    ]
    already_present = all(any(item in value for value in existing) for item in additions)
    already_single_line = (
        len(frames) <= 1
        and all(len(getattr(frame, "text", []) or []) <= 1 for frame in frames)
        and not any("\r" in value or "\n" in value for value in existing)
    )
    if already_present and already_single_line:
        return
    temp = path.with_name(f".{path.stem}.asmr-commenting-{os.getpid()}.mp3")
    for stale in path.parent.glob(f".{path.stem}.asmr-commenting-*.mp3"):
        stale.unlink(missing_ok=True)
    try:
        shutil.copy2(path, temp)
        _append_mp3_comment_inplace(temp, additions)
        os.replace(temp, path)
    finally:
        temp.unlink(missing_ok=True)


def verify_comment_values(values: list[str], additions: list[str], path: Path) -> None:
    combined = _join_comment_values(values)
    for addition in additions:
        if addition not in combined:
            fail(f"注释最终检查失败：{path} 未包含 {addition!r}。")


def verify_mp4_tags(
    path: Path,
    *,
    track_title: str,
    album: str,
    artists: list[str],
    genre: str,
    comment_additions: list[str] | None = None,
    composer: str | None = None,
) -> None:
    from mutagen.mp4 import MP4

    audio = MP4(path)
    tags = audio.tags or {}
    checks = {
        "©nam": track_title,
        "©alb": album,
        "©gen": genre,
    }
    if artists:
        expected_artist = artist_tag_text(artists)
        for key in ("©ART", "aART"):
            actual = [str(value) for value in tags.get(key, [])]
            if actual != [expected_artist]:
                fail(f"M4A 艺人元数据回读不一致：{path} 的 {key}={actual!r}，预期单一字符串 {[expected_artist]!r}。")
    if composer:
        actual_composer = [str(value) for value in tags.get("©wrt", [])]
        if actual_composer != [composer]:
            fail(f"M4A 作曲者元数据回读不一致：{path} 的 ©wrt={actual_composer!r}，预期 {[composer]!r}。")
    for key, expected in checks.items():
        actual = tags.get(key, [])
        if not actual or str(actual[0]) != expected:
            fail(f"M4A 元数据回读不一致：{path} 的 {key}={actual!r}，预期 {expected!r}。")
    if not tags.get("covr"):
        fail(f"M4A 缺少内嵌封面：{path}")
    if not tags.get("trkn"):
        fail(f"M4A 缺少曲目序号：{path}")
    comment_values = [str(value) for value in tags.get("©cmt", [])]
    verify_comment_values(comment_values, comment_additions or [], path)




def write_mp4_tags(
    path: Path,
    *,
    track_title: str,
    album: str,
    artists: list[str],
    genre: str,
    cover_data: bytes,
    track_number: int,
    track_total: int,
    comment_additions: list[str] | None = None,
    composer: str | None = None,
) -> None:
    """Write and verify tags on a sibling copy, then atomically replace the M4A."""
    temp = path.with_name(f".{path.stem}.asmr-tagging-{os.getpid()}.m4a")
    for stale in path.parent.glob(f".{path.stem}.asmr-tagging-*.m4a"):
        stale.unlink(missing_ok=True)
    try:
        shutil.copy2(path, temp)
        _write_mp4_tags_inplace(
            temp, track_title=track_title, album=album, artists=artists, genre=genre,
            cover_data=cover_data, track_number=track_number, track_total=track_total,
            comment_additions=comment_additions or [], composer=composer,
        )
        os.replace(temp, path)
    finally:
        temp.unlink(missing_ok=True)


def _write_mp4_tags_inplace(
    path: Path,
    *,
    track_title: str,
    album: str,
    artists: list[str],
    genre: str,
    cover_data: bytes,
    track_number: int,
    track_total: int,
    comment_additions: list[str] | None = None,
    composer: str | None = None,
) -> None:
    from mutagen.mp4 import MP4, MP4Cover

    audio = MP4(path)
    if audio.tags is None:
        audio.add_tags()
    tags = audio.tags
    for key in ("©nam", "©alb", "©ART", "aART", "©gen", "covr", "trkn", "disk"):
        tags.pop(key, None)
    tags["©nam"] = [track_title]
    tags["©alb"] = [album]
    if artists:
        # Multiple MP4 data atoms can be reduced to the first name by Music.app.
        artist_value = artist_tag_text(artists)
        tags["©ART"] = [artist_value]
        tags["aART"] = [artist_value]
    tags["©gen"] = [genre]
    if composer:
        # QuickTime/MP4 ©wrt is exposed by Apple Music as the Composer field.
        tags["©wrt"] = [composer]
    tags["covr"] = [MP4Cover(cover_data, imageformat=MP4Cover.FORMAT_JPEG)]
    tags["trkn"] = [(track_number, track_total)]
    tags["disk"] = [(1, 1)]
    audio.save()
    _append_mp4_comment_inplace(path, comment_additions or [])
    verify_mp4_tags(
        path, track_title=track_title, album=album, artists=artists, genre=genre,
        comment_additions=comment_additions or [], composer=composer,
    )




def write_mp3_tags(
    path: Path,
    *,
    track_title: str,
    album: str,
    artists: list[str],
    genre: str,
    cover_data: bytes,
    track_number: int,
    track_total: int,
    comment_additions: list[str] | None = None,
    composer: str | None = None,
) -> None:
    """Write and verify ID3 tags on a sibling copy, then atomically replace the MP3."""
    temp = path.with_name(f".{path.stem}.asmr-tagging-{os.getpid()}.mp3")
    for stale in path.parent.glob(f".{path.stem}.asmr-tagging-*.mp3"):
        stale.unlink(missing_ok=True)
    try:
        shutil.copy2(path, temp)
        _write_mp3_tags_inplace(
            temp, track_title=track_title, album=album, artists=artists, genre=genre,
            cover_data=cover_data, track_number=track_number, track_total=track_total,
            comment_additions=comment_additions or [], composer=composer,
        )
        os.replace(temp, path)
    finally:
        temp.unlink(missing_ok=True)


def _write_mp3_tags_inplace(
    path: Path,
    *,
    track_title: str,
    album: str,
    artists: list[str],
    genre: str,
    cover_data: bytes,
    track_number: int,
    track_total: int,
    comment_additions: list[str] | None = None,
    composer: str | None = None,
) -> None:
    from mutagen.mp3 import MP3
    from mutagen.id3 import APIC, TALB, TCOM, TIT2, TCON, TPE1, TPE2, TRCK, TPOS

    before_hash = hash_mp3_audio_frames(path)
    audio = MP3(path)
    if audio.tags is None:
        audio.add_tags()
    tags = audio.tags
    for frame_id in ("TIT2", "TALB", "TPE1", "TPE2", "TCON", "TRCK", "TPOS", "APIC"):
        tags.delall(frame_id)
    if composer:
        tags.delall("TCOM")
    tags.add(TIT2(encoding=3, text=track_title))
    tags.add(TALB(encoding=3, text=album))
    if artists:
        artist_value = artist_tag_text(artists)
        tags.add(TPE1(encoding=3, text=[artist_value]))
        tags.add(TPE2(encoding=3, text=[artist_value]))
    tags.add(TCON(encoding=3, text=genre))
    if composer:
        tags.add(TCOM(encoding=3, text=[composer]))
    tags.add(TRCK(encoding=3, text=f"{track_number}/{track_total}"))
    tags.add(TPOS(encoding=3, text="1/1"))
    tags.add(APIC(encoding=3, mime="image/jpeg", type=3, desc="Front cover", data=cover_data))
    audio.save(v2_version=3)
    _append_mp3_comment_inplace(path, comment_additions or [])
    after_hash = hash_mp3_audio_frames(path)
    if before_hash != after_hash:
        fail(f"MP3 标签写入后音频帧 SHA-256 改变：{path}")
    check = MP3(path)
    id3 = check.tags or {}
    expectations = {
        "TIT2": track_title,
        "TALB": album,
        "TCON": genre,
        "TRCK": f"{track_number}/{track_total}",
    }
    if artists:
        artist_text = artist_tag_text(artists)
        expectations["TPE1"] = artist_text
        expectations["TPE2"] = artist_text
    if composer:
        expectations["TCOM"] = composer
    for frame, expected in expectations.items():
        actual = id3.get(frame)
        if actual is None or str(actual.text[0]) != expected:
            fail(f"MP3 ID3 元数据回读不一致：{path} 的 {frame}={actual!r}，预期 {expected!r}。")
    if not id3.getall("APIC"):
        fail(f"MP3 缺少内嵌封面：{path}")
    comment_values = [
        str(value)
        for frame in id3.getall("COMM")
        for value in getattr(frame, "text", [])
    ]
    verify_comment_values(comment_values, comment_additions or [], path)
    if path.stat().st_size > APPLE_SYNC_FILE_LIMIT_BYTES:
        fail(
            f"MP3 文件超过 Apple Music 云端安全上限：{path} "
            f"({path.stat().st_size} bytes > {APPLE_SYNC_FILE_LIMIT_BYTES})。"
            "不会移入正式目录、评分或移除 Marked。"
        )


def apply_audio_metadata_and_cover(
    stage_dir: Path,
    selected: list[dict[str, Any]],
    title: str,
    artists: list[str],
    genre: str,
    cover_path: Path,
    comment_additions: list[str] | None = None,
    composer: str | None = None,
    *,
    track_number_offset: int = 1,
    track_total: int | None = None,
    output_dir: Path | None = None,
) -> tuple[int, int]:
    """Prepare Apple Music files: keep MP3, keep small M4A, convert other sources to M4A.

    Lossless inputs are encoded as ALAC only when decoded PCM matches exactly.
    Lossy or unsupported ALAC round-trips fall back to AAC. Container formats
    (including AVI/MKV/MP4/MOV) have their first audio stream extracted; video is ignored.
    """
    output_root = output_dir or stage_dir
    output_root.mkdir(parents=True, exist_ok=True)
    try:
        from mutagen.mp4 import MP4
        from mutagen.mp3 import MP3
    except Exception as e:
        fail(f"无法导入 Mutagen 的 MP4/MP3 标签模块：{e}。请检查虚拟环境。")

    ffmpeg = shutil.which("ffmpeg")
    ffprobe = shutil.which("ffprobe")
    if not ffmpeg or not ffprobe:
        fail("找不到 ffmpeg 或 ffprobe。请先在 Mac 上安装 FFmpeg（brew install ffmpeg）。")

    cover_data = cover_path.read_bytes()
    if len(cover_data) < 100 or not cover_data.startswith(b"\xff\xd8\xff"):
        fail("封面 JPEG 校验失败，停止转换。")

    total = int(track_total or len(selected))
    if total == 0:
        fail("选中音轨列表为空，不能执行元数据处理。")

    source_bytes = 0
    for track in selected:
        source = stage_dir / manager_sanitize_path(str(track.get("path", "")))
        suffix = source.suffix.lower()
        if not source.is_file():
            recovered_output = source if suffix in {".m4a", ".mp3"} else source.with_suffix(".m4a")
            if recovered_output.is_file() and suffix != ".mp3":
                continue
            fail(f"选中的音轨下载后不存在，且没有可恢复的已验证输出：{source}")
        if suffix not in AUDIO_SUPPORTED_SUFFIXES:
            fail(f"选中的音轨扩展名不在 config.py AUDIO_FORMAT_PRIORITY 中：{source}")
        # MP3 and an under-limit M4A are tagged in place; all other formats,
        # including an oversized M4A, need a temporary converted output.
        needs_temporary_output = not (
            suffix == ".mp3"
            or (
                suffix == ".m4a"
                and source.stat().st_size + len(cover_data) + 65536
                <= APPLE_SYNC_FILE_LIMIT_BYTES
            )
        )
        if needs_temporary_output:
            source_bytes += source.stat().st_size

    free_bytes = shutil.disk_usage(output_root).free
    required_free_bytes = source_bytes + MIN_FREE_DISK_BYTES
    if source_bytes and free_bytes < required_free_bytes:
        used_now = total_target_bytes(TARGET_EXPECTED)
        raise DiskSpaceFlushRequired(
            f"作品 {stage_dir.name} 已完整下载并校验，但转换临时输出约需 {source_bytes} bytes，"
            f"且必须保留至少 {MIN_FREE_DISK_BYTES} bytes 物理余量；"
            f"当前可用 {free_bytes} bytes；正式目录当前占用 {used_now}/{LIMIT_BYTES} bytes。"
            "先将正式目录中已完成的作品导入 Apple Music；等待全部音轨确认 Uploaded/Matched 后，"
            "再删除已上传的本地作品目录释放空间，然后单独重试本作品。"
            "正式作品目录中的原始音轨与转换临时目录会完整保留，不会重新下载。"
        )

    m4a_count = 0
    mp3_count = 0

    def verify_output_parameters(source_info: dict[str, Any], output_info: dict[str, Any], label: str, source: Path) -> None:
        source_rate = str(source_info.get("sample_rate", "") or "")
        output_rate = str(output_info.get("sample_rate", "") or "")
        source_channels = int(source_info.get("channels", 0) or 0)
        output_channels = int(output_info.get("channels", 0) or 0)
        if source_rate and output_rate and source_rate != output_rate:
            raise RuntimeError(f"{label} 采样率改变：源={source_rate}，输出={output_rate}：{source}")
        if source_channels and output_channels and source_channels != output_channels:
            raise RuntimeError(f"{label} 声道数改变：源={source_channels}，输出={output_channels}：{source}")
        source_layout = str(source_info.get("channel_layout", "") or "")
        output_layout = str(output_info.get("channel_layout", "") or "")
        if (
            source_layout not in {"", "unknown"}
            and output_layout not in {"", "unknown"}
            and source_layout != output_layout
        ):
            raise RuntimeError(f"{label} 声道布局改变：源={source_layout}，输出={output_layout}：{source}")

    for local_index, track in enumerate(selected, start=0):
        index = track_number_offset + local_index
        rel = manager_sanitize_path(str(track.get("path", "")))
        source = stage_dir / rel
        suffix = source.suffix.lower()
        track_title = track_title_from_path(track, source)
        if not source.is_file():
            recovered_output = source if suffix in {".m4a", ".mp3"} else source.with_suffix(".m4a")
            if recovered_output.is_file() and suffix != ".mp3":
                logging.info("检测到上次已生成并保留的 M4A 输出，跳过重复转换：%s", recovered_output)
                m4a_count += 1
                continue
            fail(f"待转换源文件不存在：{source}")

        if suffix == ".mp3":
            last_tag_error = None
            for tag_attempt in range(1, 4):
                try:
                    write_mp3_tags(
                        source, track_title=track_title, album=title, artists=artists,
                        genre=genre, cover_data=cover_data, track_number=index, track_total=total,
                        comment_additions=comment_additions or [], composer=composer,
                    )
                    last_tag_error = None
                    break
                except Exception as exc:
                    last_tag_error = exc
                    logging.warning(
                        "MP3 ID3 元数据写入/回读验证暂时失败：%s；第 %s/3 次重试。错误：%s",
                        source.name, tag_attempt, exc,
                    )
                    if tag_attempt < 3:
                        time.sleep(tag_attempt * 3)
            if last_tag_error is not None:
                raise RuntimeError(f"MP3 标签写入连续 3 次失败：{source}：{last_tag_error}") from last_tag_error
            mp3_count += 1
            logging.info("MP3 保留原格式并写入 ID3v2.3 元数据：%s。", source.name)
            continue

        # A pre-existing M4A can be tagged in place if it is already under the limit.
        # If oversized, re-encode to a sibling temporary M4A and atomically replace it.
        if (
            suffix == ".m4a"
            and source.stat().st_size + len(cover_data) + 65536 <= APPLE_SYNC_FILE_LIMIT_BYTES
        ):
            before_hash = decoded_pcm_sha256(ffmpeg, source)
            source_info = ffprobe_audio_info(ffprobe, source)
            write_mp4_tags(
                source, track_title=track_title, album=title, artists=artists,
                genre=genre, cover_data=cover_data, track_number=index, track_total=total,
                comment_additions=comment_additions or [], composer=composer,
            )
            if source.stat().st_size > APPLE_SYNC_FILE_LIMIT_BYTES:
                fail(f"M4A 写入元数据后超过单文件上限：{source}。保留原文件，不继续归档。")
            if decoded_pcm_sha256(ffmpeg, source) != before_hash:
                fail(f"为 M4A 写入标签后音频内容发生变化：{source}")
            m4a_count += 1
            logging.info("原生 M4A 已保留音频流并写入元数据：%s；标签及音频回读验证通过。", source.name)
            continue

        # Convert WAV/FLAC/AIFF/AVI/other configured formats to M4A.
        replacing_oversized_m4a = suffix == ".m4a"
        relative_path = Path(rel)
        if replacing_oversized_m4a:
            output_base = output_root / relative_path
            output = output_base.with_name(f".{source.stem}.asmr-reencoded-{os.getpid()}.m4a")
        else:
            output = (output_root / relative_path).with_suffix(".m4a")
        output.parent.mkdir(parents=True, exist_ok=True)

        for stale_temp in output.parent.glob(f".{output.stem}.asmr-converting-*.m4a"):
            stale_temp.unlink(missing_ok=True)
        temp = output.with_name(f".{output.stem}.asmr-converting-{os.getpid()}.m4a")

        preserved_source_comment_values: list[str] = []
        if suffix in {".m4a", ".m4b", ".mp4", ".m4v"}:
            try:
                source_tags = MP4(source).tags or {}
                preserved_source_comment_values = [
                    str(value) for value in source_tags.get("©cmt", [])
                ]
            except Exception:
                # Some MP4-family containers carry audio but no Mutagen-readable comments.
                preserved_source_comment_values = []

        if replacing_oversized_m4a:
            for stale_reencode in source.parent.glob(f".{source.stem}.asmr-reencoded-*.m4a"):
                stale_reencode.unlink(missing_ok=True)

        source_info = ffprobe_audio_info(ffprobe, source)
        source_codec = str(source_info.get("codec_name", "")).lower()
        source_sample_fmt = str(source_info.get("sample_fmt", "")).lower()
        if not source_codec:
            fail(f"ffprobe 未报告音频编码格式，无法选择安全转换方案：{source}")

        float_pcm = (
            source_sample_fmt in {"flt", "fltp", "dbl", "dblp"}
            or "pcm_f32" in source_codec
            or "pcm_f64" in source_codec
        )
        source_is_lossless = (
            source_codec.startswith(("pcm_", "dsd_"))
            or source_codec in AUDIO_LOSSLESS_CODECS
        )

        def encode_m4a(codec_args: list[str], label: str) -> None:
            last_detail = ""
            for encode_attempt in range(1, 4):
                temp.unlink(missing_ok=True)
                try:
                    proc = subprocess.run(
                        [
                            ffmpeg, "-nostdin", "-hide_banner", "-loglevel", "error", "-y",
                            "-i", str(source), "-map", "0:a:0", "-vn", "-sn", "-dn",
                            "-map_metadata", "-1", *codec_args, "-movflags", "+faststart",
                            str(temp),
                        ],
                        stdout=subprocess.PIPE,
                        stderr=subprocess.PIPE,
                        text=True,
                        timeout=3600,
                    )
                    if proc.returncode == 0 and temp.is_file() and temp.stat().st_size >= 100:
                        return
                    last_detail = (proc.stderr or proc.stdout or f"FFmpeg exit={proc.returncode}")[-2500:]
                except (OSError, subprocess.TimeoutExpired) as exc:
                    last_detail = repr(exc)
                temp.unlink(missing_ok=True)
                logging.warning(
                    "%s 转换失败：%s；第 %s/3 次重试。详情：%s",
                    label, source.name, encode_attempt, last_detail,
                )
                if encode_attempt < 3:
                    time.sleep(min(5 * encode_attempt, 15))
            raise RuntimeError(f"{source.suffix.upper()} → {label}/M4A 连续 3 次失败：{source}；{last_detail}")

        alac_verified = False
        alac_failure_reason = ""
        chosen_bitrate: str | None = None
        output_info: dict[str, Any] = {}
        source_pcm_hash: str | None = None

        if source_is_lossless and not float_pcm:
            source_pcm_hash = decoded_pcm_sha256(ffmpeg, source)
            sample_fmt_hint = "s16p" if source_sample_fmt in {"s16", "s16p"} else "s32p"
            alac_variants = [
                (["-c:a", "alac"], "ALAC"),
                (["-c:a", "alac", "-sample_fmt", sample_fmt_hint], f"ALAC {sample_fmt_hint}"),
            ]
            for codec_args, label in alac_variants:
                try:
                    encode_m4a(codec_args, label)
                    candidate_info = ffprobe_audio_info(ffprobe, temp)
                    if candidate_info.get("codec_name") != "alac":
                        raise RuntimeError(
                            f"转换结果不是 ALAC 编码：实际 {candidate_info.get('codec_name')!r}"
                        )
                    verify_output_parameters(source_info, candidate_info, label, source)
                    candidate_hash = decoded_pcm_sha256(ffmpeg, temp)
                    if candidate_hash != source_pcm_hash:
                        raise RuntimeError(
                            f"ALAC 解码后的 PCM SHA-256 与源文件不一致 "
                            f"(source_codec={source_codec}, sample_fmt={source_sample_fmt}, "
                            f"bits={source_info.get('bits_per_raw_sample') or source_info.get('bits_per_sample')})"
                        )
                    output_info = candidate_info
                    alac_verified = True
                    break
                except Exception as exc:
                    alac_failure_reason = str(exc)
                    temp.unlink(missing_ok=True)
                    logging.warning(
                        "%s 的 %s 未通过无损回环验证：%s。尝试备用 ALAC 设置。",
                        source.name, label, alac_failure_reason,
                    )
        else:
            alac_failure_reason = (
                f"源编码 {source_codec} 为有损或浮点格式，避免伪无损封装；直接使用 AAC"
            )
            logging.info("%s；转换为 AAC/M4A。", alac_failure_reason)

        if alac_verified and temp.stat().st_size + len(cover_data) + 65536 > APPLE_SYNC_FILE_LIMIT_BYTES:
            alac_verified = False
            alac_failure_reason = f"ALAC 输出加封面超过单文件上限 {APPLE_SYNC_FILE_LIMIT_BYTES} bytes"
            temp.unlink(missing_ok=True)
            logging.warning("%s；回退 AAC。", alac_failure_reason)

        if not alac_verified:
            temp.unlink(missing_ok=True)
            logging.warning(
                "%s 不采用 ALAC（%s）；保留已通过在线校验的源文件，回退 AAC。",
                source.name, alac_failure_reason or "ALAC 无损验证未通过",
            )
            for bitrate in ("256k", "192k", "128k", "96k"):
                encode_m4a(["-c:a", "aac", "-b:a", bitrate], f"AAC {bitrate}")
                candidate_info = ffprobe_audio_info(ffprobe, temp)
                if candidate_info.get("codec_name") != "aac":
                    temp.unlink(missing_ok=True)
                    raise RuntimeError(
                        f"AAC 回退结果不是 AAC 编码：{temp}；实际 {candidate_info.get('codec_name')!r}"
                    )
                verify_output_parameters(source_info, candidate_info, f"AAC {bitrate}", source)
                if temp.stat().st_size + len(cover_data) + 65536 <= APPLE_SYNC_FILE_LIMIT_BYTES:
                    output_info = candidate_info
                    chosen_bitrate = bitrate
                    break
                logging.warning(
                    "%s 使用 AAC %s 后仍超过单文件上限；降低码率继续转换。",
                    source.name, bitrate,
                )
            if chosen_bitrate is None:
                temp.unlink(missing_ok=True)
                raise RuntimeError(
                    f"音轨 {source} 使用 AAC 256/192/128/96 kbps 后仍超过 Apple Music 单文件上限；"
                    "源文件保留，不归档。"
                )

        generated_codec = str(output_info.get("codec_name"))
        generated_hash = decoded_pcm_sha256(ffmpeg, temp)

        if output.exists():
            existing_info = ffprobe_audio_info(ffprobe, output)
            existing_hash = decoded_pcm_sha256(ffmpeg, output)
            same_audio = existing_info.get("codec_name") == generated_codec and existing_hash == generated_hash
            if same_audio:
                temp.unlink(missing_ok=True)
            else:
                preserved_comment_values: list[str] = []
                try:
                    existing_tags = MP4(output).tags or {}
                    preserved_comment_values = [str(value) for value in existing_tags.get("©cmt", [])]
                    tags_belong_to_this_track = (
                        str((existing_tags.get("©nam") or [""])[0]) == track_title
                        and str((existing_tags.get("©alb") or [""])[0]) == title
                        and str((existing_tags.get("©gen") or [""])[0]) == genre
                        and tuple((existing_tags.get("trkn") or [(0, 0)])[0]) == (index, total)
                    )
                except Exception:
                    tags_belong_to_this_track = False
                if tags_belong_to_this_track and source.is_file():
                    logging.warning(
                        "发现上次转换遗留的同曲目 M4A；源文件仍在且已验证，自动替换旧转换结果：%s",
                        output,
                    )
                    _append_mp4_comment_inplace(temp, preserved_comment_values)
                    os.replace(temp, output)
                else:
                    temp.unlink(missing_ok=True)
                    raise RuntimeError(f"发现无法确认归属的同名 M4A，保留文件并停止覆盖：{output}")
        else:
            os.replace(temp, output)

        if preserved_source_comment_values:
            _append_mp4_comment_inplace(output, preserved_source_comment_values)

        last_tag_error = None
        for tag_attempt in range(1, 4):
            try:
                write_mp4_tags(
                    output, track_title=track_title, album=title, artists=artists,
                    genre=genre, cover_data=cover_data, track_number=index, track_total=total,
                    comment_additions=comment_additions or [], composer=composer,
                )
                last_tag_error = None
                break
            except Exception as exc:
                last_tag_error = exc
                logging.warning(
                    "M4A 元数据写入/回读验证暂时失败：%s；第 %s/3 次重试。错误：%s",
                    output.name, tag_attempt, exc,
                )
                if tag_attempt < 3:
                    time.sleep(tag_attempt * 3)
        if last_tag_error is not None:
            raise RuntimeError(f"M4A 标签写入连续 3 次失败：{output}：{last_tag_error}") from last_tag_error

        if output.stat().st_size > APPLE_SYNC_FILE_LIMIT_BYTES:
            raise RuntimeError(
                f"最终 M4A 超过 Apple Music 单文件上限：{output} "
                f"({output.stat().st_size} bytes > {APPLE_SYNC_FILE_LIMIT_BYTES})"
            )
        if decoded_pcm_sha256(ffmpeg, output) != generated_hash:
            raise RuntimeError(f"写入 M4A 元数据后音频内容发生改变：{output}")

        if replacing_oversized_m4a:
            # Replace an oversized source M4A only after its smaller verified copy is complete.
            os.replace(output, source)
            logging.info("超限原生 M4A 已通过 AAC/ALAC 回退压缩并安全替换：%s。", source.name)

        m4a_count += 1
        codec_label = "无损 ALAC" if generated_codec == "alac" else f"AAC {chosen_bitrate or '256k'}"
        logging.info(
            "%s → Apple Music M4A：%s → %s；编码=%s；音频与标签均已回读验证。",
            suffix.upper(), source.name, (source.name if replacing_oversized_m4a else output.name), codec_label,
        )

    logging.info(
        "Apple Music 元数据准备完成：M4A（源 WAV/FLAC/AVI 等均提取音频；ALAC 无损验证优先，"
        "不适用或超限则 AAC 回退）=%s，MP3 保留并写入 ID3v2.3=%s。",
        m4a_count, mp3_count,
    )
    if not artists:
        logging.warning("ASMR.one 未提供声优名称；Artist/Album Artist 字段留空，不虚构作者。")
    return m4a_count, mp3_count


def finalize_converted_sources(
    stage_dir: Path,
    selected: list[dict[str, Any]],
    title: str,
    artists: list[str],
    genre: str,
    cover_path: Path,
    comment_additions: list[str] | None = None,
    composer: str | None = None,
    *,
    track_number_offset: int = 1,
    track_total: int | None = None,
    remove_cover: bool = True,
    output_dir: Path | None = None,
) -> tuple[int, int]:
    """Verify outputs from output_dir while keeping originals in stage_dir until validation."""
    from mutagen.mp4 import MP4
    from mutagen.mp3 import MP3

    output_root = output_dir or stage_dir
    converted_sources: list[Path] = []
    m4a_count = 0
    mp3_count = 0
    total = int(track_total or len(selected))

    for local_index, track in enumerate(selected, start=0):
        index = track_number_offset + local_index
        rel = manager_sanitize_path(str(track.get("path", "")))
        source = stage_dir / rel
        suffix = source.suffix.lower()
        expected_title = track_title_from_path(track, source)

        if suffix == ".mp3":
            if not source.is_file():
                fail(f"MP3 回退音轨不存在：{source}")
            audio = MP3(source)
            tags = audio.tags or {}
            current_composer = tags.get("TCOM")
            current_composer_values = [str(value) for value in getattr(current_composer, "text", [])]
            if composer and current_composer_values != [composer]:
                if not cover_path.is_file():
                    fail(f"需要为旧版 MP3 补写 Composer，但暂存封面不存在：{cover_path}")
                # A work saved in phase=converted by an older version has not
                # received the new Composer field yet. Reuse the transactional
                # writer; it preserves the audio frames and existing comments.
                write_mp3_tags(
                    source, track_title=expected_title, album=title, artists=artists,
                    genre=genre, cover_data=cover_path.read_bytes(),
                    track_number=index, track_total=total,
                    comment_additions=comment_additions or [], composer=composer,
                )
                tags = MP3(source).tags or {}
                logging.info("已为旧版暂存 MP3 补写 Composer：%s。", source.name)
            expected = {
                "TIT2": expected_title,
                "TALB": title,
                "TCON": genre,
                "TRCK": f"{index}/{total}",
            }
            if artists:
                artist_text = artist_tag_text(artists)
                expected["TPE1"] = artist_text
                expected["TPE2"] = artist_text
            if composer:
                expected["TCOM"] = composer
            for frame, value in expected.items():
                frame_value = tags.get(frame)
                if frame_value is None or str(frame_value.text[0]) != value:
                    fail(f"MP3 标签验证失败：{source} {frame}={frame_value!r}")
            if not tags.getall("APIC"):
                fail(f"MP3 缺少内嵌封面：{source}")
            append_mp3_comment(source, comment_additions or [])
            check_tags = MP3(source).tags or {}
            comment_values = [
                str(value)
                for frame in check_tags.getall("COMM")
                for value in getattr(frame, "text", [])
            ]
            verify_comment_values(comment_values, comment_additions or [], source)
            mp3_count += 1
            continue

        if suffix == ".m4a":
            output = source
        else:
            output = (output_root / Path(rel)).with_suffix(".m4a")
        if not output.is_file():
            fail(f"转换阶段状态已保存，但对应 M4A 不存在：{output}。源文件不会删除。")
        existing_mp4_tags = MP4(output).tags or {}
        existing_composer = [str(value) for value in existing_mp4_tags.get("©wrt", [])]
        if composer and existing_composer != [composer]:
            if not cover_path.is_file():
                fail(f"需要为旧版暂存 M4A 补写 Composer，但暂存封面不存在：{cover_path}")
            # Resume safely if an older version already marked this work converted.
            write_mp4_tags(
                output, track_title=expected_title, album=title, artists=artists,
                genre=genre, cover_data=cover_path.read_bytes(),
                track_number=index, track_total=total,
                comment_additions=comment_additions or [], composer=composer,
            )
            logging.info("已为旧版暂存 M4A 补写 Composer：%s。", output.name)
        append_mp4_comment(output, comment_additions or [])
        verify_mp4_tags(
            output, track_title=expected_title, album=title,
            artists=artists, genre=genre,
            comment_additions=comment_additions or [], composer=composer,
        )
        if output.stat().st_size > APPLE_SYNC_FILE_LIMIT_BYTES:
            fail(f"最终 M4A 超过云端安全文件大小：{output}。源文件不会删除。")
        m4a_count += 1
        if suffix != ".m4a" and source.exists():
            converted_sources.append(source)

    # Do not delete original FLAC/AVI/etc. until ALL selected outputs were verified.
    for source in converted_sources:
        source.unlink()
    if remove_cover:
        cover_path.unlink(missing_ok=True)
    logging.info(
        "转换最终检查通过：M4A=%s、MP3=%s；所有输出标签和大小均已验证；"
        "只清理已成功转换的原始源文件。",
        m4a_count, mp3_count,
    )
    return m4a_count, mp3_count


class Aria2RPC:
    def __init__(self, url: str, secret: str):
        self.url = url.rstrip("/") + "/jsonrpc"
        self.secret = secret

    def call(self, method: str, params: list[Any] | None = None) -> Any:
        body = {"jsonrpc": "2.0", "id": "asmr-marked", "method": method, "params": [f"token:{self.secret}", *(params or [])]}
        req = urllib.request.Request(
            self.url,
            data=json.dumps(body).encode("utf-8"),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=10) as response:
            result = json.loads(response.read().decode("utf-8"))
        if "error" in result:
            raise RuntimeError(f"aria2 RPC {method} 错误：{result['error']}")
        return result.get("result")



def start_aria2(
    aria2c: str, aria_cfg: dict[str, Any]
) -> tuple[Aria2RPC, subprocess.Popen[Any] | None, Path | None]:
    """Reuse the configured local Aria2 RPC service or launch one for this run."""
    host = str(aria_cfg.get("host", "http://localhost")).rstrip("/")
    port = int(aria_cfg.get("port", 6800))
    secret = str(aria_cfg.get("secret", ""))
    if not secret:
        fail("aria2_config.secret 为空。请先在 ASMRManager 配置中设置 RPC 密钥。")
    if not host.startswith("http://localhost") and not host.startswith("http://127.0.0.1"):
        fail(f"当前 aria2 host 不是本机地址：{host}。此自动化只启动本机 aria2 RPC。")

    rpc = Aria2RPC(f"{host}:{port}", secret)
    try:
        rpc.call("aria2.getVersion")
        logging.info("检测到已有 aria2 RPC 服务，复用现有服务。")
        return rpc, None, None
    except Exception:
        # The configured local RPC endpoint is not responding; start the local
        # aria2c process and wait for its RPC endpoint to become available.
        pass

    conf_path = STATE_DIR / "aria2-automation.conf"
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    conf = "\n".join([
        "enable-rpc=true",
        "rpc-listen-all=false",
        f"rpc-listen-port={port}",
        f"rpc-secret={secret}",
        "continue=true",
        "file-allocation=none",
        "auto-file-renaming=false",
        "console-log-level=warn",
        "summary-interval=0",
        "quiet=true",
        "\n",
    ])
    conf_path.write_text(conf, encoding="utf-8")
    conf_path.chmod(0o600)
    log_handle = open(LOG_FILE, "a", encoding="utf-8")
    proc = subprocess.Popen(
        [aria2c, f"--conf-path={conf_path}", "--daemon=false"],
        stdout=log_handle,
        stderr=subprocess.STDOUT,
        env=os.environ.copy(),
    )
    for _ in range(30):
        if proc.poll() is not None:
            fail("aria2c 启动失败。请检查日志和 6800 RPC 端口是否被其他服务占用。")
        try:
            rpc.call("aria2.getVersion")
            logging.info("aria2 RPC 已启动。")
            return rpc, proc, conf_path
        except Exception:
            time.sleep(1)
    proc.terminate()
    fail("等待 aria2 RPC 启动超时。")


ARIA2_TASK_KEYS = [
    "gid", "status", "errorCode", "errorMessage", "files",
    "completedLength", "totalLength", "downloadSpeed",
]


def redact_sensitive_urls(value: Any) -> str:
    """Remove signed query strings before writing download diagnostics to logs."""
    return re.sub(
        r"(https?://[^\s'\"<>?]+)\?[^\s'\"<>]+",
        r"\1?<query-redacted>",
        str(value or ""),
        flags=re.IGNORECASE,
    )


def normalize_aria2_path(value: Any) -> str:
    """Normalize an aria2 file path for exact local-path matching."""
    return os.path.normcase(str(Path(str(value)).expanduser().resolve(strict=False)))


def aria2_active_waiting_tasks(rpc: Aria2RPC) -> list[dict[str, Any]]:
    """Return active and queued aria2 jobs; tellWaiting also includes paused jobs."""
    tasks = list(rpc.call("aria2.tellActive", [ARIA2_TASK_KEYS]) or [])
    offset = 0
    while True:
        page = list(rpc.call(
            "aria2.tellWaiting", [offset, ARIA2_TASK_PAGE_SIZE, ARIA2_TASK_KEYS]
        ) or [])
        tasks.extend(page)
        if len(page) < ARIA2_TASK_PAGE_SIZE:
            break
        offset += len(page)
    return tasks


def aria2_tasks_for_paths(
    rpc: Aria2RPC, paths: list[Path] | list[str]
) -> dict[str, list[dict[str, Any]]]:
    """Match aria2 task records to exact output paths, including stopped history."""
    wanted = {normalize_aria2_path(path): [] for path in paths}
    if not wanted:
        return wanted

    tasks = aria2_active_waiting_tasks(rpc)
    offset = 0
    while True:
        page = list(rpc.call(
            "aria2.tellStopped", [offset, ARIA2_TASK_PAGE_SIZE, ARIA2_TASK_KEYS]
        ) or [])
        tasks.extend(page)
        if len(page) < ARIA2_TASK_PAGE_SIZE:
            break
        offset += len(page)

    for task in tasks:
        for item in task.get("files", []) or []:
            raw_path = item.get("path")
            if not raw_path:
                continue
            key = normalize_aria2_path(raw_path)
            if key in wanted:
                wanted[key].append(task)
    return wanted


def wait_aria2_paths(
    rpc: Aria2RPC,
    paths: list[Path],
    *,
    timeout: int = DOWNLOAD_TIMEOUT_SECONDS,
) -> dict[str, list[dict[str, Any]]]:
    """Wait for exact target files; never create a second task while one is live/paused."""
    started = time.monotonic()
    last_log = 0.0
    while True:
        matched = aria2_tasks_for_paths(rpc, paths)
        live = [
            task
            for tasks in matched.values()
            for task in tasks
            if str(task.get("status", "")).casefold() in {"active", "waiting", "paused"}
        ]
        if not live:
            return matched
        enforce_physical_disk_reserve(STAGING_EXPECTED, "等待 aria2 音轨任务")
        elapsed = time.monotonic() - started
        if timeout > 0 and elapsed >= timeout:
            raise RuntimeError(
                "等待指定音轨的 aria2 任务超时；原有下载任务、WAV 和 .aria2 控制文件均已保留。"
            )
        if elapsed - last_log >= 60:
            counts = {
                status: sum(
                    1 for task in live
                    if str(task.get("status", "")).casefold() == status
                )
                for status in ("active", "waiting", "paused")
            }
            logging.info(
                "等待已有音轨任务完成：active=%s waiting=%s paused=%s；不会重复提交下载。",
                counts["active"], counts["waiting"], counts["paused"],
            )
            last_log = elapsed
        time.sleep(POLL_SECONDS)


def wait_for_legacy_staging_aria2_tasks(
    manager_cfg: dict[str, Any],
    legacy_staging_paths: list[Path] | tuple[Path, ...],
) -> None:
    """Wait for existing aria2 jobs whose output is inside any old global staging root."""
    legacy_roots = []
    for raw_path in legacy_staging_paths:
        root = Path(raw_path).expanduser().resolve(strict=False)
        if root in legacy_roots or not root.exists():
            continue
        legacy_roots.append(root)
    if not legacy_roots:
        logging.info("未发现旧暂存目录，无需检查或等待旧 aria2 任务。")
        return

    aria_cfg = manager_cfg.get("aria2_config", {})
    if not isinstance(aria_cfg, dict):
        raise RuntimeError("ASMRManager aria2_config 结构无效；未迁移暂存目录。")
    host = str(aria_cfg.get("host", "http://localhost")).rstrip("/")
    port = int(aria_cfg.get("port", 6800))
    secret = str(aria_cfg.get("secret", ""))
    if not secret:
        raise RuntimeError("aria2_config.secret 为空；无法核验旧暂存目录是否仍有活动下载，未迁移。")
    rpc = Aria2RPC(f"{host}:{port}", secret)
    try:
        rpc.call("aria2.getVersion")
    except urllib.error.URLError as exc:
        reason = getattr(exc, "reason", exc)
        if isinstance(reason, ConnectionRefusedError) or "connection refused" in str(reason).casefold():
            logging.info("没有可响应的既有 aria2 RPC；继续进行暂存目录迁移检查。")
            return
        raise RuntimeError(
            f"无法确认既有 aria2 RPC 状态；为避免移动正在写入的旧暂存目录，停止迁移：{exc}"
        ) from exc
    except Exception as exc:
        raise RuntimeError(
            f"既有 aria2 RPC 无法安全核验；未移动旧暂存目录：{exc}"
        ) from exc

    targets: dict[str, Path] = {}
    for task in aria2_active_waiting_tasks(rpc):
        for entry in task.get("files", []) or []:
            raw_path = entry.get("path")
            if not raw_path:
                continue
            path = Path(str(raw_path)).expanduser().resolve(strict=False)
            for root in legacy_roots:
                try:
                    path.relative_to(root)
                except ValueError:
                    continue
                targets[str(path)] = path
                break

    if targets:
        paths = sorted(targets.values(), key=lambda value: str(value))
        logging.warning(
            "发现 %s 个 aria2 活动/等待任务仍指向旧暂存目录；先等待这些任务结束，再移动目录。"
            "不会重新提交下载，也不会丢弃 .aria2 续传文件。",
            len(paths),
        )
        wait_aria2_paths(rpc, paths)


def aria2_probe_url(
    rpc: Aria2RPC,
    url: str,
    *,
    probe_timeout: int = 45,
) -> tuple[bool, str]:
    """Ask aria2 to check an HTTP(S) URL with dry-run=true; no audio bytes are downloaded."""
    parsed = urllib.parse.urlparse(str(url))
    if parsed.scheme not in {"http", "https"} or not parsed.netloc:
        return False, "下载地址不是有效的 HTTP(S) URL"

    probe_root = STATE_DIR / ".aria2-probes"
    probe_root.mkdir(parents=True, exist_ok=True)
    probe_dir = probe_root / f"{time.time_ns()}-{random.getrandbits(64):016x}"
    probe_dir.mkdir(parents=True, exist_ok=False)
    gid: str | None = None
    detail = "探测未返回结果"
    available = False
    try:
        options = {
            "dir": str(probe_dir),
            "out": "resource-probe.bin",
            "dry-run": "true",
            "max-tries": "1",
            "connect-timeout": "10",
            "timeout": "20",
            "retry-wait": "0",
            "allow-overwrite": "false",
            "auto-file-renaming": "false",
        }
        gid = str(rpc.call("aria2.addUri", [[str(url)], options]))
        deadline = time.monotonic() + max(5, int(probe_timeout))
        while time.monotonic() < deadline:
            status = rpc.call(
                "aria2.tellStatus",
                [gid, ["gid", "status", "errorCode", "errorMessage"]],
            ) or {}
            state = str(status.get("status", "")).casefold()
            if state == "complete":
                error_code = str(status.get("errorCode", "0"))
                available = error_code in {"", "0"}
                detail = "dry-run 检查通过" if available else (
                    f"aria2 探测完成但错误代码为 {error_code}"
                )
                break
            if state in {"error", "removed"}:
                detail = str(status.get("errorMessage") or f"aria2 探测状态：{state}")
                break
            time.sleep(0.25)
        else:
            detail = f"aria2 dry-run 探测超过 {probe_timeout} 秒"
    except Exception as exc:
        detail = f"aria2 dry-run 探测异常：{type(exc).__name__}: {exc}"
    finally:
        if gid:
            try:
                current = rpc.call(
                    "aria2.tellStatus", [gid, ["status"]]
                ) or {}
                if str(current.get("status", "")).casefold() in {"active", "waiting", "paused"}:
                    rpc.call("aria2.forceRemove", [gid])
                rpc.call("aria2.removeDownloadResult", [gid])
            except Exception as exc:
                logging.debug("清理本程序创建的 dry-run 任务记录失败（不影响音频文件）：%s", exc)
        # This directory is private to the metadata-only probe; it is never the staging path.
        shutil.rmtree(probe_dir, ignore_errors=True)
    return available, redact_sensitive_urls(detail)


def refresh_recovery_metadata(
    asmr: str,
    source_ref: str,
    stage_dir: Path,
    selected: list[dict[str, Any]],
) -> tuple[bool, str]:
    """Refresh ASMRManager's .recover URLs without submitting audio download jobs."""
    recover_file = stage_dir / ".recover"
    before_mtime = recover_file.stat().st_mtime_ns if recover_file.is_file() else None
    try:
        p = run_cmd(
            [asmr, "dl", "update", source_ref],
            timeout=1800,
            log_failure=False,
        )
    except Exception as exc:
        if isinstance(exc, DiskSpaceExhausted) or is_disk_full_error(exc):
            raise DiskSpaceExhausted(
                f"{source_ref} 刷新下载资料时检测到磁盘空间耗尽；立即停止。"
            ) from exc
        return False, f"asmr dl update 执行异常：{type(exc).__name__}: {exc}"

    output = redact_sensitive_urls(((p.stdout or "") + "\n" + (p.stderr or "")).strip())
    if is_disk_full_error(output):
        raise DiskSpaceExhausted(
            f"{source_ref} 执行 asmr dl update 时磁盘空间耗尽；立即停止，不进行 100 轮探测。"
            f"详情：{output[-1500:]}"
        )
    if p.returncode != 0:
        return False, f"asmr dl update 退出码 {p.returncode}：{output[-1500:]}"
    if not recover_file.is_file():
        return False, "asmr dl update 未生成 .recover 文件"
    after_mtime = recover_file.stat().st_mtime_ns
    if before_mtime is not None and after_mtime <= before_mtime:
        return False, "asmr dl update 没有刷新 .recover；不能把旧下载地址当作新地址使用"
    try:
        validate_recover(stage_dir, selected)
        records = load_recover(stage_dir)
    except Exception as exc:
        return False, f"刷新后的 .recover 未通过音轨清单核验：{exc}"

    wanted = expected_paths(selected)
    available_paths = {
        str(item.get("path", ""))
        for item in records
        if bool(item.get("should_download")) and isinstance(item.get("url"), str)
        and str(item.get("url", "")).startswith(("http://", "https://"))
    }
    missing_urls = sorted(wanted - available_paths)
    if missing_urls:
        return False, f"刷新后的 .recover 缺少 {len(missing_urls)} 条有效下载地址"
    return True, output or "作品资料与音轨下载地址已刷新"


def ensure_recovery_manifest_with_retries(
    asmr: str,
    source_ref: str,
    stage_dir: Path,
    selected: list[dict[str, Any]],
) -> None:
    """Recover a missing .recover manifest through metadata-only updates, never dl get."""
    last_detail = ""
    for attempt in range(1, DOWNLOAD_RESOURCE_PROBE_ATTEMPTS + 1):
        refreshed, detail = refresh_recovery_metadata(
            asmr, source_ref, stage_dir, selected
        )
        if refreshed:
            logging.info(
                "作品 %s 的 .recover 元数据已恢复（第 %s 次检查）；尚未提交任何音频下载任务。",
                source_ref, attempt,
            )
            return
        last_detail = detail
        logging.warning(
            "作品 %s 的正式下载目录缺少有效 .recover；仅刷新作品/音轨元数据（第 %s/%s 次），"
            "不会重复提交音频下载。原因：%s",
            source_ref, attempt, DOWNLOAD_RESOURCE_PROBE_ATTEMPTS, detail[-800:],
        )
        if attempt < DOWNLOAD_RESOURCE_PROBE_ATTEMPTS:
            time.sleep(DOWNLOAD_RESOURCE_PROBE_INTERVAL_SECONDS)

    raise WorkSkippedForRun(
        f"{source_ref} 连续 {DOWNLOAD_RESOURCE_PROBE_ATTEMPTS} 次无法恢复 .recover 元数据。"
        "本轮跳过并保留暂存目录与所有文件；下次启动会重新检测。最后原因："
        + last_detail[-1500:],
        attempts=DOWNLOAD_RESOURCE_PROBE_ATTEMPTS,
    )


def recovery_url_map(stage_dir: Path, selected: list[dict[str, Any]]) -> dict[str, str]:
    """Return only refreshed URLs for the exact selected track paths."""
    wanted = expected_paths(selected)
    result: dict[str, str] = {}
    for item in load_recover(stage_dir):
        path = str(item.get("path", ""))
        url = item.get("url")
        if (
            path in wanted
            and bool(item.get("should_download"))
            and isinstance(url, str)
            and urllib.parse.urlparse(url).scheme in {"http", "https"}
        ):
            result[path] = url
    return result


def submit_resumed_audio(
    rpc: Aria2RPC,
    url: str,
    target_path: Path,
) -> tuple[str | None, str]:
    """Resume one exact file with its existing control file; never overwrite an existing file."""
    matched = aria2_tasks_for_paths(rpc, [target_path])
    tasks = matched.get(normalize_aria2_path(target_path), [])
    live = [
        task for task in tasks
        if str(task.get("status", "")).casefold() in {"active", "waiting", "paused"}
    ]
    if live:
        return None, "该音轨已有 aria2 active/waiting/paused 任务，继续等待原任务"

    sidecar = Path(str(target_path) + ".aria2")
    if target_path.exists() and not sidecar.is_file():
        return None, "目标音频已存在但没有 .aria2 控制文件；为避免覆盖，拒绝重新下载"

    # Removing a stopped aria2 history record does not remove the WAV or its .aria2 file.
    for task in tasks:
        status = str(task.get("status", "")).casefold()
        if status == "error":
            gid = str(task.get("gid") or "")
            if gid:
                try:
                    rpc.call("aria2.removeDownloadResult", [gid])
                except Exception as exc:
                    return None, f"无法释放该音轨的 aria2 失败记录：{exc}"

    options = {
        "dir": str(target_path.parent),
        "out": target_path.name,
        "continue": "true",
        "always-resume": "true",
        "allow-overwrite": "false",
        "auto-file-renaming": "false",
        "file-allocation": "none",
    }
    try:
        gid = str(rpc.call("aria2.addUri", [[url], options]))
    except Exception as exc:
        return None, redact_sensitive_urls(
            f"aria2 未接受音轨续传任务：{type(exc).__name__}: {exc}"
        )
    return gid, "已向 aria2 提交单条音轨续传任务"


def wait_aria2_queue(rpc: Aria2RPC) -> None:
    started = time.monotonic()
    stable_empty = 0
    last_log = 0.0
    while time.monotonic() - started < DOWNLOAD_TIMEOUT_SECONDS:
        tasks = aria2_active_waiting_tasks(rpc)
        active = sum(1 for item in tasks if str(item.get("status", "")).casefold() == "active")
        paused = sum(1 for item in tasks if str(item.get("status", "")).casefold() == "paused")
        waiting = sum(1 for item in tasks if str(item.get("status", "")).casefold() == "waiting")
        if not tasks:
            stable_empty += 1
            if stable_empty >= 2:
                return
        else:
            enforce_physical_disk_reserve(STAGING_EXPECTED, "aria2 下载")
            stable_empty = 0
            elapsed = time.monotonic() - started
            if elapsed - last_log >= 30:
                logging.info(
                    "aria2 下载中：active=%s waiting=%s paused=%s",
                    active, waiting, paused,
                )
                last_log = elapsed
        time.sleep(POLL_SECONDS)
    fail("等待 aria2 下载完成超时（12 小时）；作品保留在 Marked。")


def check_with_asmr(asmr: str, source_ref: str) -> tuple[bool, str, str, int]:
    """Run ASMRManager's online check and return success, raw, normalized, rc."""
    p = run_cmd([asmr, "file", "check", source_ref], timeout=1800)
    output = p.stdout + "\n" + p.stderr
    # Rich/terminal output can wrap messages across lines and insert ANSI codes.
    plain_output = re.sub(r"\x1b\[[0-?]*[ -/]*[@-~]", "", output)
    normalized = re.sub(r"\s+", " ", plain_output).casefold()
    success_phrases = (
        "has all files verified successfully",
        "all files for source id",
    )
    success = p.returncode == 0 and any(x in normalized for x in success_phrases) and (
        "verified successfully" in normalized
    )
    return success, output, normalized, p.returncode


def pending_download_paths(
    stage_dir: Path, selected: list[dict[str, Any]]
) -> dict[str, Path]:
    """Only files that are missing or still have an aria2 control file are resumable."""
    pending: dict[str, Path] = {}
    for track in selected:
        relative = manager_sanitize_path(str(track.get("path", "")))
        if not relative:
            continue
        path = stage_dir / relative
        sidecar = Path(str(path) + ".aria2")
        if sidecar.is_file() or not path.is_file():
            pending[relative] = path
    return pending


def verify_with_recovery(
    asmr: str,
    source_ref: str,
    stage_dir: Path,
    selected: list[dict[str, Any]],
    rpc: Aria2RPC,
) -> None:
    """Verify a work; refresh links and probe/resume individual unfinished audio files safely."""
    validate_recover(stage_dir, selected)
    ok, output, normalized, return_code = check_with_asmr(asmr, source_ref)
    if ok:
        logging.info("在线哈希校验通过：%s。", source_ref)
        return

    last_output = output
    pending = pending_download_paths(stage_dir, selected)
    if not pending:
        raise WorkSkippedForRun(
            f"{source_ref} 完整性检查未通过，但没有缺失文件或 .aria2 控制文件可安全续传。"
            "现有音频没有被覆盖或删除；为避免强制替换，跳过本次运行。"
            f"检查输出：{last_output[-1500:]}"
        )

    attempt = 0
    while attempt < DOWNLOAD_RESOURCE_PROBE_ATTEMPTS:
        pending = pending_download_paths(stage_dir, selected)
        if not pending:
            ok, output, normalized, return_code = check_with_asmr(asmr, source_ref)
            if ok:
                logging.info("在线哈希校验通过：%s。", source_ref)
                return
            raise WorkSkippedForRun(
                f"{source_ref} 没有可安全续传的未完成音轨，但完整性检查仍未通过；"
                "保留现有文件并跳过当前运行。"
                f"检查输出：{output[-1500:]}"
            )

        pending_paths = list(pending.values())
        matched = aria2_tasks_for_paths(rpc, pending_paths)
        live = [
            task
            for tasks in matched.values()
            for task in tasks
            if str(task.get("status", "")).casefold() in {"active", "waiting", "paused"}
        ]
        if live:
            logging.info(
                "作品 %s 有 %s 条未完成音轨仍由 aria2 管理；等待原任务，不刷新链接、不重复提交。",
                source_ref, len(live),
            )
            wait_aria2_paths(rpc, pending_paths)
            ok, output, normalized, return_code = check_with_asmr(asmr, source_ref)
            if ok:
                logging.info("在线哈希校验通过：%s。", source_ref)
                return
            continue

        attempt += 1
        refreshed, refresh_detail = refresh_recovery_metadata(
            asmr, source_ref, stage_dir, selected
        )
        last_output = refresh_detail
        if not refreshed and is_disk_full_error(refresh_detail):
            raise DiskSpaceExhausted(
                f"{source_ref} 下载资料刷新失败且报告磁盘空间耗尽；立即终止恢复循环。"
                f"详情：{refresh_detail[-1500:]}"
            )
        if not refreshed:
            logging.warning(
                "作品 %s 资源探测第 %s/%s 轮：刷新作品/音轨信息失败；"
                "10 秒后再试。原因：%s",
                source_ref, attempt, DOWNLOAD_RESOURCE_PROBE_ATTEMPTS, refresh_detail[-1000:],
            )
        else:
            url_map = recovery_url_map(stage_dir, selected)
            submitted: list[Path] = []
            for relative, target_path in pending.items():
                # Recheck immediately before probing to avoid racing another task.
                current = aria2_tasks_for_paths(rpc, [target_path])
                current_tasks = current.get(normalize_aria2_path(target_path), [])
                if any(
                    str(task.get("status", "")).casefold() in {"active", "waiting", "paused"}
                    for task in current_tasks
                ):
                    continue

                url = url_map.get(relative)
                if not url:
                    logging.warning(
                        "作品 %s 音轨缺少可用的刷新后下载地址：%s",
                        source_ref, target_path.name,
                    )
                    continue
                available, probe_detail = aria2_probe_url(rpc, url)
                if is_disk_full_error(probe_detail):
                    raise DiskSpaceExhausted(
                        f"{source_ref} 检查续传地址时报告磁盘空间耗尽；立即停止。"
                        f"详情：{probe_detail[-1200:]}"
                    )
                if not available:
                    last_output = probe_detail
                    logging.info(
                        "资源尚不可用：%s / %s；探测结果=%s",
                        source_ref, target_path.name, probe_detail[-500:],
                    )
                    continue

                gid, submit_detail = submit_resumed_audio(rpc, url, target_path)
                if is_disk_full_error(submit_detail):
                    raise DiskSpaceExhausted(
                        f"{source_ref} 提交续传任务时报告磁盘空间耗尽；立即停止。"
                        f"详情：{submit_detail[-1200:]}"
                    )
                if gid:
                    submitted.append(target_path)
                    logging.info(
                        "资源探测成功，已恢复单条音轨：%s / %s；GID=%s。",
                        source_ref, target_path.name, gid,
                    )
                else:
                    logging.info(
                        "资源探测成功，但未创建重复任务：%s / %s；%s",
                        source_ref, target_path.name, submit_detail,
                    )

            if submitted:
                logging.info(
                    "作品 %s 有 %s 条音轨已恢复；等待这些原路径下载完成，不再并行重复请求。",
                    source_ref, len(submitted),
                )
                wait_aria2_paths(rpc, submitted)
                ok, output, normalized, return_code = check_with_asmr(asmr, source_ref)
                if ok:
                    logging.info("在线哈希校验通过：%s。", source_ref)
                    return
                last_output = output
                pending = pending_download_paths(stage_dir, selected)
                if not pending:
                    raise WorkSkippedForRun(
                        f"{source_ref} 音轨任务结束，但完整性检查仍未通过；"
                        "现有音频保持原样，不执行强制替换。"
                        f"检查输出：{last_output[-1500:]}"
                    )
            elif not pending_download_paths(stage_dir, selected):
                ok, output, normalized, return_code = check_with_asmr(asmr, source_ref)
                if ok:
                    return

        if attempt < DOWNLOAD_RESOURCE_PROBE_ATTEMPTS:
            logging.warning(
                "作品 %s 资源探测进度：%s/%s 轮；%s 秒后再次刷新并检查下载地址。"
                "不会删除或替换任何音频文件。",
                source_ref, attempt, DOWNLOAD_RESOURCE_PROBE_ATTEMPTS,
                DOWNLOAD_RESOURCE_PROBE_INTERVAL_SECONDS,
            )
            time.sleep(DOWNLOAD_RESOURCE_PROBE_INTERVAL_SECONDS)

    raise WorkSkippedForRun(
        f"{source_ref} 连续 {DOWNLOAD_RESOURCE_PROBE_ATTEMPTS} 轮资源探测均未恢复所有未完成音轨。"
        "本次批次跳过该作品；WAV、部分下载内容、.aria2 控制文件和 Marked 条目全部保留，"
        "下次启动自动化时会重新检测。最后结果：" + last_output[-2000:],
        attempts=DOWNLOAD_RESOURCE_PROBE_ATTEMPTS,
    )


def load_state() -> dict[str, Any]:
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    if not STATE_FILE.exists():
        return {"version": 1, "works": {}}
    try:
        data = json.loads(STATE_FILE.read_text(encoding="utf-8"))
        if data.get("version") != 1 or not isinstance(data.get("works"), dict):
            fail("自动化状态文件格式不认识；为避免重复操作，停止。")
        return data
    except json.JSONDecodeError as e:
        fail(f"状态文件 JSON 损坏：{e}")


def save_state(state: dict[str, Any]) -> None:
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    temp = STATE_FILE.with_suffix(".json.tmp")
    temp.write_text(json.dumps(state, ensure_ascii=False, indent=2), encoding="utf-8")
    temp.replace(STATE_FILE)
    STATE_FILE.chmod(0o600)


def get_phase(state: dict[str, Any], work_id: int) -> dict[str, Any]:
    return state["works"].setdefault(str(work_id), {"phase": "new"})


LEGACY_MANAGED_AUDIO_SUFFIXES = set(AUDIO_SUPPORTED_SUFFIXES) | {
    ".m4a", ".mp3", ".wav", ".flac", ".aac", ".ogg", ".opus", ".wma",
    ".aiff", ".aif", ".aifc", ".m4b", ".alac", ".ape", ".wv", ".tta",
    ".tak", ".caf", ".au", ".w64", ".rf64", ".ac3", ".eac3", ".dts",
    ".amr", ".3ga", ".mpc", ".shn", ".ra", ".avi", ".mkv", ".mp4",
    ".mov", ".webm", ".mpeg", ".mpg", ".ts", ".mts", ".m2ts", ".m4v",
    ".3gp",
}


def query_legacy_album_tracks(
    album: str,
    artist: str,
    expected_names: list[str],
) -> list[dict[str, str]]:
    """Read exact legacy album tracks without changing Music metadata or library contents."""
    values = [str(album), str(artist), *(str(name) for name in expected_names)]
    if len(values) < 3 or any(not value or any(ch in value for ch in "\t\r\n") for value in values):
        raise RuntimeError("旧曲目核对参数为空或包含制表符/换行符，拒绝执行。")
    output = run_osascript(
        LEGACY_ALBUM_TRACKS_APPLESCRIPT,
        ["\t".join(values)],
        "按专辑/艺人/曲目标题恢复旧 Apple Music 记录",
        timeout=900,
    )
    result: list[dict[str, str]] = []
    for line in output.replace("\r", "\n").splitlines():
        if not line.strip():
            continue
        parts = line.split("\t")
        if len(parts) != 5 or not parts[1].strip():
            raise RuntimeError(f"旧 Apple Music 曲目核对回执格式异常：{line!r}")
        result.append({
            "name": parts[0],
            "persistent_id": parts[1].strip(),
            "cloud_status": parts[2].strip().casefold(),
            "class": parts[3].strip(),
            "artist": parts[4],
        })
    return result


def _managed_audio_files(work_dir: Path) -> list[Path]:
    """List audio-capable files in a work folder without following symlinks."""
    if not work_dir.is_dir() or work_dir.is_symlink():
        return []
    return sorted(
        path for path in work_dir.rglob("*")
        if path.is_file()
        and not path.is_symlink()
        and path.suffix.casefold() in LEGACY_MANAGED_AUDIO_SUFFIXES
    )


def work_directory_has_unresolved_audio(
    work_dir: Path,
    manifest: dict[str, Any],
) -> bool:
    """Allow sidecar metadata and explicitly excluded audio; untracked audio still blocks completion."""
    if not work_dir.exists():
        return False
    if work_dir.is_symlink() or not work_dir.is_dir():
        return True
    for path in work_dir.rglob("*"):
        if path.is_symlink():
            return True
        if not path.is_file() or path.suffix.casefold() not in LEGACY_MANAGED_AUDIO_SUFFIXES:
            continue
        record = manifest.get(str(path.resolve(strict=False)))
        if isinstance(record, dict) and record.get("user_excluded_from_music"):
            continue
        return True
    return False


def mark_user_excluded_from_music(
    path_text: str,
    record: dict[str, Any],
    reason: str,
) -> None:
    """Persist a user's Music-library removal without re-importing or deleting the source."""
    path = Path(path_text)
    source_retained = path.is_file() and not path.is_symlink()
    record["user_excluded_from_music"] = True
    record["user_excluded_at"] = int(time.time())
    record["user_excluded_reason"] = reason
    record["user_excluded_local_file_retained"] = source_retained
    record["cloud_status"] = "user-excluded"
    record["local_removed"] = not source_retained
    for flag in (
        "manual_review_required", "manual_review_reason",
        "deferred_upload_error", "deferred_upload_pending", "deferred_reason",
    ):
        record.pop(flag, None)
    logging.warning(
        "用户已从 Apple Music 资料库移除曲目，登记为 user-excluded；不会重新导入，也不会删除仍存在的本地源文件：%s",
        path,
    )


def reconcile_legacy_rated_work_records(
    asmrone: str,
    state: dict[str, Any],
    manifest: dict[str, Any],
) -> None:
    """Rebuild absent receipts for legacy rated works through exact Music metadata identity.

    Only rated works without per-track Music receipts and without local audio are considered.
    Found tracks must match exact album, artist and expected title and already be Uploaded/Matched.
    Unmatched expected titles are excluded only after at least one exact uploaded track is found.
    """
    successful = {str(value).casefold() for value in USER_CONFIG.UPLOAD_SUCCESS_STATUSES}
    for work_key, work_record in list(state.get("works", {}).items()):
        if not isinstance(work_record, dict) or work_record.get("phase") != "rated":
            continue
        existing_tracks = work_record.get("music_tracks")
        if isinstance(existing_tracks, dict) and existing_tracks:
            work_record.pop("legacy_reconciliation_required", None)
            continue
        try:
            work_id = int(work_key)
        except (TypeError, ValueError):
            continue
        source_ref = str(work_record.get("source_ref") or "")
        if not re.fullmatch(r"(?:RJ|VJ|BJ)\d{6,}", source_ref, flags=re.IGNORECASE):
            work_record["legacy_reconciliation_required"] = True
            work_record["legacy_reconciliation_reason"] = "旧 rated 记录缺少有效作品编号"
            save_state(state)
            continue

        # Prefer any extant per-track manifest records over reconstructing by album title.
        existing_rows = {
            path_text: record
            for path_text, record in manifest.items()
            if isinstance(record, dict)
            and (
                str(record.get("work_id", "")) == str(work_id)
                or str(record.get("work_ref", "")).casefold() == source_ref.casefold()
            )
        }
        if existing_rows:
            existing_expected_count = int(work_record.get("final_m4a_count", 0) or 0) + int(
                work_record.get("final_mp3_count", 0) or 0
            )
            if existing_expected_count <= 0 or len(existing_rows) != existing_expected_count:
                work_record["legacy_reconciliation_required"] = True
                work_record["legacy_reconciliation_reason"] = (
                    f"旧 manifest 仅有 {len(existing_rows)} 条曲目记录，"
                    f"但历史成品数量为 {existing_expected_count}；"
                    "为避免把不完整清单误判为整部作品完成，暂时隔离核查"
                )
                save_state(state)
                continue
            work_record["music_tracks"] = {
                path_text: (
                    str(record.get("persistent_id") or "")
                    if not record.get("user_excluded_from_music") else ""
                )
                for path_text, record in existing_rows.items()
            }
            work_record["music_tracks_count"] = sum(
                1 for record in existing_rows.values()
                if record.get("persistent_id") and not record.get("user_excluded_from_music")
            )
            work_record.pop("legacy_reconciliation_required", None)
            work_record.pop("legacy_reconciliation_reason", None)
            atomic_write_json(MUSIC_MANIFEST_FILE, manifest)
            save_state(state)
            logging.info("旧作品 %s 已从现有音轨清单恢复 %s 条 Music 关联。", source_ref, len(existing_rows))
            continue

        final_dir = TARGET_EXPECTED / source_ref
        stage_dir = final_dir / ".asmr-staging"
        if _managed_audio_files(final_dir) or _managed_audio_files(stage_dir):
            work_record.pop("legacy_reconciliation_required", None)
            work_record.pop("legacy_reconciliation_reason", None)
            continue

        try:
            expected_count = int(work_record.get("final_m4a_count", 0) or 0) + int(
                work_record.get("final_mp3_count", 0) or 0
            )
            if expected_count <= 0:
                raise RuntimeError("旧 rated 状态没有有效的 final_m4a_count/final_mp3_count")
            work, raw_tracks = fetch_work(asmrone, work_id)
            selected = select_audio_tracks(raw_tracks)
            if len(selected) != expected_count:
                raise RuntimeError(
                    f"ASMR.one 当前选中音轨数 {len(selected)} 与历史成品数 {expected_count} 不一致"
                )

            current_title, current_artists = get_meta_values(work, source_ref)
            album = str(work_record.get("title") or current_title).strip()
            artists_value = work_record.get("artists") or current_artists
            artists = [str(value).strip() for value in artists_value if str(value).strip()]
            artist = artist_tag_text(artists)
            if not album or not artist:
                raise RuntimeError("旧状态或 ASMR.one 详情缺少专辑标题/艺人，无法严格核对 Music")

            expected: list[tuple[str, str]] = []
            for track in selected:
                relative = final_audio_relative_path(track).as_posix()
                source_path = Path(manager_sanitize_path(str(track.get("path", ""))))
                title = track_title_from_path(track, source_path)
                if not title or any(ch in title for ch in "\t\r\n"):
                    raise RuntimeError(f"预期曲目标题为空或含有控制字符：{track!r}")
                expected.append((relative, title))
            expected_names = [title for _, title in expected]
            if len(set(expected_names)) != len(expected_names):
                raise RuntimeError("ASMR.one 预期曲目标题重复，无法进行唯一匹配")

            library_rows = query_legacy_album_tracks(album, artist, expected_names)
            rows_by_name: dict[str, list[dict[str, str]]] = {}
            for row in library_rows:
                rows_by_name.setdefault(row["name"], []).append(row)

            matched: dict[str, dict[str, str]] = {}
            missing_names: list[str] = []
            for name in expected_names:
                candidates = rows_by_name.get(name, [])
                if len(candidates) > 1:
                    raise RuntimeError(f"Music 中同名/同专辑/同艺人候选不唯一：{name}")
                if not candidates:
                    missing_names.append(name)
                    continue
                row = candidates[0]
                if row["cloud_status"] not in successful:
                    raise RuntimeError(
                        f"Music 曲目 {name} 尚未确认 Uploaded/Matched（当前={row['cloud_status']}）"
                    )
                matched[name] = row
            if not matched:
                raise RuntimeError("按专辑、艺人和预期曲目标题没有找到任何可确认的云端曲目")

            pids = [row["persistent_id"] for row in matched.values()]
            if len(set(pids)) != len(pids):
                raise RuntimeError("多个预期曲目返回相同 Persistent ID，拒绝恢复")
            for pid in pids:
                owner = _manifest_pid_owner(manifest, pid, except_path="")
                if owner is not None:
                    raise RuntimeError(f"Persistent ID {pid} 已属于另一清单路径：{owner}")

            rebuilt: dict[str, str] = {}
            now = int(time.time())
            for relative, title in expected:
                path_text = str((final_dir / relative).resolve(strict=False))
                if Path(path_text).exists():
                    raise RuntimeError(f"旧记录预期路径意外存在本地文件，拒绝把它登记为云端独占曲目：{path_text}")
                if path_text in manifest:
                    raise RuntimeError(f"旧记录预期路径已存在清单项目：{path_text}")
                row = matched.get(title)
                if row:
                    pid = row["persistent_id"]
                    manifest[path_text] = {
                        "persistent_id": pid,
                        "cloud_status": row["cloud_status"],
                        "work_ref": source_ref,
                        "work_id": work_id,
                        "work_root": str(TARGET_EXPECTED.resolve(strict=False)),
                        "local_removed": True,
                        "legacy_reconciled": True,
                        "legacy_reconciled_at": now,
                        "legacy_music_class": row["class"],
                    }
                    rebuilt[path_text] = pid
                else:
                    manifest[path_text] = {
                        "persistent_id": None,
                        "cloud_status": "user-excluded",
                        "work_ref": source_ref,
                        "work_id": work_id,
                        "work_root": str(TARGET_EXPECTED.resolve(strict=False)),
                        "local_removed": True,
                        "user_excluded_from_music": True,
                        "user_excluded_at": now,
                        "user_excluded_reason": (
                            "历史 rated 作品的预期曲目已按专辑、艺人和标题核对；"
                            "Music 资料库中不存在该曲目，按用户确认的规则登记为主动排除"
                        ),
                        "user_excluded_local_file_retained": False,
                        "legacy_reconciled": True,
                        "legacy_reconciled_at": now,
                    }
                    rebuilt[path_text] = ""

            work_record["music_tracks"] = rebuilt
            work_record["music_tracks_count"] = len(matched)
            work_record["legacy_expected_track_count"] = expected_count
            work_record["legacy_cloud_confirmed_track_count"] = len(matched)
            work_record["legacy_user_excluded_track_count"] = len(missing_names)
            work_record["legacy_user_excluded_track_names"] = missing_names
            work_record["legacy_reconciled"] = True
            work_record["legacy_reconciled_at"] = now
            work_record.pop("legacy_reconciliation_required", None)
            work_record.pop("legacy_reconciliation_reason", None)
            atomic_write_json(MUSIC_MANIFEST_FILE, manifest)
            save_state(state)
            logging.info(
                "旧作品 %s 的 Apple Music 状态已恢复：预期 %s 首，确认云端 Uploaded/Matched %s 首，"
                "按用户确认规则登记排除 %s 首；没有修改曲库标签、下载或导入音频。",
                source_ref, expected_count, len(matched), len(missing_names),
            )
        except Exception as exc:
            work_record["legacy_reconciliation_required"] = True
            work_record["legacy_reconciliation_reason"] = str(exc)[-2500:]
            save_state(state)
            logging.warning(
                "旧 rated 作品 %s 暂时无法安全恢复；已从本次待处理队列隔离，不下载、不导入、不修改曲库：%s",
                source_ref, str(exc)[-1200:],
            )




def filter_processable_items(
    items: list[dict[str, Any]],
    deferred_ids: set[int],
    skipped_this_run: set[int],
) -> list[dict[str, Any]]:
    """Skip upload-deferred works persistently and download-deferred works only in this process."""
    return [
        item for item in items
        if get_work_id(item) not in deferred_ids
        and get_work_id(item) not in skipped_this_run
    ]


def get_meta_values(work: dict[str, Any], source_ref: str) -> tuple[str, list[str]]:
    title = str(work.get("title") or work.get("name") or "").strip()
    if not title:
        title = source_ref
    vas = get_key(work, "vas", "voiceActors", default=[])
    artists: list[str] = []
    if isinstance(vas, list):
        for va in vas:
            if isinstance(va, dict):
                name = str(va.get("name", "")).strip()
                if name and name not in artists:
                    artists.append(name)
    return title, artists


def rate_cloud_star_only(asmrone: str, username: str, base_url: str, work_id: int, before_progress: Any, before_rating: Any) -> None:
    token = read_bearer_token(username, base_url)
    api_put_star_only(base_url, token, work_id)
    after_p = run_asmrone_read(
        asmrone, "work", str(work_id), "--json", timeout=120,
        expect_json=True, label=f"回读作品 {work_id} 的云端进度",
    )
    after = parse_json_output(after_p, f"回读作品 {work_id} 的云端进度")
    progress = get_key(after, "progress")
    if progress != before_progress:
        fail(f"作品 {work_id} 的收听进度在评分前后发生变化（{before_progress!r} → {progress!r}）。已停止后续移除。")
    observed_rating = get_key(after, "user_rating", "userRating")
    if observed_rating == RATING:
        logging.info("云端个人评分已回读确认：%s = %s 星；收听进度未变化。", work_id, RATING)
    else:
        logging.warning(
            "云端评分 PUT 请求已成功，且收听进度未变化；但 work 详情接口 user_rating=%r，"
            "该接口未暴露个人评分，故不将其当作评分失败。",
            observed_rating,
        )


def should_pause_next_track_start(
    temporary_bytes: int,
    free_bytes: int,
    shared_bytes: int,
) -> bool:
    """Pause the next track only at the shared-capacity or physical free-space reserve."""
    del temporary_bytes
    return free_bytes < MIN_FREE_DISK_BYTES or shared_bytes >= LIMIT_BYTES


def track_output_relative_path(track: dict[str, Any]) -> str:
    """Return the final M4A/MP3 path while rejecting paths outside the work folder."""
    relative = manager_sanitize_path(str(track.get("path", "")))
    path = Path(relative)
    if not relative or path.is_absolute() or ".." in path.parts:
        fail(f"音轨相对路径不安全，拒绝写入作品目录：{relative!r}")
    if path.suffix.casefold() in {".m4a", ".mp3"}:
        return path.as_posix()
    return path.with_suffix(".m4a").as_posix()


def check_single_track_with_asmr(
    asmr: str,
    source_ref: str,
    stage_dir: Path,
    track: dict[str, Any],
) -> tuple[bool, str]:
    """Temporarily expose exactly one .recover item to ASMRManager's online hash check."""
    recover_path = stage_dir / ".recover"
    original_records = load_recover(stage_dir)
    relative = manager_sanitize_path(str(track.get("path", "")))
    matching = [
        item for item in original_records
        if str(item.get("path", "")) == relative and bool(item.get("should_download"))
    ]
    if len(matching) != 1:
        raise RuntimeError(
            f"{source_ref} 的 .recover 中没有唯一启用的当前音轨记录：{relative!r}"
        )

    filtered_records: list[dict[str, Any]] = []
    for item in original_records:
        copied = dict(item)
        if str(copied.get("path", "")) != relative:
            copied["should_download"] = False
        filtered_records.append(copied)

    try:
        atomic_write_json(recover_path, filtered_records)
        success, output, _normalized, _return_code = check_with_asmr(asmr, source_ref)
        return success, output
    finally:
        # Restore the complete work recovery manifest even when ASMRManager fails.
        atomic_write_json(recover_path, original_records)


def pause_other_staging_aria2_tasks(
    rpc: Aria2RPC,
    keep_path: Path,
) -> None:
    """Pause only other aria2 jobs whose output is inside our managed staging tree."""
    managed_roots = tuple(dict.fromkeys(
        [TARGET_EXPECTED.resolve(strict=False), STAGING_EXPECTED.resolve(strict=False)]
        + [Path(path).expanduser().resolve(strict=False) for path in LEGACY_STAGING_PATHS]
    ))
    keep_key = normalize_aria2_path(keep_path)
    to_pause: list[str] = []
    for task in aria2_active_waiting_tasks(rpc):
        status = str(task.get("status", "")).casefold()
        if status not in {"active", "waiting"}:
            continue
        gid = str(task.get("gid") or "")
        if not gid:
            continue
        task_paths = [
            Path(str(entry.get("path", ""))).expanduser().resolve(strict=False)
            for entry in (task.get("files", []) or [])
            if isinstance(entry, dict) and entry.get("path")
        ]
        managed_paths = [
            path for path in task_paths
            if any(path.is_relative_to(root) for root in managed_roots)
        ]
        if not managed_paths:
            continue
        if any(normalize_aria2_path(path) == keep_key for path in managed_paths):
            continue
        rpc.call("aria2.forcePause", [gid])
        to_pause.append(gid)

    if not to_pause:
        return

    deadline = time.monotonic() + 30
    pending = set(to_pause)
    while pending and time.monotonic() < deadline:
        for gid in list(pending):
            status_data = rpc.call("aria2.tellStatus", [gid, ["status"]]) or {}
            status = str(status_data.get("status", "")).casefold()
            if status in {"paused", "complete", "error", "removed"}:
                pending.discard(gid)
        if pending:
            time.sleep(0.25)
    if pending:
        raise RuntimeError(
            "无法将其他正式下载/旧暂存 aria2 音轨安全暂停；不会再提交新的音轨下载。"
            f"未确认暂停的 GID：{sorted(pending)}"
        )
    logging.info(
        "已暂停正式下载目录/旧暂存目录中其他 %s 个 aria2 任务；本轮只继续处理当前一首音轨。",
        len(to_pause),
    )


def resume_aria2_track_task(rpc: Aria2RPC, target_path: Path) -> bool:
    """Resume the one paused task for this exact audio path; reject duplicates."""
    matched = aria2_tasks_for_paths(rpc, [target_path])
    tasks = matched.get(normalize_aria2_path(target_path), [])
    live = [
        task for task in tasks
        if str(task.get("status", "")).casefold() in {"active", "waiting", "paused"}
    ]
    if len(live) > 1:
        raise RuntimeError(
            f"aria2 为同一首音轨返回多个活动/暂停任务，拒绝并行写入：{target_path}；"
            f"GID={[str(task.get('gid') or '') for task in live]}"
        )
    if not live:
        return False
    task = live[0]
    if str(task.get("status", "")).casefold() != "paused":
        return False
    gid = str(task.get("gid") or "")
    if not gid:
        raise RuntimeError(f"aria2 当前音轨暂停任务缺少 GID：{target_path}")
    rpc.call("aria2.unpause", [gid])
    logging.info("恢复当前单首音轨的 aria2 暂停任务：%s；GID=%s。", target_path.name, gid)
    return True


def wait_existing_single_track_task(
    rpc: Aria2RPC,
    target_path: Path,
) -> bool:
    """Wait for the sole existing task for one exact track, resuming it if paused."""
    matched = aria2_tasks_for_paths(rpc, [target_path])
    tasks = matched.get(normalize_aria2_path(target_path), [])
    live = [
        task for task in tasks
        if str(task.get("status", "")).casefold() in {"active", "waiting", "paused"}
    ]
    if len(live) > 1:
        raise RuntimeError(
            f"aria2 为同一首音轨返回多个活动/暂停任务，拒绝并行写入：{target_path}；"
            f"GID={[str(task.get('gid') or '') for task in live]}"
        )
    if not live:
        return False
    resume_aria2_track_task(rpc, target_path)
    wait_aria2_paths(rpc, [target_path])
    return True


def download_and_verify_single_track(
    asmr: str,
    source_ref: str,
    work_dir: Path,
    selected: list[dict[str, Any]],
    track: dict[str, Any],
    rpc: Aria2RPC,
    *,
    download_dir: Path | None = None,
    canonical_path: Path | None = None,
) -> Path:
    """Download/resume one exact track; keep its recovery manifest in the formal work folder."""
    relative = manager_sanitize_path(str(track.get("path", "")))
    target_path = (download_dir or work_dir) / relative
    canonical_target = canonical_path or (work_dir / relative)
    sidecar = Path(str(target_path) + ".aria2")

    def move_completed_download_to_canonical() -> Path:
        if target_path.resolve(strict=False) == canonical_target.resolve(strict=False):
            return canonical_target
        if sidecar.is_file():
            raise RuntimeError(
                f"旧暂存音轨仍有 .aria2 控制文件，不能移动未完成下载：{target_path}"
            )
        if not target_path.is_file():
            raise RuntimeError(f"下载任务结束但缺少完整音轨文件：{target_path}")
        if canonical_target.exists() or canonical_target.is_symlink():
            raise RuntimeError(
                f"正式下载目标已存在，拒绝用旧暂存文件覆盖：{canonical_target}"
            )
        canonical_target.parent.mkdir(parents=True, exist_ok=True)
        os.replace(target_path, canonical_target)
        logging.info(
            "旧暂存目录中的完整原始音轨已安全移入正式下载目录：%s -> %s。",
            target_path, canonical_target,
        )
        return canonical_target

    def verify_complete_target() -> Path | None:
        if not target_path.is_file() or sidecar.is_file():
            return None
        completed_path = move_completed_download_to_canonical()
        success, output = check_single_track_with_asmr(
            asmr, source_ref, work_dir, track
        )
        if success:
            logging.info(
                "单首在线哈希校验通过：%s / %s。",
                source_ref, completed_path.name,
            )
            return completed_path
        raise WorkSkippedForRun(
            f"{source_ref} 的音轨已存在但在线哈希校验未通过，且没有 .aria2 续传控制文件。"
            "为避免覆盖或删除现有音频，本轮保留文件并暂停该作品。"
            f"检查输出：{output[-1500:]}"
        )

    pause_other_staging_aria2_tasks(rpc, target_path)
    wait_existing_single_track_task(rpc, target_path)

    verified = verify_complete_target()
    if verified is not None:
        return verified

    last_detail = "尚未取得有效下载地址"
    for attempt in range(1, DOWNLOAD_RESOURCE_PROBE_ATTEMPTS + 1):
        pause_other_staging_aria2_tasks(rpc, target_path)
        if wait_existing_single_track_task(rpc, target_path):
            verified = verify_complete_target()
            if verified is not None:
                return verified
            if not sidecar.is_file():
                raise WorkSkippedForRun(
                    f"{source_ref} 的 aria2 任务已结束，但仍没有完整目标文件或续传控制文件："
                    f"{target_path}"
                )

        refreshed, refresh_detail = refresh_recovery_metadata(
            asmr, source_ref, work_dir, selected
        )
        if not refreshed:
            last_detail = refresh_detail
            logging.warning(
                "单首音轨 %s 的下载地址刷新失败（第 %s/%s 次）；不提交其他音轨。原因：%s",
                target_path.name, attempt, DOWNLOAD_RESOURCE_PROBE_ATTEMPTS,
                refresh_detail[-800:],
            )
        else:
            url = recovery_url_map(work_dir, [track]).get(relative)
            if not url:
                last_detail = f".recover 中没有 {relative!r} 的有效下载地址"
            else:
                available, probe_detail = aria2_probe_url(rpc, url)
                if is_disk_full_error(probe_detail):
                    raise DiskSpaceExhausted(
                        f"{source_ref} 检查单首音轨下载地址时报告磁盘空间耗尽；立即停止。"
                        f"详情：{probe_detail[-1200:]}"
                    )
                if not available:
                    last_detail = probe_detail
                else:
                    gid, submit_detail = submit_resumed_audio(rpc, url, target_path)
                    if is_disk_full_error(submit_detail):
                        raise DiskSpaceExhausted(
                            f"{source_ref} 提交单首音轨时报告磁盘空间耗尽；立即停止。"
                            f"详情：{submit_detail[-1200:]}"
                        )
                    if gid:
                        logging.info(
                            "仅提交当前一首音轨到正式目录：%s / %s；GID=%s。",
                            source_ref, target_path.name, gid,
                        )
                    else:
                        logging.info(
                            "当前一首音轨未创建新任务：%s；%s",
                            source_ref, submit_detail,
                        )
                    wait_aria2_paths(rpc, [target_path])
                    verified = verify_complete_target()
                    if verified is not None:
                        return verified
                    last_detail = (
                        "aria2 任务结束后仍缺少完整目标文件或 .aria2 控制文件；"
                        f"target_exists={target_path.is_file()} sidecar_exists={sidecar.is_file()}"
                    )

        if attempt < DOWNLOAD_RESOURCE_PROBE_ATTEMPTS:
            time.sleep(DOWNLOAD_RESOURCE_PROBE_INTERVAL_SECONDS)

    raise WorkSkippedForRun(
        f"{source_ref} 的单首音轨连续 {DOWNLOAD_RESOURCE_PROBE_ATTEMPTS} 次未能安全下载并通过在线哈希校验。"
        "保留当前文件、.aria2 控制文件、完整 .recover 与 Marked 状态；"
        "本轮不下载下一首，下一次启动重新检测。最后原因："
        + last_detail[-1500:],
        attempts=DOWNLOAD_RESOURCE_PROBE_ATTEMPTS,
    )
def ensure_trackwise_recover_manifest(
    asmr: str,
    source_ref: str,
    stage_dir: Path,
    selected: list[dict[str, Any]],
) -> None:
    """Restore a full .recover manifest if a prior process stopped during a one-track check."""
    recover_path = stage_dir / ".recover"
    if not recover_path.is_file():
        ensure_recovery_manifest_with_retries(
            asmr, source_ref, stage_dir, selected
        )
        validate_recover(stage_dir, selected)
        return
    try:
        validate_recover(stage_dir, selected)
        return
    except Exception as exc:
        logging.warning(
            "作品 %s 的 .recover 与完整音轨清单不一致；可能是上次在单首校验时中断。"
            "只刷新作品/音轨元数据，不提交音频下载。详情：%s",
            source_ref, str(exc)[-1000:],
        )
    ensure_recovery_manifest_with_retries(
        asmr, source_ref, stage_dir, selected
    )
    validate_recover(stage_dir, selected)


def process_trackwise_work(
    work_item: dict[str, Any],
    *,
    asmr: str,
    asmrone: str,
    rpc: Aria2RPC,
    manager_cfg: dict[str, Any],
    target: Path,
    staging: Path,
    state: dict[str, Any],
    username: str,
    api_base: str,
) -> bool:
    """Download/prepare tracks individually, then upload them in bounded Music batches."""
    work_id = get_work_id(work_item)
    rec = get_phase(state, work_id)
    phase = str(rec.get("phase", "new"))
    if phase == "removed":
        return True

    work, tracks = fetch_work(asmrone, work_id)
    source_ref = str(rec.get("source_ref") or source_reference(work, work_id))
    rec["source_ref"] = source_ref
    work_dir = target / source_ref
    stage_dir = work_dir / ".asmr-staging"
    manifest_at_start = music_manifest(state)
    downloads_root = DOWNLOADS_EXPECTED.resolve(strict=False)
    already_quarantined = any(
        isinstance(record, dict)
        and str(record.get("work_ref") or "").casefold() == source_ref.casefold()
        and (
            record.get("quarantined_to_downloads")
            or str(record.get("work_root") or "") == str(downloads_root)
            or Path(path_text).resolve(strict=False).is_relative_to(downloads_root)
        )
        for path_text, record in manifest_at_start.items()
    )
    final_root = DOWNLOADS_EXPECTED if already_quarantined else target
    final_dir = final_root / source_ref
    if phase in {"stored", "rated"}:
        selected: list[dict[str, Any]] = []
        selected_paths: list[str] = []
        title = str(rec.get("title") or source_ref)
        artists = [str(value) for value in rec.get("artists", []) if str(value)]
        comment_additions = [str(value) for value in rec.get("comment_additions", []) if str(value)]
        circle_names = [str(value) for value in rec.get("circle_names", []) if str(value)]
        composer = composer_tag_text(circle_names)
        genre = str(rec.get("genre") or "")
    else:
        selected = select_audio_tracks(tracks)
        if not selected:
            fail(
                f"作品 {source_ref} 找不到符合 config.py AUDIO_FORMAT_PRIORITY 的音轨；"
                "停止，不评分、不移除 Marked。"
            )
        selected_paths = [
            manager_sanitize_path(str(track.get("path", ""))) for track in selected
        ]
        previous_paths = rec.get("trackwise_selected_paths")
        if isinstance(previous_paths, list) and previous_paths and previous_paths != selected_paths:
            fail(
                f"作品 {source_ref} 的远端音轨清单与上次逐首处理时记录不一致；"
                "为避免错配已完成状态，不自动重排或覆盖。"
            )
        title, artists = get_meta_values(work, source_ref)
        comment_additions, circle_names = build_comment_additions(
            work, title, artists, source_ref
        )
        composer = composer_tag_text(circle_names)
        genre = genre_from_age_category(work, work_id)

    if phase not in {"stored", "rated"}:
        if work_dir.is_symlink() or (work_dir.exists() and not work_dir.is_dir()):
            fail(f"正式下载目录不是普通目录：{work_dir}")
        work_dir.mkdir(parents=True, exist_ok=True)
        if stage_dir.is_symlink() or (stage_dir.exists() and not stage_dir.is_dir()):
            fail(f"逐作品转换临时路径不是普通目录：{stage_dir}")
    target.mkdir(parents=True, exist_ok=True)
    if final_dir.exists() and (final_dir.is_symlink() or not final_dir.is_dir()):
        fail(f"正式作品路径不是普通目录：{final_dir}")

    if phase not in {"stored", "rated"}:
        # Older releases kept .recover beside WAV/M4A source files in staging.
        # Move only that known metadata file when the new formal work folder
        # does not already contain its replacement; never merge or overwrite.
        legacy_recover = stage_dir / ".recover"
        formal_recover = work_dir / ".recover"
        if legacy_recover.is_symlink():
            fail(f"旧暂存 .recover 是符号链接，拒绝读取或移动：{legacy_recover}")
        if legacy_recover.is_file() and not formal_recover.exists():
            os.replace(legacy_recover, formal_recover)
            logging.info("已将旧暂存 .recover 安全迁移到正式作品目录：%s。", source_ref)
        ensure_trackwise_recover_manifest(
            asmr, source_ref, work_dir, selected
        )
        rec["phase"] = "trackwise"
        rec["trackwise_selected_paths"] = selected_paths
        rec["trackwise_selected_count"] = len(selected)
        rec["title"] = title
        rec["artists"] = artists
        rec["genre"] = genre
        rec["comment_additions"] = comment_additions
        rec["circle_names"] = circle_names
        rec["composer"] = composer
        rec.setdefault("trackwise_tracks", {})
        save_state(state)

        track_records = rec["trackwise_tracks"]
        if not isinstance(track_records, dict):
            fail(f"作品 {source_ref} 的逐首进度记录结构异常。")
        manifest = music_manifest(state)
        pending_uploads: dict[str, tuple[int, dict[str, Any], str, Path]] = {}

        def flush_pending_uploads() -> bool:
            nonlocal manifest
            if not pending_uploads:
                return True

            pending = list(pending_uploads.values())
            pending_files = [entry[3] for entry in pending]
            _batch_count, batch_confirmed = import_and_release_upload_batches(
                pending_files,
                manifest,
                state,
                asmrone,
                max_tracks=UPLOAD_BATCH_MAX_TRACKS,
                max_bytes=UPLOAD_BATCH_MAX_BYTES,
            )
            manifest = music_manifest(state)

            completed: list[tuple[int, dict[str, Any], str, Path]] = []
            for entry in pending:
                _index, _track, relative, final_path = entry
                if batch_track_confirmed_and_released(final_path, manifest):
                    completed.append(entry)

            for index, track, relative, final_path in completed:
                row = track_records.setdefault(relative, {})
                row.pop("ready_for_upload", None)
                row.pop("ready_for_upload_at", None)
                row["completed"] = True
                row["completed_at"] = int(time.time())
                row["music_manifest_path"] = str(final_path.resolve(strict=False))
                pending_uploads.pop(relative, None)

            if completed:
                save_state(state)
                logging.info(
                    "作品 %s 的 Apple Music 上传批次已确认并释放：%s/%s 首。",
                    source_ref, len(completed), len(pending),
                )

            if not batch_confirmed or pending_uploads:
                unresolved = [
                    Path(value[3]).name for value in pending_uploads.values()
                ]
                logging.error(
                    "作品 %s 的 Apple Music 上传批次尚未全部确认并释放；"
                    "保留未完成音轨和进度，暂停本作品：%s",
                    source_ref, unresolved,
                )
                return False

            pending_uploads.clear()
            return True

        while True:
            unfinished: list[tuple[int, dict[str, Any], str, str, Path, Path, Path]] = []
            already_present: list[tuple[int, dict[str, Any], str, str, Path, Path, Path]] = []

            for index, track in enumerate(selected, start=1):
                relative = manager_sanitize_path(str(track.get("path", "")))
                output_relative = track_output_relative_path(track)
                formal_source_path = assert_managed_track_path_has_no_symlinks(
                    work_dir, relative, "正式原始音轨"
                )
                legacy_source_path = assert_managed_track_path_has_no_symlinks(
                    stage_dir, relative, "旧暂存原始音轨"
                )
                staged_output = assert_managed_track_path_has_no_symlinks(
                    stage_dir, output_relative, "临时转换输出"
                )
                final_path = assert_managed_track_path_has_no_symlinks(
                    final_dir, output_relative, "正式音轨"
                )
                live_statuses = {"active", "waiting", "paused"}
                formal_tasks = aria2_tasks_for_paths(rpc, [formal_source_path]).get(
                    normalize_aria2_path(formal_source_path), []
                )
                legacy_tasks = aria2_tasks_for_paths(rpc, [legacy_source_path]).get(
                    normalize_aria2_path(legacy_source_path), []
                )
                formal_candidate = (
                    formal_source_path.is_file()
                    or Path(str(formal_source_path) + ".aria2").is_file()
                    or any(str(task.get("status", "")).casefold() in live_statuses for task in formal_tasks)
                )
                legacy_candidate = (
                    legacy_source_path.is_file()
                    or Path(str(legacy_source_path) + ".aria2").is_file()
                    or any(str(task.get("status", "")).casefold() in live_statuses for task in legacy_tasks)
                )
                if formal_candidate and legacy_candidate:
                    raise RuntimeError(
                        f"{source_ref} 的同一音轨同时出现在正式下载目录和旧暂存目录，"
                        f"为避免重复/冲突处理，保留两份文件并暂停："
                        f"{formal_source_path}；{legacy_source_path}"
                    )
                source_path = (
                    formal_source_path if formal_candidate
                    else legacy_source_path if legacy_candidate
                    else formal_source_path
                )
                row = track_records.setdefault(relative, {})

                if row.get("completed"):
                    continue
                if batch_track_confirmed_and_released(final_path, manifest):
                    row.pop("ready_for_upload", None)
                    row.pop("ready_for_upload_at", None)
                    row["completed"] = True
                    row["completed_at"] = int(time.time())
                    row["music_manifest_path"] = str(final_path.resolve(strict=False))
                    pending_uploads.pop(relative, None)
                    save_state(state)
                    continue

                if row.get("ready_for_upload"):
                    if not final_path.is_file() or final_path.is_symlink():
                        fail(
                            f"{source_ref} 已登记待批量上传的音轨不存在或不安全；"
                            f"保留状态，不重新下载或覆盖：{final_path}"
                        )
                    pending_uploads[relative] = (
                        index, track, relative, final_path,
                    )
                    continue

                candidate = (
                    formal_candidate
                    or legacy_candidate
                    or staged_output.is_file()
                    or final_path.is_file()
                )
                entry = (
                    index, track, relative, output_relative,
                    source_path, staged_output, final_path,
                )
                unfinished.append(entry)
                if candidate:
                    already_present.append(entry)

            if not unfinished:
                if pending_uploads and not flush_pending_uploads():
                    return False
                break

            pending_bytes = sum(
                entry[3].stat().st_size for entry in pending_uploads.values()
                if entry[3].is_file()
            )
            if pending_uploads and (
                len(pending_uploads) >= UPLOAD_BATCH_MAX_TRACKS
                or pending_bytes >= UPLOAD_BATCH_MAX_BYTES
            ):
                if not flush_pending_uploads():
                    return False
                continue

            # Drain files already present in the formal work folder or legacy staging first.
            # Only when none remain may the automation start another network transfer.
            current = already_present[0] if already_present else unfinished[0]
            (
                index, track, relative, output_relative,
                source_path, staged_output, final_path,
            ) = current

            if not already_present:
                staged_bytes, free_bytes, shared_bytes = storage_pressure_snapshot(
                    STAGING_EXPECTED
                )
                if should_pause_next_track_start(
                    staged_bytes, free_bytes, shared_bytes
                ):
                    # Complete the already-prepared partial batch before enforcing
                    # backpressure. This frees confirmed local audio while preserving
                    # the per-track download/hash/convert gate.
                    if pending_uploads and not flush_pending_uploads():
                        return False
                    if pending_uploads:
                        continue
                    staged_bytes, free_bytes, shared_bytes = storage_pressure_snapshot(
                        STAGING_EXPECTED
                    )
                    if should_pause_next_track_start(
                        staged_bytes, free_bytes, shared_bytes
                    ):
                        raise TrackwiseBackpressureReached(
                            f"{source_ref} 的下一首音轨尚未开始，但共享容量/物理空间保护已触发："
                            f"共享占用={shared_bytes / 1_000_000_000:.3f}/"
                            f"{LIMIT_BYTES / 1_000_000_000:.3f} GB，"
                            f"物理可用={free_bytes / 1_000_000_000:.3f} GB。"
                            "已先上传并释放当前准备好的批次；背压仍然存在，暂缓下一首。"
                        )

            row = track_records.setdefault(relative, {})
            formal_source_path = work_dir / relative
            source_suffix = Path(relative).suffix.casefold()
            native_output = source_suffix in {".m4a", ".mp3"}
            legacy_download = (
                source_path.resolve(strict=False)
                != formal_source_path.resolve(strict=False)
            )

            converted_output_already_promoted = (
                final_path.is_file()
                and not formal_source_path.is_file()
                and not legacy_source_path.is_file()
                and not staged_output.is_file()
            )

            if not row.get("prepared") and not converted_output_already_promoted:
                # Existing raw files from the old staging layout are moved only after
                # their aria2 task finishes and the sidecar disappears.
                if (
                    legacy_download
                    or not row.get("online_hash_verified")
                    or not source_path.is_file()
                ) and not staged_output.is_file():
                    downloaded_path = download_and_verify_single_track(
                        asmr,
                        source_ref,
                        work_dir,
                        selected,
                        track,
                        rpc,
                        download_dir=stage_dir if legacy_download else work_dir,
                        canonical_path=formal_source_path,
                    )
                    source_path = downloaded_path
                    row["online_hash_verified"] = True
                    row["verified_at"] = int(time.time())
                    save_state(state)

                cover_path = stage_dir / ".asmrone-main-cover.jpg"
                if not cover_path.is_file():
                    stage_dir.mkdir(parents=True, exist_ok=True)
                    cover_path = download_original_cover(asmrone, work_id, stage_dir)

                if formal_source_path.is_file():
                    apply_audio_metadata_and_cover(
                        work_dir, [track], title, artists, genre, cover_path,
                        comment_additions, composer=composer,
                        track_number_offset=index, track_total=len(selected),
                        output_dir=stage_dir,
                    )
                finalize_converted_sources(
                    work_dir, [track], title, artists, genre, cover_path,
                    comment_additions, composer=composer,
                    track_number_offset=index, track_total=len(selected),
                    remove_cover=False,
                    output_dir=stage_dir,
                )
                if native_output and formal_source_path.resolve(strict=False) != final_path.resolve(strict=False):
                    if final_path.exists() or final_path.is_symlink():
                        fail(f"正式上传目录已有同名音轨，拒绝覆盖：{final_path}")
                    final_path.parent.mkdir(parents=True, exist_ok=True)
                    os.replace(formal_source_path, final_path)
                    row["promoted"] = True
                    row["promoted_at"] = int(time.time())
                    save_state(state)
                prepared_output = final_path if native_output else staged_output
                if not prepared_output.is_file():
                    fail(
                        f"{source_ref} 的单首音轨完成标签/转换验证后没有预期输出：{prepared_output}"
                    )
                row["prepared"] = True
                row["prepared_at"] = int(time.time())
                row["output_relative_path"] = output_relative
                save_state(state)
            elif converted_output_already_promoted and not row.get("prepared"):
                finalized_cover = stage_dir / ".asmrone-main-cover.jpg"
                if not finalized_cover.is_file():
                    stage_dir.mkdir(parents=True, exist_ok=True)
                    finalized_cover = download_original_cover(asmrone, work_id, stage_dir)
                finalize_converted_sources(
                    final_dir, [track], title, artists, genre, finalized_cover,
                    comment_additions, composer=composer,
                    track_number_offset=index, track_total=len(selected),
                    remove_cover=False,
                    output_dir=final_dir,
                )
                row["prepared"] = True
                row["prepared_at"] = int(time.time())
                row["promoted"] = True
                row["promoted_at"] = int(time.time())
                row["output_relative_path"] = output_relative
                save_state(state)

            final_path.parent.mkdir(parents=True, exist_ok=True)
            if staged_output.is_file():
                if final_path.exists():
                    raise RuntimeError(
                        f"逐首归档目标已存在但临时转换副本也存在，拒绝覆盖或合并：{final_path}"
                    )
                os.replace(staged_output, final_path)
                row["promoted"] = True
                row["promoted_at"] = int(time.time())
                save_state(state)
                logging.info(
                    "单首音轨已从临时转换目录移入正式作品目录：%s / %s。",
                    source_ref, final_path.name,
                )
            elif not final_path.is_file():
                fail(
                    f"{source_ref} 的单首音轨既不在临时转换目录，也不在正式目录；"
                    f"不重新下载或覆盖：{relative}"
                )

            # Preserve the just-prepared file and accumulate it for Music upload.
            # Flush the previous group first if adding this file would exceed either
            # configured batch limit. The upload helper is restricted to its input
            # paths so this not-yet-queued file cannot be pulled into the prior batch.
            current_size = final_path.stat().st_size
            pending_bytes = sum(
                entry[3].stat().st_size for entry in pending_uploads.values()
                if entry[3].is_file()
            )
            if pending_uploads and (
                len(pending_uploads) >= UPLOAD_BATCH_MAX_TRACKS
                or pending_bytes + current_size > UPLOAD_BATCH_MAX_BYTES
            ):
                if not flush_pending_uploads():
                    return False

            row["ready_for_upload"] = True
            row["ready_for_upload_at"] = int(time.time())
            pending_uploads[relative] = (index, track, relative, final_path)
            save_state(state)

            pending_bytes = sum(
                entry[3].stat().st_size for entry in pending_uploads.values()
                if entry[3].is_file()
            )
            if (
                len(pending_uploads) >= UPLOAD_BATCH_MAX_TRACKS
                or pending_bytes >= UPLOAD_BATCH_MAX_BYTES
            ):
                if not flush_pending_uploads():
                    return False
            manifest = music_manifest(state)

        # Covers and old recovery manifests are temporary metadata, not source audio.
        for temporary_metadata in (
            stage_dir / ".asmrone-main-cover.jpg",
            stage_dir / ".recover",
        ):
            if temporary_metadata.is_symlink():
                fail(f"暂存临时元数据路径是符号链接，拒绝清理：{temporary_metadata}")
            if temporary_metadata.is_file():
                temporary_metadata.unlink()
        try:
            stage_dir.rmdir()
        except OSError:
            # Preserve unknown files or interrupted artifacts for the next recovery run.
            pass

        rec["trackwise_completed_count"] = len(selected)
        rec["phase"] = "stored"
        rec["stored_at"] = int(time.time())
        rec["music_tracks_count"] = len(selected)
        save_state(state)

    elif phase == "stored":
        # Compatibility with works finished by the previous whole-work pipeline.
        old_audio = [
            path for path in list_local_audio_files(music_manifest(state), state)
            if path.is_relative_to(final_dir)
        ]
        if old_audio:
            _batch_count, all_confirmed = import_and_release_upload_batches(
                old_audio,
                music_manifest(state),
                state,
                asmrone,
                max_tracks=UPLOAD_BATCH_MAX_TRACKS,
                max_bytes=UPLOAD_BATCH_MAX_BYTES,
            )
            if not all_confirmed:
                return False

    # Preserve the existing rating/listened/Marked gate, but only after every
    # selected audio track has been confirmed uploaded and locally released.
    if rec.get("phase") == "stored":
        current_work, _ = fetch_work(asmrone, work_id)
        before_progress = get_key(current_work, "progress")
        before_rating = get_key(current_work, "user_rating", "userRating")
        rate_cloud_star_only(
            asmrone, username, api_base, work_id, before_progress, before_rating
        )
        rec["phase"] = "rated"
        rec["rated_at"] = int(time.time())
        save_state(state)

    if rec.get("phase") == "rated":
        current_after_rating, _ = fetch_work(asmrone, work_id)
        confirmed_rating = get_key(
            current_after_rating, "user_rating", "userRating"
        )
        mark_one_as_listened(
            api_base,
            read_bearer_token(username, api_base),
            work_id,
            expected_rating=confirmed_rating if isinstance(confirmed_rating, int) else None,
        )
        rec["listened_confirmed_at"] = int(time.time())
        save_state(state)
        finalize_ready_work_removals(state, asmrone)
    return True


def assert_managed_track_path_has_no_symlinks(
    root: Path,
    relative: str,
    label: str,
) -> Path:
    """Reject symlink components before reading, promoting, or importing a managed track."""
    relative_path = Path(relative)
    if not relative or relative_path.is_absolute() or ".." in relative_path.parts:
        fail(f"{label} 的相对路径不安全：{relative!r}")
    current = root
    for part in relative_path.parts:
        current = current / part
        if current.is_symlink():
            fail(f"{label} 路径包含符号链接，拒绝自动处理：{current}")
    return current


def process_one(
    work_item: dict[str, Any],
    *,
    asmr: str,
    asmrone: str,
    rpc: Aria2RPC,
    manager_cfg: dict[str, Any],
    target: Path,
    staging: Path,
    state: dict[str, Any],
    dry_run: bool,
    username: str,
    api_base: str,
    keep_marked: bool,
) -> bool:
    work_id = get_work_id(work_item)
    rec = get_phase(state, work_id)
    phase = str(rec.get("phase", "new"))
    if phase == "removed":
        logging.info("作品 %s 之前已处理；当前若重新出现在 Marked，不自动覆盖用户重新标记的动作。", work_id)
        return True
    if not dry_run and rec.get("download_skipped_at"):
        logging.info(
            "作品 %s 上次因资源不可用而跳过；本次新运行将重新检测，之前的跳过记录仅作历史参考。",
            work_id,
        )
        rec.pop("download_skipped_at", None)
        rec.pop("download_skip_reason", None)
        rec.pop("download_skip_attempts", None)
        save_state(state)

    work, tracks = fetch_work(asmrone, work_id) if phase not in {"stored", "rated"} else ({}, [])
    source_ref = str(rec.get("source_ref") or source_reference(work, work_id))
    rec["source_ref"] = source_ref
    final_dir = target / source_ref
    stage_dir = final_dir / ".asmr-staging"

    if phase in {"stored", "rated"}:
        if phase == "rated" and not rec.get("music_tracks") and not _managed_audio_files(final_dir):
            rec["legacy_reconciliation_required"] = True
            rec["legacy_reconciliation_reason"] = (
                "phase=rated，但没有 music_tracks 登记且正式目录没有可导入音频；"
                "必须先恢复 Apple Music 历史记录，不能把该作品计为成功批次"
            )
            save_state(state)
            raise WorkSkippedForRun(
                f"{source_ref} 已是 rated，但没有可核验的 Music 音轨登记或本地音频；"
                "本轮隔离，防止重复标记 listened 和队列空转。"
            )
        if not final_dir.is_dir() and not (phase == "rated" and rec.get("music_tracks")):
            fail(f"状态记录为 {phase}，但正式作品目录不存在：{final_dir}。停止。")
    else:
        if not tracks:
            work, tracks = fetch_work(asmrone, work_id)
        title, artists = get_meta_values(work, source_ref)
        comment_additions, circle_names = build_comment_additions(work, title, artists, source_ref)
        composer = composer_tag_text(circle_names)
        genre = genre_from_age_category(work, work_id)
        if composer:
            logging.info("作品 %s：ASMR.one 社团将写入 Apple Music 作曲者（Composer）：%s。", source_ref, composer)
        else:
            logging.info("作品 %s：ASMR.one 未提供社团名称；不虚构作曲者，保留源文件已有 Composer。", source_ref)
        if comment_additions:
            logging.info("作品 %s：本次只追加注释内容=%s；社团=%s。不会删除或覆盖已有注释。",
                         source_ref, comment_additions, circle_names)
        else:
            logging.info("作品 %s：没有命中注释规则，且没有可追加的社团名称；已有注释保持不变。", source_ref)
        logging.info("作品 %s：ASMR.one 年龄分级=%r，Apple Music 流派=%r。", work_id,
                     get_key(work, "age_category_string", "ageCategoryString", "age_category", "ageCategory"), genre)
        selected = select_audio_tracks(tracks)
        if not selected:
            fail(f"作品 {source_ref} 找不到符合 config.py AUDIO_FORMAT_PRIORITY 的音轨（且排除明确无 SE/no-BGM 版本后为空）。停止，不评分、不移除。")

        if final_dir.exists():
            marker_path = final_dir / ".asmr-marked-commit.json"
            recovered = False
            if phase == "tagged" and not stage_dir.exists() and marker_path.is_file():
                try:
                    marker = json.loads(marker_path.read_text(encoding="utf-8"))
                    expected_final = set(marker.get("expected_audio_files", []))
                    marker_expected = set(marker.get("expected_audio_files", []))
                    actual_final = {
                        item.relative_to(final_dir).as_posix()
                        for item in final_dir.rglob("*")
                        if item.is_file() and item.suffix.lower() in {".m4a", ".mp3"}
                    }
                    recovered = (
                        int(marker.get("work_id", -1)) == work_id
                        and str(marker.get("source_ref", "")) == source_ref
                        and marker_expected == expected_final
                        and actual_final == expected_final
                    )
                except Exception as exc:
                    logging.warning("检查原子归档恢复标记失败：%s：%s", marker_path, exc)
                    recovered = False
            if recovered:
                rec["phase"] = "stored"
                rec["stored_bytes"] = directory_bytes(final_dir)
                rec["stored_at"] = int(time.time())
                save_state(state)
                marker_path.unlink(missing_ok=True)
                logging.warning(
                    "检测到上次在整目录原子移动后、保存状态前中断；已核验文件清单并自动恢复为 stored：%s",
                    final_dir,
                )
                phase = "stored"
            else:
                fail(f"正式目录已存在但无法证明是本次原子归档的中断结果：{final_dir}。为避免覆盖或误认旧文件，停止。")

        used = total_target_bytes(target)
        logging.info(
            "作品 %s：按格式优先级 %s 选择 %s 个音轨，实际扩展名=%s。共享占用（正式音频+暂存）=%s/%s bytes。",
            source_ref, AUDIO_FORMAT_PRIORITY, len(selected),
            sorted({Path(str(t.get("path", ""))).suffix.lower() for t in selected}),
            used, LIMIT_BYTES,
        )
        logging.info("不估算整个队列，也不依赖远端文件大小；共享容量同时计入正式音频和暂存目录。")
        if used >= LIMIT_BYTES and phase in {"new", "downloaded"} and not stage_dir.is_dir():
            raise CapacityReached(
                f"共享容量已达到上限 {used}/{LIMIT_BYTES} bytes；不启动新作品下载。"
            )
        if used >= LIMIT_BYTES and stage_dir.is_dir():
            logging.warning(
                "共享容量已达到上限（%s/%s bytes）；当前作品已有暂存目录，只允许恢复现有文件，"
                "不再增加新的作品下载。",
                used, LIMIT_BYTES,
            )

        if dry_run:
            logging.info("DRY RUN：将下载 %s；此模式没有下载、评分、移除或修改音频标签。", source_ref)
            return True

        if phase in {"new", "downloaded"}:
            if stage_dir.exists():
                if not stage_dir.is_dir():
                    fail(f"暂存路径存在但不是目录：{stage_dir}。不会删除或覆盖。")
                if not (stage_dir / ".recover").is_file():
                    logging.warning(
                        "作品 %s 已有暂存目录但缺少 .recover；只尝试刷新元数据，不重新提交音频下载。",
                        source_ref,
                    )
                    ensure_recovery_manifest_with_retries(
                        asmr, source_ref, stage_dir, selected
                    )
                logging.info(
                    "发现已有暂存目录：%s；先识别原有 aria2 任务，已有任务继续等待，不创建重复下载。",
                    stage_dir,
                )
                wait_aria2_queue(rpc)
            else:
                # No staging directory means ASMRManager has not yet created its
                # recovery manifest or submitted audio tasks. Retry only this
                # initial metadata/download request, always with --no-replace.
                initial_ready = False
                initial_detail = ""
                for initial_attempt in range(1, DOWNLOAD_RESOURCE_PROBE_ATTEMPTS + 1):
                    p = run_cmd(
                        [asmr, "dl", "get", source_ref, "--force", "--no-replace"],
                        timeout=1800,
                        log_failure=False,
                    )
                    initial_detail = redact_sensitive_urls(
                        ((p.stdout or "") + "\n" + (p.stderr or "")).strip()
                    )
                    if stage_dir.is_dir() and (stage_dir / ".recover").is_file():
                        if p.returncode != 0:
                            logging.warning(
                                "ASMRManager 下载命令退出码为 %s，但已生成 .recover；"
                                "将核对并等待已提交的音轨任务，不重复提交整部作品。",
                                p.returncode,
                            )
                        initial_ready = True
                        break
                    if stage_dir.exists():
                        if not stage_dir.is_dir():
                            raise WorkSkippedForRun(
                                f"{source_ref} 初始请求创建的暂存路径不是目录；保留现场并跳过。"
                            )
                        logging.warning(
                            "作品 %s 已建立暂存目录但尚无 .recover；接下来只刷新元数据，不重复提交下载。",
                            source_ref,
                        )
                        ensure_recovery_manifest_with_retries(
                            asmr, source_ref, stage_dir, selected
                        )
                        initial_ready = True
                        break
                    if p.returncode == 0:
                        logging.warning(
                            "作品 %s 的初始下载命令退出码为 0，但没有生成暂存目录和 .recover；"
                            "按业务结果判定为未成功（第 %s/%s 次）。",
                            source_ref, initial_attempt, DOWNLOAD_RESOURCE_PROBE_ATTEMPTS,
                        )
                    else:
                        logging.warning(
                            "作品 %s 尚未取得作品/音轨资料（第 %s/%s 次）；%s 秒后重试。原因：%s",
                            source_ref, initial_attempt, DOWNLOAD_RESOURCE_PROBE_ATTEMPTS,
                            DOWNLOAD_RESOURCE_PROBE_INTERVAL_SECONDS, initial_detail[-800:],
                        )
                    if initial_attempt < DOWNLOAD_RESOURCE_PROBE_ATTEMPTS:
                        time.sleep(DOWNLOAD_RESOURCE_PROBE_INTERVAL_SECONDS)

                if not initial_ready:
                    raise WorkSkippedForRun(
                        f"{source_ref} 连续 {DOWNLOAD_RESOURCE_PROBE_ATTEMPTS} 次未能取得初始作品/音轨资料。"
                        "当前批次跳过；没有删除或替换任何文件，下次运行重新检测。"
                        f"最后命令输出：{initial_detail[-1500:]}",
                        attempts=DOWNLOAD_RESOURCE_PROBE_ATTEMPTS,
                    )
                wait_aria2_queue(rpc)

            # Refreshable .recover URLs are probed with aria2 dry-run; only an
            # available individual URL is submitted as a resumable real task.
            verify_with_recovery(asmr, source_ref, stage_dir, selected, rpc)
            rec["phase"] = "verified"
            rec["verified_at"] = int(time.time())
            rec.pop("download_skipped_at", None)
            rec.pop("download_skip_reason", None)
            rec.pop("download_skip_attempts", None)
            save_state(state)
            phase = "verified"

        if phase in {"verified", "tagging"}:
            if not stage_dir.is_dir():
                fail(f"状态为 {phase}，但临时目录不存在：{stage_dir}。停止。")
            rec["phase"] = "tagging"
            rec["title"] = title
            rec["artists"] = artists
            rec["genre"] = genre
            rec["comment_additions"] = comment_additions
            rec["circle_names"] = circle_names
            rec["composer"] = composer
            cover_path = download_original_cover(asmrone, work_id, stage_dir)
            prepared_paths = set(str(x) for x in rec.get("prepared_track_paths", []) if isinstance(x, str))
            deferred_rows = {
                str(row.get("path")): row
                for row in rec.get("deferred_conversion_tracks", [])
                if isinstance(row, dict) and row.get("path")
            }
            m4a_count = int(rec.get("prepared_m4a_count", 0) or 0)
            mp3_count = int(rec.get("prepared_mp3_count", 0) or 0)
            for track_number, track in enumerate(selected, start=1):
                rel = manager_sanitize_path(str(track.get("path", "")))
                if rel in prepared_paths or rel in deferred_rows:
                    continue
                output_candidate = (
                    stage_dir / rel
                    if (stage_dir / rel).suffix.casefold() in {".m4a", ".mp3"}
                    else (stage_dir / rel).with_suffix(".m4a")
                )
                output_existed_before = output_candidate.exists()
                try:
                    one_m4a, one_mp3 = apply_audio_metadata_and_cover(
                        stage_dir, [track], title, artists, genre, cover_path,
                        comment_additions, composer=composer,
                        track_number_offset=track_number, track_total=len(selected),
                    )
                    finalize_converted_sources(
                        stage_dir, [track], title, artists, genre, cover_path,
                        comment_additions, composer=composer,
                        track_number_offset=track_number, track_total=len(selected),
                        remove_cover=False,
                    )
                    prepared_paths.add(rel)
                    rec["prepared_track_paths"] = sorted(prepared_paths)
                    rec["prepared_m4a_count"] = m4a_count + one_m4a
                    rec["prepared_mp3_count"] = mp3_count + one_mp3
                    rec["deferred_conversion_tracks"] = [
                        row for path, row in deferred_rows.items() if path != rel
                    ]
                    logging.info(
                        "单曲转换及输出验证通过：%s（%s/%s）；已安全释放本曲转换源文件（若有）。",
                        rel, track_number, len(selected),
                    )
                except Exception as exc:
                    if (
                        not output_existed_before and output_candidate.is_file()
                        and not output_candidate.is_symlink()
                        and output_candidate != (stage_dir / rel)
                    ):
                        output_candidate.unlink()
                        logging.warning("已清理本次失败转换新生成但未通过最终验证的副本；原始源文件保留：%s", output_candidate)
                    row = deferred_rows.get(rel, {})
                    row.update({
                        "path": rel,
                        "track_number": track_number,
                        "track_total": len(selected),
                        "reason": str(exc)[-3000:],
                        "failed_at": int(time.time()),
                        "retry_attempted": False,
                    })
                    deferred_rows[rel] = row
                    rec["deferred_conversion_tracks"] = list(deferred_rows.values())
                    logging.warning(
                        "单曲转换/输出验证失败，保留原件并延后重试；本作品其他曲目继续：%s；原因：%s",
                        rel, str(exc)[-1200:],
                    )
                save_state(state)
                m4a_count = int(rec.get("prepared_m4a_count", m4a_count) or 0)
                mp3_count = int(rec.get("prepared_mp3_count", mp3_count) or 0)

            cover_path.unlink(missing_ok=True)
            rec["cover_embedded"] = True
            rec["source_tracks_converted_to_m4a"] = m4a_count
            rec["mp3_tagged_id3v23"] = mp3_count
            rec["phase"] = "converted"
            save_state(state)
            phase = "converted"

        if phase == "converted":
            cover_path = stage_dir / ".asmrone-main-cover.jpg"
            if "prepared_track_paths" not in rec:
                # Backward compatibility with work folders prepared by an older release.
                m4a_count, mp3_count = finalize_converted_sources(
                    stage_dir, selected, title, artists, genre, cover_path,
                    comment_additions, composer=composer,
                )
            else:
                # Each successful track has already passed full output validation;
                # failed source files remain untouched for the post-upload retry.
                cover_path.unlink(missing_ok=True)
                m4a_count = int(rec.get("prepared_m4a_count", 0) or 0)
                mp3_count = int(rec.get("prepared_mp3_count", 0) or 0)
            rec["phase"] = "tagged"
            rec["final_m4a_count"] = m4a_count
            rec["final_mp3_count"] = mp3_count
            save_state(state)
            phase = "tagged"

        if phase == "tagged":
            if final_dir.exists():
                fail(f"准备原子移入时发现目标目录已存在：{final_dir}。停止。")
            target.mkdir(parents=True, exist_ok=True)
            staging.mkdir(parents=True, exist_ok=True)
            if os.stat(target).st_dev != os.stat(staging).st_dev:
                fail("临时目录与正式目录不在同一文件系统，无法保证整目录原子移动。")
            expected_final_files = []
            for track in selected:
                rel = manager_sanitize_path(str(track.get("path", "")))
                source_path = stage_dir / rel
                candidate = source_path if source_path.suffix.lower() in {".m4a", ".mp3"} else source_path.with_suffix(".m4a")
                if candidate.is_file() and candidate.suffix.lower() in {".m4a", ".mp3"}:
                    expected_final_files.append(candidate.relative_to(stage_dir).as_posix())
            atomic_write_json(
                stage_dir / ".asmr-marked-commit.json",
                {
                    "work_id": work_id,
                    "source_ref": source_ref,
                    "expected_audio_files": sorted(expected_final_files),
                    "prepared_at": int(time.time()),
                },
            )
            staged_size = directory_bytes(stage_dir)
            try:
                stage_dir.resolve(strict=False).relative_to(target.resolve(strict=False))
            except ValueError:
                fail(
                    f"暂存目录不在正式目录共享容量范围内，拒绝移动：{stage_dir} -> {final_dir}"
                )
            used_now = total_target_bytes(target)
            logging.info(
                "作品 %s 从暂存区移入正式区；共享占用移动前=%s/%s bytes，目录树内移动不会增加总占用。",
                source_ref, used_now, LIMIT_BYTES,
            )
            os.rename(stage_dir, final_dir)
            rec["phase"] = "stored"
            rec["stored_bytes"] = staged_size
            rec["stored_at"] = int(time.time())
            save_state(state)
            (final_dir / ".asmr-marked-commit.json").unlink(missing_ok=True)
            logging.info("整部作品已原子移入正式目录：%s（%s bytes）", final_dir, staged_size)
            phase = "stored"

    if phase == "stored":
        current_work, _ = fetch_work(asmrone, work_id)
        before_progress = get_key(current_work, "progress")
        before_rating = get_key(current_work, "user_rating", "userRating")
        rate_cloud_star_only(asmrone, username, api_base, work_id, before_progress, before_rating)
        rec["phase"] = "rated"
        rec["rated_at"] = int(time.time())
        save_state(state)
        phase = "rated"

    if phase == "rated":
        current_after_rating = fetch_work(asmrone, work_id)[0]
        confirmed_rating = get_key(current_after_rating, "user_rating", "userRating")
        mark_one_as_listened(
            api_base,
            read_bearer_token(username, api_base),
            work_id,
            expected_rating=confirmed_rating if isinstance(confirmed_rating, int) else None,
        )
        if keep_marked:
            logging.info(
                "云端评分与 listened（已听过）状态均已确认；按批次流程暂时保留作品 %s 在 Marked，"
                "待 Apple Music 确认 Uploaded/Matched 且本地下载释放后，才会移除该作品。",
                source_ref,
            )
            return True
        # This is a per-work membership removal, not playlist deletion.
        remove_work_from_marked(asmrone, work_id, rec)
        save_state(state)
        logging.info("完成：%s 已下载、校验、评分并标记为已听，且已核验从 Marked 移除；本地文件保留。", source_ref)
    return True


def acquire_run_lock():
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    handle = LOCK_FILE.open("a+", encoding="utf-8")
    try:
        fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        handle.close()
        fail("检测到另一个 ASMR 自动化任务正在运行；本次不启动，避免重复下载或评分。")
    handle.seek(0)
    handle.truncate()
    handle.write(str(os.getpid()))
    handle.flush()
    return handle


def get_id3_text(tags: Any, frame_id: str) -> list[str]:
    frame = tags.get(frame_id) if tags else None
    if frame is None:
        return []
    values = getattr(frame, "text", [])
    return [str(v) for v in values if str(v)]


def pcm_hash(ffmpeg: str, source: Path) -> str:
    cmd = [ffmpeg, "-nostdin", "-hide_banner", "-loglevel", "error", "-i", str(source),
           "-map", "0:a:0", "-vn", "-sn", "-dn", "-acodec", "pcm_s32le", "-f", "s32le", "pipe:1"]
    p = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
    import hashlib
    h = hashlib.sha256()
    assert p.stdout is not None
    while True:
        block = p.stdout.read(1024 * 1024)
        if not block:
            break
        h.update(block)
    p.stdout.close()
    rc = p.wait(timeout=3600)
    if rc != 0:
        raise RuntimeError(f"ffmpeg PCM decode failed for {source}")
    return h.hexdigest()


def ffprobe_info(ffprobe: str, path: Path) -> dict[str, Any]:
    p = subprocess.run([ffprobe, "-v", "error", "-select_streams", "a:0", "-show_entries",
                        "stream=codec_name,sample_rate,channels", "-of", "json", str(path)],
                       text=True, capture_output=True, timeout=180)
    if p.returncode != 0:
        raise RuntimeError(f"ffprobe failed for {path}: {p.stderr[-2000:]}")
    streams = json.loads(p.stdout).get("streams", [])
    if not streams:
        raise RuntimeError(f"No audio stream in {path}")
    return streams[0]


def convert_legacy_wavs(state: dict[str, Any]) -> None:
    # Raw tracks owned by the current trackwise pipeline are not legacy import files.
    # They must pass the per-track online hash, metadata, conversion and upload gates.
    managed_trackwise_sources: set[str] = set()
    active_phases = {
        "new", "downloading", "downloaded", "verified", "tagging",
        "converted", "tagged", "trackwise",
    }
    for record in state.get("works", {}).values():
        if not isinstance(record, dict) or str(record.get("phase") or "") not in active_phases:
            continue
        source_ref = str(record.get("source_ref") or "")
        if not re.fullmatch(r"(?:RJ|VJ|BJ)\d{6,}", source_ref, flags=re.IGNORECASE):
            continue
        work_dir = TARGET_EXPECTED / source_ref
        for path in _managed_audio_files(work_dir):
            managed_trackwise_sources.add(str(path.resolve(strict=False)))
        for relative in record.get("trackwise_selected_paths", []):
            safe_relative = manager_sanitize_path(str(relative))
            if safe_relative:
                managed_trackwise_sources.add(
                    str((work_dir / safe_relative).resolve(strict=False))
                )

    wavs = sorted(
        p for p in TARGET_EXPECTED.rglob("*")
        if p.is_file()
        and p.suffix.lower() in {".wav", ".wave"}
        and not is_per_work_staging_path(p, TARGET_EXPECTED)
        and str(p.resolve(strict=False)) not in managed_trackwise_sources
    )
    if not wavs:
        return
    logging.warning("发现 %s 条旧版 WAV；先转换为 Apple Music 兼容 M4A，再批量导入。", len(wavs))
    try:
        from mutagen.wave import WAVE
        from mutagen.mp4 import MP4, MP4Cover
    except Exception as exc:
        raise RuntimeError(f"Mutagen 无法读取旧 WAV 标签或写入 M4A：{exc}")
    ffmpeg = shutil.which("ffmpeg")
    ffprobe = shutil.which("ffprobe")
    if not ffmpeg or not ffprobe:
        raise RuntimeError("Legacy WAV migration requires ffmpeg and ffprobe")

    groups: dict[Path, list[Path]] = {}
    for src in wavs:
        rel = src.relative_to(TARGET_EXPECTED)
        if not rel.parts:
            raise RuntimeError(f"A WAV must be inside a work folder: {src}")
        work_dir = TARGET_EXPECTED / rel.parts[0]
        groups.setdefault(work_dir, []).append(src)

    state_works = state.get("works", {})
    staging_tmp_by_work: dict[Path, Path] = {}
    temp_by_destination: dict[Path, Path] = {}
    prepared: list[tuple[Path, Path, Path]] = []  # source, temp output, destination

    try:
        for work_dir, work_wavs in groups.items():
            stage_dir = work_dir / ".asmr-staging"
            if stage_dir.is_symlink() or (stage_dir.exists() and not stage_dir.is_dir()):
                raise RuntimeError(f"RJ 临时转换目录不是普通目录：{stage_dir}")
            stage_dir.mkdir(parents=True, exist_ok=True)
            staging_tmp = stage_dir / ".legacy-wav-migration"
            if staging_tmp.is_symlink() or staging_tmp.exists():
                raise RuntimeError(
                    f"该 RJ 已有未完成的 WAV 转换临时目录；保留现场并暂停：{staging_tmp}"
                )
            staging_tmp.mkdir(parents=True, exist_ok=False)
            staging_tmp_by_work[work_dir] = staging_tmp
            ref = work_dir.name
            match = re.search(r"(\d+)$", ref)
            work_key = match.group(1) if match else ""
            rec = state_works.get(work_key, {})
            album_fallback = str(rec.get("title") or "").strip()
            artists_fallback = rec.get("artists") if isinstance(rec.get("artists"), list) else []
            genre_fallback = str(rec.get("genre") or "").strip()
            composer_fallback = composer_tag_text(rec.get("circle_names", []))

            track_rows = []
            common_cover: bytes | None = None
            def natural_key(value: str) -> list[tuple[int, Any]]:
                return [(0, int(part)) if part.isdigit() else (1, part.casefold())
                        for part in re.split(r"(\d+)", value)]

            for src in sorted(work_wavs, key=lambda p: natural_key(p.name)):
                audio = WAVE(src)
                tags = audio.tags
                title_vals = get_id3_text(tags, "TIT2")
                album_vals = get_id3_text(tags, "TALB")
                artist_vals = get_id3_text(tags, "TPE1")
                genre_vals = get_id3_text(tags, "TCON")
                track_vals = get_id3_text(tags, "TRCK")
                title = title_vals[0] if title_vals else re.sub(r"^\d+[._ -]*", "", src.stem)
                album = album_vals[0] if album_vals else album_fallback
                artists = artist_vals or [str(x) for x in artists_fallback if str(x)]
                genre = genre_vals[0] if genre_vals else genre_fallback
                if not album or not genre or genre not in {"啊asmr", "啊asmr18"}:
                    raise RuntimeError(f"Old WAV metadata insufficient or invalid for {src}: album={album!r}, genre={genre!r}")
                if not artists:
                    raise RuntimeError(f"Old WAV has no artist/voice actor metadata and state has no fallback: {src}")
                apic_list = tags.getall("APIC") if tags else []
                cover = apic_list[0].data if apic_list else None
                if cover:
                    if not cover.startswith(b"\xff\xd8\xff"):
                        raise RuntimeError(f"Old WAV cover is not a JPEG: {src}")
                    if common_cover is None:
                        common_cover = cover
                    elif common_cover != cover:
                        raise RuntimeError(f"Old WAV tracks in {work_dir} contain different covers; refusing migration")
                number = None
                if track_vals:
                    try:
                        number = int(track_vals[0].split("/", 1)[0])
                    except ValueError:
                        pass
                track_rows.append({"source": src, "title": title, "album": album,
                                   "artists": artists, "genre": genre, "number": number,
                                   "composer": composer_fallback})
            if common_cover is None:
                raise RuntimeError(f"No embedded JPEG cover found in legacy WAV work {work_dir}")

            if len({row["album"] for row in track_rows}) != 1 or len({row["genre"] for row in track_rows}) != 1:
                raise RuntimeError(f"Legacy WAV metadata is inconsistent within {work_dir}")
            if len({tuple(row["artists"]) for row in track_rows}) != 1:
                raise RuntimeError(f"Legacy WAV artist metadata is inconsistent within {work_dir}")

            total = len(track_rows)
            for index, row in enumerate(track_rows, start=1):
                source = row["source"]
                destination = source.with_suffix(".m4a")
                if destination.exists():
                    raise RuntimeError(f"Legacy WAV conversion destination already exists: {destination}")
                relative = source.relative_to(work_dir).with_suffix(".m4a")
                temp = staging_tmp / relative
                temp.parent.mkdir(parents=True, exist_ok=True)

                source_info = ffprobe_info(ffprobe, source)
                if not str(source_info.get("codec_name", "")).startswith("pcm_"):
                    raise RuntimeError(f"Legacy WAV is not PCM: {source} ({source_info})")
                source_hash = pcm_hash(ffmpeg, source)

                def encode(codec_args: list[str], label: str) -> None:
                    temp.unlink(missing_ok=True)
                    cmd = [ffmpeg, "-nostdin", "-hide_banner", "-loglevel", "error", "-y", "-i", str(source),
                           "-map", "0:a:0", "-vn", "-sn", "-dn", "-map_metadata", "-1", *codec_args,
                           "-movflags", "+faststart", str(temp)]
                    p = subprocess.run(cmd, text=True, capture_output=True, timeout=3600)
                    if p.returncode != 0 or not temp.is_file() or temp.stat().st_size < 100:
                        raise RuntimeError(f"Legacy WAV conversion to {label} failed for {source}: {p.stderr[-1500:]}")

                encode(["-c:a", "alac"], "ALAC")
                out_info = ffprobe_info(ffprobe, temp)
                if out_info.get("codec_name") != "alac":
                    raise RuntimeError(f"Legacy conversion did not produce ALAC: {temp}")
                if (str(out_info.get("sample_rate")) != str(source_info.get("sample_rate"))
                        or int(out_info.get("channels", 0)) != int(source_info.get("channels", 0))):
                    raise RuntimeError(f"Legacy ALAC stream parameters changed: {source}")
                out_hash = pcm_hash(ffmpeg, temp)
                if source_hash != out_hash:
                    raise RuntimeError(f"Legacy ALAC PCM hash mismatch: {source}")
                if temp.stat().st_size + len(common_cover) + 65536 > APPLE_SYNC_FILE_LIMIT_BYTES:
                    logging.warning("旧 WAV 转 ALAC 超过安全文件大小，回退 AAC 256 kbps：%s", source)
                    encode(["-c:a", "aac", "-b:a", "256k"], "AAC 256 kbps")
                    out_info = ffprobe_info(ffprobe, temp)
                    if out_info.get("codec_name") != "aac":
                        raise RuntimeError(f"Legacy AAC fallback did not produce AAC: {temp}")
                    if (str(out_info.get("sample_rate")) != str(source_info.get("sample_rate"))
                            or int(out_info.get("channels", 0)) != int(source_info.get("channels", 0))):
                        raise RuntimeError(f"Legacy AAC stream parameters changed: {source}")

                mp4 = MP4(temp)
                if mp4.tags is None:
                    mp4.add_tags()
                mp4.tags["©nam"] = [row["title"]]
                mp4.tags["©alb"] = [row["album"]]
                artist_value = artist_tag_text(row["artists"])
                mp4.tags["©ART"] = [artist_value]
                mp4.tags["aART"] = [artist_value]
                mp4.tags["©gen"] = [row["genre"]]
                if row["composer"]:
                    mp4.tags["©wrt"] = [row["composer"]]
                mp4.tags["covr"] = [MP4Cover(common_cover, imageformat=MP4Cover.FORMAT_JPEG)]
                number = row["number"] or index
                mp4.tags["trkn"] = [(number, total)]
                mp4.tags["disk"] = [(1, 1)]
                mp4.save()
                check = MP4(temp)
                tags_check = check.tags or {}
                for key, expected in {"©nam": row["title"], "©alb": row["album"], "©gen": row["genre"]}.items():
                    vals = tags_check.get(key, [])
                    if not vals or str(vals[0]) != expected:
                        raise RuntimeError(f"Legacy M4A tag verification failed: {temp} {key}")
                if [str(x) for x in tags_check.get("©ART", [])] != [artist_tag_text(row["artists"])]:
                    raise RuntimeError(f"Legacy M4A artist tag verification failed: {temp}")
                if row["composer"] and [str(x) for x in tags_check.get("©wrt", [])] != [row["composer"]]:
                    raise RuntimeError(f"Legacy M4A composer tag verification failed: {temp}")
                if not tags_check.get("covr") or not tags_check.get("trkn"):
                    raise RuntimeError(f"Legacy M4A cover/track-number verification failed: {temp}")
                if temp.stat().st_size > APPLE_SYNC_FILE_LIMIT_BYTES:
                    raise RuntimeError(f"Legacy M4A still exceeds 190 MB after fallback: {temp}")
                if out_info.get("codec_name") == "alac" and pcm_hash(ffmpeg, temp) != source_hash:
                    raise RuntimeError(f"Legacy M4A changed lossless PCM after metadata writing: {temp}")
                prepared.append((source, temp, destination))
                temp_by_destination[destination] = temp
                logging.info("旧 WAV 已准备为 M4A：%s（%s）", source, out_info.get("codec_name"))

        current_bytes = total_target_bytes(TARGET_EXPECTED)
        old_bytes = sum(src.stat().st_size for src, _, _ in prepared)
        new_bytes = sum(tmp.stat().st_size for _, tmp, _ in prepared)
        if current_bytes - old_bytes > LIMIT_BYTES:
            raise RuntimeError(
                f"旧 WAV 转换后的共享占用将超过容量上限 {LIMIT_BYTES} bytes；未替换任何原始 WAV。"
            )
        free = shutil.disk_usage(TARGET_EXPECTED).free
        if free < MIN_FREE_DISK_BYTES:
            raise RuntimeError(
                f"物理磁盘剩余空间低于安全保留值：{free}/{MIN_FREE_DISK_BYTES} bytes；未替换任何原始 WAV。"
            )

        # Keep old WAVs in a separate archive; only switch target to M4A after all outputs validate.
        moved_originals: list[tuple[Path, Path]] = []
        moved_outputs: list[Path] = []
        try:
            for source, _, _ in prepared:
                backup = ORIGINAL_WAV_ARCHIVE / source.relative_to(TARGET_EXPECTED)
                backup.parent.mkdir(parents=True, exist_ok=True)
                if backup.exists():
                    raise RuntimeError(f"Original WAV archive collision: {backup}")
                os.replace(source, backup)
                moved_originals.append((source, backup))
            for _, temp, destination in prepared:
                destination.parent.mkdir(parents=True, exist_ok=True)
                os.replace(temp, destination)
                moved_outputs.append(destination)
        except Exception:
            for output in reversed(moved_outputs):
                # The validated conversion remains in staging on rollback.
                rollback_temp = temp_by_destination[output]
                rollback_temp.parent.mkdir(parents=True, exist_ok=True)
                if output.exists():
                    os.replace(output, rollback_temp)
            for original, backup in reversed(moved_originals):
                original.parent.mkdir(parents=True, exist_ok=True)
                if backup.exists():
                    os.replace(backup, original)
            raise
        for staging_tmp in staging_tmp_by_work.values():
            shutil.rmtree(staging_tmp)
            try:
                staging_tmp.parent.rmdir()
            except OSError:
                pass
        logging.info("旧 WAV 已转换为 Apple Music 兼容 M4A；原始 WAV 保存在：%s", ORIGINAL_WAV_ARCHIVE)
    except Exception:
        # Do not clean a failed migration workdir: it is evidence for safe recovery.
        raise


# ---------- Apple Music batch import / cloud-sync / local download release ----------

def atomic_write_json(path: Path, data: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(tmp, path)
    path.chmod(0o600)


def music_manifest(state: dict[str, Any]) -> dict[str, Any]:
    data = state.setdefault("music_files", {})
    if not isinstance(data, dict):
        fail("状态文件中的 music_files 结构异常，停止以避免重复导入。")
    return data


def work_root_and_ref_for_path(path: Path) -> tuple[Path, str]:
    resolved = path.resolve(strict=False)
    for root in (TARGET_EXPECTED, DOWNLOADS_EXPECTED):
        resolved_root = root.resolve(strict=False)
        try:
            relative = resolved.relative_to(resolved_root)
        except ValueError:
            continue
        if len(relative.parts) < 2:
            break
        work_ref = relative.parts[0]
        if not re.fullmatch(r"(?:RJ|VJ|BJ)\d{6,}", work_ref, flags=re.IGNORECASE):
            break
        return resolved_root, work_ref
    fail(f"待导入文件不在受管理的作品目录内：{path}")


def work_ref_for_path(path: Path) -> str:
    return work_root_and_ref_for_path(path)[1]


def list_local_audio_files(
    manifest: dict[str, Any] | None = None,
    state: dict[str, Any] | None = None,
) -> list[Path]:
    excluded: set[str] = set()
    for path_text, record in (manifest or {}).items():
        if isinstance(record, dict) and (
            record.get("deferred_import_failure")
            or record.get("deferred_conversion_source")
            or record.get("manual_review_required")
            or record.get("user_excluded_from_music")
        ):
            excluded.add(str(Path(path_text).resolve(strict=False)))
    for work_record in (state or {}).get("works", {}).values():
        if not isinstance(work_record, dict):
            continue
        source_ref = str(work_record.get("source_ref") or "")
        if not re.fullmatch(r"(?:RJ|VJ|BJ)\d{6,}", source_ref, flags=re.IGNORECASE):
            continue

        # The original download can itself be M4A/MP3. Do not let the global
        # formal-directory importer bypass the active per-track validation gate.
        if str(work_record.get("phase") or "") == "trackwise":
            track_rows = work_record.get("trackwise_tracks", {})
            track_rows = track_rows if isinstance(track_rows, dict) else {}
            for relative in work_record.get("trackwise_selected_paths", []):
                safe_relative = manager_sanitize_path(str(relative))
                if not safe_relative:
                    continue
                raw_source = TARGET_EXPECTED / source_ref / safe_relative
                row = track_rows.get(safe_relative, {})
                row = row if isinstance(row, dict) else {}
                if (
                    raw_source.suffix.casefold() in {".m4a", ".mp3"}
                    and not row.get("prepared")
                    and not row.get("ready_for_upload")
                    and not row.get("completed")
                ):
                    excluded.add(str(raw_source.resolve(strict=False)))

        for row in work_record.get("deferred_conversion_tracks", []):
            if isinstance(row, dict) and row.get("path"):
                deferred_source = TARGET_EXPECTED / source_ref / str(row["path"])
                excluded.add(str(deferred_source.resolve(strict=False)))
                if deferred_source.suffix.casefold() not in {".m4a", ".mp3"}:
                    excluded.add(str(deferred_source.with_suffix(".m4a").resolve(strict=False)))
    files = sorted(
        p for p in TARGET_EXPECTED.rglob("*")
        if p.is_file()
        and not p.is_symlink()
        and p.suffix.lower() in {".m4a", ".mp3"}
        and not is_per_work_staging_path(p, TARGET_EXPECTED)
        and str(p.resolve(strict=False)) not in excluded
    )
    for p in files:
        if p.stat().st_size <= 0:
            fail(f"发现空音频文件，禁止导入：{p}")
        if p.stat().st_size > APPLE_SYNC_FILE_LIMIT_BYTES:
            fail(f"发现超过单文件云端安全容量的音频：{p} ({p.stat().st_size} bytes)")
    return files


def run_osascript(script: str, list_lines: list[str], label: str, timeout: int = 600) -> str:
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    stamp = f"{os.getpid()}-{time.time_ns()}"
    script_path = STATE_DIR / f".music-{stamp}.applescript"
    input_path = STATE_DIR / f".music-{stamp}.txt"
    script_path.write_text(script, encoding="utf-8")
    input_path.write_text("\n".join(list_lines) + ("\n" if list_lines else ""), encoding="utf-8")
    script_path.chmod(0o600)
    input_path.chmod(0o600)
    try:
        p = subprocess.run(
            ["/usr/bin/osascript", str(script_path), str(input_path)],
            text=True, capture_output=True, timeout=timeout, env=os.environ.copy(),
        )
        if p.returncode != 0:
            raise RuntimeError(f"{label} 失败（退出码 {p.returncode}）：{(p.stdout + chr(10) + p.stderr)[-4000:]}")
        return p.stdout.strip()
    finally:
        script_path.unlink(missing_ok=True)
        input_path.unlink(missing_ok=True)


IMPORT_APPLESCRIPT = r'''
on run argv
    set inputFile to POSIX file (item 1 of argv)
    set rawText to read inputFile as «class utf8»
    set onePath to rawText
    if onePath ends with linefeed then set onePath to text 1 thru -2 of onePath
    if onePath is "" then error "Empty Apple Music import path"
    set thisAlias to (POSIX file onePath) as alias
    set trackFound to false
    tell application "Music"
        set candidateTracks to (every file track of library playlist 1 whose location is thisAlias)
        set existingTracks to {}
        set unverifiedLocationCount to 0
        repeat with candidateRef in candidateTracks
            try
                set candidateLocation to location of candidateRef
                if candidateLocation is missing value then
                    set unverifiedLocationCount to unverifiedLocationCount + 1
                else
                    set candidatePath to POSIX path of candidateLocation
                    if candidatePath is onePath then set end of existingTracks to contents of candidateRef
                end if
            on error
                set unverifiedLocationCount to unverifiedLocationCount + 1
            end try
        end repeat
        if unverifiedLocationCount > 0 then
            error "Music returned candidate tracks whose actual file locations could not be verified; refusing to reuse a persistent ID: " & onePath
        end if
        if (count of existingTracks) > 1 then error "Multiple Music tracks have the exact source path: " & onePath
        if (count of existingTracks) is 1 then
            set thisTrack to item 1 of existingTracks
            set trackFound to true
        else
            add thisAlias to library playlist 1
            -- Music may acknowledge add before its library query can see the new
            -- file-track. Poll for up to 20 seconds instead of failing after 1 second.
            repeat with verifyAttempt from 1 to 40
                set candidateAddedTracks to (every file track of library playlist 1 whose location is thisAlias)
                set addedTracks to {}
                set unverifiedAddedLocationCount to 0
                repeat with candidateRef in candidateAddedTracks
                    try
                        set candidateLocation to location of candidateRef
                        if candidateLocation is missing value then
                            set unverifiedAddedLocationCount to unverifiedAddedLocationCount + 1
                        else
                            set candidatePath to POSIX path of candidateLocation
                            if candidatePath is onePath then set end of addedTracks to contents of candidateRef
                        end if
                    on error
                        set unverifiedAddedLocationCount to unverifiedAddedLocationCount + 1
                    end try
                end repeat
                if unverifiedAddedLocationCount > 0 then
                    error "Music returned an imported-track candidate whose actual file location could not be verified: " & onePath
                end if
                if (count of addedTracks) > 1 then error "Multiple Music tracks have the exact source path: " & onePath
                if (count of addedTracks) is 1 then
                    set thisTrack to item 1 of addedTracks
                    set trackFound to true
                    exit repeat
                end if
                delay 0.5
            end repeat
        end if
        if trackFound is false then error "Music did not expose exactly one track at the original path after 20 seconds: " & onePath

        -- A persistent ID may only be recorded after Music returns the exact
        -- original file location. An unreadable location is not proof of identity.
        try
            set actualLocation to location of thisTrack
            if actualLocation is missing value then error "Music returned no local file location"
            set actualLocationPath to POSIX path of actualLocation
        on error errMsg number errNum
            error "Music could not verify the selected track's actual file location; refusing to bind its persistent ID for " & onePath & ". Details: " & errMsg number errNum
        end try
        if actualLocationPath is not onePath then
            error "Music returned a different track location; refusing to bind its persistent ID. Expected: " & onePath & "; actual: " & actualLocationPath
        end if
        set pidValue to persistent ID of thisTrack as text
        try
            set statusValue to cloud status of thisTrack as text
        on error
            set statusValue to "unknown"
        end try
    end tell
    return onePath & (ASCII character 9) & pidValue & (ASCII character 9) & statusValue
end run
'''

SHARED_TRACK_MATCH_APPLESCRIPT = r'''
on run argv
    set inputFile to POSIX file (item 1 of argv)
    set rawText to read inputFile as «class utf8»
    if rawText ends with linefeed then set rawText to text 1 thru -2 of rawText
    set oldDelimiters to AppleScript's text item delimiters
    set AppleScript's text item delimiters to tab
    set fields to text items of rawText
    set AppleScript's text item delimiters to oldDelimiters
    if (count of fields) is not 4 then error "Invalid shared-track duplicate-check identity"

    set expectedTitle to item 1 of fields
    set expectedAlbum to item 2 of fields
    set expectedArtist to item 3 of fields
    set expectedDuration to item 4 of fields as real
    set outputRows to {}

    tell application "Music"
        -- Search every library track class. A cloud-only shared track has no
        -- source-file location and is invisible to "every file track".
        set candidates to every track of library playlist 1 whose name is expectedTitle and album is expectedAlbum
        repeat with candidateRef in candidates
            set thisTrack to contents of candidateRef
            try
                set classText to (class of thisTrack) as text
                if classText is "shared track" then
                    set candidateArtist to ""
                    set candidateDuration to 0
                    set identityStatus to "matched"
                    try
                        set candidateArtist to artist of thisTrack as text
                        set candidateDuration to duration of thisTrack as real
                    on error
                        set identityStatus to "identity-unreadable"
                    end try

                    set includeCandidate to false
                    if identityStatus is "identity-unreadable" then
                        -- Title+album already matched; unreadable remaining identity
                        -- is a reason to stop safely, not to assume no duplicate.
                        set includeCandidate to true
                    else if candidateArtist is expectedArtist then
                        set durationDelta to candidateDuration - expectedDuration
                        if durationDelta < 0 then set durationDelta to 0 - durationDelta
                        if durationDelta is less than or equal to 1 then set includeCandidate to true
                    end if

                    if includeCandidate then
                        set pidText to ""
                        set cloudText to "unknown"
                        try
                            set pidText to persistent ID of thisTrack as text
                        end try
                        try
                            set cloudText to cloud status of thisTrack as text
                        on error errMsg
                            set cloudText to "read-error:" & errMsg
                        end try
                        set durationText to candidateDuration as text
                        set safeFields to {pidText, cloudText, classText, candidateArtist, durationText, identityStatus}
                        set AppleScript's text item delimiters to tab
                        set end of outputRows to safeFields as text
                        set AppleScript's text item delimiters to oldDelimiters
                    end if
                end if
            end try
        end repeat
    end tell

    set AppleScript's text item delimiters to linefeed
    set outputText to outputRows as text
    set AppleScript's text item delimiters to oldDelimiters
    return outputText
end run
'''


STATUS_APPLESCRIPT = r'''
on run argv
    set inputFile to POSIX file (item 1 of argv)
    set rawText to read inputFile as «class utf8»
    set oldDelimiters to AppleScript's text item delimiters
    set AppleScript's text item delimiters to linefeed
    set idRows to text items of rawText
    set AppleScript's text item delimiters to oldDelimiters
    set outputRows to {}
    tell application "Music"
        repeat with idRef in idRows
            set pidValue to contents of idRef
            if pidValue is not "" then
                -- Search all library track classes, not only file tracks. A library
                -- entry can change representation after Music cloud processing.
                -- A single missing/ambiguous PID must not abort the other IDs.
                set matches to (every track of library playlist 1 whose persistent ID is pidValue)
                set matchCount to count of matches
                if matchCount is 0 then
                    set statusValue to "not-found"
                else if matchCount is not 1 then
                    set statusValue to "ambiguous:" & (matchCount as text)
                else
                    set thisTrack to item 1 of matches
                    try
                        set statusValue to cloud status of thisTrack as text
                    on error errMsg
                        set AppleScript's text item delimiters to {return, linefeed, tab}
                        set errParts to text items of errMsg
                        set AppleScript's text item delimiters to " "
                        set safeErrMsg to errParts as text
                        set AppleScript's text item delimiters to oldDelimiters
                        set statusValue to "read-error:" & safeErrMsg
                    end try
                end if
                set end of outputRows to pidValue & (ASCII character 9) & statusValue
            end if
        end repeat
    end tell
    set AppleScript's text item delimiters to linefeed
    set outputText to outputRows as text
    set AppleScript's text item delimiters to oldDelimiters
    return outputText
end run
'''


LEGACY_ALBUM_TRACKS_APPLESCRIPT = r'''
on run argv
    set inputFile to POSIX file (item 1 of argv)
    set rawText to read inputFile as «class utf8»
    if rawText ends with linefeed then set rawText to text 1 thru -2 of rawText
    set oldDelimiters to AppleScript's text item delimiters
    set AppleScript's text item delimiters to tab
    set fields to text items of rawText
    set AppleScript's text item delimiters to oldDelimiters
    if (count of fields) < 3 then error "Invalid legacy Apple Music reconciliation request"

    set albumName to item 1 of fields
    set expectedArtist to item 2 of fields
    set expectedNames to items 3 thru -1 of fields
    set outputRows to {}

    tell application "Music"
        set albumTracks to every track of library playlist 1 whose album is albumName
        repeat with trackRef in albumTracks
            set thisTrack to contents of trackRef
            try
                set trackName to name of thisTrack as text
                set trackArtist to artist of thisTrack as text
                if trackName is in expectedNames and trackArtist is expectedArtist then
                    set pidValue to persistent ID of thisTrack as text
                    set cloudValue to "read-error"
                    set classValue to "unknown"
                    try
                        set cloudValue to cloud status of thisTrack as text
                    end try
                    try
                        set classValue to class of thisTrack as text
                    end try
                    set end of outputRows to trackName & (ASCII character 9) & pidValue & (ASCII character 9) & cloudValue & (ASCII character 9) & classValue & (ASCII character 9) & trackArtist
                end if
            end try
        end repeat
    end tell

    set AppleScript's text item delimiters to linefeed
    set outputText to outputRows as text
    set AppleScript's text item delimiters to oldDelimiters
    return outputText
end run
'''

REMOVE_MUSIC_TRACK_APPLESCRIPT = r'''
on run argv
    set inputFile to POSIX file (item 1 of argv)
    set rawText to read inputFile as «class utf8»
    set oldDelimiters to AppleScript's text item delimiters
    set AppleScript's text item delimiters to tab
    set fields to text items of rawText
    set AppleScript's text item delimiters to oldDelimiters
    if (count of fields) is not 2 then error "Invalid Music deletion request"
    set onePath to item 1 of fields
    set pidValue to item 2 of fields
    -- run_osascript() terminates its input record with linefeed; remove that
    -- record terminator so this value compares byte-for-byte with Music's PID.
    repeat while (pidValue ends with linefeed) or (pidValue ends with return)
        set pidValue to text 1 thru -2 of pidValue
    end repeat
    if onePath is "" or pidValue is "" then error "Empty Music deletion identity"
    tell application "Music"
        -- Verify both identifiers without coercing Music's location property to POSIX text.
        -- The location-is-alias predicate is also used by LOCATION_STATUS_APPLESCRIPT.
        set targetTracks to (every track of library playlist 1 whose persistent ID is pidValue)
        if (count of targetTracks) is 0 then
            return pidValue & (ASCII character 9) & "not-found"
        end if
        if (count of targetTracks) is not 1 then
            error "Persistent ID is not unique across Music track classes; refusing to delete: " & pidValue
        end if

        set thisTrack to item 1 of targetTracks
        set trackClass to (class of thisTrack) as text
        if trackClass is not "file track" then
            error "Persistent ID resolves to a non-file Music track (" & trackClass & "); refusing to delete: " & pidValue
        end if
        try
            set trackLocation to location of thisTrack
            if trackLocation is missing value then error "Music returned no local file location"
            set actualPath to POSIX path of trackLocation
        on error errMsg
            error "Cannot verify the actual file location for Persistent ID " & pidValue & "; refusing to delete. Details: " & errMsg
        end try
        if actualPath is not onePath then
            error "Persistent ID points to a different local file; refusing to delete: expected " & onePath & ", found " & actualPath
        end if
        set matchedPID to persistent ID of thisTrack
        if matchedPID is not pidValue then
            error "Music source path belongs to a different persistent ID; refusing to delete: expected " & pidValue & ", found " & matchedPID
        end if
        delete thisTrack
        repeat with verifyAttempt from 1 to 20
            set remainingTracks to (every track of library playlist 1 whose persistent ID is pidValue)
            if (count of remainingTracks) is 0 then
                return pidValue & (ASCII character 9) & "deleted"
            end if
            delay 0.5
        end repeat
        error "Music did not remove the exact persistent ID after 10 seconds: " & pidValue
    end tell
end run
'''


LOCATION_STATUS_APPLESCRIPT = r'''
on run argv
    set inputFile to POSIX file (item 1 of argv)
    set rawText to read inputFile as «class utf8»
    set oldDelimiters to AppleScript's text item delimiters
    set AppleScript's text item delimiters to linefeed
    set pathRows to text items of rawText
    set outputRows to {}
    tell application "Music"
        repeat with rowRef in pathRows
            set rowText to contents of rowRef
            if rowText is not "" then
                try
                    set AppleScript's text item delimiters to tab
                    set fields to text items of rowText
                    set AppleScript's text item delimiters to oldDelimiters
                    set onePath to item 1 of fields
                    set expectedTitle to item 2 of fields
                    set expectedAlbum to item 3 of fields
                    set expectedArtist to item 4 of fields
                    set expectedDuration to item 5 of fields as real
                    set expectedSize to item 6 of fields as integer

                    -- Prefer the exact original file location whenever it still matches.
                    set pathMatches to {}
                    try
                        set thisAlias to (POSIX file onePath) as alias
                        set pathMatches to (every file track of library playlist 1 whose location is thisAlias)
                    end try

                    set exactPathVerified to false
                    if (count of pathMatches) is 1 then
                        try
                            set candidateTrack to item 1 of pathMatches
                            set candidateLocation to location of candidateTrack
                            if candidateLocation is not missing value then
                                if (POSIX path of candidateLocation) is onePath then set exactPathVerified to true
                            end if
                        end try
                    end if

                    if exactPathVerified then
                        set thisTrack to item 1 of pathMatches
                        set pidValue to persistent ID of thisTrack as text
                        try
                            set statusValue to cloud status of thisTrack as text
                        on error errMsg
                            set statusValue to "read-error:" & errMsg
                        end try
                        set end of outputRows to onePath & (ASCII character 9) & pidValue & (ASCII character 9) & statusValue
                    else
                        -- If Music copied the file into its Media folder, the source path
                        -- differs. Accept only a unique candidate with exact title/album/
                        -- artist, matching file size, and duration within one second.
                        set metadataMatches to {}
                        if expectedTitle is not "" and expectedAlbum is not "" and expectedArtist is not "" and expectedSize > 0 and expectedDuration > 0 then
                            set candidates to (every file track of library playlist 1 whose name is expectedTitle and album is expectedAlbum)
                            repeat with candidateRef in candidates
                                try
                                    set candidateArtist to artist of candidateRef as text
                                    set candidateDuration to duration of candidateRef as real
                                    set candidateSize to size of candidateRef as integer
                                    set durationDelta to candidateDuration - expectedDuration
                                    if durationDelta < 0 then set durationDelta to 0 - durationDelta
                                    if candidateArtist is expectedArtist and candidateSize is expectedSize and durationDelta is less than or equal to 1 then
                                        set end of metadataMatches to contents of candidateRef
                                    end if
                                end try
                            end repeat
                        end if

                        if (count of metadataMatches) is 1 then
                            set thisTrack to item 1 of metadataMatches
                            set pidValue to persistent ID of thisTrack as text
                            try
                                set statusValue to cloud status of thisTrack as text
                            on error errMsg
                                set statusValue to "read-error:" & errMsg
                            end try
                            set statusValue to "metadata-match:" & statusValue
                            set end of outputRows to onePath & (ASCII character 9) & pidValue & (ASCII character 9) & statusValue
                        else if (count of metadataMatches) > 1 then
                            set end of outputRows to onePath & (ASCII character 9) & (ASCII character 9) & "metadata-ambiguous:" & ((count of metadataMatches) as text)
                        else
                            set end of outputRows to onePath & (ASCII character 9) & (ASCII character 9) & "not-found"
                        end if
                    end if
                on error errMsg
                    set AppleScript's text item delimiters to {return, linefeed, tab}
                    set errParts to text items of errMsg
                    set AppleScript's text item delimiters to " "
                    set safeErrMsg to errParts as text
                    set AppleScript's text item delimiters to oldDelimiters
                    set end of outputRows to onePath & (ASCII character 9) & (ASCII character 9) & "location-error:" & safeErrMsg
                end try
            end if
        end repeat
    end tell
    set AppleScript's text item delimiters to linefeed
    set outputText to outputRows as text
    set AppleScript's text item delimiters to oldDelimiters
    return outputText
end run
'''

REMOVE_DOWNLOAD_APPLESCRIPT = r'''
on run argv
    set inputFile to POSIX file (item 1 of argv)
    set rawText to read inputFile as «class utf8»
    set pidValue to paragraph 1 of rawText
    tell application "Music"
        set matches to (every file track of library playlist 1 whose persistent ID is pidValue)
        if (count of matches) is not 1 then error "Expected one Music track for persistent ID " & pidValue
        set thisTrack to item 1 of matches
        -- Music's selection setter can return -1731 (Unknown object type)
        -- when passed a file-track reference. The supported reveal command
        -- selects the exact library track for the menu action instead.
        reveal thisTrack
        delay 0.5
        set selectedTracks to (get selection)
        set foundSelection to false
        repeat with selectedTrack in selectedTracks
            try
                if (persistent ID of selectedTrack as text) is pidValue then set foundSelection to true
            end try
        end repeat
        if foundSelection is false then error "Music did not select the requested track: " & pidValue
    end tell
    tell application "System Events"
        tell process "Music"
            set targetMenu to menu item "__REMOVE_DOWNLOAD_ITEM__" of menu 1 of menu bar item "__MUSIC_MENU_NAME__" of menu bar 1
            if enabled of targetMenu is false then error "Remove Download menu item is disabled for " & pidValue
            click targetMenu
        end tell
    end tell
    delay 2
    return "REMOVE_DOWNLOAD_CLICKED:" & pidValue
end run
'''

REPAIR_ARTISTS_APPLESCRIPT = r'''
on run argv
    set inputFile to POSIX file (item 1 of argv)
    set rawText to read inputFile as «class utf8»
    set oldDelimiters to AppleScript's text item delimiters
    set AppleScript's text item delimiters to linefeed
    set rows to text items of rawText
    set AppleScript's text item delimiters to oldDelimiters
    set outputRows to {}
    tell application "Music"
        repeat with rowRef in rows
            set rowText to contents of rowRef
            if rowText is not "" then
                set AppleScript's text item delimiters to tab
                set fields to text items of rowText
                set AppleScript's text item delimiters to oldDelimiters
                if (count of fields) is not 2 then error "Invalid artist repair row"
                set pidValue to item 1 of fields
                set artistValue to item 2 of fields
                set matches to (every file track of library playlist 1 whose persistent ID is pidValue)
                if (count of matches) is not 1 then error "Expected exactly one Music track for persistent ID " & pidValue
                set thisTrack to item 1 of matches
                set artist of thisTrack to artistValue
                set album artist of thisTrack to artistValue
                if (artist of thisTrack as text) is not artistValue then error "Artist verification failed for " & pidValue
                if (album artist of thisTrack as text) is not artistValue then error "Album Artist verification failed for " & pidValue
                set end of outputRows to pidValue & (ASCII character 9) & "ok"
            end if
        end repeat
    end tell
    set AppleScript's text item delimiters to linefeed
    set outputText to outputRows as text
    set AppleScript's text item delimiters to oldDelimiters
    return outputText
end run
'''


def repair_work_artists(asmrone: str, work_id: int, state: dict[str, Any], manifest: dict[str, Any]) -> None:
    """Repair local tags and the corresponding already-imported Music library entries."""
    work, tracks = fetch_work(asmrone, work_id)
    source_ref = source_reference(work, work_id)
    title, artists = get_meta_values(work, source_ref)
    if not artists:
        fail(f"作品 {source_ref} 的详情接口没有返回 vas 声优名单；不会修改任何文件。")
    artist_value = artist_tag_text(artists)
    if "\n" in artist_value or "\r" in artist_value or "\t" in artist_value:
        fail("声优名称包含换行符或制表符，无法安全更新 Apple Music。")

    work_dir = (TARGET_EXPECTED / source_ref).resolve()
    if work_dir.parent != TARGET_EXPECTED.resolve() or not work_dir.is_dir():
        fail(f"找不到作品正式目录，或目录路径不安全：{work_dir}")

    selected = select_audio_tracks(tracks)
    expected_rel = set()
    for track in selected:
        expected_rel.add(final_audio_relative_path(track).as_posix())
    audio_files = sorted(
        p for p in work_dir.rglob("*")
        if p.is_file() and not p.is_symlink() and p.suffix.lower() in {".m4a", ".mp3"}
    )
    actual_rel = {p.relative_to(work_dir).as_posix() for p in audio_files}
    if not audio_files or actual_rel != expected_rel:
        fail(
            f"作品 {source_ref} 本地音轨与 ASMR.one 当前选择不一致；不做部分修复。"
            f"预期={sorted(expected_rel)!r}，实际={sorted(actual_rel)!r}"
        )

    track_rows: list[tuple[Path, str, str]] = []
    for path in audio_files:
        key = str(path.resolve())
        record = manifest.get(key)
        if not isinstance(record, dict) or not record.get("persistent_id"):
            fail(f"文件尚未在 Apple Music 导入清单中登记，无法安全对应曲目：{path}")
        track_rows.append((path, key, str(record["persistent_id"])))
    if len({pid for _, _, pid in track_rows}) != len(track_rows):
        fail(f"作品 {source_ref} 的导入清单存在重复 persistent ID；为避免改错曲目，停止。")

    # Update and verify local files first. No audio stream, title, cover or other tag is changed.
    from mutagen.mp4 import MP4
    from mutagen.mp3 import MP3
    from mutagen.id3 import TPE1, TPE2

    for path, _, _ in track_rows:
        if path.suffix.lower() == ".m4a":
            audio = MP4(path)
            if audio.tags is None:
                fail(f"M4A 没有可写元数据区：{path}")
            audio.tags["©ART"] = [artist_value]
            audio.tags["aART"] = [artist_value]
            audio.save()
            check = MP4(path).tags or {}
            if [str(x) for x in check.get("©ART", [])] != [artist_value]:
                fail(f"M4A Artist 回读验证失败：{path}")
            if [str(x) for x in check.get("aART", [])] != [artist_value]:
                fail(f"M4A Album Artist 回读验证失败：{path}")
        elif path.suffix.lower() == ".mp3":
            audio = MP3(path)
            if audio.tags is None:
                audio.add_tags()
            audio.tags.delall("TPE1")
            audio.tags.delall("TPE2")
            audio.tags.add(TPE1(encoding=3, text=[artist_value]))
            audio.tags.add(TPE2(encoding=3, text=[artist_value]))
            audio.save(v2_version=3)
            check = MP3(path).tags or {}
            for frame in ("TPE1", "TPE2"):
                value = check.get(frame)
                if value is None or str(value.text[0]) != artist_value:
                    fail(f"MP3 {frame} 回读验证失败：{path}")

    # Music.app maintains its own library metadata; editing source tags alone is insufficient.
    rows = [pid + "\t" + artist_value for _, _, pid in track_rows]
    output = run_osascript(REPAIR_ARTISTS_APPLESCRIPT, rows, "Apple Music 多艺人修复", timeout=900)
    repaired: dict[str, str] = {}
    for line in output.replace("\r", "\n").splitlines():
        if not line.strip():
            continue
        parts = line.split("\t", 1)
        if len(parts) == 2:
            repaired[parts[0]] = parts[1]
    expected_pids = {pid for _, _, pid in track_rows}
    if set(repaired) != expected_pids or any(value != "ok" for value in repaired.values()):
        fail("Apple Music 没有为所有曲目返回成功回执；本地文件已修复，但资料库回写未能完整验证。")

    for path, key, _ in track_rows:
        st = path.stat()
        manifest[key]["fingerprint"] = {"size": st.st_size, "mtime_ns": st.st_mtime_ns}
        manifest[key]["artist_metadata"] = artist_value
    work_rec = state.setdefault("works", {}).setdefault(str(work_id), {"phase": "rated", "source_ref": source_ref})
    work_rec["title"] = title
    work_rec["artists"] = artists
    work_rec["artist_display"] = artist_value
    work_rec["artist_repaired_at"] = int(time.time())
    atomic_write_json(MUSIC_MANIFEST_FILE, manifest)
    save_state(state)
    logging.info("多艺人修复完成：%s；%s 首音轨；Artist/Album Artist=%s。", source_ref, len(track_rows), artist_value)



# Apple Music can intermittently drop Apple Events connections or take time to
# expose a newly-added file track. Keep retries bounded, but reconcile the library
# before every retry so a successful/relocated add is never submitted twice.
MUSIC_IMPORT_MAX_ATTEMPTS = 6
MUSIC_IMPORT_RETRY_DELAYS_SECONDS = (3, 6, 12, 20, 30)
MUSIC_IMPORT_RECONCILE_ATTEMPTS = 4
MUSIC_IMPORT_RECONCILE_INTERVAL_SECONDS = 2.0


def parse_music_import_receipt(output: str, expected_path: str) -> tuple[str, str]:
    rows = [line for line in output.replace("\r", "\n").splitlines() if line.strip()]
    if len(rows) != 1:
        raise RuntimeError(
            f"Apple Music 单曲导入回执应恰好有一行，实际为 {len(rows)} 行。"
        )
    parts = rows[0].split("\t")
    if len(parts) != 3:
        raise RuntimeError(f"Apple Music 导入回执格式异常：{rows[0]!r}")
    path_text, persistent_id, status = parts
    if path_text != expected_path:
        raise RuntimeError(
            f"Apple Music 导入回执路径不匹配：预期 {expected_path!r}，实际 {path_text!r}"
        )
    if not persistent_id.strip():
        raise RuntimeError(f"Apple Music 没有为文件返回 persistent ID：{expected_path}")
    return persistent_id.strip(), status.strip() or "unknown"


def reconcile_music_import_after_error(path_text: str) -> tuple[str, str] | None:
    """Check exact path, then strict metadata identity, before any add retry."""
    last_lookup_error = ""
    for attempt in range(1, MUSIC_IMPORT_RECONCILE_ATTEMPTS + 1):
        try:
            matches = query_tracks_by_location([path_text]).get(path_text, [])
        except Exception as exc:
            last_lookup_error = str(exc)
            logging.warning(
                "Apple Music 导入失败后的曲库核对暂不可用（第 %s/%s 次）：%s",
                attempt, MUSIC_IMPORT_RECONCILE_ATTEMPTS, last_lookup_error[-700:],
            )
            matches = None

        if matches is not None:
            if len(matches) > 1:
                raise RuntimeError(
                    f"Apple Music 对同一源文件返回多个曲库匹配，拒绝自动选择或继续添加：{path_text}"
                )
            if matches:
                persistent_id, status = matches[0]
                status = str(status or "")
                if status.startswith("metadata-ambiguous:"):
                    raise RuntimeError(
                        f"Apple Music 中存在多个严格元数据候选（{status}），"
                        f"拒绝自动绑定或再次添加：{path_text}"
                    )
                if persistent_id:
                    logging.warning(
                        "导入命令未正常返回，但已在 Apple Music 曲库中重新识别到该文件；"
                        "将直接保存回执，不再次添加：%s；persistent ID=%s；状态=%s",
                        Path(path_text).name, persistent_id, status or "unknown",
                    )
                    return str(persistent_id), status or "unknown"
                if status and not status.startswith(("not-found", "location-error:")):
                    last_lookup_error = status

        if attempt < MUSIC_IMPORT_RECONCILE_ATTEMPTS:
            time.sleep(MUSIC_IMPORT_RECONCILE_INTERVAL_SECONDS)

    if last_lookup_error:
        logging.warning(
            "Apple Music 导入后的曲库核对暂未确认目标曲目：%s；最后核对错误：%s",
            Path(path_text).name, last_lookup_error[-700:],
        )
    return None


def import_one_file_into_music(path_text: str) -> tuple[str, str]:
    """Import exactly one path, reconciling uncertain outcomes before idempotent retry."""
    # A successful cloud-only shared track can coexist with an old/error file-track
    # entry. Never add another copy until this independent library representation
    # has been checked by title, album, artist, and duration.
    shared_matches = query_matching_shared_tracks(path_text)
    if shared_matches:
        raise SharedTrackDuplicateDetected(
            f"检测到可能已存在的 Apple Music shared track；暂停重新导入："
            f"{Path(path_text).name}；匹配记录={shared_matches}",
            shared_matches,
        )
    last_error: Exception | None = None
    for attempt in range(1, MUSIC_IMPORT_MAX_ATTEMPTS + 1):
        try:
            output = run_osascript(
                IMPORT_APPLESCRIPT, [path_text], "Apple Music 单曲导入", timeout=180
            )
            try:
                return parse_music_import_receipt(output, path_text)
            except Exception as exc:
                last_error = exc
        except Exception as exc:
            last_error = exc

        try:
            recovered = reconcile_music_import_after_error(path_text)
        except Exception as exc:
            raise RuntimeError(
                f"Apple Music 导入结果存在歧义；为避免重复添加或错误绑定，已停止该批次：{exc}"
            ) from exc
        if recovered is not None:
            return recovered

        if attempt < MUSIC_IMPORT_MAX_ATTEMPTS:
            delays = MUSIC_IMPORT_RETRY_DELAYS_SECONDS
            delay = float(delays[min(attempt - 1, len(delays) - 1)]) if delays else 0
            error_text = str(last_error or "未知 Apple Music 导入错误")
            connection_lost = (
                "-609" in error_text
                or "connection is invalid" in error_text.casefold()
                or "连接无效" in error_text
            )
            logging.warning(
                "Apple Music 单曲导入暂时失败（第 %s/%s 次）：%s。"
                "已先按原路径及严格元数据核对曲库；%s 秒后重新激活 Music 并重试。"
                "每次重试都会先检查现有曲目，不会盲目重复添加。",
                attempt, MUSIC_IMPORT_MAX_ATTEMPTS,
                "Music Apple Events 连接失效" if connection_lost else error_text[-900:],
                int(round(delay)),
            )
            time.sleep(delay)

    raise RuntimeError(
        f"Apple Music 单曲导入连续 {MUSIC_IMPORT_MAX_ATTEMPTS} 次仍未确认成功："
        f"{path_text}；最后错误：{last_error}"
    )

def _manifest_pid_owner(
    manifest: dict[str, Any],
    persistent_id: str,
    *,
    except_path: str,
) -> str | None:
    """Return another manifest path already bound to this persistent ID, if any."""
    pid = str(persistent_id or "").strip()
    if not pid:
        return None
    for existing_path, record in manifest.items():
        if str(existing_path) == except_path or not isinstance(record, dict):
            continue
        if str(record.get("persistent_id") or "").strip() == pid:
            return str(existing_path)
    return None


def import_files_into_music(files: list[Path], manifest: dict[str, Any], state: dict[str, Any]) -> None:
    if not files:
        return
    pending = []
    for path in files:
        key = str(path.resolve())
        st = path.stat()
        fp = {"size": st.st_size, "mtime_ns": st.st_mtime_ns}
        old = manifest.get(key)
        if isinstance(old, dict) and old.get("fingerprint") == fp and old.get("persistent_id"):
            continue
        if isinstance(old, dict) and old.get("fingerprint") == fp and (
            old.get("deferred_import_failure")
            or old.get("manual_review_required")
            or old.get("retry_exhausted")
        ):
            continue
        if "\n" in key or "\t" in key:
            fail(f"文件路径包含不支持的换行符或制表符：{path}")
        pending.append((path, key, fp))
    if not pending:
        logging.info("当前批次文件已全部登记在 Music 导入清单中，无需重复导入。")
        return

    logging.info(
        "准备向 Apple Music 逐首导入本批次 %s 个文件；每首成功后立即保存回执。",
        len(pending),
    )
    for index, (path, key, fp) in enumerate(pending, start=1):
        old = manifest.get(key)
        try:
            pid, status = import_one_file_into_music(key)
        except Exception as exc:
            work_root, ref = work_root_and_ref_for_path(path)
            match = re.search(r"(\d+)$", ref)
            work_id = int(match.group(1)) if match else None
            shared_duplicate = isinstance(exc, SharedTrackDuplicateDetected)
            shared_check_failed = isinstance(exc, SharedTrackCheckFailed)
            ambiguous = shared_duplicate or shared_check_failed or any(
                marker in str(exc).casefold()
                for marker in (
                    "结果存在歧义", "多个曲库匹配", "元数据候选", "无法安全", "不唯一",
                    "shared track", "云端重复曲目核对",
                )
            )
            preserved_fields = (
                "is_apple_aac_fallback", "fallback_for", "deferred_conversion_retry_work_id",
                "deferred_conversion_retry_path", "is_cloud_error_retry", "cloud_error_retry_attempt",
                "retry_origin_path",
            )
            preserved = {field: old[field] for field in preserved_fields if isinstance(old, dict) and field in old}
            failure_record = {
                **preserved,
                "fingerprint": fp,
                "persistent_id": None,
                "cloud_status": "import-error",
                "work_ref": ref,
                "work_id": work_id,
                "work_root": str(work_root),
                "quarantined_to_downloads": work_root == DOWNLOADS_EXPECTED.resolve(strict=False),
                "local_removed": False,
                "import_error": str(exc)[-3000:],
                "import_failed_at": int(time.time()),
            }
            if shared_duplicate:
                failure_record["shared_track_duplicate"] = True
                failure_record["shared_track_duplicate_checked_at"] = int(time.time())
                failure_record["shared_track_matches"] = getattr(exc, "matches", [])
            if shared_check_failed:
                failure_record["shared_track_check_failed"] = True
                failure_record["shared_track_duplicate_checked_at"] = int(time.time())
            if ambiguous:
                failure_record["manual_review_required"] = True
                failure_record["manual_review_reason"] = (
                    "Apple Music 导入前检测到可能已存在的云端 shared track，"
                    "或无法安全完成重复曲目核对；为避免重复记录，不自动重新编码、删除或再次导入："
                    + str(exc)[-1800:]
                )
                failure_record["retry_exhausted"] = True
                logging.error("Apple Music 单曲导入结果不明确，转人工检查并保留原件：%s；%s", path, exc)
            else:
                failure_record["deferred_import_failure"] = True
                failure_record["deferred_import_retry_pending"] = True
                failure_record["deferred_upload_error"] = True
                failure_record["deferred_upload_pending"] = True
                failure_record["deferred_reason"] = (
                    "Apple Music 单曲导入连续失败；待其他正常曲目上传并释放后，生成一次 AAC/M4A 兼容重编码副本。"
                )
                logging.error(
                    "Apple Music 单曲导入失败，已隔离并继续导入其余曲目（%s/%s）：%s；"
                    "本曲原件保留，批次结束后只重编码重试一次。原因：%s",
                    index, len(pending), path, str(exc)[-1200:],
                )
            manifest[key] = failure_record
            atomic_write_json(MUSIC_MANIFEST_FILE, manifest)
            save_state(state)
            continue

        # Never overwrite an existing PID owner. A collision is isolated to this
        # source path so the rest of the batch can still be imported safely.
        duplicate_path = _manifest_pid_owner(manifest, pid, except_path=key)
        if duplicate_path is not None:
            work_root, ref = work_root_and_ref_for_path(path)
            match = re.search(r"(\d+)$", ref)
            work_id = int(match.group(1)) if match else None
            preserved_fields = (
                "is_apple_aac_fallback", "fallback_for", "deferred_conversion_retry_work_id",
                "deferred_conversion_retry_path", "is_cloud_error_retry", "cloud_error_retry_attempt",
                "retry_origin_path",
            )
            preserved = {field: old[field] for field in preserved_fields if isinstance(old, dict) and field in old}
            reason = (
                "Apple Music 为两个不同本地文件返回相同 Persistent ID；"
                f"现有归属={duplicate_path}；当前文件={key}；冲突 ID={pid}。"
                "为避免错误绑定，不自动删除曲库记录、不重新编码或重试，保留本地文件并转人工检查。"
            )
            manifest[key] = {
                **preserved,
                "fingerprint": fp,
                "persistent_id": None,
                "cloud_status": "import-pid-conflict",
                "work_ref": ref,
                "work_id": work_id,
                "work_root": str(work_root),
                "quarantined_to_downloads": work_root == DOWNLOADS_EXPECTED.resolve(strict=False),
                "local_removed": False,
                "import_error": reason,
                "import_failed_at": int(time.time()),
                "manual_review_required": True,
                "manual_review_reason": reason,
                "retry_exhausted": True,
                "retry_exhausted_at": int(time.time()),
                "deferred_upload_error": True,
                "deferred_upload_pending": True,
                "deferred_reason": reason,
                "conflicting_persistent_id": pid,
                "persistent_id_conflict_path": duplicate_path,
            }
            logging.error(
                "Apple Music Persistent ID 冲突；只隔离当前曲目并继续本批次：%s；"
                "ID=%s；已有归属=%s。原有映射不变，本地文件保留并转人工检查。",
                key, pid, duplicate_path,
            )
            atomic_write_json(MUSIC_MANIFEST_FILE, manifest)
            save_state(state)
            continue

        work_root, ref = work_root_and_ref_for_path(path)
        match = re.search(r"(\d+)$", ref)
        work_id = int(match.group(1)) if match else None
        preserved_fields = (
            "is_apple_aac_fallback", "fallback_for", "deferred_conversion_retry_work_id",
            "deferred_conversion_retry_path", "is_cloud_error_retry", "cloud_error_retry_attempt",
            "retry_origin_path",
        )
        preserved = {field: old[field] for field in preserved_fields if isinstance(old, dict) and field in old}
        manifest[key] = {
            **preserved,
            "fingerprint": fp, "persistent_id": pid, "cloud_status": status,
            "work_ref": ref, "work_id": work_id, "work_root": str(work_root),
            "quarantined_to_downloads": work_root == DOWNLOADS_EXPECTED.resolve(strict=False),
            "imported_at": int(time.time()), "local_removed": not path.exists(),
        }
        if work_id is not None:
            rec = state.setdefault("works", {}).setdefault(
                str(work_id), {"phase": "stored", "source_ref": ref}
            )
            rec.setdefault("music_tracks", {})[key] = pid

        # Checkpoint every single file. A later failure can no longer discard the
        # receipts of the successful files earlier in the same 50-file segment.
        atomic_write_json(MUSIC_MANIFEST_FILE, manifest)
        save_state(state)
        if index == 1 or index % 10 == 0 or index == len(pending):
            logging.info(
                "Apple Music 导入回执已保存：%s/%s 个待导入文件。",
                index, len(pending),
            )


def query_cloud_statuses(pids: list[str]) -> dict[str, str]:
    results: dict[str, str] = {}
    for offset in range(0, len(pids), 200):
        chunk = pids[offset:offset + 200]
        output = run_osascript(STATUS_APPLESCRIPT, chunk, "读取 Apple Music 云端状态", timeout=900)
        for line in output.replace("\r", "\n").splitlines():
            if not line.strip():
                continue
            parts = line.split("\t", 1)
            if len(parts) != 2:
                raise RuntimeError(f"Apple Music 云端状态回执格式异常：{line!r}")
            results[parts[0]] = parts[1].strip().casefold()
    if set(results) != set(pids):
        raise RuntimeError("Apple Music 云端状态查询不完整；本次不会移除任何本地文件或 Marked 条目。")
    return results


def query_cloud_statuses_with_recovery(
    pids: list[str], state: dict[str, Any]
) -> dict[str, str]:
    """Retry cloud-state reads and Music recovery indefinitely; never abandon a batch."""
    recovery_attempts = 0
    while True:
        try:
            statuses = query_cloud_statuses(pids)
        except Exception as exc:
            recovery_attempts += 1
            delay = min(
                60,
                max(1, MUSIC_STATUS_QUERY_RECOVERY_DELAY_SECONDS)
                * (2 ** min(recovery_attempts - 1, 5)),
            )
            logging.error(
                "Apple Music 云端状态查询第 %s 次仍失败；不会把 unknown 当成失败或完成，"
                "不会退出脚本、删除曲库记录或释放本地文件。继续唤醒 Music 并重试（%s 秒后）。原因：%s",
                recovery_attempts, delay, exc,
            )
            try:
                ensure_apple_music_running(relaunch=True, max_attempts=1)
            except Exception as launch_exc:
                logging.error(
                    "Apple Music 当前尚未通过启动/Apple Events/资料库就绪检查；"
                    "保留当前批次和全部文件，继续恢复：%s",
                    launch_exc,
                )
            atomic_write_json(MUSIC_MANIFEST_FILE, music_manifest(state))
            save_state(state)
            time.sleep(delay)
            continue

        state.pop("music_status_query_error_since_epoch", None)
        return statuses


def query_matching_shared_tracks(path_text: str) -> list[dict[str, Any]]:
    """Find possible cloud-only shared-track duplicates using strict audio metadata."""
    path = Path(path_text)
    try:
        if path.suffix.casefold() == ".m4a":
            from mutagen.mp4 import MP4
            audio = MP4(path)
            tags = audio.tags or {}
            title = str((tags.get("©nam") or [""])[0]).strip()
            album = str((tags.get("©alb") or [""])[0]).strip()
            artist = str((tags.get("©ART") or [""])[0]).strip()
        elif path.suffix.casefold() == ".mp3":
            from mutagen.mp3 import MP3
            audio = MP3(path)
            tags = audio.tags or {}

            def frame_text(frame_id: str) -> str:
                frame = tags.get(frame_id)
                values = getattr(frame, "text", []) if frame is not None else []
                return str(values[0]).strip() if values else ""

            title = frame_text("TIT2")
            album = frame_text("TALB")
            artist = frame_text("TPE1")
        else:
            raise ValueError(f"不支持的音频格式：{path.suffix}")
        duration = float(audio.info.length)
    except Exception as exc:
        raise SharedTrackCheckFailed(
            f"云端重复曲目核对无法读取本地音轨元数据：{path}；{exc}"
        ) from exc

    identity = [title, album, artist, f"{duration:.3f}"]
    if not title or not album or not artist or duration <= 0:
        raise SharedTrackCheckFailed(
            f"云端重复曲目核对缺少标题、专辑、艺人或有效时长：{path}"
        )
    if any(any(char in value for char in "\t\r\n") for value in identity):
        raise SharedTrackCheckFailed(f"云端重复曲目核对元数据含制表符/换行符：{path}")

    try:
        output = run_osascript(
            SHARED_TRACK_MATCH_APPLESCRIPT,
            ["\t".join(identity)],
            "检查 Apple Music 云端 shared track 重复项",
            timeout=180,
        )
    except Exception as exc:
        raise SharedTrackCheckFailed(
            f"Apple Music 云端 shared track 重复曲目核对失败：{exc}"
        ) from exc

    matches: list[dict[str, Any]] = []
    for line in output.replace("\r", "\n").splitlines():
        if not line.strip():
            continue
        parts = line.split("\t")
        if len(parts) != 6:
            raise SharedTrackCheckFailed(
                f"Apple Music shared track 核对回执格式异常：{line!r}"
            )
        pid, status, track_class, candidate_artist, candidate_duration, identity_status = parts
        if track_class.strip().casefold() != "shared track":
            raise SharedTrackCheckFailed(
                f"Apple Music shared track 核对返回了意外类型：{track_class!r}"
            )
        try:
            duration_value = float(candidate_duration)
        except (TypeError, ValueError):
            duration_value = None
        matches.append({
            "persistent_id": pid.strip(),
            "cloud_status": status.strip().casefold() or "unknown",
            "class": track_class.strip(),
            "artist": candidate_artist.strip(),
            "duration": duration_value,
            "identity_status": identity_status.strip() or "matched",
        })
    return matches


def mark_shared_track_manual_review(
    path_text: str,
    record: dict[str, Any],
    *,
    reason: str,
    matches: list[dict[str, Any]] | None = None,
    check_failed: bool = False,
) -> None:
    """Persistently isolate a track when a cloud-only duplicate may already exist."""
    already_flagged = bool(record.get("manual_review_required"))
    record["manual_review_required"] = True
    record["manual_review_reason"] = reason
    record["deferred_upload_error"] = True
    record["deferred_upload_pending"] = True
    record["deferred_reason"] = reason
    # A previously checkpointed retry copy is retained for manual inspection,
    # but must no longer re-enter the automatic retry-resume loop.
    record["retry_copy_pending"] = False
    record["shared_track_duplicate_checked_at"] = int(time.time())
    if check_failed:
        record["shared_track_check_failed"] = True
    else:
        record["shared_track_duplicate"] = True
        record["shared_track_matches"] = matches or []
    if not already_flagged:
        logging.warning(
            "检测到可能已存在的 Apple Music shared track，或无法安全检查云端重复项；"
            "已暂停该曲目的删除/重新导入并保留本地文件：%s；原因：%s",
            path_text, reason,
        )


def query_tracks_by_location(paths: list[str]) -> dict[str, list[tuple[str, str]]]:
    """Find Music tracks by exact source path, then by a strict local metadata fingerprint.

    The metadata fallback is needed when Music copied a manually re-imported file into
    its Media folder, changing the library location while keeping the original source.
    It only accepts a unique match on title, album, artist, duration and byte size.
    """
    normalized = list(dict.fromkeys(str(Path(value).resolve()) for value in paths))
    if not normalized:
        return {}

    def identity_fields(path_text: str) -> list[str]:
        path = Path(path_text)
        values = ["", "", "", "0", "0"]
        try:
            if path.suffix.casefold() == ".m4a":
                from mutagen.mp4 import MP4
                audio = MP4(path)
                tags = audio.tags or {}
                values[0] = str((tags.get("©nam") or [""])[0])
                values[1] = str((tags.get("©alb") or [""])[0])
                values[2] = str((tags.get("©ART") or [""])[0])
            elif path.suffix.casefold() == ".mp3":
                from mutagen.mp3 import MP3
                audio = MP3(path)
                tags = audio.tags or {}

                def frame_text(frame_id: str) -> str:
                    frame = tags.get(frame_id)
                    text_values = getattr(frame, "text", []) if frame is not None else []
                    return str(text_values[0]) if text_values else ""

                values[0] = frame_text("TIT2")
                values[1] = frame_text("TALB")
                values[2] = frame_text("TPE1")
            else:
                return values
            values[3] = f"{float(audio.info.length):.3f}"
            values[4] = str(path.stat().st_size)
        except Exception as exc:
            logging.info("无法读取本地音轨元数据指纹，仍尝试原始路径匹配：%s；%s", path.name, exc)
            return ["", "", "", "0", "0"]

        if any("\t" in value or "\r" in value or "\n" in value for value in values[:3]):
            raise RuntimeError(f"音轨标签包含不支持的制表符或换行符：{path}")
        return values

    rows: list[str] = []
    for value in normalized:
        if "\n" in value or "\t" in value:
            raise RuntimeError(f"本地音轨路径包含不支持的换行符或制表符：{value}")
        rows.append("\t".join([value, *identity_fields(value)]))

    output = run_osascript(
        LOCATION_STATUS_APPLESCRIPT, rows, "按本地路径/元数据重新识别 Apple Music 曲目", timeout=900
    )
    results: dict[str, list[tuple[str, str]]] = {value: [] for value in normalized}
    seen_paths: set[str] = set()
    for line in output.replace("\r", "\n").splitlines():
        if not line.strip():
            continue
        parts = line.split("\t", 2)
        if len(parts) != 3:
            raise RuntimeError(f"Apple Music 本地路径查询回执格式异常：{line!r}")
        path_text, pid, status = parts
        if path_text not in results:
            raise RuntimeError(f"Apple Music 本地路径查询返回未知路径：{path_text!r}")
        seen_paths.add(path_text)
        status = status.strip().casefold()
        if status == "not-found":
            continue
        if status.startswith("metadata-match:"):
            actual_status = status.split(":", 1)[1] or "unknown"
            if pid.strip():
                logging.warning(
                    "原始路径未匹配，但通过唯一元数据指纹找到 Music 曲目：%s；新状态=%s。",
                    Path(path_text).name, actual_status,
                )
                results[path_text].append((pid.strip(), actual_status))
            else:
                results[path_text].append(("", "location-error:元数据匹配没有返回 persistent ID"))
        elif status.startswith(("location-error:", "metadata-ambiguous:")):
            results[path_text].append(("", status))
        elif pid.strip():
            results[path_text].append((pid.strip(), status))
        else:
            results[path_text].append(("", "location-error:缺少 persistent ID"))
    if seen_paths != set(normalized):
        missing = sorted(set(normalized) - seen_paths)
        raise RuntimeError(f"Apple Music 本地路径查询回执不完整：{missing[:5]}")
    return results


def remove_work_directory(work_ref: str, track_records: dict[str, dict[str, Any]]) -> None:
    """Delete a complete work folder only after every registered track is cloud-safe."""
    if not re.fullmatch(r"(?:RJ|VJ|BJ)\d{6,}", work_ref, flags=re.IGNORECASE):
        raise RuntimeError(f"作品目录编号格式异常，拒绝整体删除：{work_ref!r}")

    allowed_roots = {
        TARGET_EXPECTED.resolve(strict=False),
        DOWNLOADS_EXPECTED.resolve(strict=False),
    }
    roots: set[Path] = set()
    for path_text, record in track_records.items():
        if isinstance(record, dict) and record.get("work_root"):
            recorded_root = Path(str(record["work_root"])).resolve(strict=False)
            if recorded_root in allowed_roots:
                roots.add(recorded_root)
                continue
        try:
            recorded_root, recorded_ref = work_root_and_ref_for_path(Path(path_text))
        except Exception:
            continue
        if recorded_ref.casefold() == work_ref.casefold() and recorded_root in allowed_roots:
            roots.add(recorded_root)
    if len(roots) > 1:
        raise RuntimeError(f"{work_ref} 的登记音轨分属多个根目录，拒绝整体删除：{sorted(map(str, roots))}")
    target_root = next(iter(roots), TARGET_EXPECTED.resolve(strict=False))
    if target_root not in allowed_roots:
        raise RuntimeError(f"作品目录根路径不在受管理范围：{target_root}")
    candidate = target_root / work_ref
    if not candidate.exists():
        if all(not Path(k).exists() for k in track_records):
            logging.info("作品目录此前已不存在，登记音轨也均不存在：%s", candidate)
            return
        raise RuntimeError(f"作品目录不存在，但仍有登记音轨路径存在，拒绝继续：{candidate}")
    if candidate.is_symlink() or not candidate.is_dir():
        raise RuntimeError(f"作品路径不是普通目录或为符号链接，拒绝删除：{candidate}")
    work_dir = candidate.resolve(strict=True)
    if work_dir.parent != target_root or work_dir.name.casefold() != work_ref.casefold():
        raise RuntimeError(f"作品目录不是目标目录的直接子目录，拒绝删除：{work_dir}")

    # Do not follow or remove symlinks inside the work folder. Their presence is
    # unexpected and requires inspection before any recursive deletion.
    for item in work_dir.rglob("*"):
        if item.is_symlink():
            raise RuntimeError(f"作品目录包含符号链接，拒绝整体删除：{item}")

    expected_paths: set[Path] = set()
    for path_text, record in track_records.items():
        path = Path(path_text)
        # Idempotent recovery after a prior successful unlink/rmtree.
        if not path.exists():
            continue
        if path.is_symlink() or not path.is_file():
            raise RuntimeError(f"作品目录内登记的音轨不是普通文件或为符号链接：{path}")
        resolved = path.resolve(strict=True)
        try:
            resolved.relative_to(work_dir)
        except ValueError as exc:
            raise RuntimeError(f"登记音轨不属于该作品目录，拒绝删除：{resolved}") from exc
        if resolved.suffix.casefold() not in {".m4a", ".mp3"}:
            raise RuntimeError(f"登记音轨格式不符，拒绝删除：{resolved}")
        fingerprint = record.get("fingerprint")
        if fingerprint:
            stat = resolved.stat()
            if fingerprint.get("size") is not None and stat.st_size != int(fingerprint["size"]):
                raise RuntimeError(f"音轨大小与 Apple Music 导入清单不一致，拒绝删除作品目录：{resolved}")
            if fingerprint.get("mtime_ns") is not None and stat.st_mtime_ns != int(fingerprint["mtime_ns"]):
                raise RuntimeError(f"音轨修改时间与 Apple Music 导入清单不一致，拒绝删除作品目录：{resolved}")
        expected_paths.add(resolved)

    actual_audio_suffixes = {
        ".m4a", ".mp3", ".wav", ".flac", ".aac", ".ogg", ".opus",
        ".wma", ".aiff", ".aif", ".aifc", ".m4b", ".alac",
        ".ape", ".wv", ".tta", ".tak", ".caf", ".au", ".w64", ".rf64",
        ".ac3", ".eac3", ".dts", ".amr", ".3ga", ".mpc", ".shn", ".ra",
        ".avi", ".mkv", ".mp4", ".mov", ".webm", ".mpeg", ".mpg",
        ".ts", ".mts", ".m2ts", ".m4v", ".3gp",
    } | AUDIO_SUPPORTED_SUFFIXES
    actual_audio: set[Path] = set()
    for item in work_dir.rglob("*"):
        if item.is_file() and item.suffix.casefold() in actual_audio_suffixes:
            actual_audio.add(item.resolve(strict=True))
    if actual_audio != expected_paths:
        extra = sorted(str(x) for x in actual_audio - expected_paths)
        missing = sorted(str(x) for x in expected_paths - actual_audio)
        raise RuntimeError(
            f"{work_ref} 目录中的音频文件与 Apple Music 导入清单不一致，拒绝整体删除。"
            f"未登记音频（含 WAV/FLAC 等）={extra[:10]}；缺失音轨={missing[:10]}"
        )

    # Cloud status for every registered track was re-confirmed immediately before this call.
    shutil.rmtree(work_dir)
    if work_dir.exists():
        raise RuntimeError(f"作品目录删除后仍然存在：{work_dir}")
    logging.info("已整体删除作品本地目录（包含全部子目录、音轨、封面及其他文件）：%s", work_dir)


def remove_work_from_marked(asmrone: str, work_id: int, rec: dict[str, Any]) -> None:
    """Remove one item only after local-release gating; verify absence before commit.

    A failed CLI response is ambiguous: the server may have committed the removal.
    Reconcile against a fresh, stable-enough Marked snapshot before replaying the
    mutation. If the user is editing the list and the snapshot cannot stabilize,
    wait and re-read without resubmitting the removal command.
    """
    if rec.get("phase") == "removed":
        return

    attempt = 0
    removal_submitted = False
    result = None
    command_error = None
    while True:
        attempt += 1
        if not removal_submitted:
            result = None
            command_error = None
            try:
                result = run_asmrone(
                    asmrone, "playlist", "remove", PLAYLIST_ID, str(work_id), "--json",
                    timeout=180, log_failure=False,
                )
            except (subprocess.TimeoutExpired, OSError) as exc:
                command_error = str(exc)
            removal_submitted = True

        # Reconcile first; never replay an ambiguous write until we know it remains.
        try:
            snapshot_metadata, current_items = playlist_snapshot(asmrone)
            snapshot_stable = bool(snapshot_metadata.get("_snapshot_stable", True))
            still_present = any(get_work_id(item) == work_id for item in current_items)
        except Exception as exc:
            detail = command_error or (
                ((result.stderr or "") + "\n" + (result.stdout or "")).strip()
                if result is not None else str(exc)
            )
            if is_auth_failure(detail) or is_auth_failure(exc):
                raise RuntimeError(f"移除 Marked 的账号认证失败；状态保留为 rated：{detail or exc}") from exc
            if not is_transient_asmrone_error(str(exc)):
                raise RuntimeError(
                    f"移除 Marked 后无法读取队列进行核验；状态仍保留为 rated：{exc}"
                ) from exc
            delay = retry_delay(attempt)
            log_retry_wait(f"核验作品 {work_id} 是否已从 Marked 移除", attempt, delay, str(exc))
            time.sleep(delay)
            continue

        if not snapshot_stable:
            delay = retry_delay(attempt)
            log_retry_wait(
                f"核验作品 {work_id} 是否已从 Marked 移除（用户正在修改列表，等待稳定快照）",
                attempt, delay,
                f"列表仍在变化；当前快照中目标作品 {'仍存在' if still_present else '暂未出现'}",
            )
            time.sleep(delay)
            continue

        if not still_present:
            logging.info("已通过稳定队列快照核验：作品 %s 不再出现在 Marked；移除操作完成。", work_id)
            break

        detail = command_error or (
            ((result.stdout or "") + "\n" + (result.stderr or "")).strip()
            if result is not None else "命令未返回结果"
        )
        if result is not None and result.returncode != 0 and not is_transient_asmrone_error(detail):
            raise RuntimeError(
                f"移除 Marked 返回不可自动重试的错误，作品仍在列表中；状态保留为 rated：{detail[-1500:]}"
            )

        delay = retry_delay(attempt, retry_after_from_text(detail))
        log_retry_wait(f"移除 Marked 作品 {work_id}（稳定列表核验仍存在）", attempt, delay, detail)
        time.sleep(delay)
        # The stable snapshot confirms it remains. A retry of this exact remove is safe.
        removal_submitted = False

    rec["phase"] = "removed"
    rec["removed_at"] = int(time.time())


def safe_unlink_managed_track(path_text: str, record: dict[str, Any]) -> bool:
    """Remove one verified audio file inside a managed work folder; never remove its folder."""
    path = Path(path_text)
    if not path.exists():
        return True
    if path.is_symlink() or not path.is_file():
        raise RuntimeError(f"待释放音轨不是普通文件或为符号链接，拒绝删除：{path}")
    resolved = path.resolve(strict=True)
    target_root = TARGET_EXPECTED.resolve(strict=False)
    downloads_root = DOWNLOADS_EXPECTED.resolve(strict=False)
    if resolved.is_relative_to(target_root):
        managed_root = target_root
    elif (
        resolved.is_relative_to(downloads_root)
        and (
            record.get("quarantined_to_downloads")
            or str(record.get("work_root") or "") == str(downloads_root)
        )
    ):
        managed_root = downloads_root
    else:
        raise RuntimeError(f"待释放音轨不在允许的受管理目录内，拒绝删除：{resolved}")
    relative = resolved.relative_to(managed_root)
    if len(relative.parts) < 2:
        raise RuntimeError(f"待释放音轨不属于作品子目录，拒绝删除：{resolved}")
    expected_work = str(record.get("work_ref") or "")
    if expected_work and relative.parts[0].casefold() != expected_work.casefold():
        raise RuntimeError(f"音轨所在作品目录与导入清单不一致，拒绝删除：{resolved}")
    if resolved.suffix.casefold() not in {".m4a", ".mp3"}:
        raise RuntimeError(f"待释放文件扩展名不在安全音轨范围内：{resolved}")
    fingerprint = record.get("fingerprint")
    if isinstance(fingerprint, dict):
        st = resolved.stat()
        if fingerprint.get("size") is not None and st.st_size != int(fingerprint["size"]):
            raise RuntimeError(f"音轨大小与 Apple Music 导入清单不一致，拒绝删除：{resolved}")
        if fingerprint.get("mtime_ns") is not None and st.st_mtime_ns != int(fingerprint["mtime_ns"]):
            raise RuntimeError(f"音轨修改时间与 Apple Music 导入清单不一致，拒绝删除：{resolved}")
    resolved.unlink()
    logging.info("已释放单首确认上传的本地音轨：%s", resolved)
    return True


def copy_audio_tags_to_retry_m4a(source: Path, destination: Path) -> None:
    """Copy the existing track's Apple Music metadata and cover to a retry M4A."""
    from mutagen.mp4 import MP4, MP4Cover
    from mutagen.mp3 import MP3

    output = MP4(destination)
    if output.tags is None:
        output.add_tags()

    if source.suffix.casefold() == ".m4a":
        original = MP4(source)
        source_tags = original.tags or {}
        for key, value in source_tags.items():
            try:
                output.tags[key] = copy.deepcopy(value)
            except Exception as exc:
                raise RuntimeError(f"无法复制 M4A 元数据 {key!r}：{exc}") from exc
    elif source.suffix.casefold() == ".mp3":
        audio = MP3(source)
        tags = audio.tags or {}

        def frame_text(frame_id: str) -> list[str]:
            frame = tags.get(frame_id)
            values = getattr(frame, "text", []) if frame is not None else []
            return [str(value) for value in values if str(value)]

        frame_map = {
            "TIT2": "©nam", "TALB": "©alb", "TPE1": "©ART", "TPE2": "aART",
            "TCON": "©gen", "TCOM": "©wrt", "TDRC": "©day", "TIT1": "©grp",
        }
        for frame_id, atom in frame_map.items():
            values = frame_text(frame_id)
            if values:
                output.tags[atom] = values

        for frame_id, atom in (("TRCK", "trkn"), ("TPOS", "disk")):
            values = frame_text(frame_id)
            if values:
                match = re.match(r"\s*(\d+)(?:\s*/\s*(\d+))?", values[0])
                if match:
                    output.tags[atom] = [(int(match.group(1)), int(match.group(2) or 0))]

        comments = []
        for frame in tags.getall("COMM") if tags else []:
            comments.extend(str(value) for value in getattr(frame, "text", []) if str(value))
        if comments:
            output.tags["©cmt"] = comments

        pictures = tags.getall("APIC") if tags else []
        if pictures:
            covers = []
            for picture in pictures:
                mime = str(getattr(picture, "mime", "image/jpeg")).lower()
                if mime in {"image/png", "image/x-png"} or bytes(picture.data).startswith(b"\x89PNG"):
                    image_format = MP4Cover.FORMAT_PNG
                else:
                    image_format = MP4Cover.FORMAT_JPEG
                covers.append(MP4Cover(bytes(picture.data), imageformat=image_format))
            output.tags["covr"] = covers
    else:
        raise RuntimeError(f"AAC 重试暂不支持此源格式：{source.suffix}")

    output.save()


def create_apple_music_aac_fallback(
    source_key: str,
    source_record: dict[str, Any],
    manifest: dict[str, Any],
) -> Path:
    """Create a separate AAC/M4A retry asset without modifying the original failed file."""
    source = Path(source_key)
    if not source.is_file() or source.is_symlink():
        raise RuntimeError(f"AAC 重试源文件不存在或不是普通文件：{source}")
    allowed_roots = (
        TARGET_EXPECTED.resolve(strict=False),
        DOWNLOADS_EXPECTED.resolve(strict=False),
    )
    resolved_source = source.resolve(strict=True)
    target_root = next(
        (root for root in allowed_roots if resolved_source.is_relative_to(root)),
        None,
    )
    if target_root is None:
        raise RuntimeError(f"AAC 重试源文件不在受管理的作品目录内：{source}")
    relative = resolved_source.relative_to(target_root)
    if len(relative.parts) < 2 or resolved_source.suffix.casefold() not in {".m4a", ".mp3"}:
        raise RuntimeError(f"AAC 重试源文件路径或格式不安全：{source}")

    existing_fallback = str(source_record.get("aac_fallback_path") or "")
    if existing_fallback:
        existing_path = Path(existing_fallback)
        existing_record = manifest.get(existing_fallback)
        if (
            existing_path.is_file()
            and isinstance(existing_record, dict)
            and existing_record.get("is_apple_aac_fallback")
            and existing_record.get("fallback_for") == source_key
        ):
            return existing_path

    suffix = " [Apple Music AAC]"
    candidate = source.with_name(source.stem + suffix + ".m4a")
    index = 2
    while candidate.exists() and str(candidate.resolve()) not in manifest:
        candidate = source.with_name(source.stem + suffix + f" {index}.m4a")
        index += 1
    candidate_key = str(candidate.resolve())
    existing_record = manifest.get(candidate_key)
    if candidate.exists():
        if (
            isinstance(existing_record, dict)
            and existing_record.get("is_apple_aac_fallback")
            and existing_record.get("fallback_for") == source_key
        ):
            return candidate
        raise RuntimeError(f"AAC 重试目标文件已存在但不属于本任务，拒绝覆盖：{candidate}")

    ffmpeg = shutil.which("ffmpeg")
    ffprobe = shutil.which("ffprobe")
    if not ffmpeg or not ffprobe:
        raise RuntimeError("找不到 ffmpeg/ffprobe，无法生成 Apple Music AAC 重试音轨。")
    source_info = ffprobe_audio_info(ffprobe, source)
    if not source_info or not source_info.get("codec_name"):
        raise RuntimeError(f"ffprobe 无法识别重试源音轨：{source}")

    temp = candidate.with_name(f".{candidate.stem}.converting-{os.getpid()}-{time.time_ns()}.m4a")
    last_detail = ""
    try:
        for bitrate in ("256k", "192k", "128k", "96k"):
            temp.unlink(missing_ok=True)
            try:
                proc = subprocess.run(
                    [
                        ffmpeg, "-nostdin", "-hide_banner", "-loglevel", "error", "-y",
                        "-i", str(source), "-map", "0:a:0", "-vn", "-sn", "-dn",
                        "-map_metadata", "-1", "-c:a", "aac", "-b:a", bitrate,
                        "-movflags", "+faststart", str(temp),
                    ],
                    stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, timeout=3600,
                )
                if proc.returncode != 0 or not temp.is_file() or temp.stat().st_size < 100:
                    last_detail = (proc.stderr or proc.stdout or f"FFmpeg exit={proc.returncode}")[-2000:]
                    continue
                output_info = ffprobe_audio_info(ffprobe, temp)
                if output_info.get("codec_name") != "aac":
                    raise RuntimeError(f"AAC 重试输出编码不是 AAC：{output_info.get('codec_name')!r}")
                for field in ("sample_rate", "channels"):
                    before = source_info.get(field)
                    after = output_info.get(field)
                    if before not in (None, "", 0, "0") and after not in (None, "", 0, "0") and str(before) != str(after):
                        raise RuntimeError(f"AAC 重试改变了 {field}：源={before}，输出={after}")
                if temp.stat().st_size > APPLE_SYNC_FILE_LIMIT_BYTES:
                    last_detail = f"AAC {bitrate} 输出超过单文件上限"
                    continue
                copy_audio_tags_to_retry_m4a(source, temp)
                decode_check = subprocess.run(
                    [ffmpeg, "-nostdin", "-hide_banner", "-v", "error", "-i", str(temp), "-f", "null", "-"],
                    stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, text=True, timeout=3600,
                )
                if decode_check.returncode != 0:
                    raise RuntimeError(f"AAC 重试文件解码验证失败：{(decode_check.stderr or '')[-1500:]}")
                if temp.stat().st_size > APPLE_SYNC_FILE_LIMIT_BYTES:
                    last_detail = f"写入元数据后 AAC {bitrate} 输出超过单文件上限"
                    continue
                os.replace(temp, candidate)
                logging.info(
                    "已为云上传失败音轨生成 Apple Music 兼容 AAC/M4A 重试副本：%s（AAC %s，%s bytes）；原文件未修改。",
                    candidate.name, bitrate, candidate.stat().st_size,
                )
                return candidate
            except Exception as exc:
                last_detail = str(exc)
                logging.warning("AAC 兼容重试生成失败（码率 %s）：%s；%s", bitrate, source.name, exc)
        raise RuntimeError(f"无法生成通过验证的 Apple Music AAC/M4A 重试副本：{source}；{last_detail}")
    finally:
        temp.unlink(missing_ok=True)


def discard_aac_fallback(
    fallback_key: str,
    fallback_record: dict[str, Any],
    manifest: dict[str, Any],
    state: dict[str, Any],
    reason: str,
) -> None:
    """Discard only our failed AAC retry copy; retain the original source audio."""
    safe_unlink_managed_track(fallback_key, fallback_record)
    fallback_record["local_removed"] = True
    fallback_record["discarded_retry"] = True
    fallback_record["deferred_reason"] = reason
    work_id = fallback_record.get("work_id")
    if work_id is not None:
        work_record = state.setdefault("works", {}).get(str(work_id), {})
        tracks = work_record.get("music_tracks", {}) if isinstance(work_record, dict) else {}
        if isinstance(tracks, dict):
            tracks.pop(fallback_key, None)
    original_key = str(fallback_record.get("fallback_for") or "")
    original = manifest.get(original_key)
    if isinstance(original, dict):
        original["aac_fallback_discarded"] = True
        original["deferred_reason"] = reason
        original["cloud_error_checked_at"] = int(time.time())
        successful = {str(x).casefold() for x in USER_CONFIG.UPLOAD_SUCCESS_STATUSES}
        if not original.get("local_removed") and str(original.get("cloud_status", "")).casefold() not in successful:
            original["deferred_upload_error"] = True
    atomic_write_json(MUSIC_MANIFEST_FILE, manifest)
    save_state(state)
    logging.warning("AAC 重试副本仍未能上传，已删除重试副本并保留原始失败音轨：%s；原因：%s", fallback_key, reason)


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def remove_music_library_track(path_text: str, record: dict[str, Any]) -> None:
    """Remove one exact local file-track only when no matching shared track exists."""
    pid = str(record.get("persistent_id") or "")
    if not pid:
        raise RuntimeError(f"移除 Music 曲目之前缺少 persistent ID：{path_text}")
    expected_path = str(Path(path_text).resolve(strict=False))
    metadata_path = expected_path
    if not Path(metadata_path).is_file():
        retry_copy = Path(str(record.get("retry_copy_path") or ""))
        if retry_copy.is_file() and not retry_copy.is_symlink():
            metadata_path = str(retry_copy.resolve())
    shared_matches = query_matching_shared_tracks(metadata_path)
    if shared_matches:
        raise SharedTrackDuplicateDetected(
            f"删除前发现可能已存在的 Apple Music shared track；拒绝删除/重导："
            f"{Path(expected_path).name}；匹配记录={shared_matches}",
            shared_matches,
        )
    try:
        output = run_osascript(
            REMOVE_MUSIC_TRACK_APPLESCRIPT,
            [f"{expected_path}\t{pid}"],
            "从 Apple Music 资料库移除失败曲目",
            timeout=180,
        )
        rows = [line.strip() for line in output.splitlines() if line.strip()]
        if rows not in ([f"{pid}\tdeleted"], [f"{pid}\tnot-found"]):
            raise RuntimeError(f"Music 删除回执不符合预期：{output!r}")
    except Exception as exc:
        # STATUS_APPLESCRIPT searches every Music track class, unlike a local-path
        # query that can only see file tracks. Only a global not-found proves the
        # exact PID disappeared; a shared/cloud-only record must never be mistaken
        # for a successful deletion.
        try:
            remaining_status = query_cloud_statuses([pid]).get(pid, "")
        except Exception as lookup_exc:
            raise RuntimeError(
                f"Music 删除结果不确定，且无法按全部曲目类型核验 Persistent ID；"
                f"保留已校验的副本。删除错误：{exc}；状态核验错误：{lookup_exc}"
            ) from exc
        if remaining_status == "not-found":
            logging.warning("Music 删除调用异常，但已按全部曲目类型确认 Persistent ID 不存在：%s", pid)
            return
        raise RuntimeError(
            f"Music 资料库仍能找到 Persistent ID {pid}（状态={remaining_status or 'unknown'}）；"
            f"拒绝继续重新导入。删除错误：{exc}"
        ) from exc


def copy_cloud_error_retry_file(source_key: str, record: dict[str, Any], attempt: int) -> Path:
    """Make a byte-identical copy and verify it before touching Apple Music."""
    source = Path(source_key)
    existing_text = str(record.get("retry_copy_path") or "")
    if existing_text and int(record.get("retry_copy_attempt") or 0) == attempt:
        existing = Path(existing_text)
        if existing.is_file() and not existing.is_symlink():
            if source.is_file() and sha256_file(existing) != sha256_file(source):
                raise RuntimeError(f"登记的重试副本与源文件内容不一致：{existing}")
            return existing
    if not source.is_file() or source.is_symlink():
        raise RuntimeError(f"Apple Music 重试源文件不存在或不是普通文件：{source}")
    work_root_and_ref_for_path(source)
    if source.suffix.casefold() not in {".m4a", ".mp3"}:
        raise RuntimeError(f"Apple Music 错误重试仅支持 M4A/MP3：{source}")
    destination = source.with_name(f"{source.stem} [Apple Music 重试 {attempt}]{source.suffix}")
    if destination.exists():
        raise RuntimeError(f"重试副本目标已存在但未登记，拒绝覆盖：{destination}")
    temp_copy = destination.with_name(f".{destination.name}.copying-{os.getpid()}")
    try:
        temp_copy.unlink(missing_ok=True)
        shutil.copy2(source, temp_copy)
        if (
            not temp_copy.is_file() or temp_copy.is_symlink()
            or temp_copy.stat().st_size != source.stat().st_size
            or sha256_file(temp_copy) != sha256_file(source)
        ):
            raise RuntimeError(f"Apple Music 重试副本校验失败：{temp_copy}")
        os.replace(temp_copy, destination)
    finally:
        temp_copy.unlink(missing_ok=True)
    record["retry_copy_path"] = str(destination.resolve())
    record["retry_copy_attempt"] = attempt
    record["retry_copy_pending"] = True
    record["retry_copy_sha256"] = sha256_file(destination)
    logging.info("已复制并验证失败音轨：%s → %s（重新上传 %s/%s）。",
                 source.name, destination.name, attempt, APPLE_MUSIC_ERROR_RETRY_ATTEMPTS)
    return destination


def move_work_directory_to_downloads(
    work_ref: str, manifest: dict[str, Any], state: dict[str, Any]
) -> Path:
    """Move one whole RJ folder and rebase its manifest/state paths."""
    if not re.fullmatch(r"(?:RJ|VJ|BJ)\d{6,}", work_ref, flags=re.IGNORECASE):
        raise RuntimeError(f"隔离作品编号异常，拒绝移动目录：{work_ref!r}")
    target_root = TARGET_EXPECTED.resolve(strict=False)
    DOWNLOADS_EXPECTED.mkdir(parents=True, exist_ok=True)
    downloads_root = DOWNLOADS_EXPECTED.resolve(strict=True)
    source_dir = target_root / work_ref
    destination_dir = downloads_root / work_ref
    if source_dir.exists() and destination_dir.exists():
        raise RuntimeError(f"Downloads 已存在同名作品目录，拒绝覆盖或合并：{destination_dir}")
    if source_dir.exists():
        if source_dir.is_symlink() or not source_dir.is_dir():
            raise RuntimeError(f"待隔离作品不是普通目录：{source_dir}")
        resolved_source = source_dir.resolve(strict=True)
        if resolved_source.parent != target_root:
            raise RuntimeError(f"作品目录不是正式目录的直接子目录：{resolved_source}")
        for item in resolved_source.rglob("*"):
            if item.is_symlink():
                raise RuntimeError(f"作品目录内含符号链接，拒绝自动移动：{item}")
        shutil.move(str(resolved_source), str(destination_dir))
    elif not destination_dir.is_dir() or destination_dir.is_symlink():
        raise RuntimeError(f"Music/asmr 和 Downloads 中都找不到可恢复的作品目录：{source_dir}")

    updated: dict[str, Any] = {}
    def rebase(value: Any) -> Any:
        if not isinstance(value, str) or not value:
            return value
        try:
            relative = Path(value).relative_to(source_dir)
        except ValueError:
            return value
        return str(destination_dir / relative)

    for old_key, raw_record in list(manifest.items()):
        new_key = str(rebase(old_key))
        if new_key in updated:
            raise RuntimeError(f"RJ 目录迁移导致 Apple Music 清单路径冲突：{new_key}")
        if isinstance(raw_record, dict):
            for field in (
                "retry_copy_path", "retry_origin_path", "fallback_for",
                "aac_fallback_path", "superseded_by_retry_path",
            ):
                if field in raw_record:
                    raw_record[field] = rebase(raw_record[field])
            if str(raw_record.get("work_ref") or "").casefold() == work_ref.casefold():
                raw_record["work_root"] = str(downloads_root)
                raw_record["quarantined_to_downloads"] = True
        updated[new_key] = raw_record
    manifest.clear()
    manifest.update(updated)
    for work_record in state.get("works", {}).values():
        if not isinstance(work_record, dict):
            continue
        tracks = work_record.get("music_tracks")
        if isinstance(tracks, dict):
            work_record["music_tracks"] = {
                str(rebase(old_path)): pid for old_path, pid in tracks.items()
            }
    atomic_write_json(MUSIC_MANIFEST_FILE, manifest)
    save_state(state)
    logging.warning("Apple Music 最后一次重新上传前，已将整个作品文件夹移动到 Downloads：%s", destination_dir)
    return destination_dir


def _mark_cloud_retry_exhausted(record: dict[str, Any], path_text: str, reason: str) -> None:
    record["retry_exhausted"] = True
    record["retry_exhausted_at"] = int(time.time())
    record["deferred_upload_error"] = True
    record["deferred_upload_pending"] = True
    record["deferred_reason"] = reason
    if not record.get("is_apple_aac_fallback"):
        record["aac_transcode_retry_pending"] = True
        record["manual_review_required"] = False
        record.pop("manual_review_reason", None)
        logging.error(
            "Apple Music 已完成 %s 次原格式重新导入仍失败；将等待其他曲目上传并释放后，"
            "再对最后一次副本执行一次 AAC 兼容重编码：%s；%s",
            APPLE_MUSIC_ERROR_RETRY_ATTEMPTS, path_text, reason,
        )
    else:
        record["manual_review_required"] = True
        record["manual_review_reason"] = reason
        logging.error(
            "Apple Music AAC 兼容重编码后仍失败；保留最后一次资料库记录与 Downloads 文件，"
            "不再自动删除或重试：%s；%s", path_text, reason,
        )


def retry_cloud_error_tracks(
    error_keys: list[str], state: dict[str, Any], asmrone: str
) -> bool:
    """Retry explicit Music cloud errors after all nonterminal uploads have settled."""
    manifest = music_manifest(state)
    candidates = set(error_keys)
    # A crash can occur after import_files_into_music() has checkpointed a new
    # Music persistent ID but before this retry helper annotates the receipt and
    # clears the old record's retry_copy_pending flag. Reconcile that durable receipt
    # first; do not attempt a second delete or re-import the same copy.
    reconciled_receipts = 0
    for source_key, source_record in list(manifest.items()):
        if (
            not isinstance(source_record, dict)
            or not source_record.get("retry_copy_pending")
            or source_record.get("retry_exhausted")
        ):
            continue
        retry_path_text = str(source_record.get("retry_copy_path") or "")
        imported_record = manifest.get(retry_path_text)
        if not isinstance(imported_record, dict) or not imported_record.get("persistent_id"):
            continue
        attempt = int(source_record.get("retry_copy_attempt") or 0)
        if attempt < 1 or attempt > APPLE_MUSIC_ERROR_RETRY_ATTEMPTS:
            raise RuntimeError(f"重试回执恢复时发现次数记录异常：{source_key}")
        source_ref = str(source_record.get("work_ref") or "")
        imported_ref = str(imported_record.get("work_ref") or "")
        if not source_ref or imported_ref.casefold() != source_ref.casefold():
            raise RuntimeError(
                f"重试副本的已保存 Music 回执与原作品编号不一致："
                f"{source_key} → {retry_path_text}"
            )
        retry_path = Path(retry_path_text)
        if retry_path.is_file():
            expected_hash = str(source_record.get("retry_copy_sha256") or "")
            if expected_hash and sha256_file(retry_path) != expected_hash:
                raise RuntimeError(f"已导入的重试副本 SHA-256 与已保存记录不一致：{retry_path}")
        retry_root, retry_ref = work_root_and_ref_for_path(retry_path)
        if retry_ref.casefold() != source_ref.casefold():
            raise RuntimeError(f"重试回执路径不在原作品目录中：{retry_path}")
        imported_record["is_cloud_error_retry"] = True
        imported_record["cloud_error_retry_attempt"] = attempt
        imported_record["retry_origin_path"] = str(
            source_record.get("retry_origin_path") or source_key
        )
        if source_record.get("is_apple_aac_fallback"):
            imported_record["is_apple_aac_fallback"] = True
            imported_record["fallback_for"] = source_record.get("fallback_for")
        imported_record["work_root"] = str(retry_root)
        imported_record["quarantined_to_downloads"] = (
            retry_root == DOWNLOADS_EXPECTED.resolve(strict=False)
        )
        source_record["cloud_error_retry_attempt"] = attempt
        source_record["retry_copy_pending"] = False
        source_record["superseded_by_retry_path"] = retry_path_text
        source_record.pop("retry_final_move_pending", None)
        reconciled_receipts += 1
        logging.warning(
            "恢复已保存的 Apple Music 重试导入回执：%s；第 %s/%s 次；PID=%s；不重复导入。",
            retry_path.name, attempt, APPLE_MUSIC_ERROR_RETRY_ATTEMPTS,
            imported_record.get("persistent_id"),
        )
    if reconciled_receipts:
        atomic_write_json(MUSIC_MANIFEST_FILE, manifest)
        save_state(state)

    changed = bool(reconciled_receipts)
    candidates.update(
        key for key, rec in manifest.items()
        if isinstance(rec, dict) and rec.get("retry_copy_pending")
        and not rec.get("retry_exhausted") and not rec.get("manual_review_required")
    )

    # Check before copying or deleting the old Music entry. Any matching cloud-only
    # shared track, including one whose status cannot be read, pauses this one track.
    checked_candidates: set[str] = set()
    for key in sorted(candidates):
        rec = manifest.get(key)
        if not isinstance(rec, dict) or rec.get("manual_review_required") or rec.get("retry_exhausted"):
            continue
        check_path = key
        if not Path(check_path).is_file():
            retry_copy_text = str(rec.get("retry_copy_path") or "")
            if retry_copy_text and Path(retry_copy_text).is_file():
                check_path = retry_copy_text
        try:
            shared_matches = query_matching_shared_tracks(check_path)
        except SharedTrackCheckFailed as exc:
            mark_shared_track_manual_review(
                key, rec, reason=str(exc), check_failed=True,
            )
            changed = True
            continue
        if shared_matches:
            mark_shared_track_manual_review(
                key, rec,
                reason=(
                    "Music 中已有元数据匹配的 cloud-only shared track；"
                    "为避免重复记录，不自动删除旧条目或重新上传。匹配项："
                    + str(shared_matches)
                ),
                matches=shared_matches,
            )
            changed = True
            continue
        checked_candidates.add(key)
    candidates = checked_candidates

    groups: dict[str, list[str]] = {}
    for key in candidates:
        rec = manifest.get(key)
        if not isinstance(rec, dict) or rec.get("retry_exhausted"):
            continue
        ref = str(rec.get("work_ref") or "")
        if not ref:
            rec["manual_review_required"] = True
            rec["manual_review_reason"] = "失败音轨缺少 RJ 作品编号，无法安全自动重试"
            rec["deferred_upload_error"] = True
            rec["deferred_upload_pending"] = True
            rec["deferred_reason"] = rec["manual_review_reason"]
            continue
        groups.setdefault(ref, []).append(key)

    for work_ref, keys in groups.items():
        prepared: list[tuple[str, dict[str, Any], Path | None, int]] = []
        final_keys: set[str] = set()
        for key in keys:
            rec = manifest.get(key)
            if not isinstance(rec, dict):
                continue
            if rec.get("retry_copy_pending"):
                attempt = int(rec.get("retry_copy_attempt") or 0)
                copy_path = Path(str(rec.get("retry_copy_path") or ""))
                if attempt < 1 or attempt > APPLE_MUSIC_ERROR_RETRY_ATTEMPTS:
                    raise RuntimeError(f"重试次数记录异常：{key}")
                if not copy_path.is_file() or copy_path.is_symlink():
                    raise RuntimeError(f"已登记的重试副本不存在：{copy_path}")
            else:
                previous = int(rec.get("cloud_error_retry_attempt") or 0)
                if previous >= APPLE_MUSIC_ERROR_RETRY_ATTEMPTS:
                    _mark_cloud_retry_exhausted(
                        rec, key,
                        f"连续 {APPLE_MUSIC_ERROR_RETRY_ATTEMPTS} 次重新导入后状态仍为 {rec.get('cloud_status') or 'error'}",
                    )
                    changed = True
                    continue
                attempt = previous + 1
                copy_path = None
            if attempt == APPLE_MUSIC_ERROR_RETRY_ATTEMPTS:
                final_keys.add(key)
            prepared.append((key, rec, copy_path, attempt))
        if not prepared:
            continue

        if final_keys:
            blockers = []
            for other_key, other in manifest.items():
                if (
                    not isinstance(other, dict)
                    or str(other.get("work_ref") or "").casefold() != work_ref.casefold()
                    or other_key in {item[0] for item in prepared}
                    or other.get("local_removed")
                    or other.get("discarded_retry")
                    or other.get("superseded_by_successful_fallback")
                    or other.get("superseded_by_error_retry")
                    or other.get("retry_exhausted")
                ):
                    continue
                if Path(other_key).is_file():
                    blockers.append(other_key)
            if blockers:
                for key in final_keys:
                    rec = manifest[key]
                    reason = (
                        "同一 RJ 文件夹仍有其他未确认且未纳入本次错误重试的音轨；"
                        "为避免搬移后使 Music 路径失效，暂缓最后一次重试：" + str(blockers[:5])
                    )
                    rec["manual_review_required"] = True
                    rec["manual_review_reason"] = reason
                    rec["deferred_upload_error"] = True
                    rec["deferred_upload_pending"] = True
                    rec["deferred_reason"] = reason
                prepared = [item for item in prepared if item[0] not in final_keys]
                final_keys.clear()
                changed = True
                if not prepared:
                    continue

        if final_keys:
            current_root, _ = work_root_and_ref_for_path(Path(prepared[0][0]))
            source_work_dir = current_root / work_ref
            destination = DOWNLOADS_EXPECTED.resolve(strict=False) / work_ref
            if (
                current_root == TARGET_EXPECTED.resolve(strict=False)
                and source_work_dir.exists()
                and destination.exists()
            ):
                for key in final_keys:
                    rec = manifest[key]
                    reason = f"Downloads 已存在同名目录，拒绝覆盖或合并：{destination}"
                    rec["manual_review_required"] = True
                    rec["manual_review_reason"] = reason
                    rec["deferred_upload_error"] = True
                    rec["deferred_upload_pending"] = True
                    rec["deferred_reason"] = reason
                prepared = [item for item in prepared if item[0] not in final_keys]
                final_keys.clear()
                changed = True
                if not prepared:
                    continue

        for key, rec, copy_path, attempt in prepared:
            if copy_path is None:
                copy_path = copy_cloud_error_retry_file(key, rec, attempt)
                atomic_write_json(MUSIC_MANIFEST_FILE, manifest)
                save_state(state)
                changed = True
            if not copy_path.is_file() or copy_path.is_symlink():
                raise RuntimeError(f"重试副本不存在或不安全：{copy_path}")

        safe_prepared: list[tuple[str, dict[str, Any], Path | None, int]] = []
        for key, rec, copy_path, attempt in prepared:
            if not rec.get("retry_removed_from_music"):
                try:
                    remove_music_library_track(key, rec)
                except SharedTrackDuplicateDetected as exc:
                    mark_shared_track_manual_review(
                        key, rec, reason=str(exc), matches=exc.matches,
                    )
                    changed = True
                    continue
                except SharedTrackCheckFailed as exc:
                    mark_shared_track_manual_review(
                        key, rec, reason=str(exc), check_failed=True,
                    )
                    changed = True
                    continue
                old_pid = str(rec.get("persistent_id") or "")
                if old_pid:
                    old_ids = rec.setdefault("previous_persistent_ids", [])
                    if not isinstance(old_ids, list):
                        old_ids = []
                        rec["previous_persistent_ids"] = old_ids
                    if old_pid not in old_ids:
                        old_ids.append(old_pid)
                    rec["removed_persistent_id"] = old_pid
                rec.pop("persistent_id", None)
                rec["retry_removed_from_music"] = True
                rec["retry_removed_from_music_at"] = int(time.time())
                rec["cloud_status"] = "removed-for-cloud-error-retry"
                rec["local_removed"] = True
                rec["superseded_by_error_retry"] = True
                work_id = rec.get("work_id")
                work_record = state.get("works", {}).get(str(work_id)) if work_id is not None else None
                music_tracks = work_record.get("music_tracks") if isinstance(work_record, dict) else None
                if isinstance(music_tracks, dict):
                    music_tracks.pop(key, None)
                if Path(key).exists():
                    safe_unlink_managed_track(key, rec)
                atomic_write_json(MUSIC_MANIFEST_FILE, manifest)
                save_state(state)
                changed = True
            safe_prepared.append((key, rec, copy_path, attempt))
        prepared = safe_prepared
        if not prepared:
            atomic_write_json(MUSIC_MANIFEST_FILE, manifest)
            save_state(state)
            continue
        final_keys.intersection_update({item[0] for item in prepared})

        if final_keys:
            for key in final_keys:
                manifest[key]["retry_final_move_pending"] = True
            atomic_write_json(MUSIC_MANIFEST_FILE, manifest)
            save_state(state)
            move_work_directory_to_downloads(work_ref, manifest, state)

        retry_paths: list[Path] = []
        retry_meta: dict[str, tuple[dict[str, Any], int, str]] = {}
        for old_key, rec, _copy_path, attempt in prepared:
            retry_path = Path(str(rec.get("retry_copy_path") or "")).resolve(strict=False)
            if not retry_path.is_file() or retry_path.is_symlink():
                raise RuntimeError(f"Apple Music 重试副本在导入前丢失：{retry_path}")
            retry_paths.append(retry_path)
            retry_meta[str(retry_path)] = (
                rec, attempt, str(rec.get("retry_origin_path") or old_key)
            )
        import_files_into_music(retry_paths, manifest, state)
        for retry_path in retry_paths:
            retry_key = str(retry_path.resolve())
            imported = manifest.get(retry_key)
            if not isinstance(imported, dict) or not imported.get("persistent_id"):
                raise RuntimeError(f"重试导入没有保存 persistent ID：{retry_path}")
            source_rec, attempt, origin = retry_meta[str(retry_path)]
            imported["is_cloud_error_retry"] = True
            imported["cloud_error_retry_attempt"] = attempt
            imported["retry_origin_path"] = origin
            if source_rec.get("is_apple_aac_fallback"):
                imported["is_apple_aac_fallback"] = True
                imported["fallback_for"] = source_rec.get("fallback_for")
            imported["work_root"] = str(work_root_and_ref_for_path(retry_path)[0])
            imported["quarantined_to_downloads"] = (
                imported["work_root"] == str(DOWNLOADS_EXPECTED.resolve(strict=False))
            )
            source_rec["cloud_error_retry_attempt"] = attempt
            source_rec["retry_copy_pending"] = False
            source_rec["superseded_by_retry_path"] = retry_key
            source_rec.pop("retry_final_move_pending", None)
            atomic_write_json(MUSIC_MANIFEST_FILE, manifest)
            save_state(state)
            logging.warning(
                "Apple Music 失败音轨已重新导入第 %s/%s 次：%s；等待云端状态。",
                attempt, APPLE_MUSIC_ERROR_RETRY_ATTEMPTS, retry_path,
            )
            changed = True
    return changed


def upload_status_has_stalled(
    record: dict[str, Any], status: str, now: float | None = None
) -> bool:
    """Advisory only: report whether a nonterminal Music state has been unchanged for an hour."""
    current = time.time() if now is None else float(now)
    normalized = str(status or "unknown").casefold()
    previous = str(record.get("cloud_status") or "").casefold()
    since = record.get("cloud_status_since_epoch")
    if previous != normalized or not isinstance(since, (int, float)):
        record["cloud_status"] = normalized
        record["cloud_status_since_epoch"] = current
        return False
    return current - float(since) >= UPLOAD_STATUS_STALL_TIMEOUT_SECONDS


def deferred_upload_work_ids(state: dict[str, Any], manifest: dict[str, Any]) -> set[int]:
    """Identify works requiring manual upload or source-audio review; keep them in Marked and skip re-download."""
    result: set[int] = set()
    result.update(_MANUAL_REVIEW_WORK_IDS)
    for work_key, work_record in state.get("works", {}).items():
        if isinstance(work_record, dict) and (
            work_record.get("phase") == "rated"
            or work_record.get("manual_review_required")
            or work_record.get("legacy_reconciliation_required")
            or any(isinstance(row, dict) and not row.get("retry_completed")
                   for row in work_record.get("deferred_conversion_tracks", []))
        ):
            try:
                result.add(int(work_key))
            except (TypeError, ValueError):
                pass
    for path_text, record in manifest.items():
        if not isinstance(record, dict) or record.get("local_removed"):
            continue
        if not Path(path_text).exists():
            continue
        if not (
            record.get("manual_review_required")
            or record.get("deferred_upload_error")
            or record.get("deferred_upload_pending")
            or record.get("deferred_import_failure")
            or record.get("aac_transcode_retry_pending")
        ):
            continue
        work_id = record.get("work_id")
        if work_id is not None:
            try:
                result.add(int(work_id))
            except (TypeError, ValueError):
                pass
    return result


def deferred_upload_local_bytes(manifest: dict[str, Any]) -> int:
    """Logical bytes retained solely because cloud upload has not been confirmed."""
    seen: set[str] = set()
    total = 0
    for path_text, record in manifest.items():
        if not isinstance(record, dict) or path_text in seen:
            continue
        if not (record.get("deferred_upload_error") or record.get("deferred_upload_pending")):
            continue
        if record.get("discarded_retry") or record.get("superseded_by_successful_fallback"):
            continue
        if record.get("is_apple_aac_fallback") and not record.get("deferred_upload_pending"):
            continue
        path = Path(path_text)
        if path.is_file() and not path.is_symlink():
            seen.add(path_text)
            total += path.stat().st_size
    return total




def _mark_deferred_audio_retry_manual(
    record: dict[str, Any], reason: str, *, label: str
) -> None:
    record["retry_exhausted"] = True
    record.pop("deferred_import_retry_pending", None)
    record.pop("aac_transcode_retry_pending", None)
    record.pop("deferred_conversion_source", None)
    record["manual_review_required"] = True
    record["manual_review_reason"] = reason
    record["deferred_upload_error"] = True
    record["deferred_upload_pending"] = True
    record["deferred_reason"] = reason
    record["retry_exhausted_at"] = int(time.time())
    logging.error("%s 重编码重试未通过；保留原始文件和作品 Marked，转人工检查：%s", label, reason)


def _deferred_work_has_unresolved_tracks(
    work_ref: str,
    manifest: dict[str, Any],
    deferred_keys: set[str],
) -> bool:
    """Do not retry one failed track until all other known tracks in its work are released."""
    successful = {str(x).casefold() for x in USER_CONFIG.UPLOAD_SUCCESS_STATUSES}
    for key, item in manifest.items():
        if not isinstance(item, dict) or str(item.get("work_ref") or "").casefold() != work_ref.casefold():
            continue
        if key in deferred_keys:
            continue
        if (
            item.get("discarded_retry")
            or item.get("superseded_by_successful_fallback")
            or item.get("superseded_by_error_retry")
        ):
            continue
        if item.get("local_removed") and str(item.get("cloud_status") or "").casefold() in successful:
            continue
        if not Path(key).exists() and item.get("local_removed"):
            continue
        return True
    return False


def retry_deferred_audio_transcodes(
    state: dict[str, Any], manifest: dict[str, Any], asmrone: str
) -> bool:
    """Once other tracks settle, perform one AAC retry for import/cloud errors and one conversion retry per failed source."""
    deferred_keys = {
        key for key, item in manifest.items()
        if isinstance(item, dict) and (
            item.get("deferred_import_retry_pending")
            or item.get("aac_transcode_retry_pending")
            or item.get("deferred_conversion_source")
        )
    }
    for work_record in state.get("works", {}).values():
        if not isinstance(work_record, dict):
            continue
        source_ref = str(work_record.get("source_ref") or "")
        if source_ref:
            for row in work_record.get("deferred_conversion_tracks", []):
                if isinstance(row, dict) and row.get("path"):
                    deferred_keys.add(str((TARGET_EXPECTED / source_ref / str(row["path"])).resolve(strict=False)))

    changed = False
    # First handle tracks that reached Music but could not be imported, and tracks
    # whose Music Cloud Status remained error after the existing byte-identical retries.
    for source_key, source_record in list(manifest.items()):
        if not isinstance(source_record, dict):
            continue
        import_retry = bool(source_record.get("deferred_import_retry_pending"))
        cloud_retry = bool(source_record.get("aac_transcode_retry_pending"))
        if not (import_retry or cloud_retry):
            continue
        if import_retry and source_record.get("is_apple_aac_fallback"):
            reason = "已经执行过一次 AAC 兼容重编码，但该 AAC 副本仍无法导入；不进行第二次转码。"
            _mark_deferred_audio_retry_manual(source_record, reason, label="AAC 兼容副本")
            original_record = manifest.get(str(source_record.get("fallback_for") or ""))
            if isinstance(original_record, dict):
                _mark_deferred_audio_retry_manual(original_record, reason, label="原始失败音轨")
            retry_work_id = source_record.get("deferred_conversion_retry_work_id")
            retry_rel = str(source_record.get("deferred_conversion_retry_path") or "")
            retry_work = state.get("works", {}).get(str(retry_work_id)) if retry_work_id is not None else None
            if isinstance(retry_work, dict):
                retry_work["manual_review_required"] = True
                retry_work["manual_review_reason"] = reason
                for retry_row in retry_work.get("deferred_conversion_tracks", []):
                    if isinstance(retry_row, dict) and str(retry_row.get("path")) == retry_rel:
                        retry_row["retry_completed"] = True
                        retry_row["retry_failed_at"] = int(time.time())
                        retry_row["retry_error"] = reason
            changed = True
            continue
        attempt_flag = "deferred_import_retry_attempted" if import_retry else "aac_transcode_retry_attempted"
        if source_record.get("manual_review_required") or (
            source_record.get("retry_exhausted") and not (import_retry or cloud_retry)
        ):
            continue
        if source_record.get(attempt_flag):
            recorded_fallback = str(source_record.get("aac_fallback_path") or "")
            recorded_item = manifest.get(recorded_fallback)
            if recorded_fallback and Path(recorded_fallback).is_file() and isinstance(recorded_item, dict):
                if (
                    recorded_item.get("deferred_import_retry_pending")
                    or recorded_item.get("manual_review_required")
                    or recorded_item.get("retry_exhausted")
                ):
                    reason = "AAC 兼容重编码副本本身导入失败或已进入人工检查；恢复时不再重复编码。"
                    _mark_deferred_audio_retry_manual(source_record, reason, label="原始失败音轨")
                    _mark_deferred_audio_retry_manual(recorded_item, reason, label="AAC 重试副本")
                    changed = True
                continue
            # The process may have stopped after recording the attempt but before
            # a retry file was created. Resume the same attempt if no output exists.
            source_record.pop(attempt_flag, None)
        source = Path(source_key)
        if not source.is_file() or source.is_symlink():
            _mark_deferred_audio_retry_manual(
                source_record, f"重编码源文件不存在或不是普通文件：{source}", label="Apple Music 失败音轨"
            )
            changed = True
            continue
        work_ref = str(source_record.get("work_ref") or "")
        if not work_ref or _deferred_work_has_unresolved_tracks(work_ref, manifest, deferred_keys):
            continue

        # Keep the retry pending if the disk cannot hold even one source-sized output.
        try:
            free_bytes = shutil.disk_usage(source.parent).free
            if free_bytes < source.stat().st_size:
                logging.warning(
                    "延后 AAC 重编码仍缺少单曲临时空间：%s；源文件约 %s bytes，当前可用 %s bytes。"
                    "保留原件和待重试状态，下次运行重新检测。",
                    source.name, source.stat().st_size, free_bytes,
                )
                continue
        except OSError as exc:
            logging.warning("无法确认 AAC 重编码临时空间，保留待重试状态：%s；%s", source, exc)
            continue
        source_record[attempt_flag] = True
        source_record["aac_transcode_retry_started_at"] = int(time.time())
        atomic_write_json(MUSIC_MANIFEST_FILE, manifest)
        save_state(state)
        fallback_record: dict[str, Any] | None = None
        try:
            fallback = create_apple_music_aac_fallback(source_key, source_record, manifest)
            fallback_key = str(fallback.resolve())
            fallback_stat = fallback.stat()
            fallback_record = manifest.setdefault(fallback_key, {})
            fallback_record.setdefault("fingerprint", {"size": fallback_stat.st_size, "mtime_ns": fallback_stat.st_mtime_ns})
            fallback_record.setdefault("persistent_id", None)
            fallback_record.setdefault("cloud_status", "not-imported")
            fallback_record.setdefault("work_ref", work_ref)
            fallback_record.setdefault("work_id", source_record.get("work_id"))
            fallback_record.setdefault("work_root", source_record.get("work_root"))
            fallback_record.setdefault("local_removed", False)
            fallback_record.update({
                "is_apple_aac_fallback": True, "fallback_for": source_key,
                "deferred_conversion_retry_work_id": source_record.get("deferred_conversion_retry_work_id"),
                "deferred_conversion_retry_path": source_record.get("deferred_conversion_retry_path"),
            })
            source_record["aac_fallback_path"] = fallback_key
            # If the failed track already has a Music library entry (e.g. three
            # Cloud Status=error retries), remove that exact PID before importing
            # its replacement. The original local file remains untouched.
            old_pid = str(source_record.get("persistent_id") or "")
            if old_pid and not source_record.get("retry_removed_from_music"):
                remove_music_library_track(source_key, source_record)
                previous = source_record.setdefault("previous_persistent_ids", [])
                if not isinstance(previous, list):
                    previous = []
                    source_record["previous_persistent_ids"] = previous
                if old_pid not in previous:
                    previous.append(old_pid)
                source_record["removed_persistent_id"] = old_pid
                source_record.pop("persistent_id", None)
                source_record["retry_removed_from_music"] = True
                source_record["cloud_status"] = "removed-for-aac-transcode"
                work_id_for_source = source_record.get("work_id")
                work_state = state.get("works", {}).get(str(work_id_for_source)) if work_id_for_source is not None else None
                work_tracks = work_state.get("music_tracks") if isinstance(work_state, dict) else None
                if isinstance(work_tracks, dict):
                    work_tracks.pop(source_key, None)
            atomic_write_json(MUSIC_MANIFEST_FILE, manifest)
            save_state(state)
            import_files_into_music([fallback], manifest, state)
            imported = manifest.get(fallback_key)
            if not isinstance(imported, dict) or not imported.get("persistent_id"):
                reason = (
                    "唯一一次 AAC/M4A 兼容重编码副本仍无法导入 Apple Music；"
                    "保留原件和重编码副本，不再自动重试。"
                )
                _mark_deferred_audio_retry_manual(source_record, reason, label="Apple Music 失败音轨")
                if isinstance(imported, dict):
                    _mark_deferred_audio_retry_manual(imported, reason, label="AAC 重试副本")
                changed = True
                continue
            imported["is_apple_aac_fallback"] = True
            imported["fallback_for"] = source_key
            source_record["aac_fallback_path"] = fallback_key
            source_record["deferred_import_retry_pending"] = False
            source_record["aac_transcode_retry_pending"] = False
            source_record["deferred_upload_pending"] = True
            source_record["deferred_reason"] = (
                "AAC 兼容重编码副本已导入；等待 Uploaded/Matched 后才释放原始失败文件。"
            )
            atomic_write_json(MUSIC_MANIFEST_FILE, manifest)
            save_state(state)
            logging.warning(
                "失败曲目已完成一次 AAC/M4A 兼容重编码并重新导入：%s；原件继续保留，"
                "必须等新副本确认 Uploaded/Matched 后才释放。",
                fallback.name,
            )
        except Exception as exc:
            reason = f"AAC/M4A 兼容重编码重试异常：{str(exc)[-1800:]}"
            _mark_deferred_audio_retry_manual(
                source_record, reason, label="Apple Music 失败音轨",
            )
            if isinstance(fallback_record, dict) and not fallback_record.get("persistent_id"):
                _mark_deferred_audio_retry_manual(
                    fallback_record, reason, label="AAC 替换副本",
                )
        changed = True

    # Then retry source formats that failed during the first per-track conversion.
    for work_key, work_record in list(state.get("works", {}).items()):
        if not isinstance(work_record, dict):
            continue
        rows = work_record.get("deferred_conversion_tracks", [])
        if not isinstance(rows, list) or not rows:
            continue
        source_ref = str(work_record.get("source_ref") or "")
        match = re.search(r"(\d+)$", source_ref)
        work_id = int(match.group(1)) if match else None
        work_root = TARGET_EXPECTED.resolve(strict=False) / source_ref
        if not source_ref or not work_root.is_dir() or work_root.is_symlink():
            continue
        source_keys = {
            str((work_root / str(row.get("path") or "")).resolve(strict=False))
            for row in rows if isinstance(row, dict) and row.get("path")
        }
        if _deferred_work_has_unresolved_tracks(source_ref, manifest, deferred_keys | source_keys):
            continue

        for row in list(rows):
            if not isinstance(row, dict) or row.get("retry_completed"):
                continue
            rel = manager_sanitize_path(str(row.get("path") or ""))
            source = work_root / rel
            suffix = source.suffix.casefold()
            resumed_output = source.with_suffix(".m4a")
            already_converted = (
                suffix not in {".m4a", ".mp3"}
                and resumed_output.is_file()
                and not resumed_output.is_symlink()
                and not source.exists()
            )
            if (not source.is_file() or source.is_symlink()) and not already_converted:
                row["retry_attempted"] = True
                row["retry_error"] = f"原始转换源不存在，且没有可恢复的 M4A 输出：{source}"
                row["retry_failed_at"] = int(time.time())
                row["retry_completed"] = True
                work_record["manual_review_required"] = True
                work_record["manual_review_reason"] = row["retry_error"]
                save_state(state)
                changed = True
                continue
            if suffix not in {".m4a", ".mp3"} and not already_converted:
                try:
                    free_bytes = shutil.disk_usage(work_root).free
                    if free_bytes < source.stat().st_size:
                        logging.warning(
                            "转换失败曲目等待空间释放：%s；源文件约 %s bytes，当前可用 %s bytes；"
                            "本次不消耗最终重试次数。",
                            source.name, source.stat().st_size, free_bytes,
                        )
                        continue
                except OSError as exc:
                    logging.warning("无法确认延后转换临时空间，保留待重试状态：%s；%s", source, exc)
                    continue
            row["retry_attempted"] = True
            row["retry_started_at"] = int(time.time())
            save_state(state)
            try:
                if suffix in {".m4a", ".mp3"}:
                    stat = source.stat()
                    source_record = manifest.get(str(source.resolve())) or {
                        "fingerprint": {"size": stat.st_size, "mtime_ns": stat.st_mtime_ns},
                        "persistent_id": None,
                        "cloud_status": "deferred-conversion",
                        "work_ref": source_ref,
                        "work_id": work_id,
                        "work_root": str(work_root.parent),
                        "local_removed": False,
                        "deferred_conversion_source": True,
                    }
                    manifest[str(source.resolve())] = source_record
                    fallback = create_apple_music_aac_fallback(str(source.resolve()), source_record, manifest)
                    fallback_key = str(fallback.resolve())
                    fallback_stat = fallback.stat()
                    fallback_record = manifest.setdefault(fallback_key, {})
                    fallback_record.setdefault("fingerprint", {"size": fallback_stat.st_size, "mtime_ns": fallback_stat.st_mtime_ns})
                    fallback_record.setdefault("persistent_id", None)
                    fallback_record.setdefault("cloud_status", "not-imported")
                    fallback_record.setdefault("work_ref", source_ref)
                    fallback_record.setdefault("work_id", work_id)
                    fallback_record.setdefault("work_root", str(work_root.parent.resolve()))
                    fallback_record.setdefault("local_removed", False)
                    fallback_record.update({
                        "is_apple_aac_fallback": True, "fallback_for": str(source.resolve()),
                        "deferred_conversion_retry_work_id": work_id,
                        "deferred_conversion_retry_path": rel,
                    })
                    source_record["aac_fallback_path"] = fallback_key
                    atomic_write_json(MUSIC_MANIFEST_FILE, manifest)
                    save_state(state)
                    import_files_into_music([fallback], manifest, state)
                    imported = manifest.get(fallback_key)
                    if not isinstance(imported, dict) or not imported.get("persistent_id"):
                        if isinstance(imported, dict):
                            _mark_deferred_audio_retry_manual(
                                imported, "M4A/MP3 曲目的一次 AAC 兼容重编码副本仍无法导入 Apple Music。",
                                label="AAC 重试副本",
                            )
                        raise RuntimeError("M4A/MP3 转换失败曲目的一次 AAC 兼容重编码副本仍无法导入 Apple Music")
                    imported["is_apple_aac_fallback"] = True
                    imported["fallback_for"] = str(source.resolve())
                    source_record["aac_fallback_path"] = fallback_key
                    source_record["deferred_conversion_source"] = False
                    source_record["deferred_upload_pending"] = True
                    source_record["deferred_reason"] = "兼容重编码副本已导入，等待云端确认后释放原件。"
                else:
                    cover_path = download_original_cover(asmrone, int(work_id), work_root)
                    track = {"path": rel}
                    track_number = int(row.get("track_number") or 1)
                    track_total = int(row.get("track_total") or 1)
                    title = str(work_record.get("title") or source_ref)
                    artists = [str(x) for x in work_record.get("artists", []) if str(x)]
                    genre = str(work_record.get("genre") or "")
                    comments = [str(x) for x in work_record.get("comment_additions", []) if str(x)]
                    composer = work_record.get("composer")
                    if not already_converted:
                        output_existed_before = resumed_output.exists()
                        try:
                            apply_audio_metadata_and_cover(
                                work_root, [track], title, artists, genre, cover_path,
                                comments, composer=str(composer) if composer else None,
                                track_number_offset=track_number, track_total=track_total,
                            )
                            finalize_converted_sources(
                                work_root, [track], title, artists, genre, cover_path,
                                comments, composer=str(composer) if composer else None,
                                track_number_offset=track_number, track_total=track_total,
                                remove_cover=False,
                            )
                        except Exception:
                            if (
                                not output_existed_before and resumed_output.is_file()
                                and not resumed_output.is_symlink()
                            ):
                                resumed_output.unlink()
                            raise
                    cover_path.unlink(missing_ok=True)
                    output = resumed_output
                    if not output.is_file():
                        raise RuntimeError(f"转换重试未生成目标 M4A：{output}")
                    output_key = str(output.resolve())
                    output_stat = output.stat()
                    output_record = manifest.setdefault(output_key, {})
                    output_record.setdefault("fingerprint", {"size": output_stat.st_size, "mtime_ns": output_stat.st_mtime_ns})
                    output_record.setdefault("persistent_id", None)
                    output_record.setdefault("cloud_status", "not-imported")
                    output_record.setdefault("work_ref", source_ref)
                    output_record.setdefault("work_id", work_id)
                    output_record.setdefault("work_root", str(work_root.parent.resolve()))
                    output_record.setdefault("local_removed", False)
                    output_record["deferred_conversion_retry_work_id"] = work_id
                    output_record["deferred_conversion_retry_path"] = rel
                    atomic_write_json(MUSIC_MANIFEST_FILE, manifest)
                    save_state(state)
                    import_files_into_music([output], manifest, state)
                    imported = manifest.get(output_key)
                    if not isinstance(imported, dict) or not imported.get("persistent_id"):
                        if isinstance(imported, dict) and imported.get("deferred_import_retry_pending"):
                            row["retry_completed"] = True
                            row["retry_import_deferred"] = True
                            row["retry_completed_at"] = int(time.time())
                            logging.warning(
                                "延后转换已生成并验证 M4A，但首次导入失败；该 M4A 将进入独立的 AAC 导入失败保护流程：%s",
                                output,
                            )
                            save_state(state)
                            changed = True
                            continue
                        raise RuntimeError("转换重试已通过本地验证，但 Apple Music 导入仍失败")
                row["retry_imported"] = True
                row["retry_imported_at"] = int(time.time())
                row["retry_output_path"] = str(
                    (source.with_name(source.stem + " [Apple Music AAC].m4a")
                     if suffix in {".m4a", ".mp3"} else source.with_suffix(".m4a")).resolve()
                )
                logging.warning("转换失败音轨的一次延后重试已通过本地验证并完成导入：%s", rel)
            except Exception as exc:
                row["retry_error"] = str(exc)[-2500:]
                row["retry_failed_at"] = int(time.time())
                row["retry_completed"] = True
                if suffix in {".m4a", ".mp3"}:
                    original_record = manifest.get(str(source.resolve()))
                    if isinstance(original_record, dict):
                        _mark_deferred_audio_retry_manual(
                            original_record, f"原始 M4A/MP3 的唯一 AAC 兼容重编码重试失败：{str(exc)[-1800:]}",
                            label="原始音轨",
                        )
                work_record["manual_review_required"] = True
                work_record["manual_review_reason"] = row["retry_error"]
                logging.error(
                    "转换失败音轨的最终一次重试仍未通过；原件保留并转人工检查：%s；%s",
                    rel, str(exc)[-1200:],
                )
            save_state(state)
            atomic_write_json(MUSIC_MANIFEST_FILE, manifest)
            changed = True

    return changed


def wait_until_uploaded_and_release(state: dict[str, Any], asmrone: str) -> bool:
    """Wait for confirmed upload states; keep unknown/pending tracks active indefinitely.

    Explicit Cloud Status=error tracks retain the existing byte-verified retry workflow.
    Query execution failures wake Music and retry indefinitely. Unknown/pending states
    are never promoted to manual review merely because time passed.
    """
    manifest = music_manifest(state)
    successful = {str(x).casefold() for x in USER_CONFIG.UPLOAD_SUCCESS_STATUSES}
    terminal_error_statuses = {
        "error", "ineligible", "duplicate", "removed", "no longer available", "not-found"
    }
    location_cache: dict[str, list[tuple[str, str]]] = {}

    def probe_locations(path_texts: list[str]) -> None:
        fresh = [
            path for path in dict.fromkeys(path_texts)
            if path not in location_cache and path not in _MANUAL_REVIEW_PROBED_PATHS
        ]
        if not fresh:
            return
        try:
            found = query_tracks_by_location(fresh)
        except Exception as exc:
            found = {
                path: [("", f"location-error:{exc}")]
                for path in fresh
            }
        for path in fresh:
            location_cache[path] = found.get(path, [("", "location-error:查询结果缺失")])
            _MANUAL_REVIEW_PROBED_PATHS.add(path)

    def apply_relocated_track(path_text: str, record: dict[str, Any], pid: str, status: str) -> bool:
        duplicate_path = _manifest_pid_owner(manifest, pid, except_path=path_text)
        if duplicate_path is not None:
            reason = (
                "按本地路径重新识别出的 Persistent ID 已归属于另一条清单路径；"
                f"当前文件={path_text}；已有归属={duplicate_path}；冲突 ID={pid}。"
                "不自动覆盖或重新绑定，保留本地文件并转人工检查。"
            )
            record["conflicting_persistent_id"] = pid
            record["persistent_id_conflict_path"] = duplicate_path
            mark_manual_review(path_text, record, reason)
            logging.error(
                "拒绝将已有 Persistent ID 重新绑定到另一文件：%s；ID=%s；现有归属=%s。",
                path_text, pid, duplicate_path,
            )
            return False

        old_pid = str(record.get("persistent_id") or "")
        if old_pid != pid:
            previous = record.setdefault("previous_persistent_ids", [])
            if not isinstance(previous, list):
                previous = []
                record["previous_persistent_ids"] = previous
            if old_pid and old_pid not in previous:
                previous.append(old_pid)
            record["persistent_id"] = pid
            record["persistent_id_rebound_at"] = int(time.time())
            work_id = record.get("work_id")
            works = state.get("works", {})
            work_record = works.get(str(work_id)) if isinstance(works, dict) and work_id is not None else None
            if isinstance(work_record, dict):
                tracks = work_record.setdefault("music_tracks", {})
                if isinstance(tracks, dict):
                    tracks[path_text] = pid
            logging.warning(
                "已按本地路径重新识别手动导入的 Apple Music 曲目：%s；persistent ID %s → %s；当前状态=%s。",
                Path(path_text).name, old_pid or "(缺失)", pid, status,
            )
        record["cloud_status"] = status
        record["location_reconciled_at"] = int(time.time())
        record.pop("manual_review_required", None)
        record.pop("manual_review_reason", None)
        record.pop("deferred_upload_error", None)
        record.pop("deferred_upload_pending", None)
        record.pop("deferred_reason", None)
        return True

    def mark_manual_review(path_text: str, record: dict[str, Any], reason: str) -> None:
        already_flagged = bool(record.get("manual_review_required"))
        record["manual_review_required"] = True
        record["manual_review_reason"] = reason
        record["deferred_upload_error"] = True
        record["deferred_upload_pending"] = True
        record["deferred_reason"] = reason
        record["manual_review_marked_at"] = record.get("manual_review_marked_at") or int(time.time())
        if not already_flagged:
            logging.warning(
                "音轨进入人工整理隔离：%s；原因：%s。不会继续重复轮询，也不会删除本地文件或移除 Marked；"
                "下次启动脚本时会按本地路径重新核验一次。其他作品继续处理。",
                Path(path_text).name, reason,
            )

    # A fresh process gets one recovery attempt for records isolated by a previous run.
    # This lets a manual re-import be discovered without polling the same stale ID forever.
    old_manual_paths = [
        key for key, value in manifest.items()
        if isinstance(value, dict)
        and value.get("manual_review_required")
        and not value.get("retry_exhausted")
        and not value.get("shared_track_duplicate")
        and not value.get("shared_track_check_failed")
        and not value.get("local_removed")
        and Path(key).is_file()
        and key not in _MANUAL_REVIEW_PROBED_PATHS
    ]
    if old_manual_paths:
        probe_locations(old_manual_paths)
        for key in old_manual_paths:
            record = manifest.get(key)
            if not isinstance(record, dict):
                continue
            matches = location_cache.get(key, [])
            if len(matches) == 1 and matches[0][0]:
                pid, status = matches[0]
                if apply_relocated_track(key, record, pid, status):
                    logging.info(
                        "人工整理记录已在 Music 曲库中重新找到；本轮恢复自动核验：%s（%s）。",
                        Path(key).name, status,
                    )
                else:
                    logging.warning(
                        "人工整理记录虽有路径候选，但其 Persistent ID 已归属于其他清单路径；"
                        "保持隔离并保留本地文件：%s。",
                        Path(key).name,
                    )
            else:
                # Keep it isolated for this process. A new invocation will probe again.
                logging.info(
                    "人工整理记录本轮仍未能按本地路径唯一定位（%s）；保持隔离，不阻塞其他作品。",
                    Path(key).name,
                )

    atomic_write_json(MUSIC_MANIFEST_FILE, manifest)
    save_state(state)

    while True:
        active = {
            key: value for key, value in manifest.items()
            if isinstance(value, dict)
            and not value.get("local_removed")
            and not value.get("discarded_retry")
            and not value.get("superseded_by_successful_fallback")
            and not value.get("superseded_by_error_retry")
            and not value.get("manual_review_required")
            and not value.get("user_excluded_from_music")
            and not value.get("retry_exhausted")
            and not value.get("deferred_import_failure")
            and not value.get("deferred_conversion_source")
        }
        if not active:
            retry_resume_keys = [
                key for key, record in manifest.items()
                if isinstance(record, dict)
                and record.get("retry_copy_pending")
                and not record.get("retry_exhausted")
            ]
            if retry_resume_keys:
                retry_cloud_error_tracks(retry_resume_keys, state, asmrone)
                continue
            if retry_deferred_audio_transcodes(state, manifest, asmrone):
                manifest = music_manifest(state)
                continue
            break

        # Recover interrupted imports where no persistent ID was saved.
        missing_pid_paths: list[Path] = []
        for key, record in active.items():
            if record.get("persistent_id"):
                continue
            path = Path(key)
            if not path.is_file() or path.is_symlink():
                mark_manual_review(key, record, "缺少 persistent ID，且本地源文件不存在或不是普通文件")
                continue
            missing_pid_paths.append(path)

        if missing_pid_paths:
            try:
                logging.warning(
                    "发现 %s 首本地音轨尚无 Apple Music persistent ID；尝试按原路径恢复导入回执。",
                    len(missing_pid_paths),
                )
                import_files_into_music(missing_pid_paths, manifest, state)
            except Exception as exc:
                for path in missing_pid_paths:
                    record = manifest.get(str(path.resolve()))
                    if isinstance(record, dict):
                        mark_manual_review(str(path.resolve()), record, f"恢复 Apple Music 导入回执失败：{exc}")
            atomic_write_json(MUSIC_MANIFEST_FILE, manifest)
            save_state(state)
            continue

        pids = sorted({str(value.get("persistent_id")) for value in active.values() if value.get("persistent_id")})
        if not pids:
            for key, record in active.items():
                mark_manual_review(key, record, "没有可查询的 Apple Music persistent ID")
            atomic_write_json(MUSIC_MANIFEST_FILE, manifest)
            save_state(state)
            break

        try:
            statuses = query_cloud_statuses_with_recovery(pids, state)
        except Exception:
            # A cloud-state query failure is not a track upload failure. Keep every
            # pending record intact and abort the current automation run.
            atomic_write_json(MUSIC_MANIFEST_FILE, manifest)
            save_state(state)
            raise

        # Any terminal/error/not-found PID is reconciled by exact source location.
        # This detects a track the user manually re-imported under a new persistent ID.
        problem_keys: list[str] = []
        for key, record in active.items():
            pid = str(record.get("persistent_id") or "")
            status = statuses.get(pid, "unknown").casefold()
            if (
                status in terminal_error_statuses
                or status.startswith("ambiguous:")
                or status.startswith("read-error:")
                or status.startswith("location-error:")
            ):
                problem_keys.append(key)

        if problem_keys:
            probe_locations(problem_keys)
            for key in problem_keys:
                record = active.get(key)
                if not isinstance(record, dict):
                    continue
                matches = location_cache.get(key, [])
                if len(matches) != 1 or not matches[0][0]:
                    old_status = statuses.get(str(record.get("persistent_id") or ""), "unknown").casefold()
                    if (
                        not matches
                        and old_status == "not-found"
                        and not record.get("retry_removed_from_music")
                        and not record.get("retry_copy_pending")
                    ):
                        mark_user_excluded_from_music(
                            key,
                            record,
                            "Apple Music 已无法按原 Persistent ID 找到曲目，且按原始路径/严格元数据核对也没有曲库记录；"
                            "按用户确认的规则登记为主动排除。",
                        )
                        continue
                    if len(matches) > 1:
                        reason = f"本地路径对应 {len(matches)} 个 Music 曲目，无法安全判断（原状态={old_status}）"
                    elif matches and matches[0][1].startswith("location-error:"):
                        reason = f"按本地路径查询 Music 失败：{matches[0][1]}"
                    else:
                        reason = f"persistent ID 对应状态为 {old_status}，且本地路径在 Music 曲库中找不到唯一曲目"
                    mark_manual_review(key, record, reason)
                    continue

                new_pid, location_status = matches[0]
                if apply_relocated_track(key, record, new_pid, location_status):
                    # Override the stale PID result only after the rebind passes
                    # the global one-PID/one-source-path invariant.
                    statuses[new_pid] = location_status.casefold()

        pending: list[tuple[str, str]] = []
        retry_candidates: list[str] = []
        for key, record in active.items():
            if (
                record.get("local_removed")
                or record.get("discarded_retry")
                or record.get("superseded_by_successful_fallback")
                or record.get("manual_review_required")
                or record.get("user_excluded_from_music")
            ):
                continue
            pid = str(record.get("persistent_id") or "")
            status = statuses.get(pid, str(record.get("cloud_status") or "unknown")).casefold()
            path = Path(key)

            if status in successful:
                record["cloud_status"] = status
                record.pop("error_since_epoch", None)
                record.pop("deferred_upload_error", None)
                record.pop("deferred_upload_pending", None)
                record.pop("deferred_reason", None)
                record.pop("manual_review_required", None)
                record.pop("manual_review_reason", None)
                record["cloud_confirmed_at"] = int(time.time())
                try:
                    safe_unlink_managed_track(key, record)
                    record["local_removed"] = True
                    retry_work_id = record.get("deferred_conversion_retry_work_id")
                    retry_rel = str(record.get("deferred_conversion_retry_path") or "")
                    retry_work = state.get("works", {}).get(str(retry_work_id)) if retry_work_id is not None else None
                    if isinstance(retry_work, dict) and retry_rel:
                        for retry_row in retry_work.get("deferred_conversion_tracks", []):
                            if isinstance(retry_row, dict) and str(retry_row.get("path")) == retry_rel:
                                retry_row["retry_completed"] = True
                                retry_row["retry_completed_at"] = int(time.time())
                                retry_row["retry_output_uploaded"] = True
                except Exception as exc:
                    record["deferred_upload_pending"] = True
                    record["deferred_reason"] = f"上传已确认，但本地单轨释放失败：{exc}"
                    pending.append((key, f"{status}（等待重试本地释放）"))
                    logging.error("音轨已确认上传，但安全释放本地文件失败；保留并重试：%s；%s", key, exc)
                    continue

                if record.get("is_apple_aac_fallback"):
                    original_key = str(record.get("fallback_for") or "")
                    original = manifest.get(original_key)
                    if isinstance(original, dict) and not original.get("local_removed"):
                        try:
                            safe_unlink_managed_track(original_key, original)
                            original["local_removed"] = True
                            original["superseded_by_successful_fallback"] = True
                            original["cloud_status"] = "superseded-by-successful-aac-fallback"
                            for flag in (
                                "deferred_upload_error", "deferred_upload_pending", "deferred_reason",
                                "deferred_import_failure", "deferred_import_retry_pending",
                                "deferred_conversion_source", "aac_transcode_retry_pending",
                                "deferred_import_retry_attempted", "aac_transcode_retry_attempted",
                                "manual_review_required", "manual_review_reason",
                            ):
                                original.pop(flag, None)
                            original["superseded_at"] = int(time.time())
                            logging.info("AAC 重试副本已上传；原始失败文件已安全释放：%s", original_key)
                        except Exception as exc:
                            original["deferred_upload_pending"] = True
                            original["deferred_reason"] = f"AAC 重试已成功，但原始文件释放失败：{exc}"
                            pending.append((original_key, "AAC 已上传（等待重试释放原文件）"))
                            logging.error("AAC 重试已成功，但原始失败文件未能释放：%s；%s", original_key, exc)
                else:
                    fallback_key = str(record.get("aac_fallback_path") or "")
                    fallback = manifest.get(fallback_key) if fallback_key else None
                    if isinstance(fallback, dict) and not fallback.get("local_removed"):
                        fallback_status = statuses.get(str(fallback.get("persistent_id") or ""), "unknown").casefold()
                        if fallback_status not in successful:
                            try:
                                discard_aac_fallback(
                                    fallback_key, fallback, manifest, state,
                                    "原始音轨已经成功上传，无需保留未完成的 AAC 重试副本",
                                )
                            except Exception as exc:
                                logging.warning("原始音轨已成功上传，但未完成 AAC 副本暂时无法清理：%s；%s", fallback_key, exc)
                continue

            # Only genuinely in-flight states stay in the polling set. Terminal
            # states have already had one location reconciliation and are isolated.
            if status == "error":
                retry_candidates.append(key)
                continue
            if status in terminal_error_statuses:
                mark_manual_review(key, record, f"Apple Music 当前曲目状态为 {status}；不进行自动重新上传")
                continue
            if (
                status.startswith("ambiguous:")
                or status.startswith("read-error:")
                or status.startswith("location-error:")
            ):
                mark_manual_review(key, record, f"Apple Music 当前曲目状态为 {status}；交由用户后续整理")
                continue
            record.pop("error_since_epoch", None)
            if upload_status_has_stalled(record, status or "unknown"):
                now_epoch = int(time.time())
                last_notice = record.get("upload_status_stall_notice_epoch")
                if (
                    not isinstance(last_notice, (int, float))
                    or now_epoch - int(last_notice) >= UPLOAD_STATUS_STALL_TIMEOUT_SECONDS
                ):
                    logging.warning(
                        "Apple Music 曲目状态已连续 %s 分钟未变化（%s）：%s。"
                        "这不是失败或完成；不转人工审核、不跳过、不退出 Music，继续轮询直到 Uploaded/Matched。",
                        UPLOAD_STATUS_STALL_TIMEOUT_SECONDS // 60,
                        status or "unknown",
                        Path(key).name,
                    )
                    record["upload_status_stall_notice_epoch"] = now_epoch
            pending.append((key, status or "unknown"))

        atomic_write_json(MUSIC_MANIFEST_FILE, manifest)
        save_state(state)

        # An uploaded AAC fallback may have released its original record in this pass.
        pending = [
            (key, status)
            for key, status in pending
            if isinstance(manifest.get(key), dict)
            and not manifest[key].get("local_removed")
            and not manifest[key].get("discarded_retry")
            and not manifest[key].get("superseded_by_successful_fallback")
            and not manifest[key].get("manual_review_required")
        ]

        if pending:
            success_count = sum(
                1 for record in manifest.values()
                if isinstance(record, dict)
                and str(record.get("cloud_status", "")).casefold() in successful
            )
            logging.info(
                "Apple Music 云端上传进度：%s 首已确认 Uploaded/Matched；当前正常等待 %s 首；"
                "另有 %s 首已隔离待人工整理。正常上传中曲目每 %s 秒继续查询。示例：%s",
                success_count, len(pending),
                sum(1 for record in manifest.values() if isinstance(record, dict) and record.get("manual_review_required")),
                UPLOAD_POLL_SECONDS,
                [(Path(path_text).name, status) for path_text, status in pending[:5]],
            )
            time.sleep(UPLOAD_POLL_SECONDS)
            continue
        if retry_candidates or any(
            isinstance(record, dict) and record.get("retry_copy_pending")
            for record in manifest.values()
        ):
            retry_cloud_error_tracks(retry_candidates, state, asmrone)
            continue
        break

    # Delete a work folder only after every registered track is cloud-safe.
    by_work: dict[str, dict[str, dict[str, Any]]] = {}
    for key, record in manifest.items():
        if not isinstance(record, dict):
            continue
        work_ref = str(record.get("work_ref") or "")
        if work_ref:
            by_work.setdefault(work_ref, {})[key] = record

    for work_ref, track_records in by_work.items():
        effective = [
            record for record in track_records.values()
            if not record.get("discarded_retry")
            and not record.get("superseded_by_successful_fallback")
            and not record.get("superseded_by_error_retry")
        ]
        has_user_exclusions = any(
            record.get("user_excluded_from_music")
            for record in track_records.values()
        )
        if not effective:
            continue
        all_released = all(
            record.get("user_excluded_from_music")
            or record.get("local_removed") or not Path(key).exists()
            for key, record in track_records.items()
            if not record.get("discarded_retry")
            and not record.get("superseded_by_successful_fallback")
            and not record.get("superseded_by_error_retry")
        )
        all_confirmed = all(
            str(record.get("cloud_status", "")).casefold() in successful
            or record.get("user_excluded_from_music")
            or record.get("discarded_retry")
            or record.get("superseded_by_successful_fallback")
            or record.get("superseded_by_error_retry")
            for record in track_records.values()
        )
        if all_released and all_confirmed:
            if has_user_exclusions:
                logging.info(
                    "作品 %s 已有曲目由用户主动排除；保留其本地源文件/作品目录，不做递归删除。",
                    work_ref,
                )
            else:
                try:
                    remove_work_directory(work_ref, track_records)
                    for record in track_records.values():
                        record["local_removed"] = True
                except Exception as exc:
                    logging.warning("作品 %s 的音轨均已释放，但清理剩余目录/附属文件失败；不会阻止其他作品：%s", work_ref, exc)

    atomic_write_json(MUSIC_MANIFEST_FILE, manifest)
    save_state(state)
    finalize_ready_work_removals(state, asmrone)

    retained_bytes = deferred_upload_local_bytes(manifest)
    manual_count = sum(
        1 for record in manifest.values()
        if isinstance(record, dict) and record.get("manual_review_required")
        and not record.get("local_removed")
    )
    if retained_bytes or manual_count:
        logging.warning(
            "本地保留 %s GB 尚未确认上传的源音轨，其中 %s 首已隔离待人工整理；"
            "这些记录不会阻塞其他 Marked 作品，源文件和 Marked 均保留。",
            round(retained_bytes / 1_000_000_000, 3), manual_count,
        )
    return True


def work_has_unresolved_audio_assets(work_ref: str, manifest: dict[str, Any]) -> bool:
    """Allow sidecar JSON/.recover files but block untracked audio and symlinks."""
    return work_directory_has_unresolved_audio(TARGET_EXPECTED / work_ref, manifest)


def finalize_ready_work_removals(state: dict[str, Any], asmrone: str) -> None:
    """Recover the narrow crash window after local files were released but before Marked removal."""
    manifest = music_manifest(state)
    successful = {str(x).casefold() for x in USER_CONFIG.UPLOAD_SUCCESS_STATUSES}
    for work_key, rec in list(state.get("works", {}).items()):
        if not isinstance(rec, dict) or rec.get("phase") != "rated":
            continue
        tracks = rec.get("music_tracks", {})
        if not isinstance(tracks, dict) or not tracks:
            continue
        if rec.get("manual_review_required") or any(
            isinstance(row, dict) and not row.get("retry_completed")
            for row in rec.get("deferred_conversion_tracks", [])
        ):
            continue
        source_ref = str(rec.get("source_ref") or "")
        if source_ref and work_has_unresolved_audio_assets(source_ref, manifest):
            # Sidecar JSON/.recover files may remain; untracked audio or symlinks still block.
            continue
        ready = True
        for path_text, pid in tracks.items():
            item = manifest.get(path_text)
            if not isinstance(item, dict):
                ready = False
                break
            if item.get("user_excluded_from_music"):
                continue
            if item.get("persistent_id") != pid:
                ready = False
                break
            if item.get("discarded_retry") or item.get("superseded_by_successful_fallback"):
                continue
            if not item.get("local_removed") or Path(path_text).exists():
                ready = False
                break
            if str(item.get("cloud_status", "")).casefold() not in successful:
                ready = False
                break
        if ready:
            work_id = int(work_key)
            if bool(USER_CONFIG.REMOVE_MARKED_AFTER_UPLOAD):
                remove_work_from_marked(asmrone, work_id, rec)
                rec.pop("isolate_next_batch", None)
                save_state(state)
                logging.info("恢复完成：作品 %s 的云端音轨已全部上传且本地下载已释放，现已从 Marked 移除。", work_id)


def pending_local_files(
    manifest: dict[str, Any],
    state: dict[str, Any] | None = None,
) -> bool:
    for path_text, record in manifest.items():
        if not isinstance(record, dict):
            continue
        if record.get("user_excluded_from_music"):
            continue
        if (
            record.get("retry_copy_pending")
            and Path(str(record.get("retry_copy_path") or "")).is_file()
        ):
            return True
        if record.get("deferred_import_retry_pending") or record.get("aac_transcode_retry_pending"):
            return True
        if record.get("retry_exhausted"):
            continue
        if not record.get("local_removed") or Path(path_text).exists():
            if not record.get("manual_review_required") and not record.get("deferred_import_failure"):
                record["local_removed"] = False
                return True
    for work_record in (state or {}).get("works", {}).values():
        if not isinstance(work_record, dict):
            continue
        for row in work_record.get("deferred_conversion_tracks", []):
            if not isinstance(row, dict):
                continue
            source_ref = str(work_record.get("source_ref") or "")
            source = TARGET_EXPECTED / source_ref / str(row.get("path") or "")
            if source.is_file() and not row.get("retry_completed"):
                return True
    return False



def select_upload_batch(
    files: list[Path],
    *,
    max_tracks: int = UPLOAD_BATCH_MAX_TRACKS,
    max_bytes: int = UPLOAD_BATCH_MAX_BYTES,
) -> list[Path]:
    """Select a stable-order Music batch capped by track count and bytes.

    If the first track alone exceeds the batch byte target (but passed the existing
    per-file Apple Music size validation), let it occupy one batch by itself.
    """
    if max_tracks < 1 or max_bytes < 1:
        raise ValueError("Apple Music upload batch limits must be positive")
    selected: list[Path] = []
    total_bytes = 0
    for path in files:
        if len(selected) >= max_tracks:
            break
        try:
            size = path.stat().st_size
        except OSError as exc:
            raise RuntimeError(f"无法读取待上传音轨大小：{path}；{exc}") from exc
        if size <= 0:
            raise RuntimeError(f"待上传音轨为空，拒绝加入 Apple Music 批次：{path}")
        if selected and total_bytes + size > max_bytes:
            break
        selected.append(path)
        total_bytes += size
        if len(selected) >= max_tracks or total_bytes >= max_bytes or size > max_bytes:
            break
    return selected


def _music_process_running() -> bool:
    """Check Music.app without sending it an Apple Event that could launch it."""
    result = subprocess.run(
        ["/usr/bin/pgrep", "-x", "Music"],
        text=True,
        capture_output=True,
        timeout=10,
    )
    if result.returncode == 0:
        return True
    if result.returncode == 1:
        return False
    raise RuntimeError(
        f"无法判断 Apple Music 进程状态（pgrep 退出码 {result.returncode}）："
        f"{(result.stderr or result.stdout or '').strip()[-1000:]}"
    )


def _wait_for_music_process(expected_running: bool, timeout_seconds: int, action: str) -> None:
    deadline = time.monotonic() + timeout_seconds
    while True:
        running = _music_process_running()
        if running is expected_running:
            return
        if time.monotonic() >= deadline:
            expected = "启动" if expected_running else "退出"
            raise RuntimeError(
                f"Apple Music 在 {timeout_seconds} 秒内未能正常{expected}；"
                f"已停止自动化，不会强制结束 Music 进程。当前操作：{action}"
            )
        time.sleep(1)


MUSIC_APP_READINESS_APPLESCRIPT = r'''
tell application "Music"
    set libraryName to name of library playlist 1
    set libraryTrackCount to count of tracks of library playlist 1
    return libraryName & (ASCII character 9) & (libraryTrackCount as text)
end tell
'''

MUSIC_CLOUD_LIBRARY_ACTIVITY_APPLESCRIPT = r'''
tell application "Music"
    set libraryTracks to every file track of library playlist 1
    set fileTrackCount to count of libraryTracks
    set cloudStatusCount to 0
    set unknownCount to 0
    set notUploadedCount to 0
    set unrecognizedCount to 0
    set knownStatuses to {"purchased", "matched", "uploaded", "ineligible", "removed", "error", "duplicate", "subscription", "prerelease", "no longer available"}

    -- Music can fail with AppleScript error -1728 when a single stale track
    -- reference is included in a very large property request. Read bounded
    -- batches, then isolate an unreadable item as "unknown" rather than
    -- losing the status of every other file track in the library.
    set batchSize to 100
    repeat with batchStart from 1 to fileTrackCount by batchSize
        set batchEnd to batchStart + batchSize - 1
        if batchEnd > fileTrackCount then set batchEnd to fileTrackCount

        set batchTracks to {}
        repeat with trackIndex from batchStart to batchEnd
            set end of batchTracks to item trackIndex of libraryTracks
        end repeat

        set batchQuerySucceeded to true
        try
            set batchStatuses to cloud status of batchTracks
        on error errorMessage number errorNumber
            if errorNumber is -1728 then
                set batchQuerySucceeded to false
            else
                error errorMessage number errorNumber
            end if
        end try

        if batchQuerySucceeded then
            if (count of batchStatuses) is (batchEnd - batchStart + 1) then
                repeat with statusRef in batchStatuses
                    try
                        set statusText to (contents of statusRef) as text
                    on error
                        set statusText to "unknown"
                    end try
                    set cloudStatusCount to cloudStatusCount + 1
                    if statusText is "unknown" then
                        set unknownCount to unknownCount + 1
                    else if statusText is "not uploaded" then
                        set notUploadedCount to notUploadedCount + 1
                    else
                        set knownStatus to false
                        repeat with knownStatusRef in knownStatuses
                            if statusText is (contents of knownStatusRef as text) then
                                set knownStatus to true
                                exit repeat
                            end if
                        end repeat
                        if not knownStatus then set unrecognizedCount to unrecognizedCount + 1
                    end if
                end repeat
            else
                set batchQuerySucceeded to false
            end if
        end if

        if not batchQuerySucceeded then
            -- A single stale object specifier must not make the whole library
            -- unreadable. Retry this bounded section one track at a time;
            -- only the individual track that still fails becomes "unknown".
            repeat with trackIndex from batchStart to batchEnd
                try
                    set statusText to (cloud status of (item trackIndex of libraryTracks)) as text
                on error
                    set statusText to "unknown"
                end try
                set cloudStatusCount to cloudStatusCount + 1
                if statusText is "unknown" then
                    set unknownCount to unknownCount + 1
                else if statusText is "not uploaded" then
                    set notUploadedCount to notUploadedCount + 1
                else
                    set knownStatus to false
                    repeat with knownStatusRef in knownStatuses
                        if statusText is (contents of knownStatusRef as text) then
                            set knownStatus to true
                            exit repeat
                        end if
                    end repeat
                    if not knownStatus then set unrecognizedCount to unrecognizedCount + 1
                end if
            end repeat
        end if
    end repeat

    if cloudStatusCount is not fileTrackCount then
        error "Music returned an incomplete cloud-status scan"
    end if

    set convertingNow to converting
    return (fileTrackCount as text) & (ASCII character 9) & ¬
        (cloudStatusCount as text) & (ASCII character 9) & ¬
        (unknownCount as text) & (ASCII character 9) & ¬
        (notUploadedCount as text) & (ASCII character 9) & ¬
        (unrecognizedCount as text) & (ASCII character 9) & ¬
        (convertingNow as text)
end tell
'''


def _wait_for_music_readiness(timeout_seconds: int, action: str) -> None:
    """Wait until Music responds to Apple Events and its library playlist is readable."""
    deadline = time.monotonic() + timeout_seconds
    last_error = "Music 进程尚未出现"
    while True:
        if _music_process_running():
            remaining = max(0.0, deadline - time.monotonic())
            probe_timeout = max(
                1,
                min(MUSIC_APP_READY_PROBE_TIMEOUT_SECONDS, int(remaining) or 1),
            )
            try:
                result = subprocess.run(
                    [
                        "/usr/bin/osascript",
                        "-e",
                        MUSIC_APP_READINESS_APPLESCRIPT,
                    ],
                    text=True,
                    capture_output=True,
                    timeout=probe_timeout,
                )
            except (OSError, subprocess.TimeoutExpired) as exc:
                last_error = f"Apple Events/资料库探测失败：{exc}"
            else:
                output = (result.stdout or "").strip()
                if result.returncode == 0:
                    fields = output.split("\t")
                    if (
                        len(fields) == 2
                        and fields[0].strip()
                        and fields[1].strip().isdigit()
                    ):
                        logging.info(
                            "Apple Music 就绪检查通过：Apple Events 已响应，资料库“%s”可读取（%s 首曲目）。",
                            fields[0].strip(),
                            fields[1].strip(),
                        )
                        return
                    last_error = f"Music 返回的资料库信息格式无效：{output!r}"
                else:
                    detail = (result.stderr or result.stdout or "").strip()
                    last_error = (
                        f"Apple Events/资料库探测失败（osascript 退出码 "
                        f"{result.returncode}）：{detail[-1000:]}"
                    )
        else:
            last_error = "Music 进程尚未出现"

        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise RuntimeError(
                f"Apple Music 在 {timeout_seconds} 秒内未进入可用状态；"
                "无法确认应用已响应 Apple Events 且资料库可读取。"
                f"最近检查结果：{last_error}。已停止导入，不会强制结束 Music 进程。"
                f"当前操作：{action}"
            )
        time.sleep(min(MUSIC_APP_READY_POLL_SECONDS, remaining))


def ensure_apple_music_running(
    *, relaunch: bool = False, max_attempts: int = MUSIC_APP_START_RETRY_ATTEMPTS
) -> None:
    """Start/wake Music hidden first, fall back to foreground, and verify its library."""
    attempts = max(1, int(max_attempts))
    last_error = "尚未执行启动检查"

    for attempt in range(1, attempts + 1):
        try:
            process_running = _music_process_running()
        except Exception as exc:
            process_running = False
            logging.warning("无法确认 Apple Music 进程状态；仍将尝试启动：%s", exc)

        if process_running and not relaunch and attempt == 1:
            logging.info("Apple Music 进程已存在；先验证 Apple Events 与资料库是否就绪。")
            try:
                _wait_for_music_readiness(MUSIC_APP_START_TIMEOUT_SECONDS, "检查 Music.app")
                return
            except Exception as exc:
                hidden_error = exc
        else:
            if process_running:
                logging.info(
                    "Apple Music 状态恢复第 %s/%s 次：请求后台重新唤醒应用。",
                    attempt, attempts,
                )
            else:
                logging.info(
                    "Apple Music 当前未运行；第 %s/%s 次尝试后台隐藏启动，不切换当前前台应用。",
                    attempt, attempts,
                )
            try:
                result = subprocess.run(
                    ["/usr/bin/open", "-g", "-j", "-a", "Music"],
                    text=True,
                    capture_output=True,
                    timeout=30,
                )
                if result.returncode != 0:
                    raise RuntimeError(
                        f"后台启动命令失败：{(result.stderr or result.stdout or '').strip()[-1200:]}"
                    )
                readiness_action = "后台唤醒 Music.app" if relaunch else "启动/检查 Music.app"
                _wait_for_music_readiness(MUSIC_APP_START_TIMEOUT_SECONDS, readiness_action)
                return
            except Exception as exc:
                hidden_error = exc

        logging.warning(
            "Apple Music 后台启动/唤醒未成功（第 %s/%s 次）；改为尝试前台启动。原因：%s",
            attempt, attempts, hidden_error,
        )
        try:
            result = subprocess.run(
                ["/usr/bin/open", "-a", "Music"],
                text=True,
                capture_output=True,
                timeout=30,
            )
            if result.returncode != 0:
                raise RuntimeError(
                    f"前台启动命令失败：{(result.stderr or result.stdout or '').strip()[-1200:]}"
                )
            _wait_for_music_readiness(MUSIC_APP_START_TIMEOUT_SECONDS, "前台启动 Music.app")
            logging.info("Apple Music 已通过前台启动恢复就绪。")
            return
        except Exception as exc:
            last_error = f"后台启动/唤醒失败：{hidden_error}；前台启动失败：{exc}"
            logging.warning(
                "Apple Music 第 %s/%s 次启动尝试仍未就绪；保留所有音轨和曲库记录：%s",
                attempt, attempts, last_error,
            )
            if attempt < attempts:
                time.sleep(MUSIC_STATUS_QUERY_RECOVERY_DELAY_SECONDS)

    raise RuntimeError(
        f"Apple Music 连续 {attempts} 次后台启动/前台回退后仍未进入就绪状态；"
        f"本次操作停止且不会导入或释放任何音轨。最后错误：{last_error}"
    )


def query_music_library_cloud_activity() -> dict[str, int | bool]:
    """Read cloud status for every library track without using System Events or UI scripting."""
    try:
        result = subprocess.run(
            ["/usr/bin/osascript", "-e", MUSIC_CLOUD_LIBRARY_ACTIVITY_APPLESCRIPT],
            text=True,
            capture_output=True,
            timeout=MUSIC_CLOUD_IDLE_QUERY_TIMEOUT_SECONDS,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise RuntimeError(f"读取 Apple Music 全库云端状态失败：{exc}") from exc

    if result.returncode != 0:
        detail = (result.stderr or result.stdout or "").strip()[-1500:]
        raise RuntimeError(
            "读取 Apple Music 全库云端状态失败；不会请求退出 Music："
            f"{detail or f'osascript 退出码 {result.returncode}'}"
        )

    fields = (result.stdout or "").strip().split("\t")
    if len(fields) != 6:
        raise RuntimeError(
            f"Apple Music 全库云端状态回执不完整：预期 6 个字段，实际 {len(fields)} 个；"
            "不会请求退出 Music。"
        )

    try:
        file_track_count, cloud_status_count, unknown_count, not_uploaded_count, unrecognized_count = (
            int(value) for value in fields[:5]
        )
    except ValueError as exc:
        raise RuntimeError(
            f"Apple Music 全库云端状态数量不是有效整数：{fields!r}；不会请求退出 Music。"
        ) from exc

    converting_text = fields[5].strip().casefold()
    if converting_text not in {"true", "false"}:
        raise RuntimeError(
            f"Apple Music converting 状态无法识别：{fields[5]!r}；不会请求退出 Music。"
        )
    if min(
        file_track_count,
        cloud_status_count,
        unknown_count,
        not_uploaded_count,
        unrecognized_count,
    ) < 0 or cloud_status_count != file_track_count:
        raise RuntimeError(
            f"Apple Music 全库状态数量不一致或为负数：{fields!r}；不会请求退出 Music。"
        )
    if unknown_count + not_uploaded_count + unrecognized_count > cloud_status_count:
        raise RuntimeError(
            f"Apple Music 全库待确认状态数量超过曲目总数：{fields!r}；不会请求退出 Music。"
        )

    return {
        "file_track_count": file_track_count,
        "cloud_status_count": cloud_status_count,
        "unknown_count": unknown_count,
        "not_uploaded_count": not_uploaded_count,
        "unrecognized_count": unrecognized_count,
        "converting": converting_text == "true",
    }


def wait_for_music_cloud_library_idle() -> None:
    """Wait indefinitely for stable full-library idle; transient failures never end automation."""
    clean_samples = 0
    previous_library_count: int | None = None
    required_samples = MUSIC_CLOUD_IDLE_REQUIRED_SAMPLES
    recovery_attempts = 0

    while clean_samples < required_samples:
        try:
            activity = query_music_library_cloud_activity()
        except Exception as exc:
            clean_samples = 0
            previous_library_count = None
            recovery_attempts += 1
            delay = min(
                60,
                max(1, MUSIC_STATUS_QUERY_RECOVERY_DELAY_SECONDS)
                * (2 ** min(recovery_attempts - 1, 5)),
            )
            logging.error(
                "Apple Music 全库云端状态查询第 %s 次失败；保持 Music 运行，"
                "不退出、不开始下一批，持续尝试恢复（%s 秒后重试）。原因：%s",
                recovery_attempts, delay, exc,
            )
            try:
                ensure_apple_music_running(relaunch=True, max_attempts=1)
            except Exception as launch_exc:
                logging.error(
                    "Music 尚未恢复到 Apple Events 与资料库可读取状态；"
                    "不会终止自动化，将继续启动/唤醒：%s",
                    launch_exc,
                )
            time.sleep(delay)
            continue

        recovery_attempts = 0
        library_count = int(activity["file_track_count"])
        unknown_count = int(activity["unknown_count"])
        not_uploaded_count = int(activity["not_uploaded_count"])
        unrecognized_count = int(activity["unrecognized_count"])
        converting = bool(activity["converting"])

        blockers = unknown_count + not_uploaded_count + unrecognized_count
        if blockers or converting:
            clean_samples = 0
            logging.warning(
                "Apple Music 全库云端任务尚未确认空闲：本地文件曲目总数=%s，unknown=%s，"
                "not uploaded=%s，未识别状态=%s，Music converting=%s。"
                "保持 Music 运行；%s 秒后重新检查。",
                library_count,
                unknown_count,
                not_uploaded_count,
                unrecognized_count,
                converting,
                MUSIC_CLOUD_IDLE_POLL_SECONDS,
            )
        else:
            if previous_library_count is None or library_count != previous_library_count:
                clean_samples = 1
            else:
                clean_samples += 1
            logging.info(
                "Apple Music 全库云端状态检查通过：%s/%s 次连续空闲检查；"
                "本地文件曲目=%s，未上传/未知/未识别状态=0，converting=false。",
                clean_samples,
                required_samples,
                library_count,
            )

        previous_library_count = library_count
        if clean_samples < required_samples:
            time.sleep(MUSIC_CLOUD_IDLE_POLL_SECONDS)


def quit_apple_music_normally() -> None:
    """Send a normal Music quit event only after the full-library idle gate passes."""
    try:
        result = subprocess.run(
            ["/usr/bin/osascript", "-e", 'tell application "Music" to quit'],
            text=True,
            capture_output=True,
            timeout=MUSIC_APP_QUIT_TIMEOUT_SECONDS,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        if not _music_process_running():
            logging.info("Apple Music 在正常退出请求等待期间已自行退出。")
            return
        raise RuntimeError(
            "Apple Music 正常退出请求超时或执行失败；Music 仍在运行，"
            "不会强制结束进程，也不会开始下一批。"
            f"详情：{exc}"
        ) from exc

    if result.returncode != 0:
        if not _music_process_running():
            logging.info("Apple Music 已退出；正常退出脚本返回非零，但进程确认已结束。")
            return
        detail = (result.stderr or result.stdout or "").strip()[-1500:]
        raise RuntimeError(
            "Apple Music 正常退出请求失败；Music 仍在运行，不会强制结束进程或开始下一批："
            f"{detail or f'osascript 退出码 {result.returncode}'}"
        )

    _wait_for_music_process(False, MUSIC_APP_QUIT_TIMEOUT_SECONDS, "退出 Music.app")


def restart_apple_music_after_batch() -> None:
    """Quit Music only after every library track has shown a stable cloud-idle state."""
    if not _music_process_running():
        logging.info("当前批次结束时 Apple Music 已不在运行，无需退出。")
        return

    # The full-library Music dictionary scan is read-only and needs no Accessibility
    # permission. Any pending, unknown, unrecognized, or unreadable status blocks quit.
    wait_for_music_cloud_library_idle()
    quit_apple_music_normally()
    logging.info("Apple Music 全库云端状态已稳定空闲，现已正常退出；可以开始下一批。")


def batch_track_confirmed_and_released(path: Path, manifest: dict[str, Any]) -> bool:
    """Require cloud success and verified local release for this batch's source track."""
    successful = {str(value).casefold() for value in USER_CONFIG.UPLOAD_SUCCESS_STATUSES}
    source_path = path.resolve(strict=False)
    candidate_keys = [str(source_path)]
    try:
        relative = source_path.relative_to(TARGET_EXPECTED.resolve(strict=False))
        moved_path = DOWNLOADS_EXPECTED.resolve(strict=False) / relative
        candidate_keys.append(str(moved_path))
    except ValueError:
        pass

    current_key = next((key for key in candidate_keys if key in manifest), None)
    if current_key is None:
        return False
    visited: set[str] = set()
    while current_key:
        if current_key in visited:
            return False
        visited.add(current_key)
        record = manifest.get(current_key)
        if not isinstance(record, dict):
            return False
        if record.get("superseded_by_successful_fallback"):
            return True
        retry_key = str(record.get("superseded_by_retry_path") or "")
        if retry_key:
            current_key = retry_key
            continue
        status = str(record.get("cloud_status") or "").casefold()
        return (
            status in successful
            and bool(record.get("local_removed"))
            and not Path(current_key).exists()
        )
    return False


def import_and_release_upload_batches(
    files: list[Path],
    manifest: dict[str, Any],
    state: dict[str, Any],
    asmrone: str,
    *,
    max_tracks: int = UPLOAD_BATCH_MAX_TRACKS,
    max_bytes: int = UPLOAD_BATCH_MAX_BYTES,
) -> tuple[int, bool]:
    """Import a small batch and never release/advance an unconfirmed track."""
    remaining = list(files)
    batch_number = 0
    while remaining:
        batch = select_upload_batch(remaining, max_tracks=max_tracks, max_bytes=max_bytes)
        if not batch:
            raise RuntimeError("Apple Music 小批次选择结果为空，但仍有待处理音轨；保留现场并交由常驻监督器重试。")
        batch_number += 1
        batch_bytes = sum(path.stat().st_size for path in batch)
        oversized_single = len(batch) == 1 and batch_bytes > max_bytes
        logging.info(
            "Apple Music 小批次 %s：%s 首，合计 %.3f GB%s；上限为 %s 首或 %.3f GB（先达到者生效）。",
            batch_number,
            len(batch),
            batch_bytes / 1_000_000_000,
            "；单首音轨超过批次容量目标，因此独占本批次" if oversized_single else "",
            max_tracks,
            max_bytes / 1_000_000_000,
        )
        ensure_apple_music_running()
        import_files_into_music(batch, manifest, state)
        wait_until_uploaded_and_release(state, asmrone)
        manifest = music_manifest(state)

        unresolved = [
            path for path in batch
            if not batch_track_confirmed_and_released(path, manifest)
        ]
        if unresolved:
            logging.error(
                "Apple Music 小批次 %s 仍有 %s 首未同时确认 Uploaded/Matched 并安全释放：%s。"
                "本批次保持原状，Music 不退出、不开始下一批；由常驻主循环继续核验。",
                batch_number, len(unresolved), [path.name for path in unresolved[:10]],
            )
            return batch_number, False

        # Only quit Music after every track in this exact batch is confirmed and
        # locally released. A full-library idle scan is an additional gate, never
        # a substitute for the per-batch PID confirmation above.
        restart_apple_music_after_batch()
        remaining = [
            path for path in remaining
            if not batch_track_confirmed_and_released(path, manifest)
        ]

    logging.info("当前可导入音轨均已确认 Uploaded/Matched 并完成本地释放。")
    return batch_number, True


def batch_main() -> int:
    setup_logging()
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    lock_handle = acquire_run_lock()
    parser = argparse.ArgumentParser(description="ASMR Marked batch download, Apple Music upload and local release")
    parser.add_argument("--dry-run", action="store_true", help="只检查队列和队首作品，不下载或修改任何内容")
    parser.add_argument("--max-works", type=int, default=0, help="调试限制；0 表示按容量循环")
    parser.add_argument("--once", action="store_true", help="只跑一个容量批次，完成后退出")
    parser.add_argument("--repair-artists", type=int, metavar="WORK_ID", help="只修复指定作品的多艺人标签和已导入的 Music 曲目，不下载或评分")
    parser.add_argument("--resume-cleanup-only", action="store_true", help="只恢复已上传曲目的本地移除和 Marked 收尾，不下载或处理新作品")
    parser.add_argument("--mark-rated-listened", action="store_true", help="读取账号全部评价记录，将所有有个人评分且尚未听过的作品标记为 listened；默认仅预览")
    parser.add_argument("--apply", action="store_true", help="与 --mark-rated-listened 一起使用时，实际写入云端已听状态")
    args = parser.parse_args()
    if args.max_works < 0:
        fail("--max-works 不能小于 0。")
    if args.apply and not args.mark_rated_listened:
        fail("--apply 只能与 --mark-rated-listened 一起使用。")
    if args.mark_rated_listened and (args.dry_run or args.once or args.max_works or args.repair_artists is not None or args.resume_cleanup_only):
        fail("--mark-rated-listened 不能与其他运行模式参数组合。")
    if args.resume_cleanup_only and (args.repair_artists is not None or args.dry_run or args.once or args.max_works):
        fail("--resume-cleanup-only 不能与 --repair-artists、--dry-run、--once 或 --max-works 同时使用。")
    try:
        if args.mark_rated_listened:
            os.environ["PATH"] = f"{HOME}/.local/bin:/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin:" + os.environ.get("PATH", "")
            asmrone = shutil.which("asmrone")
            if not asmrone:
                fail("找不到 asmrone 命令。请先安装 asmrone CLI。")
            manager_cfg = read_toml(MANAGER_CONFIG)
            asmrone_cfg = read_toml(ASMRONE_CONFIG)
            if str(asmrone_cfg.get("mirror", "mirror-200")).lower() not in {"mirror-200", "200", "latest"}:
                fail('asmrone mirror 必须设为 "mirror-200"。')
            username = ensure_asmrone_login(asmrone, manager_cfg)
            api_base = get_api_base(asmrone_cfg)
            token = read_bearer_token(username, api_base)
            logging.info("账号校验通过；开始%s批量标记。", "实际" if args.apply else "预览")
            return mark_all_rated_as_listened(api_base, token, apply=args.apply)

        asmr, asmrone, aria2c = commands()
        if not shutil.which("ffmpeg") or not shutil.which("ffprobe"):
            fail("找不到 ffmpeg 或 ffprobe；请先 brew install ffmpeg。")
        TARGET_EXPECTED.mkdir(parents=True, exist_ok=True)
        manager_cfg = read_toml(MANAGER_CONFIG)
        if not args.dry_run:
            wait_for_legacy_staging_aria2_tasks(manager_cfg, LEGACY_STAGING_PATHS)
            migrate_legacy_staging_workdirs(LEGACY_STAGING_PATHS, TARGET_EXPECTED)
        sync_manager_download_path(
            MANAGER_CONFIG, TARGET_EXPECTED, LEGACY_STAGING_PATHS
        )
        manager_cfg = read_toml(MANAGER_CONFIG)
        asmrone_cfg = read_toml(ASMRONE_CONFIG)
        download_path = expand_path(str(manager_cfg.get("download_path", "")))
        storage_path = expand_path(str(manager_cfg.get("storage_path", "")))
        if download_path != TARGET_EXPECTED.resolve():
            fail(f"ASMRManager download_path 必须设置为 {TARGET_EXPECTED}，当前为 {download_path}")
        if storage_path != TARGET_EXPECTED.resolve():
            fail(f"ASMRManager storage_path 必须设置为 {TARGET_EXPECTED}，当前为 {storage_path}")
        if str(manager_cfg.get("download_method", "")).lower() != "aria2":
            fail('ASMRManager download_method 必须是 "aria2"。')
        if bool(manager_cfg.get("fetch_cover", False)):
            fail("ASMRManager fetch_cover 必须为 false；封面由 ASMR.one 主封面接口获取。")
        if str(asmrone_cfg.get("mirror", "mirror-200")).lower() not in {"mirror-200", "200", "latest"}:
            fail('asmrone mirror 必须设为 mirror-200。')
        username = ensure_asmrone_login(asmrone, manager_cfg)
        api_base = get_api_base(asmrone_cfg)
        read_bearer_token(username, api_base)
        state = load_state()
        manifest = music_manifest(state)

        if args.repair_artists is not None:
            if args.repair_artists <= 0 or args.dry_run or args.once or args.max_works:
                fail("--repair-artists 需要正数作品 ID，且不能与 --dry-run、--once 或 --max-works 同时使用。")
            repair_work_artists(asmrone, args.repair_artists, state, manifest)
            return 0

        if args.dry_run:
            metadata, items = playlist_snapshot(asmrone)
            used = total_target_bytes(TARGET_EXPECTED) if TARGET_EXPECTED.exists() else 0
            logging.info("DRY RUN：Marked=%s；共享占用（正式音频+暂存）=%s/%s bytes。", len(items), used, LIMIT_BYTES)
            if items:
                sample_id = get_work_id(items[0])
                sample_work, sample_tracks = fetch_work(asmrone, sample_id)
                chosen = select_audio_tracks(sample_tracks)
                logging.info("队首作品 %s：年龄分级=%r；流派=%s；选择音轨=%s；格式=%s。",
                             sample_id, get_key(sample_work, "age_category_string", "ageCategoryString"),
                             genre_from_age_category(sample_work, sample_id), len(chosen),
                             sorted({Path(str(t.get("path", ""))).suffix.lower() for t in chosen}))
            logging.info("DRY RUN 完成：未下载、导入、评分、移除或修改文件。")
            return 0

        manager_cfg = sync_manager_no_se_filter(MANAGER_CONFIG)
        filters = manager_cfg.get("filename_filters", [])
        validate_manager_filename_filters(filters)

        reconcile_legacy_rated_work_records(asmrone, state, manifest)
        manifest = music_manifest(state)
        finalize_ready_work_removals(state, asmrone)

        # Dedicated recovery mode: finish only already-imported cloud uploads.
        # It exits before opening aria2 or taking a new Marked item.
        if args.resume_cleanup_only:
            if not pending_local_files(manifest, state):
                logging.info("没有待完成的本地下载释放任务；不处理新作品。")
                return 0
            logging.info("仅恢复已上传曲目的本地下载释放和 Marked 收尾；不会下载或导入新作品。")
            wait_until_uploaded_and_release(state, asmrone)
            logging.info("现有批次的本地下载释放与 Marked 收尾流程已完成。")
            return 0

        # First reconcile prior uploads. The script keeps polling until every active
        # track is confirmed Uploaded/Matched before opening the next download batch.
        if pending_local_files(manifest, state):
            logging.info("发现上次批次仍有本地音轨；先持续核验云端状态，未确认上传的曲目不会被跳过或删除。")
            wait_until_uploaded_and_release(state, asmrone)
            manifest = music_manifest(state)

        # Previous cloud-upload failures are reconciled above until they reach
        # Uploaded/Matched; the old 15 GB quarantine threshold no longer aborts a run.

        # Convert legacy WAV files already in the target before importing them.
        convert_legacy_wavs(state)

        # Drain pre-existing formal-directory audio one track at a time before
        # the next Marked download. New work never accumulates behind old uploads.
        existing_formal_audio = list_local_audio_files(manifest, state)
        if existing_formal_audio:
            logging.info(
                "发现正式目录已有 %s 首待上传/释放音轨；按配置分批处理完毕，再开始新的 Marked 音轨。",
                len(existing_formal_audio),
            )
            _drained_count, drained_confirmed = import_and_release_upload_batches(
                existing_formal_audio,
                manifest,
                state,
                asmrone,
                max_tracks=UPLOAD_BATCH_MAX_TRACKS,
                max_bytes=UPLOAD_BATCH_MAX_BYTES,
            )
            manifest = music_manifest(state)
            if not drained_confirmed:
                logging.warning(
                    "已有正式目录音轨尚未全部确认 Uploaded/Matched 并释放；"
                    "本轮不开始任何新音轨，保留所有文件和 Marked。"
                )
                return 0

        total_processed = 0
        download_skipped_this_run: set[int] = set()
        capacity_skipped_this_run: set[int] = set()
        while True:
            metadata, items = playlist_snapshot(asmrone)
            logging.info(
                "当前 Marked 队列：%s 部作品；RJ 正式文件与逐作品转换临时文件共用 %s GB 总容量；"
                "不设独立临时区容量上限。",
                len(items), USER_CONFIG.CAPACITY_LIMIT_GB,
            )
            if not items:
                # Queue is empty: still import any pre-existing files not yet registered.
                files = list_local_audio_files(manifest, state)
                if files:
                    _batch_count, all_confirmed = import_and_release_upload_batches(
                        files, manifest, state, asmrone
                    )
                    manifest = music_manifest(state)
                    if not all_confirmed:
                        logging.warning("当前批次存在未确认音轨；已安全暂停，不继续导入。")
                        return 0
                logging.info("Marked 队列为空；已登记音轨均已处理，或仅剩待恢复隔离项。")
                return 0

            deferred_ids = deferred_upload_work_ids(state, manifest)
            processable_items = filter_processable_items(
                items, deferred_ids, download_skipped_this_run | capacity_skipped_this_run
            )
            recoverable_first = ready_staged_work_items(
                processable_items, state, STAGING_EXPECTED,
                allow_conversion=True, target=TARGET_EXPECTED,
            )
            if recoverable_first:
                recoverable_ids = {get_work_id(row) for row in recoverable_first}
                processable_items = recoverable_first + [
                    row for row in processable_items
                    if get_work_id(row) not in recoverable_ids
                ]
                logging.info(
                    "优先恢复 %s 部已有 RJ 下载/转换任务；先处理本地音轨，再启动新下载。",
                    len(recoverable_first),
                )
            if not processable_items:
                leftover_files = list_local_audio_files(manifest, state)
                if leftover_files:
                    logging.info(
                        "当前没有可下载队列作品，但正式目录仍有 %s 首可导入音轨；"
                        "先完成 Apple Music 小批量上传与本地释放。",
                        len(leftover_files),
                    )
                    _drain_count, drain_confirmed = import_and_release_upload_batches(
                        leftover_files, manifest, state, asmrone
                    )
                    manifest = music_manifest(state)
                    if not drain_confirmed:
                        logging.warning("正式目录仍有未确认音轨；安全暂停，不处理暂存中的其他作品。")
                        return 0
                    capacity_skipped_this_run.clear()
                    if args.once or args.max_works:
                        logging.info("调试限制达到；已完成现有音轨释放，按要求退出。")
                        return 0
                    continue
                if download_skipped_this_run:
                    logging.warning(
                        "本轮已跳过 %s 部暂时无法恢复的作品；所有暂存音频与 .aria2 控制文件均保留。"
                        "这些作品不会在本轮重复处理，下次重新启动自动化时会再次检测。",
                        len(download_skipped_this_run),
                    )
                if capacity_skipped_this_run:
                    logging.warning(
                        "本轮有 %s 部作品因剩余正式目录容量不足而暂缓；"
                        "已完成的暂存内容全部保留，下次运行会在释放空间后重新尝试。",
                        len(capacity_skipped_this_run),
                    )
                if deferred_ids:
                    retained_bytes = deferred_upload_local_bytes(manifest)
                    logging.warning(
                        "当前 Marked 中剩余作品均为云上传失败/待恢复隔离项；不重复下载，也不移除 Marked。"
                        "保留源文件 %.3f GB；本轮正常结束。",
                        retained_bytes / 1_000_000_000,
                    )
                return 0

            batch_start_used = total_target_bytes(TARGET_EXPECTED)
            # Shared usage includes both formal work folders and nested staging.
            shared_capacity_reached = batch_start_used >= LIMIT_BYTES
            if shared_capacity_reached:
                logging.warning(
                    "共享目录（正式音频+暂存）已达到容量上限：%s/%s bytes；"
                    "本轮只允许上传释放现有音频或恢复已有安全暂存作品。",
                    batch_start_used, LIMIT_BYTES,
                )

            batch_processed = 0
            capacity_hit = False
            disk_space_deferred_id: int | None = None

            staged_bytes, physical_free_bytes, shared_used_bytes = storage_pressure_snapshot(STAGING_EXPECTED)
            storage_pressure_mode = (
                shared_capacity_reached
                or should_pause_new_downloads(
                    staged_bytes, physical_free_bytes, shared_used_bytes
                )
            )
            isolated_work_id: int | None = None

            if storage_pressure_mode:
                uploadable_now = list_local_audio_files(manifest, state)
                if uploadable_now:
                    # Existing formal-directory files are the only safe way to reclaim
                    # space now. Do not start/continue another work before draining them.
                    max_items = []
                    logging.warning(
                        "存储保护已触发：RJ 共享占用=%.3f/%.3f GB，物理可用=%.3f GB（最低保留 %.3f GB）。"
                        "正式目录已有 %s 首可导入音轨；本轮先只导入并释放现有音轨，不再下载。",
                        shared_used_bytes / 1_000_000_000,
                        LIMIT_BYTES / 1_000_000_000,
                        physical_free_bytes / 1_000_000_000,
                        MIN_FREE_DISK_BYTES / 1_000_000_000,
                        len(uploadable_now),
                    )
                else:
                    # Under pressure, only resume/promote works with an existing
                    # formal work folder (or recoverable legacy staging directory).
                    # Never start a new work; an active track may finish while the
                    # physical disk reserve remains safe.
                    max_items = ready_staged_work_items(
                        processable_items,
                        state,
                        STAGING_EXPECTED,
                        allow_conversion=physical_free_bytes >= MIN_FREE_DISK_BYTES,
                        target=TARGET_EXPECTED,
                    )
                    if max_items:
                        logging.warning(
                            "存储保护已触发：RJ 共享占用=%.3f/%.3f GB，物理可用=%.3f GB。"
                            "本轮只恢复 %s 部已有 RJ 下载/转换任务，不启动新作品。",
                            shared_used_bytes / 1_000_000_000,
                            LIMIT_BYTES / 1_000_000_000,
                            physical_free_bytes / 1_000_000_000,
                            len(max_items),
                        )
                    else:
                        logging.error(
                            "存储保护暂停：RJ 共享占用=%.3f/%.3f GB，物理可用=%.3f GB。"
                            "没有可恢复的 RJ 下载/转换任务，也没有可先上传释放的正式音轨；保留所有文件与状态。",
                            shared_used_bytes / 1_000_000_000,
                            LIMIT_BYTES / 1_000_000_000,
                            physical_free_bytes / 1_000_000_000,
                        )
                        return 0
                if args.max_works:
                    max_items = max_items[:args.max_works]
            else:
                # A work deferred because conversion needed extra disk space is kept
                # in its original Marked position. Process all eligible works before
                # it first; once they are uploaded/released and leave Marked, the
                # deferred work naturally becomes the next isolated one-work batch.
                isolated_index = next(
                    (
                        index
                        for index, item in enumerate(processable_items)
                        if get_phase(state, get_work_id(item)).get("isolate_next_batch")
                    ),
                    None,
                )
                if isolated_index is not None:
                    isolated_work_id = get_work_id(processable_items[isolated_index])
                    if isolated_index > 0:
                        max_items = processable_items[:isolated_index]
                        logging.info(
                            "作品 %s 需要释放空间后单独处理；其前面还有 %s 部正常队列作品，"
                            "本轮先按原顺序处理前面的作品，不停止自动化；待前序作品上传并释放后再单独处理 %s。",
                            isolated_work_id, isolated_index, isolated_work_id,
                        )
                    else:
                        max_items = processable_items[:1]
                        logging.info(
                            "检测到需要释放空间后单独处理的作品 %s 已到可处理队列前端；"
                            "本批次只处理这一部，不混入其他作品。",
                            isolated_work_id,
                        )
                else:
                    max_items = processable_items[:args.max_works] if args.max_works else processable_items

            rpc, aria_proc, aria_conf = start_aria2(aria2c, manager_cfg.get("aria2_config", {}))
            try:
                for index, item in enumerate(max_items, start=1):
                    work_id = get_work_id(item)
                    rec = get_phase(state, work_id)
                    if storage_pressure_mode:
                        source_ref = str(rec.get("source_ref") or source_reference(item, work_id))
                        if not work_has_recoverable_assets(TARGET_EXPECTED / source_ref) and not work_has_recoverable_assets(STAGING_EXPECTED / source_ref):
                            logging.info(
                                "容量背压期间跳过尚无正式下载目录的作品 %s；"
                                "继续检查后续已有正式音轨或旧暂存单首任务。",
                                source_ref,
                            )
                            continue
                    else:
                        current_staged_bytes, current_free_bytes, current_shared_bytes = storage_pressure_snapshot(
                            STAGING_EXPECTED
                        )
                        if should_pause_new_downloads(
                            current_staged_bytes, current_free_bytes, current_shared_bytes
                        ):
                            storage_pressure_mode = True
                            logging.warning(
                                "开始下一首/下一部作品前触发存储保护：RJ 共享占用=%.3f/%.3f GB，物理可用=%.3f GB；"
                                "不启动新的网络下载；先继续恢复已有 RJ 下载/转换任务。",
                                current_shared_bytes / 1_000_000_000,
                                LIMIT_BYTES / 1_000_000_000,
                                current_free_bytes / 1_000_000_000,
                            )
                            source_ref = str(rec.get("source_ref") or source_reference(item, work_id))
                            if not work_has_recoverable_assets(TARGET_EXPECTED / source_ref) and not work_has_recoverable_assets(STAGING_EXPECTED / source_ref):
                                continue
                    if rec.get("phase") == "removed":
                        raise RuntimeError(
                            f"作品 {work_id} 已在状态文件中标记 removed，却再次出现在 Marked。"
                            "为尊重你重新标记的动作，停止并等待人工决定，不跳过队首。"
                        )
                    logging.info("本批次处理第 %s / %s 个作品：%s。", index, len(max_items), work_id)
                    try:
                        trackwise_complete = process_trackwise_work(
                            item, asmr=asmr, asmrone=asmrone, rpc=rpc, manager_cfg=manager_cfg,
                            target=TARGET_EXPECTED, staging=STAGING_EXPECTED, state=state,
                            username=username, api_base=api_base,
                        )
                        if not trackwise_complete:
                            logging.warning(
                                "作品 %s 当前单首音轨尚未完成 Uploaded/Matched 与本地释放；"
                                "保留 Marked 和所有文件，停止本轮，不处理下一首或下一部。",
                                work_id,
                            )
                            return 0
                    except WorkSkippedForRun as exc:
                        download_skipped_this_run.add(work_id)
                        rec["download_skipped_at"] = int(time.time())
                        rec["download_skip_attempts"] = exc.attempts
                        rec["download_skip_reason"] = str(exc)[-4000:]
                        save_state(state)
                        logging.warning(
                            "作品 %s 已从本次运行的待处理队列隔离：%s。"
                            "不会评分、转换、移动到正式目录或移除 Marked；"
                            "不会删除 WAV、部分下载内容或 .aria2 文件。其他作品继续处理。",
                            rec.get("source_ref") or work_id, str(exc)[-1800:],
                        )
                        continue
                    except TrackwiseBackpressureReached as exc:
                        capacity_skipped_this_run.add(work_id)
                        storage_pressure_mode = True
                        logging.warning(
                            "作品 %s 的下一首尚未开始，已按临时转换空间/共享容量背压暂缓；"
                            "本轮继续检查后续已有正式下载目录或旧暂存任务，不再创建新下载。原因：%s",
                            work_id, exc,
                        )
                        continue
                    except CapacityReached as exc:
                        logging.warning("当前作品触及容量边界：%s", exc)
                        capacity_hit = True
                        if isinstance(exc, DiskSpaceFlushRequired):
                            # This is a real temporary-disk-space shortage, not the
                            # logical batch cap. Preserve the existing isolated retry.
                            disk_space_deferred_id = work_id
                            rec["isolate_next_batch"] = True
                            save_state(state)
                            logging.info(
                                "已记录作品 %s：当前批次释放后，将单独重试；暂存目录保留，不重新下载。",
                                work_id,
                            )
                            break
                        capacity_skipped_this_run.add(work_id)
                        logging.warning(
                            "作品 %s 的完整暂存内容已保留；容量边界触发，立即停止处理后续作品，"
                            "先导入当前正式目录中的音轨并等待 Uploaded/Matched 与本地释放。"
                            "释放空间后，本轮会重新尝试该暂存作品，不会继续累积其他下载。",
                            work_id,
                        )
                        break
                    except Exception as exc:
                        if isinstance(exc, DiskSpaceExhausted) or is_disk_full_error(exc):
                            raise DiskSpaceExhausted(
                                f"作品 {work_id} 处理期间检测到磁盘空间耗尽；"
                                "已停止本轮，不会继续下载或重复资源探测。"
                            ) from exc
                        detail = str(exc)
                        lowered = detail.casefold()
                        audio_data_failure = (
                            ("ffprobe 无法读取音频" in detail or "ffprobe 返回的音频信息无效" in detail)
                            and ("invalid data found" in lowered or "没有音频流" in detail)
                        )
                        if not audio_data_failure:
                            raise
                        rec["manual_review_required"] = True
                        _MANUAL_REVIEW_WORK_IDS.add(work_id)
                        rec["manual_review_reason"] = detail[-4000:]
                        rec["manual_review_path"] = next(
                            (line.strip() for line in detail.splitlines() if line.strip().startswith("/")),
                            "",
                        )
                        rec["manual_review_at"] = int(time.time())
                        save_state(state)
                        logging.error(
                            "作品 %s 的单条源音频无法被 FFmpeg 识别，已隔离本作品并保留正式原始音轨及 Marked 项；"
                            "不会删除损坏文件，也不会中断其他作品。原因：%s",
                            work_id, detail[-1500:],
                        )
                        continue
                    batch_processed += 1
                    total_processed += 1
                    save_state(state)
                    if isolated_work_id is not None and isolated_work_id == work_id:
                        logging.info(
                            "独立批次作品 %s 已准备完成；不再向该批次加入其他作品。",
                            work_id,
                        )
                        break
            finally:
                if aria_proc is not None:
                    try:
                        rpc.call("aria2.shutdown")
                    except Exception:
                        pass
                    try:
                        aria_proc.wait(timeout=15)
                    except subprocess.TimeoutExpired:
                        aria_proc.terminate()
                        try:
                            aria_proc.wait(timeout=5)
                        except subprocess.TimeoutExpired:
                            aria_proc.kill()

            files = list_local_audio_files(manifest, state)
            if not files and pending_local_files(manifest, state):
                logging.info("当前没有可直接导入的文件，但仍有单曲转换/导入/上传重试项；先执行隔离曲目的延后恢复。")
                wait_until_uploaded_and_release(state, asmrone)
                manifest = music_manifest(state)
                files = list_local_audio_files(manifest, state)
            if not files:
                if storage_pressure_mode:
                    logging.warning(
                        "磁盘/临时转换区保护安全暂停：当前没有可导入的正式成品，"
                        "也没有可继续处理的已下载音轨；所有原始音频、临时转换文件、部分下载和 .aria2 控制文件均保留，"
                        "本轮不再发起新下载。"
                    )
                    return 0
                if capacity_hit:
                    if disk_space_deferred_id is not None:
                        fail(
                            f"作品 {disk_space_deferred_id} 的转换临时空间仍不足，但正式目录没有可先上传并释放的 M4A/MP3。"
                            "正式下载目录中的原始音轨已保留；请先在磁盘上释放空间，再重新运行。"
                            "脚本会从现有正式作品目录续接，不会重新下载该作品。"
                        )
                    if capacity_skipped_this_run:
                        logging.warning(
                            "容量安全暂停：本轮已尝试后续作品，但没有可先导入并释放空间的 M4A/MP3。"
                            "所有暂存音频与状态均保留；本轮正常结束，下次运行会重新尝试。"
                        )
                        return 0
                    fail("当前批次已到容量边界，但正式目录没有可导入的 M4A/MP3；请检查暂存状态和 config.py。")
                if args.max_works and total_processed >= args.max_works:
                    logging.info("调试模式达到 --max-works 限制，未触发批量导入。")
                    return 0
                if not batch_processed and items:
                    newly_deferred = deferred_upload_work_ids(state, manifest)
                    remaining_processable = [
                        row for row in items
                        if get_work_id(row) not in newly_deferred
                        and get_work_id(row) not in download_skipped_this_run
                        and get_work_id(row) not in capacity_skipped_this_run
                    ]
                    if remaining_processable:
                        fail("本轮没有生成任何可导入文件，且仍有未隔离作品；停止以防空转。")
                    logging.warning(
                        "本轮作品均已完成或被隔离待人工检查；保留所有异常暂存文件与 Marked 项，继续刷新队列。"
                    )
            else:
                current_target_bytes = total_target_bytes(TARGET_EXPECTED)
                if current_target_bytes >= LIMIT_BYTES:
                    logging.warning(
                        "共享目录（正式音频+暂存）占用 %s/%s bytes，已达到容量上限；"
                        "本轮只允许导入并释放现有正式音频，不会再添加新作品。",
                        current_target_bytes, LIMIT_BYTES,
                    )
                logging.info(
                    "当前批次准备分段导入 %s 个正式目录音频文件，共享占用（正式音频+暂存）%s/%s bytes；"
                    "Apple Music 每次最多导入 %s 首或 %.3f GB。",
                    len(files), total_target_bytes(TARGET_EXPECTED), LIMIT_BYTES,
                    UPLOAD_BATCH_MAX_TRACKS, UPLOAD_BATCH_MAX_BYTES / 1_000_000_000,
                )
                _batch_count, all_confirmed = import_and_release_upload_batches(
                    files, manifest, state, asmrone
                )
                manifest = music_manifest(state)
                if not all_confirmed:
                    logging.warning("当前批次存在未确认音轨；已安全暂停，不继续下载或导入下一批。")
                    return 0
                if capacity_skipped_this_run:
                    logging.info(
                        "当前 Apple Music 批次全部确认上传并释放；清除本轮容量暂缓标记，"
                        "下一轮优先重新处理已经保留在 staging 的完整作品。"
                    )
                    capacity_skipped_this_run.clear()

            if args.once:
                logging.info("--once：一个容量批次完成，按要求退出。")
                return 0
            if args.max_works:
                logging.info("--max-works 调试限制已完成；按要求退出。")
                return 0
            # Repeat: fresh Marked snapshot and next capacity batch.
    except DiskSpaceReserveReached as exc:
        logging.warning(
            "触发暂存比例、共享容量或物理磁盘安全保留线；已停止自动化并保留 aria2 部分下载、暂存、正式音频和状态：%s",
            exc,
        )
        return 0
    except DiskSpaceExhausted as exc:
        logging.critical(
            "磁盘空间耗尽（ENOSPC），已立即停止；不会继续资源探测、下载或清理任何音频。"
            "先释放系统磁盘空间，再从现有状态与暂存文件恢复。详情：%s",
            exc,
        )
        return 1
    except OSError as exc:
        if exc.errno == errno.ENOSPC:
            logging.critical(
                "文件系统报告磁盘空间耗尽（ENOSPC）；已立即停止自动化。"
                "没有删除或覆盖暂存音频、正式音频、状态文件或 manifest。路径/错误：%s",
                exc,
            )
            return 1
        logging.exception("ASMR Marked batch automation stopped by OS error")
        return 1
    except CapacityReached as exc:
        logging.error("容量边界：%s", exc)
        return 1
    except Exception as exc:
        logging.exception("ASMR Marked batch automation stopped")
        try:
            subprocess.run(["/usr/bin/osascript", "-e", f'display notification "{str(exc)[:150].replace(chr(34), chr(39))}" with title "ASMR Marked"'], timeout=10)
        except Exception:
            pass
        return 1
    finally:
        try:
            lock_handle.close()
        except Exception:
            pass


def run_continuous_supervisor(
    *,
    run_once=None,
    sleep_fn=None,
    max_cycles: int | None = None,
) -> int:
    """Keep normal automation alive; restart every returned/failed cycle from saved state.

    max_cycles and injected callbacks exist only to make the supervisor unit-testable.
    KeyboardInterrupt remains an intentional user-controlled exit.
    """
    runner = run_once or batch_main
    sleeper = sleep_fn or time.sleep
    cycle = 0
    failure_streak = 0

    while max_cycles is None or cycle < max_cycles:
        cycle += 1
        _MANUAL_REVIEW_PROBED_PATHS.clear()
        _MANUAL_REVIEW_WORK_IDS.clear()
        try:
            result = int(runner())
        except KeyboardInterrupt:
            logging.warning("收到用户主动中断；按用户操作退出常驻自动化。")
            return 130
        except Exception:
            result = 1
            logging.exception(
                "自动化本轮发生未处理异常；状态和文件保持持久化，常驻监督器将自动重新启动本轮。"
            )

        if result == 0:
            failure_streak = 0
            delay = AUTOMATION_SUPERVISOR_IDLE_POLL_SECONDS
            reason = "本轮返回；刷新 Marked 与本地恢复队列"
        else:
            failure_streak += 1
            delay = min(
                AUTOMATION_SUPERVISOR_RETRY_MAX_SECONDS,
                AUTOMATION_SUPERVISOR_RETRY_BASE_SECONDS
                * (2 ** min(failure_streak - 1, 5)),
            )
            reason = f"本轮异常结束（退出码 {result}）；保留状态并自动重试"

        if max_cycles is not None and cycle >= max_cycles:
            return result

        logging.warning(
            "常驻运行保障：%s；%s 秒后自动开始下一轮。"
            "常规运行不会因队列暂时为空、单批未完成或可恢复异常而退出。",
            reason, delay,
        )
        sleeper(delay)

    return 0


def main() -> int:
    # Explicit command-line maintenance/debug modes keep their one-shot semantics.
    # The normal launcher supplies no arguments and therefore uses the supervisor.
    if len(sys.argv) > 1:
        return batch_main()
    return run_continuous_supervisor()


if __name__ == "__main__":
    raise SystemExit(main())
