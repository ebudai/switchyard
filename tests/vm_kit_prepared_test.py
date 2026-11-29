#!/usr/bin/env python3
"""SYRD-927: the VM kit's prepared images. No KVM is needed here; the real builds are in the ticket's evidence.

- an image's key is a hash of every input (base image, packages, each CLI's version, the recipe), so a changed input
  gives a new image and a run never uses a stale one; the current one is built once even when two runs ask at once;
- only package files under /usr and /opt are packed, owned by root, nothing listed beside them;
- the build keeps a disk only from a VM that powered itself off after its clean-up, keeps nothing of a failed build,
  and always takes its VMs down;
- the check refuses an image that has a credential of this account, a host home or the build VM's own keys, in a
  file's name, its contents, or the raw disk, and says only what kind of thing it found, never the thing;
- `install` on a prepared image skips the package sync; boot runs from the current image of a kind.
"""

from __future__ import annotations

import fcntl
import io
import json
import os
import subprocess
import sys
import tarfile
import tempfile
import threading
import time
from contextlib import contextmanager, redirect_stderr, redirect_stdout
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
KIT = ROOT / "tests" / "vm_kit"
sys.path.insert(0, str(KIT))
sys.dont_write_bytecode = True  # importing the kit leaves nothing in it
import prepared  # noqa: E402
import vm_kit  # noqa: E402

CHECKS = 0
PACKAGES = ("python", "git")


def check(condition: object, detail: str) -> None:
    global CHECKS
    if not condition:
        raise AssertionError(f"FAILED CHECK: {detail}")
    CHECKS += 1


@contextmanager
def patched(module, **values):
    saved = {name: getattr(module, name) for name in values}
    for name, value in values.items():
        setattr(module, name, value)
    try:
        yield
    finally:
        for name, value in saved.items():
            setattr(module, name, value)


@contextmanager
def cache_home():
    """A scratch kit cache with a 'verified' base image in it, so nothing is downloaded."""
    with tempfile.TemporaryDirectory() as tmp:
        saved = os.environ.get("XDG_CACHE_HOME")
        os.environ["XDG_CACHE_HOME"] = tmp
        images = Path(tmp) / "switchyard-test-vm" / "images"
        images.mkdir(parents=True)
        (images / vm_kit.IMAGE_NAME).write_bytes(b"base image v1")
        (images / f"{vm_kit.IMAGE_NAME}.verified").write_text("0" * 64 + "\n")
        try:
            yield Path(tmp) / "switchyard-test-vm"
        finally:
            if saved is None:
                os.environ.pop("XDG_CACHE_HOME", None)
            else:
                os.environ["XDG_CACHE_HOME"] = saved


def sources(versions: dict[str, str]) -> list[dict]:
    return [{"cli": c, "version": v, "files": [f"/usr/bin/{c}"]} if v else {"cli": c, "missing": f"no {c}"}
            for c, v in versions.items()]


VERSIONS = {"claude": "claude-code 2.1.332-1", "agy": "antigravity-cli 1.5.17-1", "codex": "openai-codex 0.172.0-1",
            "hermes": "hermes_agent-0.15.2 tree:0123456789abcdef"}


def test_the_key_changes_with_every_input_and_nothing_else() -> None:
    def key(kind="outer", base_sha="a" * 64, base=PACKAGES, versions=VERSIONS):
        return prepared.key_of(prepared.inputs(kind, base_sha256=base_sha, base=base, sources=sources(versions)))

    first = key()
    check(first == key() and len(first) == 16, "the same inputs give the same key")
    check(key(base=tuple(reversed(PACKAGES))) == first, "the packages' order is not an input")
    changed = {
        "the base image's SHA-256": key(base_sha="b" * 64),
        "a package added": key(base=PACKAGES + ("jq",)),
        "a CLI's version": key(versions={**VERSIONS, "codex": "openai-codex 0.173.0-1"}),
        "Hermes's tree": key(versions={**VERSIONS, "hermes": "hermes_agent-0.15.2 tree:fedcba9876543210"}),
        "a CLI missing on the host": key(versions={**VERSIONS, "agy": ""}),
        "the kind": key(kind="guest"),
    }
    for what, other in changed.items():
        check(other != first, f"{what} changes the key")
    with patched(prepared, FINALIZE=prepared.FINALIZE + "true\n"):
        check(key() != first, "the recipe's clean-up is an input: changing it changes the key")
    with patched(prepared, DISK_GIB={**prepared.DISK_GIB, "outer": prepared.DISK_GIB["outer"] + 4}):
        check(key() != first, "the disk an image is built on is an input: a new size gives a new key (SYRD-933)")
    with patched(prepared, RECIPE_VERSION=prepared.RECIPE_VERSION + 1):
        check(key() != first, "the recipe's version is an input")
    made = prepared.inputs("guest", base_sha256="a" * 64, base=PACKAGES, sources=sources(VERSIONS))
    check({"rsync", "libcap", "oniguruma", "python", "git"} <= set(made["packages"])
          and "qemu-base" not in made["packages"] and made["disk_gib"] == 8,
          f"a guest image has the release's packages, rsync, libcap and oniguruma, no qemu, on 8 GiB: {made}")
    outer = prepared.inputs("outer", base_sha256="a" * 64, base=PACKAGES, sources=sources(VERSIONS))
    check({"qemu-base", "libisoburn", "rsync", "libcap", "oniguruma"} <= set(outer["packages"]),
          f"an outer image has what a nested proof's host runs: {outer['packages']}")


