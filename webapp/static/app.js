// Minimal client helpers (DASHBOARD_PLAN §8):
// 1. surface HTMX request failures in the global alert banner;
// 2. highlight the upload dropzone and accept dropped files.
var progressTimer = null;

// Keep the top-bar UTC clock moving from the server-provided epoch, so an inaccurate local
// workstation clock cannot make scheduled UTC times look wrong.
(function () {
  var clock = document.getElementById("utc-clock");
  if (!clock) {
    return;
  }
  var epoch = Number(clock.getAttribute("data-server-epoch-ms"));
  if (!isFinite(epoch)) {
    return;
  }
  var offset = epoch - Date.now();
  var months = ["Jan", "Feb", "Mar", "Apr", "May", "Jun",
                "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"];
  var label = clock.querySelector(".utc-clock-text") || clock;
  function two(value) {
    return value < 10 ? "0" + value : String(value);
  }
  function tick() {
    var current = new Date(Date.now() + offset);
    label.textContent = two(current.getUTCDate()) + " " +
      months[current.getUTCMonth()] + " " + current.getUTCFullYear() + " · " +
      two(current.getUTCHours()) + ":" + two(current.getUTCMinutes()) + ":" +
      two(current.getUTCSeconds()) + " UTC";
    clock.setAttribute("datetime", current.toISOString().slice(0, 19) + "Z");
  }
  tick();
  window.setInterval(tick, 1000);
})();

function isBackgroundPoll(elt) {
  return !!(elt && elt.closest && elt.closest("[data-bg-poll]"));
}

function isQuietRequest(elt) {
  return !!(elt && elt.closest &&
    (elt.closest("[data-bg-poll]") || elt.closest("[data-quiet-request]")));
}

function isEditableElement(elt) {
  if (!elt || elt === document.body) {
    return false;
  }
  var tag = elt.tagName;
  return tag === "INPUT" || tag === "TEXTAREA" || tag === "SELECT" || !!elt.isContentEditable;
}

function canPoll() {
  if (document.hidden) {
    return false;
  }
  if (isEditableElement(document.activeElement)) {
    return false;
  }
  return !document.querySelector('form[data-dirty="1"]');
}
window.canPoll = canPoll;

function startProgress() {
  var bar = document.getElementById("top-progress");
  var status = document.getElementById("global-status");
  if (bar) {
    window.clearTimeout(progressTimer);
    bar.classList.remove("done");
    bar.classList.add("active");
    bar.setAttribute("aria-hidden", "false");
  }
  if (status) {
    status.textContent = "Request in progress";
  }
}

function stopProgress() {
  var bar = document.getElementById("top-progress");
  var status = document.getElementById("global-status");
  if (bar) {
    bar.classList.remove("active");
    bar.classList.add("done");
    bar.setAttribute("aria-hidden", "true");
    progressTimer = window.setTimeout(function () {
      bar.classList.remove("done");
    }, 400);
  }
  if (status) {
    status.textContent = "";
  }
}

document.addEventListener("htmx:beforeRequest", function (event) {
  document.documentElement.classList.add("htmx-loading");
  var elt = event.detail && event.detail.elt;
  if (isBackgroundPoll(elt) && !canPoll()) {
    event.preventDefault();
    return;
  }
  if (!isQuietRequest(elt)) {
    startProgress();
  }
});
document.addEventListener("htmx:afterRequest", function (event) {
  document.documentElement.classList.remove("htmx-loading");
  if (!isQuietRequest(event.detail && event.detail.elt)) {
    stopProgress();
  }
});
function markFormDirty(event) {
  var target = event.target;
  var form = target && target.closest ? target.closest("form") : null;
  if (form) {
    form.dataset.dirty = "1";
  }
}
document.addEventListener("input", markFormDirty);
document.addEventListener("change", markFormDirty);
function focusAlert(scope) {
  var root = scope && scope.querySelector ? scope : document;
  var alert = root.querySelector("[role=alert]:not([hidden])");
  if (!alert) {
    return;
  }
  alert.setAttribute("tabindex", "-1");
  try {
    alert.scrollIntoView({ block: "center" });
  } catch (_err) {
    /* older browsers: focus alone */
  }
  alert.focus({ preventScroll: true });
}

