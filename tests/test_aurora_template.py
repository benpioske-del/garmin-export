"""Regression tests for the committed Aurora dashboard template.

The dashboard is generated outside this repository and then committed under
``flow_outputs/``. A redesign once replaced it with a static snapshot that
dropped Garmin sync, the nutrition hook and the analysis charts, while the
server kept injecting a bootstrap that expected those hooks -- so the page
rendered stale data and the live script threw partway through.

These tests pin the contract between the template and
``garmin_server.AURORA_LIVE_SCRIPT``. They are deliberately about markers, not
pixels: a new visual design is welcome as long as the features survive.
"""

import io
import json
import os
import re
import shutil
import subprocess
import tempfile

import pytest

import garmin_server as G

HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
TEMPLATE = os.path.join(HERE, "flow_outputs", "aurora_dashboard.html")
CONTEXT = os.path.join(HERE, "flow_outputs", "run_context.json")


@pytest.fixture(scope="module")
def template():
    with io.open(TEMPLATE, encoding="utf-8") as fh:
        return fh.read()


def test_template_is_committed_and_not_empty(template):
    assert len(template) > 20000
    assert template.lstrip().startswith("<!DOCTYPE html>")


def test_template_has_no_unfilled_placeholders(template):
    """The build injects both data snapshots; a leftover token means it didn't."""
    assert "__RAW_" not in template
    assert "const rawMeta=" in template
    assert "const rawSplits=" in template


def test_template_is_not_a_static_snapshot(template):
    """The pure-static rewrite used ``const raw=`` with a giant data blob and no live hooks."""
    # Allow legitimate localStorage reads like const raw=localStorage.getItem('aurora_muscle_selection')
    # The static snapshot had a massive inline data assignment: const raw=`...huge data...`;
    static_raw_pattern = "const raw=`"
    assert static_raw_pattern not in template, "Static raw data blob detected"
    assert "syncGarmin" in template
    assert 'fetch("/sync"' in template


def test_app_chrome_refresh_keeps_the_live_shell(template):
    """Adopt the flow's chrome without dropping the live data contract."""
    # Sticky header, status pill, search and account actions.
    assert 'class="top-actions"' in template
    assert 'id="status"' in template
    assert "function greeting()" in template
    assert "function command()" in template
    assert "function account()" in template
    # Icon navigation and the quick-action sheet are wired, not dead markup.
    assert 'id="tabs"' in template
    assert 'id="sheet"' in template
    assert "function openSheet()" in template
    assert "function closeSheet()" in template
    assert "document.getElementById(\"fab\").onclick" in template
    # Runs search, run replay and Aurora Wrapped read the same RUNS array.
    assert 'id="runsearch"' in template
    assert "function filterRuns()" in template
    assert "function runCards(" in template
    assert "function replayRun(date)" in template
    assert 'id="replay-now"' in template
    assert "function wrapped()" in template
    assert 'h==="#wrapped"?wrapped()' in template
    assert 'href="#wrapped"' in template
    # The live signal card must still be produced by home().
    assert ',"signal")' in template


@pytest.mark.parametrize("marker", [
    "const SUMMARY=",
    "const COACH=",
    "const NUTRITION=",
    "const LIFTS=",
    "function render",
    "function show",
    "function navigate",
    "function importCSV",
    "function showNutritionHook",
    "function normalizeRun",
    "function drawAnalysis",
    "function heatmap",
    "function chartOrEmpty",
])
def test_template_defines_the_globals_the_bootstrap_needs(template, marker):
    """The static rewrite omitted COACH, so the injected script threw."""
    assert marker in template


def test_bootstrap_global_references_are_defined_by_the_template(template):
    """Every bare global the bootstrap touches must exist in the template."""
    for name in ("COACH", "SUMMARY", "RUNS", "NUTRITION", "render",
                 "show", "navigate", "importCSV", "showNutritionHook"):
        assert name in G.AURORA_LIVE_SCRIPT, name
        assert name in template, name


def test_bootstrap_dom_targets_exist_in_template(template):
    """paintSignal looks for ``#app .card.signal``; the hook lives at an id."""
    assert "#app .card.signal" in G.AURORA_LIVE_SCRIPT
    assert ',"signal")' in template
    assert 'id="nutrition-hook"' in template


def test_analysis_keeps_all_chart_slots(template):
    """Every run chart plus the split and fuel charts; losing one is the regression."""
    assert template.count('class="chartbox"') == 25
    for canvas in ("split", "load", "weekly", "monthly", "cumulative", "dist",
                   "pacehr", "tss", "calories", "hrmax", "ascentpace",
                   "cadence", "elevation", "fit", "bubble", "fade", "fadepoint",
                   "fuelfade", "pacedist", "best5k", "latesplits", "gaps",
                   "monthruns", "bodyweight", "e1rm"):
        assert 'id="%s"' % canvas in template, canvas


def test_charts_draw_synchronously(template):
    """A rAF wrapper silently skipped every chart in a hidden tab."""
    assert "requestAnimationFrame(function" not in template
    assert "drawAnalysis()" in template


def test_quick_log_forms_bind_inline(template):
    """Listeners attached before render() never saw the forms it creates."""
    assert 'id="runform"' in template
    assert 'onsubmit="saveRun(event)"' in template
    assert 'id="liftform"' in template
    assert 'onsubmit="saveLift(event)"' in template


def test_quick_log_persists_on_the_server(template):
    """The old form wrote only to localStorage and vanished on reload."""
    assert 'fetch("/api/runs"' in template
    assert "aurora_last_seen_run" not in template
    assert "Quick logs stay in this browser" not in template


def test_manual_entries_are_labelled_not_presented_as_device_runs(template):
    assert "manual entry" in template
    assert 'manual: a.source_system === "manual"' in G.AURORA_LIVE_SCRIPT
    # normalizeRun() rebuilds each run object, so it must carry the flag or the
    # label is lost on the next render.
    assert "manual:r.manual===true" in template


def test_in_run_fuel_survives_the_normalize_copy(template):
    """normalizeRun() rebuilds every run, so the fuel summary must be carried."""
    assert "activityId:r.activityId||null" in template
    assert "fuel:r.fuel||null" in template
    assert "fuel: a.fuel || null" in G.AURORA_LIVE_SCRIPT
    assert "activityId: a.activity_id || null" in G.AURORA_LIVE_SCRIPT


