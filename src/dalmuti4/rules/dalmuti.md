# The Great Dalmuti — vendored rules digest

Source (canonical): https://media.wizards.com/2015/downloads/ah/great_dalmuti_rules.pdf
  — the official Wizards of the Coast rulebook, 16 pages, © 1995 Wizards of the
  Coast, part number 30021796000001 EN. Retrieved 2026-07-19.
Source (cross-check): https://en.wikipedia.org/wiki/The_Great_Dalmuti — retrieved 2026-07-19.
Version/edition: 1995 Wizards of the Coast edition, designed by Richard Garfield.
  PDF internally dated 2007-07-05, re-issued 2015-09-30.
Status: VENDORED AND IMMUTABLE. This file is the oracle. Updating it is a
recorded decision, never a re-fetch.

> Terminology warning for implementers: the official rulebook uses the word
> "hand" in two different senses. Under OBJECT OF THE GAME and GOING OUT it means
> a whole deal (from taxation to the moment only one player holds cards). Under
> THE PLAY it means a single trick ("Play continues clockwise until everyone
> passes in a row. This ends the hand"). This digest uses **deal** for the former
> and **trick** for the latter throughout, and never uses "hand" as a rules term.

## Clauses

## Deck composition

### GD-001 | deck composition
The deck contains exactly 80 cards. For each rank R in 1..12 there are exactly R
cards of rank R: one 1, two 2s, three 3s, four 4s, five 5s, six 6s, seven 7s,
eight 8s, nine 9s, ten 10s, eleven 11s, and twelve 12s (78 cards), plus exactly
2 Jesters. Rulebook: "One deck of 80 cards"; "A card's rank also tells you how
many cards of its type are in the deck. The only exceptions are the two Jesters."

### GD-002 | rank names
Rank numbers carry title names, which are decorative and carry no mechanical
weight: 1 The Great Dalmuti, 2 Archbishop, 3 Earl Marshal, 4 Baroness,
5 Abbess, 6 Knight, 7 Seamstress, 8 Mason, 9 Cook, 10 Shepherdess,
11 Stonecutter, 12 Peasants, and Jester (alone) 13.

### GD-003 | Jester nominal rank
A Jester played alone counts as a card of rank 13 — that is, strictly worse than
a Peasant (12), and therefore the weakest card in the deck. Rulebook: "A Jester
played alone counts as a card with rank 13—worse than even the Peasants (12)."

## Player count

### GD-004 | player count
The box and rulebook state 4–8 players. The rulebook adds that the game "is best
with five to eight players, though you can play with four people and with nine or
more." Treat 4–8 as the supported range; 9+ is permitted by the text but the
rulebook gives no deck adaptation for it.

### GD-005 | deck adaptation for small player counts (OPTIONAL)
Under OPTIONAL RULES, "Stripped Decks for Four or Five Players": with five
players, strip out the Peasants (all twelve 12s), leaving a deck of 68 cards.
With four players, strip out the Peasants *and* the Stonecutters (all twelve 12s
and all eleven 11s), leaving a deck of 57 cards. Both arithmetic results are
stated explicitly in the rulebook ("sixty-eight cards", "fifty-seven cards") and
agree with GD-001. This rule is optional; the default deck is always 80 cards.

### GD-006 | joining a game in progress
New players may join only at the beginning of a deal. A joining player enters as
a Merchant, positioned halfway between the Greater Dalmuti and the Greater Peon.
If more than one seat qualifies, the Greater Dalmuti decides the order.

## Initial deal

### GD-007 | who deals
The Greater Peon collects, shuffles, and deals the cards every deal. Dealing
starts with the Greater Dalmuti and proceeds clockwise, one card at a time, until
the deck runs out.

### GD-008 | uneven deals are legal
The entire deck is dealt every deal. Because 80 is not divisible by most player
counts, some players receive more cards than others, and this is explicitly
intended: "Some players may get more cards than others—after all, life isn't
fair!" No compensating adjustment is made.

### GD-009 | looking at cards during the deal
Players may look at their cards while the cards are still being dealt.

### GD-010 | misdeal (exposed card)
If the Greater Peon accidentally exposes a card while dealing, the Greater
Dalmuti decides whether that card goes to its intended recipient or to the
Greater Peon. If the card is awarded to the Greater Peon, the Greater Peon must
replace it with one card drawn at random from their own hand.

## Seating and roles

### GD-011 | role roster and multiplicity
There is exactly one Greater Dalmuti, exactly one Lesser Dalmuti, exactly one
Lesser Peon, and exactly one Greater Peon. Every remaining player is a Merchant.
At 4 players there are zero Merchants; at N players there are N−4 Merchants.
Merchants are described as "varying classes", i.e. they are strictly ordered
among themselves by seat, not interchangeable.

### GD-012 | seating order and the meaning of direction
Players are seated in a circle in descending social order, with each successive
rank to the *left* of the previous one. The rulebook fixes left as the clockwise
direction: the Lesser Dalmuti "sits to that person's left", play "proceeds
clockwise", and the Lesser Peon is the player to the Greater Peon's *right*.
Therefore, going clockwise from the Greater Dalmuti, the order is: Greater
Dalmuti, Lesser Dalmuti, Merchants in descending class, Lesser Peon, Greater
Peon, and then back around to the Greater Dalmuti.

### GD-013 | first-game seating determination
For the very first deal of a session there is no prior finish order, so seating
is determined by a draw: shuffle and fan the deck and let each player draw and
reveal one card. Best (lowest-numbered) card is the Greater Dalmuti, who takes
the seat of their choice. Second-best is the Lesser Dalmuti, seated to the
Greater Dalmuti's left, and so on around the playing area. The worst card is the
Greater Peon; the player to the Greater Peon's right is the Lesser Peon.

### GD-014 | draw ties and Jesters in the draw
For the seating draw, Jesters count as the worst possible cards. Ties are broken
by the tied players drawing additional cards.

## First round / no-hierarchy-yet case

### GD-015 | the first deal is not special by default
Because GD-013 establishes a full hierarchy before any cards are dealt, the first
deal of a session is played exactly like any other: taxation (GD-018, GD-019)
occurs, and the Greater Dalmuti leads the first trick (GD-026). The base rules
contain no "no-hierarchy" case.

### GD-016 | First Deal Revolution (OPTIONAL)
Under OPTIONAL RULES: "The first deal automatically has a revolution, so no taxes
are collected. If the Greater Peon is dealt both Jesters, he or she may still
call a greater revolution as usual." This optional rule is the only way the first
deal differs from later deals, and it does not change who leads.

## Taxation / card exchange

### GD-017 | taxation is mandatory for the Peons
Taxation happens after the deal and before the first lead. "Before play begins,
the Peons must pay taxes." It is not optional for the Peons and cannot be
declined, except by a revolution (GD-023).

### GD-018 | Greater Peon / Greater Dalmuti exchange — the giver does NOT choose
The Greater Peon must give their **two best cards** — best meaning
lowest-numbered, per GD-028 — to the Greater Dalmuti. The Greater Peon has no
discretion over which cards to give. In exchange the Greater Dalmuti gives back
**any** two cards of their own choosing. The rulebook is explicit on the
asymmetry: "The Greater Peon chooses his or her two *best* cards to give to the
Greater Dalmuti, and in exchange the Greater Dalmuti chooses *any* two of his or
her own cards to give to the Greater Peon."

### GD-019 | Lesser Peon / Lesser Dalmuti exchange
The Lesser Peon and Lesser Dalmuti perform the same exchange as GD-018 but with
one card rather than two: the Lesser Peon must surrender their single best
(lowest-numbered) card, and the Lesser Dalmuti returns any one card of their
choice.

### GD-020 | exchanges are simultaneous
"All exchanges happen at the same time." Neither Dalmuti may see the cards they
are receiving before choosing the cards they give away.

### GD-021 | Merchants pay no tax by default
Merchants neither give nor receive cards during taxation in the base game.

### GD-022 | Merchant Exchange (OPTIONAL)
Under OPTIONAL RULES: during taxation, the highest-class Merchant may choose one
card at random from another Merchant of their choice and exchange it with a card
of their own. This is the only Merchant-to-Merchant transfer in any published
rule here.

## Revolution / greater revolution

### GD-023 | revolution
Any player dealt both Jesters may — but is not required to — call a *revolution*.
A revolution cancels taxation entirely for that deal: no cards change hands
between any Peon and any Dalmuti. A revolution does not change seating, roles, or
who leads.

### GD-024 | greater revolution
If the player who declares the revolution is specifically the Greater Peon, it is
a *greater revolution*. In addition to cancelling taxation, all players exchange
seats with their opposites: the Greater Peon becomes the Greater Dalmuti, the
Lesser Peon becomes the Lesser Dalmuti, and so on, reversing the entire social
order for that deal. Because roles are reversed before play, the new Greater
Dalmuti (the former Greater Peon) leads the first trick.

### GD-025 | revolution declaration window `[SOURCE SILENT]`
Both sources state only that a revolution is called by a player "dealt" both
Jesters, implying the window is after the deal and before taxation resolves.
Neither source specifies the exact declaration protocol: whether declaration is
required before any player picks up their tax cards, whether a player may decline
and then change their mind, or how simultaneous claims by two different players
holding one Jester each are handled (impossible — there are only two Jesters and
a revolution requires both, so at most one player can ever qualify).

## Trick play — leading

### GD-026 | who leads the first trick of a deal
The Greater Dalmuti leads the first trick of every deal. Play then proceeds
clockwise. (After a greater revolution, this is the player who was the Greater
Peon before the reversal — see GD-024.)

### GD-027 | what constitutes a legal lead
A lead is a *set*: one or more cards of the same rank, played face up. "A set is
simply one or more cards." There is no upper bound on set size other than the
number of same-rank cards the leader holds (at most twelve, for rank 12), and no
restriction on which rank may be led. Jesters may be incorporated per GD-032.

## Trick play — following

### GD-028 | RANK ORDERING DIRECTION — LOW NUMBERS ARE POWERFUL
**In The Great Dalmuti, a LOWER rank number is a STRONGER card.** Rank 1 (The
Great Dalmuti) is the single most powerful card in the deck; rank 12 (Peasants)
is the weakest numbered rank; a lone Jester at nominal rank 13 is weaker still
and is the weakest card in the game. The rulebook states this three separate
times: "The lower the rank, the better the card"; "(Remember, the lower the rank,
the better the card.)"; and "the lower the rank, the better the card, with the
Jesters considered the worst cards."
**This is the OPPOSITE of President (see president.md, PR-023). An
implementation that sorts Dalmuti ranks ascending-is-weaker will run and will be
wrong.** A set of rank X beats a set of rank Y (of equal size) if and only if
X < Y.

