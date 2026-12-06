import { Fragment, useEffect, useMemo, useState } from "react";
import { useSearchParams } from "react-router-dom";
import { fetchAdminUsers, fetchAuditLog } from "../api";
import type { AdminUser, AuditLogEntry } from "../types";
import { ErrorState } from "../components/ErrorState";
import { SlipAssistantReport } from "../components/SlipAssistantReport";

export const ACTION_LABELS: Record<string, string> = {
  "account.registered": "registered",
  "account.login": "signed in",
  "account.login_failed": "sign-in failed",
  "account.login_blocked": "sign-in blocked (suspended)",
  "account.password_changed": "password changed",
  "account.profile_updated": "profile updated",
  "user.suspended": "suspended",
  "user.reinstated": "reinstated",
  "user.promoted": "promoted to admin",
  "user.demoted": "admin revoked",
  "access_code.created": "access code generated",
  "access_code.revoked": "access code revoked",
  "access_code.redeemed": "access code redeemed",
  "access_code.redeem_failed": "access code redemption failed",
  "access_code.resent": "access code resent",
  "access_code.revealed": "access code revealed",
  "access_grant.extended": "access extended",
  "access_grant.revoked": "access revoked",
  "payment.rechecked_by_admin": "payment checked with Hubtel by an admin",
  "payment.callback_received": "payment callback received from Hubtel",
  "referral.bonus_granted": "referral bonus granted",
  "booking_code.generated": "booking code generated",
  "ai_generation.search": "built a slip (AI Generation)",
  "ai_generation.random": "built a random slip",
  "slip_assistant.request": "described a slip to the assistant",
  "pick.explained": "asked why a pick",
  "chat.asked": "asked Guda a question",
  "match.viewed": "opened a match",
  "selection.saved": "saved a selection",
  "betcode.shared": "slip shared by link",
  "automation.refresh_started": "daily refresh started on GitHub",
  "automation.refresh_already_running": "daily refresh already running on GitHub",
  "automation.refresh_failed": "daily refresh couldn't be started",
  "automation.retrain_started": "weekly retrain started on GitHub",
  "automation.retrain_already_running": "weekly retrain already running on GitHub",
  "automation.retrain_failed": "weekly retrain couldn't be started",
  "settings.updated": "settings changed",
  "match.live_cleared": "live events cleared",
  "featured_pick.created": "guda pick created",
  "featured_pick.updated": "guda pick updated",
  "featured_pick.removed": "guda pick removed",
  "featured_pick.result_set": "guda pick result set",
  "admin_pick.created": "admin pick created",
  "admin_pick.updated": "admin pick updated",
  "admin_pick.removed": "admin pick removed",
  "admin_pick.result_set": "admin pick result set",
  "winning_slip.posted": "winning slip posted",
  "winning_slip.updated": "winning slip updated",
  "winning_slip.removed": "winning slip removed",
  "winning_slip.shared": "winning slip shared for review",
  "winning_slip.withdrawn": "winning slip withdrawn",
};

const PAGE_SIZE = 50;

/** The groups an admin reads the log by. "usage" is what members do with the product. */
const CATEGORIES: { key: string; label: string; hint: string }[] = [
  { key: "all", label: "Everything", hint: "Every recorded event" },
  { key: "usage", label: "What members do", hint: "Slips built, matches opened, questions asked, picks explained, codes generated" },
  { key: "accounts", label: "Sign-ins & accounts", hint: "Registrations, sign-ins, failed sign-ins, password and profile changes" },
  { key: "payments", label: "Payments & access", hint: "Payments, access codes and grants, referral bonuses" },
  { key: "admin", label: "Admin actions", hint: "Settings, picks, users and automation run by an admin" },
];

