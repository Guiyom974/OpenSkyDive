"use strict";

const byId = (id) => document.getElementById(id);
const elements = {
  connection: byId("connection"),
  connectionText: byId("connection-text"),
  pairingPanel: byId("pairing-panel"),
  pairButton: byId("pair-button"),
  fingerprint: byId("fingerprint-text"),
  statusTitle: byId("status-title"),
  statusDetail: byId("status-detail"),
  modeLabel: byId("mode-label"),
  requestForm: byId("request-form"),
  requestText: byId("request-text"),
  language: byId("language"),
  talkButton: byId("talk-button"),
  talkHint: byId("talk-hint"),
  questionPanel: byId("question-panel"),
  questionText: byId("question-text"),
  questionWhy: byId("question-why"),
  questionActions: byId("question-actions"),
  computerOnly: byId("computer-only"),
  answerYes: byId("answer-yes"),
  answerNo: byId("answer-no"),
  queueEmpty: byId("queue-empty"),
  queueList: byId("queue-list"),
  resultsEmpty: byId("results-empty"),
  resultsList: byId("results-list"),
  pageMessage: byId("page-message"),
  unpairButton: byId("unpair-button"),
};

let credentials = null;
let pairingSecret = "";
let pairingFingerprint = "";
let recognition = null;
let holdingTalk = false;
let answering = false;
let pollTimer = null;

/** Read this browser's device credentials without ever putting them in the URL. */
function loadCredentials() {
  try {
    const device = localStorage.getItem("osd-device");
    const key = localStorage.getItem("osd-key");
    credentials = device && key ? { device, key } : null;
  } catch (_error) {
    credentials = null;
    setMessage("This browser blocked local storage. Allow site storage to keep the phone paired.", true);
  }
}

/** Display one short status message without inserting markup. */
function setMessage(text, isError = false) {
  elements.pageMessage.textContent = text;
  elements.pageMessage.classList.toggle("is-error", isError);
}

/** Decode a URL-safe base64 key or signature. */
function decodeBase64Url(text) {
  const base64 = text.replaceAll("-", "+").replaceAll("_", "/") + "=".repeat((4 - (text.length % 4)) % 4);
  const raw = atob(base64);
  return Uint8Array.from(raw, (character) => character.charCodeAt(0));
}

/** Encode bytes for the HMAC header. */
function encodeBase64Url(bytes) {
  let raw = "";
  bytes.forEach((byte) => { raw += String.fromCharCode(byte); });
  return btoa(raw).replaceAll("+", "-").replaceAll("/", "_").replaceAll("=", "");
}

/** Calculate the same canonical HMAC as the server, over the exact request body. */
async function sign(key, timestamp, nonce, method, path, body) {
  const digest = await crypto.subtle.digest("SHA-256", new TextEncoder().encode(body));
  const digestHex = Array.from(new Uint8Array(digest), (byte) => byte.toString(16).padStart(2, "0")).join("");
  const message = `${timestamp}.${nonce}.${method.toUpperCase()}.${path}.${digestHex}`;
  const cryptoKey = await crypto.subtle.importKey("raw", decodeBase64Url(key), { name: "HMAC", hash: "SHA-256" }, false, ["sign"]);
  const signature = await crypto.subtle.sign("HMAC", cryptoKey, new TextEncoder().encode(message));
  return encodeBase64Url(new Uint8Array(signature));
}

/** Make one same-origin signed API call; credentials never enter query strings. */
async function signedFetch(path, method = "GET", payload = null) {
  if (!credentials) throw new Error("Pair this phone first.");
  const body = payload === null ? "" : JSON.stringify(payload);
  const timestamp = String(Math.floor(Date.now() / 1000));
  const nonce = crypto.randomUUID();
  const signature = await sign(credentials.key, timestamp, nonce, method, path, body);
  const headers = {
    "X-Device-Id": credentials.device,
    "X-Timestamp": timestamp,
    "X-Nonce": nonce,
    "X-Signature": signature,
  };
  if (payload !== null) headers["Content-Type"] = "application/json";
  const response = await fetch(path, { method, headers, body: payload === null ? undefined : body, cache: "no-store" });
  const result = await response.json();
  if (!response.ok) throw new Error(result.error || `Request refused (${response.status}).`);
  return result;
}