def fake_pacman(tmp: Path, listing: dict[str, list[str]]) -> str:
    script = tmp / "pacman"
    script.write_text("#!/usr/bin/env python3\nimport json, sys\nlisting = json.loads(" + repr(json.dumps(listing))
                      + ")\nflag, pkg = sys.argv[1], sys.argv[2]\nif pkg not in listing:\n"
                      "    print(f'error: package {pkg!r} was not found', file=sys.stderr); sys.exit(1)\n"
                      "print(f'{pkg} 1.0-1' if flag == '-Q' else '\\n'.join(listing[pkg]))\n")
    script.chmod(0o755)
    return str(script)


def test_only_package_files_are_packed() -> None:
    tree = str(Path(json.__file__).parent)  # a real directory under /usr, standing in for Hermes's /opt tree
    with tempfile.TemporaryDirectory() as tmp:
        tmp = Path(tmp)
        good = {"claude-code": ["/usr/", "/usr/bin/", "/usr/bin/env"], "openai-codex": ["/usr/bin/true"]}
        clis = (("claude", "pacman", "claude-code"), ("agy", "pacman", "antigravity-cli"),
                ("codex", "pacman", "openai-codex"), ("hermes", "tree", (tree, "/usr/bin/false")))
        with patched(prepared, CLIS=clis):
            try:
                found = prepared.cli_sources(pacman=fake_pacman(tmp, good))
            except Exception as crashed:  # noqa: BLE001
                found = []
                check(False, f"a host without one of the CLIs still gives the others: {crashed!r}")
            by = {s["cli"]: s for s in found}
            check(by["claude"]["files"] == ["/usr/bin/env"] and by["claude"]["version"] == "claude-code 1.0-1",
                  f"a package's files are what pacman lists for it, its directories left out: {by['claude']}")
            check("missing" in by["agy"] and "files" not in by["agy"],
                  f"a CLI the host lacks is said missing and not packed: {by['agy']}")
            check(tree in by["hermes"]["files"] and f"{tree}/__init__.py" in by["hermes"]["files"]
                  and by["hermes"]["version"].startswith("tree:"),
                  f"a tree is packed whole, its version a hash of it: {by['hermes']['version']}")
            out = prepared.pack(found, tmp / "clis.tar.zst")
            listed = subprocess.run(["tar", "--zstd", "-tvf", str(out), "--numeric-owner"], capture_output=True,
                                    text=True, check=True).stdout.splitlines()
            names = [line.split()[-1] for line in listed]
            check(names[:2] == ["usr/bin/env", "usr/bin/true"] and len(names) == len(set(names))
                  and all(line.split()[1] == "0/0" for line in listed),
                  f"the tar holds the listed files only, owned by root: {listed[:3]}")
            check(not (tmp / "clis.tar.zst.list").exists(), "the file list is removed after packing")
            for bad in ("/etc/passwd", "/home/someone/.claude/.credentials.json", "/usr/../etc/shadow", "usr/bin/env",
                        "/root/.ssh/id_ed25519", "/var/lib/postgres/x"):
                try:
                    prepared.cli_sources(pacman=fake_pacman(tmp, {**good, "openai-codex": ["/usr/bin/true", bad]}))
                except prepared.PreparedError as refused:
                    check(bad in str(refused) and "only package files" in str(refused),
                          f"{bad} is refused, by name: {refused}")
                except Exception as crashed:  # noqa: BLE001 -- a crash is not a refusal
                    check(False, f"{bad} is refused, not a crash: {crashed!r}")
                else:
                    check(False, f"{bad} was packed")
        with patched(prepared, CLIS=(("hermes", "tree", ("/usr/bin/env", str(tmp / "absent"))),)):
            check("missing" in prepared.cli_sources()[0], "a tree whose launcher is absent is missing, not packed")


