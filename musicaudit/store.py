"""Local SQLite database: inventory, analysis cache, API cache, proposals, journal, audit trail."""
from __future__ import annotations

import hashlib
import json
import shutil
import sqlite3
import time
import zlib
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path

SCHEMA_VERSION = 3          # bump together with a new entry in MIGRATIONS


class SchemaError(Exception):
    pass

SCHEMA = """
CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT);

CREATE TABLE IF NOT EXISTS files (
    id INTEGER PRIMARY KEY,
    path TEXT UNIQUE NOT NULL,
    root TEXT NOT NULL,
    album_dir TEXT NOT NULL,
    size INTEGER, mtime_ns INTEGER,
    format TEXT, codec TEXT, duration REAL, sample_rate INTEGER, channels INTEGER,
    bits INTEGER, bitrate INTEGER, bitrate_mode TEXT, encoder TEXT, tag_version TEXT,
    fields TEXT,            -- JSON {canonical field: [values]} (ID3/Vorbis, plus APE for MP3)
    ape_fields TEXT,        -- JSON, MP3 only: fields found in an APEv2 tag
    custom_count INTEGER,   -- number of fields this tool does not know about (always preserved)
    has_picture INTEGER, has_ape INTEGER, has_id3v1 INTEGER,
    lyrics_file TEXT,
    scanned_at TEXT, missing INTEGER DEFAULT 0, error TEXT
);
CREATE INDEX IF NOT EXISTS files_album ON files(album_dir);

CREATE TABLE IF NOT EXISTS folders (album_dir TEXT PRIMARY KEY, cover_file TEXT);

CREATE TABLE IF NOT EXISTS analysis (
    file_id INTEGER NOT NULL, kind TEXT NOT NULL, version INTEGER NOT NULL,
    size INTEGER, mtime_ns INTEGER, result BLOB, created_at TEXT,
    PRIMARY KEY (file_id, kind)
);

CREATE TABLE IF NOT EXISTS albums (
    album_dir TEXT PRIMARY KEY, release_id TEXT, confidence REAL, method TEXT,
    note TEXT, evidence TEXT, updated_at TEXT
);

CREATE TABLE IF NOT EXISTS api_cache (
    key TEXT PRIMARY KEY, status INTEGER, body BLOB, fetched_at REAL, expires_at REAL
);

CREATE TABLE IF NOT EXISTS blobs (sha256 TEXT PRIMARY KEY, mime TEXT, data BLOB);

CREATE TABLE IF NOT EXISTS proposals (
    id INTEGER PRIMARY KEY,
    file_id INTEGER, album_dir TEXT NOT NULL,
    target TEXT NOT NULL,        -- tag | picture | file
    category TEXT NOT NULL, field TEXT NOT NULL,
    existing TEXT, proposed TEXT, display TEXT,
    source TEXT, confidence REAL, reason TEXT, evidence TEXT,
    group_key TEXT, conflict INTEGER DEFAULT 0,
    status TEXT NOT NULL,        -- proposed eligible approved rejected applied stale superseded reverted
    decided_by TEXT, decided_at TEXT, created_at TEXT, applied_run INTEGER,
    fingerprint TEXT UNIQUE
);
CREATE INDEX IF NOT EXISTS proposals_status ON proposals(status);
CREATE INDEX IF NOT EXISTS proposals_file ON proposals(file_id);

CREATE TABLE IF NOT EXISTS runs (
    id INTEGER PRIMARY KEY, kind TEXT, started_at TEXT, finished_at TEXT, status TEXT, options TEXT
);

CREATE TABLE IF NOT EXISTS snapshots (
    id INTEGER PRIMARY KEY, run_id INTEGER NOT NULL, file_id INTEGER, path TEXT NOT NULL,
    format TEXT, state TEXT NOT NULL,       -- pending replacing applied failed restored unknown
    pre_size INTEGER, pre_mtime_ns INTEGER, pre_meta_hash TEXT, audio_hash TEXT,
    raw BLOB, temp_path TEXT,
    post_size INTEGER, post_mtime_ns INTEGER, post_meta_hash TEXT,
    proposal_ids TEXT, error TEXT, updated_at TEXT, group_txn INTEGER
);

CREATE TABLE IF NOT EXISTS group_txns (
    id INTEGER PRIMARY KEY, run_id INTEGER NOT NULL, album_dir TEXT,
    state TEXT NOT NULL,          -- preparing swapping done rolled_back partial
    error TEXT, updated_at TEXT
);

CREATE TABLE IF NOT EXISTS created_files (
    id INTEGER PRIMARY KEY, run_id INTEGER, proposal_id INTEGER, path TEXT, sha256 TEXT, state TEXT
);

CREATE TABLE IF NOT EXISTS fs_checks (root TEXT PRIMARY KEY, at TEXT, ok INTEGER, details TEXT);

CREATE TABLE IF NOT EXISTS events (
    id INTEGER PRIMARY KEY, at TEXT, actor TEXT, action TEXT,
    proposal_id INTEGER, run_id INTEGER, path TEXT, details TEXT
);
"""


def _migrate_to_2(db):
    """v2: album-group transactions (group_txns table, snapshots.group_txn)."""
    # plain execute(): executescript() would commit the surrounding migration transaction
    db.execute("""CREATE TABLE IF NOT EXISTS group_txns (
        id INTEGER PRIMARY KEY, run_id INTEGER NOT NULL, album_dir TEXT,
        state TEXT NOT NULL, error TEXT, updated_at TEXT)""")
    columns = {r[1] for r in db.execute("PRAGMA table_info(snapshots)")}
    if "group_txn" not in columns:
        db.execute("ALTER TABLE snapshots ADD COLUMN group_txn INTEGER")


