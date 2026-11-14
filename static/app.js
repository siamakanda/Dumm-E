/* Dummy dashboard interactions — vanilla JS, no build step.
   - client-side filtering (search + status + KPI cards)
   - confirmation modal for switch writes
   - background job submission + live console drawer polling
*/
(function () {
  "use strict";

  var JOB_TIMEOUT = 300; // seconds; matches DUMMY_JOB_TIMEOUT default

  /* ------------------------------------------------------------------ */
  /* filtering — the server owns the filter, the URL is the state        */
  /* ------------------------------------------------------------------ */
  function filterForm() { return document.getElementById("filterForm"); }

  function currentFilters() {
    var q = document.getElementById("q");
    var st = document.getElementById("st");
    var car = document.getElementById("car");
    var size = filterForm() ? filterForm().elements["size"] : null;
    var problem = document.querySelector('.kpi.is-active[data-status="__problems"]');
    return {
      q: q ? q.value.trim() : "",
      st: problem ? "__problems" : (st ? st.value : ""),
      car: car ? car.value : "",
      size: size ? (size.value || "") : ""
    };
  }

  var filterTimer = null;

  function applyFilters() {
    var f = currentFilters();
    var params = new URLSearchParams();
    var form = filterForm();
    if (form) {
      Array.prototype.forEach.call(form.elements, function (el) {
        if (!el.name) return;
        var value = (el.value || "").trim();
        if (!value) return;
        if (el.name === "sort" && value === "job_id") return;   // keep URLs clean
        if (el.name === "dir" && value === "desc") return;
        if (el.name === "size" && value === "100") return;
        params.set(el.name, value);
      });
    }
    params.delete("page");
    if (f.q) params.set("q", f.q); else params.delete("q");
    if (f.car) params.set("car", f.car); else params.delete("car");
    if (f.st) params.set("st", f.st); else params.delete("st");
    var query = params.toString();
    var url = window.location.pathname + (query ? "?" + query : "");
    if (url !== window.location.pathname + window.location.search) {
      history.replaceState(null, "", url);
    }
    return refreshDashboard();
  }

  function activateKpi(kpi) {
    var status = kpi.getAttribute("data-status") || "";
    // clicking the active card clears the filter
    var next = kpi.classList.contains("is-active") ? "" : status;
    document.querySelectorAll(".kpi[data-status]").forEach(function (k) {
      k.classList.toggle("is-active", next !== "" && k === kpi);
    });
    var total = document.querySelector('.kpi[data-status=""]');
    if (next === "" && total) total.classList.add("is-active");
    var st = document.getElementById("st");
    if (st) st.value = (next === "" || next === "__problems") ? "" : next;
    applyFilters();
  }

  document.addEventListener("input", function (e) {
    if (!e.target || e.target.id !== "q") return;
    clearTimeout(filterTimer);
    filterTimer = setTimeout(applyFilters, 250);
  });

  document.addEventListener("change", function (e) {
    if (!e.target) return;
    if (e.target.id === "st") {
      // picking a status by hand overrides the KPI card selection
      document.querySelectorAll(".kpi[data-status]").forEach(function (k) {
        k.classList.remove("is-active");
      });
      var pick = e.target.value;
      var target = pick
        ? document.querySelector('.kpi[data-status="' + pick + '"]')
        : document.querySelector('.kpi[data-status=""]');
      if (target) target.classList.add("is-active");
      applyFilters();
    } else if (e.target.id === "car" || e.target.id === "size") {
      applyFilters();
    }
  });

  document.addEventListener("submit", function (e) {
    if (!e.target || e.target.id !== "filterForm") return;
    e.preventDefault();
    clearTimeout(filterTimer);
    applyFilters();
  });

  document.addEventListener("click", function (e) {
    var kpi = e.target && e.target.closest ? e.target.closest(".kpi[data-status]") : null;
    if (kpi) activateKpi(kpi);
  });

  /* keyboard: "/" focuses search, Escape clears it */
  document.addEventListener("keydown", function (e) {
    var q = document.getElementById("q");
    var tag = document.activeElement ? document.activeElement.tagName : "";
    if (e.key === "/" && tag !== "INPUT" && tag !== "TEXTAREA" && tag !== "SELECT") {
      if (q) { e.preventDefault(); q.focus(); }
    } else if (e.key === "Escape" && q && document.activeElement === q) {
      q.value = "";
      applyFilters();
      q.blur();
    }
  });

  /* ------------------------------------------------------------------ */
  /* segmented view tabs                                                */
  /* ------------------------------------------------------------------ */
  var TAB_KEY = "dummy.active_tab";
  var DEFAULT_TAB = "decks-view";
  var activeTab = DEFAULT_TAB;

  function setTab(tabId) {
    if (!document.getElementById(tabId)) tabId = DEFAULT_TAB;
    activeTab = tabId;
    document.querySelectorAll(".tab-btn[data-tab]").forEach(function (btn) {
      var match = btn.getAttribute("data-tab") === tabId;
      btn.classList.toggle("is-active", match);
      btn.setAttribute("aria-selected", match ? "true" : "false");
    });
    document.querySelectorAll(".tab-pane").forEach(function (pane) {
      pane.hidden = pane.id !== tabId;
    });
    try { localStorage.setItem(TAB_KEY, tabId); } catch (e) { /* ignore */ }
  }

  document.addEventListener("click", function (e) {
    var btn = e.target && e.target.closest ? e.target.closest(".tab-btn[data-tab]") : null;
    if (btn) setTab(btn.getAttribute("data-tab"));
  });

  (function () {
    if (!document.querySelector(".tab-btn[data-tab]")) return;
    var savedTab = DEFAULT_TAB;
    try { savedTab = localStorage.getItem(TAB_KEY) || DEFAULT_TAB; } catch (e) { /* ignore */ }
    setTab(savedTab);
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
  /* banners — job-scoped, rendered by the client                        */
  /* ------------------------------------------------------------------ */
  var FLASH_ICONS = {
    success: '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><circle cx="12" cy="12" r="9"/><path d="M8.5 12.5l2.5 2.5 4.5-5"/></svg>',
    warning: '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M12 9v4M12 17h.01"/><path d="M10.3 3.9 1.8 18a2 2 0 0 0 1.7 3h17a2 2 0 0 0 1.7-3L13.7 3.9a2 2 0 0 0-3.4 0z"/></svg>',
    error: '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><circle cx="12" cy="12" r="9"/><path d="M15 9l-6 6M9 9l6 6"/></svg>',
    info: '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><circle cx="12" cy="12" r="9"/><path d="M12 11v5M12 8h.01"/></svg>'
  };

  function autoDismissFlashes(root) {
    root.querySelectorAll(".flash-success, .flash-info").forEach(function (el) {
      setTimeout(function () {
        el.style.transition = "opacity .3s ease";
        el.style.opacity = "0";
        setTimeout(function () { el.remove(); }, 300);
      }, 6000);
    });
  }

  function flashBox() {
    var box = document.querySelector(".flashes");
    if (box) return box;
    box = document.createElement("div");
    box.className = "flashes";
    box.setAttribute("aria-live", "polite");
    var kpis = document.querySelector(".kpis");
    var head = document.querySelector(".page-head");
    if (kpis) kpis.parentNode.insertBefore(box, kpis);
    else if (head) head.parentNode.insertBefore(box, head.nextSibling);
    else document.body.insertBefore(box, document.body.firstChild);
    return box;
  }

  function renderFlashes(list) {
    if (!list || !list.length) return;
    var box = flashBox();
    list.forEach(function (f) {
      var kind = f.kind || "info";
      var el = document.createElement("div");
      el.className = "flash flash-" + kind;
      el.setAttribute("role", "status");

      var ico = document.createElement("span");
      ico.className = "ficon";
      ico.innerHTML = FLASH_ICONS[kind] || FLASH_ICONS.info;

      var body = document.createElement("div");
      body.className = "fbody";
      var title = document.createElement("div");
      title.className = "ftitle";
      title.textContent = f.title || "";
      body.appendChild(title);
      if (f.message) {
        var msg = document.createElement("div");
        msg.className = "fmsg";
        msg.textContent = f.message;
        body.appendChild(msg);
      }

      var close = document.createElement("button");
      close.type = "button";
      close.className = "fclose";
      close.setAttribute("aria-label", "Dismiss");
      close.innerHTML = "&times;";
      close.addEventListener("click", function () { el.remove(); });

      el.appendChild(ico);
      el.appendChild(body);
      el.appendChild(close);
      box.appendChild(el);
    });
    autoDismissFlashes(box);
  }

  autoDismissFlashes(document);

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
    var timeout = Number(drawer.dataset.timeout) || JOB_TIMEOUT;
    drawer.hidden = false;
    scrim.hidden = false;
    requestAnimationFrame(function () { drawer.classList.add("open"); });
    if (dTitle) dTitle.textContent = label || "Working\u2026";
    if (dBody) { dBody.textContent = ""; }
    shown = 0; done = false;
    if (dFoot) { dFoot.textContent = "Starting\u2026"; dFoot.className = "drawer-foot"; }
    if (dSpin) dSpin.style.display = "";
    if (dClose) dClose.hidden = false;   // always closable - closing never cancels the job
    if (tBar) {
      tBar.style.transitionDuration = "0s";
      tBar.style.width = "100%";
      requestAnimationFrame(function () {
        tBar.style.transitionDuration = timeout + "s";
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

  function finish(status, elapsed, flashes) {
    if (done) return;                     // two in-flight polls can report the same end state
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
    clearBusy();
    refreshDashboard().then(function () { renderFlashes(flashes); });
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

  var SWAPPED_BLOCKS = [".kpis", ".view-tabs",
                        "#decks-view", "#trunks-view", "#history-view", "#activity-view"];

  function refreshDashboard() {
    return fetch(window.location.pathname + window.location.search,
                 { headers: { "Accept": "text/html" } })
      .then(function (r) {
        if (!r.ok) throw new Error("HTTP " + r.status);
        return r.text();
      })
      .then(function (html) {
        if (!html) return;
        SWAPPED_BLOCKS.forEach(function (selector) { replacePanel(selector, html); });
        setTab(activeTab);      // the fresh markup has every pane un-hidden
        bindMenus();
      })
      .catch(function (err) {
        renderFlashes([{
          kind: "error",
          title: "Could not refresh",
          message: "The dashboard could not be updated (" + err + "). Check the engine and reload the page."
        }]);
      });
  }

  var pollErrors = 0;

  /* stop polling and tell the user why, instead of spinning forever */
  function giveUp(title, detail) {
    if (done) return;
    done = true;
    jobId = null;
    stopPolling();
    if (dSpin) dSpin.style.display = "none";
    if (dFoot) { dFoot.textContent = title; dFoot.className = "drawer-foot err"; }
    if (dClose) dClose.hidden = false;
    if (consoleToggle) consoleToggle.classList.remove("is-live");
    if (tBar) { tBar.style.transitionDuration = "0s"; tBar.style.width = "0%"; }
    if (dBody && detail) {
      dBody.textContent += "\n" + detail;
      dBody.scrollTop = dBody.scrollHeight;
    }
    document.body.style.overflow = "";      // never leave the page scroll-locked
    clearBusy();
    renderFlashes([{ kind: "error", title: title, message: detail || "" }]);
    refreshDashboard();
  }

  function poll() {
    if (jobId == null) return;
    fetch("/jobs/" + jobId, { headers: { "Accept": "application/json" } })
      .then(function (r) {
        if (r.status === 404) {
          giveUp("This job is no longer tracked",
                 "The engine restarted while the job was running, so its progress is gone. " +
                 "The deck list below is current - check the status column before retrying.");
          return null;
        }
        if (!r.ok) {
          giveUp("Could not read the job status",
                 "The engine replied with HTTP " + r.status + ". Refresh the page to reconnect.");
          return null;
        }
        pollErrors = 0;
        return r.json();
      })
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
          finish(j.status, j.elapsed, j.flashes);
        }
      })
      .catch(function () {
        pollErrors += 1;
        if (pollErrors >= 5) {
          giveUp("Lost contact with the engine",
                 "Five status checks in a row failed. The engine may have stopped - " +
                 "refresh the page once it is back.");
        }
      });
  }

  if (dClose) dClose.addEventListener("click", closeDrawer);
  if (scrim) scrim.addEventListener("click", closeDrawer);
  if (consoleToggle) {
    consoleToggle.addEventListener("click", function () {
      if (!done && jobId != null) { openDrawer(dTitle ? dTitle.textContent : "Working\u2026"); poll(); }
      else if (drawer && !drawer.hidden) { closeDrawer(); }
      else { openDrawer("Console"); if (dBody) dBody.textContent = "No active job. Actions you run will stream here."; if (dFoot) dFoot.textContent = "Idle"; if (dSpin) dSpin.style.display = "none"; }
    });
  }

  var refreshButton = document.getElementById("refreshDashboardBtn");
  if (refreshButton) {
    refreshButton.addEventListener("click", function () {
      if (refreshButton.disabled) return;
      refreshButton.disabled = true;
      refreshButton.classList.add("is-loading");
      refreshButton.setAttribute("aria-busy", "true");
      var restore = function () {
        refreshButton.disabled = false;
        refreshButton.classList.remove("is-loading");
        refreshButton.removeAttribute("aria-busy");
      };
      refreshDashboard().then(restore, restore);
    });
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
    pollErrors = 0;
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
          giveUp("Unexpected response from the engine",
                 "The action was not queued. Refresh the page and try again.");
        }
      })
      .catch(function (err) {
        giveUp("Request failed", String(err));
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

  function setBusy(form, busy) {
    var btn = form.querySelector("button");
    if (!btn) return;
    if (busy) {
      btn.disabled = true;
      btn.classList.add("is-busy");
    } else {
      btn.disabled = false;
      btn.classList.remove("is-busy");
    }
  }

  function clearBusy() {
    document.querySelectorAll(".btn.is-busy").forEach(function (btn) {
      btn.disabled = false;
      btn.classList.remove("is-busy");
    });
  }

  /* delegated: the panes are replaced on refresh, so per-form listeners would go stale */
  document.addEventListener("submit", function (ev) {
    var form = ev.target;
    if (!form || form.id === "filterForm") return;              // filters are handled above
    var method = (form.getAttribute("method") || "").toLowerCase();
    if (method !== "post") return;
    ev.preventDefault();
    var prompt = form.getAttribute("data-confirm");
    if (!prompt) { setBusy(form, true); submitForm(form); return; }
    var isDanger = form.hasAttribute("data-danger");
    askConfirm({
      title: form.getAttribute("data-title") || "Confirm action",
      message: prompt,
      detail: detailPairs(form),
      danger: isDanger,
      tone: isDanger ? "" : "safe",
      ok: form.getAttribute("data-ok") || "Confirm"
    }).then(function (ok) {
      if (!ok) return;
      setBusy(form, true);
      submitForm(form);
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
  function bindMenus() {
    document.querySelectorAll("details.menu").forEach(function (d) {
      if (d.dataset.menuBound) return;
      d.dataset.menuBound = "1";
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
  }
  bindMenus();
  window.addEventListener("scroll", closeMenus, true);
  window.addEventListener("resize", closeMenus);
})();