def test_a_directory_link_is_packed_as_a_link_and_nothing_behind_it() -> None:
    """/opt/hermes has venv/lib64 -> lib. A directory link to somewhere outside must be packed as the link alone:
    following it would pack outside files under /opt names, past the /usr-and-/opt boundary (SYRD-933)."""
    with tempfile.TemporaryDirectory() as tmp:
        tmp = Path(tmp)
        tree, outside = tmp / "opt" / "tool", tmp / "home" / "someone"
        (tree / "venv" / "lib").mkdir(parents=True)
        (tree / "venv" / "lib" / "mod.py").write_text("x = 1\n")
        outside.mkdir(parents=True)
        (outside / "credentials.json").write_text('{"token": "outside"}\n')
        (tree / "venv" / "lib64").symlink_to("lib")  # inside, as Hermes's own
        (tree / "venv" / "away").symlink_to(outside)  # a directory link out of the tree
        with patched(prepared, ALLOWED=(f"{tmp}/opt/",), CLIS=(("tool", "tree", (str(tree),)),)):
            files = prepared.cli_sources()[0]["files"]
            away, lib64 = str(tree / "venv" / "away"), str(tree / "venv" / "lib64")
            check(away in files and lib64 in files, f"each directory link is packed itself: {files}")
            check(not any(f.startswith(away + "/") or f.startswith(lib64 + "/") for f in files)
                  and not any("credentials" in f for f in files),
                  f"nothing behind a directory link is packed, inside or out: {files}")
            listed = subprocess.run(["tar", "--zstd", "-tvf", str(prepared.pack(prepared.cli_sources(),
                                                                                  tmp / "t.tar.zst"))],
                                    capture_output=True, text=True, check=True).stdout
            check(f"{away.lstrip('/')} -> {outside}" in listed and "credentials" not in listed,
                  f"in the tar the link is a link, with nothing behind it: {listed[-400:]}")


def test_remove_stale_leaves_a_running_build_alone() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        cache = Path(tmp)
        prepared.image_dir(cache).mkdir(parents=True)
        made = {}
        for name in ("guest-aaaa", "guest-bbbb", "outer-cccc", "outer-dddd"):
            (prepared.image_dir(cache) / f"{name}.qcow2").write_bytes(b"x")
            (prepared.image_dir(cache) / f"{name}.json").write_text(json.dumps({"kind": name.split("-")[0],
                                                                               "key": name.split("-")[1]}))
            made[name] = True
        building = [prepared.image_dir(cache) / "guest-eeee.qcow2.overlay",
                    prepared.image_dir(cache) / "guest-eeee.qcow2.part"]
        for path in building:
            path.write_bytes(b"in progress")
        (prepared.image_dir(cache) / "outer-ffff.qcow2.part").write_bytes(b"left over")
        current = {"guest": "aaaa", "outer": "cccc"}
        held = []

        tried: list[str] = []
        real_unlink = Path.unlink

        def unlink_trying_outer(path, *args, **kwargs):
            """Each removal step tries the free kind's build lock, as a build of it starting meanwhile would."""
            with prepared.lock_path(cache, "outer").open("w") as lock:
                try:
                    fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    tried.append(f"taken while removing {path.name}")
                except BlockingIOError:
                    tried.append("refused")
            return real_unlink(path, *args, **kwargs)

        def build_then_remove():
            with prepared.building(cache, "guest"):
                labels.extend(prepared.describe(cache, current))
                with patched(Path, unlink=unlink_trying_outer):
                    held.append(prepared.remove(cache, [], stale=True, every=False, current=current))

        labels: list[str] = []
        build_then_remove()
        check(tried and set(tried) == {"refused"},
              f"while removing, a build of a free kind cannot take its lock (SYRD-935): {tried}")
        by_name = {line.split("\t")[0]: line.split("\t")[1] for line in labels}
        check(by_name.get("guest-eeee.qcow2.part", "").startswith("being built")
              and by_name.get("guest-eeee.qcow2.overlay", "").startswith("being built")
              and by_name.get("outer-ffff.qcow2.part", "").startswith("incomplete: a build that never finished"),
              f"images says a running build's files are being built, and a dead build's are incomplete: {by_name}")
        removed, skipped = held[0]
        left = sorted(p.name for p in prepared.image_dir(cache).iterdir() if not p.name.startswith("."))
        check(all(path.exists() for path in building) and "guest-bbbb.qcow2" in left,
              f"a guest build is running: its .overlay and .part, and the stale guest image, are left alone: {left}")
        check(removed == ["outer-dddd", "outer-ffff.qcow2.part"] and len(skipped) == 1
              and skipped[0].startswith("guest: a build of it is running"),
              f"the other kind is cleaned as asked, and the skip is said: {removed} {skipped}")
        for path in building:
            path.write_bytes(b"left over")
        after = {line.split("\t")[0]: line.split("\t")[1] for line in prepared.describe(cache, current)}
        check(after.get("guest-eeee.qcow2.part", "").startswith("incomplete: a build that never finished"),
              f"once no build holds the lock, the same file is incomplete: {after}")
        removed, skipped = prepared.remove(cache, [], stale=True, every=False, current=current)
        check(skipped == [] and not any(path.exists() for path in building) and "guest-bbbb" in removed,
              f"with no build running, the same command removes them: {removed}")


