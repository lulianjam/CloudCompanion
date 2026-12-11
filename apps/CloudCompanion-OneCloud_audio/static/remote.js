"use strict";

const statusText = document.querySelector("#status");
const battery = document.querySelector("#battery");
const address = document.querySelector("#address");
const notice = document.querySelector("#notice");
const controls = {
  drive: [...document.querySelectorAll("[data-direction]")],
  camera: [...document.querySelectorAll("[data-camera]")],
};
const stopButton = document.querySelector("#stop");
const lightButton = document.querySelector("#light");
const lightState = document.querySelector("#light-state");
const wheelDialog = document.querySelector("#wheel-dialog");
const wheelApply = document.querySelector("#wheel-apply");
const wheelResult = document.querySelector("#wheel-result");
const wheelConfirmed = document.querySelector("#wheel-confirmed");
const wheelLeft = document.querySelector("#wheel-left");
const wheelRight = document.querySelector("#wheel-right");
let trimPending = false;
let trimRequest = false;
const trimMessages = {
  pending: "正在应用，等待小车确认…",
  success: "小车已确认。请落地短距离测试跑偏情况。",
  rejected: "小车拒绝此设置，请重新核对比例。",
  timeout: "等待确认超时，实际设置状态未知，请检查连接后重试。",
  disconnected: "连接中断，实际设置状态未知。",
  cancelled: "应用已取消，实际设置状态未知。",
};

const pairingPanel = document.querySelector("#pairing");
const pairingMessage = document.querySelector("#pairing-message");
const pairingForm = document.querySelector("#pairing-form");
const pairingLink = document.querySelector("#pairing-link");
const consolePanel = document.querySelector("#console");
const telemetry = document.querySelector("#telemetry");
const telemetryHome = telemetry.parentElement;
const driverTelemetry = document.querySelector("#driver-telemetry");
const landscapeLayout = window.matchMedia("(orientation: landscape) and (max-height: 520px)");

function placeTelemetry() {
  const slot = landscapeLayout.matches ? driverTelemetry : telemetryHome;
  if (telemetry.parentElement !== slot) slot.append(telemetry);
}

if (landscapeLayout.addEventListener) landscapeLayout.addEventListener("change", placeTelemetry);
else landscapeLayout.addListener(placeTelemetry);
placeTelemetry();
const driverPage = consolePanel.closest("main");
const touchScreen = window.matchMedia("(any-pointer: coarse)");

function suppressDriverGesture(event) {
  if (touchScreen.matches && !consolePanel.hidden) event.preventDefault();
}

driverPage.addEventListener("contextmenu", suppressDriverGesture);
// WebKit exposes pinch as a nonstandard gesture event.
document.addEventListener("gesturestart", suppressDriverGesture, {passive: false});
document.addEventListener("gesturechange", suppressDriverGesture, {passive: false});

let paired = false;
let canResume = false;
let pairingInFlight = false;
let foreground = false;
let videoActive = false;
let presenceSequence = 0;
let presenceTimer;
function newClient() {
  return Array.from(crypto.getRandomValues(new Uint8Array(16)), b =>
    b.toString(16).padStart(2, "0")).join("");
}

let client = newClient();
const active = {drive: null, camera: null};
let sequence = 0;
let epoch = -1;
let ready = false;
let busy = false;
let polling = false;
let light = false;
let lightRevision = -1;
let lightPending = false;

const errors = {
  busy: "另一台设备正在操作小车。",
  press_expired: "本次操作已结束，请重新按住。",
  stale_command: "这次指令已失效，请重试。",
  connection_changed: "连接状态已改变，请重试。",
  key_required: "请扫描 OneCloud 终端上的配对二维码。",
  invite_invalid: "二维码已用过、已过期或网址不匹配，请生成新的二维码。",
  pairing_rate: "尝试次数过多，请等一分钟再扫码。",
  inactive: "小车已休眠，正在重新连接。",
  too_many_tabs: "在线页面过多，请关闭一些页面后再试。",
  network: "网页与 OneCloud 断开，请检查连接。",
};