def test_fade_points_survive_the_live_and_normalize_copies(template):
    """Aurora rebuilds every run; the canonical fade point must ride along."""
    assert "fadePoint:r.fadePoint||null" in template
    assert "fadePoint: a.fadePoint || null" in G.AURORA_LIVE_SCRIPT
    assert "var p=r&&r.fadePoint;" in template
    assert "window.FADE_ANALYSIS = payload.fade_analysis || null" \
        in G.AURORA_LIVE_SCRIPT
    assert 'id="fadeanalysis"' in template
    assert "Fade intersections" in template


def test_estimated_load_is_labelled_and_survives_the_normalize_copy(template):
    """A computed HR/duration load must never be presented as Garmin TSS."""
    assert "Estimated HR-based load" in template
    assert "Not Garmin TSS" in template
    assert "never presented as Garmin TSS" in G.AURORA_LIVE_SCRIPT
    assert ("estimatedLoad:r.estimatedLoad==null?null:Number(r.estimatedLoad)"
            in template)
    assert ("estimatedLoad: a.estimated_run_load == null ? null"
            in G.AURORA_LIVE_SCRIPT)
    assert "var loads=RUNS.filter(function(r){return r.estimatedLoad!=null})" \
        in template


def test_fade_onset_is_shown_in_the_fuel_card_and_worst_table(template):
    assert "function fadeOnsetHtml(p)" in template
    assert "fadeOnsetHtml(r.fadePoint)" in template
    assert "estimated onset &middot; mile" in template
    assert "<th>Est. onset</th>" in template
    assert "onsetText=onset?" in template


def test_fade_point_box_and_in_run_fuel_view_are_visible(template):
    """The calculation and the fuel entries need a visible home, not a buried table."""
    assert "function fadePointBox()" in template
    assert "+fadePointBox()" in template
    assert "X &middot; onset" in template
    assert "Y &middot; pace" in template
    assert "function fadeScoreChip" in template
    assert 'id="fadepoint"' in template
    assert 'id="fadepoint-table"' in template
    assert 'chartOrEmpty("fadepoint"' in template
    assert "function inRunFuelCard()" in template
    assert "return inRunFuelCard()" in template
    assert "<th>Status</th>" in template
    assert "athlete&apos;s own notes" in template
    assert "athlete\\'s own notes" not in template


def test_fuel_editor_posts_to_the_server_and_shows_fade(template):
    """The recovered intake must be editable, not read-only."""
    assert 'fetch("/api/fuel"' in template
    assert "function fuelSave" in template
    assert "function fuelClear" in template
    assert 'id="worstfade"' in template
    assert "Fuel &amp; fade" in template


def test_manual_runs_are_editable_with_fuel_in_one_form(template):
    """Quick log and edit share one form, so fuel goes in with the run."""
    assert "function log(editDate)" in template
    assert 'id="fuel-rows-log"' in template
    assert 'data-editing=' in template
    assert 'data-had-fuel=' in template
    # Single quotes inside the single-quoted JS string are HTML-encoded, not
    # backslash-escaped; a stray quote here used to kill the whole script.
    assert 'onclick="fuelAddRow(&apos;log&apos;)"' in template
    assert "payload.fuel={events:events,note:note" in template
    assert "payload.fuel={delete:true}" in template
    assert 'h.indexOf("#log/run/")===0?log(' in template
    assert "Edit run</a>" in template
    # The edit form needs the athlete-reported RPE back from the API.
    assert "rpe:r.rpe==null?null:Number(r.rpe)" in template
    assert "rpe: a.rpe == null ? null : Number(a.rpe)" in G.AURORA_LIVE_SCRIPT


def test_sync_reports_a_missing_token_instead_of_a_bare_status(template):
    """A stale ?tk= used to surface as 'Sync failed: HTTP 403'."""
    assert "dashboard token missing" in template


def test_sync_keeps_a_persistent_status_line(template):
    """A 2.5 s toast cannot cover a 15-90 s sync.

    The button silently returned to its old label, so a finished sync looked
    like nothing had happened and the athlete pressed it again.
    """
    assert 'id="syncstatus"' in template
    assert "function setSyncStatus" in template
    assert "setSyncStatus(" in template
    assert "Syncing Garmin, splits and weather" in template
    assert "usually 15 to 180 seconds" in template
    assert "Sync failed: " in template


def test_sync_status_names_the_run_count(template):
    """The success line must say what the sync did, not just "complete"."""
    assert "new_runs" in template
    assert '"Synced "' in template
    assert 'bits.push(SUMMARY.total_runs+" total")' in template


def test_nutrition_hook_buttons_do_not_terminate_the_script_early():
    """onclick="f('url')" inside a single-quoted JS string is a syntax error.

    A single stray quote here broke the whole injected bootstrap: the page
    stayed on the committed SNAPSHOT (72 runs, ACWR "unavailable") while the
    separate template script kept the Sync button working, so a sync looked
    like a no-op. The quotes are HTML-encoded instead of backslash-escaped.
    """
    script = G.AURORA_LIVE_SCRIPT
    assert "copyNutritionHook(&apos;url&apos;)" in script
    assert "copyNutritionHook(&apos;token&apos;)" in script
    assert "copyNutritionHook('url')" not in script
    assert "copyNutritionHook('token')" not in script


def test_nutrition_setup_links_the_exact_play_store_app():
    """Two similarly named bridge apps exist; link the one we verified.

    The old local-host hint also referred to a laptop tunnel window that no
    longer exists now that the dashboard runs in the cloud.
    """
    script = G.AURORA_LIVE_SCRIPT
    assert ("href='https://play.google.com/store/apps/details?"
            "id=com.hcwebhook.app'") in script
    assert "start-dashboard window" not in script
    assert "Open the public dashboard URL on your phone" in script


def test_signal_heading_uses_the_api_state():
    """A confirmation refusal is not the same refusal as missing history."""
    script = G.AURORA_LIVE_SCRIPT
    assert "String(c.state || (refused ? \"data_insufficient\" : \"unavailable\"))" in script
    assert 'c.refused ? "DATA INSUFFICIENT"' not in script
    assert '(refused ? "refused" : "live") + " /api/coaching<' in script
    # The heading must still carry refusal styling, never advice styling.
    assert '(refused ? "warn" : "good")' in script