function resetBusyForms() {
  document.querySelectorAll('form[data-submitting="1"]').forEach(function (form) {
    delete form.dataset.submitting;
    form.querySelectorAll('button[type="submit"], input[type="submit"]').forEach(function (btn) {
      btn.disabled = btn.dataset.initialDisabled === "1";
      btn.removeAttribute("aria-busy");
      if (btn.dataset.originalLabel) {
        if (btn.tagName === "BUTTON") {
          btn.textContent = btn.dataset.originalLabel;
        } else {
          btn.value = btn.dataset.originalLabel;
        }
      }
    });
  });
}

document.addEventListener("submit", function (event) {
  var form = event.target;
  if (!form || form.tagName !== "FORM") {
    return;
  }
  if (form.dataset.submitting === "1") {
    event.preventDefault();
    return;
  }
  if (form.dataset.confirm && !window.confirm(form.dataset.confirm)) {
    event.preventDefault();
    return;
  }
  form.dataset.submitting = "1";
  delete form.dataset.dirty;
  startProgress();
  var buttons = Array.prototype.slice.call(
    form.querySelectorAll('button[type="submit"], input[type="submit"]'));
  buttons.forEach(function (btn) {
    btn.dataset.initialDisabled = btn.disabled ? "1" : "0";
  });
  window.setTimeout(function () {
    buttons.forEach(function (btn) {
      if (!btn.dataset.originalLabel) {
        btn.dataset.originalLabel = btn.tagName === "BUTTON" ? btn.textContent : btn.value;
      }
      btn.disabled = true;
      btn.setAttribute("aria-busy", "true");
      if (btn.tagName === "BUTTON") {
        btn.textContent = "Working...";
      } else {
        btn.value = "Working...";
      }
    });
  }, 0);
});

window.addEventListener("pageshow", function () {
  resetBusyForms();
});

document.addEventListener("DOMContentLoaded", function () {
  var alert = document.querySelector("[role=alert]:not([hidden])");
  if (alert) {
    focusAlert(document);
  }
});

document.addEventListener("htmx:afterSwap", function (event) {
  focusAlert(event.target);
});
document.addEventListener("htmx:responseError", function (event) {
  resetBusyForms();
  stopProgress();
  var target = document.getElementById("global-error");
  if (!target) {
    return;
  }
  var status = event.detail && event.detail.xhr ? event.detail.xhr.status : "?";
  target.textContent = "Request failed (" + status + "). Please try again.";
  target.hidden = false;
});
document.addEventListener("htmx:sendError", function () {
  resetBusyForms();
  stopProgress();
});
document.addEventListener("taskContentChanged", function () {
  if (canPoll()) {
    window.location.reload();
  }
});

(function () {
  var input = document.querySelector(".dropzone input[type=file]");
  if (!input) {
    return;
  }
  var zone = input.parentElement;
  ["dragenter", "dragover"].forEach(function (name) {
    zone.addEventListener(name, function (event) {
      event.preventDefault();
      zone.classList.add("dragover");
    });
  });
  ["dragleave", "drop"].forEach(function (name) {
    zone.addEventListener(name, function (event) {
      event.preventDefault();
      zone.classList.remove("dragover");
    });
  });
  zone.addEventListener("drop", function (event) {
    if (event.dataTransfer && event.dataTransfer.files.length) {
      input.files = event.dataTransfer.files;
      input.dispatchEvent(new Event("change"));
    }
  });
})();

