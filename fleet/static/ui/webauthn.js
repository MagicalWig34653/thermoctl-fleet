// Passkey (WebAuthn) support for the login form and the account page (P6.2).
// Same-origin, served under /ui/static -- CSP `script-src 'self'` allows it
// with no inline script and no CDN (see fleet/ui_routes.py's
// `install_security_headers`). This file only ever talks to this app's own
// /ui/login/webauthn/*, /ui/login/passkey/* and /ui/account/webauthn/* endpoints, and only ever
// calls the browser's own `navigator.credentials` API -- it never
// implements a cryptographic primitive itself (all verification happens
// server-side in fleet.webauthn_auth, via the real `webauthn` library).
(function () {
  "use strict";

  function base64urlToBytes(value) {
    const padded = value.replace(/-/g, "+").replace(/_/g, "/") + "===".slice((value.length + 3) % 4);
    const binary = window.atob(padded);
    const bytes = new Uint8Array(binary.length);
    for (let i = 0; i < binary.length; i += 1) {
      bytes[i] = binary.charCodeAt(i);
    }
    return bytes;
  }

  function bytesToBase64url(buffer) {
    const bytes = new Uint8Array(buffer);
    let binary = "";
    for (let i = 0; i < bytes.length; i += 1) {
      binary += String.fromCharCode(bytes[i]);
    }
    return window.btoa(binary).replace(/\+/g, "-").replace(/\//g, "_").replace(/=+$/, "");
  }

  function optionsToPublicKey(options, isRegistration) {
    const publicKey = Object.assign({}, options);
    publicKey.challenge = base64urlToBytes(options.challenge);
    if (isRegistration && options.user) {
      publicKey.user = Object.assign({}, options.user, { id: base64urlToBytes(options.user.id) });
    }
    if (options.excludeCredentials) {
      publicKey.excludeCredentials = options.excludeCredentials.map(function (descriptor) {
        return Object.assign({}, descriptor, { id: base64urlToBytes(descriptor.id) });
      });
    }
    if (options.allowCredentials) {
      publicKey.allowCredentials = options.allowCredentials.map(function (descriptor) {
        return Object.assign({}, descriptor, { id: base64urlToBytes(descriptor.id) });
      });
    }
    return publicKey;
  }

  function registrationCredentialToJson(credential) {
    return JSON.stringify({
      id: credential.id,
      rawId: bytesToBase64url(credential.rawId),
      type: credential.type,
      response: {
        clientDataJSON: bytesToBase64url(credential.response.clientDataJSON),
        attestationObject: bytesToBase64url(credential.response.attestationObject),
      },
      clientExtensionResults: {},
    });
  }

  function assertionCredentialToJson(credential) {
    const response = {
      clientDataJSON: bytesToBase64url(credential.response.clientDataJSON),
      authenticatorData: bytesToBase64url(credential.response.authenticatorData),
      signature: bytesToBase64url(credential.response.signature),
    };
    if (credential.response.userHandle) {
      response.userHandle = bytesToBase64url(credential.response.userHandle);
    }
    return JSON.stringify({
      id: credential.id,
      rawId: bytesToBase64url(credential.rawId),
      type: credential.type,
      response: response,
      clientExtensionResults: {},
    });
  }

  function postForm(url, fields) {
    const body = new URLSearchParams(fields);
    return window.fetch(url, {
      method: "POST",
      headers: { "Content-Type": "application/x-www-form-urlencoded" },
      body: body.toString(),
    });
  }

  function initLoginButton() {
    const button = document.getElementById("webauthn-login-button");
    const form = document.getElementById("login-form");
    if (!button || !form) {
      return;
    }
    const errorBox = document.getElementById("webauthn-error");
    button.addEventListener("click", function () {
      if (errorBox) {
        errorBox.textContent = "";
      }
      const usernameInput = document.getElementById("username");
      const passwordInput = document.getElementById("password");
      if (!usernameInput.reportValidity() || !passwordInput.reportValidity()) return;
      const preCsrf = form.querySelector('input[name="pre_csrf"]').value;
      postForm("/ui/login/webauthn/begin", { pre_csrf: preCsrf })
        .then(function (response) {
          if (!response.ok) {
            throw new Error("begin failed");
          }
          return response.json();
        })
        .then(function (options) {
          const challengeId = options.fleetChallengeId;
          return navigator.credentials
            .get({ publicKey: optionsToPublicKey(options, false) })
            .then(function (credential) {
              document.getElementById("webauthn-assertion").value =
                assertionCredentialToJson(credential);
              document.getElementById("webauthn-challenge-id").value = String(challengeId);
              form.submit();
            });
        })
        .catch(function () {
          if (errorBox) {
            // Same text for every reason: the browser does not say why.
            errorBox.textContent =
              "Anmeldung mit Passkey nicht möglich. Geben Sie den Code aus der " +
              "Authenticator-App ein. Wird Ihr Passkey nie angeboten, fügen Sie ihn " +
              "danach unter „Mein Konto“ neu hinzu.";
          }
        });
    });
  }

  // "Mit Passkey anmelden": no username, no password. The browser offers the
  // passkeys it holds for this site (the server sends an empty allowCredentials
  // list); the signed answer goes to POST /ui/login/passkey as a plain form
  // post, so the server's own redirect (or its one generic failure page) is
  // what the person sees.
  function initPasskeyLoginButton() {
    const button = document.getElementById("passkey-login-button");
    const form = document.getElementById("passkey-form");
    if (!button || !form) {
      return;
    }
    const errorBox = document.getElementById("passkey-error");
    const renewHint = document.getElementById("passkey-renew-hint");
    button.addEventListener("click", function () {
      if (errorBox) {
        errorBox.textContent = "";
      }
      button.disabled = true;
      const preCsrf = form.querySelector('input[name="pre_csrf"]').value;
      postForm("/ui/login/passkey/begin", { pre_csrf: preCsrf })
        .then(function (response) {
          if (!response.ok) {
            throw new Error("begin failed");
          }
          return response.json();
        })
        .then(function (options) {
          const challengeId = options.fleetChallengeId;
          return navigator.credentials
            .get({ publicKey: optionsToPublicKey(options, false) })
            .then(function (credential) {
              document.getElementById("passkey-assertion").value =
                assertionCredentialToJson(credential);
              document.getElementById("passkey-challenge-id").value = String(challengeId);
              form.submit();
            });
        })
        .catch(function () {
          button.disabled = false;
          if (errorBox) {
            errorBox.textContent = "Anmeldung mit Passkey nicht möglich.";
          }
          if (renewHint) {
            renewHint.hidden = false;
          }
        });
    });
  }

  function initRegisterForm() {
    const form = document.getElementById("webauthn-register-reauth-form");
    if (!form) {
      return;
    }
    const errorBox = document.getElementById("webauthn-register-error");
    form.addEventListener("submit", function (event) {
      event.preventDefault();
      if (errorBox) {
        errorBox.textContent = "";
      }
      const csrfToken = document.getElementById("csrf_token").value;
      const label = document.getElementById("passkey_label").value || "Passkey";

      postForm("/ui/account/webauthn/register/begin", {
        csrf_token: csrfToken,
      })
        .then(function (response) {
          if (!response.ok) {
            // 403 here means the 5-minute identity confirmation ran out (or the
            // page is stale): the way on is to confirm the identity again.
            const failure = new Error("begin failed");
            failure.name = response.status === 403 ? "ConfirmationExpired" : "BeginFailed";
            throw failure;
          }
          return response.json();
        })
        .then(function (options) {
          const challengeId = options.fleetChallengeId;
          return navigator.credentials
            .create({ publicKey: optionsToPublicKey(options, true) })
            .then(function (credential) {
              return postForm("/ui/account/webauthn/register/complete", {
                csrf_token: csrfToken,
                challenge_id: String(challengeId),
                credential_json: registrationCredentialToJson(credential),
                label: label,
              });
            });
        })
        .then(function (response) {
          if (!response || !response.ok) {
            const failure = new Error("register failed");
            failure.name = "ServerRefused";
            throw failure;
          }
          window.location.assign("/ui/account?saved=passkey_added#passkeys");
        })
        .catch(function (failure) {
          if (!errorBox) return;
          if (failure && failure.name === "ConfirmationExpired") {
            // One element, so the notice box (a flex container) keeps it as one line of text.
            const message = document.createElement("span");
            message.appendChild(document.createTextNode(registerFailureMessage(failure) + " "));
            const link = document.createElement("a");
            link.href = "/ui/account?confirm=1#passkeys";
            link.textContent = "Identität noch einmal bestätigen";
            message.appendChild(link);
            message.appendChild(
              document.createTextNode(", danach noch einmal auf „Passkey hinzufügen“ tippen.")
            );
            errorBox.replaceChildren(message);
            return;
          }
          errorBox.textContent = registerFailureMessage(failure);
        });
    });
  }

  // What went wrong and what to do next, in plain words (card 9F48F785).
  function registerFailureMessage(failure) {
    const name = failure && failure.name;
    if (name === "ConfirmationExpired") {
      return "Die Bestätigung Ihrer Identität ist abgelaufen (sie gilt 5 Minuten). " +
        "Bitte";
    }
    if (name === "InvalidStateError") {
      return "Auf diesem Gerät gibt es schon einen Passkey für dieses Konto. " +
        "Entfernen Sie ihn in der Liste oben mit „Entfernen“ und fügen Sie danach den neuen hinzu.";
    }
    if (name === "NotAllowedError") {
      return "Der Passkey wurde am Gerät nicht bestätigt oder die Zeit ist abgelaufen. " +
        "Tippen Sie noch einmal auf „Passkey hinzufügen“ und bestätigen Sie mit Fingerabdruck, Gesicht oder PIN.";
    }
    if (name === "ServerRefused") {
      return "Der Server hat den Passkey nicht angenommen. " +
        "Bestätigen Sie Ihre Identität noch einmal (Seite neu laden) und versuchen Sie es dann erneut.";
    }
    return "Der Passkey konnte nicht hinzugefügt werden. " +
      "Versuchen Sie es noch einmal oder nehmen Sie ein anderes Gerät.";
  }

  function initAccountPasskeys() {
    document.querySelectorAll("[data-reauth-passkey]").forEach(function (button) {
      button.addEventListener("click", async function () {
        const form = button.form;
        if (!form.reportValidity()) return;
        const errorBox = form.querySelector("[data-passkey-error]");
        errorBox.textContent = "";
        button.disabled = true;
        try {
          const response = await postForm("/ui/account/reauth/passkey", {
            csrf_token: form.elements.namedItem("csrf_token").value,
          });
          if (!response.ok) throw new Error("could not start confirmation");
          const options = await response.json();
          const credential = await navigator.credentials.get({
            publicKey: optionsToPublicKey(options, false),
          });
          form.elements.namedItem("webauthn_assertion").value = assertionCredentialToJson(credential);
          form.elements.namedItem("webauthn_challenge_id").value = String(options.fleetChallengeId);
          form.submit();
        } catch {
          errorBox.textContent = "Der Passkey konnte nicht bestätigt werden. Versuchen Sie es erneut.";
          button.disabled = false;
        }
      });
    });
  }

  function init() {
    initLoginButton();
    initPasskeyLoginButton();
    initRegisterForm();
    initAccountPasskeys();
  }

  if (document.readyState === "loading") {
    document.addEventListener("DOMContentLoaded", init);
  } else {
    init();
  }
})();
