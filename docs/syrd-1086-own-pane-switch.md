# SYRD-1086: a role switches itself, and a cut-off switch is finished

Operators and Directors: [Role runtime](role-runtime.md) says what the command does. This note is why it does it so.

## What happened (sapi, 2026-12-23)

The Director ran `set-role-runtime sapi director --model claude-opus-5-6 --force` from its own pane. `_restart_worker`
ended the pane's tmux session in-process. Claude Code, shutting down, killed the command (exit 137). Its journal
stopped at `worker_stopped`; the start, the display and the rollback never ran, and nothing read the journal again.
The Director was down for 21 minutes. Four other roles, switched to the same model while idle, came back in fresh
conversations.

## Decisions

- **The successor is SYRD-713's**, given the switch's journal (`Handoff.switch_journal`). Its authority, lock and
  record are unchanged. What a switch adds is in `scripts/role_runtime_own_pane.py`.
- **The board is written last** for a role's own pane, where any other switch writes it first. The board takes a role's
  writes only from a pane registered on the runtime it declares, so a Director that has just declared another runtime
  for itself can no longer undo it. Everything that can fail therefore comes before that write.
  A write whose answer is lost is read back from the board, for 35 seconds if it timed out, before it is taken as
  refused.
- **A change of runtime is not put back** once the pane has ended: no process outside it may write the workflow. It is
  reported stopped, with its recovery command. A new model or effort is only in the tenant's files, so it is put back.
- **Other work in the pane refuses even with `--force`**, as `restart-role` refuses it.
- **A same-runtime change keeps the record** when the role's own runtime wrote it, and stamps `model_selected_at`.
  Without the stamp the kept conversation's last turn, on the old model, would make the next `switchyard start` refuse
  the role (SYRD-579).
- **An undo gives the conversation back.** A start whose CLI exits reads as a failed resume and sets the record aside,
  so the journal keeps the record (`conversation_record`).
- **`scripts/interrupted_switch.py` finishes a journal** by what the board declares and how the role is configured now:
  forward if the board declares the runtime asked for, back if it was never told, and neither if the switch was undone
  already or somebody has configured the role since. A journal names its writer by pid and start time; one whose writer
  lives is in flight. One without a writer is `rebind-director`'s, or an older release's, and is left alone.
- **The journal records what the switch changed**: each key of the role's launcher entry before and after
  (`role_change`), and a digest of each file as written (`written_projection`). The steps alone cannot tell a switch
  that was undone from one that stands, and "finished" was said of both (Audit, round 1). An undo puts whole files back
  only while they still read as the switch left them; otherwise only this role's keys, and the files that follow from
  them. Whole files put back days later would take other roles' newer choices with them.
- **Root never reads a journal**: it is the tenant's file, and it names files to write. `switchyard start` run as root,
  as it always is from a role's shell in a project VM, runs the same step as the project's account.

## Tests

- `tests/set_role_runtime_own_pane_live_test.py`: a real tmux server, launcher, registrar, board handler and successor,
  with a stand-in CLI that runs the switch as its tool command and kills it when it shuts down.
- `tests/interrupted_switch_test.py`: the switch, the journal and each refusal, without a pane.

| case, from the role's own pane | main | this change |
|---|---|---|
| a new model | never comes back | back on it, in its conversation |
| a model its CLI exits on | never comes back | back on the old model, in its conversation |
| another runtime | never comes back | back on it, the old conversation kept |
| a model its CLI exits on once registered | never comes back | back on the old model, in its conversation |
| a runtime that does not start | never comes back | reported stopped; a start finishes it |
