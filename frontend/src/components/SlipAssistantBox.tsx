import { useEffect, useState } from "react";
import { askSlipAssistant, fetchSlipAssistantAvailable } from "../api";
import type { SlipAssistantResult } from "../types";

const EXAMPLES = [
  "12 safe goals games from the Premier League on Saturday",
  "A long mixed accumulator, 20 games, next 3 days",
  "5 likely games, double chance, La Liga",
];

/** "Describe your slip": a member types what they want and the AI reads it
 * into the form's settings. It only fills in settings -- the page then builds
 * the slip from our own data exactly as the form does. Hidden when no AI
 * provider is set up, so the form is never worse for it. */
export function SlipAssistantBox({
  busy,
  onResult,
}: {
  /** The page is already building a slip, or the member is out of runs. */
  busy: boolean;
  /** Applies the settings and builds the slip; resolves when that is done. */
  onResult: (result: SlipAssistantResult) => Promise<void>;
}) {
  const [available, setAvailable] = useState(false);
  const [text, setText] = useState("");
  const [reading, setReading] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [last, setLast] = useState<SlipAssistantResult | null>(null);

  useEffect(() => {
    let cancelled = false;
    fetchSlipAssistantAvailable()
      .then((r) => !cancelled && setAvailable(r.available))
      .catch(() => !cancelled && setAvailable(false));
    return () => {
      cancelled = true;
    };
  }, []);

  if (!available) return null;

  async function submit() {
    const request = text.trim();
    if (!request || reading || busy) return;
    setReading(true);
    setError(null);
    setLast(null);
    try {
      const result = await askSlipAssistant(request);
      setLast(result);
      await onResult(result);
    } catch (e) {
      setError(String(e instanceof Error ? e.message : e));
    } finally {
      setReading(false);
    }
  }

  return (
    <div className="card card-pad slip-assistant" style={{ marginBottom: 20 }}>
      <div className="meta" style={{ marginBottom: 10 }}>
        Describe your slip
      </div>
      <form
        onSubmit={(e) => {
          e.preventDefault();
          void submit();
        }}
        style={{ display: "flex", gap: 10, flexWrap: "wrap" }}
      >
        <input
          type="text"
          value={text}
          maxLength={400}
          onChange={(e) => setText(e.target.value)}
          placeholder="e.g. 12 safe goals games from the Premier League on Saturday"
          aria-label="Describe the slip you want"
          style={{ flex: "1 1 260px", minWidth: 0 }}
          disabled={reading}
        />
        <button type="submit" className="btn" disabled={!text.trim() || reading || busy}>
          {reading ? "Reading..." : "Build it"}
        </button>
      </form>
      <div style={{ display: "flex", gap: 8, flexWrap: "wrap", marginTop: 10 }}>
        {EXAMPLES.map((ex) => (
          <button
            key={ex}
            type="button"
            className="filter-chip"
            style={{ maxWidth: "100%", whiteSpace: "normal", textAlign: "left" }}
            onClick={() => setText(ex)}
            disabled={reading}
          >
            {ex}
          </button>
        ))}
      </div>
      {last && (
        <p className="setting-note" style={{ marginTop: 10, marginBottom: 0 }} role="status">
          {last.summary ? <>I set: <strong>{last.summary}</strong>. </> : null}
          {last.notes.map((n) => (
            <span key={n} style={{ display: "block" }}>{n}</span>
          ))}
        </p>
      )}
      {error && (
        <p className="setting-note" style={{ marginTop: 10, marginBottom: 0, color: "var(--danger, #e5484d)" }} role="alert">
          {error}
        </p>
      )}
      <p className="setting-note" style={{ marginTop: 10, marginBottom: 0 }}>
        The AI only reads your request and fills in the settings below. The games themselves are still chosen
        from our model's numbers, and it can't promise a win.
      </p>
    </div>
  );
}
