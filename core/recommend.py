"""Games worth playing next, from the tags one game shares with the rest of the library.

A tag is worth what the person has actually spent on it: the share of their playing time that went to games
carrying it, and the share of the games they played that carry it - both, as a geometric mean. A tag on most of
what they play weighs a lot; one on a single long game, or on many games barely opened, weighs little; one on
nothing played weighs nothing. So three tags they play all the time outrank ten they almost never do: a candidate
scores the sum of what its tags shared with the chosen game weigh, and ten small weights stay small.

Then the ones not played yet come first: recommending is for finding what to play, and a game already played
through is not news. Candidates are the library and the not installed games, the chosen game left out.

Shown are SHOWN_AT_ONCE of them at a time, drawn at random with the score as the weight (pick): the heaviest come
up most often, but not always the same ones - and "others" draws again among the ones not shown yet.
"""
import math
import random
import re
from dataclasses import dataclass, field

# How much more an unplayed game is worth than a played one with the same tags, and how fast a game's own playing
# time takes it down the list (hours, logarithmic: the first hours count the most).
_UNPLAYED_BOOST = 1.5
_PLAYED_DECAY = 0.35
# How many are shown at a time, and how much the draw follows the score: weight = score ** _VARIETY (1 follows it
# fully, 0 draws evenly; under 1 the lighter ones get their turn more often than their score alone would give).
SHOWN_AT_ONCE = 10
_VARIETY = 0.6


def norm_tag(tag) -> str:
    """One spelling for a tag whatever the source wrote: "Big-Tits", "big_tits", " big tits " are one tag."""
    return re.sub(r"\s+", " ", re.sub(r"[-_]+", " ", str(tag or ""))).strip().casefold()


def _tags_of(entry) -> set:
    return {n for n in (norm_tag(t) for t in (getattr(entry, "tags", None) or [])) if n}


def _hours(entry) -> float:
    return max(0, int(getattr(entry, "playtime_seconds", 0) or 0)) / 3600.0


def _same_game(a, b) -> bool:
    """*a* and *b* are one game: the same object, the same id, or - one of them without an id (a game being
    added) - the same name. The Add/Edit panel asks with an object of its own, not the library's entry."""
    if a is None or b is None:
        return False
    if a is b:
        return True
    ida, idb = getattr(a, "id", None), getattr(b, "id", None)
    if ida and idb:
        return ida == idb
    na, nb = norm_tag(getattr(a, "name", "")), norm_tag(getattr(b, "name", ""))
    return bool(na) and na == nb


def tag_weights(games, leave_out=None) -> dict:
    """{tag: weight in 0..1} from what was played among *games* (*leave_out*: the chosen game, whose own time
    would otherwise favour every one of its tags alike)."""
    played = [g for g in games if not _same_game(g, leave_out) and _hours(g) > 0 and _tags_of(g)]
    if not played:
        return {}
    total_hours = sum(_hours(g) for g in played)
    hours, count = {}, {}
    for g in played:
        h = _hours(g)
        for tag in _tags_of(g):
            hours[tag] = hours.get(tag, 0.0) + h
            count[tag] = count.get(tag, 0) + 1
    return {tag: math.sqrt((hours[tag] / total_hours) * (count[tag] / len(played))) for tag in hours}


@dataclass
class Recommendation:
    entry: object
    score: float
    shared: list = field(default_factory=list)      # the shared tags, heaviest first (as the game spells them)
    played_hours: float = 0.0
    not_installed: bool = False


def recommend(seed, games, not_installed=(), limit=None) -> list:
    """The games to suggest after *seed*, best first: see the module's docstring. *games* the library's,
    *not_installed* the not installed ones' entries; all of them unless *limit* is given."""
    seed_tags = _tags_of(seed)
    if not seed_tags:
        return []
    pool = list(games) + list(not_installed)
    weights = tag_weights(pool, leave_out=seed)
    seed_name = norm_tag(getattr(seed, "name", ""))
    out, seen = [], set()
    for idx, g in enumerate(pool):
        name = norm_tag(getattr(g, "name", ""))
        if _same_game(g, seed) or (name and (name == seed_name or name in seen)):
            continue
        shared = seed_tags & _tags_of(g)
        score = sum(weights.get(tag, 0.0) for tag in shared)
        if score <= 0:
            continue
        hours = _hours(g)
        score *= _UNPLAYED_BOOST if hours <= 0 else 1.0 / (1.0 + _PLAYED_DECAY * math.log1p(hours))
        spelled = {norm_tag(t): str(t).strip() for t in (getattr(g, "tags", None) or [])}
        ranked = sorted(shared, key=lambda tg: -weights.get(tg, 0.0))
        out.append(Recommendation(g, score, [spelled.get(tg, tg) for tg in ranked], hours,
                                  idx >= len(games)))
        if name:
            seen.add(name)
    out.sort(key=lambda r: (-r.score, norm_tag(getattr(r.entry, "name", ""))))
    return out if limit is None else out[:limit]


def rec_key(r) -> str:
    """One recommendation's identity across draws: its game's id, else its name."""
    e = r.entry
    return str(getattr(e, "id", "") or "") or norm_tag(getattr(e, "name", ""))


def pick(recs, count: int = SHOWN_AT_ONCE, avoid=(), rng=None) -> list:
    """*count* of *recs* drawn at random, each as likely as its score (tempered by _VARIETY) - without putting one
    back (Efraimidis-Spirakis: the largest u ** (1 / weight)). The ones whose rec_key is in *avoid* (shown already)
    come only when the others run out. Returned best first."""
    rng = rng or random.Random()
    avoid = set(avoid or ())

    def draw(pool, n):
        keyed = [(rng.random() ** (1.0 / max(r.score, 1e-9) ** _VARIETY), r) for r in pool]
        keyed.sort(key=lambda kr: -kr[0])
        return [r for _k, r in keyed[:n]]

    fresh = [r for r in recs if rec_key(r) not in avoid]
    chosen = draw(fresh, count)
    if len(chosen) < count:
        chosen += draw([r for r in recs if rec_key(r) in avoid], count - len(chosen))
    chosen.sort(key=lambda r: (-r.score, norm_tag(getattr(r.entry, "name", ""))))
    return chosen