def fake_build(log: list, *, pause: float = 0.0):
    def build(cache, made_from, cli, base):
        log.append(prepared.key_of(made_from))
        time.sleep(pause)
        target = prepared.image_path(cache, made_from)
        target.write_bytes(b"qcow2")
        target.with_suffix(".json").write_text(json.dumps({**made_from, "key": prepared.key_of(made_from),
                                                           "built_at": time.time()}))
        return target
    return build


def quiet(call, *args, **kwargs):
    with redirect_stdout(io.StringIO()) as out, redirect_stderr(io.StringIO()):
        result = call(*args, **kwargs)
    return result, out.getvalue()


def test_a_changed_input_builds_the_current_image_and_never_uses_a_stale_one() -> None:
    versions = dict(VERSIONS)
    built: list = []
    with cache_home() as cache, \
            patched(prepared, cli_sources=lambda **_: sources(versions)), \
            patched(vm_kit, build_prepared=fake_build(built)):
        first, _ = quiet(vm_kit.prepared_image, "guest")
        check(len(built) == 1 and first.is_file() and first.parent == cache / "images" / "prepared",
              f"no image yet: it is built, in the kit's cache: {first}")
        again, said = quiet(vm_kit.prepared_image, "guest")
        check(again == first and len(built) == 1 and "unchanged" in said,
              f"the same inputs: the cached image, no build ({said.strip()})")
        versions["claude"] = "claude-code 2.1.333-1"
        newer, _ = quiet(vm_kit.prepared_image, "guest")
        check(newer != first and len(built) == 2 and first.exists(),
              "a new CLI version: the stale image is not used, the current one is built")
        (cache / "images" / vm_kit.IMAGE_NAME).write_bytes(b"base image v2")
        rebased, _ = quiet(vm_kit.prepared_image, "guest")
        check(rebased not in (first, newer) and len(built) == 3, "a new base image: built again")
        quiet(vm_kit.prepared_image, "guest", rebuild=True)
        check(len(built) == 4, "--rebuild builds even the current one")
        rebased.with_suffix(".json").unlink()
        quiet(vm_kit.prepared_image, "guest")
        check(len(built) == 5, "an image without its record (a build cut short) is never used")
        record = rebased.with_suffix(".json")
        record.write_text(json.dumps({**json.loads(record.read_text()), "key": "0" * 16}))
        quiet(vm_kit.prepared_image, "guest")
        check(len(built) == 6, "an image whose record names another key is never used")
        current = {"guest": prepared.key_of(vm_kit.prepared_inputs("guest", cache)[0])}
        (cache / "images" / "prepared" / "guest-0123.qcow2.part").write_bytes(b"half")
        lines = prepared.describe(cache, current)
        states = sorted(line.split("\t")[1] for line in lines)
        check(states == ["current", "incomplete: a build that never finished (remove-image --stale removes it)",
                         "stale", "stale"], f"images lists one current, the stale ones and a half build: {lines}")
        lines_aged = [line for line in lines if "\tcurrent\t" in line or "\tstale\t" in line]
        check(all(" (0 days ago)\t" in line for line in lines_aged), f"images says each image's age: {lines_aged}")
        removed, skipped = prepared.remove(cache, [], stale=True, every=False, current=current)
        check(skipped == [], f"no build running: nothing skipped ({skipped})")
        left = prepared.records(cache)
        check(len(removed) == 3 and [r["key"] for r in left] == [current["guest"]] and rebased.exists(),
              f"remove-image --stale leaves exactly the current image: removed {removed}")
        try:
            prepared.remove(cache, ["guest-nosuch"], stale=False, every=False, current=current)
        except prepared.PreparedError as refused:
            check("guest-nosuch" in str(refused), f"an unknown image name is refused: {refused}")
        else:
            check(False, "an unknown image name was accepted")


def test_two_runs_at_once_build_it_once() -> None:
    built: list = []
    with cache_home(), patched(prepared, cli_sources=lambda **_: sources(VERSIONS)), \
            patched(vm_kit, build_prepared=fake_build(built, pause=1.0)):
        got: list = []
        runs = [threading.Thread(target=lambda: got.append(vm_kit.prepared_image("outer"))) for _ in range(3)]
        with redirect_stdout(io.StringIO()):  # once around all three: redirecting is not per thread
            for run in runs:
                run.start()
            for run in runs:
                run.join()
        check(len(built) == 1 and len(set(got)) == 1 and len(got) == 3,
              f"three runs asking at once: one build, the same image for all ({len(built)} builds)")


