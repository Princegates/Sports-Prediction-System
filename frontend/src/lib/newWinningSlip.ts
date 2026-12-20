import { useEffect, useSyncExternalStore } from "react";
import { fetchNewWinningSlip, markWinningSlipPopupShown, markWinningSlipSeen } from "../api";
import type { WinningSlip } from "../types";

/** The "new winning slip" a signed-in member hasn't opened yet, shared by the pop-up (AppShell) and the Dashboard
 * banner so opening it in one hides the other. Loaded once per page load; see backend app/winning_slips.new_for. */
interface State {
  slip: WinningSlip | null;
  showPopup: boolean;
}

let state: State = { slip: null, showPopup: false };
let loadedFor: number | null = null; // the account it was loaded for
const listeners = new Set<() => void>();

function set(next: State) {
  state = next;
  listeners.forEach((l) => l());
}

function subscribe(listener: () => void) {
  listeners.add(listener);
  return () => listeners.delete(listener);
}

export function useNewWinningSlip(userId: number | null): State {
  useEffect(() => {
    if (userId === loadedFor) return;
    loadedFor = userId;
    set({ slip: null, showPopup: false }); // another account (or signed out): forget the last one's
    if (userId === null) return;
    fetchNewWinningSlip()
      .then((r) => loadedFor === userId && set({ slip: r.slip, showPopup: r.show_popup }))
      .catch(() => {
        if (loadedFor === userId) loadedFor = null; // try again on the next page that asks
      });
  }, [userId]);
  return useSyncExternalStore(subscribe, () => state);
}

/** Closed the pop-up without opening the slip: the banner stays. */
export function dismissPopup() {
  const slip = state.slip;
  if (!slip) return;
  set({ ...state, showPopup: false });
  markWinningSlipPopupShown(slip.id).catch(() => {});
}

/** Opened the slip: no pop-up or banner for it any more. */
export function markOpened() {
  const slip = state.slip;
  if (!slip) return;
  set({ slip: null, showPopup: false });
  markWinningSlipSeen(slip.id).catch(() => {});
}
