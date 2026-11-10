"""Tag fidelity and write safety for FLAC, MP3 and Opus."""
import os
import shutil

import pytest
from mutagen.apev2 import APEv2
from mutagen.flac import FLAC
from mutagen.id3 import COMM, ID3, TCON, TIT2, TPE1, TXXX, TYER
from mutagen.oggopus import OggOpus

from conftest import make_audio, sha
from musicaudit import safety, tagio
from musicaudit.safety import FileInUse, WriteError

FORMATS = ["flac", "mp3", "opus"]


def tagged_file(tmp_path, fmt, *, v23=False, with_ape=False):
    p = make_audio(tmp_path / f"t.{fmt}", seconds=2)
    if fmt == "flac":
        f = FLAC(p)
        f["ARTIST"] = ["Fairuz", "فيروز"]
        f["TITLE"] = "Café \U0001F3B5 日本語"          # decomposed é, emoji, CJK
        f["MY CUSTOM FIELD"] = ["keep", "both values"]
        f["TRACKNUMBER"] = "3/12"
        f.save()
    elif fmt == "opus":
        f = OggOpus(p)
        f["ARTIST"] = ["A", "B"]
        f["CUSTOM"] = "x"
        f.save()
    else:
        t = ID3()
        t.add(TIT2(encoding=1, text="Title"))
        t.add(TPE1(encoding=1, text=["Artist"]))
        t.add(TCON(encoding=1, text="(17)"))
        t.add(TXXX(encoding=1, desc="MY TAG", text="custom"))
        t.add(COMM(encoding=1, lang="eng", desc="", text="a comment"))
        if v23:
            t.add(TYER(encoding=0, text="1999"))
        if with_ape:                                 # standard layout: audio, APEv2, ID3v1 last
            ape = APEv2()
            ape["REPLAYGAIN_TRACK_GAIN"] = "-3.00 dB"
            ape.save(p)
        t.save(p, v2_version=3 if v23 else 4, v1=2)
    return p


def write_with_checks(path, fmt, ops, pictures=()):
    before = tagio.read_tags(path)
    audio = safety.audio_hash(path, fmt)
    safety.safe_modify(path, fmt, lambda t: tagio.write_tags(t, fmt, ops, pictures),
                       lambda t: tagio.verify_write(before, tagio.read_tags(t), ops, len(pictures)),
                       expected_audio=audio)
    assert safety.audio_hash(path, fmt) == audio
    return before, tagio.read_tags(path)


@pytest.mark.parametrize("fmt", FORMATS)
def test_write_changes_only_requested_fields(tmp_path, fmt):
    p = tagged_file(tmp_path, fmt)
    ops = {"album": ["Album ✓"], "bpm": ["124"], "initialkey": ["A#"], "musicbrainz_trackid": ["rec-1"],
           "artists": ["One", "Two"]}
    before, after = write_with_checks(p, fmt, ops, pictures=[(b"\xff\xd8\xff" + b"0" * 64, "image/jpeg")])
    for name, values in ops.items():
        assert after.get(name) == values
    for name in before.fields:
        if name not in ops:
            assert after.get(name) == before.get(name), name
    assert after.pictures == before.pictures + 1
    assert after.custom_count == before.custom_count


def test_mp3_keeps_id3v23_v1_and_ape(tmp_path):
    p = tagged_file(tmp_path, "mp3", v23=True, with_ape=True)
    v1_before = p.read_bytes()[-128:]
    before, after = write_with_checks(p, "mp3", {"artist": ["X", "Y"], "date": ["2001"]})
    assert before.has_id3v1 and after.has_id3v1 and after.has_ape
    assert after.tag_version == "ID3v2.3"
    assert p.read_bytes()[-128:] == v1_before
    assert str(APEv2(p)["REPLAYGAIN_TRACK_GAIN"]) == "-3.00 dB"
    assert after.get("artist") == ["X; Y"]          # ID3v2.3 has no multi-value: joined by the configured separator
    assert after.get("genre") == before.get("genre")


def test_mp3_apev2_replaygain_counts_as_existing(tmp_path):
    p = tagged_file(tmp_path, "mp3", with_ape=True)
    view = tagio.read_tags(p)
    assert view.get("replaygain_track_gain") == []
    assert tagio.existing_values(view, "replaygain_track_gain") == ["-3.00 dB"]


def test_vorbis_number_with_total_is_split_cleanly(tmp_path):
    p = tagged_file(tmp_path, "flac")
    view = tagio.read_tags(p)
    assert view.get("tracknumber") == ["3"] and view.get("totaltracks") == ["12"]
    _, after = write_with_checks(p, "flac", {"totaltracks": ["13"]})
    assert after.get("tracknumber") == ["3"] and after.get("totaltracks") == ["13"]


