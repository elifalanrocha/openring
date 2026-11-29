"""Checks on the single-file dashboard that need no browser."""

import json
import re
import shutil
import subprocess
from pathlib import Path

import pytest

PAGE = (Path(__file__).resolve().parents[1] / "openring" / "static" / "index.html").read_text(encoding="utf-8")


def run_js(code: str):
    """Run a script with Node.js and return what it prints as JSON (skips without Node.js)."""
    node = shutil.which("node")
    if not node:
        pytest.skip("needs Node.js")
    out = subprocess.run([node, "-e", code], capture_output=True, text=True, encoding="utf-8", timeout=60,
                         check=True).stdout  # Node prints UTF-8; the system default would garble "·" on Windows
    return json.loads(out)


def test_campaigns_warn_about_calls_outside_8am_to_9pm_where_the_person_is():
    start = PAGE.index("const US_ZONES")
    code = PAGE[start:PAGE.index("\n}\n", PAGE.index("function callingHours")) + 2]
    checks = """
    const at = (numbers, start, end) => callingHours(numbers, new Date(start), end && new Date(end), "Europe/Lisbon")
      .map(x => x.zone + " " + x.at.toISOString());
    console.log(JSON.stringify({
      // 8 AM in New York on 2 Nov 2026 is 5 AM in Los Angeles, and 6 AM in Denver, 7 AM in Chicago.
      us: at(["+12125550100"], "2026-11-02T13:00:00Z"),
      hawaii: at(["+18085550100"], "2026-11-02T17:00:00Z"),
      saoPaulo: at(["+5511912345678"], "2026-11-02T12:00:00Z"),
      acre: at(["+5568912345678"], "2026-11-02T12:00:00Z"),
      lateWindow: at(["+5511912345678"], "2026-11-02T23:30:00Z", "2026-11-03T01:00:00Z"),
      unknownCode: at(["+999123456789"], "2026-11-02T06:00:00Z"),
      london: at(["+447700900123"], "2026-11-02T10:00:00Z"),
    }));
    """
    got = run_js(code + checks)
    assert got["us"] == ["America/Chicago 2026-11-02T13:00:00.000Z", "America/Denver 2026-11-02T13:00:00.000Z",
                         "America/Los_Angeles 2026-11-02T13:00:00.000Z"]
    # 7 AM in Honolulu, past 9 AM on the whole mainland: the area code says Hawaii.
    assert got["hawaii"] == ["Pacific/Honolulu 2026-11-02T17:00:00.000Z"]
    assert got["saoPaulo"] == []  # 9 AM
    assert got["acre"] == ["America/Rio_Branco 2026-11-02T12:00:00.000Z"]  # 7 AM: Acre is two hours behind Brasília
    # 8:30 PM to 10 PM in São Paulo: the first check past 9 PM is at 9:15 PM.
    assert got["lateWindow"] == ["America/Sao_Paulo 2026-11-03T00:15:00.000Z"]
    assert got["unknownCode"] == ["Europe/Lisbon 2026-11-02T06:00:00.000Z"]  # this computer's zone: 6 AM
    assert got["london"] == []


def test_the_assistant_editor_escapes_call_limits_from_an_imported_assistant():
    """An import saves what the other account has, even a value OpenRing would refuse: it must not run as HTML."""
    assert not re.findall(r"\$\{a\.messagePlan\?\.idle(?:TimeoutSeconds|MessageMaxSpokenCount)", PAGE)
    assert 'value="${limitsShown.silence}"' not in PAGE and 'value="${esc(limitsShown.silence)}"' in PAGE


def test_the_assistant_editor_keeps_a_limit_left_as_shown():
    line = next(x for x in PAGE.splitlines() if "const limitTyped" in x)
    got = run_js(line + """
    console.log(JSON.stringify({
      rounded: limitTyped("2", 2, 60, 90),  // 90 s, shown as 2 minutes and left alone
      unset: limitTyped("10", 10, 60, undefined) ?? "unset",
      emptied: limitTyped("", 2, 60, 90),
      typed: limitTyped("5", 2, 60, 90),
      seconds: limitTyped("20", 30, 1, undefined),
    }));""")
    assert got == {"rounded": 90, "unset": "unset", "emptied": 90, "typed": 300, "seconds": 20}
    # A limit under 30 s would round to 0 minutes, which the field refuses: nothing on the page could be saved.
    assert "minutes: Math.max(1, Math.round(" in PAGE


