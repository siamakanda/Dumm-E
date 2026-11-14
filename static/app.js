/* Dummy dashboard interactions — vanilla JS, no build step.
   - client-side filtering (search + status + KPI cards)
   - confirmation modal for switch writes
   - background job submission + live console drawer polling
*/
(function () {
  "use strict";

  var JOB_TIMEOUT = 300; // seconds; matches DUMMY_JOB_TIMEOUT default

  /* ------------------------------------------------------------------ */
  /* filtering                                                           */
  /* ------------------------------------------------------------------ */
  var q = document.getElementById("q");
  var st = document.getElementById("st");
  var car = document.getElementById("car");
  var count = document.getElementById("count");
  var noMatches = document.getElementById("noMatches");
  var kpis = Array.prototype.slice.call(document.querySelectorAll(".kpi[data-status]"));
  var rows = Array.prototype.slice.call(document.querySelectorAll("#files tbody tr[data-status]"));
  var PROBLEM = { failed: 1, validation_error: 1, needs_mapping: 1, needs_date: 1 };

  function currentStatus() {
    var active = kpis.filter(function (k) { return k.classList.contains("is-active"); })[0];
    if (active) return active.getAttribute("data-status");
    return st ? st.value : "";
  }

  function matchesStatus(row, status) {
    if (!status) return true;
    if (status === "__problems") return row.dataset.status in PROBLEM;
    return row.dataset.status === status;
  }

  function apply() {
    var text = (q && q.value || "").trim().toLowerCase();
    var status = currentStatus();
    var carrier = car ? car.value : "";
    var shown = 0;
    rows.forEach(function (row) {
      var okText = !text || (row.dataset.search || "").indexOf(text) !== -1;
      var okStatus = matchesStatus(row, status);
      var okCarrier = !carrier || row.dataset.carrier === carrier;
      var show = okText && okStatus && okCarrier;
      row.style.display = show ? "" : "none";
      if (show) shown++;
    });
    if (count) count.textContent = "Showing " + shown + " of " + rows.length + " decks";
    if (noMatches) noMatches.hidden = !(rows.length > 0 && shown === 0);
    kpis.forEach(function (k) {
      var s = k.getAttribute("data-status");
      k.classList.toggle("is-active", s === status);
    });
    saveFilters();
  }

  var LS_KEY = "dummy.filters";
  function saveFilters() {
    try {
      localStorage.setItem(LS_KEY, JSON.stringify({
        q: q ? q.value : "", st: st ? st.value : "", car: car ? car.value : ""
      }));
    } catch (e) { /* storage unavailable */ }
  }
  function restoreFilters() {
    try {
      var saved = JSON.parse(localStorage.getItem(LS_KEY) || "null");
      if (!saved) return;
      if (q && saved.q) q.value = saved.q;
      if (st && saved.st) st.value = saved.st;
      if (car && saved.car) car.value = saved.car;
    } catch (e) { /* ignore */ }
  }

  if (q) q.addEventListener("input", apply);
  if (car) car.addEventListener("change", apply);
  if (st) {
    st.addEventListener("change", function () {
      kpis.forEach(function (k) { k.classList.remove("is-active"); });
      apply();
    });
  }
  kpis.forEach(function (k) {
    k.addEventListener("click", function () {
      var s = k.getAttribute("data-status");
      // clicking the active card clears the filter
      var active = k.classList.contains("is-active");
      var next = active ? "" : s;
      if (st) st.value = next === "__problems" ? "" : next;
      kpis.forEach(function (o) { o.classList.remove("is-active"); });
      if (!active) k.classList.add("is-active");
      apply();
    });
  });
  restoreFilters();
  apply();

  /* keyboard: "/" focuses search, Escape clears it */
  document.addEventListener("keydown", function (e) {
    var tag = document.activeElement ? document.activeElement.tagName : "";
    if (e.key === "/" && tag !== "INPUT" && tag !== "TEXTAREA" && tag !== "SELECT") {
      if (q) { e.preventDefault(); q.focus(); }
    } else if (e.key === "Escape" && q && document.activeElement === q) {
      q.value = "";
      apply();
      q.blur();
    }
  });

  /* ------------------------------------------------------------------ */
  /* segmented view tabs                                                */
  /* ------------------------------------------------------------------ */
  (function () {
    var tabBtns = Array.prototype.slice.call(document.querySelectorAll(".tab-btn[data-tab]"));
    if (!tabBtns.length) return;

    var TAB_KEY = "dummy.active_tab";
    function setTab(tabId) {
      tabBtns.forEach(function (btn) {
        var match = btn.getAttribute("data-tab") === tabId;
        btn.classList.toggle("is-active", match);
        btn.setAttribute("aria-selected", match ? "true" : "false");
      });
      document.querySelectorAll(".tab-pane").forEach(function (pane) {
        pane.hidden = pane.id !== tabId;
      });
      try { localStorage.setItem(TAB_KEY, tabId); } catch (e) { /* ignore */ }
    }

    tabBtns.forEach(function (btn) {
      btn.addEventListener("click", function () {
        setTab(btn.getAttribute("data-tab"));
      });
    });

    var savedTab = "decks-view";
    try { savedTab = localStorage.getItem(TAB_KEY) || "decks-view"; } catch (e) {}
    if (document.getElementById(savedTab)) {
      setTab(savedTab);
    } else {
      setTab("decks-view");
    }
  })();

  /* ------------------------------------------------------------------ */
  /* light / dark theme toggle                                           */
  /* ------------------------------------------------------------------ */
  (function () {
    var btn = document.getElementById("themeToggle");
    if (!btn) return;
    function current() {
      return document.documentElement.getAttribute("data-theme") === "dark" ? "dark" : "light";
    }
    btn.setAttribute("aria-pressed", current() === "dark" ? "true" : "false");
    btn.addEventListener("click", function () {
      var next = current() === "dark" ? "light" : "dark";
      document.documentElement.setAttribute("data-theme", next);
      btn.setAttribute("aria-pressed", next === "dark" ? "true" : "false");
      try { localStorage.setItem("dummy.theme", next); } catch (e) { /* ignore */ }
    });
  })();

  /* ------------------------------------------------------------------ */
  /* auto-dismiss flashes                                                */
  /* ------------------------------------------------------------------ */
  document.querySelectorAll(".flash-success, .flash-info").forEach(function (el) {
    setTimeout(function () {
      el.style.transition = "opacity .3s ease";
      el.style.opacity = "0";
      setTimeout(function () { el.remove(); }, 300);
    }, 6000);
  });

  /* ------------------------------------------------------------------ */
  /* live console drawer                                                 */
  /* ------------------------------------------------------------------ */
  var drawer = document.getElementById("drawer");
  var scrim = document.getElementById("scrim");
  var dTitle = document.getElementById("ctitle");
  var dBody = document.getElementById("cbody");
  var dFoot = document.getElementById("cfoot");
  var dClose = document.getElementById("cclose");
  var dSpin = document.getElementById("cspin");
  var tBar = document.getElementById("tbar");
  var consoleToggle = document.getElementById("consoleToggle");

  var timer = null, jobId = null, shown = 0, done = false;

  function openDrawer(label) {
    if (!drawer) return;
    drawer.hidden = false;
    scrim.hidden = false;
    requestAnimationFrame(function () { drawer.classList.add("open"); });
    if (dTitle) dTitle.textContent = label || "Working\u2026";
    if (dBody) { dBody.textContent = ""; }
    shown = 0; done = false;
    if (dFoot) { dFoot.textContent = "Starting\u2026"; dFoot.className = "drawer-foot"; }
    if (dSpin) dSpin.style.display = "";
    if (dClose) dClose.hidden = true;
    if (tBar) {
      tBar.style.transitionDuration = "0s";
      tBar.style.width = "100%";
      requestAnimationFrame(function () {
        tBar.style.transitionDuration = JOB_TIMEOUT + "s";
        tBar.style.width = "0%";
      });
    }
    if (consoleToggle) consoleToggle.classList.add("is-live");
    document.body.style.overflow = "hidden";
  }

  function closeDrawer() {
    if (!drawer) return;
    drawer.classList.remove("open");
    scrim.hidden = true;
    document.body.style.overflow = "";
    setTimeout(function () { drawer.hidden = true; }, 220);
  }

  function stopPolling() { if (timer) { clearInterval(timer); timer = null; } }

  function finish(status, elapsed) {
    done = true;
    stopPolling();
    if (dSpin) dSpin.style.display = "none";
    if (dFoot) {
      var ok = status === "done";
      dFoot.textContent = (ok ? "Finished" : "Failed") +
        (elapsed != null ? " in " + elapsed + "s" : "");
      dFoot.className = "drawer-foot " + (ok ? "ok" : "err");
    }
    if (dClose) dClose.hidden = false;
    if (consoleToggle) consoleToggle.classList.remove("is-live");
    if (tBar) { tBar.style.transitionDuration = "0s"; tBar.style.width = "0%"; }
    if (dBody) {
      var tail = (status === "done")
        ? "\nJob complete. Refreshing the dashboard view…"
        : "\nJob finished with issues. Review the status column before retrying.";
      dBody.textContent += tail;
      dBody.scrollTop = dBody.scrollHeight;
    }
    setTimeout(function () { refreshDashboard(); }, 500);
  }

  function replacePanel(selector, html) {
    if (!html) return;
    var parser = new DOMParser();
    var doc = parser.parseFromString(html, "text/html");
    var next = doc.querySelector(selector);
    if (!next) return;
    var current = document.querySelector(selector);
    if (!current) return;
    current.replaceWith(next);
  }

  function refreshDashboard() {
    fetch(window.location.pathname, { headers: { "Accept": "text/html" } })
      .then(function (r) { return r.text(); })
      .then(function (html) {
        if (!html) return;
        replacePanel("#files", html);
        var kpiBox = document.querySelector(".kpis");
        var nextKpis = new DOMParser().parseFromString(html, "text/html").querySelector(".kpis");
        if (kpiBox && nextKpis) kpiBox.replaceWith(nextKpis);
        var flashBox = document.querySelector(".flashes");
        var nextFlashes = new DOMParser().parseFromString(html, "text/html").querySelector(".flashes");
        if (flashBox && nextFlashes) flashBox.replaceWith(nextFlashes);
        if (typeof apply === "function") apply();
      })
      .catch(function () { /* keep the page usable */ });
  }

  function poll() {
    if (jobId == null) return;
    fetch("/jobs/" + jobId, { headers: { "Accept": "application/json" } })
      .then(function (r) { return r.json(); })
      .then(function (j) {
        if (!j || typeof j.status !== "string") return;
        var lines = j.lines || [];
        if (lines.length > shown && dBody) {
          dBody.textContent = lines.join("\n");
          shown = lines.length;
          dBody.scrollTop = dBody.scrollHeight;
        }
        if (j.status === "running") {
          if (dFoot) dFoot.textContent = "Working\u2026" + (j.elapsed != null ? " " + j.elapsed + "s" : "");
        } else {
          finish(j.status, j.elapsed);
        }
      })
      .catch(function () { /* transient; keep polling */ });
  }

  if (dClose) dClose.addEventListener("click", function () { if (done) closeDrawer(); });
  if (scrim) scrim.addEventListener("click", function () { if (done) closeDrawer(); });
  if (consoleToggle) {
    consoleToggle.addEventListener("click", function () {
      if (!done && jobId != null) { openDrawer(dTitle ? dTitle.textContent : "Working\u2026"); poll(); }
      else if (drawer && !drawer.hidden) { closeDrawer(); }
      else { openDrawer("Console"); if (dBody) dBody.textContent = "No active job. Actions you run will stream here."; if (dFoot) dFoot.textContent = "Idle"; if (dSpin) dSpin.style.display = "none"; }
    });
  }

  var refreshButton = document.getElementById("refreshDashboardBtn");
  if (refreshButton) {
    refreshButton.addEventListener("click", function () { refreshDashboard(); });
  }

  /* ------------------------------------------------------------------ */
  /* confirmation modal                                                  */
  /* ------------------------------------------------------------------ */
  var modal = document.getElementById("modal");
  var mTitle = document.getElementById("m-title");
  var mMsg = document.getElementById("m-msg");
  var mDetail = document.getElementById("m-detail");
  var mOk = document.getElementById("m-ok");
  var mCancel = document.getElementById("m-cancel");
  var mIco = document.getElementById("m-ico");
  var pendingResolve = null;

  function askConfirm(opts) {
    return new Promise(function (resolve) {
      if (!modal) { resolve(window.confirm(opts.message)); return; }
      pendingResolve = resolve;
      mTitle.textContent = opts.title || "Confirm";
      mMsg.textContent = opts.message || "";
      if (mDetail) {
        mDetail.innerHTML = "";
        (opts.detail || []).forEach(function (pair) {
          var row = document.createElement("div");
          row.className = "row";
          var k = document.createElement("span"); k.textContent = pair[0];
          var v = document.createElement("b"); v.textContent = pair[1];
          row.appendChild(k); row.appendChild(v);
          mDetail.appendChild(row);
        });
        mDetail.style.display = (opts.detail && opts.detail.length) ? "flex" : "none";
      }
      if (mIco) {
        mIco.className = "m-ico " + (opts.tone || "");
        mIco.innerHTML = opts.danger
          ? '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M12 9v4M12 17h.01"/><path d="M10.3 3.9 1.8 18a2 2 0 0 0 1.7 3h17a2 2 0 0 0 1.7-3L13.7 3.9a2 2 0 0 0-3.4 0z"/></svg>'
          : '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><circle cx="12" cy="12" r="9"/><path d="M12 11v5M12 8h.01"/></svg>';
      }
      if (mOk) { mOk.textContent = opts.ok || "Confirm"; mOk.className = "btn " + (opts.danger ? "btn-danger" : "btn-primary"); }
      modal.hidden = false;
    });
  }
  function resolveModal(ok) {
    if (!modal) return;
    modal.hidden = true;
    var r = pendingResolve; pendingResolve = null;
    if (r) r(ok);
  }
  if (mOk) mOk.addEventListener("click", function () { resolveModal(true); });
  if (mCancel) mCancel.addEventListener("click", function () { resolveModal(false); });
  if (modal) modal.addEventListener("click", function (e) { if (e.target === modal) resolveModal(false); });
  document.addEventListener("keydown", function (e) { if (e.key === "Escape" && modal && !modal.hidden) resolveModal(false); });

  /* ------------------------------------------------------------------ */
  /* form submission                                                     */
  /* ------------------------------------------------------------------ */
  function startJobRequest(url, body, label) {
    openDrawer(label || "Working\u2026");
    fetch(url, {
      method: "POST",
      body: body,
      credentials: "same-origin",
      headers: { "Accept": "application/json" }
    })
      .then(function (r) { return r.json(); })
      .then(function (d) {
        if (d && d.job) {
          jobId = d.job;
          stopPolling();
          timer = setInterval(poll, 700);
          poll();
        } else {
          if (dFoot) { dFoot.textContent = "Unexpected response from the engine."; dFoot.className = "drawer-foot err"; }
          if (dSpin) dSpin.style.display = "none";
          if (dClose) dClose.hidden = false;
          done = true;
        }
      })
      .catch(function (err) {
        if (dFoot) { dFoot.textContent = "Request failed: " + err; dFoot.className = "drawer-foot err"; }
        if (dSpin) dSpin.style.display = "none";
        if (dClose) dClose.hidden = false;
        done = true;
      });
  }

  function submitForm(form) {
    var btn = form.querySelector("button");
    startJobRequest(form.action, new FormData(form), btn ? btn.textContent.trim() : "Working\u2026");
  }

  /* drag-and-drop / browse upload into inbox/ */
  (function () {
    var dz = document.getElementById("dropzone");
    if (!dz) return;
    var input = document.getElementById("fileInput");
    var csrf = dz.getAttribute("data-csrf") || "";

    function send(fileList) {
      if (!fileList || !fileList.length) return;
      var fd = new FormData();
      fd.append("_csrf", csrf);
      for (var i = 0; i < fileList.length; i++) {
        fd.append("files", fileList[i], fileList[i].name);
      }
      startJobRequest(dz.getAttribute("data-action"), fd, "Receiving " + fileList.length + " file(s)\u2026");
    }

    dz.addEventListener("click", function () { if (input) input.click(); });
    dz.addEventListener("keydown", function (e) {
      if (e.key === "Enter" || e.key === " ") { e.preventDefault(); if (input) input.click(); }
    });
    if (input) {
      input.addEventListener("change", function () { send(input.files); input.value = ""; });
    }
    ["dragenter", "dragover"].forEach(function (ev) {
      dz.addEventListener(ev, function (e) { e.preventDefault(); dz.classList.add("is-drag"); });
    });
    ["dragleave", "drop"].forEach(function (ev) {
      dz.addEventListener(ev, function (e) { e.preventDefault(); dz.classList.remove("is-drag"); });
    });
    dz.addEventListener("drop", function (e) {
      if (e.dataTransfer) send(e.dataTransfer.files);
    });
  })();

  function detailPairs(form) {
    var deck = form.getAttribute("data-deck") || "";
    var trunk = form.getAttribute("data-trunk") || "";
    var pairs = [];
    if (deck) pairs.push(["Deck", deck]);
    if (trunk) pairs.push(["Trunk", trunk]);
    if (form.getAttribute("data-lrn")) pairs.push(["LRN billing", "ON"]);
    return pairs;
  }

  document.querySelectorAll('form[method="post"]').forEach(function (form) {
    form.addEventListener("submit", function (ev) {
      ev.preventDefault();
      var prompt = form.getAttribute("data-confirm");
      if (!prompt) { submitForm(form); return; }
      var isDanger = form.hasAttribute("data-danger");
      askConfirm({
        title: form.getAttribute("data-title") || "Confirm action",
        message: prompt,
        detail: detailPairs(form),
        danger: isDanger,
        tone: isDanger ? "" : "safe",
        ok: form.getAttribute("data-ok") || "Confirm"
      }).then(function (ok) { if (ok) submitForm(form); });
    });
  });

  /* suggestion chip -> preselect the row's trunk dropdown */
  window.pick = function (jobId, trunkId) {
    var sel = document.getElementById("sel-" + jobId);
    if (sel) {
      sel.value = String(trunkId);
      sel.scrollIntoView({ block: "nearest", behavior: "smooth" });
    }
  };

  /* overflow menus: float above the table so scroll containers never clip them */
  function resetMenuList(d) {
    var list = d.querySelector(".menu-list");
    if (!list) return;
    list.style.position = "";
    list.style.top = "";
    list.style.right = "";
    list.style.left = "";
  }
  function placeMenuList(d) {
    var list = d.querySelector(".menu-list");
    var summary = d.querySelector("summary");
    if (!list || !summary) return;
    var r = summary.getBoundingClientRect();
    list.style.position = "fixed";
    list.style.top = (r.bottom + 6) + "px";
    list.style.left = "auto";
    list.style.right = (window.innerWidth - r.right) + "px";
  }
  function closeMenus() {
    document.querySelectorAll("details.menu[open]").forEach(function (d) { d.open = false; });
  }
  document.querySelectorAll("details.menu").forEach(function (d) {
    var summary = d.querySelector("summary");
    if (summary) {
      summary.setAttribute("aria-haspopup", "menu");
      summary.setAttribute("aria-expanded", "false");
    }
    d.addEventListener("toggle", function () {
      if (d.open) {
        document.querySelectorAll("details.menu[open]").forEach(function (o) {
          if (o !== d) o.open = false;
        });
        placeMenuList(d);
        if (summary) summary.setAttribute("aria-expanded", "true");
      } else {
        resetMenuList(d);
        if (summary) summary.setAttribute("aria-expanded", "false");
      }
    });
  });
  window.addEventListener("scroll", closeMenus, true);
  window.addEventListener("resize", closeMenus);
})();
