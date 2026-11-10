"""Tag reading and writing for FLAC, Opus (Vorbis comments) and MP3 (ID3v2.3/2.4).

Design rules:
  * Every field is read, including multi-value fields and custom fields this tool
    does not know about. Writes touch only the canonical fields being changed.
  * ID3v2.3 files stay v2.3, an existing ID3v1 tag is kept byte-for-byte, and APEv2
    tags on MP3 are never written (they are read so existing ReplayGain is respected).
  * `verify_write` re-reads a written file and proves that the requested fields have
    the requested values and that nothing else changed.
"""
from __future__ import annotations

import base64
import hashlib
import unicodedata
from collections import Counter
from dataclasses import dataclass, field
from pathlib import Path

from mutagen.apev2 import APENoHeaderError, APEv2
from mutagen.flac import FLAC, Picture
from mutagen.id3 import (APIC, ID3, ID3NoHeaderError, TALB, TBPM, TCON, TDOR, TDRC, TIT2,
                         TKEY, TPE1, TPE2, TPOS, TRCK, TXXX, UFID)
from mutagen.mp3 import MP3
from mutagen.oggopus import OggOpus

AUDIO_EXTS = {".flac": "flac", ".mp3": "mp3", ".opus": "opus"}
MB_OWNER = "http://musicbrainz.org"

# canonical name -> Vorbis comment names (first one is used when writing)
VORBIS_NAMES: dict[str, list[str]] = {
    "title": ["TITLE"], "artist": ["ARTIST"], "artists": ["ARTISTS"], "album": ["ALBUM"],
    "albumartist": ["ALBUMARTIST", "ALBUM ARTIST"], "date": ["DATE"],
    "originaldate": ["ORIGINALDATE"], "genre": ["GENRE"],
    "tracknumber": ["TRACKNUMBER"], "totaltracks": ["TOTALTRACKS", "TRACKTOTAL"],
    "discnumber": ["DISCNUMBER"], "totaldiscs": ["TOTALDISCS", "DISCTOTAL"],
    "bpm": ["BPM"], "initialkey": ["INITIALKEY"],
    "replaygain_track_gain": ["REPLAYGAIN_TRACK_GAIN"], "replaygain_track_peak": ["REPLAYGAIN_TRACK_PEAK"],
    "replaygain_album_gain": ["REPLAYGAIN_ALBUM_GAIN"], "replaygain_album_peak": ["REPLAYGAIN_ALBUM_PEAK"],
    "r128_track_gain": ["R128_TRACK_GAIN"], "r128_album_gain": ["R128_ALBUM_GAIN"],
    "musicbrainz_albumid": ["MUSICBRAINZ_ALBUMID"],
    "musicbrainz_releasegroupid": ["MUSICBRAINZ_RELEASEGROUPID"],
    "musicbrainz_trackid": ["MUSICBRAINZ_TRACKID"],
    "musicbrainz_releasetrackid": ["MUSICBRAINZ_RELEASETRACKID"],
    "musicbrainz_artistid": ["MUSICBRAINZ_ARTISTID"],
    "musicbrainz_albumartistid": ["MUSICBRAINZ_ALBUMARTISTID"],
    "dr": ["DYNAMIC RANGE"], "album_dr": ["ALBUM DYNAMIC RANGE"],
    "lra": ["LOUDNESS RANGE"], "truepeak": ["TRUE PEAK"],
}
ID3_TEXT = {"title": TIT2, "artist": TPE1, "album": TALB, "albumartist": TPE2, "date": TDRC,
            "originaldate": TDOR, "genre": TCON, "bpm": TBPM, "initialkey": TKEY}
