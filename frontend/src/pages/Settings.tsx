import { useEffect, useMemo, useState } from "react";
import { checkBettingSites, fetchSettings, fetchSystemStatus, saveSettings, sendTestEmail, testGithubConnection, testHubtelKeys, testTelegramChannel } from "../api";
import { ACCENT_PROFILES } from "../lib/accentProfiles";
import { CopyButton } from "../components/CopyButton";
import { ErrorState } from "../components/ErrorState";
import { MARKET_PRESETS } from "./Markets";
import type { BettingSiteCheck, HubtelKeyCheck, SettingSpec, SettingsPayload, SystemStatus } from "../types";

type Draft = Record<string, string | number | boolean>;

/** Groups in the order an operator actually needs them: turn email on, set
 *  how access works, make it look right, and only then touch the model. */
const GROUP_ORDER = [
  "data", "email", "access", "payments", "automation", "social", "appearance", "notice", "picks", "markets", "model", "betcode",
  "assistant",
];

const GROUP_NOTES: Record<string, string> = {
  data:
    "Optional. openfootball supplies the history for free and without limits; a key here is spent only on what it cannot do — European competitions, lineups, injuries and market odds.",
  email:
    "Leave the host blank to keep email off — access codes still work, you just send them yourself.",
  access: "Defaults for issuing codes, and whether new people can sign up at all.",
  payments:
    "Lets members pay with mobile money or card through Hubtel. Nothing shows until it's switched on and the credentials are filled in. Admin-issued access codes keep working either way.",
  automation:
    "GitHub's own schedule starts the daily refresh hours late. With this on, this server starts it on time instead (06:00 UTC daily, plus the weekly retrain on Mondays at 03:00 UTC). GitHub's schedule stays on as a backup and skips a run this server already started. Every start is recorded in the Activity Log.",
  social:
    "Free followers for the site: a bot posts the home page's free picks to your Telegram channel and, once the games are over, how they did -- each with a link back here. To set up: in Telegram, message @BotFather, send /newbot and copy the token it gives you; create a public channel; add the bot to the channel as an admin that can post messages. Then enter the token and the channel's @username below, save, and send a test message.",
  appearance: "Theme and accent color for the whole platform -- there's no per-user override.",
  notice: "A dismissible banner shown on the Dashboard to every signed-in account — for an outage, a new league going live, or anything else worth a heads-up.",
  picks: "Feature outcomes from a match's Markets tab to promote them on every Dashboard.",
  markets: "Which coupon tab the Betting Markets page opens on for everyone, before they pick a different one themselves.",
  model:
    "Only a fallback. Once a league has been backtested, its weights are fitted from that league's own validation data and those are used instead — these apply to leagues that haven't been trained yet.",
  betcode:
    "AI Generation picks by model probability alone, never a bookmaker price — these are just its defaults for that search.",
  assistant:
    "Off by default — Guda's answers already come straight from this system's own data. Turning this on does two things: it rewrites the phrasing of an answer already composed (never shown a fact it wasn't already given), and it lets Guda answer basic questions the grounded system can't match to anything, instead of only ever handing back a capability menu — both are clearly labeled in the chat either way. Google AI Studio's Gemini API has a genuine free tier if you want to try it — get a key at aistudio.google.com/apikey. Separately, Smart mode (Claude) lets Claude work out each question and look up exactly the data it needs; it bills your Anthropic account per question, so set the daily limits below it.",
};

function relative(iso: string | null): string {
  if (!iso) return "never";
  const then = new Date(iso).getTime();
  const hours = (Date.now() - then) / 3_600_000;
  if (hours < 1) return "just now";
  if (hours < 24) return `${Math.round(hours)}h ago`;
  return `${Math.round(hours / 24)}d ago`;
}

/** The addresses Hubtel's certification tool needs, built from the SAVED Public API URL so they can be copied
 * rather than typed. Warns when the saved value could never be reached by Hubtel (not https, a port, localhost
 * or a bare IP) -- the usual cause of "connection refused" in their tester. */