def test_paint_signal_uses_the_true_refusal_state():
    """Exercise the injected card with node and the real paint function."""
    node = shutil.which("node")
    if not node:
        pytest.skip("node is not installed; JavaScript behaviour check unavailable")
    match = re.search(r"(?m)^  function paintSignal\(\) \{",
                      G.AURORA_LIVE_SCRIPT)
    assert match, "paintSignal not found in the live script"
    start = G.AURORA_LIVE_SCRIPT.index("{", match.start())
    depth = 0
    end = None
    for i in range(start, len(G.AURORA_LIVE_SCRIPT)):
        if G.AURORA_LIVE_SCRIPT[i] == "{":
            depth += 1
        elif G.AURORA_LIVE_SCRIPT[i] == "}":
            depth -= 1
            if depth == 0:
                end = i + 1
                break
    assert end, "unbalanced paintSignal"
    function = G.AURORA_LIVE_SCRIPT[match.start():end]
    harness = """
var card = { innerHTML: "STATIC CARD" };
var document = { querySelector: function(){ return card; } };
var LIVE = { coaching: null, load: null };
function esc(s){ return String(s == null ? "" : s)
  .replace(/&/g,"&amp;").replace(/</g,"&lt;").replace(/>/g,"&gt;")
  .replace(/"/g,"&quot;"); }
function acwr(load){
  var w = (load && load.windows) || {};
  var acute = (w["7d"]||{}).combined_load, chronic = (w["28d"]||{}).combined_load;
  return (isFinite(acute) && isFinite(chronic) && chronic > 0)
    ? acute / (chronic / 4) : null;
}
""" + function + """
LIVE.coaching = { state: "confirmation_required", refused: true,
  blocking_conditions: ["5 recent activities are awaiting confirmation"] };
LIVE.load = { windows: { "7d": { combined_load: 870.7 },
                          "28d": { combined_load: 2719.2 } } };
paintSignal();
if (card.innerHTML.indexOf("CONFIRMATION_REQUIRED") < 0)
  throw new Error("confirmation state was masked: " + card.innerHTML);
if (card.innerHTML.indexOf("DATA_INSUFFICIENT") >= 0)
  throw new Error("wrong refusal heading");
if (card.innerHTML.indexOf("awaiting confirmation") < 0
    || card.innerHTML.indexOf('class="warn"') < 0
    || card.innerHTML.indexOf("refused /api/coaching") < 0)
  throw new Error("refusal detail lost: " + card.innerHTML);
LIVE.coaching = { state: "data_insufficient", refused: true,
  blocking_conditions: ["only 2 training days with runs in 7 days, need 3"] };
paintSignal();
if (card.innerHTML.indexOf("DATA_INSUFFICIENT") < 0)
  throw new Error("data refusal heading lost");
LIVE.coaching = { state: "recover", refused: false, blocking_conditions: [] };
paintSignal();
if (card.innerHTML.indexOf("RECOVER") < 0 || card.innerHTML.indexOf('class="good"') < 0
    || card.innerHTML.indexOf("live /api/coaching") < 0)
  throw new Error("advisory state changed: " + card.innerHTML);
card.innerHTML = "STATIC CARD";
LIVE.coaching = null;
paintSignal();
if (card.innerHTML !== "STATIC CARD")
  throw new Error("static card was overwritten without coaching data");
"""
    with tempfile.TemporaryDirectory() as tmp:
        path = os.path.join(tmp, "signal.js")
        with io.open(path, "w", encoding="utf-8") as fh:
            fh.write(harness)
        proc = subprocess.run([node, path], capture_output=True, text=True)
    assert proc.returncode == 0, proc.stderr or proc.stdout


def test_injected_live_script_is_valid_javascript():
    """Parse the injected script with node when it is available.

    The marker tests cannot see a syntax error, and one bad quote disables
    every live feature at once. GitHub's runners ship node, so CI catches it;
    a machine without node skips rather than fails.
    """
    node = shutil.which("node")
    if not node:
        pytest.skip("node is not installed; JavaScript syntax check unavailable")
    body = G.AURORA_LIVE_SCRIPT.split("<script>", 1)[1]
    body = body.rsplit("</script>", 1)[0]
    with tempfile.TemporaryDirectory() as tmp:
        path = os.path.join(tmp, "live.js")
        with io.open(path, "w", encoding="utf-8") as fh:
            fh.write(body)
        proc = subprocess.run([node, "--check", path],
                              capture_output=True, text=True)
    assert proc.returncode == 0, proc.stderr or proc.stdout


def test_importer_sends_the_shape_the_server_parses():
    """JSON backups must post ``json``; CSV exports must post ``csv``."""
    assert "{ json: text }" in G.AURORA_LIVE_SCRIPT
    assert "{ csv: text }" in G.AURORA_LIVE_SCRIPT


def test_hook_setup_does_not_recommend_sideloading():
    """The athlete only installs from a store; no GitHub-APK path."""
    assert "Play Store" in G.AURORA_LIVE_SCRIPT
    assert "GitHub releases" not in G.AURORA_LIVE_SCRIPT


def test_injection_adds_the_marker_and_vendors_chart_js(template):
    out = G.inject_aurora_live(template.encode("utf-8")).decode("utf-8")
    assert G.AURORA_LIVE_MARK in out
    assert G.CHART_CDN not in out
    assert "/vendor/chart.umd.min.js" in out


def test_injection_is_idempotent(template):
    once = G.inject_aurora_live(template.encode("utf-8"))
    twice = G.inject_aurora_live(once)
    assert once == twice
    assert twice.decode("utf-8").count(G.AURORA_LIVE_MARK) == 1