### GD-029 | following a lead
On their turn a player must either play a set containing **the same number of
cards** as the current set on the table, at a **strictly better (lower) rank**,
or pass. There is no third option.

### GD-030 | card count MUST match the number led
**Yes — The Great Dalmuti requires the number of cards in a play to exactly match
the number of cards led.** The rulebook: "each player can either play a set of
the same number of cards of better rank or pass." A set of three 8s can be beaten
only by three cards of rank 7 or better; it can be beaten by neither two nor four
cards of any rank. This constraint holds for the entire trick — the count is
fixed by the lead and never changes mid-trick.

### GD-031 | ties do not beat
A set of equal rank and equal size does not beat the set on the table, because
the following play must be of *better* rank. Equal-rank plays are illegal, not
merely ineffective. The rulebook offers no "equal beats" variant.

## Wild cards

### GD-032 | Jesters are wild when accompanied
"When played along with one or more other cards, Jesters take on the rank of the
other cards." A Jester played together with one or more natural cards of rank R
counts as an additional card of rank R, increasing the set's size by one without
changing its rank. Example: two natural 5s plus one Jester is a legal three-card
set of rank 5.

### GD-033 | Jesters cannot improve a set's rank
Because a Jester adopts the rank of its companions, it can never make a set
stronger than the natural cards in it — only larger. There is no way to play a
Jester as a rank better than the cards it accompanies.

