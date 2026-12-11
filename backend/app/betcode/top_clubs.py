"""Which side of a game is the clear favourite, for the slips the site generates: the favourite is backed (to
win, by a margin, or to win or draw) and the other side never is (app.outcomes.engine.generation_outcomes).

Three ways a side is the favourite, in this order:

1. one of the top clubs below (Europe's big five leagues, plus the big clubs of the Dutch, Portuguese, Turkish and
   Scottish leagues) playing a club that isn't one;
2. a club the admin listed in Settings -> AI Generation ("Favourite clubs") playing a club that isn't listed;
3. otherwise, the model's own ratings: a side rated well above the other (the Elo gap, home advantage included,
   at least Settings' "Clear favourite gap", 150 by default) that the model also gives the better chance of
   winning.

Two listed clubs meeting, or two evenly rated sides, have no favourite: the usual rule applies. A slip's legs still
carry the model's own chance for each pick; this only decides which side may be backed.

Names in the data vary by source ("Liverpool FC", "FC Bayern München", "Club Atlético de Madrid", "Paris
Saint-Germain"), so names are compared after dropping accents, punctuation and the usual club-name words, and
only for a club whose own league is one of the five -- "Inter Club d'Escaldes" (Andorra) and "Paris FC" are not
Inter and PSG.
"""

from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass

TOP_FIVE_LEAGUES = frozenset({
    "English Premier League", "Spanish La Liga", "Italian Serie A", "German Bundesliga", "French Ligue 1",
})
# The leagues whose clubs below count: a listed name only means that club in its own league.
FAVOURITE_LEAGUES = TOP_FIVE_LEAGUES | {
    "Dutch Eredivisie", "Portuguese Primeira Liga", "Turkish Süper Lig", "Scottish Premiership",
}

# Each club: the names it goes by, already in the form _key gives them.
TOP_CLUBS: dict[str, frozenset[str]] = {
    # England
    "Liverpool": frozenset({"liverpool"}),
    "Arsenal": frozenset({"arsenal"}),
    "Manchester City": frozenset({"manchester city", "man city"}),
    "Chelsea": frozenset({"chelsea"}),
    "Tottenham Hotspur": frozenset({"tottenham hotspur", "tottenham", "spurs"}),
    "Manchester United": frozenset({"manchester united", "man united", "man utd"}),
    "Newcastle United": frozenset({"newcastle united", "newcastle"}),
    "Aston Villa": frozenset({"aston villa"}),
    # Spain
    "Real Madrid": frozenset({"real madrid"}),
    "Barcelona": frozenset({"barcelona"}),
    "Atletico Madrid": frozenset({"atletico madrid", "atletico"}),
    "Athletic Bilbao": frozenset({"athletic", "athletic bilbao"}),
    "Villarreal": frozenset({"villarreal"}),
    "Real Sociedad": frozenset({"real sociedad"}),
    "Real Betis": frozenset({"real betis", "betis"}),
    # Italy
    "Inter": frozenset({"internazionale milano", "internazionale", "inter", "inter milan"}),
    "Napoli": frozenset({"napoli"}),
    "Juventus": frozenset({"juventus"}),
    "AC Milan": frozenset({"milan"}),
    "Atalanta": frozenset({"atalanta"}),
    "Roma": frozenset({"roma"}),
    "Lazio": frozenset({"lazio"}),
    # Germany
    "Bayern Munich": frozenset({"bayern munchen", "bayern munich", "bayern"}),
    "Bayer Leverkusen": frozenset({"bayer leverkusen", "leverkusen"}),
    "Borussia Dortmund": frozenset({"borussia dortmund", "dortmund"}),
    "RB Leipzig": frozenset({"rb leipzig", "rasenballsport leipzig", "leipzig"}),
    "Eintracht Frankfurt": frozenset({"eintracht frankfurt"}),
    "VfB Stuttgart": frozenset({"vfb stuttgart", "stuttgart"}),
    # France
    "Paris Saint-Germain": frozenset({"paris saint germain", "paris sg", "psg"}),
    "Marseille": frozenset({"olympique marseille", "marseille"}),
    "Monaco": frozenset({"monaco"}),
    "Lille": frozenset({"lille"}),
    "Lyon": frozenset({"olympique lyonnais", "lyon"}),
    "Nice": frozenset({"nice"}),
    # Netherlands
    "Ajax": frozenset({"ajax"}),
    "PSV": frozenset({"psv eindhoven", "psv"}),
    "Feyenoord": frozenset({"feyenoord", "feyenoord rotterdam"}),
    # Portugal
    "Benfica": frozenset({"benfica", "sl benfica"}),
    "Porto": frozenset({"porto"}),
    "Sporting CP": frozenset({"sporting cp", "sporting", "sporting lisbon", "sporting clube portugal"}),
    "Braga": frozenset({"braga", "sporting braga"}),
    # Turkey
    "Galatasaray": frozenset({"galatasaray"}),
    "Fenerbahce": frozenset({"fenerbahce"}),
    "Besiktas": frozenset({"besiktas"}),
    # Scotland
    "Celtic": frozenset({"celtic"}),
    "Rangers": frozenset({"rangers"}),
}

