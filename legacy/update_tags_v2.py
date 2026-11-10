#!/usr/bin/env python3
"""
update_tags.py - fill in missing tags for a FLAC / MP3 / Opus music library.
Written for foobar2000 + Plexamp libraries.

What it adds:
  * MusicBrainz       title, artist, album, album artist, date, original date,
                      track/disc numbers, genre, MusicBrainz IDs
  * AcoustID          identifies albums by audio fingerprint when the tags are too
                      poor for a name search (needs fpcalc + a free API key)
  * Cover art         cover.jpg in the album folder and/or embedded (Cover Art Archive)
  * Lyrics            synced .lrc (or plain .txt) next to each track, from LRCLIB.
                      Read by ESLyric (foobar2000) and Plex/Plexamp.
  * BPM               BPM / TBPM
  * Musical key       INITIALKEY / TKEY, e.g. A#, Dm, F#m
  * ReplayGain 2.0    track + album gain and peak (Opus: R128 gain, only with --opus-r128)
  * Dynamic Range     DYNAMIC RANGE / ALBUM DYNAMIC RANGE (DR Database algorithm)
  * Loudness range    LOUDNESS RANGE (EBU R128 LRA)
  * True peak         TRUE PEAK (4x oversampled)
  * Lossy check       flags FLACs that look like converted MP3s or upsampled CDs
                      (report only, with --check-lossy)

Only EMPTY fields are filled unless you pass --overwrite.
Nothing is written unless you pass --write. Every write run saves an undo file.

Usage:
  python update_tags.py "D:\\Music"                    # dry run: preview only
  python update_tags.py "D:\\Music" --write            # apply changes
  python update_tags.py --restore tag_backup_XXXX.jsonl  # undo a run

Requires:
  pip install mutagen musicbrainzngs numpy scipy soundfile pyloudnorm librosa pyacoustid
  AcoustID also needs fpcalc (Chromaprint) on your PATH and a free key from acoustid.org.
"""
from __future__ import annotations

import argparse
import base64
import csv
import difflib
import json
import math
import os
import re
import shutil
import sys
import urllib.error
import urllib.parse
import urllib.request
from collections import Counter, defaultdict
from concurrent.futures import ProcessPoolExecutor
from datetime import datetime
from pathlib import Path

import musicbrainzngs as mb
from mutagen.flac import FLAC, Picture
from mutagen.id3 import (APIC, ID3, ID3NoHeaderError, TALB, TBPM, TCON, TDOR, TDRC,
                         TIT2, TKEY, TPE1, TPE2, TPOS, TRCK, TXXX, UFID)
from mutagen.mp3 import MP3
from mutagen.oggopus import OggOpus

AUDIO_EXTS = {".flac", ".mp3", ".opus"}
LYRIC_EXTS = (".lrc", ".txt")
COVER_NAMES = {"cover", "folder", "front", "album"}
RG_REFERENCE_LUFS = -18.0      # ReplayGain 2.0
R128_REFERENCE_LUFS = -23.0    # Opus R128_*_GAIN tags (RFC 7845)
DISC_DIR = re.compile(r"^(?:cd|disc|disk)\s*(\d+)", re.I)
MB_OWNER = "http://musicbrainz.org"
USER_AGENT = "LibraryTagUpdater/2.0 ( https://github.com/ )"
LRCLIB = "https://lrclib.net"
COVER_ART_ARCHIVE = "https://coverartarchive.org"

# --------------------------------------------------------------------------
# Tag access: one interface for FLAC, Opus (Vorbis comments) and MP3 (ID3)
# --------------------------------------------------------------------------

ID3_TEXT = {"title": TIT2, "artist": TPE1, "albumartist": TPE2, "album": TALB,
            "date": TDRC, "originaldate": TDOR, "genre": TCON, "bpm": TBPM,
            "initialkey": TKEY}
TXXX_NAMES = {
    "musicbrainz_albumid": "MusicBrainz Album Id",
    "musicbrainz_albumartistid": "MusicBrainz Album Artist Id",
    "musicbrainz_releasetrackid": "MusicBrainz Release Track Id",
    "replaygain_track_gain": "REPLAYGAIN_TRACK_GAIN",
    "replaygain_track_peak": "REPLAYGAIN_TRACK_PEAK",
    "replaygain_album_gain": "REPLAYGAIN_ALBUM_GAIN",
    "replaygain_album_peak": "REPLAYGAIN_ALBUM_PEAK",
    "dr": "DYNAMIC RANGE",
    "album_dr": "ALBUM DYNAMIC RANGE",
    "lra": "LOUDNESS RANGE",
    "truepeak": "TRUE PEAK",
}
VORBIS_NAMES = {"dr": "DYNAMIC RANGE", "album_dr": "ALBUM DYNAMIC RANGE",
                "lra": "LOUDNESS RANGE", "truepeak": "TRUE PEAK"}
NUMBER_KEYS = {"tracknumber", "totaltracks", "discnumber", "totaldiscs"}


def to_int(value):
    try:
        return int(str(value).strip())
    except (TypeError, ValueError):
        return None