### GD-034 | a lone Jester is the weakest single
A single Jester played by itself is a one-card set of rank 13, which loses to
every other single card in the deck and can beat nothing. It is legal to lead it
(no rule forbids leading any set), but nothing can be played on it except a pass,
since no rank is worse than 13.

### GD-035 | Jester-only sets of size 2 or more `[SOURCE SILENT]`
Neither source states what happens when both Jesters are played together with no
natural card. The wild rule (GD-032) is conditioned on "played along with one or
more other cards", and the rank-13 rule (GD-003) is conditioned on a Jester
played "alone" (singular). A two-Jester set with no companion satisfies neither
condition as written. The rulebook also does not cap how many Jesters may appear
in one set (at most 2 exist, so the practical question is only whether a set may
be 100% Jester).

## Passing

### GD-036 | passing is always available
A player may pass on their turn at any time, including when they hold a legal
play. Nothing compels a player to beat the current set.

### GD-037 | A PASSED PLAYER IS NOT OUT FOR THE TRICK
**A player who passes may still play later in the same trick when the turn comes
around to them again.** Rulebook, verbatim: "A player who chooses to pass may
still play later in the hand, when it's his or her turn again." This is a
first-class rule of The Great Dalmuti, not a variant, and it differs from the
common house treatment of President. The trick therefore ends only per GD-038,
never by counting how many distinct players have passed once.