def test_nothing_else_is_called_app():
    # The page finds its root by this id; a form field with the same one would take its place.
    assert PAGE.count('id="app"') == 1


def test_dates_use_the_interface_language():
    # The page is in English; dates in the browser's language read "30 de out." among English words.
    assert not re.search(r"toLocale(Date|Time)?String\(\s*(\[\]|undefined)?\s*[,)]", PAGE)
    assert 'const LOCALE = "en-US"' in PAGE


def test_provider_disconnect_requires_a_second_click_before_expiry():
    helper_start = PAGE.find("const disconnectConfirmations")
    helper = PAGE[helper_start:PAGE.index("async function viewProviders")] if helper_start >= 0 else ""
    handlers = PAGE[PAGE.index("  const run = {", PAGE.index("async function viewProviders")):
                    PAGE.index('  v.querySelectorAll("[data-action]")', PAGE.index("async function viewProviders"))]
    got = run_js("""
    const assert = require('node:assert/strict');
    let now = 0, nextTimer = 0, requests = 0, refreshed = 0, failed = false;
    const timers = new Map();
    Date.now = () => now;
    const setTimeout = (fn) => { timers.set(++nextTimer, fn); return nextTimer; };
    const clearTimeout = id => timers.delete(id);
    const api = async () => { requests++; if (failed) throw Error('test failure'); };
    const viewProviders = () => { refreshed++; };
    let error;
    const status = (p, text) => { error = text; };
    const sentence = text => text;
    """ + helper + handlers + """
    (async () => {
      const p = {id: 'fake-provider'};
      const first = {textContent: 'Disconnect'}, other = {textContent: 'Disconnect'};
      await run.disconnect(p, first);
      assert.equal(requests, 0);
      assert.equal(first.textContent, 'Confirm disconnect');
      assert.equal(first.disabled, undefined);
      // Arming one card must not confirm another card.
      await run.disconnect(p, other);
      assert.equal(requests, 0);
      now = 1000;
      await run.disconnect(p, first);
      assert.equal(requests, 1);
      assert.equal(refreshed, 1);
      assert.equal(first.disabled, true);
      assert.equal(timers.size, 1); // The confirmed button's timer was cleared.
      // A late click must re-arm, even if the browser delayed the timeout callback.
      now = 4000;
      await run.disconnect(p, other);
      assert.equal(requests, 1);
      assert.equal(other.textContent, 'Confirm disconnect');
      for (const fn of timers.values()) fn();
      assert.equal(other.textContent, 'Disconnect');
      // After expiry a fresh click only asks for confirmation.
      await run.disconnect(p, other);
      assert.equal(requests, 1);
      failed = true;
      await run.disconnect(p, other);
      assert.equal(requests, 2);
      assert.equal(other.disabled, false);
      assert.equal(other.textContent, 'Disconnect');
      assert.equal(error, 'test failure');
      await run.disconnect(p, other);
      assert.equal(requests, 2); // A failed request also needs fresh confirmation.
      console.log(JSON.stringify({ok: true}));
    })().catch(err => { console.error(err); process.exitCode = 1; });
    """)
    assert got == {"ok": True}
    assert 'run[b.dataset.action](byCard(b.dataset.card), b)' in PAGE


def test_the_campaign_form_asks_for_retries_only_above_one_try_and_counts_people_not_calls():
    assert 'id="cmpTries"' in PAGE and "body.retryPlan = { maxAttempts: tries, delayMinutes: 60 }" in PAGE
    assert "const called = new Set(calls.map(([, e], n) => e.index ?? n))" in PAGE


def test_routes_of_transcribers_and_voices_are_listed_edited_and_chosen_in_the_assistant_editor():
    # Every kind is listed, told apart by kindOf.
    assert "/model-route?kind" not in PAGE and PAGE.count('api("/model-route")') == 3
    assert 'href="#routes/new-transcriber"' in PAGE and 'href="#routes/new-voice"' in PAGE
    assert 'name="tr"' in PAGE and 'name="vr"' in PAGE  # a route for the transcriber and for the voice
    assert "layerSaved(" in PAGE and "routeId: route.id, provider: first.provider" in PAGE
    # A route of transcribers or voices has no speed to measure and no latency limit.
    assert "${r.id && isModel ?" in PAGE and 'isModel && $("#rl").checked' in PAGE