class Tags:
    def __init__(self, path: Path):
        self.path = path
        ext = path.suffix.lower()
        self.kind = {".flac": "flac", ".opus": "opus"}.get(ext, "mp3")
        self.vorbis = self.kind != "mp3"
        if self.vorbis:
            self.f = FLAC(path) if self.kind == "flac" else OggOpus(path)
            if self.f.tags is None:
                self.f.add_tags()
        else:
            try:
                self.f = ID3(path)
            except ID3NoHeaderError:
                self.f = ID3()
        self.changes = []      # (key, old, new); new=None means removed
        self._duration = None

    @property
    def duration(self):
        if self._duration is None:
            self._duration = self.f.info.length if self.vorbis else MP3(self.path).info.length
        return self._duration

    # ---- reading ----
    def _v(self, *names):
        for name in names:
            values = self.f.tags.get(name)
            if values and values[0].strip():
                return values[0].strip()
        return None

    def _txxx(self, desc):
        return [fr for fr in self.f.getall("TXXX") if fr.desc.lower() == desc.lower()]

    def pair(self, which):
        """(number, total) for which='track' or 'disc'."""
        if self.vorbis:
            base = "TRACK" if which == "track" else "DISC"
            raw = self._v(base + "NUMBER")
            total = self._v("TOTAL" + base + "S", base + "TOTAL")
        else:
            frames = self.f.getall("TRCK" if which == "track" else "TPOS")
            raw = str(frames[0].text[0]) if frames and frames[0].text else None
            total = None
        num = None
        if raw:
            a, _, b = raw.partition("/")
            num = to_int(a)
            total = total or (b or None)
        return num, to_int(total)

    def get(self, key):
        if key in NUMBER_KEYS:
            n, t = self.pair("track" if "track" in key else "disc")
            v = t if key.startswith("total") else n
            return None if v is None else str(v)
        if self.vorbis:
            return self._v(VORBIS_NAMES.get(key, key.upper()))
        if key in ID3_TEXT:
            frames = self.f.getall(ID3_TEXT[key].__name__)
            if frames and frames[0].text:
                return str(frames[0].text[0]).strip() or None
            return None
        if key == "musicbrainz_trackid":
            for fr in self.f.getall("UFID"):
                if fr.owner == MB_OWNER:
                    return fr.data.decode("ascii", "ignore") or None
            return None
        if key in TXXX_NAMES:
            frames = self._txxx(TXXX_NAMES[key])
            if frames and frames[0].text:
                return str(frames[0].text[0]).strip() or None
        return None

    # ---- writing ----
    def set(self, key, value):
        value = str(value)
        old = self.get(key)
        if old == value:
            return
        self.changes.append((key, old, value))
        if key in NUMBER_KEYS:
            self._set_number(key, value)
        elif self.vorbis:
            self.f.tags[VORBIS_NAMES.get(key, key.upper())] = value
        elif key in ID3_TEXT:
            cls = ID3_TEXT[key]
            self.f.setall(cls.__name__, [cls(encoding=3, text=value)])
        elif key == "musicbrainz_trackid":
            self.f.delall("UFID:" + MB_OWNER)
            self.f.add(UFID(owner=MB_OWNER, data=value.encode("ascii")))
        elif key in TXXX_NAMES:
            for fr in self._txxx(TXXX_NAMES[key]):
                self.f.delall(fr.HashKey)
            self.f.add(TXXX(encoding=3, desc=TXXX_NAMES[key], text=value))

    def _set_number(self, key, value):
        which = "track" if "track" in key else "disc"
        n, t = self.pair(which)
        if key.startswith("total"):
            t = to_int(value)
        else:
            n = to_int(value)
        if self.vorbis:
            base = "TRACK" if which == "track" else "DISC"
            if n is not None:
                self.f.tags[base + "NUMBER"] = str(n)
            if t is not None:
                self.f.tags["TOTAL" + base + "S"] = str(t)
        elif n is not None:
            cls = TRCK if which == "track" else TPOS
            self.f.setall(cls.__name__, [cls(encoding=3, text=f"{n}/{t}" if t else str(n))])

    def delete(self, key):
        old = self.get(key)
        if old is None:
            return
        self.changes.append((key, old, None))
        if key in NUMBER_KEYS:
            which = "track" if "track" in key else "disc"
            n, _ = self.pair(which)
            if self.vorbis:
                base = "TRACK" if which == "track" else "DISC"
                if key.startswith("total"):
                    for name in ("TOTAL" + base + "S", base + "TOTAL"):
                        if name in self.f.tags:
                            del self.f.tags[name]
                    if n is not None:
                        self.f.tags[base + "NUMBER"] = str(n)
                elif base + "NUMBER" in self.f.tags:
                    del self.f.tags[base + "NUMBER"]
            else:
                fid = "TRCK" if which == "track" else "TPOS"
                if key.startswith("total") and n is not None:
                    cls = TRCK if which == "track" else TPOS
                    self.f.setall(fid, [cls(encoding=3, text=str(n))])
                else:
                    self.f.delall(fid)
        elif self.vorbis:
            name = VORBIS_NAMES.get(key, key.upper())
            if name in self.f.tags:
                del self.f.tags[name]
        elif key in ID3_TEXT:
            self.f.delall(ID3_TEXT[key].__name__)
        elif key == "musicbrainz_trackid":
            self.f.delall("UFID:" + MB_OWNER)
        elif key in TXXX_NAMES:
            for fr in self._txxx(TXXX_NAMES[key]):
                self.f.delall(fr.HashKey)

    # ---- pictures ----
    def has_picture(self):
        if self.kind == "flac":
            return bool(self.f.pictures)
        if self.kind == "opus":
            return bool(self.f.tags.get("METADATA_BLOCK_PICTURE"))
        return bool(self.f.getall("APIC"))

    def embed_picture(self, data, mime):
        pic = Picture()
        pic.type, pic.mime, pic.desc, pic.data = 3, mime, "Cover", data
        if self.kind == "flac":
            self.f.add_picture(pic)
        elif self.kind == "opus":
            self.f.tags["METADATA_BLOCK_PICTURE"] = [base64.b64encode(pic.write()).decode("ascii")]
        else:
            self.f.add(APIC(encoding=3, mime=mime, type=3, desc="Cover", data=data))
        self.changes.append(("embedded_cover", None, f"{len(data) // 1024} KB {mime}"))

    def remove_pictures(self):
        if self.kind == "flac":
            self.f.clear_pictures()
        elif self.kind == "opus":
            if "METADATA_BLOCK_PICTURE" in self.f.tags:
                del self.f.tags["METADATA_BLOCK_PICTURE"]
        else:
            self.f.delall("APIC")
        self.changes.append(("embedded_cover", "present", None))

    def save(self):
        if not self.changes:
            return
        if self.vorbis:
            self.f.save()
        else:
            self.f.save(self.path)


