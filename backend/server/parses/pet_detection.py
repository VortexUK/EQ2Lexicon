"""Pet detection pipeline for parses.

A 6-stage classifier separating real players from EQ2 auto-named pets,
multi-word pet names and Census-unresolved combatants. Its output,
``combatants.is_player``, is the authoritative player signal for every
reader (parses list, parse detail, rankings scope, mirror-merge top-N).

Pure function — no DB access. Callers fetch the rows + zone category and
``parses/db.py`` (``update_combatant_is_player``) persists the result.
"""

from __future__ import annotations

import re
from typing import Literal

# ── Stage 4: EQ2 auto-named-pet regex ────────────────────────────────────
# Matches the typical [gkjxzv][ieaov]… stem + optional middle syllable +
# common ending that EQ2's pet-naming code produces (Gibab, Zosn, Kebn,
# Zebekn, Jentik). The regex was prototyped via scripts/dev/pet_name_detector.py
# against an observed sample of pet names in parses.
EQ2_PET_PATTERN = re.compile(
    r"""
    ^
    (?:[gkjxzv]i|[gkjxzv]e|[gkjxzv]a|[gkjxzv]o|je|jo|ja|ze|zo|ke|gi)
    (?:ba|be|bo|na|ne|ti|an)?
    (?:b|bn|ber|bekn|btik|tik|ntik|ner|sn|kn|n)
    $
    """,
    re.IGNORECASE | re.VERBOSE,
)

# Safety-net for names the regex misses. Add observed-in-the-wild auto-pet
# names that fall outside the pattern but are clearly pets.
KNOWN_EXAMPLES = {
    "gibab",
    "zosn",
    "kebn",
    "zebekn",
    "jentik",
}

# Fixed-name pets whose names collide with the player-name shape. Unlike the
# auto-named set these are game-constant NPC pet names (deity pets) — ALWAYS
# pets, never players, on every server. Also filtered by the attendance
# reconstruction path (which reads historic combatant rows classified before
# a name joined this list). Keep in step with EQ2Parser's
# CombatantClassifier.KnownPetNames (a verbatim port of this pipeline).
FIXED_NAME_PETS = {
    "bonecruncher",
    "mistrunner",
}


# ── Pipeline ────────────────────────────────────────────────────────────


def is_known_pet_name(name: str) -> bool:
    """Stage 4: regex match OR explicit known auto-pet OR fixed-name pet.
    Public — the attendance reconstruction filter uses it too."""
    lower = name.strip().lower()
    if lower in KNOWN_EXAMPLES or lower in FIXED_NAME_PETS:
        return True
    return bool(EQ2_PET_PATTERN.match(lower))


def _census_class(c: dict) -> str | None:
    """The class Census gave this combatant, whatever ``cls`` now holds.
    Rows from before ``cls_source`` existed carry the Census class in ``cls``."""
    if c.get("cls_census"):
        return c["cls_census"]
    if c.get("cls_source") == "parse":
        return None
    return c.get("cls") or None


def classify_combatants(
    combatants: list[dict],
    zone_category: Literal["raid", "dungeon", "other"],
) -> dict[int, bool]:
    """Return {combatant.id: is_player} for every ally combatant.

    Enemies (ally != 1) are omitted from the result entirely — they're
    irrelevant to the player_count question. The dict keys are combatant
    `id` values, values are True (player) or False (pet/NPC/unresolved).

    Pipeline:
      1. ally != 1 → omit
      2. name in {"", "Unknown"} → pet
      3. " " in name → pet (multi-word)
      4. EQ2_PET_PATTERN.match(name) or name in KNOWN_EXAMPLES → pet
      5. Census knows the character → player (resolved at ingest or async
         fill). A class voted from the fight's abilities does not count:
         a pet renamed after a player casts class spells too.
      6. survived 1-5 → unconfirmed. Bucket-fill applies (see below).

    Bucket-fill:

      raid    : fill confirmed up to 24, then trim if final > 24
      dungeon : fill confirmed up to 6 (additive only — no trim)
      other   : if n_total ≤ 6  → no-op
                if n_total 7-10  → fill confirmed up to 6
                if n_total ≥ 11  → treat as raid (fill to 24, trim if > 24)

    Promotion order within bucket-fill: unconfirmed allies sorted by
    (encdps + enchps) DESC with name ASC tiebreaker; promote until target
    reached or pool exhausted. Demotion (trim) order: confirmed allies
    sorted by (encdps + enchps) ASC with name ASC tiebreaker; demote
    lowest contributors back to pet until target reached.

    Defensive: missing keys (`ally`, `name`, `cls`, `encdps`, `enchps`)
    are treated as absent; the function never raises on malformed input.
    """
    # Stage 1: keep only allies.
    allies = [c for c in combatants if c.get("ally") == 1]
    if not allies:
        return {}

    # Stages 2-5: classify each ally into pet / player / unconfirmed.
    pets: list[dict] = []
    players: list[dict] = []
    unconfirmed: list[dict] = []
    for c in allies:
        name = (c.get("name") or "").strip()
        if name == "" or name == "Unknown":
            pets.append(c)
            continue
        if " " in name:
            pets.append(c)
            continue
        if is_known_pet_name(name):
            pets.append(c)
            continue
        if _census_class(c):
            players.append(c)
            continue
        unconfirmed.append(c)

    n_total = len(allies)
    n_player = len(players)

    # Stage 6: bucket-fill target by zone category + total ally count.
    target: int | None
    if zone_category == "raid":
        target = 24
    elif zone_category == "dungeon":
        target = 6
    elif zone_category == "other":
        if n_total <= 6:
            target = None  # no-op
        elif n_total <= 10:
            target = 6
        else:
            target = 24
    else:  # unknown category — treat conservatively (no fill)
        target = None

    if target is not None:
        # Fill: promote highest-contributing unconfirmed up to target.
        if n_player < target and unconfirmed:
            unconfirmed.sort(
                key=lambda c: (-(float(c.get("encdps") or 0) + float(c.get("enchps") or 0)), c.get("name") or ""),
            )
            promote_count = min(target - n_player, len(unconfirmed))
            promoted = unconfirmed[:promote_count]
            remaining_unconfirmed = unconfirmed[promote_count:]
            players.extend(promoted)
            pets.extend(remaining_unconfirmed)
            n_player += promote_count
        else:
            pets.extend(unconfirmed)

        # Trim: cap confirmed-player count at target IF currently above.
        # Only the raid / raid-treated paths actually allow this branch —
        # dungeon and other-≤-10 targets never set n_player > target via
        # this function, but a parse can arrive with 25+ Census-confirmed
        # allies (mercs/swap-ins) and needs trimming to honour the 24 cap.
        if n_player > target and zone_category in ("raid", "other"):
            players.sort(
                key=lambda c: (float(c.get("encdps") or 0) + float(c.get("enchps") or 0), c.get("name") or ""),
            )
            demote_count = n_player - target
            demoted = players[:demote_count]
            players = players[demote_count:]
            pets.extend(demoted)
            n_player = target
    else:
        # No bucket-fill — unconfirmed stay pets.
        pets.extend(unconfirmed)

    out: dict[int, bool] = {}
    for c in players:
        out[int(c["id"])] = True
    for c in pets:
        out[int(c["id"])] = False
    return out
