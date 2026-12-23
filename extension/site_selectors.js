(function (globalScope) {
  "use strict";

  var NATIVE_HOST_NAME = "com.hiregate.bridge";

  var SOURCE_OPTIONS = [
    { value: "boss", label: "BOSS直聘" },
    { value: "liepin", label: "猎聘" },
    { value: "maimai", label: "脉脉" },
    { value: "lagou", label: "拉勾" },
    { value: "zhilian", label: "智联招聘" },
    { value: "web", label: "其他网页" }
  ];

  var SENSITIVE_QUERY_PARAMS = new Set([
    "token",
    "ka",
    "lid",
    "securityid",
    "security_id",
    "encryptjobid",
    "expectid",
    "sessionid",
    "session_id",
    "ticket",
    "sign",
    "signature",
    "auth",
    "access_token",
    "csrf",
    "nonce",
    "traceid",
    "trace_id",
    "requestid",
    "request_id",
    "imscid",
    "spm",
    "from",
    "source",
    "channel",
    "scene",
    "pagetype",
    "gclid",
    "fbclid",
    "msclkid",
    "_t",
    "t",
    "timestamp",
    "show",
    "fromsearch",
    "labelwords",
    "refcode",
    "srccode",
    "preactionid",
    "ssidkey",
    "ssid",
    "actionid",
    "searchid",
    "search_id",
    "trackid",
    "track_id",
    "reqid",
    "req_id",
    "jobsource"
  ]);

  var SENSITIVE_QUERY_PREFIXES = ["utm_", "d_", "sec_", "auth_", "token_", "lg_", "zp_"];

  function isSensitiveParam(paramName) {
    var lower = String(paramName || "").trim().toLowerCase();
    if (!lower) {
      return false;
    }
    if (SENSITIVE_QUERY_PARAMS.has(lower)) {
      return true;
    }
    for (var i = 0; i < SENSITIVE_QUERY_PREFIXES.length; i += 1) {
      if (lower.indexOf(SENSITIVE_QUERY_PREFIXES[i]) === 0) {
        return true;
      }
    }
    return false;
  }

  function sanitizeUrl(rawUrl) {
    if (typeof rawUrl !== "string") {
      return "";
    }
    var trimmed = rawUrl.trim();
    if (!trimmed) {
      return "";
    }
    var parsed;
    try {
      parsed = new URL(trimmed);
    } catch (_err) {
      return "";
    }
    if (parsed.protocol !== "http:" && parsed.protocol !== "https:") {
      return "";
    }
    parsed.username = "";
    parsed.password = "";
    parsed.hash = "";

    var keys = Array.from(parsed.searchParams.keys());
    for (var i = 0; i < keys.length; i += 1) {
      if (isSensitiveParam(keys[i])) {
        parsed.searchParams.delete(keys[i]);
      }
    }

    if (parsed.pathname.length > 1 && parsed.pathname.endsWith("/")) {
      parsed.pathname = parsed.pathname.replace(/\/+$/, "") || "/";
    }

    return parsed.toString();
  }

  var SITES = {
    boss: {
      key: "boss",
      label: "BOSS直聘",
      hosts: ["zhipin.com"],
      detailContainers: [
        ".job-detail-box",
        ".job-detail-container",
        ".job-detail-wrapper",
        ".job-detail-section",
        ".job-detail"
      ],
      title: [
        ".job-detail-box .job-detail-header .job-name",
        ".job-detail-box .job-name",
        ".job-detail-container .job-name",
        ".job-detail-header .job-name",
        ".job-detail-header .name",
        ".job-banner .info-primary .name h1",
        ".job-banner .name h1",
        ".info-primary .name h1",
        ".job-primary .name h1",
        ".job-card-box.active .job-name",
        ".job-card-wrapper.active .job-name",
        ".job-detail-box h1",
        ".job-banner h1",
        "h1"
      ],
      titleStripSelectors: [
        ".salary",
        ".job-salary",
        ".badge",
        ".job-tag",
        "[class*='salary']"
      ],
      company: [
        ".job-detail-box .company-name",
        ".job-detail-container .company-name",
        ".job-detail-box .job-detail-company .company-name",
        ".job-detail-box .boss-info-attr",
        ".job-detail-container .boss-info-attr",
        ".job-detail-header .company-name",
        ".sider-company .company-info a[ka*='company']",
        ".sider-company .company-info a[title]",
        ".sider-company .company-info a",
        ".sider-company .company-info",
        ".job-boss-info .boss-info-attr",
        ".job-detail-company .level-list .company-name",
        ".company-info .name",
        ".info-company .name",
        ".job-card-box.active .company-name",
        ".job-card-wrapper.active .company-name",
        ".company-name"
      ],
      location: [
        ".job-detail-box .location-address",
        ".job-detail-container .location-address",
        ".job-detail-box .job-address-desc",
        ".job-detail-container .job-address-desc",
        ".job-detail-box .text-city",
        ".job-detail-container .text-city",
        ".job-detail-box .job-area",
        ".job-detail-container .job-area",
        ".job-detail-box .tag-list li:first-child",
        ".job-detail-container .tag-list li:first-child",
        ".job-banner .text-city",
        ".info-primary .text-city",
        ".job-detail-header .text-city",
        ".job-detail-header .job-area",
        ".job-location .location-address",
        ".job-card-box.active .company-location",
        ".job-card-box.active .job-area",
        ".job-card-wrapper.active .job-area",
        ".location-address",
        ".job-area"
      ],
      salary: [
        ".job-detail-box .job-detail-header .job-salary",
        ".job-detail-box .job-salary",
        ".job-detail-container .job-salary",
        ".job-detail-header .job-salary",
        ".job-detail-box .salary",
        ".job-detail-container .salary",
        ".job-detail-header .salary",
        ".job-banner .info-primary .salary",
        ".info-primary .salary",
        ".job-banner .salary",
        ".job-primary .salary",
        ".job-card-box.active .job-salary",
        ".job-card-box.active .salary",
        ".job-card-wrapper.active .salary",
        ".salary"
      ],
      text: [
        ".job-detail-box .desc",
        ".job-detail-container .desc",
        ".job-detail-box .job-sec-text",
        ".job-detail-container .job-sec-text",
        ".job-detail-section .job-sec-text",
        ".job-detail .job-sec-text",
        ".job-sec-text",
        ".job-detail-box .job-detail-body",
        ".job-detail-container .job-detail-body",
        ".job-detail-body"
      ],
      titleSuffixes: [" - BOSS直聘", "-BOSS直聘", " - 直聘"]
    },
    liepin: {
      key: "liepin",
      label: "猎聘",
      hosts: ["liepin.com"],
      title: [
        ".job-apply-content .name-box .name",
        ".job-apply-content .job-title",
        ".name-box .name",
        ".title-info h1",
        ".job-title-box h1",
        ".job-detail-header h1",
        "h1"
      ],
      titleStripSelectors: [
        ".salary",
        ".job-salary",
        ".tag",
        ".badge",
        "[class*='salary']"
      ],
      company: [
        ".company-info-container .name",
        ".company-card .company-name",
        ".title-info .company-name",
        ".company-info .company-name",
        ".job-company-info .name",
        ".company-name"
      ],
      location: [
        ".job-apply-content .job-properties span:first-child",
        ".job-properties span:first-child",
        ".job-properties",
        ".basic-infor span:first-child",
        ".job-dq",
        "[data-selector='job-city']"
      ],
      salary: [
        ".job-apply-content .salary",
        ".name-box .salary",
        ".title-info .salary",
        ".job-item-title .salary",
        ".salary"
      ],
      text: [
        "[data-selector='job-intro-content']",
        ".job-intro-container dd",
        ".job-item.main-message .content-word",
        ".job-intro-container",
        ".job-description"
      ],
      titleSuffixes: ["_猎聘", " - 猎聘", "-猎聘网", "_猎聘网"]
    },
    maimai: {
      key: "maimai",
      label: "脉脉",
      hosts: ["maimai.cn"],
      title: [
        "[class*='jobName']",
        "[class*='positionName']",
        "[class*='job-name']",
        "[class*='jobTitle']",
        "h1"
      ],
      titleStripSelectors: [
        "[class*='salary']",
        "[class*='Salary']",
        ".tag",
        ".badge"
      ],
      company: [
        "[class*='companyName']",
        "[class*='company-name']",
        "[class*='corpName']",
        "[class*='orgName']"
      ],
      location: [
        "[class*='jobCity']",
        "[class*='workCity']",
        "[class*='workAddr']",
        "[class*='jobLocation']",
        "[class*='cityName']"
      ],
      salary: [
        "[class*='jobSalary']",
        "[class*='salaryText']",
        "[class*='salary']"
      ],
      text: [
        "[class*='jobDesc']",
        "[class*='jobDetail']",
        "[class*='positionDetail']",
        "[class*='duty']",
        "[class*='requirement']"
      ],
      titleSuffixes: [" - 脉脉", "_脉脉", " | 脉脉"]
    },
    lagou: {
      key: "lagou",
      origin_source: "lagou",
      label: "拉勾",
      hosts: ["lagou.com"],
      title: [
        ".position-head-left .position-name .name",
        ".position-content-l .job-name .name",
        ".position-head .job-name .name",
        ".position-head .position-name",
        ".job-name .name",
        ".job-name h1",
        "[class*='position-name']",
        "[class*='job-name']",
        "h1"
      ],
      titleStripSelectors: [
        ".salary",
        ".job-salary",
        ".tag",
        ".badge",
        "[class*='salary']",
        "[class*='tag']"
      ],
      company: [
        ".position-head-left .company",
        ".position-content-l .company",
        ".job_company .fl-cn",
        ".job_company dt h2 em",
        ".company-info .company-name",
        ".company_main .company_name",
        "[class*='company-name']",
        "[class*='companyName']",
        ".company"
      ],
      location: [
        ".work_addr",
        ".job-address",
        ".position-address",
        "[class*='work-addr']",
        "[class*='workAddr']",
        ".job_request .city",
        ".position-head .job_request h3 span:nth-of-type(2)",
        ".job_request p span:nth-of-type(2)",
        "[class*='job-city']",
        "[class*='city']"
      ],
      locationStripSelectors: [
        "#mapPreview",
        ".check-map",
        "a[href*='javascript']",
        "[class*='map-btn']",
        "[class*='check-map']"
      ],
      salary: [
        ".position-head-left .salary",
        ".position-content-l .salary",
        ".job_request .salary",
        ".position-head .salary",
        "[class*='salary']",
        ".salary"
      ],
      text: [
        ".job_bt .job-detail",
        "#job_detail .job_bt",
        ".job_bt",
        ".job-detail-content",
        "[class*='job-detail']",
        "[class*='jobDetail']",
        ".position-detail"
      ],
      titleSuffixes: [
        " - 拉勾招聘",
        "-拉勾招聘",
        "_拉勾招聘",
        " - 拉勾网",
        "-拉勾网",
        "_拉勾网",
        " - 拉勾",
        "_拉勾"
      ]
    },
    zhilian: {
      key: "zhilian",
      origin_source: "zhilian",
      label: "智联招聘",
      hosts: ["zhaopin.com"],
      title: [
        ".summary-plane__title",
        ".job-summary .summary-plane__title",
        ".job-detail-header .job-name",
        ".job-header .job-title",
        ".pos-info-tit h1",
        ".inner-left h1",
        "[class*='summary-plane__title']",
        "[class*='job-title']",
        "h1"
      ],
      titleStripSelectors: [
        ".summary-plane__salary",
        ".salary",
        ".tag",
        ".badge",
        "[class*='salary']",
        "[class*='tag']"
      ],
      company: [
        ".company__title",
        ".company-box .company__title",
        ".company-info .company-name",
        ".job-company .company-name",
        ".company-name",
        "[class*='company__title']",
        "[class*='company-name']",
        "[class*='companyName']"
      ],
      location: [
        ".job-address__content-text",
        ".job-address__content",
        ".summary-plane__info li:first-child",
        ".summary-plane__info a:first-child",
        ".job-summary .summary-plane__info li:first-child",
        ".job-location",
        "[class*='job-address']",
        "[class*='work-addr']",
        "[class*='city']"
      ],
      salary: [
        ".summary-plane__salary",
        ".job-summary .summary-plane__salary",
        ".job-header .salary",
        "[class*='summary-plane__salary']",
        "[class*='salary']",
        ".salary"
      ],
      text: [
        ".describtion__detail-content",
        ".description__detail-content",
        ".job-detail .describtion__detail-content",
        ".describtion",
        ".pos-ul",
        ".job-detail-content",
        "[class*='describtion']",
        "[class*='job-detail']",
        "[class*='jobDetail']"
      ],
      titleSuffixes: [
        " - 智联招聘",
        "-智联招聘",
        "_智联招聘",
        " | 智联招聘",
        " - 智联",
        "_智联"
      ]
    },
    web: {
      key: "web",
      label: "其他网页",
      hosts: [],
      title: [
        "[class*='job-title']",
        "[class*='jobTitle']",
        "main h1",
        "article h1",
        "[role='main'] h1",
        "h1"
      ],
      titleStripSelectors: [
        "[class*='salary']",
        ".badge",
        ".tag"
      ],
      company: [
        "[class*='company-name']",
        "[class*='companyName']",
        "[class*='employer']"
      ],
      location: [
        "[class*='location']",
        "[class*='work-city']",
        "[class*='city']"
      ],
      salary: [
        "[class*='salary']",
        "[class*='compensation']",
        "[class*='pay']"
      ],
      text: [
        "[class*='job-description']",
        "[class*='jobDescription']",
        "[class*='job-detail']",
        "[class*='jobDetail']",
        "main",
        "article",
        "[role='main']"
      ],
      useMetaFallback: true,
      titleSuffixes: []
    }
  };

  function hostMatches(hostname, domain) {
    return hostname === domain || hostname.endsWith("." + domain);
  }

  function detectSite(hostname) {
    var normalized = String(hostname || "")
      .trim()
      .toLowerCase()
      .replace(/:\d+$/, "");

    if (!normalized) {
      return SITES.web;
    }

    var siteKeys = ["boss", "liepin", "maimai", "lagou", "zhilian"];
    for (var i = 0; i < siteKeys.length; i += 1) {
      var site = SITES[siteKeys[i]];
      for (var j = 0; j < site.hosts.length; j += 1) {
        if (hostMatches(normalized, site.hosts[j])) {
          return site;
        }
      }
    }

    return SITES.web;
  }

  var exported = {
    NATIVE_HOST_NAME: NATIVE_HOST_NAME,
    SOURCE_OPTIONS: SOURCE_OPTIONS,
    SENSITIVE_QUERY_PARAMS: SENSITIVE_QUERY_PARAMS,
    SENSITIVE_QUERY_PREFIXES: SENSITIVE_QUERY_PREFIXES,
    SITES: SITES,
    sanitizeUrl: sanitizeUrl,
    detectSite: detectSite
  };

  globalScope.HireGateSiteSelectors = exported;

  if (typeof module !== "undefined" && module.exports) {
    module.exports = exported;
  }
})(typeof globalThis !== "undefined" ? globalThis : self);
