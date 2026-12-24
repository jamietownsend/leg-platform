"""Browser-helper compatibility with stubbed credentials; no real authenticator is used."""

import html
import json
import re
import shutil
import subprocess
import tempfile
from pathlib import Path

from django.conf import settings
from django.test import SimpleTestCase


def find_chrome():
    """A Chrome or Chromium on the PATH or at the usual place on Windows and macOS, else None."""
    found = next((
        found for name in ("chrome", "google-chrome", "chromium", "chromium-browser")
        if (found := shutil.which(name))
    ), None)
    return found or next((
        path for path in (
            r"C:\Program Files\Google\Chrome\Application\chrome.exe",
            r"C:\Program Files (x86)\Google\Chrome\Application\chrome.exe",
            "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome",
        ) if Path(path).exists()
    ), None)


def run_page(test, chrome, page, budget=10000):
    """Open the page in a headless Chrome and return the JSON the page wrote between RESULT and END."""
    with tempfile.TemporaryDirectory() as folder:
        path = Path(folder) / "passkeys.html"
        path.write_text(page, encoding="utf-8")
        result = subprocess.run(
            [chrome, "--headless=new", "--disable-gpu", f"--user-data-dir={folder}/profile",
             "--allow-file-access-from-files", f"--virtual-time-budget={budget}", "--dump-dom", path.as_uri()],
            capture_output=True, timeout=60, check=False,
        )
    match = re.search(r'<pre id="out">RESULT(.*?)END</pre>', result.stdout.decode("utf-8", "replace"), re.S)
    test.assertIsNotNone(match, f"No browser result (exit {result.returncode}).")
    return json.loads(html.unescape(match.group(1)))


