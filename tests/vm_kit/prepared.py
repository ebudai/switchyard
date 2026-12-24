"""Prepared base images for the review VM kit (SYRD-927): what a nested proof would otherwise set up on every run.

Two kinds, each the Arch cloud image plus what doesn't depend on the commit under test:
- **outer**, for a kit VM that plays the host of a nested proof: the release's prerequisites (vm_kit.PACKAGES), what
  running and migrating project VMs needs (qemu-base, libisoburn, rsync, libcap, oniguruma, passt, nftables), and
  the agent CLIs;
- **guest**, for the project VM inside it (`switchyard-project-vm create --image`): the release's prerequisites,
  rsync, libcap, oniguruma and the same CLIs, on an 8 GiB disk so any `--disk-gib` the runner takes fits.

The CLIs are packed from this host's installed files: what `pacman -Ql` lists for each package, and Hermes's own tree
under /opt. Only paths under /usr and /opt are packed, so no home, /etc or /var file can be; the build then searches
the finished image for this account's credentials and every host home, and refuses to keep an image that has one.

Each image is keyed by a hash of its inputs: the base image's SHA-256, the package list, every CLI's version and the
recipe itself. A changed input gives a new key, so a run never uses a stale image; it builds the current one. The
images live in the kit's cache (`$XDG_CACHE_HOME/switchyard-test-vm/images/prepared`), never in the repository.

This module knows recipes, keys, the CLIs, the cache and the search. vm_kit.py boots the VMs that build and check an
image (it imports this module, never the other way round).
"""

from __future__ import annotations

import fcntl
import hashlib
import json
import os
import pwd
import re
import shlex
import stat
import subprocess
import tarfile
import time
from contextlib import contextmanager
from pathlib import Path

RECIPE_VERSION = 1
KINDS = ("outer", "guest")
#: Beyond vm_kit.PACKAGES (./install's prerequisites): the outer plays a host that runs and migrates project VMs.
EXTRA_PACKAGES = {"outer": ("qemu-base", "libisoburn", "rsync", "libcap", "oniguruma", "passt", "nftables"),
                  "guest": ("rsync", "libcap", "oniguruma")}
#: The disk the image is built on. The guest's is the project VM runner's smallest, since a disk only grows.
DISK_GIB = {"outer": 20, "guest": 8}
#: The agent CLIs: (command, how it is installed on this host, the package or the paths).
CLIS = (("claude", "pacman", "claude-code"),
        ("agy", "pacman", "antigravity-cli"),
        ("codex", "pacman", "openai-codex"),
        ("hermes", "tree", ("/opt/hermes", "/usr/local/bin/hermes")))  # Hermes's own installer, not pacman
#: Package files live here. Anything else is refused, so nothing of a home, /etc or /var can be packed.
ALLOWED = ("/usr/", "/opt/")
#: Root's record in a prepared image of what it was made from; ./install's script reads it (vm_kit.install_script).
STAMP = "/etc/switchyard-test-vm-prepared"
#: Where this account keeps credentials; the build searches every image for any token in them.
CREDENTIAL_FILES = (".claude/.credentials.json", ".codex/auth.json", ".gemini/antigravity-cli/antigravity-oauth-token",
                    ".gemini/oauth_creds.json", ".hermes/auth.json", ".hermes/.env", ".config/gh/hosts.yml",
                    ".git-credentials", ".netrc")
TOKEN = re.compile(rb"[A-Za-z0-9_+=-]{24,}")


class PreparedError(SystemExit):
    def __init__(self, message: str) -> None:
        super().__init__(f"vm_kit: {message}")


# --- the CLIs ------------------------------------------------------------------------------------------------------


def packable(path: str) -> str:
    """`path` as packed, or refused: absolute, no `..`, under /usr or /opt, and a file, link or directory."""
    if not path.startswith("/") or ".." in path.split("/") or not path.startswith(ALLOWED):
        raise PreparedError(f"refusing to pack {path!r}: only package files under {' and '.join(ALLOWED)} are packed")
    mode = os.lstat(path).st_mode
    if not (stat.S_ISREG(mode) or stat.S_ISLNK(mode) or stat.S_ISDIR(mode)):
        raise PreparedError(f"refusing to pack {path!r}: not a file, link or directory")
    return path


