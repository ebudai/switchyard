# SYRD-1172: the commit cache refresh and another fetch of the same ref

## What happened

The listener's refresh fetches the project's repository into `refs/remotes/origin/*`. A start fetches the same
repository (SYRD-1168), and a role may run `git fetch` in its worktree. When two of them move one ref at once, git
moves it for one and exits with 1 for the other. `refresh_commit_repos` counted that as a failed fetch and the listener
answered the ask with "failed".

The fetch that lost had already downloaded the commits. What the answer changes is whether the service looks again:

- `_validate_commit_hash` reads the cache again only when the answer is success. A workflow action that carries a
  commit, and the release of an external blocker with one, were refused as an unknown commit.
- A legacy update that sets a state and a commit, which is how `submit-to-audit` arrives, asks before its transaction
  (`ask_first`) and reads again whatever the answer. It found the commit.

## The change

- `refresh_commit_repos` tries a fetch again when git exits with 1 and says another process took the ref. The pause is
  0.1 s and the tries stop after 1 s, counted once for the whole refresh, not once per repository.
- Every refresh fetch runs with `LC_ALL=C`, so git's words are the ones matched. Nothing else reads them.
- The recognition (`FETCH_CONTENTION`, `FETCH_REFS_NOT_UPDATED`) moved from `scripts/owner_git.py` to
  `scripts/ticket_board/fetch_contention.py`. Both import it from there. The listener imports from `scripts/` alone and
  could not import `scripts.owner_git`.

## Why one second

The service waits at least 4 s for its answer (`commit_refresh.MIN_WAIT_SECONDS`), and an ask can wait 2 s of that for
the next fetch to start. A second of retries fits in what is left. In the test's race the first retry succeeds. A start waits 10 s instead (`owner_git.FETCH_CONTENTION_SECONDS`): nobody is
timing it out.

## Unchanged

- A remote that cannot be reached, and a ref that can never be written (another ref's name is in the way), are one
  fetch, as before.
- A lock file left behind by a dead process still fails every refresh, now about a second later. The refresh does not
  remove it.
- A timed-out fetch is not tried again.

## Test

`tests/commit_refresh_contention_test.py` uses a real origin and cache. The refresh runs git with no hooks, so the test
puts a `git` first on its PATH that gives the fetch a `reference-transaction` hook, in which a second `git fetch` moves
`refs/remotes/origin/main`. On `f111cb7e` the commit check is then refused.