def test_the_assistant_editor_picks_a_kokoro_voice_from_a_list_grouped_by_language():
    start = PAGE.index("// Kokoro's voices by language")
    code = PAGE[start:PAGE.index("const NEW_ASSISTANT", start)]
    got = run_js("""
    const esc = value => String(value).replace(/&/g, "&amp;").replace(/</g, "&lt;")
      .replace(/>/g, "&gt;").replace(/"/g, "&quot;");
    const option = (value, label, current) =>
      `<option value="${esc(value)}" ${value === current ? "selected" : ""}>${esc(label)}</option>`;
    """ + code + """
    console.log(JSON.stringify({
      english: voiceField("kokoro", "am_adam"),
      portuguese: voiceField("kokoro", "pf_dora"),
      other: voiceField("11labs", "custom-voice"),
      unknown: voiceField("kokoro", "custom"),
    }));
    """)
    assert '<optgroup label="American English">' in got["english"]
    assert '<option value="am_adam" selected>am_adam</option>' in got["english"]
    assert '<option value="af_heart" selected>af_heart</option>' not in got["english"]
    assert '<optgroup label="Brazilian Portuguese">' in got["portuguese"]
    assert '<option value="pf_dora" selected>pf_dora</option>' in got["portuguese"]
    assert got["other"] == '<input name="vv" aria-label="Voice ID" value="custom-voice">'
    # A voice from an import that the list does not know is kept, not silently replaced.
    assert '<optgroup label="Other"><option value="custom" selected>custom</option></optgroup>' in got["unknown"]


EDITOR_PRELUDE = """
const usd = n => n == null ? "—" : "$" + (n === 0 ? "0" : n >= 1 ? n.toFixed(2) : n.toPrecision(2));
const SUGGESTED_MODEL = { groq: "openai/gpt-oss-20b" }, SUGGESTED_VOICE = { kokoro: "af_heart" };
const ORDER_NAMES = {}, PRESET_VALUES = {}, PRESETS = [], restLabel = s => s, ms = n => n;
"""

EDITOR_CHECKS = """
priceList = { llm: {},
  stt: { deepgram: { "*": 0.0077, "nova-3:multi": 0.0092 }, soniox: { "*": 0.002 }, whisper: { "*": 0 } },
  tts: { "11labs": { "*": 40 }, kokoro: { "*": 0 }, cartesia: { "*": 39.2 }, inworld: { "inworld-tts-2": 25 } } };
const none = () => ({});
const names = (kind, order, models) => nextOrder(models, order, none, kind).map(m => m.provider);
const p = n => ({ provider: n });
const resting = m => m.provider === "kokoro" ? { restingSeconds: 60 } : {};
console.log(JSON.stringify({
  voices: names("voice", "cheapest", [p("11labs"), p("inworld"), p("kokoro"), p("cartesia")]),
  listen: names("transcriber", "cheapest", [p("deepgram"), p("made-up"), p("soniox")]),
  listed: names("voice", "listed", [p("11labs"), p("kokoro")]),
  resting: nextOrder([p("kokoro"), p("cartesia")], "cheapest", resting, "voice").map(m => m.provider),
  label: [memberLabel("voice", { provider: "11labs", voiceId: "v1", model: "x" }),
          memberLabel("transcriber", { provider: "deepgram", model: "nova-3" }),
          memberLabel("transcriber", p("soniox")), memberLabel("model", { provider: "groq", model: "m" })],
  kinds: [kindOf({}), kindOf({ kind: "voice" })],
  text: [unitText("voice", p("kokoro")), unitText("voice", p("11labs")), unitText("transcriber", p("deepgram")),
         unitText("voice", p("inworld")), unitText("transcriber", p("nope"))],
  defaults: [DEFAULT_MEMBER.transcriber("deepgram"), DEFAULT_MEMBER.voice("kokoro"), DEFAULT_MEMBER.voice("11labs")],
}));
"""


