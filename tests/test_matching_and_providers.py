"""MusicBrainz matching rules, and provider retry / cache / rate-limit behaviour."""
import json
from pathlib import Path

import pytest

from musicaudit.providers import Http, MusicBrainz, ProviderError
from musicaudit.recommend import FileInfo, evaluate, similarity


class Row(dict):
    def __getitem__(self, k):
        return dict.get(self, k)


def file_info(fid, path, **fields):
    return FileInfo(Row(id=fid, path=path, format="flac",
                        fields=json.dumps({k: [v] for k, v in fields.items()}), ape_fields="{}"))


def release(*titles, rid="rel-1"):
    return {"id": rid, "media": [{"position": 1, "track-count": len(titles), "tracks": [
        {"id": f"t{i}", "position": i, "title": t, "recording": {"id": f"rec{i}", "title": t}}
        for i, t in enumerate(titles, 1)]}]}


def test_empty_titles_are_never_a_match():
    assert similarity("", "") is None
    assert similarity("!!!", "???") is None          # nothing comparable left after cleaning


def test_non_latin_titles_compare_correctly():
    assert similarity("أغنية الحب", "أغنية الحب") == 1.0
    assert similarity("夜に駆ける", "夜に駆ける") == 1.0
    assert similarity("أغنية الحب", "夜に駆ける") == 0.0
    assert similarity("Café", "cafe") == 1.0


def test_regression_arabic_titles_are_matched_by_title_not_by_accident():
    # v2 bug: non-Latin titles were cleaned to "" and every pair scored 1.0
    rel = release("القمر", "الشمس")
    files = [file_info(1, "/m/a.flac", title="الشمس"), file_info(2, "/m/b.flac", title="القمر")]
    m = evaluate(rel, files, {})
    assert m.ok
    assert m.mapping[1][1]["title"] == "الشمس" and m.mapping[2][1]["title"] == "القمر"


def test_one_odd_title_in_five_is_flagged_suspicious():
    rel = release("Alpha", "Beta", "Gamma", "Delta", "Epsilon")
    files = [file_info(1, "/m/01.flac", title="Completely Different", tracknumber="1")] + \
            [file_info(i, f"/m/0{i}.flac", title=t, tracknumber=str(i))
             for i, t in enumerate(["Beta", "Gamma", "Delta", "Epsilon"], 2)]
    m = evaluate(rel, files, {})
    assert m.ok and m.suspicious


def test_mostly_different_titles_reject_the_release():
    rel = release("Alpha", "Beta")
    files = [file_info(1, "/m/01.flac", title="Completely Different", tracknumber="1"),
             file_info(2, "/m/02.flac", title="Beta", tracknumber="2")]
    m = evaluate(rel, files, {})
    assert not m.ok and "different songs" in m.problem


def test_unplaceable_file_fails_the_match():
    m = evaluate(release("Alpha", "Beta"), [file_info(1, "/m/x.flac", title="Gamma")], {})
    assert not m.ok and "could not place" in m.problem


def test_recording_ids_win_over_positions():
    rel = release("Alpha", "Beta")
    files = [file_info(1, "/m/01.flac", tracknumber="1"), file_info(2, "/m/02.flac", tracknumber="2")]
    m = evaluate(rel, files, {1: {"rec2"}, 2: {"rec1"}})
    assert m.mapping[1][1]["id"] == "t2" and m.recording_fraction == 1.0


# ---- providers ----

def make_http(store, cfg, web, faketime):
    return Http(store, cfg, opener=web, sleep=faketime.sleep, clock=faketime.clock)


def test_retry_after_503_and_cache(store, cfg, web, faketime):
    attempts = []

    def flaky(url):
        attempts.append(url)
        return (503, b"", {}) if len(attempts) == 1 else (200, b'{"ok": 1}', {})
    web.route("https://musicbrainz.org/", flaky)
    http = make_http(store, cfg, web, faketime)
    assert http.json("https://musicbrainz.org/ws/2/x") == {"ok": 1}
    assert len(attempts) == 2 and http.stats["retries"] == 1
    assert http.json("https://musicbrainz.org/ws/2/x") == {"ok": 1}      # second call from cache
    assert len(attempts) == 2 and http.stats["cache_hits"] == 1


def test_honours_retry_after(store, cfg, web, faketime):
    calls = []
    web.route("https://musicbrainz.org/", lambda url: calls.append(1) or
              ((429, b"", {"Retry-After": "7"}) if len(calls) == 1 else (200, b"{}", {})))
    make_http(store, cfg, web, faketime).get("https://musicbrainz.org/ws/2/y", cache="none")
    assert 7 in faketime.sleeps


def test_rate_limit_spacing(store, cfg, web, faketime):
    web.json("https://musicbrainz.org/", {})
    http = make_http(store, cfg, web, faketime)
    for i in range(3):
        http.get(f"https://musicbrainz.org/ws/2/{i}", cache="none")
    assert faketime.sleeps == [pytest.approx(1.0), pytest.approx(1.0)]   # 1 request per second


def test_not_found_is_cached_negatively(store, cfg, web, faketime):
    http = make_http(store, cfg, web, faketime)
    assert http.get("https://lrclib.net/api/get", {"a": 1}) == (404, b"")
    assert http.get("https://lrclib.net/api/get", {"a": 1}) == (404, b"")
    assert len(web.calls) == 1


def test_gives_up_after_retries(store, cfg, web, faketime):
    web.route("https://musicbrainz.org/", lambda url: (503, b"", {}))
    with pytest.raises(ProviderError, match="giving up"):
        MusicBrainz(make_http(store, cfg, web, faketime)).release("abc")
    assert len(web.calls) == cfg["providers"]["max_retries"] + 1


def test_api_key_is_not_stored_in_cache_keys(store, cfg, web, faketime):
    web.json("https://api.acoustid.org/", {"status": "ok", "results": []})
    make_http(store, cfg, web, faketime).get("https://api.acoustid.org/v2/lookup",
                                             {"client": "SECRET", "fingerprint": "x"}, cache_key_exclude=("client",))
    keys = [r["key"] for r in store.q("SELECT key FROM api_cache")]
    assert keys and not any("SECRET" in k for k in keys)
