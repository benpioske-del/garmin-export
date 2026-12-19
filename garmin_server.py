#!/usr/bin/env python3
"""
garmin_server.py - minimal, locked-down static server for Coach Dashboard.

Serves only the dashboard HTML, the two Garmin CSV exports, and runs' FIT
files. It is locked down by default:

  * binds 127.0.0.1 (loopback) unless `--host`/`--lan` asks for a network
    bind, which is what a phone on the same home WiFi needs;
  * a per-launch random token must be supplied in the X-Dash-Token header
    (opened page receives it as ?tk=... in its URL);
  * Host header must name the interface we bound, on the bound port -
    127.0.0.1/localhost by default, plus this machine's LAN addresses when
    bound to the network. The port match is what defeats DNS-rebinding attacks
    from hostile web pages;
  * never lists directories, serves only known filenames;
  * sends nosniff + same-origin headers and zero CORS headers;
  * exits on its own after ~20 minutes with no requests, so nothing
    lingers in the background.

Because the dashboard is served from the same origin as the JSON API, it needs
no CORS headers to read them; CORS would only weaken the page and is not sent.

Usage:
    python garmin_server.py [--port PORT] [--token TOKEN] [--open]
                            [--lan | --host ADDRESS]
"""

import argparse
import csv
import datetime
import hashlib
import hmac
import io
import json
import os
import re
import secrets
import shlex
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time
import urllib.parse
import urllib.request
import webbrowser
import zipfile
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

ROOT = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, ROOT)
import paths  # noqa: E402

# The dashboard now lives in the repository under dashboard/. Athlete data stays
# in the local data directory: this server must not read from the public repo for
# sleep, HR or FIT, and those files are not committed.
DASH_DIR = os.path.join(ROOT, "dashboard")
DATA_DIR = paths.data_dir()
HTML_FILE = os.path.join(DASH_DIR, "index.html")
# The published export carries the per-mile lap splits the database does not.
EXPORT_CSV = os.path.join(ROOT, "garmin_export.csv")

def resolve_dashboard_html():
    """Return the dashboard HTML to serve.

    The path used to be bound once at import time, so any server process that
    was already running kept serving the previous build forever and a stale
    window could never pick up a new one. Resolving per request removes that
    failure mode: a long-long-lived process always serves the newest dashboard.

    Prefers a numbered build (Coach Dashboard vX.Y.html) when one is present so
    an in-progress build can be compared against the committed index.html.
    """
    best_name, best_rank = None, -1
    try:
        for fn in os.listdir(DASH_DIR):
            m = re.match(r"^Coach Dashboard v(\d+)\.(\d+)\.html$", fn)
            if not m:
                continue
            rank = int(m.group(1)) * 1000 + int(m.group(2))
            if rank > best_rank:
                best_rank, best_name = rank, fn
    except OSError:
        pass
    if best_name:
        return os.path.join(DASH_DIR, best_name)
    return HTML_FILE if os.path.exists(HTML_FILE) else os.path.join(ROOT, "index.html")


# The committed Aurora app from the CrewAI flow. It is the dashboard at /; the
# pre-Aurora page is served at /classic and /aurora remains an alias. The
# generated file embeds a snapshot of the corpus, so a small script is injected
# at serve time to replace that snapshot with live /api/* data.
AURORA_FILE = os.path.join(ROOT, "flow_outputs", "aurora_dashboard.html")
AURORA_LIVE_MARK = "aurora-live-v1"
AURORA_SNAPSHOT_MARK = "aurora-snapshot-v1"
# Chart.js is vendored into the repo so the charts render with no internet and
# no third-party CDN. The artifact still carries the CDN URL; the server swaps
# it at serve time so the committed file stays exactly as the flow produced it.
CHART_CDN = "https://cdn.jsdelivr.net/npm/chart.js@4.4.4/dist/chart.umd.min.js"
CHART_FILE = os.path.join(ROOT, "flow_outputs", "vendor", "chart.umd.min.js")


def resolve_aurora_html():
    """Return the committed Aurora dashboard, or None when it is absent.

    Resolved per request for the same reason as the dashboard: a long-lived
    server must not keep serving a stale copy after the file changes.
    """
    return AURORA_FILE if os.path.exists(AURORA_FILE) else None


SLEEP_CSV = os.path.join(DATA_DIR, "garmin_sleep.csv")
HR_CSV = os.path.join(DATA_DIR, "garmin_hr.csv")
FIT_DIR = paths.fit_dir()
IDLE_TIMEOUT = 1200

TOKEN = ""
PORT = 0
PASSWORD_HASH = ""      # non-empty enables the login gate (see hash_password)
REQUIRE_LOGIN = False
SESSION_KEY = ""        # HMAC key for login cookies; set in main()

# ---------------------------------------------------------------------------
# JSON API over the existing data layer.
#
# These routes are the dashboard's only authoritative source for activities,
# load and coaching. They read the migration-backed database and call
# loadcalc/recommend directly; nothing is recomputed here, so the browser and
# the CLI can never disagree about a number.
#
# Two rules shape the code below:
#
#   1. Counts, versions and states are QUERIED, never written down. A hardcoded
#      count goes stale the moment a run is imported, and a stale count in a
#      coaching surface is worse than no number at all.
#   2. null, unavailable and refused are preserved as themselves. None of them
#      is zero, and none of them is a normal result.
#
# Each builder is a pure function of (conn, hr_max) returning a JSON-safe dict,
# so the tests exercise real logic without binding a socket.
# ---------------------------------------------------------------------------

API_PREFIX = "/api/"


def _rows(conn, sql, args=()):
    """Fetch rows as dicts. Row factory is set per-connection in trainingdb."""
    return [dict(r) for r in conn.execute(sql, args).fetchall()]


def _open_reviews(conn, activity_id):
    return _rows(
        conn,
        "SELECT reason, detail, opened_utc FROM review_items "
        "WHERE activity_id = ? AND state = 'open' ORDER BY reason",
        (activity_id,),
    )


def _review_summary(conn):
    """Open review counts by reason, queried. Includes activity_gap rows, whose
    activity_id is null because no activity exists for the gap."""
    by_reason = {r["reason"]: r["c"] for r in _rows(
        conn,
        "SELECT reason, COUNT(*) c FROM review_items WHERE state = 'open' "
        "GROUP BY reason ORDER BY reason",
    )}
    total = sum(by_reason.values())
    return {
        "open_reviews": total,
        "by_reason": by_reason,
        "timezone_uncertain": by_reason.get("timezone_uncertain", 0),
        "activity_gap": by_reason.get("activity_gap", 0),
    }


def _source_files(conn):
    """activity_id -> raw FIT filename, so the dashboard can keep its existing
    raw FIT detail view reachable without a second lookup convention."""
    return {r["activity_id"]: r["source_file"] for r in _rows(
        conn,
        "SELECT activity_id, source_file FROM activity_raw_refs",
    )}


def _pace_seconds(text):
    """Parse Garmin's "m:ss" into seconds; None when absent or malformed."""
    bits = str(text or "").strip().split(":")
    if len(bits) != 2:
        return None
    try:
        return int(bits[0]) * 60 + int(bits[1])
    except ValueError:
        return None


def _split_seconds(text):
    """Parse Garmin's comma-separated lap-split cell into a list of seconds."""
    parts = [p.strip() for p in str(text or "").split(",") if p.strip()]
    if not parts:
        return None
    out = []
    for part in parts:
        sec = _pace_seconds(part)
        if sec is None:
            return None
        out.append(sec)
    return out


def _int_or_none(value):
    try:
        return int(str(value).strip())
    except (TypeError, ValueError):
        return None


def _csv_run_extras():
    """Lap splits, steps and lap count per source file, from the published CSV.

    The database stores the device summary fields but not per-mile splits. The
    published export does, keyed by `Source File`, which is exactly what
    `activity_raw_refs` already gives the API. A missing or unreadable CSV is
    not an error: every extra stays null rather than inventing a split.
    """
    out = {}
    try:
        with open(EXPORT_CSV, newline="", encoding="utf-8-sig") as fh:
            for row in csv.DictReader(fh):
                src = (row.get("Source File") or "").strip()
                if not src:
                    continue
                out[src] = {
                    "splits": _split_seconds(row.get("Lap Splits")),
                    "best_5k_s": _pace_seconds(row.get("Best 5K Time")),
                    "laps": _int_or_none(row.get("Number of Laps")),
                    "steps": _int_or_none(row.get("Steps")),
                }
    except (OSError, csv.Error):
        return {}
    return out


_FIT_EXTRAS_CACHE = {}


def _fit_run_extras(source_file):
    """Splits, steps and laps from one FIT file, with no location fields.

    The published CSV carries these for the nightly export, but a run synced
    from the phone is downloaded and imported before that CSV refresh runs. A
    short-lived window would otherwise show the new run with no splits and no
    step count. Reading just that file closes the gap. Results are cached by
    file identity so repeated page loads do not re-parse the same FIT file.

    ``read_fit`` already refuses to emit position fields; this helper only
    copies the summary fields the CSV would have carried.
    """
    if not source_file:
        return {}
    path = os.path.join(FIT_DIR, source_file)
    try:
        stat = os.stat(path)
    except OSError:
        return {}
    key = (path, stat.st_mtime_ns, stat.st_size)
    if key in _FIT_EXTRAS_CACHE:
        return _FIT_EXTRAS_CACHE[key]
    try:
        import garmin_fit_reader
        row = garmin_fit_reader.read_fit(path)
    except Exception:
        return {}
    if not row:
        return {}
    extra = {
        "splits": _split_seconds(row.get("Lap Splits")),
        "best_5k_s": _pace_seconds(row.get("Best 5K Time")),
        "laps": _int_or_none(row.get("Number of Laps")),
        "steps": _int_or_none(row.get("Steps")),
    }
    _FIT_EXTRAS_CACHE[key] = extra
    return extra


def api_activities(conn, hr_max=None):
    """GET /api/activities - canonical activities with review state preserved.

    ``training_stress_score`` stays null when the watch recorded none. The
    separate estimated HR-based load comes from the same versioned formula as
    /api/load and is labelled so it can never be mistaken for Garmin TSS.
    """
    src = _source_files(conn)
    extras = _csv_run_extras()
    out = []
    for r in _rows(conn, "SELECT * FROM activities ORDER BY start_utc DESC"):
        aid = r["activity_id"]
        reviews = _open_reviews(conn, aid)
        source_file = src.get(aid)
        extra = extras.get(source_file) or {}
        # A run synced between CSV refreshes has no row there yet. Read its own
        # FIT file for the fields the CSV would have supplied, so splits and
        # the watch's step count are visible immediately rather than at the
        # next nightly export.
        if source_file and (not extra.get("splits") or extra.get("steps") is None):
            fit_extra = _fit_run_extras(source_file)
            if fit_extra:
                merged = dict(extra)
                for key in ("splits", "best_5k_s", "laps", "steps"):
                    if merged.get(key) is None:
                        merged[key] = fit_extra.get(key)
                extra = merged
        load, load_conf, load_note = loadcalc.run_session_load(r, hr_max)
        out.append({
            # Stable identity. Never the array index, never the FIT filename.
            "activity_id": aid,
            # Kept so a consumer can tell a device activity from the typed
            # quick-log rows that manual_runs.merge() appends.
            "source_system": r["source_system"],
            "source_activity_id": r["source_activity_id"],
            "source_file": source_file,
            "sport": r["sport"],
            "title": r["title"],
            "start_utc": r["start_utc"],
            "start_local": r["start_local"],
            # start_local is a filename-derived guess until the offset is
            # confirmed. Say so rather than presenting it as local time.
            "timezone_source": r["timezone_source"],
            "distance_mi": r["distance_mi"],
            "moving_time_s": r["moving_time_s"],
            "elapsed_time_s": r["elapsed_time_s"],
            "avg_hr": r["avg_hr"],
            "max_hr": r["max_hr"],
            "avg_cadence": r["avg_cadence"],
            "max_cadence": r["max_cadence"],
            "avg_pace_s_per_mi": r["avg_pace_s_per_mi"],
            "best_pace_s_per_mi": r["best_pace_s_per_mi"],
            "calories": r["calories"],
            # Device-reported TSS is passed through verbatim. Every FIT session
            # currently has this field with a null value; a null is never
            # replaced by a computed surrogate.
            "training_stress_score": r["training_stress_score"],
            # A separately named, versioned estimate. The label and version
            # travel with the number so a later chart cannot relabel it TSS.
            "estimated_run_load": load,
            "estimated_load_basis": load_note,
            "estimated_load_confidence": load_conf,
            "estimated_load_version": loadcalc.LOAD_VERSION,
            "estimated_load_label": "Estimated HR-based load (not Garmin TSS)",
            "total_ascent_ft": r["total_ascent_ft"],
            "total_descent_ft": r["total_descent_ft"],
            # Splits and the watch's own step total live in the published CSV,
            # with a FIT fallback for a just-synced run. Null means the source
            # recorded none; it is never replaced by a derived estimate.
            "splits": extra.get("splits"),
            "best_5k_s": extra.get("best_5k_s"),
            "laps": extra.get("laps"),
            "steps": extra.get("steps"),
            "value_state": r["value_state"],
            "confidence": r["confidence"],
            "confirmation": r["confirmation"],
            "review_state": r["review_state"],
            "reviews": reviews,
            "has_open_review": bool(reviews) or r["review_state"] == "open",
        })
    summary = _review_summary(conn)
    return {
        "activities": out,
        "count": len(out),
        "review_summary": summary,
        # Provenance of the snapshot itself, so a stale panel is detectable.
        "data_version": {
            "last_activity_update_utc": conn.execute(
                "SELECT MAX(last_updated_utc) v FROM activities"
            ).fetchone()["v"],
            "activities_table": "activities",
            "source": "trainloop.db",
        },
    }


