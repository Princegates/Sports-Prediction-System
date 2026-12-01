import type { BettingOutcome } from "../types";

/** Games below this chance are only used when too few clear it. */
export const RANDOM_SELECT_FLOOR = 0.55;

/** With no market chosen the whole catalog is searched, minus near-certain
 * lines that pay almost nothing. Mirrors backend selection.SURE_BET_CEILING /
 * SURE_BET_MARKETS (AI Generation's own list): keep the two in step. */
export const SURE_BET_CEILING = 0.93;
const SURE_BET_MARKETS = new Set([
  "Total Goals 0.5", "Total Goals 5.5", "Total Goals 6.5", "Total Goals 7.5",
  "Home Goals 3.5", "Home Goals 4.5", "Away Goals 3.5", "Away Goals 4.5",
  "HT Total Goals 2.5", "HT Total Goals 3.5", "HT Total Goals 4.5",
  "2H Total Goals 3.5", "2H Total Goals 4.5",
]);

export type Side = "Home" | "Away";

export interface RandomSelection {
  picks: BettingOutcome[];
  /** Games with at least one outcome clearing the floor. */
  qualifying: number;
  /** True when some picks come in under the floor because too few cleared it. */
  relaxed: boolean;
  /** How many different markets ended up on the slip. */
  marketsUsed: number;
}

export interface RandomOptions {
  /** The stronger side of each game (from its Match Result chances). With it,
   * the weaker team is only backed with an advantage and the stronger team
   * only to win or win by a margin -- the same rule AI Generation follows. */
  stronger?: Map<number, Side>;
}

// "Handicap -2" / "Asian Handicap +1.5": the line is stated on the home side.
const HANDICAP = /^(Asian )?Handicap ([+-]\d+(?:\.5)?)$/;

// Selections that back one team: which team, and whether it is "to win" or
// "with cover" (the draw too, or a refund). Mirrors backend engine._BACKS_A_TEAM.
const BACKS: Record<string, [Side, "win" | "advantage"]> = {
  "Match Result::Home Win": ["Home", "win"],
  "Match Result::Away Win": ["Away", "win"],
  "Double Chance::Home/Draw": ["Home", "advantage"],
  "Double Chance::Draw/Away": ["Away", "advantage"],
  "Draw No Bet::Home": ["Home", "advantage"],
  "Draw No Bet::Away": ["Away", "advantage"],
  // Early payout 1UP / 2UP: a team backed to win, paid early if it leads. The
  // stronger side only. Mirrors backend engine._BACKS_A_TEAM.
  "1X2 - 1UP::Home": ["Home", "win"],
  "1X2 - 1UP::Away": ["Away", "win"],
  "1X2 - 2UP::Home": ["Home", "win"],
  "1X2 - 2UP::Away": ["Away", "win"],
};

// "Home Team or Over 2.5" / "Away or Over 2.5" (Yes) go to the stronger side only:
// the one exception to the weaker team getting the cover. Mirrors backend
// engine._STRONGER_GETS_OVER_COVER.
const STRONGER_GETS_OVER_COVER: Record<string, Side> = {
  "Home Team or Over 2.5": "Home",
  "Away or Over 2.5": "Away",
};

/** Whether a slip may use this outcome: the weaker team gets the advantage
 * (cover, or +goals), the stronger team is backed to win or win by a margin
 * (-goals), never with its safe cover -- except "Home Team or Over 2.5" / "Away or
 * Over 2.5", which go to the stronger side. Everything else is untouched. Mirrors
 * backend engine.generation_outcomes. Unknown strength allows everything. */
export function weakerGetsTheAdvantage(o: BettingOutcome, stronger: Side | undefined): boolean {
  if (!stronger) return true;
  const overCoverSide = STRONGER_GETS_OVER_COVER[o.market];
  if (overCoverSide && o.selection === "Yes" && overCoverSide !== stronger) return false;
  const handicap = HANDICAP.exec(o.market);
  if (handicap && (o.selection === "Home" || o.selection === "Away")) {
    const line = parseFloat(handicap[2]);
    const teamsLine = o.selection === "Home" ? line : -line;
    return (o.selection === stronger) === teamsLine < 0;
  }
  const backing = BACKS[`${o.market}::${o.selection}`];
  if (backing) {
    const [team, how] = backing;
    return (team === stronger) !== (how === "advantage");
  }
  return true;
}

