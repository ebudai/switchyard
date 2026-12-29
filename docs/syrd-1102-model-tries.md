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
| `attempt_restart.py` | an attempt that is done again on a stronger model (SYRD-1262) |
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

## Who is tried, how often (SYRD-1262)

- **Shares.** 1 in 10, then 1 in 4 after 3 good tickets, then 1 in 2 after 6 (`SHARES`, `STEPS`). "Good" is compared with
  alike tickets of what is in use: no more rounds or returns, and no more use. A smaller first share finds a good
  model later, a larger one spoils more tickets with a bad one. Steps that wait for certainty would come no sooner than
  the change of the level itself, which needs 10 tickets.
- **What it does.** 150 tickets of complexity 2 in each of 8 invented projects, with a model of the level below on trial.
  One that does well gets half the tickets after 39 (at most 45) and the level after 44 (at most 50). One that does
  badly is given 8 (at most 9) of the 150, of which 6 (at most 7) go badly, and never gets a larger share. Where Audit has
  half of its failures done again, it is given 6.
- **Against the rule before**, on 200 tickets in 10 projects: the good model took the level after 45 tickets and not 157, and
  in all 10 projects and not 7. The bad one was given 8 tickets and not 4.
- **What it costs.** A setting that had 1 in 5 for itself now starts with 1 in 10, so one with bad luck in its first
  tickets takes longer to make up for it. "Less effort is enough" was found in 20 of 24 projects, before in 23. A free model
  that is as good won in 7 of 8, before in 8.
- **Complexity 3** takes a model from below only once that model is complexity 2's setting, with at least the effort it won
  with. That includes the same model at less effort than complexity 2's normal one. What is evidence there is gathered anew,
  because the older decisions of complexity 3 are recorded as guarded.
  A free model has no rank among the others. It counts as below the normal setting too, until complexity 2 starts with it.
- **A restart is a failure of the setting the ticket started with**, whoever worked on it when it was given up. Two within
  90 days drop the setting, which no ordinary bad ticket does: somebody has read the work and said that it is worth nothing.

## Out of sight

- A start with another setting goes through the same switch as a complexity level's, and leaves the same record.
- If the CLI refuses it, the ticket starts with the normal one and nobody is told: that is not the Director's problem. A
  relaunch that failed with the pane gone alerts as before.
- `model_tries_unseen_test` does the same work twice, once as a try and once as the level's own choice, and compares every
  route, page, notice, answer and read command. A model that differs from the level table can be seen on the ticket, as
  the model always could; the level's own choice differs from the table just as often.

## How long it takes

`model_choice_test` runs invented models whose real cost and quality are known, 300 tickets of a level, twelve times each:

| Case | Right | The last change came after |
| --- | --- | --- |
| less effort is enough | 10 of 12 | 51 to 272 tickets, middle 96 |
| a larger model needs less in all | 12 of 12 | 84 to 224, middle 144 |
| the normal setting is right | 12 of 12 | never changed |
| the best one turns bad after 150 | 12 of 12: 10 changed back, 2 had never changed | 159 to 264, middle 171 |

With two ways of paying, eight times each:

| Case | Result |
| --- | --- |
| a free model wins, and its work turns bad after ticket 150 | 7 of 8: it won after 35 to 104 tickets and was given up after 152 to 162; in one it never won |
| agy takes only small tickets and needs as much for the same ticket | no change in 8 of 8 |
| agy takes only small tickets and needs a fifth | it won in 8 of 8, after 56 to 218 tickets |

It is slow because one ticket's cost can be several times another's of the same level, and because every finished ticket
is another look, for which `CHANCE` is 1% and not 5%.