def _window_payload(w, days, as_of_utc):
    """One load window. start/end are the actual bounds, so the number is
    interpretable without re-deriving the window server-side.

    window_bounds returns datetimes; they are converted here so the payload is
    JSON-native rather than relying on a default=str fallback at send time.
    """
    start, end = loadcalc.window_bounds(as_of_utc, days)
    start = start.isoformat() if hasattr(start, "isoformat") else str(start)
    end = end.isoformat() if hasattr(end, "isoformat") else str(end)
    return {
        "days": days,
        "value": w["run_load"],
        "combined_load": w["combined_load"],
        "start": start,
        "end": end,
        "run_confidence": w["run_confidence"],
        "strength_confidence": w["strength_confidence"],
        "runs_included": len(w["run_days"]),
        "strength_sessions_included": len(w["strength_days"]),
        # Why a component is missing, verbatim from loadcalc. Empty means the
        # component was simply absent, not that it was withheld.
        "unavailable": w["unavailable"],
        "included_activity_ids": w["included_run_ids"],
    }


def api_load(conn, hr_max, as_of=None):
    """GET /api/load - 7/14/28-day load straight from loadcalc."""
    result = loadcalc.compute(conn, as_of=as_of, hr_max=hr_max)
    windows = {}
    for key in ("7", "14", "28"):
        w = result["windows"][key]
        windows["%sd" % key] = _window_payload(w, w["days"], result["as_of_utc"])

    hr_note = None
    if hr_max is None:
        # loadcalc still returns numbers without a max by falling back, so the
        # dashboard must be able to say the input was never supplied.
        hr_note = ("hr_max not supplied; run load falls back to the "
                   "loadcalc unverified path")

    return {
        "algorithm": result["version"],
        "as_of_utc": result["as_of_utc"],
        "windows": windows,
        # null here means "no confirmed strength sessions exist". It must never
        # be rendered as 0, which would read as "you trained and did nothing".
        "strength_load": result["windows"]["28"]["strength_load"],
        "strength_state": result["windows"]["28"]["strength_confidence"],
        "assumptions": result["assumptions"],
        "hr_max_supplied": hr_max,
        "hr_max_note": hr_note,
    }


def api_coaching(conn, hr_max, as_of=None):
    """GET /api/coaching - refusal-first result straight from recommend."""
    result = recommend.recommend(conn, as_of=as_of, hr_max=hr_max)
    state = result["state"]
    advisory = result.get("advisory", True)
    return {
        "state": state,
        # A refusal is not a weak recommendation. The dashboard keys its
        # rendering off this flag, so a refusal can never be styled as advice.
        "refused": not advisory,
        "advisory": advisory,
        "blocking_conditions": list(result.get("reasons", [])),
        "rationale": list(result.get("reasons", [])),
        "limitation": result.get("limitation"),
        "evidence": result.get("evidence", {}),
        "disclaimers": result.get("disclaimers", []),
        "available_states": recommend.available_states(),
        "review_summary": _review_summary(conn),
        "version": loadcalc.LOAD_VERSION,
    }


API_ROUTES = {
    # Manual quick-log rows are display-only: they are merged after the
    # canonical query so loadcalc and coaching never count a typed entry as a
    # device activity. In-run fuel is attached last for the same reason: it is
    # context for a human reading the fade, never an input to the load formula.
    # Fade points ride on the same payload: one per run with four usable splits,
    # including runs with no intake entry at all. They stay display-only too and
    # add no fourth route to the pinned API surface.
    "/api/activities": lambda conn, hr, at: fade_points.attach(
        run_fuel.attach(manual_runs.merge(api_activities(conn, hr_max=hr)))),
    "/api/load": lambda conn, hr, at: api_load(conn, hr, as_of=at),
    "/api/coaching": lambda conn, hr, at: api_coaching(conn, hr, as_of=at),
}

TOKEN = ""
PORT = 0
# Interface to bind and the Host-header names we will answer for. Loopback by
# default; main() widens both when asked for a network bind.
BIND_HOST = "127.0.0.1"
ALLOWED_HOSTS = {"127.0.0.1", "localhost"}
last_request: float = time.time()
SYNC_SCRIPT = os.path.join(ROOT, "garmin_sync.py")
IMPORT_SCRIPT = os.path.join(ROOT, "trainloop.py")
EXPORT_REFRESH_SCRIPT = os.path.join(
    ROOT, "deploy", "cloud", "refresh_export.py")
CONTEXT_SCRIPT = os.path.join(ROOT, "build_run_context.py")
CRONOMETER_SYNC_SCRIPT = os.path.join(ROOT, "cronometer_sync.py")
_sync_lock = threading.Lock()
MEGACMD = ""
MEGACMD_REMOTE = "/CoachDashboard"

# Imported for the JSON API. These are the canonical implementations; the
# server must not grow a second parser, a second load formula or a second
# coaching rule, or the dashboard and the CLI would drift apart.
import fade_points         # noqa: E402
import loadcalc            # noqa: E402
import manual_runs         # noqa: E402
import nutrition           # noqa: E402
import recommend           # noqa: E402
import run_fuel            # noqa: E402
import trainingdb          # noqa: E402
import trainloop           # noqa: E402


def _run_step(argv, timeout, label):
    """Run one pipeline step in the repository and capture its tail.

    Every step is a separate process on purpose: the server must not grow a
    second FIT parser or a second import path, so it shells out to the same
    scripts a person would run.
    """
    try:
        proc = subprocess.run([sys.executable] + argv, capture_output=True,
                              text=True, stdin=subprocess.DEVNULL, cwd=ROOT,
                              timeout=timeout)
        lines = [ln for ln in (proc.stdout or "").splitlines() if ln.strip()]
        out = "\n".join(lines[-25:])
        if proc.returncode != 0:
            out += "\n[exit code %d]" % proc.returncode
        return {"ok": proc.returncode == 0, "exit": proc.returncode,
                "output": out[-4000:]}
    except subprocess.TimeoutExpired:
        return {"ok": False, "exit": None,
                "output": "%s ran longer than %ds and was stopped."
                          % (label, timeout)}
    except Exception as exc:
        return {"ok": False, "exit": None,
                "output": "Could not start %s: %r" % (label, exc)}


def _run_sync():
    """Download activities, import them, rebuild the page artifacts, then pull nutrition.

    Downloading and importing are separate steps. garmin_sync.py only writes
    .FIT files; the dashboard, the audit and the supervisor briefs read
    trainloop.db. Running only the download is what let a downloaded run stay
    invisible on the dashboard, so the import always follows.

    The page also reads lap splits from `garmin_export.csv` and archived weather
    from the baked `RUN_CONTEXT`. The nightly loop rebuilds both after its
    import; doing the same here is what makes a daytime phone sync show its
    splits and weather instead of waiting until 04:30 UTC.

    The import is attempted even when the download fails, so any FIT file that
    did arrive (by an earlier run, or by copying one in by hand) is still
    picked up. `ok` covers the two required steps. The export, context and
    Cronometer pulls are best effort and report their own flags, so a weather
    outage cannot turn a successful run import into a failure.
    """
    if not os.path.isfile(SYNC_SCRIPT):
        return {"ok": False, "exit": None,
                "output": "garmin_sync.py not found next to garmin_server.py."}
    if not os.path.isfile(IMPORT_SCRIPT):
        return {"ok": False, "exit": None,
                "output": "trainloop.py not found next to garmin_server.py."}

    download = _run_step([SYNC_SCRIPT], 300, "Garmin sync")
    imported = _run_step([IMPORT_SCRIPT, "bootstrap"], 900, "Database import")
    output = "== Garmin sync ==\n%s\n\n== Database import ==\n%s" % (
        download["output"] or "(no output)",
        imported["output"] or "(no output)")

    # The CSV is the page's split source. Rebuilding it here keeps a just-
    # synced run from appearing with an empty Lap Splits column.
    export_step = None
    if os.path.isfile(EXPORT_REFRESH_SCRIPT):
        export_step = _run_step([EXPORT_REFRESH_SCRIPT], 180,
                                "Export refresh")
        output += "\n\n== Export refresh ==\n%s" % (
            export_step["output"] or "(no output)")

    # Weather is archived at build time, never looked up by the page. The
    # context rebuild resolves the new run's start hour against Open-Meteo and
    # bakes the values into the served page.
    context_step = None
    if os.path.isfile(CONTEXT_SCRIPT):
        context_step = _run_step([CONTEXT_SCRIPT], 300, "Weather context")
        output += "\n\n== Weather context ==\n%s" % (
            context_step["output"] or "(no output)")

    # Nutrition is a separate pull from Cronometer's web export. It is best
    # effort: a missing credential or a Cronometer outage must not turn a
    # successful Garmin sync into a failure. The dedicated status file records
    # the truth, and the output line tells the athlete what happened.
    nutrition_step = None
    if os.path.isfile(CRONOMETER_SYNC_SCRIPT):
        nutrition_step = _run_step([CRONOMETER_SYNC_SCRIPT], 180,
                                   "Cronometer sync")
        output += "\n\n== Cronometer sync ==\n%s" % (
            nutrition_step["output"] or "(no output)")
    result = {
        "ok": download["ok"] and imported["ok"],
        "exit": imported["exit"] if download["ok"] else download["exit"],
        "output": output[-4000:],
        "download_ok": download["ok"],
        "import_ok": imported["ok"],
        "export_ok": (export_step["ok"] if export_step else None),
        "context_ok": (context_step["ok"] if context_step else None),
        "nutrition_ok": (nutrition_step["ok"] if nutrition_step else None),
    }
    # garmin_sync.py reports "Done: N new run(s) downloaded, M already current."
    # The page needs that number to say what the sync did: "complete" alone left
    # the athlete unable to tell a working sync from a no-op.
    m = re.search(r"Done:\s*(\d+)\s+new run", download["output"] or "")
    if m:
        result["new_runs"] = int(m.group(1))
    return result


def fit_names():
    if not os.path.isdir(FIT_DIR):
        return []
    return sorted(
        n for n in os.listdir(FIT_DIR)
        if n.lower().endswith(".fit") and os.path.isfile(os.path.join(FIT_DIR, n))
    )