/** The stronger side of each game, read from Match Result outcomes. */
export function strongerSides(outcomes: BettingOutcome[]): Map<number, Side> {
  const chances = new Map<number, { home?: number; away?: number }>();
  for (const o of outcomes) {
    if (o.market !== "Match Result") continue;
    const c = chances.get(o.match_id) ?? {};
    if (o.selection === "Home Win") c.home = o.probability;
    if (o.selection === "Away Win") c.away = o.probability;
    chances.set(o.match_id, c);
  }
  const out = new Map<number, Side>();
  for (const [id, c] of chances) {
    if (c.home !== undefined && c.away !== undefined) out.set(id, c.home >= c.away ? "Home" : "Away");
  }
  return out;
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
 * "Random select" on the Markets page. From the outcomes in view (the leagues,
 * markets and date the member chose):
 *
 * 1. Drop outcomes that back the wrong team (the weaker team always gets the
 *    advantage, see weakerGetsTheAdvantage).
 * 2. For each game and market keep the most likely outcome.
 * 3. Draw `count` games at random, rotating through every market so each one
 *    features on the slip as evenly as the games allow, never using a game
 *    twice. With no market chosen, every market is a candidate except sure bets.
 *
 * Every market gets a slot first even if it rarely clears the floor; after
 * that, outcomes under the floor are used only if too few clear it.
 */
export function randomSelect(
  outcomes: BettingOutcome[],
  markets: string[],
  count: number,
  random: () => number = Math.random,
  floor: number = RANDOM_SELECT_FLOOR,
  options: RandomOptions = {},
): RandomSelection {
  const wanted = new Set(markets);
  const whole = wanted.size === 0;

  // game -> market -> its best allowed outcome
  const best = new Map<number, Map<string, BettingOutcome>>();
  for (const o of outcomes) {
    if (whole ? SURE_BET_MARKETS.has(o.market) || o.probability > SURE_BET_CEILING : !wanted.has(o.market)) continue;
    if (!weakerGetsTheAdvantage(o, options.stronger?.get(o.match_id))) continue;
    const byMarket = best.get(o.match_id) ?? new Map<string, BettingOutcome>();
    const current = byMarket.get(o.market);
    if (!current || o.probability > current.probability) byMarket.set(o.market, o);
    best.set(o.match_id, byMarket);
  }

  const used = new Set<number>();
  const picks: BettingOutcome[] = [];

  // Markets present in the data, in a random order each click so the same
  // market isn't always first when there are fewer games than markets.
  const marketNames = shuffled([...new Set([...best.values()].flatMap((m) => [...m.keys()]))], random);

  // Every market gets a place on the slip first (as many as there are slots):
  // a game that clears the floor if there is one, else that market's most
  // likely game -- so a market that rarely clears the floor still features
  // rather than being crowded out by the safest ones.
  for (const market of marketNames) {
    if (picks.length >= count) break;
    const candidates: BettingOutcome[] = [];
    for (const [matchId, byMarket] of best) {
      const o = byMarket.get(market);
      if (o && !used.has(matchId)) candidates.push(o);
    }
    if (candidates.length === 0) continue;
    const clearing = candidates.filter((o) => o.probability >= floor);
    const chosen =
      clearing.length > 0
        ? clearing[Math.floor(random() * clearing.length)]
        : candidates.reduce((a, b) => (b.probability > a.probability ? b : a));
    used.add(chosen.match_id);
    picks.push(chosen);
  }

  const pass = (minProbability: number) => {
    let added = true;
    while (picks.length < count && added) {
      added = false;
      for (const market of marketNames) {
        if (picks.length >= count) break;
        const candidates: BettingOutcome[] = [];
        for (const [matchId, byMarket] of best) {
          const o = byMarket.get(market);
          if (o && !used.has(matchId) && o.probability >= minProbability) candidates.push(o);
        }
        if (candidates.length === 0) continue;
        const chosen = candidates[Math.floor(random() * candidates.length)];
        used.add(chosen.match_id);
        picks.push(chosen);
        added = true;
      }
    }
  };

  pass(floor);
  const qualifying = picks.filter((o) => o.probability >= floor).length + [...best.entries()].filter(([id, m]) => !used.has(id) && [...m.values()].some((o) => o.probability >= floor)).length;
  let relaxed = picks.some((o) => o.probability < floor);
  if (picks.length < count) {
    // Too few clear the floor: fill up with the most likely of the rest.
    const rest: BettingOutcome[] = [];
    for (const [matchId, byMarket] of best) {
      if (used.has(matchId)) continue;
      rest.push(shuffled([...byMarket.values()], random).sort((a, b) => b.probability - a.probability)[0]);
    }
    for (const o of shuffled(rest, random).sort((a, b) => b.probability - a.probability)) {
      if (picks.length >= count) break;
      picks.push(o);
      used.add(o.match_id);
      relaxed = true;
    }
  }

  picks.sort((a, b) => new Date(a.kickoff).getTime() - new Date(b.kickoff).getTime());
  return {
    picks,
    qualifying,
    relaxed,
    marketsUsed: new Set(picks.map((o) => o.market)).size,
  };
}
