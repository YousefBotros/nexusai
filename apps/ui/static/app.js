// The only first-party script. Behaviour that would otherwise need inline handlers, which the
// Content-Security-Policy forbids.
document.addEventListener("htmx:afterRequest", function (event) {
  var form = event.detail.elt;
  if (event.detail.successful && form.matches && form.matches("form[data-reset-after]")) {
    form.reset();
  }
});
// Enter sends a question; Shift+Enter adds a line.
document.addEventListener("keydown", function (event) {
  var box = event.target;
  if (event.key === "Enter" && !event.shiftKey && box.matches && box.matches(".ask textarea")) {
    event.preventDefault();
    box.form.requestSubmit();
  }
});
