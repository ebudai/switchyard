# SYRD-1023: Board UI "Send to Director" always records and delivers the User's message

## Root cause

Two gaps caused a User's message typed before clicking **Send to Director** in User Review to disappear without reaching the Director:

1. **Silent drop on `user_reopen` declared workflows (`rlg`, `sapi`, `mefp`).** Boards built via `compose_legacy_workflow` leave `user_review` for `analysis` using `user_reopen` with `require_reason: false`. `ui_delegation._uat_decision()` classified `user_reopen` as `uat_decision: "send"` (promising *"Send this ticket and your message to the Director?"*), but `describe()` added a `text` field only when `action.get("require_reason")` was true. In `scripts/ticket_board/frontend_script_uat.py`, `renderUatPanel()` looked for a non-fixed field on `send.fields`, found none, passed `{}` to `sent()`, and discarded what the User typed in `[data-uat-message]` while still moving the ticket to `analysis`.
2. **Director transition notice omitted the Send to Director message.** Even when the User's comment was recorded (on `user_send_to_director` or legacy `user_reopen`), `ticket_board.notify_ticket_state_transition()` only attached the User's same-transaction comment for Accept (`primitive = 'approve'`, SYRD-838 / `pgu1049`), not for Send to Director. The Director's pane therefore received only the generic stage transition line.

## Fix

1. **`scripts/ticket_board/ui_delegation.py` (`describe()`):** Whenever `_uat_decision(cfg, action)` marks a User action as `uat_decision == "send"` and the transition has no `why` field (`require_reason: false`), include `_field("text", "text", "Your message", required=True)`. The confirmation summary shows the typed message, and an empty box prompts for a required message rather than sending none.
2. **`scripts/ticket_board/frontend_script_uat.py` (`renderUatPanel()`):** Added `sending(send)` alongside `accepting(accept)` as defense in depth so a `send` operation with only fixed fields still attaches a required `text` field and presets it from `[data-uat-message]`. Write failures continue to roll back atomically, keep the User's text in `[data-uat-message]`, and display `Send to Director refused: ...` in `[data-uat-refusal]` across redraws.
3. **`scripts/ticket_board/migrations/pgu1080_syrd1023_send_to_director_message_in_notice.sql` (+ `schema.sql` mirror + `schema_compatibility.py`):** Extended `ticket_board.notify_ticket_state_transition()` with a matching `ELSIF` branch for Send to Director (non-approval transition out of a User-owned review stage into a Director-owned non-review stage on declared boards, or `OLD.state = 'user_review' AND NOT NEW.user_signoff AND NEW.state = 'analysis'` on legacy boards). Any non-empty `who = 'user'` comment written in the same transaction (`c.xmin = pg_current_xact_id()::xid`) is appended to the Director's transition notice (`: the User sent a message: ...`), capped at 4,000 characters with a pointer to the comment when longer.

## Verification

- `tests/uat_send_to_director_message_browser_test.py`: headless Chromium suite (via `tests/browser_launch.launch`) running `main` first from a `git archive` to reproduce both symptoms (`reopen_declared` and `feedback_declared`), then verifying the candidate across `reopen_declared` (typed send, empty-box required prompt, atomic write-failure refusal across redraws and retry, >4,000-char cap, earlier User comment not re-sent, direct `describe()` check, and frontend defense-in-depth fallback), `feedback_declared`, and `legacy` boards, plus `schema.sql` mirror parity.
- Updated `tests/uat_accept_note_browser_test.py` (`schema_mirrors_the_migration`) for `pgu1080` and registered `uat_send_to_director_message_browser_test` in `tests/sweep_requirements.py` (`root-owned host files`).
