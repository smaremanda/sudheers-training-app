#!/usr/bin/env python3
"""
FURY (For Ultra Running and You) — Flask + Google Sheets training dashboard.

Data model (Google Sheet, `Plan` tab, header in row 1, data from row 2):
  A Date (ISO)  B Day  C Phase  D Workout Type  E Description
  F Planned Miles  G Cross-Train  H Actual Miles  I Actual Elev
  J Actual Time  K Notes

`Config` tab is a key/value store (A=key, B=value) holding Strava OAuth tokens.

Env vars:
  GOOGLE_CREDENTIALS  service-account JSON (string). Falls back to local file.
  SHEET_ID            spreadsheet id (defaults to the Fat Dog sheet)
  APP_PIN             if set, the app requires this PIN to access
  SECRET_KEY          Flask session secret
  STRAVA_CLIENT_ID / STRAVA_CLIENT_SECRET   Strava app credentials
"""
import os
import json
from datetime import datetime, timedelta, date
from functools import wraps
from pathlib import Path

from flask import Flask, send_from_directory, jsonify, request, session
from google.oauth2 import service_account
from googleapiclient.discovery import build
from dotenv import load_dotenv

import strava_sheets

HERE = Path(__file__).parent
load_dotenv(HERE / ".env")
# Also pick up Strava client creds from the project .env one level up
load_dotenv(HERE.parent / ".env")

app = Flask(__name__, static_folder=".", static_url_path="")
app.secret_key = os.environ.get("SECRET_KEY", "dev-secret-change-in-prod")
app.permanent_session_lifetime = timedelta(days=30)

APP_PIN     = os.environ.get("APP_PIN", "")
SHEET_ID    = os.environ.get("SHEET_ID", "1eUiLCexi_GIw_KVeliambvQLSLM07IABR6sH9PkxLxM")
PLAN_TAB    = "Plan"
CONFIG_TAB  = "Config"
SCOPES      = ["https://www.googleapis.com/auth/spreadsheets"]
LOCAL_CREDS = HERE.parent / "sudheers-training-6b0b31ea0f48.json"

# Sheet column indices (0-based)
C_DATE, C_DAY, C_PHASE, C_TYPE, C_DESC, C_PLANNED, C_CROSS, \
    C_ACT_MILES, C_ACT_ELEV, C_ACT_TIME, C_NOTES = range(11)


# ── Auth ────────────────────────────────────────────────────────────────────
def login_required(f):
    @wraps(f)
    def decorated(*args, **kwargs):
        if not APP_PIN:                       # no PIN configured → open access
            return f(*args, **kwargs)
        if not session.get("authenticated"):
            return jsonify({"error": "unauthorized"}), 401
        return f(*args, **kwargs)
    return decorated


# ── Sheets plumbing ───────────────────────────────────────────────────────────
def get_service():
    creds_json = os.environ.get("GOOGLE_CREDENTIALS")
    if creds_json:
        info = json.loads(creds_json)
        creds = service_account.Credentials.from_service_account_info(info, scopes=SCOPES)
    else:
        creds = service_account.Credentials.from_service_account_file(
            str(LOCAL_CREDS), scopes=SCOPES)
    return build("sheets", "v4", credentials=creds)


def get_all_rows():
    svc = get_service()
    res = svc.spreadsheets().values().get(
        spreadsheetId=SHEET_ID, range=f"{PLAN_TAB}!A2:K1000").execute()
    return res.get("values", [])


def row_to_dict(row, row_number):
    row = list(row) + [""] * (11 - len(row))
    return {
        "row_number":      row_number,           # 1-based sheet row (incl header)
        "date":            row[C_DATE].strip(),
        "day":             row[C_DAY].strip(),
        "phase":           row[C_PHASE].strip(),
        "type":            row[C_TYPE].strip(),
        "desc":            row[C_DESC].strip(),
        "planned_miles":   row[C_PLANNED].strip(),
        "cross":           row[C_CROSS].strip(),
        "actual_miles":    row[C_ACT_MILES].strip(),
        "actual_elev":     row[C_ACT_ELEV].strip(),
        "actual_time":     row[C_ACT_TIME].strip(),
        "notes":           row[C_NOTES].strip(),
    }


