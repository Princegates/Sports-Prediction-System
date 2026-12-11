import { useEffect, useState } from "react";
import { fetchVerificationStatus, resendVerification } from "../api";
import { useAuth } from "../lib/AuthContext";
import type { VerificationStatus } from "../types";

/** The Dashboard's first thing for a member who hasn't confirmed their email yet: a large panel that can't be
 * missed, saying the account isn't activated, where the link went, and a big button to send it again. Confirming
 * is what activates the account (and starts the free trial when one is on). Renders nothing once confirmed. */
export function EmailActivationPanel() {
  const { user } = useAuth();
  const [verification, setVerification] = useState<VerificationStatus | null>(null);
  const [resend, setResend] = useState<"idle" | "sending" | "sent" | string>("idle");

  useEffect(() => {
    if (!user || user.email_verified) {
      setVerification(null);
      return;
    }
    fetchVerificationStatus().then(setVerification).catch(() => setVerification(null));
  }, [user]);

  if (!verification?.pending) return null;

  async function handleResend() {
    setResend("sending");
    try {
      await resendVerification();
      setResend("sent");
    } catch (err) {
      setResend(err instanceof Error ? err.message : String(err));
    }
  }

  return (
    <section className="activation-panel" role="alert" aria-labelledby="activation-title">
      <div className="activation-panel-icon" aria-hidden>
        ✉
      </div>
      <div className="activation-panel-body">
        <p className="activation-panel-kicker">Account not activated</p>
        <h2 id="activation-title">Confirm your email to activate your account</h2>
        <p>
          We sent an activation link to <strong>{user?.email}</strong>. Open it to activate your account
          {verification.trial_days > 0 ? (
            <>
              {" "}and start your <strong>{verification.trial_days}-day free trial</strong> with full access
            </>
          ) : null}
          . Can't find it? Check your <strong>spam or junk</strong> folder.
        </p>
        <div className="activation-panel-actions">
          {resend === "sent" ? (
            <span className="activation-panel-sent" role="status">
              ✓ Sent again -- check your inbox and spam folder.
            </span>
          ) : (
            <button type="button" className="btn activation-panel-btn" onClick={handleResend} disabled={resend === "sending"}>
              {resend === "sending" ? "Sending…" : "Resend activation email"}
            </button>
          )}
          {resend !== "idle" && resend !== "sending" && resend !== "sent" && (
            <span className="activation-panel-error" role="status">
              {resend}
            </span>
          )}
        </div>
      </div>
    </section>
  );
}