def test_the_editor_orders_a_route_of_voices_and_transcribers_by_price_and_names_their_members():
    start = PAGE.index("const kindOf")
    got = run_js(EDITOR_PRELUDE + PAGE[start:PAGE.index("async function viewRoutes")] + EDITOR_CHECKS)
    # A price that is unknown (a member priced only per model, one nobody priced) comes last, in the order listed.
    assert got["voices"] == ["kokoro", "cartesia", "11labs", "inworld"]
    assert got["listen"] == ["soniox", "deepgram", "made-up"]
    assert got["listed"] == ["11labs", "kokoro"] and got["resting"] == ["cartesia", "kokoro"]  # resting goes last
    assert got["label"] == ["11labs · v1", "deepgram · nova-3", "soniox", "groq · m"]
    assert got["kinds"] == ["model", "voice"]
    assert got["text"] == ["free", "$40.00 per 1M characters", "$0.0077 per minute", "price unknown", "price unknown"]
    assert got["defaults"] == [{"provider": "deepgram", "model": "nova-3"},
                               {"provider": "kokoro", "voiceId": "af_heart"}, {"provider": "11labs", "voiceId": ""}]



def test_a_routes_member_names_reach_the_page_only_escaped():
    """A provider, model or voice ID may come from an import or the API: it must never run as HTML."""
    uses = [line for line in PAGE.splitlines()
            if ("memberLabel(" in line or "memberName(" in line) and "const memberLabel" not in line
            and "const memberName" not in line and "const keyOf" not in line]  # keyOf is a map key, never shown
    assert len(uses) >= 3
    for line in uses:
        assert "textContent" in line or "esc(memberLabel(" in line, line.strip()[:100]


def test_the_remember_callers_box_turns_memory_on_and_off_keeping_its_other_settings():
    line = next(x for x in PAGE.splitlines() if x.strip().startswith("callerMemory: f.get("))
    got = run_js("""
    const form = ticked => ({ get: () => ticked ? "on" : null });
    const saved = (ticked, a) => { const f = form(ticked); return ({ %s }).callerMemory ?? "unset"; };
    console.log(JSON.stringify({
      never: saved(false, {}),
      on: saved(true, {}),
      onKeeps: saved(true, { callerMemory: { enabled: false, calls: 5 } }),
      off: saved(false, { callerMemory: { enabled: true, calls: 5 } }),
      offFromTrue: saved(false, { callerMemory: true }),
      onFromTrue: saved(true, { callerMemory: true }),
    }));""" % line.strip().rstrip(","))
    assert got == {"never": "unset", "on": {"enabled": True}, "onKeeps": {"enabled": True, "calls": 5},
                   "off": {"enabled": False, "calls": 5}, "offFromTrue": {"enabled": False},
                   "onFromTrue": {"enabled": True}}
    box = next(x for x in PAGE.splitlines() if 'name="memOn"' in x)
    assert "A caller ID can be faked" in box  # the warning sits next to the box


def test_the_menu_folds_to_its_icons_and_scrolls_without_a_bar():
    assert 'id="fold"' in PAGE and ".app.folded .rail nav a { font-size: 0;" in PAGE
    assert ".rail { scrollbar-width: none; }" in PAGE and ".rail::-webkit-scrollbar { display: none; }" in PAGE
    assert 'store.get("openring-menu") === "folded"' in PAGE  # the choice is remembered
    assert "a.title = a.textContent.trim()" in PAGE  # a folded link still says what it is


def test_the_language_select_lists_code_and_name_pairs_with_follow_the_caller_first():
    # Each entry is a [code, name] pair of strings; "multi" (Follow the caller) stays first.
    line = re.search(r"^const LANGUAGES = (\[.*\]);$", PAGE, re.M).group(1)
    pairs = json.loads(line)
    assert pairs[0] == ["multi", "Follow the caller"]
    assert all(isinstance(p, list) and len(p) == 2 and all(isinstance(s, str) and s for s in p) for p in pairs)
    assert len({code for code, _ in pairs}) == len(pairs)



def test_destructive_actions_ask_in_the_page_never_in_the_browsers_own_box():
    code = re.sub(r"//.*", "", PAGE)
    assert not re.search(r"\b(confirm|alert|prompt)\(", code)
    assert 'id="askDialog"' in PAGE and "function ask(" in PAGE
    assert PAGE.count("await ask(") >= 9


