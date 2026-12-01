import { useCallback, useEffect, useLayoutEffect, useRef, useState } from "react";
import { createPortal } from "react-dom";

export interface ActionMenuItem {
  label: string;
  onSelect: () => void;
  /** Red, for something that cannot be undone (Delete). */
  danger?: boolean;
  disabled?: boolean;
  /** Left out of the menu entirely. */
  hidden?: boolean;
}

const MENU_GAP = 6;
const EDGE = 8;

/**
 * One "Actions" button that opens a menu of what can be done to a row, in
 * place of a wall of buttons. The panel is drawn in document.body at a fixed
 * position next to the button: a table's scroll area would clip it, and a
 * frosted (backdrop-filter) card would otherwise become its containing block.
 * Closes on a pick, an outside click, Escape, scroll or resize.
 */
export function ActionMenu({
  items, label = "Actions", ariaLabel, disabled = false,
}: { items: ActionMenuItem[]; label?: string; ariaLabel?: string; disabled?: boolean }) {
  const [open, setOpen] = useState(false);
  const [pos, setPos] = useState<{ top?: number; bottom?: number; right: number } | null>(null);
  const buttonRef = useRef<HTMLButtonElement>(null);
  const panelRef = useRef<HTMLDivElement>(null);
  const visible = items.filter((i) => !i.hidden);

  const close = useCallback(() => setOpen(false), []);

  // Place it under the button, right-aligned to it; flip above when there is
  // more room there (a row near the bottom of the screen).
  useLayoutEffect(() => {
    if (!open || !buttonRef.current) return;
    const r = buttonRef.current.getBoundingClientRect();
    const right = Math.max(EDGE, window.innerWidth - r.right);
    const below = window.innerHeight - r.bottom;
    const estimated = visible.length * 40 + 16;
    if (below >= estimated + EDGE || below >= r.top) {
      setPos({ top: r.bottom + MENU_GAP, right });
    } else {
      setPos({ bottom: window.innerHeight - r.top + MENU_GAP, right });
    }
  }, [open, visible.length]);

  useEffect(() => {
    if (!open) return;
    const onPointer = (e: MouseEvent | TouchEvent) => {
      const t = e.target as Node;
      if (panelRef.current?.contains(t) || buttonRef.current?.contains(t)) return;
      close();
    };
    const onKey = (e: KeyboardEvent) => {
      if (e.key === "Escape") {
        close();
        buttonRef.current?.focus();
      }
    };
    document.addEventListener("mousedown", onPointer);
    document.addEventListener("touchstart", onPointer);
    document.addEventListener("keydown", onKey);
    window.addEventListener("resize", close);
    window.addEventListener("scroll", close, true);
    return () => {
      document.removeEventListener("mousedown", onPointer);
      document.removeEventListener("touchstart", onPointer);
      document.removeEventListener("keydown", onKey);
      window.removeEventListener("resize", close);
      window.removeEventListener("scroll", close, true);
    };
  }, [open, close]);

  if (visible.length === 0) return null;

  return (
    <>
      <button
        ref={buttonRef}
        type="button"
        className="btn ghost action-menu-toggle"
        aria-haspopup="menu"
        aria-expanded={open}
        aria-label={ariaLabel}
        disabled={disabled}
        onClick={() => setOpen((o) => !o)}
      >
        {label}
        <span aria-hidden="true" className="action-menu-caret">▾</span>
      </button>
      {open && pos && createPortal(
        <div
          ref={panelRef}
          className="action-menu-panel"
          role="menu"
          style={{ top: pos.top, bottom: pos.bottom, right: pos.right }}
        >
          {visible.map((item) => (
            <button
              key={item.label}
              type="button"
              role="menuitem"
              className={`action-menu-item${item.danger ? " danger" : ""}`}
              disabled={item.disabled}
              onClick={() => {
                close();
                item.onSelect();
              }}
            >
              {item.label}
            </button>
          ))}
        </div>,
        document.body,
      )}
    </>
  );
}
