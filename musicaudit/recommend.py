"""RECOMMEND: proposals with source, confidence and evidence. Nothing here writes to music files.

Rules every proposal follows:
  * a field whose existing value equals the proposed value produces no proposal
  * a field with a different non-empty value produces a CONFLICT proposal, never eligible
  * album-level values (album gain, album DR) are grouped: all tracks or none
  * a proposal the user rejected is never proposed again with the same value
"""
from __future__ import annotations

import difflib
import hashlib
import json
import re
import time
import unicodedata
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from pathlib import Path

from . import analysis, tagio
from .providers import AcoustID, CoverArt, Http, Lrclib, MusicBrainz, ProviderError
from .scan import DISC_DIR
from .store import now

OPEN = ("proposed", "eligible", "approved")


# --------------------------------------------------------------------------
# helpers
# --------------------------------------------------------------------------

def clean(text) -> str:
    """Comparison key: accents removed, case-folded, letters and digits of any script kept."""
    s = unicodedata.normalize("NFKD", text or "")
    s = "".join(ch for ch in s if not unicodedata.combining(ch))
    return "".join(ch for ch in s.casefold() if ch.isalnum())


def similarity(a, b):
    """0..1, or None when either side is empty (two empty titles are NOT a match)."""
    a, b = clean(a), clean(b)
    if not a or not b:
        return None
    return difflib.SequenceMatcher(None, a, b).ratio()


GENERIC_TITLE = re.compile(r"(track|untitled|audiotrack|unknown|piste|pista|titel|trackno|title)?\d*")
BRACKETED = re.compile(r"\s*[\(\[\{][^\)\]\}]*[\)\]\}]")
YEAR_PREFIX = re.compile(r"^\s*\(?\d{4}\)?\s*[-–.]?\s*")
DISC_SUFFIX = re.compile(r"\s*[-–,:]?\s*(cd|disc|disk)\s*\d+\s*$", re.I)
EDITION_WORDS = re.compile(r"\b(deluxe|expanded|remastered|remaster|limited|special|anniversary|bonus track)"
                           r"(\s+(edition|version))?\b", re.I)
VARIOUS = {"va", "v.a.", "v/a", "v.a", "various", "various artist", "various artists"}


def informative(title) -> bool:
    """False for empty or placeholder titles like 'Track 01' or '[untitled]'."""
    c = clean(title)
    return bool(c) and not GENERIC_TITLE.fullmatch(c)


def title_agreement(a, b):
    """0..1 for two real titles; None if either is a placeholder. 'Song' vs 'Song (Remastered)' counts as partial."""
    if not (informative(a) and informative(b)):
        return None
    ca, cb = clean(a), clean(b)
    ratio = difflib.SequenceMatcher(None, ca, cb).ratio()
    return max(ratio, 0.6) if (ca in cb or cb in ca) else ratio


def search_title(album: str) -> str:
    t = BRACKETED.sub(" ", album)
    t = YEAR_PREFIX.sub("", t)
    t = DISC_SUFFIX.sub("", t)
    t = EDITION_WORDS.sub(" ", t)
    t = " ".join(t.split()).strip(" -–:")
    return t or album


def search_artist(artist: str) -> str:
    a = re.split(r"\s+(?:feat\.?|ft\.?|featuring|presents|pres\.)\s+", artist, maxsplit=1, flags=re.I)[0]
    a = " ".join(a.split())
    return "Various Artists" if a.lower() in VARIOUS else a


def same_date(existing, proposed):
    """Never replace a date with a less precise one of the same date ('1996-01-01' vs '1996')."""
    e, p = tagio.nfc(existing[0]), tagio.nfc(proposed[0])
    return len(existing) == 1 and (e == p or e.startswith(p))


def credit(artist_credit) -> str:
    return "".join(c.get("name", "") + c.get("joinphrase", "") for c in artist_credit or [])


def _num(value):
    m = re.match(r"\s*([-+]?\d+(?:\.\d+)?)", value or "")
    return float(m.group(1)) if m else None


def near(tolerance):
    def same(existing, proposed):
        a, b = _num(existing[0]), _num(proposed[0])
        return a is not None and b is not None and abs(a - b) <= tolerance
    return same


def same_number(existing, proposed):
    return tagio.to_int(existing[0]) == tagio.to_int(proposed[0])


def same_text(existing, proposed):
    return [tagio.nfc(v) for v in existing] == [tagio.nfc(v) for v in proposed]