class Item:
    def __init__(self, path, tags):
        self.path = path
        self.tags = tags
        self.fp_recordings = set()   # MusicBrainz recording IDs from AcoustID


# --------------------------------------------------------------------------
# Audio analysis (runs in worker processes)
# --------------------------------------------------------------------------

NOTE_NAMES = ["C", "C#", "D", "D#", "E", "F", "F#", "G", "G#", "A", "A#", "B"]
# Krumhansl-Kessler key profiles, tonic first
MAJOR_PROFILE = [6.35, 2.23, 3.48, 2.33, 4.38, 4.09, 2.52, 5.19, 2.39, 3.66, 2.29, 2.88]
MINOR_PROFILE = [6.33, 2.68, 3.52, 5.38, 2.60, 3.53, 2.54, 4.75, 3.98, 2.69, 3.34, 3.17]


def detect_key(y, sr):
    """Key such as 'A#', 'Dm' or 'F#m' (sharps only, 'm' = minor)."""
    import numpy as np
    import librosa
    chroma = librosa.feature.chroma_cqt(y=y, sr=sr).mean(axis=1)
    if not np.any(chroma):
        return None
    best, best_score = None, -2.0
    for tonic in range(12):
        for profile, suffix in ((MAJOR_PROFILE, ""), (MINOR_PROFILE, "m")):
            score = np.corrcoef(chroma, np.roll(profile, tonic))[0, 1]
            if score > best_score:
                best, best_score = NOTE_NAMES[tonic] + suffix, score
    return best


def dynamic_range(data, sr):
    """DR value (Pleasurize Music Foundation algorithm), unrounded."""
    import numpy as np
    block = 3 * sr
    per_channel = []
    for ch in range(data.shape[1]):
        x = data[:, ch].astype(np.float64)
        rms, peaks = [], []
        for start in range(0, len(x), block):
            seg = x[start:start + block]
            if len(seg) == 0:
                continue
            rms.append(math.sqrt(2.0 * float(np.mean(seg * seg))))
            peaks.append(float(np.max(np.abs(seg))))
        if not rms:
            continue
        peaks.sort()
        second_peak = peaks[-2] if len(peaks) > 1 else peaks[-1]
        rms.sort()
        top = rms[-max(1, int(round(len(rms) * 0.2))):]
        rms_top = math.sqrt(sum(r * r for r in top) / len(top))
        if rms_top > 0 and second_peak > 0:
            per_channel.append(20 * math.log10(second_peak / rms_top))
    return sum(per_channel) / len(per_channel) if per_channel else None


def loudness_range(data, sr):
    """EBU Tech 3342 loudness range (LU) from 3 s short-term loudness."""
    import numpy as np
    import pyloudnorm as pyln
    meter = pyln.Meter(sr)
    x = data.astype(np.float64)
    for stage in meter._filters.values():          # K-weighting
        x = np.stack([stage.apply_filter(x[:, ch]) for ch in range(x.shape[1])], axis=1)
    win, hop = int(3 * sr), int(0.1 * sr)
    if len(x) < win:
        return None
    weights = [1.0, 1.0, 1.0, 1.41, 1.41]
    power = np.zeros(len(x) + 1)
    for ch in range(min(x.shape[1], 5)):
        power[1:] += weights[ch] * np.cumsum(x[:, ch] ** 2)
    starts = np.arange(0, len(x) - win + 1, hop)
    mean_sq = (power[starts + win] - power[starts]) / win
    with np.errstate(divide="ignore"):
        short_term = -0.691 + 10 * np.log10(mean_sq)
    short_term = short_term[short_term > -70]
    if len(short_term) == 0:
        return None
    relative_gate = 10 * np.log10(np.mean(10 ** (short_term / 10))) - 20
    short_term = short_term[short_term > relative_gate]
    if len(short_term) < 2:
        return 0.0
    return float(np.percentile(short_term, 95) - np.percentile(short_term, 10))


def true_peak_db(data, sr):
    """True peak in dBTP using 4x oversampling (ITU-R BS.1770)."""
    import numpy as np
    from scipy.signal import resample_poly
    peak = float(np.max(np.abs(data)))
    chunk, pad = 10 * sr, 512
    for ch in range(data.shape[1]):
        x = data[:, ch].astype(np.float64)
        for start in range(0, len(x), chunk):
            lo, end = max(0, start - pad), min(len(x), start + chunk)
            hi = min(len(x), end + pad)
            up = resample_poly(x[lo:hi], 4, 1)
            a = (start - lo) * 4
            peak = max(peak, float(np.max(np.abs(up[a:a + (end - start) * 4]))))
    return 20 * math.log10(peak) if peak > 0 else None


