// Minimal client helpers (DASHBOARD_PLAN §8):
// 1. surface HTMX request failures in the global alert banner;
// 2. highlight the upload dropzone and accept dropped files.
document.addEventListener("htmx:beforeRequest", function () {
  document.documentElement.classList.add("htmx-loading");
});
document.addEventListener("htmx:afterRequest", function () {
  document.documentElement.classList.remove("htmx-loading");
});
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
  form.dataset.submitting = "1";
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
    }
  });
})();
