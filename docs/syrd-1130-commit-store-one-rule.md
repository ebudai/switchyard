# SYRD-1130: one rule for which commit store the board reads

`repair-boundary` (and recovery readiness) judged a project's commit store by
the layout rules from before SYRD-699. The board reads through
`commit_cache_reader.cache_reader`, and the two disagreed both ways:

| store | check said | board did |
| --- | --- | --- |
| named through a link, or with a linked `.git` | fine | refused every commit |
| `.git` is a file (gitfile, linked worktree) | fine | refused every commit |
| working repository another account owns | "dubious ownership" | read it |

## The rule is the reader's

Which store is read is decided in one place, `cache_reader`. The check calls it
(`commit_store_access.reader_refusal`) instead of keeping its own copy, so the
two cannot drift apart. The only thing it replaces is `may_read`: the check
runs as root or the operator, whose own access says nothing about the board's,
so the board's access is still judged from mode bits and ACLs, against the
unit's identity.

`may_read` defaults to the board's `os.access` question, so the board is
unchanged. One refinement in the reader: `objects` or `refs` that the caller
may not examine is a `PermissionError`, not "it has no objects". An operator
running readiness against a closed store is told what is closed, not that the
store is no repository.

## What an operator is told

A store the reader refuses is one `OperatorDependency`: what the reader said,
that no grant changes it, and the commands that name the repository itself:
`switchyard upgrade <project> --deploy-ref <commit> --commit-git-dir <path>`,
then the deployment command the upgrade prints, then `repair-boundary`. Both
extras came from running it in a VM: the board unit takes the new path only at
the deployment, and without `--deploy-ref` an upgrade of a tenant pinned at a
branch name records the path and then stops. When the plan itself names a link,
`repair-boundary`'s no-follow helper also refuses it, and that refusal now
points back at this dependency. No target is read out of a link or a
gitfile: those are tenant-written, and the operator says which repository to
trust. No `setfacl` is printed, because none would help. Another account's
ownership is no longer an objection.

Two cases follow from "ask the reader":

- A link to nothing is reported. Only a name with nothing at it is a store not
  cloned yet.
- A directory holding something that is no repository (no `objects`, no
  `refs`) is reported. An **empty** directory is not: provisioning creates the
  store so that it can be granted on, and the launcher clones into it later
  (SYRD-161), so it is not cloned yet, like an absent one. Its access is still
  judged.

One gap the comparison also showed: a store reached through a linked **parent**
directory is read by the board, which needs traverse on every directory passed
through on the way, including those of each link in a chain (Audit, r1). The
check now follows one link at a time, for the store's name and for a link, an
alternate or a `commondir` git meets inside it.

## Tests

`tests/commit_store_access_test.py` compares the check with the board's own
call (`resolve_known_commit`), the reader and git both run as the unit's
identity from a copy of the board's package, for a plain store, a linked one, a
gitfile, a linked worktree and another account's repository, among its other
layouts. Run in the test's own process, which is root, the reader would pass
every access question it asks (Audit, r1).