class FakeVM:
    """boot, live, push, remote_script, down and tool for build_prepared, recording what it was asked, in order."""

    def __init__(self, cache: Path, *, recipe_rc: int = 0, powers_off: bool = True, check_fails: bool = False):
        self.cache, self.recipe_rc, self.powers_off, self.check_fails = cache, recipe_rc, powers_off, check_fails
        self.events: list[str] = []
        self.running = False

    def boot(self, root, name, **kw):
        directory = vm_kit.vm_dir(root, name)
        directory.mkdir(parents=True)
        for key in ("key", vm_kit.HOST_KEY):
            subprocess.run(["ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-f", str(directory / key)], check=True)
        (directory / "overlay.qcow2").write_bytes(b"BUILT:")
        (directory / "vm.json").write_text(json.dumps({"name": name, "supervisor": 1}))
        self.running = True
        self.events.append(f"boot {name} {kw.get('disk_gib')}G")
        return {}

    def live(self, root, name):
        return vm_kit.vm_dir(root, name), {"name": name, "supervisor": 1}

    def push(self, directory, info, paths, dest):
        self.events.append(f"push {[p.name for p in paths]} to {dest}")

    def remote_script(self, directory, info, script, **kw):
        if "FINAL" in script:
            self.events.append("finalize")
            check("journalctl --relinquish-var" in script
                  and script.index("journalctl --relinquish-var") < script.index("rm -rf /var/log/journal/*"),
                  "journald is moved off the disk before the journal is removed, so the power-off writes none there")
            check(" /etc/hostname\n" in script, "the build VM's hostname goes too, so the next boot's early entries "
                  "don't carry it")
            check("userdel -rf operator" in script and script.startswith("sudo bash -s"),
                  "the clean-up runs as root and removes the operator account")
            with (directory / "overlay.qcow2").open("ab") as disk:
                disk.write(b"CLEANED")  # the guest's last writes, before it powers off
            if self.powers_off:
                (directory / "ended.json").write_text(json.dumps({"reason": "the guest powered off"}))
                (directory / "overlay.qcow2").unlink()  # the supervisor removes its name
                self.running = False
            return subprocess.CompletedProcess([], 255, "", "")
        self.events.append("recipe")
        check(f"tee {prepared.STAMP}" in script and "pacman -Syu" in script, "the recipe installs and stamps")
        with (directory / "overlay.qcow2").open("ab") as disk:
            disk.write(b"PACKAGES+CLIS:")
        return subprocess.CompletedProcess([], self.recipe_rc, "", "pacman: 404" if self.recipe_rc else "")

    def pid_runs(self, pid, needle):
        return self.running

    def down(self, root, name, **kw):
        self.events.append(f"down {name}")
        self.running = False
        import shutil
        shutil.rmtree(vm_kit.vm_dir(root, name), ignore_errors=True)

    def tool(self, argv, what):
        self.events.append(f"tool {argv[1]}")
        Path(argv[-1]).write_bytes(Path(argv[-2]).read_bytes())

    def check_prepared(self, cache, made_from, image, seeded):
        self.events.append(f"check {image.name}")
        check(image.read_bytes() == b"BUILT:PACKAGES+CLIS:CLEANED",
              f"the image is the build VM's whole disk, its clean-up included: {image.read_bytes()!r}")
        check(seeded and all(isinstance(v, bytes) for v in seeded.values()),
              "the build VM's own keys are handed to the check, to be searched for")
        if self.check_fails:
            raise vm_kit.KitError("the prepared guest image has what it must never have")
        return {"members": 1234}


def run_build(fake: FakeVM, cache: Path) -> tuple[object, list[str]]:
    made_from = prepared.inputs("guest", base_sha256="a" * 64, base=PACKAGES, sources=sources(VERSIONS))
    clock = [0.0]  # the wait for a power-off passes in no time
    with patched(vm_kit, boot=fake.boot, live=fake.live, push=fake.push, remote_script=fake.remote_script,
                 pid_runs=fake.pid_runs, down=fake.down, tool=fake.tool, check_prepared=fake.check_prepared), \
            patched(prepared, pack=lambda found, out: out.write_bytes(b"tar") and out), \
            patched(time, sleep=lambda s: clock.__setitem__(0, clock[0] + s), monotonic=lambda: clock[0]):
        try:
            result, _ = quiet(vm_kit.build_prepared, cache, made_from, sources(VERSIONS), cache / "base")
        except SystemExit as refused:
            result = refused
        except Exception as crashed:  # said as a result, so a check names it (a crash is not a refusal)
            result = crashed
    leftovers = sorted(p.name for p in prepared.image_dir(cache).glob("*")) if prepared.image_dir(cache).exists() \
        else []
    return result, leftovers