/** A plain sentence for the entries that record a member using the product; anything else falls back to the raw detail. */
function describe(entry: AuditLogEntry): string | null {
  const d = (entry.detail ?? {}) as Record<string, unknown>;
  const s = (v: unknown) => (v === null || v === undefined || v === "" ? null : String(v));
  switch (entry.action) {
    case "ai_generation.search":
      return `${s(d.legs) ?? 0} game${d.legs === 1 ? "" : "s"} (asked for up to ${s(d.max_legs) ?? "?"}) · ${s(d.style) ?? "standard"} · markets: ${s(d.markets) ?? "--"} · leagues: ${s(d.leagues) ?? "--"}`;
    case "ai_generation.random":
      return `${s(d.legs) ?? 0} games`;
    case "slip_assistant.request":
      return d.understood
        ? `understood: ${s(d.summary) ?? "--"}${d.provider ? ` · read by ${s(d.provider)}${typeof d.ms === "number" && d.provider !== "cache" ? ` in ${(d.ms / 1000).toFixed(1)}s` : ""}` : ""}`
        : "couldn't be read";
    case "pick.explained":
      return `${s(d.market) ?? "?"}: ${s(d.selection) ?? "?"} (match ${s(d.match_id) ?? "?"}, ${d.source === "ai" ? "AI-written" : "built-in"})`;
    case "chat.asked":
      return `about: ${s(d.topic) ?? "--"}${d.ai_phrased ? " (AI-phrased)" : ""}`;
    case "match.viewed":
      return s(d.match);
    case "selection.saved":
      return `${s(d.legs) ?? 0} pick${d.legs === 1 ? "" : "s"}`;
    case "booking_code.generated": {
      const sites = Array.isArray(d.sites) ? d.sites.join(", ") : s(d.sites);
      return `${s(d.legs) ?? 0} game${d.legs === 1 ? "" : "s"} · ${sites ?? "--"} · ${String(d.status ?? "--").replace(/_/g, " ")}`;
    }
    default:
      return null;
  }
}

/** One game on a slip a member built or booked, as recorded with the entry (see app.activity.games). */
interface LoggedGame {
  match: string;
  league?: string | null;
  kickoff?: string | null;
  market: string;
  selection: string;
  chance?: number | null;
  odds?: number | null;
}

function gamesOf(entry: AuditLogEntry): LoggedGame[] {
  const games = entry.detail?.games;
  return Array.isArray(games) ? (games as LoggedGame[]) : [];
}

/** The games themselves, under the entry's row: what the member was actually given. */
function GamesList({ games }: { games: LoggedGame[] }) {
  return (
    <ol className="admin-audit-games">
      {games.map((g, i) => (
        <li key={i}>
          <strong>{g.match}</strong>
          <span className="meta">
            {[g.league, g.kickoff ? new Date(g.kickoff).toLocaleString() : null].filter(Boolean).join(" · ")}
          </span>
          <span>
            {g.market}: <strong>{g.selection}</strong>
            {typeof g.chance === "number" && ` · ${Math.round(g.chance * 100)}%`}
            {typeof g.odds === "number" && ` · @ ${g.odds.toFixed(2)}`}
          </span>
        </li>
      ))}
    </ol>
  );
}

/** The full audit trail, filtered and paginated server-side -- the record
 * AdminUsers' old embedded widget only ever showed the most recent 100 rows
 * of, unfiltered. ``user_id`` filters by either side of a row (actor or
 * target -- see the backend endpoint's own docstring for why that's one
 * filter, not two), so picking a user shows both what they did and what was
 * done to them.
 *
 * Two new action types live here alongside the long-standing ones:
 * access_code.redeem_failed (a rejected redemption attempt -- invalid,
 * expired, already used, or at its limit) and booking_code.generated
 * (every AI Generation booking-code request) -- usage activity that
 * previously left no trace at all.
 */
