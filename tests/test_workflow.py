"""End to end: discover -> recommend -> review -> apply -> restore, with a simulated web."""
import csv
import os
import json
import sys
from pathlib import Path

import pytest
from mutagen.flac import FLAC
from mutagen.id3 import ID3, TALB, TIT2, TPE1, TRCK
from mutagen.oggopus import OggOpus

from conftest import make_audio, tree_hashes
from musicaudit import apply as apply_mod
from musicaudit import review, scan
from musicaudit.apply import Applier
from musicaudit.providers import Http
from musicaudit.recommend import Recommender
from musicaudit.safety import WriteError, check_filesystem
from musicaudit.store import now
from musicaudit import tagio

JPEG = b"\xff\xd8\xff\xe0" + b"cover" * 50


def build_library(root: Path):
    album = root / "Artist - Album"
    f1 = make_audio(album / "01 - First.flac", seconds=4, seed=1)
    f2 = make_audio(album / "02 - Second.mp3", seconds=4, seed=2, level_db=-16)
    f3 = make_audio(album / "03 - Third.opus", seconds=4, seed=3)
    f = FLAC(f1)
    f.update({"TITLE": "First", "ARTIST": "Artist", "ALBUM": "Album", "TRACKNUMBER": "1", "COMMENT": "mine"})
    f.save()
    t = ID3()
    for frame in (TIT2(encoding=1, text="Second Wrong"), TPE1(encoding=1, text="Artist"),
                  TALB(encoding=1, text="Album"), TRCK(encoding=1, text="2")):
        t.add(frame)
    t.save(f2, v2_version=3)
    o = OggOpus(f3)
    o.update({"TITLE": "Third", "ARTIST": "Artist", "ALBUM": "Album"})
    o.save()
    return album


def fake_musicbrainz(web):
    credit = [{"name": "Artist", "joinphrase": "", "artist": {"id": "art-1", "name": "Artist"}}]
    tracks = [{"id": f"t{i}", "position": i, "number": str(i), "title": t, "artist-credit": credit,
               "recording": {"id": f"rec{i}", "title": t, "artist-credit": credit}}
              for i, t in enumerate(["First", "Second", "Third"], 1)]
    web.json("https://musicbrainz.org/ws/2/release/?", {"releases": [{"id": "rel-1", "score": 100, "track-count": 3}]})
    web.json("https://musicbrainz.org/ws/2/release/rel-1", {
        "id": "rel-1", "title": "Album", "date": "2010-01-01", "country": "XW", "artist-credit": credit,
        "release-group": {"id": "rg-1", "first-release-date": "1995", "primary-type": "Album"},
        "label-info": [], "media": [{"position": 1, "format": "Digital Media", "track-count": 3, "tracks": tracks}]})
    web.json("https://musicbrainz.org/ws/2/release-group/rg-1", {"genres": [{"name": "dub techno", "count": 5}]})
    web.route("https://coverartarchive.org/release/rel-1/front-1200", lambda url: (200, JPEG, {}))
    web.route("https://lrclib.net/api/get", lambda url: (
        (200, json.dumps({"id": 9, "syncedLyrics": "[00:01.00] la la", "instrumental": False}).encode(), {})
        if "track_name=First" in url else (404, b"", {})))
    web.json("https://lrclib.net/api/search", [])


@pytest.fixture
def lib(tmp_path):
    root = tmp_path / "library"
    build_library(root)
    return root


def discover_and_recommend(store, cfg, root, web, faketime, lyrics=True):
    scan.scan(store, cfg, root, log=lambda *a: None)
    scan.analyze(store, cfg, root, log=lambda *a: None)
    http = Http(store, cfg, opener=web, sleep=faketime.sleep, clock=faketime.clock)
    return Recommender(store, cfg, http=http, log=lambda *a: None).run(root, lyrics=lyrics)


def enable_writes(store, root):
    result = check_filesystem(Path(root).resolve())
    with store.tx():
        store.x("INSERT OR REPLACE INTO fs_checks VALUES (?,?,?,?)", (str(Path(root).resolve()), now(),
                                                                     int(result["ok"]), json.dumps(result)))