def test_keyboards_can_skip_the_menu_and_labels_point_at_their_controls():
    assert 'class="skip" href="#view"' in PAGE and '<main id="view" tabindex="-1">' in PAGE
    assert 'id="pageTitle" tabindex="-1"' in PAGE  # focused on each new page, so a screen reader hears its name
    assert "function linkLabels(" in PAGE and "label.htmlFor = control.id" in PAGE
    assert 'window.addEventListener("beforeunload"' in PAGE  # an editor with changes asks before leaving


def test_the_dashboard_calls_no_font_service_and_serves_its_own_typeface():
    from fastapi.testclient import TestClient

    from openring.api import create_app
    from openring.config import Settings
    from openring.store import Store

    assert "googleapis" not in PAGE and "gstatic" not in PAGE
    assert 'url("/fonts/archivo.woff2")' in PAGE
    client = TestClient(create_app(Settings(api_key="k", public_url="", db_path=":memory:"), Store(":memory:")))
    font = client.get("/fonts/archivo.woff2")
    assert font.status_code == 200 and font.headers["content-type"] == "font/woff2" and font.content[:4] == b"wOF2"
    assert (Path(__file__).resolve().parents[1] / "openring" / "static" / "fonts" / "archivo-OFL.txt").is_file()


def test_assistants_open_beside_their_list_and_the_prompt_has_the_industrys_name():
    assert "function assistantList(" in PAGE and 'class="split"' in PAGE
    assert 'history.replaceState(null, "", "#assistants/" + items[0].id)' in PAGE  # the first one opens, by address
    assert '<label for="sys">System prompt</label>' in PAGE and ">Instructions<" not in PAGE
    assert "@media (prefers-reduced-motion: reduce) { #view > * { animation: none; } }" in PAGE


def test_the_dashboard_offers_a_recording_and_an_escalations_page():
    assert '<label for="annId">Play a recording instead of talking</label>' in PAGE
    assert 'fetch("/announcement", { method: "POST"' in PAGE
    assert "escalations: viewEscalations" in PAGE and 'href="#escalations"' in PAGE
    assert 'api("/escalation", { method: "POST"' in PAGE


def test_motion_is_quiet_and_switching_assistants_keeps_the_list_still():
    assert "@keyframes grow-x" in PAGE and "@keyframes grow-y" in PAGE
    assert ".stack span, .bars .bar, .split > .editor-col { animation: none; }" in PAGE  # off with reduced motion
    assert 'const keptList = v.querySelector(".split > .sidelist");' in PAGE
    assert 'list.querySelector("nav").scrollTop = keptScroll;' in PAGE


def test_the_voice_language_is_saved_unless_the_voice_names_its_own():
    line = next(x for x in PAGE.splitlines() if x.strip().startswith("language: VOICE_LANGUAGE_FREE"))
    free = re.search(r"^const VOICE_LANGUAGE_FREE = (\[.*\]);$", PAGE, re.M).group(1)
    got = run_js("""
    const VOICE_LANGUAGE_FREE = %s;
    const saved = (vp, vlang, vo) => {
      const f = { get: k => ({ vp, vlang })[k] };
      return ({ %s }).language ?? "unset";
    };
    console.log(JSON.stringify({
      picked: saved("11labs", "pt-BR", {}),
      sameAsTranscriber: saved("kokoro", "", { language: "es" }),
      deepgramKeeps: saved("deepgram", "fr", { language: "en" }),
    }));""" % (free, re.sub(r"\s*\},?$", "", line.strip())))
    assert got == {"picked": "pt-BR", "sameAsTranscriber": "unset", "deepgramKeeps": "en"}
    assert 'option("", "Same as the transcriber", vo.language || "")' in PAGE  # empty: the transcriber's language


def test_the_background_sound_is_saved_as_vapi_spells_it():
    line = next(x for x in PAGE.splitlines() if x.strip().startswith("backgroundSound: f.get("))
    got = run_js("""
    const saved = (bg, bgUrl, a) => {
      const f = { get: k => ({ bg, bgUrl })[k] };
      return ({ %s }).backgroundSound ?? "unset";
    };
    console.log(JSON.stringify({
      neverSet: saved("off", "", {}),
      office: saved("office", "", {}),
      url: saved("url", " https://x.test/rain.mp3 ", {}),
      offAfterOffice: saved("off", "", { backgroundSound: "office" }),
      offStaysOff: saved("off", "", { backgroundSound: "off" }),
      urlWithoutOne: saved("url", "", { backgroundSound: "https://x.test/a.wav" }),
    }));""" % line.strip().rstrip(","))
    assert got == {"neverSet": "unset", "office": "office", "url": "https://x.test/rain.mp3", "offAfterOffice": "off",
                   "offStaysOff": "off", "urlWithoutOne": "off"}
    assert 'value="${esc(bgKind === "url" ? a.backgroundSound : "")}"' in PAGE  # a saved URL reaches the page escaped


