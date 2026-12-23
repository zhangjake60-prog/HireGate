(function () {
  "use strict";

  var selectors = globalThis.HireGateSiteSelectors || null;

  var extractBtn = document.getElementById("extract-btn");
  var submitBtn = document.getElementById("submit-btn");
  var statusBar = document.getElementById("status-bar");
  var form = document.getElementById("capture-form");

  var fieldTitle = document.getElementById("field-title");
  var fieldCompany = document.getElementById("field-company");
  var fieldLocation = document.getElementById("field-location");
  var fieldSalary = document.getElementById("field-salary");
  var fieldSource = document.getElementById("field-source");
  var fieldUrl = document.getElementById("field-url");
  var fieldText = document.getElementById("field-text");
  var fieldNote = document.getElementById("field-note");
  var textCounter = document.getElementById("text-counter");

  var badgeTitle = document.getElementById("badge-title");
  var badgeCompanyLocation = document.getElementById("badge-company-location");
  var badgeText = document.getElementById("badge-text");

  var hasExtracted = false;
  var isExtracting = false;
  var isSubmitting = false;

  var RESTRICTED_PREFIXES = [
    "chrome://",
    "edge://",
    "chrome-extension://",
    "about:",
    "devtools://",
    "view-source:"
  ];

  var BADGE_LABELS = {
    "badge-title": "岗位名称",
    "badge-company-location": "公司名称",
    "badge-text": "JD正文≥120字"
  };

  var STATE_TEXT = {
    pass: "已满足",
    missing: "缺失，请补充",
    idle: "待读取"
  };

  function isRestrictedUrl(url) {
    if (!url || typeof url !== "string") {
      return false;
    }
    var lower = url.trim().toLowerCase();
    for (var i = 0; i < RESTRICTED_PREFIXES.length; i += 1) {
      if (lower.indexOf(RESTRICTED_PREFIXES[i]) === 0) {
        return true;
      }
    }
    return false;
  }

  // Re-trigger the subtle paperSettle animation by toggling a class with a reflow.
  function retriggerSettle(el, className) {
    if (!el) {
      return;
    }
    var cls = className || "is-settling";
    el.classList.remove(cls);
    void el.offsetWidth;
    el.classList.add(cls);
  }

  function setExtractLabel(text) {
    var labelEl = extractBtn.querySelector(".btn-label");
    if (labelEl) {
      labelEl.textContent = text;
    } else {
      extractBtn.textContent = text;
    }
  }

  function setStatus(message, kind) {
    statusBar.textContent = message;
    statusBar.classList.remove("is-success", "is-error");
    if (kind === "success") {
      statusBar.classList.add("is-success");
    } else if (kind === "error") {
      statusBar.classList.add("is-error");
    }
    statusBar.setAttribute(
      "data-kind",
      kind === "success" || kind === "error" ? kind : "neutral"
    );
    retriggerSettle(statusBar);
  }

  function setBadgeState(badgeEl, passed) {
    if (!badgeEl) {
      return;
    }
    var state = passed ? "pass" : hasExtracted ? "missing" : "idle";
    var prev = badgeEl.getAttribute("data-state");
    if (prev === state) {
      return;
    }
    badgeEl.setAttribute("data-state", state);
    var desc = (BADGE_LABELS[badgeEl.id] || "") + "：" + STATE_TEXT[state];
    badgeEl.setAttribute("title", desc);
    badgeEl.setAttribute("aria-label", desc);
    if (prev !== null) {
      retriggerSettle(badgeEl);
    }
  }

  function updateCompletenessChecks() {
    var titleOk = fieldTitle.value.trim().length > 0;
    var companyOk = fieldCompany.value.trim().length > 0;
    var textLen = fieldText.value.trim().length;
    var textOk = textLen >= 120;

    setBadgeState(badgeTitle, titleOk);
    setBadgeState(badgeCompanyLocation, companyOk);
    setBadgeState(badgeText, textOk);
    textCounter.textContent = textLen + " 字";
    textCounter.classList.toggle("is-pass", textOk);
  }

  function getSelectedLevel() {
    var checked = form.querySelector('input[name="level"]:checked');
    return checked ? checked.value : "A";
  }

  function formatExtractionError(err) {
    var msg = (err && err.message ? String(err.message) : String(err || "")).trim();
    var lower = msg.toLowerCase();
    var detail = msg ? "（底层原因：" + msg + "）" : "";

    if (
      lower.indexOf("chrome://") !== -1 ||
      lower.indexOf("edge://") !== -1 ||
      lower.indexOf("extensions gallery") !== -1 ||
      lower.indexOf("cannot access a chrome") !== -1
    ) {
      return "当前页面为浏览器受限页面，无法读取。请切换到招聘详情页后再试。" + detail;
    }

    if (
      lower.indexOf("cannot access contents") !== -1 ||
      lower.indexOf("permission") !== -1 ||
      lower.indexOf("activetab") !== -1 ||
      lower.indexOf("not allowed") !== -1 ||
      lower.indexOf("must request permission") !== -1
    ) {
      return "未获得当前标签页读取权限：请确认当前网页属于已支持的招聘站点，或在扩展管理页刷新扩展权限后重试。" + detail;
    }

    if (msg) {
      return "读取页面失败（底层原因：" + msg + "）";
    }
    return "读取当前页失败，请确认当前标签页为普通网页后重试。";
  }

  function applyExtractedData(data) {
    if (!data || typeof data !== "object") {
      return;
    }

    fieldTitle.value = typeof data.title === "string" ? data.title : "";
    fieldCompany.value = typeof data.company === "string" ? data.company : "";
    fieldLocation.value = typeof data.location === "string" ? data.location : "";
    fieldSalary.value = typeof data.salary === "string" ? data.salary : "";

    var sourceValue =
      typeof data.origin_source === "string"
        ? data.origin_source.trim().toLowerCase() || "web"
        : "web";
    var hasOption = Array.from(fieldSource.options).some(function (opt) {
      return opt.value === sourceValue;
    });
    fieldSource.value = hasOption ? sourceValue : "web";

    var rawUrl = typeof data.url === "string" ? data.url : "";
    fieldUrl.value =
      selectors && typeof selectors.sanitizeUrl === "function"
        ? selectors.sanitizeUrl(rawUrl)
        : rawUrl;

    fieldText.value = typeof data.text === "string" ? data.text : "";
    updateCompletenessChecks();
    retriggerSettle(form, "is-filled");
  }

  async function handleExtractClick() {
    if (isExtracting) {
      return;
    }

    isExtracting = true;
    extractBtn.disabled = true;
    extractBtn.classList.add("is-busy");
    extractBtn.setAttribute("aria-busy", "true");
    setExtractLabel("读取中…");
    setStatus("正在读取当前页面可见岗位信息…", "neutral");

    try {
      var tabs = await chrome.tabs.query({
        active: true,
        currentWindow: true
      });
      if (!tabs || tabs.length === 0) {
        tabs = await chrome.tabs.query({
          active: true,
          lastFocusedWindow: true
        });
      }
      var activeTab = tabs && tabs.length > 0 ? tabs[0] : null;

      if (!activeTab || typeof activeTab.id !== "number") {
        setStatus("未找到活动标签页，请先切换到目标招聘页。", "error");
        return;
      }

      if (isRestrictedUrl(activeTab.url)) {
        setStatus("当前页面为浏览器受限页面，无法读取。请切换到招聘详情页后再试。", "error");
        return;
      }

      var results = await chrome.scripting.executeScript({
        target: { tabId: activeTab.id },
        files: ["site_selectors.js", "content_extract.js"]
      });

      var extracted = results && results[0] ? results[0].result : null;
      if (!extracted) {
        setStatus("未能从当前页提取到结构化内容，可手动填写后发送。", "error");
        return;
      }

      applyExtractedData(extracted);
      hasExtracted = true;
      updateCompletenessChecks();

      var missing = [];
      if (!fieldTitle.value.trim()) {
        missing.push("岗位名称");
      }
      if (!fieldCompany.value.trim() || !fieldLocation.value.trim()) {
        missing.push("公司或城市");
      }
      if (fieldText.value.trim().length < 120) {
        missing.push("完整JD正文");
      }

      if (missing.length > 0) {
        setStatus("已读取页面，请补充：" + missing.join("、"), "neutral");
      } else {
        setStatus("已读取当前页信息，请核对后发送。", "success");
      }
    } catch (err) {
      setStatus(formatExtractionError(err), "error");
    } finally {
      isExtracting = false;
      extractBtn.disabled = false;
      extractBtn.classList.remove("is-busy");
      extractBtn.removeAttribute("aria-busy");
      setExtractLabel(hasExtracted ? "重新提取" : "读取当前页");
    }
  }

  function sendNativeViaBackground(payload) {
    return new Promise(function (resolve) {
      chrome.runtime.sendMessage(
        {
          type: "SEND_TO_NATIVE",
          payload: payload
        },
        function (response) {
          if (chrome.runtime.lastError) {
            resolve({
              ok: false,
              error: "扩展后台通信失败：" + chrome.runtime.lastError.message
            });
            return;
          }
          resolve(response || { ok: false, error: "未收到本地桥接响应。" });
        }
      );
    });
  }

  async function handleSubmitClick() {
    if (isSubmitting) {
      return;
    }

    var title = fieldTitle.value.trim();
    var company = fieldCompany.value.trim();
    var location = fieldLocation.value.trim();
    var salary = fieldSalary.value.trim();
    var level = getSelectedLevel();
    var originSource = fieldSource.value || "web";
    var rawUrl = fieldUrl.value.trim();
    var url =
      selectors && typeof selectors.sanitizeUrl === "function" && rawUrl
        ? selectors.sanitizeUrl(rawUrl)
        : rawUrl;
    var text = fieldText.value.trim();
    var note = fieldNote.value.trim();

    if (!title) {
      setStatus("请填写「岗位名称」后再发送。", "error");
      fieldTitle.focus();
      return;
    }

    if (!text && !url) {
      setStatus("请先读取页面或填写「JD原文」/「岗位链接」。", "error");
      fieldText.focus();
      return;
    }

    var payload = {
      title: title,
      company: company,
      location: location,
      salary: salary,
      level: level,
      origin_source: originSource,
      url: url,
      text: text,
      note: note
    };

    isSubmitting = true;
    submitBtn.disabled = true;
    submitBtn.textContent = "发送中…";
    setStatus("正在发送至 HireGate 收件箱…", "neutral");

    try {
      var res = await sendNativeViaBackground(payload);
      if (res && res.ok) {
        var recordId =
          res.record_id ||
          (res.data && res.data.record_id) ||
          (res.result && res.result.record_id) ||
          "";
        if (recordId) {
          setStatus("已写入（record_id: " + recordId + "）", "success");
        } else {
          setStatus("已写入 HireGate 收件箱。", "success");
        }
      } else {
        var errMsg =
          res && res.error
            ? String(res.error)
            : "发送失败，请检查本地桥接脚本与 .env 配置。";
        setStatus(errMsg, "error");
      }
    } catch (err) {
      setStatus(
        "发送异常：" + (err && err.message ? err.message : String(err)),
        "error"
      );
    } finally {
      isSubmitting = false;
      submitBtn.disabled = false;
      submitBtn.textContent = "发送至 HireGate 收件箱";
    }
  }

  extractBtn.addEventListener("click", handleExtractClick);
  submitBtn.addEventListener("click", handleSubmitClick);

  [fieldTitle, fieldCompany, fieldLocation, fieldText].forEach(function (el) {
    el.addEventListener("input", updateCompletenessChecks);
  });

  form.addEventListener("submit", function (event) {
    event.preventDefault();
    handleSubmitClick();
  });

  updateCompletenessChecks();
})();
