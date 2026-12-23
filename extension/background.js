"use strict";

var NATIVE_HOST_NAME = "com.hiregate.bridge";

function configureSidePanel() {
  if (!chrome.sidePanel || typeof chrome.sidePanel.setPanelBehavior !== "function") {
    return;
  }
  try {
    var maybePromise = chrome.sidePanel.setPanelBehavior({
      openPanelOnActionClick: true
    });
    if (maybePromise && typeof maybePromise.catch === "function") {
      maybePromise.catch(function (err) {
        console.warn("HireGate: failed to set side panel behavior", err);
      });
    }
  } catch (err) {
    console.warn("HireGate: sidePanel.setPanelBehavior error", err);
  }
}

configureSidePanel();

if (chrome.runtime && chrome.runtime.onInstalled) {
  chrome.runtime.onInstalled.addListener(function () {
    configureSidePanel();
  });
}

if (chrome.runtime && chrome.runtime.onStartup) {
  chrome.runtime.onStartup.addListener(function () {
    configureSidePanel();
  });
}

function formatNativeMessagingError(rawMessage) {
  var msg = String(rawMessage || "").trim();
  var lower = msg.toLowerCase();
  var extId = chrome.runtime && chrome.runtime.id ? chrome.runtime.id : "<Extension ID>";

  if (lower.indexOf("not found") !== -1) {
    return (
      "未找到本地桥接程序（" +
      NATIVE_HOST_NAME +
      "）。请在项目根目录运行 ./scripts/install_chrome_bridge.sh " +
      extId +
      " 完成注册。"
    );
  }

  if (lower.indexOf("forbidden") !== -1) {
    return (
      "当前扩展无权访问本地桥接程序（ID: " +
      extId +
      "）。请重新运行 ./scripts/install_chrome_bridge.sh " +
      extId +
      " 更新 allowed_origins。"
    );
  }

  if (lower.indexOf("exited") !== -1 || lower.indexOf("disconnected") !== -1) {
    return "本地桥接进程意外退出，请检查 Python 环境、.env 配置及桥接脚本日志。";
  }

  if (msg) {
    return "本地桥接调用失败：" + msg;
  }

  return "本地桥接调用失败，请确认已安装 Native Messaging Host。";
}

chrome.runtime.onMessage.addListener(function (message, _sender, sendResponse) {
  if (!message || message.type !== "SEND_TO_NATIVE") {
    return false;
  }

  if (!message.payload || typeof message.payload !== "object") {
    sendResponse({
      ok: false,
      error: "请求数据为空，无法发送至本地桥接。"
    });
    return false;
  }

  try {
    chrome.runtime.sendNativeMessage(
      NATIVE_HOST_NAME,
      message.payload,
      function (response) {
        if (chrome.runtime.lastError) {
          sendResponse({
            ok: false,
            error: formatNativeMessagingError(chrome.runtime.lastError.message)
          });
          return;
        }

        if (!response || typeof response !== "object") {
          sendResponse({
            ok: false,
            error: "本地桥接未返回有效的 JSON 响应。"
          });
          return;
        }

        sendResponse(response);
      }
    );
  } catch (err) {
    sendResponse({
      ok: false,
      error: formatNativeMessagingError(err && err.message ? err.message : String(err))
    });
    return false;
  }

  return true;
});