ID3_TXXX = {
    "artists": "ARTISTS",
    "musicbrainz_albumid": "MusicBrainz Album Id",
    "musicbrainz_releasegroupid": "MusicBrainz Release Group Id",
    "musicbrainz_releasetrackid": "MusicBrainz Release Track Id",
    "musicbrainz_artistid": "MusicBrainz Artist Id",
    "musicbrainz_albumartistid": "MusicBrainz Album Artist Id",
    "replaygain_track_gain": "REPLAYGAIN_TRACK_GAIN", "replaygain_track_peak": "REPLAYGAIN_TRACK_PEAK",
    "replaygain_album_gain": "REPLAYGAIN_ALBUM_GAIN", "replaygain_album_peak": "REPLAYGAIN_ALBUM_PEAK",
    "dr": "DYNAMIC RANGE", "album_dr": "ALBUM DYNAMIC RANGE",
    "lra": "LOUDNESS RANGE", "truepeak": "TRUE PEAK",
}
APE_UNREADABLE = "__unreadable__"
UNKNOWN_APE_VALUE = "(unreadable APEv2 tag may hold a value)"
OLD_ID3 = {"ID3v2.2", "ID3v1 only"}       # cannot be written without converting the tag format
NUMBER_FIELDS = {"tracknumber", "totaltracks", "discnumber", "totaldiscs"}
PAIR = {"tracknumber": ("track", False), "totaltracks": ("track", True),
        "discnumber": ("disc", False), "totaldiscs": ("disc", True)}
CANONICAL = list(VORBIS_NAMES)
_KNOWN_VORBIS = {n for names in VORBIS_NAMES.values() for n in names} | {"METADATA_BLOCK_PICTURE"}


class ConversionNeeded(Exception):
    pass


def nfc(text: str) -> str:
    return unicodedata.normalize("NFC", text).strip()


def to_int(value):
    try:
        return int(str(value).strip())
    except (TypeError, ValueError):
        return None


@dataclass
class TagView:
    path: Path
    format: str
    tag_version: str
    fields: dict[str, list[str]]               # canonical -> values (ID3/Vorbis)
    ape_fields: dict[str, list[str]] = field(default_factory=dict)
    raw: Counter = field(default_factory=Counter)  # every stored field, for preservation checks
    custom_count: int = 0
    pictures: int = 0
    has_ape: bool = False
    has_id3v1: bool = False
    info: dict = field(default_factory=dict)

    def get(self, name) -> list[str]:
        return self.fields.get(name, [])

    def first(self, name):
        values = self.get(name)
        return values[0] if values else None


def detect_format(path) -> str | None:
    return AUDIO_EXTS.get(Path(path).suffix.lower())


def _split_pair(fields, number_key, total_key, raw):
    if not raw:
        return
    a, _, b = raw.partition("/")
    if a.strip():
        fields[number_key] = [a.strip()]
    if b.strip() and total_key not in fields:
        fields[total_key] = [b.strip()]


def _frame_digest(frame) -> str:
    return hashlib.sha1(repr(frame).encode("utf-8", "surrogatepass")).hexdigest()


def _has_id3v1(path) -> bool:
    with open(path, "rb") as fh:
        fh.seek(0, 2)
        if fh.tell() < 128:
            return False
        fh.seek(-128, 2)
        return fh.read(3) == b"TAG"


