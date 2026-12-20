/**
 * The first-run walkthrough: what it says, and who gets it.
 *
 * Kept as plain data so the wording can be changed here without touching
 * the dialog. Every claim in `body` is something the app really does -- if a
 * feature changes, change its step.
 */

export interface TourStep {
  id: string;
  title: string;
  /** One or two short sentences, in plain English. */
  body: string;
  /** "What you can do here": short, one idea each. */
  points?: string[];
  /** Where to tap, said simply. Shown with the glowing spot on screen. */
  tryIt?: string;
  /** Said instead of `tryIt` when the thing isn't on screen (a phone has no top tabs, say). */
  tryItElse?: string;
  /** `data-tour` names of the real button to light up, best first; the first
   * one actually visible wins (a phone shows the bottom bar, a computer the top tabs). */
  target?: string[];
  /** Page to be on for the target to exist; the tour opens it for you. */
  route?: string;
  icon: "mascot" | "home" | "league" | "search" | "chart" | "markets" | "picks" | "generate" | "live" | "share" | "access" | "theme" | "menu";
}

/** Which `data-tour` name each main page's button wears, in both the top tabs
 * (computer) and the bottom bar (phone). */
const TARGET_BY_PATH: Record<string, string> = {
  "/app": "nav-dashboard",
  "/app/ai-picks": "nav-ai-picks",
  "/app/predictions": "nav-predictions",
  "/app/markets": "nav-markets",
  "/app/betcodes": "nav-generate",
  "/app/live": "nav-live",
  "/app/share-win": "nav-share",
  "/app/access": "nav-access",
};

export function tourTargetFor(path: string): string | undefined {
  return TARGET_BY_PATH[path];
}

