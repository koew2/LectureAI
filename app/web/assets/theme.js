(() => {
  const storageKey = "lectureai-theme";
  const root = document.documentElement;
  const systemTheme = window.matchMedia("(prefers-color-scheme: dark)");
  let storage;
  let chosenTheme;

  try {
    storage = window.localStorage;
    chosenTheme = storage.getItem(storageKey);
  } catch {
    // Browsers can restrict storage while still allowing a theme for this page.
  }

  function applyTheme() {
    const dark = chosenTheme === "dark" || (chosenTheme !== "light" && systemTheme.matches);
    root.dataset.theme = dark ? "dark" : "light";
    for (const button of document.querySelectorAll("[data-theme-toggle]")) {
      button.setAttribute("aria-pressed", String(dark));
      button.title = dark ? "Включить светлую тему" : "Включить тёмную тему";
      button.querySelector(".theme-label").textContent = dark ? "Тёмная" : "Светлая";
      button.hidden = false;
    }
  }

  applyTheme();

  function bindButtons() {
    applyTheme();
    for (const button of document.querySelectorAll("[data-theme-toggle]")) {
      button.addEventListener("click", () => {
        chosenTheme = root.dataset.theme === "dark" ? "light" : "dark";
        applyTheme();
        try {
          storage?.setItem(storageKey, chosenTheme);
        } catch {
          // The chosen theme still applies when saving is unavailable.
        }
      });
    }
  }

  if (document.readyState === "loading") {
    document.addEventListener("DOMContentLoaded", bindButtons, { once: true });
  } else {
    bindButtons();
  }

  systemTheme.addEventListener("change", applyTheme);
  window.addEventListener("storage", (event) => {
    if (event.storageArea !== storage || (event.key !== storageKey && event.key !== null)) return;
    chosenTheme = event.newValue;
    applyTheme();
  });
})();