function showError(code) {
  notice.textContent = code ? errors[code] || errors.network : "";
  notice.hidden = !code;
}

function updateButtons() {
  for (const [channel, buttons] of Object.entries(controls)) {
    for (const button of buttons) {
      button.disabled = !foreground || !ready || busy || wheelDialog.open;
      if (active[channel]?.direction === (button.dataset.direction || button.dataset.camera)) {
        button.dataset.active = "";
      } else {
        delete button.dataset.active;
      }
    }
  }
  stopButton.disabled = !foreground || !paired || !videoActive;
  lightButton.disabled = !foreground || !ready || busy || lightPending;
  lightButton.setAttribute("aria-checked", String(light));
  lightState.textContent = light ? "开启" : "关闭";
  wheelApply.disabled = !foreground || !ready || busy || trimPending || trimRequest;
}

function clearPress(channel) {
  const press = active[channel];
  if (press) {
    clearInterval(press.timer);
    active[channel] = null;
  }
}
function clearAll() {
  for (const channel of Object.keys(controls)) clearPress(channel);
  updateButtons();
}

function showStatus(data) {
  if (!foreground || !paired || !Number.isInteger(data.epoch) || data.epoch < epoch) return;
  if (data.epoch > epoch || !data.ready || data.busy) clearAll();
  epoch = data.epoch;
  ready = data.ready;
  busy = data.busy;
  if (data.version) document.querySelector("#app-version").textContent = "v" + data.version;
  if (data.wheel_trim) {
    trimPending = data.wheel_trim.pending;
    wheelResult.textContent = trimMessages[data.wheel_trim.result] || "";
    const confirmed = data.wheel_trim.confirmed;
    wheelConfirmed.textContent = confirmed ?
      `本次连接已确认：左轮 ${confirmed.left}，右轮 ${confirmed.right}` :
      "当前轮速未知，请填写两侧比例。";
  }
  if (Number.isInteger(data.light_revision) && data.light_revision >= lightRevision) {
    light = data.light === true;
    lightRevision = data.light_revision;
  }
  statusText.dataset.state = ready && !busy ? "ready" : "off";
  statusText.textContent = trimPending ? "正在调整轮速" : busy ? "另一台设备正在操作" : ready ? "小车已连接" : "等待小车回应";
  address.textContent = data.car;
  battery.textContent = data.battery === null ? "—" :
    `${data.battery}%${data.charging ? " · 充电中" : ""}`;
  updateButtons();
}

async function api(path, payload, keepalive = false) {
  const headers = {"X-Car-Client": client};
  const controller = new AbortController();
  const limit = path === "/api/pair" ? 5000 : path === "/api/presence" ? 1800 : 800;
  const timer = keepalive ? undefined : setTimeout(() => controller.abort(), limit);
  const options = {headers, cache: "no-store", keepalive};
  if (!keepalive) options.signal = controller.signal;
  if (payload) {
    headers["Content-Type"] = "application/json";
    options.method = "POST";
    options.body = JSON.stringify(payload);
  }
  try {
    const response = await fetch(path, options);
    return await response.json();
  } finally {
    clearTimeout(timer);
  }
}

function send(action, direction, keepalive = false) {
  return api("/api/control", {epoch: Math.max(epoch, 0), seq: ++sequence, action, direction}, keepalive);
}

function pressAction(channel, action) {
  return channel === "camera" ? "camera_" + action : action;
}

async function tick(press, action) {
  const {channel, direction} = press;
  if (press.sending || active[channel] !== press) return;
  press.sending = true;
  try {
    const data = await send(pressAction(channel, action), direction);
    if (active[channel] !== press) return;
    if (data.error) {
      void release(channel);
      showError(data.error);
    }
    showStatus(data);
  } catch (_) {
    if (active[channel] === press) {
      void release(channel);
      showError("network");
    }
  } finally {
    press.sending = false;
  }
}