class PasskeyRegistrationScriptTests(SimpleTestCase):
    def test_modes_reach_native_options_without_fallback_and_platform_result_is_not_submitted(self):
        chrome = find_chrome()
        if chrome is None:
            self.skipTest("no Chrome or Chromium found")
        static = Path(settings.BASE_DIR) / "leg_platform" / "static"
        # Inline scripts belong only to this disposable, offline test harness, not the portal.
        page = """
<!doctype html><meta charset="utf-8">
<input name="name" form="passkey-create" required>
<form id="passkey-create" data-passkey-register data-options="/options/" data-error="Cancelled: choose another method"
  data-pending="Follow the browser prompt"
  data-device-error="Local creation was not saved in the portal">
  <input name="csrfmiddlewaretoken" value="synthetic-csrf">
  <button name="mode" value="another_device">Another device</button>
  <button name="mode" value="this_device">This device</button>
  <p role="status" data-passkey-status></p>
</form><pre id="out"></pre>
<script>
const calls = [], native = [], submissions = [], out = {}, pending = [];
let cancel = true, attachment = null;
window.fetch = async (url, request) => {
  const data = JSON.parse(request.body);
  calls.push({url, data, csrf: request.headers["X-CSRFToken"], credentials: request.credentials});
  if (url !== "/options/") {
    submissions.push(data);
    return {ok: true, json: async () => ({redirect: "#saved"})};
  }
  const other = data.mode === "another_device";
  return {ok: true, json: async () => ({ceremony: "synthetic", options: {
    challenge: "AQIDBA", rp: {id: "localhost", name: "Test"},
    user: {id: "AQIDBA", name: "test@example.org", displayName: "Test"},
    pubKeyCredParams: [{type: "public-key", alg: -7}],
    excludeCredentials: [{type: "public-key", id: "AQIDBA"}],
    authenticatorSelection: {authenticatorAttachment: other ? "cross-platform" : "platform",
      residentKey: "required", requireResidentKey: true, userVerification: "required"},
    hints: [other ? "hybrid" : "client-device"]
  }})};
};
Object.defineProperty(navigator.credentials, "create", {value: async ({publicKey, mediation}) => {
  const status = document.querySelector("[data-passkey-status]");
  pending.push({role: status.getAttribute("role"), text: status.textContent});
  native.push({
    hints: publicKey.hints, selection: publicKey.authenticatorSelection,
    binaryChallenge: publicKey.challenge instanceof ArrayBuffer,
    binaryExcludedId: publicKey.excludeCredentials[0].id instanceof ArrayBuffer,
    challenge: Array.from(new Uint8Array(publicKey.challenge)),
    userId: Array.from(new Uint8Array(publicKey.user.id)),
    excludedId: Array.from(new Uint8Array(publicKey.excludeCredentials[0].id)),
    rp: publicKey.rp, algorithms: publicKey.pubKeyCredParams,
    conditional: mediation === "conditional"
  });
  if (cancel) throw new DOMException("Synthetic cancellation", "NotAllowedError");
  return {
    id: "AQIDBA", rawId: new Uint8Array([1, 2, 3, 4]).buffer, type: "public-key",
    response: {attestationObject: new ArrayBuffer(0), clientDataJSON: new ArrayBuffer(0)},
    getClientExtensionResults: () => ({}), authenticatorAttachment: attachment
  };
}});
</script>
"""
        page += (
            f'<script src="{(static / "vendor/simplewebauthn/index.umd.min.js").as_uri()}"></script>'
            f'<script src="{(static / "js/passkeys.js").as_uri()}"></script>'
        )
        page += """
<script>
(async () => {
  try {
    const form = document.querySelector("form"), buttons = form.querySelectorAll("button");
    const wait = () => new Promise(resolve => setTimeout(resolve, 20));
    const name = form.elements.namedItem("name");
    out.externalNameIsAssociated = name.form === form;
    out.invalidNameRejected = !form.checkValidity();
    form.requestSubmit(buttons[0]);
    await wait();
    out.invalidSubmissionCalls = calls.length;
    out.invalidSubmissionPrompts = native.length;
    name.value = "Synthetic phone";
    for (const button of buttons) {
      form.requestSubmit(button);
      await wait();
    }
    buttons[0].value = "untrusted";
    form.requestSubmit(buttons[0]);
    await wait();
    form.dispatchEvent(new SubmitEvent("submit", {bubbles: true, cancelable: true}));
    await wait();
    out.calls = calls.slice();
    out.native = native.slice();
    out.status = form.querySelector("[data-passkey-status]").textContent;
    out.ready = !form.dataset.passkeyBusy && Array.from(buttons).every(b => !b.disabled);
    out.errorRole = form.querySelector("[data-passkey-status]").getAttribute("role");
    cancel = false;
    out.results = [];
    for (const [mode, reported] of [
      ["another_device", "platform"], ["another_device", "cross-platform"],
      ["another_device", null], ["another_device", "future-value"], ["this_device", "platform"]
    ]) {
      attachment = reported;
      buttons[0].value = mode;
      form.querySelector("[data-passkey-status]").textContent = "";
      const before = submissions.length, prompts = native.length;
      form.requestSubmit(buttons[0]);
      await wait();
      out.results.push({
        mode, reported, submitted: submissions.length - before, prompts: native.length - prompts,
        status: form.querySelector("[data-passkey-status]").textContent,
        role: form.querySelector("[data-passkey-status]").getAttribute("role"),
        ready: !form.dataset.passkeyBusy && Array.from(buttons).every(b => !b.disabled)
      });
    }
    out.submissions = submissions;
    out.pending = pending;
    out.name = form.elements.namedItem("name").value;
  } catch (error) { out.failure = error.name; }
  document.getElementById("out").textContent = "RESULT" + JSON.stringify(out) + "END";
})();
</script>
"""
        out = run_page(self, chrome, page)
        self.assertNotIn("failure", out)
        self.assertTrue(out["externalNameIsAssociated"])
        self.assertTrue(out["invalidNameRejected"])
        self.assertEqual(out["invalidSubmissionCalls"], 0)
        self.assertEqual(out["invalidSubmissionPrompts"], 0)
        self.assertEqual([call["data"]["mode"] for call in out["calls"]], ["another_device", "this_device"])
        self.assertTrue(all(call["csrf"] == "synthetic-csrf" for call in out["calls"]))
        self.assertTrue(all(call["credentials"] == "same-origin" for call in out["calls"]))
        self.assertEqual([item["hints"] for item in out["native"]], [["hybrid"], ["client-device"]])
        self.assertEqual(
            [item["selection"]["authenticatorAttachment"] for item in out["native"]],
            ["cross-platform", "platform"],
        )
        for item in out["native"]:
            self.assertEqual(item["selection"]["residentKey"], "required")
            self.assertEqual(item["selection"]["userVerification"], "required")
            self.assertTrue(item["binaryChallenge"])
            self.assertTrue(item["binaryExcludedId"])
            self.assertEqual(item["challenge"], [1, 2, 3, 4])
            self.assertEqual(item["userId"], [1, 2, 3, 4])
            self.assertEqual(item["excludedId"], [1, 2, 3, 4])
            self.assertEqual(item["rp"], {"id": "localhost", "name": "Test"})
            self.assertEqual(item["algorithms"], [{"type": "public-key", "alg": -7}])
            self.assertFalse(item["conditional"])
        self.assertEqual(out["status"], "Cancelled: choose another method")
        self.assertTrue(out["ready"])
        self.assertEqual(out["errorRole"], "alert")
        self.assertEqual(out["name"], "Synthetic phone")
        self.assertTrue(all(item == {"role": "status", "text": "Follow the browser prompt"}
                            for item in out["pending"]))
        self.assertEqual([item["submitted"] for item in out["results"]], [0, 1, 1, 1, 1])
        self.assertEqual(out["results"][0]["status"], "Local creation was not saved in the portal")
        self.assertEqual(out["results"][0]["role"], "alert")
        self.assertTrue(all(item["prompts"] == 1 and item["ready"] for item in out["results"]))
        self.assertTrue(all(item["status"] == "Follow the browser prompt" for item in out["results"][1:]))
        self.assertEqual(len(out["submissions"]), 4)
        self.assertEqual(
            [item["credential"].get("authenticatorAttachment") for item in out["submissions"]],
            ["cross-platform", None, None, "platform"],
        )
        self.assertTrue(all(item["ceremony"] == "synthetic" for item in out["submissions"]))
        self.assertTrue(all(item["name"] == "Synthetic phone" for item in out["submissions"]))