def week_window(anchor_iso=None):
    """Mon–Sun window containing the anchor date (defaults to today)."""
    anchor = datetime.strptime(anchor_iso, "%Y-%m-%d").date() if anchor_iso else date.today()
    monday = anchor - timedelta(days=anchor.weekday())
    return monday, monday + timedelta(days=6), anchor


# ── Routes ────────────────────────────────────────────────────────────────────
@app.route("/")
def index():
    return send_from_directory(".", "index.html")


@app.route("/api/auth", methods=["POST"])
def api_auth():
    if not APP_PIN:
        return jsonify({"status": "ok"})
    data = request.json or {}
    if str(data.get("pin", "")).strip() == str(APP_PIN).strip():
        session.permanent = True
        session["authenticated"] = True
        return jsonify({"status": "ok"})
    return jsonify({"error": "wrong pin"}), 401


@app.route("/api/me")
def api_me():
    """Tells the frontend whether a PIN is required and whether we're authed."""
    return jsonify({
        "pin_required": bool(APP_PIN),
        "authenticated": (not APP_PIN) or bool(session.get("authenticated")),
    })


@app.route("/api/logout", methods=["POST"])
def api_logout():
    session.clear()
    return jsonify({"status": "ok"})


@app.route("/api/week")
@login_required
def api_week():
    monday, sunday, anchor = week_window(request.args.get("date"))
    try:
        weeks = max(1, min(4, int(request.args.get("weeks", 1))))
    except ValueError:
        weeks = 1
    sunday = monday + timedelta(days=7 * weeks - 1)
    # Real "today" (client's local date) so paged weeks still mark today/past
    # correctly; falls back to the anchor for old clients.
    try:
        today = datetime.strptime(request.args["today"], "%Y-%m-%d").date()
    except (KeyError, ValueError):
        today = anchor
    rows = get_all_rows()
    week = []
    for i, row in enumerate(rows):
        if not row or not row[0].strip():
            continue
        try:
            d = datetime.strptime(row[0].strip(), "%Y-%m-%d").date()
        except ValueError:
            continue
        if monday <= d <= sunday:
            rec = row_to_dict(row, i + 2)
            rec["is_today"] = (d == today)
            rec["is_past"]  = (d < today)
            week.append(rec)
    week.sort(key=lambda r: r["date"])
    return jsonify({"week": week, "today": today.isoformat(),
                    "start": monday.isoformat(), "end": sunday.isoformat()})


@app.route("/api/log", methods=["POST"])
@login_required
def api_log():
    data = request.json or {}
    row_number = data.get("row_number")
    if not row_number:
        return jsonify({"error": "row_number required"}), 400

    miles = str(data.get("actual_miles", ""))
    elev  = str(data.get("actual_elev", ""))
    tmin  = str(data.get("actual_time", ""))
    notes = str(data.get("notes", ""))

    svc = get_service()
    svc.spreadsheets().values().update(
        spreadsheetId=SHEET_ID,
        range=f"{PLAN_TAB}!H{row_number}:K{row_number}",
        valueInputOption="USER_ENTERED",
        body={"values": [[miles, elev, tmin, notes]]},
    ).execute()
    return jsonify({"ok": True, "row": row_number})


EDITABLE_FIELDS = {
    "phase":         "C", "type":         "D", "desc":         "E",
    "planned_miles": "F", "cross":        "G",
    "actual_miles":  "H", "actual_elev":  "I",
    "actual_time":   "J", "notes":        "K",
}