def test_verify_detects_collateral_change(tmp_path):
    p = tagged_file(tmp_path, "flac")
    before = tagio.read_tags(p)

    def sloppy(t):                        # writes the field AND damages another
        tagio.write_tags(t, "flac", {"album": ["A"]})
        f = FLAC(t)
        del f["MY CUSTOM FIELD"]
        f.save()

    original = sha(p)
    with pytest.raises(WriteError, match="other fields changed"):
        safety.safe_modify(p, "flac", sloppy,
                           lambda t: tagio.verify_write(before, tagio.read_tags(t), {"album": ["A"]}, 0),
                           expected_audio=safety.audio_hash(p, "flac"))
    assert sha(p) == original
    assert not list(tmp_path.glob("~ma*"))


@pytest.mark.parametrize("fmt", FORMATS)
def test_snapshot_restores_original_metadata(tmp_path, fmt):
    p = tagged_file(tmp_path, fmt)
    original_bytes = p.read_bytes()
    snap, pre = safety.meta_snapshot(p, fmt), safety.meta_hash(p, fmt)
    write_with_checks(p, fmt, {"album": ["Changed"], "genre": ["Dub", "Techno"]},
                      pictures=[(b"\x89PNG\r\n\x1a\n" + b"0" * 64, "image/png")])
    out = tmp_path / f"restored.{fmt}"
    safety.build_restored(p, fmt, snap, out)
    assert safety.meta_hash(out, fmt) == pre
    if fmt != "opus":
        assert out.read_bytes() == original_bytes      # byte-identical for FLAC and MP3


@pytest.mark.parametrize("fmt", FORMATS)
def test_crash_during_write_leaves_original_untouched(tmp_path, fmt):
    p = tagged_file(tmp_path, fmt)
    original = sha(p)

    def crashing(t):
        tagio.write_tags(t, fmt, {"album": ["half written"]})
        raise KeyboardInterrupt                       # simulated Ctrl+C / power loss mid-write

    with pytest.raises(KeyboardInterrupt):
        safety.safe_modify(p, fmt, crashing, lambda t: [], expected_audio=safety.audio_hash(p, fmt))
    assert sha(p) == original
    assert not list(tmp_path.glob("~ma*"))


def test_locked_file_is_reported_not_damaged(tmp_path, monkeypatch):
    p = tagged_file(tmp_path, "flac")
    original = sha(p)

    def locked(src, dst):
        raise PermissionError(32, "The process cannot access the file because it is being used")
    monkeypatch.setattr(os, "replace", locked)
    with pytest.raises(FileInUse):
        safety.safe_modify(p, "flac", lambda t: tagio.write_tags(t, "flac", {"album": ["x"]}), lambda t: [],
                           expected_audio=safety.audio_hash(p, "flac"))
    assert sha(p) == original
    assert not list(tmp_path.glob("~ma*"))


def test_audio_change_is_refused(tmp_path):
    p = tagged_file(tmp_path, "flac")
    original = sha(p)

    def damage_audio(t):
        data = bytearray(t.read_bytes())
        data[-100] ^= 0xFF
        t.write_bytes(bytes(data))
    with pytest.raises(WriteError, match="audio data would change"):
        safety.safe_modify(p, "flac", damage_audio, lambda t: [], expected_audio=safety.audio_hash(p, "flac"))
    assert sha(p) == original


def test_create_new_file_never_overwrites(tmp_path):
    target = tmp_path / "cover.jpg"
    target.write_bytes(b"mine")
    with pytest.raises(FileExistsError):
        safety.create_new_file(target, b"theirs")
    assert target.read_bytes() == b"mine"


def test_filesystem_check_passes_and_cleans_up(tmp_path):
    result = safety.check_filesystem(tmp_path, largest_file=1000)
    assert result["ok"], result
    assert {c["check"] for c in result["checks"]} >= {"atomic replace", "free space"}
    assert list(tmp_path.iterdir()) == []


def test_filesystem_check_fails_on_missing_folder(tmp_path):
    assert not safety.check_filesystem(tmp_path / "nope")["ok"]


# ---- database versioning -----------------------------------------------------------------

