/* D-106. Self-hosted SimpleWebAuthn handles the browser's binary/JSON conversion.
 * No credential, challenge, assertion or browser exception is logged.
 */
(() => {
  "use strict";
  const supported = () => typeof PublicKeyCredential !== "undefined" && typeof SimpleWebAuthnBrowser !== "undefined";
  async function post(url, data, form) {
    const response = await fetch(url, {
      method: "POST", credentials: "same-origin",
      headers: {
        "Content-Type": "application/json",
        "X-CSRFToken": form.querySelector("[name=csrfmiddlewaretoken]").value
      },
      body: JSON.stringify(data)
    });
    if (!response.ok) throw new Error("Passkey request refused");
    return response.json();
  }

  /* Passkey autofill on the login page (D-156). Where the browser supports conditional mediation, a silent passkey
   * request waits while the page is open, so saved passkeys appear in the autofill of the email field
   * (autocomplete="username webauthn"). The server keeps one login challenge per session and it lives five minutes
   * (passkeys.LIFETIME): the request is renewed before then, only while the page is visible, and again whenever the
   * page becomes visible (another login tab of the session may have replaced the challenge). The button and the
   * autofill never run at the same time; the password form is never held up. Cancelling is silent.
   */
  const loginForm = document.querySelector("form[data-passkey-login]");
  const RENEW_AFTER = 270000;
  // While the email field has the focus the person may be in the middle of a pick: the renewal waits, at most until
  // shortly before the challenge expires.
  const RENEW_LATEST = 290000, RENEW_DEFER = 10000;
  const autofillField = document.querySelector("input[autocomplete$='webauthn']");
  // Login tabs of one session share one login challenge on the server: a tab that asks for new options tells the
  // others, which ask again when they get the focus.
  const channel = typeof BroadcastChannel === "function" ? new BroadcastChannel("leg-passkey-login") : null;
  // A local budget well below the options limit of the server (60 per 5 minutes and 400 per hour per client address).
  const BUDGET = 10, BUDGET_WINDOW = 300000;
  const requests = [];
  let autofillOn = false, generation = 0, renewal = null, startedAt = 0, stale = false, inflight = null;

  function withinBudget() {
    const now = Date.now();
    while (requests.length && now - requests[0] >= BUDGET_WINDOW) requests.shift();
    if (requests.length >= BUDGET) return false;
    requests.push(now);
    return true;
  }

  function stopAutofill() {
    generation += 1;
    clearTimeout(renewal);
    renewal = null;
    if (autofillOn) SimpleWebAuthnBrowser.WebAuthnAbortService.cancelCeremony();
  }

  function announce() {
    if (channel) channel.postMessage("renewed");
  }

  function renew() {
    renewal = null;
    if (autofillField && document.activeElement === autofillField && Date.now() - startedAt < RENEW_LATEST) {
      renewal = setTimeout(renew, RENEW_DEFER);
      return;
    }
    startAutofill();
  }

  function setStatus(status, role, text) {
    if (!status) return;
    status.setAttribute("role", role);
    status.textContent = text || "";
  }

  async function finishAutofill(ceremony, credential) {
    const status = loginForm.querySelector("[data-passkey-status]");
    const button = loginForm.querySelector("[data-passkey-submit]");
    // Read when the passkey is picked, as the button reads it when it is clicked.
    const stay = document.getElementById(loginForm.dataset.rememberMe)?.checked === true;
    loginForm.dataset.passkeyBusy = "true";
    if (button) button.disabled = true;
    setStatus(status, "status", loginForm.dataset.pending);
    try {
      const result = await post(loginForm.action, {ceremony, credential, stay}, loginForm);
      location.assign(result.redirect);
      return;
    } catch (_) {
      // The focus stays where it is; the alert is announced.
      setStatus(status, "alert", loginForm.dataset.error);
    }
    if (button) button.disabled = false;
    delete loginForm.dataset.passkeyBusy;
    startAutofill();
  }

  async function startAutofill() {
    if (!autofillOn || loginForm.dataset.passkeyBusy) return;
    stopAutofill();
    if (document.visibilityState !== "visible") {
      stale = true;
      return;
    }
    stale = false;
    const current = generation;
    if (!withinBudget()) {
      renewal = setTimeout(startAutofill, RENEW_AFTER);
      return;
    }
    let options;
    try {
      inflight = post(loginForm.dataset.options, {purpose: "login"}, loginForm);
      options = await inflight;
      announce();
    } catch (_) {
      // Refused (400, 429) or no network: no message; the next renewal tries again.
      if (current === generation) renewal = setTimeout(startAutofill, RENEW_AFTER);
      return;
    } finally {
      inflight = null;
    }
    if (current !== generation || loginForm.dataset.passkeyBusy) return;
    startedAt = Date.now();
    renewal = setTimeout(renew, RENEW_AFTER);
    let credential;
    try {
      credential = await SimpleWebAuthnBrowser.startAuthentication({
        optionsJSON: options.options, useBrowserAutofill: true
      });
    } catch (_) {
      // Renewed or replaced by the button (another generation), or cancelled by the person: silent.
      // A cancelled request offers the passkeys again.
      if (current === generation) startAutofill();
      return;
    }
    if (current !== generation) return;
    clearTimeout(renewal);
    renewal = null;
    await finishAutofill(options.ceremony, credential);
  }

  // Visible again: a fresh request only when the challenge may be gone: another login tab announced new options, a
  // renewal fell due while hidden, or the challenge is old. A short hide (on a phone the passkey sheet or the biometric
  // prompt covers the page) keeps the running request, so a pick in progress is not cancelled. Without BroadcastChannel
  // the other tabs cannot tell, so every return renews.
  document.addEventListener("visibilitychange", () => {
    if (document.visibilityState !== "visible" || !autofillOn) return;
    if (!channel || stale || Date.now() - startedAt >= RENEW_AFTER) startAutofill();
  });
  if (channel) {
    channel.addEventListener("message", () => {
      stale = true;
    });
    window.addEventListener("focus", () => {
      if (stale && autofillOn) startAutofill();
    });
  }

  // A page restored from the back/forward cache starts from a clean state.
  window.addEventListener("pageshow", event => {
    if (!event.persisted || !loginForm) return;
    const button = loginForm.querySelector("[data-passkey-submit]");
    if (button) button.disabled = false;
    delete loginForm.dataset.passkeyBusy;
    startAutofill();
  });

  (async () => {
    if (!loginForm || !supported()) return;
    try {
      autofillOn = await PublicKeyCredential.isConditionalMediationAvailable?.() === true;
    } catch (_) {
      autofillOn = false;
    }
    if (autofillOn) startAutofill();
  })();

  document.addEventListener("submit", async event => {
    const form = event.target;
    const proof = form.querySelector("[data-passkey-proof]");
    const register = form.matches("[data-passkey-register]");
    const login = form.matches("[data-passkey-login]");
    if (!proof && !register && !login) return;
    const input = proof && document.getElementById(proof.dataset.field);
    if (input && input.value) return;
    event.preventDefault();
    const control = proof || form;
    const status = control.querySelector("[data-passkey-status]");
    if (login && !supported()) {
      if (status) {
        status.setAttribute("role", "alert");
        status.textContent = control.dataset.unsupported || control.dataset.error;
      }
      return;
    }
    const button = event.submitter;
    const mode = register ? button?.value : null;
    if (form.dataset.passkeyBusy) return;
    // One native password-form checkbox is authoritative for both independent methods.
    // Snapshot before any asynchronous prompt so changes during the ceremony cannot alter it.
    const stay = login && document.getElementById(form.dataset.rememberMe)?.checked === true;
    form.dataset.passkeyBusy = "true";
    if (button) button.disabled = true;
    if (register && status) {
      status.setAttribute("role", "status");
      status.textContent = control.dataset.pending || "";
    }
    let signedIn = false;
    try {
      if (login) {
        // The autofill request gives way (D-156). Its options request, if still under way, is awaited first so that
        // it cannot replace the login challenge of this click on the server.
        stopAutofill();
        if (inflight) await inflight.catch(() => null);
      }
      const purpose = proof ? "proof" : register ? "register" : "login";
      const request = {
        purpose,
        action: proof ? new URL(form.action, location.href).pathname : ""
      };
      // No implicit platform fallback: registration must name an explicit action.
      if (register) {
        if (mode !== "this_device" && mode !== "another_device") {
          throw new Error("Choose a registration mode");
        }
        request.mode = mode;
      }
      const options = await post(control.dataset.options, request, form);
      if (login) announce();
      const credential = await SimpleWebAuthnBrowser[
        register ? "startRegistration" : "startAuthentication"
      ]({optionsJSON: options.options});
      // UX guard only: attachment is browser-reported, not signed device evidence.
      // Older clients may omit it. Never infer physical independence from its absence.
      if (register && mode === "another_device" && credential.authenticatorAttachment === "platform") {
        if (status) {
          status.setAttribute("role", "alert");
          status.textContent = control.dataset.deviceError;
        }
        return;
      }
      const data = {ceremony: options.ceremony, credential};
      if (proof) {
        input.value = JSON.stringify(data);
        if (button) button.disabled = false;
        delete form.dataset.passkeyBusy;
        form.requestSubmit(button || undefined);
      } else {
        if (register) data.name = form.elements.namedItem("name").value;
        if (login) data.stay = stay;
        const result = await post(form.action || location.href, data, form);
        signedIn = login;
        location.assign(result.redirect);
      }
    } catch (_) {
      if (status) {
        status.setAttribute("role", "alert");
        status.textContent = control.dataset.error;
      }
      if (input) input.value = "";
    } finally {
      if (button) button.disabled = false;
      delete form.dataset.passkeyBusy;
      // After a cancelled or failed ceremony the saved passkeys are offered in the autofill again.
      if (login && !signedIn && form === loginForm) startAutofill();
    }
  });
})();