export const TOUR_STEPS: TourStep[] = [
  {
    id: "welcome",
    icon: "mascot",
    title: "Welcome! Let's take a quick look around",
    body:
      "This app helps you pick football games. For every game, we work out how likely each result is, and we show you why. This guide takes about three minutes.",
    points: [
      "Nobody can promise a win. We show chances, not guarantees.",
      "A glowing spot will show you exactly where to tap.",
      "You can stop any time and come back later from the account menu.",
    ],
  },
  {
    id: "dashboard",
    icon: "home",
    title: "Dashboard: your home page",
    body: "This is the first page you see every time you open the app.",
    points: [
      "“Today's headline picks” shows our best pick in each league today.",
      "With full access you also get “Match discovery”. Use Today and Tomorrow to find games.",
      "The search bar at the top finds any team.",
    ],
    tryIt: "Tap the glowing button to come back to this page at any time.",
    target: ["nav-dashboard"],
    route: "/app",
  },
  {
    id: "league",
    icon: "league",
    title: "League menu: choose a league",
    body: "A league is a competition, like the Premier League or La Liga. This menu shows games from one league only.",
    points: ["Choose “All leagues” to see every game again."],
    tryIt: "Tap the glowing menu and pick a league.",
    tryItElse: "Look for the league menu at the top of the Dashboard.",
    target: ["league-select"],
    route: "/app",
  },
  {
    id: "search",
    icon: "search",
    title: "Search: find any team",
    body: "Type a team's name to open its full profile and see how we rate it.",
    points: ["On a computer you can also press Ctrl + K (or ⌘ + K on a Mac)."],
    tryIt: "Tap the glowing magnifying glass.",
    target: ["search"],
  },
  {
    id: "predictions",
    icon: "chart",
    title: "Predictions: our pick for every game",
    body: "A list of coming games. Each one shows our top pick and how likely it is, as a percentage.",
    points: [
      "“Confidence” tells you how sure we are: High, Medium or Low.",
      "Use the buttons at the top to show only High, Medium or Low games.",
      "“Table” shows a simple list. “Confidence tiers” groups the games from safest to riskiest.",
      "Tap any game to read why we chose that pick.",
      "Tick some games and press “Send to AI Generation” to turn them into a slip.",
    ],
    tryIt: "Tap the glowing button, then try the confidence buttons.",
    target: ["nav-predictions"],
  },
  {
    id: "markets",
    icon: "markets",
    title: "Markets: see every possible result",
    body:
      "You can bet on many things in one game: who wins, how many goals, and more. Each kind of bet is called a market. Here you can see all of them, with our chances.",
    points: [
      "Tap a result to add it to “My picks”. On a computer your picks wait in a panel on the right. On a phone they wait in a small slip icon.",
      "Switch between “Coupon” and “List by probability” with the two buttons at the top.",
      "“Choose markets” shows only the kinds of bets you care about.",
      "“Browse by date” lets you pick a day.",
    ],
    tryIt: "Tap the glowing button.",
    target: ["nav-markets"],
  },
  {
    id: "random",
    icon: "markets",
    title: "Random select: let us pick for you",
    body:
      "Choose your leagues, the kinds of bets and a day. Then press “Random select” and we fill your picks for you.",
    points: [
      "Choose how many games you want, from 3 up to 30.",
      "We use all the kinds of bets you chose, not just one. Choose none in the list view and we use every kind.",
      "The weaker team gets the advantage: for example “the underdog wins or draws”. The favourite is only picked to win.",
      "Press it again for a different set. Games you don't like can be changed or removed afterwards.",
      "More games means a much smaller chance that all of them win. Guda will pop up to warn you when it gets risky.",
    ],
    tryIt: "Tap the glowing button to fill your picks.",
    tryItElse: "Open Markets and look for the orange “Random select” button under the filters.",
    target: ["random-select"],
    route: "/app/markets",
  },
  {
    id: "mypicks",
    icon: "picks",
    title: "My picks: change them any time",
    body: "Your picks stay in view while you browse, so it is easy to edit them.",
    points: [
      "Each pick shows its game, your choice and its chance. “Change” takes you to that game so you can tap a different result, and the ✕ removes it.",
      "A bar shows the chance that all your picks win together. It counts up and down as you edit.",
      "On a computer, press › to shrink the panel to a thin strip. On a phone, drag the slip icon anywhere and tap – to shrink it back.",
      "Copy your picks, share them, or get a booking code from the same place.",
    ],
    tryIt: "Tap the glowing spot to look at your picks.",
    tryItElse: "Pick a result, or press “Random select”, and your picks appear here.",
    target: ["my-picks"],
    route: "/app/markets",
  },
  {
    id: "picks",
    icon: "picks",
    title: "AI Picks: slips made for you",
    body:
      "A slip is a group of games you choose together. For a slip to win, every game in it must win. We make new slips for you every day and every week.",
    points: [
      "85%+ games: only games we think are very likely to win.",
      "70 to 85% games: likely games.",
      "55 to 70% games: less sure games. Much harder to win.",
      "These slips have 10 to 15 games, and more games means a smaller chance that all of them win. Each slip shows its own chance as a percentage, and its risk tag goes by that.",
    ],
    tryIt: "Tap the glowing button to see today's and this week's slips.",
    target: ["nav-ai-picks"],
  },
  {
    id: "generate",
    icon: "generate",
    title: "AI Generation: build your own slip",
    body: "Tell us what you want, and we pick the games for you.",
    points: [
      "Tap Low, Medium or High risk to fill in the settings for you. Or set them yourself.",
      "“Mixed accumulator” builds a long slip in one tap: up to 16 short-priced games (you can raise it to 30), one bet per game, matched to the game. Favourites get 1UP or 2UP (paid early if they go ahead), open games get goals, and the weaker team gets a “to score” bet. It uses the kinds of bets you ticked, or its own mix if you ticked none.",
      "Choose the leagues, the days to look at, how many games you want (up to 30), and the lowest chance you will accept (like 65% or more).",
      "Choose no kinds of bets and every game gets a different kind, with nothing repeated. All the goals lines (Over 1.5, Under 4.5 and so on) count as one kind, so you never get a slip of only goals. We leave out bets that are almost certain but pay very little.",
      "The weaker team gets the advantage in every slip we make.",
      "If your settings make a long shot, Guda pops up to warn you. It only warns. You are still free to go ahead.",
      "Look over the games we found. Remove any you don't like.",
      "Copy your games, or get a booking code. A booking code is a short code you type into a betting site to load all your games at once. It works on the sites we support.",
      "Build as many slips as you like -- there is no limit on that. Getting a booking code uses one of your daily booking codes (the same goes for the Markets page; codes for AI Picks are free). The number you have left today is shown on the page.",
    ],
    tryIt: "Tap the glowing button, then try “Low risk”.",
    target: ["nav-generate"],
  },
  {
    id: "describe",
    icon: "generate",
    title: "Describe your slip: just type it",
    body: "On the AI Generation page, type what you want in your own words and we set the slip up for you.",
    points: [
      "Try “10 safe games from the Premier League on Saturday” or “Arsenal and Chelsea games this week, double chance”. Tap an example under the box to start.",
      "Want a total price? Type “20 odds slip” (any number you like). We build it from the latest bookmaker prices we have stored, so it lands close to your number. Your betting site sets its own price when you get the code, so it can differ a little. If we don't have prices for enough games, we tell you how close we got.",
      "Leave things out: “no draws”, “no under 4.5 goals”. A chip shows what is left out. Tap it to bring it back.",
      "If what you ask for can't all fit (say, many safe games at a high price), we show what you can have instead. Tap one to use it.",
      "Ask for “value bets” to get only picks our model rates better than their price. That is our estimate, not a promise.",
      "Change the slip on screen: “make it safer”, “a bit riskier”, “remove Arsenal”, “only La Liga”. “Another one” gives different games.",
      "“Add 3 more games” keeps the games you have and adds three new ones.",
      "Write it your way, even with spelling mistakes, or in French, Spanish, Portuguese or Pidgin.",
      "It only reads your request. The games are always picked from our own numbers, and it can't promise a win.",
    ],
    tryIt: "Tap the glowing box, tap an example, and press “Build it”.",
    tryItElse: "Open AI Generation and look for the “Describe your slip” box at the top.",
    target: ["slip-assistant"],
    route: "/app/betcodes",
  },
  {
    id: "live",
    icon: "live",
    title: "Live: scores as they happen",
    body: "Follow games while they are being played.",
    points: [
      "Choose Yesterday, Today or Tomorrow.",
      "Choose “All” to see every game, or “Live” to see only the games being played right now.",
    ],
    tryIt: "Tap the glowing button.",
    target: ["nav-live"],
  },
  {
    id: "share",
    icon: "share",
    title: "Share a win: show off your win",
    body: "Won with our picks? Post your winning ticket so other people can see it.",
    points: [
      "A screenshot or a PDF of your ticket both work. For PDFs we remove your account link and IP address.",
      "Our team checks each one before it shows on the site. This usually takes less than a day.",
    ],
    tryIt: "Tap the glowing button when you have a win to share.",
    target: ["nav-share"],
  },
  {
    id: "access",
    icon: "access",
    title: "Access code: keep full access",
    body:
      "New accounts get a free trial. It starts when you confirm your email, so check your inbox (and your spam folder).",
    points: [
      "When the trial ends, type an access code here to keep full access.",
      "Don't have a code? Message the admin on WhatsApp.",
    ],
    tryIt: "On a computer, tap the glowing “Access code” button. On a phone, open the account menu and choose “Access code”.",
    target: ["nav-access", "account-menu"],
  },
  {
    id: "theme",
    icon: "theme",
    title: "Light mode, dark mode and the glass look",
    body: "Choose the one that is easier on your eyes. We remember your choice.",
    points: [
      "The app has a see-through “glass” look. If your phone feels slow, or you prefer flat panels, turn it off in Profile, under Appearance.",
    ],
    tryIt: "Tap the glowing sun or moon button to switch.",
    target: ["theme-toggle"],
  },
  {
    id: "menu",
    icon: "menu",
    title: "Account menu: your profile and more",
    body: "Tap your picture at the top right to open this menu.",
    points: [
      "Profile: change your name or password, choose your emails (including a message when a new slip is posted), switch the glass look on or off, and take a break from the app.",
      "Access code: enter a code to unlock more.",
      "Share a win: post a winning ticket.",
      "Take the tour: see this guide again.",
      "Sign out: leave your account.",
    ],
    tryIt: "Tap the glowing picture.",
    target: ["account-menu"],
  },
  {
    id: "guda",
    icon: "mascot",
    title: "Guda: your helper",
    body: "Guda is our helper. Tap the “Ask Guda” button at the bottom right and type a question, like you would send a message to a friend.",
    points: [
      "Try: “Who is likely to win Arsenal vs Chelsea?” or “Compare Barcelona and Real Madrid.”",
      "If the button is in the way, drag it somewhere else.",
      "The full chat is part of full access.",
      "Guda also pops up by itself to warn you when a slip is a long shot.",
    ],
    tryIt: "Look for the glowing button.",
    target: ["guda"],
  },
  {
    id: "safe",
    icon: "mascot",
    title: "Before you start: play it safe",
    body: "These are chances, not promises. Nobody can know for sure who will win a game.",
    points: [
      "Only use money you can afford to lose.",
      "You must be 18 or older.",
      "If it stops being fun, take a break. You can pause your account from your Profile.",
      "To see this guide again, open the account menu and tap “Take the tour”.",
    ],
  },
];

