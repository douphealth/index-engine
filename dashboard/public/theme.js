// Applies the saved light/dark choice before the page paints (loaded without defer, so there is no flash).
// New installations use the analytics dark theme; an explicit auto choice follows the system.
(function () {
  var choice = null;
  try { choice = localStorage.getItem("ie-theme"); } catch (e) { /* private window: follow the system */ }
  if (choice === "light" || choice === "dark") document.documentElement.setAttribute("data-theme", choice);
  else if (choice !== "auto") document.documentElement.setAttribute("data-theme", "dark");
})();
