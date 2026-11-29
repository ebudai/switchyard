#!/usr/bin/env python3
"""SYRD-910: Ctrl-V and paste-image into a VM project's pane copy the image into the VM and type the guest path.

- **The runner's `pane SLUG image EXT [ROLE]`** (`project_vm_attach`): its words, through sudo from a User the VM
  records; one image of that type within the limit; in the guest, the handoff directory made by root and the admin's,
  the old files swept, the image written whole under a fresh name, for a role its manifest renamed in last; the guest
  path printed. The guest script is run for real against a stand-in sudo.
- **The User's side** (`paste_image.to_vm`): the clipboard read as for a host tenant, the bytes handed through the
  runner, the guest path checked; a tab's Ctrl-V with no image passes; `paste-image` for a VM project takes this path.
- **The tab** (`switchyard_pane_relay`): offered for a VM project, and its handover crosses; the host window names the
  project to every tab's pane window.
- **The VM's listener** (`image_handoff`): on a declared project VM with no desktop policy, the handoff directory under
  `vm_placement.PASTE_BASE`, files the admin's, the role told whose clipboard from the manifest.
"""

from __future__ import annotations

import hashlib
import io
import json
import os
import pwd
import shlex
import subprocess
import sys
import tempfile
import time
from contextlib import redirect_stdout
from pathlib import Path
from types import SimpleNamespace

ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = ROOT / "scripts"
sys.dont_write_bytecode = True
sys.path[:0] = [str(SCRIPTS), str(ROOT)]
import project_vm_attach as attach  # noqa: E402
import vm_placement as runner_placement  # noqa: E402  - the runner's own module object
from scripts import paste_image, project_vm_panes as panes, switchyard_pane_relay as relay  # noqa: E402
from scripts import team_launcher, vm_placement  # noqa: E402
from scripts.ticket_board import image_handoff  # noqa: E402

CHECKS = 0
ME = pwd.getpwuid(os.getuid()).pw_name
INFO = {"slug": "vmp", "ssh_port": 40022, "board_port": 21527, "board_ui_users": [{"account": ME, "uid": os.getuid()}]}
DIRECTORY = Path("/v/vms/vmp")
PNG = b"\x89PNG\r\n\x1a\n" + b"\x00" * 64
STEM = "paste-" + "a" * 32


def check(condition: object, detail: object) -> None:
    global CHECKS
    if not condition:
        raise AssertionError(f"FAILED CHECK: {detail}")
    CHECKS += 1


class Patched:
    def __init__(self, target, **values):
        self.target, self.values, self.saved = target, values, {}

    def __enter__(self):
        for name, value in self.values.items():
            self.saved[name] = getattr(self.target, name)
            setattr(self.target, name, value)
        return self

    def __exit__(self, *_):
        for name, value in self.saved.items():
            setattr(self.target, name, value)


def refused(call, said: str) -> None:
    try:
        call()
    except attach.PaneRefusal as why:
        check(said in str(why), f"refused, saying {said!r}: {why}")
        return
    check(False, f"must be refused: {said}")


# --- the runner's image form -------------------------------------------------------------------------------------


def test_an_image_is_one_of_a_providers_types_and_nothing_else() -> None:
    check(attach.check_image_words(["image", "png"]) == ("png", ""), "a tab's image")
    check(attach.check_image_words(["image", "jpg", "director"]) == ("jpg", "director"), "paste-image's, for a role")
    for words in (["image"], ["image", "svg"], ["image", "png", "Director"], ["image", "png", "a", "b"],
                  ["image", "png", "../x"], ["picture", "png"]):
        refused(lambda w=words: attach.check_image_words(w), "pane SLUG image EXT [ROLE]")
    check(attach.checked_image(PNG, "png") == PNG, "a png")
    for data, ext in ((b"\xff\xd8\xff\xe0rest", "jpg"), (b"GIF89a...", "gif"), (b"GIF87a...", "gif"),
                      (b"RIFF\x00\x00\x00\x00WEBPVP8 ", "webp"), (b"BM\x00\x00", "bmp")):
        check(attach.checked_image(data, ext) == data, f"a {ext}")
    refused(lambda: attach.checked_image(b"", "png"), "no image arrived")
    refused(lambda: attach.checked_image(PNG, "jpg"), "not a jpg image")
    refused(lambda: attach.checked_image(b"RIFF\x00\x00\x00\x00WAVEfmt ", "webp"), "not a webp image")
    refused(lambda: attach.checked_image(b"<svg/>", "png"), "not a png image")
    with Patched(attach, IMAGE_LIMIT=len(PNG) - 1):
        refused(lambda: attach.checked_image(PNG, "png"), "larger than")


