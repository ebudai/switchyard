"""Tell the Director, once, when a composer holds a role's notice while its turn is over (SYRD-570).

The anti-clobber hold is right and stays exactly as it was. A pane whose
composer looks typed into -- or whose cursor cannot be read -- keeps its
notices queued, because a person may be writing there: nothing here submits
into the composer, clears it, sends a redraw key, kills anything, or calls the
notice delivered.

What was missing was anyone hearing about it when it lasts. On otto, Hermes
redraw residue held OTTO-71 and OTTO-79's notices for hours while the runtime's
own trusted hook said the turn was over. SYRD-550 stopped that residue reading
as input; any other ambiguous or genuinely stuck composer still holds silently.
So every gate deferral is noted on the board, which keeps one episode per role:

* a composer hold (`HOLD_REASONS`) while the role's trusted hook says idle opens
  the role's episode, and later ones -- for any of its notices -- join it;
* once the episode is older than `alert_after_seconds()`, one ticket_update
  tells the Director: the tickets, the attempts, how long, the gate's reason,
  and what a person can do -- never a second for the same episode;
* the episode closes when its last notice leaves the queue (delivered,
  superseded or dead-lettered), or when a deferral shows the role is really
  working after all: a busy hook, a child at work. An alert still waiting is
  withdrawn; one already sent is followed by one line saying how it ended.

The episode lives in the database, so a restarted listener joins it rather than
starting the clock again.

SYRD-920: an episode is about one draft. On 2026-11-28 a lone `-` in main's
prompt held its notices for about 22 minutes, and the alert, then due after 30,
never came. Each deferral now carries the draft the composer holds
(`draft_fingerprint`: its sha256, length and an excerpt with no control
characters) and the pane; a different draft closes the episode as
`draft_changed` and opens a new one, so someone typing is never reported, and
the alert -- after `alert_after_seconds()`, now 5 minutes by default -- names a
draft nobody has touched for that long.
"""

from __future__ import annotations

import hashlib
import os
import re
from typing import Any

#: How long one draft must sit unchanged before the Director hears of it. A person
#: writing changes the draft, which restarts this (SYRD-920), so it can be short:
#: SYRD-570's 30 minutes let a stray `-` hold main's notices for 22 unreported.
DEFAULT_ALERT_AFTER_SECONDS = 300.0
#: The excerpt of a draft an alert shows: enough to recognise a stray `-`.
EXCERPT_CHARS = 40
#: C0 controls, DEL and C1 controls: an excerpt shows none of them (a newline is shown as ⏎).
CONTROLS = re.compile(r"[\x00-\x1f\x7f-\x9f]")
ALERT_AFTER_ENV = "TICKET_BOARD_COMPOSER_HOLD_ALERT_SECONDS"

#: The gate's reasons that are the composer's: a line that looks typed, or a
#: cursor that cannot be read to tell. Only these, under a trusted idle hook,
#: are a composer hold.
HOLD_REASONS = frozenset({"human_composing", "cursor_state_unavailable"})

#: The gate's reasons that are the role at work: its hook, its screen, its
#: working timer or its children say so. Any of these makes current work
#: authoritative and ends a composer hold. A reason that says neither -- no hook
#: state yet, a startup latch -- leaves the episode as it is.
WORK_REASONS = frozenset({
    "hook_busy",
    "turn_on_screen",
    "hook_blocked",
    "pane_content_changed",
    "working_timer",
    "foreign_runtime_pane_content_changed",
    "foreign_runtime_working_timer",
    "pane_child_work",
    "prior_turn_child_work",
    "orphaned_prior_turn_waiter",
})


def alert_after_seconds(environ: dict[str, str] | None = None) -> float:
    raw = (os.environ if environ is None else environ).get(ALERT_AFTER_ENV, "")
    try:
        value = float(raw) if raw.strip() else DEFAULT_ALERT_AFTER_SECONDS
    except ValueError:
        return DEFAULT_ALERT_AFTER_SECONDS
    return value if value >= 0 else DEFAULT_ALERT_AFTER_SECONDS


