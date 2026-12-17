"""Coach-to-coach referral codes: load them from a CSV, or pull them straight
from the Google Sheet named in the `c2c_sheet_url` setting.

The sheet is read through its CSV export link, so it needs to be viewable by
anyone with the link — no Google credentials are involved. `start()` runs the
pull every `c2c_sync_hours` in a background thread for as long as the server
is up; the admin C2C page and `run.py sync-c2c` run it on demand.
"""

import csv
import datetime
import io
import re
import threading
import time
import urllib.request

from . import audit, db

#: Same list as routes_admin._SHEET_ERRORS — a broken formula exports as text.
_SHEET_ERRORS = ("#REF!", "#N/A", "#VALUE!", "#DIV/0!", "#NAME?", "#NULL!",
                 "#NUM!", "#ERROR!", "#GETTING_DATA", "#SPILL!", "#CALC!")

_lock = threading.Lock()


def _clean(value):
    text = (value or "").strip()
    return "" if text.upper() in _SHEET_ERRORS else text


def parse_csv(text):
    """CSV text -> list of non-blank rows."""
    return [r for r in csv.reader(io.StringIO(text))
            if any((c or "").strip() for c in r)]


def apply_rows(rows):
    """Assign codes from rows whose first row is the header. Matched on the
    coach's DB ID; a code held by another coach, a DB ID that matches nobody
    and a code repeated in the file are skipped. Coaches whose code is already
    the one in the sheet are left untouched, so a repeat run writes nothing.

    Returns {"assigned": [...], "skipped": [...], "unchanged": n} or raises
    ValueError when the header is missing a needed column."""
    # Headers are compared with case, spaces and punctuation stripped, so
    # "Teacher DBID", "teacher_db_id" and "DB ID" all land on the same column.
    def norm(cell):
        return re.sub(r"[^a-z0-9]", "", (cell or "").lower())

    header = [norm(c) for c in rows[0]] if rows else []

    def column(names):
        for name in names:
            if name in header:
                return header.index(name)
        return None

    idx_dbid = column(["teacherdbid", "tutordbid", "coachdbid", "dbid"])
    idx_name = column(["teachername", "tutorname", "coachname", "name"])
    idx_code = column(["referralcode", "teacherreferralcode", "c2ccode",
                       "c2creferralcode", "code"])
    if idx_dbid is None or idx_code is None:
        raise ValueError("The sheet needs a Teacher DBID column and a "
                         "Referral Code column in its first row.")

    # One read of every coach up front: the live sheet has thousands of rows,
    # and a query per row is slow against the hosted database.
    tutors = {}
    holder = {}
    for t in db.query("SELECT id, name, db_id, c2c_code FROM users "
                      "WHERE role_key = 'tutor'"):
        if t["db_id"]:
            tutors[t["db_id"].lower()] = dict(t)
    for t in db.query("SELECT id, name, c2c_code FROM users "
                      "WHERE c2c_code IS NOT NULL AND c2c_code != ''"):
        holder[t["c2c_code"].upper()] = dict(t)

    assigned, skipped, seen, unchanged = [], [], {}, 0
    for row in rows[1:]:
        def cell(index):
            if index is None or index >= len(row):
                return ""
            return _clean(row[index])

        db_id, code = cell(idx_dbid), cell(idx_code)
        label = db_id or cell(idx_name) or "blank row"
        if cell(idx_name) and db_id:
            label = "%s (%s)" % (cell(idx_name), db_id)
        if not db_id or not code:
            skipped.append("%s — needs both a DB ID and a referral code" % label)
            continue
        tutor = tutors.get(db_id.lower())
        if tutor is None:
            # Most of the sheet is coaches who never came through this tool,
            # so this is the common case — counted, not listed one by one.
            skipped.append(None)
            continue
        key = code.upper()
        if key in seen and seen[key] != tutor["id"]:
            skipped.append("%s — %s appears twice in this file" % (label, code))
            continue
        owner = holder.get(key)
        if owner and owner["id"] != tutor["id"]:
            skipped.append("%s — %s already belongs to %s"
                           % (label, code, owner["name"]))
            continue
        seen[key] = tutor["id"]
        if tutor["c2c_code"] == code:
            unchanged += 1
            continue
        db.update("users", tutor["id"], {"c2c_code": code})
        if tutor["c2c_code"]:
            holder.pop(tutor["c2c_code"].upper(), None)
        holder[key] = tutor
        assigned.append({"tutor": tutor["name"], "identifier": tutor["db_id"],
                         "code": code, "previous": tutor["c2c_code"] or ""})
        tutor["c2c_code"] = code

    no_match = skipped.count(None)
    skipped = [s for s in skipped if s is not None]
    return {"assigned": assigned, "skipped": skipped, "unchanged": unchanged,
            "no_match": no_match}


