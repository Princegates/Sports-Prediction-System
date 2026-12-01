import { useState } from "react";
import { readStyle, saveStyle } from "../lib/glassStyle";

/** Profile's switch between the glass look and the classic flat one. Glass
 * blurs what is behind each panel, which some older phones draw slowly, so the
 * classic look is one tap away. */
export function GlassToggle() {
  const [glass, setGlass] = useState(() => readStyle() === "glass");

  function toggle() {
    const next = !glass;
    saveStyle(next ? "glass" : "classic");
    setGlass(next);
  }

  return (
    <div>
      <label style={{ display: "flex", alignItems: "center", gap: 10, cursor: "pointer" }}>
        <input type="checkbox" checked={glass} onChange={toggle} />
        <span style={{ fontSize: 13.5 }}>Glass look</span>
      </label>
      <p style={{ fontSize: 12, color: "var(--text-secondary)", margin: "6px 0 0" }}>
        Frosted, see-through panels over a soft colour glow. Turn it off if the app feels slow on your phone, or you
        prefer flat panels. This is saved on this device only.
      </p>
    </div>
  );
}