def proposal(store, field, name):
    return store.one("SELECT p.* FROM proposals p JOIN files f ON f.id=p.file_id WHERE p.field=? AND f.path LIKE ?",
                     (field, f"%{name}%"))


def test_full_cycle_is_read_only_until_write_and_exactly_reversible(store, cfg, lib, web, faketime):
    fake_musicbrainz(web)
    original = tree_hashes(lib)
    discover_and_recommend(store, cfg, lib, web, faketime)
    assert tree_hashes(lib) == original, "discover/recommend must not touch the library"

    title2 = proposal(store, "title", "Second")
    assert title2["conflict"] == 1 and title2["status"] == "proposed"       # never eligible
    assert proposal(store, "album", "Third") is None                         # already correct: nothing proposed
    assert proposal(store, "tracknumber", "Third")["status"] == "eligible"   # fill-only, confident
    assert proposal(store, "genre", "First")["status"] == "proposed"         # genre suggestions need review
    assert proposal(store, "originaldate", "First")["proposed"] == '["1995"]'
    assert store.one("SELECT COUNT(*) AS n FROM proposals WHERE target='file'")["n"] == 2   # cover + lyrics

    review.approve(store, actor="test")
    applier = Applier(store, cfg, log=lambda *a: None)
    with pytest.raises(WriteError, match="filesystem check"):
        applier.run(write=True)
    assert applier.run(write=False)["fields"] > 0
    assert tree_hashes(lib) == original, "preview must not write"

    enable_writes(store, lib)
    result = applier.run(write=True)
    assert result["written"] >= 4 and result["failed"] == 0

    album = lib / "Artist - Album"
    flac = tagio.read_tags(album / "01 - First.flac")
    assert flac.get("date") == ["2010-01-01"] and flac.get("musicbrainz_albumid") == ["rel-1"]
    assert flac.raw[("COMMENT", "mine")] == 1                                 # custom field kept
    mp3 = tagio.read_tags(album / "02 - Second.mp3")
    assert mp3.get("title") == ["Second Wrong"] and mp3.tag_version == "ID3v2.3"
    assert (album / "cover.jpg").read_bytes() == JPEG
    assert (album / "01 - First.lrc").read_text(encoding="utf-8") == "[00:01.00] la la"
    opus = tagio.read_tags(album / "03 - Third.opus")
    assert opus.get("tracknumber") == ["3"] and not opus.get("r128_track_gain")   # Opus gain off by default

    # re-running recommend proposes nothing new for applied values; the conflict stays a conflict
    before = store.one("SELECT COUNT(*) AS n FROM proposals")["n"]
    scan.scan(store, cfg, lib, log=lambda *a: None)
    http = Http(store, cfg, opener=web, sleep=faketime.sleep, clock=faketime.clock)
    Recommender(store, cfg, http=http, log=lambda *a: None).run(lib)
    assert store.one("SELECT COUNT(*) AS n FROM proposals WHERE status IN ('proposed','eligible') "
                     "AND conflict=0 AND target='tag' AND category='musicbrainz'")["n"] == 0
    assert store.one("SELECT COUNT(*) AS n FROM proposals")["n"] >= before

    restored = applier.restore(result["run_id"], write=True)
    assert restored["skipped"] == 0
    assert tree_hashes(lib) == original, "restore must return every file to its exact original state"


def test_file_changed_after_scan_is_not_written(store, cfg, lib, web, faketime):
    fake_musicbrainz(web)
    discover_and_recommend(store, cfg, lib, web, faketime, lyrics=False)
    review.approve(store)
    target = lib / "Artist - Album" / "01 - First.flac"
    f = FLAC(target)
    f["ALBUM"] = "Edited in foobar2000"
    f.save()
    edited = tree_hashes(lib)
    enable_writes(store, lib)
    result = Applier(store, cfg, log=lambda *a: None).run(write=True)
    assert result["stale"] >= 1
    assert tree_hashes(lib)[str(target.relative_to(lib))] == edited[str(target.relative_to(lib))]
    assert FLAC(target)["ALBUM"] == ["Edited in foobar2000"]


