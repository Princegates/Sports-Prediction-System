/**
 * The "glass" look: frosted, translucent surfaces over a soft colour backdrop.
 * On by default; a member can switch back to the classic flat look from
 * Profile. Stored per device (localStorage) and applied as
 * <html data-style="glass|classic"> before first paint, like the theme.
 * The styles are in styles.css under :root[data-style="glass"].
 */
export const STYLE_KEY = "ui_style";

export type UiStyle = "glass" | "classic";

export function readStyle(): UiStyle {
  try {
    return localStorage.getItem(STYLE_KEY) === "classic" ? "classic" : "glass";
  } catch {
    return "glass";
  }
}

export function applyStyle(style: UiStyle = readStyle()): void {
  document.documentElement.setAttribute("data-style", style);
}

export function saveStyle(style: UiStyle): void {
  applyStyle(style);
  try {
    localStorage.setItem(STYLE_KEY, style);
  } catch {
    // private-browsing / storage-disabled -- applies for this visit only.
  }
}