# The login page of the harness: the email field for the autofill and the passkey form of accounts/login.html.
AUTOFILL_PAGE = """
<!doctype html><meta charset="utf-8">
<form id="login-password">
  <input name="csrfmiddlewaretoken" value="synthetic-csrf">
  <input type="email" name="username" id="id_username" autocomplete="username webauthn">
  <input type="password" name="password" id="id_password">
  <input type="checkbox" name="remember_me" id="id_remember_me">
</form>
<form method="post" action="/passkeys/login/" data-passkey-login data-remember-me="id_remember_me"
  data-options="/options/" data-error="Not verified" data-pending="Signing in" data-unsupported="Unsupported">
  <input name="csrfmiddlewaretoken" value="synthetic-csrf">
  <button type="submit" data-passkey-submit>Sign in with a passkey</button>
  <p role="status" data-passkey-status></p>
</form><pre id="out"></pre>
<script>
const calls = [], gets = [], out = {};
let loginOk = false, optionsStatus = 200, ceremonies = 0, hidden = false;
const status = () => document.querySelector("[data-passkey-status]");
const statusNow = () => ({role: status().getAttribute("role"), text: status().textContent});
// An in-page channel: the real one does not deliver under the virtual time of the headless run.
const channels = [];
window.BroadcastChannel = class {
  constructor(name) { this.name = name; this.listeners = []; channels.push(this); }
  addEventListener(type, listener) { if (type === "message") this.listeners.push(listener); }
  postMessage(data) {
    setTimeout(() => channels.filter(other => other !== this && other.name === this.name)
      .forEach(other => other.listeners.forEach(listener => listener({data}))), 0);
  }
  close() { channels.splice(channels.indexOf(this), 1); }
};
Object.defineProperty(document, "visibilityState", {configurable: true, get: () => hidden ? "hidden" : "visible"});
Object.defineProperty(PublicKeyCredential, "isConditionalMediationAvailable", {
  configurable: true, value: async () => true
});
window.fetch = async (url, request) => {
  const data = JSON.parse(request.body);
  calls.push({url, data, csrf: request.headers["X-CSRFToken"], credentials: request.credentials});
  if (url === "/options/") {
    if (optionsStatus !== 200) return {ok: false, status: optionsStatus, json: async () => ({})};
    ceremonies += 1;
    return {ok: true, json: async () => ({ceremony: "c" + ceremonies, options: {
      challenge: "AQIDBA", rpId: "localhost", userVerification: "required", timeout: 300000
    }})};
  }
  out.statusDuringLogin = statusNow();
  return loginOk ? {ok: true, json: async () => ({redirect: "#signed-in"})}
    : {ok: false, status: 400, json: async () => ({})};
};
Object.defineProperty(navigator.credentials, "get", {configurable: true, value: ({mediation, signal}) =>
  new Promise((resolve, reject) => {
    const entry = {conditional: mediation === "conditional", aborted: false, resolve, reject};
    gets.push(entry);
    signal.addEventListener("abort", () => {
      entry.aborted = true;
      reject(new DOMException("Synthetic abort", "AbortError"));
    });
  })
});
const assertion = () => ({
  id: "AQIDBA", rawId: new Uint8Array([1, 2, 3, 4]).buffer, type: "public-key",
  response: {authenticatorData: new ArrayBuffer(1), clientDataJSON: new ArrayBuffer(1),
             signature: new ArrayBuffer(1), userHandle: new Uint8Array([5]).buffer},
  getClientExtensionResults: () => ({}), authenticatorAttachment: "platform"
});
const optionCalls = () => calls.filter(call => call.url === "/options/").length;
</script>
"""