def read_tags(path) -> TagView:
    path = Path(path)
    fmt = detect_format(path)
    if fmt in ("flac", "opus"):
        f = FLAC(path) if fmt == "flac" else OggOpus(path)
        tags = f.tags or []
        fields: dict[str, list[str]] = {}
        upper = {}
        for key, value in tags:
            upper.setdefault(key.upper(), []).append(value)
        for canon, names in VORBIS_NAMES.items():
            values = [v for n in names for v in upper.get(n, [])]
            if canon in ("tracknumber", "discnumber"):
                continue
            if values:
                fields[canon] = values
        for canon, total in (("tracknumber", "totaltracks"), ("discnumber", "totaldiscs")):
            raw = upper.get(VORBIS_NAMES[canon][0], [None])[0]
            _split_pair(fields, canon, total, raw)
        raw_counter = Counter((k.upper(), v) for k, v in tags)
        custom = sum(1 for k in upper if k not in _KNOWN_VORBIS)
        if fmt == "flac":
            pictures = len(f.pictures)
            info = {"codec": "FLAC", "bits": f.info.bits_per_sample,
                    "sample_rate": f.info.sample_rate, "encoder": getattr(tags, "vendor", "")}
        else:
            pictures = len(upper.get("METADATA_BLOCK_PICTURE", []))
            info = {"codec": "Opus", "bits": None, "sample_rate": 48000,
                    "encoder": getattr(tags, "vendor", "")}
        info.update(channels=f.info.channels, duration=f.info.length,
                    bitrate=int(path.stat().st_size * 8 / f.info.length) if f.info.length else None,
                    bitrate_mode="VBR")
        return TagView(path, fmt, "Vorbis comment", fields, raw=raw_counter, custom_count=custom,
                       pictures=pictures, has_id3v1=fmt == "flac" and _has_id3v1(path), info=info)

    if fmt != "mp3":
        raise ValueError(f"unsupported file type: {path.suffix}")
    audio = MP3(path)
    id3 = audio.tags
    fields = {}
    raw_counter = Counter()
    custom = 0
    version = "none"
    pictures = 0
    if id3 is not None:
        version = "ID3v1 only" if id3.version[0] == 1 else f"ID3v2.{id3.version[1]}"
        for canon, cls in ID3_TEXT.items():
            frame = id3.get(cls.__name__)
            if frame is None:
                continue
            values = list(frame.genres) if canon == "genre" else [str(t) for t in frame.text]
            values = [v for v in values if v.strip()]
            if values:
                fields[canon] = values
        for canon, frame_id in (("tracknumber", "TRCK"), ("discnumber", "TPOS")):
            frame = id3.get(frame_id)
            total = "totaltracks" if canon == "tracknumber" else "totaldiscs"
            _split_pair(fields, canon, total, str(frame.text[0]) if frame and frame.text else None)
        known_txxx = {d.lower(): c for c, d in ID3_TXXX.items()}
        for frame in id3.getall("TXXX"):
            canon = known_txxx.get(frame.desc.lower())
            values = [str(t) for t in frame.text if str(t).strip()]
            if canon and values:
                fields.setdefault(canon, []).extend(values)
            elif not canon:
                custom += 1
        for frame in id3.getall("UFID"):
            if frame.owner == MB_OWNER and frame.data:
                fields["musicbrainz_trackid"] = [frame.data.decode("ascii", "ignore")]
        known_ids = {c.__name__ for c in ID3_TEXT.values()} | {"TRCK", "TPOS", "TXXX", "UFID", "APIC"}
        for key, frame in id3.items():
            raw_counter[(key, _frame_digest(frame))] += 1
            if frame.FrameID not in known_ids:
                custom += 1
        pictures = len(id3.getall("APIC"))
    ape_fields = {}
    has_ape = False
    try:
        ape = APEv2(path)
        has_ape = True
        for key, value in ape.items():
            if value.kind == 0:   # text
                ape_fields[key.upper()] = [str(v) for v in value]
    except APENoHeaderError:
        pass
    except Exception as exc:          # e.g. text in a legacy codepage instead of UTF-8
        has_ape = True
        ape_fields = {APE_UNREADABLE: [f"{type(exc).__name__}: {exc}"]}
    info = audio.info
    mode = getattr(info, "bitrate_mode", None)
    encoder = " ".join(x for x in (getattr(info, "encoder_info", ""), getattr(info, "encoder_settings", "")) if x)
    return TagView(path, "mp3", version, fields, ape_fields=ape_fields, raw=raw_counter,
                   custom_count=custom, pictures=pictures, has_ape=has_ape, has_id3v1=_has_id3v1(path),
                   info={"codec": f"MP3 layer {info.layer}", "bits": None, "sample_rate": info.sample_rate,
                         "channels": info.channels, "duration": info.length, "bitrate": info.bitrate,
                         "bitrate_mode": str(mode).split(".")[-1] if mode is not None else None,
                         "encoder": encoder})