def _build_cloud_zip(env):
    """Bundle backup.json + dashboard + FIT/CSV + scripts into one offline zip.
    Only fixed, known local files are included; the access token and the
    .garmin_tokens folder are never written into the bundle.
    """
    buf = io.BytesIO()
    name = "coach-dashboard-cloud-%s.zip" % time.strftime("%Y-%m-%d")
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("backup.json", json.dumps(env, indent=2))
        for rel in ("garmin_server.py", "garmin_sync.py", "paths.py",
                    "Coach Dashboard.cmd"):
            p = os.path.join(ROOT, rel)
            if os.path.isfile(p):
                zf.write(p, rel)
        dash = resolve_dashboard_html()
        if os.path.isfile(dash):
            zf.write(dash, "Coach Dashboard v1.1 RESTORED.html")
    # Sleep and HR exports live in the local data directory, not the repo.
    for rel in (SLEEP_CSV, HR_CSV):
        if os.path.isfile(rel):
            zf.write(rel, os.path.basename(rel))
    if os.path.isdir(FIT_DIR):
        for n in fit_names():
            zf.write(os.path.join(FIT_DIR, n), "garmin_fit/" + n)
    return buf.getvalue(), name


def _find_megacmd():
    if MEGACMD:
        return _mega_argv(MEGACMD)
    for name in ("mega-put.exe", "mega-put.cmd", "mega-put"):
        found = shutil.which(name)
        if found:
            return [found]
    bases = [os.environ.get("ProgramFiles(x86)", ""),
             os.environ.get("ProgramFiles", ""),
             os.environ.get("LocalAppData", "")]
    for base in bases:
        if not base:
            continue
        for rel in ("MEGAcmd", os.path.join("Programs", "MEGAcmd")):
            d = os.path.join(base, rel)
            if not os.path.isdir(d):
                continue
            for name in ("mega-put.exe", "MEGAclient.exe"):
                cand = os.path.join(d, name)
                if os.path.isfile(cand):
                    return [cand] if name != "MEGAclient.exe" else [cand, "put"]
    return None


def _mega_argv(exe):
    if "\\" in exe or " " not in exe:
        return [exe]
    try:
        parts = shlex.split(exe)
        if parts:
            return parts
    except Exception:
        pass
    return [exe]


def _is_megaclient(argv):
    return len(argv) >= 1 and os.path.basename(argv[0]).lower() == "megaclient.exe"


def _mc(argv, sub):
    if _is_megaclient(argv):
        return argv[:1] + [sub]
    return None


def _run_mega_put(zip_path, argv):
    try:
        proc = subprocess.run(argv + ["-c", zip_path, MEGACMD_REMOTE],
                              capture_output=True, text=True, timeout=120)
    except Exception as exc:
        return {"ok": False, "detail": "could not start MEGAcmd: %r" % (exc,)}
    tail = ""
    for txt in ((proc.stdout or "").replace("\x00", ""),
                (proc.stderr or "").replace("\x00", "")):
        for ln in txt.splitlines():
            if ln.strip():
                tail = ln.strip()
    return {"ok": proc.returncode == 0, "detail": tail[:300] or "no output"}


# ---------------------------------------------------------------------------
# Network exposure and the mobile (PWA) extras.
# ---------------------------------------------------------------------------

def local_ipv4s():
    """Best-effort list of this machine's non-loopback IPv4 addresses.

    Used to decide which Host headers to answer for when bound to the network.
    The UDP connect names no traffic; it only asks the routing table which local
    address would reach the outside, which is the WiFi address a phone must use.
    """
    ips = set()
    try:
        for info in socket.getaddrinfo(socket.gethostname(), None, socket.AF_INET):
            ips.add(info[4][0])
    except OSError:
        pass
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        try:
            s.connect(("8.8.8.8", 80))
            ips.add(s.getsockname()[0])
        finally:
            s.close()
    except OSError:
        pass
    return sorted(ip for ip in ips if not ip.startswith("127."))


def _host_ok(host_header):
    """Whether to answer for this Host header.

    The name must be one we bound (loopback, or a local IP in network mode) and
    the port must match ours. Requiring the port is the DNS-rebinding defence:
    a hostile page that resolves its own name to 127.0.0.1 still sends its own
    Host, which we do not answer for.
    """
    h = (host_header or "").strip().lower()
    if h.startswith("["):  # bracketed IPv6, e.g. [::1]:24567
        name, _, rest = h[1:].partition("]")
        port = rest.lstrip(":")
    else:
        name, _, port = h.partition(":")
    return port == str(PORT) and name in ALLOWED_HOSTS


# Injected into the served HTML because the dashboard is generated outside this
# repository (it is gitignored), so tags written into the file would be lost on
# the next regeneration. The marker makes the injection idempotent.
PWA_MARK = "coach-pwa"
PWA_HEAD = (
    "<!-- %s -->\n"
    '<link rel="manifest" href="/manifest.webmanifest">\n'
    '<meta name="theme-color" content="#111418">\n'
    '<meta name="mobile-web-app-capable" content="yes">\n'
    '<meta name="apple-mobile-web-app-capable" content="yes">\n'
    '<meta name="apple-mobile-web-app-status-bar-style" content="black-translucent">\n'
    '<meta name="apple-mobile-web-app-title" content="Coach">\n' % PWA_MARK
)
PWA_SCRIPT = (
    "<script>(function(){if('serviceWorker' in navigator){"
    "window.addEventListener('load',function(){"
    "navigator.serviceWorker.register('/sw.js').catch(function(){});});}})();"
    "</script>\n"
)

MANIFEST_JSON = {
    "name": "Coach Dashboard",
    "short_name": "Coach",
    "start_url": "/",
    "scope": "/",
    "display": "standalone",
    "background_color": "#111418",
    "theme_color": "#111418",
    # Android share sheet: a nutrition CSV exported from cronometer.com can be
    # shared straight here, so the athlete never emails a file to himself.
    # Chrome dispatches the POST to the service worker; the server route is the
    # fallback when it is not active yet. iOS has no Web Share Target, so it
    # uses a Shortcut instead.
    "share_target": {
        "action": "/share-target",
        "method": "POST",
        "enctype": "multipart/form-data",
        "params": {
            "files": [{
                "name": "log",
                "accept": ["text/csv", "text/plain", "application/json",
                           ".csv", ".json"],
            }],
        },
    },
}

# Network-first with an offline fallback. The worker keeps the last dashboard
# page and its API data on the device so the app still opens when the laptop (and
# therefore the tunnel) is off. It only ever caches GET responses that were
# already served to a signed-in browser on this device; it never caches POSTs,
# the login page, or a non-2xx origin-outage page. Requires a secure context
# (https via the tunnel, or localhost); over plain http on the LAN the browser
# refuses to register it and the page still works as a live shortcut.
SW_CACHE = "coach-dashboard-v12-blended-flames"
SW_JS = (
    "// Coach Dashboard service worker: network-first with an offline fallback.\n"
    "// It keeps the last dashboard page and its API data on this device so the\n"
    "// app opens when the laptop is off. It only caches GET responses already\n"
    "// served to a signed-in browser here; never POSTs, the login page, or a\n"
    "// non-2xx origin-outage page.\n"
    "const CACHE = '__CACHE__';\n"
    "const SHELL = '/';\n"
    "const MARK = '__MARK__';\n"
    "const SKIP = 'ngrok-skip-browser-warning';\n"
    "self.addEventListener('install', function () { self.skipWaiting(); });\n"
    "self.addEventListener('activate', function (e) {\n"
    "  e.waitUntil((async function () {\n"
    "    const keys = await caches.keys();\n"
    "    await Promise.all(keys.filter(function (k) { return k !== CACHE; })\n"
    "      .map(function (k) { return caches.delete(k); }));\n"
    "    await self.clients.claim();\n"
    "  })());\n"
    "});\n"
    "function withSkip(req) {\n"
    "  try {\n"
    "    const h = new Headers(req.headers); h.set(SKIP, 'true');\n"
    "    return new Request(req, { headers: h });\n"
    "  } catch (e) { return req; }\n"
    "}\n"
    "async function shareTarget(req) {\n"
    "  function done(q) {\n"
    "    return Response.redirect(\n"
    "      new URL('/?shared=' + q, self.location.origin).href, 303);\n"
    "  }\n"
    "  try {\n"
    "    const form = await req.formData();\n"
    "    const file = form.get('log') || form.get('files');\n"
    "    if (!file || typeof file.text !== 'function') { return done('empty'); }\n"
    "    const text = await file.text();\n"
    "    const res = await fetch('/api/nutrition', {\n"
    "      method: 'POST',\n"
    "      headers: { 'Content-Type': 'application/json' },\n"
    "      credentials: 'same-origin',\n"
    "      body: JSON.stringify({ csv: text })\n"
    "    });\n"
    "    return done(res.ok ? 'ok' : 'error');\n"
    "  } catch (e) { return done('error'); }\n"
    "}\n"
    "self.addEventListener('fetch', function (event) {\n"
    "  const req = event.request;\n"
    "  const url = new URL(req.url);\n"
    "  if (req.method === 'POST' && url.pathname === '/share-target') {\n"
    "    event.respondWith(shareTarget(req));\n"
    "    return;\n"
    "  }\n"
    "  if (req.method !== 'GET') return;\n"
    "  if (url.origin !== self.location.origin) return;\n"
    "  const nav = req.mode === 'navigate' || url.pathname === '/';\n"
    "  const isData = url.pathname.indexOf('/api/') === 0\n"
    "    || url.pathname === '/fit-list';\n"
    "  event.respondWith((async function () {\n"
    "    const cache = await caches.open(CACHE);\n"
    "    let fresh = null;\n"
    "    try { fresh = await fetch(nav ? req : withSkip(req)); }\n"
    "    catch (e) { fresh = null; }\n"
    "    if (fresh && (fresh.status === 502 || fresh.status === 503\n"
    "                  || fresh.status === 504)) { fresh = null; }\n"
    "    if (fresh) {\n"
    "      if (nav) {\n"
    "        const text = await fresh.clone().text();\n"
    "        if (text.indexOf(MARK) !== -1) { await cache.put(SHELL, fresh.clone()); }\n"
    "      } else if (isData && fresh.ok) {\n"
    "        await cache.put(req, fresh.clone());\n"
    "      }\n"
    "      return fresh;\n"
    "    }\n"
    "    let cached = await cache.match(req);\n"
    "    if (!cached && nav) { cached = await cache.match(SHELL); }\n"
    "    if (cached) return cached;\n"
    "    return new Response(\n"
    "      'Offline and nothing cached yet - open the dashboard once while online.',\n"
    "      { status: 503, headers: { 'Content-Type': 'text/plain; charset=utf-8' } });\n"
    "  })());\n"
    "});\n"
).replace("__CACHE__", SW_CACHE).replace("__MARK__", PWA_MARK).encode("utf-8")


def inject_pwa(html):
    """Add the manifest link, mobile meta and SW registration to the HTML.

    Idempotent (skips work if the marker is already present) and a no-op on
    bytes that are not UTF-8 HTML, so it can never corrupt a served file.
    """
    try:
        text = html.decode("utf-8")
    except UnicodeDecodeError:
        return html
    if PWA_MARK in text:
        return html
    if "</head>" in text:
        text = text.replace("</head>", PWA_HEAD + "</head>", 1)
    if "</body>" in text:
        text = text.replace("</body>", PWA_SCRIPT + "</body>", 1)
    return text.encode("utf-8")