def export_url(url):
    """A Google Sheets edit/share link -> its CSV export link (keeping the
    tab's gid). Anything else is returned as is."""
    m = re.search(r"/spreadsheets/d/([A-Za-z0-9_-]+)", url or "")
    if not m:
        return url
    gid = re.search(r"[#&?]gid=(\d+)", url)
    return ("https://docs.google.com/spreadsheets/d/%s/export?format=csv%s"
            % (m.group(1), "&gid=" + gid.group(1) if gid else ""))


def sync(request=None):
    """Pull the sheet and apply it. Returns the apply_rows result; raises on
    a fetch or format problem. The outcome is also kept in settings so the
    admin page can show when the last pull ran."""
    url = db.setting("c2c_sheet_url", "").strip()
    if not url:
        raise ValueError("No C2C sheet link is set in Settings & copy.")
    with _lock:
        try:
            req = urllib.request.Request(export_url(url),
                                         headers={"User-Agent": "cuemath-onboarding"})
            with urllib.request.urlopen(req, timeout=60) as resp:
                raw = resp.read()
                kind = resp.headers.get("Content-Type", "")
            if "text/html" in kind:
                raise ValueError("Google returned a sign-in page — share the "
                                 "sheet as 'Anyone with the link can view'.")
            rows = parse_csv(raw.decode("utf-8-sig", errors="replace"))
            if not rows:
                raise ValueError("The sheet came back empty.")
            result = apply_rows(rows)
        except Exception as exc:
            db.set_setting("c2c_sync_status", "%s — failed: %s" % (db.now(), exc),
                           "Outcome of the last C2C sheet pull")
            raise
        summary = ("%d new/changed, %d unchanged, %d not in the tool, "
                   "%d skipped" % (len(result["assigned"]), result["unchanged"],
                                   result["no_match"], len(result["skipped"])))
        db.set_setting("c2c_sync_status", "%s — %s" % (db.now(), summary),
                       "Outcome of the last C2C sheet pull")
        if result["assigned"] or request is not None:
            audit.record(request, "tutor.c2c_sync", "report", None,
                         "Synced C2C codes from sheet: " + summary)
        return result


def _loop():
    # A short wait first so a deploy's boot isn't slowed by the pull.
    time.sleep(30)
    while True:
        try:
            result = sync()
            print("[c2c-sync] %s: %d code(s) updated"
                  % (datetime.datetime.now().strftime("%Y-%m-%d %H:%M"),
                     len(result["assigned"])), flush=True)
        except Exception as exc:  # keep the thread alive through bad pulls
            print("[c2c-sync] failed: %s" % exc, flush=True)
        finally:
            db.close()
        hours = max(db.setting_int("c2c_sync_hours", 1), 1)
        db.close()
        time.sleep(hours * 3600)


def start():
    """Run the periodic pull in a daemon thread. Off when c2c_sync_hours is 0."""
    if db.setting_int("c2c_sync_hours", 1) <= 0:
        return False
    threading.Thread(target=_loop, name="c2c-sync", daemon=True).start()
    return True
