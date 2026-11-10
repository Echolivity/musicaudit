"""Another program (foobar2000, a tagger) edits a file while musicaudit is working on it.
The other program's edit must always survive, and nothing half-done may be left behind."""
from pathlib import Path

import pytest
from mutagen.flac import FLAC
from mutagen.oggopus import OggOpus

from conftest import tree_hashes
from musicaudit import review, safety, tagio
from musicaudit.apply import Applier
from musicaudit.safety import FileInUse
from test_workflow import build_library, discover_and_recommend, enable_writes


@pytest.fixture
def lib(tmp_path):
    root = tmp_path / "library"
    build_library(root)
    return root


def album(lib):
    return lib / "Artist - Album"


def foobar_edit(path: Path):
    """What foobar2000 does when you change a tag: rewrite the file's metadata."""
    f = FLAC(path) if path.suffix == ".flac" else OggOpus(path)
    f["COMMENT"] = "edited in foobar2000 meanwhile"
    f.save()


def has_edit(path: Path):
    return "edited in foobar2000 meanwhile" in (tagio.read_tags(path).raw and
                                                 [v for (k, v) in tagio.read_tags(path).raw if k == "COMMENT"])


def quiet(cfg, store):
    return Applier(store, cfg, log=lambda *a: None)


def prepare(store, cfg, lib, web, faketime, category):
    discover_and_recommend(store, cfg, lib, web, faketime, lyrics=False)
    review.approve(store, category=category)
    enable_writes(store, lib)


def test_edit_between_prepare_and_swap_survives_single_file(store, cfg, lib, web, faketime, monkeypatch):
    prepare(store, cfg, lib, web, faketime, "loudness.lra")         # track-level only: one file per unit
    target = album(lib) / "01 - First.flac"
    real_prepare = safety.prepare_copy

    def edit_meanwhile(path, *args, **kwargs):
        result = real_prepare(path, *args, **kwargs)
        if Path(path) == target:
            foobar_edit(target)                                     # the user edits while the copy is ready
        return result
    monkeypatch.setattr(safety, "prepare_copy", edit_meanwhile)
    result = quiet(cfg, store).run(write=True)
    assert result["stale"] == 1 and result["written"] == 2
    assert has_edit(target) and not tagio.read_tags(target).get("lra"), "the edit wins, our write is abandoned"
    assert not list(lib.rglob("~ma*"))
    row = store.one("SELECT p.status FROM proposals p JOIN files f ON f.id=p.file_id "
                    "WHERE p.field='lra' AND f.path=?", (str(target),))
    assert row["status"] == "stale"


def test_edit_during_album_swap_rolls_album_back_and_keeps_edit(store, cfg, lib, web, faketime, monkeypatch):
    prepare(store, cfg, lib, web, faketime, "loudness.dr")          # includes the 3-track album DR group
    third = album(lib) / "03 - Third.opus"
    real_swap, calls = safety.swap_in, []

    def edit_third_after_first_swap(tmp, path, **kw):
        real_swap(tmp, path, **kw)
        calls.append(path)
        if len(calls) == 1:
            foobar_edit(third)                                      # edited while the album is being swapped
    monkeypatch.setattr(safety, "swap_in", edit_third_after_first_swap)
    before = tree_hashes(lib)
    result = quiet(cfg, store).run(write=True)
    assert result["stale"] == 3 and result["written"] == 0 and result["groups_rolled_back"] == 1
    after = tree_hashes(lib)
    for name in ("01 - First.flac", "02 - Second.mp3"):
        key = str(Path("Artist - Album") / name)
        assert after[key] == before[key], f"{name} must be rolled back"
    assert has_edit(third)
    assert not list(lib.rglob("~ma*"))


def test_rollback_does_not_overwrite_an_edit_made_after_our_swap(store, cfg, lib, web, faketime, monkeypatch):
    prepare(store, cfg, lib, web, faketime, "loudness.dr")
    first = album(lib) / "01 - First.flac"
    real_swap, calls = safety.swap_in, []

    def first_edited_then_third_locked(tmp, path, **kw):
        calls.append(path)
        if len(calls) == 3:
            foobar_edit(first)                                      # user edits a track we already replaced...
            raise FileInUse("locked by another program")            # ...and then the album has to be rolled back
        real_swap(tmp, path, **kw)
    monkeypatch.setattr(safety, "swap_in", first_edited_then_third_locked)
    quiet(cfg, store).run(write=True)
    monkeypatch.setattr(safety, "swap_in", real_swap)
    assert has_edit(first), "the rollback must not overwrite the user's newer edit"
    assert store.one("SELECT state FROM group_txns")["state"] == "partial"     # reported, with the restore command


def test_edit_during_restore_survives(store, cfg, lib, web, faketime, monkeypatch):
    prepare(store, cfg, lib, web, faketime, "loudness.lra")
    run = quiet(cfg, store).run(write=True)["run_id"]
    target = album(lib) / "01 - First.flac"
    real_prepare_from = Applier._prepare_from

    def edit_meanwhile(self, s, raw, expected):
        tmp = real_prepare_from(self, s, raw, expected)
        if Path(s["path"]) == target:
            foobar_edit(target)
        return tmp
    monkeypatch.setattr(Applier, "_prepare_from", edit_meanwhile)
    result = quiet(cfg, store).restore(run, write=True)
    assert result["restored"] == 2 and result["skipped"] == 1
    assert has_edit(target) and tagio.read_tags(target).get("lra"), "restore abandoned; the edited file is untouched"
    assert any("kept the other program's version" in note for _, note in result["preview"])
    assert not list(lib.rglob("~ma*"))


def test_edit_during_album_restore_puts_album_back_and_keeps_edit(store, cfg, lib, web, faketime, monkeypatch):
    prepare(store, cfg, lib, web, faketime, "loudness.dr")
    run = quiet(cfg, store).run(write=True)["run_id"]
    written = tree_hashes(lib)
    real_swap, calls, edited = safety.swap_in, [], []

    def edit_another_track_after_first_restore(tmp, path, **kw):
        real_swap(tmp, path, **kw)
        calls.append(Path(path))
        if len(calls) == 1:                          # edit a track that has not been restored yet
            other = next(p for p in sorted(album(lib).iterdir())
                         if p != calls[0] and p.suffix in (".flac", ".opus"))
            foobar_edit(other)
            edited.append(other)
    monkeypatch.setattr(safety, "swap_in", edit_another_track_after_first_restore)
    result = quiet(cfg, store).restore(run, write=True)
    assert result["restored"] == 0
    now = tree_hashes(lib)
    for p in album(lib).iterdir():
        key = str(Path("Artist - Album") / p.name)
        if p == edited[0]:
            assert has_edit(p)
        else:
            assert now[key] == written[key], f"{p.name} must be put back to its pre-restore state"
    assert not list(lib.rglob("~ma*"))