def test_the_analysis_box_keeps_the_plan_and_the_schema_turns_data_on_and_off():
    fn = re.search(r"^function analysisSaved\(.*?^}$", PAGE, re.M | re.S).group(0)
    got = run_js(fn + """
    const schema = { type: "object" };
    console.log(JSON.stringify({
      neverOn: analysisSaved(null, null, undefined) ?? "unset",
      on: analysisSaved("on", null, undefined),
      withData: analysisSaved("on", schema, { summaryPlan: { messages: [] } }),
      dataOff: analysisSaved("on", null, { structuredDataPlan: { enabled: true, schema } }),
      off: analysisSaved(null, null, { summaryPlan: {} }),
    }));""")
    assert got == {"neverOn": "unset", "on": {},
                   "withData": {"summaryPlan": {"messages": []}, "structuredDataPlan": {"enabled": True,
                                                                                       "schema": {"type": "object"}}},
                   "dataOff": {"structuredDataPlan": {"enabled": False, "schema": {"type": "object"}}},
                   "off": None}


def test_the_evals_page_example_is_an_eval_the_server_takes():
    from openring import evals

    example = re.search(r"^const EVAL_EXAMPLE = (JSON\.stringify\(\[.*?\], null, 2\));$", PAGE, re.M | re.S).group(1)
    messages = json.loads(run_js(f"console.log(JSON.stringify({example}))"))
    assert evals.check_eval({"name": "x", "messages": messages})["messages"] == messages
    assert "evals: viewEvals" in PAGE and 'data-view="evals"' in PAGE


def test_the_editor_links_structured_outputs_and_keeps_the_rest_of_the_artifact_plan():
    fn = re.search(r"^function withOutputs\(.*?^}$", PAGE, re.M | re.S).group(0)
    got = run_js(fn + """
    console.log(JSON.stringify({
      noneToPick: withOutputs({ recordingEnabled: true }, null),
      picked: withOutputs({ recordingEnabled: true }, ["o1"]),
      unpicked: withOutputs({ structuredOutputIds: ["o1"] }, []),
      neverLinked: withOutputs(undefined, []) ?? "unset",
    }));""")
    assert got == {"noneToPick": {"recordingEnabled": True},
                   "picked": {"recordingEnabled": True, "structuredOutputIds": ["o1"]},
                   "unpicked": {"structuredOutputIds": []}, "neverLinked": "unset"}


def test_the_outputs_page_example_is_a_schema_the_server_takes():
    from openring import analysis

    example = re.search(r"^const OUTPUT_EXAMPLE = (JSON\.stringify\(.*?\));$", PAGE, re.M).group(1)
    schema = json.loads(run_js(f"console.log(JSON.stringify({example}))"))
    assert analysis.check_output({"name": "booking", "schema": schema})["schema"] == schema
    assert "outputs: viewOutputs" in PAGE


def test_every_provider_has_a_logo_the_server_serves():
    from openring.providers import ALIASES, LLM_PROVIDERS, STT_PROVIDERS, TTS_PROVIDERS

    from test_api import make_client

    listed = set(json.loads("[" + re.search(r"const PROVIDER_ICONS = new Set\(\[(.*?)\]\);", PAGE, re.S).group(1)
                            .rstrip().rstrip(",") + "]"))
    providers = {p for p in [*STT_PROVIDERS, *TTS_PROVIDERS, *LLM_PROVIDERS] if p not in ALIASES}
    assert providers - listed == set()
    client = make_client()
    missing = [p for p in sorted(listed) if client.get(f"/icons/{p}.svg").status_code != 200]
    assert missing == []