def test_snapshot_is_embedded_before_the_live_script(template, monkeypatch):
    """The first paint shows the API run count, not the older baked corpus."""
    payload = {"activities": [{"activity_id": "garmin:1", "sport": "running",
                              "start_local": "2026-12-18 07:00",
                              "distance_mi": 5.0, "moving_time_s": 2400}],
               "fade_points": [], "fade_analysis": None}
    monkeypatch.setattr(G, "_aurora_activities_payload", lambda: payload)
    live = G.inject_aurora_live(template.encode("utf-8"))
    out = G.inject_aurora_snapshot(live).decode("utf-8")
    assert G.AURORA_SNAPSHOT_MARK in out
    assert "window.__AURORA_SNAPSHOT__=" in out
    assert out.index("window.__AURORA_SNAPSHOT__=") < out.index(G.AURORA_LIVE_MARK)
    # A second pass must not embed the payload again.
    assert G.inject_aurora_snapshot(out.encode("utf-8")).decode("utf-8") == out


def test_snapshot_failure_leaves_the_page_untouched(template, monkeypatch):
    def boom():
        raise RuntimeError("no database")
    monkeypatch.setattr(G, "_aurora_activities_payload", boom)
    live = G.inject_aurora_live(template.encode("utf-8"))
    assert G.inject_aurora_snapshot(live) == live
    assert "window.__AURORA_SNAPSHOT__=" not in G.AURORA_LIVE_SCRIPT


def test_run_context_is_tracked_and_privacy_filtered():
    """Garmin-derived context is tracked because the source dashboard is local-only.

    Every Garmin run gets a start time, Lap Splits and archived weather values.
    Raw coordinates and the Classic place-name default must never reach the
    public repo, even though the source dashboard contains both.
    """
    with io.open(CONTEXT, encoding="utf-8") as fh:
        data = json.load(fh)
    runs = data["runs"]
    assert len(runs) >= 75
    assert len(data["byActivity"]) == len(runs)
    for date, item in runs.items():
        assert item["activityId"].startswith("garmin:"), date
        assert re.match(r"\d{4}-\d{2}-\d{2} \d{2}:00", item["startLocal"]), date
        assert item["tempF"] is not None, date
        assert item["weather"].get("tempF") is not None, date
        assert item["splits"], date
    hot = runs["2026-09-09"]
    assert hot["tempF"] == 80  # Classic's recorded athlete/heat value wins
    assert hot["weather"]["windMph"] == 14
    assert hot["comments"]
    raw = json.dumps(data)
    for key in ('"lat"', '"lon"', '"latitude"', '"longitude"'):
        assert key not in raw
    assert "Chaska" not in raw


def test_template_embeds_the_tracked_context_verbatim(template):
    """The snapshot must work without the server as well as with it."""
    with io.open(CONTEXT, encoding="utf-8") as fh:
        data = json.load(fh)
    lines = [ln for ln in template.splitlines()
             if ln.startswith("const RUN_CONTEXT=")]
    assert len(lines) == 1
    inline = lines[0][len("const RUN_CONTEXT="):].rstrip(";")
    assert json.loads(inline) == data
    # A literal angle bracket in a comment could close the <script> element.
    assert "<" not in inline and ">" not in inline


def test_run_detail_restores_location_weather_and_comments(template):
    """The Classic run report fields belong on the detail page only."""
    for marker in (
        "function weatherCard(r)", "function commentsCard(r)",
        "+weatherCard(r)", "+commentsCard(r)",
        "Location &amp; weather", "Weather-adjusted time",
        "function contextFor(r)", "esc(c.location", "commentHtml(n)",
        "Weather at start:", "Start location",
    ):
        assert marker in template, marker


def test_garmin_start_time_and_splits_feed_the_report(template):
    """The report uses the Garmin CSV, not Classic's partial weather table."""
    for marker in (
        "function contextSplits(r)", "RUN_CONTEXT.byActivity",
        "var key=r&&r.activityId", "c.startLocal", "Start time (Garmin)",
        "splits=(contextSplits(r)||[]).slice()",
        "else{splits=(contextSplits(r)||[]).slice()}",
    ):
        assert marker in template, marker
    # No stale hard-coded "we have no splits" wording in the detail card.
    assert "This activity source did not provide lap splits." in template
    assert "Splits not recorded" in template  # only for a truly empty run


def test_steps_are_carried_and_shown_without_being_invented(template):
    """The watch's own step total reaches the latest-run card and Context card."""
    for marker in (
        "steps:r.steps==null?null:Number(r.steps)",
        'r.steps==null?"":" &middot; "+r.steps+" steps"',
        '<span class="chip">Steps: ',
        '<span class="chip">Steps / mi: ',
        'r.steps==null?"not recorded":r.steps',
        "r.steps!=null&&r.distance?Math.round(r.steps/r.distance)",
    ):
        assert marker in template, marker
    # A count is never derived from cadence; null means the watch had none.
    assert "steps:r.cadence" not in template
    assert "steps=r.cadence" not in template


def test_live_bootstrap_maps_the_step_field():
    assert "steps: a.steps == null ? null : Number(a.steps)" in G.AURORA_LIVE_SCRIPT


def test_service_worker_cache_bumped_for_the_shell():
    """An installed PWA keeps a cached shell until the cache name changes."""
    assert G.SW_CACHE == "coach-dashboard-v12-blended-flames"


def test_weather_adjusted_time_uses_recorded_temperature_only(template):
    """No temperature means no number; the Classic heat rule is descriptive."""
    assert "function adjustedSeconds(r)" in template
    assert "if(!c||c.tempF==null)return null" in template
    assert "(t>50?(t-50)*0.2:0)" in template
    assert "raw/(1+" in template
    assert 'adj==null?"not recorded"' in template
    assert "Illustrative only" in template
    assert "does not predict performance" in template
    assert "no live weather lookup" in template


def test_pace_is_shown_as_minutes_seconds(template):
    """Chart axes and fade cells used to print raw seconds per mile."""
    for marker in (
        "function mss(n)", "function paceTick(v){return mss(v)}",
        "function paceAxis(title)", "callback:paceTick",
        "Pace m:ss/mi", "pace m:ss/mi", "m:ss/mi fade",
        "Fade m:ss/mi",
    ):
        assert marker in template, marker
    for stale in ("label:\"pace sec/mi\"", "Pace s/mi", "Seconds per mile",
                  ">s/mi fade", "Fade s/mi"):
        assert stale not in template, stale


