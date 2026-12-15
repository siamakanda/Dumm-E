// Minimal client helpers (DASHBOARD_PLAN §8):
// 1. surface HTMX request failures in the global alert banner;
// 2. highlight the upload dropzone and accept dropped files.
document.addEventListener("htmx:beforeRequest", function () {
  document.documentElement.classList.add("htmx-loading");
});
document.addEventListener("htmx:afterRequest", function () {
  document.documentElement.classList.remove("htmx-loading");
});
document.addEventListener("htmx:afterSwap", function (event) {
  var alert = event.target && event.target.querySelector
    ? event.target.querySelector("[role=alert]")
    : null;
  if (alert && !alert.hidden) {
    alert.setAttribute("tabindex", "-1");
    alert.focus();
  }
});
document.addEventListener("htmx:responseError", function (event) {
  var target = document.getElementById("global-error");
  if (!target) {
    return;
  }
  var status = event.detail && event.detail.xhr ? event.detail.xhr.status : "?";
  target.textContent = "Request failed (" + status + "). Please try again.";
  target.hidden = false;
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