AUTOFILL_STEPS = """
<script>
(async () => {
  try {
    const wait = (ms = 20) => new Promise(resolve => setTimeout(resolve, ms));
    const form = document.querySelector("[data-passkey-login]"), button = form.querySelector("button");
    const email = document.getElementById("id_username");
    await wait();
    out.start = {options: calls.map(call => call.data), gets: gets.map(entry => entry.conditional), status: statusNow()};
    // 1. A picked passkey that the server refuses: the alert, the button active, the focus kept, a fresh request.
    email.focus();
    gets[0].resolve(assertion());
    await wait();
    out.refused = {
      status: statusNow(), during: out.statusDuringLogin, ready: !button.disabled && !form.dataset.passkeyBusy,
      focus: document.activeElement === email, login: calls[1],
      restarted: gets.length === 2 && gets[1].conditional && optionCalls() === 2
    };
    email.blur();
    // 2. The button: the autofill request is aborted, a modal request runs; cancelled: the alert, autofill again.
    let before = gets.length;
    form.requestSubmit(button);
    await wait();
    out.button = {abortedAutofill: gets[before - 1].aborted, modal: gets.length === before + 1 && !gets[before].conditional};
    gets[before].reject(new DOMException("Synthetic cancellation", "NotAllowedError"));
    await wait();
    out.buttonCancelled = {
      status: statusNow(), ready: !button.disabled && !form.dataset.passkeyBusy,
      restarted: gets.length === before + 2 && gets[before + 1].conditional
    };
    // 3. Renewal before the challenge expires, while the page is visible.
    let count = optionCalls();
    before = gets.length;
    await wait(275000);
    out.renewed = {
      options: optionCalls() - count, abortedOld: gets[before - 1].aborted,
      fresh: gets.length === before + 1 && gets[before].conditional
    };
    // 4. Hidden: no renewal (the old request is ended); visible again: a new request at once.
    hidden = true;
    document.dispatchEvent(new Event("visibilitychange"));
    count = optionCalls();
    before = gets.length;
    await wait(275000);
    out.hidden = {options: optionCalls() - count, abortedOld: gets[before - 1].aborted};
    hidden = false;
    document.dispatchEvent(new Event("visibilitychange"));
    await wait();
    out.visibleAgain = {options: optionCalls() - count, fresh: gets[gets.length - 1].conditional};
    // 4a. Hidden only for a moment (a passkey sheet on a phone): the running request stays, no new options.
    hidden = true;
    document.dispatchEvent(new Event("visibilitychange"));
    await wait();
    hidden = false;
    count = optionCalls();
    before = gets.length;
    document.dispatchEvent(new Event("visibilitychange"));
    await wait();
    out.briefHide = {options: optionCalls() - count, abortedOld: gets[before - 1].aborted};
    // 4a'. Hidden for a moment while another login tab of the session asked for options: a new request when visible.
    hidden = true;
    document.dispatchEvent(new Event("visibilitychange"));
    const announcer = new BroadcastChannel("leg-passkey-login");
    announcer.postMessage("renewed");
    await wait();
    announcer.close();
    hidden = false;
    count = optionCalls();
    before = gets.length;
    document.dispatchEvent(new Event("visibilitychange"));
    await wait();
    out.briefHideAnnounced = {options: optionCalls() - count, abortedOld: gets[before - 1].aborted};
    // 4b. Another login tab of the session asked for options: a new request when this window gets the focus.
    count = optionCalls();
    window.dispatchEvent(new Event("focus"));
    await wait();
    const unchanged = optionCalls() - count;
    const other = new BroadcastChannel("leg-passkey-login"), heard = [];
    other.addEventListener("message", event => heard.push(event.data));
    other.postMessage("renewed");
    await wait();
    window.dispatchEvent(new Event("focus"));
    await wait();
    out.otherTab = {withoutMessage: unchanged, afterMessage: optionCalls() - count, told: heard};
    other.close();
    // 4c. While the email field has the focus (a pick may be under way) the renewal waits, at most until shortly
    // before the challenge expires.
    email.focus();
    count = optionCalls();
    await wait(275000);
    out.deferred = {whileFocused: optionCalls() - count};
    await wait(20000);
    out.deferred.latest = optionCalls() - count;
    email.blur();
    // 5. A cancelled autofill whose new options request is refused: nothing is shown; the renewal tries again.
    status().textContent = "";
    status().setAttribute("role", "status");
    optionsStatus = 429;
    count = optionCalls();
    gets[gets.length - 1].reject(new DOMException("Synthetic cancellation", "NotAllowedError"));
    await wait();
    out.refusedOptions = {status: statusNow(), options: optionCalls() - count};
    optionsStatus = 200;
    before = gets.length;
    await wait(275000);
    out.retried = {options: optionCalls() - count, fresh: gets.length === before + 1 && gets[before].conditional};
    // 6. Success: "Stay signed in" is read when the passkey is picked; the status sentence while it is checked.
    document.getElementById("id_remember_me").checked = true;
    loginOk = true;
    gets[gets.length - 1].resolve(assertion());
    await wait();
    const last = calls[calls.length - 1];
    out.success = {
      url: last.url, stay: last.data.stay, ceremony: last.data.ceremony, during: out.statusDuringLogin,
      hash: location.hash, disabled: button.disabled
    };
    out.csrf = calls.every(call => call.csrf === "synthetic-csrf" && call.credentials === "same-origin");
    out.optionBodies = calls.filter(call => call.url === "/options/").map(call => JSON.stringify(call.data));
  } catch (error) { out.failure = String(error); }
  document.getElementById("out").textContent = "RESULT" + JSON.stringify(out) + "END";
})();
</script>
"""