# The Aurora app is a generated artifact: its run corpus, SUMMARY totals and
# ACWR are baked into the HTML. Serving it unchanged would present a snapshot as
# live. This script replaces the corpus and totals from /api/activities, derives
# ACWR from /api/load, and repaints the training-signal card from /api/coaching.
# It never invents a value: a failed call leaves the committed snapshot in place
# and the badge says the API was unavailable. The generated narrative panels are
# still the committed snapshot; adopting them as the product is a separate task.
AURORA_LIVE_SCRIPT = """
<script>
/* aurora-live-v1: replace the committed snapshot with live API data. */
(function () {
  if (window.__AURORA_LIVE__) { return; }
  window.__AURORA_LIVE__ = true;

  function token() {
    try {
      var q = new URLSearchParams(window.location.search);
      return q.get("tk") || "";
    } catch (e) { return ""; }
  }
  function getJSON(path) {
    var headers = {};
    var t = token();
    if (t) { headers["X-Dash-Token"] = t; }
    return fetch(path, { headers: headers, credentials: "same-origin" })
      .then(function (r) {
        if (!r.ok) { throw new Error(path + " returned HTTP " + r.status); }
        return r.json();
      });
  }
  function pad(n) { return String(n).padStart(2, "0"); }
  function pace(sec) {
    if (!isFinite(sec) || sec <= 0) { return null; }
    var m = Math.floor(sec / 60), s = Math.round(sec % 60);
    if (s === 60) { m += 1; s = 0; }
    return m + ":" + pad(s);
  }
  function hms(sec) {
    if (!isFinite(sec) || sec == null) { return null; }
    sec = Math.round(sec);
    var h = Math.floor(sec / 3600), m = Math.floor((sec % 3600) / 60), s = sec % 60;
    return h ? h + ":" + pad(m) + ":" + pad(s) : m + ":" + pad(s);
  }
  function band(mi) { return mi < 5 ? "SHORT" : (mi <= 9 ? "MEDIUM" : "LONG"); }
  function isoDaysAgo(days) {
    var d = new Date();
    d.setDate(d.getDate() - days);
    return d.toISOString().slice(0, 10);
  }
  function mapRun(a) {
    var mi = Number(a.distance_mi) || 0;
    var sec = Number(a.moving_time_s) || 0;
    var start = String(a.start_local || a.start_utc || "");
    return {
      date: start.slice(0, 10),
      distance: Math.round(mi * 100) / 100,
      time: hms(sec),
      avgHR: a.avg_hr == null ? null : Number(a.avg_hr),
      maxHR: a.max_hr == null ? null : Number(a.max_hr),
      cadence: a.avg_cadence == null ? null : Number(a.avg_cadence),
      maxCadence: a.max_cadence == null ? null : Number(a.max_cadence),
      // The watch's own step total. Null stays null; it is not derived from
      // cadence, because a missing count is not the same as zero steps.
      steps: a.steps == null ? null : Number(a.steps),
      tss: a.training_stress_score == null ? null
        : Number(a.training_stress_score),
      // The watch has no TSS. This is the versioned HR/duration estimate from
      // /api/load, kept under its own name and never presented as Garmin TSS.
      estimatedLoad: a.estimated_run_load == null ? null
        : Number(a.estimated_run_load),
      loadBasis: a.estimated_load_basis || null,
      loadConfidence: a.estimated_load_confidence || null,
      loadVersion: a.estimated_load_version || null,
      avgPace: pace(a.avg_pace_s_per_mi != null ? Number(a.avg_pace_s_per_mi)
        : (mi > 0 ? sec / mi : null)),
      bestPace: a.best_pace_s_per_mi == null ? null
        : pace(Number(a.best_pace_s_per_mi)),
      best5k: a.best_5k_s == null ? null : pace(Number(a.best_5k_s)),
      splits: Array.isArray(a.splits) ? a.splits : [],
      ascent: a.total_ascent_ft == null ? null : Math.round(Number(a.total_ascent_ft)),
      descent: a.total_descent_ft == null ? null : Math.round(Number(a.total_descent_ft)),
      calories: a.calories == null ? null : Number(a.calories),
      laps: a.laps == null ? null : Number(a.laps),
      rpe: a.rpe == null ? null : Number(a.rpe),
      bestLap: null,
      source: a.source_file || "trainloop.db",
      // Typed quick-log rows arrive with source_system "manual"; the feed
      // labels them so a hand-entered run never looks device-recorded.
      manual: a.source_system === "manual",
      // The fuel sidecar is keyed by the canonical activity id when there is
      // one, so the editor must keep the id it was merged against.
      activityId: a.activity_id || null,
      fuel: a.fuel || null,
      // Canonical fade point from /api/activities, present for every run with
      // four usable splits, not only runs that have an intake entry.
      fadePoint: a.fadePoint || null,
      band: band(mi)
    };
  }
  function isRun(a) { return a && a.sport && /run/i.test(String(a.sport)); }
  function applyActivities(payload) {
    // Fade intersections are computed once on the server from the same rows.
    // They are a view of the feed, not a second source of truth, so the page
    // never recomputes statistics from a partially loaded snapshot.
    window.FADE_ANALYSIS = payload.fade_analysis || null;
    window.FADE_POINTS = payload.fade_points || [];
    var runs = (payload.activities || []).filter(isRun).map(mapRun)
      .filter(function (r) { return r.date; })
      .sort(function (a, b) { return a.date.localeCompare(b.date); });
    if (!runs.length) { return false; }
    RUNS.length = 0;
    Array.prototype.push.apply(RUNS, runs);
    var miles = runs.reduce(function (s, r) { return s + (r.distance || 0); }, 0);
    var last = runs[runs.length - 1];
    var since = isoDaysAgo(6);
    var week = runs.filter(function (r) { return r.date >= since; });
    SUMMARY.total_runs = runs.length;
    SUMMARY.total_miles = Math.round(miles * 100) / 100;
    SUMMARY.latest_run_date = last.date;
    SUMMARY.latest_run_distance = last.distance;
    SUMMARY.this_week_miles = Math.round(
      week.reduce(function (s, r) { return s + (r.distance || 0); }, 0) * 100) / 100;
    return true;
  }
  function loadValue(w) {
    if (!w) { return null; }
    return w.combined_load != null ? Number(w.combined_load) : Number(w.value);
  }
  function loadNutrition() {
    return getJSON("/api/nutrition").then(function (p) {
      var days = ((p && p.days) || []).map(function (d) {
        // The committed app's FUEL view reads `kcal`; the API schema is the
        // committed CSV's `calories`. Map at the seam so both stay canonical.
        return {
          date: d.date,
          kcal: d.calories != null ? d.calories : d.kcal,
          protein: d.protein,
          carbs: d.carbs,
          fat: d.fat
        };
      });
      NUTRITION.length = 0;
      Array.prototype.push.apply(NUTRITION, days);
      LIVE.nutrition = true;
      return days.length;
    }, function (e) {
      failures.push(String(e));
      return 0;
    });
  }
  function acwr(load) {
    var w = (load && load.windows) || {};
    var acute = loadValue(w["7d"]);
    var chronic = loadValue(w["28d"]);
    if (!isFinite(acute) || !isFinite(chronic) || chronic <= 0) { return null; }
    return acute / (chronic / 4);
  }
  function esc(s) {
    return String(s == null ? "" : s).replace(/[&<>"]/g, function (c) {
      return { "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;" }[c];
    });
  }
  var LIVE = { activities: false, load: null, coaching: null, nutrition: false };
  var failures = [];
  function paintSignal() {
    var card = document.querySelector("#app .card.signal");
    if (!card || !LIVE.coaching) { return; }
    var c = LIVE.coaching;
    var a = acwr(LIVE.load);
    var refused = !!c.refused;
    // The API state is the truth: confirmation_required is a different refusal
    // from data_insufficient. Masking both as DATA INSUFFICIENT hid the action
    // the athlete needed to take. Refusals keep the warn styling.
    var state = String(c.state || (refused ? "data_insufficient" : "unavailable"))
      .toUpperCase();
    var why = (c.blocking_conditions && c.blocking_conditions.length)
      ? c.blocking_conditions.slice(0, 3).join(" \\u00b7 ")
      : "Coaching state from /api/coaching";
    card.innerHTML =
      '<div class="eyebrow">Training signal</div>' +
      '<h2 class="' + (refused ? "warn" : "good") + '">' + esc(state) + "</h2>" +
      '<p class="sub">' + esc(why) + "</p>" +
      '<span class="pill">ACWR ' + (a == null ? "unavailable" : a.toFixed(2)) +
      " \\u00b7 " + (refused ? "refused" : "live") + " /api/coaching</span>";
  }
  function badge(text, title) {
    // A quiet line under the header. It is in normal flow, so it never
    // covers the header buttons or page content.
    var el = document.getElementById("aurora-live-badge");
    if (!el) {
      el = document.createElement("div");
      el.id = "aurora-live-badge";
      el.style.cssText = "margin:-10px 2px 12px;text-align:right;" +
        "font:10.5px/1.4 system-ui,sans-serif;color:#8fa3bb";
      var host = document.querySelector(".app");
      var top = host && host.querySelector(".top");
      if (host && top && top.nextSibling) {
        host.insertBefore(el, top.nextSibling);
      } else if (host) {
        host.appendChild(el);
      } else {
        document.body.appendChild(el);
      }
    }
    var t = token();
    var href = "/classic" + (t ? "?tk=" + encodeURIComponent(t) : "");
    el.innerHTML = '<span style="color:#10ffa0">\\u25cf</span> LIVE DATA \\u00b7 ' +
      esc(text) + ' \\u00b7 <a style="color:#9fe;text-decoration:underline" href="' +
      esc(href) + '">classic dashboard</a>';
    if (title) { el.title = title; }
  }
  function refresh() {
    if (typeof render === "function") { render(); }
    paintSignal();
  }
  function importNutritionCsv(file) {
    var reader = new FileReader();
    reader.onload = function () {
      var headers = { "Content-Type": "application/json" };
      var t = token();
      if (t) { headers["X-Dash-Token"] = t; }
      var text = String(reader.result || "");
      // Nutrition exports arrive as either CSV or a JSON backup. Send the shape
      // the server expects so it parses and aggregates instead of storing a
      // JSON document as if it were CSV.
      var payload;
      try {
        JSON.parse(text);
        payload = { json: text };
      } catch (e) {
        payload = { csv: text };
      }
      fetch("/api/nutrition", {
        method: "POST",
        headers: headers,
        credentials: "same-origin",
        body: JSON.stringify(payload)
      }).then(function (r) {
        if (!r.ok) { throw new Error("HTTP " + r.status); }
        return r.json();
      }).then(function (res) {
        return loadNutrition().then(function () {
          if (typeof show === "function") {
            show("Nutrition imported: " + (res.upserted || 0) + " days");
          }
          if (typeof navigate === "function") { navigate("#fuel"); }
          else { refresh(); }
        });
      }).catch(function (e) {
        if (typeof show === "function") {
          show("Nutrition import failed: " + e);
        }
        badge("nutrition upload failed", String(e));
      });
    };
    reader.readAsText(file);
  }
  // The committed app imports a nutrition CSV into localStorage only. Replace
  // that handler so the server parses and stores the rows, then re-read the log.
  window.showNutritionHook = function () {
    var box = document.getElementById("nutrition-hook");
    if (!box) { return; }
    box.hidden = false;
    box.innerHTML = '<p class="sub">Loading setup...</p>';
    getJSON("/api/nutrition/hook-info").then(function (info) {
      window.__nutritionHook = info;
      var origin = window.location.origin;
      var local = origin.indexOf("//localhost") >= 0 ||
        origin.indexOf("//127.0.0.1") >= 0;
      var note = local
        ? '<p class="sub"><b>Heads up:</b> you are viewing this on the laptop at a local address. Open the public dashboard URL on your phone and tap <b>Set up automatic upload</b> there, then copy the URL and token from that page.</p>'
        : "";
      var last = info.last_received
        ? "Last upload: <b>" + esc(info.last_received) + "</b> &middot; " +
          esc(info.managed_days || 0) + " day(s) stored"
        : "No uploads received yet.";
      var inputStyle = "width:100%;margin-top:4px;padding:8px;border-radius:8px;border:1px solid #2a3038;background:#0d1014;color:#e8edf2";
      box.innerHTML =
        '<p class="sub">' + last + "</p>" + note +
        '<label class="sub" style="display:block;margin-top:10px">Webhook URL' +
          '<input id="nutrition-hook-url" value="' + esc(origin + info.path) +
          '" style="' + inputStyle + '"></label>' +
        '<label class="sub" style="display:block;margin-top:10px">Header name' +
          '<input value="' + esc(info.header) + '" readonly style="' +
          inputStyle + '"></label>' +
        '<label class="sub" style="display:block;margin-top:10px">Header value' +
          '<input id="nutrition-hook-token" value="' + esc(info.token) +
          '" readonly style="' + inputStyle + '"></label>' +
        '<div style="display:flex;gap:8px;flex-wrap:wrap;margin-top:10px">' +
          '<button class="btn ghost" onclick="copyNutritionHook(&apos;url&apos;)">Copy URL</button>' +
          '<button class="btn ghost" onclick="copyNutritionHook(&apos;token&apos;)">Copy token</button>' +
        "</div>" +
        '<ol class="sub" style="margin-top:14px;padding-left:18px;line-height:1.6">' +
          "<li>Install <b>HC Webhook</b> from the <a href='https://play.google.com/store/apps/details?id=com.hcwebhook.app' target='_blank' rel='noopener noreferrer'>Play Store</a> (about $14.99, one-time). There is no free store listing, and sideloading an APK is not required or recommended.</li>" +
          "<li>In HC Webhook: <b>Data Types</b> &rarr; enable <b>Nutrition</b> and grant Health Connect read access. Set its resolution to <b>Daily</b>.</li>" +
          "<li>In HC Webhook: <b>Webhooks</b> &rarr; add a JSON webhook with the URL above and a custom header <b>" +
            esc(info.header) + "</b> set to the token above.</li>" +
          "<li>Set a sync interval (15 minutes is the minimum) or add its Quick Settings tile for a one-tap sync.</li>" +
          "<li>In Cronometer (Android app): <b>More</b> &rarr; <b>Connect Apps &amp; Devices</b> &rarr; <b>Health Connect</b> &rarr; <b>Sync with Health Connect</b>, and allow Cronometer to <b>write food</b>.</li>" +
        "</ol>" +
        '<p class="sub">Keep the bridge on <b>Local time</b> so meals land on the right day. ' +
          "The manual import below still works as a fallback.</p>";
    }, function (e) {
      box.innerHTML = '<p class="sub">Could not load setup: ' +
        esc(String(e)) + "</p>";
    });
  };
  window.copyNutritionHook = function (which) {
    var input = document.getElementById(
      which === "url" ? "nutrition-hook-url" : "nutrition-hook-token");
    var text = input ? input.value : "";
    if (!text) { return; }
    function done() {
      if (typeof show === "function") { show("Copied"); }
    }
    if (navigator.clipboard && navigator.clipboard.writeText) {
      navigator.clipboard.writeText(text).then(done, function () {});
    } else if (input) {
      input.focus();
      input.select();
      try { document.execCommand("copy"); done(); } catch (e) {}
    }
  };
  window.importCSV = function (event) {
    var file = event.target.files && event.target.files[0];
    if (!file) { return; }
    importNutritionCsv(file);
  };
  // A snapshot of /api/activities embedded by the server lets the first paint
  // show the real run list, not the older committed corpus. The network
  // collect() below still runs and refreshes with the newest data.
  var __snap = window.__AURORA_SNAPSHOT__;
  if (__snap && __snap.activities) {
    try {
      if (applyActivities(__snap)) { LIVE.activities = true; refresh(); }
    } catch (e) {}
    window.__AURORA_SNAPSHOT__ = null;
  }
  badge("connecting", "");
  function collect() {
    failures = [];
    return Promise.all([
      getJSON("/api/activities").then(function (p) {
        LIVE.activities = applyActivities(p);
      }, function (e) { failures.push(String(e)); }),
      getJSON("/api/load").then(function (p) {
        LIVE.load = p;
        var a = acwr(p);
        if (a != null) { COACH.acwr = a; }
      }, function (e) { failures.push(String(e)); }),
      getJSON("/api/coaching").then(function (p) {
        LIVE.coaching = p;
      }, function (e) { failures.push(String(e)); }),
      loadNutrition()
    ]);
  }
  function announce() {
    var missing = [];
    if (!LIVE.activities) { missing.push("activities"); }
    if (!LIVE.load) { missing.push("load"); }
    if (!LIVE.coaching) { missing.push("coaching"); }
    if (!LIVE.nutrition) { missing.push("nutrition"); }
    if (failures.length) {
      badge("partial live data (" + missing.join(", ") + " unavailable)",
            failures.join("; "));
    } else {
      badge("live activity, load, coaching and nutrition data", "");
    }
  }
  // The Sync Garmin button and the nutrition importer both call these, so the
  // page redraws from the server instead of trusting the browser's own copy.
  window.auroraReloadNutrition = function () {
    return loadNutrition().then(function () { refresh(); });
  };
  window.auroraReloadAll = function () {
    return collect().then(function () {
      announce();
      refresh();
    });
  };
  window.auroraReloadAll();
  window.addEventListener("hashchange", function () {
    setTimeout(paintSignal, 0);
  });
})();
</script>
"""