/** Bump to bring the tour back for people who had switched it off. 2: the
 * revised tour (Random select, My picks, glass look, Guda's warnings). 3: "Describe your slip" (odds slips,
 * leaving picks out, adding more games). */
const TOUR_VERSION = 3;

const optOutKey = (userId: number) => `tour_optout_v${TOUR_VERSION}_${userId}`;
const sessionKey = (userId: number) => `tour_session_v${TOUR_VERSION}_${userId}`;

/** "Don't show this again" -- the only thing that stops it for good. */
export function hasOptedOutOfTour(userId: number): boolean {
  try {
    return localStorage.getItem(optOutKey(userId)) === "1";
  } catch {
    return false;
  }
}

export function setTourOptOut(userId: number, optedOut: boolean): void {
  try {
    if (optedOut) localStorage.setItem(optOutKey(userId), "1");
    else localStorage.removeItem(optOutKey(userId));
  } catch {
    // ignore
  }
}

/** Per visit (tab or installed-app launch), so a refresh or a click to another
 * page doesn't bring it straight back, but opening the app again does. */
function shownThisVisit(userId: number): boolean {
  try {
    return sessionStorage.getItem(sessionKey(userId)) === "1";
  } catch {
    return true; // storage blocked: don't risk showing it on every page load
  }
}

export function markTourShownThisVisit(userId: number): void {
  try {
    sessionStorage.setItem(sessionKey(userId), "1");
  } catch {
    // ignore
  }
}

/** Members see the tour once: closing it in any way opts them out on this
 * device. Admins run the place and don't need it. Anyone can reopen it from
 * "Take the tour" in the account menu. */
export function shouldAutoShowTour(user: { id: number; role: string }): boolean {
  return user.role !== "superadmin" && !hasOptedOutOfTour(user.id) && !shownThisVisit(user.id);
}

/** Event the account menu fires to reopen the tour from anywhere. */
export const OPEN_TOUR_EVENT = "open-tour";

/** Whether the tour is on screen right now, and the event fired when that changes -- so the "new winning slip"
 * pop-up waits for the tour instead of opening on top of it. */
export const TOUR_STATE_EVENT = "tour-state";
let tourOpen = false;

export function isTourOpen(): boolean {
  return tourOpen;
}

export function setTourOpen(open: boolean): void {
  if (open === tourOpen) return;
  tourOpen = open;
  window.dispatchEvent(new Event(TOUR_STATE_EVENT));
}
