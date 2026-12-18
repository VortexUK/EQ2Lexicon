"""Class of a combatant, decided from the abilities they used in the fight.

Census reports one class per character, and a character can now play as
another class (personas), so the Census class is only a fallback. Each
upload carries every combatant's ability names (the ``attack_types`` rows),
so the class is voted from those against ``data/classes/spell_classes.json``:
base spell name (lower-case, trailing roman numeral stripped) to the classes
that can scribe it. Only the map's ``spells`` layer votes. Its ``effects``
layer names procs a buff grants to OTHER players, so it says who granted the
buff, never who cast it.

A verdict needs ``MIN_VOTES`` abilities and a strict lead over the runner-up.
On a tie the Census class stands when it is one of the leaders; otherwise the
fight does not say and the caller keeps whatever Census gave. Contradicting a
class Census did give takes more: ``OVERRIDE_MIN_VOTES`` abilities and
``OVERRIDE_LEAD`` more than the Census class collected.

Measured on a week of live fights (2026-12, about 106,000 combatants with
both a Census class and a verdict): 98.4 per cent agreed. Nearly all the rest
were a full kit of another class (six or more abilities) from 43 characters,
42 of whom matched Census in their other fights, which is what a persona
looks like. The override floor drops the thin cases, about 3 per cent of the
disagreements, back to Census.

Mirrored with EQ2Parser (``ClassIdentifier`` / ``SpellClassMap``), which
embeds the same generated file. The parser breaks a tie alphabetically; the
server does not, because here a wrong class moves a ranking.
Generator: ``scripts/dev/build_spell_classes.py``.

Pure: no I/O beyond loading the map once.
"""

from __future__ import annotations

import json
import re
from collections.abc import Iterable
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path

MAP_PATH = Path(__file__).resolve().parents[3] / "data" / "classes" / "spell_classes.json"

#: A single mapped ability is not evidence: an item can grant one class spell.
MIN_VOTES = 2

#: To replace a class Census reported, the winner needs this many abilities...
OVERRIDE_MIN_VOTES = 3
#: ...and this many more than the Census class got from the same fight.
OVERRIDE_LEAD = 2

SOURCE_PARSE = "parse"
SOURCE_CENSUS = "census"

_ROMAN_RE = re.compile(r"\s+[IVXLC]+$")

# Pseudo-abilities the clients emit: auto-attack, EQ2Parser's kill marker and
# ACT's per-combatant rollup. None is in the map today; listed so a spell of
# the same name never counts.
_SYSTEM_ABILITIES = frozenset({"auto-attack", "killing", "all", "melee"})


def normalize(ability_name: str) -> str:
    """The map's key for an ability name."""
    return _ROMAN_RE.sub("", ability_name.strip()).lower()


@lru_cache(maxsize=1)
def voting_map() -> dict[str, tuple[str, ...]]:
    """Base spell name to the classes it votes for. Loaded once."""
    raw = json.loads(MAP_PATH.read_text(encoding="utf-8"))
    return {name: tuple(classes) for name, classes in raw["spells"].items()}


@dataclass(frozen=True)
class Detection:
    """The vote for one combatant.

    ``cls`` is None when the fight does not decide it. ``votes`` is the
    winner's count, ``mapped`` the distinct abilities that voted at all.
    """

    cls: str | None
    votes: int = 0
    mapped: int = 0


_UNDECIDED = Detection(None)


def detect_class(
    ability_names: Iterable[str],
    census_cls: str | None = None,
    *,
    spell_map: dict[str, tuple[str, ...]] | None = None,
) -> Detection:
    """Vote one combatant's class from the ability names they used."""
    lookup = voting_map() if spell_map is None else spell_map
    votes: dict[str, int] = {}
    mapped = 0
    for key in {normalize(n) for n in ability_names if n and n.strip()}:
        if key in _SYSTEM_ABILITIES:
            continue
        classes = lookup.get(key)
        if not classes:
            continue
        mapped += 1
        for cls in classes:
            votes[cls] = votes.get(cls, 0) + 1
    if not votes:
        return _UNDECIDED
    top = max(votes.values())
    if top < MIN_VOTES:
        return Detection(None, top, mapped)
    leaders = [cls for cls, n in votes.items() if n == top]
    if len(leaders) == 1:
        winner = leaders[0]
        if census_cls and winner != census_cls:
            if top < OVERRIDE_MIN_VOTES or top - votes.get(census_cls, 0) < OVERRIDE_LEAD:
                return Detection(None, top, mapped)
        return Detection(winner, top, mapped)
    if census_cls and census_cls in leaders:
        return Detection(census_cls, top, mapped)
    return Detection(None, top, mapped)


def detect_classes(
    abilities: Iterable[tuple[str, str]],
    names: Iterable[str],
    census_classes: dict[str, str | None] | None = None,
    *,
    spell_map: dict[str, tuple[str, ...]] | None = None,
) -> dict[str, str]:
    """Decided classes for the combatants in ``names``.

    ``abilities`` is (combatant name, ability name) pairs for the whole
    upload; ``census_classes`` maps a lower-cased name to its Census class.
    Returns lower-cased name to class, holding only the decided ones.
    """
    wanted = {n.lower() for n in names}
    by_name: dict[str, set[str]] = {}
    for combatant, ability in abilities:
        key = (combatant or "").lower()
        if key in wanted:
            by_name.setdefault(key, set()).add(ability)
    census = census_classes or {}
    out: dict[str, str] = {}
    for key, used in by_name.items():
        verdict = detect_class(used, census.get(key), spell_map=spell_map)
        if verdict.cls:
            out[key] = verdict.cls
    return out