def test_rejected_proposals_are_not_proposed_again(store, cfg, lib, web, faketime):
    fake_musicbrainz(web)
    discover_and_recommend(store, cfg, lib, web, faketime, lyrics=False)
    pid = proposal(store, "date", "First")["id"]
    review.reject(store, ids=[pid])
    http = Http(store, cfg, opener=web, sleep=faketime.sleep, clock=faketime.clock)
    Recommender(store, cfg, http=http, log=lambda *a: None).run(lib)
    rows = store.q("SELECT status FROM proposals p JOIN files f ON f.id=p.file_id WHERE p.field='date' AND f.path LIKE '%First%'")
    assert [r["status"] for r in rows] == ["rejected"]


def test_album_group_is_all_or_nothing(store, cfg, lib, web, faketime):
    discover_and_recommend(store, cfg, lib, web, faketime, lyrics=False)
    group = store.q("SELECT id FROM proposals WHERE field='replaygain_album_gain'")
    assert len(group) == 2                                      # FLAC + MP3 (Opus excluded by default)
    review.approve(store, ids=[group[0]["id"]])
    enable_writes(store, lib)
    result = Applier(store, cfg, log=lambda *a: None).run(write=True)
    assert result["held_back_incomplete_group"] == 1 and result["written"] == 0


def test_existing_album_gain_from_another_tool_blocks_the_group(store, cfg, lib, web, faketime):
    f = FLAC(lib / "Artist - Album" / "01 - First.flac")
    f["REPLAYGAIN_ALBUM_GAIN"] = "-9.99 dB"
    f.save()
    discover_and_recommend(store, cfg, lib, web, faketime, lyrics=False)
    rows = store.q("SELECT status, conflict FROM proposals WHERE field='replaygain_album_gain'")
    assert rows and all(r["conflict"] == 1 and r["status"] == "proposed" for r in rows)


def test_crash_between_swap_and_journal_is_reconciled(store, cfg, lib, web, faketime, monkeypatch):
    discover_and_recommend(store, cfg, lib, web, faketime, lyrics=False)
    review.approve(store, category="loudness.dr")
    enable_writes(store, lib)

    def power_cut(path):
        raise SystemExit("simulated crash after the file was swapped")
    monkeypatch.setattr(apply_mod, "read_one", power_cut)
    with pytest.raises(SystemExit):
        Applier(store, cfg, log=lambda *a: None).run(write=True)
    assert store.one("SELECT state FROM snapshots ORDER BY id LIMIT 1")["state"] == "replacing"
    monkeypatch.undo()
    fixed = Applier(store, cfg, log=lambda *a: None).reconcile()
    assert fixed == 1
    assert store.one("SELECT state FROM snapshots ORDER BY id LIMIT 1")["state"] == "applied"
    assert not list(lib.rglob("~ma*"))


def test_musicbrainz_outage_does_not_stop_the_run(store, cfg, lib, web, faketime):
    web.route("https://musicbrainz.org/", lambda url: (503, b"", {}))
    created = discover_and_recommend(store, cfg, lib, web, faketime, lyrics=False)
    assert created.get("loudness.replaygain")
    note = store.one("SELECT note FROM albums")["note"]
    assert note.startswith("MusicBrainz unavailable")


def test_csv_review_round_trip(store, cfg, lib, web, faketime, tmp_path):
    fake_musicbrainz(web)
    discover_and_recommend(store, cfg, lib, web, faketime, lyrics=False)
    path = tmp_path / "p.csv"
    review.export_csv(store, path)
    with open(path, encoding="utf-8-sig") as fh:
        rows = list(csv.DictReader(fh))
    conflict = next(r for r in rows if r["conflict"])
    conflict["decision"] = "approve"
    others = [r for r in rows if r is not conflict]
    others[0]["decision"] = "reject"
    reformatted = next(r for r in others[1:] if r["field"] == "date")
    reformatted["decision"], reformatted["proposed"] = "approve", "1/1/2010"     # what Excel does to dates
    tampered = others[2] if others[2] is not reformatted else others[3]
    tampered["decision"], tampered["check"] = "approve", "k0000000000"
    with open(path, "w", newline="", encoding="utf-8-sig") as fh:
        w = csv.DictWriter(fh, fieldnames=list(rows[0]))
        w.writeheader()
        w.writerows(rows)
    result = review.import_csv(store, path)
    assert result["approved"] == 2 and result["rejected"] == 1
    assert any("check code" in w for w in result["warnings"])
    assert any("value different from the proposal" in w for w in result["warnings"])
    stored = store.one("SELECT proposed, status FROM proposals WHERE id=?", (int(reformatted["id"]),))
    assert stored["status"] == "approved" and stored["proposed"] == '["2010-01-01"]'   # the cell edit is never imported
    assert store.one("SELECT status FROM proposals WHERE id=?", (int(tampered["id"]),))["status"] != "approved"
    events = store.q("SELECT actor FROM events WHERE proposal_id=? AND action='approved'", (int(conflict["id"]),))
    assert events and events[0]["actor"].startswith("csv:")


