# The Researcher keeps its conversation between tickets (SYRD-1260)

## What happened

`research-stage enable` declares its Researcher `ephemeral`. An ephemeral role's first hand-off of a ticket is preceded by
a `/clear`, so the Researcher forgot what it had found for one ticket before it read the next, even when the second
question followed from the first.

## The rule

- A ticket's first hand-off **in Research, to the owner of that stage**, is made in the conversation the pane is in, with no
  `/clear`.
- Unless the Director says the topic is new: `--new-topic` on `create-ticket --research` or `research-brief`. Then one
  `/clear` and the hand-off, as before. The brief's comment says so.
- `force-fresh-context` on the ticket still means a clear.
- Everything else follows the rules it followed: the same role's tickets in other stages, a finding returned after a real
  clear, and all other ephemeral roles.

It is keyed on the stage and its owner, not on the role's name or a new default, so a project that exists needs no change to
its workflow document, and a role of another name that owns the stage is covered. The role stays `ephemeral`: that is also
what allows its fallbacks and `fallback_level`.

## How

**The record.** A clear is a row in `ticket_role_session_clears`. A hand-off without one writes the same row with
`kept_at = cleared_at`. Everything that reads "this ticket was handed to this role, then" goes on working. Whatever records
a real clear or a new pane later (a returned finding's clear, a provider switch) moves `cleared_at` alone, and the row says a
clear again, with nothing else to change.

**Who is left behind.** `ticket_context_superseded` ignores other tickets' kept rows: taking up the next research ticket in
the same conversation leaves no earlier one behind. A finding returned after another research ticket is therefore handed
over with no `/clear`; one returned after a new topic gets today's one clear, or its restore on a pull board.

**The listener.** `_clear_role_session` asks `research_keeps_conversation` where it would clear, and records the hand-off
with it instead of typing `/clear`. The trace says `research_conversation_kept`. A board from before the function clears as
before.

**Pull boards.** The ticket is bound to the conversation the pane reports, however that began and whichever ticket had it
first, so that it can be restored later. The checkout to go back to is the one the pane was at when the ticket was taken up
(`ticket_context_entries`), since the conversation's own start may be several tickets old.

**Usage.** The ticket's round names the shared conversation from the start, so each round counts its own part of it.

**A brief written anew.** `--new-topic` on a ticket the researcher already had sets its records of that conversation aside
(`set_aside_conversation`), so the next hand-off is a first one: one clear, and none for later rounds. While the ticket is
in Research and handed over it is refused, as nothing would be cleared.

## When the conversation cannot be kept

A fresh start is right then. The board does not see a compaction, and on a board without a pull policy not a restart either,
so the hand-off does not guess: for every research ticket but a new topic, `ticket_research_handoff` names the five latest
earlier findings, a file with its commit or the ticket whose comments hold it. It is in the notice because an existing
project's Researcher prompt is stored in its workflow document; `RESEARCHER_PROMPT` says the same to projects that enable
the stage later.

- **A switch to a fallback provider, or back:** a new pane, a fresh conversation, and the next ticket is delivered into it
  with no `/clear`. A ticket open at the switch goes on in the new pane, as before.
- **A restart:** the same.
- **A full context:** the CLI compacts by itself, in the same conversation. An agy pane compacts at 200K tokens unless the
  role has a `compact_at` (SYRD-1067), and the Researcher as `research-stage enable` declares it has none. Measured
  2026-12-29 on agy's own records of this project's main and app roles since 2026-12-24 (agy 1.6, `gemini-4-neon` and
  `gemini-4-helium`): 24 compactions, at 186K to 209K tokens, down to 14K to 18K, after 1 to 105 model calls in the
  running turn (median 11.5). Each time the same conversation went on, for 1 to 259 further calls and up to 9 further
  prompts, and no conversation went above 209K. None of these was a Researcher or ran the low variant.

## Limits

- Without a pull policy, a finding returned after a new pane (a restart, or a switch with nothing open) and another research
  ticket is handed over with no `/clear`, into that other ticket's conversation. Before, it got one. A clear would only throw
  away the later ticket and bring nothing back. With a pull policy its own conversation is restored.
- A question about another ticket put to the Researcher clears its conversation, as work in another stage does.
- Where the role is an implementer whose model follows the ticket's complexity, a research ticket that needs another model
  still gets it, in a new pane.
- The conversation grows until the CLI compacts it, a new topic or a restart.

## Upgrade

Migration `pgu1163` adds two columns, `research_keeps_conversation` and a five-argument `set_research_brief`, and replaces
four functions with the same signatures. The four-argument `set_research_brief` stays for an older service.

## Test

`tests/research_conversation_test.py`, through the real server and listener.