def inject_aurora_live(html):
    """Add the live-data bootstrap to the Aurora dashboard.

    Idempotent (skips work if the marker is already present) and a no-op on
    bytes that are not UTF-8 HTML, so it can never corrupt the served file.
    """
    try:
        text = html.decode("utf-8")
    except UnicodeDecodeError:
        return html
    if os.path.exists(CHART_FILE):
        text = text.replace(CHART_CDN, "/vendor/chart.umd.min.js")
    if AURORA_LIVE_MARK in text:
        return text.encode("utf-8")
    if "</body>" in text:
        text = text.replace("</body>", AURORA_LIVE_SCRIPT + "</body>", 1)
    else:
        text = text + AURORA_LIVE_SCRIPT
    return text.encode("utf-8")


def _aurora_activities_payload():
    """Run the same route as GET /api/activities for page embedding."""
    route = API_ROUTES.get("/api/activities")
    if route is None:
        return None
    conn = None
    try:
        conn = trainingdb.connect()
        hr_max = trainloop._hr_max()
        return route(conn, hr_max, None)
    finally:
        if conn is not None:
            conn.close()


def inject_aurora_snapshot(html):
    """Embed the live activities payload ahead of the live bootstrap script.

    The first paint then shows the same run count the API returns instead of
    the older snapshot baked into the committed HTML. Any failure leaves the
    page untouched, so the client still loads live data the usual way.
    Idempotent via AURORA_SNAPSHOT_MARK.
    """
    try:
        text = html.decode("utf-8")
    except UnicodeDecodeError:
        return html
    if AURORA_SNAPSHOT_MARK in text or AURORA_LIVE_SCRIPT not in text:
        return html
    try:
        payload = _aurora_activities_payload()
    except Exception as exc:
        sys.stderr.write("aurora snapshot skipped: %s: %s\n"
                         % (type(exc).__name__, exc))
        return html
    if not payload:
        return html
    data = json.dumps(payload, separators=(",", ":")).replace("<", "\\u003c")
    tag = ("<!-- %s -->\n<script>window.__AURORA_SNAPSHOT__=%s;</script>\n"
           % (AURORA_SNAPSHOT_MARK, data))
    text = text.replace(AURORA_LIVE_SCRIPT, tag + AURORA_LIVE_SCRIPT, 1)
    return text.encode("utf-8")


CLASSIC_SESSION_MARK = "coach-classic-session"
CLASSIC_SESSION_SCRIPT = (
    "<!-- %s -->\n"
    "<script>(function(){try{"
    # The classic page reads its token from ?tk= and refuses to call /sync
    # without one, even when the login or local cookie already authorises the
    # request. Give it a harmless placeholder in the query string instead of
    # the real token: the server still checks the cookie, so nothing secret is
    # written into the URL, history or a tunnel log.
    "if(new URLSearchParams(location.search).get('tk')){return;}"
    "var u=new URL(location.href);u.searchParams.set('tk','session');"
    "history.replaceState(null,'',u);"
    "}catch(e){}})();</script>\n" % CLASSIC_SESSION_MARK
)


def inject_classic_session(html):
    """Let the classic page use its cookie session instead of a ?tk= secret."""
    try:
        text = html.decode("utf-8")
    except UnicodeDecodeError:
        return html
    if CLASSIC_SESSION_MARK in text:
        return html
    if "</body>" in text:
        text = text.replace("</body>", CLASSIC_SESSION_SCRIPT + "</body>", 1)
    else:
        text = text + CLASSIC_SESSION_SCRIPT
    return text.encode("utf-8")


# ---------------------------------------------------------------------------
# Password login.
#
# The dashboard can be reached from outside the LAN through a tunnel, where the
# URL is not a secret. A shared password then gates the page and every data
# route; a correct login sets a signed session cookie. The local ?tk= URL and
# the X-Dash-Token header keep working, so desktop use is unchanged.
#
# The password is stored only as a salted PBKDF2 hash, the cookie is an HMAC
# over its own expiry, and neither the password nor a filesystem path is ever
# written to a response.
# ---------------------------------------------------------------------------

AUTH_FILE = os.path.join(DATA_DIR, ".coach_dash_auth")
SESSION_KEY_FILE = os.path.join(DATA_DIR, ".coach_dash_sessionkey")
SESSION_COOKIE = "dash_session"
# The dashboard is served by this server, so it can hand the browser a
# same-site session instead of relying on the ?tk= URL surviving a bookmark,
# a PWA launch or a restart. HttpOnly keeps it away from page scripts and
# SameSite=Strict keeps a cross-site POST from carrying it, so the token gate
# still blocks CSRF while a bare http://127.0.0.1:PORT/ works.
LOCAL_COOKIE = "dash_local"
LOCAL_COOKIE_TTL = 30 * 24 * 3600
SESSION_TTL = 30 * 24 * 3600
PBKDF2_ROUNDS = 200000
LOGIN_THROTTLE_AFTER = 10
LOGIN_THROTTLE_SECONDS = 30
_login_failures = 0
_login_lock_until = 0.0


def hash_password(password, salt=None):
    """Salted PBKDF2-SHA256 digest, stored as "<salt-hex>$<digest-hex>"."""
    if salt is None:
        salt = secrets.token_bytes(16)
    dk = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt,
                             PBKDF2_ROUNDS)
    return salt.hex() + "$" + dk.hex()


def verify_password(password, stored):
    try:
        salt_hex, digest_hex = stored.split("$", 1)
        salt = bytes.fromhex(salt_hex)
    except (ValueError, AttributeError):
        return False
    dk = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt,
                             PBKDF2_ROUNDS)
    return hmac.compare_digest(dk.hex(), digest_hex)


def set_password(password):
    try:
        with open(AUTH_FILE, "w", encoding="utf-8") as fh:
            fh.write(hash_password(password))
        return True
    except OSError:
        return False


def load_password_hash():
    try:
        with open(AUTH_FILE, "r", encoding="utf-8") as fh:
            return fh.read().strip()
    except OSError:
        return ""


def load_or_make_session_key():
    try:
        with open(SESSION_KEY_FILE, "r", encoding="utf-8") as fh:
            key = fh.read().strip()
            if key:
                return key
    except OSError:
        pass
    key = secrets.token_hex(32)
    try:
        with open(SESSION_KEY_FILE, "w", encoding="utf-8") as fh:
            fh.write(key)
    except OSError:
        pass
    return key


def make_session(now=None):
    exp = int((time.time() if now is None else now) + SESSION_TTL)
    msg = str(exp)
    sig = hmac.new(SESSION_KEY.encode("utf-8"), msg.encode("utf-8"),
                   hashlib.sha256).hexdigest()
    return msg + "." + sig


def session_valid(value, now=None):
    try:
        msg, sig = value.split(".", 1)
        exp = int(msg)
    except (ValueError, AttributeError):
        return False
    if exp < (time.time() if now is None else now):
        return False
    expected = hmac.new(SESSION_KEY.encode("utf-8"), msg.encode("utf-8"),
                        hashlib.sha256).hexdigest()
    return hmac.compare_digest(sig, expected)