def test_the_build_keeps_only_a_disk_that_powered_itself_off() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        cache = Path(tmp)
        prepared.image_dir(cache).mkdir(parents=True)
        fake = FakeVM(cache)
        image, left = run_build(fake, cache)
        name = f"prepare-guest-{os.getpid()}"
        check(isinstance(image, Path), f"a clean build gives its image: {image!r}")
        check(image.is_file() and sorted(left) == sorted([image.name,
                                                                                    image.with_suffix(".json").name]),
              f"a clean build keeps the image and its record, nothing else: {left}")
        check(fake.events[:4] == [f"boot {name} 8G", "push ['clis.tar.zst'] to /tmp/", "recipe", "finalize"]
              and fake.events[4] == f"down {name}" and fake.events[5:] == ["tool convert", f"check {image.name}.part"],
              f"boot on the kind's disk, CLIs to tmpfs, recipe, clean-up, down, flatten, then check: {fake.events}")
        record = json.loads(image.with_suffix(".json").read_text())
        check(record["key"] == image.stem.split("-", 1)[1] and record["checked"] == {"members": 1234},
              f"the record names its key and what the check found: {record['key']}")
        check(not vm_kit.vm_dir(cache, name).exists(), "the build VM is gone")
        for what, fake in (("a recipe that failed", FakeVM(cache, recipe_rc=1)),
                           ("a VM that did not power itself off", FakeVM(cache, powers_off=False)),
                           ("an image the check refused", FakeVM(cache, check_fails=True))):
            for path in prepared.image_dir(cache).glob("*"):
                path.unlink()
            refused, left = run_build(fake, cache)
            check(isinstance(refused, SystemExit) and left == [], f"{what}: refused and nothing kept: {refused} {left}")
            check(any(e.startswith("down prepare-guest") for e in fake.events),
                  f"{what}: the build VM is taken down: {fake.events}")
        check("not kept" in str(run_build(FakeVM(cache, powers_off=False), cache)[0]),
              "a disk from a VM that didn't power off is said not kept")


def tar_of(files: dict[str, bytes]) -> bytes:
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w") as archive:
        for name, data in files.items():
            info = tarfile.TarInfo(name)
            info.size = len(data)
            archive.addfile(info, io.BytesIO(data))
    return buffer.getvalue()


SECRET = b"sk-proj-ABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789abcdef"


def fake_home(tmp: Path) -> Path:
    home = tmp / "home"
    (home / ".codex").mkdir(parents=True)
    (home / ".codex" / "auth.json").write_text(json.dumps({"tokens": {"access_token": SECRET.decode()}}))
    (home / ".ssh").mkdir()
    subprocess.run(["ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-f", str(home / ".ssh" / "id_ed25519")],
                   check=True)
    return home


def test_the_search_finds_names_contents_and_raw_blocks_and_says_only_labels() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        tmp = Path(tmp)
        home = fake_home(tmp)
        needles = prepared.host_needles(home, extra={"the build VM's login key": b"AAAAC3NzaC1lZDI1NTE5AAAAIbuildvm"})
        labels = {label for label, _ in needles}
        check(any(n == SECRET for _, n in needles) and "a token from ~/.codex/auth.json" in labels,
              "a token in this account's Codex sign-in is searched for")
        check(any(label.startswith("a token from ~/.ssh/id_ed25519") for label in labels),
              "this account's ssh private key is searched for")
        for number in range(8):  # an image's own keys, as its next boot makes them (named for the guest)
            other = tmp / f"other{number}"
            subprocess.run(["ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-C", "root@verify-guest", "-f", str(other)],
                           check=True)
            check(prepared.find(other.read_bytes() + other.with_suffix(".pub").read_bytes(), needles) == [],
                  "another ed25519 key (the image's own next host key) matches nothing: key format is not a secret")
        check(f"the host home {home}" in labels and any(label == "the host home /home/" + os.environ.get("USER", "")
                                                        or label.startswith("the host home /home/") for label in labels)
              or not Path("/home").exists(), "the account's home and the host's homes are searched for")
        clean = tar_of({"./usr/bin/claude": b"\x7fELF" + b"x" * 5000, "./etc/hostname": b"vm\n"})
        members, hits = prepared.scan_tar(io.BytesIO(clean), needles)
        check(members == 2 and hits == [], f"a clean image: every member read, nothing found ({members}, {hits})")
        dirty = tar_of({"./var/log/x.log": b"a" * 100 + SECRET + b"\n",
                        f".{home}/notes".replace("//", "/"): b"",
                        "./big": b"z" * (40 - 7) + SECRET[:20] + SECRET[20:] + b"z" * 50})
        members, hits = prepared.scan_tar(io.BytesIO(dirty), needles, chunk=40)
        check("a token from ~/.codex/auth.json in /var/log/x.log" in hits
              and "a token from ~/.codex/auth.json in /big" in hits
              and any(h.startswith(f"the host home {home} in the name ") for h in hits),
              f"a token in a file, one across two reads, and a home in a name are all found: {hits}")
        check(not any(SECRET.decode() in h for h in hits), "a hit says what kind of thing, never the thing")
        raw = tmp / "raw"
        with raw.open("wb") as disk:
            disk.truncate(64 << 20)
            disk.seek((40 << 20) + 4096 - 20)  # across two reads of 4096
            disk.write(SECRET + b"q" * 10)
        found = prepared.scan_raw(raw, needles, chunk=4096)
        check(found == [f"a token from ~/.codex/auth.json at byte {(40 << 20) + 4096}"],
              f"the raw disk is read past its holes, a token across two reads found: {found}")
        raw.write_bytes(b"\0" * 4096)
        check(prepared.scan_raw(raw, needles) == [], "a raw disk with nothing of the host: nothing found")


