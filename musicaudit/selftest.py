"""`selftest FOLDER`: prove the safety mechanisms on this computer, this drive and this filesystem.

Creates a throwaway album (FLAC, MP3 with ID3v2.3 + ID3v1 + APEv2, Opus) inside
FOLDER\\~musicaudit-selftest-XXXX, with its own database, runs the full cycle there and deletes
the folder afterwards. Your library and your normal database are never touched.

Steps: filesystem check, scan, analysis, proposals, preview is read-only, a real crash in a
separate process in the middle of an album write followed by recovery, a file held open by
another program, a verified write, exact restore, and long-path support.
"""
from __future__ import annotations

import copy
import hashlib
import json
import os
import secrets
import shutil
import subprocess
import sys
import traceback
from pathlib import Path

import numpy as np
import soundfile as sf

from . import review, safety, scan, tagio
from .apply import CRASH_HOOK, Applier
from .store import Store, now

PACKAGE_PARENT = Path(__file__).resolve().parents[1]


class StepFailed(Exception):
    pass


def _hashes(folder: Path) -> dict:
    return {p.name: hashlib.sha256(p.read_bytes()).hexdigest() for p in sorted(folder.iterdir()) if p.is_file()}


def _make_album(album: Path):
    from mutagen.apev2 import APEv2
    from mutagen.flac import FLAC
    from mutagen.id3 import ID3, TALB, TIT2, TPE1, TRCK, TXXX
    from mutagen.oggopus import OggOpus
    album.mkdir(parents=True)
    rng = np.random.default_rng(7)

    def audio(seconds, sr, level):
        n = int(seconds * sr)
        env = 10 ** ((level + 5 * np.sin(2 * np.pi * np.arange(n) / sr / 2)) / 20)
        return (rng.standard_normal((n, 2)) * 0.2 * env[:, None]).clip(-1, 1).astype("float32")
    flac, mp3, opus = album / "01 - Track.flac", album / "02 - Track.mp3", album / "03 - Track.opus"
    sf.write(flac, audio(6, 44100, -10), 44100, subtype="PCM_16")
    sf.write(mp3, audio(6, 44100, -14), 44100, format="MP3", subtype="MPEG_LAYER_III")
    sf.write(opus, audio(6, 48000, -12), 48000, format="OGG", subtype="OPUS")
    f = FLAC(flac)
    f.update({"TITLE": "القمر – Café", "ALBUM": "Selftest Album", "TRACKNUMBER": "1", "MY CUSTOM FIELD": "keep me"})
    f["ARTIST"] = ["Selftest Artist", "Guest Artist"]
    f.save()
    t = ID3()
    for frame in (TIT2(encoding=1, text="Track Two"), TPE1(encoding=1, text="Selftest Artist"),
                  TALB(encoding=1, text="Selftest Album"), TRCK(encoding=1, text="2"),
                  TXXX(encoding=1, desc="MY TAG", text="keep me too")):
        t.add(frame)
    ape = APEv2()                                    # standard layout: audio, APEv2, ID3v1 last
    ape["COMMENT"] = "APEv2 tag that must survive"
    ape.save(mp3)
    t.save(mp3, v2_version=3, v1=2)
    o = OggOpus(opus)
    o.update({"TITLE": "Track Three", "ARTIST": "Selftest Artist", "ALBUM": "Selftest Album", "TRACKNUMBER": "3"})
    o.save()
    return [flac, mp3, opus]


