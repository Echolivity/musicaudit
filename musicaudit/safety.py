"""Byte-level safety: metadata snapshots, audio-integrity hashes, verified writes, filesystem preflight.

Audio region definitions (what must never change):
  FLAC  everything after the last metadata block (all audio frames), excluding a trailing ID3v1
  MP3   everything between the leading ID3v2 tag(s) and trailing APEv2 / Lyrics3 / ID3v1 tags
  Opus  every Ogg packet after the two header packets, with its granule position and flags

Snapshots store the complete original metadata:
  FLAC / MP3  the exact leading and trailing tag bytes -> restore is byte-identical
  Opus        the exact OpusTags packet -> restore is identical at the comment level
              (vendor, every field in order, multi-values, pictures, preserved padding data)
"""
from __future__ import annotations

import ctypes
import hashlib
import json
import os
import secrets
import shutil
import sys
import time
from io import BytesIO
from pathlib import Path

CHUNK = 1 << 20


class WriteError(Exception):
    pass


class FileInUse(WriteError):
    pass


class ConcurrentChange(WriteError):
    """The file changed (another program edited it) after it was checked: the write is abandoned."""


def identity(path, fmt) -> tuple:
    """What must not change between checking a file and replacing it: size, mtime and the metadata."""
    st = os.stat(path)
    return st.st_size, st.st_mtime_ns, meta_hash(path, fmt)


def _syncsafe(b: bytes) -> int:
    return (b[0] << 21) | (b[1] << 14) | (b[2] << 7) | b[3]


def _leading_id3_end(fh) -> int:
    pos = 0
    while True:
        fh.seek(pos)
        hdr = fh.read(10)
        if len(hdr) < 10 or hdr[:3] != b"ID3":
            return pos
        pos += _syncsafe(hdr[6:10]) + 10 + (10 if hdr[5] & 0x10 else 0)


def _trailing_tags_start(fh, start: int, end: int, ape_and_lyrics: bool) -> int:
    if end - start >= 128:
        fh.seek(end - 128)
        if fh.read(3) == b"TAG":
            end -= 128
    if not ape_and_lyrics:
        return end
    if end - start >= 15:
        fh.seek(end - 9)
        if fh.read(9) == b"LYRICS200":
            fh.seek(end - 15)
            try:
                end -= int(fh.read(6)) + 15
            except ValueError:
                pass
    if end - start >= 32:
        fh.seek(end - 32)
        footer = fh.read(32)
        if footer[:8] == b"APETAGEX":
            end -= int.from_bytes(footer[12:16], "little")
            if int.from_bytes(footer[20:24], "little") & 0x80000000:
                end -= 32
    return end


def byte_regions(path, fmt) -> tuple[int, int, int]:
    """(audio_start, audio_end, file_size) for FLAC and MP3."""
    with open(path, "rb") as fh:
        size = fh.seek(0, 2)
        if fmt == "mp3":
            start = _leading_id3_end(fh)
            return start, _trailing_tags_start(fh, start, size, True), size
        pos = _leading_id3_end(fh)
        fh.seek(pos)
        if fh.read(4) != b"fLaC":
            raise WriteError("not a FLAC stream")
        pos += 4
        while True:
            fh.seek(pos)
            header = fh.read(4)
            if len(header) < 4:
                raise WriteError("truncated FLAC metadata")
            pos += 4 + int.from_bytes(header[1:4], "big")
            if header[0] & 0x80:
                break
        return pos, _trailing_tags_start(fh, pos, size, False), size


def _hash_range(path, start, end) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        fh.seek(start)
        remaining = end - start
        while remaining > 0:
            block = fh.read(min(CHUNK, remaining))
            if not block:
                break
            h.update(block)
            remaining -= len(block)
    return h.hexdigest()


def _opus_scan(path) -> tuple[bytes, str]:
    """(OpusTags packet, audio hash)."""
    from mutagen.ogg import OggPage
    h = hashlib.sha256()
    header_pages, completed, serial = [], 0, None
    with open(path, "rb") as fh:
        while True:
            try:
                page = OggPage(fh)
            except EOFError:
                break
            if serial is None:
                serial = page.serial
            if page.serial == serial and completed < 2:
                header_pages.append(page)
                completed += len(page.packets) - (0 if page.complete else 1)
                continue
            h.update(page.serial.to_bytes(4, "little"))
            h.update(page.position.to_bytes(8, "little", signed=True))
            h.update(bytes([page.continued, page.complete, page.last]))
            for packet in page.packets:
                h.update(len(packet).to_bytes(4, "little"))
                h.update(packet)
    packets = OggPage.to_packets(header_pages, strict=False)
    if len(packets) < 2 or not packets[1].startswith(b"OpusTags"):
        raise WriteError("Opus header packets not found")
    return packets[1], h.hexdigest()


def audio_hash(path, fmt) -> str:
    if fmt == "opus":
        return _opus_scan(path)[1]
    start, end, _ = byte_regions(path, fmt)
    return _hash_range(path, start, end)


