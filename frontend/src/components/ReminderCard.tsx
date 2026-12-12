import { useEffect, useState } from "react";
import { fetchReminderPreview, sendReminders } from "../api";
import type { ReminderPreview } from "../types";

/** Admin -> Users: the "come back" reminder. Shows how many members it would reach right now (quiet for a week or
 * more, not reminded in the last two weeks, reminders switched on) and the email itself, and sends only when the
 * admin presses the button and confirms. See app/reengagement.py. */
export function ReminderCard() {
  const [preview, setPreview] = useState<ReminderPreview | null>(null);
  const [showEmail, setShowEmail] = useState(false);
  const [busy, setBusy] = useState(false);
  const [result, setResult] = useState<{ ok: boolean; text: string } | null>(null);

  function load() {
    fetchReminderPreview()
      .then(setPreview)
      .catch((err) => setResult({ ok: false, text: err instanceof Error ? err.message : String(err) }));
  }

  useEffect(load, []);

  async function handleSend() {
    if (!preview || preview.count === 0) return;
    const people = `${preview.count} member${preview.count === 1 ? "" : "s"}`;
    if (!window.confirm(`Send the reminder email to ${people} now?`)) return;
    setBusy(true);
    setResult(null);
    try {
      const { queued } = await sendReminders();
      setResult({
        ok: true,
        text:
          queued === 0
            ? "Nobody to remind right now."
            : `Sending to ${queued} member${queued === 1 ? "" : "s"} now. Each send shows in the Activity Log.`,
      });
      load();
    } catch (err) {
      setResult({ ok: false, text: err instanceof Error ? err.message : String(err) });
    } finally {
      setBusy(false);
    }
  }

  return (
    <div className="card card-pad" style={{ marginBottom: 16 }}>
      <h3 style={{ marginTop: 0, fontSize: 15 }}>Remind inactive members</h3>
      <p className="setting-note" style={{ marginTop: 0 }}>
        Emails members who haven't signed in or used the site for {preview?.inactive_days ?? 7} days or more, with
        today's free picks and a link back. Nobody gets it more than once every {preview?.gap_days ?? 14} days, and
        never anyone on a break, with an unconfirmed email, or who switched these reminders off on their Profile.
      </p>
      {preview && (
        <p style={{ margin: "0 0 12px", fontSize: 14 }}>
          <strong>
            {preview.count === 0
              ? "Nobody qualifies right now."
              : `${preview.count} member${preview.count === 1 ? "" : "s"} would get it now`}
          </strong>
          {preview.sample.length > 0 && (
            <span className="meta">
              {" "}
              -- {preview.sample.slice(0, 5).join(", ")}
              {preview.count > 5 ? ` and ${preview.count - 5} more` : ""}
            </span>
          )}
        </p>
      )}
      <div style={{ display: "flex", gap: 10, flexWrap: "wrap", alignItems: "center" }}>
        <button type="button" className="btn" onClick={handleSend} disabled={busy || !preview || preview.count === 0}>
          {busy ? "Sending…" : "Send reminder"}
        </button>
        <button type="button" className="btn ghost" onClick={() => setShowEmail((s) => !s)} disabled={!preview}>
          {showEmail ? "Hide the email" : "Preview the email"}
        </button>
        {result && <span className={result.ok ? "setting-help" : "auth-error"} role="status">{result.text}</span>}
      </div>
      {showEmail && preview && (
        <div className="reminder-preview">
          <p style={{ margin: "0 0 8px" }}>
            <strong>Subject:</strong> {preview.subject}
          </p>
          <pre>{preview.body}</pre>
        </div>
      )}
    </div>
  );
}