@app.route("/api/admin/edit", methods=["POST"])
@login_required
def api_admin_edit():
    """Batch-edit Plan tab cells by date + field.

    Body: { "edits": [
        {"date": "YYYY-MM-DD", "field": "<one of EDITABLE_FIELDS>", "value": "<str>"},
        ...
    ] }

    Date must already exist in the Plan tab — this endpoint does NOT create
    new rows. Empty value clears the cell. Errors per-edit are reported but
    do not abort the batch.
    """
    data = request.json or {}
    edits = data.get("edits") or []
    if not edits:
        return jsonify({"error": "edits[] required"}), 400

    svc = get_service()
    res = svc.spreadsheets().values().get(
        spreadsheetId=SHEET_ID, range=f"{PLAN_TAB}!A2:A2000").execute()
    date_rows = {(r[0].strip() if r else ""): i + 2
                 for i, r in enumerate(res.get("values", []))}

    updates, applied, errors = [], [], []
    for e in edits:
        d = (e.get("date") or "").strip()
        f = (e.get("field") or "").strip().lower()
        v = "" if e.get("value") is None else str(e["value"])
        if f not in EDITABLE_FIELDS:
            errors.append({"edit": e, "reason": f"field '{f}' not editable"})
            continue
        if d not in date_rows:
            errors.append({"edit": e, "reason": f"date {d} not in Plan"})
            continue
        row = date_rows[d]
        col = EDITABLE_FIELDS[f]
        updates.append({"range": f"{PLAN_TAB}!{col}{row}", "values": [[v]]})
        applied.append({"date": d, "field": f, "row": row, "col": col, "value": v})

    if updates:
        svc.spreadsheets().values().batchUpdate(
            spreadsheetId=SHEET_ID,
            body={"valueInputOption": "USER_ENTERED", "data": updates}).execute()

    return jsonify({"ok": True, "applied": applied, "errors": errors})


@app.route("/api/strava-sync", methods=["POST"])
@login_required
def api_strava_sync():
    try:
        svc = get_service()
        updated = strava_sheets.sync(
            svc, SHEET_ID, PLAN_TAB, CONFIG_TAB,
            client_id=os.environ.get("STRAVA_CLIENT_ID", ""),
            client_secret=os.environ.get("STRAVA_CLIENT_SECRET", ""),
            days=7,
        )
        return jsonify({"ok": True, "updated": updated})
    except Exception as e:
        return jsonify({"ok": False, "error": str(e)}), 500


# ── Weekly program ────────────────────────────────────────────────────────────
# ONE flat per-day list. The Reminders sync script imports WEEKLY_PROGRAM from
# here so there's a single source of truth across the live app + iOS Reminders.
# To change the week's focus: swap which BLOCK appears on Mon/Tue/Wed/Thu and
# (optionally) Sat. Then `git push` (auto-deploys) and run `sync_reminders.py`.

ANCHOR_EXERCISES = [
    {"name": "Cobras", "scheme": "3×20", "notes": "Spine warm-up."},
    {"name": "Left hip stretch", "scheme": "1×60 sec", "notes": "PT-prescribed, left only."},
    {"name": "Tibialis anterior raises", "scheme": "3×20 · 2-1-2", "notes": "Shin prevention."},
    {"name": "Calf raises (straight knee)", "scheme": "3×15 · 3-1-3", "notes": "Gastroc."},
    {"name": "Calf raises (bent knee)", "scheme": "3×15 · 3-1-3", "notes": "Soleus."},
]

KNEE_REHAB_BLOCK = [
    {"name": "Banded clamshells", "scheme": "3×15/side", "notes": "Glute med — upstream fix."},
    {"name": "Spanish squat / wall sit w/ heel raise", "scheme": "3×45 sec", "notes": "Isometric quad, knee-friendly."},
    {"name": "Single-leg glute bridge", "scheme": "3×12/side · 2-1-2", "notes": "Right-side emphasis."},
]

