"""Album groups (album gain/peak, album DR) are written to every track or to none."""
import os
import subprocess
import sys
from pathlib import Path

import pytest

from conftest import tree_hashes
from musicaudit import review, safety
from musicaudit.apply import CRASH_HOOK, Applier
from musicaudit.safety import FileInUse
from test_workflow import build_library, discover_and_recommend, enable_writes

ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture
def lib(tmp_path):
    root = tmp_path / "library"
    build_library(root)
    return root


def approve_album_dr(store):
    review.approve(store, category="loudness.dr")      # track DR + the album DR group (3 files)
    return store.q("SELECT id FROM proposals WHERE field='album_dr' AND status='approved'")


def quiet(cfg, store):
    return Applier(store, cfg, log=lambda *a: None)


def test_failed_swap_rolls_back_the_files_already_written(store, cfg, lib, web, faketime, monkeypatch):
    discover_and_recommend(store, cfg, lib, web, faketime, lyrics=False)
    assert len(approve_album_dr(store)) == 3
    enable_writes(store, lib)
    original = tree_hashes(lib)
    real_swap, calls = safety.swap_in, []

    def third_file_locked(tmp, path, **kw):
        calls.append(path)
        if len(calls) == 3:                         # e.g. Plex has the third track open
            raise FileInUse("locked by another program")
        real_swap(tmp, path, **kw)
    monkeypatch.setattr(safety, "swap_in", third_file_locked)
    result = quiet(cfg, store).run(write=True)
    assert result["groups_rolled_back"] == 1 and result["written"] == 0 and result["in_use"] == 3
    assert tree_hashes(lib) == original, "the two tracks already written must be rolled back"
    assert not list(lib.rglob("~ma*"))
    assert store.one("SELECT state FROM group_txns")["state"] == "rolled_back"
    assert store.one("SELECT COUNT(*) AS n FROM proposals WHERE field='album_dr' AND status='approved'")["n"] == 3

    monkeypatch.setattr(safety, "swap_in", real_swap)  # file released: the next run writes the whole album
    result = quiet(cfg, store).run(write=True)
    assert result["written"] == 3 and result["groups_rolled_back"] == 0


def test_verification_failure_in_one_file_writes_nothing(store, cfg, lib, web, faketime, monkeypatch):
    discover_and_recommend(store, cfg, lib, web, faketime, lyrics=False)
    approve_album_dr(store)
    enable_writes(store, lib)
    original = tree_hashes(lib)
    real_prepare, calls = safety.prepare_copy, []

    def second_fails(*args, **kwargs):
        calls.append(1)
        if len(calls) == 2:
            raise safety.WriteError("verification failed: simulated")
        return real_prepare(*args, **kwargs)
    monkeypatch.setattr(safety, "prepare_copy", second_fails)
    result = quiet(cfg, store).run(write=True)
    assert result["failed"] == 3 and result["written"] == 0
    assert tree_hashes(lib) == original
    assert not list(lib.rglob("~ma*"))


def test_stale_member_blocks_the_whole_album(store, cfg, lib, web, faketime):
    discover_and_recommend(store, cfg, lib, web, faketime, lyrics=False)
    approve_album_dr(store)
    enable_writes(store, lib)
    from mutagen.flac import FLAC
    f = FLAC(lib / "Artist - Album" / "01 - First.flac")
    f["ALBUM"] = "edited elsewhere"
    f.save()
    edited = tree_hashes(lib)
    result = quiet(cfg, store).run(write=True)
    assert result["stale"] == 3 and result["written"] == 0
    assert tree_hashes(lib) == edited


def test_limit_never_splits_an_album(store, cfg, lib, web, faketime):
    discover_and_recommend(store, cfg, lib, web, faketime, lyrics=False)
    approve_album_dr(store)
    enable_writes(store, lib)
    result = quiet(cfg, store).run(write=True, limit=1)
    assert result["written"] == 3 and result["album_groups"] == 1


def test_real_crash_mid_album_is_rolled_back(store, cfg, lib, web, faketime):
    discover_and_recommend(store, cfg, lib, web, faketime, lyrics=False)
    approve_album_dr(store)
    enable_writes(store, lib)
    original = tree_hashes(lib)
    store.close()
    env = {**os.environ, CRASH_HOOK: "group-after-first-swap", "PYTHONPATH": str(ROOT)}
    proc = subprocess.run([sys.executable, "-m", "musicaudit", "--db", cfg["database"], "apply", "--write"],
                          env=env, cwd=ROOT, capture_output=True, text=True, timeout=300)
    assert proc.returncode == 3, proc.stderr                       # the process really died mid-album
    assert tree_hashes(lib) != original                            # one track was already replaced
    from musicaudit.store import Store
    s2 = Store(cfg["database"])
    try:
        assert s2.one("SELECT state FROM group_txns")["state"] == "swapping"
        assert quiet(cfg, s2).reconcile() >= 1
        assert tree_hashes(lib) == original, "recovery must roll the album back"
        assert not list(lib.rglob("~ma*"))
        assert s2.one("SELECT state FROM group_txns")["state"] == "rolled_back"
        result = quiet(cfg, s2).run(write=True)                    # and the album can then be written whole
        assert result["written"] == 3
    finally:
        s2.close()


