import { useEffect, useState } from "react";
import {
  deleteWinningSlip,
  fetchAdminWinningSlips,
  fetchWinningSlipNotifyPreview,
  notifyWinningSlip,
  postWinningSlip,
  updateWinningSlip,
} from "../api";
import { ErrorState } from "../components/ErrorState";
import { WinningSlipForm } from "../components/WinningSlipForm";
import { WinningSlipThumb } from "../components/WinningSlipThumb";
import type { AdminWinningSlip } from "../types";

const STATUS_LABEL: Record<AdminWinningSlip["status"], string> = {
  live: "Live",
  pending: "Waiting for review",
  not_shown: "Hidden",
};

/** Emails the members who used the site in the last 14 days that this slip is up -- after showing how many it
 * would reach and asking. Nobody is emailed twice about the same slip (backend app/winning_slip_notify.py). */
function NotifyMembersButton({ slipId }: { slipId: number }) {
  const [busy, setBusy] = useState(false);
  const [result, setResult] = useState<{ ok: boolean; text: string } | null>(null);

  async function handleNotify() {
    setBusy(true);
    setResult(null);
    try {
      const preview = await fetchWinningSlipNotifyPreview(slipId);
      if (preview.count === 0) {
        setResult({ ok: true, text: `Nobody left to email -- everyone active in the last ${preview.active_days} days has heard about this slip.` });
        return;
      }
      const people = `${preview.count} member${preview.count === 1 ? "" : "s"}`;
      const ok = window.confirm(
        `Email ${people} who used the site in the last ${preview.active_days} days?\n\n` +
          `Subject: ${preview.subject}\n\n${preview.body}`,
      );
      if (!ok) return;
      const { queued } = await notifyWinningSlip(slipId);
      setResult({
        ok: true,
        text: queued === 0 ? "Nobody to email right now." : `Emailing ${queued} member${queued === 1 ? "" : "s"} now.`,
      });
    } catch (err) {
      setResult({ ok: false, text: err instanceof Error ? err.message : String(err) });
    } finally {
      setBusy(false);
    }
  }

  return (
    <>
      <button type="button" className="btn btn-sm" onClick={handleNotify} disabled={busy}>
        {busy ? "Checking…" : "Notify members"}
      </button>
      {result && <span className={result.ok ? "setting-help" : "auth-error"} role="status">{result.text}</span>}
    </>
  );
}

/**
 * Admin -> Winning slips. Post the team's own winning slips (live straight
 * away), and review the ones members share from Share a win: Approve puts
 * one live on the home page, Dashboard and AI Picks; Decline keeps it off.
 */
export function AdminWinningSlips() {
  const [slips, setSlips] = useState<AdminWinningSlip[] | null>(null);
  const [error, setError] = useState<string | null>(null);

  function load() {
    setError(null);
    fetchAdminWinningSlips()
      .then(setSlips)
      .catch((err) => setError(err instanceof Error ? err.message : String(err)));
  }

  useEffect(load, []);

  async function act(action: () => Promise<unknown>) {
    try {
      await action();
      load();
    } catch (err) {
      setError(err instanceof Error ? err.message : String(err));
    }
  }

  if (error && slips === null) return <ErrorState message={error} onRetry={load} />;

  const pending = slips?.filter((s) => s.status === "pending") ?? [];
  const others = slips?.filter((s) => s.status !== "pending") ?? [];

  function item(s: AdminWinningSlip) {
    return (
      <div key={s.id} className={`card wins-admin-item${s.status === "live" ? "" : " hidden-slip"}`}>
        <WinningSlipThumb slip={s} asAdmin />
        <div className="wins-admin-meta">
          <strong>{s.caption || "No caption"}</strong>
          <span className="meta">
            {STATUS_LABEL[s.status]}
            {s.won_on ? ` · won ${s.won_on}` : ""} · {new Date(s.created_at).toLocaleDateString()}
          </span>
          <span className="meta">
            {s.from_member ? `Shared by ${s.submitted_by_name ?? "a member"}${s.submitted_by_email ? ` (${s.submitted_by_email})` : ""}` : "Posted by the team"}
          </span>
          <div className="admin-actions">
            {s.status === "pending" ? (
              <>
                <button className="btn btn-sm" onClick={() => act(() => updateWinningSlip(s.id, { published: true }))}>
                  Approve
                </button>
                <button className="btn ghost btn-sm" onClick={() => act(() => updateWinningSlip(s.id, { published: false }))}>
                  Decline
                </button>
              </>
            ) : (
              <button className="btn ghost btn-sm" onClick={() => act(() => updateWinningSlip(s.id, { published: !s.published }))}>
                {s.published ? "Hide" : "Show"}
              </button>
            )}
            {s.status === "live" && <NotifyMembersButton slipId={s.id} />}
            <button
              className="btn ghost btn-sm admin-delete-btn"
              onClick={() => window.confirm("Delete this winning slip for good?") && act(() => deleteWinningSlip(s.id))}
            >
              Delete
            </button>
          </div>
        </div>
      </div>
    );
  }

  return (
    <div>
      <div className="admin-header">
        <div>
          <h1 style={{ fontSize: 22, margin: 0 }}>Winning slips</h1>
          <p style={{ fontSize: 13, color: "var(--text-secondary)", margin: "4px 0 0" }}>
            Won SportyBet slips on the public home page, every member's Dashboard and AI Picks. Yours go live as soon
            as you post them; members' wait for your review below. A new live slip pops up once for every member and
            stays as a Dashboard banner until they open it; "Notify members" also emails the members who used the site
            in the last 14 days.
          </p>
        </div>
      </div>

      {error && <p className="auth-error" style={{ marginTop: 12 }}>{error}</p>}

      {pending.length > 0 && (
        <section className="wins-review">
          <h2 style={{ fontSize: 17 }}>Waiting for review ({pending.length})</h2>
          <p className="setting-note">
            Check it's a real won ticket and that nothing private is showing (balance, phone number, user ID) before
            approving.
          </p>
          <div className="wins-admin-list">{pending.map(item)}</div>
        </section>
      )}

      <WinningSlipForm submitLabel="Post winning slip" onSubmit={(body) => postWinningSlip(body).then(load)} />

      <div className="wins-admin-list">
        {slips !== null && others.length === 0 && <p className="meta">Nothing posted yet.</p>}
        {others.map(item)}
      </div>
    </div>
  );
}
