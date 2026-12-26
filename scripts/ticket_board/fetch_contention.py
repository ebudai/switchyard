"""How a `git fetch` says it lost a ref to another git process.

A start's fetch (`owner_git.run_owner_correct_fetch`, SYRD-1168) and the listener's refresh of the commit cache
(`commit_cache.refresh_commit_repos`, SYRD-1172) both try again on this, and each sets how long. It lives here because
the listener imports from `scripts/` alone and cannot import `scripts.owner_git` (SYRD-853).
"""

from __future__ import annotations

import re

#: Git's exit status for a fetch that reached the remote and found the branch, and could not write a ref.
FETCH_REFS_NOT_UPDATED = 1
#: Git's own words (in the C locale) for a ref another process moved, made, deleted or holds locked while the fetch
#: ran. Nothing else a fetch refuses for matches: not the remote, not a missing branch, not a ref whose name is in
#: the way of this one (`'refs/remotes/origin/main/x' exists; cannot create`).
FETCH_CONTENTION = re.compile(
    r"^(?:error|fatal): (?:cannot (?:lock|update) ref '.*': "
    r"(?:is at [0-9a-f]+ but expected [0-9a-f]+|reference already exists|reference is missing but expected [0-9a-f]+)"
    r"|(?:cannot lock ref '.*': )?Unable to create '.*\.lock': File exists).*$", re.MULTILINE)
