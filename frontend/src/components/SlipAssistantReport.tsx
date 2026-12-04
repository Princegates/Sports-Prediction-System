import { useEffect, useState } from "react";
import { fetchSlipAssistantReport } from "../api";
import type { SlipAssistantReport as Report } from "../types";

const PERIODS = [7, 30, 90];

function pct(value: number | null): string {
  return value == null ? "--" : `${value.toFixed(value >= 10 ? 0 : 1)}%`;
}

/** How the slip assistant is doing, from what members do -- reading, whether they kept or changed the slip, and
 * how settled slips of each length did against what our numbers said. Super admin only (the endpoint is). */
export function SlipAssistantReport() {
  const [days, setDays] = useState(30);
  const [report, setReport] = useState<Report | null>(null);
  const [error, setError] = useState<string | null>(null);

  useEffect(() => {
    let cancelled = false;
    setError(null);
    fetchSlipAssistantReport(days)
      .then((r) => !cancelled && setReport(r))
      .catch((e) => !cancelled && setError(String(e instanceof Error ? e.message : e)));
    return () => {
      cancelled = true;
    };
  }, [days]);

  return (
    <div className="card card-pad" style={{ marginBottom: 20 }}>
      <div className="section-header" style={{ marginBottom: 12 }}>
        <h3 style={{ margin: 0 }}>Slip assistant</h3>
        <div className="filter-bar" role="tablist" aria-label="Period">
          {PERIODS.map((d) => (
            <button
              key={d}
              type="button"
              role="tab"
              aria-selected={days === d}
              className={`filter-chip${days === d ? " active" : ""}`}
              onClick={() => setDays(d)}
            >
              {d} days
            </button>
          ))}
        </div>
      </div>
      {error && <p className="setting-note">Couldn't load the report: {error}</p>}
      {report && (
        <>
          <div className="stat-grid" style={{ marginBottom: 14 }}>
            <div className="stat-tile">
              <div className="stat-tile-value">{report.requests}</div>
              <div className="stat-tile-label">Requests</div>
              <div className="stat-tile-hint">{pct(report.understood_pct)} understood</div>
            </div>
            <div className="stat-tile">
              <div className="stat-tile-value">{pct(report.changed_right_after_pct)}</div>
              <div className="stat-tile-label">Changed straight away</div>
              <div className="stat-tile-hint">
                Of {report.slips_built} slips built, changed or redone within 10 minutes. Lower is better.
              </div>
            </div>
            <div className="stat-tile">
              <div className="stat-tile-value">{pct(report.code_made_after_pct)}</div>
              <div className="stat-tile-label">Booking code made</div>
              <div className="stat-tile-hint">Within 30 minutes of a slip being built. Higher is better.</div>
            </div>
            <div className="stat-tile">
              <div className="stat-tile-value" style={{ fontSize: 17, lineHeight: 1.35 }}>
                {Object.keys(report.providers).length === 0
                  ? "--"
                  : Object.entries(report.providers).map(([p, n]) => (
                      <div key={p}>
                        {p} {n}
                      </div>
                    ))}
              </div>
              <div className="stat-tile-label">Who read the requests</div>
              <div className="stat-tile-hint">
                {Object.entries(report.median_ms).map(([p, ms]) => `${p}: ${(ms / 1000).toFixed(1)}s typical`).join(" · ") ||
                  "No timings yet"}
                . "cache" is a repeat answered from memory.
              </div>
            </div>
          </div>
          {report.results_by_length.length > 0 ? (
            <div className="predictions-table-wrapper">
              <table className="predictions-table">
                <thead>
                  <tr>
                    <th>Games on the slip</th>
                    <th>Settled slips</th>
                    <th>Won</th>
                    <th>Our numbers said</th>
                  </tr>
                </thead>
                <tbody>
                  {report.results_by_length.map((r) => (
                    <tr key={r.games}>
                      <td>{r.games}</td>
                      <td className="tabular-nums">{r.slips}</td>
                      <td className="tabular-nums">{pct(r.won_pct)}</td>
                      <td className="tabular-nums">{pct(r.predicted_pct)}</td>
                    </tr>
                  ))}
                </tbody>
              </table>
            </div>
          ) : (
            <p className="setting-note">No booking-code slips settled in this period yet.</p>
          )}
          <p className="setting-note" style={{ marginTop: 10 }}>
            If slips of a length win far less often than our numbers said, the chances are too generous there. Small
            counts swing a lot: read a row only once it has a few dozen slips.
          </p>
        </>
      )}
    </div>
  );
}