def stand_in_sudo(bin_dir: Path) -> None:
    """`sudo -n install -d -o A -g A -m M DIRS`, as a suite may run it: the directories, with no owner change."""
    sudo = bin_dir / "sudo"
    sudo.write_text('#!/bin/bash\n[ "$1" = -n ] && shift\nargs=()\nwhile [ $# -gt 0 ]; do case $1 in -o|-g) shift 2;; '
                    '*) args+=("$1"); shift;; esac; done\nexec "${args[@]}"\n')
    sudo.chmod(0o755)


def test_the_guest_script_writes_the_image_whole_and_the_manifest_last() -> None:
    with tempfile.TemporaryDirectory(dir="/tmp") as tmp_name:
        tmp = Path(tmp_name)
        (tmp / "bin").mkdir()
        stand_in_sudo(tmp / "bin")
        base = tmp / "var-lib"
        base.mkdir()
        with Patched(runner_placement, PASTE_BASE=base):
            directory = base / "switchyard-paste" / "vmp"
            directory.mkdir(parents=True)
            old = directory / ("paste-" + "b" * 32 + ".png")
            old_partial = directory / (".tmp-paste-" + "c" * 32 + ".png")
            fresh = directory / ("paste-" + "d" * 32 + ".png")
            for path in (old, old_partial, fresh):
                path.write_bytes(b"x")
            for path in (old, old_partial):
                os.utime(path, (time.time() - 16 * 60, time.time() - 16 * 60))
            manifest = {"schema": "switchyard.image-handoff.v1", "role": "director", "image": f"{STEM}.png"}
            script = attach.image_script("vmp", STEM, "png", manifest)
            done = subprocess.run(["/bin/bash", "-c", script], input=PNG, capture_output=True,
                                  env={"PATH": f"{tmp / 'bin'}:/usr/bin:/bin"})
            image = directory / f"{STEM}.png"
            check(done.returncode == 0 and done.stdout.decode().strip() == str(image), f"its guest path: {done}")
            check(image.read_bytes() == PNG and (image.stat().st_mode & 0o777) == 0o644,
                  "the image, whole, readable by every account in the VM (each role there may read it)")
            check(json.loads((directory / f"{STEM}.handoff.json").read_text()) == manifest,
                  "and its manifest, for the VM's listener")
            check(not old.exists() and not old_partial.exists() and fresh.exists(),
                  "files older than the handoff's 15 minutes swept, partial ones too; newer ones kept")
            check(not [p for p in directory.iterdir() if p.name.startswith(".tmp-")], "nothing left half-written")
            check((directory.stat().st_mode & 0o777) == 0o755, "the directory: readable, writable by its owner alone")
    text = attach.image_script("vmp", STEM, "png", {"k": "v"})
    lines = text.splitlines()
    check(lines[2] == "sudo -n install -d -o switchyard-vm -g switchyard-vm -m 0755 /var/lib/switchyard-paste "
                      "/var/lib/switchyard-paste/vmp", f"made by root, the VM admin's, under root's /var/lib: {lines[2]}")
    moved = f"mv /var/lib/switchyard-paste/vmp/.tmp-{STEM}.png /var/lib/switchyard-paste/vmp/{STEM}.png"
    check(moved in lines and lines.index(moved)
          < [i for i, line in enumerate(lines) if line.startswith("mv ") and "handoff.json" in line][0],
          f"the image is in place before its manifest is: {lines}")
    check("set -euo pipefail" in lines and "umask 022" in lines, "it stops at the first failure")
    check("handoff.json" not in attach.image_script("vmp", STEM, "png", None), "a tab's image has no manifest")


