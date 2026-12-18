"""Short, sayable game codes: a dictionary word plus three digits.

# oft: impl -> req~dom.dalmuti4.game-codes~1
# oft: impl -> req~q.usability~1
# oft: impl -> req~data.model~1

A game's own identity is `uuid4().hex` — 32 characters that are unambiguous
for a database and unusable for a person. The turn prompt asks a player to type
that token to take a turn from their DM, so it is printed on the surface they
read every turn, and copying it is the whole cost of the escape hatch. A code
is what makes that instruction followable: `ace351` can be read aloud, retyped
from memory, and checked at a glance.

A code is an IDENTIFIER, never a capability. It names a game; naming a game
buys the holder nothing that holding a seat does not already give them
(`commands.authorize` is unchanged by it), which is why a short, guessable
token is safe here where a short session token would not be.

Uniqueness is required only among LIVE games. That is what keeps the namespace
small enough to stay memorable: a code is released the moment its game ends and
is free to be minted again.
"""

from __future__ import annotations

import random
import re

WORDS: tuple[str, ...] = (
    # Two letters. Deliberately few: the shortest codes are the nicest to type,
    # but two-letter English words that are unambiguous, inoffensive in the
    # languages this bot is read in, and not easily misheard are scarce.
    "ax", "be", "by", "do", "go", "hi", "ok", "ox", "up",
    # Three letters — nouns and plain verbs, weighted towards nature, food,
    # objects and animals. Nothing anatomical, scatological, medical, violent,
    # religious, or slur-adjacent; nothing that reads as an abbreviation for
    # something else.
    "ace", "act", "add", "age", "aim", "air", "ale", "ant", "ape", "apt",
    "arc", "ark", "arm", "art", "ash", "ask", "awe", "bag", "bar", "bat",
    "bay", "bed", "bee", "bib", "bid", "big", "bin", "bit", "boa", "bog",
    "bow", "box", "boy", "bud", "bug", "bun", "bus", "buy", "cab", "cam",
    "can", "cap", "car", "cat", "cod", "cog", "cot", "cow", "cub", "cue",
    "cup", "dam", "day", "den", "dew", "dig", "dim", "dip", "doe", "dog",
    "dot", "dry", "due", "dug", "duo", "dye", "ear", "eat", "eel", "egg",
    "elf", "elk", "elm", "end", "era", "eve", "ewe", "fan", "far", "fax",
    "fee", "fig", "fin", "fir", "fit", "fix", "fly", "fog", "fox", "fry",
    "fun", "fur", "gap", "gas", "gel", "gem", "gig", "gnu", "goo", "gum",
    "gym", "ham", "hat", "hay", "hem", "hen", "hip", "hop", "hub", "hue",
    "hug", "hum", "hut", "ice", "ink", "inn", "ion", "ivy", "jab", "jam",
    "jar", "jaw", "jay", "jet", "jig", "job", "jog", "jot", "joy", "jug",
    "keg", "key", "kid", "kin", "kit", "lab", "lad", "lag", "lap", "law",
    "lay", "leg", "lid", "lip", "log", "lot", "low", "lug", "map", "mat",
    "mix", "moa", "mop", "mud", "mug", "nap", "net", "new", "nib", "nod",
    "nut", "oak", "oar", "oat", "ode", "oil", "old", "one", "opt", "orb",
    "ore", "owl", "own", "pad", "pan", "paw", "pea", "peg", "pen", "pet",
    "pie", "pig", "pin", "pit", "pod", "pug", "pun", "pup", "put", "rag",
    "ram", "rat", "raw", "ray", "red", "rib", "rig", "rim", "rip", "rob",
    "rod", "roe", "row", "rub", "rug", "rum", "run", "rye", "sap", "saw",
    "sea", "set", "sew", "sip", "sit", "six", "ski", "sky", "sod", "son",
    "sow", "soy", "spa", "sum", "sun", "tab", "tag", "tan", "tap", "tar",
    "tax", "tea", "ten", "tie", "tin", "tip", "toe", "ton", "top", "tow",
    "toy", "tub", "tug", "urn", "van", "vat", "vet", "vow", "wag", "wax",
    "way", "web", "wed", "wig", "win", "wok", "wry", "yak", "yam", "yew",
    "zip", "zoo",
)
"""The vocabulary a code's word half is drawn from.

Curated by hand rather than generated from a dictionary: a generated list of
short English words carries slurs, anatomy and drug slang, and every entry here
is read by players and said aloud at tables. `tests/test_game_codes.py` pins the
shape, the absence of duplicates, and a screening blocklist, so a careless
addition fails rather than ships.

Size is a usability decision, not an arithmetic one. Codes must be unique only
among LIVE games — a deployment holds a handful — so a few hundred words makes
`mint`'s retry a safety net rather than the normal path, while keeping every
code short enough to retype."""

_DIGITS_LOW = 100
_DIGITS_HIGH = 999
"""Three digits, always three. A leading zero invites a player to drop it when
retyping, and the shortened token then names no game at all."""

# qlty-ignore(radarlint-python:python:S6353): ASCII digits only, see below.
CODE_PATTERN = re.compile(r"\A[a-z]{2,3}[0-9]{3}\Z")
r"""The shape a code takes, and the shape that tells one apart from a 32-hex
game id without consulting the database.

The digits are `[0-9]` and not the shorter `\d`, which in Python also matches
non-ASCII digits: `mint` draws its three from `random.randint`, so a shape
admitting `ace٣٥١` would accept a token no game can ever be named by."""

MINT_ATTEMPTS = 20
"""How many candidates `commands.mint_game_code` tries before giving up.

Bounded because a vanity code must never be able to fail a game's creation: on
exhaustion the game is created with no code and its hex id keeps working
everywhere. With a few hundred words against a handful of live games, reaching
even the second attempt is already unusual."""


def mint(rng: random.Random) -> str:
    """One candidate code.

    `rng` is injected rather than drawn from the ambient `random` module, on
    the same terms as the deal (`commands._rng_for`): production passes a
    `SystemRandom` and a test passes a seeded one, so a code is reproducible
    under a seed without a predictable code ever reaching a real game.
    """
    return f"{rng.choice(WORDS)}{rng.randint(_DIGITS_LOW, _DIGITS_HIGH)}"


def looks_like_code(token: str) -> bool:
    """Whether `token` has a code's shape, ignoring case.

    A shape test, not an existence test — whether the code names a live game is
    the repository's answer. Used to tell the two token forms apart for
    documentation and refusal wording; resolution itself tries both, because a
    code and a 32-hex id can never match the same row.
    """
    return bool(CODE_PATTERN.fullmatch(token.strip().lower()))