class FakeStream:
    def __init__(self, data: bytes, rc: int = 0):
        self.stdout, self.stderr, self.returncode = io.BytesIO(data), io.BytesIO(b""), rc

    def wait(self):
        return self.returncode


PUBKEY = b"AAAAC3NzaC1lZDI1NTE5AAAAIPUBLICbuildvmkey0123456789abcdef"


def run_check(tmp: Path, *, files: dict[str, bytes], stamp_key: str | None = None, cli_answer: str = "codex 0.1",
              journals: str = "m2 m2",
              raw: bytes = b"", members_floor: int = 1) -> tuple[object, list[str]]:
    made_from = prepared.inputs("guest", base_sha256="a" * 64, base=PACKAGES, sources=sources({"codex": "x 1"}))
    key = stamp_key or prepared.key_of(made_from)
    events: list[str] = []

    def ssh(directory, info, argv, **kw):
        events.append(argv[0])
        if argv[0] == "cat":
            return subprocess.CompletedProcess(argv, 0, json.dumps({"key": key}), "")
        if argv[0] == "pacman":
            return subprocess.CompletedProcess(argv, 0, "", "")
        if "machine-id" in argv[-1]:
            return subprocess.CompletedProcess(argv, 0, journals.replace(" ", "\n") + "\n", "")
        return subprocess.CompletedProcess(argv, 0, cli_answer, "")

    def tool(argv, what):
        Path(argv[-1]).write_bytes(raw)

    image = tmp / "guest-x.qcow2.part"
    image.write_bytes(b"img")
    padded = {**files, **{f"./usr/share/f{n}": b"" for n in range(members_floor)}}
    with patched(vm_kit, boot=lambda *a, **k: events.append("boot"), live=lambda r, n: (tmp, {"name": n}),
                 ssh=ssh, down=lambda *a, **k: events.append("down"), tool=tool,
                 guest_tar=lambda d, i: FakeStream(tar_of(padded))):
        try:
            result = vm_kit.check_prepared(tmp, made_from, image, {"the build VM's ssh host key (0)": b"HOSTKEYxxxxxxxx"
                                                                   b"xxxxxxxxxxxxxxxxxxxxx",
                                                                   "the build VM's login key, public": PUBKEY})
        except SystemExit as refused:
            result = refused
    return result, events


def test_the_check_refuses_an_image_with_anything_of_the_host() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        tmp = Path(tmp)
        floor = 1000
        good, events = run_check(tmp, files={"./usr/bin/codex": b"binary"}, members_floor=floor)
        check(isinstance(good, dict) and good["members"] == floor + 1 and good["clis"] == {"codex": "codex 0.1"},
              f"a clean image passes, with what was searched and each CLI's answer: {good}")
        check(events[0] == "boot" and events[-1] == "down", f"booted afresh, always taken down: {events}")
        cases = {
            "the build VM's host key left in a file": dict(files={"./etc/ssh/key": b"HOSTKEY" + b"x" * 29},
                                                           members_floor=floor),
            "the build VM's private key in the raw disk": dict(files={}, raw=b"\0" * 99 + b"HOSTKEY" + b"x" * 29,
                                                                members_floor=floor),
            "the build VM's public key in a file": dict(files={"./home/x/.ssh/authorized_keys": PUBKEY},
                                                        members_floor=floor),
            "a host home in the raw disk": dict(files={}, raw=b"\0" * 10 + b"/home/" + os.fsencode(
                Path(prepared.pwd.getpwuid(os.getuid()).pw_dir).name) + b"/x", members_floor=floor),
            "a stamp of another key": dict(files={}, stamp_key="ffffffffffffffff", members_floor=floor),
            "a CLI that doesn't answer": dict(files={}, cli_answer="sh: codex: not found", members_floor=floor),
            "a file stream cut short": dict(files={}, members_floor=10),
            "a journal carried from the build": dict(files={}, journals="m2 buildm1 m2", members_floor=floor),
        }
        for what, case in cases.items():
            refused, events = run_check(tmp, **case)
            check(isinstance(refused, SystemExit) and events[-1] == "down",
                  f"{what}: refused, the VM taken down: {refused} {events[-2:]}")
        carried, _ = run_check(tmp, files={}, journals="m2 buildm1 m2", members_floor=floor)
        check("/var/log/journal/buildm1" in str(carried), f"a carried journal is named: {carried}")
        freed, _ = run_check(tmp, files={}, raw=b"\0" * 99 + PUBKEY, members_floor=floor)
        check(isinstance(freed, dict), f"a public key only in a freed block of the raw disk is not a refusal: {freed}")
        refused, _ = run_check(tmp, files={"./etc/ssh/key": b"HOSTKEY" + b"x" * 29}, members_floor=floor)
        check("the build VM's ssh host key (0) in /etc/ssh/key" in str(refused) and "HOSTKEYxxx" not in str(refused),
              f"the refusal names what kind of thing and where, never the thing: {refused}")
        check(not list(tmp.glob("*.raw")), "the raw copy is removed after the search")