def test_hand_image_sends_the_bytes_and_builds_the_manifest() -> None:
    seen = {}

    def run(argv, **kw):
        seen.update(argv=argv, **kw)
        return SimpleNamespace(returncode=0, stdout=f"/var/lib/switchyard-paste/vmp/{STEM}.png\n".encode())

    path = attach.hand_image(DIRECTORY, INFO, "png", "director", PNG, os.getuid(), run=run, now=lambda: 1000.0,
                             token=lambda: "a" * 32)
    check(path == f"/var/lib/switchyard-paste/vmp/{STEM}.png" and seen["input"] == PNG, f"the guest path: {path}")
    check("-T" in seen["argv"] and "-tt" not in seen["argv"] and seen["argv"][-2] == "switchyard-vm@127.0.0.1",
          f"to the guest's admin, with no terminal: {seen['argv']}")
    words = shlex.split(seen["argv"][-1])
    check(words[:2] == ["bash", "-c"], f"one script: {words[:2]}")
    staged = [shlex.split(line) for line in words[2].splitlines() if line.startswith("printf") and "handoff" in line]
    record = json.loads(staged[0][2])
    check(record == {"schema": "switchyard.image-handoff.v1", "project": "vmp", "role": "director",
                     "image": f"{STEM}.png", "mime": "image/png", "bytes": len(PNG),
                     "sha256": hashlib.sha256(PNG).hexdigest(), "from": ME, "created_at": 1000.0,
                     "expires_at": 1900.0}, f"paste-image's manifest, naming who handed it over: {record}")
    for answer, code in ((b"/elsewhere/x.png\n", 0), (b"", 255), (f"/var/lib/switchyard-paste/vmp/{STEM}.jpg".encode(), 0)):
        refused(lambda a=answer, c=code: attach.hand_image(DIRECTORY, INFO, "png", "", PNG, os.getuid(),
                                                           run=lambda *x, **k: SimpleNamespace(returncode=c, stdout=a),
                                                           token=lambda: "a" * 32),
                "did not reach vmp's VM")


def test_the_image_form_crosses_only_for_the_vms_user() -> None:
    def ask(words, environ, data=PNG):
        err, out = io.StringIO(), io.StringIO()
        with Patched(attach, hand_image=lambda d, i, ext, role, data, caller: f"/guest/{ext}/{role}/{caller}"), \
                redirect_stdout(out):
            from contextlib import redirect_stderr
            with redirect_stderr(err):
                code = attach.main(DIRECTORY, INFO, words, environ, stdin=io.BytesIO(data))
        return code, out.getvalue(), err.getvalue()

    code, out, _err = ask(["image", "png", "director"], {"SUDO_UID": str(os.getuid())})
    check(code == 0 and out == f"/guest/png/director/{os.getuid()}\n", f"the User's image: {code} {out}")
    code, _out, err = ask(["image", "png"], {})
    check(code == 2 and "no SUDO_UID" in err, f"not through sudo: {err}")
    code, _out, err = ask(["image", "png"], {"SUDO_UID": str(os.getuid() + 1)})
    check(code == 2 and "is not a User" in err, f"another account: {err}")
    code, _out, err = ask(["image", "png"], {"SUDO_UID": str(os.getuid())}, data=b"GIF89a")
    check(code == 2 and "not a png image" in err, f"what arrived is checked: {err}")
    with Patched(attach, IMAGE_LIMIT=10):
        code, _out, err = ask(["image", "png"], {"SUDO_UID": str(os.getuid())})
    check(code == 2 and "larger than" in err, f"bounded: {err}")


# --- the User's side ---------------------------------------------------------------------------------------------


class Board:
    def __init__(self, types, payload=PNG):
        self.offered, self.payload = types, payload

    def types(self):
        return list(self.offered)

    def read(self, mime, *, max_bytes):
        return self.payload