// Upload form conveniences: prefill billing cycle from the chosen trunk's active deck and
// prefill a date hinted by the filename (recorded as filename_hint provenance).
function dateFromFilename(name) {
  var base = String(name || "").split(/[\\/]/).pop();
  var patterns = [
    [/(?:^|[^0-9])(20\d{2})[-_.](\d{1,2})[-_.](\d{1,2})(?![0-9])/g, "ymd"],
    [/(?:^|[^0-9])(\d{1,2})[-_.](\d{1,2})[-_.](20\d{2})(?![0-9])/g, "mdy"]
  ];
  function pad(value) {
    return (value < 10 ? "0" : "") + value;
  }
  function valid(year, month, day) {
    if (month < 1 || month > 12 || day < 1 || day > 31) {
      return "";
    }
    var probe = new Date(year, month - 1, day);
    if (probe.getFullYear() !== year || probe.getMonth() !== month - 1 ||
        probe.getDate() !== day) {
      return "";
    }
    return year + "-" + pad(month) + "-" + pad(day);
  }
  for (var p = 0; p < patterns.length; p++) {
    var regex = patterns[p][0];
    var order = patterns[p][1];
    var match;
    while ((match = regex.exec(base)) !== null) {
      var year = parseInt(order === "ymd" ? match[1] : match[3], 10);
      var month = parseInt(order === "ymd" ? match[2] : match[1], 10);
      var day = parseInt(order === "ymd" ? match[3] : match[2], 10);
      var iso = valid(year, month, day);
      if (iso) {
        return iso;
      }
    }
  }
  return "";
}

(function () {
  var cycle = document.getElementById("billing_cycle");
  var trunk = document.getElementById("trunk_id");
  if (!cycle || !trunk) {
    return;
  }
  var badge = document.getElementById("billing-cycle-badge");
  var helper = document.getElementById("billing-cycle-hint");
  var fallback = cycle.dataset.default || cycle.value || "";
  var confirmNote = " The cycle you submit with the upload is treated as confirmed;" +
    " leave blank to resolve it from the file instead.";
  var sourceLabels = {
    job: "From Current Deck",
    job_history: "From Trunk History",
    portal: "From Portal Deck",
    carried: "Carried Forward",
    previous: "Carried Forward",
    default: "Default",
    manual: "Manual"
  };
  function setBadge(source) {
    if (badge) {
      badge.textContent = sourceLabels[source] || sourceLabels.default;
    }
  }
  function updateHint() {
    if (!helper) {
      return;
    }
    var value = String(cycle.value || "").trim();
    if (!value) {
      helper.textContent = "Leave blank to resolve the billing cycle from the file." +
        confirmNote;
      return;
    }
    var match = /^(\d+)\s*\/\s*(\d+)$/.exec(value);
    if (match) {
      helper.textContent = "First " + parseInt(match[1], 10) + " seconds, then " +
        parseInt(match[2], 10) + "-second increments." + confirmNote;
    } else {
      helper.textContent = "Billing cycle must look like 12/6." + confirmNote;
    }
  }
  function selectedOption() {
    return trunk.options[trunk.selectedIndex] || null;
  }
  cycle.addEventListener("input", function () {
    cycle.dataset.manual = "1";
    setBadge("manual");
    updateHint();
  });
  trunk.addEventListener("change", function () {
    if (cycle.dataset.manual === "1") {
      setBadge("manual");
      updateHint();
      return;
    }
    var option = selectedOption();
    var hint = option && option.dataset ? option.dataset.billingCycle : "";
    cycle.value = hint || fallback;
    setBadge(option && option.dataset ? option.dataset.billingCycleSource : "");
    updateHint();
  });
  var initial = selectedOption();
  if (trunk.value && initial && cycle.dataset.manual !== "1") {
    setBadge(initial.dataset.billingCycleSource || "");
  }
  updateHint();
})();