def test_csv_export_neutralises_formulas(store, cfg, lib, web, faketime, tmp_path):
    fake_musicbrainz(web)
    hostile = '=HYPERLINK("http://evil.invalid","click")'
    web.json("https://musicbrainz.org/ws/2/release/rel-1", {
        "id": "rel-1", "title": hostile, "date": "2010", "artist-credit": [{"name": "@SUM(1)", "artist": {"id": "a"}}],
        "release-group": {"id": "rg-1"}, "media": [{"position": 1, "track-count": 3, "tracks": [
            {"id": f"t{i}", "position": i, "title": t, "recording": {"id": f"r{i}", "title": t}}
            for i, t in enumerate(["First", "Second", "Third"], 1)]}]})
    discover_and_recommend(store, cfg, lib, web, faketime, lyrics=False)
    path = tmp_path / "p.csv"
    review.export_csv(store, path)
    with open(path, encoding="utf-8-sig") as fh:
        rows = list(csv.DictReader(fh))
    cells = [v for r in rows for k, v in r.items() if k not in ("id", "check", "confidence")]
    assert not any(c.startswith(review.FORMULA_START) for c in cells), "no cell may start like a formula"
    assert any(c == "'" + hostile for c in cells)
    gain = next(r for r in rows if r["field"] == "replaygain_track_gain")
    assert gain["proposed"].startswith("'-")                       # negative gains are neutralised too...
    gain["decision"] = "approve"
    with open(path, "w", newline="", encoding="utf-8-sig") as fh:
        w = csv.DictWriter(fh, fieldnames=list(rows[0]))
        w.writeheader()
        w.writerows(rows)
    result = review.import_csv(store, path)
    assert result["approved"] == 1 and not result["warnings"]       # ...and still import cleanly


def test_in_place_writing_is_refused(tmp_path):
    from musicaudit.config import ConfigError, load_config
    conf = tmp_path / "c.toml"
    conf.write_text('[write]\nstrategy = "in-place"\n', encoding="utf-8")
    with pytest.raises(ConfigError, match="not supported"):
        load_config(conf)
    conf.write_text('[write]\nstrategy = "copy-replace"\n', encoding="utf-8")
    assert "strategy" not in load_config(conf)["write"]


def test_legacy_wrapper_audit_only_is_read_only(cfg, lib, tmp_path, monkeypatch):
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
    import update_tags
    original = tree_hashes(lib)
    monkeypatch.chdir(tmp_path)
    assert update_tags.main([str(lib), "--audit-only", "--db", cfg["database"], "--out", str(tmp_path / "r")]) == 0
    assert tree_hashes(lib) == original
    assert (tmp_path / "r" / "issues.csv").exists()


def test_scan_skips_recycle_bin_and_system_folders(store, cfg, tmp_path):
    from conftest import make_audio
    drive = tmp_path / "E"
    make_audio(drive / "Album" / "01.flac", seconds=1)
    make_audio(drive / "$RECYCLE.BIN" / "S-1-5-21" / "$R1A2B3C.flac", seconds=1)
    make_audio(drive / "System Volume Information" / "x.flac", seconds=1)
    make_audio(drive / "~musicaudit-selftest-abc123" / "lib" / "a.flac", seconds=1)
    stats = scan.scan(store, cfg, drive, log=lambda *a: None)
    assert stats["found"] == 1