def meta_snapshot(path, fmt) -> bytes:
    if fmt == "opus":
        return b"MAO1" + _opus_scan(path)[0]
    start, end, size = byte_regions(path, fmt)
    with open(path, "rb") as fh:
        head = fh.read(start)
        fh.seek(end)
        tail = fh.read(size - end)
    return b"MAS1" + len(head).to_bytes(8, "little") + head + tail


def _opus_comments(packet: bytes) -> dict:
    from mutagen._vorbis import VComment
    data = packet[8:]
    bio = BytesIO(data)
    vc = VComment(bio, framing=False)
    rest = bio.read()
    pad_data = rest if rest and rest[0] & 1 else b""
    return {"vendor": vc.vendor, "comments": list(vc), "pad_data": pad_data}


def meta_hash(path, fmt) -> str:
    snap = meta_snapshot(path, fmt)
    if fmt == "opus":
        parsed = _opus_comments(snap[4:])
        canon = json.dumps([parsed["vendor"], parsed["comments"], parsed["pad_data"].hex()], ensure_ascii=False)
        return hashlib.sha256(canon.encode("utf-8", "surrogatepass")).hexdigest()
    return hashlib.sha256(snap).hexdigest()


def build_restored(src, fmt, snapshot: bytes, dst):
    """Write `dst` = current audio of `src` + original metadata from `snapshot`."""
    if snapshot[:4] == b"MAS1":
        head_len = int.from_bytes(snapshot[4:12], "little")
        head, tail = snapshot[12:12 + head_len], snapshot[12 + head_len:]
        start, end, _ = byte_regions(src, fmt)
        with open(src, "rb") as fin, open(dst, "wb") as fout:
            fout.write(head)
            fin.seek(start)
            remaining = end - start
            while remaining > 0:
                block = fin.read(min(CHUNK, remaining))
                if not block:
                    break
                fout.write(block)
                remaining -= len(block)
            fout.write(tail)
        shutil.copystat(src, dst)
        return
    if snapshot[:4] == b"MAO1":
        from mutagen.oggopus import OggOpus
        parsed = _opus_comments(snapshot[4:])
        shutil.copy2(src, dst)
        f = OggOpus(dst)
        f.tags.clear()
        f.tags.vendor = parsed["vendor"]
        f.tags.extend(parsed["comments"])
        f.tags._pad_data = parsed["pad_data"]
        f.save()
        return
    raise WriteError("unknown snapshot format")


# --------------------------------------------------------------------------
# verified writes
# --------------------------------------------------------------------------

def _fsync_file(path):
    with open(path, "rb+") as fh:
        os.fsync(fh.fileno())


