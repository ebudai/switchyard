"""The host's own ACLs, taken before an inbound copy and put back after it (SYRD-912).

`switchyard-project-vm-migrate`'s, split out of it to keep that script under the review size (SYRD-1092).
"""

from __future__ import annotations

import re
import shlex

ACL_BASE = re.compile(r"(?:default:)?(?:user|group|other)::")


def acl_snapshot(side: Side, t: Tenant) -> str:
    """This side's own ACLs on the carried paths, before an inbound copy replaces files and loses them."""
    return side.sh("getfacl -R -P -p -n --skip-base " + " ".join(map(shlex.quote, t.paths)) + " 2>/dev/null",
                   check=False)


def acl_entries(dump: str) -> list[tuple[str, list[str], list[str]]]:
    """(path, named access entries, named default entries) per file in a getfacl dump; base entries left out, so the
    modes the copy brought stay as they are."""
    found, path, access, default = [], None, [], []
    for line in [*dump.splitlines(), ""]:
        if line.startswith("# file: "):
            path, access, default = re.sub(r"\\([0-7]{3})", lambda m: chr(int(m.group(1), 8)), line[8:]), [], []
        elif not line.strip():
            if path and (access or default):
                found.append((path, access, default))
            path = None
        elif not line.startswith("#"):
            entry = line.split("\t")[0].strip()
            if ACL_BASE.match(entry):
                continue
            (default if entry.startswith("default:") else access).append(entry.removeprefix("default:"))
    return found


def acl_restore(side: Side, dump: str, t: Tenant) -> list[str]:
    """This side's own named ACL entries back on the paths that still exist, set as the tenant's own accounts and never
    as root: the tree they are set in has just come from the guest, where every role may be root, and a directory
    there swapped for a symlink (`.config -> /etc`) would send a grant root sets through it onto whatever it names
    (Audit, SYRD-912). An account may set ACLs on its own files and nothing else, so through any link the setfacl is
    refused, and nothing is reached that the tenant could not reach already. The owner goes first, so a grant on a
    directory that lets a role account in is back before that account sets its own. Returns the paths whose entries
    are not back (a link now, or gone), for the caller to say."""
    entries = acl_entries(dump)
    lines = []
    for path, access, default in entries:
        quoted = shlex.quote(path)
        if access:
            lines.append(f"[ -e {quoted} ] && setfacl -P -n -m {shlex.quote(','.join(access))} -- {quoted}")
        if default:
            lines.append(f"[ -d {quoted} ] && setfacl -P -n -d -m {shlex.quote(','.join(default))} -- {quoted}")
    if not lines:
        return []
    script = "\n".join([*lines, "true", ""]).encode()  # on standard input: more paths than one argument may hold
    for account in [entry[0] for entry in t.accounts]:
        side.sh(f"cd / && runuser -u {account} -- bash -s", input=script, check=False)
    after = {path: (access, default) for path, access, default in acl_entries(acl_snapshot(side, t))}
    return [path for path, access, default in entries if after.get(path) != (access, default)]