def existing_values(view: TagView, canon: str) -> list[str]:
    """Values a proposal must respect: ID3/Vorbis first, then an MP3's APEv2 tag."""
    values = view.get(canon)
    if not values and APE_UNREADABLE in view.ape_fields:
        return [UNKNOWN_APE_VALUE]        # might hold a value we cannot read: treat as a conflict
    if not values and view.ape_fields and canon in VORBIS_NAMES:
        for name in VORBIS_NAMES[canon]:
            if view.ape_fields.get(name):
                return view.ape_fields[name]
    return values


# --------------------------------------------------------------------------
# writing
# --------------------------------------------------------------------------

def _write_vorbis(f, fmt, ops, pictures):
    tags = f.tags
    for canon, values in ops.items():
        names = VORBIS_NAMES[canon]
        if canon in PAIR:
            kind, is_total = PAIR[canon]
            number_name = "TRACKNUMBER" if kind == "track" else "DISCNUMBER"
            current = tags.get(number_name)
            if is_total and current and "/" in current[0]:
                tags[number_name] = [current[0].partition("/")[0].strip()]
            if not is_total and current and "/" in current[0] and values:
                total = current[0].partition("/")[2].strip()
                tags[number_name] = [values[0]]
                total_names = VORBIS_NAMES["totaltracks" if kind == "track" else "totaldiscs"]
                if total and not any(tags.get(n) for n in total_names):
                    tags[total_names[0]] = [total]
                continue
        for name in names:
            if name in tags:
                del tags[name]
        if values:
            tags[names[0]] = list(values)
    for data, mime in pictures:
        pic = Picture()
        pic.type, pic.mime, pic.desc, pic.data = 3, mime, "", data
        if fmt == "flac":
            f.add_picture(pic)
        else:
            tags["METADATA_BLOCK_PICTURE"] = tags.get("METADATA_BLOCK_PICTURE", []) + \
                [base64.b64encode(pic.write()).decode("ascii")]


def _write_id3(id3, ops, pictures):
    for canon, values in ops.items():
        if canon in PAIR:
            kind, is_total = PAIR[canon]
            frame_id, cls = ("TRCK", TRCK) if kind == "track" else ("TPOS", TPOS)
            current = id3.get(frame_id)
            number, _, total = (str(current.text[0]) if current and current.text else "").partition("/")
            if is_total:
                total = values[0] if values else ""
            else:
                number = values[0] if values else ""
            id3.delall(frame_id)
            if number.strip():
                id3.add(cls(encoding=3, text=f"{number.strip()}/{total.strip()}" if total.strip() else number.strip()))
        elif canon in ID3_TEXT:
            cls = ID3_TEXT[canon]
            id3.delall(cls.__name__)
            if values:
                id3.add(cls(encoding=3, text=list(values)))
        elif canon == "musicbrainz_trackid":
            id3.delall("UFID:" + MB_OWNER)
            if values:
                id3.add(UFID(owner=MB_OWNER, data=values[0].encode("ascii")))
        elif canon in ID3_TXXX:
            desc = ID3_TXXX[canon]
            for frame in [fr for fr in id3.getall("TXXX") if fr.desc.lower() == desc.lower()]:
                id3.delall(frame.HashKey)
            if values:
                id3.add(TXXX(encoding=3, desc=desc, text=list(values)))
        else:
            raise ValueError(f"{canon} cannot be written to ID3")
    for data, mime in pictures:
        id3.add(APIC(encoding=3, mime=mime, type=3, desc="", data=data))