(function () {
  var files = document.getElementById("files");
  var effective = document.getElementById("effective_date");
  var source = document.getElementById("effective_date_source");
  if (!files || !effective) {
    return;
  }
  function showDateSource(hinted) {
    var badge = document.getElementById("date-source-badge");
    var hint = document.getElementById("effective-date-hint");
    if (badge) {
      badge.hidden = !hinted;
    }
    if (hint) {
      hint.textContent = hinted
        ? "Detected date from the filename. You can change it."
        : "Optional. The carrier/file date is used if left blank.";
    }
  }
  function prefillFromFiles() {
    var list = files.files || [];
    var hinted = "";
    for (var i = 0; i < list.length && !hinted; i++) {
      hinted = dateFromFilename(list[i].name);
    }
    if (hinted && (!effective.value || effective.dataset.auto === "1")) {
      effective.value = hinted;
      effective.dataset.auto = "1";
      if (source) {
        source.value = "filename_hint";
      }
      showDateSource(true);
    }
  }
  files.addEventListener("upload-files-changed", prefillFromFiles);
  effective.addEventListener("input", function () {
    effective.dataset.auto = "0";
    if (source) {
      source.value = effective.value ? "operator" : "";
    }
    showDateSource(false);
  });
})();

(function () {
  var input = document.getElementById("files");
  var list = document.getElementById("upload-file-list");
  var empty = document.getElementById("upload-file-empty");
  if (!input || !list) {
    return;
  }
  var accepted = String(input.accept || "").split(",").map(function (value) {
    return value.trim().toLowerCase();
  }).filter(Boolean);
  var selected = Array.prototype.slice.call(input.files || []);
  var supportsAssignment = false;
  try {
    if (typeof DataTransfer !== "undefined") {
      var probe = new DataTransfer();
      probe.items.add(new File(["x"], "probe.txt", { type: "text/plain" }));
      supportsAssignment = !!(probe.files && probe.files.length === 1);
    }
  } catch (_err) {
    supportsAssignment = false;
  }

  function formatSize(bytes) {
    if (bytes < 1024) {
      return bytes + " B";
    }
    if (bytes < 1024 * 1024) {
      return (bytes / 1024).toFixed(0) + " KB";
    }
    return (bytes / (1024 * 1024)).toFixed(1) + " MB";
  }

  function fileKey(file) {
    return [String(file.name || ""), Number(file.size || 0),
            Number(file.lastModified || 0)].join("|");
  }

  function syncInput() {
    if (!supportsAssignment) {
      return false;
    }
    try {
      var transfer = new DataTransfer();
      selected.forEach(function (file) {
        transfer.items.add(file);
      });
      input.files = transfer.files;
      return true;
    } catch (_err) {
      return false;
    }
  }

  function notifyChanged() {
    input.dispatchEvent(new CustomEvent("upload-files-changed", { bubbles: true }));
  }

  function addIncoming(incoming) {
    if (!supportsAssignment) {
      /* Older browsers cannot combine FileLists: keep the last picker selection working. */
      selected = incoming.slice();
      render();
      notifyChanged();
      return;
    }
    var seen = {};
    selected.forEach(function (file) {
      seen[fileKey(file)] = true;
    });
    incoming.forEach(function (file) {
      var key = fileKey(file);
      if (!seen[key]) {
        seen[key] = true;
        selected.push(file);
      }
    });
    if (!syncInput()) {
      selected = incoming.slice();
    }
    render();
    notifyChanged();
  }

  function removeAt(index) {
    if (!supportsAssignment) {
      return;
    }
    selected.splice(index, 1);
    if (!syncInput()) {
      selected = [];
    }
    render();
    notifyChanged();
  }

  function render() {
    list.textContent = "";
    if (empty) {
      empty.hidden = selected.length > 0;
    }
    selected.forEach(function (file, index) {
      var name = String(file.name || "");
      var dot = name.lastIndexOf(".");
      var extension = dot >= 0 ? name.slice(dot).toLowerCase() : "";
      var supported = !accepted.length || accepted.indexOf(extension) >= 0;
      var row = document.createElement("div");
      row.className = "upload-file-row" + (supported ? "" : " unsupported");
      var icon = document.createElement("span");
      icon.className = "file-icon";
      icon.setAttribute("aria-hidden", "true");
      icon.textContent = supported ? "▤" : "!";
      var main = document.createElement("span");
      main.className = "upload-file-main";
      var title = document.createElement("strong");
      title.textContent = name;
      var meta = document.createElement("span");
      meta.className = "muted";
      meta.textContent = formatSize(file.size || 0) + " · " +
        (supported ? "Ready to upload" : "Excluded from upload");
      main.appendChild(title);
      main.appendChild(meta);
      var remove = document.createElement("button");
      remove.type = "button";
      remove.className = "text-link";
      remove.textContent = "Remove";
      remove.setAttribute("aria-label", "Remove " + name);
      remove.disabled = !supportsAssignment;
      remove.addEventListener("click", function () {
        removeAt(index);
      });
      row.appendChild(icon);
      row.appendChild(main);
      row.appendChild(remove);
      list.appendChild(row);
      if (!supported) {
        var warning = document.createElement("div");
        warning.className = "callout error upload-inline-error";
        warning.setAttribute("role", "alert");
        warning.textContent = "Unsupported file: remove this file before uploading. Use CSV, XLSX, or ZIP.";
        list.appendChild(warning);
      }
    });
  }

  input.addEventListener("change", function () {
    addIncoming(Array.prototype.slice.call(input.files || []));
  });
  render();
})();