export function ActivityLog() {
  const [users, setUsers] = useState<AdminUser[] | null>(null);
  const [entries, setEntries] = useState<AuditLogEntry[] | null>(null);
  const [total, setTotal] = useState(0);
  const [page, setPage] = useState(0);
  // "View activity" on the Users page links here with ?user=<id>.
  const [params, setParams] = useSearchParams();
  const [userId, setUserId] = useState(params.get("user") ?? "all");
  const [category, setCategory] = useState(params.get("category") ?? "all");
  const [action, setAction] = useState("all");
  const [since, setSince] = useState("");
  const [until, setUntil] = useState("");
  const [search, setSearch] = useState("");
  const [error, setError] = useState<string | null>(null);
  // Entries whose games are shown (slips built, random slips, booked codes).
  const [openGames, setOpenGames] = useState<Set<number>>(new Set());
  const toggleGames = (id: number) =>
    setOpenGames((prev) => {
      const next = new Set(prev);
      if (next.has(id)) next.delete(id);
      else next.add(id);
      return next;
    });

  useEffect(() => {
    fetchAdminUsers().then(setUsers).catch(() => setUsers([]));
  }, []);

  useEffect(() => {
    setError(null);
    // "until" is a day picked on a calendar, not a timestamp -- rolling it
    // forward to the start of the next day makes the filter inclusive of
    // the whole day the admin selected, matching what "to <date>" implies.
    const untilInclusive = until
      ? new Date(new Date(until).getTime() + 24 * 60 * 60 * 1000).toISOString()
      : undefined;
    fetchAuditLog({
      limit: PAGE_SIZE,
      offset: page * PAGE_SIZE,
      userId: userId === "all" ? undefined : Number(userId),
      action: action === "all" ? undefined : action,
      category: category === "all" ? undefined : category,
      since: since ? new Date(since).toISOString() : undefined,
      until: untilInclusive,
    })
      .then((p) => {
        setEntries(p.items);
        setTotal(p.total);
      })
      .catch((err) => setError(String(err instanceof Error ? err.message : err)));
  }, [page, userId, action, category, since, until]);

  const userEmailById = useMemo(() => {
    const map = new Map<number, string>();
    (users ?? []).forEach((u) => map.set(u.id, u.email));
    return map;
  }, [users]);

  function targetLabel(entry: AuditLogEntry): string {
    if (entry.target_user_id == null) return "--";
    return userEmailById.get(entry.target_user_id) ?? String(entry.target_user_id);
  }

  const visibleEntries = (entries ?? []).filter((entry) => {
    const q = search.trim().toLowerCase();
    if (!q) return true;
    return (
      (entry.actor_email ?? "").toLowerCase().includes(q) ||
      (entry.ip ?? "").toLowerCase().includes(q) ||
      targetLabel(entry).toLowerCase().includes(q) ||
      (ACTION_LABELS[entry.action] ?? entry.action).toLowerCase().includes(q)
    );
  });

  const actionOptions = Object.keys(ACTION_LABELS).sort((a, b) =>
    ACTION_LABELS[a].localeCompare(ACTION_LABELS[b])
  );
  const totalPages = Math.max(1, Math.ceil(total / PAGE_SIZE));

  function changeFilter(fn: () => void) {
    fn();
    setPage(0);
  }

  // Keep the address in step with the filters, so a member's trail can be bookmarked or shared with another admin.
  useEffect(() => {
    const next = new URLSearchParams();
    if (userId !== "all") next.set("user", userId);
    if (category !== "all") next.set("category", category);
    setParams(next, { replace: true });
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [userId, category]);

  if (error) return <ErrorState message={error} />;

  return (
    <div>
      <div className="section-header">
        <h2>Activity Log</h2>
        <span className="meta">
          Everything members and admins do: sign-ins and registrations, what members do with the product
          (slips built, matches opened, questions asked, picks explained), payments and access, and every
          admin action. It records what was done, not what was typed. Pick a member to see their whole trail.
        </span>
      </div>

      <SlipAssistantReport />

      <div className="filter-bar" style={{ marginBottom: 12 }} role="tablist" aria-label="Kind of activity">
        {CATEGORIES.map((c) => (
          <button
            key={c.key}
            type="button"
            role="tab"
            aria-selected={category === c.key}
            title={c.hint}
            className={`filter-chip${category === c.key ? " active" : ""}`}
            onClick={() => changeFilter(() => setCategory(c.key))}
          >
            {c.label}
          </button>
        ))}
      </div>

      <div className="card card-pad" style={{ marginBottom: 20 }}>
        <div
          className="auth-form"
          style={{ display: "grid", gridTemplateColumns: "repeat(auto-fit, minmax(160px, 1fr))", gap: 12 }}
        >
          <label>
            User
            <select value={userId} onChange={(e) => changeFilter(() => setUserId(e.target.value))}>
              <option value="all">Everyone</option>
              {(users ?? []).map((u) => (
                <option key={u.id} value={u.id}>
                  {u.email}
                </option>
              ))}
            </select>
          </label>
          <label>
            Action
            <select value={action} onChange={(e) => changeFilter(() => setAction(e.target.value))}>
              <option value="all">Every action</option>
              {actionOptions.map((a) => (
                <option key={a} value={a}>
                  {ACTION_LABELS[a]}
                </option>
              ))}
            </select>
          </label>
          <label>
            From
            <input type="date" value={since} onChange={(e) => changeFilter(() => setSince(e.target.value))} />
          </label>
          <label>
            To
            <input type="date" value={until} onChange={(e) => changeFilter(() => setUntil(e.target.value))} />
          </label>
          <label>
            Search this page
            <input
              type="search"
              placeholder="Actor, target, action or IP"
              value={search}
              onChange={(e) => setSearch(e.target.value)}
            />
          </label>
        </div>
      </div>

      <div className="card admin-table-wrapper">
        <table className="admin-table">
          <thead>
            <tr>
              <th>When</th>
              <th>Actor</th>
              <th>Action</th>
              <th>Target user</th>
              <th>IP address</th>
              <th>Detail</th>
            </tr>
          </thead>
          <tbody>
            {entries === null && (
              <tr>
                <td colSpan={6}>Loading...</td>
              </tr>
            )}
            {entries !== null && visibleEntries.length === 0 && (
              <tr>
                <td colSpan={6}>No entries match these filters.</td>
              </tr>
            )}
            {visibleEntries.map((entry) => {
              const games = gamesOf(entry);
              const open = openGames.has(entry.id);
              return (
              <Fragment key={entry.id}>
              <tr>
                <td>{new Date(entry.created_at).toLocaleString()}</td>
                <td>{entry.actor_email ?? "--"}</td>
                <td>{ACTION_LABELS[entry.action] ?? entry.action}</td>
                <td>{targetLabel(entry)}</td>
                <td>{entry.ip ?? "--"}</td>
                <td className="admin-audit-detail">
                  {describe(entry) ??
                    (entry.detail
                    ? Object.entries(entry.detail)
                        .filter(([k, v]) => k !== "games" && v !== null && v !== "")
                        .map(([k, v]) => `${k}: ${typeof v === "object" ? JSON.stringify(v) : v}`)
                        .join(", ") || "--"
                    : "--")}
                  {games.length > 0 && (
                    <button
                      type="button"
                      className="btn ghost admin-audit-games-toggle"
                      aria-expanded={open}
                      onClick={() => toggleGames(entry.id)}
                    >
                      {open ? "Hide games ▴" : `Show ${games.length} game${games.length === 1 ? "" : "s"} ▾`}
                    </button>
                  )}
                </td>
              </tr>
              {open && (
                <tr className="admin-audit-games-row">
                  <td colSpan={6}>
                    <GamesList games={games} />
                  </td>
                </tr>
              )}
              </Fragment>
              );
            })}
          </tbody>
        </table>
      </div>

      <div style={{ display: "flex", justifyContent: "space-between", alignItems: "center", marginTop: 12 }}>
        <span className="meta">
          {total === 0 ? "No entries" : `${page * PAGE_SIZE + 1}-${Math.min(total, (page + 1) * PAGE_SIZE)} of ${total}`}
        </span>
        <div style={{ display: "flex", gap: 8 }}>
          <button className="btn ghost" disabled={page === 0} onClick={() => setPage((p) => Math.max(0, p - 1))}>
            Previous
          </button>
          <button className="btn ghost" disabled={page + 1 >= totalPages} onClick={() => setPage((p) => p + 1)}>
            Next
          </button>
        </div>
      </div>
    </div>
  );
}
