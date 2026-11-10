"""Configuration: built-in defaults merged with an optional TOML file."""
from __future__ import annotations

import copy
import os
import tomllib
from pathlib import Path

DEFAULTS: dict = {
    # Empty = %LOCALAPPDATA%\musicaudit\library.db on Windows, ~/.local/share/musicaudit otherwise.
    "database": "",
    "write": {
        "verify_audio": True,
        # ID3v2.2 and ID3v1-only MP3s can only be written by converting the tag to ID3v2.3.
        # Off: such files get no proposals and are listed in the report. On: they are converted when written.
        "convert_old_id3": False,
        "require_fs_check": True,
        "fs_check_max_age_days": 30,
        # ID3v2.3 has no multi-value text frames; values are joined with this separator.
        "id3_v23_separator": "; ",
    },
    "analysis": {
        "jobs": 0,                  # 0 = number of CPU cores minus one
        "musical": False,           # BPM / key estimation (slow; enable with --musical)
        "spectral_check": True,     # frequency-cutoff heuristic on lossless files
        "chunk_seconds": 10,        # audio is processed in chunks: memory stays bounded
    },
    "providers": {
        # MusicBrainz asks for a contact (URL or e-mail) in the User-Agent.
        "contact": "",
        "acoustid_key": "",         # or set the ACOUSTID_API_KEY environment variable
        "fpcalc": "fpcalc",
        "timeout": 30,
        "max_retries": 4,
        "cache_days": 90,
        "negative_cache_days": 14,
        "rate_limits": {            # requests per second, per host
            "musicbrainz.org": 1.0,
            "api.acoustid.org": 3.0,
            "lrclib.net": 2.0,
            "coverartarchive.org": 2.0,
        },
    },
    "musicbrainz": {"enabled": True, "acoustid_fallback": True, "genre_suggestions": True},
    "artwork": {
        "mode": "folder",           # folder | embed | both | none
        "sizes": ["1200", "500"],   # Cover Art Archive thumbnails; originals are never downloaded
        "max_bytes": 3_000_000,
    },
    "lyrics": {"enabled": True, "plain_fallback": True},
    "loudness": {
        "replaygain": True,
        "opus_r128": False,         # R128 gain tags in Opus files can disturb Plexamp leveling
        "dr": True,
        "lra": True,
        "true_peak": True,
        "album_gain_tolerance_db": 0.1,
    },
    "approval": {
        # A proposal at or above its category's threshold is marked "eligible".
        # Eligible proposals are still only written after `approve --eligible` or CSV approval.
        # Conflicts with existing non-empty values are never eligible.
        # A value above 1.0 means "never eligible" (review individually).
        "min_confidence": {
            "musicbrainz": 0.90,
            "musicbrainz.genre": 1.01,
            "loudness.replaygain": 0.99,
            "loudness.r128": 0.99,
            "loudness.dr": 0.99,
            "loudness.lra": 0.99,
            "loudness.truepeak": 0.99,
            "analysis.bpm": 0.80,
            "analysis.key": 0.75,
            "artwork": 0.90,
            "lyrics": 0.85,
        },
    },
}


def default_db_path() -> Path:
    # Not under AppData on Windows: Microsoft Store Python silently redirects AppData writes to a
    # private package folder that is deleted when that Python is uninstalled - with all undo snapshots.
    if os.name == "nt":
        return Path.home() / "MusicAudit" / "library.db"
    return Path.home() / ".local" / "share" / "musicaudit" / "library.db"


def _merge(base: dict, override: dict) -> dict:
    for key, value in override.items():
        if isinstance(value, dict) and isinstance(base.get(key), dict):
            _merge(base[key], value)
        else:
            base[key] = value
    return base


class ConfigError(Exception):
    pass


def load_config(path: str | os.PathLike | None = None) -> dict:
    cfg = copy.deepcopy(DEFAULTS)
    if path:
        try:
            raw = Path(path).read_bytes()
        except FileNotFoundError:
            raise ConfigError(f"config file '{path}' not found. Create it in the program folder with:\n"
                              "  copy musicaudit.example.toml musicaudit.toml\n  notepad musicaudit.toml") from None
        try:
            _merge(cfg, tomllib.loads(raw.decode("utf-8-sig")))      # also accepts files saved with a BOM
        except (UnicodeDecodeError, tomllib.TOMLDecodeError) as exc:
            raise ConfigError(f"'{path}' is not a valid config file: {exc}") from None
    strategy = cfg["write"].pop("strategy", "copy-replace")
    if strategy != "copy-replace":
        raise ConfigError(f'write.strategy = "{strategy}" is not supported. musicaudit only writes by verified '
                          "copy-and-replace, the only method that survives crashes and concurrent edits. "
                          "Remove the line from your config.")
    if not cfg["providers"]["acoustid_key"]:
        cfg["providers"]["acoustid_key"] = os.environ.get("ACOUSTID_API_KEY", "")
    if not cfg["database"]:
        cfg["database"] = str(default_db_path())
    if cfg["analysis"]["jobs"] <= 0:
        cfg["analysis"]["jobs"] = max(1, (os.cpu_count() or 2) - 1)
    return cfg


def min_confidence(cfg: dict, category: str) -> float:
    """Most specific threshold wins: 'musicbrainz.genre' before 'musicbrainz'."""
    table = cfg["approval"]["min_confidence"]
    parts = category.split(".")
    for i in range(len(parts), 0, -1):
        key = ".".join(parts[:i])
        if key in table:
            return float(table[key])
    return 1.01
