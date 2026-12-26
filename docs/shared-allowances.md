# Shared allowances: API credits and free requests for several projects

Two allowances belong to an account, not to a project: the monthly Anthropic API credits, and OpenRouter's free requests of
the day. Without this service each project knows only its own use. Two projects can then start a ticket on the same last
part, and both stop halfway.

A small service on the host keeps one record for all projects, on the host and in VMs. Before an ephemeral role starts a
ticket on such an allowance, the service reserves what the ticket is expected to need. When there is not enough, the ticket
starts on the role's next choice right away.

## Set it up

You do this once per host. Without `--apply` each command only shows what it would do.

1. Say how many dollars of credits a month brings, and on which day (UTC) new ones come:

   ```
   sudo /opt/switchyard/current/scripts/switchyard-shared-allowances set-credits --amount 100 --reset-day 1 --apply
   ```

   In the middle of a month, add `--left DOLLARS` with the amount Anthropic's own billing page shows. Use before that moment
   is then not counted. OpenRouter needs no setting: its own counter is read.

2. Start the service:

   ```
   sudo /opt/switchyard/current/scripts/switchyard-shared-allowances install --apply
   ```

3. See what it knows, after a minute:

   ```
   sudo /opt/switchyard/current/scripts/switchyard-shared-allowances status
   ```

After an upgrade of Switchyard, run `install --apply` again: it restarts the service on the new release if it is
running. A service you stopped, disabled or masked stays that way, and the last line says so. A first install that fails
leaves nothing installed: fix what it names and run it again.

Until the service runs, every project works as before. A project whose board is older than this is passed over.

## What you see

`sudo switchyard status` has a section for it, on the host and in a VM. Without `sudo` it covers only projects whose files
your account can read:

```
SHARED ALLOWANCES
  free OpenRouter requests: left: 640 requests of 1000 requests, more from 2026-12-25 00:00 UTC; reserved: 180 requests (syrd 180 requests); used by syrd
  API credits: left: $61.40 of $100.00, more from 2027-01-01 00:00 UTC; reserved: $27.00 (sapi $27.00); used by sapi, syrd
```

- **left** already has the use so far taken off; **reserved** is the part of it that running tickets may still need.
- **unknown** means just that. A ticket then starts without a check, and is counted.
- A project sees another one only as a name and an amount, never its tickets.

## What is reserved

| | Reserved for a ticket |
| --- | --- |
| Small, medium, large | 75, 180, 450 model calls: the most its [size](onboarding/switchyard-director-guide.md) stands for, and half as many again for one more round |
| No size | as a large one |
| A review | 75 calls |

For the credits, a call is priced at what this project's own calls on them cost lately, or at 15 cents while there are fewer
than 20.

- **While the ticket runs**, what it really used replaces the estimate. A ticket that needs more than was reserved goes on.
- **The rest is given back** when the ticket is done, cancelled, blocked or put back in the backlog, when its role moves to
  another provider, and when its session has been gone for five minutes.
- **The next choice:** where a role has several fallbacks, free models are asked first, then the credits, then plans. The
  project's own rules come first: a model it may not use is never chosen. The role's own provider stays its first choice.
- **Nobody waits for another project.** First come, first served. A role with nothing else to start on starts anyway.
- **Requests a minute:** OpenRouter allows 20 for the whole account. They are divided evenly among the panes that use it.

## When the provider refuses

The count can be wrong, because use outside Switchyard is not seen. So a refusal by the provider always wins. When one
project is refused, no project starts a ticket on that allowance until the time the provider or the hold gives, or until any
project gets an answer again. A ticket that is already running is not stopped by another project's refusal.

If the count of the credits is wrong, correct it with `set-credits ... --left DOLLARS --apply`. That also ends a refusal
that is older.

## Different accounts, and projects that take no part

By default all projects share one account for each allowance. Give a project its own with a name you choose:

```
sudo /opt/switchyard/current/scripts/switchyard-shared-allowances project sapi --account anthropic_api_credits=work --apply
sudo /opt/switchyard/current/scripts/switchyard-shared-allowances set-credits --account work --amount 50 --reset-day 15 --apply
```

`project sapi --take-part no --apply` leaves a project out: it reserves nothing, is not counted, and starts its tickets as
before.

## What keeps the record honest

- **Only root writes it.** The record (`/var/lib/switchyard/shared-allowances/record.sqlite3`) says what each project may
  use, and your settings (`/etc/switchyard/shared-allowances/config.json`) how much there is. A project that could write
  them could take another's share or raise the amount.
- **No project can call the service.** It asks each board, over the connections the [phone bridge](user-notifications.md)
  uses, and a board takes answers only from root. A board can say only what its own tickets need and used; OpenRouter's
  daily counter is capped at OpenRouter's 1,000/day limit and cannot be raised within a UTC day.
- **No project can hold everything back for good.** It has at most 20 reservations. One that used nothing for a day, or
  whose board has been silent for an hour, holds nothing back. A refusal ends at the latest when the
  allowance begins anew. A project can still report a wrong use or refusal, since only its own board knows them. The
  service's `status` names the project behind each, and you can leave it out.
- **No key is read, sent or shown,** nor anything made from one.

## When it cannot help

If the service stops or cannot read its record or settings, tickets start without asking, as before, and the Director of
each project that uses a shared allowance is told once. `status` and `journalctl -u switchyard-shared-allowances` say why.

A damaged record can be set aside with `switchyard-shared-allowances new-record --apply`. Nothing is lost by it: every
board names its running tickets and their use again within a minute. Only OpenRouter's counter is unknown until the next
time a pane reads it.

Nothing here ever pays for a request.
