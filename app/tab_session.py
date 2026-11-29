from __future__ import annotations

import base64
import json
import re
import secrets
from itsdangerous import BadSignature, TimestampSigner
from urllib.parse import parse_qs, urlencode, urlsplit, urlunsplit

from starlette.datastructures import MutableHeaders
from starlette.middleware.sessions import SessionMiddleware
from starlette.requests import HTTPConnection


_TAB_RE = re.compile(r"^[A-Za-z0-9_-]{16,64}$")
_TAB_PARAM = "ds_tab"


class DaviSchoolTabSessionMiddleware:
    """
    Keep login sessions isolated per browser tab.

    Each tab gets a random identifier in sessionStorage. That identifier is
    carried on navigation as a query parameter and selects a distinct signed
    session cookie. Because sessionStorage is tab-scoped, two tabs on the same
    Render origin can remain authenticated as different users.
    """

    def __init__(
        self,
        app,
        secret_key,
        max_age=60 * 60 * 12,
        https_only=False,
        same_site="lax",
    ):
        self.app = app
        self.secret_key = secret_key
        self.max_age = max_age
        self.https_only = https_only
        self.same_site = same_site

    @staticmethod
    def _tab_id(scope):
        # Prefer the explicit query parameter. Some mobile browsers or form
        # handlers can submit a POST without preserving the query string, so
        # for same-tab form submissions fall back to the Referer URL's tab ID.
        query = scope.get("query_string", b"").decode("utf-8", "ignore")
        values = parse_qs(query, keep_blank_values=True).get(_TAB_PARAM, [])
        value = values[0] if values else ""
        # Mobile navigation/fetch may omit the query parameter. The page
        # controller sends this identity in a header; signed cookies still
        # provide authentication and isolation.
        if not _TAB_RE.fullmatch(value or "") and scope.get("type") == "http":
            headers = {k.lower(): v for k, v in scope.get("headers", [])}
            candidate = headers.get(b"x-davischool-tab", b"").decode("ascii", "ignore")
            if _TAB_RE.fullmatch(candidate or ""):
                value = candidate
        if not _TAB_RE.fullmatch(value or ""):
            value = ""
            if scope.get("type") == "http":
                headers = {k.lower(): v for k, v in scope.get("headers", [])}
                referer = headers.get(b"referer", b"").decode("utf-8", "ignore")
                request_host = headers.get(b"host", b"").decode("latin-1", "ignore").lower()
                if referer and request_host:
                    referer_parts = urlsplit(referer)
                    # A same-origin navigation may omit ds_tab when a browser
                    # extension, cached page, or delayed tab-session script
                    # bypasses the click handler. Reuse the tab identity from
                    # that page rather than selecting the empty legacy session
                    # cookie and redirecting an authenticated user to login.
                    if (
                        referer_parts.scheme in ("http", "https")
                        and referer_parts.netloc.lower() == request_host
                    ):
                        referer_values = parse_qs(
                            referer_parts.query, keep_blank_values=True
                        ).get(_TAB_PARAM, [])
                        candidate = referer_values[0] if referer_values else ""
                        if _TAB_RE.fullmatch(candidate or ""):
                            value = candidate
        return value

    @staticmethod
    def _cookie_name(tab_id):
        return "davischool_session_" + tab_id

    @staticmethod
    def _with_tab(location, tab_id):
        if not tab_id or not location or not location.startswith("/"):
            return location
        parts = urlsplit(location)
        query = parse_qs(parts.query, keep_blank_values=True)
        existing = query.get(_TAB_PARAM, [""])[0]
        # Repair missing, blank, or malformed tab IDs rather than preserving
        # a broken ds_tab parameter that would select the generic session cookie.
        if not _TAB_RE.fullmatch(existing or ""):
            query[_TAB_PARAM] = [tab_id]
            query_text = urlencode(query, doseq=True)
            return urlunsplit(("", "", parts.path, query_text, parts.fragment))
        return location

    @staticmethod
    def _browser_script():
        return """<script>
(function () {
  try {
    var KEY = "davischool_tab_id";
    var NAV_KEY = "davischool_tab_navigation";
    var id = sessionStorage.getItem(KEY);

    function newTabId() {
      if (window.crypto && crypto.randomUUID) {
        return crypto.randomUUID().replace(/-/g, "");
      }
      return Date.now().toString(36) + Math.random().toString(36).slice(2) + Math.random().toString(36).slice(2);
    }

    var currentUrl = new URL(window.location.href);
    var urlTabId = currentUrl.searchParams.get("ds_tab") || "";
    var forceNewTab = currentUrl.searchParams.get("ds_tab_new") === "1";
    var instanceId = newTabId();
    var channel = null;
    if (!forceNewTab && id && /^[A-Za-z0-9_-]{16,64}$/.test(id) && window.BroadcastChannel) {
      try {
        channel = new BroadcastChannel("davischool-tab-session:" + id);
        channel.onmessage = function (event) {
          var data = event && event.data || {};
          if (!data || (data.type !== "HELLO" && data.type !== "CLAIM") || data.instance === instanceId) return;
          if (data.type === "HELLO") { channel.postMessage({type:"CLAIM", instance:instanceId}); return; }
          if (String(data.instance) < String(instanceId)) {
            var rotateUrl = new URL(window.location.href);
            rotateUrl.searchParams.delete("ds_tab");
            rotateUrl.searchParams.set("ds_tab_source", id);
            rotateUrl.searchParams.set("ds_tab_new", "1");
            channel.close();
            window.location.replace(rotateUrl.pathname + rotateUrl.search + rotateUrl.hash);
          }
        };
        channel.postMessage({type:"HELLO", instance:instanceId});
      } catch (_) { channel = null; }
    }
    if (forceNewTab) {
      // The server has already selected this fresh ID for the new tab and
      // uses it to choose the matching cookie. Adopt that exact ID.
      id = /^[A-Za-z0-9_-]{16,64}$/.test(urlTabId) ? urlTabId : newTabId();
      sessionStorage.setItem(KEY, id);
      currentUrl.searchParams.delete("ds_tab_new");
      currentUrl.searchParams.delete("ds_tab_source");
      currentUrl.searchParams.set("ds_tab", id);
      window.history.replaceState(null, "", currentUrl.pathname + currentUrl.search + currentUrl.hash);
      urlTabId = id;
    }

    var navigationType = "navigate";
    try {
      var nav = performance.getEntriesByType("navigation")[0];
      if (nav && nav.type) navigationType = nav.type;
    } catch (_) {}

    var internalNavigation = sessionStorage.getItem(NAV_KEY) === "1";
    sessionStorage.removeItem(NAV_KEY);

    // Keep the tab identity stable across server redirects and normal
    // navigation. Rotating the ID merely because a URL contains ds_tab can
    // silently create a brand-new empty session after POST/redirect flows
    // (MarkSheet, Marks Corrections, PDF/print, etc.).
    //
    // A duplicated tab may carry the same sessionStorage value, but preserving
    // the current tab ID is safer than destroying an authenticated session.
    // The server still keeps each explicitly established ds_tab cookie isolated.
    if (!id) {
      id = newTabId();
      sessionStorage.setItem(KEY, id);
    }

    function markInternalNavigation() {
      try { sessionStorage.setItem(NAV_KEY, "1"); } catch (_) {}
    }

    function addTab(value) {
      try {
        var u = new URL(value, window.location.origin);
        if (u.origin !== window.location.origin) return value;
        // Always bind same-tab navigation to this page's active session ID.
        // A valid-looking ds_tab can still be stale (for example, when a filter
        // popup retains an old form action). Preserving it selects another
        // tab's cookie and can make the current user appear signed out.
        u.searchParams.set("ds_tab", id);
        return u.pathname + (u.search ? u.search : "") + (u.hash ? u.hash : "");
      } catch (_) {
        return value;
      }
    }

    // The URL and sessionStorage must always refer to the same tab session.
    // This is especially important after a redirect or when a page was opened
    // in a new tab: a stale ds_tab in the URL must never cause this tab to use
    // another tab's authenticated cookie.
    if (urlTabId !== id) {
      var sharedTab = currentUrl.searchParams.get("ds_tab_shared") === "1";
      if (sharedTab && urlTabId) {
        // Print/preview windows intentionally reuse the authenticated opener
        // tab session. Normal new tabs still receive their own isolated ID.
        id = urlTabId;
        sessionStorage.setItem(KEY, id);
        currentUrl.searchParams.delete("ds_tab_shared");
        currentUrl.searchParams.set("ds_tab", id);
        markInternalNavigation();
        window.location.replace(currentUrl.pathname + currentUrl.search + currentUrl.hash);
        return;
      }
      currentUrl.searchParams.delete("ds_tab");
      if (urlTabId && /^[A-Za-z0-9_-]{16,64}$/.test(urlTabId)) currentUrl.searchParams.set("ds_tab_source", urlTabId);
      currentUrl.searchParams.set("ds_tab_new", "1");
      markInternalNavigation();
      window.location.replace(currentUrl.pathname + currentUrl.search + currentUrl.hash);
      return;
    }

    document.addEventListener("click", function (event) {
      var link = event.target && event.target.closest ? event.target.closest("a[href]") : null;
      if (!link) return;
      if (event.defaultPrevented || event.button !== 0 || event.metaKey || event.ctrlKey || event.shiftKey || event.altKey) return;
      var href = link.getAttribute("href");
      if (!href || href[0] === "#" || /^(mailto|tel|javascript):/i.test(href)) return;
      if (/^https?:/i.test(href) && !href.startsWith(window.location.origin)) return;
      var targetBlank = link.target === "_blank";
      var destination = addTab(href);
      if (targetBlank) {
        try {
          var newTabUrl = new URL(destination, window.location.origin);
          // Only explicitly shared print/preview windows reuse this tab's
          // authenticated session. Ordinary new tabs must get a fresh ID,
          // even when the browser clones the opener's sessionStorage.
          if (newTabUrl.searchParams.get("ds_tab_shared") !== "1") {
            newTabUrl.searchParams.set("ds_tab_source", id);
            newTabUrl.searchParams.delete("ds_tab");
            newTabUrl.searchParams.set("ds_tab_new", "1");
            destination = newTabUrl.pathname + newTabUrl.search + newTabUrl.hash;
          }
        } catch (_) {}
      }
      link.setAttribute("href", destination);
      if (!targetBlank) markInternalNavigation();
    }, true);

    document.addEventListener("submit", function (event) {
      var form = event.target;
      if (!form || !form.action) return;
      var hidden = form.querySelector('input[name="ds_tab"]');
      if (!hidden) {
        hidden = document.createElement("input");
        hidden.type = "hidden";
        hidden.name = "ds_tab";
        form.appendChild(hidden);
      }
      hidden.value = id;
      form.action = addTab(form.action);
      markInternalNavigation();
    }, true);


    // One navigation controller owns filter history across every authenticated portal.
    // A filtered display is one step after its unfiltered page; changing filters
    // replaces that display. Ordinary tabs, views and record selectors are not filters.
    (function () {
      if (window.__daviTwoStepNavigation) return;
      window.__daviTwoStepNavigation = true;
      var TAB = "ds_tab";
      var roots = [
        "/app/academics/marks-corrections", "/app/academics/allocations",
        "/app/academics/assessments", "/app/academics/analysis", "/app/academics",
        "/app/admissions", "/app/enrolment", "/app/students", "/app/staff",
        "/app/classes", "/app/subjects", "/app/exams", "/app/report-cards",
        "/app/report-card-settings", "/app/attendance", "/app/finance",
        "/app/accounting", "/app/announcements", "/app/users", "/app/roles",
        "/app/school-settings", "/app/audit", "/app/teacher-performance",
        "/app/class-monitoring", "/app/class-teacher", "/app/parent-services",
        "/app/library", "/app/transport", "/app/inventory", "/app/health", "/app/welfare",
        "/app/facilities", "/app/hr", "/app/timetable", "/app/parent",
        "/app/portals", "/app/account", "/app/teacher", "/app",
        "/super/portal-management", "/super/global-control/dashboard", "/super",
        "/schools/manage", "/schools", "/account/change-password", "/account",
        "/school", "/portal", "/teacher", "/student", "/parent", "/dashboard"
      ];
      var excluded = /^(ds_tab|tab|view|view_type|section|profile|mode|layout|panel|return_to|next|redirect|ticket|preview|print|download|export|page|page_size|per_page)$/i;
      var filterNames = /^(q|search|search_text|search_term|query|keyword|status|gender|class|class_id|class_name|stream|stream_id|stream_name|subject|subject_id|subject_name|teacher|teacher_id|teacher_name|student|student_id|student_name|admission_no|admission_number|id|record_id|item_id|entry_id|edit_id|detail_id|selected_id|selected_class|selected_stream|selected_subject|selected_teacher|selected_exam|selected_term|selected_year|exam|exam_id|exam_type|term|term_id|year|year_id|academic_year|academic_year_id|from|to|from_date|to_date|start_date|end_date|date|month|from_month|to_month|category|type|grade|grade_id|level|department|designation|role|allocation|allocation_id|route_id|house|boarding_status|load|tracker_load|payment_status|fee_type|invoice_status|sort|sort_by|direction)$/i;
      function cleanPath(path) {
        return String(path || "/").replace(/[/]+$/, "") || "/";
      }
      function workspace(path) {
        path = cleanPath(path);
        var aliases = [
          ["/app/admission-number-settings", "/app/admissions"],
          ["/app/admission-letters", "/app/admissions"],
          ["/app/admission-reports", "/app/admissions"],
          ["/app/parent-links", "/app/parent-services"],
          ["/app/parent-messages", "/app/parent-services"],
          ["/app/student-attendance-report", "/app/attendance"]
        ];
        for (var i = 0; i < aliases.length; i++) {
          if (path === aliases[i][0] || path.indexOf(aliases[i][0] + "/") === 0) return aliases[i][1];
        }
        var best = "/";
        roots.forEach(function (root) {
          if (path === root || path.indexOf(root + "/") === 0) {
            if (root.length > best.length) best = root;
          }
        });
        return best;
      }
      function isSystemPath(path) {
        path = cleanPath(path);
        return roots.some(function (root) {
          return path === root || path.indexOf(root + "/") === 0;
        }) || /^\\/(super|schools|portal|teacher|student|parent|dashboard|account)(\\/|$)/.test(path);
      }
      function hasFilter(url) {
        var found = false;
        url.searchParams.forEach(function (value, key) {
          if (!excluded.test(key) && filterNames.test(key) && String(value || "").trim() !== "") found = true;
        });
        return found;
      }
      function defaultUrl(url) {
        var copy = new URL(url.href);
        Array.from(copy.searchParams.keys()).forEach(function (key) {
          if ((!excluded.test(key) && filterNames.test(key)) || key.toLowerCase() === "page") copy.searchParams.delete(key);
        });
        return copy;
      }
      function stateFor(url, step) {
        return {
          daviHistoryStep: step,
          daviWorkspace: workspace(url.pathname),
          daviTwoStep: true
        };
      }
      function currentState() {
        return history.state && typeof history.state === "object" ? history.state : {};
      }
      window.__daviWorkspaceForPath = workspace;
      function isManagedPage(path) {
        return isSystemPath(path) && workspace(path) !== "/";
      }
      function initialize() {
        if (!isManagedPage(location.pathname)) return;
        var current = new URL(location.href);
        var state = currentState();
        if (hasFilter(current)) {
          if (state.daviTwoStep && state.daviHistoryStep === "filtered") return;
          var base = defaultUrl(current);
          history.replaceState(stateFor(base, "workspace"), "", base.href);
          history.pushState(stateFor(current, "filtered"), "", current.href);
          return;
        }
        if (!state.daviTwoStep || state.daviHistoryStep !== "workspace" ||
            state.daviWorkspace !== workspace(current.pathname)) {
          history.replaceState(stateFor(current, "workspace"), "", current.href);
        }
      }
      function navigateFilter(url) {
        if (url.origin !== location.origin || url.pathname !== location.pathname ||
            !isManagedPage(url.pathname) || !hasFilter(url)) return false;
        // Filter navigation is a same-tab page transition. Always bind it to
        // the active sessionStorage identity, rather than trusting a hidden
        // ds_tab value or an old URL retained by a cached filter dialog.
        url.searchParams.set(TAB, id);
        var state = currentState();
        var step = state.daviTwoStep && state.daviHistoryStep === "filtered" ? "filtered" : "workspace";
        var destination = url.href;
        if (step === "filtered") {
          history.replaceState(stateFor(url, "filtered"), "", destination);
        } else {
          history.pushState(stateFor(url, "filtered"), "", destination);
        }
        if (typeof window.__daviDashboardLoadPage === "function") {
          window.__daviDashboardLoadPage(destination, false);
        } else {
          location.assign(destination);
        }
        return true;
      }
      window.__daviNavigateFilter = function (value) {
        try { return navigateFilter(new URL(value, location.href)); } catch (_) { return false; }
      };
      function formUrl(form) {
        var action = form.getAttribute("action") || location.href;
        var url = new URL(action, location.href);
        var seen = new Set();
        new FormData(form).forEach(function (value, key) {
          if (typeof value !== "string") return;
          if (!seen.has(key)) {
            url.searchParams.delete(key);
            seen.add(key);
          }
          url.searchParams.append(key, value);
        });
        return url;
      }
      document.addEventListener("submit", function (event) {
        var form = event.target;
        if (!form || form.hasAttribute("data-native-get") ||
            form.hasAttribute("data-no-history-filter")) return;
        var method = String(form.method || "get").toLowerCase();
        if (method === "get") {
          try {
            var url = formUrl(form);
            if (url.origin === location.origin && url.pathname === location.pathname &&
                hasFilter(url) && navigateFilter(url)) event.preventDefault();
          } catch (_) {}
          return;
        }
        if (method !== "post" || !form.matches(".marks-filter-form")) return;
        try {
          var action = new URL(form.getAttribute("action") || location.href, location.href);
          if (action.origin !== location.origin || !isManagedPage(action.pathname)) return;
          // Never trust a cached form action's ds_tab value. Bind both the
          // request URL and submitted form data to this live browser tab.
          action.searchParams.set(TAB, id);
          var tabField = form.querySelector('input[name="ds_tab"]');
          if (!tabField) {
            tabField = document.createElement("input");
            tabField.type = "hidden";
            tabField.name = TAB;
            form.appendChild(tabField);
          }
          tabField.value = id;
          event.preventDefault();
          var data = new FormData(form);
          // Verify the exact tab session before issuing a state-changing
          // filter request. An unauthenticated response must not be followed
          // by a POST that can replace a valid tab cookie with an empty one.
          var keepalive = new URL("/app/session-keepalive", location.origin);
          keepalive.searchParams.set(TAB, id);
          fetch(keepalive.pathname + keepalive.search, {
            method: "GET", credentials: "same-origin", cache: "no-store"
          }).then(function (sessionResponse) {
            if (!sessionResponse.ok) {
              throw new Error("Your dashboard session could not be verified. Reload the dashboard and sign in again.");
            }
            return fetch(action.href, {
              method: "POST", body: data, credentials: "same-origin",
              redirect: "follow", cache: "no-store"
            });
          }).then(function (response) {
            var finalUrl = new URL(response.url || action.href, location.href);
            if (finalUrl.origin !== location.origin) throw new Error("Unexpected filter destination");
            // fetch follows redirects. A login page commonly returns 200, so
            // response.ok alone is not evidence that the filter succeeded.
            var finalPath = finalUrl.pathname.toLowerCase();
            while (finalPath.length > 1 && finalPath.charAt(finalPath.length - 1) === "/") {
              finalPath = finalPath.slice(0, -1);
            }
            if (finalPath === "/login" || finalPath.indexOf("/login/") === 0 ||
                finalPath === "/sign-in" || finalPath.indexOf("/sign-in/") === 0 ||
                (response.redirected && finalPath === "/")) {
              throw new Error("The filter request was redirected to sign-in. Your filter was not applied; reload the dashboard and try again.");
            }
            if (!response.ok) throw new Error("Filter request failed (HTTP " + response.status + ")");
            var state = currentState();
            var step = state.daviTwoStep && state.daviHistoryStep === "filtered" ? "filtered" : "workspace";
            if (step === "filtered") history.replaceState(stateFor(finalUrl, "filtered"), "", finalUrl.href);
            else history.pushState(stateFor(finalUrl, "filtered"), "", finalUrl.href);
            if (typeof window.__daviDashboardLoadPage === "function") {
              window.__daviDashboardLoadPage(finalUrl.href, false);
            } else {
              location.assign(finalUrl.href);
            }
          }).catch(function (error) {
            // Do not retry a rejected/redirected request with form.submit():
            // that would repeat the same unauthenticated POST and may overwrite
            // the active tab's signed session cookie.
            window.alert(error && error.message ? error.message : "The filter could not be applied. Please try again.");
          });
        } catch (_) { form.submit(); }
      }, true);
      document.addEventListener("click", function (event) {
        var link = event.target && event.target.closest ? event.target.closest("a[href]") : null;
        if (!link || event.defaultPrevented || link.target === "_blank" ||
            link.hasAttribute("download") || link.hasAttribute("data-native-get") ||
            link.hasAttribute("data-no-history-filter") || event.button !== 0 ||
            event.metaKey || event.ctrlKey || event.shiftKey || event.altKey) return;
        try {
          var url = new URL(link.href, location.href);
          if (url.pathname === location.pathname && url.search &&
              navigateFilter(url)) event.preventDefault();
          else if (url.origin === location.origin && url.pathname === location.pathname &&
                   url.searchParams.has("page") && isManagedPage(url.pathname)) {
            event.preventDefault();
            history.replaceState(stateFor(url, "workspace"), "", url.href);
            location.assign(url.href);
          }
          else if (link.matches("a.marksheet-page-nav") &&
                   url.origin === location.origin && isManagedPage(url.pathname)) {
            event.preventDefault();
            history.replaceState(stateFor(url, "workspace"), "", url.href);
            location.assign(url.href);
          }
        } catch (_) {}
      }, true);
      // A browser back/forward traversal may restore the previous portal
      // document from the back-forward cache. Keep that restored document
      // visible immediately instead of forcing a second network/database
      // round-trip. Same-document history changes still use the renderer or
      // the normal fallback below.
      window.__daviRestoredFromBFCache = false;
      window.addEventListener("popstate", function () {
        if (window.__daviRestoredFromBFCache) {
          window.__daviRestoredFromBFCache = false;
          return;
        }
        if (typeof window.__daviAjaxPopstateHandler === "function") {
          window.__daviAjaxPopstateHandler();
        } else {
          location.reload();
        }
      });
      window.addEventListener("pageshow", function (event) {
        if (event.persisted && isManagedPage(location.pathname)) {
          window.__daviRestoredFromBFCache = true;
        }
      });
      initialize();
    })();

    // Keep an open authenticated tab alive independently of clicks on its
    // dashboard tiles. The server idle timer is based on the tab session, so
    // a page that remains open must periodically refresh that session even
    // when the user is reading the page and has not navigated for a while.
    // This does not share sessions between tabs; each tab keeps its own
    // ds_tab cookie/session.
    var keepAliveTimer = null;
    function keepTabSessionAlive() {
      try {
        var u = new URL("/app/session-keepalive", window.location.origin);
        u.searchParams.set("ds_tab", id);
        fetch(u.pathname + u.search, {
          method: "GET",
          credentials: "same-origin",
          cache: "no-store",
          headers: {"X-DaviSchool-Keepalive": "1", "X-DaviSchool-Tab": id}
        }).catch(function () {});
      } catch (_) {}
    }
    // Refresh well before the 15-minute inactivity window so a still-open
    // dashboard/tile never becomes a stale session merely because it was not
    // clicked during that period.
    keepAliveTimer = window.setInterval(keepTabSessionAlive, 4 * 60 * 1000);

    var originalFetch = window.fetch;
    if (originalFetch) {
      window.fetch = function (input, init) {
        try {
          if (typeof input === "string") input = addTab(input);
          else if (input && input.url) input = new Request(addTab(input.url), input);
        } catch (_) {}
        return originalFetch.call(this, input, init);
      };
    }

    var originalOpen = XMLHttpRequest.prototype.open;
    XMLHttpRequest.prototype.open = function (method, url) {
      try { url = addTab(url); } catch (_) {}
      return originalOpen.apply(this, arguments.length > 2 ? [method, url].concat([].slice.call(arguments, 2)) : [method, url]);
    };
  } catch (_) {}
})();
</script>"""

    async def __call__(self, scope, receive, send):
        # Serve the tab-session controller once as a cacheable JavaScript
        # resource. It is intentionally handled by this middleware so the
        # application does not need a separate route or session lookup.
        if scope.get("type") == "http" and scope.get("path") == "/app/tab-session.js":
            body = self._browser_script().encode("utf-8")
            await send({
                "type": "http.response.start",
                "status": 200,
                "headers": [
                    (b"content-type", b"application/javascript; charset=utf-8"),
                    (b"cache-control", b"no-store, no-cache, must-revalidate"),
                    (b"content-length", str(len(body)).encode("ascii")),
                ],
            })
            await send({"type": "http.response.body", "body": body})
            return

        if scope.get("type") not in ("http", "websocket"):
            await self.app(scope, receive, send)
            return

        # Form handlers in older deployed templates may carry ds_tab only as a
        # hidden URL-encoded form field, not in the action query or Referer.
        # Resolve that field before choosing the per-tab session cookie, while
        # replaying the exact ASGI body messages so FastAPI can parse the form
        # normally afterward.
        tab_id = self._tab_id(scope)
        initial_query = parse_qs(
            scope.get("query_string", b"").decode("utf-8", "ignore"),
            keep_blank_values=True,
        )
        new_tab_marker = initial_query.get("ds_tab_new", [""])[0] == "1"
        existing_query_tab = initial_query.get(_TAB_PARAM, [""])[0]
        force_new_tab = new_tab_marker and not _TAB_RE.fullmatch(existing_query_tab or "")
        if force_new_tab:
            # A new/duplicated tab receives its own cookie namespace. If the
            # browser supplies a source tab ID, clone its signed login session
            # into the new cookie so both tabs begin independently.
            tab_id = secrets.token_urlsafe(24)
            initial_query[_TAB_PARAM] = [tab_id]
            scope["query_string"] = urlencode(initial_query, doseq=True).encode("utf-8")
        replay_messages = []
        captured_form_body = b""
        query_has_tab = bool(
            parse_qs(
                scope.get("query_string", b"").decode("utf-8", "ignore"),
                keep_blank_values=True,
            ).get(_TAB_PARAM, [""])[0]
        )
        if (
            scope.get("type") == "http"
            and scope.get("method", "GET").upper() == "POST"
            and any(
                name.lower() == b"content-type"
                and value.lower().split(b";", 1)[0].strip() == b"application/x-www-form-urlencoded"
                for name, value in scope.get("headers", [])
            )
        ):
            body_parts = []
            body_size = 0
            while True:
                message = await receive()
                replay_messages.append(message)
                if message.get("type") == "http.request":
                    part = message.get("body", b"")
                    body_size += len(part)
                    if body_size <= 1024 * 1024:
                        body_parts.append(part)
                    if not message.get("more_body", False):
                        break
                elif message.get("type") == "http.disconnect":
                    break
            if body_size <= 1024 * 1024:
                captured_form_body = b"".join(body_parts)
                form_values = parse_qs(
                    captured_form_body.decode("utf-8", "ignore"),
                    keep_blank_values=True,
                )
                candidates = form_values.get(_TAB_PARAM, [])
                candidate = candidates[0] if candidates else ""
                # A form's hidden ds_tab is written by the active page
                # controller at submit time. Prefer it over a possibly stale
                # Referer-derived ID; an explicit query-string ID remains
                # authoritative because it is part of the submitted action.
                if _TAB_RE.fullmatch(candidate or "") and not query_has_tab:
                    tab_id = candidate

        if replay_messages:
            replay_index = 0
            original_receive = receive

            async def replay_receive():
                nonlocal replay_index
                if replay_index < len(replay_messages):
                    message = replay_messages[replay_index]
                    replay_index += 1
                    return message
                return await original_receive()

            receive = replay_receive

        # A generator form from an older cached page can reach this middleware
        # without ds_tab in its action, hidden fields, or Referer. Never guess
        # between multiple authenticated tab cookies. Instead, ask the browser
        # to replay this exact form body using its own sessionStorage tab ID.
        # The retried request carries an explicit ds_tab and therefore selects
        # only that tab's signed session cookie.
        generator_post = (
            scope.get("type") == "http"
            and scope.get("method", "GET").upper() == "POST"
            and scope.get("path") == "/app/timetable/automatic"
        )
        if generator_post and not tab_id and captured_form_body:
            # An empty/malformed hidden ds_tab field is no more useful than a
            # missing field. Recover whenever the middleware cannot resolve a
            # valid tab identity, regardless of whether the parameter name is
            # present in the submitted body.
            encoded_body = base64.b64encode(captured_form_body).decode("ascii")
            body_json = json.dumps(encoded_body)
            retry_html = (
                    "<!doctype html><html><head><meta name='viewport' content='width=device-width,initial-scale=1'>"
                    "<title>Restoring timetable session</title></head><body style='font:15px Arial;padding:24px;color:#173d2b'>"
                    "<p id='status'>Restoring your secure timetable session…</p><script>"
                    "(async function(){try{" 
                    "var id=sessionStorage.getItem('davischool_tab_id')||'';"
                    "if(!/^[A-Za-z0-9_-]{16,64}$/.test(id)){throw new Error('This browser tab has no active signed-in session ID. Return to the dashboard and reopen the generator.');}"
                    "var u=new URL(location.href);u.searchParams.set('ds_tab',id);"
                    "var raw=atob(" + body_json + ");"
                    "var r=await fetch(u.pathname+u.search,{method:'POST',credentials:'same-origin',redirect:'follow',"
                    "headers:{'Content-Type':'application/x-www-form-urlencoded;charset=UTF-8'},body:raw});"
                    "if(r.redirected&&r.url){location.replace(r.url);return;}"
                    "if(r.ok){location.reload();return;}"
                    "throw new Error('The server returned HTTP '+r.status);"
                    "}catch(e){document.getElementById('status').textContent=e.message||'Could not restore the timetable session.';}})();"
                    "</script></body></html>"
            ).encode("utf-8")
            await send({
                "type": "http.response.start",
                "status": 200,
                "headers": [
                    (b"content-type", b"text/html; charset=utf-8"),
                    (b"cache-control", b"no-store"),
                    (b"content-length", str(len(retry_html)).encode("ascii")),
                ],
            })
            await send({"type": "http.response.body", "body": retry_html})
            return

        # Read the browser's shared cookie header only to select the cookie
        # already named by this request's tab ID; never infer a tab from it.
        cookie_header = next(
            (value.decode("latin-1", "ignore") for name, value in scope.get("headers", []) if name.lower() == b"cookie"),
            "",
        )

        def cookie_has_authenticated_session(value):
            if not value:
                return False
            try:
                signed = TimestampSigner(str(self.secret_key)).unsign(
                    value.encode("utf-8"), max_age=self.max_age
                )
                payload = json.loads(base64.b64decode(signed).decode("utf-8"))
                return bool(payload.get("email"))
            except (BadSignature, ValueError, TypeError, UnicodeDecodeError, json.JSONDecodeError):
                return False

        # Never infer a request's tab identity from the cookies present in the
        # browser. Cookies are shared by every tab on this origin, so even a
        # single authenticated tab cookie may belong to a different account
        # than the tab making this request. Missing/stale tab IDs must fail
        # closed rather than silently adopting another tab's identity.

        scope["davischool_tab_id"] = tab_id

        session_cookie = self._cookie_name(tab_id) if tab_id else "session"
        is_student_save = (
            scope.get("type") == "http"
            and scope.get("method", "GET").upper() == "POST"
            and scope.get("path") == "/app/students/add"
        )
        cookie_pairs = [
            (part.strip().split("=", 1)[0], part.strip().split("=", 1)[1])
            for part in cookie_header.split(";")
            if "=" in part
        ]
        if force_new_tab:
            source_tab_id = initial_query.get("ds_tab_source", [""])[0]
            if _TAB_RE.fullmatch(source_tab_id or ""):
                source_cookie_name = self._cookie_name(source_tab_id)
                source_cookie_value = next((value for name, value in cookie_pairs if name == source_cookie_name), None)
                if cookie_has_authenticated_session(source_cookie_value):
                    cookie_pairs = [(name, value) for name, value in cookie_pairs if name != session_cookie]
                    cookie_pairs.append((session_cookie, source_cookie_value))
                    rewritten_cookie = "; ".join(name + "=" + value for name, value in cookie_pairs).encode("latin-1", "ignore")
                    scope["headers"] = [(name, rewritten_cookie if name.lower() == b"cookie" else value) for name, value in scope.get("headers", [])]
                    cookie_header = rewritten_cookie.decode("latin-1", "ignore")
        # Repair top-level dashboard navigation before selecting a session cookie.
        if (
            not tab_id
            and scope.get("type") == "http"
            and scope.get("method", "GET").upper() in ("GET", "HEAD")
            and scope.get("path", "").startswith("/app/")
            and scope.get("path") != "/app/tab-session.js"
        ):
            request_headers = {k.lower(): v for k, v in scope.get("headers", [])}
            accepts_html = b"text/html" in request_headers.get(b"accept", b"").lower()
            is_navigation = request_headers.get(b"sec-fetch-mode", b"").lower() == b"navigate"
            if accepts_html or is_navigation:
                recovery = (
                    "<!doctype html><html><head><meta name='viewport' content='width=device-width,initial-scale=1'>"                    "<meta name='robots' content='noindex,nofollow'><title></title></head><body style='margin:0'>"                    "<script>(function(){try{var id=sessionStorage.getItem('davischool_tab_id')||'';"                    "if(!/^[A-Za-z0-9_-]{16,64}$/.test(id)){location.replace('/');return;}"                    "var u=new URL(location.href);u.searchParams.set('ds_tab',id);location.replace(u.pathname+u.search+u.hash);}catch(e){location.replace('/');}})();"                    "</script></body></html>"
                ).encode("utf-8")
                await send({
                    "type": "http.response.start",
                    "status": 200,
                    "headers": [(b"content-type", b"text/html; charset=utf-8"), (b"cache-control", b"no-store"), (b"content-length", str(len(recovery)).encode("ascii"))],
                })
                await send({"type": "http.response.body", "body": recovery})
                return
        # If navigation lost ds_tab, recover only when the browser has exactly
        # one authenticated tab session. With multiple authenticated sessions
        # we deliberately fail closed to preserve account isolation.
        if not tab_id and not force_new_tab:
            authenticated_tabs = [
                name[len("davischool_session_"): ]
                for name, value in cookie_pairs
                if name.startswith("davischool_session_")
                and _TAB_RE.fullmatch(name[len("davischool_session_"):])
                and cookie_has_authenticated_session(value)
            ]
            if len(authenticated_tabs) == 1:
                tab_id = authenticated_tabs[0]
                session_cookie = self._cookie_name(tab_id)
                scope["davischool_tab_id"] = tab_id
                # Make the recovered identity explicit for downstream redirects
                # and page navigation, not just for this cookie lookup.
                recovered_query = parse_qs(
                    scope.get("query_string", b"").decode("utf-8", "ignore"),
                    keep_blank_values=True,
                )
                recovered_query[_TAB_PARAM] = [tab_id]
                scope["query_string"] = urlencode(recovered_query, doseq=True).encode("utf-8")

        selected_cookie_value = next((value for name, value in cookie_pairs if name == session_cookie), None)
        legacy_value = next((value for name, value in cookie_pairs if name == "session"), None)
        selected_cookie_present = selected_cookie_value is not None

        migrated_legacy_session = False
        # A tab cookie may already exist but contain an empty session created
        # during an earlier anonymous page load. In that case, the old
        # authenticated "session" cookie must still be copied into this tab.
        # Only do this when the selected tab cookie is not authenticated, so
        # an already-authenticated, tab-isolated session is never overwritten.
        should_migrate_legacy = bool(
            tab_id
            and legacy_value
            and cookie_has_authenticated_session(legacy_value)
            and not cookie_has_authenticated_session(selected_cookie_value)
        )
        if should_migrate_legacy:
            preserved = [
                part.strip()
                for part in cookie_header.split(";")
                if "=" in part and part.strip().split("=", 1)[0] not in {"session", session_cookie}
            ]
            preserved.append(session_cookie + "=" + legacy_value)
            rewritten_cookie = "; ".join(preserved).encode("latin-1", "ignore")
            scope["headers"] = [
                (name, rewritten_cookie if name.lower() == b"cookie" else value)
                for name, value in scope.get("headers", [])
            ]
            selected_cookie_present = True
            migrated_legacy_session = True
        if scope.get("type") == "http" and (
            scope.get("path", "").startswith("/app/timetable/builder")
            or scope.get("path") in ("/app/timetable/automatic", "/app/session-keepalive")
        ):
            authenticated_tab_count = sum(
                1 for name, value in cookie_pairs
                if name.startswith("davischool_session_") and cookie_has_authenticated_session(value)
            )
            print(
                "DAVISCHOOL_TAB_AUTH_DIAG "
                f"method={scope.get('method', 'GET')} "
                f"tab_present={bool(tab_id)} "
                f"selected_cookie_present={selected_cookie_present} "
                f"selected_authenticated={cookie_has_authenticated_session(selected_cookie_value)} "
                f"legacy_present={bool(legacy_value)} "
                f"legacy_authenticated={cookie_has_authenticated_session(legacy_value)} "
                f"authenticated_tab_cookie_count={authenticated_tab_count} "
                f"query_has_tab={query_has_tab} "
                f"method_has_form_tab={bool(replay_messages)}",
                flush=True,
            )

        if is_student_save:
            query = scope.get("query_string", b"").decode("utf-8", "ignore")
            referer = next(
                (value.decode("utf-8", "ignore") for name, value in scope.get("headers", []) if name.lower() == b"referer"),
                "",
            )
            print(
                "DAVISCHOOL_STUDENT_SAVE_SESSION_DIAG "
                f"tab_id_present={bool(tab_id)} "
                f"query_has_tab={_TAB_PARAM + '=' in query} "
                f"referer_has_tab={_TAB_PARAM + '=' in referer} "
                f"selected_cookie_present={selected_cookie_present}",
                flush=True,
            )

        async def preview_guard(scope, receive, send):
            session = scope.get("session", {})
            method = str(scope.get("method", "GET")).upper()
            if scope.get("type") == "http" and method in ("POST", "PUT", "PATCH", "DELETE") and session.get("is_portal_preview"):
                body = (
                    "<!doctype html><html><body style='font-family:Arial;padding:28px;background:#f1f8f1;color:#203126'>"
                    "<h2>Preview mode is read-only</h2><p>Data changes are disabled in the Super Admin portal preview.</p>"
                    "<a href='/super/portal-management/exit'>Return to Portal Management</a></body></html>"
                ).encode("utf-8")
                await send({
                    "type": "http.response.start",
                    "status": 403,
                    "headers": [
                        (b"content-type", b"text/html; charset=utf-8"),
                        (b"cache-control", b"no-store"),
                        (b"content-length", str(len(body)).encode("ascii")),
                    ],
                })
                await send({"type": "http.response.body", "body": body})
                return
            await self.app(scope, receive, send)

        async def keepalive_guard(scope, receive, send):
            # Handle keep-alive at the tab-session boundary, after the
            # selected per-tab cookie has been decoded by SessionMiddleware.
            # This avoids routing the heartbeat through unrelated UI/auth
            # handlers that may inspect the legacy session cookie.
            if (
                scope.get("type") == "http"
                and scope.get("path") == "/app/session-keepalive"
                and scope.get("method", "GET").upper() == "GET"
            ):
                session = scope.get("session", {})
                authenticated = bool(session.get("email"))
                if authenticated:
                    import time
                    session["_last_activity"] = time.time()
                body = b'{"ok":true}' if authenticated else b'{"ok":false,"detail":"Not authenticated"}'
                await send({
                    "type": "http.response.start",
                    "status": 200 if authenticated else 401,
                    "headers": [
                        (b"content-type", b"application/json; charset=utf-8"),
                        (b"cache-control", b"no-store"),
                        (b"content-length", str(len(body)).encode("ascii")),
                    ],
                })
                await send({"type": "http.response.body", "body": body})
                return
            await preview_guard(scope, receive, send)

        session_app = SessionMiddleware(
            keepalive_guard,
            secret_key=self.secret_key,
            session_cookie=session_cookie,
            max_age=self.max_age,
            path="/",
            same_site=self.same_site,
            https_only=self.https_only,
        )

        async def send_wrapper(message):
            if message["type"] != "http.response.start":
                await send(message)
                return

            headers = MutableHeaders(scope=message)
            location = headers.get("location")
            if tab_id and location:
                headers["location"] = self._with_tab(location, tab_id)

            content_type = (headers.get("content-type") or "").lower()
            if tab_id and "text/html" in content_type:
                content_length = headers.get("content-length")
                if content_length is None:
                    # SessionMiddleware sends the response headers before the
                    # body. HTML injection is therefore handled below only for
                    # chunked/unknown-length responses.
                    pass

            await send(message)

        # When a tab id is present, preserve it on redirects. The browser-side
        # script is injected by wrapping response body messages separately.
        body_chunks = []
        html_response = {"value": False}

        async def capture_send(message):
            if message["type"] == "http.response.start":
                headers = MutableHeaders(scope=message)
                if is_student_save:
                    print(
                        "DAVISCHOOL_STUDENT_SAVE_RESPONSE_DIAG "
                        f"status={message.get('status')} "
                        f"redirect_to_home={urlsplit(headers.get('location') or '').path == '/'}",
                        flush=True,
                    )
                content_type = (headers.get("content-type") or "").lower()
                html_response["value"] = "text/html" in content_type
                if migrated_legacy_session:
                    deletion = "session=; Max-Age=0; Path=/; SameSite=lax"
                    if self.https_only:
                        deletion += "; Secure"
                    headers.append("set-cookie", deletion)
                location = headers.get("location")
                if tab_id and location:
                    location = self._with_tab(location, tab_id)
                    if new_tab_marker and location.startswith("/") and not location.startswith("//"):
                        parts = urlsplit(location)
                        params = parse_qs(parts.query, keep_blank_values=True)
                        params["ds_tab_new"] = ["1"]
                        location = urlunsplit(("", "", parts.path, urlencode(params, doseq=True), parts.fragment))
                    headers["location"] = location
                if html_response["value"]:
                    try:
                        del headers["content-length"]
                    except KeyError:
                        pass
                await send(message)
                return
            if message["type"] == "http.response.body" and html_response["value"]:
                body_chunks.append(message.get("body", b""))
                if not message.get("more_body", False):
                    body = b"".join(body_chunks)
                    # Show a persistent exit control while the Super Admin is
                    # previewing a portal. Preview requests are scoped to the demo
                    # tenant and mutation methods are rejected by preview_guard.
                    if scope.get("session", {}).get("is_portal_preview"):
                        banner = (
                            "<div style='position:sticky;top:0;z-index:99999;background:#123d27;color:#fff;"
                            "padding:9px 13px;display:flex;justify-content:space-between;align-items:center;"
                            "gap:10px;font:12px Arial;box-shadow:0 2px 8px #0002'>"
                            "<span><b>SUPER ADMIN PREVIEW</b> · Demonstration data only · Read-only</span>"
                            "<a href='/super/portal-management/exit' style='color:#fff;background:#287447;"
                            "padding:7px 10px;border-radius:7px;text-decoration:none;font-weight:800'>Return to Control Centre</a></div>"
                        ).encode("utf-8")
                        marker = b"</body>"
                        if marker in body.lower():
                            idx = body.lower().rfind(marker)
                            body = body[:idx] + banner + body[idx:]
                    # Load the tab-session controller as a cacheable external
                    # script instead of embedding the full controller into every
                    # HTML response. This keeps the same tab isolation/history/
                    # keepalive behavior while dramatically reducing response
                    # size and server-side HTML buffering work.
                    # Do not run tab-session bootstrap on the sign-in page.
                    # Login must first establish the ordinary signed session cookie;
                    # the first authenticated /app response then upgrades it to the
                    # tab-scoped cookie. This avoids a client-side tab-ID redirect
                    # racing the login form submission on mobile browsers.
                    if scope.get("path") not in ("/", "/login"):
                        script = b"<script src='/app/tab-session.js' defer></script>"
                        marker = b"</body>"
                        if marker in body.lower():
                            idx = body.lower().rfind(marker)
                            body = body[:idx] + script + body[idx:]
                        else:
                            body += script
                    await send({**message, "body": body, "more_body": False})
                return
            await send(message)

        await session_app(scope, receive, capture_send)
