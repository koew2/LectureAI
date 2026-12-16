(() => {
  const storageKey = "lectureai-theme";
  const root = document.documentElement;
  let storage;
  let savedTheme;

  try {
    storage = window.localStorage;
    savedTheme = storage.getItem(storageKey);
  } catch {
    // Browsers can restrict storage while still allowing a theme for this page.
  }

  function applyTheme(value) {
    const dark = value === "dark";
    root.dataset.theme = dark ? "dark" : "light";
    for (const button of document.querySelectorAll("[data-theme-toggle]")) {
      button.setAttribute("aria-pressed", String(dark));
      button.title = dark ? "Включить светлую тему" : "Включить тёмную тему";
      button.hidden = false;
    }
  }

  applyTheme(savedTheme);

  document.addEventListener("DOMContentLoaded", () => {
    applyTheme(root.dataset.theme);
    for (const button of document.querySelectorAll("[data-theme-toggle]")) {
      button.addEventListener("click", () => {
        const theme = root.dataset.theme === "dark" ? "light" : "dark";
        applyTheme(theme);
        try {
          storage?.setItem(storageKey, theme);
        } catch {
          // The chosen theme still applies when saving is unavailable.
        }
      });
    }
  }, { once: true });

  window.addEventListener("storage", (event) => {
    if (event.storageArea !== storage || (event.key !== storageKey && event.key !== null)) return;
    applyTheme(event.newValue);
  });
})();
