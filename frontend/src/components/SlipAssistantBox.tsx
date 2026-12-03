import { useEffect, useState } from "react";
import { askSlipAssistant, fetchSlipAssistantAvailable } from "../api";
import type { SlipAssistantCurrent, SlipAssistantResult } from "../types";

const EXAMPLES = [
  "12 safe goals games from the Premier League on Saturday",
  "Arsenal and Chelsea games this week, double chance",
  "A 20 odds slip",
  "A long mixed accumulator, 20 games, this weekend",
];

// Once there is a slip on screen the box works on it: these change it instead of starting over.
const FOLLOW_UPS = ["Make it safer", "Add 3 more games", "Different games", "Only the Premier League"];

/** "Describe your slip": a member types what they want, in their own words, and the AI reads it into the
 * form's settings. It only fills in settings -- the page then builds the slip from our own data exactly as the
 * form does. With a slip on screen it also takes follow-ups ("make it safer", "drop Arsenal", "another one"),
 * and when it can't tell what is wanted it asks, or says what it can do, instead of guessing. Hidden when no AI
 * provider is set up, so the form is never worse for it. */
export function SlipAssistantBox({
  busy,
  hasSlip,
  getCurrent,
  onResult,
}: {
  /** The page is already building a slip. */
  busy: boolean;
  /** A slip is on screen, so follow-ups apply to it. */
  hasSlip: boolean;
  /** The settings on screen now, sent with a follow-up. */
  getCurrent: () => SlipAssistantCurrent | null;
  /** Applies the settings and builds the slip (or repeats it); resolves when that is done. Called only when
   * there is something to build. */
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

  async function submit(override?: string) {
    const request = (override ?? text).trim();
    if (!request || reading || busy) return;
    setReading(true);
    setError(null);
    setLast(null);
    try {
      const result = await askSlipAssistant(request, hasSlip ? getCurrent() : null);
      setLast(result);
      if (result.intent === "build" || result.intent === "refine" || result.intent === "again") {
        await onResult(result);
        setText("");
      }
    } catch (e) {
      setError(String(e instanceof Error ? e.message : e));
    } finally {
      setReading(false);
    }
  }

  const askedBack = last && (last.intent === "question" || last.intent === "other");
  const chips = hasSlip ? FOLLOW_UPS : EXAMPLES;

  return (
    <div className="card card-pad slip-assistant" style={{ marginBottom: 20 }}>
      <div className="meta" style={{ marginBottom: 10 }}>
        {hasSlip ? "Change this slip, or describe a new one" : "Describe your slip"}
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
          placeholder={
            hasSlip ? "e.g. make it safer, drop Arsenal, add 3 more games" : "e.g. 12 safe goals games from the Premier League on Saturday"
          }
          aria-label={hasSlip ? "Change the slip, or describe a new one" : "Describe the slip you want"}
          style={{ flex: "1 1 260px", minWidth: 0 }}
          disabled={reading}
        />
        <button type="submit" className="btn" disabled={!text.trim() || reading || busy}>
          {reading ? "Reading..." : hasSlip ? "Go" : "Build it"}
        </button>
      </form>
      <div style={{ display: "flex", gap: 8, flexWrap: "wrap", marginTop: 10 }}>
        {chips.map((ex) => (
          <button
            key={ex}
            type="button"
            className="filter-chip"
            style={{ maxWidth: "100%", whiteSpace: "normal", textAlign: "left" }}
            // A follow-up is one tap: it changes the slip straight away. An example only fills the box.
            onClick={() => (hasSlip ? void submit(ex) : setText(ex))}
            disabled={reading || busy}
          >
            {ex}
          </button>
        ))}
      </div>
      {askedBack && (
        <p className="setting-note" style={{ marginTop: 10, marginBottom: 0 }} role="status">
          {last.reply}
        </p>
      )}
      {last && !askedBack && (
        <p className="setting-note" style={{ marginTop: 10, marginBottom: 0 }} role="status">
          {last.summary ? <>I set: <strong>{last.summary}</strong>. </> : null}
          {last.notes.map((n) => (
            <span key={n} style={{ display: "block" }}>{n}</span>
          ))}
        </p>
      )}
      {askedBack && last.notes.length > 0 && (
        <p className="setting-note" style={{ marginTop: 6, marginBottom: 0 }}>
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
