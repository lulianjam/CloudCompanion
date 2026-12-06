"use strict";

const form = document.querySelector("#wifi-setup");
const password = document.querySelector("#wifi-password");
const reset = document.querySelector("#wifi-reset");
const device = document.querySelector("#wifi-device");
const message = document.querySelector("#wifi-result");
const client = Array.from(crypto.getRandomValues(new Uint8Array(16)),
  value => value.toString(16).padStart(2, "0")).join("");
const submit = form.querySelector("button");

const errors = {
  key_required: "请先返回遥控台，完成手机配对。",
  https_required: "请使用 OneCloud 已配置的 HTTPS 网址打开此页。",
  setup_disabled: "OneCloud 尚未启用 Wi‑Fi 配网。",
  bad_request: "请确认已按下 Reset，并核对输入。",
};

async function update(payload) {
  try {
    const headers = {"X-Car-Client": client};
    const options = {headers};
    if (payload) {
      headers["Content-Type"] = "application/json";
      options.method = "POST";
      options.body = JSON.stringify(payload);
    }
    const response = await fetch("/api/wifi-setup", options);
    const status = await response.json();
    if (status.error) {
      message.textContent = errors[status.error] || "配网请求失败。";
      submit.disabled = false;
      return;
    }
    form.hidden = false;
    submit.disabled = status.state === "running";
    if (status.state === "running") {
      message.textContent = "正在发送配网数据，最多等待 60 秒。";
      setTimeout(() => void update(), 1000);
    } else if (status.state === "discovered") {
      message.textContent = `收到小车回复，IP ${status.ip}，设备 ID ${status.device}。请用该 IP 验证连接。`;
    } else if (status.state === "timeout") {
      message.textContent = "60 秒内未收到回复。请检查 Reset 配网模式、Wi‑Fi 密码和 OneCloud 网卡。";
    } else if (status.state === "error") {
      message.textContent = "配网发送失败。请检查 OneCloud 网卡、OpenSSL 和本机 UDP 端口。";
    } else {
      message.textContent = "";
    }
  } catch (_) {
    submit.disabled = false;
    message.textContent = "连接 OneCloud 失败，刷新页面可重新查看配网状态。";
  }
}

form.addEventListener("submit", event => {
  event.preventDefault();
  submit.disabled = true;
  const payload = {password: password.value, device: device.value.trim(), reset_confirmed: reset.checked};
  password.value = "";
  reset.checked = false;
  void update(payload);
});
void update();
