import { useEffect, useState } from "react";
import { apiUrl } from "../api";
import { useAuth } from "../lib/AuthContext";
import { dismissPopup, markOpened, useNewWinningSlip } from "../lib/newWinningSlip";
import { TOUR_STATE_EVENT, isTourOpen, shouldAutoShowTour } from "../lib/tour";
import { Trophy } from "./icons";
import type { WinningSlip } from "../types";

function wonLabel(slip: WinningSlip): string | null {
  if (!slip.won_on) return null;
  return new Date(`${slip.won_on}T12:00:00`).toLocaleDateString(undefined, { day: "numeric", month: "short", year: "numeric" });
}

/** The slip full size, as the gallery shows it. */
function SlipLightbox({ slip, onClose }: { slip: WinningSlip; onClose: () => void }) {
  useEffect(() => {
    const onKey = (e: KeyboardEvent) => e.key === "Escape" && onClose();
    window.addEventListener("keydown", onKey);
    return () => window.removeEventListener("keydown", onKey);
  }, [onClose]);

  return (
    <div className="wins-lightbox" role="dialog" aria-modal="true" aria-label={slip.caption || "Winning slip"} onClick={onClose}>
      <figure onClick={(e) => e.stopPropagation()}>
        <img src={apiUrl(slip.image_path)} alt={slip.caption || "Winning SportyBet slip"} />
        {(slip.caption || slip.won_on) && (
          <figcaption>
            {slip.caption}
            {wonLabel(slip) && <span className="meta"> · Won {wonLabel(slip)}</span>}
          </figcaption>
        )}
        <button type="button" className="btn ghost btn-sm" onClick={onClose}>
          Close
        </button>
      </figure>
    </div>
  );
}

/** Opens the new slip: shows it full size and stops the pop-up and banner for it. */
function useOpenSlip() {
  const [open, setOpen] = useState<WinningSlip | null>(null);
  const view = (slip: WinningSlip) => {
    setOpen(slip);
    markOpened();
  };
  const lightbox = open ? <SlipLightbox slip={open} onClose={() => setOpen(null)} /> : null;
  return { view, lightbox };
}

/** Once per new winning slip, on whichever page a signed-in member lands: "a new winning slip just landed". "Later"
 * closes it and leaves the Dashboard banner; "View slip" opens it. Mounted in AppShell. */
export function NewWinningSlipPopup() {
  const { user } = useAuth();
  const { slip, showPopup } = useNewWinningSlip(user?.id ?? null);
  const { view, lightbox } = useOpenSlip();
  // A new member's tour opens by itself on their first visit; the pop-up waits until it's closed.
  const [tourBusy, setTourBusy] = useState(true);

  useEffect(() => {
    const update = () => setTourBusy(isTourOpen() || (user ? shouldAutoShowTour(user) : false));
    update();
    window.addEventListener(TOUR_STATE_EVENT, update);
    return () => window.removeEventListener(TOUR_STATE_EVENT, update);
    // Keyed on the account, like the tour itself.
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [user?.id]);

  useEffect(() => {
    if (!slip || !showPopup || tourBusy) return;
    const onKey = (e: KeyboardEvent) => e.key === "Escape" && dismissPopup();
    window.addEventListener("keydown", onKey);
    return () => window.removeEventListener("keydown", onKey);
  }, [slip, showPopup, tourBusy]);

  return (
    <>
      {slip && showPopup && !tourBusy && (
        <div className="new-win-backdrop" onClick={dismissPopup}>
          <div
            className="new-win-popup"
            role="dialog"
            aria-modal="true"
            aria-labelledby="new-win-title"
            onClick={(e) => e.stopPropagation()}
          >
            <div className="new-win-icon" aria-hidden>
              <Trophy size={28} />
            </div>
            <p className="new-win-kicker">Just landed</p>
            <h2 id="new-win-title">A new winning slip is up!</h2>
            {slip.caption && <p className="new-win-caption">{slip.caption}</p>}
            <button type="button" className="new-win-thumb" onClick={() => view(slip)} aria-label="View the winning slip">
              <img src={apiUrl(slip.image_path)} alt="" />
            </button>
            <div className="new-win-actions">
              <button type="button" className="btn" onClick={() => view(slip)}>
                View slip
              </button>
              <button type="button" className="btn ghost" onClick={dismissPopup}>
                Later
              </button>
            </div>
          </div>
        </div>
      )}
      {lightbox}
    </>
  );
}

/** The Dashboard's bold "new winning slip" banner, shown until the member opens the slip. */
export function NewWinningSlipBanner() {
  const { user } = useAuth();
  const { slip } = useNewWinningSlip(user?.id ?? null);
  const { view, lightbox } = useOpenSlip();

  return (
    <>
      {slip && (
        <section className="new-win-banner" aria-labelledby="new-win-banner-title">
          <div className="new-win-banner-icon" aria-hidden>
            <Trophy size={24} />
          </div>
          <div className="new-win-banner-body">
            <p className="new-win-kicker">New winning slip</p>
            <h2 id="new-win-banner-title">{slip.caption || "A slip built on our picks just won"}</h2>
            {wonLabel(slip) && <p className="meta" style={{ margin: 0 }}>Won {wonLabel(slip)}</p>}
          </div>
          <button type="button" className="btn new-win-banner-btn" onClick={() => view(slip)}>
            View slip
          </button>
        </section>
      )}
      {lightbox}
    </>
  );
}
