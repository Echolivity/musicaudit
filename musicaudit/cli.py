"""Command line: py -m musicaudit <command> ...  (run with --help for details)."""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

from . import __version__, report, review, safety, scan
from .apply import Applier
from .config import ConfigError, load_config
from .safety import WriteError
from .store import SchemaError, Store, now

EXAMPLES = """
typical workflow (nothing touches your music until `apply --write`):
  py -m musicaudit selftest "D:\\Music"            prove write/crash/restore safety on this drive (throwaway album)
  py -m musicaudit check-fs "D:\\Music"            test safe-write behaviour on this drive
  py -m musicaudit audit "D:\\Music"               scan + analyze + recommend + report
  py -m musicaudit review export proposals.csv    review proposals in Excel, fill the decision column
  py -m musicaudit review import proposals.csv
  py -m musicaudit approve --eligible --category loudness
  py -m musicaudit apply                          preview what would be written
  py -m musicaudit apply --write                  write approved changes
  py -m musicaudit restore --run 7 --write        undo run 7 exactly
"""


def _print(text=""):
    print(text, flush=True)


def build_parser():
    ap = argparse.ArgumentParser(prog="musicaudit", description=f"musicaudit {__version__}: music library "
                                 "discovery, recommendations and safe tag writing.", epilog=EXAMPLES,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--config", help="TOML configuration file")
    ap.add_argument("--db", help="database file (default: per-user application data folder)")
    common = argparse.ArgumentParser(add_help=False)          # also accepted after the command name
    common.add_argument("--config", default=argparse.SUPPRESS, help=argparse.SUPPRESS)
    common.add_argument("--db", default=argparse.SUPPRESS, help=argparse.SUPPRESS)
    sub = ap.add_subparsers(dest="command", required=True)
    _add = sub.add_parser
    sub.add_parser = lambda *a, **kw: _add(*a, parents=[common], **kw)

    p = sub.add_parser("check-fs", help="test safe-write behaviour in a library folder")
    p.add_argument("root")

    p = sub.add_parser("scan", help="DISCOVER: read tags and technical info (read-only)")
    p.add_argument("root")

    p = sub.add_parser("analyze", help="DISCOVER: loudness, DR, true peak, spectral check (cached, read-only)")
    p.add_argument("root", nargs="?")
    p.add_argument("--musical", action="store_true", help="also estimate BPM and key (slow)")
    p.add_argument("--no-spectral", action="store_true")
    p.add_argument("--retry-errors", action="store_true")
    p.add_argument("--limit", type=int)

    p = sub.add_parser("recommend", help="RECOMMEND: create proposals with confidence and evidence")
    p.add_argument("root", nargs="?")
    p.add_argument("--no-musicbrainz", action="store_true")
    p.add_argument("--no-loudness", action="store_true")
    p.add_argument("--no-musical", action="store_true")
    p.add_argument("--no-artwork", action="store_true")
    p.add_argument("--lyrics", action="store_true", help="look up lyrics on LRCLIB (one request per track)")
    p.add_argument("--offline", action="store_true", help="use only local analysis, no web lookups")

    p = sub.add_parser("audit", help="scan + analyze + recommend + report in one read-only pass")
    p.add_argument("root")
    p.add_argument("--musical", action="store_true")
    p.add_argument("--lyrics", action="store_true")
    p.add_argument("--offline", action="store_true")
    p.add_argument("--out", default="musicaudit-report")

    sub.add_parser("rules", help="re-apply confidence thresholds (after editing the config)")

    p = sub.add_parser("review", help="export proposals to CSV or import decisions")
    rs = p.add_subparsers(dest="action", required=True)
    e = rs.add_parser("export")
    e.add_argument("file")
    e.add_argument("--status", default="proposed,eligible,approved",
                   help="comma-separated statuses (also: rejected, applied, stale, superseded, reverted)")
    e.add_argument("--category")
    e.add_argument("--min-confidence", type=float)
    e.add_argument("--album", help="only albums whose folder contains this text")
    i = rs.add_parser("import")
    i.add_argument("file")

    for name, helptext in (("approve", "approve eligible proposals in bulk, or specific ids"),
                           ("reject", "reject proposals")):
        p = sub.add_parser(name, help=helptext)
        p.add_argument("--id", type=int, nargs="+", dest="ids")
        p.add_argument("--category")
        p.add_argument("--album")
        if name == "approve":
            p.add_argument("--eligible", action="store_true", help="approve all eligible proposals (filtered)")
            p.add_argument("--min-confidence", type=float)

    p = sub.add_parser("apply", help="APPLY: write approved proposals (preview unless --write)")
    p.add_argument("--write", action="store_true")
    p.add_argument("--limit", type=int, help="process at most this many files")
    p.add_argument("--preview-file", default="apply_preview.csv")

    p = sub.add_parser("restore", help="undo an apply run (preview unless --write)")
    p.add_argument("--run", type=int, required=True)
    p.add_argument("--write", action="store_true")
    p.add_argument("--force", action="store_true", help="restore even if tags were edited after the run")

    p = sub.add_parser("report", help="export the library health report")
    p.add_argument("root", nargs="?")
    p.add_argument("--out", default="musicaudit-report")
    p.add_argument("--format", default="csv,json")

    sub.add_parser("status", help="counts of files, proposals and runs")

    p = sub.add_parser("selftest", help="prove write safety on this computer and drive with a throwaway album")
    p.add_argument("folder", help="a folder on the drive to test (a temporary sub-folder is created and removed)")
    p.add_argument("--keep", action="store_true", help="keep the temporary test folder for inspection")
    return ap


def main(argv=None):
    args = build_parser().parse_args(argv)
    try:
        cfg = load_config(args.config)
    except ConfigError as exc:
        _print(f"ERROR: {exc}")
        return 2
    if args.db:
        cfg["database"] = args.db
    try:
        store = Store(cfg["database"])
    except SchemaError as exc:
        _print(f"ERROR: {exc}")
        return 2
    try:
        return run(args, cfg, store)
    except WriteError as exc:
        _print(f"ERROR: {exc}")
        return 2
    except KeyboardInterrupt:
        _print("\nInterrupted. Completed work is saved; run the same command again to continue.")
        return 130
    finally:
        store.close()


def _recommend(store, cfg, root, *, offline=False, musical=True, lyrics=False, musicbrainz=True,
               loudness=True, artwork=True):
    from .recommend import Recommender
    rec = Recommender(store, cfg, log=_print)
    return rec.run(root, musicbrainz=musicbrainz and not offline and cfg["musicbrainz"]["enabled"],
                   loudness=loudness, musical=musical, artwork=artwork and not offline,
                   lyrics=lyrics and not offline)


def run(args, cfg, store):
    cmd = args.command
    if cmd == "check-fs":
        root = str(Path(args.root).resolve())
        row = store.one("SELECT MAX(size) AS big, MAX(LENGTH(path)) AS longest FROM files WHERE root=?", (root,))
        result = safety.check_filesystem(root, row["big"] or 0, row["longest"] or 0)
        with store.tx():
            store.x("INSERT OR REPLACE INTO fs_checks VALUES (?,?,?,?)",
                    (root, now(), int(result["ok"]), json.dumps(result)))
            store.event("check-fs", "passed" if result["ok"] else "failed", path=root)
        for c in result["checks"]:
            mark = "ok  " if c["passed"] else ("FAIL" if c["fatal"] else "note")
            _print(f"  [{mark}] {c['check']}: {c['detail']}")
        _print(f"Writes are {'ENABLED' if result['ok'] else 'BLOCKED'} for {root} (verified copy-and-replace writes).")
        return 0 if result["ok"] else 1

    if cmd == "scan":
        scan.scan(store, cfg, args.root, log=_print)
        return 0

    if cmd == "analyze":
        scan.analyze(store, cfg, args.root, musical=args.musical or None, spectral=False if args.no_spectral else None,
                     retry_errors=args.retry_errors, limit=args.limit, log=_print)
        return 0

    if cmd == "recommend":
        _recommend(store, cfg, args.root, offline=args.offline, musical=not args.no_musical, lyrics=args.lyrics,
                   musicbrainz=not args.no_musicbrainz, loudness=not args.no_loudness, artwork=not args.no_artwork)
        return 0

    if cmd == "audit":
        scan.scan(store, cfg, args.root, log=_print)
        scan.analyze(store, cfg, args.root, musical=args.musical or None, log=_print)
        _recommend(store, cfg, args.root, offline=args.offline, lyrics=args.lyrics)
        for p in report.export(store, cfg, args.out, args.root):
            _print(f"  wrote {p}")
        _print("Nothing was changed in your library. Next: `review export proposals.csv` or `status`.")
        return 0

    if cmd == "rules":
        _print(f"{review.apply_rules(store, cfg)} proposals changed eligibility")
        return 0

    if cmd == "review":
        if args.action == "export":
            n = review.export_csv(store, args.file, [s.strip() for s in args.status.split(",") if s.strip()],
                                  args.category, args.min_confidence, args.album)
            _print(f"{n} proposals written to {args.file}. Put 'approve' or 'reject' in the decision column, "
                   f"then run `review import {args.file}`.")
        else:
            result = review.import_csv(store, args.file)
            for w in result["warnings"]:
                _print(f"  warning: {w}")
            _print(f"approved {result['approved']}, rejected {result['rejected']}")
        return 0

    if cmd == "approve":
        if not args.ids and not args.eligible:
            _print("Use --eligible (bulk, eligible proposals only) or --id N ... (individual, conflicts allowed).")
            return 1
        n = review.approve(store, ids=args.ids, category=args.category, min_conf=args.min_confidence,
                           album=args.album)
        _print(f"{n} proposals approved")
        return 0

    if cmd == "reject":
        if not (args.ids or args.category or args.album):
            _print("Use --id, --category or --album.")
            return 1
        _print(f"{review.reject(store, ids=args.ids, category=args.category, album=args.album)} proposals rejected")
        return 0

    if cmd == "apply":
        applier = Applier(store, cfg, log=_print)
        result = applier.run(write=args.write, limit=args.limit)
        if not args.write:
            import csv
            with open(args.preview_file, "w", newline="", encoding="utf-8-sig") as fh:
                w = csv.writer(fh)
                w.writerow(["file", "field", "current value", "new value", "action"])
                w.writerows(result["preview"])
            _print(f"Preview: {result['fields']} field changes in {result['files']} files, {result['new_files']} new "
                   f"files, {result['held_back_incomplete_group']} held back. Details: {args.preview_file}. "
                   "Nothing was written; add --write to apply.")
        else:
            _print(f"Run {result['run_id']}: {result['written']} written, {result['stale']} stale, "
                   f"{result['in_use']} in use (retry later), {result['failed']} failed"
                   + (f", {result['groups_rolled_back']} album(s) rolled back as a whole"
                      if result["groups_rolled_back"] else "")
                   + f". Undo with: restore --run {result['run_id']} --write")
        return 0

    if cmd == "restore":
        result = Applier(store, cfg, log=_print).restore(args.run, write=args.write, force=args.force)
        for path, note in result["preview"]:
            _print(f"  {note}: {path}")
        _print(f"restored {result['restored']} files, removed {result['removed_files']} created files, "
               f"skipped {result['skipped']}" + ("" if args.write else " (preview only; add --write)"))
        return 0

    if cmd == "report":
        for p in report.export(store, cfg, args.out, args.root, tuple(args.format.split(","))):
            _print(f"  wrote {p}")
        return 0

    if cmd == "selftest":
        from .selftest import run_selftest
        lines = []

        def log(text=""):
            lines.append(text)
            _print(text)
        ok = run_selftest(args.folder, cfg, log=log, keep=args.keep)
        Path("selftest-result.txt").write_text("\n".join(lines) + "\n", encoding="utf-8")
        _print("Saved to selftest-result.txt")
        return 0 if ok else 1

    if cmd == "status":
        files = store.one("SELECT COUNT(*) AS n, SUM(missing) AS gone, SUM(error IS NOT NULL) AS bad FROM files")
        _print(f"database: {store.path}")
        _print(f"files: {files['n']} ({files['gone'] or 0} missing, {files['bad'] or 0} unreadable)")
        for r in store.q("SELECT status, COUNT(*) AS n, SUM(conflict) AS c FROM proposals GROUP BY status ORDER BY status"):
            _print(f"  proposals {r['status']:<11} {r['n']:>8}" + (f"  ({r['c']} conflicts)" if r["c"] else ""))
        for r in store.q("SELECT * FROM runs ORDER BY id DESC LIMIT 5"):
            _print(f"  run {r['id']:>4} {r['kind']:<10} {r['started_at']} {r['status']}")
        return 0
    return 1


if __name__ == "__main__":
    sys.exit(main())
