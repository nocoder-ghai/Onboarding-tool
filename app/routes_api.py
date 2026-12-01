"""Machine-to-machine API for the Training ATS (coach-training).

When a coach graduates from training, the ATS sends them here so they can sign
in straight away, instead of waiting for an admin to bulk-create their account
from a CSV. Before this existed, a graduate who followed the "Start onboarding"
link before that upload had happened was told "We couldn't match those details."

One endpoint, CREATE-ONLY:

    POST /api/ats/tutors
    Authorization: Bearer <ATS_SYNC_TOKEN>
    Content-Type: application/json
    {"name": "...", "email": "...", "phone": "...",
     "db_id": "...", "grade_cohort_key": "k_5" | "g3_8" | "g9_12",
     "comm_score": 7.5, "comm_source": "native" | "ect",
     "math_mark": "17/20", "interview_recording_url": "https://..."}

The last four are optional: what the ATS knew about the coach from hiring.

It never changes an account that already exists. A coach an admin created by
hand, or one who has already started onboarding, keeps exactly what they have.
The ONE exception is the hiring record above, which lives in its own table
(`tutor_screening`) and holds nothing anyone signs in with: it is stored on a
create AND on an "exists", so a coach an admin made by hand still gets it.

Answers (always JSON, never the HTML error page):

    201 {"result": "created", "user_id": ..., "matched_on": null}
    200 {"result": "exists",  "user_id": ..., "matched_on": "db_id" | "email",
         "is_active": true | false}
    409 {"result": "conflict", "reason": "..."}   another account holds a value
    400 {"result": "invalid",  "reason": "..."}   the payload cannot be used
    401 unauthorised; 503 when ATS_SYNC_TOKEN is not set on this deployment.

A new account is created exactly the way /admin/tutors/bulk-create creates one:
the same password rule, the same Orientation invite, the same progress sync.
"""

import hmac
import os
import re

from . import audit, content, db, progress, security
from .micro import json_response
from .util import wrap

# The ATS's GradeCohort enum is mapped to these keys on its side; keys, not
# names, because an admin can rename a cohort here and a key never changes.
_GRADE_COHORT_KEYS = {"k_5", "g3_8", "g9_12"}


def _token():
    return (os.environ.get("ATS_SYNC_TOKEN") or "").strip()


def _authorised(request):
    expected = _token()
    header = request.headers.get("Authorization", "") or ""
    if not header.startswith("Bearer "):
        return False
    supplied = header[len("Bearer "):].strip()
    return bool(supplied) and hmac.compare_digest(supplied.encode(),
                                                  expected.encode())


def _find_existing(email, phone, db_id):
    """Every account that already holds one of these values, by field."""
    by_db_id = db.one("SELECT * FROM users WHERE db_id = ?", (db_id,)) if db_id else None
    by_email = db.one("SELECT * FROM users WHERE email = ?", (email,)) if email else None
    by_phone = db.one("SELECT * FROM users WHERE phone = ?", (phone,)) if phone else None
    return by_db_id, by_email, by_phone


def _decide(by_db_id, by_email, by_phone):
    """Create, report an existing account, or refuse — reading only.

    The coach is the account that carries their db_id, or failing that their
    email. A phone held by a DIFFERENT account is a conflict rather than a
    match: phone is unique here, so creating would fail, and calling it a
    match would report a coach as able to sign in with somebody else's
    account."""
    if by_db_id is not None and by_email is not None and by_db_id["id"] != by_email["id"]:
        return ("conflict", "db_id and email belong to two different accounts")
    if by_db_id is not None:
        return ("exists", by_db_id, "db_id")
    if by_email is not None:
        return ("exists", by_email, "email")
    if by_phone is not None:
        return ("conflict", "phone number already belongs to another account")
    return ("create",)


def _exists_response(user, matched_on):
    return json_response({"result": "exists", "user_id": user["id"],
                          "matched_on": matched_on,
                          "is_active": bool(user["is_active"])}, status=200)


# Hiring-record fields, all optional. Capped so a bad payload cannot store an
# essay; anything unusable is dropped rather than refused, because the account
# is the point of the call and a score is not worth failing it over.
_SCREENING_TEXT_MAX = 2000


def _screening_from(request):
    """The hiring record in this request, or None when it carries none."""
    raw_score = request.get("comm_score", None)
    score = None
    if isinstance(raw_score, (int, float)) and not isinstance(raw_score, bool):
        if 0 <= raw_score <= 10:
            score = float(raw_score)

    def text(key, limit):
        value = request.get(key, None)
        if not isinstance(value, str):
            return None
        value = value.strip()
        return value[:limit] if value else None

    source = text("comm_source", 20)
    if source not in (None, "native", "ect"):
        source = None
    mark = text("math_mark", 40)
    url = text("interview_recording_url", _SCREENING_TEXT_MAX)
    if url is not None and not url.lower().startswith(("https://", "http://")):
        url = None

    if score is None and source is None and mark is None and url is None:
        return None
    return {"comm_score": score, "comm_source": source, "math_mark": mark,
            "interview_recording_url": url}