# Reference blocks for post-rehab-focus weeks (from Strength_Workouts.md).
# Not used right now — swap in when knee rehab focus ends.
MON_BLOCK = [
    {"name": "Single-leg RDL", "scheme": "3×10 each · 2-1-2", "notes": "Hamstring hip-hinge. Light dumbbell."},
    {"name": "Step-ups (loaded)", "scheme": "3×10 each", "notes": "Glute/quad. Add weight or height."},
    {"name": "Single-leg glute bridge", "scheme": "3×12 each · 2-1-2", "notes": "Glute max. Slow, controlled."},
    {"name": "Hip abduction band walks", "scheme": "3×15 each dir", "notes": "Glute med / hip stability."},
    {"name": "Side plank", "scheme": "3×40 sec each", "notes": "Lateral core. Progress to 60 sec."},
    {"name": "Pallof press", "scheme": "3×12 each side · 2-1-2", "notes": "Anti-rotation core."},
]
TUE_BLOCK = [
    {"name": "Bulgarian split squat", "scheme": "3×8 each", "notes": "Main quad/glute load."},
    {"name": "Reverse Nordic", "scheme": "3×8 · slow", "notes": "Quad eccentric, knees-over-toes."},
    {"name": "Step-downs", "scheme": "3×10 each · 3-1-1", "notes": "Eccentric quad, downhill-specific."},
    {"name": "Spanish squat / wall sit w/ heel raise", "scheme": "3×40 sec", "notes": "Isometric quad, knee-friendly."},
    {"name": "Pistol taps / MOBO board", "scheme": "3×8 each · or 2×60 sec", "notes": "Pick one. Single-leg balance."},
]
THU_BLOCK = [
    {"name": "Single-leg glute bridge", "scheme": "3×10 each · 2-1-2", "notes": "Glute max."},
    {"name": "Banded clamshells", "scheme": "2×15 each", "notes": "Glute med."},
    {"name": "Reverse step-up / wall sit", "scheme": "2–3 sets", "notes": "One quad/knee touch."},
    {"name": "Side plank", "scheme": "2×30 sec each", "notes": "Core."},
]

# Return-to-run block (since 2026-10-02): 3 flat runs/wk, bike + upper body Mon/Wed, yoga Fri.
BIKE_NOTE = [
    {"name": "Easy spin (see today's plan for duration)", "scheme": "Zone 2, cadence 85-95",
     "notes": "Seat higher than running setup to limit knee flexion. Light resistance, no standing climbs. Stop on any knee response."},
]

YOGA_NOTE = [
    {"name": "Gentle flow / restorative yoga", "scheme": "20-30 min",
     "notes": "Avoid pigeon pose, deep hero's pose, kneeling twists, deep lunges on the right side — anything loading a flexed+rotated knee."},
]

UPPER_BODY_A = [
    {"name": "Push-ups or DB bench press", "scheme": "3×10-12", "notes": "Chest/triceps."},
    {"name": "DB overhead press", "scheme": "3×10", "notes": "Shoulders."},
    {"name": "Triceps (dips or extensions)", "scheme": "3×12", "notes": ""},
    {"name": "Plank", "scheme": "3×40-60 sec", "notes": "Core."},
]

UPPER_BODY_B = [
    {"name": "DB rows", "scheme": "3×10-12 each", "notes": "Back."},
    {"name": "Band or bar pull-ups/lat work", "scheme": "3×10-12", "notes": ""},
    {"name": "Biceps curls", "scheme": "3×12", "notes": ""},
    {"name": "Side plank", "scheme": "3×30-40 sec each", "notes": "Anti-rotation core."},
]

PRE_RUN_ACTIVATION = [
    {"name": "Banded clamshells", "scheme": "2×15/side", "notes": "Glute med."},
    {"name": "Single-leg glute bridge", "scheme": "2×10/side · 2-1-2", "notes": "Glute max."},
    {"name": "Ankle dorsiflexion wall drill", "scheme": "2×10/leg", "notes": "Heel down, knee tracks over toe."},
    {"name": "Tibialis anterior raises", "scheme": "2×20", "notes": "Shin prevention."},
]

RUN_RULES = [
    {"name": "Easy run", "scheme": "Distance per today's plan",
     "notes": "Flat or rolling, walk any steep or technical descent. STOP and walk if the knee catches, locks, or gives way. AM check: compare both knees front and back, plus calves."},
]

LONG_RULES = [
    {"name": "Long run", "scheme": "Distance + vert per today's plan",
     "notes": "Power-hike steep climbs. Descents: runnable grade only, short quick steps, poles OK; walk steep, technical, or slick. Run descents only once the downhill gate is open."},
    {"name": "Fuel + water", "scheme": "60-80 g carbs/hr", "notes": "Start in the first 30 min. Carry water."},
    {"name": "Stop rules", "scheme": "Catch / lock / give way = walk out",
     "notes": "Knee getting worse on the downs = shorten the route. Next AM swelling or pain over 3/10 = skip the next run."},
]