function HubtelAddresses({ apiBase, dirty }: { apiBase: string; dirty: boolean }) {
  const base = apiBase.trim().replace(/\/+$/, "");
  const host = base.replace(/^https?:\/\//, "");
  const problem = !base
    ? "Set the Public API URL above and save, and the addresses to give Hubtel appear here."
    : !/^https:\/\//.test(base)
      ? "The Public API URL must start with https://"
      : /^(localhost|127\.|\d+\.\d+\.\d+\.\d+)/.test(host) || /:\d+(\/|$)/.test(host) || host.includes("/")
        ? "The Public API URL must be a plain https address: no localhost, IP number, port or path (Hubtel can't reach those)."
        : null;
  const callback = `${base}/api/payments/hubtel/callback`;
  const probe = `${base}/hubtel/certification/orders/<ClientReference>`;
  return (
    <div style={{ marginTop: 14 }}>
      <h4 style={{ margin: "0 0 6px" }}>Addresses to give Hubtel</h4>
      <p className="setting-help" style={{ margin: "0 0 8px" }}>
        Built from the saved Public API URL{dirty ? " (save your changes first, these use what is saved)" : ""}.
      </p>
      {problem && <p className="auth-error" role="alert" style={{ margin: "0 0 8px" }}>{problem}</p>}
      {base && (
        <div style={{ display: "grid", gap: 8 }}>
          <div>
            <div className="setting-help">Callback URL (payment notifications)</div>
            <div style={{ display: "flex", gap: 10, alignItems: "center", flexWrap: "wrap" }}>
              <code style={{ wordBreak: "break-all" }}>{callback}</code>
              <CopyButton text={callback} label="Copy" />
            </div>
          </div>
          <div>
            <div className="setting-help">Certification probe (Hubtel calls this itself; needs the switch above on)</div>
            <code style={{ wordBreak: "break-all" }}>{probe}</code>
          </div>
        </div>
      )}
    </div>
  );
}

export function Settings() {
  const [payload, setPayload] = useState<SettingsPayload | null>(null);
  const [status, setStatus] = useState<SystemStatus | null>(null);
  const [draft, setDraft] = useState<Draft>({});
  const [error, setError] = useState<string | null>(null);
  const [saved, setSaved] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);
  const [testing, setTesting] = useState(false);
  const [testResult, setTestResult] = useState<string | null>(null);
  const [githubTesting, setGithubTesting] = useState(false);
  const [telegramTesting, setTelegramTesting] = useState(false);
  const [telegramResult, setTelegramResult] = useState<{ ok: boolean; detail: string } | null>(null);
  const [githubResult, setGithubResult] = useState<{ ok: boolean; detail: string } | null>(null);
  const [hubtelTesting, setHubtelTesting] = useState(false);
  const [hubtelResult, setHubtelResult] = useState<HubtelKeyCheck | null>(null);
  const [hubtelError, setHubtelError] = useState<string | null>(null);
  const [siteChecks, setSiteChecks] = useState<BettingSiteCheck[] | null>(null);
  const [checkingSites, setCheckingSites] = useState(false);
  const [siteCheckError, setSiteCheckError] = useState<string | null>(null);

  async function handleCheckSites() {
    setCheckingSites(true);
    setSiteCheckError(null);
    try {
      setSiteChecks(await checkBettingSites());
    } catch (e) {
      setSiteCheckError(String(e instanceof Error ? e.message : e));
    } finally {
      setCheckingSites(false);
    }
  }

  function load() {
    fetchSettings()
      .then((p) => {
        setPayload(p);
        setDraft({});
      })
      .catch((e) => setError(String(e instanceof Error ? e.message : e)));
    fetchSystemStatus()
      .then(setStatus)
      .catch(() => setStatus(null));
  }

  useEffect(load, []);

  const dirty = useMemo(() => Object.keys(draft).length > 0, [draft]);

  function valueOf(spec: SettingSpec): string | number | boolean {
    if (spec.key in draft) return draft[spec.key];
    return payload?.values[spec.key] ?? "";
  }

  async function handleSave() {
    setBusy(true);
    setError(null);
    setSaved(null);
    try {
      const next = await saveSettings({ values: draft });
      setPayload(next);
      setDraft({});
      setSaved(`Saved ${Object.keys(draft).length} change${Object.keys(draft).length === 1 ? "" : "s"}.`);
      fetchSystemStatus().then(setStatus).catch(() => {});
    } catch (e) {
      setError(String(e instanceof Error ? e.message : e));
    } finally {
      setBusy(false);
    }
  }

  async function handleReset(key: string) {
    setBusy(true);
    setError(null);
    try {
      const next = await saveSettings({ reset: [key] });
      setPayload(next);
      setDraft((d) => {
        const { [key]: _drop, ...rest } = d;
        return rest;
      });
    } catch (e) {
      setError(String(e instanceof Error ? e.message : e));
    } finally {
      setBusy(false);
    }
  }

  async function handleTestEmail() {
    setTesting(true);
    setTestResult(null);
    try {
      const result = await sendTestEmail();
      setTestResult(result.detail);
    } catch (e) {
      setTestResult(String(e instanceof Error ? e.message : e));
    } finally {
      setTesting(false);
    }
  }

  async function handleTestHubtel() {
    setHubtelTesting(true);
    setHubtelResult(null);
    setHubtelError(null);
    try {
      setHubtelResult(await testHubtelKeys());
    } catch (e) {
      setHubtelError(String(e instanceof Error ? e.message : e));
    } finally {
      setHubtelTesting(false);
    }
  }

  async function handleTestTelegram() {
    setTelegramTesting(true);
    setTelegramResult(null);
    try {
      setTelegramResult(await testTelegramChannel());
    } catch (err) {
      setTelegramResult({ ok: false, detail: err instanceof Error ? err.message : String(err) });
    } finally {
      setTelegramTesting(false);
    }
  }

  async function handleTestGithub() {
    setGithubTesting(true);
    setGithubResult(null);
    try {
      setGithubResult(await testGithubConnection());
    } catch (e) {
      setGithubResult({ ok: false, detail: String(e instanceof Error ? e.message : e) });
    } finally {
      setGithubTesting(false);
    }
  }

  if (error && !payload) return <ErrorState message={error} />;
  if (!payload) return <p className="badge-neutral">Loading settings…</p>;

  function renderField(spec: SettingSpec) {
    const current = valueOf(spec);
    const overridden = payload!.overridden.includes(spec.key);
    const set = (v: string | number | boolean) => setDraft((d) => ({ ...d, [spec.key]: v }));

    return (
      <label key={spec.key} className="setting-field">
        <span className="setting-label">
          {spec.label}
          {overridden && (
            <button type="button" className="setting-reset" onClick={() => handleReset(spec.key)} disabled={busy}>
              reset
            </button>
          )}
        </span>

        {spec.kind === "bool" ? (
          <input type="checkbox" checked={Boolean(current)} onChange={(e) => set(e.target.checked)} />
        ) : spec.key === "default_market_tab" ? (
          <select value={String(current)} onChange={(e) => set(e.target.value)}>
            {MARKET_PRESETS.map((t) => (
              <option key={t.key} value={t.key}>
                {t.label}
              </option>
            ))}
          </select>
        ) : spec.kind === "choice" ? (
          <select value={String(current)} onChange={(e) => set(e.target.value)}>
            {spec.choices.map((c) => (
              <option key={c} value={c}>
                {c}
              </option>
            ))}
          </select>
        ) : spec.key === "default_accent" ? (
          <select value={String(current)} onChange={(e) => set(e.target.value)}>
            {ACCENT_PROFILES.map((a) => (
              <option key={a.id} value={a.id}>
                {a.label}
              </option>
            ))}
          </select>
        ) : (
          <input
            type={spec.secret ? "password" : spec.kind === "int" || spec.kind === "float" ? "number" : "text"}
            step={spec.kind === "float" ? "0.01" : undefined}
            min={spec.minimum ?? undefined}
            max={spec.maximum ?? undefined}
            value={String(current)}
            placeholder={spec.secret && payload!.secrets_set[spec.key] ? "unchanged" : ""}
            onChange={(e) => set(spec.kind === "int" || spec.kind === "float" ? e.target.value : e.target.value)}
          />
        )}

        {spec.help && <span className="setting-help">{spec.help}</span>}
      </label>
    );
  }

  return (
    <div>
      <div className="section-header">
        <h2>Settings</h2>
        <span className="meta">
          {payload.overridden.length} of {payload.specs.length} customised
        </span>
      </div>

      {status && (
        <div className="card card-pad" style={{ marginBottom: 20 }}>
          <h3 style={{ marginTop: 0 }}>System status</h3>
          <div className="status-grid">
            <StatusTile
              label="Database"
              value={status.database_reachable ? "Reachable" : "Unreachable"}
              ok={status.database_reachable}
            />
            <StatusTile
              label="Trained models"
              value={status.model_files.length ? `${status.model_files.length} file(s)` : "None"}
              detail={status.models_built_at ? `built ${relative(status.models_built_at)}` : "run a retrain"}
              ok={status.model_files.length > 0}
            />
            <StatusTile
              label="Email"
              value={status.email_configured ? "Configured" : "Off"}
              detail={status.email_configured ? undefined : "codes are copied by hand"}
              ok={status.email_configured}
              neutralWhenOff
            />
            <StatusTile label="Matches" value={status.matches.toLocaleString()} detail={`${status.leagues.length} leagues`} ok />
            <StatusTile
              label="Predictions"
              value={status.predictions.toLocaleString()}
              detail={`updated ${relative(status.latest_prediction_at)}`}
              ok={status.predictions > 0}
            />
            <StatusTile
              label="Upcoming fixtures"
              value={status.upcoming_fixtures.toLocaleString()}
              ok={status.upcoming_fixtures > 0}
            />
            <StatusTile label="Members" value={String(status.users)} detail={`${status.active_grants} with access`} ok />
            <StatusTile
              label="Unredeemed codes"
              value={String(status.unredeemed_codes)}
              ok
              neutralWhenOff
            />
          </div>
        </div>
      )}

      <div className="card card-pad" style={{ marginBottom: 20 }}>
        <h3 style={{ marginTop: 0 }}>Betting sites</h3>
        <p className="setting-note">
          Booking codes need this server to reach each betting site. Some Nigerian and Ghanaian sites refuse
          visitors from outside their country, and this server may not be in yours. Checks each site once, as
          itself -- no disguise, no getting around blocks.
        </p>
        <button type="button" className="btn btn-secondary" onClick={handleCheckSites} disabled={checkingSites}>
          {checkingSites ? "Checking..." : "Check betting sites from this server"}
        </button>
        {siteCheckError && <span className="auth-error">{siteCheckError}</span>}
        {siteChecks && (
          <div className="status-grid" style={{ marginTop: 14 }}>
            {siteChecks.map((c) => (
              <StatusTile
                key={c.url}
                label={c.name}
                value={c.reachable ? "Reachable" : "Not reachable"}
                detail={c.note}
                ok={c.reachable}
              />
            ))}
          </div>
        )}
      </div>

      {GROUP_ORDER.filter((g) => payload.specs.some((s) => s.group === g)).map((group) => (
        <div className="card card-pad" style={{ marginBottom: 20 }} key={group}>
          <h3 style={{ marginTop: 0 }}>{payload.groups[group] ?? group}</h3>
          {GROUP_NOTES[group] && <p className="setting-note">{GROUP_NOTES[group]}</p>}

          <div className="settings-grid">{payload.specs.filter((s) => s.group === group).map(renderField)}</div>

          {group === "payments" && <HubtelAddresses apiBase={String(payload.values["public_api_url"] ?? "")} dirty={dirty} />}

          {group === "payments" && (
            <div style={{ marginTop: 14 }}>
              <div style={{ display: "flex", alignItems: "center", gap: 12, flexWrap: "wrap" }}>
                <button type="button" className="btn btn-secondary" onClick={handleTestHubtel} disabled={hubtelTesting || dirty}>
                  {hubtelTesting ? "Checking…" : "Check Hubtel keys"}
                </button>
                {dirty && <span className="setting-help">Save your changes first — the check uses what's saved.</span>}
                {hubtelError && <span className="auth-error" role="alert">{hubtelError}</span>}
              </div>
              {hubtelResult && (
                <div role="status" style={{ marginTop: 10 }}>
                  <p className={hubtelResult.ok ? "setting-help" : "auth-error"} style={{ margin: "0 0 6px" }}>
                    {hubtelResult.detail}
                  </p>
                  <p className="setting-help" style={{ margin: 0 }}>
                    What this server has saved (compare with Hubtel's dashboard): API ID {hubtelResult.api_id_hint} · API
                    secret {hubtelResult.secret_hint} · merchant account {hubtelResult.merchant_account}
                  </p>
                </div>
              )}
            </div>
          )}

          {group === "automation" && (
            <div style={{ marginTop: 14, display: "flex", alignItems: "center", gap: 12, flexWrap: "wrap" }}>
              <button type="button" className="btn btn-secondary" onClick={handleTestGithub} disabled={githubTesting || dirty}>
                {githubTesting ? "Checking…" : "Check GitHub connection"}
              </button>
              {dirty && <span className="setting-help">Save your changes first — the check uses what's saved.</span>}
              {githubResult && (
                <span className={githubResult.ok ? "setting-help" : "auth-error"} role="status">
                  {githubResult.detail}
                </span>
              )}
            </div>
          )}

          {group === "social" && (
            <div style={{ marginTop: 14, display: "flex", alignItems: "center", gap: 12, flexWrap: "wrap" }}>
              <button type="button" className="btn btn-secondary" onClick={handleTestTelegram} disabled={telegramTesting || dirty}>
                {telegramTesting ? "Sending…" : "Send a test message"}
              </button>
              {dirty && <span className="setting-help">Save your changes first — the test uses what's saved.</span>}
              {telegramResult && (
                <span className={telegramResult.ok ? "setting-help" : "auth-error"} role="status">
                  {telegramResult.detail}
                </span>
              )}
            </div>
          )}

          {group === "email" && (
            <div style={{ marginTop: 14, display: "flex", alignItems: "center", gap: 12, flexWrap: "wrap" }}>
              <button type="button" className="btn btn-secondary" onClick={handleTestEmail} disabled={testing || dirty}>
                {testing ? "Sending…" : "Send test email to myself"}
              </button>
              {dirty && <span className="setting-help">Save your changes first — the test uses what's saved.</span>}
              {testResult && <span className="setting-help">{testResult}</span>}
            </div>
          )}
        </div>
      ))}

      <div className="settings-actions">
        <button className="btn" onClick={handleSave} disabled={!dirty || busy}>
          {busy ? "Saving…" : dirty ? `Save ${Object.keys(draft).length} change${Object.keys(draft).length === 1 ? "" : "s"}` : "No changes"}
        </button>
        {dirty && (
          <button className="btn btn-secondary" onClick={() => setDraft({})} disabled={busy}>
            Discard
          </button>
        )}
        {saved && <span className="setting-help">{saved}</span>}
        {error && <span className="auth-error">{error}</span>}
      </div>
    </div>
  );
}

function StatusTile({
  label,
  value,
  detail,
  ok,
  neutralWhenOff,
}: {
  label: string;
  value: string;
  detail?: string;
  ok: boolean;
  neutralWhenOff?: boolean;
}) {
  const tone = ok ? "ok" : neutralWhenOff ? "neutral" : "warn";
  return (
    <div className={`status-tile status-tile-${tone}`}>
      <span className="status-tile-label">{label}</span>
      <span className="status-tile-value">{value}</span>
      {detail && <span className="status-tile-detail">{detail}</span>}
    </div>
  );
}
