/**
 * Drop-in Frontend Error Reporting Connector for the Autonomous Bug-Fixing Agent.
 *
 * Usage:
 *   1. Update AGENT_CONFIG below (or set window.__AUTO_FIX_AGENT_CONFIG__ before loading).
 *   2. Include this script in the <head> of each website:
 *      <script src="/static/connector_snippet.js"></script>
 */
(function () {
  "use strict";

  var DEFAULT_CONFIG = {
    siteId: "site_1", // Change to "site_1", "site_2", "site_3", or "site_4"
    webhookUrl: "https://your-agent-server.example.com/webhook/error",
    agentToken: "REPLACE_WITH_AGENT_WEBHOOK_SECRET",
    cooldownMs: 30000
  };

  var cfg = Object.assign({}, DEFAULT_CONFIG, window.__AUTO_FIX_AGENT_CONFIG__ || {});
  var recentlySent = {};

  function shouldSend(key) {
    var now = Date.now();
    var last = recentlySent[key];
    if (last && now - last < cfg.cooldownMs) {
      return false;
    }
    recentlySent[key] = now;
    return true;
  }

  function sendErrorReport(payload) {
    var dedupKey = payload.site_id + "|" + payload.error_message + "|" + (payload.stack_trace || "").split("\n")[0];
    if (!shouldSend(dedupKey)) {
      return;
    }

    try {
      fetch(cfg.webhookUrl, {
        method: "POST",
        headers: {
          "Content-Type": "application/json",
          "X-Agent-Token": cfg.agentToken
        },
        body: JSON.stringify(payload),
        keepalive: true
      }).catch(function () {
        // Never disrupt user experience if the monitoring agent is temporarily unreachable
      });
    } catch (_err) {
      // Ignore transport errors
    }
  }

  window.onerror = function (message, source, lineno, colno, error) {
    var stack = (error && error.stack) ? String(error.stack) : "";
    if (!stack && source) {
      stack = "at " + source + ":" + (lineno || 0) + ":" + (colno || 0);
    }

    sendErrorReport({
      site_id: cfg.siteId,
      error_type: "frontend_js",
      error_message: String(message || (error && error.message) || "Uncaught JS Error"),
      stack_trace: stack,
      url: window.location.href,
      timestamp: new Date().toISOString()
    });
    return false;
  };

  window.addEventListener("unhandledrejection", function (event) {
    var reason = event && event.reason;
    var message = "Unhandled Promise Rejection";
    var stack = "";

    if (reason instanceof Error) {
      message = reason.message || String(reason);
      stack = reason.stack || "";
    } else if (reason !== undefined) {
      message = typeof reason === "string" ? reason : JSON.stringify(reason);
    }

    sendErrorReport({
      site_id: cfg.siteId,
      error_type: "frontend_js",
      error_message: message,
      stack_trace: stack,
      url: window.location.href,
      timestamp: new Date().toISOString()
    });
  });

  function getVisitorId() {
    try {
      var key = "ignis_vid";
      var vid = window.localStorage.getItem(key);
      if (!vid) {
        vid = "v_" + Math.random().toString(36).slice(2) + Date.now().toString(36);
        window.localStorage.setItem(key, vid);
      }
      return vid;
    } catch (_err) {
      return "v_anon";
    }
  }

  function trackPageVisit() {
    var visitUrl = cfg.visitUrl || cfg.webhookUrl.replace(/\/webhook\/error\/?$/, "/webhook/visit");
    var pixelUrl = cfg.pixelUrl || cfg.webhookUrl.replace(/\/webhook\/error\/?$/, "/pixel/visit.gif");
    var vid = getVisitorId();

    if (visitUrl && visitUrl !== cfg.webhookUrl) {
      try {
        fetch(visitUrl, {
          method: "POST",
          headers: {
            "Content-Type": "application/json"
          },
          body: JSON.stringify({
            site_id: cfg.siteId,
            visitor_id: vid,
            url: window.location.href,
            referrer: document.referrer || "",
            timestamp: new Date().toISOString()
          }),
          keepalive: true
        }).catch(function () {
          if (pixelUrl && pixelUrl !== cfg.webhookUrl) {
            var img = new Image();
            img.src = pixelUrl + "?site_id=" + encodeURIComponent(cfg.siteId) + "&vid=" + encodeURIComponent(vid) + "&t=" + Date.now();
          }
        });
        return;
      } catch (_err) {}
    }

    if (pixelUrl && pixelUrl !== cfg.webhookUrl) {
      var fallbackImg = new Image();
      fallbackImg.src = pixelUrl + "?site_id=" + encodeURIComponent(cfg.siteId) + "&vid=" + encodeURIComponent(vid) + "&t=" + Date.now();
    }
  }

  trackPageVisit();
})();