def test_a_presets_voice_model_is_saved_until_the_voice_changes():
    fn = re.search(r"^function layerSaved\(.*?^}$", PAGE, re.M | re.S).group(0)
    got = run_js(fn + """
    const form = values => ({ get: k => values[k] ?? null });
    console.log(JSON.stringify({
      preset: layerSaved("voice", null, form({ vp: "11labs", vv: "v1", vmodel: "eleven_flash_v2_5" }),
                         { provider: "kokoro" }).model,
      kept: layerSaved("voice", null, form({ vp: "11labs", vv: "v1", vmodel: "" }),
                       { provider: "11labs", model: "m" }).model,
      other: layerSaved("voice", null, form({ vp: "cartesia", vv: "v1", vmodel: "" }),
                        { provider: "11labs", model: "m" }).model ?? null,
    }));""")
    assert got == {"preset": "eleven_flash_v2_5", "kept": "m", "other": None}
    assert 'name="vmodel"' in PAGE and '$("[name=vmodel]").value = "";' in PAGE  # changing the voice clears it


def test_the_advanced_tab_fields_are_in_the_form():
    names = json.loads(re.search(r"^const ADVANCED_FIELDS = (\[.*?\]);$", PAGE, re.M).group(1))
    assert all(f'name="{n}"' in PAGE for n in [*names, "maxmin"])
    assert '["advanced", "Advanced"]' in PAGE and '["traffic", "Traffic"]' in PAGE and '<h3>Caller</h3>' not in PAGE


def test_short_class_names_used_by_the_lists_are_not_restyled_elsewhere():
    """A bare `.link` rule for the test-call dialog once striped every Calls row and squeezed every list tile."""
    assert "\n.link {" not in PAGE and "\n.link::" not in PAGE
    assert PAGE.count("@keyframes ping ") <= 1


def test_table_headers_are_not_sticky_inside_their_scrolling_box():
    """A sticky header inside the tables' horizontal scroll box was pushed down over the first rows."""
    head = PAGE.split(".table th {", 1)[1].split("}", 1)[0]
    assert "sticky" not in head


def test_calls_show_how_they_ended_their_facts_and_each_replys_wait_and_evals_their_recent_runs():
    assert 'aria-label="Call facts"' in PAGE and 'data-copy="${esc(c.id)}"' in PAGE
    assert '<th class="hide-sm">Ended</th>' in PAGE and '<th class="hide-sm">Success</th>' in PAGE
    assert 'class="rundot ' in PAGE and "Results appear here after calls end." in PAGE
    assert 'id="findA"' in PAGE and "#calls?number=" in PAGE
    # The first reply after the caller spoke carries turn 0's wait; the greeting before anyone spoke carries none.
    helpers = PAGE[PAGE.index("const LIGHTS"):PAGE.index("const card")]
    row = PAGE[PAGE.index("function transcriptRow"):PAGE.index("// Who, on which line")]
    got = run_js("const esc = s => String(s); const ms = n => n + ' ms';" + helpers + "\n" + row + """
    const html = transcriptHtml([{role: "assistant", message: "Hi"}, {role: "user", message: "Yo"},
      {role: "assistant", message: "Sure"}, {role: "assistant", message: "More"}, {role: "user", message: "Ok"},
      {role: "assistant", message: "Done"}], [{turnLatency: 900}, {turnLatency: 2500}]);
    console.log(JSON.stringify([...html.matchAll(/class="lat-note ?([^"]*)"[^>]*>([^<]*)/g)].map(m => m.slice(1))));""")
    assert got == [["", "900 ms"], ["bad", "2500 ms"]]


def test_calls_can_be_narrowed_by_words_assistant_and_how_they_ended():
    assert 'id="callFind"' in PAGE and 'id="callAsst"' in PAGE and 'id="callWhy"' in PAGE
    assert 'data-text="${esc([caller(c), c.id' in PAGE  # what was said is searchable, not only the number


def test_a_campaign_shows_each_persons_call_length_cost_and_verdict():
    head = '<th class="num hide-sm">Duration</th><th class="num hide-sm">Cost</th><th class="hide-sm">Success</th>'
    assert head in PAGE
    assert "Turn on Analyze calls to judge them" in PAGE


def test_ctrl_k_goes_anywhere_and_has_a_button():
    assert 'id="jumpDialog"' in PAGE and "function openJump()" in PAGE and 'id="jump"' in PAGE
    assert '(e.ctrlKey || e.metaKey) && e.key.toLowerCase() === "k"' in PAGE