function begin(channel, direction, input) {
  if (!foreground || !paired || !ready || busy || wheelDialog.open || active[channel] || document.hidden) return;
  showError(null);
  const press = {channel, direction, input, sending: false};
  active[channel] = press;
  updateButtons();
  void tick(press, "start");
  press.timer = setInterval(() => void tick(press, "hold"), 120);
}

async function release(channel, input) {
  const press = active[channel];
  if (!press || (input !== undefined && press.input !== input)) return;
  clearPress(channel);
  updateButtons();
  try {
    const data = await send(pressAction(channel, "release"), null, true);
    if (!active[channel]) showStatus(data);
  } catch (_) {
    showError("network");
  }
}

function releaseAll(input) {
  for (const channel of Object.keys(controls)) void release(channel, input);
}

async function emergency() {
  clearAll();
  ready = false;
  updateButtons();
  try {
    const data = await send("stop", null, true);
    showStatus(data);
    showError(data.error);
  } catch (_) { showError("network"); }
}

for (const [channel, buttons] of Object.entries(controls)) {
  for (const button of buttons) {
    const direction = button.dataset.direction || button.dataset.camera;
    button.addEventListener("pointerdown", event => {
      if (event.button !== 0 || active[channel]) return;
      button.setPointerCapture(event.pointerId);
      begin(channel, direction, event.pointerId);
    });
    for (const type of ["pointerup", "pointercancel", "lostpointercapture"]) {
      button.addEventListener(type, event => void release(channel, event.pointerId));
    }
    button.addEventListener("keydown", event => {
      if (event.key !== "Enter") return;
      event.preventDefault();
      if (!event.repeat) begin(channel, direction, "Enter");
    });
    button.addEventListener("contextmenu", event => event.preventDefault());
  }
}
stopButton.addEventListener("click", () => void emergency());
lightButton.addEventListener("click", async () => {
  if (!ready || busy || lightPending) return;
  lightPending = true;
  updateButtons();
  try {
    const data = await send("light", !light);
    showStatus(data);
    showError(data.error);
  } catch (_) {
    showError("network");
  } finally {
    lightPending = false;
    updateButtons();
  }
});

const keys = {
  ArrowUp: "forward", ArrowDown: "reverse", ArrowLeft: "left", ArrowRight: "right",
  KeyW: "forward", KeyS: "reverse", KeyA: "left", KeyD: "right",
};
window.addEventListener("keydown", event => {
  if (event.metaKey || event.ctrlKey || event.altKey) return;
  if (event.target instanceof Element && event.target.matches("input, select, textarea")) return;
  if (wheelDialog.open && event.key !== " ") return;
  const input = keys[event.code] ? event.code : event.key;
  if (event.key === " ") {
    event.preventDefault();
    if (!event.repeat && paired && foreground) void emergency();
  } else if (Object.prototype.hasOwnProperty.call(keys, input)) {
    event.preventDefault();
    if (!event.repeat) begin("drive", keys[input], input);
  }
});
window.addEventListener("keyup", event => releaseAll(keys[event.code] ? event.code : event.key));
window.addEventListener("blur", () => releaseAll());
window.addEventListener("orientationchange", () => releaseAll());
const portrait = window.matchMedia("(orientation: portrait)");
if (portrait.addEventListener) portrait.addEventListener("change", () => releaseAll());
else portrait.addListener(() => releaseAll());
function setVideoActive(active) {
  if (videoActive === active) return;
  videoActive = active;
  window.dispatchEvent(new CustomEvent("cloudcar:active", {detail: active}));
}

function showPairing(message) {
  paired = false;
  ready = false;
  clearAll();
  setVideoActive(false);
  pairingPanel.hidden = false;
  pairingForm.hidden = false;
  pairingMessage.textContent = message;
  consolePanel.hidden = telemetry.hidden = true;
}

function suspend() {
  if (!foreground) return;
  foreground = false;
  clearInterval(presenceTimer);
  ready = false;
  clearAll();
  setVideoActive(false);
  void api("/api/presence", {active: false, seq: ++presenceSequence}, true).catch(() => {});
}