def test_selftest_passes_and_cleans_up(cfg, tmp_path):
    from musicaudit.selftest import run_selftest
    target = tmp_path / "drive"
    target.mkdir()
    lines = []
    assert run_selftest(target, cfg, log=lines.append), "\n".join(lines)
    assert list(target.iterdir()) == []


# ---- rejected members and transactional restore -------------------------------------------

def test_rejected_member_holds_the_whole_album(store, cfg, lib, web, faketime):
    discover_and_recommend(store, cfg, lib, web, faketime, lyrics=False)
    members = [r["id"] for r in store.q("SELECT id FROM proposals WHERE field='album_dr' ORDER BY id")]
    assert len(members) == 3
    review.reject(store, ids=[members[0]])
    review.apply_rules(store, cfg)
    assert store.one("SELECT COUNT(*) AS n FROM proposals WHERE field='album_dr' AND status='eligible'")["n"] == 0
    review.approve(store, ids=members[1:])                    # explicit individual approval of the other two
    enable_writes(store, lib)
    result = quiet(cfg, store).run(write=True)
    assert result["held_back_incomplete_group"] == 2
    from musicaudit import tagio
    for p in (lib / "Artist - Album").iterdir():
        assert not tagio.read_tags(p).get("album_dr"), p.name   # no track got the album value


def write_album(store, cfg, lib, web, faketime):
    discover_and_recommend(store, cfg, lib, web, faketime, lyrics=False)
    original = tree_hashes(lib)
    approve_album_dr(store)
    enable_writes(store, lib)
    run = quiet(cfg, store).run(write=True)
    assert run["written"] == 3
    return original, tree_hashes(lib), run["run_id"]


def test_restore_is_blocked_for_the_whole_album_if_one_track_changed(store, cfg, lib, web, faketime):
    original, written, run = write_album(store, cfg, lib, web, faketime)
    from mutagen.flac import FLAC
    f = FLAC(lib / "Artist - Album" / "01 - First.flac")
    f["COMMENT"] = "edited after the run"
    f.save()
    edited = tree_hashes(lib)
    result = quiet(cfg, store).restore(run, write=True)
    assert result["restored"] == 0 and tree_hashes(lib) == edited
    assert any("album not restored" in note for _, note in result["preview"])
    forced = quiet(cfg, store).restore(run, write=True, force=True)
    assert forced["restored"] == 3
    for name in ("02 - Second.mp3", "03 - Third.opus"):
        key = str(Path("Artist - Album") / name)
        assert tree_hashes(lib)[key] == original[key]


def test_failed_restore_swap_puts_the_album_back(store, cfg, lib, web, faketime, monkeypatch):
    original, written, run = write_album(store, cfg, lib, web, faketime)
    real_swap, calls = safety.swap_in, []

    def second_locked(tmp, path, **kw):
        calls.append(path)
        if len(calls) == 2:
            raise FileInUse("locked by another program")
        real_swap(tmp, path, **kw)
    monkeypatch.setattr(safety, "swap_in", second_locked)
    result = quiet(cfg, store).restore(run, write=True)
    assert result["restored"] == 0
    assert tree_hashes(lib) == written, "the track already restored must be put back"
    assert store.one("SELECT state FROM group_txns")["state"] == "done"
    monkeypatch.setattr(safety, "swap_in", real_swap)
    assert quiet(cfg, store).restore(run, write=True)["restored"] == 3
    assert tree_hashes(lib) == original


def test_real_crash_mid_restore_is_completed(store, cfg, lib, web, faketime):
    original, written, run = write_album(store, cfg, lib, web, faketime)
    store.close()
    env = {**os.environ, CRASH_HOOK: "restore-after-first-swap", "PYTHONPATH": str(ROOT)}
    proc = subprocess.run([sys.executable, "-m", "musicaudit", "--db", cfg["database"], "restore", "--run", str(run),
                           "--write"], env=env, cwd=ROOT, capture_output=True, text=True, timeout=300)
    assert proc.returncode == 3, proc.stderr
    assert tree_hashes(lib) not in (original, written)            # really half-restored
    from musicaudit.store import Store
    s2 = Store(cfg["database"])
    try:
        assert s2.one("SELECT state FROM group_txns")["state"] == "restoring"
        quiet(cfg, s2).reconcile()
        assert tree_hashes(lib) == original, "recovery must finish the restore"
        assert not list(lib.rglob("~ma*"))
        assert s2.one("SELECT state FROM group_txns")["state"] == "restored"
    finally:
        s2.close()