/** Consume the one-time QR secret and immediately remove it from browser history. */
async function finishPairing() {
  if (!pairingSecret) {
    setMessage("Scan the computer's pairing QR code first.", true);
    return;
  }
  elements.pairButton.disabled = true;
  try {
    const response = await fetch("/pair", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ secret: pairingSecret }),
      cache: "no-store",
    });
    const result = await response.json();
    if (!response.ok) throw new Error(result.error || "Pairing failed.");
    localStorage.setItem("osd-device", result.device_id);
    localStorage.setItem("osd-key", result.device_key);
    credentials = { device: result.device_id, key: result.device_key };
    pairingSecret = "";
    history.replaceState(null, "", "/");
    elements.pairingPanel.hidden = true;
    setMessage("Phone paired. Requests now go only to this computer.");
    await refreshState();
  } catch (error) {
    setMessage(error.message, true);
  } finally {
    elements.pairButton.disabled = false;
  }
}

/** Forget only this browser's keys; global revocation stays at the computer. */
function forgetThisBrowser() {
  localStorage.removeItem("osd-device");
  localStorage.removeItem("osd-key");
  credentials = null;
  if (pollTimer !== null) clearTimeout(pollTimer);
  elements.pairingPanel.hidden = false;
  elements.pairButton.hidden = true;
  elements.fingerprint.textContent = "Open Settings > Remote > Pair a phone on the computer for a new QR code.";
  setMessage("Keys removed from this browser. Use Unpair all phones at the computer to revoke every phone.");
}

/** Render public text state, including a question that may require the physical computer. */
function renderState(state) {
  elements.statusTitle.textContent = state.status.title || "Ready";
  elements.statusDetail.textContent = state.status.detail || "No details.";
  elements.modeLabel.textContent = state.status.mode === "ready" ? "Remote control" : state.status.mode;
  elements.connection.classList.add("is-online");
  elements.connection.classList.remove("is-offline");
  elements.connectionText.textContent = "Connected";

  elements.queueList.replaceChildren();
  state.queue.forEach((text) => {
    const item = document.createElement("li");
    item.textContent = text;
    elements.queueList.append(item);
  });
  elements.queueEmpty.hidden = state.queue.length > 0;

  elements.resultsList.replaceChildren();
  state.results.slice(-5).reverse().forEach((result) => {
    const item = document.createElement("li");
    const goal = document.createElement("p");
    goal.className = "result-goal";
    goal.textContent = result.goal;
    const message = document.createElement("p");
    message.className = "result-message";
    message.textContent = result.message;
    const end = document.createElement("span");
    end.className = "result-end";
    end.textContent = result.end;
    item.append(goal, message, end);
    elements.resultsList.append(item);
  });
  elements.resultsEmpty.hidden = state.results.length > 0;

  const question = state.question;
  elements.questionPanel.hidden = !question;
  if (question) {
    elements.questionText.textContent = question.text;
    elements.questionWhy.textContent = question.why;
    // A yes is only ever given at the computer; the phone can still say no to its own task's question.
    elements.computerOnly.hidden = false;
    elements.answerYes.hidden = true;
    elements.questionActions.hidden = false;
  }
}

/** Poll without overlapping requests, and surface offline/error states in plain language. */
async function refreshState() {
  if (!credentials) return;
  if (pollTimer !== null) clearTimeout(pollTimer);
  pollTimer = null;
  try {
    const state = await signedFetch("/api/state");
    renderState(state);
  } catch (error) {
    elements.connection.classList.remove("is-online");
    elements.connection.classList.add("is-offline");
    elements.connectionText.textContent = "Not connected";
    setMessage(error.message, true);
  } finally {
    if (credentials) pollTimer = setTimeout(refreshState, 2000);
  }
}

/** Submit the typed request as a non-user remote-origin task. */
async function submitRequest(event) {
  event.preventDefault();
  const text = elements.requestText.value.trim();
  if (!text) {
    setMessage("Type a request first.", true);
    return;
  }
  try {
    const result = await signedFetch("/api/request", "POST", { text, language: elements.language.value });
    elements.requestText.value = "";
    setMessage(result.queued ? "Request queued behind the current task." : "Request sent.");
    await refreshState();
  } catch (error) {
    setMessage(error.message, true);
  }
}

