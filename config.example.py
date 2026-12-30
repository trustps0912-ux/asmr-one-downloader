# -*- coding: utf-8 -*-
"""Safe public defaults for ASMR One Downloader.

Copy this file to config.py and edit the account-specific values locally.
Do not commit config.py: it is listed in .gitignore.
"""
from pathlib import Path

# Local completed-download capacity (decimal GB).
CAPACITY_LIMIT_GB = 20

# ASMR.one account / Marked playlist. Never publish real credentials or IDs.
ASMRONE_USERNAME = ""
ASMRONE_PASSWORD = ""
PLAYLIST_ID = "SET_YOUR_MARKED_PLAYLIST_ID"
PLAYLIST_NAME = "__SYS_PLAYLIST_MARKED"
CLOUD_RATING = 3

# Audio selection: one format tier is selected per work.
REQUIRE_SE = True
ALLOW_MP3_FALLBACK = True
AUDIO_FORMAT_PRIORITY = [
    ["wav", "wave"], ["mp3"], ["flac"], ["aiff", "aif", "aifc"],
    ["ape", "wv", "tta", "tak"], ["m4a"], ["m4b"], ["aac"],
    ["ogg", "oga"], ["opus"], ["wma"], ["ac3", "eac3", "dts"],
    ["amr", "awb", "3ga"],
    ["caf", "au", "snd", "w64", "rf64", "voc", "8svx", "ircam", "sf", "gsm", "vox"],
    ["mpc", "shn", "ra", "rm", "mp2"], ["dsf", "dff"],
    ["avi"], ["mkv"], ["mp4", "mov", "webm", "m4v"],
    ["mpeg", "mpg", "vob"], ["ts", "mts", "m2ts"],
    ["3gp", "3g2", "flv", "wmv", "asf", "ogv", "f4v"],
]
NO_SE_FILENAME_PATTERN = (
    r"(?:効果音|SE|ＳＥ|音效)[ _.-]*(?:なし|無し|無|无|cut|カット|off)"
    r"|(?:なし|無し|無|无|不含|NO[ _.-]?|WITHOUT[ _.-]?)(?:効果音|SE|ＳＥ|音效)"
)
EXCLUDE_NO_BGM = True
NO_BGM_FOLDER_PATTERN = (
    r"(?:^|[/\\])(?:no[ _.-]?bgm|[^/\\]*(?:BGM|ＢＧＭ)[ _.-]*(?:なし|無し|無|无|off|cut|カット)[^/\\]*)(?:[/\\]|[_. -]|$)"
)

# Apple Music metadata and cloud sync.
GENRE_R18 = "啊asmr18"
GENRE_OTHER = "啊asmr"
APPLE_SYNC_FILE_LIMIT_MB = 2048
UPLOAD_SUCCESS_STATUSES = {"uploaded", "matched"}
UPLOAD_POLL_SECONDS = 120
UPLOAD_MAX_WAIT_HOURS = 12  # Legacy compatibility setting.
APPLE_SYNC_ERROR_GRACE_MINUTES = 15
APPLE_SYNC_FAILED_LOCAL_LIMIT_GB = 15
REMOVE_MARKED_AFTER_UPLOAD = True
APPLE_MUSIC_UPLOAD_BATCH_MAX_TRACKS = 10
APPLE_MUSIC_UPLOAD_BATCH_MAX_GB = 2

# Local paths and downloader timing.
STAGING_PATH = str(Path.home() / "Music/.asmr-staging")
TARGET_PATH = str(Path.home() / "Music/asmr")
LEGACY_WAV_ARCHIVE_PATH = str(Path.home() / "Music/.asmr-wav-originals")
PAGE_SIZE = 100
ARIA2_POLL_SECONDS = 4
DOWNLOAD_TIMEOUT_HOURS = 12

# API rate limiting and recovery.
ASMRONE_MIN_REQUEST_INTERVAL_SECONDS = 1.2
ASMRONE_RETRY_BASE_SECONDS = 15
ASMRONE_RETRY_MAX_SECONDS = 600
ASMRONE_RETRY_MAX_ATTEMPTS = 0  # 0 = unlimited transient retries.
DOWNLOAD_RECOVERY_ATTEMPTS = 0
DOWNLOAD_RECOVERY_BACKOFF_SECONDS = 10

# Generic examples. Add personal artist/circle rules only to local config.py.
COMMENT_TAG_RULES = {
    "安眠用": {
        "title_contains": ["安眠特化", "睡眠導入", "添い寝", "快眠ASMR"],
        "artist_contains": [],
        "circle_contains": [],
    },
    "多人": {
        "multiple_artists": True,
        "title_contains": [],
        "artist_contains": [],
        "circle_contains": [],
    },
}
COMMENT_APPEND_CIRCLE_NAMES = True
COMMENT_APPEND_SOURCE_REFERENCE = True
COMMENT_SEPARATOR = "；"