def tree_files(top: str) -> list[str]:
    """Everything under `top`, links kept as links (never followed), directories included for their modes."""
    if os.path.islink(top) or not os.path.isdir(top):
        return [packable(top)]
    found = [packable(top)]
    for here, dirs, files in os.walk(top, followlinks=False):
        dirs.sort()
        for name in sorted(dirs) + sorted(files):
            found.append(packable(os.path.join(here, name)))
    return found


def tree_version(command: str, files: list[str]) -> str:
    """A tree's version: the CLI's own dist-info name, and a hash of every path's type, mode, size, mtime and link."""
    digest = hashlib.sha256()
    for path in files:
        info = os.lstat(path)
        link = os.readlink(path) if stat.S_ISLNK(info.st_mode) else ""
        digest.update(f"{path}\0{info.st_mode}\0{info.st_size}\0{info.st_mtime_ns}\0{link}\n".encode())
    dists = sorted({Path(p).name.removesuffix(".dist-info") for p in files
                    if p.endswith(".dist-info") and Path(p).name.startswith(f"{command}_")})
    return " ".join([*dists, f"tree:{digest.hexdigest()[:16]}"])


def cli_sources(*, pacman: str = "pacman") -> list[dict]:
    """Each CLI as this host has it: its version and its files, or why it is missing (then it is not packed)."""
    sources = []
    for command, how, what in CLIS:
        if how == "pacman":
            version = subprocess.run([pacman, "-Q", what], capture_output=True, text=True)
            if version.returncode != 0:
                sources.append({"cli": command, "missing": f"pacman has no {what}"})
                continue
            listed = subprocess.run([pacman, "-Qlq", what], capture_output=True, text=True, check=True).stdout
            files = [packable(line) for line in listed.splitlines() if line and not line.endswith("/")]
            sources.append({"cli": command, "version": version.stdout.strip(), "files": files})
        else:
            if not all(os.path.lexists(top) for top in what):
                sources.append({"cli": command, "missing": f"no {' or '.join(t for t in what if not os.path.lexists(t))}"})
                continue
            files = [path for top in what for path in tree_files(top)]
            sources.append({"cli": command, "version": tree_version(command, files), "files": files})
    return sources


def pack(sources: list[dict], out: Path) -> Path:
    """The CLIs' files as one zstd tar, owned by root, with nothing but the files listed (no recursion)."""
    listing = out.with_name(out.name + ".list")
    paths = [path for source in sources for path in source.get("files", [])]
    listing.write_bytes(b"".join(os.fsencode(packable(path).lstrip("/")) + b"\0" for path in paths))
    try:
        subprocess.run(["tar", "--zstd", "-cf", str(out), "--no-recursion", "--null", "--verbatim-files-from",
                        "--owner=0", "--group=0", "--numeric-owner", "-C", "/", "-T", str(listing)],
                       check=True, stdin=subprocess.DEVNULL, capture_output=True)
    except subprocess.CalledProcessError as failed:
        raise PreparedError(f"packing the CLIs failed: {failed.stderr.decode(errors='replace')[-800:]}") from None
    finally:
        listing.unlink(missing_ok=True)
    return out


# --- the recipe and its key ----------------------------------------------------------------------------------------


def packages(kind: str, base: tuple[str, ...]) -> list[str]:
    return sorted(set(base) | set(EXTRA_PACKAGES[kind]))