def draft_fingerprint(text: str | None) -> dict[str, Any] | None:
    """The draft a composer holds, as an episode keeps it: sha256, length, a short excerpt with no control characters.
    None for a composer that could not be read."""
    if text is None:
        return None
    excerpt = CONTROLS.sub("", text.replace("\n", "⏎"))[:EXCERPT_CHARS]
    return {"sha256": hashlib.sha256(text.encode("utf-8")).hexdigest(), "length": len(text), "excerpt": excerpt}


def trusted_idle(state: Any) -> bool:
    """Whether a hook state is the runtime's own word that its turn is over."""
    from .pane_activity_gate import TRUSTED_IDLE_SOURCES

    return state is not None and state.state == "idle" and state.source in TRUSTED_IDLE_SOURCES


NOTE_SIGNATURES = {
    "draft": "ticket_board.note_composer_hold(bigint, text, boolean, interval, text, integer, text, text)",  # SYRD-920
    "plain": "ticket_board.note_composer_hold(bigint, text, boolean, interval)",  # SYRD-570
}


def _present(ledger: Any, conn: Any) -> str:
    """Which note this board takes: 'draft' (SYRD-920), 'plain' (SYRD-570), or '' for none yet. A listener can be newer
    than its board's migrations."""
    present = getattr(ledger, "_composer_hold_present", None)
    if present is None:
        present = ""
        for name, signature in NOTE_SIGNATURES.items():
            row = conn.execute(f"SELECT to_regprocedure('{signature}') IS NOT NULL AS present").fetchone()
            if row and (row["present"] if isinstance(row, dict) else row[0]):
                present = name
                break
        ledger._composer_hold_present = present
    return present


def note(ledger: Any, conn: Any, notification_id: int, target_role: str, reason: str, trusted: bool,
         draft: dict[str, Any] | None = None, target: str = "") -> None:
    """Record one gate deferral; the board decides whether it opens, joins or ends a composer hold.

    A deferral that shows the role at work (`WORK_REASONS`) ends the role's
    episode, if it has one: current work is authoritative, so the hold is no
    longer the composer's. Asked once per role until a composer hold is noted
    again, so ordinary busy deferrals do not each reach the board.

    `draft` is what the composer holds (`draft_fingerprint`), `target` its pane:
    a different draft is a new stall (SYRD-920).

    Never fatal: a failure here is logged, and the hold goes on exactly as it
    would have without it.
    """
    if target_role == "director":  # an alert about the Director's pane would wait in that same pane
        return
    composer = reason in HOLD_REASONS and trusted
    if not composer and reason not in WORK_REASONS:
        return  # neither a composer hold nor work: nothing to record either way
    settled = ledger.__dict__.setdefault("_composer_hold_settled_roles", set())
    if not composer and target_role in settled:
        return
    try:
        present = _present(ledger, conn)
        if not present:
            return
        from .pg_interval import seconds_interval

        after = seconds_interval(alert_after_seconds())
        if present == "draft":
            draft = draft if isinstance(draft, dict) else {}
            conn.execute(
                "SELECT ticket_board.note_composer_hold(%s::bigint, %s::text, %s::boolean, %s::interval, %s::text, "
                "%s::integer, %s::text, %s::text)",
                (notification_id, reason, composer, after, draft.get("sha256"), draft.get("length"),
                 draft.get("excerpt"), target or None),
            )
        else:
            conn.execute(
                "SELECT ticket_board.note_composer_hold(%s::bigint, %s::text, %s::boolean, %s::interval)",
                (notification_id, reason, composer, after),
            )
    except Exception as exc:  # The hold must never depend on its own bookkeeping.
        ledger.logger.warning("Failed to note the composer hold of notification %s: %s", notification_id, exc)
        return
    if composer:
        settled.discard(target_role)
    else:
        settled.add(target_role)
