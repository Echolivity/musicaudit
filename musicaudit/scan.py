"""DISCOVER: build/refresh the read-only inventory, and run cached audio analysis."""
from __future__ import annotations

import json
import multiprocessing
import os
import re
import time
from concurrent.futures import ProcessPoolExecutor, as_completed
from concurrent.futures.process import BrokenProcessPool
from pathlib import Path

from . import analysis, tagio
from .store import now

DISC_DIR = re.compile(r"^(?:cd|disc|disk)[\s._-]*(\d+)\b", re.I)
COVER_NAMES = {"cover", "folder", "front", "album"}
IMAGE_EXTS = {".jpg", ".jpeg", ".png"}
LYRIC_EXTS = (".lrc", ".txt")


def _pool(workers):
    """Worker processes start the same way on every OS ("spawn", the only method on Windows)."""
    return ProcessPoolExecutor(max_workers=workers, mp_context=multiprocessing.get_context("spawn"))


def album_dir_of(path: Path) -> Path:
    parent = path.parent
    return parent.parent if DISC_DIR.match(parent.name) else parent


SKIP_DIRS = {"$recycle.bin", "system volume information", "recycler", "$windows.~bt", "$windows.~ws", "found.000"}


def _skip_dir(name: str) -> bool:
    """Windows system folders (deleted files live in $RECYCLE.BIN) and leftover selftest folders."""
    low = name.lower()
    return low in SKIP_DIRS or low.startswith("~musicaudit-selftest-")


def walk(root: Path):
    """Yield (path, stat, sibling names) for audio files; skips this tool's temporary files."""
    stack = [root]
    while stack:
        folder = stack.pop()
        try:
            entries = list(os.scandir(folder))
        except OSError:
            continue
        names = {e.name for e in entries}
        for entry in entries:
            if entry.is_dir(follow_symlinks=False):
                if not _skip_dir(entry.name):
                    stack.append(Path(entry.path))
            elif entry.name.startswith("~ma"):
                continue
            elif tagio.detect_format(entry.name):
                try:
                    yield Path(entry.path), entry.stat(), names
                except OSError:
                    continue


def read_one(path: str) -> dict:
    try:
        view = tagio.read_tags(path)
    except Exception as exc:
        return {"path": path, "error": f"{type(exc).__name__}: {exc}"}
    info = view.info
    return {"path": path, "error": None, "format": view.format, "codec": info.get("codec"),
            "duration": info.get("duration"), "sample_rate": info.get("sample_rate"),
            "channels": info.get("channels"), "bits": info.get("bits"), "bitrate": info.get("bitrate"),
            "bitrate_mode": info.get("bitrate_mode"), "encoder": info.get("encoder"),
            "tag_version": view.tag_version, "fields": view.fields, "ape_fields": view.ape_fields,
            "custom_count": view.custom_count, "has_picture": view.pictures > 0,
            "has_ape": view.has_ape, "has_id3v1": view.has_id3v1}


UPSERT = """
INSERT INTO files (path, root, album_dir, size, mtime_ns, format, codec, duration, sample_rate, channels,
    bits, bitrate, bitrate_mode, encoder, tag_version, fields, ape_fields, custom_count, has_picture,
    has_ape, has_id3v1, lyrics_file, scanned_at, missing, error)
VALUES (:path, :root, :album_dir, :size, :mtime_ns, :format, :codec, :duration, :sample_rate, :channels,
    :bits, :bitrate, :bitrate_mode, :encoder, :tag_version, :fields, :ape_fields, :custom_count, :has_picture,
    :has_ape, :has_id3v1, :lyrics_file, :scanned_at, 0, :error)
ON CONFLICT(path) DO UPDATE SET root=excluded.root, album_dir=excluded.album_dir, size=excluded.size,
    mtime_ns=excluded.mtime_ns, format=excluded.format, codec=excluded.codec, duration=excluded.duration,
    sample_rate=excluded.sample_rate, channels=excluded.channels, bits=excluded.bits, bitrate=excluded.bitrate,
    bitrate_mode=excluded.bitrate_mode, encoder=excluded.encoder, tag_version=excluded.tag_version,
    fields=excluded.fields, ape_fields=excluded.ape_fields, custom_count=excluded.custom_count,
    has_picture=excluded.has_picture, has_ape=excluded.has_ape, has_id3v1=excluded.has_id3v1,
    lyrics_file=excluded.lyrics_file, scanned_at=excluded.scanned_at, missing=0, error=excluded.error
"""


