/** Theme persistence shared by the no-flicker boot script (layout) and the client-side toggle. */

export const THEME_STORAGE_KEY = "kestrel-theme";

export type Theme = "light" | "dark";

/**
 * Runs synchronously in <head> before first paint, so a stored "dark" preference is applied before React
 * hydrates (no light→dark flash). Light is the default when nothing is stored.
 */
export const THEME_BOOT_SCRIPT = `(function(){try{if(localStorage.getItem(${JSON.stringify(
  THEME_STORAGE_KEY,
)})==="dark"){document.documentElement.classList.add("dark")}}catch(e){}})();`;
