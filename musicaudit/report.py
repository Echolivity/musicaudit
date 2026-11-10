"""Library health report: summary.json, issues.csv (sorted by severity), files.csv, albums.csv."""
from __future__ import annotations

import csv
import json
from collections import Counter
from pathlib import Path

from . import analysis
from .store import now, unpack

CORE_FIELDS = ["title", "artist", "album", "albumartist", "date", "tracknumber", "genre"]
SEVERITY_ORDER = {"error": 0, "warning": 1, "info": 2}


def explain_unreadable(error: str) -> str:
    """Plain-language cause for a file the tag library could not read."""
    e = error or ""
    if "file said" in e and "bytes, read" in e:
        cause = "file is truncated (incomplete download or copy)"
    elif "FLACNoHeaderError" in e:
        cause = "not a valid FLAC file despite its .flac name (another format renamed, or damaged)"
    elif "HeaderNotFoundError" in e or "can't sync to MPEG frame" in e:
        cause = "no MPEG audio found: damaged, or not really an MP3"
    elif "Ogg" in e or "OpusHeader" in e:
        cause = "not a valid Ogg Opus file (damaged or another format renamed)"
    else:
        cause = "could not be read"
    return f"{cause} | {e}"


def _analysis(store, file_id, kind):
    row = store.one("SELECT result, version FROM analysis WHERE file_id=? AND kind=?", (file_id, kind))
    return unpack(row["result"]) if row and row["version"] == analysis.VERSIONS.get(kind, 1) else None