LOGIN_PAGE = """<!doctype html>
<html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Coach Dashboard - sign in</title>
<style>
body{font:16px/1.5 system-ui,-apple-system,"Segoe UI",Roboto,sans-serif;
background:#111418;color:#e7eaee;margin:0;display:flex;min-height:100vh;
align-items:center;justify-content:center}
form{background:#1a1f26;padding:28px 26px;border-radius:14px;width:min(90vw,320px);
box-shadow:0 8px 30px rgba(0,0,0,.45)}
h1{font-size:18px;margin:0 0 14px}
input{width:100%;box-sizing:border-box;padding:12px;border-radius:8px;
border:1px solid #333c47;background:#0e1116;color:#e7eaee;font-size:16px}
button{margin-top:14px;width:100%;padding:12px;border:0;border-radius:8px;
background:#3b82f6;color:#fff;font-size:16px;font-weight:600}
.err{color:#f87171;font-size:14px;margin:0 0 10px}
</style></head><body>
<form method="post" action="/login">
<h1>Coach Dashboard</h1>
{error}<input name="password" type="password" placeholder="Password"
 autocomplete="current-password" autofocus required>
<button type="submit">Sign in</button>
</form></body></html>"""


def login_page(error=""):
    err = '<p class="err">%s</p>' % error if error else ""
    return LOGIN_PAGE.replace("{error}", err).encode("utf-8")


def multipart_file_text(body, content_type):
    """Return the text of the first file part in a multipart/form-data body.

    The Android share target posts the nutrition CSV as a file part. ``cgi`` was
    removed in Python 3.13, so this parses just enough of the format: find the
    boundary, split the parts, and take the first one that carries a filename.
    Returns None for anything it does not recognise rather than guessing.
    """
    match = re.search(r'boundary=(?:"([^"]+)"|([^;]+))', content_type or "")
    if not match:
        return None
    boundary = (match.group(1) or match.group(2)).strip()
    if not boundary:
        return None
    delimiter = b"--" + boundary.encode("utf-8")
    for part in body.split(delimiter):
        if b"\r\n\r\n" in part:
            head, data = part.split(b"\r\n\r\n", 1)
        elif b"\n\n" in part:
            head, data = part.split(b"\n\n", 1)
        else:
            continue
        if b"filename=" not in head:
            continue
        # Only the CRLF that precedes the next boundary belongs to the
        # envelope. The file's own trailing newline is content.
        if data.endswith(b"\r\n"):
            data = data[:-2]
        elif data.endswith(b"\n"):
            data = data[:-1]
        try:
            return data.decode("utf-8-sig")
        except UnicodeDecodeError:
            return None
    return None


