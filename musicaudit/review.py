"""Approval workflow: confidence rules mark proposals eligible; people approve or reject.

  proposed  -> eligible   by rule (confidence >= category threshold, no conflict, whole group qualifies)
  eligible  -> approved   `approve --eligible [--category ...]`
  proposed/eligible/approved -> approved/rejected   individually, via CSV or `approve --id` / `reject --id`
  approved  -> applied    `apply --write`
Conflicts (a different non-empty value already exists) can only be approved individually.
"""
from __future__ import annotations

import csv
import hashlib
import json
from collections import defaultdict
from pathlib import Path

from .config import min_confidence
from .store import now

DECIDABLE = ("proposed", "eligible", "approved", "rejected")
APPROVE_WORDS = {"approve", "approved", "a", "yes", "y", "x", "1", "ok"}
REJECT_WORDS = {"reject", "rejected", "r", "no", "n", "0"}
CSV_COLUMNS = ["id", "check", "decision", "status", "conflict", "category", "album", "file", "field", "existing",
               "proposed", "source", "confidence", "reason", "group"]
FORMULA_START = ("=", "+", "-", "@", "\t", "\r")


_LEADING_SPACE = " \t\r\n\u00a0\u2000\u2001\u2002\u2003\u2009\u200b\u3000\ufeff"


def _risky(text: str) -> bool:
    """Starts like a formula, also after leading whitespace, or with a tab/carriage return."""
    return text.startswith(FORMULA_START) or text.lstrip(_LEADING_SPACE).startswith(("=", "+", "-", "@"))


def safe_cell(value) -> str:
    """Stop spreadsheet programs from running cell text as a formula (CSV/formula injection)."""
    text = "" if value is None else str(value)
    return "'" + text if _risky(text) else text


def unsafe_cell(text: str) -> str:
    text = text or ""
    return text[1:] if text.startswith("'") and _risky(text[1:]) else text


def check_code(pid, fingerprint) -> str:
    """Ties a CSV row to one exact proposal (id and value). Starts with a letter so Excel keeps it as text."""
    return "k" + hashlib.sha1(f"{pid}:{fingerprint}".encode()).hexdigest()[:10]


def apply_rules(store, cfg, actor="rules") -> int:
    rows = store.q("SELECT id, category, confidence, conflict, group_key, status FROM proposals "
                   "WHERE status IN ('proposed','eligible')")
    qualifies = {r["id"]: (not r["conflict"]) and r["confidence"] >= min_confidence(cfg, r["category"]) for r in rows}
    groups = defaultdict(list)
    for r in rows:
        if r["group_key"]:
            groups[r["group_key"]].append(r["id"])
    # an album group is eligible only if EVERY member (whatever its status) is still open and qualifies
    blocked = {g["group_key"] for g in store.q(
        """SELECT group_key FROM proposals WHERE group_key IS NOT NULL
           AND status NOT IN ('proposed','eligible','approved')""")}
    for key, members in groups.items():
        if key in blocked or not all(qualifies[m] for m in members):
            for m in members:
                qualifies[m] = False
    changed = 0
    with store.tx():
        for r in rows:
            target = "eligible" if qualifies[r["id"]] else "proposed"
            if target != r["status"]:
                store.x("UPDATE proposals SET status=?, decided_by=?, decided_at=? WHERE id=?",
                        (target, actor, now(), r["id"]))
                store.event(actor, f"marked {target}", proposal_id=r["id"],
                            threshold=min_confidence(cfg, r["category"]), confidence=r["confidence"])
                changed += 1
    return changed


def group_status(store):
    """Per album group: members, approved, blocking (rejected/stale/superseded/reverted). Applied groups excluded."""
    return store.q("""SELECT group_key, COUNT(*) AS members, SUM(status='approved') AS approved,
                             SUM(status NOT IN ('proposed','eligible','approved','applied')) AS blocking
                      FROM proposals WHERE group_key IS NOT NULL GROUP BY group_key
                      HAVING SUM(status='applied') < COUNT(*)""")


def _where(category=None, min_conf=None, album=None):
    sql, params = [], []
    if category:
        sql.append("(category = ? OR category LIKE ?)")
        params += [category, category + ".%"]
    if min_conf is not None:
        sql.append("confidence >= ?")
        params.append(min_conf)
    if album:
        sql.append("album_dir LIKE ?")
        params.append(f"%{album}%")
    return sql, params


def approve(store, *, ids=None, category=None, min_conf=None, album=None, actor="cli") -> int:
    """Approve by id (any open proposal, conflicts included) or in bulk (eligible only)."""
    if ids:
        rows = store.q(f"SELECT id, status FROM proposals WHERE id IN ({','.join('?' * len(ids))})", ids)
        targets = [r["id"] for r in rows if r["status"] in DECIDABLE]
    else:
        cond, params = _where(category, min_conf, album)
        sql = "SELECT id FROM proposals WHERE status='eligible' AND conflict=0" + "".join(" AND " + c for c in cond)
        targets = [r["id"] for r in store.q(sql, params)]
    return _decide(store, targets, "approved", actor)