def recipe_script(kind: str, base: tuple[str, ...], commands: list[str]) -> str:
    """What runs in the build VM as its operator: packages (their downloads kept in tmpfs, never on the image's disk),
    then the CLIs from /tmp/clis.tar.zst (tmpfs too), each answering --version."""
    words = " ".join(shlex.quote(p) for p in packages(kind, base))
    return f"""set -euo pipefail
mkdir -p /tmp/pacman-cache
sudo pacman -Syu --noconfirm --needed --cachedir /tmp/pacman-cache {words} >/tmp/pacman.log 2>&1 || {{ tail -30 /tmp/pacman.log; exit 1; }}
sudo tar --zstd -xf /tmp/clis.tar.zst -C / && rm -f /tmp/clis.tar.zst
for cli in {' '.join(shlex.quote(c) for c in commands)}; do
  printf '%s: ' "$cli"; "$cli" --version </dev/null 2>&1 | grep -v -i warning | head -1
done
"""


#: Run as root, last, in the build VM: what made it this VM goes, so the image's next boot is a first boot with that
#: run's own seed. Then the operator account goes, free space is trimmed (the disk is attached with discard), and it
#: powers off. The account and its key are gone, so nothing else can be run in it. journald is moved off the disk
#: first (to /run, until the next boot flushes it back), so the power-off's own entries never reach the image
#: (SYRD-933: a guest image kept 119 of them from its build's last second).
FINALIZE = """set -u
rm -f /etc/switchyard-test-vm /etc/ssh/ssh_host_* /etc/sudoers.d/90-cloud-init-users /etc/hostname
cloud-init clean --logs --machine-id
journalctl --relinquish-var
rm -rf /var/log/journal/* /var/log/pacman.log /var/cache/pacman/pkg/* /root/.bash_history /root/.cache
userdel -rf operator 2>/dev/null
sync; fstrim -av >/dev/null 2>&1; sync
systemctl --no-block poweroff
"""


def inputs(kind: str, *, base_sha256: str, base: tuple[str, ...], sources: list[dict]) -> dict:
    """Everything an image is made from. Its key is a hash of this, so any change gives a new image."""
    commands = [s["cli"] for s in sources if "files" in s]
    recipe = recipe_script(kind, base, commands) + FINALIZE
    return {"kind": kind, "recipe": RECIPE_VERSION, "recipe_sha256": hashlib.sha256(recipe.encode()).hexdigest(),
            "base_sha256": base_sha256, "packages": packages(kind, base), "disk_gib": DISK_GIB[kind],
            "clis": {s["cli"]: s.get("version") or f"missing: {s['missing']}" for s in sources}}


def key_of(made_from: dict) -> str:
    return hashlib.sha256(json.dumps(made_from, sort_keys=True).encode()).hexdigest()[:16]


def stamp_text(made_from: dict) -> str:
    return json.dumps({**made_from, "key": key_of(made_from)}, sort_keys=True) + "\n"


# --- the cache ------------------------------------------------------------------------------------------------------


def image_dir(cache: Path) -> Path:
    return cache / "images" / "prepared"


def image_path(cache: Path, made_from: dict) -> Path:
    return image_dir(cache) / f"{made_from['kind']}-{key_of(made_from)}.qcow2"


def ready(cache: Path, made_from: dict) -> Path | None:
    """The image for exactly these inputs, when it was built and checked whole (its record is written last)."""
    image = image_path(cache, made_from)
    record = image.with_suffix(".json")
    try:
        kept = json.loads(record.read_text())
    except (OSError, ValueError):
        return None
    return image if image.is_file() and kept.get("key") == key_of(made_from) else None


def lock_path(cache: Path, kind: str) -> Path:
    return image_dir(cache) / f".{kind}.lock"


def build_running(cache: Path, kind: str) -> bool:
    """Whether a build of `kind` holds its lock now: tried without waiting, and let go at once."""
    if not lock_path(cache, kind).exists():
        return False
    with lock_path(cache, kind).open("w") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return True
    return False


@contextmanager
def building(cache: Path, kind: str):
    """One build of a kind at a time; a second run waits, then finds the image the first one built."""
    image_dir(cache).mkdir(parents=True, exist_ok=True)
    with lock_path(cache, kind).open("w") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        yield