class Handler(BaseHTTPRequestHandler):
    server_version = ""
    sys_version = ""

    def _cookie_value(self, name):
        for piece in self.headers.get("Cookie", "").split(";"):
            key, _, value = piece.strip().partition("=")
            if key == name:
                return value
        return None

    def _is_authed(self, query=None):
        """True for the local token (header, ?tk= or local cookie) or a login."""
        if TOKEN and self.headers.get("X-Dash-Token", None) == TOKEN:
            return True
        if TOKEN and query and query.get("tk") == TOKEN:
            return True
        if TOKEN:
            cookie = self._cookie_value(LOCAL_COOKIE) or ""
            # Compare bytes so a non-ASCII Cookie header cannot raise and turn
            # a refused request into a 500.
            if hmac.compare_digest(cookie.encode("utf-8", "replace"),
                                   TOKEN.encode("utf-8")):
                return True
        if REQUIRE_LOGIN:
            value = self._cookie_value(SESSION_COOKIE)
            if value and session_valid(value):
                return True
        return False

    def _cookie_attrs(self, max_age):
        attrs = "Path=/; HttpOnly; SameSite=Lax; Max-Age=%d" % max_age
        # Behind a TLS-terminating tunnel the cookie must be Secure; over plain
        # LAN http, marking it Secure would stop the browser storing it at all.
        if self.headers.get("X-Forwarded-Proto", "").lower() == "https":
            attrs += "; Secure"
        return attrs

    def _local_cookie(self):
        """Cookie handed to the page so a bare / can reach the token routes.

        SameSite=Strict is deliberate: a cross-site POST must not carry it, so
        the CSRF protection of the token gate survives. HttpOnly means page
        script cannot read the token back out of the cookie.
        """
        attrs = ("Path=/; HttpOnly; SameSite=Strict; Max-Age=%d"
                 % LOCAL_COOKIE_TTL)
        if self.headers.get("X-Forwarded-Proto", "").lower() == "https":
            attrs += "; Secure"
        return "%s=%s; %s" % (LOCAL_COOKIE, TOKEN, attrs)

    def _redirect(self, location, set_cookie=None):
        try:
            self.send_response(303)
            self.send_header("Location", location)
            if set_cookie is not None:
                self.send_header("Set-Cookie", set_cookie)
            self.send_header("Content-Length", "0")
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
        except Exception:
            pass

    def _handle_login(self):
        global _login_failures, _login_lock_until
        if not REQUIRE_LOGIN:
            return self._redirect("/")
        now = time.time()
        if now < _login_lock_until:
            return self._deny(429, "too many attempts; wait a moment")
        try:
            length = int(self.headers.get("Content-Length") or "0")
        except ValueError:
            length = 0
        if length < 0 or length > 8192:
            return self._deny(413, "payload too large")
        body = self.rfile.read(length).decode("utf-8", "replace")
        fields = {k: v[0] for k, v in urllib.parse.parse_qs(body).items() if v}
        if verify_password(fields.get("password", ""), PASSWORD_HASH):
            _login_failures = 0
            cookie = "%s=%s; %s" % (SESSION_COOKIE, make_session(now),
                                    self._cookie_attrs(SESSION_TTL))
            return self._redirect("/", set_cookie=cookie)
        _login_failures += 1
        if _login_failures >= LOGIN_THROTTLE_AFTER:
            _login_lock_until = now + LOGIN_THROTTLE_SECONDS
            _login_failures = 0
        return self._send(401, login_page("Wrong password."),
                          "text/html; charset=utf-8")

    def _handle_share_target(self):
        """POST /share-target - the Android share-sheet fallback.

        The service worker normally intercepts this and posts JSON, but on the
        very first share (before the worker is active) the browser sends the
        multipart form here instead. Both paths end in the same parser.
        """
        try:
            length = int(self.headers.get("Content-Length") or "0")
        except ValueError:
            length = 0
        if length < 1 or length > 5 * 1024 * 1024:
            return self._redirect("/?shared=error")
        text = multipart_file_text(self.rfile.read(length),
                                   self.headers.get("Content-Type"))
        if not text:
            return self._redirect("/?shared=empty")
        try:
            days = nutrition.parse_export(text)
            nutrition.upsert_days(days)
        except (nutrition.NutritionError, OSError):
            return self._redirect("/?shared=error")
        return self._redirect("/?shared=ok")

    def _handle_nutrition_post(self):
        """POST /api/nutrition - validate and upsert daily nutrition totals.

        Accepts either the app's queued shape ``{"days": [...]}`` or a raw
        nutrition CSV export ``{"csv": "..."}`` (Cronometer or CalTrak). The CSV
        path exists so aggregation happens on the server, not only in the
        browser. Repeating a date updates that day's row instead of appending a
        duplicate.
        """
        try:
            length = int(self.headers.get("Content-Length") or "0")
        except ValueError:
            length = 0
        if length < 1 or length > 2 * 1024 * 1024:
            return self._send_json(413, {
                "error": "nutrition payload must be 1..2097152 bytes"})
        try:
            body = json.loads(self.rfile.read(length).decode("utf-8"))
        except Exception:
            return self._send_json(400, {"error": "body must be JSON"})
        if not isinstance(body, dict):
            return self._send_json(400, {
                "error": "body must be a JSON object"})
        try:
            if "csv" in body:
                if not isinstance(body["csv"], str):
                    raise nutrition.NutritionError("'csv' must be a string")
                days = nutrition.parse_export(body["csv"])
                result = nutrition.upsert_days(days)
            elif "json" in body or "backup" in body:
                days = nutrition.parse_caltrak_json(
                    body.get("json", body.get("backup")))
                result = nutrition.upsert_days(days)
            elif isinstance(body.get("days"), list):
                result = nutrition.upsert_days(body["days"])
            else:
                # A CalTrak JSON backup POSTed directly, with no wrapper key.
                days = nutrition.parse_caltrak_json(body)
                result = nutrition.upsert_days(days)
        except nutrition.NutritionError as exc:
            return self._send_json(400, {
                "error": "invalid nutrition payload",
                "detail": str(exc),
            })
        except OSError:
            return self._send_json(500, {
                "error": "could not write nutrition log"})
        return self._send_json(200, result)

    def _handle_manual_run_post(self):
        """POST /api/runs - store one typed run, and its intake, from the form.

        The quick log used to write only to localStorage, so the entry
        disappeared on the next reload and never reached the server. It is
        stored in the local manual-run sidecar and merged into
        /api/activities for display; it is deliberately not a canonical
        device activity, so load and coaching do not count it.

        An optional ``fuel`` object is written to the run_fuel sidecar in the
        same request. That is what makes a hand-entered run editable as one
        record: distance and fuel are saved together. The date is the identity
        of a manual run, so the server overwrites the client's fuel key with
        the canonical ``manual:YYYY-MM-DD`` id instead of trusting the form.
        """
        try:
            length = int(self.headers.get("Content-Length") or "0")
        except ValueError:
            length = 0
        if length < 1 or length > manual_runs.MAX_BODY:
            return self._send_json(413, {
                "error": "run payload must be 1..%d bytes"
                         % manual_runs.MAX_BODY})
        try:
            body = json.loads(self.rfile.read(length).decode("utf-8"))
        except Exception:
            return self._send_json(400, {"error": "body must be JSON"})

        # Validate both halves before writing either one. A bad fuel row must
        # not leave a freshly saved run whose intake silently failed.
        try:
            canonical = manual_runs.normalize(body)
        except manual_runs.ManualRunError as exc:
            return self._send_json(400, {
                "error": "invalid run payload",
                "detail": str(exc),
            })

        fuel_body = body.get("fuel")
        prepared_fuel = None
        delete_fuel = False
        if fuel_body is not None:
            if not isinstance(fuel_body, dict):
                return self._send_json(400, {
                    "error": "invalid fuel payload",
                    "detail": "fuel must be a JSON object",
                })
            delete_fuel = bool(fuel_body.get("delete"))
            if not delete_fuel:
                candidate = dict(fuel_body)
                candidate["date"] = canonical["date"]
                candidate["activity_id"] = canonical["activity_id"]
                try:
                    prepared_fuel = run_fuel.normalize_entry(candidate)
                except run_fuel.FuelError as exc:
                    return self._send_json(400, {
                        "error": "invalid fuel payload",
                        "detail": str(exc),
                    })

        try:
            row = manual_runs.upsert(body)
        except manual_runs.ManualRunError as exc:
            return self._send_json(400, {
                "error": "invalid run payload",
                "detail": str(exc),
            })
        except OSError:
            return self._send_json(500, {
                "error": "could not write the manual run log"})

        fuel_result = None
        if fuel_body is not None:
            try:
                if delete_fuel:
                    run_fuel.delete(row["date"], row["activity_id"])
                    fuel_result = {"deleted": True}
                else:
                    fuel_result = run_fuel.upsert(prepared_fuel)
            except OSError:
                return self._send_json(500, {
                    "error": "could not write the run's fuel"})
        return self._send_json(200, {
            "ok": True, "activity": row, "fuel": fuel_result})

    def _handle_fuel_post(self):
        """POST /api/fuel - store or clear one run's in-run intake.

        The editor sends the whole entry, not a patch: the athlete sees every
        event at once, so replacing the list is what the form means. A body
        with ``delete`` set removes the entry instead. Intake is athlete data
        in a local sidecar; it never becomes a training-load input.
        """
        try:
            length = int(self.headers.get("Content-Length") or "0")
        except ValueError:
            length = 0
        if length < 1 or length > run_fuel.MAX_BODY:
            return self._send_json(413, {
                "error": "fuel payload must be 1..%d bytes"
                         % run_fuel.MAX_BODY})
        try:
            body = json.loads(self.rfile.read(length).decode("utf-8"))
        except Exception:
            return self._send_json(400, {"error": "body must be JSON"})
        if not isinstance(body, dict):
            return self._send_json(400, {
                "error": "invalid fuel payload",
                "detail": "body must be a JSON object",
            })

        if body.get("delete"):
            date = str(body.get("date") or "").strip()
            if not date:
                return self._send_json(400, {
                    "error": "invalid fuel payload",
                    "detail": "date is required to delete",
                })
            try:
                removed = run_fuel.delete(
                    date, body.get("activity_id") or None)
            except OSError:
                return self._send_json(500, {
                    "error": "could not write the fuel log"})
            return self._send_json(200, {"ok": True, "removed": removed})

        try:
            entry = run_fuel.upsert(body)
        except run_fuel.FuelError as exc:
            return self._send_json(400, {
                "error": "invalid fuel payload",
                "detail": str(exc),
            })
        except OSError:
            return self._send_json(500, {
                "error": "could not write the fuel log"})
        return self._send_json(200, {"ok": True, "entry": entry})

    def _handle_nutrition_hook(self):
        """POST /api/nutrition/hook - the phone bridge's token-only endpoint.

        HC Webhook posts from Android with no dashboard session, so this route
        authenticates with a dedicated secret header instead of the login
        cookie. The secret is separate from the dashboard token: it can be
        rotated by deleting ``nutrition_log.hook-token`` and it grants access
        to nothing else. The body is a Health Connect JSON payload.
        """
        supplied = (self.headers.get("X-Nutrition-Token") or "").strip()
        if not supplied:
            auth = self.headers.get("Authorization", "")
            if auth.lower().startswith("bearer "):
                supplied = auth[7:].strip()
        expected = nutrition.load_or_make_hook_token()
        if not supplied or not hmac.compare_digest(supplied, expected):
            return self._send_json(401, {
                "error": "missing or wrong nutrition token"})
        try:
            length = int(self.headers.get("Content-Length") or "0")
        except ValueError:
            length = 0
        if length < 1 or length > 8 * 1024 * 1024:
            return self._send_json(413, {
                "error": "nutrition payload must be 1..8388608 bytes"})
        try:
            body = json.loads(self.rfile.read(length).decode("utf-8"))
        except Exception:
            return self._send_json(400, {"error": "body must be JSON"})
        try:
            result = nutrition.ingest_health_connect(body)
        except nutrition.NutritionError as exc:
            return self._send_json(400, {
                "error": "invalid health connect payload",
                "detail": str(exc),
            })
        except OSError:
            return self._send_json(500, {
                "error": "could not write nutrition log"})
        return self._send_json(200, {"ok": True, **result})

    def _deny(self, code, reason):
        try:
            payload = reason.encode("utf-8", "replace")
            self.send_response(code)
            self.send_header("Content-Type", "text/plain; charset=utf-8")
            self.send_header("Content-Length", str(len(payload)))
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("Cross-Origin-Resource-Policy", "same-origin")
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(payload)
        except Exception:
            pass

    def _drain_body(self, cap=64 * 1024):
        """Discard a small request body before refusing the request.

        Closing a socket with unread request bytes makes Windows send RST, and
        the client then reports a connection abort instead of the 403. That is
        how a token refusal turned into a bare network error in the page and a
        flaky test here. Bounded so a huge body cannot stall the handler, and
        time-limited so a client that declares a length and sends nothing does
        not hold a thread open.
        """
        try:
            length = int(self.headers.get("Content-Length") or "0")
        except (TypeError, ValueError):
            return
        if length <= 0 or length > cap:
            return
        try:
            self.connection.settimeout(2)
            self.rfile.read(length)
        except OSError:
            pass

    def _send(self, code, body, ctype, set_cookie=None):
        try:
            self.send_response(code)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("Cross-Origin-Resource-Policy", "same-origin")
            self.send_header("Cache-Control", "no-store")
            if set_cookie is not None:
                self.send_header("Set-Cookie", set_cookie)
            self.end_headers()
            self.wfile.write(body)
        except Exception:
            pass

    def _send_json(self, code, payload):
        """Send a JSON body with the same hardening as _send.

        Errors go through here too, so an API failure is always parseable JSON
        rather than a traceback or an HTML error page.
        """
        try:
            body = json.dumps(payload, default=str).encode("utf-8")
        except (TypeError, ValueError):
            body = json.dumps(
                {"error": "unserializable response"}).encode("utf-8")
            code = 500
        return self._send(code, body, "application/json; charset=utf-8")

    def _api(self, path, query):
        """Dispatch one /api/ route.

        Opens the database per request and closes it in a finally, so a browser
        hitting refresh in a loop cannot leak handles.
        """
        route = API_ROUTES.get(path)
        if route is None:
            return self._send_json(404, {
                "error": "unknown endpoint",
                "path": path,
                "available": sorted(API_ROUTES),
            })
        # Reject unknown query parameters rather than ignoring a typo, which
        # would otherwise look like a filter that silently did nothing.
        for key in query:
            if key not in ("as_of",):
                return self._send_json(400, {
                    "error": "unsupported query parameter",
                    "parameter": key,
                    "supported": ["as_of"],
                })
        as_of = query.get("as_of")
        if as_of is not None:
            try:
                datetime.datetime.strptime(as_of, "%Y-%m-%dT%H:%M:%SZ")
            except ValueError:
                return self._send_json(400, {
                    "error": "as_of must be UTC ISO-8601, e.g. "
                             "2026-10-04T00:00:00Z",
                    "as_of": as_of,
                })

        conn = None
        try:
            conn = trainingdb.connect()
            hr_max = trainloop._hr_max()
            payload = route(conn, hr_max, as_of)
        except Exception as exc:
            # Log locally, return nothing identifying. A traceback or a
            # filesystem path in a browser is an information leak.
            sys.stderr.write("api %s failed: %s: %s\n"
                             % (path, type(exc).__name__, exc))
            return self._send_json(500, {
                "error": "internal error",
                "endpoint": path,
            })
        finally:
            if conn is not None:
                conn.close()
        return self._send_json(200, payload)

    def _send_zip(self, payload, filename):
        try:
            self.send_response(200)
            self.send_header("Content-Type", "application/zip")
            self.send_header("Content-Length", str(len(payload)))
            self.send_header("Content-Disposition",
                             'attachment; filename="%s"' % filename)
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("Cross-Origin-Resource-Policy", "same-origin")
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(payload)
        except Exception:
            pass

    def do_GET(self):
        global last_request
        last_request = time.time()
        if not _host_ok(self.headers.get("Host", "")):
            return self._deny(403, "forbidden host")
        parts = urllib.parse.urlsplit(self.path)
        path = urllib.parse.unquote(parts.path)
        if path == "/ping":
            return self._send(200, b"coach-dashboard", "text/plain; charset=utf-8")
        if path == "/manifest.webmanifest":
            # Fetched by the browser itself, with no X-Dash-Token, so it lives
            # above the token gate like /ping. It carries app metadata only.
            body = json.dumps(MANIFEST_JSON).encode("utf-8")
            return self._send(200, body, "application/manifest+json; charset=utf-8")
        if path == "/sw.js":
            # Also browser-initiated and token-free. Network-first with an
            # offline fallback; see SW_JS.
            return self._send(200, SW_JS, "text/javascript; charset=utf-8")
        if path == "/vendor/chart.umd.min.js":
            # The browser fetches this with no token header, so it lives above
            # the gate like the manifest and worker. Vendored, not a CDN.
            try:
                with open(CHART_FILE, "rb") as fh:
                    return self._send(200, fh.read(),
                                      "text/javascript; charset=utf-8")
            except OSError:
                return self._deny(404, "chart.js is not vendored")
        if path == "/login":
            if not REQUIRE_LOGIN:
                return self._redirect("/")
            query = {k: v[0] for k, v in
                     urllib.parse.parse_qs(parts.query).items() if v}
            if self._is_authed(query):
                return self._redirect("/")
            return self._send(200, login_page(), "text/html; charset=utf-8")
        if path == "/logout":
            return self._redirect(
                "/login",
                set_cookie="%s=; Path=/; HttpOnly; SameSite=Lax; Max-Age=0"
                           % SESSION_COOKIE)
        if path in ("/", "/index.html", "/favicon.ico"):
            query = {k: v[0] for k, v in
                     urllib.parse.parse_qs(parts.query).items() if v}
            if REQUIRE_LOGIN and not self._is_authed(query):
                return self._redirect("/login")
            # Aurora is the dashboard now. The local page is only a fallback
            # for a clean checkout without the committed app, so `/` never
            # 404s; the old page keeps its own address at /classic.
            #
            # The page is served here, so this is also where the browser gets
            # its same-site session cookie. Without it, opening the PWA
            # (start_url "/") or a bookmark dropped the ?tk= query and every
            # data call, including Sync Garmin, answered 403.
            cookie = (self._local_cookie()
                      if TOKEN and not REQUIRE_LOGIN else None)
            src = resolve_aurora_html()
            if src:
                try:
                    with open(src, "rb") as fh:
                        return self._send(
                            200,
                            inject_pwa(inject_aurora_snapshot(
                                inject_aurora_live(fh.read()))),
                            "text/html; charset=utf-8",
                            set_cookie=cookie)
                except OSError:
                    pass
            try:
                with open(resolve_dashboard_html(), "rb") as fh:
                    return self._send(200, inject_pwa(fh.read()),
                                      "text/html; charset=utf-8",
                                      set_cookie=cookie)
            except OSError:
                return self._deny(404, "dashboard html not found")
        if path in ("/classic", "/classic/"):
            # The pre-Aurora dashboard, kept at its own address.
            query = {k: v[0] for k, v in
                     urllib.parse.parse_qs(parts.query).items() if v}
            if REQUIRE_LOGIN and not self._is_authed(query):
                return self._redirect("/login")
            cookie = (self._local_cookie()
                      if TOKEN and not REQUIRE_LOGIN else None)
            try:
                with open(resolve_dashboard_html(), "rb") as fh:
                    body = fh.read()
                # The classic page refuses /sync without a ?tk=. When this
                # request is already authenticated, give it a non-secret
                # placeholder so the cookie session does the work.
                if not query.get("tk") and (not REQUIRE_LOGIN
                                            or self._is_authed(query)):
                    body = inject_classic_session(body)
                return self._send(200, inject_pwa(body),
                                  "text/html; charset=utf-8",
                                  set_cookie=cookie)
            except OSError:
                return self._deny(404, "dashboard html not found")
        if path in ("/aurora", "/aurora/"):
            # Alias for the canonical dashboard so old bookmarks and the old
            # PWA start_url keep working. Same token/login gate as the data
            # routes because the injected bootstrap fetches them.
            query = {k: v[0] for k, v in
                     urllib.parse.parse_qs(parts.query).items() if v}
            if REQUIRE_LOGIN and not self._is_authed(query):
                return self._redirect("/login")
            if not self._is_authed(query):
                return self._deny(403, "missing or wrong token")
            src = resolve_aurora_html()
            if not src:
                return self._deny(404, "aurora dashboard not found")
            try:
                with open(src, "rb") as fh:
                    return self._send(
                        200,
                        inject_pwa(inject_aurora_snapshot(
                            inject_aurora_live(fh.read()))),
                        "text/html; charset=utf-8")
            except OSError:
                return self._deny(404, "aurora dashboard not found")
        if not self._is_authed():
            return self._deny(403, "missing or wrong token")
        if path == "/garmin_sleep.csv":
            try:
                with open(SLEEP_CSV, "rb") as fh:
                    return self._send(200, fh.read(), "text/csv; charset=utf-8")
            except OSError:
                return self._deny(404, "no sleep csv yet")
        if path == "/garmin_hr.csv":
            try:
                with open(HR_CSV, "rb") as fh:
                    return self._send(200, fh.read(), "text/csv; charset=utf-8")
            except OSError:
                return self._deny(404, "no hr csv yet")
        if path == "/fit-list":
            return self._send(200, json.dumps(fit_names()).encode("utf-8"), "application/json")
        if path == "/cloud-check":
            return self._send(200, json.dumps({"megacmd": _find_megacmd() is not None}).encode("utf-8"),
                              "application/json; charset=utf-8")
        if path.startswith(API_PREFIX):
            # Behind the token check above, same as every other data route.
            # Same-origin only; no CORS headers are ever sent.
            # parse_qs yields lists; take the first value so a duplicated
            # parameter cannot smuggle a second value past the checks below.
            raw = urllib.parse.parse_qs(parts.query)
            query = {k: v[0] for k, v in raw.items() if v}
            if path == "/api/nutrition/hook-info":
                if query:
                    return self._send_json(400, {
                        "error": "unsupported query parameter",
                        "parameter": sorted(query)[0],
                        "supported": [],
                    })
                try:
                    return self._send_json(200, nutrition.hook_info())
                except OSError:
                    return self._send_json(500, {
                        "error": "could not read the phone webhook settings"})
            if path == "/api/nutrition":
                # Read-only daily totals. It does not need the database or an
                # as_of window, so it is dispatched before _api() opens one.
                if query:
                    return self._send_json(400, {
                        "error": "unsupported query parameter",
                        "parameter": sorted(query)[0],
                        "supported": [],
                    })
                try:
                    return self._send_json(200, nutrition.payload())
                except nutrition.NutritionError as exc:
                    return self._send_json(500, {
                        "error": "nutrition log unreadable",
                        "detail": str(exc),
                    })
            if path == "/api/fuel":
                # In-run intake lives in a sidecar, not the database, so it is
                # dispatched before _api() opens a connection.
                if query:
                    return self._send_json(400, {
                        "error": "unsupported query parameter",
                        "parameter": sorted(query)[0],
                        "supported": [],
                    })
                try:
                    return self._send_json(200, run_fuel.payload())
                except OSError:
                    return self._send_json(500, {
                        "error": "could not read the fuel log"})
            return self._api(path, query)
        if path.startswith("/fit/"):
            name = path[len("/fit/"):].replace("/", "")
            if name not in fit_names():
                return self._deny(404, "no such fit file")
            fit_path = os.path.join(FIT_DIR, name)
            try:
                with open(fit_path, "rb") as fh:
                    return self._send(200, fh.read(), "application/octet-stream")
            except OSError:
                return self._deny(404, "no such fit file")
        return self._deny(404, "not found")

    def do_POST(self):
        global last_request
        last_request = time.time()
        if not _host_ok(self.headers.get("Host", "")):
            self._drain_body()
            return self._deny(403, "forbidden host")
        parts = urllib.parse.urlsplit(self.path)
        path = urllib.parse.unquote(parts.path)
        if path == "/login":
            return self._handle_login()
        if path == "/share-target":
            if not self._is_authed():
                self._drain_body()
                return self._redirect("/login")
            return self._handle_share_target()
        if path == "/api/nutrition/hook":
            # The phone bridge has no browser session; this route checks its
            # own dedicated token and lives above the cookie/token gate.
            return self._handle_nutrition_hook()
        if not self._is_authed():
            self._drain_body()
            return self._deny(403, "missing or wrong token")
        if path == "/sync":
            if not _sync_lock.acquire(False):
                body = json.dumps({"ok": False, "busy": True,
                                   "output": "A sync is already running."})
                return self._send(200, body.encode("utf-8"), "application/json; charset=utf-8")
            try:
                res = _run_sync()
            finally:
                _sync_lock.release()
            return self._send(200, json.dumps(res).encode("utf-8"),
                              "application/json; charset=utf-8")
        if path == "/cloud-backup":
            raw_len = self.headers.get("Content-Length") or "0"
            try:
                raw_len = int(raw_len)
            except ValueError:
                raw_len = 0
            if raw_len < 1 or raw_len > 10 * 1024 * 1024:
                return self._deny(413, "backup payload too large")
            body = self.rfile.read(raw_len)
            try:
                env = json.loads(body.decode("utf-8")).get("backup")
            except Exception:
                env = None
            if not env or not isinstance(env, dict):
                return self._deny(400, 'expected JSON body {"backup": {...}}')
            try:
                payload, name = _build_cloud_zip(env)
            except OSError as exc:
                return self._deny(500, "could not build cloud zip: %r" % (exc,))
            mega = _find_megacmd()
            if mega:
                mdir = _mc(mega, "mkdir")
                if mdir:
                    try:
                        subprocess.run(mdir + ["-p", MEGACMD_REMOTE],
                                       capture_output=True, timeout=60)
                    except Exception:
                        pass
                tmp = tempfile.mkdtemp(prefix="ca-cloud-")
                zpath = os.path.join(tmp, name)
                with open(zpath, "wb") as fh:
                    fh.write(payload)
                try:
                    res = _run_mega_put(zpath, mega)
                finally:
                    try:
                        os.remove(zpath)
                        os.rmdir(tmp)
                    except OSError:
                        pass
                return self._send(200, json.dumps(res).encode("utf-8"),
                                  "application/json; charset=utf-8")
            return self._send_zip(payload, name)
        if path == "/api/nutrition":
            return self._handle_nutrition_post()
        if path == "/api/runs":
            return self._handle_manual_run_post()
        if path == "/api/fuel":
            return self._handle_fuel_post()
        return self._deny(404, "not found")

    def log_message(self, fmt, *args):
        pass