def reject(store, *, ids=None, category=None, album=None, actor="cli") -> int:
    if ids:
        targets = ids
    else:
        cond, params = _where(category, None, album)
        sql = "SELECT id FROM proposals WHERE status IN ('proposed','eligible','approved')" + "".join(" AND " + c for c in cond)
        targets = [r["id"] for r in store.q(sql, params)]
    return _decide(store, targets, "rejected", actor)


def _decide(store, ids, status, actor) -> int:
    n = 0
    with store.tx():
        for pid in ids:
            row = store.one("SELECT status FROM proposals WHERE id=?", (pid,))
            if not row or row["status"] not in DECIDABLE or row["status"] == status:
                continue
            store.x("UPDATE proposals SET status=?, decided_by=?, decided_at=? WHERE id=?", (status, actor, now(), pid))
            store.event(actor, status, proposal_id=pid, previous=row["status"])
            n += 1
    return n


def _rows_for_export(store, statuses, category, min_conf, album):
    cond, params = _where(category, min_conf, album)
    if statuses:
        cond.append(f"p.status IN ({','.join('?' * len(statuses))})")
        params += list(statuses)
    sql = ("SELECT p.*, f.path FROM proposals p LEFT JOIN files f ON f.id = p.file_id"
           + (" WHERE " + " AND ".join(c.replace("category", "p.category").replace("confidence", "p.confidence")
                                       .replace("album_dir", "p.album_dir") for c in cond) if cond else "")
           + " ORDER BY p.album_dir, f.path, p.category, p.field")
    return store.q(sql, params)


def export_csv(store, path, statuses=("proposed", "eligible", "approved"), category=None, min_conf=None,
               album=None) -> int:
    rows = _rows_for_export(store, statuses, category, min_conf, album)
    with open(path, "w", newline="", encoding="utf-8-sig") as fh:
        w = csv.writer(fh)
        w.writerow(CSV_COLUMNS)
        for r in rows:
            existing = " | ".join(json.loads(r["existing"] or "[]"))
            w.writerow([r["id"], check_code(r["id"], r["fingerprint"]), "", r["status"],
                        "CONFLICT" if r["conflict"] else "", r["category"]]
                       + [safe_cell(v) for v in (r["album_dir"], r["path"] or "", r["field"], existing, r["display"],
                                                 r["source"])]
                       + [f"{r['confidence']:.2f}", safe_cell(r["reason"]), safe_cell(r["group_key"] or "")])
    return len(rows)


def import_csv(store, path, actor=None) -> dict:
    actor = actor or f"csv:{Path(path).name}"
    result = {"approved": 0, "rejected": 0, "ignored": 0, "warnings": []}
    approvals, rejections, changed_cells = [], [], []
    with open(path, newline="", encoding="utf-8-sig") as fh:
        for line, row in enumerate(csv.DictReader(fh), start=2):
            decision = (row.get("decision") or "").strip().lower()
            if not decision:
                continue
            try:
                pid = int(row["id"])
            except (TypeError, ValueError, KeyError):
                result["warnings"].append(f"line {line}: missing or invalid id")
                continue
            stored = store.one("SELECT status, display, fingerprint FROM proposals WHERE id=?", (pid,))
            if not stored:
                result["warnings"].append(f"line {line}: proposal {pid} does not exist")
                continue
            if stored["status"] not in DECIDABLE:
                result["warnings"].append(f"line {line}: proposal {pid} is {stored['status']} and can no longer be decided")
                continue
            if (row.get("check") or "").strip() != check_code(pid, stored["fingerprint"]):
                result["warnings"].append(f"line {line}: check code does not match proposal {pid} "
                                          "(row from another export or edited id) - row skipped")
                continue
            if unsafe_cell(row.get("proposed") or "") != (stored["display"] or ""):
                changed_cells.append(pid)
            if decision in APPROVE_WORDS:
                approvals.append(pid)
            elif decision in REJECT_WORDS:
                rejections.append(pid)
            else:
                result["warnings"].append(f"line {line}: unknown decision {decision!r} (use approve or reject)")
    if changed_cells:
        result["warnings"].append(
            f"{len(changed_cells)} row(s) show a value different from the proposal (ids {changed_cells[:10]}"
            f"{' ...' if len(changed_cells) > 10 else ''}). Spreadsheet programs often reformat dates and numbers. "
            "Value cells are never imported: the stored proposal is what gets written - check it with `apply` (preview). "
            "To use a different value, reject the row and edit the tag in foobar2000.")
    result["approved"] = _decide(store, approvals, "approved", actor)
    result["rejected"] = _decide(store, rejections, "rejected", actor)
    for g in group_status(store):
        if g["approved"] and g["approved"] < g["members"]:
            result["warnings"].append(
                f"album group {g['group_key']}: {g['approved']}/{g['members']} approved"
                + (f", {g['blocking']} rejected/stale/superseded" if g["blocking"] else "")
                + " - album values are written only when every track of the group is approved")
    return result