def test_install_on_a_prepared_image_skips_the_package_sync() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        tmp = Path(tmp)
        stamp = tmp / "stamp"
        with patched(prepared, STAMP=str(stamp)):
            script = vm_kit.install_script("0" * 40, ["codex"])
        check(subprocess.run(["bash", "-n"], input=script, text=True).returncode == 0, "the install script parses")
        block = script[script.index("if [ -e"):script.index("fi\n") + 3]
        bin_dir = tmp / "bin"
        bin_dir.mkdir()
        (bin_dir / "sudo").write_text('#!/bin/sh\necho "$*" >>"$HOME/sudo.log"\n')
        (bin_dir / "sudo").chmod(0o755)

        def ran() -> str:
            (tmp / "sudo.log").unlink(missing_ok=True)
            subprocess.run(["bash", "-c", block], env={"PATH": f"{bin_dir}:/usr/bin:/bin", "HOME": str(tmp)},
                           check=True)
            return (tmp / "sudo.log").read_text()

        check(ran().startswith("pacman -Syu --noconfirm --needed python "), "a plain image syncs and upgrades")
        stamp.write_text("{}")
        said = ran()
        check(said.startswith("pacman -S --noconfirm --needed python ") and "-Syu" not in said,
              f"a prepared image installs only what is missing, no sync: {said.strip()}")


def test_boot_runs_from_the_current_prepared_image_on_its_disk() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        root, asked, made = Path(tmp), [], []
        image = root / "outer-0123.qcow2"
        image.write_bytes(b"x")

        def tool(argv, what):
            if argv[0] == "qemu-img":
                made.append(argv)
                raise vm_kit.KitError("stop here")
            if argv[0] == "ssh-keygen":
                subprocess.run(argv, check=True)

        def no_download(*_a, **_k):
            raise vm_kit.KitError("boot fetched the base image")

        with patched(vm_kit, prepared_image=lambda kind: asked.append(kind) or image, tool=tool,
                     seed_iso=lambda *a: None, fetch_image=no_download), patched(os, access=lambda *a: True):
            try:
                vm_kit.boot(root, "pb", image=None, cpus=1, mem=512, lifetime=60, prepared_kind="outer", disk_gib=9)
            except SystemExit:
                pass
        check(asked == ["outer"] and made and made[0][made[0].index("-b") + 1] == str(image) and made[0][-1] == "9G",
              f"boot --prepared asks for the current image and makes its overlay on it, at the disk asked: {made}")
        check(not (root / "vms" / "pb").exists(), "a boot that failed leaves nothing")
    argv = vm_kit.qemu_argv(Path("/x"), {"cpus": 1, "mem": 512, "name": "n", "port": 2})
    check(any(a.startswith("file=/x/overlay.qcow2,") and "discard=unmap" in a for a in argv),
          f"the disk passes the guest's trims through, so a prepared image keeps no deleted file: {argv}")


def test_the_commands() -> None:
    with cache_home() as cache, patched(prepared, cli_sources=lambda **_: sources(VERSIONS)):
        _, said = quiet(vm_kit.main, ["images"])
        check("no prepared images" in said, f"images with none: {said!r}")
        try:
            quiet(vm_kit.main, ["remove-image"])
        except SystemExit as refused:
            check("--stale or --all" in str(refused), f"remove-image with nothing named is refused: {refused}")
        else:
            check(False, "remove-image removed something with nothing named")
        built: list = []
        with patched(vm_kit, build_prepared=fake_build(built)):
            _, said = quiet(vm_kit.main, ["prepare", "guest"])
        check(said.strip().endswith(".qcow2") and Path(said.strip().splitlines()[-1]).is_file(),
              f"prepare prints the image's path: {said!r}")
        _, said = quiet(vm_kit.main, ["images"])
        check("\tcurrent\t" in said and "codex 0.172.0-1" in said, f"images says it is current, with its CLIs: {said}")
        _, said = quiet(vm_kit.main, ["remove-image", "--all"])
        check("removed guest-" in said and not prepared.records(cache), f"remove-image --all: {said}")


def main() -> int:
    for name, case in sorted(globals().items()):
        if name.startswith("test_") and callable(case):
            try:
                case()
            finally:
                os.chdir(ROOT)
    print(f"vm_kit_prepared_test: {CHECKS} checks ok")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
