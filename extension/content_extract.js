(function () {
  "use strict";

  var selectors = globalThis.HireGateSiteSelectors;
  if (!selectors) {
    return {
      title: "",
      company: "",
      location: "",
      salary: "",
      origin_source: "web",
      url: "",
      text: ""
    };
  }

  var EXCLUDE_BLOCK_SELECTOR =
    "nav, header, footer, aside, script, style, noscript, svg, template";
  var METADATA_STOP_RE =
    /(?:\d+\s*[-~至]?\s*\d*\s*年|经验|不限|本科|硕士|博士|大专|中专|高中|学历|应届|在校|全职|兼职|实习|个月|天\/周|人以上|\d+人)/;
  var BOSS_CLIENT_COMPANY_RE =
    /(?:客户公司|委托公司|委托企业)[：:]\s*([^\n\r。；;]+)/;
  var BOSS_CLIENT_CONTAINERS = [
    ".job-detail-box",
    ".job-detail-container",
    ".job-detail-wrapper",
    ".job-detail-section",
    ".job-detail-company",
    ".sider-company",
    ".job-boss-info",
    ".job-detail"
  ];

  function isVisible(el) {
    if (!el || el.nodeType !== 1) {
      return false;
    }
    var style = window.getComputedStyle(el);
    if (!style) {
      return false;
    }
    if (
      style.display === "none" ||
      style.visibility === "hidden" ||
      style.visibility === "collapse" ||
      style.opacity === "0" ||
      parseFloat(style.opacity) === 0
    ) {
      return false;
    }
    return el.getClientRects().length > 0;
  }

  function normalizeInlineText(value) {
    return String(value || "")
      .replace(/[\u00A0\u200B-\u200D\uFEFF]/g, " ")
      .replace(/\s+/g, " ")
      .trim();
  }

  function normalizeBlockText(value) {
    return String(value || "")
      .replace(/[\u00A0\u200B-\u200D\uFEFF]/g, " ")
      .replace(/\r\n?/g, "\n")
      .replace(/[ \t\f\v]+/g, " ")
      .replace(/ *\n */g, "\n")
      .replace(/\n{3,}/g, "\n\n")
      .trim();
  }

  function extractStrippedInlineText(el, stripSelectors) {
    if (!el) {
      return "";
    }
    var clone = el.cloneNode(true);
    if (Array.isArray(stripSelectors)) {
      for (var i = 0; i < stripSelectors.length; i += 1) {
        try {
          var toRemove = clone.querySelectorAll(stripSelectors[i]);
          for (var j = 0; j < toRemove.length; j += 1) {
            if (toRemove[j].parentNode) {
              toRemove[j].parentNode.removeChild(toRemove[j]);
            }
          }
        } catch (_err) {
          // Ignore invalid selector in config
        }
      }
    }
    var text = normalizeInlineText(clone.textContent || "");
    if (!text && el.getAttribute) {
      text = normalizeInlineText(el.getAttribute("title") || "");
    }
    return text;
  }

  function extractFirstVisibleMatch(selectorList, stripSelectors) {
    if (!Array.isArray(selectorList)) {
      return { value: "", selector: "" };
    }
    for (var i = 0; i < selectorList.length; i += 1) {
      var sel = selectorList[i];
      var nodes;
      try {
        nodes = document.querySelectorAll(sel);
      } catch (_err) {
        continue;
      }
      for (var j = 0; j < nodes.length; j += 1) {
        if (!isVisible(nodes[j])) {
          continue;
        }
        var value = extractStrippedInlineText(nodes[j], stripSelectors);
        if (value) {
          return { value: value, selector: sel };
        }
      }
    }
    return { value: "", selector: "" };
  }

  function extractFirstVisibleText(selectorList, stripSelectors) {
    return extractFirstVisibleMatch(selectorList, stripSelectors).value;
  }

  function getMetaContent(propertyOrName) {
    var meta =
      document.querySelector('meta[property="' + propertyOrName + '"]') ||
      document.querySelector('meta[name="' + propertyOrName + '"]');
    if (!meta) {
      return "";
    }
    return normalizeInlineText(meta.getAttribute("content") || "");
  }

  function cleanDocumentTitle(rawTitle, suffixes) {
    var value = normalizeInlineText(rawTitle);
    if (!value) {
      return "";
    }
    if (Array.isArray(suffixes)) {
      for (var i = 0; i < suffixes.length; i += 1) {
        var suffix = suffixes[i];
        if (suffix && value.endsWith(suffix)) {
          value = value.slice(0, value.length - suffix.length).trim();
        }
      }
    }
    return value;
  }

  function cleanCompany(rawCompany, matchedSelector, siteKey) {
    var value = normalizeInlineText(rawCompany).replace(
      /^(?:公司名称|招聘企业|所属公司|企业名称)[：:\s]*/,
      ""
    );
    if (!value) {
      return "";
    }
    if (
      siteKey === "boss" &&
      matchedSelector &&
      matchedSelector.indexOf("boss-info-attr") !== -1
    ) {
      var segments = value
        .split(/\s*[·•|｜]\s*/)
        .map(function (seg) {
          return seg.trim();
        })
        .filter(Boolean);
      if (segments.length > 0) {
        return segments[0];
      }
    }
    return value;
  }

  function cleanLocation(rawLocation) {
    var value = normalizeInlineText(rawLocation)
      .replace(/^(?:工作地点|工作城市|城市|地点|地址)[：:]\s*/, "")
      .replace(/(?:\s*[·•|｜/\-—]*\s*(?:查看地图|地图))+$/, "")
      .replace(/^[\s/·•|｜\-—]+|[\s/·•|｜\-—]+$/g, "")
      .trim();
    if (!value) {
      return "";
    }
    var parts = value
      .split(/\s*[·•|｜/]\s*|\s{2,}/)
      .map(function (part) {
        return part.trim();
      })
      .filter(Boolean);

    if (parts.length === 0) {
      return "";
    }
    if (parts.length === 1) {
      return parts[0];
    }

    var kept = [];
    for (var i = 0; i < parts.length; i += 1) {
      if (METADATA_STOP_RE.test(parts[i])) {
        break;
      }
      kept.push(parts[i]);
    }

    if (kept.length > 0) {
      return kept.join(" · ");
    }
    return parts[0];
  }

  function cleanClientCompanyName(rawName) {
    var cleaned = normalizeInlineText(rawName).replace(/[\s,，、:：.。；;!！?？]+$/, "");
    var pairs = [
      ["(", ")"],
      ["（", "）"],
      ["[", "]"],
      ["【", "】"],
      ["《", "》"],
      ["「", "」"]
    ];
    var changed = true;
    while (changed && cleaned) {
      changed = false;
      for (var i = 0; i < pairs.length; i += 1) {
        var open = pairs[i][0];
        var close = pairs[i][1];
        if (cleaned.endsWith(close) && cleaned.indexOf(open) === -1) {
          cleaned = cleaned.slice(0, -1).replace(/[\s,，、:：]+$/, "");
          changed = true;
        }
      }
    }
    if (cleaned.length > 80) {
      cleaned = cleaned.slice(0, 80).trim();
    }
    return cleaned;
  }

  function extractBossClientCompany(text) {
    for (var i = 0; i < BOSS_CLIENT_CONTAINERS.length; i += 1) {
      var nodes;
      try {
        nodes = document.querySelectorAll(BOSS_CLIENT_CONTAINERS[i]);
      } catch (_err) {
        continue;
      }
      for (var j = 0; j < nodes.length; j += 1) {
        var containerText = extractCleanVisibleText(nodes[j]);
        if (!containerText) {
          continue;
        }
        var containerMatch = BOSS_CLIENT_COMPANY_RE.exec(containerText);
        if (containerMatch && containerMatch[1]) {
          var fromContainer = cleanClientCompanyName(containerMatch[1]);
          if (fromContainer) {
            return fromContainer;
          }
        }
      }
    }

    if (text) {
      var textMatch = BOSS_CLIENT_COMPANY_RE.exec(text);
      if (textMatch && textMatch[1]) {
        var fromText = cleanClientCompanyName(textMatch[1]);
        if (fromText) {
          return fromText;
        }
      }
    }
    return "";
  }

  function isExcludedElement(el) {
    try {
      return el.matches(EXCLUDE_BLOCK_SELECTOR);
    } catch (_err) {
      return false;
    }
  }

  function isBlockDisplay(el) {
    var tag = el.tagName;
    if (tag === "BR") {
      return true;
    }
    var style = window.getComputedStyle(el);
    if (!style) {
      return false;
    }
    return style.display !== "inline" && style.display !== "inline-block";
  }

  function extractCleanVisibleText(el) {
    if (!el || el.nodeType !== 1 || !isVisible(el) || isExcludedElement(el)) {
      return "";
    }

    var hasExcludedDescendant = false;
    try {
      hasExcludedDescendant = Boolean(el.querySelector(EXCLUDE_BLOCK_SELECTOR));
    } catch (_err) {
      hasExcludedDescendant = false;
    }

    if (!hasExcludedDescendant) {
      return normalizeBlockText(el.innerText || el.textContent || "");
    }

    var chunks = [];
    var children = el.childNodes;
    for (var i = 0; i < children.length; i += 1) {
      var child = children[i];
      if (child.nodeType === 3) {
        chunks.push(child.nodeValue || "");
      } else if (child.nodeType === 1) {
        if (child.tagName === "BR") {
          chunks.push("\n");
          continue;
        }
        var childText = extractCleanVisibleText(child);
        if (childText) {
          if (isBlockDisplay(child)) {
            chunks.push("\n" + childText + "\n");
          } else {
            chunks.push(childText);
          }
        }
      }
    }
    return normalizeBlockText(chunks.join(""));
  }

  function collectSiteText(selectorList) {
    if (!Array.isArray(selectorList)) {
      return "";
    }
    var bestText = "";

    for (var i = 0; i < selectorList.length; i += 1) {
      var nodes;
      try {
        nodes = document.querySelectorAll(selectorList[i]);
      } catch (_err) {
        continue;
      }

      var matchedElements = [];
      for (var j = 0; j < nodes.length; j += 1) {
        var node = nodes[j];
        if (!isVisible(node) || isExcludedElement(node)) {
          continue;
        }
        var duplicate = false;
        for (var k = 0; k < matchedElements.length; k += 1) {
          var existing = matchedElements[k];
          if (existing === node || existing.contains(node)) {
            duplicate = true;
            break;
          }
          if (node.contains(existing)) {
            matchedElements[k] = node;
            duplicate = true;
            break;
          }
        }
        if (!duplicate) {
          matchedElements.push(node);
        }
      }

      var parts = [];
      var seenTexts = new Set();
      for (var m = 0; m < matchedElements.length; m += 1) {
        var blockText = extractCleanVisibleText(matchedElements[m]);
        if (blockText && !seenTexts.has(blockText)) {
          seenTexts.add(blockText);
          parts.push(blockText);
        }
      }

      var combined = normalizeBlockText(parts.join("\n\n"));
      if (combined.length >= 80) {
        return combined;
      }
      if (combined.length > bestText.length) {
        bestText = combined;
      }
    }

    return bestText;
  }

  function findLargestReadableFallback(site) {
    if (site && Array.isArray(site.detailContainers)) {
      var detailText = "";
      for (var d = 0; d < site.detailContainers.length; d += 1) {
        var detailNodes;
        try {
          detailNodes = document.querySelectorAll(site.detailContainers[d]);
        } catch (_err) {
          continue;
        }
        for (var dn = 0; dn < detailNodes.length; dn += 1) {
          var candidate = extractCleanVisibleText(detailNodes[dn]);
          if (candidate.length > detailText.length) {
            detailText = candidate;
          }
        }
      }
      if (detailText) {
        return detailText;
      }
    }

    var candidates = ["main", "article", "[role='main']", "body"];
    var bestText = "";

    for (var i = 0; i < candidates.length; i += 1) {
      var nodes;
      try {
        nodes = document.querySelectorAll(candidates[i]);
      } catch (_err) {
        continue;
      }
      for (var j = 0; j < nodes.length; j += 1) {
        var text = extractCleanVisibleText(nodes[j]);
        if (text.length > bestText.length) {
          bestText = text;
        }
      }
      if (bestText.length >= 120) {
        return bestText;
      }
    }

    return bestText;
  }

  function resolveJobUrl(site) {
    var currentHref = window.location.href;
    if (
      site &&
      site.key === "boss" &&
      String(window.location.pathname || "").indexOf("/job_detail/") === -1
    ) {
      var paneSelectors = [
        ".job-detail-box a[href*='/job_detail/']",
        ".job-detail-container a[href*='/job_detail/']"
      ];
      for (var i = 0; i < paneSelectors.length; i += 1) {
        var links;
        try {
          links = document.querySelectorAll(paneSelectors[i]);
        } catch (_err) {
          continue;
        }
        for (var j = 0; j < links.length; j += 1) {
          if (!isVisible(links[j])) {
            continue;
          }
          var href = links[j].getAttribute("href") || links[j].href || "";
          if (!href) {
            continue;
          }
          try {
            var resolved = new URL(href, currentHref).toString();
            var sanitized = selectors.sanitizeUrl(resolved);
            if (sanitized) {
              return sanitized;
            }
          } catch (_err2) {
            // Ignore invalid href
          }
        }
      }
    }
    return selectors.sanitizeUrl(currentHref);
  }

  var site = selectors.detectSite(window.location.hostname);

  var title = extractFirstVisibleText(site.title, site.titleStripSelectors);
  if (!title && site.useMetaFallback) {
    title = getMetaContent("og:title");
  }
  if (!title) {
    title = cleanDocumentTitle(document.title, site.titleSuffixes);
  }

  var companyMatch = extractFirstVisibleMatch(site.company, null);
  var company = cleanCompany(companyMatch.value, companyMatch.selector, site.key);
  if (!company && site.useMetaFallback) {
    company = cleanCompany(getMetaContent("og:site_name"), "", site.key);
  }

  var rawLocation = extractFirstVisibleText(
    site.location,
    site.locationStripSelectors || null
  );
  var location = cleanLocation(rawLocation);

  var salary = extractFirstVisibleText(site.salary, null);

  var text = collectSiteText(site.text);
  if (!text || text.length < 120) {
    var fallbackText = findLargestReadableFallback(site);
    if (fallbackText && fallbackText.length > text.length) {
      text = fallbackText;
    }
  }

  if (site.key === "boss") {
    var clientCompany = extractBossClientCompany(text);
    if (clientCompany) {
      if (!company) {
        company = "客户公司：" + clientCompany;
      } else if (company.indexOf(clientCompany) === -1) {
        company = company + "（客户公司：" + clientCompany + "）";
      }
      if (!text || text.indexOf(clientCompany) === -1) {
        text = "客户公司：" + clientCompany + (text ? "\n\n" + text : "");
      }
    }
  }

  var sanitizedUrl = resolveJobUrl(site);

  return {
    title: title,
    company: company,
    location: location,
    salary: salary,
    origin_source: site.key,
    url: sanitizedUrl,
    text: text
  };
})();