## Trick end and next lead

### GD-038 | when a trick ends
A trick ends when every player passes consecutively — "Play continues clockwise
until everyone passes in a row." Given GD-037, this means every other player must
pass in an unbroken sequence following the most recent play; a single
intervening play resets that sequence. The Greater Peon then collects the played
cards and puts them aside, face down, out of play for the rest of the deal.

### GD-039 | who leads the next trick
The player who made the last (and therefore best) play of the trick just ended
takes the lead for the next trick.

### GD-040 | lead when the trick winner has gone out
If the player entitled to lead under GD-039 has gone out (has no cards left), the
lead passes clockwise to the next player who still holds cards. Rulebook: "After
a player goes out, play continues clockwise as usual. If no one plays a better
set, then the lead passes clockwise to the next player who still has cards."

## Going out

### GD-041 | going out
A player who plays their last card has *gone out*. Going out is not an action a
player declares; it is the automatic consequence of a legal play that empties the
hand.

### GD-042 | leading or playing your last cards is legal
Nothing in either source restricts which play may be a player's last. A player
may go out on a lead, on a following play, or on any set size, including by
playing a lone Jester. No "cannot end on X" rule exists.

### GD-043 | play continues after a player goes out
A player who has gone out sits out the remainder of the deal but the deal does
not stop. Remaining players continue in clockwise rotation, skipping players who
are out, to determine the remaining finish positions.

### GD-044 | finish order is recorded
The order in which players go out is recorded in full, because it is the sole
input to the next deal's role assignment (GD-046). Ties are impossible: exactly
one player goes out per emptying play.

## Round end

### GD-045 | when the deal ends
The deal ends when all players but one have gone out. The single remaining player
— who never emptied their hand — occupies last place and becomes the Greater Peon
for the next deal. Their remaining cards are simply not played.

## Role reassignment

### GD-046 | mapping finish order to next deal's roles
For the next deal, players are re-seated strictly by finish order. The first
player to go out becomes the Greater Dalmuti and takes their seat; the second
becomes the Lesser Dalmuti and sits to the Greater Dalmuti's left; each
subsequent finisher is seated clockwise in the order they went out, filling the
Merchant seats in descending class; the second-to-last finisher becomes the
Lesser Peon; and the one player who never went out becomes the Greater Peon.
Note that this reproduces exactly the seating invariant of GD-012.

## Scoring

### GD-047 | the base game has NO scoring and NO victory condition
The base game does not score and never declares a winner. "Each hand of The Great
Dalmuti card game is played for its own sake: Becoming the Greater Dalmuti is
winning and becoming the Greater Peon is losing." Wikipedia concurs: "There are
no victory conditions. Play continues until the players end the game by mutual
consent, or an agreed-to time limit is reached."

### GD-048 | Scoring (OPTIONAL)
Under OPTIONAL RULES: as each player goes out, they score 1 point for every
player still holding cards at that moment. Players agree in advance on a number
of deals to play; highest total score at the end wins. "Twenty hands is a fine
number to start with." Under this rule the last player scores 0.

### GD-049 | Philanthropic Scoring (OPTIONAL)
Layered on top of GD-048: the Greater Dalmuti scores 1 additional point at the
end of a deal if the Greater Peon goes up in status, and the Lesser Dalmuti
scores 1 additional point if the Lesser Peon goes up in status.

## Edge cases the sources explicitly address

### GD-050 | exposed card during the deal
See GD-010 — this is the rulebook's only misdeal provision, and it is explicit.

### GD-051 | seating-draw ties
See GD-014 — explicitly resolved by redrawing among tied players.

### GD-052 | the Peon's forced exchange is asymmetric by design
See GD-018 and GD-019. The asymmetry (Peon must give *best*, Dalmuti gives *any*)
is the core mechanic and is stated with deliberate emphasis in the source. An
implementation that lets the Peon choose which cards to surrender is wrong.

### GD-053 | lead passing past players who are out
See GD-040 — explicitly addressed in the rulebook.

