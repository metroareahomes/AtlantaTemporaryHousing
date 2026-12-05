(function () {
  "use strict";

  const button = document.getElementById("extension-pricing-preview-button");
  const status = document.getElementById("extension-pricing-preview-status");
  const results = document.getElementById("extension-pricing-preview");

  async function loadPreview(form) {
    button.disabled = true;
    const data = form ? new FormData(form) : null;
    const submit = form?.querySelector("button");
    if (submit) submit.disabled = true;
    status.textContent = form ? "Applying ready price changes…" : "Checking Hostaway rates…";
    try {
      const response = await fetch("extension-pricing-refresh", {
        method: form ? "POST" : "GET",
        credentials: "same-origin",
        cache: "no-store",
        body: data,
      });
      if (response.status === 401 || response.status === 403) {
        throw new Error("Reopen Stay Automation in Home Assistant to renew your session, then try again.");
      }
      if (!response.ok) throw new Error("The pricing request failed. Try again.");
      const document = new DOMParser().parseFromString(await response.text(), "text/html");
      const panel = document.getElementById("extension-pricing-preview-results");
      if (!panel) throw new Error("The pricing results could not be loaded. Try again.");
      panel.querySelector("a")?.remove();
      results.replaceChildren(panel);
      status.textContent = form ? "Review the result for each night. Reload this page to refresh the applied rates above." : "Preview loaded.";
    } catch (error) {
      status.textContent = error.message;
    } finally {
      button.disabled = false;
      if (submit) submit.disabled = false;
    }
  }

  button.addEventListener("click", () => loadPreview());
  results.addEventListener("submit", (event) => {
    event.preventDefault();
    if (!button.disabled) loadPreview(event.target);
  });
}());