def test_run_score_adds_a_number_and_reason_to_the_letter(template):
    """A letter alone hid why one run scored differently from another."""
    for marker in (
        "function runScore(r)", "function scoreCard(r)", "+scoreCard(r)",
        "score>=90?\"A\":score>=78?\"B\"", "Math.max(1,Math.min(100,Math.round(score)))",
        "Descriptive only: hills, effort, weather and fatigue",
        "<th>Score</th>", "s.grade+' &middot; '+s.score+'/100",
        "Pace was ", "than your recent ", "no lap splits, so consistency was not scored",
    ):
        assert marker in template, marker
    # The old hero promised a score but displayed none.
    assert "Score computed from pace, heart rate and consistency" not in template


def test_lifting_has_simple_and_advanced_modes_with_prs(template):
    """Simple is one tap plus effort; Advanced keeps every set detail."""
    for marker in (
        "let LIFT_MODE=", "aurora_lift_mode", "function setLiftMode(m)",
        "function liftForm()", "function liftPrFor(s,best)", "function liftPrList(s,index)",
        "setLiftMode(&apos;'+m+'&apos;)", "name=\"effort\"",
        "value=\"easy\"", "value=\"medium\"", "value=\"hard\"",
        "name=\"sets\"", "name=\"rpe\"", "name=\"rest\"", "name=\"notes\"",
        "name=\"prs\"", ">PR '+esc(p)+'", "PR(s) recorded",
    ):
        assert marker in template, marker
    # The form id and inline submit binding are shared by both modes.
    assert 'id="liftform"' in template
    assert 'onsubmit="saveLift(event)"' in template


def test_lift_created_date_fix_is_idempotent(template):
    """New lifts use the local day; old ones only move back when they were ahead."""
    for marker in (
        "function localISODate(d)", "date:localISODate(new Date())",
        "function correctLiftCreatedDates()", "correctLiftCreatedDates();",
        'localStorage.setItem("aurora_lifts"',
    ):
        assert marker in template, marker
    assert "new Date().toISOString().slice(0,10)" not in _function_source(
        template, "saveLift")
    assert "LIFT_DATE_FIX_KEY" not in template
    assert "function correctLiftDates(" not in template


def _function_source(template, name):
    """Extract one top-level function by brace matching, not by line number."""
    m = re.search(r"(?m)^function " + re.escape(name) + r"\(", template)
    assert m, name
    start = template.index("{", m.start())
    depth = 0
    for i in range(start, len(template)):
        if template[i] == "{":
            depth += 1
        elif template[i] == "}":
            depth -= 1
            if depth == 0:
                return template[m.start():i + 1]
    raise AssertionError("unbalanced function " + name)