### GD-054 | non-mechanical flavor rules
The rulebook's More Appropriate Seating and Other Status Symbols and Perks
sections (ranked chairs, crowns, first choice of snacks) are explicitly flavor
and have no mechanical effect. Listed here only so an implementer does not
mistake them for state.

## Source disagreements

1. **Deck description.** Wikipedia describes the deck as "two 40-card decks
   consisting of twelve 12s, eleven 11s, …". The official rulebook says "One deck
   of 80 cards". The card *contents* enumerated by both sources are identical and
   total 80; only the framing differs, and Wikipedia's "two 40-card decks" phrasing
   is misleading (the deck does not consist of two identical halves).
   **Canonical: the official rulebook — one 80-card deck (GD-001).**

2. **Player count.** Wikipedia's infobox says "3+" players. The official rulebook
   cover says "PLAYERS: 4–8" and the text says best with 5–8, playable with 4 or
   9+. Three players cannot fill the four distinct roles required by GD-011.
   **Canonical: the official rulebook — 4–8 (GD-004).**

3. **Taxation wording.** Wikipedia says the Greater Peon gives "the lowest two
   cards in their hand"; the rulebook says the Greater Peon gives their "two
   *best* cards". These agree, because in Dalmuti low rank *is* best (GD-028).
   Noted only because the two phrasings look contradictory to a reader who has the
   rank direction backwards. **No substantive conflict.**

4. **Passing.** Wikipedia's summary does not mention that a passed player may
   re-enter the same trick; the official rulebook states it explicitly. This is an
   omission rather than a contradiction, but it is the single most commonly
   house-ruled point in this family of games, so the rulebook text is quoted
   verbatim in GD-037. **Canonical: the official rulebook — passed players may
   play again (GD-037).**

5. **Seating direction.** Wikipedia describes the Greater Peon as sitting to the
   Greater Dalmuti's right and the Lesser Peon to the Greater Peon's right; the
   rulebook describes the Lesser Dalmuti as sitting to the Greater Dalmuti's left.
   These are consistent once "left = clockwise" is fixed (GD-012). **No conflict.**

6. **pagat.com.** pagat.com has no dedicated The Great Dalmuti page — the URL
   https://www.pagat.com/climbing/dalmuti.html returns HTTP 404 as of 2026-07-19.
   Dalmuti is referenced only in passing from pagat's climbing-games index. It was
   therefore not usable as a cross-check source.
   officialgamerules.org/game-rules/the-great-dalmuti/ returned HTTP 403 and was
   likewise not consulted.

## Gaps requiring a decision

- **GD-025** — Revolution declaration window. Must decide: at exactly what point
  a player holding both Jesters declares a revolution (before taxation begins vs.
  after seeing tax cards), and whether declining is final for that deal.
- **GD-035** — Jester-only sets. Must decide: whether two Jesters may be played
  together as a two-card set with no natural companion, and if so what rank that
  set has (13? unplayable-on? illegal?). The sources' wild rule and rank-13 rule
  are each conditioned on a case this play does not satisfy.

Two further points are worth flagging as *derived rather than stated*, though
they are not gaps in the sense above:

- GD-005 (stripped decks) gives no adaptation for 9+ players even though GD-004
  permits that count. If 9+ is supported, deck adaptation is an open decision.
- GD-011 requires 4 distinct role-holders, which is why 4 is the practical
  minimum; the rulebook never says this in so many words.

## Derived clauses (rulings recorded in decisions.md)

These are not in the source. Each was ruled on because the engine must decide
the case and the oracle does not (req~q.rules-fidelity~1's silent-oracle
obstacle). Changing one is a decisions.md amendment, never an edit here alone.

### GD-005a | supported player count (derived, D-004)
The supported range is 4 to 8 players. GD-004 permits 9+ but GD-005 gives no
deck adaptation for it, so 9+ is out of scope and a lobby above 8 is refused
naming the maximum. Resolves the GD-005 gap.

### GD-025a | revolution declaration window (derived, D-004)
A player holding both Jesters declares the revolution immediately after the
deal and before taxation begins. Declining is final for that deal; a player may
not wait to see tax cards and then declare. Resolves the GD-025 gap.

### GD-035a | Jester-only sets (derived, D-004)
Two Jesters may be played together as a two-card set at nominal rank 13,
consistent with GD-034's lone-Jester rank-13 rule. Such a set is therefore the
weakest playable two-card set and is beaten by any two-card set of a numbered
rank. Resolves the GD-035 gap.