def test_to_vm_hands_the_clipboards_image_through_the_runner() -> None:
    seen = {}

    def run(argv, **kw):
        seen.update(argv=argv, **kw)
        return SimpleNamespace(returncode=0, stdout=f"/var/lib/switchyard-paste/vmp/{STEM}.png\n".encode(), stderr=b"")

    with Patched(panes, vm_project=lambda slug: "switchyard-vm" if slug == "vmp" else ""):
        path = paste_image.to_vm("vmp", clipboard=Board(["text/plain", "image/png"]), run=run)
        check(path == f"/var/lib/switchyard-paste/vmp/{STEM}.png" and seen["input"] == PNG, f"the guest path: {path}")
        check(seen["argv"] == ["sudo", "-n", "-u", "switchyard-vm", str(panes.RUNNER), "pane", "vmp", "image", "png"],
              f"through root's rule, as the VM account: {seen['argv']}")
        paste_image.to_vm("vmp", role="director", clipboard=Board(["image/jpeg"], b"\xff\xd8\xff"), run=run)
        check(seen["argv"][-3:] == ["image", "jpg", "director"], f"paste-image names the role: {seen['argv']}")
        try:
            passed = paste_image.to_vm("vmp", clipboard=Board(["text/plain"]),
                                       run=lambda *a, **k: check(False, "no run"))
        except paste_image.PasteImageError as why:
            passed = why
        check(passed is None, f"text on the clipboard: the tab's Ctrl-V is the CLI's, not a refusal: {passed!r}")
        for call, said in (
                (lambda: paste_image.to_vm("vmp", role="director", clipboard=Board(["text/plain"]), run=run),
                 "no image on the clipboard"),
                (lambda: paste_image.to_vm("other", clipboard=Board(["image/png"]), run=run), "no project VM"),
                (lambda: paste_image.to_vm("vmp", clipboard=Board(["image/png"]), run=lambda *a, **k: SimpleNamespace(
                    returncode=2, stdout=b"", stderr=b"switchyard-project-vm: uid 1 is not a User of vmp's VM\n")),
                 "is not a User of vmp's VM"),
                (lambda: paste_image.to_vm("vmp", clipboard=Board(["image/png"]), run=lambda *a, **k: SimpleNamespace(
                    returncode=0, stdout=b"/tmp/evil.png\n", stderr=b"")), "no image path"),
                (lambda: paste_image.to_vm("vmp", role="Bad Role", clipboard=Board(["image/png"]), run=run),
                 "not a role name")):
            try:
                call()
                check(False, said)
            except paste_image.PasteImageError as why:
                check(said in str(why), f"{said}: {why}")


def test_paste_image_for_a_vm_project_crosses_into_it() -> None:
    said, called = [], {}
    with Patched(paste_image, pane_handoff_offered=lambda project: False, vm_handoff_offered=lambda project: True,
                 to_vm=lambda project, role: called.update(project=project, role=role) or "/var/lib/x.png",
                 deposit=lambda *a, **k: check(False, "no host handoff for a VM project")):
        check(paste_image.main(["vmp", "director"], print_func=said.append) == 0, "it succeeds")
    check(called == {"project": "vmp", "role": "director"} and "in vmp's VM at /var/lib/x.png" in said[-1]
          and "waiting for director" in said[-1], f"says where, and for whom: {said}")
    with Patched(paste_image, pane_handoff_offered=lambda project: True, vm_handoff_offered=lambda project: True,
                 to_vm=lambda *a, **k: check(False, "a tenant here keeps its own path"),
                 deposit=lambda project, role: {"bytes": 2048, "mime": "image/png", "project": project, "role": role,
                                                "expires_at": time.time()}):
        check(paste_image.main(["vmp", "director"], print_func=said.append) == 0, "a host tenant's policy wins")


# --- the tab -----------------------------------------------------------------------------------------------------