// Compact toolbar filters submit when a select changes (Enter still submits search inputs).
document.addEventListener("change", function (event) {
  var target = event.target;
  if (!target || !target.matches || !target.matches("form.auto-submit select")) {
    return;
  }
  var form = target.form;
  if (!form) {
    return;
  }
  if (typeof form.requestSubmit === "function") {
    form.requestSubmit();
  } else {
    form.submit();
  }
});

// Move keyboard focus to a row highlighted from a finding link without disturbing anchor scroll.
document.addEventListener("DOMContentLoaded", function () {
  var target = document.querySelector("[data-preview-target='1']");
  if (!target || typeof target.focus !== "function") {
    return;
  }
  try {
    target.focus({ preventScroll: true });
  } catch (_err) {
    target.focus();
  }
});

// Destructive confirmation: keep the danger button disabled until the checkbox is ticked.
// The server still enforces confirmation if JavaScript is unavailable.
document.addEventListener("DOMContentLoaded", function () {
  var buttons = document.querySelectorAll("[data-confirm-submit]");
  for (var i = 0; i < buttons.length; i += 1) {
    (function (button) {
      var form = button.form;
      if (!form) {
        return;
      }
      var checkbox = form.querySelector('input[name="confirm_discard"]');
      if (!checkbox) {
        return;
      }
      var hint = form.querySelector("[data-confirm-hint]");
      function sync() {
        var enabled = checkbox.checked;
        button.disabled = !enabled;
        if (hint) {
          hint.hidden = enabled;
          hint.textContent = enabled ? "" :
            "Tick the confirmation box to enable " + button.textContent.trim() + ".";
        }
      }
      checkbox.addEventListener("change", sync);
      sync();
    })(buttons[i]);
  }
});

// Show a browser-local hint next to UTC schedule timestamps (progressive enhancement).
function applyLocalTimes(root) {
  var scope = root && root.querySelectorAll ? root : document;
  var nodes = scope.querySelectorAll("[data-local-utc]");
  for (var i = 0; i < nodes.length; i += 1) {
    var el = nodes[i];
    var raw = el.getAttribute("data-local-utc");
    if (!raw) {
      continue;
    }
    var date = new Date(raw);
    if (isNaN(date.getTime())) {
      continue;
    }
    try {
      var text = date.toLocaleString(undefined, {
        day: "2-digit", month: "short", hour: "2-digit", minute: "2-digit", hour12: false
      });
      el.textContent = "(" + text + " local)";
    } catch (_err) {
      el.textContent = "";
    }
  }
}
document.addEventListener("DOMContentLoaded", function () { applyLocalTimes(document); });
document.addEventListener("htmx:afterSwap", function (event) {
  applyLocalTimes((event.detail && event.detail.target) || document);
});