def build(store, cfg, root=None) -> dict:
    sql, params = "SELECT * FROM files", []
    if root:
        sql += " WHERE root=?"
        params.append(str(Path(root).resolve()))
    rows = store.q(sql + " ORDER BY path", params)
    present = [r for r in rows if not r["missing"]]
    issues, files_out = [], []
    s = Counter()
    formats, rates, depths, modes, versions = Counter(), Counter(), Counter(), Counter(), Counter()
    missing_fields = Counter()
    albums = {}
    for r in present:
        album = albums.setdefault(r["album_dir"], {"files": 0, "embedded_art": 0, "lyrics": 0})
        album["files"] += 1
        if r["error"]:
            issues.append(("error", "unreadable file", r["album_dir"], r["path"], explain_unreadable(r["error"]), ""))
            continue
        fields = json.loads(r["fields"] or "{}")
        formats[r["codec"] or r["format"]] += 1
        rates[r["sample_rate"]] += 1
        if r["bits"]:
            depths[r["bits"]] += 1
        if r["format"] == "mp3":
            modes[r["bitrate_mode"] or "?"] += 1
        versions[r["tag_version"]] += 1
        s["duration"] += r["duration"] or 0
        s["bytes"] += r["size"] or 0
        missing = [f for f in CORE_FIELDS if not fields.get(f)]
        for f in missing:
            missing_fields[f] += 1
        if any(f in missing for f in ("title", "artist", "album")):
            issues.append(("warning", "missing core tags", r["album_dir"], r["path"], ", ".join(missing), ""))
        if fields.get("musicbrainz_albumid"):
            s["with_musicbrainz_id"] += 1
        if r["has_picture"]:
            album["embedded_art"] += 1
        if r["lyrics_file"]:
            album["lyrics"] += 1
            s["with_lyrics"] += 1
        ape = json.loads(r["ape_fields"] or "{}")
        if "__unreadable__" in ape:
            s["mp3_ape_undecodable"] += 1
            issues.append(("warning", "APEv2 tag could not be decoded", r["album_dir"], r["path"],
                           "probably written in a legacy (non-UTF-8) encoding; the file is otherwise fine. "
                           "Proposals for it are shown as conflicts until the tag is fixed or removed "
                           "(foobar2000 or Mp3tag) | " + ape["__unreadable__"][0], ""))
        if r["tag_version"] in ("ID3v2.2", "ID3v1 only"):
            s["old_id3"] += 1
            issues.append(("info", f"{r['tag_version']} tag", r["album_dir"], r["path"],
                           "musicaudit only writes ID3v2.3/2.4, so this file gets no proposals unless "
                           "write.convert_old_id3 = true (it would then be converted to ID3v2.3)", ""))
        if r["has_ape"]:
            s["mp3_with_ape"] += 1
            issues.append(("info", "MP3 has an APEv2 tag", r["album_dir"], r["path"],
                           "players may read ReplayGain from APEv2; this tool reads it but never writes APEv2", ""))
        loud = _analysis(store, r["id"], "loudness")
        spec = _analysis(store, r["id"], "spectral")
        mus = _analysis(store, r["id"], "musical")
        for name, res in (("loudness", loud), ("spectral", spec), ("musical", mus)):
            if res and "error" in res:
                issues.append(("error", f"{name} analysis failed", r["album_dir"], r["path"], res["error"], ""))
            elif res:
                s[f"analysed_{name}"] += 1
        spectral_note = ""
        if spec and "error" not in spec:
            seen = analysis.interpret_cutoff(spec)
            if seen:
                spectral_note = seen[0]
                s["spectral_observations"] += 1
                issues.append(("warning" if seen[1] >= 0.5 else "info", "spectral cutoff (heuristic)",
                               r["album_dir"], r["path"], seen[0], f"{seen[1]:.1f}"))
        if loud and "error" not in loud and (loud.get("true_peak_db") or -99) > 0:
            s["true_peak_over_0"] += 1
            issues.append(("info", "true peak above 0 dBTP", r["album_dir"], r["path"],
                           f"{loud['true_peak_db']:.2f} dBTP: inter-sample overs may clip on playback", ""))
        tempo = (mus or {}).get("tempo") or {}
        key = (mus or {}).get("key") or {}
        files_out.append({
            "path": r["path"], "album": r["album_dir"], "format": r["format"], "codec": r["codec"],
            "duration_s": round(r["duration"] or 0, 1), "sample_rate": r["sample_rate"], "bits": r["bits"],
            "bitrate_kbps": round((r["bitrate"] or 0) / 1000), "bitrate_mode": r["bitrate_mode"],
            "encoder": r["encoder"], "tag_version": r["tag_version"], "missing_core_tags": ", ".join(missing),
            "embedded_art": bool(r["has_picture"]), "lyrics_file": r["lyrics_file"] or "",
            "lufs": round(loud["integrated_lufs"], 2) if loud and loud.get("integrated_lufs") is not None else "",
            "true_peak_dbtp": round(loud["true_peak_db"], 2) if loud and loud.get("true_peak_db") is not None else "",
            "dr": round(loud["dr"], 1) if loud and loud.get("dr") is not None else "",
            "lra": round(loud["lra"], 1) if loud and loud.get("lra") is not None else "",
            "bpm_estimate": tempo.get("bpm", ""), "bpm_confidence": tempo.get("confidence", ""),
            "key_estimate": key.get("key") or "", "camelot": key.get("camelot") or "",
            "key_confidence": key.get("confidence", ""), "spectral_note": spectral_note,
            "custom_fields": r["custom_count"],
        })
    album_rows = []
    for album_dir, a in albums.items():
        folder = store.one("SELECT cover_file FROM folders WHERE album_dir=?", (album_dir,))
        match = store.one("SELECT * FROM albums WHERE album_dir=?", (album_dir,))
        has_cover = bool(folder and folder["cover_file"]) or a["embedded_art"] == a["files"]
        if not has_cover:
            s["albums_without_cover"] += 1
            issues.append(("info", "no cover art", album_dir, "", "no cover image in the folder and not every track has embedded art", ""))
        if match and match["note"] and match["note"].startswith("error during review"):
            s["albums_review_errors"] += 1
            issues.append(("error", "album review failed", album_dir, "", match["note"], ""))
        elif match and match["note"] and match["note"].startswith("unresolved"):
            s["albums_unresolved"] += 1
            issues.append(("warning", "not identified on MusicBrainz", album_dir, "",
                           "; ".join(f"{k}: {v}" for k, v in json.loads(match["evidence"] or "{}").items()), ""))
        elif match and match["confidence"] is not None and match["confidence"] < 0.8:
            issues.append(("info", "low-confidence MusicBrainz match", album_dir, "",
                           f"{match['method']} -> {match['release_id']}", f"{match['confidence']:.2f}"))
        album_rows.append({"album": album_dir, "files": a["files"], "cover": has_cover,
                           "lyrics_files": a["lyrics"],
                           "musicbrainz_release": match["release_id"] if match else "",
                           "match_confidence": match["confidence"] if match and match["confidence"] is not None else "",
                           "match_method": match["method"] if match else "",
                           "match_note": match["note"] if match else "not reviewed yet"})
    proposals = Counter()
    for p in store.q("SELECT category, status, conflict, COUNT(*) AS n FROM proposals GROUP BY category, status, conflict"):
        proposals[f"{p['category']} / {p['status']}{' (conflict)' if p['conflict'] else ''}"] += p["n"]
    journal = Counter({r["state"]: r["n"] for r in store.q("SELECT state, COUNT(*) AS n FROM snapshots GROUP BY state")})
    if journal.get("unknown"):
        issues.append(("error", "write journal needs attention", "", "",
                       f"{journal['unknown']} interrupted writes could not be classified - see events", ""))
    issues.sort(key=lambda i: (SEVERITY_ORDER[i[0]], i[1], i[2], i[3]))
    n = len(present)
    summary = {
        "generated": now(), "root": str(root) if root else "all",
        "files": n, "files_missing_since_last_scan": len(rows) - n,
        "unreadable": sum(1 for i in issues if i[1] == "unreadable file"),
        "hours": round(s["duration"] / 3600, 1), "gigabytes": round(s["bytes"] / 1e9, 1),
        "albums": len(albums),
        "formats": dict(formats.most_common()), "sample_rates": dict(rates.most_common()),
        "bit_depths": dict(depths.most_common()), "mp3_bitrate_modes": dict(modes),
        "tag_versions": dict(versions),
        "missing_fields": {f: missing_fields[f] for f in CORE_FIELDS},
        "coverage": {
            "musicbrainz_album_id": s["with_musicbrainz_id"], "lyrics_files": s["with_lyrics"],
            "loudness_analysed": s["analysed_loudness"], "spectral_analysed": s["analysed_spectral"],
            "musical_analysed": s["analysed_musical"],
        },
        "albums_without_cover": s["albums_without_cover"],
        "albums_unresolved_on_musicbrainz": s["albums_unresolved"],
        "albums_review_errors": s["albums_review_errors"],
        "spectral_observations": s["spectral_observations"],
        "true_peak_above_0_dbtp": s["true_peak_over_0"], "mp3_with_apev2": s["mp3_with_ape"],
        "mp3_apev2_undecodable": s["mp3_ape_undecodable"], "mp3_old_id3_not_writable": s["old_id3"],
        "proposals": dict(sorted(proposals.items())), "write_journal": dict(journal),
        "issues_by_severity": dict(Counter(i[0] for i in issues)),
    }
    return {"summary": summary, "issues": issues, "files": files_out, "albums": album_rows}


def export(store, cfg, out_dir, root=None, formats=("csv", "json")) -> list[Path]:
    data = build(store, cfg, root)
    out = Path(out_dir)
    out.mkdir(parents=True, exist_ok=True)
    written = []
    if "json" in formats:
        p = out / "summary.json"
        p.write_text(json.dumps({"summary": data["summary"], "albums": data["albums"],
                                 "issues": [dict(zip(("severity", "type", "album", "file", "detail", "confidence"), i))
                                            for i in data["issues"]]},
                                indent=2, ensure_ascii=False, default=str), encoding="utf-8")
        written.append(p)
    if "csv" in formats:
        for name, header, rows in (
                ("issues.csv", ["severity", "type", "album", "file", "detail", "confidence"], data["issues"]),
                ("files.csv", list(data["files"][0]) if data["files"] else ["path"], [list(f.values()) for f in data["files"]]),
                ("albums.csv", list(data["albums"][0]) if data["albums"] else ["album"], [list(a.values()) for a in data["albums"]])):
            p = out / name
            with open(p, "w", newline="", encoding="utf-8-sig") as fh:
                w = csv.writer(fh)
                w.writerow(header)
                w.writerows(rows)
            written.append(p)
    return written