def test_the_tab_offers_ctrl_v_for_a_vm_project_and_crosses() -> None:
    with Patched(paste_image, pane_handoff_offered=lambda project: False, vm_handoff_offered=lambda project: True):
        check(relay.relay_offered("vmp"), "a VM project's tab relays Ctrl-V")
    with Patched(paste_image, pane_handoff_offered=lambda project: False, vm_handoff_offered=lambda project: False):
        check(not relay.relay_offered("vmp"), "neither a desktop policy nor a VM: no relay, as before")
    with Patched(paste_image, pane_handoff_offered=lambda project: False, to_vm=lambda project: "/var/lib/g.png",
                 pane_image=lambda project: check(False, "no host grant for a VM project")):
        check(relay.hand_over("vmp") == {"image": "/var/lib/g.png"}, "the guest path is what the tab types")
    with Patched(paste_image, pane_handoff_offered=lambda project: False, to_vm=lambda project: None):
        check(relay.hand_over("vmp") == {"none": True}, "no image: the Ctrl-V passes through")

    def refuse(project):
        raise paste_image.PasteImageError("switchyard: vmp's VM did not take the image: no")

    with Patched(paste_image, pane_handoff_offered=lambda project: False, to_vm=refuse):
        check(relay.hand_over("vmp") == {"error": "switchyard: vmp's VM did not take the image: no"},
              "a refusal goes to the split's header")
    with Patched(paste_image, pane_handoff_offered=lambda project: True, pane_image=lambda project: Path("/run/x.png"),
                 to_vm=lambda project: check(False, "a host tenant keeps its grant")):
        check(relay.hand_over("pgu") == {"image": "/run/x.png"}, "a host tenant, as before")


def test_the_host_window_names_the_project_to_every_tab() -> None:
    written = {}
    with tempfile.TemporaryDirectory(dir="/tmp") as tmp, \
            Patched(panes, vm_project=lambda slug: "switchyard-vm", showing=lambda slug, uid: 0,
                    PANE_PROGRAM=SCRIPTS / "switchyard-pane-window"), \
            Patched(team_launcher, untrusted_root_executable_reasons=lambda *a, **k: [],
                    write_desktop_layout=lambda path, layout, **kw: written.update(layout=layout) or "",
                    launch_konsole_window=lambda *a, **k: 0, desktop_state_dir=lambda project, user: Path(tmp)):
        document = {"schema": team_launcher.PRESENTATION_HANDOFF_SCHEMA, "project": "vmp", "layout": "separate",
                    "slot_count": 2, "slot_titles": ["director", "main"]}
        panes.open_windows("vmp", run=lambda *a, **k: SimpleNamespace(returncode=0, stdout=json.dumps(document)),
                           print_func=lambda _s: None)
    leaves = list(team_launcher._layout_leaves(written["layout"]))
    check(len(leaves) == 2 and all("--paste-project vmp" in leaf["Command"] for leaf in leaves),
          f"each tab's pane window relays Ctrl-V for vmp: {[leaf['Command'] for leaf in leaves]}")


# --- the VM's listener -------------------------------------------------------------------------------------------


def test_the_vms_listener_tells_the_role_whose_clipboard_it_was() -> None:
    with tempfile.TemporaryDirectory(dir="/tmp") as tmp_name:
        tmp = Path(tmp_name)
        registry, base = tmp / "registry", tmp / "var-lib"
        registry.mkdir()
        directory = base / "switchyard-paste" / "vmp"
        directory.mkdir(parents=True)
        (tmp / "vmp-config.json").write_text(json.dumps({"project": "vmp"}))
        (registry / "vmp.json").write_text(json.dumps({"config_path": str(tmp / "vmp-config.json")}))
        environ = {"SWITCHYARD_PROJECT_REGISTRY_DIR": str(registry)}
        now = time.time()

        def handoff(stem: str, sender: str) -> None:
            (directory / f"{stem}.png").write_bytes(PNG)
            (directory / f"{stem}.handoff.json").write_text(json.dumps({
                "schema": "switchyard.image-handoff.v1", "project": "vmp", "role": "director", "image": f"{stem}.png",
                "mime": "image/png", "bytes": len(PNG), "sha256": hashlib.sha256(PNG).hexdigest(), "from": sender,
                "created_at": now, "expires_at": now + 900}))

        handoff("paste-" + "1" * 32, "eric")
        handoff("paste-" + "2" * 32, "x\x1b]2;owned")
        with Patched(vm_placement, declared_project=lambda: "vmp", GUEST_ADMIN=ME, PASTE_BASE=base):
            handoffs = image_handoff.from_environment("vmp", environ=environ)
            check(handoffs is not None and handoffs.owner == ME and handoffs.sender_from_manifest,
                  f"in vmp's own VM, with no desktop policy, the admin's handoffs: {handoffs}")
            sent = []
            delivered = handoffs.deliver(targets={"director": "vmp-director:0.0"}, is_working=lambda target: False,
                                         send=lambda target, message: sent.append((target, message)),
                                         log=lambda _m: None)
            check(len(delivered) == 2 and sent[0][0] == "vmp-director:0.0", f"both delivered to the role: {sent}")
            check(sent[0][1].startswith("Image from eric's clipboard: ") and f"{directory}/paste-{'1' * 32}.png"
                  in sent[0][1], f"named for the host User who handed it over, at its guest path: {sent[0][1]}")
            check((sent[1][1].startswith(f"Image from {ME}'s clipboard") or sent[1][1].startswith("Image: "))
                  and "\x1b" not in sent[1][1] and "owned" not in sent[1][1],
                  f"a sender that is not an account name is never typed: {sent[1][1]!r}")
        with Patched(vm_placement, declared_project=lambda: "other", GUEST_ADMIN=ME, PASTE_BASE=base):
            check(image_handoff.from_environment("vmp", environ=environ) is None, "not vmp's VM: no handoffs")
        with Patched(vm_placement, declared_project=lambda: "vmp", GUEST_ADMIN="no-such-admin-x", PASTE_BASE=base):
            check(image_handoff.from_environment("vmp", environ=environ) is None, "no admin account: none")
        with Patched(vm_placement, declared_project=lambda: "vmp", GUEST_ADMIN="root", PASTE_BASE=base):
            handoffs = image_handoff.from_environment("vmp", environ=environ)
            refused_sends = []
            handoffs.deliver(targets={"director": "t"}, is_working=lambda target: False,
                             send=lambda target, message: refused_sends.append(message), log=lambda _m: None)
            check(refused_sends == [], "files that are not the admin's are not delivered")