def _row_for(result, root, stat, names):
    path = Path(result["path"])
    lyric = next((path.stem + ext for ext in LYRIC_EXTS if path.stem + ext in names), None)
    row = {k: result.get(k) for k in ("path", "format", "codec", "duration", "sample_rate", "channels", "bits",
                                      "bitrate", "bitrate_mode", "encoder", "tag_version", "custom_count",
                                      "has_picture", "has_ape", "has_id3v1", "error")}
    row.update(root=str(root), album_dir=str(album_dir_of(path)), size=stat.st_size, mtime_ns=stat.st_mtime_ns,
               fields=json.dumps(result.get("fields") or {}, ensure_ascii=False),
               ape_fields=json.dumps(result.get("ape_fields") or {}, ensure_ascii=False),
               lyrics_file=lyric, scanned_at=now())
    return row


def scan(store, cfg, root, log=print) -> dict:
    root = Path(root).resolve()
    known = {r["path"]: r for r in store.q("SELECT id, path, size, mtime_ns, error FROM files WHERE root=?",
                                            (str(root),))}
    seen, todo, covers = set(), [], {}
    started = time.time()
    for path, stat, names in walk(root):
        key = str(path)
        seen.add(key)
        album = album_dir_of(path)
        if album not in covers:
            pool = names if album == path.parent else _names(album)
            covers[album] = next((n for n in sorted(pool)
                                  if Path(n).stem.lower() in COVER_NAMES and Path(n).suffix.lower() in IMAGE_EXTS), None)
        old = known.get(key)
        if old and old["size"] == stat.st_size and old["mtime_ns"] == stat.st_mtime_ns and not old["error"]:
            continue
        todo.append((key, stat, names))
    log(f"{len(seen)} audio files found, {len(todo)} new or changed")

    results = _read_all([t[0] for t in todo], cfg["analysis"]["jobs"], log)
    stats = {"found": len(seen), "read": len(todo), "errors": 0, "missing": 0, "stale_proposals": 0}
    batch = []
    by_path = {t[0]: t for t in todo}
    for result in results:
        _, stat, names = by_path[result["path"]]
        if result["error"]:
            stats["errors"] += 1
        batch.append(_row_for(result, root, stat, names))
        if len(batch) >= 500:
            stats["stale_proposals"] += _flush(store, batch, known)
            batch = []
    stats["stale_proposals"] += _flush(store, batch, known)

    with store.tx():
        gone = [p for p in known if p not in seen]
        for p in gone:
            store.x("UPDATE files SET missing=1 WHERE path=?", (p,))
        stats["missing"] = len(gone)
        for album, cover in covers.items():
            store.x("INSERT OR REPLACE INTO folders VALUES (?,?)", (str(album), cover))
        store.event("scan", "scan", path=str(root), **stats)
    log(f"scan finished in {time.time() - started:.0f} s: {stats}")
    return stats


def _names(folder: Path):
    try:
        return {e.name for e in os.scandir(folder)}
    except OSError:
        return set()


def _flush(store, batch, known) -> int:
    stale = 0
    if not batch:
        return 0
    with store.tx():
        for row in batch:
            store.x(UPSERT, row)
            if row["path"] in known:     # tags may have changed outside this tool
                cur = store.x("""UPDATE proposals SET status='stale', decided_by='scan', decided_at=?
                                 WHERE file_id=? AND status IN ('proposed','eligible','approved')""",
                              (now(), known[row["path"]]["id"]))
                stale += cur.rowcount
    return stale