def test_run_score_and_lift_modes_behave_in_javascript(template):
    """Exercise the new logic with node, using the committed snapshot."""
    node = shutil.which("node")
    if not node:
        pytest.skip("node is not installed; JavaScript behaviour check unavailable")

    stubs = """
var store={};
var localStorage={getItem:function(k){return Object.prototype.hasOwnProperty.call(store,k)?store[k]:null},
                  setItem:function(k,v){store[k]=String(v)}};
var location={search:"",hash:"#home"};
var document={getElementById:function(){return null}};
function render(){}
var window={};
var liftSelectedMuscles=new Set();
var MUSCLE_DEFS=[
  {id:'head',label:'Head',group:'upper',side:'both'},
  {id:'neck',label:'Neck',group:'upper',side:'both'},
  {id:'traps_upper',label:'Upper Traps',group:'upper',side:'both'},
  {id:'traps_middle',label:'Middle Traps',group:'upper',side:'both'},
  {id:'traps_lower',label:'Lower Traps',group:'upper',side:'both'},
  {id:'delt_anterior',label:'Anterior Delt',group:'upper',side:'front'},
  {id:'delt_anterior_r',label:'Anterior Delt',group:'upper',side:'front'},
  {id:'delt_lateral',label:'Lateral Delt',group:'upper',side:'front'},
  {id:'delt_posterior',label:'Posterior Delt',group:'upper',side:'back'},
  {id:'delt_posterior_r',label:'Posterior Delt',group:'upper',side:'back'},
  {id:'pec_clavicular',label:'Upper Chest',group:'upper',side:'front'},
  {id:'pec_clavicular_r',label:'Upper Chest',group:'upper',side:'front'},
  {id:'pec_sternal',label:'Lower Chest',group:'upper',side:'front'},
  {id:'serratus',label:'Serratus Anterior',group:'upper',side:'front'},
  {id:'serratus_r',label:'Serratus Anterior',group:'upper',side:'front'},
  {id:'lats',label:'Lats',group:'upper',side:'both'},
  {id:'lats_r',label:'Lats',group:'upper',side:'both'},
  {id:'biceps',label:'Biceps',group:'upper',side:'both'},
  {id:'biceps_r',label:'Biceps',group:'upper',side:'both'},
  {id:'brachialis',label:'Brachialis',group:'upper',side:'both'},
  {id:'brachialis_r',label:'Brachialis',group:'upper',side:'both'},
  {id:'triceps_long',label:'Triceps Long Head',group:'upper',side:'both'},
  {id:'triceps_long_r',label:'Triceps Long Head',group:'upper',side:'both'},
  {id:'triceps_lateral',label:'Triceps Lateral',group:'upper',side:'both'},
  {id:'triceps_lateral_r',label:'Triceps Lateral',group:'upper',side:'both'},
  {id:'triceps_medial',label:'Triceps Medial',group:'upper',side:'both'},
  {id:'triceps_medial_r',label:'Triceps Medial',group:'upper',side:'both'},
  {id:'forearm_flexors',label:'Forearm Flexors',group:'upper',side:'front'},
  {id:'forearm_flexors_r',label:'Forearm Flexors',group:'upper',side:'front'},
  {id:'forearm_extensors',label:'Forearm Extensors',group:'upper',side:'back'},
  {id:'forearm_extensors_r',label:'Forearm Extensors',group:'upper',side:'back'},
  {id:'supraspinatus',label:'Supraspinatus',group:'upper',side:'back'},
  {id:'supraspinatus_r',label:'Supraspinatus',group:'upper',side:'back'},
  {id:'infraspinatus',label:'Infraspinatus',group:'upper',side:'back'},
  {id:'infraspinatus_r',label:'Infraspinatus',group:'upper',side:'back'},
  {id:'teres_minor',label:'Teres Minor',group:'upper',side:'back'},
  {id:'teres_minor_r',label:'Teres Minor',group:'upper',side:'back'},
  {id:'teres_major',label:'Teres Major',group:'upper',side:'back'},
  {id:'teres_major_r',label:'Teres Major',group:'upper',side:'back'},
  {id:'subscapularis',label:'Subscapularis',group:'upper',side:'back'},
  {id:'subscapularis_r',label:'Subscapularis',group:'upper',side:'back'},
  {id:'rhomboids',label:'Rhomboids',group:'upper',side:'back'},
  {id:'rhomboids_r',label:'Rhomboids',group:'upper',side:'back'},
  {id:'abs_upper',label:'Upper Abs',group:'upper',side:'front'},
  {id:'abs_middle',label:'Middle Abs',group:'upper',side:'front'},
  {id:'abs_lower',label:'Lower Abs',group:'upper',side:'front'},
  {id:'obliques',label:'External Obliques',group:'upper',side:'front'},
  {id:'obliques_r',label:'External Obliques',group:'upper',side:'front'},
  {id:'erector_spinae',label:'Erector Spinae',group:'upper',side:'back'},
  {id:'gluteus_maximus',label:'Gluteus Maximus',group:'lower',side:'both'},
  {id:'gluteus_medius',label:'Gluteus Medius',group:'lower',side:'both'},
  {id:'gluteus_medius_r',label:'Gluteus Medius',group:'lower',side:'both'},
  {id:'gluteus_minimus',label:'Gluteus Minimus',group:'lower',side:'both'},
  {id:'gluteus_minimus_r',label:'Gluteus Minimus',group:'lower',side:'both'},
  {id:'piriformis',label:'Piriformis',group:'lower',side:'back'},
  {id:'piriformis_r',label:'Piriformis',group:'lower',side:'back'},
  {id:'tfl',label:'TFL / IT Band',group:'lower',side:'front'},
  {id:'tfl_r',label:'TFL / IT Band',group:'lower',side:'front'},
  {id:'rectus_femoris',label:'Rectus Femoris',group:'lower',side:'front'},
  {id:'vastus_lateralis',label:'Vastus Lateralis',group:'lower',side:'front'},
  {id:'vastus_lateralis_r',label:'Vastus Lateralis',group:'lower',side:'front'},
  {id:'vastus_medialis',label:'Vastus Medialis (VMO)',group:'lower',side:'front'},
  {id:'vastus_medialis_r',label:'Vastus Medialis (VMO)',group:'lower',side:'front'},
  {id:'vastus_intermedius',label:'Vastus Intermedius',group:'lower',side:'front'},
  {id:'adductors',label:'Adductors',group:'lower',side:'front'},
  {id:'adductors_r',label:'Adductors',group:'lower',side:'front'},
  {id:'biceps_femoris',label:'Biceps Femoris',group:'lower',side:'back'},
  {id:'biceps_femoris_r',label:'Biceps Femoris',group:'lower',side:'back'},
  {id:'semimembranosus',label:'Semimembranosus',group:'lower',side:'back'},
  {id:'semimembranosus_r',label:'Semimembranosus',group:'lower',side:'back'},
  {id:'semitendinosus',label:'Semitendinosus',group:'lower',side:'back'},
  {id:'semitendinosus_r',label:'Semitendinosus',group:'lower',side:'back'},
  {id:'tibialis_anterior',label:'Tibialis Anterior',group:'lower',side:'front'},
  {id:'tibialis_anterior_r',label:'Tibialis Anterior',group:'lower',side:'front'},
  {id:'extensor_digitorum',label:'Toe Extensors',group:'lower',side:'front'},
  {id:'extensor_digitorum_r',label:'Toe Extensors',group:'lower',side:'front'},
  {id:'gastrocnemius_medial',label:'Gastrocnemius (Medial)',group:'lower',side:'back'},
  {id:'gastrocnemius_medial_r',label:'Gastrocnemius (Medial)',group:'lower',side:'back'},
  {id:'gastrocnemius_lateral',label:'Gastrocnemius (Lateral)',group:'lower',side:'back'},
  {id:'gastrocnemius_lateral_r',label:'Gastrocnemius (Lateral)',group:'lower',side:'back'},
  {id:'soleus',label:'Soleus',group:'lower',side:'both'},
  {id:'soleus_r',label:'Soleus',group:'lower',side:'both'},
  {id:'achilles',label:'Achilles Tendon',group:'lower',side:'back'},
  {id:'achilles_r',label:'Achilles Tendon',group:'lower',side:'back'},
];
var MUSCLE_BY_ID=Object.fromEntries(MUSCLE_DEFS.map(function(m){return [m.id,m]}));
function computeMuscleHeatMap(){return {heatByMuscle:{},raw:{},meta:{}};}
function renderLiftMusclePicker(){}
function renderMuscleFigure(){}
function muscleSvg(){return '';}
function generateFlamePaths(){return '';}
function escapeHtml(s){return String(s).replace(/&/g,'&amp;').replace(/</g,'&lt;').replace(/>/g,'&gt;').replace(/\"/g,'&quot;').replace(/'/g,'&#39;');}
function muscleLabel(id){return (MUSCLE_BY_ID[id]&&MUSCLE_BY_ID[id].label)||String(id||'');}
"""
    lines = [ln for ln in template.splitlines() if ln.startswith((
        "const SUMMARY=", "const COACH=", "const RUN_CONTEXT=",
        "const NUTRITION=", "const LIFTS=", "let LIFT_MODE=",
    ))]
    assert len(lines) == 6
    blocks = []
    for name in ("rawMeta", "rawSplits"):
        m = re.search(r"const " + name + r"=`(.*?)`;", template, re.S)
        assert m, name
        blocks.append("const " + name + "=`" + m.group(1) + "`;")
    names = (
        "esc", "paceSec", "pstr", "sec", "band", "card", "commentHtml",
        "contextFor", "contextSplits", "normalizeRun", "fadePct", "runScore",
        "scoreCard", "liftE1rm", "liftBestBefore", "liftPrFor", "liftPrList",
        "setLiftMode", "liftModeButton", "liftRow", "liftForm", "lift", "saveLift",
        "categoryFromMuscles", "bodyLabelForCategory", "liftBodyLabel",
        "liftEditingKey", "editLift", "cancelLiftEdit", "saveLiftEdit", "liftEditRow",
        "liftEffort", "selectedMusclesForCurrentLift", "inferMusclesFromName",
        "loadLiftMuscleSelection", "saveLiftMuscleSelection", "clearLiftMuscleSelection",
        "renderLiftMusclePicker", "renderMuscleFigure", "muscleSvg",
        "generateFlamePaths", "escapeHtml", "muscleLabel",
        "liftMusclePanel", "injuryPanel",
        "localISODate", "toast", "openSheet", "closeSheet", "go",
    )
    iife = re.search(r"const RUNS=\[\];\n\(function\(\)\{.*?\n\}\)\(\);", template, re.S)
    assert iife
    harness = "\n".join(
        [stubs] + lines + blocks + [_function_source(template, n) for n in names]
        + [iife.group(0)] + ["""
var scores=RUNS.map(function(r){return runScore(r)});
if(scores.length<70)throw new Error("snapshot not loaded");
scores.forEach(function(s){
  if(!(s.score>=1&&s.score<=100)||!/^[A-F]$/.test(s.grade)||!s.reason)
    throw new Error("invalid score "+JSON.stringify(s));
});
if(new Set(scores.map(function(s){return s.score})).size<10)
  throw new Error("score is not discriminating between runs");
var cardHtml=scoreCard(RUNS[RUNS.length-1]);
if(cardHtml.indexOf("/100")<0||cardHtml.indexOf("Descriptive only")<0)
  throw new Error("score card missing number or reason");
LIFT_MODE="simple";
var simple=liftForm();
if(simple.indexOf('name="effort"')<0||simple.indexOf('name="prs"')<0||simple.indexOf('name="reps"')>=0)
  throw new Error("simple form wrong");
LIFT_MODE="advanced";
var advanced=liftForm();
["ex","weight","sets","reps","rpe","rest","notes","prs"].forEach(function(f){
  if(advanced.indexOf('name="'+f+'"')<0)throw new Error("advanced missing "+f);
});
function submit(v){global.FormData=function(){return {get:function(k){return v[k]==null?null:v[k]}}};
  saveLift({preventDefault:function(){},target:{}})}
LIFTS.length=0;
submit({mode:"advanced",bw:"180",ex:"Bench press",weight:"135",sets:"3",reps:"5",rpe:"",rest:"",notes:"",prs:""});
submit({mode:"advanced",bw:"",ex:"Bench press",weight:"185",sets:"3",reps:"5",rpe:"8",rest:"120",notes:"ok",prs:""});
if(!LIFTS[1].autoPr||LIFTS[1].autoPr.indexOf("Bench press e1RM")<0)throw new Error("PR not detected");
if(LIFTS[0].rpe!==null||LIFTS[1].restSec!==120)throw new Error("blank/zero handling wrong");
LIFT_MODE="simple";
submit({mode:"simple",bw:"180",effort:"hard",prs:"Squat 225 x 3"});
if(LIFTS[2].prs.length!==1||LIFTS[2].weight!==null)throw new Error("simple record wrong");
if(lift().indexOf("PR Squat 225 x 3")<0)throw new Error("PR not rendered");
setLiftMode("advanced");
if(store["aurora_lift_mode"]!=="advanced")throw new Error("mode not persisted");
"""]
    )
    with tempfile.TemporaryDirectory() as tmp:
        path = os.path.join(tmp, "features.js")
        with io.open(path, "w", encoding="utf-8") as fh:
            fh.write(harness)
        proc = subprocess.run([node, path], capture_output=True, text=True)
    assert proc.returncode == 0, proc.stderr or proc.stdout