def idle_watchdog(server):
    if IDLE_TIMEOUT <= 0:
        return
    while True:
        time.sleep(15)
        if time.time() - last_request > IDLE_TIMEOUT:
            try:
                print("Idle for %ds - shutting down." % IDLE_TIMEOUT)
                server.shutdown()
                return
            except Exception:
                return


TOKEN_FILE = os.path.join(DATA_DIR, ".coach_dash_token")
FIXED_PORT = 24567


def load_or_make_token():
    """Reuse one token across launches.

    localStorage is scoped per origin, and the origin includes the port. A
    random port per launch therefore handed the browser a brand-new, empty
    store every time, silently discarding logged runs, notes and imports.
    """
    try:
        with open(TOKEN_FILE, "r", encoding="utf-8") as fh:
            t = fh.read().strip()
            if t:
                return t
    except OSError:
        pass
    t = secrets.token_urlsafe(18)
    try:
        with open(TOKEN_FILE, "w", encoding="utf-8") as fh:
            fh.write(t)
    except OSError:
        pass
    return t


def probe_existing_instance(port):
    """Return the dashboard URL if a healthy instance already owns this port."""
    try:
        with urllib.request.urlopen("http://127.0.0.1:%d/ping" % port, timeout=2) as r:
            if r.status == 200 and b"coach-dashboard" in r.read():
                return "http://127.0.0.1:%d/?tk=%s" % (port, TOKEN)
    except Exception:
        pass
    return None


def launch_url(port, token):
    """Return the page `--open` should land on.

    `/` is the dashboard, so it is always the right entry point. When the
    committed app is missing, `/` falls back to the local page rather than a
    404, so the launcher never needs to know which one is installed.
    """
    return "http://127.0.0.1:%d/?tk=%s" % (port, token)


def main():
    global TOKEN, PORT, MEGACMD, BIND_HOST, ALLOWED_HOSTS
    global PASSWORD_HASH, REQUIRE_LOGIN, SESSION_KEY, IDLE_TIMEOUT
    ap = argparse.ArgumentParser()
    ap.add_argument("--port", type=int, default=FIXED_PORT)
    ap.add_argument("--token", default="")
    ap.add_argument("--host", default="127.0.0.1",
                    help="interface to bind (default 127.0.0.1; use 0.0.0.0 "
                         "or --lan to reach the dashboard from a phone)")
    ap.add_argument("--lan", action="store_true",
                    help="bind all interfaces (same as --host 0.0.0.0)")
    ap.add_argument("--password", default=os.environ.get("GARMIN_DASH_PASSWORD", ""),
                    help="require this password to open the dashboard; stored "
                         "only as a salted hash. Also read from the "
                         "GARMIN_DASH_PASSWORD environment variable")
    ap.add_argument("--clear-password", action="store_true",
                    help="remove the saved password so no login is required")
    ap.add_argument("--idle-timeout", type=int, default=IDLE_TIMEOUT,
                    help="shut down after this many idle seconds (0 disables; "
                         "use 0 when exposing through a tunnel)")
    ap.add_argument("--megacmd", default="",
                    help="optional path (or command) for mega-put, e.g. "
                         '"C:\\Program Files (x86)\\MEGAcmd\\mega-put.exe"')
    ap.add_argument("--open", action="store_true")
    args = ap.parse_args()
    PORT = args.port
    TOKEN = args.token if args.token else load_or_make_token()
    MEGACMD = args.megacmd
    BIND_HOST = "0.0.0.0" if args.lan else args.host
    if args.clear_password:
        try:
            os.remove(AUTH_FILE)
        except OSError:
            pass
    if args.password:
        if set_password(args.password):
            PASSWORD_HASH = load_password_hash()
        else:
            print("Could not save the password; it applies to this run only.")
            PASSWORD_HASH = hash_password(args.password)
    else:
        PASSWORD_HASH = load_password_hash()
    REQUIRE_LOGIN = bool(PASSWORD_HASH)
    if REQUIRE_LOGIN:
        SESSION_KEY = load_or_make_session_key()
    IDLE_TIMEOUT = max(0, args.idle_timeout)
    # Answer for loopback always, and for this machine's LAN addresses when we
    # are reachable on them. The token still gates every data route.
    ALLOWED_HOSTS = {"127.0.0.1", "localhost"}
    if BIND_HOST not in ("127.0.0.1", "localhost"):
        ALLOWED_HOSTS |= set(local_ipv4s())
    url = "http://127.0.0.1:%d/?tk=%s" % (PORT, TOKEN)
    classic_url = "http://127.0.0.1:%d/classic?tk=%s" % (PORT, TOKEN)
    open_url = launch_url(PORT, TOKEN)
    # Probe BEFORE binding. On Windows SO_REUSEADDR lets a second bind to the
    # same port succeed, which would silently start a rival server instead of
    # reusing this one - and the two would fight over the same origin.
    existing = probe_existing_instance(PORT)
    if existing:
        print("Coach Dashboard is already running: %s" % existing)
        print("(reused - saved runs, notes and imports stay intact.)")
        if args.open:
            # Open synchronously. A daemon Timer here never fires: main()
            # returns and the interpreter exits before it runs, so double-
            # clicking the .cmd while a server is up looked like "nothing
            # happened".
            try:
                webbrowser.open(open_url)
            except Exception:
                pass
        return
    if args.open:
        _t = threading.Timer(0.6, lambda: webbrowser.open(open_url))
        _t.daemon = True
        _t.start()
    try:
        httpd = ThreadingHTTPServer((BIND_HOST, PORT), Handler)
    except OSError as exc:
        print("Could not bind %s:%d: %s" % (BIND_HOST, PORT, exc))
        sys.exit(1)
    print("Coach Dashboard local server: %s" % url)
    print("Classic dashboard (pre-Aurora page): %s" % classic_url)
    if args.open:
        print("Opening in your browser: %s" % open_url)
    if REQUIRE_LOGIN:
        print("Password required: sign in at http://127.0.0.1:%d/ "
              "(the ?tk= URL above still opens it directly on this machine)."
              % PORT)
    if BIND_HOST not in ("127.0.0.1", "localhost"):
        for ip in local_ipv4s():
            print("Coach Dashboard on the network (phone): "
                  "http://%s:%d/?tk=%s" % (ip, PORT, TOKEN))
        print("(reachable from the same WiFi only; keep the token URL private.)")
    threading.Thread(target=idle_watchdog, args=(httpd,), daemon=True).start()
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()