def _store_screening(user_id, screening):
    """Replace this tutor's hiring record. Touches no login field.

    Replaced wholesale, not merged: the ATS sends everything it knows on every
    push, so what is stored is always its latest view. Never raises, because
    the account is what the caller is waiting on and a score must not fail it."""
    if screening is None:
        return
    try:
        _write_screening(user_id, screening)
    except Exception as exc:  # noqa: BLE001 — logged, deliberately swallowed
        # The message, capped, so on-call can tell a missing table from a
        # dead connection. Values are bound parameters, so a database error
        # names the column or constraint, not the data sent.
        print("[ats-sync] could not store hiring record for user %s: %s: %s"
              % (user_id, exc.__class__.__name__, str(exc)[:200]), flush=True)


def _write_screening(user_id, screening):
    db.execute(
        "INSERT INTO tutor_screening (user_id, comm_score, comm_source, math_mark, "
        "interview_recording_url, updated_at) VALUES (?, ?, ?, ?, ?, ?) "
        "ON CONFLICT (user_id) DO UPDATE SET comm_score = excluded.comm_score, "
        "comm_source = excluded.comm_source, math_mark = excluded.math_mark, "
        "interview_recording_url = excluded.interview_recording_url, "
        "updated_at = excluded.updated_at",
        (user_id, screening["comm_score"], screening["comm_source"],
         screening["math_mark"], screening["interview_recording_url"], db.now()))


def register(app):

    @app.route("/api/ats/tutors", methods=["POST"])
    def ats_create_tutor(request):
        if not _token():
            return json_response({"result": "unavailable",
                                  "reason": "ATS_SYNC_TOKEN is not set"}, status=503)
        if not _authorised(request):
            return json_response({"result": "unauthorised"}, status=401)
        if not request.headers.get("Content-Type", "").startswith("application/json"):
            return json_response({"result": "invalid",
                                  "reason": "send application/json"}, status=400)

        name = (request.get("name", "") or "").strip()
        email = security.normalise_email(request.get("email", "") or "")
        phone = security.normalise_phone(request.get("phone", "") or "")
        db_id = (request.get("db_id", "") or "").strip().lower()
        grade_key = (request.get("grade_cohort_key", "") or "").strip()
        screening = _screening_from(request)

        # The same checks bulk-create applies, in the same order.
        if not name:
            return json_response({"result": "invalid", "reason": "missing name"}, status=400)
        if not email or not security.EMAIL_RE.match(email):
            return json_response({"result": "invalid",
                                  "reason": "missing or invalid email"}, status=400)
        if not phone:
            return json_response({"result": "invalid", "reason": "missing phone"}, status=400)
        if len(re.sub(r"\D", "", phone)) < 8:
            return json_response({"result": "invalid",
                                  "reason": "phone number looks invalid"}, status=400)

        decision = _decide(*_find_existing(email, phone, db_id))
        if decision[0] == "conflict":
            return json_response({"result": "conflict", "reason": decision[1]}, status=409)
        if decision[0] == "exists":
            _store_screening(decision[1]["id"], screening)
            return _exists_response(decision[1], decision[2])

        grade_cohort_id = None
        if grade_key in _GRADE_COHORT_KEYS:
            row = db.one("SELECT id FROM grade_cohorts WHERE key = ?", (grade_key,))
            grade_cohort_id = row["id"] if row else None

        try:
            user_id = db.insert("users", {
                "name": name, "email": email, "phone": phone,
                "password_hash": security.hash_password(
                    security.generate_password(phone)),
                "role_key": "tutor", "region_id": None,
                "grade_cohort_id": grade_cohort_id, "db_id": db_id or None,
                "created_at": db.now(), "last_activity_at": db.now(),
            })
        except Exception:
            # Two pushes for the same coach can race; the unique indexes
            # decide the winner. Re-read and answer as if we had arrived second.
            decision = _decide(*_find_existing(email, phone, db_id))
            if decision[0] == "exists":
                _store_screening(decision[1]["id"], screening)
                return _exists_response(decision[1], decision[2])
            if decision[0] == "conflict":
                return json_response({"result": "conflict", "reason": decision[1]},
                                     status=409)
            raise

        _store_screening(user_id, screening)
        user = wrap(db.one("SELECT * FROM users WHERE id = ?", (user_id,)))
        session = progress.orientation_session_for(user)
        if session is not None:
            progress.invite_to_orientation(user, session["id"])
        progress.sync(user, notifications=False)
        audit.record(None, "tutor.ats_create", "user", user_id,
                     "Created from the Training ATS (%s)" % (email,))
        return json_response({"result": "created", "user_id": user_id,
                              "matched_on": None,
                              "grade_cohort": (content.grade_cohort_name(grade_cohort_id)
                                               if grade_cohort_id else None)},
                             status=201)