async function refresh() {
  if (!foreground || polling) return;
  polling = true;
  const seq = ++presenceSequence;
  try {
    const data = await api("/api/presence", {active: true, seq});
    if (!foreground || seq !== presenceSequence) return;
    if (data.error === "key_required") {
      showPairing(errors.key_required);
      suspend();
    } else if (data.error) {
      ready = false;
      clearAll();
      setVideoActive(false);
      showError(data.error);
    } else {
      paired = true;
      pairingPanel.hidden = true;
      consolePanel.hidden = telemetry.hidden = false;
      setVideoActive(true);
      showStatus(data);
    }
  } catch (_) {
    if (!foreground || seq !== presenceSequence) return;
    releaseAll();
    ready = false;
    clearAll();
    setVideoActive(false);
    if (!paired) pairingMessage.textContent = "无法连接 OneCloud，正在重试…";
    statusText.textContent = "与 OneCloud 的连接已断开";
    statusText.dataset.state = "off";
  } finally {
    polling = false;
  }
}

function resume() {
  if (!canResume || foreground || document.hidden) return;
  client = newClient();
  foreground = true;
  void refresh();
  presenceTimer = setInterval(refresh, 500);
}

window.addEventListener("pagehide", suspend);
window.addEventListener("offline", suspend);
window.addEventListener("online", resume);
window.addEventListener("pageshow", event => {
  if (event.persisted) resume();
});
document.addEventListener("visibilitychange", () => {
  if (document.hidden) suspend();
  else resume();
});

async function connectPage(code = location.hash.slice(1)) {
  if (code) {
    if (pairingInFlight) return;
    suspend();
    canResume = false;
    if (location.hash) history.replaceState(null, "", location.pathname);
    if (!/^[A-Za-z0-9_-]{32}$/.test(code)) {
      showPairing(errors.invite_invalid);
      return;
    }
    pairingPanel.hidden = false;
    pairingForm.hidden = true;
    pairingMessage.textContent = "正在配对…";
    pairingInFlight = true;
    try {
      const result = await api("/api/pair", {code});
      if (!result.paired) {
        showPairing(errors[result.error] || errors.key_required);
        return;
      }
      paired = true;
    } catch (_) {
      showPairing("配对请求失败，请重新扫描二维码。");
      return;
    } finally {
      pairingInFlight = false;
    }
  }
  canResume = true;
  resume();
}

pairingForm.addEventListener("submit", event => {
  event.preventDefault();
  const value = pairingLink.value.trim();
  pairingLink.value = "";
  let link;
  try {
    link = new URL(value);
  } catch (_) {
    showPairing(errors.invite_invalid);
    return;
  }
  if (link.origin !== location.origin || !link.hash || link.username || link.password) {
    showPairing(errors.invite_invalid);
    return;
  }
  void connectPage(link.hash.slice(1));
});

window.addEventListener("hashchange", () => {
  if (location.hash) void connectPage();
});
updateButtons();
void connectPage();

document.querySelector("#wheel-settings").addEventListener("click", () => {
  releaseAll();
  wheelDialog.showModal();
  updateButtons();
});
document.querySelector("#wheel-close").addEventListener("click", () => wheelDialog.close());
wheelDialog.addEventListener("close", () => {
  if (trimPending || trimRequest) void emergency();
  updateButtons();
});
document.querySelector("#wheel-form").addEventListener("submit", async event => {
  event.preventDefault();
  if (wheelApply.disabled) return;
  trimRequest = true;
  updateButtons();
  try {
    const data = await send("wheel_trim", {left: Number(wheelLeft.value), right: Number(wheelRight.value)});
    showStatus(data);
    if (data.error) {
      showError(data.error);
      wheelResult.textContent = errors[data.error] || "设置请求失败。";
    }
  } catch (_) {
    wheelResult.textContent = "请求结果未知，请等待状态更新。";
  } finally {
    trimRequest = false;
    updateButtons();
  }
});
fetch("/api/version", {cache: "no-store"}).then(response => response.json()).then(data => {
  document.querySelector("#app-version").textContent = "v" + data.version;
}).catch(() => {});