def spectral_cutoff(mono, sr):
    """Highest frequency with real content, and how sharply it drops (dB)."""
    import numpy as np
    window = 60 * sr
    if len(mono) > window:
        start = (len(mono) - window) // 2
        mono = mono[start:start + window]
    n, hop = 4096, 2048
    frames = (len(mono) - n) // hop
    if frames < 10:
        return None, 0.0
    idx = np.arange(n)[None, :] + hop * np.arange(frames)[:, None]
    spec = np.abs(np.fft.rfft(mono[idx] * np.hanning(n), axis=1)) ** 2
    db = 10 * np.log10(spec.mean(axis=0) + 1e-20)
    db = np.convolve(db, np.ones(9) / 9, mode="same")
    freqs = np.fft.rfftfreq(n, 1 / sr)
    reference = np.median(db[(freqs >= 2000) & (freqs <= 8000)])
    loud = np.where((db > reference - 45) & (freqs < sr / 2 - 300))[0]
    if len(loud) == 0:
        return None, 0.0
    cutoff = float(freqs[loud[-1]])
    below = db[(freqs > cutoff - 1500) & (freqs < cutoff - 500)]
    above = db[(freqs > cutoff + 500) & (freqs < cutoff + 1500)]
    steep = float(below.mean() - above.mean()) if len(below) and len(above) else 0.0
    return cutoff, steep


def analyse(path, want):
    import numpy as np
    import soundfile as sf
    try:
        data, sr = sf.read(path, dtype="float32", always_2d=True)
    except Exception as exc:
        return {"error": f"could not decode audio: {exc}"}
    if len(data) == 0:
        return {"error": "file contains no audio"}
    result = {"duration": len(data) / sr, "sr": sr}
    try:
        if "replaygain" in want:
            import pyloudnorm as pyln
            result["lufs"] = float(pyln.Meter(sr).integrated_loudness(data))
            result["peak"] = float(np.max(np.abs(data)))
        if "dr" in want:
            result["dr"] = dynamic_range(data, sr)
        if "lra" in want:
            result["lra"] = loudness_range(data, sr)
        if "truepeak" in want:
            result["truepeak"] = true_peak_db(data, sr)
        mono = data.mean(axis=1)
        if "spectrum" in want:
            result["cutoff"], result["steep"] = spectral_cutoff(mono, sr)
        if "bpm" in want or "key" in want:
            import librosa
            y = mono
            window = 240 * sr                     # middle 4 minutes at most
            if len(y) > window:
                start = (len(y) - window) // 2
                y = y[start:start + window]
            if sr != 22050:
                y = librosa.resample(y, orig_sr=sr, target_sr=22050)
            if "bpm" in want:
                tempo, _ = librosa.beat.beat_track(y=y, sr=22050)
                result["bpm"] = int(round(float(np.atleast_1d(tempo)[0])))
            if "key" in want:
                result["key"] = detect_key(y, 22050)
    except Exception as exc:
        result["error"] = f"analysis failed: {exc}"
    return result


def lossy_verdict(cutoff, steep, sr):
    if cutoff is None or steep < 25:
        return None
    if sr >= 88200 and cutoff <= 26000:
        return "likely upsampled from CD-quality audio"
    if sr < 44100:
        return None
    if cutoff <= 17200:
        return "likely from a lossy source (~128 kbps MP3 or lower)"
    if cutoff <= 19700:
        return "possibly from a lossy source (~160-256 kbps)"
    if cutoff <= 20600:
        return "possibly from a lossy source (~320 kbps) - check the spectrogram"
    return None


# --------------------------------------------------------------------------
# Web helpers: MusicBrainz, AcoustID, Cover Art Archive, LRCLIB
# --------------------------------------------------------------------------

def http_get(url, params=None, as_json=True):
    if params:
        url += "?" + urllib.parse.urlencode(params)
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            body = resp.read()
    except urllib.error.HTTPError as exc:
        if exc.code == 404:
            return None
        raise
    return json.loads(body) if as_json else body


def most_common(values):
    values = [v for v in values if v]
    return Counter(values).most_common(1)[0][0] if values else None


def mb_fetch_release(mbid):
    return mb.get_release_by_id(
        mbid, includes=["recordings", "artist-credits", "release-groups", "media"])["release"]


def mb_find_release(items):
    mbid = most_common(i.tags.get("musicbrainz_albumid") for i in items)
    if mbid:
        return mb_fetch_release(mbid), "existing MusicBrainz album ID"
    artist = most_common(i.tags.get("albumartist") for i in items) or \
        most_common(i.tags.get("artist") for i in items)
    album = most_common(i.tags.get("album") for i in items)
    if not artist or not album:
        return None, "no artist/album tags to search with"
    found = mb.search_releases(artist=artist, release=album, limit=15)
    best = None
    for rel in found.get("release-list", []):
        score = to_int(rel.get("ext:score")) or 0
        if score < 85:
            continue
        count = to_int(rel.get("medium-track-count"))
        if count is None:
            count = sum(to_int(m.get("track-count")) or 0 for m in rel.get("medium-list", []))
        if count == len(items) and (best is None or score > best[0]):
            best = (score, rel["id"])
    if not best:
        return None, f"no MusicBrainz release with {len(items)} tracks matched '{artist} - {album}'"
    return mb_fetch_release(best[1]), f"name search, score {best[0]}"


