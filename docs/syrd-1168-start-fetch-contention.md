# SYRD-1168: a start's fetch waits for another fetch of the same ref

## What happened

In the VM move check of c177b5e4 a start failed with git's `cannot lock ref
'refs/remotes/origin/main': is at 9e579b1 but expected 0b38ab9`, and no role
started.

The other process was the project's own listener. `switchyard start` puts the
listener up before it fetches the project's control repository, and the
listener's refresh worker fetches that repository once as soon as it starts
(`commit_refresh.serve`). The VM's journal has the listener started at 08:37:53
and the start's fetch at 08:37:54, one launch only, and no other fetch. So every
start runs these two about a second apart. It goes wrong only when main has a
new commit and both read the old value before either writes: git lets one move
the ref and fails the other.

The journal does not log the listener's own git, so this is by elimination and
from the code. The regression test runs that refresh inside the start's fetch
and gets the same failure on c177b5e4.

## The change

`owner_git.run_owner_correct_fetch` runs a fetch through the owner-correct
chokepoint. The first one runs exactly as before. Git exits with 1 when it
reached the remote and found the branch but could not write a ref; only then is
the fetch run again, with git's words read. While they say another process
moved, made, deleted or holds locked that ref, it is tried again every 0.25 s
for up to 10 s. Every fetch a start, a role reload or a launcher-checkout
update makes goes through it. `team_launcher_git_ownership_lint_test` refuses a
`git_fetch_*` builder run any other way.

- **No shared lock.** The listener and the Publisher take
  `switchyard-integration.lock`; the start does not. It often runs as root,
  which must not create or open a file in a repository the tenant owns, and a
  role's own `git fetch` in its worktree would not take that lock either.
- **Any other failure** is refused as before. A wrong remote and a missing
  branch exit with 128 and are not tried again. A ref that can never be written
  (another ref's name is in the way) also exits with 1, so it is asked for once
  more and then refused, without waiting.
- **A retry that fails for another reason** (the remote went away after the
  race) prints git's words for that and is refused with its exit status.
- **The retry asks git in the C locale**, so its message is recognised on a
  host in any language.
- **The lock file is never removed.** After 10 s the start is refused with
  git's error line, which names the lock file, and says to remove it if no git
  process is running there.

A move between host and VM cut a failed start's reason at 300 characters
(`described`). It now keeps whole lines, up to 1600 characters from the end.