RACE_RULES = [
    {"name": "Race day: run it controlled", "scheme": "Effort + bail rules per today's plan",
     "notes": "No all-out efforts, no sprint finish. Catching, locking, or giving way = walk out on the shortest route."},
]

STEP_DOWNS = [
    {"name": "Slow eccentric step-downs", "scheme": "3×8/leg · 3 sec down",
     "notes": "Start on a 4-6 in step, raise 2 in/week if pain-free (aim ~8-10 in by mid-Dec). Knee tracks over 2nd toe. Skip in race weeks."},
]

MOBO = [
    {"name": "MOBO board balance", "scheme": "2-3×60 sec/leg",
     "notes": "Barefoot, knee soft but not deeply bent. Progress: eyes closed, then head turns. Ankle-roll insurance (ankle roll = knee twist). Stop for any inner-knee twinge."},
]

LOWER_ISO = [
    {"name": "Spanish squat hold", "scheme": "5×45 sec · 2 min rest",
     "notes": "Knee bend ~60° now; ~75° from week of 11/23, ~90° from week of 12/14, each only if the last angle was pain-free. ~70% effort. Patellar tendon + quads. Discomfort up to 3/10 OK if gone within 24h; stop for catching or sharp pain."},
    {"name": "Single-leg glute bridge hold", "scheme": "3×30-45 sec/side", "notes": "Top position, glutes squeezed."},
    {"name": "Heel-elevated bridge hold (heels on bench/chair)", "scheme": "3×30 sec", "notes": "Hamstring emphasis, hips high, both legs."},
    {"name": "Straight-knee calf raise hold", "scheme": "5×30 sec", "notes": "Hold at the top. Gastroc + Achilles."},
    {"name": "Bent-knee calf raise hold (seated)", "scheme": "3×30 sec", "notes": "Soleus."},
    {"name": "Banded lateral walks", "scheme": "3×12/direction", "notes": "Glute med."},
]

LOWER_SLOW = [
    {"name": "High box squat (goblet)", "scheme": "3×10 · 3-1-3",
     "notes": "Box at ~60° knee bend; lower it in step with the isometric angle (~75°, then ~90°) only when pain-free. Light DB. Quads/glutes. Stop 2-3 reps short of failure."},
    {"name": "DB Romanian deadlift", "scheme": "3×10 · 3-1-3", "notes": "Soft knees. Hamstrings/glutes."},
    {"name": "Band terminal knee extension", "scheme": "3×15 · 2 sec squeeze", "notes": "Quads, final degrees of extension."},
    {"name": "Single-leg glute bridge", "scheme": "3×10/side · 2-1-2", "notes": "Right-side emphasis."},
]

# Strength A/B (since 2026-11-30): Apple Fitness+ ~20 min for upper body/core,
# then a ~20 min focused lower block. Replaces the long UB A/B + LOWER_ISO /
# LOWER_SLOW lists (kept above for reference).
FITNESS_PLUS = [
    {"name": "Apple Fitness+ strength", "scheme": "~20 min",
     "notes": "Upper body / core. Skip lower-body moves that load a deep knee bend (deep squats, lunges, jump squats)."},
]

LOWER_A_QUADS = [
    {"name": "Spanish squat hold", "scheme": "5×45 sec · 2 min rest",
     "notes": "Knee bend ~75° now, ~90° from 12/14 if pain-free. ~70% effort. Discomfort up to 3/10 OK if gone within 24h; stop for catching or sharp pain."},
    {"name": "Slow step-downs", "scheme": "3×8/leg · 3 sec down",
     "notes": "Raise the step 2 in/week if pain-free (aim ~8-10 in by mid-Dec). Knee tracks over 2nd toe. Skip in race weeks."},
    {"name": "Straight-knee calf raise hold", "scheme": "3×30 sec", "notes": "Top position. Gastroc + Achilles."},
    {"name": "Tibialis anterior raises", "scheme": "2×20", "notes": "Shin insurance."},
]