def test_lift_created_date_fix_behaves_in_javascript(template):
    """Correct only sessions dated after their own local creation timestamp."""
    node = shutil.which("node")
    if not node:
        pytest.skip("node is not installed; JavaScript behaviour check unavailable")

    harness = "\n".join([
        """
var store={};
var localStorage={getItem:function(k){return Object.prototype.hasOwnProperty.call(store,k)?store[k]:null},
                  setItem:function(k,v){store[k]=String(v)}};
""",
        _function_source(template, "localISODate"),
        _function_source(template, "correctLiftCreatedDates"),
        """
var LIFTS=[
  {id:(new Date(2026,11,2,20,0,0).getTime())+"-abc",date:"2026-12-03",exercise:"Bench"},
  {id:(new Date(2026,10,30,10,0,0).getTime())+"-def",date:"2026-11-30",exercise:"Squat"},
  {id:(new Date(2026,10,29,10,0,0).getTime())+"-ghi",date:"2026-11-28",exercise:"Row"},
  {date:"2026-12-01",exercise:"Legacy without id"}
];
if(localISODate(new Date(2026,11,2,20,0,0))!=="2026-12-02")
  throw new Error("localISODate did not use the local calendar day");
correctLiftCreatedDates();
if(LIFTS[0].date!=="2026-12-02")
  throw new Error("a session ahead of its creation day was not corrected");
if(LIFTS[1].date!=="2026-11-30")
  throw new Error("an already-correct session moved");
if(LIFTS[2].date!=="2026-11-28")
  throw new Error("a session behind its creation day was moved forward");
if(LIFTS[3].date!=="2026-12-01")
  throw new Error("a legacy session without an id moved");
if(store["aurora_lifts"]==null)
  throw new Error("the correction was not persisted");
var once=JSON.stringify(LIFTS);
correctLiftCreatedDates();
if(JSON.stringify(LIFTS)!==once)
  throw new Error("the correction ran twice");
store={};
LIFTS=[{id:(new Date(2026,11,2,9,0,0).getTime())+"-ok",date:"2026-12-02"}];
correctLiftCreatedDates();
if(store["aurora_lifts"]!=null)
  throw new Error("a no-op correction still rewrote storage");
""",
    ])
    with tempfile.TemporaryDirectory() as tmp:
        path = os.path.join(tmp, "lift_dates.js")
        with io.open(path, "w", encoding="utf-8") as fh:
            fh.write(harness)
        proc = subprocess.run([node, path], capture_output=True, text=True)
    assert proc.returncode == 0, proc.stderr or proc.stdout