def records(cache: Path) -> list[dict]:
    found = []
    for record in sorted(image_dir(cache).glob("*.json")):
        try:
            kept = json.loads(record.read_text())
        except (OSError, ValueError):
            continue
        image = record.with_suffix(".qcow2")
        found.append({**kept, "name": image.stem, "path": str(image),
                      "size": image.stat().st_size if image.exists() else 0})
    return found


def describe(cache: Path, current: dict[str, str]) -> list[str]:
    """One line per cached image: its name, whether it is the current one for its kind, size, age and CLIs."""
    lines = []
    for kept in records(cache):
        state = "current" if current.get(kept.get("kind")) == kept.get("key") else "stale"
        built = time.strftime("%Y-%m-%d %H:%M", time.localtime(kept.get("built_at", 0)))
        age = max(0, int((time.time() - kept.get("built_at", 0)) // 86400))
        clis = ", ".join(f"{c} {v.split()[-1]}" for c, v in sorted(kept.get("clis", {}).items()))
        lines.append(f"{kept['name']}\t{state}\t{kept['size'] / 2**30:.1f} GiB\tbuilt {built} ({age} days ago)"
                     f"\t{clis}")
    for leftover in sorted(image_dir(cache).glob("*.qcow2.*")):
        if build_running(cache, kind_of(leftover.name)):  # SYRD-935: a running build's own file, not a leftover
            lines.append(f"{leftover.name}\tbeing built: a build of this kind is running")
        else:
            lines.append(f"{leftover.name}\tincomplete: a build that never finished (remove-image --stale removes it)")
    return lines


def kind_of(name: str) -> str:
    return name.split("-", 1)[0]


def remove(cache: Path, names: list[str], *, stale: bool, every: bool,
           current: dict[str, str]) -> tuple[list[str], list[str]]:
    """Remove cached images by name, or every stale one (and any unfinished build), or all of them. A kind whose
    build is running is left alone and said so: its `.part` and `.overlay` are that build's (SYRD-933). The other
    kinds' locks are held while removing, so no build of theirs starts meanwhile. Returns (removed, skipped)."""
    known = {kept["name"]: kept for kept in records(cache)}
    for name in names:
        if name not in known:
            raise PreparedError(f"no prepared image named {name!r} (see `images`)")
    removed, skipped, held = [], [], []
    image_dir(cache).mkdir(parents=True, exist_ok=True)
    try:
        free = set()
        for kind in KINDS:
            lock = lock_path(cache, kind).open("w")
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                lock.close()
                skipped.append(f"{kind}: a build of it is running, so none of its images or leftovers are touched")
                continue
            held.append(lock)
            free.add(kind)
        chosen = set(names) | {n for n, k in known.items()
                               if every or (stale and current.get(k.get("kind")) != k.get("key"))}
        for name in sorted(chosen):
            if kind_of(name) not in free:
                continue
            image = image_dir(cache) / f"{name}.qcow2"
            image.with_suffix(".json").unlink(missing_ok=True)  # the record first: a half-removed image is never ready
            image.unlink(missing_ok=True)
            removed.append(name)
        if stale or every:
            for leftover in sorted(image_dir(cache).glob("*.qcow2.*")):
                if kind_of(leftover.name) in free:
                    leftover.unlink(missing_ok=True)
                    removed.append(leftover.name)
    finally:
        for lock in held:
            lock.close()
    return removed, skipped


# --- the search -----------------------------------------------------------------------------------------------------


def format_sample() -> bytes:
    """Freshly made keys of each kind: what is in every such key file is format, not anyone's secret."""
    import tempfile
    sample = b""
    with tempfile.TemporaryDirectory() as scratch:
        for kind in ("ed25519", "rsa"):
            key = Path(scratch) / kind
            subprocess.run(["ssh-keygen", "-q", "-t", kind, "-N", "", "-C", "", "-f", str(key)], check=True,
                           stdin=subprocess.DEVNULL, capture_output=True)
            sample += key.read_bytes() + key.with_suffix(".pub").read_bytes()
    return sample


def drop_format(needles: dict[str, bytes], sample: bytes | None = None) -> dict[str, bytes]:
    """Without the tokens every key of its type has (an OpenSSH key's first line is the same in all of them), which
    would be found in any key the image rightly has, such as its next boot's own host key."""
    sample = format_sample() if sample is None else sample
    return {label: value for label, value in needles.items() if value not in sample}


def host_needles(home: Path | None = None, extra: dict[str, bytes] | None = None) -> list[tuple[str, bytes]]:
    """What must never be in an image, each with a label that says what it is without saying it: every token in
    this account's credential files and ssh private keys, every home directory of an account on this host, and
    whatever the caller adds (the build VM's own keys). Only labels are ever printed."""
    home = home or Path(pwd.getpwuid(os.getuid()).pw_dir)
    sample = format_sample()
    needles: list[tuple[str, bytes]] = []
    sources = [home / name for name in CREDENTIAL_FILES]
    ssh = home / ".ssh"
    if ssh.is_dir():
        sources += sorted(p for p in ssh.iterdir() if p.name.startswith("id_") and not p.name.endswith(".pub"))
    for source in sources:
        try:
            data = source.read_bytes()[:1 << 20]
        except OSError:
            continue
        label = f"a token from ~/{source.relative_to(home)}"
        tokens = drop_format({f"{label} {n}": t for n, t in enumerate(sorted(set(TOKEN.findall(data))))}, sample)
        needles += [(label, token) for token in tokens.values()]
    homes = {str(home)} | {entry.pw_dir for entry in pwd.getpwall()
                           if entry.pw_uid >= 1000 and entry.pw_dir.startswith("/home/") and entry.pw_dir != "/home"}
    needles += [(f"the host home {h}", h.encode()) for h in sorted(homes)]
    needles += [(label, value) for label, value in (extra or {}).items() if value]
    return needles


def find(data: bytes, needles: list[tuple[str, bytes]]) -> list[str]:
    return sorted({label for label, needle in needles if needle in data})


def scan_tar(stream, needles: list[tuple[str, bytes]], *, chunk: int = 16 << 20) -> tuple[int, list[str]]:
    """Every member of a tar stream, its name and its content, searched. Returns (members, hits); each hit is
    `<label> in <path>`."""
    overlap = max((len(n) for _, n in needles), default=1) - 1  # a whole needle is never in the tail twice
    hits, members = [], 0
    with tarfile.open(fileobj=stream, mode="r|") as archive:
        for member in archive:
            members += 1
            name = member.name.lstrip(".")
            for label in find(os.fsencode(member.name) + b"\0" + os.fsencode(member.linkname), needles):
                hits.append(f"{label} in the name {name}")
            if not member.isfile():
                continue
            handle, tail = archive.extractfile(member), b""
            while block := handle.read(chunk):
                window = tail + block
                for label in find(window, needles):
                    hits.append(f"{label} in {name}")
                tail = window[-overlap:] if overlap else b""  # a needle across two reads is found whole
    return members, sorted(set(hits))


def scan_raw(path: Path, needles: list[tuple[str, bytes]], *, chunk: int = 16 << 20) -> list[str]:
    """The raw disk, block by block, holes skipped: what a deleted file left behind is searched too."""
    overlap = max((len(n) for _, n in needles), default=1) - 1  # a whole needle is never in the tail twice
    hits = set()
    with path.open("rb") as disk:
        fd, size, offset = disk.fileno(), os.fstat(disk.fileno()).st_size, 0
        while offset < size:
            try:
                offset = os.lseek(fd, offset, os.SEEK_DATA)
                end = os.lseek(fd, offset, os.SEEK_HOLE)
            except OSError:  # no data after offset
                break
            disk.seek(offset)  # a needle never spans a hole: a hole reads as zeros
            tail = b""
            while offset < end:
                block = disk.read(min(chunk, end - offset))
                if not block:
                    break
                window = tail + block
                hits.update(f"{label} at byte {offset}" for label in find(window, needles))
                tail, offset = (window[-overlap:] if overlap else b""), offset + len(block)
    return sorted(hits)
