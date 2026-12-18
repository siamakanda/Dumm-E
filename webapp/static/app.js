// Minimal client helpers (DASHBOARD_PLAN §8):
// 1. surface HTMX request failures in the global alert banner;
// 2. highlight the upload dropzone and accept dropped files.
var progressTimer = null;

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
  if (cycle && trunk) {
    var fallback = cycle.dataset.default || cycle.value || "";
    cycle.addEventListener("input", function () {
      cycle.dataset.manual = "1";
    });
    trunk.addEventListener("change", function () {
      if (cycle.dataset.manual === "1") {
        return;
      }
      var option = trunk.options[trunk.selectedIndex];
      var hint = option && option.dataset ? option.dataset.billingCycle : "";
      cycle.value = hint || fallback;
    });
  }
})();

(function () {
  var files = document.getElementById("files");
  var effective = document.getElementById("effective_date");
  var source = document.getElementById("effective_date_source");
  if (!files || !effective) {
    return;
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
    }
  }
  files.addEventListener("change", prefillFromFiles);
  effective.addEventListener("input", function () {
    effective.dataset.auto = "0";
    if (source) {
      source.value = effective.value ? "operator" : "";
    }
  });
})();
