"""Graduation dates from the Training ATS -> users.graduated_on.

The ATS records graduation as the `graduation` day-milestone on each trainee,
marked ATTENDED (older batches) or COMPLETED. Its markedAt, shifted to IST,
is the coach's graduation date — the same rule the mentor dashboards use.

Read straight from the ATS database with a read-only login in the
ATS_DB_URL environment variable. A coach is matched on DB ID first; when the
DB IDs differ (it happens — a coach re-registered under a new ID), on the
last 10 digits of the phone number, but only when exactly one ATS graduate
and one coach here share it. The ATS is the source of truth: a date entered
here by hand is replaced when the ATS has a different one. Coaches the ATS
has no graduation for (pre-ATS batches) are left alone.

`start()` runs the pull every `ats_grad_sync_hours` in a background thread;
the admin C2C page and `run.py sync-ats-grads` run it on demand.
"""

import datetime
import os
import re
import threading
import time

from . import audit, db

_lock = threading.Lock()

_QUERY = '''
    SELECT LOWER(COALESCE(t.dbid, '')) AS dbid, COALESCE(t.phone, '') AS phone,
           t.name AS name,
           ((p."markedAt" + INTERVAL '330 minutes')::date)::text AS graduated_on
      FROM "TraineeMilestoneProgress" p
      JOIN "DayMilestone" dm ON dm.id = p."dayMilestoneId"
      JOIN "Trainee" t ON t.id = p."traineeId"
     WHERE dm.key = 'graduation'
       AND p.status::text IN ('ATTENDED', 'COMPLETED')
       AND p."markedAt" IS NOT NULL
       AND COALESCE(t."isTest", false) = false
'''


def _url():
    return (os.environ.get("ATS_DB_URL") or "").strip()


def _phone_key(value):
    digits = re.sub(r"\D", "", value or "")
    return digits[-10:] if len(digits) >= 10 else ""


def fetch_graduates():
    """[{dbid, phone, name, graduated_on}] from the ATS. One row per trainee;
    if a trainee somehow has two, the earliest date wins."""
    import psycopg
    from psycopg.rows import dict_row
    with psycopg.connect(_url(), row_factory=dict_row, connect_timeout=20,
                         options="-c default_transaction_read_only=on") as conn:
        rows = conn.execute(_QUERY).fetchall()
    best = {}
    for r in rows:
        key = r["dbid"] or ("phone:" + _phone_key(r["phone"]))
        if key not in best or r["graduated_on"] < best[key]["graduated_on"]:
            best[key] = r
    return list(best.values())


def apply_graduates(graduates):
    """Write ATS graduation dates onto matching coaches. Returns
    {"updated": [...], "unchanged": n, "no_match": n, "by_phone": n}."""
    tutors = [dict(t) for t in db.query(
        "SELECT id, name, db_id, phone, graduated_on FROM users "
        "WHERE role_key = 'tutor'")]
    by_dbid = {t["db_id"].lower(): t for t in tutors if t["db_id"]}
    phone_count = {}
    for t in tutors:
        k = _phone_key(t["phone"])
        if k:
            phone_count.setdefault(k, []).append(t)
    ats_phone_count = {}
    for g in graduates:
        k = _phone_key(g["phone"])
        if k:
            ats_phone_count[k] = ats_phone_count.get(k, 0) + 1

    updated, unchanged, no_match, by_phone, done = [], 0, 0, 0, set()
    for g in graduates:
        tutor = by_dbid.get(g["dbid"]) if g["dbid"] else None
        matched_on = "db_id"
        if tutor is None:
            k = _phone_key(g["phone"])
            candidates = phone_count.get(k, []) if k else []
            if len(candidates) == 1 and ats_phone_count.get(k) == 1:
                tutor, matched_on = candidates[0], "phone"
        if tutor is None:
            no_match += 1
            continue
        if tutor["id"] in done:
            continue
        done.add(tutor["id"])
        if matched_on == "phone":
            by_phone += 1
        new = g["graduated_on"]
        current = (tutor["graduated_on"] or "")[:10]
        if current == new:
            unchanged += 1
            continue
        db.update("users", tutor["id"], {"graduated_on": new})
        audit.record(None, "tutor.ats_graduation", "user", tutor["id"],
                     "Graduation date from ATS: %s -> %s (matched on %s)"
                     % (tutor["graduated_on"] or "not set", new, matched_on),
                     before={"graduated_on": tutor["graduated_on"]},
                     after={"graduated_on": new})
        updated.append({"tutor": tutor["name"], "previous": tutor["graduated_on"] or "",
                        "graduated_on": new, "matched_on": matched_on})
    return {"updated": updated, "unchanged": unchanged, "no_match": no_match,
            "by_phone": by_phone}


def sync():
    """Pull from the ATS and apply. Raises on a connection problem; the
    outcome is kept in settings so the admin page can show the last pull."""
    if not _url():
        raise ValueError("ATS_DB_URL is not set on this deployment.")
    with _lock:
        try:
            graduates = fetch_graduates()
            result = apply_graduates(graduates)
        except Exception as exc:
            db.set_setting("ats_grad_sync_status",
                           "%s — failed: %s" % (db.now(), exc.__class__.__name__),
                           "Outcome of the last ATS graduation-date pull")
            raise
        summary = ("%d ATS graduates: %d updated, %d unchanged, %d not in the "
                   "tool (%d matched by phone)"
                   % (len(graduates), len(result["updated"]), result["unchanged"],
                      result["no_match"], result["by_phone"]))
        db.set_setting("ats_grad_sync_status", "%s — %s" % (db.now(), summary),
                       "Outcome of the last ATS graduation-date pull")
        return result


def _loop():
    time.sleep(45)
    while True:
        try:
            result = sync()
            print("[ats-grad-sync] %s: %d date(s) updated"
                  % (datetime.datetime.now().strftime("%Y-%m-%d %H:%M"),
                     len(result["updated"])), flush=True)
        except Exception as exc:  # keep the thread alive through bad pulls
            print("[ats-grad-sync] failed: %s" % exc.__class__.__name__, flush=True)
        finally:
            db.close()
        hours = max(db.setting_int("ats_grad_sync_hours", 1), 1)
        db.close()
        time.sleep(hours * 3600)


def start():
    """Run the periodic pull in a daemon thread. Off without ATS_DB_URL or
    when ats_grad_sync_hours is 0."""
    if not _url() or db.setting_int("ats_grad_sync_hours", 1) <= 0:
        return False
    threading.Thread(target=_loop, name="ats-grad-sync", daemon=True).start()
    return True
