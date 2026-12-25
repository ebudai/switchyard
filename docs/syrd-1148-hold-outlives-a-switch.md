# SYRD-1148: a role does not go back to a provider that is still out of quota

## What happened

On 2026-12-24 main's API credits ran out, and the board moved it to its fallback. That worked, but the board then said
"primary hold cleared; returns on next fresh session", with nothing refilled. At its next ticket main would have gone back
to the empty credits, failed, been held and switched again, for every ticket until the refill. Plan quotas had the same
fault: most of that day's holds on Claude ended this way.

A switch starts the new pane first, and the board records it a few seconds later. A listener pass in between saw the role
on another CLI and ended its hold as `reassigned`, as if a person had moved it. (With a fallback on the same CLI it said
`replaced`.) The switch then found no hold to keep.

## What changed

**The hold stands until the move is recorded.** While the board is moving a role to or from a fallback, or is starting it
again after such a move failed, a listener pass does not end its hold because the pane is another. The record of the switch
then ends it as `fallback_switched`, which keeps the role off that provider until the deadline. If the hold was ended first
all the same, the record corrects it.

**The API credits stay held until the refill probe has had an answer.** Their deadline is only the next check. This now
also holds when the role has moved on to a further fallback, and `holds`, `switchyard status` and the board page say
"primary hold cleared" only after that answer.

**The upgrade (pgu1112) puts right what was lost**, for roles that are on a fallback when it runs: holds with a deadline
ahead, and those on the API credits whatever their deadline. The entry's history shows `corrected`, with what it said before.

`switchyard set-role-runtime` and a manual restart end a hold as before, and so does `clear-provider-hold`.

## Limits

- A listener that is restarted while a switch is running loses that switch's result
  ([SYRD-1155](syrd-1155-role-left-without-a-session.md)). The role then runs on its fallback with no record of it, and its
  hold still ends as `reassigned`.