/** Decline a question; a yes from the phone is hidden in the page and refused by the server. */
async function answerQuestion(answer) {
  const questionId = elements.questionPanel.hidden ? "" : elements.questionText.dataset.questionId;
  if (answering) return;
  answering = true;
  try {
    const state = await signedFetch("/api/state");
    const id = state.question && state.question.id;
    if (!id) throw new Error("That question is no longer open.");
    await signedFetch("/api/question", "POST", { id, answer });
    setMessage(answer ? "Yes sent." : "No sent.");
    elements.questionPanel.hidden = true;
  } catch (error) {
    setMessage(error.message, true);
  } finally {
    answering = false;
    if (questionId) delete elements.questionText.dataset.questionId;
  }
}

/** Start phone-local speech recognition while the control is held. */
function beginTalk(event) {
  if (holdingTalk || !recognition) return;
  if (event.type === "pointerdown" && event.button !== 0) return;
  event.preventDefault();
  holdingTalk = true;
  elements.talkButton.setAttribute("aria-pressed", "true");
  elements.talkHint.textContent = "Listening… release when done";
  try {
    recognition.lang = elements.language.value === "fr" ? "fr-FR" : "en-US";
    recognition.start();
  } catch (_error) {
    endTalk(event);
    setMessage("Speech recognition is already active or unavailable. Type instead.", true);
  }
}

/** Stop recognition on release; no audio is sent to OpenSkyDive. */
function endTalk(event) {
  if (!holdingTalk) return;
  event.preventDefault();
  holdingTalk = false;
  elements.talkButton.setAttribute("aria-pressed", "false");
  elements.talkHint.textContent = "Phone speech recognition";
  if (recognition) recognition.stop();
}

/** Set up browser speech recognition when supported, with a typed fallback otherwise. */
function prepareSpeech() {
  const Recognition = window.SpeechRecognition || window.webkitSpeechRecognition;
  if (!Recognition) {
    elements.talkButton.disabled = true;
    elements.talkHint.textContent = "Voice unavailable—type instead";
    return;
  }
  recognition = new Recognition();
  recognition.continuous = true;
  recognition.interimResults = true;
  recognition.onresult = (event) => {
    let interim = "";
    for (let index = event.resultIndex; index < event.results.length; index += 1) {
      const phrase = event.results[index][0].transcript;
      if (event.results[index].isFinal) {
        const existing = elements.requestText.value.trim();
        elements.requestText.value = `${existing}${existing ? " " : ""}${phrase.trim()}`.trim();
      } else {
        interim += phrase;
      }
    }
    if (interim) elements.talkHint.textContent = interim;
  };
  recognition.onerror = (event) => {
    setMessage(`Speech recognition: ${event.error}. Type instead.`, true);
  };
  recognition.onend = () => {
    if (holdingTalk) endTalk(new Event("pointerup"));
  };
  elements.talkButton.addEventListener("pointerdown", beginTalk);
  elements.talkButton.addEventListener("pointerup", endTalk);
  elements.talkButton.addEventListener("pointercancel", endTalk);
  elements.talkButton.addEventListener("lostpointercapture", endTalk);
  elements.talkButton.addEventListener("keydown", (event) => {
    if ((event.key === " " || event.key === "Enter") && !event.repeat) beginTalk(event);
  });
  elements.talkButton.addEventListener("keyup", (event) => {
    if (event.key === " " || event.key === "Enter") endTalk(event);
  });
}

/** Initialize pairing, controls and the first state poll. */
function start() {
  loadCredentials();
  const fragment = new URLSearchParams(location.hash.slice(1));
  pairingSecret = fragment.get("pair") || "";
  pairingFingerprint = fragment.get("fingerprint") || "";
  if (!credentials) {
    elements.pairingPanel.hidden = false;
    elements.pairButton.hidden = !pairingSecret;
    elements.fingerprint.textContent = pairingFingerprint
      ? `Certificate fingerprint: ${pairingFingerprint}. Compare it with Settings > Remote before pairing.`
      : "The QR code contains a one-time secret. It is removed from the address bar after pairing.";
  }
  elements.pairButton.addEventListener("click", finishPairing);
  elements.unpairButton.addEventListener("click", forgetThisBrowser);
  elements.requestForm.addEventListener("submit", submitRequest);
  elements.answerYes.addEventListener("click", () => answerQuestion(true));
  elements.answerNo.addEventListener("click", () => answerQuestion(false));
  prepareSpeech();
  if (credentials) refreshState();
}

start();