def run_selftest(folder, base_cfg, log=print, keep=False) -> bool:
    folder = Path(folder).resolve()
    if not folder.is_dir():
        log(f"[FAIL] {folder} is not a folder")
        return False
    work = folder / f"~musicaudit-selftest-{secrets.token_hex(3)}"
    lib = work / "lib"
    album = lib / "Selftest Artist - Selftest Album"
    results = []

    def record(status, name, detail=""):
        results.append((status, name, detail))
        log(f"  [{status}] {name}" + (f": {detail}" if detail else ""))
        if status == "FAIL":
            raise StepFailed(name)

    def expect(condition, name, detail=""):
        record("PASS" if condition else "FAIL", name, detail)

    cfg = copy.deepcopy(base_cfg)
    cfg["database"] = str(work / "selftest.db")
    cfg["analysis"].update(jobs=2, musical=False)
    cfg["musicbrainz"]["enabled"] = False
    cfg["artwork"]["mode"] = "none"
    cfg["write"]["require_fs_check"] = True
    store = None
    log(f"selftest in {work}")
    try:
        files = _make_album(album)
        original = _hashes(album)
        audio_before = {p.name: safety.audio_hash(p, tagio.detect_format(p)) for p in files}
        store = Store(cfg["database"])

        fs = safety.check_filesystem(lib, largest_file=max(p.stat().st_size for p in files))
        with store.tx():
            store.x("INSERT OR REPLACE INTO fs_checks VALUES (?,?,?,?)", (str(lib), now(), int(fs["ok"]), json.dumps(fs)))
        for c in fs["checks"]:
            log(f"      {c['check']}: {c['detail']}")
        expect(fs["ok"], "filesystem check")

        stats = scan.scan(store, cfg, lib, log=lambda *a: None)
        expect(stats["found"] == 3 and stats["errors"] == 0, "scan reads FLAC, MP3 and Opus", f"{stats['found']} files")
        result = scan.analyze(store, cfg, lib, log=lambda *a: None)
        expect(result["errors"] == 0, "audio analysis", f"{result['analysed']} files")

        from .recommend import Recommender
        created = Recommender(store, cfg, log=lambda *a: None).run(lib, musicbrainz=False, artwork=False, lyrics=False)
        expect(sum(created.values()) > 0, "proposals created", ", ".join(f"{k}: {v}" for k, v in created.items()))
        review.approve(store, category="loudness", actor="selftest")
        groups = store.one("SELECT COUNT(*) AS n FROM proposals WHERE group_key IS NOT NULL AND status='approved'")["n"]
        expect(groups >= 3, "album group approved", f"{groups} album-level proposals")

        applier = Applier(store, cfg, log=lambda *a: None)
        preview = applier.run(write=False)
        expect(preview["fields"] > 0 and _hashes(album) == original, "preview writes nothing")

        # a real crash in another process, right after the first file of the album was replaced
        store.close()
        store = None
        env = {**os.environ, CRASH_HOOK: "group-after-first-swap",
               "PYTHONPATH": str(PACKAGE_PARENT) + os.pathsep + os.environ.get("PYTHONPATH", "")}
        proc = subprocess.run([sys.executable, "-m", "musicaudit", "--db", cfg["database"], "apply", "--write"],
                              env=env, cwd=PACKAGE_PARENT, capture_output=True, text=True, timeout=600)
        changed = _hashes(album) != original
        expect(proc.returncode == 3 and changed, "simulated power cut in the middle of an album write",
               "process killed after replacing 1 of 3 files" if changed else (proc.stderr or proc.stdout)[-300:])
        store = Store(cfg["database"])
        applier = Applier(store, cfg, log=lambda *a: None)
        applier.reconcile()
        leftovers = list(work.rglob("~ma*.*"))
        expect(_hashes(album) == original and not leftovers, "recovery rolls the album back to the original bytes",
               "no temporary files left behind" if not leftovers else f"left: {leftovers}")

        # a file held open by another program (like foobar2000 playing it)
        with open(files[0], "rb"):
            held = applier.run(write=True)
        if held["in_use"]:
            expect(_hashes(album) == original and held["groups_rolled_back"] == 1,
                   "file held open: whole album skipped and rolled back, nothing damaged")
            result = applier.run(write=True)
        else:
            record("INFO", "file held open", "this system allows replacing open files, so there is nothing to block")
            result = held
        expect(result["written"] == 3, "write the album (all three files)", f"run {result['run_id']}")
        audio_after = {p.name: safety.audio_hash(p, tagio.detect_format(p)) for p in files}
        expect(audio_after == audio_before, "audio data unchanged by the write")
        flac, mp3 = tagio.read_tags(files[0]), tagio.read_tags(files[1])
        expect(flac.get("album_dr") and flac.get("artist") == ["Selftest Artist", "Guest Artist"]
               and flac.raw[("MY CUSTOM FIELD", "keep me")] == 1 and flac.get("title") == ["القمر – Café"],
               "new tags written; multi-value, custom and Unicode fields kept")
        expect(mp3.tag_version == "ID3v2.3" and mp3.has_ape and mp3.has_id3v1, "MP3 kept ID3v2.3, ID3v1 and APEv2")

        # restore, interrupted by a real crash after the first track, then completed by recovery
        written_hashes = _hashes(album)
        run_id = result["run_id"]
        store.close()
        store = None
        env[CRASH_HOOK] = "restore-after-first-swap"
        proc = subprocess.run([sys.executable, "-m", "musicaudit", "--db", cfg["database"], "restore", "--run",
                               str(run_id), "--write"], env=env, cwd=PACKAGE_PARENT, capture_output=True, text=True,
                              timeout=600)
        half = _hashes(album) not in (original, written_hashes)
        expect(proc.returncode == 3 and half, "simulated power cut in the middle of an album restore",
               "process killed after restoring 1 of 3 files" if half else (proc.stderr or proc.stdout)[-300:])
        store = Store(cfg["database"])
        applier = Applier(store, cfg, log=lambda *a: None)
        applier.reconcile()
        now_hashes = _hashes(album)
        opus_ok = safety.meta_hash(files[2], "opus") == store.one(
            "SELECT pre_meta_hash FROM snapshots WHERE path=? AND state='restored'", (str(files[2]),))["pre_meta_hash"]
        exact = all(now_hashes[n] == original[n] for n in (files[0].name, files[1].name))
        leftovers = list(work.rglob("~ma*.*"))
        expect(exact and opus_ok and not leftovers,
               "recovery finishes the restore: FLAC and MP3 byte-for-byte, Opus tag-for-tag, no temporary files")

        # another program edits the file between our preparation and the replace
        victim = album / "edit-race.flac"
        shutil.copy2(files[0], victim)
        view = tagio.read_tags(victim)
        ops = {"album": ["musicaudit value"]}
        checked = safety.identity(victim, "flac")
        tmp, _ = safety.prepare_copy(victim, "flac", lambda t: tagio.write_tags(t, "flac", ops),
                                     lambda t: tagio.verify_write(view, tagio.read_tags(t), ops, 0),
                                     expected_audio=safety.audio_hash(victim, "flac"))
        from mutagen.flac import FLAC
        other = FLAC(victim)
        other["COMMENT"] = "edited by another program"
        other.save()
        try:
            safety.swap_in(tmp, victim, expected_identity=checked, fmt="flac")
            kept = False
        except safety.ConcurrentChange:
            kept = True
        finally:
            tmp.unlink(missing_ok=True)
        after = FLAC(victim)
        expect(kept and after.get("COMMENT") == ["edited by another program"] and "musicaudit value" not in
               (after.get("ALBUM") or []), "an edit made by another program during a write is detected and kept")
        victim.unlink()

        # long paths: tag and restore a real audio file in a folder deeper than the classic 260-character limit
        deep = lib
        while len(str(deep)) < 280:
            deep = deep / "very long folder name for the long path test"
        try:
            deep.mkdir(parents=True)
            target = deep / "01 - Track.flac"
            shutil.copy2(files[0], target)
        except OSError:
            record("INFO", "long paths (over 260 characters)",
                   "NOT supported: files in folders deeper than ~240 characters cannot be tagged until "
                   "Windows long paths are enabled (see README)")
        else:
            before_bytes = target.read_bytes()
            view = tagio.read_tags(target)
            snap = safety.meta_snapshot(target, "flac")
            audio = safety.audio_hash(target, "flac")
            ops = {"album": ["long path write"]}
            safety.safe_modify(target, "flac", lambda t: tagio.write_tags(t, "flac", ops),
                               lambda t: tagio.verify_write(view, tagio.read_tags(t), ops, 0),
                               expected_audio=audio, expected_identity=safety.identity(target, "flac"))
            tagged = tagio.read_tags(target).get("album") == ["long path write"]
            tmp = safety.temp_path_for(target)
            safety.build_restored(target, "flac", snap, tmp)
            safety.swap_in(tmp, target)
            expect(tagged and target.read_bytes() == before_bytes and safety.audio_hash(target, "flac") == audio,
                   f"long path ({len(str(target))} characters): tag written and restored byte-for-byte")
    except StepFailed:
        pass
    except Exception as exc:
        results.append(("FAIL", "unexpected error", f"{type(exc).__name__}: {exc}"))
        log(f"  [FAIL] unexpected error: {type(exc).__name__}: {exc}")
        log(traceback.format_exc())
    finally:
        if store:
            store.close()
        if keep:
            log(f"kept test folder: {work}")
        else:
            shutil.rmtree(work, ignore_errors=True)
    ok = all(status != "FAIL" for status, _, _ in results)
    log(f"SELFTEST {'PASSED' if ok else 'FAILED'} on {folder} "
        f"({sum(s == 'PASS' for s, _, _ in results)} checks passed)")
    return ok
