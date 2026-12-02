<div align="center">

<img src="assets/musicaudit-mark.svg" alt="musicaudit logo" width="104" height="104">

# musicaudit

### Your music library. Audited, understood, and repaired — safely.

A serious, reversible toolkit for FLAC, MP3 and Opus collections.

[![Python 3.11+](https://img.shields.io/badge/Python-3.11%2B-3776AB?logo=python&logoColor=white)](https://www.python.org/)
[![License: MIT](https://img.shields.io/badge/License-MIT-green.svg)](LICENSE)
[![Tests](https://img.shields.io/badge/tests-82%20passing-brightgreen)](tests/)
[![Platforms](https://img.shields.io/badge/platforms-Windows%20%7C%20macOS%20%7C%20Linux-lightgrey)](#install)

**FLAC · MP3 · Opus** &nbsp; | &nbsp; **MusicBrainz · ReplayGain 2.0 · EBU R128**

[Quick start](#quick-start) · [Commands](#commands) · [Safety](#data-protection) · [Limitations](#known-limitations)

</div>

<p align="center">
  <img src="assets/musicaudit-hero.svg" alt="musicaudit — audit your music library and repair metadata safely" width="100%">
</p>

## Your library, under control

musicaudit combines metadata auditing, MusicBrainz matching, cover art, loudness and dynamic-range analysis, BPM and key estimation, and optional lyrics lookup. It is built for large collections — and designed so that automation never means surrendering control.

<p align="center">
  <img src="assets/musicaudit-workflow.svg" alt="Discover, recommend, and apply workflow" width="100%">
</p>

### Three stages. No surprises.

| Stage | What happens | Does it change your music? |
|---|---|:---:|
| **01 · Discover** | Read tags, inspect audio, build an inventory and report | <strong>No — read-only</strong> |
| **02 · Recommend** | Generate evidence-backed proposals for your review | <strong>No — read-only</strong> |
| **03 · Apply** | Write only approved changes, with snapshots and a journal | <strong>Only with explicit write</strong> |

**A proposal is not a write.** Conflicting non-empty values are never silently overwritten. Every write is verified and journalled; restores are designed to return the original metadata exactly.

### Proven on a large collection

Used on a Windows library of approximately **230,000 tracks across 18,500 albums**. In that run, around 70% of albums matched MusicBrainz and approximately 400,000 empty metadata fields were populated without overwriting existing values.

### Feature set

| Area | Capabilities |
|---|---|
| Metadata | MusicBrainz IDs, release dates, album artists, track totals, multi-value and custom tags |
| Audio | ReplayGain 2.0, EBU R128 loudness, true peak, LRA and dynamic range |
| Music | Optional BPM and key estimation |
| Artwork and lyrics | Cover Art Archive; optional LRCLIB |
| Operations | Incremental scans, resumable analysis, CSV review and reports |
| Protection | Read-only discovery, explicit approvals, verified atomic writes, journal and restore |

> [!IMPORTANT]
> **Before the first write:** back up your music, run `selftest` on each music drive, then run `check-fs`. Start with a small write batch and inspect the result.

---

## Install

Python 3.11 or newer on Windows, macOS or Linux (developed for Windows 10/11 with Python 3.13).

```
git clone https://github.com/Echolivity/musicaudit.git
cd musicaudit
py -m pip install -r requirements.txt        # on macOS/Linux: python3 -m pip install -r requirements.txt
py -m pytest tests -q                        # optional: runs the test suite on generated files
```

Then create your configuration and set a contact. MusicBrainz requires every client to identify itself with a
contact URL or e-mail address, and musicaudit refuses online lookups without one:

```
copy musicaudit.example.toml musicaudit.toml   # macOS/Linux: cp musicaudit.example.toml musicaudit.toml
```

In `musicaudit.toml`, set `contact = "..."` under `[providers]` to your e-mail address or a web page of yours
(your MusicBrainz profile URL works). Run every command from the project folder.

Optional: for AcoustID fingerprinting, download `fpcalc.exe` (Chromaprint) into a folder on your PATH and get a
free API key at acoustid.org; put it in the config or set `ACOUSTID_API_KEY`.

### Dependencies and why

| Package | Why | Required |
|---|---|---|
| mutagen | reads and writes FLAC/MP3/Opus tags, including ID3v2.3, APEv2 and embedded pictures | yes |
| numpy, scipy | loudness filters, 4x oversampling for true peak, spectra | yes |
| soundfile | decodes FLAC, MP3 and Opus through libsndfile 1.2 (bundled in the wheel) | yes |
| pyloudnorm | only its BS.1770 K-weighting coefficients; the measuring is done by musicaudit | yes |
| librosa | BPM and key estimation; imported only when you use `--musical` | optional |
| pytest | runs the test suite | tests only |
| fpcalc (external) | Chromaprint fingerprints for AcoustID | optional |

Removed since version 2: `musicbrainzngs` and `pyacoustid` (replaced by small JSON clients so every
response goes through one cache, rate limiter and retry policy).

## Quick start

Back up your music before the first write. From the project folder:

```
# prove the safety mechanisms on this drive with a throwaway album, then the check needed before writing
py -m musicaudit --config musicaudit.toml selftest "D:\Music"
py -m musicaudit --config musicaudit.toml check-fs "D:\Music"

# read-only: read every tag, look up MusicBrainz and the Cover Art Archive, write the report
py -m musicaudit --config musicaudit.toml scan "D:\Music"
py -m musicaudit --config musicaudit.toml recommend "D:\Music"
py -m musicaudit --config musicaudit.toml report --out report

# approve the eligible proposals (they only fill empty fields), preview, then write a small batch first
py -m musicaudit --config musicaudit.toml approve --eligible --category musicbrainz
py -m musicaudit --config musicaudit.toml apply
py -m musicaudit --config musicaudit.toml apply --write --limit 200
py -m musicaudit --config musicaudit.toml apply --write

# every write run prints "Run 7: ... Undo with: restore --run 7 --write"
py -m musicaudit --config musicaudit.toml restore --run 7
py -m musicaudit --config musicaudit.toml restore --run 7 --write
```

`apply` without `--write` only writes `apply_preview.csv`; `restore` without `--write` only previews the undo.
`audit ROOT` runs scan, analyze, recommend and report in one read-only pass. Audio analysis (`analyze`) is optional
and slow on large libraries; it can be stopped and resumed at any point.

**Reviewing.** On a large library the proposal list runs to hundreds of thousands of rows (one per field per file),
so don't review it all by hand. Eligible proposals only ever fill empty fields and can be approved in bulk; review
conflicts and categories such as `musicbrainz.style` or `musicbrainz.genre` with `review export --category ...`.

**Plex.** Plex rescans every album that is written. For a large first write, turn off *Scan my library
automatically* in Plex while `apply --write` runs, then turn it back on and scan once.

`python update_tags.py ...` (the version 2 entry point) still works and accepts every command above, plus the flags
`--audit-only`, `--analyze-audio`, `--export-report`, `--write` and `--restore N`.

## Commands

| Command | What it does |
|---|---|
| `selftest FOLDER [--keep]` | Proves the safety mechanisms on **this** computer and drive with a throwaway album (FLAC, MP3 with ID3v2.3 + ID3v1 + APEv2, Opus) in a temporary sub-folder: filesystem check, scan, analysis, read-only preview, a real crash of a separate process in the middle of an album write followed by recovery, a file held open by another program, a verified write, a real crash in the middle of an album restore followed by recovery to the exact original, an edit by another program between preparation and replace, and tagging plus byte-exact restore of an audio file at a path over 260 characters. Deletes its folder afterwards and saves `selftest-result.txt`. Run it once on every drive that holds music. |
| `check-fs ROOT` | Tests, with temporary files in ROOT: write + flush, atomic replace, replace while a file is open (foobar2000/Plex), timestamp resolution, free space, drive type (local/network), Windows path length. Writes are blocked until this passes, and again after 30 days. |
| `scan ROOT` | Reads every tag (multi-value and custom fields included) and technical info into the database. Re-scans only new or changed files (size + modification time). Marks open proposals for changed files as stale. |
| `analyze [ROOT] [--musical] [--retry-errors]` | Loudness, true peak, LRA, DR, spectral check; BPM/key with `--musical`. Cached per file and algorithm version. Memory per worker is constant regardless of track length. |
| `recommend [ROOT] [--lyrics] [--offline] [--no-...]` | Creates proposals from MusicBrainz (with AcoustID fallback), the analysis, Cover Art Archive and (with `--lyrics`) LRCLIB. |
| `audit ROOT` | scan + analyze + recommend + report in one read-only pass. |
| `review export FILE [--status ...] [--category ...] [--album ...] [--min-confidence X]` | CSV with id, check, decision, status, conflict, category, album, file, field, existing, proposed, source, confidence, reason, group. Cells that a spreadsheet could run as a formula (starting with = + - @, also after leading spaces, or with a tab) are prefixed with an apostrophe. |
| `review import FILE` | Reads only the id, check and decision columns. Rows whose check code does not match are skipped. Value cells are display-only and never imported (spreadsheets reformat dates and numbers); rows whose cells changed are listed. To use another value, reject the row and edit the tag in foobar2000. |
| `approve --eligible [--category C] [--album A] [--min-confidence X]` | Bulk-approves eligible proposals only. |
| `approve --id N ...` / `reject --id N ...` | Individual decisions; this is the only way (besides the CSV) to approve a conflict. |
| `rules` | Re-applies thresholds after you change the config. |
| `apply [--write] [--limit N]` | Preview by default. With `--write`: verified writes with journal and snapshots. `--limit` counts files but never splits an album group. |
| `restore --run N [--write] [--force]` | Exact undo of an apply run (preview by default). |
| `report [ROOT] [--out DIR]` | `summary.json`, `issues.csv` (sorted by severity), `files.csv`, `albums.csv`. |
| `status` | Database location, files, proposals by status, recent runs. |

The database (inventory, caches, proposals and **undo snapshots**) is stored at `%USERPROFILE%\MusicAudit\library.db` by default, deliberately outside AppData: Microsoft Store Python redirects AppData writes into a private folder that is deleted when that Python is uninstalled. Keep it on an internal drive and back it up with your library.

## How proposals work

* Every proposal has a **source**, a **confidence** (0–1), a **reason** and **evidence** (stored as JSON).
* Equal values produce no proposal. A **different non-empty** existing value produces a **conflict**, which is
  never eligible and can only be approved individually (CSV or `approve --id`).
* A category threshold marks proposals **eligible**; eligible proposals are still only written after
  `approve --eligible` or CSV approval.
* Album-level values (album gain/peak, album DR) form a **group**: they are written to all tracks or none, and if any
  track already has a different album value, the whole group is a conflict. A group is a fixed list of tracks made by one
  `recommend` run: if **any** member is rejected, stale, superseded or not yet approved, no track gets the album value.
  To write it, approve every member (or reject them all). See *Data protection* for how writes and restores enforce this.
* MusicBrainz matching is checked track by track: a release whose track titles are mostly different songs
  (25 % or more of the comparable titles) is rejected even if the number of tracks fits. Placeholder titles such as
  `Track 01` or `[untitled]` are ignored in that comparison.
* If the exact name search finds nothing, a second, looser search runs with cleaned names: bracketed extras
  (`(EP)`, `(Limited Edition)`, `[FLAC]`, years) and `CD1`-style suffixes are removed and `VA` becomes `Various Artists`.
  Matches found this way are only eligible when every track title agrees.
* A date is never proposed to replace a more precise version of the same date (`1996-01-01` stays, `1996` is not proposed).
* Differences in capitals, punctuation or accents only (`Bomb The Bass` → `Bomb the Bass`) get the category
  `musicbrainz.style`, so they can be reviewed or rejected as one group.
* Re-running `recommend` withdraws (supersedes) open proposals that the new review no longer makes, for example after a
  match is rejected by stricter rules.
* A rejected proposal is never proposed again with the same value. Re-running `recommend` supersedes open proposals
  whose value changed.
* Every decision is in the `events` table: who (rule, csv:filename, cli), what, when.

### Confidence

| Category | How the confidence is set |
|---|---|
| MusicBrainz, existing album ID | 0.98 (0.90 if only some tracks carry it); −0.2 if a track's position match has a very different title; −0.15 if titles agree poorly |
| MusicBrainz, name search | 0.9 × search score; +0.05 if titles agree ≥ 90 %; −0.1 if another edition fits equally well (listed in the evidence); −0.2 for suspicious position matches |
| MusicBrainz, AcoustID | 0.6 + 0.35 × share of tracks matched by fingerprint |
| Genre | the album match confidence, but the default threshold (1.01) means always review |
| Loudness / DR / LRA / true peak | 1.0 (measurements) |
| BPM | 0.6 × agreement of the tempo in three parts of the track + 0.4 × pulse clarity; × 0.7 if half/double tempo is plausible |
| Key | how far the best key's profile correlation beats the runner-up, scaled by the correlation itself |
| Cover art | the album match confidence (0.95 when based on an existing album ID on every track) |
| Lyrics | synced, exact match on artist/title/album/duration 0.9; search match 0.7; plain lyrics 0.85 / 0.65 |

BPM and key confidences are heuristics, not calibrated probabilities. Treat the default thresholds as a starting point.

## What gets written

| Field | FLAC / Opus (Vorbis comment) | MP3 (ID3v2) |
|---|---|---|
| BPM | BPM | TBPM |
| Key (`A#`, `Dm`, `F#m`) | INITIALKEY | TKEY |
| ReplayGain 2.0 | REPLAYGAIN_TRACK/ALBUM_GAIN/PEAK | TXXX:REPLAYGAIN_* |
| Opus gain (only with `opus_r128 = true`) | R128_TRACK_GAIN, R128_ALBUM_GAIN | – |
| Dynamic range | DYNAMIC RANGE, ALBUM DYNAMIC RANGE | TXXX with the same names |
| Loudness range / true peak | LOUDNESS RANGE, TRUE PEAK | TXXX with the same names |
| MusicBrainz | MUSICBRAINZ_ALBUMID, _RELEASEGROUPID, _TRACKID (recording), _RELEASETRACKID, _ARTISTID, _ALBUMARTISTID | Picard-style TXXX frames + UFID |
| Release fields | TITLE, ARTIST, ALBUM, ALBUMARTIST, DATE (release), ORIGINALDATE (first release), TRACKNUMBER, TOTALTRACKS, DISCNUMBER, TOTALDISCS, GENRE | TIT2, TPE1, TALB, TPE2, TDRC, TDOR, TRCK, TPOS, TCON |
| Cover | `cover.jpg` in the album folder and/or embedded picture | embedded APIC |
| Lyrics | `<track name>.lrc` (synced) or `.txt` next to the track, read by ESLyric and Plex | same |

Only the fields being changed are touched. ID3v2.3 files stay v2.3, an existing ID3v1 tag is kept byte-for-byte,
APEv2 tags on MP3s are read (so existing ReplayGain there is respected) but never written.

## Data protection

* **Read-only by default.** Only `apply --write`, `restore --write` and `check-fs` (temporary test files) write anything.
* **Change detection.** A file is only written if its size and modification time match the last scan *and* every
  affected field still holds the value the proposal was based on. Otherwise the proposal becomes `stale`.
* **Complete snapshots.** Before each write the full original metadata is stored: the exact leading and trailing
  tag bytes for FLAC and MP3, the exact comment packet for Opus. Custom tags, multi-value fields and pictures included.
* **Verified, atomic writes** (copy-and-replace, the only write method; there is no in-place mode and a config asking for one is refused): tags are written to a temporary copy in the same folder; the copy is
  checked (audio region hash identical, requested fields exact, every other field unchanged, picture count) and only
  then swapped in with an atomic replace. Any failure leaves the original untouched.
* **Journal and resume.** Each write is journaled (`pending` → `replacing` → `applied`). After a crash, the next
  `apply` or `restore` resolves interrupted entries by comparing the file's metadata hash with the recorded before/after
  hashes, and removes leftover temporary copies. Files locked by another program are skipped and stay approved for the next run.
* **Edits by other programs always win.** Each file's size, modification time and metadata hash are recorded when it
  is checked and compared again immediately before every replace: writes, album swaps, rollbacks, restores and crash
  recovery. If foobar2000 (or anything else) changed the file in between, the replace is abandoned, your version is kept,
  the proposal becomes `stale`, and an album being written or restored is rolled back as a whole. What remains is the
  microseconds between that final check and the replace itself; a program that is still writing holds the file open,
  which on Windows makes the replace fail safely (the file is retried on the next run) instead of losing data.
* **Album groups are all or nothing.** All files of the album are checked first (one stale file blocks the album);
  then a verified temporary copy of every file is prepared; only then are they swapped in. If a swap fails (for example,
  Plex has a track open), the tracks already swapped are restored from their snapshots in the same run. If the computer
  crashes mid-album, the next `apply` or `restore` rolls the album back. If a rollback itself fails, the album is reported
  as partially written with the exact `restore` command to fix it.
* **Album restores are all or nothing too.** Every track is checked first; if one cannot be restored (edited after the run,
  missing, changed by a later run), none is, and the report says why. Restored copies of all tracks are prepared before any
  is swapped in; if a swap fails, the tracks already restored are put back as they were. If the computer crashes in the
  middle, the next `apply` or `restore` finishes the restore, because the original metadata is in the snapshots.
* **Exact restore.** Byte-identical for FLAC and MP3; identical at the comment level for Opus (vendor string, every field
  in order, pictures, preserved padding data). Restore refuses files whose tags were edited after the run (`--force`
  overrides), files whose audio differs, and files changed by a later run until that run is restored first.
  Created files (covers, lyrics) are removed only if they are unchanged.
* **Database versioning.** The database records its schema version. Opening an older database first copies it to
  `library.v<N>-backup.db`, then applies each migration in its own transaction; a database written by a newer musicaudit
  is refused without being touched.
* **API hygiene.** Per-host rate limits (MusicBrainz 1/s), exponential back-off with `Retry-After`, a local response
  cache (90 days, "not found" for 14), and API keys excluded from cache keys.

## Upgrading from update_tags.py version 2

| Version 2 | Version 3 |
|---|---|
| `update_tags.py LIB` previewed, `--write` wrote immediately | `update_tags.py LIB` is a read-only audit; `--write` writes **approved** proposals only |
| `--overwrite` replaced existing values in bulk | Removed. Conflicts are approved one by one (CSV or `approve --id`) |
| Album gain/DR could overwrite existing album values on other tracks | Fixed: album values are a group; existing differing values make the group a conflict |
| Album gain approximated from track loudness | Exact BS.1770 gating across the album (block histograms); values can differ from v2 by up to ~0.1 dB |
| Genre written automatically from user tags | Proposed from MusicBrainz genres as a suggestion; never eligible by default |
| Lyrics looked up on every run | `recommend --lyrics`; results cached |
| `--check-lossy` | Spectral check runs during `analyze` for FLAC; findings appear in the report only, never in tags |
| Cover fallback could download the original upload | Thumbnails only (1200/500 px), capped at 3 MB |
| `tag_backup_*.jsonl` undo files | Restore those with `python legacy/update_tags_v2.py --restore FILE` |
| Tag names | Unchanged; new: MUSICBRAINZ_RELEASEGROUPID, MUSICBRAINZ_ARTISTID |
| musicbrainzngs, pyacoustid | No longer needed |

## Performance

Measured with `bench.py` on generated files in the build environment (2-core Linux VM, local storage):

| Measurement | Result |
|---|---|
| Loudness + DR + true peak + LRA + spectral check | 0.61 s per minute of audio per CPU core (CD-quality FLAC) |
| BPM + key (`--musical`) | about 2.1 s per track per core (analyses the middle 4 minutes) |
| Peak memory per analysis worker | ~330 MB for 24-bit/96 kHz, identical for 10- and 20-minute files (~100 MB of that is Python and libraries) |
| Scan, small files on fast storage | ~10,000 files/s first scan, ~65,000 files/s unchanged rescan |

Estimates for 300,000 tracks averaging 4.5 minutes on a modern 8-core PC (7 workers). On an older CPU such as an i7-2600K (4 cores / 8 threads, no AVX2) expect roughly **2–3 times longer**: about 3–4 hours per 10,000 tracks for the core analysis. Run `bench.py` on your PC for real numbers:

* **Full first analysis: roughly 30–35 hours**, one time; later runs only analyse new or changed files.
  `analyze ROOT` can be pointed at one folder at a time and can be stopped and resumed at any point.
* BPM/key: roughly another 25 hours if enabled for everything.
* First scan: dominated by disk speed; expect tens of minutes on an SSD and a few hours on a hard drive.
  Rescans of an unchanged library take minutes.
* First scan in practice: about 30 files per second from a USB hard drive (~30 minutes for 54,000 files).
* MusicBrainz: 1 request per second, about 2–4 requests per album: ~8–10 hours for 10,000 albums the first time; cached afterwards.
  MusicBrainz sometimes answers 503 (overloaded); those albums are retried on the next `recommend` run.
* Lyrics: 1–2 requests per track at 2/s: tens of hours for a full library the first time; run it per folder.

## Known limitations

* **Run `selftest` on each music drive** before approving anything: it exercises atomic replace, open-file locking,
  a real crash with recovery, restore and long paths on your actual hardware.
* MusicBrainz and the Cover Art Archive have been used live on a large library. AcoustID and LRCLIB are covered by
  tests against simulated responses but have seen less real-world use: check their proposals before approving.
* Not implemented yet: duplicates, album consistency/completeness, integrity/clipping/silence checks,
  credits/label/catalogue/barcode/release type, Discogs, an HTML dashboard.
* Files that could not be read are re-read on every `scan`, so after updating musicaudit, re-run `scan` on a drive to
  pick up files an older version could not read.
* Each folder is treated as one album (CD1/Disc 2 sub-folders are merged). Folders mixing several releases will not match.
* Opus restore is exact at the comment level, not byte level. Chained Ogg files (multiple streams) are not supported for writing.
* ID3v2.3 cannot store multiple values; they are joined with `id3_v23_separator`.
* BPM/key confidences are uncalibrated heuristics; the spectral check was tuned on synthetic files and is reported
  as an observation with a confidence, never as a verdict. Some genuine recordings have little high-frequency content.
* Album gain uses per-track gating blocks (the libebur128/rsgain method); tools that measure the album as one
  concatenated file can differ by a few hundredths of a dB.
* Only FLAC, MP3 and Opus are scanned (no WAV, AIFF, M4A, DSF/DFF).
* `copy-replace` reads and writes each modified file once more; on Windows the file's creation date becomes the write time.
* Cover images and lyric texts proposed but not yet applied are stored in the database.

## Tests

```
py -m pytest tests -q
py bench.py C:\Temp\musicaudit-bench
```

82 tests, all on generated files (worker processes start the Windows way, `spawn`, on every OS): tag fidelity for FLAC/MP3/Opus (multi-value, Unicode, custom tags, ID3v2.3,
ID3v1, APEv2), interrupted and refused writes, locked files, audio-change refusal, snapshot/restore exactness,
crash recovery between swap and journal, album groups (failed swap, failed verification, stale member, rejected member, `--limit`, a real process crash mid-album), all-or-nothing album restore (blocked track, failed swap, a real crash mid-restore), concurrent edits by another program during single writes, album swaps, rollbacks, restores and album restores, database migration and refusal of newer databases, CSV formula neutralising and check codes, the selftest itself, stale-file detection, conflict and group rules, CSV review, provider retry /
`Retry-After` / rate limit / cache / outage, measurement accuracy against independent references, the non-Latin title
regression, and the legacy wrapper.
