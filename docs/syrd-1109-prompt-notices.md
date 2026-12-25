# Notices reach a free pane promptly (SYRD-1109)

On 2026-12-23 a User's acceptance did not reach an idle Director pane for minutes.

## Why a round was slow

Read-only samples of the live listener (release 8c5fcfae, 2026-12-25) found it asleep in its own `sleep` calls 62% of
the time, and in tmux for almost none of it. A look at a quiet pane sleeps one to two seconds between captures. The
round's idle passes looked at every pane, one after another, more than once. More panes and a loaded host made it longer.

## What changed

* **Panes are looked at together.** One sweep takes about as long as one look: 12.0 s became 1.8 s for eight panes.
* **A turn end starts a round at once.** The listener reads the hook state files every half second while it waits
  (`turn_end_wake`). A turn end frees that role's waiting notices and ends the wait. The round then delivers them in its
  usual order, so what the finished turn changed (leases, reports, replaced notices) is recorded first. The pane gate
  still decides every delivery.
* **A busy pane is tried again within 15 seconds.** Other holds keep doubling up to five minutes. A delivery pass looks
  at a held notice once (`claim_notification`, pgu1114). Without that, a pass over many of them found the first due
  again before it reached the last, and the round never ended. It also looks once at a pane it finds busy, whatever
  number of notices wait for it.
* **The User's decisions go first** among due notices: a ticket leaving User Review, a question asked there, and the
  User's own comment or edit (`claim_notification`, pgu1114).
* A round over 30 seconds is written to the listener's log.

## Limits

* A notice still takes one round to leave: a few seconds. A turn that ends while a round runs is served by that round or
  the next one.
* Deliveries are still made one at a time. A pane that is slow to take a message delays the next by up to the
  submission confirmation (15 s).
* A User's decision that is not yet due does not stop another notice from going first.
* A runtime with no turn-end hook word is served by the rounds, as before.