def test_config_errors_are_friendly(tmp_path):
    from musicaudit.config import ConfigError, load_config
    with pytest.raises(ConfigError, match="copy musicaudit.example.toml"):
        load_config(tmp_path / "missing.toml")
    bom = tmp_path / "bom.toml"
    bom.write_bytes(b"\xef\xbb\xbf" + b'[providers]\ncontact = "me@example.invalid"\n')
    assert load_config(bom)["providers"]["contact"] == "me@example.invalid"
    bad = tmp_path / "bad.toml"
    bad.write_text("contact = ", encoding="utf-8")
    with pytest.raises(ConfigError, match="not a valid config"):
        load_config(bad)


def test_old_id3_files_get_no_proposals_unless_conversion_is_allowed(store, cfg, tmp_path, web, faketime):
    from test_tags_and_safety import _old_id3_files
    folder = tmp_path / "lib" / "Album"
    folder.mkdir(parents=True)
    _old_id3_files(folder)
    discover_and_recommend(store, cfg, tmp_path / "lib", web, faketime, lyrics=False)
    assert store.one("SELECT COUNT(*) AS n FROM proposals")["n"] == 0
    cfg["write"]["convert_old_id3"] = True
    http = Http(store, cfg, opener=web, sleep=faketime.sleep, clock=faketime.clock)
    Recommender(store, cfg, http=http, log=lambda *a: None).run(tmp_path / "lib", lyrics=False)
    assert store.one("SELECT COUNT(*) AS n FROM proposals")["n"] > 0


def test_null_fields_in_musicbrainz_data_and_errors_stay_per_album(store, cfg, tmp_path, web, faketime, monkeypatch):
    lib = tmp_path / "library"
    build_library(lib)
    build_library(lib / "Second")                               # a second album folder
    fake_musicbrainz(web)
    release = json.loads(web.routes[[p for p, _ in web.routes].index("https://musicbrainz.org/ws/2/release/rel-1")][1](None)[1])
    release["label-info"] = [{"catalog-number": "CAT 1", "label": None}, None]   # real MusicBrainz data does this
    web.json("https://musicbrainz.org/ws/2/release/rel-1", release)
    import musicaudit.recommend as rec
    real = rec.Recommender._loudness
    def explode_once(self, album_dir, files):
        if "Second" in str(album_dir):
            raise ValueError("unexpected data")
        return real(self, album_dir, files)
    monkeypatch.setattr(rec.Recommender, "_loudness", explode_once)
    discover_and_recommend(store, cfg, lib, web, faketime, lyrics=False)
    notes = {r["album_dir"]: r["note"] for r in store.q("SELECT album_dir, note FROM albums")}
    first = next(k for k in notes if not k.endswith("Second" + os.sep + "Artist - Album"))
    assert notes[first] == "matched"                             # the null label did not break matching
    assert any(n.startswith("error during review") for n in notes.values())   # the bad album is recorded...
    second = str((lib / "Second" / "Artist - Album").resolve())
    assert notes[second].startswith("error during review")
    assert store.one("SELECT COUNT(*) AS n FROM proposals WHERE album_dir=?", (second,))["n"] == 0  # nothing half-written


# ---- matching rules learned from the first real library run -----------------------------------

def _release(rid, titles, title="Album", date="2010-01-01"):
    credit = [{"name": "Artist", "joinphrase": "", "artist": {"id": "art-1", "name": "Artist"}}]
    return {"id": rid, "title": title, "date": date, "artist-credit": credit,
            "release-group": {"id": "rg-1", "first-release-date": "1995"}, "label-info": [],
            "media": [{"position": 1, "track-count": len(titles), "tracks": [
                {"id": f"{rid}-t{i}", "position": i, "title": t, "artist-credit": credit,
                 "recording": {"id": f"{rid}-r{i}", "title": t, "artist-credit": credit}}
                for i, t in enumerate(titles, 1)]}]}


def test_release_with_same_track_count_but_other_songs_is_rejected(store, cfg, lib, web, faketime):
    fake_musicbrainz(web)
    web.json("https://musicbrainz.org/ws/2/release/rel-1", _release("rel-1", ["Dada", "Last Call", "Intro"]))
    discover_and_recommend(store, cfg, lib, web, faketime, lyrics=False)
    album = store.one("SELECT * FROM albums")
    assert album["release_id"] is None and "different songs" in album["evidence"]
    assert store.one("SELECT COUNT(*) AS n FROM proposals WHERE category LIKE 'musicbrainz%'")["n"] == 0