def test_a_listener_started_before_its_project_existed_takes_handoffs_once_it_does() -> None:
    with tempfile.TemporaryDirectory(dir="/tmp") as tmp_name:
        tmp = Path(tmp_name)
        registry, base = tmp / "registry", tmp / "var-lib"
        registry.mkdir()
        (base / "switchyard-paste" / "vmp").mkdir(parents=True)
        clock = [1000.0]
        said = []
        listener = SimpleNamespace(project="vmp", role_targets={"main": "vmp-main:0.0"},
                                   activity_gate=lambda target: False, sender=lambda target, message: None,
                                   logger=SimpleNamespace(info=lambda _m: None, warning=lambda *a: None))
        environ = {"SWITCHYARD_PROJECT_REGISTRY_DIR": str(registry)}
        with Patched(vm_placement, declared_project=lambda: "vmp", GUEST_ADMIN=ME, PASTE_BASE=base), \
                Patched(image_handoff, _monotonic=lambda: clock[0]):
            os.environ["SWITCHYARD_PROJECT_REGISTRY_DIR"] = str(registry)
            try:
                image_handoff.attach(listener, environ=environ, log=said.append)
                check(listener.image_handoffs is None, "no registry record yet: no handoffs at start")
                clock[0] += 61
                image_handoff.run(listener)
                check(listener.image_handoffs is None, "a minute on, still none: asked, and the next ask a minute away")
                (tmp / "vmp-config.json").write_text(json.dumps({"project": "vmp"}))
                (registry / "vmp.json").write_text(json.dumps({"config_path": str(tmp / "vmp-config.json")}))
                clock[0] += 30
                image_handoff.run(listener)
                check(listener.image_handoffs is None, "not asked again before its minute")
                clock[0] += 31
                image_handoff.run(listener)
                check(listener.image_handoffs is not None and said[-1] == "image handoff on for vmp",
                      f"asked again a minute on, and on from then: {said}")
            finally:
                os.environ.pop("SWITCHYARD_PROJECT_REGISTRY_DIR", None)
        built = SimpleNamespace(project="vmp", image_handoffs=None)
        with Patched(image_handoff, from_environment=lambda *a, **k: check(False, "a test's listener reads nothing")):
            check(image_handoff.run(built) == [], "a listener the service did not attach never looks")


def main() -> int:
    for name, case in sorted(globals().items()):
        if name.startswith("test_") and callable(case):
            case()
    print(f"project_vm_paste_test: {CHECKS} checks ok")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
