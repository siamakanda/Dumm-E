// Minimal client helper: surface HTMX request failures in the global alert banner.
document.addEventListener("htmx:responseError", function (event) {
  var target = document.getElementById("global-error");
  if (!target) {
    return;
  }
  var status = event.detail && event.detail.xhr ? event.detail.xhr.status : "?";
  target.textContent = "Request failed (" + status + "). Please try again.";
  target.hidden = false;
});