LOWER_B_HAMS = [
    {"name": "DB Romanian deadlift", "scheme": "3×8-10 · 3 sec down",
     "notes": "Hip hinge, soft knees, flat back. Add weight over time. After 2 weeks switch to single-leg RDL 3×8/leg."},
    {"name": "Heel-elevated bridge hold", "scheme": "3×30-45 sec",
     "notes": "Heels on bench/chair, hips high. Hamstring isometric. Progress to single-leg."},
    {"name": "Single-leg glute bridge", "scheme": "3×10/side · 2-1-2", "notes": "Extra set on the right."},
    {"name": "Bent-knee calf raise", "scheme": "3×15 · 3-1-3", "notes": "Soleus, a key running muscle."},
]

WEEKLY_PROGRAM = {
    "MON": {"title": "Mon — Easy run", "duration": "~5 min warm-up + run",
            "exercises": PRE_RUN_ACTIVATION + RUN_RULES},
    "TUE": {"title": "Tue — Strength A: Fitness+ + quads/knee", "duration": "~40 min",
            "exercises": FITNESS_PLUS + LOWER_A_QUADS + MOBO + BIKE_NOTE},
    "WED": {"title": "Wed — Easy run", "duration": "~5 min warm-up + run",
            "exercises": PRE_RUN_ACTIVATION + RUN_RULES},
    "THU": {"title": "Thu — Strength B: Fitness+ + hamstrings/glutes", "duration": "~40 min",
            "exercises": FITNESS_PLUS + LOWER_B_HAMS + MOBO + BIKE_NOTE},
    "FRI": {"title": "Fri — Swim / yoga + knee rehab", "duration": "~30 min + swim",
            "exercises": KNEE_REHAB_BLOCK + MOBO + YOGA_NOTE},
    "SAT": {"title": "Sat — Long run", "duration": "~5 min warm-up + run",
            "exercises": PRE_RUN_ACTIVATION + LONG_RULES},
    "SUN": {"title": "Sun — Short easy run or hike", "duration": "~5 min warm-up if running",
            "exercises": PRE_RUN_ACTIVATION + RUN_RULES},
}

# Cards picked by the day's workout type (not weekday) in the app, so holiday
# or shifted days get the right card. Not synced to Reminders.
EXTRA_PROGRAM = {
    "EASY": {"title": "Easy run", "duration": "~5 min warm-up + run",
             "exercises": PRE_RUN_ACTIVATION + RUN_RULES},
    "LONG": {**WEEKLY_PROGRAM["SAT"], "title": "Long run"},
    "RACE": {"title": "Race day", "duration": "~5 min warm-up + easy jog",
             "exercises": PRE_RUN_ACTIVATION + RACE_RULES},
}


@app.route("/api/day/<dow>")
@login_required
def api_day(dow):
    key = dow.upper()
    block = WEEKLY_PROGRAM.get(key) or EXTRA_PROGRAM.get(key)
    if not block or not block["exercises"]:
        return jsonify({"error": f"no exercises for {dow}"}), 404
    return jsonify(block)


# ── PWA ─────────────────────────────────────────────────────────────────────
@app.route("/manifest.json")
def manifest():
    return jsonify({
        "name": "FURY — For Ultra Running and You",
        "short_name": "FURY",
        "start_url": "/",
        "display": "standalone",
        "background_color": "#0d1117",
        "theme_color": "#e8843c",
        "icons": [
            {"src": "/icon.svg", "sizes": "any", "type": "image/svg+xml"},
            {"src": "/icon-192.png", "sizes": "192x192", "type": "image/png"},
            {"src": "/icon-512.png", "sizes": "512x512", "type": "image/png", "purpose": "any maskable"},
        ],
    })


@app.route("/sw.js")
def sw():
    from flask import Response
    return Response(
        "self.addEventListener('fetch', e => e.respondWith(fetch(e.request)));",
        mimetype="application/javascript")


if __name__ == "__main__":
    import socket
    try:
        ip = socket.gethostbyname(socket.gethostname())
    except Exception:
        ip = "your-mac-ip"
    print("\n  FURY — For Ultra Running and You")
    print(f"    Local:  http://127.0.0.1:5002")
    print(f"    Phone:  http://{ip}:5002")
    print("\n    Ctrl+C to stop.\n")
    app.run(host="0.0.0.0", port=5002, debug=True)