def test_placeholder_titles_do_not_count_against_a_match(store, cfg, lib, web, faketime):
    fake_musicbrainz(web)
    web.json("https://musicbrainz.org/ws/2/release/rel-1", _release("rel-1", ["[untitled]", "Track 2", "Third"]))
    discover_and_recommend(store, cfg, lib, web, faketime, lyrics=False)
    assert store.one("SELECT release_id FROM albums")["release_id"] == "rel-1"


def test_cleaned_loose_search_finds_albums_the_exact_search_misses(store, cfg, lib, web, faketime):
    fake_musicbrainz(web)
    for p in (lib / "Artist - Album").iterdir():                  # tags like many real downloads
        f = tagio.read_tags(p)
        ops = {"album": ["(2010) Album (Limited Edition) [FLAC]"], "albumartist": ["VA"]}
        if f.first("title") == "Second Wrong":
            ops["title"] = ["Second"]
        tagio.write_tags(p, f.format, ops, convert_old_id3=True)

    def search(url):
        loose = "release%3A%28" in url                            # release:( ... ) = word query
        ok = loose and "Various%20Artists" in url and "Limited" not in url and "FLAC" not in url
        return 200, json.dumps({"releases": [{"id": "rel-1", "score": 100, "track-count": 3}] if ok else []}).encode(), {}
    web.route("https://musicbrainz.org/ws/2/release/?", search)
    discover_and_recommend(store, cfg, lib, web, faketime, lyrics=False)
    album = store.one("SELECT * FROM albums")
    assert album["release_id"] == "rel-1" and album["method"].startswith("cleaned-name search")
    assert album["confidence"] == 0.9                              # every title agrees: eligible in bulk


def test_rerun_withdraws_proposals_from_a_match_that_no_longer_holds(store, cfg, lib, web, faketime):
    fake_musicbrainz(web)
    discover_and_recommend(store, cfg, lib, web, faketime, lyrics=False)
    assert store.one("SELECT COUNT(*) AS n FROM proposals WHERE category='musicbrainz' AND status IN "
                     "('proposed','eligible')")["n"] > 0
    web.json("https://musicbrainz.org/ws/2/release/rel-1", _release("rel-1", ["Dada", "Last Call", "Intro"]))
    store.x("DELETE FROM api_cache")                                # MusicBrainz now answers differently
    http = Http(store, cfg, opener=web, sleep=faketime.sleep, clock=faketime.clock)
    Recommender(store, cfg, http=http, log=lambda *a: None).run(lib, lyrics=False)
    assert store.one("SELECT COUNT(*) AS n FROM proposals WHERE category LIKE 'musicbrainz%' AND status IN "
                     "('proposed','eligible','approved')")["n"] == 0
    assert store.one("SELECT COUNT(*) AS n FROM proposals WHERE status='superseded'")["n"] > 0


def test_less_precise_dates_are_not_proposed_and_style_changes_have_their_own_category(store, cfg, lib, web, faketime):
    fake_musicbrainz(web)
    web.json("https://musicbrainz.org/ws/2/release/rel-1", _release("rel-1", ["first", "SECOND", "Third"], date="2010"))
    p = lib / "Artist - Album" / "01 - First.flac"
    f = FLAC(p)
    f["DATE"] = "2010-05-17"
    f.save()
    discover_and_recommend(store, cfg, lib, web, faketime, lyrics=False)
    assert proposal(store, "date", "First") is None                 # keep the more precise date
    assert proposal(store, "date", "Third")["proposed"] == '["2010"]'   # fill-only still proposed
    style = proposal(store, "title", "First")
    assert style["category"] == "musicbrainz.style" and style["conflict"] == 1


def test_rejected_search_query_is_not_reported_as_an_outage(store, cfg, lib, web, faketime):
    web.route("https://musicbrainz.org/ws/2/release/?", lambda url: (400, b"", {}))
    discover_and_recommend(store, cfg, lib, web, faketime, lyrics=False)
    album = store.one("SELECT * FROM albums")
    assert album["note"] == "unresolved" and "query rejected" in album["evidence"]