def test_old_database_is_backed_up_and_migrated(tmp_path):
    import sqlite3
    from musicaudit.store import SCHEMA_VERSION, Store
    path = tmp_path / "old.db"
    db = sqlite3.connect(path)                       # what the first Phase 1 build created
    db.executescript("""CREATE TABLE meta (key TEXT PRIMARY KEY, value TEXT);
                        INSERT INTO meta VALUES ('schema_version', '1');
                        CREATE TABLE snapshots (id INTEGER PRIMARY KEY, run_id INTEGER NOT NULL, path TEXT NOT NULL,
                                                state TEXT NOT NULL, raw BLOB);
                        INSERT INTO snapshots (run_id, path, state) VALUES (1, 'x.flac', 'applied');""")
    db.commit()
    db.close()
    store = Store(path)
    try:
        assert store.one("SELECT value FROM meta WHERE key='schema_version'")["value"] == str(SCHEMA_VERSION)
        assert "group_txn" in {r["name"] for r in store.q("PRAGMA table_info(snapshots)")}
        assert store.one("SELECT path FROM snapshots")["path"] == "x.flac"          # data kept
    finally:
        store.close()
    assert (tmp_path / "old.v1-backup.db").exists()


def test_database_from_a_newer_version_is_refused(tmp_path):
    import sqlite3
    from musicaudit.store import SchemaError, Store
    path = tmp_path / "new.db"
    db = sqlite3.connect(path)
    db.executescript("CREATE TABLE meta (key TEXT PRIMARY KEY, value TEXT); INSERT INTO meta VALUES ('schema_version', '99');")
    db.commit()
    db.close()
    with pytest.raises(SchemaError, match="newer musicaudit"):
        Store(path)


def test_csv_cells_with_hidden_formulas_are_neutralised():
    from musicaudit.review import safe_cell, unsafe_cell
    for text in ('=1+1', ' =1+1', ' @SUM(1)', '\t-2', '  +cmd', '-2.15 dB'):
        cell = safe_cell(text)
        assert cell.startswith("'") and unsafe_cell(cell) == text, text
    for text in ('Dub Techno', '2010-01-01', "it's fine", ''):
        assert safe_cell(text) == text and unsafe_cell(text) == text


# ---- old ID3 versions and undecodable APEv2 tags (found in a real library) ------------------

def _old_id3_files(tmp_path):
    v1 = make_audio(tmp_path / "v1.mp3", seconds=1)
    with open(v1, "ab") as fh:
        fh.write(b"TAG" + b"Title".ljust(30, b"\0") + b"Artist".ljust(30, b"\0") + b"Album".ljust(30, b"\0")
                 + b"1999" + b"c".ljust(28, b"\0") + b"\0\x03\x11")
    v22 = make_audio(tmp_path / "v22.mp3", seconds=1)
    frame = b"TT2" + (10).to_bytes(3, "big") + b"\x00Old Title"
    size = len(frame)
    v22.write_bytes(b"ID3\x02\x00\x00" + bytes([(size >> 21) & 0x7f, (size >> 14) & 0x7f, (size >> 7) & 0x7f, size & 0x7f])
                    + frame + v22.read_bytes())
    return v1, v22


def test_old_id3_versions_are_labelled_and_never_converted_silently(tmp_path):
    v1, v22 = _old_id3_files(tmp_path)
    assert tagio.read_tags(v1).tag_version == "ID3v1 only"
    assert tagio.read_tags(v1).get("title") == ["Title"]
    assert tagio.read_tags(v22).tag_version == "ID3v2.2"
    for p in (v1, v22):
        original = sha(p)
        with pytest.raises(tagio.ConversionNeeded):
            tagio.write_tags(p, "mp3", {"album": ["x"]})
        assert sha(p) == original
    tagio.write_tags(v22, "mp3", {"album": ["x"]}, convert_old_id3=True)
    assert tagio.read_tags(v22).tag_version == "ID3v2.3" and tagio.read_tags(v22).get("title") == ["Old Title"]


def test_undecodable_apev2_tag_does_not_make_the_file_unreadable(tmp_path):
    p = make_audio(tmp_path / "ape.mp3", seconds=1)
    t = ID3()
    t.add(TIT2(encoding=1, text="Readable title"))
    t.save(p, v2_version=3)
    ape = APEv2()
    ape["Artist"] = "x"
    ape.save(p)
    data = bytearray(p.read_bytes())
    data[data.rfind(b"x")] = 0xE0                     # a byte that is not valid UTF-8 (legacy codepage text)
    p.write_bytes(bytes(data))
    view = tagio.read_tags(p)
    assert view.get("title") == ["Readable title"] and view.has_ape
    assert tagio.existing_values(view, "replaygain_track_gain") == [tagio.UNKNOWN_APE_VALUE]


def test_unreadable_files_get_a_plain_language_cause():
    from musicaudit.report import explain_unreadable
    assert explain_unreadable("error: file said 4096 bytes, read 1024 bytes").startswith("file is truncated")
    assert explain_unreadable("FLACNoHeaderError: 'x.flac' is not a valid FLAC file").startswith("not a valid FLAC")
    assert explain_unreadable("HeaderNotFoundError: can't sync to MPEG frame").startswith("no MPEG audio")
