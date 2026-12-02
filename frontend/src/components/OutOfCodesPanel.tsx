import { useEffect, useState } from "react";
import { fetchBranding } from "../api";
import { useAuth } from "../lib/AuthContext";
import { useAIGenerationQuota } from "../lib/aiQuota";
import { whatsappLink } from "../lib/whatsapp";
import { AIGenerationExtras, useAIProducts } from "./AIGenerationExtras";

/** When the allowance renews, in the reader's own clock. The server's time has no zone but is UTC (the
 * renewal is at UTC midnight, which is Ghana's midnight), so it is read as UTC -- not as local time. */
function formatFreeAt(iso: string): string {
  const at = new Date(/[zZ]|[+-]\d\d:?\d\d$/.test(iso) ? iso : `${iso}Z`);
  const time = at.toLocaleTimeString([], { hour: "numeric", minute: "2-digit" });
  const tomorrow = new Date();
  tomorrow.setDate(tomorrow.getDate() + 1);
  const day =
    at.toDateString() === new Date().toDateString()
      ? "today"
      : at.toDateString() === tomorrow.toDateString()
        ? "tomorrow"
        : at.toLocaleDateString([], { weekday: "long" });
  return `${day} at ${time}`;
}

/** What a member sees the moment they're out of booking codes for the day:
 * when the allowance renews (midnight), the extras they can buy (when online
 * payment is on), and -- always, as the backup -- a WhatsApp message to an
 * admin, which is also the only way to get more when online payment isn't
 * switched on. Meant to sit right where the disabled Get-code button is, so
 * there's always a next step on the same screen. Building slips stays
 * unlimited, and the panel says so. */
export function OutOfCodesPanel({ heading }: { heading?: string }) {
  const { user } = useAuth();
  const quota = useAIGenerationQuota();
  const [whatsapp, setWhatsapp] = useState<string | null>(null);
  const canBuy = useAIProducts().length > 0;

  useEffect(() => {
    fetchBranding()
      .then((b) => setWhatsapp(b.contact_whatsapp || null))
      .catch(() => {});
  }, []);

  const limit = quota?.daily_limit ?? null;
  return (
    <div style={{ marginTop: 16 }} role="status">
      <p style={{ margin: "0 0 4px", fontWeight: 600 }}>
        {heading ?? (limit ? `You've used all ${limit} of your booking codes for today` : "You've used all your booking codes for today")}
      </p>
      <p className="setting-note" style={{ margin: "0 0 12px" }}>
        {quota?.next_free_at
          ? `Your daily codes renew in full ${formatFreeAt(quota.next_free_at)}.`
          : "Your daily codes renew in full tomorrow, at midnight."}
        {" You can still build and check as many slips as you like, and codes for AI Picks are still free."}
        {canBuy ? " Or get more codes now:" : " Need more sooner? An admin can add codes for you."}
      </p>

      <AIGenerationExtras heading="Buy more codes" />

      {whatsapp && (
        <p className="setting-note" style={{ margin: 0 }}>
          {canBuy ? "Prefer another way to pay, or had a problem paying?" : "Ask for more codes:"}{" "}
          <a
            href={whatsappLink(
              whatsapp,
              `Hi, I've used all my booking codes for today and would like more. My account email is ${user?.email ?? ""}.`,
            )}
            target="_blank"
            rel="noreferrer noopener"
          >
            Message an admin on WhatsApp
          </a>
          .
        </p>
      )}
    </div>
  );
}
