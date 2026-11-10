#!/usr/bin/env python3
"""update_tags.py - compatibility entry point for musicaudit (version 3).

  python update_tags.py "D:\\Music"                  read-only audit: scan, analyze, recommend, report
  python update_tags.py "D:\\Music" --audit-only     scan + report only (no analysis, no web lookups)
  python update_tags.py "D:\\Music" --analyze-audio  scan + audio analysis
  python update_tags.py --export-report              write the report from the database
  python update_tags.py --write                      write APPROVED proposals (see `py -m musicaudit --help`)
  python update_tags.py --restore 7 [--write]        undo apply run 7

Version 2 undo files (tag_backup_*.jsonl) are restored with legacy/update_tags_v2.py.
Every musicaudit sub-command also works here, e.g. `python update_tags.py review export p.csv`.
"""
from __future__ import annotations

import argparse
import sys

from musicaudit.cli import main as cli

SUBCOMMANDS = {"check-fs", "scan", "analyze", "recommend", "audit", "rules", "review", "approve", "reject",
               "apply", "restore", "report", "status", "selftest"}


def main(argv=None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    if argv and argv[0] in SUBCOMMANDS:
        return cli(argv)
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("library", nargs="?")
    ap.add_argument("--audit-only", action="store_true")
    ap.add_argument("--analyze-audio", action="store_true")
    ap.add_argument("--find-duplicates", action="store_true")
    ap.add_argument("--check-albums", action="store_true")
    ap.add_argument("--export-report", action="store_true")
    ap.add_argument("--write", action="store_true")
    ap.add_argument("--restore")
    ap.add_argument("--musical", action="store_true")
    ap.add_argument("--lyrics", action="store_true")
    ap.add_argument("--out", default="musicaudit-report")
    ap.add_argument("--config")
    ap.add_argument("--db")
    args, unknown = ap.parse_known_args(argv)
    common = (["--config", args.config] if args.config else []) + (["--db", args.db] if args.db else [])
    if unknown:
        print(f"Note: version 2 options {unknown} are not used any more; see the migration notes in README.md.")
    if args.find_duplicates or args.check_albums:
        print("--find-duplicates and --check-albums arrive in Phase 2; nothing was done for them.")
    if args.restore:
        if args.restore.endswith(".jsonl"):
            print("This is a version 2 undo file. Restore it with: python legacy/update_tags_v2.py --restore " + args.restore)
            return 1
        return cli(common + ["restore", "--run", args.restore] + (["--write"] if args.write else []))
    code = 0
    if args.library:
        if args.audit_only:
            code = cli(common + ["scan", args.library]) or cli(common + ["report", args.library, "--out", args.out])
        elif args.analyze_audio:
            code = cli(common + ["scan", args.library]) or \
                cli(common + ["analyze", args.library] + (["--musical"] if args.musical else []))
        elif not args.write and not args.export_report:
            code = cli(common + ["audit", args.library, "--out", args.out]
                       + (["--musical"] if args.musical else []) + (["--lyrics"] if args.lyrics else []))
    if args.export_report and not args.audit_only:
        code = code or cli(common + ["report"] + ([args.library] if args.library else []) + ["--out", args.out])
    if args.write:
        code = code or cli(common + ["apply", "--write"])
    if not (args.library or args.export_report or args.write):
        ap.print_help()
    return code


if __name__ == "__main__":
    sys.exit(main())