class FileInfo:
    def __init__(self, row):
        self.row = row
        self.id = row["id"]
        self.path = Path(row["path"])
        self.format = row["format"]
        self.fields = json.loads(row["fields"] or "{}")
        self.ape = json.loads(row["ape_fields"] or "{}")

    def first(self, name):
        values = self.fields.get(name)
        return values[0] if values else None

    def existing(self, name) -> list[str]:
        values = self.fields.get(name, [])
        if not values and tagio.APE_UNREADABLE in self.ape:
            return [tagio.UNKNOWN_APE_VALUE]
        if not values and self.ape:
            for alias in tagio.VORBIS_NAMES.get(name, []):
                if self.ape.get(alias):
                    return self.ape[alias]
        return values


# --------------------------------------------------------------------------
# proposal writer
# --------------------------------------------------------------------------

class Proposals:
    def __init__(self, store, run_id, convert_old_id3=False):
        self.store = store
        self.run_id = run_id
        self.created = Counter()
        self.convert_old_id3 = convert_old_id3
        self.touched = set()            # proposal ids created or confirmed while reviewing the current album

    def blocked(self, f) -> bool:
        return f.format == "mp3" and f.row["tag_version"] in tagio.OLD_ID3 and not self.convert_old_id3

    def add(self, f: FileInfo | None, album_dir, *, target, category, field, proposed, source, confidence,
            reason, existing=(), evidence=None, group_key=None, same=same_text, display=None):
        if f is not None and self.blocked(f):
            self.created["skipped: old ID3 version"] += 1
            return None
        proposed = [tagio.nfc(str(v)) for v in proposed if v not in (None, "")]
        existing = list(existing or [])
        if not proposed:
            return None
        if existing and same(existing, proposed):
            return None
        conflict = bool(existing)
        fid = f.id if f else None
        fingerprint = hashlib.sha1(json.dumps([fid, str(album_dir), target, field, proposed, source],
                                              ensure_ascii=False).encode()).hexdigest()
        known = self.store.one("SELECT id, status FROM proposals WHERE fingerprint=?", (fingerprint,))
        if known:
            self.touched.add(known["id"])
            if known["status"] in OPEN:      # same proposal again: refresh how confident we are and why
                self.store.x("""UPDATE proposals SET category=?, confidence=?, reason=?, evidence=?, conflict=?
                                WHERE id=?""",
                             (category, round(float(confidence), 3), reason,
                              json.dumps(evidence, ensure_ascii=False, default=str) if evidence else None,
                              int(conflict), known["id"]))
            return None
        for old in self.store.q(f"""SELECT id FROM proposals WHERE file_id IS ? AND album_dir=? AND target=?
                                   AND field=? AND status IN {OPEN}""", (fid, str(album_dir), target, field)):
            self.store.x("UPDATE proposals SET status='superseded', decided_by='recommend', decided_at=? WHERE id=?",
                         (now(), old["id"]))
            self.store.event("recommend", "superseded", proposal_id=old["id"], run_id=self.run_id)
        cur = self.store.x(
            """INSERT INTO proposals (file_id, album_dir, target, category, field, existing, proposed, display,
               source, confidence, reason, evidence, group_key, conflict, status, created_at, fingerprint)
               VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?, 'proposed', ?, ?)""",
            (fid, str(album_dir), target, category, field, json.dumps(existing, ensure_ascii=False),
             json.dumps(proposed, ensure_ascii=False), display or " | ".join(proposed), source,
             round(float(confidence), 3), reason,
             json.dumps(evidence, ensure_ascii=False, default=str) if evidence else None,
             group_key, int(conflict), now(), fingerprint))
        self.store.event("recommend", "proposed", proposal_id=cur.lastrowid, run_id=self.run_id)
        self.created[category] += 1
        self.touched.add(cur.lastrowid)
        return cur.lastrowid

    def sweep(self, album_dir, category_prefix):
        """Open proposals of this album that the current review no longer makes are superseded."""
        n = 0
        for r in self.store.q(f"""SELECT id FROM proposals WHERE album_dir=? AND (category=? OR category LIKE ?)
                                  AND status IN {OPEN}""", (str(album_dir), category_prefix, category_prefix + ".%")):
            if r["id"] not in self.touched:
                self.store.x("UPDATE proposals SET status='superseded', decided_by='recommend', decided_at=? WHERE id=?",
                             (now(), r["id"]))
                self.store.event("recommend", "superseded: no longer proposed", proposal_id=r["id"], run_id=self.run_id)
                n += 1
        self.created[f"withdrawn: {category_prefix}"] += n

    def close_group(self, group_key):
        """If any open member conflicts with an existing value, the whole group is a conflict."""
        rows = self.store.q(f"SELECT id, conflict FROM proposals WHERE group_key=? AND status IN {OPEN}", (group_key,))
        if any(r["conflict"] for r in rows):
            self.store.x(f"""UPDATE proposals SET conflict=1,
                             reason = reason || ' [album group contains a conflicting existing value]'
                             WHERE group_key=? AND status IN {OPEN} AND conflict=0""", (group_key,))