# Words that only say "football club" in one language or another, dropped before comparing.
_NOISE = frozenset({
    "fc", "cf", "afc", "ac", "as", "ss", "ssc", "sc", "bc", "club", "de", "osc", "ogc", "cfc", "sad", "calcio",
    "balompie", "futbol", "1899", "1900", "1909", "04", "05", "09", "the", "sk", "jk", "fk",
})

_BY_NAME: dict[str, str] = {name: club for club, names in TOP_CLUBS.items() for name in names}


def _key(name: str) -> str:
    plain = unicodedata.normalize("NFKD", name).encode("ascii", "ignore").decode().lower()
    words = [w for w in re.split(r"[^a-z0-9]+", plain) if w and w not in _NOISE]
    return " ".join(words)


def top_club(name: str | None, league: str | None) -> str | None:
    """Which top club this is ("Liverpool", "Bayern Munich"...), or None. Only a club whose own league is one of
    the big five counts."""

    if not name or league not in FAVOURITE_LEAGUES:
        return None
    return _BY_NAME.get(_key(name))


def favourite_side(home_name: str | None, home_league: str | None, away_name: str | None,
                   away_league: str | None, extra: frozenset[str] = frozenset()) -> str | None:
    """"Home" or "Away" when exactly one side is a listed club -- a top club, or one of ``extra`` (names in _key
    form, the admin's own list, any league) -- and None when both or neither are."""

    def listed(name: str | None, league: str | None) -> bool:
        return top_club(name, league) is not None or (bool(name) and _key(name) in extra)

    home, away = listed(home_name, home_league), listed(away_name, away_league)
    if home == away:
        return None
    return "Home" if home else "Away"


DEFAULT_ELO_GAP = 150.0


@dataclass(frozen=True)
class FavouriteRule:
    """The admin's settings for clear favourites, read once per slip built."""

    extra: frozenset[str] = frozenset()
    elo_gap: float = DEFAULT_ELO_GAP  # 0 switches the ratings rule off

    @classmethod
    def load(cls, db) -> "FavouriteRule":
        from app import app_settings  # local: keeps this module free of the settings machinery for its tests

        raw = str(app_settings.get_value(db, "favourite_clubs") or "")
        extra = frozenset(k for k in (_key(n) for n in re.split(r"[,\n;]+", raw)) if k)
        gap = app_settings.get_value(db, "clear_favourite_elo_gap")
        return cls(extra=extra, elo_gap=DEFAULT_ELO_GAP if gap is None else max(0.0, float(gap)))

    def involves(self, match) -> bool:
        """Whether a top club, or a club the admin listed, plays in ``match`` -- AI Generation puts these games on a
        slip first."""

        def listed(team) -> bool:
            return team is not None and (
                top_club(team.name, team.league) is not None or (bool(team.name) and _key(team.name) in self.extra)
            )

        return listed(match.home_team) or listed(match.away_team)

    def side(self, match, prediction=None) -> str | None:
        """The clear favourite of ``match`` ("Home"/"Away"), or None. ``prediction`` supplies the ratings rule."""

        home, away = match.home_team, match.away_team
        if home is not None and away is not None:
            fixed = favourite_side(home.name, home.league, away.name, away.league, self.extra)
            if fixed is not None:
                return fixed
        if prediction is None or self.elo_gap <= 0:
            return None
        elo = (prediction.model_breakdown or {}).get("elo") or {}
        gap = elo.get("elo_diff")
        if not isinstance(gap, (int, float)):
            return None
        if gap >= self.elo_gap and (prediction.home_win or 0) > (prediction.away_win or 0):
            return "Home"
        if gap <= -self.elo_gap and (prediction.away_win or 0) > (prediction.home_win or 0):
            return "Away"
        return None