def write_tags(path, fmt, ops: dict[str, list[str]], pictures=(), id3_v23_separator="; ", convert_old_id3=False):
    """Change only the given canonical fields (and add pictures). Saves in place on `path`."""
    path = Path(path)
    if fmt in ("flac", "opus"):
        f = FLAC(path) if fmt == "flac" else OggOpus(path)
        if f.tags is None:
            f.add_tags()
        _write_vorbis(f, fmt, ops, pictures)
        if fmt == "flac":
            f.save(deleteid3=False)
        else:
            f.save()
        return
    # MP3: keep the ID3v2 version and keep an existing ID3v1 tag exactly as it was.
    v1_bytes = None
    with open(path, "rb") as fh:
        fh.seek(0, 2)
        if fh.tell() >= 128:
            fh.seek(-128, 2)
            tail = fh.read(128)
            if tail[:3] == b"TAG":
                v1_bytes = tail
    try:
        id3 = ID3(path)
        if id3.version[:2] == (2, 4):
            v2_version = 4
        elif id3.version[:2] == (2, 3):
            v2_version = 3
        elif convert_old_id3:             # ID3v2.2 / ID3v1-only -> ID3v2.3, only when explicitly allowed
            v2_version = 3
        else:
            raise ConversionNeeded(f"{path.name} has an {'ID3v1-only' if id3.version[0] == 1 else 'ID3v2.2'} tag; "
                                   "writing would convert it to ID3v2.3 (set write.convert_old_id3 = true to allow)")
    except ID3NoHeaderError:
        id3, v2_version = ID3(), 3        # no tag at all: create ID3v2.3, the most widely readable version
    _write_id3(id3, ops, pictures)
    id3.save(path, v1=1, v2_version=v2_version, v23_sep=id3_v23_separator)
    if v1_bytes is not None:
        with open(path, "r+b") as fh:
            fh.seek(-128, 2)
            if fh.read(3) == b"TAG":
                fh.seek(-128, 2)
                fh.write(v1_bytes)


# --------------------------------------------------------------------------
# verification
# --------------------------------------------------------------------------

def _touched_raw_keys(view: TagView, ops) -> set:
    if view.format != "mp3":
        keys = set()
        for c in ops:
            keys.update(VORBIS_NAMES[c])
            if c in PAIR:   # number and total share "3/12" style storage
                kind = PAIR[c][0]
                for other in (("tracknumber", "totaltracks") if kind == "track" else ("discnumber", "totaldiscs")):
                    keys.update(VORBIS_NAMES[other])
        return keys
    keys = set()
    for c in ops:
        if c in PAIR:
            keys.add("trck" if PAIR[c][0] == "track" else "tpos")
        elif c in ID3_TEXT:
            keys.add(ID3_TEXT[c].__name__.lower())
        elif c == "musicbrainz_trackid":
            keys.add(("UFID:" + MB_OWNER).lower())
        elif c in ID3_TXXX:
            keys.add("txxx:" + ID3_TXXX[c].lower())
    return keys


def _raw_key_matches(view_format, key, touched):
    return key.lower() in touched if view_format == "mp3" else key in touched


def stored_form(view: TagView, values: list[str], id3_v23_separator="; ") -> list[str]:
    """How `values` will look after writing: ID3v2.3 has no multi-value frames."""
    if view.format == "mp3" and view.tag_version == "ID3v2.3" and len(values) > 1:
        return [id3_v23_separator.join(values)]
    return list(values)


def verify_write(before: TagView, after: TagView, ops, pictures_added: int, id3_v23_separator="; ") -> list[str]:
    """Return a list of problems (empty = the write did exactly what was asked)."""
    problems = []
    for canon, values in ops.items():
        got = after.get(canon)
        values = stored_form(before, values, id3_v23_separator)
        if [nfc(v) for v in got] != [nfc(v) for v in values]:
            problems.append(f"{canon}: expected {values!r}, file has {got!r}")
    touched = _touched_raw_keys(before, ops)
    picture_keys = {"METADATA_BLOCK_PICTURE"} if before.format == "opus" else set()

    def kept(counter):
        out = Counter()
        for (key, value), n in counter.items():
            if _raw_key_matches(before.format, key, touched) or key in picture_keys:
                continue
            if before.format == "mp3" and key.startswith("APIC"):
                continue
            out[(key, value)] += n
        return out
    if kept(before.raw) != kept(after.raw):
        missing = kept(before.raw) - kept(after.raw)
        extra = kept(after.raw) - kept(before.raw)
        problems.append(f"other fields changed: lost {list(missing)[:3]}, gained {list(extra)[:3]}")
    if after.pictures != before.pictures + pictures_added:
        problems.append(f"picture count {before.pictures} -> {after.pictures}, expected +{pictures_added}")
    return problems