# --------------------------------------------------------------------------
# MusicBrainz matching
# --------------------------------------------------------------------------

@dataclass
class Match:
    release: dict
    mapping: dict = field(default_factory=dict)        # file id -> (medium, track)
    details: dict = field(default_factory=dict)        # file id -> {method, title_similarity}
    ok: bool = False
    problem: str = ""
    quality: float = 0.0
    suspicious: bool = False
    recording_fraction: float = 0.0
    score: int = 0
    confidence: float = 0.0
    judged_fraction: float = 0.0
    method: str = ""
    evidence: dict = field(default_factory=dict)


def guess_position(f: FileInfo):
    num = tagio.to_int(f.first("tracknumber"))
    disc = tagio.to_int(f.first("discnumber"))
    if num is None:
        m = re.match(r"^\s*(?:(\d{1,2})[-.])?(\d{1,3})(?!\d)", f.path.stem)
        if m:
            num = int(m.group(2))
            if m.group(1) and disc is None:
                disc = int(m.group(1))
    if disc is None:
        d = DISC_DIR.match(f.path.parent.name)
        disc = int(d.group(1)) if d else 1
    return disc, num


def evaluate(release, files, hints) -> Match:
    m = Match(release)
    tracks = {}
    for medium in release.get("media", []):
        for track in medium.get("tracks", []) or []:
            tracks[(int(medium.get("position", 1)), int(track.get("position", 0)))] = (medium, track)
    by_recording = {t.get("recording", {}).get("id"): key for key, (_, t) in tracks.items()}
    taken = set()
    for f in files:                                     # 1. recording IDs (AcoustID / existing tag)
        ids = set(hints.get(f.id, ()))
        if f.first("musicbrainz_trackid"):
            ids.add(f.first("musicbrainz_trackid"))
        for rid in ids:
            key = by_recording.get(rid)
            if key and key not in taken:
                m.mapping[f.id] = key
                m.details[f.id] = {"method": "recording", "title_similarity": None}
                taken.add(key)
                break
    for f in files:                                     # 2. disc/track position
        if f.id in m.mapping:
            continue
        key = guess_position(f)
        if key in tracks and key not in taken:
            title = tracks[key][1].get("title")
            m.mapping[f.id] = key
            m.details[f.id] = {"method": "position", "title_similarity": title_agreement(f.first("title"), title)}
            taken.add(key)
    for f in files:                                     # 3. title similarity
        if f.id in m.mapping:
            continue
        own = f.first("title") or re.sub(r"^[\d\s.\-_]+", "", f.path.stem)
        best, best_sim = None, 0.0
        for key, (_, t) in tracks.items():
            if key in taken:
                continue
            sim = similarity(own, t.get("title"))
            if sim is not None and sim > best_sim:
                best, best_sim = key, sim
        if best is None or best_sim < 0.8:
            m.problem = f"could not place '{f.path.name}' on release {release.get('id')}"
            return m
        m.mapping[f.id] = best
        m.details[f.id] = {"method": "title", "title_similarity": best_sim}
        taken.add(best)
    m.mapping = {fid: tracks[key] for fid, key in m.mapping.items()}
    sims = [d["title_similarity"] for d in m.details.values() if d["title_similarity"] is not None]
    m.quality = sum(sims) / len(sims) if sims else 1.0
    m.suspicious = any(d["method"] == "position" and d["title_similarity"] is not None
                       and d["title_similarity"] < 0.5 for d in m.details.values())
    m.recording_fraction = sum(d["method"] == "recording" for d in m.details.values()) / max(1, len(files))
    judged = [d for d in m.details.values() if d["method"] != "recording" and d["title_similarity"] is not None]
    differ = sum(d["title_similarity"] < 0.5 for d in judged)
    m.judged_fraction = len(judged) / max(1, len(files))
    if judged and differ / len(judged) >= 0.25:     # a different release with the same number of tracks
        m.problem = (f"track titles do not match release {release.get('id')}: "
                     f"{differ} of {len(judged)} comparable titles are different songs")
        return m
    m.ok = True
    return m


def edition(release) -> str:
    labels = ", ".join(f"{(li.get('label') or {}).get('name') or '?'} {li.get('catalog-number') or ''}".strip()
                       for li in release.get("label-info") or [] if li)
    formats = "+".join(sorted({md.get("format") or "?" for md in release.get("media", [])}))
    return f"{release.get('id')} | {release.get('date', '?')} {release.get('country', '')} | {formats} | {labels}"