def acoustid_identify(items, api_key):
    import acoustid
    votes = Counter()
    try:
        for item in items:
            duration, fp = acoustid.fingerprint_file(str(item.path), force_fpcalc=True)
            resp = acoustid.lookup(api_key, fp, duration, meta="recordings releaseids")
            if resp.get("status") != "ok":
                return None, f"AcoustID error: {resp.get('error', {}).get('message', 'unknown')}"
            releases = set()
            for res in resp.get("results", []):
                if res.get("score", 0) < 0.8:
                    continue
                for rec in res.get("recordings") or []:
                    if rec.get("id"):
                        item.fp_recordings.add(rec["id"])
                    releases.update(r["id"] for r in rec.get("releases") or [] if r.get("id"))
            votes.update(releases)
    except acoustid.AcoustidError as exc:
        return None, f"AcoustID failed: {exc}"
    for rel_id, n in votes.most_common(8):
        if n < max(1, len(items) // 2):
            break
        release = mb_fetch_release(rel_id)
        count = sum(len(m.get("track-list", [])) for m in release.get("medium-list", []))
        if count == len(items):
            return release, f"AcoustID fingerprints, {n}/{len(items)} tracks"
    return None, "AcoustID found no release with the same number of tracks"


def mb_genre(release_group_id):
    try:
        rg = mb.get_release_group_by_id(release_group_id, includes=["tags"])["release-group"]
    except mb.WebServiceError:
        return None
    tags = sorted(rg.get("tag-list", []), key=lambda t: -(to_int(t.get("count")) or 0))
    if tags and (to_int(tags[0].get("count")) or 0) >= 2:
        return tags[0]["name"].title()
    return None


def guess_position(item):
    num, _ = item.tags.pair("track")
    disc, _ = item.tags.pair("disc")
    if num is None:
        m = re.match(r"^\s*(?:(\d{1,2})[-.])?(\d{1,3})(?!\d)", item.path.stem)
        if m:
            num = int(m.group(2))
            if m.group(1) and disc is None:
                disc = int(m.group(1))
    if disc is None:
        d = DISC_DIR.match(item.path.parent.name)
        disc = int(d.group(1)) if d else 1
    return disc, num


def _clean(text):
    return re.sub(r"[^a-z0-9]+", "", (text or "").lower())


def match_tracks(items, tracks):
    mapping, taken = {}, set()
    # 1) by recording ID (from AcoustID or an existing MusicBrainz track ID)
    by_recording = {t.get("recording", {}).get("id"): key for key, (_, t) in tracks.items()}
    for item in items:
        ids = set(item.fp_recordings)
        existing = item.tags.get("musicbrainz_trackid")
        if existing:
            ids.add(existing)
        for rid in ids:
            key = by_recording.get(rid)
            if key and key not in taken:
                mapping[item] = key
                taken.add(key)
                break
    # 2) by disc/track number (tags, file name, CD1/CD2 folder)
    unmatched = []
    for item in items:
        if item in mapping:
            continue
        key = guess_position(item)
        if key in tracks and key not in taken:
            mapping[item] = key
            taken.add(key)
        else:
            unmatched.append(item)
    # 3) by title similarity
    for item in unmatched:
        title = _clean(item.tags.get("title") or re.sub(r"^[\d\s.\-_]+", "", item.path.stem))
        best, best_ratio = None, 0.0
        for key, (_, t) in tracks.items():
            if key in taken:
                continue
            ratio = difflib.SequenceMatcher(
                None, title, _clean(t.get("title") or t.get("recording", {}).get("title"))).ratio()
            if ratio > best_ratio:
                best, best_ratio = key, ratio
        if best is None or best_ratio < 0.8:
            return None, f"could not match '{item.path.name}' to a track on the release"
        mapping[item] = best
        taken.add(best)
    return mapping, None


def apply_musicbrainz(items, release, args):
    mediums = release.get("medium-list", [])
    tracks = {}
    for m in mediums:
        d = to_int(m.get("position")) or 1
        for t in m.get("track-list", []):
            tracks[(d, to_int(t.get("position")))] = (m, t)
    mapping, problem = match_tracks(items, tracks)
    if problem:
        return problem
    rg = release.get("release-group", {})
    genre = mb_genre(rg["id"]) if args.genre and rg.get("id") else None
    album_artist_id = next((c["artist"]["id"] for c in release.get("artist-credit", [])
                            if isinstance(c, dict) and "artist" in c), None)
    for item in items:
        m, t = tracks[mapping[item]]
        rec = t.get("recording", {})
        values = {
            "title": t.get("title") or rec.get("title"),
            "artist": t.get("artist-credit-phrase") or rec.get("artist-credit-phrase")
            or release.get("artist-credit-phrase"),
            "album": release.get("title"),
            "albumartist": release.get("artist-credit-phrase"),
            "date": release.get("date"),
            "originaldate": rg.get("first-release-date"),
            "tracknumber": t.get("position"),
            "totaltracks": m.get("track-count") or len(m.get("track-list", [])),
            "genre": genre,
            "musicbrainz_albumid": release.get("id"),
            "musicbrainz_releasetrackid": t.get("id"),
            "musicbrainz_trackid": rec.get("id"),
            "musicbrainz_albumartistid": album_artist_id,
        }
        if len(mediums) > 1:
            values["discnumber"] = m.get("position")
            values["totaldiscs"] = len(mediums)
        for key, value in values.items():
            if value not in (None, "") and (args.overwrite or item.tags.get(key) is None):
                item.tags.set(key, value)
    return None


def fetch_cover(release_id, release_group_id):
    for kind, mbid in (("release", release_id), ("release-group", release_group_id)):
        if not mbid:
            continue
        for size in ("front-1200", "front-500", "front"):
            data = http_get(f"{COVER_ART_ARCHIVE}/{kind}/{mbid}/{size}", as_json=False)
            if data:
                return data
    return None


def image_type(data):
    if data[:8] == b"\x89PNG\r\n\x1a\n":
        return "image/png", ".png"
    return "image/jpeg", ".jpg"


def has_cover_file(folder):
    return any(p.is_file() and p.stem.lower() in COVER_NAMES
               and p.suffix.lower() in (".jpg", ".jpeg", ".png") for p in folder.iterdir())


def fetch_lyrics(artist, title, album, duration):
    params = {"artist_name": artist, "track_name": title, "duration": round(duration)}
    if album:
        params["album_name"] = album
    hit = http_get(f"{LRCLIB}/api/get", params)
    if not hit:
        results = http_get(f"{LRCLIB}/api/search", {"artist_name": artist, "track_name": title}) or []
        results = [r for r in results if r.get("duration") and abs(r["duration"] - duration) <= 2]
        hit = next((r for r in results if r.get("syncedLyrics")), results[0] if results else None)
    return hit


# --------------------------------------------------------------------------
# Analysis planning and tag writing
# --------------------------------------------------------------------------

def needs(item, key, args):
    return args.overwrite or item.tags.get(key) is None


def wants_rg(item, args):
    return args.replaygain and (item.tags.kind != "opus" or args.opus_r128)


def rg_keys(item):
    if item.tags.kind == "opus":
        return "r128_track_gain", "r128_album_gain"
    return "replaygain_track_gain", "replaygain_album_gain"


def plan_analysis(items, args):
    plan = {item: set() for item in items}
    for item in items:
        for flag, key, task in (("bpm", "bpm", "bpm"), ("key", "initialkey", "key"),
                                ("lra", "lra", "lra"), ("truepeak", "truepeak", "truepeak")):
            if getattr(args, flag) and needs(item, key, args):
                plan[item].add(task)
        if args.check_lossy and item.tags.kind == "flac":
            plan[item].add("spectrum")
    # Album values need every track of the album measured.
    if any(wants_rg(i, args) and any(needs(i, k, args) for k in rg_keys(i)) for i in items):
        for item in items:
            plan[item].add("replaygain")
    if args.dr and any(needs(i, k, args) for i in items for k in ("dr", "album_dr")):
        for item in items:
            plan[item].add("dr")
    return {i: w for i, w in plan.items() if w}


def r128_value(lufs):
    return max(-32768, min(32767, round((R128_REFERENCE_LUFS - lufs) * 256)))


def apply_analysis(items, plan, ctx):
    args, report = ctx.args, ctx.report
    futures = {item: ctx.pool.submit(analyse, str(item.path), frozenset(want))
               for item, want in plan.items()}
    results = {}
    for item, fut in futures.items():
        res = fut.result()
        if "error" in res:
            report.append((str(item.path), "analysis", "", res["error"]))
        results[item] = res

    for item, res in results.items():
        t = item.tags
        if res.get("bpm"):
            t.set("bpm", res["bpm"])
        if res.get("key"):
            t.set("initialkey", res["key"])
        if res.get("dr") is not None and needs(item, "dr", args):
            t.set("dr", round(res["dr"]))
        if res.get("lra") is not None:
            t.set("lra", f"{res['lra']:.1f} LU")
        if res.get("truepeak") is not None:
            t.set("truepeak", f"{res['truepeak']:.2f} dBTP")
        if "cutoff" in res:
            verdict = lossy_verdict(res["cutoff"], res.get("steep", 0), res["sr"])
            if verdict:
                ctx.stats["lossy"] += 1
                report.append((str(item.path), "lossy check", "",
                               f"content stops at {res['cutoff'] / 1000:.1f} kHz: {verdict}"))
        lufs = res.get("lufs")
        track_key = rg_keys(item)[0]
        if lufs is not None and math.isfinite(lufs) and wants_rg(item, args) and needs(item, track_key, args):
            if t.kind == "opus":
                t.set("r128_track_gain", r128_value(lufs))
            else:
                t.set("replaygain_track_gain", f"{RG_REFERENCE_LUFS - lufs:.2f} dB")
                t.set("replaygain_track_peak", f"{res['peak']:.6f}")

    folder = str(items[0].path.parent)
    complete = len(results) == len(items)

    # Album gain: written to every track so the album stays consistent.
    if args.replaygain and complete and all("lufs" in r or "error" in r for r in results.values()):
        rg = [results[i] for i in items]
        if all(r.get("lufs") is not None and math.isfinite(r["lufs"]) for r in rg):
            if any(wants_rg(i, args) and needs(i, rg_keys(i)[1], args) for i in items):
                total = sum(r["duration"] for r in rg)
                energy = sum(r["duration"] * 10 ** (r["lufs"] / 10) for r in rg) / total
                album_lufs = 10 * math.log10(energy)
                peak = max(r["peak"] for r in rg)
                for item in items:
                    if not wants_rg(item, args):
                        continue
                    if item.tags.kind == "opus":
                        item.tags.set("r128_album_gain", r128_value(album_lufs))
                    else:
                        item.tags.set("replaygain_album_gain", f"{RG_REFERENCE_LUFS - album_lufs:.2f} dB")
                        item.tags.set("replaygain_album_peak", f"{peak:.6f}")
        else:
            report.append((folder, "replaygain", "", "album gain skipped: not every track could be measured"))

    # Album DR = average of the track DR values.
    if args.dr and complete and any("dr" in plan.get(i, ()) for i in items):
        values = [results[i].get("dr") for i in items]
        if all(v is not None for v in values):
            if any(needs(i, "album_dr", args) for i in items):
                album_dr = round(sum(values) / len(values))
                for item in items:
                    item.tags.set("album_dr", album_dr)
        else:
            report.append((folder, "dr", "", "album DR skipped: not every track could be measured"))


# --------------------------------------------------------------------------
# Undo backup
# --------------------------------------------------------------------------

class Backup:
    def __init__(self, path):
        self.path = path
        self.fh = open(path, "a", encoding="utf-8")

    def record(self, **rec):
        self.fh.write(json.dumps(rec, ensure_ascii=False) + "\n")
        self.fh.flush()

    def close(self):
        self.fh.close()


def restore(backup_path, report):
    with open(backup_path, encoding="utf-8") as fh:
        records = [json.loads(line) for line in fh if line.strip()]
    for rec in reversed(records):
        path = Path(rec["path"])
        try:
            if rec["type"] == "created":
                if path.exists():
                    path.unlink()
                    report.append((str(path), "restore", "", "deleted file created by the script"))
                continue
            if not path.exists():
                report.append((str(path), "restore", "", "file no longer exists, skipped"))
                continue
            tags = Tags(path)
            if rec["type"] == "cover_embedded":
                tags.remove_pictures()
            else:
                for key, old in rec["old"].items():
                    if old is None:
                        tags.delete(key)
                    else:
                        tags.set(key, old)
            tags.save()
            for key, old, new in tags.changes:
                report.append((str(path), key, old or "", new if new is not None else "(removed)"))
        except Exception as exc:
            report.append((str(path), "error", "", f"restore failed: {exc}"))
    print(f"Restored {len(records)} backup records from {backup_path}")


# --------------------------------------------------------------------------
# Per-album processing
# --------------------------------------------------------------------------

class Context:
    def __init__(self, args):
        self.args = args
        self.report = []
        self.stats = Counter()
        self.pool = None
        self.backup = None
        self.acoustid = False


def process_album(folder, paths, ctx):
    args, report = ctx.args, ctx.report
    items = []
    for p in paths:
        try:
            items.append(Item(p, Tags(p)))
        except Exception as exc:
            report.append((str(p), "error", "", f"could not read tags: {exc}"))
    if not items:
        return

    # ---- MusicBrainz, with AcoustID as fallback ----
    release = None
    if args.musicbrainz:
        try:
            release, note = mb_find_release(items)
            problem = apply_musicbrainz(items, release, args) if release else note
            if problem and ctx.acoustid:
                fp_release, fp_note = acoustid_identify(items, args.acoustid_key)
                if fp_release:
                    fp_problem = apply_musicbrainz(items, fp_release, args)
                    if fp_problem:
                        problem = f"{problem}; AcoustID: {fp_problem}"
                    else:
                        release, note, problem = fp_release, fp_note, None
                else:
                    problem = f"{problem}; {fp_note}"
            if problem:
                release = None
                ctx.stats["unmatched"] += 1
                report.append((str(folder), "musicbrainz", "", "skipped: " + problem))
            else:
                report.append((str(folder), "musicbrainz", "", f"matched '{release.get('title')}' ({note})"))
        except (mb.WebServiceError, OSError) as exc:
            report.append((str(folder), "musicbrainz", "", f"MusicBrainz error: {exc}"))

    # ---- audio analysis ----
    plan = plan_analysis(items, args)
    if plan:
        if args.write:
            apply_analysis(items, plan, ctx)
        else:
            for item, want in plan.items():
                report.append((str(item.path), "analysis", "", "would analyse: " + ", ".join(sorted(want))))

    # ---- cover art ----
    if args.cover != "none":
        album_id = most_common(i.tags.get("musicbrainz_albumid") for i in items)
        rg_id = (release or {}).get("release-group", {}).get("id")
        want_folder = args.cover in ("folder", "both") and not has_cover_file(folder)
        want_embed = [i for i in items if args.cover in ("embed", "both") and not i.tags.has_picture()]
        if album_id and (want_folder or want_embed):
            if not args.write:
                report.append((str(folder), "cover", "", "would download cover from Cover Art Archive"))
            else:
                try:
                    data = fetch_cover(album_id, rg_id)
                except OSError as exc:
                    data = None
                    report.append((str(folder), "cover", "", f"download failed: {exc}"))
                if data:
                    mime, ext = image_type(data)
                    if want_folder:
                        target = folder / f"cover{ext}"
                        ctx.backup.record(type="created", path=str(target))
                        target.write_bytes(data)
                        report.append((str(target), "cover", "", f"saved ({len(data) // 1024} KB)"))
                    for item in want_embed:
                        item.tags.embed_picture(data, mime)
                elif data is None:
                    report.append((str(folder), "cover", "", "no cover found on Cover Art Archive"))

    # ---- lyrics ----
    if args.lyrics:
        for item in items:
            if any(item.path.with_suffix(e).exists() for e in LYRIC_EXTS):
                continue
            artist, title = item.tags.get("artist"), item.tags.get("title")
            if not artist or not title:
                continue
            if not args.write:
                report.append((str(item.path), "lyrics", "", "would look up on LRCLIB"))
                continue
            try:
                hit = fetch_lyrics(artist, title, item.tags.get("album"), item.tags.duration)
            except (OSError, ValueError) as exc:
                report.append((str(item.path), "lyrics", "", f"lookup failed: {exc}"))
                continue
            if not hit:
                report.append((str(item.path), "lyrics", "", "not found on LRCLIB"))
                continue
            if hit.get("instrumental"):
                report.append((str(item.path), "lyrics", "", "instrumental, no lyrics"))
                continue
            synced = hit.get("syncedLyrics")
            text, ext = (synced, ".lrc") if synced else (hit.get("plainLyrics"), ".txt")
            if not text:
                continue
            target = item.path.with_suffix(ext)
            ctx.backup.record(type="created", path=str(target))
            target.write_text(text, encoding="utf-8")
            ctx.stats["lyrics"] += 1
            report.append((str(target), "lyrics", "", "saved synced lyrics" if synced else "saved plain lyrics"))

    # ---- save, recording the old values first ----
    for item in items:
        changes = item.tags.changes
        for key, old, new in changes:
            report.append((str(item.path), key, old or "", new if new is not None else "(removed)"))
        if args.write and changes:
            old_values = {}
            for key, old, _ in changes:
                if key != "embedded_cover":
                    old_values.setdefault(key, old)
            try:
                if any(key == "embedded_cover" for key, _, _ in changes):
                    ctx.backup.record(type="cover_embedded", path=str(item.path))
                if old_values:
                    ctx.backup.record(type="tags", path=str(item.path), old=old_values)
                item.tags.save()
                ctx.stats["files"] += 1
            except Exception as exc:
                report.append((str(item.path), "error", "", f"save failed: {exc}"))


# --------------------------------------------------------------------------
# Main
# --------------------------------------------------------------------------

def album_folder(path):
    parent = path.parent
    return parent.parent if DISC_DIR.match(parent.name) else parent


def write_report(path, rows):
    with open(path, "w", newline="", encoding="utf-8-sig") as fh:
        writer = csv.writer(fh)
        writer.writerow(["file or folder", "field", "old value", "new value / note"])
        writer.writerows(rows)


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("library", nargs="?", help="root folder of your music library")
    ap.add_argument("--write", action="store_true", help="actually write changes (default: dry run)")
    ap.add_argument("--overwrite", action="store_true", help="replace existing values, not just empty ones")
    ap.add_argument("--restore", metavar="BACKUP", help="undo a previous run using its tag_backup_*.jsonl file")
    ap.add_argument("--no-musicbrainz", dest="musicbrainz", action="store_false")
    ap.add_argument("--no-genre", dest="genre", action="store_false", help="don't fill genre from MusicBrainz")
    ap.add_argument("--acoustid-key", default=os.environ.get("ACOUSTID_API_KEY"),
                    help="AcoustID API key (or set ACOUSTID_API_KEY)")
    ap.add_argument("--cover", choices=["folder", "embed", "both", "none"], default="folder",
                    help="save cover.jpg in the album folder, embed it, both, or neither (default: folder)")
    ap.add_argument("--no-lyrics", dest="lyrics", action="store_false")
    ap.add_argument("--no-bpm", dest="bpm", action="store_false")
    ap.add_argument("--no-key", dest="key", action="store_false")
    ap.add_argument("--no-replaygain", dest="replaygain", action="store_false")
    ap.add_argument("--opus-r128", action="store_true",
                    help="also write R128 gain tags to Opus files (may affect Plexamp loudness leveling)")
    ap.add_argument("--no-dr", dest="dr", action="store_false")
    ap.add_argument("--no-lra", dest="lra", action="store_false")
    ap.add_argument("--no-truepeak", dest="truepeak", action="store_false")
    ap.add_argument("--check-lossy", action="store_true", help="scan every FLAC for signs of a lossy source")
    ap.add_argument("--jobs", type=int, default=max(1, (os.cpu_count() or 2) - 1),
                    help="parallel analysis processes")
    ap.add_argument("--contact", default="https://github.com/",
                    help="contact URL or e-mail sent to MusicBrainz in the user agent")
    ap.add_argument("--report", default="tag_update_report.csv")
    args = ap.parse_args()

    ctx = Context(args)
    if args.restore:
        try:
            restore(args.restore, ctx.report)
        finally:
            write_report(args.report, ctx.report)
        print(f"Report: {args.report}")
        return

    if not args.library:
        ap.error("give the library folder, or --restore BACKUP")
    root = Path(args.library)
    if not root.is_dir():
        sys.exit(f"Not a folder: {root}")
    mb.set_useragent("LibraryTagUpdater", "2.0", args.contact)

    if args.acoustid_key and args.musicbrainz:
        try:
            import acoustid  # noqa: F401
            ctx.acoustid = bool(shutil.which("fpcalc"))
            if not ctx.acoustid:
                print("Note: fpcalc not found on PATH, AcoustID fingerprinting is off.")
        except ImportError:
            print("Note: pyacoustid not installed, AcoustID fingerprinting is off.")

    albums = defaultdict(list)
    for p in sorted(root.rglob("*")):
        if p.is_file() and p.suffix.lower() in AUDIO_EXTS:
            albums[album_folder(p)].append(p)
    total_files = sum(len(v) for v in albums.values())
    print(f"{'WRITE' if args.write else 'DRY RUN'}: {total_files} files in {len(albums)} album folders")

    if args.write:
        backup_path = f"tag_backup_{datetime.now():%Y%m%d_%H%M%S}.jsonl"
        ctx.backup = Backup(backup_path)
        ctx.pool = ProcessPoolExecutor(max_workers=args.jobs)
    try:
        for n, (folder, paths) in enumerate(sorted(albums.items()), 1):
            print(f"[{n}/{len(albums)}] {folder}")
            process_album(folder, paths, ctx)
    except KeyboardInterrupt:
        print("\nStopped. Albums already processed have been saved.")
    finally:
        if ctx.pool:
            ctx.pool.shutdown(cancel_futures=True)
        if ctx.backup:
            ctx.backup.close()
        write_report(args.report, ctx.report)

    s = ctx.stats
    if args.write:
        print(f"Done. Updated {s['files']} files, saved {s['lyrics']} lyric files.")
        if s["unmatched"]:
            print(f"{s['unmatched']} albums couldn't be matched on MusicBrainz (see report).")
        if s["lossy"]:
            print(f"{s['lossy']} FLAC files look like they came from a lossy or upsampled source (see report).")
        print(f"Report: {args.report}")
        print(f"Undo file: {ctx.backup.path}  (python update_tags.py --restore {ctx.backup.path})")
    else:
        print(f"Dry run finished, nothing was written. Planned changes: {args.report}")


if __name__ == "__main__":
    main()
