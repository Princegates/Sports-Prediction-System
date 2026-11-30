import { Link } from "react-router-dom";
import { chanceLabel } from "../lib/odds";
import { Mascot } from "./Mascot";

/**
 * Heads-ups for risky AI Generation slips. They only inform: nothing here
 * disables a button, asks "are you sure?" or hides a result. A person who
 * understands the odds can carry on exactly as before.
 */

/** Below this combined chance a slip counts as high risk -- the same line
 * the result's own "High risk" tag uses (see lib/risk.riskOf). */
export const RISKY_BELOW = 0.2;
/** Below this, the wording gets stronger. */
export const VERY_RISKY_BELOW = 0.05;
/** Before generating we only know the worst case: every game at the lowest
 * chance allowed. These lines are where the settings alone start to warrant a
 * heads-up; the defaults (8 games at 65%+) stay quiet on purpose, or the
 * warning would become background noise nobody reads. */
const SETTINGS_WARN_BELOW = 0.02;
const SETTINGS_HIGH_BELOW = 0.001;
const MANY_LEGS = 10;
const VERY_MANY_LEGS = 15;
const LOW_CHANCE = 0.6;
const VERY_LOW_CHANCE = 0.45;

/** Guda pops up with the warning: the mascot springs in with an "!" badge and
 * a speech bubble opens beside it. Callers key it on the title, so a change of
 * strength (Risky -> Very risky) pops it again; reduced-motion users get it
 * still. */
function Notice({ tone, title, children }: { tone: "caution" | "high"; title: string; children: React.ReactNode }) {
  return (
    <div className={`risk-notice ${tone}`} role="status" aria-live="polite">
      <div className="risk-notice-guda">
        <Mascot pose={tone === "high" ? "sad" : "thinking"} size={56} />
        <span className="risk-notice-badge" aria-hidden="true">!</span>
      </div>
      <div className="risk-notice-bubble">
        <strong>Guda says: {title}</strong>
        {children}
      </div>
    </div>
  );
}

/** Shown with a generated slip, whenever its chance of winning is low. It
 * follows the slip as legs are removed, so it goes away if the slip stops
 * being a long shot. */
export function ResultRiskNotice({ legCount, probability }: { legCount: number; probability: number }) {
  if (legCount === 0 || probability >= RISKY_BELOW) return null;
  const veryRisky = probability < VERY_RISKY_BELOW;
  const title = veryRisky ? "Very risky slip" : "Risky slip";
  return (
    <Notice key={title} tone={veryRisky ? "high" : "caution"} title={title}>
      <p>
        For this slip to win, all {legCount} game{legCount === 1 ? "" : "s"} must win. We put the chance at{" "}
        <strong>{chanceLabel(probability)}</strong>, so {veryRisky ? "most slips like this lose" : "it will lose more often than it wins"}.
        You can still use it. Only stake money you can afford to lose.{" "}
        <Link to="/responsible">Read about playing responsibly</Link>
      </p>
    </Notice>
  );
}

/** Shown before generating, right where the number of games and the minimum
 * chance are picked (and again at Generate), as soon as the settings alone make
 * a long shot likely: many games, a low chance per game, or both together. */
export function SettingsRiskNotice({
  maxLegs,
  minProbability,
  canRaiseMinimum = true,
}: {
  maxLegs: number;
  minProbability: number;
  /** False where the member can't choose a minimum chance (Markets' Random select),
   * so the tip only suggests fewer games. */
  canRaiseMinimum?: boolean;
}) {
  const pct = Math.round(minProbability * 100);
  const worst = Math.pow(minProbability, maxLegs);
  const manyLegs = maxLegs >= MANY_LEGS;
  const lowChance = minProbability < LOW_CHANCE;
  const longShot = worst < SETTINGS_WARN_BELOW;
  if (!manyLegs && !lowChance && !longShot) return null;

  const high = maxLegs >= VERY_MANY_LEGS || minProbability < VERY_LOW_CHANCE || worst < SETTINGS_HIGH_BELOW;
  const title = high ? "Very risky settings" : "Risky settings";
  return (
    <Notice key={title} tone={high ? "high" : "caution"} title={title}>
      <ul>
        {manyLegs && (
          <li>
            <strong>{maxLegs} games</strong>: every single one has to win for the slip to pay. One loss and the whole
            slip loses.
          </li>
        )}
        {lowChance && (
          <li>
            <strong>{pct}%+ per game</strong>:{" "}
            {minProbability < 0.5
              ? "games this unsure can be more likely to lose than to win."
              : `a ${pct}% game still loses about ${100 - pct} times in 100.`}
          </li>
        )}
        <li>
          Together, the chance that all {maxLegs} win could be as low as <strong>{chanceLabel(worst)}</strong>.
        </li>
      </ul>
      <p>
        {canRaiseMinimum
          ? "You can still generate it. For a safer slip, pick fewer games or a higher minimum chance: for example, 5 games at 75%+ win together at least "
          : "You can still go ahead. For a safer slip, pick fewer games: for example, 5 games at 75% each win together about "}
        {chanceLabel(Math.pow(0.75, 5))} of the time.
      </p>
    </Notice>
  );
}