def test_data_is_drawn_in_one_ink_and_a_failed_fetch_is_not_kept():
    assert PAGE.count("--data: #") == 3  # light, dark by the system, dark by choice
    assert ".bars .bar { background: var(--data);" in PAGE and ".bars .bar.spend { background: var(--data); }" in PAGE
    assert "catch(() => { recentCallsCache = null; return []; })" in PAGE
    assert '<details class="carriers"${nums.length ? "" : " open"}>' in PAGE


def test_model_providers_have_names_and_a_numbers_remove_is_quiet():
    assert 'openai: "OpenAI"' in PAGE and "option(p, modelName(p)," in PAGE
    assert '<button class="btn ghost small quiet-danger" data-del="${esc(n.id)}">Remove' in PAGE
    assert "on this assistant's calls" in PAGE  # the model line agrees with the cost and time strip


def test_a_squad_of_one_reads_in_the_singular_and_an_empty_knowledge_page_offers_the_upload():
    assert 'assistant${s.members?.length === 1 ? "" : "s"}' in PAGE
    assert 'id="pickFiles"' in PAGE and 'class="btn ghost small quiet-danger" data-del="${esc(file.id)}">Delete' in PAGE


def test_a_call_leads_with_one_summary_strip_not_seven_cards():
    assert 'class="panel callsum"' in PAGE and "const stats = [" in PAGE
    assert 'class="cards compact"' not in PAGE


def test_evals_and_outputs_are_written_in_fields_with_the_json_one_click_away():
    assert 'id="evalSteps"' in PAGE and "stepsToMessages" in PAGE and 'id="addStep"' in PAGE
    assert 'id="outFields"' in PAGE and "fieldsToSchema" in PAGE and 'id="outRegex"' in PAGE
    assert PAGE.count('<details class="advanced-json">') == 2  # the hand-written JSON stays, folded


def test_tools_have_a_page_and_the_assistant_tab_points_to_it():
    assert "async function viewTools()" in PAGE and 'href="#tools" data-view="tools"' in PAGE
    assert "tools: viewTools" in PAGE and 'Make one on the <a href="#tools">Tools</a> page.' in PAGE
    assert "POST /tool" not in PAGE.split("async function viewTools", 1)[0].split("No saved tools yet", 1)[-1][:200]


def test_home_says_what_needs_attention_and_settings_has_alerts():
    assert "function attention(s, assistants, info)" in PAGE and 'aria-label="Needs attention"' in PAGE
    assert 'const LOCAL = ["ollama", "whisper", "kokoro"]' in PAGE  # a local provider needs no key to be missing
    assert 'id="alertForm"' in PAGE and '["alerts", "Alerts"]' in PAGE


def test_dashboard_names_a_missing_page_and_alerts_can_be_tested():
    html = (Path(__file__).parent.parent / "openring" / "static" / "index.html").read_text(encoding="utf-8")
    assert "There is no page called" in html and "/settings/alerts/test" in html
    assert "Call facts</h2>" not in html


def test_dashboard_forms_share_one_width_and_the_jump_box_reaches_every_page():
    html = (Path(__file__).parent.parent / "openring" / "static" / "index.html").read_text(encoding="utf-8")
    assert 'class="panel" style="max-width' not in html and "auto-fit, minmax(290px" in html
    assert "Object.keys(views)" in html and '"New assistant", "assistants/new"' in html
    assert "<span class=\"avatar\">${r.models.length}</span>" not in html


def test_knowledge_file_picker_is_a_styled_button_not_the_browsers_own_text():
    html = (Path(__file__).parent.parent / "openring" / "static" / "index.html").read_text(encoding="utf-8")
    assert 'id="files" name="file" multiple hidden' in html and "No file chosen" in html


def test_a_saved_tool_can_be_edited_without_losing_what_the_form_hides():
    assert 'data-edit="${esc(t.id)}"' in PAGE and 'method: editing ? "PATCH" : "POST"' in PAGE
    # Each nested object is built on the saved one, because PATCH replaces top-level keys whole.
    for kept in ("...old.function", "...old.server", "...rest[at]", "...old.server?.headers", "...r.was?.prop"):
        assert kept in PAGE