# --------------------------------------------------------------------------
# the recommender
# --------------------------------------------------------------------------

class Recommender:
    def __init__(self, store, cfg, http: Http | None = None, log=print):
        self.store, self.cfg, self.log = store, cfg, log
        self.http = http or Http(store, cfg)
        self.mb = MusicBrainz(self.http)
        self.acoustid = AcoustID(self.http, cfg)
        self.cover = CoverArt(self.http, cfg)
        self.lrclib = Lrclib(self.http)

    def run(self, root=None, *, musicbrainz=True, loudness=True, musical=True, artwork=True, lyrics=False):
        from .review import apply_rules
        run_id = self.store.start_run("recommend", {"root": root, "musicbrainz": musicbrainz, "lyrics": lyrics})
        self.props = Proposals(self.store, run_id, self.cfg["write"]["convert_old_id3"])
        sql, params = "SELECT * FROM files WHERE missing=0 AND error IS NULL", []
        if root:
            sql += " AND root=?"
            params.append(str(Path(root).resolve()))
        albums = defaultdict(list)
        for row in self.store.q(sql + " ORDER BY path", params):
            albums[row["album_dir"]].append(FileInfo(row))
        self.log(f"{len(albums)} albums to review")
        started = last = time.time()
        failed = 0
        for n, (album_dir, files) in enumerate(albums.items(), 1):
            try:
                with self.store.tx():
                    match = None
                    self.props.touched = set()
                    self._mb_conclusive = not musicbrainz
                    if musicbrainz:
                        match = self._musicbrainz(album_dir, files)
                    if loudness:
                        self._loudness(album_dir, files)
                    if musical:
                        self._musical(album_dir, files)
                    if artwork and self.cfg["artwork"]["mode"] != "none":
                        self._artwork(album_dir, files, match)
                    if lyrics and self.cfg["lyrics"]["enabled"]:
                        self._lyrics(album_dir, files)
                    if self._mb_conclusive:      # MusicBrainz answered: withdraw what it no longer supports
                        if musicbrainz:
                            self.props.sweep(album_dir, "musicbrainz")
                        if artwork and self.cfg["artwork"]["mode"] != "none":
                            self.props.sweep(album_dir, "artwork")
            except (KeyboardInterrupt, SystemExit):
                raise
            except Exception as exc:            # this album's proposals were rolled back; carry on with the next
                failed += 1
                with self.store.tx():
                    self._record_album(album_dir, None, None, None,
                                       f"error during review: {type(exc).__name__}: {exc}", {})
                    self.store.event("recommend", "album failed", run_id=run_id, path=str(album_dir),
                                     error=f"{type(exc).__name__}: {exc}")
                self.log(f"  skipped after an error (see report): {album_dir}: {type(exc).__name__}: {exc}")
            if time.time() - last > 30:
                last = time.time()
                self.log(f"  {n}/{len(albums)} albums ({(time.time() - started) / n:.1f} s per album)")
        with self.store.tx():
            changed = apply_rules(self.store, self.cfg)
            self.store.finish_run(run_id)
        self.log(f"proposals created: {dict(self.props.created)}; eligibility changes: {changed}"
                 + (f"; {failed} albums skipped after errors" if failed else ""))
        return dict(self.props.created)

    # ---- MusicBrainz ----
    def _record_album(self, album_dir, release_id, confidence, method, note, evidence):
        self.store.x("INSERT OR REPLACE INTO albums VALUES (?,?,?,?,?,?,?)",
                     (str(album_dir), release_id, confidence, method, note,
                      json.dumps(evidence, ensure_ascii=False, default=str), now()))

    def _musicbrainz(self, album_dir, files) -> Match | None:
        try:
            match, evidence = self.match_album(files)
        except ProviderError as exc:
            self._record_album(album_dir, None, None, None, f"MusicBrainz unavailable: {exc}", {})
            return None
        self._mb_conclusive = True
        if not match:
            self._record_album(album_dir, None, None, None, "unresolved", evidence)
            return None
        rel = match.release
        self._record_album(album_dir, rel["id"], match.confidence, match.method,
                           "matched", {**match.evidence, "edition": edition(rel)})
        self._propose_release_fields(album_dir, files, match)
        return match

    def match_album(self, files):
        n = len(files)
        evidence = {}
        ids = Counter(f.first("musicbrainz_albumid") for f in files if f.first("musicbrainz_albumid"))
        if ids:
            mbid, count = ids.most_common(1)[0]
            release = self.mb.release(mbid)
            if release:
                m = evaluate(release, files, {})
                if m.ok:
                    m.method = f"existing MusicBrainz album ID on {count}/{n} tracks"
                    m.confidence = (0.98 if count == n else 0.9) - (0.2 if m.suspicious else 0) \
                        - (0.15 if m.quality < 0.7 else 0)
                    m.evidence = {"track_methods": Counter(d["method"] for d in m.details.values()),
                                  "title_agreement": round(m.quality, 3)}
                    return m, evidence
                evidence["existing_id"] = m.problem
            else:
                evidence["existing_id"] = f"album ID {mbid} not found on MusicBrainz"
        artist = Counter(f.first("albumartist") or f.first("artist") for f in files if f.first("albumartist") or f.first("artist"))
        album = Counter(f.first("album") for f in files if f.first("album"))
        if artist and album:
            a, b = artist.most_common(1)[0][0], album.most_common(1)[0][0]
            attempts = [("name search", a, b, False)]
            ca, cb = search_artist(a), search_title(b)
            attempts.append(("cleaned-name search", ca, cb, True))
            notes = []
            for label, qa, qb, loose in attempts:
                best, note = self._search_attempt(files, label, qa, qb, loose)
                if best:
                    if notes:
                        evidence["search"] = "; ".join(notes)
                    return best, evidence
                notes.append(note)
            evidence["search"] = "; ".join(notes)
        else:
            evidence["search"] = "no artist/album tags to search with"
        if self.cfg["musicbrainz"]["acoustid_fallback"] and self.acoustid.available:
            m = self._acoustid(files, evidence)
            if m:
                return m, evidence
        elif not self.acoustid.available:
            evidence["acoustid"] = "not configured (needs fpcalc and an API key)"
        return None, evidence

    def _search_attempt(self, files, label, artist, album, loose):
        n = len(files)
        try:
            results = self.mb.search_releases(artist, album, loose=loose)
        except ProviderError as exc:
            if "HTTP 400" not in str(exc):
                raise
            return None, f"{label} '{artist} - {album}': query rejected by MusicBrainz"
        cands = [r for r in results if int(r.get("track-count") or 0) == n and int(r.get("score") or 0) >= 80]
        evaluated, problems = [], []
        for r in cands[:3]:
            if evaluated and int(r["score"]) < int(cands[0]["score"]) - 5:
                break
            release = self.mb.release(r["id"])
            if release:
                m = evaluate(release, files, {})
                m.score = int(r["score"])
                evaluated.append(m)
                if not m.ok:
                    problems.append(m.problem)
        good = sorted((m for m in evaluated if m.ok), key=lambda m: (m.quality, m.score), reverse=True)
        if not good:
            note = f"{label} '{artist} - {album}': {len(results)} results, {len(cands)} with {n} tracks"
            if problems:
                note += "; " + "; ".join(problems[:2])
            return None, note
        best = good[0]
        rivals = [m for m in good[1:] if abs(m.quality - best.quality) <= 0.02 and best.score - m.score <= 5]
        best.method = f"{label} '{artist} - {album}', score {best.score}"
        confidence = 0.9 * best.score / 100 + (0.05 if best.quality >= 0.9 else 0) \
            - (0.1 if rivals else 0) - (0.2 if best.suspicious else 0)
        if loose:     # a looser search must be backed by the track titles themselves
            strong = best.judged_fraction == 1.0 and best.quality >= 0.95 and not rivals and not best.suspicious
            confidence = 0.9 if strong else min(confidence, 0.8)
        best.confidence = confidence
        best.evidence = {"track_methods": Counter(d["method"] for d in best.details.values()),
                         "title_agreement": round(best.quality, 3),
                         "titles_compared": f"{round(best.judged_fraction * n)}/{n}",
                         "other_editions_equally_likely": [edition(m.release) for m in rivals]}
        return best, ""

    def _acoustid(self, files, evidence):
        hints, votes = {}, Counter()
        for f in files:
            cached = self.store.get_analysis(f.row, "chromaprint", 1)
            if cached is None:
                duration, fp = self.acoustid.fingerprint(f.path)
                cached = {"duration": duration, "fingerprint": fp}
                self.store.put_analysis(f.row, "chromaprint", 1, cached)
            results = self.acoustid.lookup(cached["duration"], cached["fingerprint"])
            recs, rels = set(), set()
            for res in results:
                if res.get("score", 0) < 0.8:
                    continue
                for rec in res.get("recordings") or []:
                    recs.add(rec.get("id"))
                    rels.update(r["id"] for r in rec.get("releases") or [] if r.get("id"))
            hints[f.id] = recs
            votes.update(rels)
        for rel_id, count in votes.most_common(3):
            if count < max(1, len(files) // 2):
                break
            release = self.mb.release(rel_id)
            if not release:
                continue
            m = evaluate(release, files, hints)
            total = sum(len(md.get("tracks") or []) for md in release.get("media", []))
            if m.ok and (total == len(files) or m.recording_fraction == 1.0):
                m.method = f"AcoustID fingerprints ({count}/{len(files)} tracks point to this release)"
                m.confidence = 0.6 + 0.35 * m.recording_fraction - (0.2 if m.suspicious else 0)
                m.evidence = {"track_methods": Counter(d["method"] for d in m.details.values()),
                              "fingerprint_votes": count}
                return m
        evidence["acoustid"] = "no release fitted the fingerprints"
        return None

    def _propose_release_fields(self, album_dir, files, m: Match):
        rel = m.release
        rg = rel.get("release-group") or {}
        multi_disc = len(rel.get("media", [])) > 1
        source = f"MusicBrainz release {rel['id']}"
        reason = m.method
        evidence = {**m.evidence, "edition": edition(rel)}
        album_artist_ids = [c["artist"]["id"] for c in rel.get("artist-credit", []) if c.get("artist")]
        genres = []
        if self.cfg["musicbrainz"]["genre_suggestions"] and rg.get("id"):
            found = sorted(self.mb.release_group_genres(rg["id"]), key=lambda g: -int(g.get("count", 0)))
            if found and int(found[0].get("count", 0)) >= 2:
                top = int(found[0]["count"])
                genres = [g["name"].title() for g in found[:3] if int(g.get("count", 0)) >= max(2, top / 2)]
        for f in files:
            medium, track = m.mapping[f.id]
            rec = track.get("recording") or {}
            values = {
                "title": [track.get("title") or rec.get("title")],
                "artist": [credit(track.get("artist-credit") or rec.get("artist-credit") or rel.get("artist-credit"))],
                "album": [rel.get("title")],
                "albumartist": [credit(rel.get("artist-credit"))],
                "date": [rel.get("date")],
                "originaldate": [rg.get("first-release-date")],
                "tracknumber": [str(track.get("position"))],
                "totaltracks": [str(medium.get("track-count") or len(medium.get("tracks") or []))],
                "musicbrainz_albumid": [rel["id"]],
                "musicbrainz_releasegroupid": [rg.get("id")],
                "musicbrainz_trackid": [rec.get("id")],
                "musicbrainz_releasetrackid": [track.get("id")],
                "musicbrainz_artistid": [c["artist"]["id"] for c in (track.get("artist-credit") or rec.get("artist-credit") or []) if c.get("artist")],
                "musicbrainz_albumartistid": album_artist_ids,
            }
            if multi_disc:
                values["discnumber"] = [str(medium.get("position"))]
                values["totaldiscs"] = [str(len(rel["media"]))]
            detail = m.details.get(f.id, {})
            for name, vals in values.items():
                if not any(vals):
                    continue
                existing = f.existing(name)
                same = same_number if name in tagio.NUMBER_FIELDS else \
                    same_date if name in ("date", "originaldate") else same_text
                category = "musicbrainz"
                if name in ("title", "artist", "album", "albumartist") and existing \
                        and clean(" ".join(existing)) == clean(" ".join(v for v in vals if v)):
                    category = "musicbrainz.style"        # only capitals, punctuation or accents differ
                self.props.add(f, album_dir, target="tag", category=category, field=name,
                               existing=existing, proposed=vals, source=source,
                               confidence=m.confidence, reason=reason,
                               evidence={**evidence, "track_match": detail}, same=same)
            if genres:
                self.props.add(f, album_dir, target="tag", category="musicbrainz.genre", field="genre",
                               existing=f.existing("genre"), proposed=genres,
                               source=f"MusicBrainz release group {rg.get('id')} genres",
                               confidence=m.confidence,
                               reason="community genre votes - a suggestion, review before applying")

    # ---- loudness ----
    def _loudness(self, album_dir, files):
        lc = self.cfg["loudness"]
        tol = lc["album_gain_tolerance_db"]
        results = {}
        for f in files:
            r = self.store.get_analysis(f.row, "loudness", analysis.VERSIONS["loudness"])
            if r and "error" not in r:
                results[f.id] = r
        src = "audio analysis (BS.1770 / EBU R128)"
        for f in files:
            r = results.get(f.id)
            if not r:
                continue
            lufs = r.get("integrated_lufs")
            opus = f.format == "opus"
            if lc["replaygain"] and lufs is not None and (not opus or lc["opus_r128"]):
                if opus:
                    q = max(-32768, min(32767, round((-23.0 - lufs) * 256)))
                    self.props.add(f, album_dir, target="tag", category="loudness.r128", field="r128_track_gain",
                                   existing=f.existing("r128_track_gain"), proposed=[str(q)], source=src,
                                   confidence=1.0, reason=f"integrated loudness {lufs:.2f} LUFS",
                                   same=near(tol * 256))
                else:
                    self.props.add(f, album_dir, target="tag", category="loudness.replaygain",
                                   field="replaygain_track_gain", existing=f.existing("replaygain_track_gain"),
                                   proposed=[f"{-18.0 - lufs:.2f} dB"], source=src, confidence=1.0,
                                   reason=f"integrated loudness {lufs:.2f} LUFS, ReplayGain 2.0 reference -18 LUFS",
                                   same=near(tol))
                    self.props.add(f, album_dir, target="tag", category="loudness.replaygain",
                                   field="replaygain_track_peak", existing=f.existing("replaygain_track_peak"),
                                   proposed=[f"{r['sample_peak']:.6f}"], source=src, confidence=1.0,
                                   reason="sample peak", same=near(0.0005))
            if lc["dr"] and r.get("dr") is not None:
                self.props.add(f, album_dir, target="tag", category="loudness.dr", field="dr",
                               existing=f.existing("dr"), proposed=[str(round(r["dr"]))], source=src,
                               confidence=1.0, reason=f"DR {r['dr']:.2f} (Pleasurize Music Foundation algorithm)",
                               same=near(0.5))
            if lc["lra"] and r.get("lra") is not None:
                self.props.add(f, album_dir, target="tag", category="loudness.lra", field="lra",
                               existing=f.existing("lra"), proposed=[f"{r['lra']:.1f} LU"], source=src,
                               confidence=1.0, reason="EBU Tech 3342 loudness range", same=near(0.05))
            if lc["true_peak"] and r.get("true_peak_db") is not None:
                self.props.add(f, album_dir, target="tag", category="loudness.truepeak", field="truepeak",
                               existing=f.existing("truepeak"), proposed=[f"{r['true_peak_db']:.2f} dBTP"],
                               source=src, confidence=1.0, reason="4x oversampled true peak", same=near(0.01))
        if len(results) != len(files):
            return       # album values need every track measured
        if lc["replaygain"]:
            album_lufs = analysis.album_loudness([results[f.id]["hist"] for f in files])
            if album_lufs is not None:
                peak = max(results[f.id]["sample_peak"] for f in files)
                group = f"album-gain:{album_dir}#run{self.props.run_id}"   # fixed manifest per run
                reason = f"album loudness {album_lufs:.2f} LUFS over {len(files)} tracks (BS.1770 gating across the album)"
                for f in files:
                    if f.format == "opus":
                        if lc["opus_r128"]:
                            q = max(-32768, min(32767, round((-23.0 - album_lufs) * 256)))
                            self.props.add(f, album_dir, target="tag", category="loudness.r128",
                                           field="r128_album_gain", existing=f.existing("r128_album_gain"),
                                           proposed=[str(q)], source=src, confidence=1.0, reason=reason,
                                           group_key=group, same=near(tol * 256))
                        continue
                    self.props.add(f, album_dir, target="tag", category="loudness.replaygain",
                                   field="replaygain_album_gain", existing=f.existing("replaygain_album_gain"),
                                   proposed=[f"{-18.0 - album_lufs:.2f} dB"], source=src, confidence=1.0,
                                   reason=reason, group_key=group, same=near(tol))
                    self.props.add(f, album_dir, target="tag", category="loudness.replaygain",
                                   field="replaygain_album_peak", existing=f.existing("replaygain_album_peak"),
                                   proposed=[f"{peak:.6f}"], source=src, confidence=1.0,
                                   reason="highest sample peak in the album", group_key=group, same=near(0.0005))
                self.props.close_group(group)
        if lc["dr"] and all(results[f.id].get("dr") is not None for f in files):
            value = round(sum(results[f.id]["dr"] for f in files) / len(files))
            group = f"album-dr:{album_dir}#run{self.props.run_id}"
            for f in files:
                self.props.add(f, album_dir, target="tag", category="loudness.dr", field="album_dr",
                               existing=f.existing("album_dr"), proposed=[str(value)], source=src,
                               confidence=1.0, reason=f"average of {len(files)} track DR values",
                               group_key=group, same=near(0.5))
            self.props.close_group(group)

    # ---- musical ----
    def _musical(self, album_dir, files):
        for f in files:
            r = self.store.get_analysis(f.row, "musical", analysis.VERSIONS["musical"])
            if not r or "error" in r:
                continue
            tempo, key = r.get("tempo") or {}, r.get("key") or {}
            if tempo.get("bpm"):
                self.props.add(f, album_dir, target="tag", category="analysis.bpm", field="bpm",
                               existing=f.existing("bpm"), proposed=[str(round(tempo["bpm"]))],
                               source="audio analysis (librosa tempo estimate)", confidence=tempo["confidence"],
                               reason=f"estimated {tempo['bpm']} BPM" + (
                                   "; half/double tempo also plausible" if tempo.get("octave_ambiguous") else ""),
                               evidence=tempo, same=near(0.5))
            if key.get("key"):
                self.props.add(f, album_dir, target="tag", category="analysis.key", field="initialkey",
                               existing=f.existing("initialkey"), proposed=[key["key"]],
                               source="audio analysis (chroma + Krumhansl-Kessler profiles)",
                               confidence=key["confidence"],
                               reason=f"estimated {key['key']} (Camelot {key.get('camelot')}); runner-up {key.get('runner_up')}",
                               evidence=key)

    # ---- artwork ----
    def _artwork(self, album_dir, files, match):
        mode = self.cfg["artwork"]["mode"]
        if match:
            release_id = match.release["id"]
            rg_id = (match.release.get("release-group") or {}).get("id")
            confidence, basis = match.confidence, match.method
        else:
            ids = Counter(f.first("musicbrainz_albumid") for f in files if f.first("musicbrainz_albumid"))
            if not ids:
                return
            release_id, count = ids.most_common(1)[0]
            rg_id = None
            confidence = 0.95 if count == len(files) else 0.8
            basis = f"existing MusicBrainz album ID on {count}/{len(files)} tracks"
        folder = self.store.one("SELECT cover_file FROM folders WHERE album_dir=?", (str(album_dir),))
        need_folder = mode in ("folder", "both") and not (folder and folder["cover_file"])
        need_embed = [f for f in files if mode in ("embed", "both") and not f.row["has_picture"]]
        if not (need_folder or need_embed):
            return
        try:
            data, where = self.cover.front(release_id, rg_id)
        except ProviderError as exc:
            data, where = None, str(exc)
        if not data:
            self.store.x("UPDATE albums SET note = COALESCE(note, '') || ? WHERE album_dir=?",
                         (f"; artwork: {where}", str(album_dir)))
            return
        mime, ext = ("image/png", ".png") if data[:8] == b"\x89PNG\r\n\x1a\n" else ("image/jpeg", ".jpg")
        sha = self.store.put_blob(data, mime)
        display = f"{len(data) // 1024} KB {mime} from {where}"
        if need_folder:
            target = Path(album_dir) / f"cover{ext}"
            self.props.add(None, album_dir, target="file", category="artwork.folder", field=str(target),
                           proposed=[sha], source="Cover Art Archive", confidence=confidence,
                           reason=f"album has no cover image; release identified by {basis}", display=display)
        for f in need_embed:
            self.props.add(f, album_dir, target="picture", category="artwork.embed", field="embedded_cover",
                           proposed=[sha], source="Cover Art Archive", confidence=confidence,
                           reason=f"file has no embedded artwork; release identified by {basis}", display=display)

    # ---- lyrics ----
    def _lyrics(self, album_dir, files):
        for f in files:
            if f.row["lyrics_file"]:
                continue
            artist, title = f.first("artist"), f.first("title")
            if not artist or not title or not f.row["duration"]:
                continue
            try:
                hit, how = self.lrclib.find(artist, title, f.first("album"), f.row["duration"])
            except ProviderError:
                continue
            if not hit or hit.get("instrumental"):
                continue
            synced = hit.get("syncedLyrics")
            text = synced or (hit.get("plainLyrics") if self.cfg["lyrics"]["plain_fallback"] else None)
            if not text:
                continue
            ext = ".lrc" if synced else ".txt"
            sha = self.store.put_blob(text.encode("utf-8"), "text/plain")
            exact = how.startswith("exact")
            first_line = next((ln for ln in text.splitlines() if ln.strip()), "")[:60]
            self.props.add(f, album_dir, target="file", category="lyrics", field=str(f.path.with_suffix(ext)),
                           proposed=[sha], source=f"LRCLIB #{hit.get('id')}",
                           confidence=(0.9 if exact else 0.7) if synced else (0.85 if exact else 0.65),
                           reason=f"{'synced' if synced else 'plain'} lyrics, {how}",
                           display=f"{'synced' if synced else 'plain'} lyrics: {first_line}")