class PasskeyLoginAutofillScriptTests(SimpleTestCase):
    """The passkey autofill of the login page (D-156) with stubbed credentials, in a headless Chrome."""

    def test_autofill_is_silent_renewed_gives_way_to_the_button_and_signs_in(self):
        chrome = find_chrome()
        if chrome is None:
            self.skipTest("no Chrome or Chromium found")
        static = Path(settings.BASE_DIR) / "leg_platform" / "static"
        page = (
            AUTOFILL_PAGE
            + f'<script src="{(static / "vendor/simplewebauthn/index.umd.min.js").as_uri()}"></script>'
            + f'<script src="{(static / "js/passkeys.js").as_uri()}"></script>'
            + AUTOFILL_STEPS
        )
        # Virtual time: the renewals after 4.5 minutes run without waiting.
        out = run_page(self, chrome, page, budget=3_000_000)
        self.assertNotIn("failure", out)
        empty = {"role": "status", "text": ""}
        self.assertEqual(out["start"], {"options": [{"purpose": "login"}], "gets": [True], "status": empty})
        self.assertEqual(out["refused"]["status"], {"role": "alert", "text": "Not verified"})
        self.assertEqual(out["refused"]["during"], {"role": "status", "text": "Signing in"})
        self.assertTrue(out["refused"]["ready"])
        self.assertTrue(out["refused"]["focus"])
        # ``form.action`` is the absolute address of the form's action.
        self.assertTrue(out["refused"]["login"]["url"].endswith("/passkeys/login/"))
        self.assertEqual(out["refused"]["login"]["data"]["ceremony"], "c1")
        self.assertIs(out["refused"]["login"]["data"]["stay"], False)
        self.assertTrue(out["refused"]["restarted"])
        self.assertEqual(out["button"], {"abortedAutofill": True, "modal": True})
        self.assertEqual(out["buttonCancelled"]["status"], {"role": "alert", "text": "Not verified"})
        self.assertTrue(out["buttonCancelled"]["ready"])
        self.assertTrue(out["buttonCancelled"]["restarted"])
        self.assertEqual(out["renewed"], {"options": 1, "abortedOld": True, "fresh": True})
        self.assertEqual(out["hidden"], {"options": 0, "abortedOld": True})
        self.assertEqual(out["visibleAgain"], {"options": 1, "fresh": True})
        self.assertEqual(out["briefHide"], {"options": 0, "abortedOld": False})
        self.assertEqual(out["briefHideAnnounced"], {"options": 1, "abortedOld": True})
        self.assertEqual(out["otherTab"], {"withoutMessage": 0, "afterMessage": 1, "told": ["renewed"]})
        self.assertEqual(out["deferred"], {"whileFocused": 0, "latest": 1})
        self.assertEqual(out["refusedOptions"], {"status": empty, "options": 1})
        self.assertEqual(out["retried"], {"options": 2, "fresh": True})
        self.assertTrue(out["success"].pop("url").endswith("/passkeys/login/"))
        self.assertEqual(out["success"], {
            "stay": True, "ceremony": "c10",
            "during": {"role": "status", "text": "Signing in"}, "hash": "#signed-in", "disabled": True,
        })
        self.assertTrue(out["csrf"])
        # Ten autofill requests and the one of the button; none sends more than the purpose.
        bodies = out["optionBodies"]
        self.assertEqual(bodies.count('{"purpose":"login","action":""}'), 1)
        self.assertEqual(bodies.count('{"purpose":"login"}'), 10)
        self.assertEqual(len(bodies), 11)

    def test_the_script_logs_nothing_and_writes_no_markup(self):
        text = (Path(settings.BASE_DIR) / "leg_platform" / "static" / "js" / "passkeys.js").read_text(encoding="utf-8")
        for forbidden in ("console.", "innerHTML", "eval(", "new Function", "localStorage", "sessionStorage"):
            self.assertNotIn(forbidden, text)
        self.assertIn("useBrowserAutofill: true", text)
        self.assertIn("isConditionalMediationAvailable", text)
        # The renewal comes before the challenge of the server expires (passkeys.LIFETIME).
        from leg_platform.accounts import passkeys

        renew = int(re.search(r"const RENEW_AFTER = (\d+);", text).group(1))
        self.assertLess(renew, passkeys.LIFETIME.total_seconds() * 1000)
