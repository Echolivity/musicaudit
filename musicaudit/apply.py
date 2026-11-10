"""APPLY and RESTORE: write approved proposals with a journal; undo a run exactly.

Work is done in units. A unit is one file, or - when album-level values are involved
(album gain/peak, album DR) - every file connected through those album groups.

Single file, `apply --write`:
  1. the file must still have the size and modification time recorded by the last scan,
     and every field must still hold the value the proposal was based on (else: stale)
  2. snapshot the complete original metadata and hash the audio region (journal: pending)
  3. write tags into a temporary copy, verify it (journal: replacing), swap it in
  4. mark the snapshot applied and the proposals applied (one transaction)

Album group (all or nothing):
  1. check every file of the unit; if any is stale, nothing in the unit is written
  2. prepare and verify a temporary copy of every file (journal: preparing)
  3. swap them in one after another (journal: swapping)
  4. if any swap fails, files already swapped are restored from their snapshots
A crash at any point is resolved by `reconcile()` at the start of the next apply/restore:
interrupted single writes are classified; interrupted album groups are rolled back.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import zlib
from collections import Counter, defaultdict
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path

from . import safety, tagio
from .safety import ConcurrentChange, FileInUse, WriteError
from .scan import read_one
from .store import now

CRASH_HOOK = "MUSICAUDIT_TEST_CRASH"     # used only by tests and `selftest`


_TEMP_NAME = re.compile(r"^~ma[0-9a-f]{8}\.(flac|mp3|opus)$", re.I)


def _sweep_temps(folders):
    for folder in folders:
        try:
            for p in folder.iterdir():
                if _TEMP_NAME.match(p.name):
                    p.unlink(missing_ok=True)
        except OSError:
            pass


def _vals(text):
    return [tagio.nfc(v) for v in json.loads(text or "[]")]


@dataclass
class Checked:
    props: list
    path: Path
    fmt: str
    view: object
    ops: dict
    pictures: list
    size: int
    mtime_ns: int


class Applier:
    def __init__(self, store, cfg, log=print):
        self.store, self.cfg, self.log = store, cfg, log
        w = cfg["write"]
        self.verify_audio, self.sep = w["verify_audio"], w["id3_v23_separator"]
        self.convert_old_id3 = w["convert_old_id3"]

    # ------------------------------------------------------------------
    # crash recovery
    # ------------------------------------------------------------------
    def reconcile(self) -> int:
        fixed = 0
        for txn in self.store.q("SELECT * FROM group_txns WHERE state IN ('preparing','swapping')"):
            fixed += 1
            rows = self.store.q("SELECT * FROM snapshots WHERE group_txn=?", (txn["id"],))
            for s in rows:
                if s["temp_path"]:
                    Path(s["temp_path"]).unlink(missing_ok=True)
            if txn["state"] == "preparing":
                self._close_txn(txn, rows, swapped=[], note="interrupted before any file was replaced")
                continue
            swapped, unknown, idents = [], [], {}
            for s in rows:
                path = Path(s["path"])
                ident = safety.identity(path, s["format"]) if path.exists() else None
                current = ident[2] if ident else None
                if current == s["post_meta_hash"]:
                    swapped.append(s)
                    idents[s["id"]] = ident
                elif current != s["pre_meta_hash"]:
                    unknown.append(s)
            if len(swapped) == len(rows):
                self._finish_unit(txn["run_id"], txn["id"], [(s, Path(s["path"])) for s in swapped])
                self.store.event("apply", "reconciled interrupted album group: all files were written",
                                 run_id=txn["run_id"], path=txn["album_dir"])
            else:
                self._close_txn(txn, rows, swapped=swapped, unknown=unknown, identities=idents,
                                note="interrupted while replacing files: rolled back")
        for txn in self.store.q("SELECT * FROM group_txns WHERE state='restoring'"):
            fixed += 1
            rows = self.store.q("SELECT * FROM snapshots WHERE group_txn=? AND state='applied'", (txn["id"],))
            _sweep_temps({Path(r["path"]).parent for r in rows})
            stuck = []
            for s in rows:
                path = Path(s["path"])
                try:
                    ident = safety.identity(path, s["format"])
                    current = ident[2]
                    if current == s["post_meta_hash"]:
                        with self.store.tx():
                            self._restore_snapshot(s, expected_identity=ident)
                    elif current != s["pre_meta_hash"]:
                        raise WriteError("tags changed since the interrupted restore")
                    self._mark_restored(s, path)
                except Exception as exc:
                    stuck.append(f"{path.name}: {exc}")
            with self.store.tx():
                self.store.x("UPDATE group_txns SET state=?, updated_at=? WHERE id=?",
                             ("restoring" if stuck else "restored", now(), txn["id"]))
                self.store.event("restore", "completed interrupted album restore" if not stuck else
                                 "interrupted album restore still incomplete", path=txn["album_dir"], problems=stuck)
            if stuck:
                self.log(f"  WARNING: album {txn['album_dir']} is only partly restored: {stuck}")
        for s in self.store.q("SELECT * FROM snapshots WHERE state IN ('pending','replacing') AND group_txn IS NULL"):
            path = Path(s["path"])
            if s["temp_path"]:
                Path(s["temp_path"]).unlink(missing_ok=True)      # our own temporary copy
            state = "failed"
            if s["state"] == "replacing" and path.exists():
                current = safety.meta_hash(path, s["format"])
                if s["post_meta_hash"] and current == s["post_meta_hash"]:
                    state = "applied"
                elif current == s["pre_meta_hash"]:
                    state = "failed"
                else:
                    state = "unknown"
            with self.store.tx():
                self.store.x("UPDATE snapshots SET state=?, updated_at=?, error=COALESCE(error, ?) WHERE id=?",
                             (state, now(), "interrupted run", s["id"]))
                if state == "applied":
                    self._mark_applied(s["run_id"], json.loads(s["proposal_ids"]), path)
                self.store.event("apply", f"reconciled interrupted write as {state}", run_id=s["run_id"], path=str(path))
            fixed += 1
        for c in self.store.q("SELECT * FROM created_files WHERE state='pending'"):
            path = Path(c["path"])
            ok = path.exists() and hashlib.sha256(path.read_bytes()).hexdigest() == c["sha256"]
            with self.store.tx():
                self.store.x("UPDATE created_files SET state=? WHERE id=?", ("created" if ok else "failed", c["id"]))
                if ok:
                    self._mark_applied(c["run_id"], [c["proposal_id"]], path)
                elif path.exists():
                    self.store.event("apply", "partial file left by an interrupted run - please check it",
                                     run_id=c["run_id"], path=str(path))
            fixed += 1
        return fixed

    def _close_txn(self, txn, rows, swapped, note, unknown=(), identities=None):
        """Roll back the swapped members of an album group and close the transaction.
        `identities` (snapshot id -> file identity right after our swap) guards each rollback: a file another
        program changed in the meantime is not overwritten; it is reported instead."""
        failed_rollback = []
        for s in swapped:
            try:
                self._restore_snapshot(s, expected_identity=(identities or {}).get(s["id"]))
            except Exception as exc:
                failed_rollback.append((s, exc))
        bad = {s["id"] for s, _ in failed_rollback} | {s["id"] for s in unknown}
        with self.store.tx():
            for s in rows:
                if s["id"] in bad:
                    state = "applied" if any(s["id"] == f["id"] for f, _ in failed_rollback) else "unknown"
                else:
                    state = "rolled_back" if any(s["id"] == w["id"] for w in swapped) else "failed"
                self.store.x("UPDATE snapshots SET state=?, temp_path=NULL, updated_at=?, error=COALESCE(error, ?) WHERE id=?",
                             (state, now(), note, s["id"]))
                if state == "applied":
                    self._mark_applied(s["run_id"], json.loads(s["proposal_ids"]), Path(s["path"]))
            final = "partial" if bad else "rolled_back"
            self.store.x("UPDATE group_txns SET state=?, error=?, updated_at=? WHERE id=?",
                         (final, note if not bad else f"{note}; {len(bad)} file(s) could not be rolled back",
                          now(), txn["id"]))
            self.store.event("apply", f"album group {final}", run_id=txn["run_id"], path=txn["album_dir"],
                             note=note, not_rolled_back=[str(s["path"]) for s, _ in failed_rollback])
        if bad:
            self.log(f"  WARNING: album {txn['album_dir']} is partially written; "
                     f"undo with: restore --run {txn['run_id']} --write")

    def _refresh_file_row(self, file_id, path):
        st = path.stat()
        fresh = read_one(str(path))
        self.store.x("UPDATE files SET size=?, mtime_ns=?, fields=?, has_picture=?, scanned_at=? WHERE id=?",
                     (st.st_size, st.st_mtime_ns, json.dumps(fresh.get("fields") or {}, ensure_ascii=False),
                      int(bool(fresh.get("has_picture"))), now(), file_id))

    def _prepare_from(self, s, raw_snapshot, expected_meta) -> Path:
        """A verified temporary copy of the file carrying the metadata in `raw_snapshot`."""
        path, fmt = Path(s["path"]), s["format"]
        tmp = safety.temp_path_for(path)
        try:
            safety.build_restored(path, fmt, raw_snapshot, tmp)
            if safety.audio_hash(tmp, fmt) != s["audio_hash"] or safety.meta_hash(tmp, fmt) != expected_meta:
                raise WriteError("restored copy did not verify")
            return tmp
        except BaseException:
            tmp.unlink(missing_ok=True)
            raise

    def _restore_snapshot(self, s, expected_identity=None):
        """Put the snapshot's original metadata back into one file (verified, atomic, change-guarded)."""
        path = Path(s["path"])
        tmp = self._prepare_from(s, zlib.decompress(s["raw"]), s["pre_meta_hash"])
        try:
            safety.swap_in(tmp, path, expected_identity=expected_identity, fmt=s["format"])
        finally:
            tmp.unlink(missing_ok=True)
        self._refresh_file_row(s["file_id"], path)

    def _mark_applied(self, run_id, proposal_ids, path):
        for pid in proposal_ids:
            self.store.x("UPDATE proposals SET status='applied', applied_run=?, decided_at=? WHERE id=?",
                         (run_id, now(), pid))
            self.store.event("apply", "applied", proposal_id=pid, run_id=run_id, path=str(path))

    # ------------------------------------------------------------------
    # preflight and planning
    # ------------------------------------------------------------------
    def preflight_problems(self, roots) -> list[str]:
        if not self.cfg["write"]["require_fs_check"]:
            return []
        problems = []
        max_age = timedelta(days=self.cfg["write"]["fs_check_max_age_days"])
        for root in roots:
            row = self.store.one("SELECT * FROM fs_checks WHERE root=?", (root,))
            if not row:
                problems.append(f"no filesystem check for {root}: run `check-fs \"{root}\"` first")
            elif not row["ok"]:
                problems.append(f"the last filesystem check for {root} failed: see `check-fs` output")
            elif datetime.now(timezone.utc) - datetime.fromisoformat(row["at"]) > max_age:
                problems.append(f"the filesystem check for {root} is older than {max_age.days} days: run `check-fs` again")
        return problems

    def plan(self):
        """(units, files_to_create, held). A unit is a list of per-file proposal lists."""
        approved = self.store.q("""SELECT p.*, f.path, f.root, f.format, f.size, f.mtime_ns FROM proposals p
                                   LEFT JOIN files f ON f.id = p.file_id WHERE p.status='approved'
                                   ORDER BY p.album_dir, f.path, p.id""")
        # the manifest is every proposal ever created for the group: one rejected, stale, superseded or
        # unapproved member holds back the album values of every track
        incomplete = {g["group_key"] for g in self.store.q(
            """SELECT group_key FROM proposals WHERE group_key IS NOT NULL
               GROUP BY group_key HAVING SUM(status='approved') < COUNT(*)""")}
        by_file, creations, held = defaultdict(list), [], []
        for p in approved:
            if p["group_key"] in incomplete:
                held.append(p)
            elif p["target"] == "file":
                creations.append(p)
            else:
                by_file[p["file_id"]].append(p)
        # union-find: files sharing an album group form one unit
        parent = {fid: fid for fid in by_file}

        def find(x):
            while parent[x] != x:
                parent[x] = parent[parent[x]]
                x = parent[x]
            return x
        first_of_group = {}
        for fid, props in by_file.items():
            for p in props:
                if p["group_key"]:
                    if p["group_key"] in first_of_group:
                        parent[find(fid)] = find(first_of_group[p["group_key"]])
                    else:
                        first_of_group[p["group_key"]] = fid
        units = defaultdict(list)
        for fid in by_file:
            units[find(fid)].append(by_file[fid])
        return list(units.values()), creations, held

    # ------------------------------------------------------------------
    # apply
    # ------------------------------------------------------------------
    def run(self, write=False, limit=None) -> dict:
        if write:
            fixed = self.reconcile()
            if fixed:
                self.log(f"resolved {fixed} entries left by an interrupted run")
        units, creations, held = self.plan()
        if limit:                                   # whole units only: an album group is never split
            chosen, count = [], 0
            for unit in units:
                if count >= limit:
                    break
                chosen.append(unit)
                count += len(unit)
            units = chosen
        files = [props for unit in units for props in unit]
        summary = Counter(written=0, stale=0, in_use=0, failed=0, groups_rolled_back=0)
        summary.update(files=len(files), fields=sum(len(p) for p in files), new_files=len(creations),
                       held_back_incomplete_group=len(held), album_groups=sum(1 for u in units if len(u) > 1))
        preview = []
        for p in held:
            preview.append((p["path"] or p["field"], p["field"], "", "", "held: not every track of its album group is approved (rejected, stale or pending members block the album)"))
        if not write:
            for unit in units:
                note = f"would write (album group of {len(unit)} files: all or none)" if len(unit) > 1 else "would write"
                for props in unit:
                    for p in props:
                        preview.append((p["path"], p["field"], " | ".join(_vals(p["existing"])), p["display"], note))
            for p in creations:
                preview.append((p["field"], "new file", "", p["display"], "would create"))
            return {**summary, "preview": preview}
        roots = sorted({p["root"] for props in files for p in props if p["root"]} |
                       {self._root_for(p) for p in creations} - {None})
        problems = self.preflight_problems(roots)
        if problems:
            raise WriteError("writes are blocked:\n  " + "\n  ".join(problems))
        run_id = self.store.start_run("apply", {"method": "copy-replace"})
        try:
            for unit in units:
                is_group = len(unit) > 1 or any(p["group_key"] for p in unit[0])
                summary.update(self._apply_unit(run_id, unit) if is_group else
                               Counter({self._apply_file(run_id, unit[0]): 1}))
            for p in creations:
                summary[self._create_file(run_id, p)] += 1
        finally:
            self.store.finish_run(run_id)
        return {**summary, "run_id": run_id, "preview": preview}

    def _root_for(self, p):
        row = self.store.one("SELECT root FROM files WHERE album_dir=? LIMIT 1", (p["album_dir"],))
        return row["root"] if row else None

    def _stale(self, props, run_id, reason):
        with self.store.tx():
            for p in props:
                self.store.x("UPDATE proposals SET status='stale', decided_by='apply', decided_at=? WHERE id=?",
                             (now(), p["id"]))
                self.store.event("apply", "stale", proposal_id=p["id"], run_id=run_id, reason=reason)
        return "stale"

    def _check(self, props):
        """Checked or a reason string why the file must not be written."""
        first = props[0]
        path, fmt = Path(first["path"]), first["format"]
        try:
            st = path.stat()
        except FileNotFoundError:
            return "file no longer exists"
        if st.st_size != first["size"] or st.st_mtime_ns != first["mtime_ns"]:
            return "file changed since the last scan - run scan again"
        view = tagio.read_tags(path)
        if view.tag_version in tagio.OLD_ID3 and not self.convert_old_id3:
            return f"{view.tag_version} tag: writing would convert it (write.convert_old_id3 is off)"
        ops, pictures = {}, []
        for p in props:
            if p["target"] == "picture":
                if view.pictures:
                    return "file already has embedded artwork"
                mime, data = self.store.get_blob(_vals(p["proposed"])[0])
                pictures.append((data, mime))
                continue
            current = [tagio.nfc(v) for v in tagio.existing_values(view, p["field"])]
            if current != _vals(p["existing"]):
                return f"{p['field']} changed since the proposal was made"
            ops[p["field"]] = _vals(p["proposed"])
        return Checked(props, path, fmt, view, ops, pictures, st.st_size, st.st_mtime_ns)

    def _mutate_and_check(self, c: Checked):
        def mutate(target):
            tagio.write_tags(target, c.fmt, c.ops, c.pictures, id3_v23_separator=self.sep,
                             convert_old_id3=self.convert_old_id3)

        def check(target):
            return tagio.verify_write(c.view, tagio.read_tags(target), c.ops, len(c.pictures), self.sep)
        return mutate, check

    def _snapshot_row(self, run_id, c: Checked, group_txn=None):
        audio = safety.audio_hash(c.path, c.fmt)
        snapshot = safety.meta_snapshot(c.path, c.fmt)
        pre_hash = safety.meta_hash(c.path, c.fmt)
        with self.store.tx():
            sid = self.store.x(
                """INSERT INTO snapshots (run_id, file_id, path, format, state, pre_size, pre_mtime_ns, pre_meta_hash,
                   audio_hash, raw, proposal_ids, updated_at, group_txn) VALUES (?,?,?,?, 'pending', ?,?,?,?,?,?,?,?)""",
                (run_id, c.props[0]["file_id"], str(c.path), c.fmt, c.size, c.mtime_ns, pre_hash, audio,
                 zlib.compress(snapshot), json.dumps([p["id"] for p in c.props]), now(), group_txn)).lastrowid
        return sid, audio, pre_hash

    def _apply_file(self, run_id, props) -> str:
        c = self._check(props)
        if isinstance(c, str):
            return self._stale(props, run_id, c)
        sid, audio, pre_hash = self._snapshot_row(run_id, c)
        mutate, check = self._mutate_and_check(c)

        def before_swap(tmp, new_hash):
            with self.store.tx():
                self.store.x("UPDATE snapshots SET state='replacing', temp_path=?, post_meta_hash=?, updated_at=? WHERE id=?",
                             (str(tmp) if tmp else None, new_hash, now(), sid))
        try:
            new_hash = safety.safe_modify(c.path, c.fmt, mutate, check,
                                          verify_audio=self.verify_audio, expected_audio=audio,
                                          before_swap=before_swap,
                                          expected_identity=(c.size, c.mtime_ns, pre_hash))
        except ConcurrentChange as exc:
            with self.store.tx():
                self.store.x("UPDATE snapshots SET state='failed', error=?, updated_at=? WHERE id=?",
                             (f"ConcurrentChange: {exc}", now(), sid))
            self.log(f"  kept your edit, wrote nothing: {exc}")
            return self._stale(props, run_id, "changed by another program while being written")
        except Exception as exc:
            kind = "in_use" if isinstance(exc, FileInUse) else "failed"
            with self.store.tx():
                self.store.x("UPDATE snapshots SET state='failed', error=?, updated_at=? WHERE id=?",
                             (f"{type(exc).__name__}: {exc}", now(), sid))
                for p in props:
                    self.store.event("apply", "deferred: file in use" if kind == "in_use" else "write failed",
                                     proposal_id=p["id"], run_id=run_id, path=str(c.path), error=str(exc))
            self.log(f"  {'skipped (in use)' if kind == 'in_use' else 'FAILED'}: {c.path.name}: {exc}")
            return kind
        snap = self.store.one("SELECT * FROM snapshots WHERE id=?", (sid,))
        with self.store.tx():
            self.store.x("UPDATE snapshots SET post_meta_hash=? WHERE id=?", (new_hash, sid))
            self._finish_files(run_id, [(snap, c.path)])
        return "written"

    def _apply_unit(self, run_id, unit) -> Counter:
        """All files of an album group, or none."""
        album = unit[0][0]["album_dir"]
        checked = []
        for props in unit:
            c = self._check(props)
            if isinstance(c, str):
                self._stale(props, run_id, c)
                with self.store.tx():
                    self.store.event("apply", "album group not written: a member is stale", run_id=run_id,
                                     path=album, file=props[0]["path"], reason=c)
                self.log(f"  album not written (all or none): {Path(props[0]['path']).name}: {c}")
                return Counter(stale=len(unit))
            checked.append(c)
        with self.store.tx():
            txn = self.store.x("INSERT INTO group_txns (run_id, album_dir, state, updated_at) VALUES (?,?, 'preparing', ?)",
                               (run_id, album, now())).lastrowid
        prepared = []                                   # (checked, snapshot id, temp path, identity before)
        try:
            for c in checked:
                sid, audio, pre_hash = self._snapshot_row(run_id, c, group_txn=txn)
                mutate, check = self._mutate_and_check(c)
                tmp, new_hash = safety.prepare_copy(c.path, c.fmt, mutate, check,
                                                    verify_audio=self.verify_audio, expected_audio=audio)
                prepared.append((c, sid, tmp, (c.size, c.mtime_ns, pre_hash)))
                with self.store.tx():
                    self.store.x("UPDATE snapshots SET temp_path=?, post_meta_hash=?, updated_at=? WHERE id=?",
                                 (str(tmp), new_hash, now(), sid))
        except Exception as exc:
            for _, _, tmp, _ in prepared:
                tmp.unlink(missing_ok=True)
            rows = self.store.q("SELECT * FROM snapshots WHERE group_txn=?", (txn,))
            self._close_txn(self.store.one("SELECT * FROM group_txns WHERE id=?", (txn,)), rows, swapped=[],
                            note=f"preparing failed, nothing written: {type(exc).__name__}: {exc}")
            self.log(f"  album not written (all or none): {exc}")
            return Counter(failed=len(unit), groups_rolled_back=1)
        with self.store.tx():
            for _, sid, _, _ in prepared:
                self.store.x("UPDATE snapshots SET state='replacing', updated_at=? WHERE id=?", (now(), sid))
            self.store.x("UPDATE group_txns SET state='swapping', updated_at=? WHERE id=?", (now(), txn))
        swapped, idents, current = [], {}, None
        try:
            for i, (c, sid, tmp, before) in enumerate(prepared):
                current = c
                safety.swap_in(tmp, c.path, expected_identity=before, fmt=c.fmt)
                swapped.append(sid)
                idents[sid] = safety.identity(c.path, c.fmt)     # guards a possible rollback of this file
                if os.environ.get(CRASH_HOOK) == "group-after-first-swap" and i == 0 and len(prepared) > 1:
                    os._exit(3)                         # simulated power cut (tests / selftest only)
        except Exception as exc:
            for _, _, tmp, _ in prepared:
                tmp.unlink(missing_ok=True)
            rows = self.store.q("SELECT * FROM snapshots WHERE group_txn=?", (txn,))
            self._close_txn(self.store.one("SELECT * FROM group_txns WHERE id=?", (txn,)), rows,
                            swapped=[r for r in rows if r["id"] in swapped], identities=idents,
                            note=f"replacing failed, album rolled back: {type(exc).__name__}: {exc}")
            if isinstance(exc, ConcurrentChange):
                self._stale(current.props, run_id, "changed by another program while the album was written")
                self.log(f"  kept your edit, album rolled back (all or none): {exc}")
                return Counter(stale=len(unit), groups_rolled_back=1)
            self.log(f"  album rolled back (all or none): {exc}")
            return Counter(in_use=len(unit) if isinstance(exc, FileInUse) else 0,
                           failed=0 if isinstance(exc, FileInUse) else len(unit), groups_rolled_back=1)
        finally:
            for _, _, tmp, _ in prepared:
                tmp.unlink(missing_ok=True)
        rows = {r["id"]: r for r in self.store.q("SELECT * FROM snapshots WHERE group_txn=?", (txn,))}
        self._finish_unit(run_id, txn, [(rows[sid], c.path) for c, sid, _, _ in prepared])
        return Counter(written=len(unit))

    def _finish_unit(self, run_id, txn, rows_and_paths):
        with self.store.tx():
            self._finish_files(run_id, rows_and_paths)
            self.store.x("UPDATE group_txns SET state='done', updated_at=? WHERE id=?", (now(), txn))

    def _finish_files(self, run_id, rows_and_paths):
        for s, path in rows_and_paths:
            st = path.stat()
            fresh = read_one(str(path))
            self.store.x("""UPDATE snapshots SET state='applied', post_size=?, post_mtime_ns=?, temp_path=NULL,
                            updated_at=? WHERE id=?""", (st.st_size, st.st_mtime_ns, now(), s["id"]))
            self.store.x("UPDATE files SET size=?, mtime_ns=?, fields=?, has_picture=?, scanned_at=? WHERE id=?",
                         (st.st_size, st.st_mtime_ns, json.dumps(fresh.get("fields") or {}, ensure_ascii=False),
                          int(bool(fresh.get("has_picture"))), now(), s["file_id"]))
            self._mark_applied(run_id, json.loads(s["proposal_ids"]), path)

    def _create_file(self, run_id, p) -> str:
        path = Path(p["field"])
        if path.exists():
            return self._stale([p], run_id, "a file with this name already exists")
        mime, data = self.store.get_blob(_vals(p["proposed"])[0])
        sha = hashlib.sha256(data).hexdigest()
        with self.store.tx():
            cid = self.store.x("INSERT INTO created_files (run_id, proposal_id, path, sha256, state) VALUES (?,?,?,?, 'pending')",
                               (run_id, p["id"], str(path), sha)).lastrowid
        try:
            safety.create_new_file(path, data)
        except OSError as exc:
            with self.store.tx():
                self.store.x("UPDATE created_files SET state='failed' WHERE id=?", (cid,))
                self.store.event("apply", "create failed", proposal_id=p["id"], run_id=run_id, path=str(path), error=str(exc))
            return "failed"
        with self.store.tx():
            self.store.x("UPDATE created_files SET state='created' WHERE id=?", (cid,))
            self._mark_applied(run_id, [p["id"]], path)
            if p["category"] == "artwork.folder":
                self.store.x("INSERT OR REPLACE INTO folders VALUES (?,?)", (p["album_dir"], path.name))
        return "written"

    # ------------------------------------------------------------------
    # restore
    # ------------------------------------------------------------------
    def restore(self, run_id, write=False, force=False) -> dict:
        if write:
            self.reconcile()
        result = {"restored": 0, "skipped": 0, "removed_files": 0, "preview": []}
        groups = defaultdict(list)
        for s in self.store.q("SELECT * FROM snapshots WHERE run_id=? AND state='applied' ORDER BY id DESC", (run_id,)):
            if s["group_txn"]:
                groups[s["group_txn"]].append(s)
            else:
                self._restore_one(s, run_id, write, force, result)
        for txn, members in groups.items():
            self._restore_group(txn, members, run_id, write, force, result)
        for c in self.store.q("SELECT * FROM created_files WHERE run_id=? AND state='created'", (run_id,)):
            path = Path(c["path"])
            if not path.exists():
                continue
            if hashlib.sha256(path.read_bytes()).hexdigest() != c["sha256"] and not force:
                result["preview"].append((str(path), "skip: file was changed after it was created"))
                continue
            if not write:
                result["preview"].append((str(path), "would remove file created by this run"))
                continue
            path.unlink()
            with self.store.tx():
                self.store.x("UPDATE created_files SET state='removed' WHERE id=?", (c["id"],))
                self.store.x("UPDATE proposals SET status='reverted', decided_at=? WHERE id=?", (now(), c["proposal_id"]))
                self.store.event("restore", "removed created file", proposal_id=c["proposal_id"], run_id=run_id, path=str(path))
            result["removed_files"] += 1
        return result

    def _preflight(self, s, run_id, force):
        """('ok' | 'already' | 'block', note, identity) - whether this file can be restored right now.
        The identity is re-checked immediately before the file is replaced."""
        path, fmt = Path(s["path"]), s["format"]
        later = self.store.one("SELECT run_id FROM snapshots WHERE path=? AND run_id>? AND state='applied'",
                               (s["path"], run_id))
        if later and not force:
            return "block", f"run {later['run_id']} changed this file later - restore that run first", None
        if not path.exists():
            return "block", "file no longer exists", None
        ident = safety.identity(path, fmt)
        current = ident[2]
        if current == s["pre_meta_hash"]:
            return "already", "already restored", ident
        if current != s["post_meta_hash"] and not force:
            return "block", "tags were changed after this run (use --force to restore anyway)", ident
        if safety.audio_hash(path, fmt) != s["audio_hash"]:
            return "block", "the audio data differs from when the snapshot was taken", ident
        return "ok", "", ident

    def _restore_one(self, s, run_id, write, force, result):
        path = Path(s["path"])
        status, note, ident = self._preflight(s, run_id, force)
        if status == "block":
            result["skipped"] += 1
            result["preview"].append((str(path), "skip: " + note))
            return
        if status == "already":
            if write:
                self._mark_restored(s, path)
            result["preview"].append((str(path), note))
            return
        if not write:
            result["preview"].append((str(path), "would restore original tags"))
            return
        try:
            with self.store.tx():
                self._restore_snapshot(s, expected_identity=ident)
        except Exception as exc:
            result["skipped"] += 1
            result["preview"].append((str(path), f"not restored, kept the other program's version: {exc}"
                                      if isinstance(exc, ConcurrentChange) else f"restore failed: {exc}"))
            return
        self._mark_restored(s, path)
        result["restored"] += 1
        result["preview"].append((str(path), "restored"))

    def _restore_group(self, txn, members, run_id, write, force, result):
        """Restore every track of an album group, or none."""
        album = self.store.one("SELECT album_dir FROM group_txns WHERE id=?", (txn,))["album_dir"]
        checks = [(s, *self._preflight(s, run_id, force)) for s in members]
        blocked = [(s, note) for s, status, note, _ in checks if status == "block"]
        if blocked:
            for s, status, note, _ in checks:
                result["skipped"] += 1
                result["preview"].append((s["path"], "skip: " + note if status == "block" else
                                          "not restored: another track of this album cannot be restored (all or none)"))
            result["preview"].append((album, f"album not restored: {len(blocked)} of {len(members)} tracks blocked - nothing changed"))
            return
        todo = [(s, ident) for s, status, _, ident in checks if status == "ok"]
        if not write:
            for s, status, note, _ in checks:
                result["preview"].append((s["path"], note if status == "already" else
                                          f"would restore (album group of {len(members)} tracks: all or none)"))
            return
        with self.store.tx():
            self.store.x("UPDATE group_txns SET state='restoring', updated_at=? WHERE id=?", (now(), txn))
        prepared = []                   # (snapshot, temp copy, current metadata to undo with, identity before)
        try:
            for s, ident in todo:
                undo = safety.meta_snapshot(Path(s["path"]), s["format"])
                prepared.append((s, self._prepare_from(s, zlib.decompress(s["raw"]), s["pre_meta_hash"]), undo, ident))
        except Exception as exc:
            for _, tmp, _, _ in prepared:
                tmp.unlink(missing_ok=True)
            self._restore_aborted(txn, album, members, result, f"could not prepare restored copies: {exc}", [])
            return
        swapped = []
        try:
            for i, (s, tmp, undo, before) in enumerate(prepared):
                safety.swap_in(tmp, Path(s["path"]), expected_identity=before, fmt=s["format"])
                swapped.append((s, undo, before, safety.identity(Path(s["path"]), s["format"])))
                if os.environ.get(CRASH_HOOK) == "restore-after-first-swap" and i == 0 and len(prepared) > 1:
                    os._exit(3)                         # simulated power cut (tests / selftest only)
        except Exception as exc:
            not_undone = []
            for s, undo, before, after in swapped:      # put the tracks already restored back as they were
                try:
                    tmp = self._prepare_from(s, undo, before[2])
                    try:
                        safety.swap_in(tmp, Path(s["path"]), expected_identity=after, fmt=s["format"])
                    finally:
                        tmp.unlink(missing_ok=True)
                    self._refresh_file_row(s["file_id"], Path(s["path"]))
                except Exception:
                    not_undone.append(s["path"])
            self._restore_aborted(txn, album, members, result, f"{type(exc).__name__}: {exc}", not_undone)
            return
        finally:
            for _, tmp, _, _ in prepared:
                tmp.unlink(missing_ok=True)
        with self.store.tx():
            for s, status, _, _ in checks:
                path = Path(s["path"])
                if status == "ok":
                    self._refresh_file_row(s["file_id"], path)
                self._mark_restored(s, path)
            self.store.x("UPDATE group_txns SET state='restored', updated_at=? WHERE id=?", (now(), txn))
        result["restored"] += len(todo)
        for s, _ in todo:
            result["preview"].append((s["path"], "restored"))

    def _restore_aborted(self, txn, album, members, result, reason, not_undone):
        with self.store.tx():
            # 'restoring' stays set if some tracks could not be put back: the next run completes the restore
            self.store.x("UPDATE group_txns SET state=?, updated_at=? WHERE id=?",
                         ("restoring" if not_undone else "done", now(), txn))
            self.store.event("restore", "album restore aborted", path=album, reason=reason, not_undone=not_undone)
        result["skipped"] += len(members)
        result["preview"].append((album, f"album not restored (all or none): {reason}"
                                  + (f" - WARNING: {len(not_undone)} track(s) are already restored; run restore again "
                                     "to finish the album" if not_undone else " - nothing changed")))

    def _mark_restored(self, s, path):
        with self.store.tx():
            self.store.x("UPDATE snapshots SET state='restored', updated_at=? WHERE id=?", (now(), s["id"]))
            for pid in json.loads(s["proposal_ids"]):
                self.store.x("UPDATE proposals SET status='reverted', decided_at=? WHERE id=?", (now(), pid))
                self.store.event("restore", "reverted", proposal_id=pid, run_id=s["run_id"], path=str(path))
