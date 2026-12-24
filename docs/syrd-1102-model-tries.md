# SYRD-1102: the cheapest setting for each level, found by trying

The Director's guide says how to use it ("Finding the cheapest setting by trying"). This note is why it is built this way.

## The parts

| File in `scripts/ticket_board` | Does |
| --- | --- |
| `model_choice.py` | the rules, without a board: what may be tried, what a ticket starts with, when a level changes |
| `model_cost.py` | what a round used, and what that costs us |
| `model_outcomes.py` | finished tickets as evidence, the Director's notice and report |
| `model_tries.py` | the listener's side: what is ready now, the start of a ticket, the pass over finished ones |
| `model_tries_ops.py` | the Director's operation and commands |
| `hermes_usage.py` | tokens from Hermes's own store |

`pgu1110` adds four tables that no role can read, and the columns `rated_usd`, `allowance_points` and `waited_seconds` on
`ticket_token_usage`. Those columns are
filled whether the tries are on or not, but only a ticket with a decision is evidence, so nothing from before the switch is
compared. A decision is made once, at the first hand-over, and kept for the ticket.

## Cost

- **Two figures.** `Used.points` is what a round used; `Used.costs_us` is what we pay. Credits and `:free` models have `{}`
  for the second, a stated zero with its reason in `COSTS_NOTHING`. `None` is "not known", and one unknown round makes
  the ticket unknown.
- **No ratios.** Comparisons are of differences, by a permutation test, so nothing divides by a cost or takes its logarithm.
  A group without any spread is not certain for that: the smallest chance a permutation test can give depends on the numbers alone.
- **Errors belong to parts.** A figure is kept in parts that share an error (Claude's table, agy's readings). Between two
  settings on the same plan the table's error cancels. Between two plans the comparison has to hold at both ends.
- **Claude's share of the week** is an estimate: Anthropic publishes no figure for a plan. 0.105 points for a rated dollar is
  the most that syrd's transcripts had used in a week that hit the limit of a Max 5x plan. If it is wrong it is wrong for every
  Claude setting alike, which is why it can only matter against agy.
- **agy** reports what is left of the week. A round is the reading before it less the one after it, at most ten
  minutes off, and unknown if the week began anew, ran out, or another role used the same allowance in between.
- **The same model on credits and on the plan** is one setting for quality and two for cost.

## A fair comparison

- **Alike tickets.** Each decision records every way of paying the ticket could have been given (`ways`). Tickets are compared
  only with those that had the same choice. Otherwise a fallback that takes small tickets only would look cheap, and what
  is left to the role's own CLI would look dear, there and against its own other settings.
- **A win belongs to a setting, and is earned on its own tickets.** "This way before that one" is kept with the setting that
  won. When another setting takes its place within the way, or a new version of its model does, nothing is inherited: the new
  one starts tickets only where its own ones, 10 each side, show that it costs us less than the other way. Less use within a
  way does not show that, because Audit's part, which the plan pays, may be larger. Until then the other way is used, and
  the Director is told. A new version of the one that lost is tried against the winner.
- **Bad work loses** between two ways as it does within one: from 10 tickets each side, however little it costs, and also for
  a role whose own provider it is. A way that had to give way needs 10 new tickets to win again. Where each of the two is
  worse in something, rounds or returns, nothing changes, or they would take turns.
- **How often that is wrong.** Every ticket is another look, so chance has many tries. In 192 invented projects of 300 tickets
  with two ways of equal work and equal cost, a role left its own provider for its work in 25, and a free model that had won was
  given up in 19. With `OUT_CHANCE` at 0.5% these were 58 and 27; it is 0.2%.

## Out of sight

- A start with another setting goes through the same switch as a complexity level's, and leaves the same record.
- If the CLI refuses it, the ticket starts with the normal one and nobody is told: that is not the Director's problem. A
  relaunch that failed with the pane gone alerts as before.
- `model_tries_unseen_test` does the same work twice, once as a try and once as the level's own choice, and compares every
  route, page, notice, answer and read command. A model that differs from the level table can be seen on the ticket, as
  the model always could; the level's own choice differs from the table just as often.

## How long it takes

`model_choice_test` runs invented models whose real cost and quality are known, 300 tickets of a level, six times each:

| Case | Right | The last change came after |
| --- | --- | --- |
| less effort is enough | 5 of 6 | 35 to 288 tickets, middle 61 |
| a larger model needs less in all | 6 of 6 | 65 to 234, middle 213 |
| the normal setting is right | 6 of 6 | never changed |
| the best one turns bad after 150 | 6 of 6: 5 changed back, 1 had never changed | 156 to 176, middle 164 |

With two ways of paying, eight times each:

| Case | Result |
| --- | --- |
| a free model wins, and its work turns bad after ticket 150 | 8 of 8: it won after 34 to 102 tickets and was given up after 155 to 164 |
| agy takes only small tickets and needs as much for the same ticket | no change in 8 of 8 |
| agy takes only small tickets and needs a fifth | it won in 8 of 8, after 62 to 222 tickets |

It is slow because one ticket's cost can be several times another's of the same level, and because every finished ticket
is another look, for which `CHANCE` is 1% and not 5%.
