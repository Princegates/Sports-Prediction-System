import type { BettingOutcome } from "../types";

/** Games below this chance are only used when too few clear it. */
export const RANDOM_SELECT_FLOOR = 0.55;

export interface RandomSelection {
  picks: BettingOutcome[];
  /** Games that cleared the floor in the chosen markets. */
  qualifying: number;
  /** True when some picks come in under the floor because too few cleared it. */
  relaxed: boolean;
}

function shuffled<T>(items: T[], random: () => number): T[] {
  const out = [...items];
  for (let i = out.length - 1; i > 0; i--) {
    const j = Math.floor(random() * (i + 1));
    [out[i], out[j]] = [out[j], out[i]];
  }
  return out;
}

/**
 * "Random select" on the Markets page: from the outcomes in view (the leagues,
 * markets and date the member chose), take each game's best outcome in the
 * chosen markets -- the one the model rates most likely -- then draw `count`
 * of those games at random. A game is only ever picked once, and each click
 * draws a different set. Games whose best outcome is under the floor are used
 * only if too few clear it, and the result says so.
 */
export function randomSelect(
  outcomes: BettingOutcome[],
  markets: string[],
  count: number,
  random: () => number = Math.random,
  floor: number = RANDOM_SELECT_FLOOR,
): RandomSelection {
  const wanted = new Set(markets);
  const bestByMatch = new Map<number, BettingOutcome>();
  for (const o of outcomes) {
    if (wanted.size > 0 && !wanted.has(o.market)) continue;
    const current = bestByMatch.get(o.match_id);
    if (!current || o.probability > current.probability) bestByMatch.set(o.match_id, o);
  }
  const best = [...bestByMatch.values()];
  const eligible = best.filter((o) => o.probability >= floor);
  let pool = shuffled(eligible, random);
  let relaxed = false;
  if (pool.length < count) {
    // Best of the rest first; the shuffle makes ties come out differently each click.
    const rest = shuffled(best.filter((o) => o.probability < floor), random).sort((a, b) => b.probability - a.probability);
    relaxed = rest.length > 0 && pool.length + rest.length > pool.length;
    pool = [...pool, ...rest];
  }
  const picks = pool
    .slice(0, count)
    .sort((a, b) => new Date(a.kickoff).getTime() - new Date(b.kickoff).getTime());
  return {
    picks,
    qualifying: eligible.length,
    relaxed: relaxed && picks.some((o) => o.probability < floor),
  };
}