def test_template_script_is_valid_javascript(template):
    """A broken quote in the new report cards would kill the whole page."""
    node = shutil.which("node")
    if not node:
        pytest.skip("node is not installed; JavaScript syntax check unavailable")
    match = re.search(r"<script>\s*(const SUMMARY=.*?)</script>", template, re.S)
    assert match, "main inline script not found"
    with tempfile.TemporaryDirectory() as tmp:
        path = os.path.join(tmp, "aurora.js")
        with io.open(path, "w", encoding="utf-8") as fh:
            fh.write(match.group(1))
        proc = subprocess.run([node, "--check", path],
                              capture_output=True, text=True)
    assert proc.returncode == 0, proc.stderr or proc.stdout


def test_seasonal_wraps_are_local_date_driven_and_offline(template):
    """Holiday themes are local calendar windows, not a network lookup."""
    for marker in (
        "function seasonFor(", "function seasonRuns(",
        "function wrapYearFor(", "function yearEndSeason(",
        "function applySeasonTheme(", "document.body.className",
        "function birthdayValue(",
        "function saveBirthday(", "function clearBirthday(",
        "function seasonSettingsCard(",
        "aurora_birthday", "Seasonal wraps", "Seasonal Wrapped",
        "Key data recorded in ", '"runs in "+wrapYear',
        "Christmas", "New Year", "Valentine&apos;s Day", "July 4",
        "Thanksgiving", "Birthday",
        "body.season-christmas", "body.season-newyear",
        "body.season-valentines", "body.season-birthday",
        "body.season-july4", "body.season-thanksgiving",
    ):
        assert marker in template, marker
    source = _function_source(template, "seasonFor")
    assert "fetch(" not in source
    assert "http://" not in source and "https://" not in source
    theme_source = _function_source(template, "applySeasonTheme")
    assert "fetch(" not in theme_source
    assert "http://" not in theme_source and "https://" not in theme_source
    # The birthday setting is per-browser, like the lift log.
    assert "stored only in this browser" in template
    assert 'localStorage.setItem("aurora_birthday"' in template


def test_seasonal_windows_behave_in_javascript(template):
    """Exercise the real seasonFor function with fixed local dates."""
    node = shutil.which("node")
    if not node:
        pytest.skip("node is not installed; JavaScript behaviour check unavailable")

    names = ("isoOf", "parseBirthday", "seasonDayNumber", "seasonDate",
             "seasonWindow", "seasonFor", "wrapYearFor", "yearEndSeason")
    harness = "\n".join(
        [_function_source(template, name) for name in names]
        + [r"""
function idAt(day, birthday){
  var s=seasonFor(new Date(day+"T12:00:00"), birthday||"");
  return s?s.id:"standard";
}
function expect(day, birthday, want){
  var got=idAt(day,birthday);
  if(got!==want) throw new Error(day+" birthday="+birthday+" got "+got+" want "+want);
}
expect("2026-12-10","","christmas");
expect("2026-12-01","","christmas");
expect("2026-12-26","","christmas");
expect("2026-11-30","","standard");
expect("2026-12-27","","newyear");
expect("2027-01-01","","newyear");
expect("2027-01-02","","newyear");
expect("2027-01-03","","standard");
expect("2027-02-07","","valentines");
expect("2027-02-14","","valentines");
expect("2027-02-15","","standard");
expect("2027-06-28","","july4");
expect("2027-07-05","","july4");
expect("2027-07-06","","standard");
expect("2026-11-23","","thanksgiving");
expect("2026-11-26","","thanksgiving");
expect("2026-11-29","","thanksgiving");
expect("2026-11-30","","standard");
expect("2026-12-24","12-25","birthday");
expect("2026-12-25","12-25","birthday");
expect("2026-12-26","12-25","birthday");
expect("2026-12-27","12-25","newyear");
expect("2026-06-14","06-15","birthday");
expect("2026-06-16","06-15","birthday");
expect("2026-06-17","06-15","standard");
expect("2026-12-31","12-31","birthday");
expect("2027-01-01","12-31","birthday");
expect("2027-01-02","12-31","newyear");
var s=seasonFor(new Date("2026-12-10T12:00:00"),"");
if(s.start!=="2026-12-01"||s.end!=="2026-12-26")
  throw new Error("christmas window "+s.start+" "+s.end);
var n=seasonFor(new Date("2027-01-01T12:00:00"),"");
if(n.start!=="2026-12-27"||n.end!=="2027-01-02")
  throw new Error("new year window "+n.start+" "+n.end);
function wy(day){
  var d=new Date(day+"T12:00:00");
  return wrapYearFor(d,seasonFor(d,""));
}
if(wy("2026-12-31")!==2026) throw new Error("Dec 31 wrapped the wrong year");
if(wy("2027-01-01")!==2026) throw new Error("Jan 1 wrapped the wrong year");
if(wy("2027-01-02")!==2026) throw new Error("Jan 2 wrapped the wrong year");
if(wy("2027-01-03")!==2027) throw new Error("outside New Year moved the year");
if(wy("2026-12-10")!==2026) throw new Error("Christmas moved the year");
if(yearEndSeason(seasonFor(new Date("2026-12-10T12:00:00"),""))!==true)
  throw new Error("Christmas should be a year-end wrap");
if(yearEndSeason(seasonFor(new Date("2026-12-27T12:00:00"),""))!==true)
  throw new Error("New Year should be a year-end wrap");
if(yearEndSeason(seasonFor(new Date("2027-02-14T12:00:00"),""))!==false)
  throw new Error("Valentine's should use its window");
if(yearEndSeason(seasonFor(new Date("2026-11-26T12:00:00"),""))!==false)
  throw new Error("Thanksgiving should use its window");
if(yearEndSeason(null)!==false) throw new Error("no season cannot be year-end");
"""],
    )
    with tempfile.TemporaryDirectory() as tmp:
        path = os.path.join(tmp, "seasons.js")
        with io.open(path, "w", encoding="utf-8") as fh:
            fh.write(harness)
        proc = subprocess.run([node, path], capture_output=True, text=True)
    assert proc.returncode == 0, proc.stderr or proc.stdout