def _fsync_dir(path):
    if os.name == "nt":
        return
    fd = os.open(path, os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def temp_path_for(path: Path) -> Path:
    return path.with_name(f"~ma{secrets.token_hex(4)}{path.suffix}")


def safe_modify(path, fmt, mutate, check, *, verify_audio=True, expected_audio=None, before_swap=None,
                expected_identity=None) -> str:
    """Apply `mutate(p)` to the file's tags and return the new metadata hash.

    Mutates a temporary copy in the same folder, verifies it (audio region unchanged, `check(p)` returns
    no problems), calls `before_swap(temp, new_meta_hash)` so the journal knows what is about to happen,
    re-checks that nobody changed the original (`expected_identity`), then atomically swaps it in.
    Any failure leaves the original file untouched and removes the temporary copy. There is deliberately
    no in-place mode: rewriting the original directly cannot be made safe against crashes or concurrent edits.
    """
    tmp, new_hash = prepare_copy(path, fmt, mutate, check, verify_audio=verify_audio, expected_audio=expected_audio)
    try:
        if before_swap:
            before_swap(tmp, new_hash)
        swap_in(tmp, path, expected_identity=expected_identity, fmt=fmt)
        return new_hash
    finally:
        tmp.unlink(missing_ok=True)


def prepare_copy(path, fmt, mutate, check, *, verify_audio=True, expected_audio=None):
    """Phase 1 of a write: a verified temporary copy next to `path`. Returns (temp path, new metadata hash).
    The original is not touched; on any failure the temporary copy is removed."""
    path = Path(path)
    tmp = temp_path_for(path)
    try:
        shutil.copy2(path, tmp)
        mutate(tmp)
        _fsync_file(tmp)
        if verify_audio and expected_audio and audio_hash(tmp, fmt) != expected_audio:
            raise WriteError("audio data would change; write refused")
        problems = check(tmp)
        if problems:
            raise WriteError("verification failed: " + "; ".join(problems))
        return tmp, meta_hash(tmp, fmt)
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise


def swap_in(tmp, path, expected_identity=None, fmt=None):
    """Phase 2 of a write: atomically replace `path` with the prepared copy.

    With `expected_identity`, the original is re-checked immediately before the replace: if another
    program (foobar2000, a tagger) changed it since it was checked, the replace is abandoned and the
    other program's version is kept. The remaining window is the time between this check and the
    replace itself - microseconds; a program that is still writing holds the file open, which makes
    the replace fail on Windows (FileInUse) instead of losing data."""
    if expected_identity is not None and identity(path, fmt) != tuple(expected_identity):
        raise ConcurrentChange(f"{Path(path).name} was changed by another program after it was checked; "
                               "kept the other program's version and wrote nothing")
    try:
        os.replace(tmp, path)
    except PermissionError as exc:
        raise FileInUse(f"file is locked by another program (foobar2000, Plex?): {exc}") from exc
    _fsync_dir(Path(path).parent)


def create_new_file(path: Path, data: bytes):
    """Create a file that must not exist yet; never overwrites. Partial files are removed."""
    with open(path, "xb") as fh:
        try:
            fh.write(data)
            fh.flush()
            os.fsync(fh.fileno())
        except BaseException:
            fh.close()
            path.unlink(missing_ok=True)
            raise


# --------------------------------------------------------------------------
# filesystem preflight
# --------------------------------------------------------------------------

def _drive_kind(root: Path) -> str:
    text = str(root.resolve())
    if text.startswith("\\\\"):
        return "network"
    if os.name == "nt":
        kinds = {2: "removable", 3: "local", 4: "network", 5: "optical", 6: "ramdisk"}
        try:
            code = ctypes.windll.kernel32.GetDriveTypeW(root.resolve().anchor)
            return kinds.get(code, "unknown")
        except Exception:
            return "unknown"
    try:
        best, kind = "", "local"
        with open("/proc/mounts", encoding="utf-8") as fh:
            for line in fh:
                parts = line.split()
                if len(parts) > 2 and text.startswith(parts[1]) and len(parts[1]) > len(best):
                    best = parts[1]
                    kind = "network" if parts[2] in {"nfs", "nfs4", "cifs", "smb3", "smbfs", "fuse.sshfs"} else "local"
        return kind
    except OSError:
        return "unknown"


def check_filesystem(root, largest_file: int = 0, longest_path: int = 0) -> dict:
    """Test the behaviours safe writing depends on, using temporary files in `root`."""
    root = Path(root)
    checks, ok = [], True

    def add(name, passed, detail, fatal=True):
        nonlocal ok
        checks.append({"check": name, "passed": bool(passed), "fatal": fatal, "detail": detail})
        if fatal and not passed:
            ok = False

    if not root.is_dir():
        add("folder exists", False, f"{root} is not a folder")
        return {"root": str(root), "ok": False, "checks": checks}
    kind = _drive_kind(root)
    add("drive type", True, f"{kind} drive" + (
        "; replace behaviour is decided by the file server - results below are what this share actually does"
        if kind == "network" else ""), fatal=False)
    token = secrets.token_hex(4)
    a, b, c = (root / f"~ma-fscheck-{token}-{n}.tmp" for n in "abc")
    try:
        try:
            a.write_bytes(b"old")
            _fsync_file(a)
            add("create and flush a file", a.read_bytes() == b"old", "ok")
        except OSError as exc:
            add("create and flush a file", False, f"cannot write here: {exc}")
            return {"root": str(root), "ok": False, "checks": checks}

        b.write_bytes(b"new")
        try:
            os.replace(b, a)
            add("atomic replace", a.read_bytes() == b"new" and not b.exists(), "os.replace swaps files correctly")
        except OSError as exc:
            add("atomic replace", False, f"os.replace failed: {exc} - musicaudit cannot write safely on this drive")

        c.write_bytes(b"third")
        with open(a, "rb"):
            try:
                os.replace(c, a)
                add("replace while another program has the file open", True,
                    "allowed - writes succeed even while a file is being read", fatal=False)
            except PermissionError:
                add("replace while another program has the file open", True,
                    "blocked (normal on Windows) - files open in foobar2000/Plex are skipped and retried later",
                    fatal=False)

        before = a.stat().st_mtime_ns
        time.sleep(0.05)
        with open(a, "ab") as fh:
            fh.write(b"x")
        after = a.stat().st_mtime_ns
        add("timestamp resolution", after != before,
            "fine" if after != before else "coarse timestamps: change detection also compares size and tag values",
            fatal=False)

        free = shutil.disk_usage(root).free
        need = max(largest_file * 3, 50 * 1024 * 1024)
        add("free space", free >= need, f"{free // 2**20} MB free, need at least {need // 2**20} MB for temporary copies")

        if os.name == "nt" and longest_path:
            long_ok = _long_paths_enabled()
            add("path length", long_ok or longest_path + 16 < 260,
                f"longest path {longest_path} characters" + ("" if long_ok else
                    "; enable Windows long paths or shorten folders over ~240 characters"))
    finally:
        for p in (a, b, c):
            p.unlink(missing_ok=True)
    return {"root": str(root), "ok": ok, "checks": checks}


def _long_paths_enabled() -> bool:
    if os.name != "nt":
        return True
    try:
        import winreg
        with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, r"SYSTEM\CurrentControlSet\Control\FileSystem") as key:
            return winreg.QueryValueEx(key, "LongPathsEnabled")[0] == 1
    except OSError:
        return False