def _migrate_to_3(db):
    """v3: files with only an ID3v1 tag were labelled 'ID3v2.1'."""
    if db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='files'").fetchone():
        db.execute("UPDATE files SET tag_version='ID3v1 only' WHERE tag_version='ID3v2.1'")


MIGRATIONS = {2: _migrate_to_2, 3: _migrate_to_3}


def now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def pack(obj) -> bytes:
    return zlib.compress(json.dumps(obj, ensure_ascii=False, separators=(",", ":")).encode())


def unpack(blob):
    return json.loads(zlib.decompress(blob)) if blob else None


class Store:
    def __init__(self, path: str | Path):
        path = Path(path)
        path.parent.mkdir(parents=True, exist_ok=True)
        self.path = path
        self.db = sqlite3.connect(path, timeout=60, isolation_level=None)
        self.db.row_factory = sqlite3.Row
        self.db.execute("PRAGMA journal_mode=WAL")
        self.db.execute("PRAGMA synchronous=FULL")   # journal entries must survive a crash
        self._migrate()
        self._depth = 0

    def _migrate(self):
        has_meta = self.db.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='meta'").fetchone()
        row = self.db.execute("SELECT value FROM meta WHERE key='schema_version'").fetchone() if has_meta else None
        if row is None:                                   # new database: create the current schema
            self.db.executescript(SCHEMA)
            self.db.execute("INSERT OR REPLACE INTO meta VALUES ('schema_version', ?)", (str(SCHEMA_VERSION),))
            return
        version = int(row["value"])
        if version > SCHEMA_VERSION:
            raise SchemaError(f"{self.path} was written by a newer musicaudit (database version {version}, this "
                              f"version understands up to {SCHEMA_VERSION}). Update musicaudit; nothing was changed.")
        if version == SCHEMA_VERSION:
            self.db.executescript(SCHEMA)                 # idempotent: IF NOT EXISTS
            return
        self.db.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        backup = self.path.with_name(f"{self.path.stem}.v{version}-backup{self.path.suffix}")
        shutil.copy2(self.path, backup)                   # the old database is kept before any change
        for target in range(version + 1, SCHEMA_VERSION + 1):
            self.db.execute("BEGIN IMMEDIATE")
            try:
                MIGRATIONS[target](self.db)
                self.db.execute("UPDATE meta SET value=? WHERE key='schema_version'", (str(target),))
                self.db.execute("COMMIT")
            except BaseException:
                self.db.execute("ROLLBACK")
                raise
        self.db.executescript(SCHEMA)

    def close(self):
        self.db.close()

    # ---- transactions (re-entrant) ----
    @contextmanager
    def tx(self):
        if self._depth:
            self._depth += 1
            try:
                yield
            finally:
                self._depth -= 1
            return
        self.db.execute("BEGIN IMMEDIATE")
        self._depth = 1
        try:
            yield
            self.db.execute("COMMIT")
        except BaseException:
            self.db.execute("ROLLBACK")
            raise
        finally:
            self._depth = 0

    def q(self, sql, params=()):
        return self.db.execute(sql, params).fetchall()

    def one(self, sql, params=()):
        return self.db.execute(sql, params).fetchone()

    def x(self, sql, params=()):
        return self.db.execute(sql, params)

    # ---- audit trail ----
    def event(self, actor, action, *, proposal_id=None, run_id=None, path=None, **details):
        self.x("INSERT INTO events (at, actor, action, proposal_id, run_id, path, details) VALUES (?,?,?,?,?,?,?)",
               (now(), actor, action, proposal_id, run_id, path,
                json.dumps(details, ensure_ascii=False) if details else None))

    def start_run(self, kind, options=None) -> int:
        cur = self.x("INSERT INTO runs (kind, started_at, status, options) VALUES (?,?,?,?)",
                     (kind, now(), "running", json.dumps(options or {}, default=str)))
        return cur.lastrowid

    def finish_run(self, run_id, status="done"):
        self.x("UPDATE runs SET finished_at=?, status=? WHERE id=?", (now(), status, run_id))

    # ---- API cache ----
    def cache_get(self, key):
        row = self.one("SELECT status, body, expires_at FROM api_cache WHERE key=?", (key,))
        if row and row["expires_at"] > time.time():
            return row["status"], zlib.decompress(row["body"]) if row["body"] else b""
        return None

    def cache_put(self, key, status, body: bytes, ttl_seconds: float):
        t = time.time()
        self.x("INSERT OR REPLACE INTO api_cache VALUES (?,?,?,?,?)",
               (key, status, zlib.compress(body) if body else None, t, t + ttl_seconds))

    # ---- binary blobs (cover images, lyric texts) ----
    def put_blob(self, data: bytes, mime: str) -> str:
        sha = hashlib.sha256(data).hexdigest()
        self.x("INSERT OR IGNORE INTO blobs VALUES (?,?,?)", (sha, mime, data))
        return sha

    def get_blob(self, sha):
        row = self.one("SELECT mime, data FROM blobs WHERE sha256=?", (sha,))
        return (row["mime"], bytes(row["data"])) if row else (None, None)

    # ---- analysis cache ----
    def get_analysis(self, file_row, kind, version):
        row = self.one("SELECT * FROM analysis WHERE file_id=? AND kind=?", (file_row["id"], kind))
        if row and row["version"] == version and row["size"] == file_row["size"] \
                and row["mtime_ns"] == file_row["mtime_ns"]:
            return unpack(row["result"])
        return None

    def put_analysis(self, file_row, kind, version, result):
        self.x("INSERT OR REPLACE INTO analysis VALUES (?,?,?,?,?,?,?)",
               (file_row["id"], kind, version, file_row["size"], file_row["mtime_ns"], pack(result), now()))