def _read_all(paths, jobs, log):
    if len(paths) < 200 or jobs <= 1:
        return [read_one(p) for p in paths]
    out = []
    with _pool(jobs) as pool:
        for i, result in enumerate(pool.map(read_one, paths, chunksize=64), 1):
            out.append(result)
            if i % 5000 == 0:
                log(f"  read {i}/{len(paths)} files")
    return out


# --------------------------------------------------------------------------
# cached audio analysis
# --------------------------------------------------------------------------

def analyze(store, cfg, root=None, *, musical=None, spectral=None, retry_errors=False, limit=None, log=print):
    musical = cfg["analysis"]["musical"] if musical is None else musical
    spectral = cfg["analysis"]["spectral_check"] if spectral is None else spectral
    sql = "SELECT * FROM files WHERE missing=0 AND error IS NULL"
    params = []
    if root:
        sql += " AND root=?"
        params.append(str(Path(root).resolve()))
    work = []
    for row in store.q(sql + " ORDER BY path", params):
        kinds = []
        for kind, wanted in (("loudness", True), ("spectral", spectral and row["format"] == "flac"),
                             ("musical", musical)):
            if not wanted:
                continue
            cached = store.get_analysis(row, kind, analysis.VERSIONS[kind])
            if cached is None or (retry_errors and "error" in cached):
                kinds.append(kind)
        if kinds:
            work.append((row, tuple(kinds)))
    if limit:
        work = work[:limit]
    total = len(work)
    log(f"{total} files need analysis")
    if not total:
        return {"analysed": 0, "errors": 0}
    jobs, chunk = cfg["analysis"]["jobs"], cfg["analysis"]["chunk_seconds"]
    started, done, errors, last_log = time.time(), 0, 0, time.time()
    pending = list(work)
    retry_single = []
    pool = _pool(jobs)
    try:
        while pending:
            window = pending[: jobs * 4]
            pending = pending[jobs * 4:]
            futures = {pool.submit(analysis.analyse_file, row["path"], kinds, chunk): (row, kinds)
                       for row, kinds in window}
            broken = False
            with store.tx():
                for fut in as_completed(futures):
                    row, kinds = futures[fut]
                    try:
                        result = fut.result()
                    except BrokenProcessPool:
                        retry_single.append((row, kinds))
                        broken = True
                        continue
                    except Exception as exc:
                        result = {"error": f"{type(exc).__name__}: {exc}"}
                    errors += _store_result(store, row, kinds, result)
                    done += 1
            if broken:
                pool.shutdown(cancel_futures=True)
                pool = _pool(jobs)
            if time.time() - last_log > 30:
                last_log = time.time()
                rate = done / (time.time() - started)
                log(f"  analysed {done}/{total} ({rate:.1f} files/s, about {(total - done) / max(rate, 1e-9) / 60:.0f} min left)")
        for row, kinds in retry_single:          # a worker died: retry alone, then give up on the file
            single = _pool(1)
            try:
                result = single.submit(analysis.analyse_file, row["path"], kinds, chunk).result()
            except BrokenProcessPool:
                result = {"error": "analysis worker crashed (out of memory or corrupt file)"}
            finally:
                single.shutdown(cancel_futures=True)
            with store.tx():
                errors += _store_result(store, row, kinds, result)
            done += 1
    finally:
        pool.shutdown(cancel_futures=True)
    log(f"analysis finished: {done} files, {errors} with errors, {time.time() - started:.0f} s")
    return {"analysed": done, "errors": errors}


def _store_result(store, row, kinds, result) -> int:
    if "error" in result and not any(k in result for k in kinds):
        for kind in kinds:
            store.put_analysis(row, kind, analysis.VERSIONS[kind], {"error": result["error"]})
        return 1
    for kind in kinds:
        value = result.get(kind) or {"error": result.get("error", "no result")}
        store.put_analysis(row, kind, analysis.VERSIONS[kind], value)
    return int("error" in result)
